"""Session history compaction: durable ready summaries, prompt-cache awareness,
and background summarization (including isolated CLI fallback).

Background compaction runs after a chat turn finishes (``compact_later``) so
the turn never stalls on "Still working…", persists the finished summary in
``ReadyCompaction`` across engine restarts, and folds it in at the start of a
subsequent turn (``take_compaction``).

Prompt-cache-aware deferral keeps active turns hitting a warm provider prefix
cache instead of busting it right at 70% context: while a ready summary exists
and the session is within the provider's cache TTL AND below the hard context
ceiling (``COMPACT_HARD_THRESHOLD``), folding waits until either the cache TTL
expires or context reaches hard pressure.
"""
from __future__ import annotations

import asyncio
import contextvars
import hashlib
import json
import logging
import time
from datetime import UTC, datetime
from typing import Any

from pydantic import field_validator

from cognitrix.app_settings import get as app_setting
from cognitrix.db import Model

logger = logging.getLogger('cognitrix.log')

# Compaction: when the stored history estimate crosses this fraction of the
# model's usable window, fold the oldest turns into a summary message.
COMPACT_THRESHOLD = 0.7
# Hard ceiling: once context reaches this fraction of the usable window, fold
# a ready summary immediately even if the provider prompt cache is still warm.
COMPACT_HARD_THRESHOLD = 0.90
# Never fold the most recent turns — they are the working context.
COMPACT_KEEP_TURNS = 4
# The end-of-turn summary runs after the turn (compact_later): its longest
# wait, and how long a failed one waits before it is tried again.
COMPACT_TIMEOUT_S = 300.0
COMPACT_RETRY_AFTER_S = 600.0
MAX_READY_COMPACTIONS = 200

# Compaction inside a turn: once a long tool loop's own messages pass this
# fraction of the usable window, its older rounds are folded into a progress
# summary. The newest rounds stay whole: they are what the model works from.
TURN_COMPACT_THRESHOLD = 0.6
TURN_KEEP_ROUNDS = 4
# In the 400k mode, a running turn is only folded when its older rounds hold
# at least this share of the trigger, so a chat whose earlier turns already
# fill most of the window doesn't summarize one tool round at a time.
TURN_MIN_FOLD_SHARE = 0.05

# Provider prompt-cache TTL defaults (seconds).
ANTHROPIC_CACHE_TTL_S = 300.0
ANTHROPIC_EXTENDED_CACHE_TTL_S = 3600.0
OPENAI_CACHE_TTL_S = 300.0
OPENAI_EXTENDED_CACHE_TTL_S = 86400.0
GOOGLE_CACHE_TTL_S = 300.0

_PROGRESS_SUMMARY_PROMPT = (
    'You compact the working memory of an AI agent that is in the middle of a '
    'long task. Write a progress summary the agent can continue from without '
    'its earlier tool results. Keep every fact, number, value, name, file '
    'path, URL and ID it found that may matter for the request, what it has '
    'done (tools called and their outcomes, errors included) and what is left '
    'to do. Be complete about data and brief about everything else. Output '
    'only the summary.'
)

_COMPACTING: dict[str, asyncio.Task] = {}
_READY_COMPACTIONS: dict[str, tuple[int, str, str]] = {}
_COMPACT_FAILED_AT: dict[str, float] = {}
# Usage of background summaries, by chat: added to the chat's totals by its next turn.
_SIDE_USAGE: dict[str, list[tuple[dict[str, Any], str, str]]] = {}
# In-memory fallback for last model turn completion time (UTC epoch seconds).
_LAST_MODEL_TURN_AT: dict[str, float] = {}
# Per-session invalidation counter so an in-flight summary never resurrects a cleared/deleted chat.
_INVALIDATION_GEN: dict[str, int] = {}
# Fingerprints folded in memory whose DB row is intentionally retained until
# Session.save() persists the folded chat (and index.record() cleans it up).
_APPLIED_COMPACTIONS: dict[str, str] = {}
_DELETE_TASKS: set[asyncio.Task] = set()
_TABLE_ENSURED_FOR: int | None = None


class ReadyCompaction(Model):
    """Persisted background history summary waiting to fold into a session.

    Keyed by ``session_id`` (at most one active row per session). Mirrors the
    in-memory ``_READY_COMPACTIONS`` cache so finished background summaries
    survive restarts.
    """

    session_id: str
    fold_count: int = 0
    fingerprint: str = ''
    summary: str = ''
    side_usage: list[dict[str, Any]] | None = None

    @field_validator('session_id', 'fingerprint', 'summary', mode='before')
    @classmethod
    def _text(cls, value: Any) -> str:
        return '' if value is None else str(value)

    @field_validator('fold_count', mode='before')
    @classmethod
    def _int_val(cls, value: Any) -> int:
        try:
            return int(value or 0)
        except (TypeError, ValueError):
            return 0

    @field_validator('side_usage', mode='before')
    @classmethod
    def _usage_val(cls, value: Any) -> list[dict[str, Any]] | None:
        if isinstance(value, str):
            try:
                value = json.loads(value)
            except ValueError:
                return None
        return value if isinstance(value, list) else None


