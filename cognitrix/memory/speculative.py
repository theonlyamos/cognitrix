"""Speculative read-only memory and knowledge lookups started while the LLM thinks.

While the model generates its first decision for a turn, strictly **read-only**
background ``asyncio.Task`` pre-fetches can run for saved-memory search and
knowledge-base search. If the model subsequently invokes a matching lookup,
``consume(kind, query)`` returns the in-flight or cached result; otherwise
``cancel_all()`` cleanly cancels all unconsumed tasks in the turn's ``finally:``
block.

Controlled by ``app_settings.get('COGNITRIX_SPECULATIVE_LOOKUPS', 'true')``.
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Sequence
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

from cognitrix import app_settings

logger = logging.getLogger('cognitrix.log')

KIND_MEMORY = 'memory'
KIND_KNOWLEDGE = 'knowledge'
READ_ONLY_KINDS: frozenset[str] = frozenset({KIND_MEMORY, KIND_KNOWLEDGE})

DEFAULT_TIMEOUT_S = 2.5
DEFAULT_KNOWLEDGE_LIMIT = 8
MIN_JACCARD_OVERLAP = 0.65

VOICE_WARM_MAX_ENTRIES = 64
VOICE_WARM_DEFAULT_TTL_S = 30.0

_DISABLED_VALUES = frozenset({'false', '0', 'no', 'off'})

_TRIVIAL_MESSAGES: frozenset[str] = frozenset({
    'hi', 'hello', 'hey', 'hiya', 'howdy', 'yo', 'sup', 'gm', 'gn',
    'good morning', 'good afternoon', 'good evening', 'good night',
    'ok', 'okay', 'k', 'kk', 'sure', 'yes', 'yep', 'yeah', 'yup',
    'no', 'nope', 'nah', 'got it', 'sounds good', 'great', 'cool',
    'nice', 'awesome', 'perfect', 'fine', 'alright', 'all right',
    'done', 'roger', 'ack', 'understood', 'makes sense', 'copy',
    'true', 'right', 'agreed', 'lgtm',
    'thanks', 'thank you', 'thx', 'ty', 'tysm', 'cheers',
    'bye', 'goodbye', 'see ya', 'cya', 'later', 'take care',
    'lol', 'haha', 'hehe', 'wow', 'hmm', 'uh', 'um',
    'help', 'stop', 'cancel', 'continue', 'go', 'next', 'retry', 'ping', 'test',
})

_TRIVIAL_WORDS: frozenset[str] = frozenset({
    'hi', 'hello', 'hey', 'there', 'ok', 'okay', 'k', 'sure', 'thing',
    'yes', 'yep', 'yeah', 'no', 'nope', 'please', 'thanks', 'thank', 'you',
    'thx', 'ty', 'great', 'cool', 'nice', 'awesome', 'perfect', 'fine',
    'good', 'sounds', 'got', 'it', 'bye', 'goodbye', 'morning', 'evening',
    'afternoon', 'night', 'cheers', 'all', 'right', 'alright', 'will', 'do',
})

_NON_WORD_RE = re.compile(r'[^\w\s]+')
_APOSTROPHE_INNER_RE = re.compile(r"(?<=\w)['’](?=\w)")
_WS_RE = re.compile(r'\s+')

_NEGATION_TOKENS: frozenset[str] = frozenset({
    'not', 'never', 'no', 'without', 'cannot',
    'dont', 'didnt', 'wont', 'cant',
    'doesnt', 'isnt', 'arent', 'wasnt', 'werent',
    'shouldnt', 'wouldnt', 'couldnt', 'havent', 'hasnt', 'hadnt',
})

_STOPWORDS: frozenset[str] = frozenset({
    'a', 'an', 'the', 'and', 'or', 'but', 'if', 'then', 'so', 'than',
    'is', 'am', 'are', 'was', 'were', 'be', 'been', 'being',
    'do', 'does', 'did', 'done', 'doing',
    'have', 'has', 'had', 'having',
    'will', 'would', 'shall', 'should', 'can', 'could', 'may', 'might', 'must',
    'i', 'me', 'my', 'mine', 'we', 'us', 'our', 'ours',
    'you', 'your', 'yours', 'he', 'him', 'his', 'she', 'her', 'hers',
    'it', 'its', 'they', 'them', 'their', 'theirs',
    'im', 'ive', 'youre', 'youve', 'youd', 'youll',
    'weve', 'theyre', 'theyve', 'theyd', 'theyll',
    'thats', 'whats', 'whos', 'heres', 'theres', 'lets',
    'this', 'that', 'these', 'those',
    'what', 'which', 'who', 'whom', 'whose', 'where', 'when', 'why', 'how',
    'in', 'on', 'at', 'to', 'for', 'of', 'with', 'by', 'from', 'about',
    'into', 'through', 'during', 'before', 'after', 'above', 'below',
    'up', 'down', 'out', 'off', 'over', 'under', 'again', 'further',
    'here', 'there', 'all', 'any', 'both', 'each', 'few', 'more', 'most',
    'other', 'some', 'such', 'only', 'own', 'same', 'too', 'very',
    'just', 'also', 'please', 'tell', 'check', 'show', 'give', 'get', 'find',
})


def is_enabled() -> bool:
    """Return True when speculative read-only lookups are enabled in app settings."""
    raw = app_settings.get('COGNITRIX_SPECULATIVE_LOOKUPS', 'true')
    return str(raw if raw is not None else 'true').strip().lower() not in _DISABLED_VALUES


def normalize_query(text: str) -> str:
    """Casefold, strip punctuation, and collapse whitespace for query matching."""
    cleaned = _NON_WORD_RE.sub(' ', str(text or '').casefold()).replace('_', ' ')
    return _WS_RE.sub(' ', cleaned).strip()


def _extract_tokens(text: str) -> list[str]:
    """Casefold, keep word contractions intact, strip punctuation, and split."""
    collapsed = _APOSTROPHE_INNER_RE.sub('', str(text or '').casefold())
    cleaned = _NON_WORD_RE.sub(' ', collapsed).replace('_', ' ')
    norm = _WS_RE.sub(' ', cleaned).strip()
    return norm.split() if norm else []


def negation_tokens(text: str) -> frozenset[str]:
    """Return negation tokens present in ``text``."""
    return frozenset(t for t in _extract_tokens(text) if t in _NEGATION_TOKENS)


def has_negation(text: str) -> bool:
    """Return True when ``text`` contains a negation cue."""
    return bool(negation_tokens(text))


def query_tokens(text: str) -> frozenset[str]:
    """Normalized content tokens (stopwords and negation markers stripped)."""
    return frozenset(
        t for t in _extract_tokens(text)
        if t not in _STOPWORDS and t not in _NEGATION_TOKENS
    )


def jaccard_overlap(query_a: str, query_b: str) -> float:
    """Jaccard similarity over content tokens in [0.0, 1.0]; 0.0 on polarity mismatch."""
    if has_negation(query_a) != has_negation(query_b):
        return 0.0
    tokens_a = query_tokens(query_a)
    tokens_b = query_tokens(query_b)
    if not tokens_a or not tokens_b:
        return 0.0
    union = tokens_a | tokens_b
    return len(tokens_a & tokens_b) / len(union)


def should_speculate(user_text: str) -> set[str]:
    """Heuristic gate returning read-only lookup kinds to speculate for ``user_text``.

    Skips empty, slash-only, or trivial messages ("hi", "ok", "thanks", etc.).
    """
    if not isinstance(user_text, str):
        return set()
    stripped = user_text.strip()
    if not stripped:
        return set()
    # Single-token slash commands (/help, /clear, /compact) need no lookup.
    if stripped.startswith('/') and len(stripped.split()) == 1:
        return set()

    norm = normalize_query(stripped)
    if not norm or len(norm) <= 2:
        return set()
    if norm in _TRIVIAL_MESSAGES:
        return set()

    words = norm.split()
    if len(words) <= 4 and all(w in _TRIVIAL_WORDS for w in words):
        return set()

    # Require at least one meaningful non-numeric token of length >= 3.
    if not any(len(w) >= 3 and not w.isdigit() for w in words):
        return set()

    return {KIND_MEMORY, KIND_KNOWLEDGE}


async def readonly_memory_search(
    user_id: str,
    agent: Any,
    query: str,
    k: int = 10,
) -> list[Any]:
    """Strictly read-only saved-memory search (never mutates ``last_used``/``use_count``)."""
    from cognitrix.memory import saved

    rows = await saved.visible_memories(user_id, agent)
    if not rows:
        return []
    query_str = str(query or '')
    words = saved._words(query_str)
    by_meaning = await saved.rank_by_meaning(rows, query_str)
    if by_meaning is not None:
        literal = {
            str(r.id) for r in rows
            if words & saved._words(r.content) or (query_str and query_str.lower() in r.content.lower())
        }
        hits = [r for r, score in by_meaning if score >= saved.SEMANTIC_MATCH or str(r.id) in literal]
    else:
        hits = [
            r for r in saved.rank(rows, query_str)
            if words & saved._words(r.content) or (query_str and query_str.lower() in r.content.lower())
        ]
    return hits[:k]


async def readonly_knowledge_search(
    user_id: str,
    collection_ids: Sequence[str],
    query: str,
    limit: int = DEFAULT_KNOWLEDGE_LIMIT,
) -> list[dict[str, Any]]:
    """Strictly read-only knowledge-base search."""
    from cognitrix import knowledge

    ids = [str(c) for c in collection_ids if c]
    if not ids or not user_id or not str(query or '').strip():
        return []
    return await knowledge.search(str(user_id), ids, str(query), limit)


def _consume_task_exception(task: asyncio.Task[Any]) -> None:
    if task.cancelled():
        return
    try:
        task.exception()
    except Exception:
        pass


@dataclass
class _SpeculativeEntry:
    kind: str
    query: str
    norm_query: str
    tokens: frozenset[str]
    negated: bool
    task: asyncio.Future[tuple[bool, Any]]
    user_id: str | None = None
    collection_ids: tuple[str, ...] | None = None
    limit: int | None = None
    consumed: bool = False
    cancelled: bool = False
    discarded: bool = False


class SpeculativeLookupCache:
    """Per-turn cache of strictly read-only speculative background lookups."""

    def __init__(
        self,
        *,
        timeout: float = DEFAULT_TIMEOUT_S,
        min_overlap: float = MIN_JACCARD_OVERLAP,
    ) -> None:
        self.timeout = max(0.01, float(timeout))
        self.min_overlap = float(min_overlap)
        self._entries: list[_SpeculativeEntry] = []
        self._seen_keys: set[tuple[str, str]] = set()
        self._started = 0
        self._hits = 0
        self._cancelled = 0
        self._closed = False

    def start(
        self,
        kind: str,
        query: str,
        fetcher: Callable[[], Awaitable[Any]],
        *,
        user_id: str | None = None,
        collection_ids: Sequence[str] | None = None,
        limit: int | None = None,
    ) -> bool:
        """Launch a bounded, error-swallowing read-only background lookup task."""
        if kind not in READ_ONLY_KINDS:
            raise ValueError(f'Speculative lookups only allow read-only kinds {sorted(READ_ONLY_KINDS)}, got {kind!r}')
        if self._closed:
            return False
        norm = normalize_query(query)
        if not norm:
            return False
        key = (kind, norm)
        if key in self._seen_keys:
            return False
        self._seen_keys.add(key)

        async def _bounded() -> tuple[bool, Any]:
            try:
                value = await asyncio.wait_for(fetcher(), timeout=self.timeout)
                return True, value
            except asyncio.CancelledError:
                raise
            except TimeoutError:
                logger.debug('Speculative %s lookup timed out after %.2fs', kind, self.timeout)
                return False, None
            except Exception:
                logger.debug('Speculative %s lookup failed', kind, exc_info=True)
                return False, None

        task = asyncio.create_task(_bounded(), name=f'speculative:{kind}')
        task.add_done_callback(_consume_task_exception)
        cols = tuple(str(c) for c in collection_ids if c) if collection_ids is not None else None
        entry = _SpeculativeEntry(
            kind=kind,
            query=str(query),
            norm_query=norm,
            tokens=query_tokens(query),
            negated=has_negation(query),
            task=task,
            user_id=str(user_id) if user_id is not None else None,
            collection_ids=cols,
            limit=int(limit) if limit is not None else None,
        )
        self._entries.append(entry)
        self._started += 1
        return True

    def seed(
        self,
        kind: str,
        query: str,
        value: Any,
        *,
        user_id: str | None = None,
        collection_ids: Sequence[str] | None = None,
        limit: int | None = None,
    ) -> bool:
        """Seed an already-fetched read-only result (e.g. from voice warm handoff)."""
        if kind not in READ_ONLY_KINDS:
            raise ValueError(f'Speculative lookups only allow read-only kinds {sorted(READ_ONLY_KINDS)}, got {kind!r}')
        if self._closed:
            return False
        norm = normalize_query(query)
        if not norm:
            return False
        key = (kind, norm)
        if key in self._seen_keys:
            return False
        self._seen_keys.add(key)

        fut: asyncio.Future[tuple[bool, Any]] = asyncio.get_running_loop().create_future()
        fut.set_result((True, value))
        cols = tuple(str(c) for c in collection_ids if c) if collection_ids is not None else None
        entry = _SpeculativeEntry(
            kind=kind,
            query=str(query),
            norm_query=norm,
            tokens=query_tokens(query),
            negated=has_negation(query),
            task=fut,
            user_id=str(user_id) if user_id is not None else None,
            collection_ids=cols,
            limit=int(limit) if limit is not None else None,
        )
        self._entries.append(entry)
        self._started += 1
        return True

    def start_default_lookups(
        self,
        user_text: str,
        *,
        user_id: str | None = None,
        knowledge_user_id: str | None = None,
        agent: Any = None,
        memory_enabled: bool = False,
        knowledge_collection_ids: Sequence[str] = (),
        memory_limit: int = 10,
        knowledge_limit: int = DEFAULT_KNOWLEDGE_LIMIT,
    ) -> set[str]:
        """Gate ``user_text`` with ``should_speculate`` and launch eligible read-only lookups."""
        mem_uid = str(user_id) if user_id else ''
        kb_uid = str(knowledge_user_id) if knowledge_user_id is not None else mem_uid
        if self._closed or (not mem_uid and not kb_uid):
            return set()
        eligible = should_speculate(user_text)
        if not eligible:
            return set()

        started: set[str] = set()

        if KIND_MEMORY in eligible and memory_enabled and agent is not None and mem_uid:
            if self.start(
                KIND_MEMORY,
                user_text,
                lambda: readonly_memory_search(mem_uid, agent, user_text, k=memory_limit),
                user_id=mem_uid,
                limit=memory_limit,
            ):
                started.add(KIND_MEMORY)

        col_ids = tuple(str(c) for c in (knowledge_collection_ids or ()) if c)
        if KIND_KNOWLEDGE in eligible and col_ids and kb_uid:
            if self.start(
                KIND_KNOWLEDGE,
                user_text,
                lambda: readonly_knowledge_search(kb_uid, col_ids, user_text, limit=knowledge_limit),
                user_id=kb_uid,
                collection_ids=col_ids,
                limit=knowledge_limit,
            ):
                started.add(KIND_KNOWLEDGE)

        return started

    def _find_match(
        self,
        kind: str,
        query: str,
        *,
        user_id: str | None = None,
        collection_ids: Sequence[str] | None = None,
    ) -> _SpeculativeEntry | None:
        if kind not in READ_ONLY_KINDS:
            return None
        q_norm = normalize_query(query)
        if not q_norm:
            return None
        q_tokens = query_tokens(query)
        q_negated = has_negation(query)
        req_uid = str(user_id) if user_id is not None else None
        req_cols = frozenset(str(c) for c in collection_ids if c) if collection_ids is not None else None

        best: _SpeculativeEntry | None = None
        best_score = -1.0
        for entry in self._entries:
            if entry.kind != kind or entry.consumed or entry.cancelled or entry.discarded:
                continue
            if entry.user_id is not None and req_uid is not None and entry.user_id != req_uid:
                continue
            if entry.collection_ids is not None and req_cols is not None and frozenset(entry.collection_ids) != req_cols:
                continue
            if entry.negated != q_negated:
                continue
            if entry.norm_query == q_norm:
                score = 1.0
            else:
                if not q_tokens or not entry.tokens:
                    continue
                if not (q_tokens <= entry.tokens):
                    continue
                union = entry.tokens | q_tokens
                score = (len(entry.tokens & q_tokens) / len(union)) if union else 0.0
            if score >= self.min_overlap and score > best_score:
                best = entry
                best_score = score
        return best

    async def consume(
        self,
        kind: str,
        query: str,
        *,
        user_id: str | None = None,
        collection_ids: Sequence[str] | None = None,
        limit: int | None = None,
    ) -> Any | None:
        """Return single-use in-flight/cached result on verified scope, polarity, subset, and Jaccard match.

        Counts a hit when a valid result is returned; otherwise returns ``None``.
        """
        entry = self._find_match(kind, query, user_id=user_id, collection_ids=collection_ids)
        if entry is None:
            return None
        entry.consumed = True
        try:
            ok, value = await entry.task
        except asyncio.CancelledError:
            if entry.task.cancelled():
                return None
            raise
        except Exception:
            logger.debug('Speculative %s consume failed', kind, exc_info=True)
            return None
        if not ok or value is None:
            return None
        if (
            limit is not None
            and entry.limit is not None
            and int(limit) > entry.limit
            and isinstance(value, list)
            and len(value) >= entry.limit
        ):
            return None
        self._hits += 1
        return value

    def invalidate(self, kind: str | None = None) -> int:
        """Invalidate unconsumed entries (all kinds or a single ``kind``) and cancel in-flight tasks."""
        if kind is not None and kind not in READ_ONLY_KINDS:
            return 0
        invalidated = 0
        for entry in self._entries:
            if kind is not None and entry.kind != kind:
                continue
            if entry.consumed or entry.cancelled or entry.discarded:
                continue
            if not entry.task.done():
                entry.cancelled = True
                entry.task.cancel()
                self._cancelled += 1
            else:
                entry.discarded = True
            self._seen_keys.discard((entry.kind, entry.norm_query))
            invalidated += 1
        return invalidated

    def stats(self) -> dict[str, int]:
        """Return a snapshot of ``{started, hits, cancelled}`` counters."""
        return {
            'started': self._started,
            'hits': self._hits,
            'cancelled': self._cancelled,
        }

    async def cancel_all(self) -> dict[str, int]:
        """Cancel all unconsumed background tasks cleanly and return ``{started, hits, cancelled}``.

        Idempotent: calling again after cleanup returns the final stats without
        double-counting cancellations.
        """
        self._closed = True
        to_await: list[asyncio.Future[Any]] = []
        for entry in self._entries:
            if entry.cancelled:
                if not entry.task.done():
                    to_await.append(entry.task)
                continue
            if entry.consumed or entry.discarded:
                continue
            if not entry.task.done():
                entry.cancelled = True
                entry.task.cancel()
                self._cancelled += 1
                to_await.append(entry.task)
            else:
                entry.discarded = True
        if to_await:
            await asyncio.gather(*to_await, return_exceptions=True)
        return self.stats()


active_speculative_cache: ContextVar[SpeculativeLookupCache | None] = ContextVar(
    'active_speculative_cache', default=None,
)


async def consume_active(
    kind: str,
    query: str,
    *,
    user_id: str | None = None,
    collection_ids: Sequence[str] | None = None,
    limit: int | None = None,
) -> Any | None:
    """Convenience helper for tools to consume from the active turn's cache."""
    cache = active_speculative_cache.get()
    if cache is None:
        return None
    return await cache.consume(
        kind,
        query,
        user_id=user_id,
        collection_ids=collection_ids,
        limit=limit,
    )


