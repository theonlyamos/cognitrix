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
MIN_JACCARD_OVERLAP = 0.65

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
_WS_RE = re.compile(r'\s+')


def is_enabled() -> bool:
    """Return True when speculative read-only lookups are enabled in app settings."""
    raw = app_settings.get('COGNITRIX_SPECULATIVE_LOOKUPS', 'true')
    return str(raw if raw is not None else 'true').strip().lower() not in _DISABLED_VALUES


def normalize_query(text: str) -> str:
    """Casefold, strip punctuation, and collapse whitespace for query matching."""
    cleaned = _NON_WORD_RE.sub(' ', str(text or '').casefold()).replace('_', ' ')
    return _WS_RE.sub(' ', cleaned).strip()


def query_tokens(text: str) -> frozenset[str]:
    """Normalized word tokens for Jaccard overlap comparison."""
    norm = normalize_query(text)
    if not norm:
        return frozenset()
    return frozenset(norm.split())


def jaccard_overlap(query_a: str, query_b: str) -> float:
    """Jaccard similarity over normalized word tokens in [0.0, 1.0]."""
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
    limit: int = 5,
) -> list[dict[str, Any]]:
    """Strictly read-only knowledge-base search."""
    from cognitrix import knowledge

    ids = [str(c) for c in collection_ids if c]
    if not ids or not user_id or not str(query or '').strip():
        return []
    return await knowledge.search(str(user_id), ids, str(query), limit)


@dataclass
class _SpeculativeEntry:
    kind: str
    query: str
    norm_query: str
    tokens: frozenset[str]
    task: asyncio.Task[tuple[bool, Any]]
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
        entry = _SpeculativeEntry(
            kind=kind,
            query=str(query),
            norm_query=norm,
            tokens=frozenset(norm.split()),
            task=task,
        )
        self._entries.append(entry)
        self._started += 1
        return True

    def start_default_lookups(
        self,
        user_text: str,
        *,
        user_id: str | None = None,
        agent: Any = None,
        memory_enabled: bool = False,
        knowledge_collection_ids: Sequence[str] = (),
        memory_limit: int = 10,
        knowledge_limit: int = 5,
    ) -> set[str]:
        """Gate ``user_text`` with ``should_speculate`` and launch eligible read-only lookups."""
        if self._closed or not user_id:
            return set()
        eligible = should_speculate(user_text)
        if not eligible:
            return set()

        started: set[str] = set()
        uid = str(user_id)

        if KIND_MEMORY in eligible and memory_enabled and agent is not None:
            if self.start(
                KIND_MEMORY,
                user_text,
                lambda: readonly_memory_search(uid, agent, user_text, k=memory_limit),
            ):
                started.add(KIND_MEMORY)

        col_ids = [str(c) for c in (knowledge_collection_ids or ()) if c]
        if KIND_KNOWLEDGE in eligible and col_ids:
            if self.start(
                KIND_KNOWLEDGE,
                user_text,
                lambda: readonly_knowledge_search(uid, col_ids, user_text, limit=knowledge_limit),
            ):
                started.add(KIND_KNOWLEDGE)

        return started

    def _find_match(self, kind: str, query: str) -> _SpeculativeEntry | None:
        if kind not in READ_ONLY_KINDS:
            return None
        q_norm = normalize_query(query)
        if not q_norm:
            return None
        q_tokens = frozenset(q_norm.split())

        best: _SpeculativeEntry | None = None
        best_score = -1.0
        for entry in self._entries:
            if entry.kind != kind or entry.cancelled or entry.discarded:
                continue
            if entry.norm_query == q_norm:
                score = 1.0
            else:
                union = entry.tokens | q_tokens
                score = (len(entry.tokens & q_tokens) / len(union)) if union else 0.0
            if score >= self.min_overlap and score > best_score:
                best = entry
                best_score = score
        return best

    async def consume(self, kind: str, query: str) -> Any | None:
        """Return in-flight/cached result on exact normalized match or Jaccard >= 0.65.

        Counts a hit when a valid result is returned; otherwise returns ``None``.
        """
        entry = self._find_match(kind, query)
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
        self._hits += 1
        return value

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
        to_await: list[asyncio.Task[Any]] = []
        for entry in self._entries:
            if entry.consumed or entry.cancelled or entry.discarded:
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


async def consume_active(kind: str, query: str) -> Any | None:
    """Convenience helper for tools to consume from the active turn's cache."""
    cache = active_speculative_cache.get()
    if cache is None:
        return None
    return await cache.consume(kind, query)