MODELS = (ReadyCompaction,)


def _history_fingerprint(entries: list[Any]) -> str:
    return hashlib.sha256(json.dumps(entries, sort_keys=True, default=str).encode('utf-8')).hexdigest()


def _has_compact_window(llm: Any) -> bool:
    """True when the model compacts before its context window fills (400k mode)."""
    return llm.get_compact_window() < llm.get_context_window()


def _compact_trigger(llm: Any, fraction: float) -> float:
    """Estimated tokens past which history (or the running turn) is compacted.

    Normally ``fraction`` of the usable window (context window less the
    output reserve). When the model has a smaller compaction window than its
    context window (Anthropic's 1M models compact at 400k), the chat is
    compacted once it fills that window, less the same output reserve, so
    it never waits for the larger fraction of 1M. The reserve is the output
    limit the request really asks for (output_token_limit), not the saved
    default.
    """
    from cognitrix.providers.base import output_token_limit

    reserve = output_token_limit(llm) + 2000
    budget = max(2000, llm.get_context_window() - reserve)
    trigger = budget * fraction
    if _has_compact_window(llm):
        trigger = min(trigger, max(2000, llm.get_compact_window() - reserve))
    return trigger


def _compact_hard_limit(llm: Any) -> float:
    """Token count past which a ready compaction folds even with a warm cache."""
    from cognitrix.providers.base import output_token_limit

    reserve = output_token_limit(llm) + 2000
    usable = max(2000, llm.get_context_window() - reserve)
    hard = usable * COMPACT_HARD_THRESHOLD
    if _has_compact_window(llm):
        # 400k-mode models trigger background compaction at (compact_window - reserve).
        # Never let warm-cache deferral exceed the compact_window cap itself or
        # the 90% usable model ceiling.
        compact_hard = max(2000, float(llm.get_compact_window()))
        hard = min(hard, compact_hard)
    return hard


def _prompt_history_tokens(chat: list[dict[str, Any]]) -> int:
    """Estimated size of the history the next request carries.

    Folded messages are left out and past turns are slimmed the way the
    prompt builder sends them (shape_history), so tool results that were
    already summarized or shortened don't count again.
    """
    from cognitrix.sessions.context import shape_history
    from cognitrix.utils.tokens import estimate_tokens

    return estimate_tokens(shape_history(chat, 10**9))


# --- DB persistence helpers --------------------------------------------------


async def _ensure_table() -> bool:
    """True when the database is initialized and ``ReadyCompaction`` is ready."""
    global _TABLE_ENSURED_FOR
    from odbms import DBMS

    db = getattr(DBMS, 'Database', None)
    if db is None:
        return False
    db_id = id(db)
    if _TABLE_ENSURED_FOR == db_id:
        return True
    try:
        await ReadyCompaction.create_table_async()
        _TABLE_ENSURED_FOR = db_id
        return True
    except Exception:
        logger.debug('Could not ensure ReadyCompaction table', exc_info=True)
        return False


def _store_memory(session_id: str, fold_count: int, fingerprint: str, summary: str) -> None:
    _READY_COMPACTIONS.pop(session_id, None)
    _READY_COMPACTIONS[session_id] = (fold_count, fingerprint, summary)
    while len(_READY_COMPACTIONS) > MAX_READY_COMPACTIONS:
        _READY_COMPACTIONS.pop(next(iter(_READY_COMPACTIONS)))


def _mark_applied(session_id: str, fingerprint: str) -> None:
    _APPLIED_COMPACTIONS.pop(session_id, None)
    _APPLIED_COMPACTIONS[session_id] = fingerprint
    while len(_APPLIED_COMPACTIONS) > MAX_READY_COMPACTIONS:
        _APPLIED_COMPACTIONS.pop(next(iter(_APPLIED_COMPACTIONS)))


def _serialize_side_usage(
    entries: list[tuple[dict[str, Any], str, str]] | None,
) -> list[dict[str, Any]] | None:
    if not entries:
        return None
    out: list[dict[str, Any]] = []
    for counts, provider, model in entries:
        if isinstance(counts, dict):
            out.append({
                'counts': dict(counts),
                'provider': str(provider or ''),
                'model': str(model or ''),
            })
    return out or None


def _restore_side_usage(session_id: str, stored: list[dict[str, Any]] | None) -> None:
    if not stored:
        return
    bucket = _SIDE_USAGE.setdefault(session_id, [])
    for entry in stored:
        if not isinstance(entry, dict):
            continue
        counts = entry.get('counts')
        if isinstance(counts, dict):
            bucket.append((dict(counts), str(entry.get('provider') or ''), str(entry.get('model') or '')))