def invalidate_active(kind: str | None = None) -> int:
    """Invalidate unconsumed speculative entries on the active turn's cache."""
    cache = active_speculative_cache.get()
    if cache is None:
        return 0
    return cache.invalidate(kind=kind)


# ------------------------------------------------------------ voice warm handoff

_voice_warm: OrderedDict[tuple[str, str], tuple[float, str, dict[str, Any]]] = OrderedDict()


def _prune_voice_warm(now: float) -> None:
    expired = [key for key, (expires_at, _q, _w) in _voice_warm.items() if expires_at <= now]
    for key in expired:
        _voice_warm.pop(key, None)


def stash_voice_warm(
    user_key: str,
    session_id: str,
    warm: dict[str, Any],
    *,
    query: str = '',
    ttl_s: float = VOICE_WARM_DEFAULT_TTL_S,
) -> None:
    """Stash bounded, short-TTL read-only voice pre-fetch results for the next turn."""
    uk = str(user_key or '').strip()
    sid = str(session_id or '').strip()
    if not uk or not sid or not isinstance(warm, dict) or not warm:
        return
    ttl = float(ttl_s)
    key = (uk, sid)
    if ttl <= 0:
        _voice_warm.pop(key, None)
        return
    now = time.monotonic()
    _prune_voice_warm(now)
    _voice_warm[key] = (now + ttl, str(query or '').strip(), dict(warm))
    _voice_warm.move_to_end(key)
    while len(_voice_warm) > VOICE_WARM_MAX_ENTRIES:
        _voice_warm.popitem(last=False)


def pop_voice_warm(user_key: str, session_id: str) -> tuple[str, dict[str, Any]] | None:
    """Pop and return ``(query, warm)`` for ``(user_key, session_id)`` if fresh, else ``None``."""
    uk = str(user_key or '').strip()
    sid = str(session_id or '').strip()
    if not uk or not sid:
        return None
    now = time.monotonic()
    _prune_voice_warm(now)
    entry = _voice_warm.pop((uk, sid), None)
    if entry is None:
        return None
    _expires_at, query, warm = entry
    return query, warm