async def persist_ready_compaction(
    session_id: str,
    fold_count: int,
    fingerprint: str,
    summary: str,
    side_usage: list[tuple[dict[str, Any], str, str]] | None = None,
) -> None:
    """Update the in-memory cache and persist the ready compaction durably."""
    if not session_id:
        return
    _APPLIED_COMPACTIONS.pop(session_id, None)
    _store_memory(session_id, fold_count, fingerprint, summary)
    if not await _ensure_table():
        return
    payload_usage = _serialize_side_usage(side_usage)
    try:
        rows = list(await ReadyCompaction.find({'session_id': session_id}))
        if not rows:
            await ReadyCompaction(
                session_id=session_id,
                fold_count=fold_count,
                fingerprint=fingerprint,
                summary=summary,
                side_usage=payload_usage,
            ).save()
        else:
            primary = rows[0]
            await ReadyCompaction.update_one(
                {'id': primary.id},
                {
                    'fold_count': fold_count,
                    'fingerprint': fingerprint,
                    'summary': summary,
                    'side_usage': payload_usage,
                },
            )
            for extra in rows[1:]:
                if getattr(extra, 'id', None):
                    await ReadyCompaction.delete_many({'id': extra.id})
    except Exception:
        logger.debug('Could not persist ReadyCompaction for %s', session_id, exc_info=True)


async def load_ready_compaction(session_id: str) -> ReadyCompaction | None:
    """Load a persisted ready compaction for ``session_id``, or None."""
    if not session_id or not await _ensure_table():
        return None
    try:
        rows = list(await ReadyCompaction.find({'session_id': session_id}))
        if not rows:
            return None
        return rows[-1]
    except Exception:
        logger.debug('Could not load ReadyCompaction for %s', session_id, exc_info=True)
        return None


async def delete_ready_compaction(session_id: str) -> None:
    """Delete any persisted ready compaction rows for ``session_id``."""
    if not session_id or not await _ensure_table():
        return
    try:
        await ReadyCompaction.delete_many({'session_id': session_id})
    except Exception:
        logger.debug('Could not delete ReadyCompaction for %s', session_id, exc_info=True)


async def clear_ready_side_usage(session_id: str) -> None:
    """Clear stored side_usage once drained into the session on a deferred turn."""
    if not session_id or not await _ensure_table():
        return
    try:
        rows = list(await ReadyCompaction.find({'session_id': session_id}))
        for row in rows:
            if row.side_usage is not None and getattr(row, 'id', None):
                await ReadyCompaction.update_one({'id': row.id}, {'side_usage': None})
    except Exception:
        logger.debug('Could not clear side_usage on ReadyCompaction for %s', session_id, exc_info=True)


def _schedule_delete(session_id: str) -> None:
    if not session_id:
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    task = loop.create_task(delete_ready_compaction(session_id))
    _DELETE_TASKS.add(task)
    task.add_done_callback(_DELETE_TASKS.discard)


async def invalidate_compaction(session_id: str) -> None:
    """Cancel in-flight work and drop in-memory + persisted compaction state."""
    key = str(session_id or '')
    if not key:
        return
    _INVALIDATION_GEN[key] = _INVALIDATION_GEN.get(key, 0) + 1
    task = _COMPACTING.pop(key, None)
    if task is not None and not task.done():
        task.cancel()
    _READY_COMPACTIONS.pop(key, None)
    _APPLIED_COMPACTIONS.pop(key, None)
    _SIDE_USAGE.pop(key, None)
    _COMPACT_FAILED_AT.pop(key, None)
    _LAST_MODEL_TURN_AT.pop(key, None)
    await delete_ready_compaction(key)


async def reconcile_saved_compaction(session: Any) -> None:
    """Drop a persisted ``ReadyCompaction`` once ``session.save()`` writes a
    history whose prefix no longer matches its fingerprint (e.g. after a fold
    was checkpointed or earlier turns were edited). Leaves still-matching
    warm-cache-deferred rows untouched."""
    key = str(getattr(session, 'id', '') or '')
    if not key:
        return
    chat = list(getattr(session, 'chat', None) or [])
    if not chat:
        await invalidate_compaction(key)
        return

    mem = _READY_COMPACTIONS.get(key)
    if mem is not None:
        fold_count, fingerprint, _summary = mem
        if _fingerprint_matches(chat, fold_count, fingerprint):
            return
        _READY_COMPACTIONS.pop(key, None)
        _APPLIED_COMPACTIONS.pop(key, None)
        await delete_ready_compaction(key)
        return

    persisted = await load_ready_compaction(key)
    if persisted is None:
        _APPLIED_COMPACTIONS.pop(key, None)
        return
    if not _fingerprint_matches(chat, persisted.fold_count, persisted.fingerprint):
        _APPLIED_COMPACTIONS.pop(key, None)
        await delete_ready_compaction(key)
    elif key not in _READY_COMPACTIONS:
        _APPLIED_COMPACTIONS.pop(key, None)


# --- Prompt-cache awareness --------------------------------------------------


def _parse_ttl_spec(value: Any) -> float | None:
    if value is None or value == '':
        return None
    if isinstance(value, (int, float)):
        return max(0.0, float(value))
    text = str(value).strip().lower()
    if not text:
        return None
    if text in ('off', 'none', 'false', 'disabled'):
        return 0.0
    if text in ('extended', '1h', '60m'):
        return ANTHROPIC_EXTENDED_CACHE_TTL_S
    if text in ('5m', 'ephemeral', 'in_memory'):
        return ANTHROPIC_CACHE_TTL_S
    if text == '24h':
        return OPENAI_EXTENDED_CACHE_TTL_S
    try:
        if text.endswith('h'):
            return max(0.0, float(text[:-1]) * 3600.0)
        if text.endswith('m'):
            return max(0.0, float(text[:-1]) * 60.0)
        if text.endswith('s'):
            return max(0.0, float(text[:-1]))
        return max(0.0, float(text))
    except ValueError:
        return None


def _anthropic_configured_ttl() -> float:
    raw = str(app_setting('COGNITRIX_ANTHROPIC_CACHE_TTL', '') or '').strip().lower()
    parsed = _parse_ttl_spec(raw)
    if parsed is not None:
        return parsed
    return ANTHROPIC_CACHE_TTL_S


def provider_cache_ttl(llm: Any) -> float:
    """Estimated prompt-cache TTL in seconds for ``llm``, or 0 when uncached."""
    if llm is None:
        return 0.0

    override = _parse_ttl_spec(app_setting('COGNITRIX_PROMPT_CACHE_TTL_S', ''))
    if override is not None:
        return override

    extra = getattr(llm, 'extra_body', None)
    if isinstance(extra, dict):
        cc = extra.get('cache_control')
        if isinstance(cc, dict) and cc.get('ttl') is not None:
            parsed = _parse_ttl_spec(cc.get('ttl'))
            if parsed is not None:
                return parsed
        if extra.get('prompt_cache_retention') is not None:
            parsed = _parse_ttl_spec(extra.get('prompt_cache_retention'))
            if parsed is not None:
                return parsed
        if extra.get('prompt_cache_ttl') is not None:
            parsed = _parse_ttl_spec(extra.get('prompt_cache_ttl'))
            if parsed is not None:
                return parsed

    provider = str(getattr(llm, 'provider', '') or '').strip().lower()
    model = str(getattr(llm, 'model', '') or '').strip().lower()

    if provider == 'anthropic':
        from cognitrix.providers import anthropic_native

        return float(anthropic_native.cache_ttl_seconds(llm))
    if provider == 'claude-code':
        return _anthropic_configured_ttl()
    if provider in ('openai', 'chatgpt', 'codex'):
        return OPENAI_CACHE_TTL_S
    from cognitrix.providers.base import is_gemini_provider

    if is_gemini_provider(provider, model) or provider == 'antigravity-cli':
        return GOOGLE_CACHE_TTL_S
    if provider in ('openrouter', 'opencode'):
        vendor = model.partition('/')[0] if '/' in model else ''
        if vendor == 'anthropic':
            return _anthropic_configured_ttl()
        if vendor == 'openai':
            return OPENAI_CACHE_TTL_S
        if vendor in ('google', 'gemini'):
            return GOOGLE_CACHE_TTL_S
        return 0.0
    return 0.0


def _parse_timestamp(value: Any) -> float | None:
    if value is None or value == '':
        return None
    if isinstance(value, (int, float)):
        return float(value) if value > 0 else None
    if isinstance(value, datetime):
        dt = value if value.tzinfo is not None else value.replace(tzinfo=UTC)
        return dt.timestamp()
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if text.endswith('Z'):
            text = text[:-1] + '+00:00'
        try:
            dt = datetime.fromisoformat(text)
        except ValueError:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.timestamp()
    return None


def note_model_turn(session_id: str, at: float | None = None) -> None:
    """Record when a session's last model turn completed (UTC epoch seconds)."""
    if session_id:
        _LAST_MODEL_TURN_AT[str(session_id)] = float(time.time() if at is None else at)


def last_model_turn_at(session: Any) -> float | None:
    """UTC epoch seconds when ``session`` last finished a model turn, or None."""
    for entry in reversed(getattr(session, 'chat', None) or []):
        if isinstance(entry, dict) and entry.get('type') == 'turn_timing':
            parsed = _parse_timestamp(entry.get('at'))
            if parsed is not None:
                return parsed

    key = str(getattr(session, 'id', '') or '')
    if key and key in _LAST_MODEL_TURN_AT:
        return _LAST_MODEL_TURN_AT[key]

    token_usage = getattr(session, 'token_usage', None)
    if isinstance(token_usage, dict):
        last_turn = token_usage.get('last_turn')
        # Only fall back to token_usage.last_turn when it actually holds a
        # completed call (Session.__call__ resets last_turn.models={} before
        # take_compaction runs, so an empty dict is the current turn).
        if isinstance(last_turn, dict) and last_turn.get('models'):
            parsed = _parse_timestamp(last_turn.get('finished') or last_turn.get('started'))
            if parsed is not None:
                return parsed
    return None


def _resolve_turn_llm(session: Any, agent: Any = None, llm: Any = None) -> Any:
    if llm is not None:
        return llm
    if agent is None:
        return None
    from cognitrix.providers import chat_model as _chat_model
    from cognitrix.providers.base import (
        build_turn_llm,
        effective_turn_llm,
        turn_llm_override,
        turn_pinned_backup_llm,
    )

    base_llm = getattr(agent, 'llm', None)
    if base_llm is None:
        return None
    base_id = getattr(base_llm, 'id', None)
    pinned = turn_pinned_backup_llm.get()
    if base_id is not None and pinned is not None and pinned[0] == base_id:
        return pinned[1]
    override = turn_llm_override.get()
    if override is not None and override[0] == base_id:
        return override[1]
    try:
        want = _chat_model.stored(session, agent)
        if want:
            own = (str(getattr(base_llm, 'provider', '') or '').lower(),
                   str(getattr(base_llm, 'model', '') or ''))
            if (want['provider'], want['model']) != own:
                return build_turn_llm(base_llm, want['provider'], want['model'])
    except Exception:
        logger.debug('Could not resolve stored chat_model for compaction', exc_info=True)
    return effective_turn_llm(base_llm)


def _normalize_model_id(provider: str, model: str) -> str:
    text = str(model or '').strip().lower()
    if not text:
        return ''
    if provider == 'anthropic':
        from cognitrix.providers.anthropic_native import api_model_id

        return api_model_id(text)
    return text


def _model_switched_since_last_turn(session: Any, llm: Any) -> bool:
    """True when the previous turn ran on a different provider or model."""
    token_usage = getattr(session, 'token_usage', None)
    if not isinstance(token_usage, dict):
        return False
    ctx = token_usage.get('context')
    if not isinstance(ctx, dict):
        return False
    prev_provider = str(ctx.get('provider') or '').strip().lower()
    cur_provider = str(getattr(llm, 'provider', '') or '').strip().lower()
    if not prev_provider or not cur_provider:
        return False
    if prev_provider != cur_provider:
        return True
    prev_model = _normalize_model_id(prev_provider, str(ctx.get('model') or ''))
    cur_model = _normalize_model_id(cur_provider, str(getattr(llm, 'model', '') or ''))
    if prev_model and cur_model and prev_model != cur_model:
        return True
    return False


def _current_context_tokens(session: Any, llm: Any) -> int:
    estimated = _prompt_history_tokens(list(getattr(session, 'chat', None) or []))
    token_usage = getattr(session, 'token_usage', None)
    if isinstance(token_usage, dict) and not _model_switched_since_last_turn(session, llm):
        ctx = token_usage.get('context')
        if isinstance(ctx, dict) and not ctx.get('unknown'):
            try:
                reported = int(ctx.get('tokens') or 0)
            except (TypeError, ValueError):
                reported = 0
            if reported > estimated:
                return reported
    return estimated


def should_defer_compaction(session: Any, llm: Any, *, now: float | None = None) -> bool:
    """True when folding now would bust a still-warm prompt cache without hard pressure.

    Defers only when ALL hold:
    - ``llm`` has a positive prompt-cache TTL
    - the provider/model has not changed since the previous turn
    - the session's last model turn finished within ``ttl`` seconds
    - the current context size is strictly below ``_compact_hard_limit(llm)``
    """
    if llm is None:
        return False
    ttl = provider_cache_ttl(llm)
    if ttl <= 0:
        return False
    if _model_switched_since_last_turn(session, llm):
        return False
    last_at = last_model_turn_at(session)
    if last_at is None:
        return False
    current_time = float(time.time() if now is None else now)
    idle = current_time - last_at
    if idle < -60.0:
        return False
    idle = max(0.0, idle)
    if idle >= ttl:
        return False
    tokens = _current_context_tokens(session, llm)
    hard_limit = _compact_hard_limit(llm)
    if tokens >= hard_limit:
        return False
    return True


# --- Compaction planning, execution and folding ------------------------------


def compaction_plan(session: Any, agent: Any) -> tuple[Any, int, list[dict[str, Any]]] | None:
    """What end-of-turn compaction would fold, or None when history is
    still under the budget: (llm, how many entries, summarizer prompt)."""
    from cognitrix.providers.base import effective_turn_llm
    from cognitrix.sessions.context import partition_turns

    # The model picked in the chat window, when there is one: it is what
    # the next request goes to, so its window decides.
    llm = effective_turn_llm(agent.llm)
    chat = list(getattr(session, 'chat', None) or [])
    if _prompt_history_tokens(chat) <= _compact_trigger(llm, COMPACT_THRESHOLD):
        return None

    turns = partition_turns(chat)
    if len(turns) <= COMPACT_KEEP_TURNS:
        return None
    fold_turns = turns[:-COMPACT_KEEP_TURNS]
    fold_count = sum(len(turn) for turn in fold_turns)

    lines = []
    for turn in fold_turns:
        for m in turn:
            if m.get('type') == 'turn_timing':
                continue
            content = str(m.get('content') or '')[:1000]
            if m.get('tool_calls'):
                content += ' ' + ', '.join(
                    f"[called {tc.get('name')}]" for tc in m['tool_calls']
                )
            if content.strip():
                lines.append(f"{m.get('role', '')}: {content}")
    convo = '\n'.join(lines)[:60000]

    prompt = [
        {'role': 'system', 'content': (
            'You compress conversation history. Write a concise summary that '
            'preserves facts, decisions, names, file paths, numbers, and '
            'unresolved tasks. Output only the summary.'
        )},
        {'role': 'user', 'content': f"Summarize this conversation history:\n\n{convo}"},
    ]
    return llm, fold_count, prompt


async def summarize_history(llm: Any, prompt: list[dict[str, Any]]) -> str:
    from cognitrix.providers import harness, side
    from cognitrix.usage import chat as chat_usage

    if llm is None:
        return ''

    if harness.is_harness(getattr(llm, 'provider', '')) and not getattr(llm, 'is_headless_harness', False):
        target, mode, why = side.background_compaction_target(llm)
        if mode == 'api' and target is not None:
            with chat_usage.side_call():
                resp = await target(prompt, stream=False)
            if resp and not getattr(resp, 'error', None):
                text = (resp.llm_response or '').strip()
                if text:
                    return text
            ok, _cli_why = harness.can_background_summarize(getattr(llm, 'provider', ''))
            if ok:
                headless = side.HeadlessHarnessLLM(
                    getattr(llm, 'provider', ''),
                    tier='fast',
                    strict_tool_free=True,
                    timeout=COMPACT_TIMEOUT_S,
                    guard=harness._DEFAULT_BACKGROUND_SUMMARY_GUARD,
                    reject_on_error=False,
                )
                with chat_usage.side_call():
                    resp = await headless(prompt, stream=False)
                if resp and not getattr(resp, 'error', None):
                    return (resp.llm_response or '').strip()
            return ''
        if mode == 'cli' and target is not None:
            headless = side.HeadlessHarnessLLM(
                getattr(target, 'provider', ''),
                tier='fast',
                strict_tool_free=True,
                timeout=COMPACT_TIMEOUT_S,
                guard=harness._DEFAULT_BACKGROUND_SUMMARY_GUARD,
                reject_on_error=False,
            )
            with chat_usage.side_call():
                resp = await headless(prompt, stream=False)
            if resp and not getattr(resp, 'error', None):
                return (resp.llm_response or '').strip()
            return ''
        fallback, fb_why = side.background_llm(llm, tier='fast', strict_tool_free=True)
        if fallback is not None:
            with chat_usage.side_call():
                resp = await fallback(prompt, stream=False)
            if resp and not getattr(resp, 'error', None):
                return (resp.llm_response or '').strip()
            return ''
        logger.warning("Compaction skipped: %s", why or fb_why)
        return ''

    with chat_usage.side_call():
        resp = await llm(prompt, stream=False)
    if resp and not getattr(resp, 'error', None):
        return (resp.llm_response or '').strip()
    return ''


def _summary_entry(summary: str) -> dict[str, Any]:
    return {
        'role': 'user',
        'type': 'summary',
        'content': f"[Summary of the earlier conversation]\n{summary}",
    }


def _fingerprint_matches(chat: list[dict[str, Any]], fold_count: int, fingerprint: str) -> bool:
    return fold_count > 0 and len(chat) >= fold_count and _history_fingerprint(chat[:fold_count]) == fingerprint


def _ready_still_effective(
    chat: list[dict[str, Any]],
    llm: Any,
    fold_count: int,
    fingerprint: str,
    summary: str,
) -> bool:
    """True when an already-prepared summary still matches and keeps folded
    history at or below the soft trigger (avoids re-summarizing on every
    cache-deferred turn)."""
    if not summary or not _fingerprint_matches(chat, fold_count, fingerprint):
        return False
    projected = [_summary_entry(summary), *chat[fold_count:]]
    return _prompt_history_tokens(projected) <= _compact_trigger(llm, COMPACT_THRESHOLD)


def fold_history(session: Any, fold_count: int, fingerprint: str, summary: str) -> bool:
    """Put ``summary`` in place of the first ``fold_count`` entries, if
    they are still the ones it summarizes (an edit or a regenerate since
    may have changed them: then nothing changes)."""
    chat = list(getattr(session, 'chat', None) or [])
    if not _fingerprint_matches(chat, fold_count, fingerprint):
        return False
    session.chat = [_summary_entry(summary)] + chat[fold_count:]
    return True


async def maybe_compact(session: Any, agent: Any) -> None:
    """Fold the oldest turns into a summary once history nears the budget.

    Runs at turn end only. Destroys nothing without a produced summary:
    if the summarizer errors or returns nothing, history is left as-is.
    The summary is stored as a user message (type 'summary') so every
    provider accepts it and the window shaper anchors on it.
    """
    plan = compaction_plan(session, agent)
    if plan is None:
        return
    llm, fold_count, prompt = plan
    fingerprint = _history_fingerprint(session.chat[:fold_count])
    summary = await summarize_history(llm, prompt)
    if not summary:
        logger.warning("Compaction skipped: summarizer returned no summary")
        return
    if fold_history(session, fold_count, fingerprint, summary):
        await session.save(bump_updated_at=False)
        logger.info("Compacted session history: folded %s entries into a summary", fold_count)


def compact_later(session: Any, agent: Any) -> None:
    """End-of-turn compaction without holding the turn open.

    The summary is written in the background once the turn is over, persisted
    to ``ReadyCompaction`` across restarts, and folded in when a later turn
    starts (``take_compaction``), respecting warm prompt-cache windows.
    """
    key = str(getattr(session, 'id', '') or '')
    if not key or key in _COMPACTING:
        return
    failed_at = _COMPACT_FAILED_AT.get(key)
    if failed_at is not None and time.monotonic() - failed_at < COMPACT_RETRY_AFTER_S:
        return
    try:
        plan = compaction_plan(session, agent)
    except Exception:
        logger.exception("Could not plan history compaction")
        return
    if plan is None:
        _READY_COMPACTIONS.pop(key, None)
        _schedule_delete(key)
        return
    llm, fold_count, prompt = plan
    chat_snapshot = list(getattr(session, 'chat', None) or [])
    fingerprint = _history_fingerprint(chat_snapshot[:fold_count])
    ready = _READY_COMPACTIONS.get(key)
    if ready is not None:
        if ready[0] == fold_count and ready[1] == fingerprint:
            return  # already written, waiting for the next turn
        if _ready_still_effective(chat_snapshot, llm, ready[0], ready[1], ready[2]):
            return  # deferred summary still covers history under budget

    from cognitrix import usage as usage_log

    owner = usage_log.current_owner()
    gen = _INVALIDATION_GEN.get(key, 0)
    local_usage: list[tuple[dict[str, Any], str, str]] = []

    def sink(counts: dict) -> None:
        try:
            provider, model = usage_log.current_model()
        except Exception:
            provider, model = '', ''
        item = (dict(counts), provider, model)
        local_usage.append(item)
        _SIDE_USAGE.setdefault(key, []).append(item)

    async def run() -> None:
        # A context of its own (see below): only who pays and where its
        # usage is counted come from the chat.
        if owner:
            usage_log.set_owner(owner.get('user_id'), owner.get('agent_id'))
        usage_log.set_sink(sink)

        # Cache miss (e.g. after a restart): reuse a valid persisted summary
        # instead of paying for a redundant summarization call.
        if key not in _READY_COMPACTIONS:
            persisted = await load_ready_compaction(key)
            if persisted is not None:
                if (
                    persisted.summary
                    and (
                        (persisted.fold_count == fold_count and persisted.fingerprint == fingerprint)
                        or _ready_still_effective(
                            chat_snapshot, llm, persisted.fold_count, persisted.fingerprint, persisted.summary
                        )
                    )
                ):
                    if _INVALIDATION_GEN.get(key, 0) == gen:
                        _store_memory(key, persisted.fold_count, persisted.fingerprint, persisted.summary)
                        if persisted.side_usage and key not in _SIDE_USAGE:
                            _restore_side_usage(key, persisted.side_usage)
                    return
                await delete_ready_compaction(key)

        summary = ''
        started = time.monotonic()
        try:
            from cognitrix.providers import harness
            from cognitrix.providers.side import background_compaction_target

            target, mode, why = background_compaction_target(llm)
            if mode == 'none' or target is None:
                logger.warning("Compaction skipped: %s", why)
            elif mode == 'cli':
                summary = await harness.background_summarize(target, prompt, timeout=COMPACT_TIMEOUT_S) or ''
            else:
                summary = await asyncio.wait_for(summarize_history(target, prompt), COMPACT_TIMEOUT_S)
                # If an API fallback failed for a CLI harness, fall back to the
                # isolated no-tools CLI summarizer within the remaining budget.
                if not summary and target is not llm:
                    remaining = COMPACT_TIMEOUT_S - (time.monotonic() - started)
                    ok, _cli_why = harness.can_background_summarize(getattr(llm, 'provider', ''))
                    if ok and remaining > 1.0:
                        logger.info(
                            "API compaction fallback returned no summary for %s; trying isolated CLI fallback",
                            getattr(llm, 'provider', ''),
                        )
                        summary = await harness.background_summarize(llm, prompt, timeout=remaining) or ''
        except asyncio.CancelledError:
            raise
        except TimeoutError:
            logger.warning("Compaction skipped: the summary took over %ss", COMPACT_TIMEOUT_S)
        except Exception:
            logger.exception("History compaction failed; keeping history as-is")
        if not summary:
            logger.warning("Compaction skipped: the summarizer returned no summary")
            _COMPACT_FAILED_AT[key] = time.monotonic()
            return
        if _INVALIDATION_GEN.get(key, 0) != gen:
            return
        _COMPACT_FAILED_AT.pop(key, None)
        await persist_ready_compaction(key, fold_count, fingerprint, summary, side_usage=local_usage)

    # A fresh context, not a copy of the turn's: the turn's live run,
    # output, tool and approval callbacks, CLI session and attachments
    # must not reach a call made after the turn ended.
    task = asyncio.get_running_loop().create_task(run(), context=contextvars.Context())
    _COMPACTING[key] = task
    task.add_done_callback(lambda t: _COMPACTING.pop(key, None) if _COMPACTING.get(key) is t else None)


async def take_compaction(
    session: Any,
    agent: Any = None,
    *,
    llm: Any = None,
    now: float | None = None,
) -> bool:
    """Fold in a summary written after an earlier turn, if there is one and
    the history it summarizes is unchanged.

    Loads from ``ReadyCompaction`` on in-memory cache miss (surviving restarts).
    Defers folding while the provider prompt cache is warm and context is below
    ``_compact_hard_limit(llm)``; folds immediately once the cache TTL expires
    or hard context pressure is reached. Always counts summary side-usage once.
    """
    key = str(getattr(session, 'id', '') or '')
    if not key:
        return False

    chat = list(getattr(session, 'chat', None) or [])
    ready = _READY_COMPACTIONS.get(key)
    loaded_from_db = False
    if ready is None:
        persisted = await load_ready_compaction(key)
        if persisted is not None and persisted.summary:
            if _APPLIED_COMPACTIONS.get(key) == persisted.fingerprint:
                if not _fingerprint_matches(chat, persisted.fold_count, persisted.fingerprint):
                    # Already folded in memory in this process and waiting for the
                    # first Session.save() checkpoint to persist the fold and prune
                    # the DB row: avoid double-applying or deleting the DB row.
                    return False
                # Reloaded unfolded chat after an in-process crash before the
                # first checkpoint: clear the stale applied marker and recover.
                _APPLIED_COMPACTIONS.pop(key, None)
            ready = (persisted.fold_count, persisted.fingerprint, persisted.summary)
            _store_memory(key, *ready)
            if persisted.side_usage and key not in _SIDE_USAGE:
                _restore_side_usage(key, persisted.side_usage)
            loaded_from_db = True
        elif persisted is not None:
            await delete_ready_compaction(key)

    from cognitrix.usage import chat as chat_usage

    drained = _SIDE_USAGE.pop(key, [])
    for counts, provider, model in drained:
        chat_usage.add_side(session, counts, provider, model)

    if ready is None:
        return False

    fold_count, fingerprint, summary = ready
    if not _fingerprint_matches(chat, fold_count, fingerprint):
        _READY_COMPACTIONS.pop(key, None)
        _APPLIED_COMPACTIONS.pop(key, None)
        await delete_ready_compaction(key)
        return False

    resolved_llm = _resolve_turn_llm(session, agent=agent, llm=llm)
    if should_defer_compaction(session, resolved_llm, now=now):
        if drained or loaded_from_db:
            await clear_ready_side_usage(key)
        logger.debug(
            "Deferring history compaction for session %s to preserve warm prompt cache",
            key,
        )
        return False

    before = len(chat)
    if not fold_history(session, fold_count, fingerprint, summary):
        _READY_COMPACTIONS.pop(key, None)
        return False
    # Clear the in-memory entry and record the applied fingerprint, but keep
    # the persisted ReadyCompaction row until Session.save() -> index.record()
    # writes the folded chat (so a crash before first checkpoint doesn't lose
    # the paid-for summary). Clear persisted side_usage so a post-crash retry
    # never double-counts usage.
    _READY_COMPACTIONS.pop(key, None)
    _mark_applied(key, fingerprint)
    if drained or loaded_from_db:
        await clear_ready_side_usage(key)

    # The running turn's run marks where saved history ends and this turn
    # begins (a page reopening the chat replays the turn on top of it).
    # Until this turn's first save the stored history is still unfolded,
    # so the run gives both boundaries and the start of the summary: the
    # page uses the one that matches the history it loaded.
    run = session._steering_run()
    if run is not None and int(run.history_len or 0) == before:
        run.history_fold = {'before': before, 'head': str(session.chat[0].get('content') or '')[:200]}
        run.history_len = len(session.chat)
    logger.info("Compacted session history: folded %s entries into a summary", fold_count)
    return True
