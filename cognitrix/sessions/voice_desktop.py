"""Voice-first desktop mode helpers: strict read-only speculative prep on partial
transcripts and rate-limited spoken action progress narration.

Used by :mod:`cognitrix.sessions.live_voice` when a live voice session starts
with ``desktop_mode=True``. Speculation is strictly read-only (``windows``,
``memory``, ``knowledge``) and never launches or queues any mutating action.
"""
from __future__ import annotations

import asyncio
import inspect
import logging
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from cognitrix.memory.speculative import jaccard_overlap, normalize_query

logger = logging.getLogger('cognitrix.log')

PREP_WINDOWS = 'windows'
PREP_MEMORY = 'memory'
PREP_KNOWLEDGE = 'knowledge'
READ_ONLY_PREP_KINDS: frozenset[str] = frozenset({PREP_WINDOWS, PREP_MEMORY, PREP_KNOWLEDGE})

MAX_CONCURRENT = 3
DEFAULT_DEBOUNCE_MS = 250
DEFAULT_CONSUME_TIMEOUT_S = 0.5
DEFAULT_MIN_OVERLAP = 0.5
DEFAULT_MIN_INTERVAL_S = 2.0
_LOADER_HARD_TIMEOUT_S = 5.0

# Compiled guard catching mutating or irreversible verbs (and common inflections).
_MUTATING_INTENT_RE = re.compile(
    r'\b(?:'
    r'send(?:s|ing)?|sent'
    r'|delet(?:e|es|ed|ing)'
    r'|remov(?:e|es|ed|ing)'
    r'|pay(?:s|ing)?|paid'
    r'|buy(?:s|ing)?|bought'
    r'|purchas(?:e|es|ed|ing)'
    r'|transfer(?:s|red|ring)?'
    r'|submit(?:s|ted|ting)?'
    r'|post(?:s|ed|ing)?'
    r'|publish(?:es|ed|ing)?'
    r'|click(?:s|ed|ing)?'
    r'|typ(?:e|es|ed|ing)'
    r'|writ(?:e|es|ing)|wrote'
    r'|edit(?:s|ed|ing)?'
    r'|clos(?:e|es|ed|ing)'
    r'|quit(?:s|ting)?'
    r'|kill(?:s|ed|ing)?'
    r'|reset(?:s|ting)?'
    r'|cancel(?:s|led|ling|ed|ing)?'
    r'|approv(?:e|es|ed|ing)'
    r'|book(?:s|ed|ing)?'
    r'|order(?:s|ed|ing)?'
    r'|e-?mail(?:s|ed|ing)?'
    r'|repl(?:y|ies|ied|ying)'
    r'|forward(?:s|ed|ing)?'
    r')\b',
    re.IGNORECASE,
)

_WINDOWS_RE = re.compile(
    r'\b(?:screen|screens|window|windows|app|apps|application|applications|'
    r'tab|tabs|open|opened|browser|browsers|desktop|monitor|display|foreground|'
    r'chrome|firefox|edge|safari|finder|explorer)\b',
    re.IGNORECASE,
)
_MEMORY_RE = re.compile(
    r'\b(?:remember|remembered|memory|memories|last\s+time|notes?|earlier|'
    r'prefer(?:s|red)?|preferences?|usually|previously|before|recall|history|saved)\b',
    re.IGNORECASE,
)
_KNOWLEDGE_RE = re.compile(
    r'\b(?:docs?|documents?|documentation|polic(?:y|ies)|manuals?|guides?|'
    r'knowledge|wiki|handbook|runbook|playbook|specs?|reference|procedure|faq)\b',
    re.IGNORECASE,
)

_TRIVIAL_TOKENS: frozenset[str] = frozenset({
    'a', 'an', 'the',
    'um', 'uh', 'ah', 'er', 'eh', 'oh', 'hm', 'hmm', 'mm',
    'hi', 'hey', 'hello', 'hiya', 'yo',
    'ok', 'okay', 'k', 'kk', 'yes', 'yep', 'yeah', 'yup',
    'no', 'nope', 'nah', 'please', 'thanks', 'thank', 'thx',
})


def is_mutating_intent(text: str) -> bool:
    """Return True when ``text`` contains a mutating or irreversible verb."""
    if not isinstance(text, str) or not text.strip():
        return False
    return bool(_MUTATING_INTENT_RE.search(text))


def _nontrivial_words(text: str) -> list[str]:
    norm = normalize_query(text)
    if not norm:
        return []
    return [w for w in norm.split() if len(w) >= 2 and w not in _TRIVIAL_TOKENS]


def classify_readonly_prep(text: str) -> list[str]:
    """Return zero or more strictly read-only prep kinds for a partial transcript.

    Only returns kinds from ``{'windows', 'memory', 'knowledge'}`` when ``text``
    has at least 3 non-trivial words and does not express a mutating intent.
    """
    if not isinstance(text, str) or not text.strip():
        return []
    if is_mutating_intent(text):
        return []
    if len(_nontrivial_words(text)) < 3:
        return []

    kinds: list[str] = []
    if _WINDOWS_RE.search(text):
        kinds.append(PREP_WINDOWS)
    if _MEMORY_RE.search(text):
        kinds.append(PREP_MEMORY)
    if _KNOWLEDGE_RE.search(text):
        kinds.append(PREP_KNOWLEDGE)
    return kinds


def _consume_task_exception(task: asyncio.Task[Any]) -> None:
    if task.cancelled():
        return
    try:
        task.exception()
    except Exception:
        pass


async def _invoke_loader(loader: Callable[..., Any], query: str) -> Any:
    try:
        sig = inspect.signature(loader)
        positional = [
            p for p in sig.parameters.values()
            if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        ]
        has_varargs = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in sig.parameters.values())
        result = loader(query) if (has_varargs or len(positional) >= 1) else loader()
    except (TypeError, ValueError):
        result = loader(query)
    if inspect.isawaitable(result):
        return await result
    return result


async def _default_window_loader(_query: str = '') -> list[dict[str, Any]]:
    try:
        from cognitrix.computer import get_driver

        driver = get_driver()
        windows = await asyncio.to_thread(driver.list_windows)
        return [
            {
                'id': getattr(w, 'id', 0),
                'title': str(getattr(w, 'title', '') or ''),
                'app': str(getattr(w, 'app', '') or ''),
                'minimized': bool(getattr(w, 'minimized', False)),
            }
            for w in (windows or [])[:25]
        ]
    except Exception:
        logger.debug('Voice desktop speculative window list unavailable', exc_info=True)
        return []


@dataclass
class _PrepEntry:
    kind: str
    partial_text: str
    task: asyncio.Task[tuple[bool, Any]]
    launched_query: str = ''


class VoiceDesktopSpeculator:
    """Strictly read-only partial-transcript speculator for voice-first desktop mode."""

    def __init__(
        self,
        user_key: str,
        *,
        session_id: str = '',
        agent_id: str = '',
        debounce_ms: int = DEFAULT_DEBOUNCE_MS,
        window_loader: Callable[..., Any] | None = None,
        memory_loader: Callable[..., Any] | None = None,
        knowledge_loader: Callable[..., Any] | None = None,
        max_concurrent: int = MAX_CONCURRENT,
        min_overlap: float = DEFAULT_MIN_OVERLAP,
        default_timeout_s: float = DEFAULT_CONSUME_TIMEOUT_S,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.user_key = str(user_key or '')
        self.session_id = str(session_id or '')
        self.agent_id = str(agent_id or '')
        self.debounce_ms = max(0, int(debounce_ms))
        self.max_concurrent = max(1, min(MAX_CONCURRENT, int(max_concurrent)))
        self.min_overlap = float(min_overlap)
        self.default_timeout_s = max(0.01, float(default_timeout_s))
        self._clock = clock

        self._window_loader = window_loader
        self._memory_loader = memory_loader
        self._knowledge_loader = knowledge_loader

        self._entries: dict[str, _PrepEntry] = {}
        self._latest_partial: str = ''
        self._last_launch_mono: float | None = None

        self._launched = 0
        self._consumed = 0
        self._discarded = 0
        self._blocked_mutating = 0

    async def _default_memory_loader(self, query: str) -> list[Any]:
        if not self.user_key or not str(query or '').strip():
            return []
        try:
            from cognitrix.memory.speculative import readonly_memory_search

            agent = None
            if self.agent_id:
                try:
                    from cognitrix.agents import access as agent_access

                    agent = await agent_access.find_visible_agent(self.user_key, agent_id=self.agent_id)
                except Exception:
                    agent = None
            return await readonly_memory_search(self.user_key, agent, query, k=5)
        except Exception:
            logger.debug('Voice desktop speculative memory lookup failed', exc_info=True)
            return []

    async def _default_knowledge_loader(self, query: str) -> list[dict[str, Any]]:
        if not self.user_key or not str(query or '').strip():
            return []
        try:
            from cognitrix import knowledge
            from cognitrix.memory.speculative import readonly_knowledge_search

            col_ids: list[str] = []
            scoped = False
            knowledge_owner = self.user_key
            if self.agent_id:
                try:
                    from cognitrix.agents import access as agent_access

                    agent = await agent_access.find_visible_agent(self.user_key, agent_id=self.agent_id)
                    if agent is not None:
                        knowledge_owner = str(getattr(agent, 'owner_id', None) or self.user_key)
                        raw_cols = getattr(agent, 'knowledge', None)
                        if raw_cols is not None:
                            scoped = True
                            col_ids = [str(c) for c in raw_cols if c]
                except Exception:
                    col_ids = []
            if not scoped:
                cols = await knowledge.collections(self.user_key)
                col_ids = [str(c.id) for c in cols if getattr(c, 'id', None)]
            if not col_ids:
                return []
            return await readonly_knowledge_search(knowledge_owner, col_ids, query, limit=5)
        except Exception:
            logger.debug('Voice desktop speculative knowledge lookup failed', exc_info=True)
            return []

    def _loader_for(self, kind: str) -> Callable[..., Any] | None:
        if kind == PREP_WINDOWS:
            return self._window_loader if self._window_loader is not None else _default_window_loader
        if kind == PREP_MEMORY:
            return self._memory_loader if self._memory_loader is not None else self._default_memory_loader
        if kind == PREP_KNOWLEDGE:
            return self._knowledge_loader if self._knowledge_loader is not None else self._default_knowledge_loader
        return None

    async def _run_loader(self, kind: str, loader: Callable[..., Any], query: str) -> tuple[bool, Any]:
        try:
            async with asyncio.timeout(_LOADER_HARD_TIMEOUT_S):
                value = await _invoke_loader(loader, query)
            return True, value
        except asyncio.CancelledError:
            raise
        except TimeoutError:
            logger.debug('Voice desktop speculative %s timed out', kind)
            return False, None
        except Exception:
            logger.debug('Voice desktop speculative %s failed', kind, exc_info=True)
            return False, None

    def _active_count(self) -> int:
        return sum(1 for entry in self._entries.values() if not entry.task.done())

    def _discard_entries(self) -> None:
        entries = list(self._entries.values())
        self._entries.clear()
        self._last_launch_mono = None
        for entry in entries:
            if not entry.task.done():
                entry.task.cancel()
            self._discarded += 1

    def on_partial_transcript(self, text: str) -> list[str]:
        """Update latest partial transcript and launch bounded read-only prep tasks."""
        cleaned = str(text or '').strip()
        if not cleaned:
            return []
        self._latest_partial = cleaned

        if is_mutating_intent(cleaned):
            self._blocked_mutating += 1
            self._discard_entries()
            return []

        kinds = classify_readonly_prep(cleaned)
        if not kinds:
            return []

        # Keep query-independent window entries aligned while windows remain relevant;
        # never overwrite query-dependent memory/knowledge launched queries on later partials.
        for kind in kinds:
            if kind == PREP_WINDOWS:
                existing = self._entries.get(kind)
                if existing is not None:
                    existing.partial_text = cleaned

        now = self._clock()
        if (
            self.debounce_ms > 0
            and self._last_launch_mono is not None
            and (now - self._last_launch_mono) * 1000.0 < self.debounce_ms
        ):
            return []

        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return []

        launched: list[str] = []
        for kind in kinds:
            if kind not in READ_ONLY_PREP_KINDS:
                continue
            if kind in self._entries:
                continue
            if self._active_count() >= self.max_concurrent or len(self._entries) >= self.max_concurrent:
                break
            loader = self._loader_for(kind)
            if loader is None:
                continue
            task = asyncio.create_task(
                self._run_loader(kind, loader, cleaned),
                name=f'voice-desktop-spec:{kind}',
            )
            task.add_done_callback(_consume_task_exception)
            self._entries[kind] = _PrepEntry(
                kind=kind,
                partial_text=cleaned,
                task=task,
                launched_query=cleaned if kind in (PREP_MEMORY, PREP_KNOWLEDGE) else '',
            )
            self._launched += 1
            launched.append(kind)

        if launched:
            self._last_launch_mono = now
        return launched

    async def consume_or_discard(self, final_text: str, *, timeout: float | None = None) -> dict[str, Any]:
        """Return bounded read-only prep results if ``final_text`` matches, else cancel and discard."""
        entries = dict(self._entries)
        latest_partial = self._latest_partial
        self._entries.clear()
        self._latest_partial = ''
        self._last_launch_mono = None

        if not entries:
            return {}

        final = str(final_text or '').strip()
        mutating = bool(final) and is_mutating_intent(final)
        if mutating:
            self._blocked_mutating += 1

        overall_overlap = jaccard_overlap(latest_partial, final) if (final and latest_partial) else 0.0
        if not final or mutating or overall_overlap < self.min_overlap:
            to_cancel: list[asyncio.Task[Any]] = []
            for entry in entries.values():
                if not entry.task.done():
                    entry.task.cancel()
                    to_cancel.append(entry.task)
                self._discarded += 1
            if to_cancel:
                await asyncio.gather(*to_cancel, return_exceptions=True)
            return {}

        matched: dict[str, _PrepEntry] = {}
        unmatched: list[asyncio.Task[Any]] = []
        for kind, entry in entries.items():
            validation_query = entry.launched_query or entry.partial_text
            if jaccard_overlap(validation_query, final) >= self.min_overlap:
                matched[kind] = entry
            else:
                if not entry.task.done():
                    entry.task.cancel()
                    unmatched.append(entry.task)
                self._discarded += 1
        if unmatched:
            await asyncio.gather(*unmatched, return_exceptions=True)
        if not matched:
            return {}

        wait_s = self.default_timeout_s if timeout is None else max(0.01, float(timeout))
        task_to_kind = {entry.task: kind for kind, entry in matched.items()}
        done, pending = await asyncio.wait(list(task_to_kind), timeout=wait_s)

        if pending:
            for task in pending:
                task.cancel()
                self._discarded += 1
            await asyncio.gather(*pending, return_exceptions=True)

        results: dict[str, Any] = {}
        for task in done:
            kind = task_to_kind[task]
            if task.cancelled():
                self._discarded += 1
                continue
            try:
                ok, value = task.result()
            except Exception:
                self._discarded += 1
                continue
            if ok:
                results[kind] = value
                self._consumed += 1
            else:
                self._discarded += 1
        return results

    def cancel_all(self) -> None:
        """Cancel every in-flight task safely and clear buffers."""
        self._latest_partial = ''
        self._discard_entries()

    def stats(self) -> dict[str, int]:
        """Return speculative lifecycle counters."""
        return {
            'launched': self._launched,
            'consumed': self._consumed,
            'discarded': self._discarded,
            'blocked_mutating': self._blocked_mutating,
        }


# ------------------------------------------------------------ progress narrator

def _clean_text(value: Any, limit: int = 80) -> str:
    text = ' '.join(str(value or '').split()).strip()
    if len(text) <= limit:
        return text
    return text[:limit].rstrip()


def _first_str(details: dict[str, Any], *keys: str) -> str:
    for key in keys:
        val = details.get(key)
        if isinstance(val, str) and val.strip():
            return _clean_text(val)
    return ''


def _normalize_tool(tool_name: str) -> str:
    raw = str(tool_name or '').strip().lower()
    raw = re.sub(r'^mcp__[^_]+__', '', raw)
    return re.sub(r'[\s-]+', '_', raw)


def _human_tool(tool_name: str) -> str:
    return _normalize_tool(tool_name).replace('_', ' ').strip()


def _format_seconds(value: Any) -> str:
    try:
        num = float(value)
    except (TypeError, ValueError):
        return '3'
    if num <= 0:
        return '1'
    if abs(num - round(num)) < 1e-6:
        return str(int(round(num)))
    return f'{num:.1f}'


def _step_count(details: dict[str, Any]) -> int | None:
    for key in ('steps', 'count', 'n', 'step_count'):
        raw = details.get(key)
        if isinstance(raw, (list, tuple)):
            return len(raw)
        if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
            return raw
    return None


def format_progress_cue(
    tool_name: str,
    label: str = '',
    details: dict[str, Any] | None = None,
) -> str:
    """Turn a desktop or agent action into a concise, natural spoken cue."""
    tool = _normalize_tool(tool_name)
    lbl = _clean_text(label)
    info = details if isinstance(details, dict) else {}

    if not tool and not lbl:
        return ''

    if tool == 'open_app':
        app = lbl or _first_str(info, 'app', 'target', 'name') or 'the app'
        return f'Opening {app}…'
    if tool == 'look_at_window':
        window = lbl or _first_str(info, 'window', 'title', 'app') or 'the window'
        return f'Looking at {window}…'
    if tool in ('click_element', 'click_in_window', 'mouse_click', 'mouse_double_click', 'mouse_right_click'):
        target = lbl or _first_str(info, 'target', 'element', 'name') or 'that element'
        return f'Clicking {target}…'
    if tool == 'run_action_plan':
        n = _step_count(info)
        if n is not None:
            return f'Running {n} {"step" if n == 1 else "steps"}…'
        return f'Running {lbl}…' if lbl else 'Running steps…'
    if tool == 'do_in_window':
        goal = lbl or _first_str(info, 'goal', 'task', 'action', 'window') or 'that task'
        return f'Working on {goal}…'
    if tool == 'show_on_screen':
        what = lbl or _first_str(info, 'label', 'target') or 'the screen'
        return f'Pointing to {what}…'
    if tool == 'countdown':
        secs = _format_seconds(info.get('seconds', info.get('s', info.get('duration_s', 3))))
        action = lbl or _first_str(info, 'action', 'label') or 'continuing'
        unit = 'second' if secs == '1' else 'seconds'
        return f'Pausing {secs} {unit} before {action}. Say stop to cancel.'
    if tool in ('type_in_window', 'set_text', 'text_input'):
        target = lbl or _first_str(info, 'window', 'target', 'field')
        return f'Typing in {target}…' if target else 'Typing…'
    if tool in ('press_key_in_window', 'key_press', 'hot_key'):
        key = lbl or _first_str(info, 'key', 'keys')
        return f'Pressing {key}…' if key else 'Pressing a key…'
    if tool in ('scroll_window', 'mouse_scroll'):
        target = lbl or _first_str(info, 'window', 'direction')
        return f'Scrolling {target}…' if target else 'Scrolling…'
    if tool == 'list_windows':
        return 'Checking open windows…'
    if tool == 'take_screenshot':
        return 'Taking a screenshot…'

    if lbl:
        return f'Working on {lbl}…'
    return f'Running {_human_tool(tool)}…'


def emit_overlay_note(
    text: str,
    *,
    x: int = 32,
    y: int = 32,
    duration_ms: int = 2500,
    window_id: int | None = None,
    agent: str | None = None,
    agent_id: str | None = None,
) -> dict[str, Any] | None:
    """Mirror a progress cue to the desktop overlay, swallowing errors if inactive."""
    note = _clean_text(text, limit=140)
    if not note:
        return None
    try:
        from cognitrix.computer.overlay import show_note

        return show_note(
            x,
            y,
            note,
            duration_ms=duration_ms,
            window_id=window_id,
            agent=agent,
            agent_id=agent_id,
        )
    except Exception:
        logger.debug('Voice progress overlay note skipped', exc_info=True)
        return None


class VoiceProgressNarrator:
    """Rate-limited narrator for desktop/tool actions during live voice mode."""

    format_progress_cue = staticmethod(format_progress_cue)

    def __init__(
        self,
        *,
        min_interval_s: float = DEFAULT_MIN_INTERVAL_S,
        mirror_overlay: bool = False,
        agent_name: str = '',
        agent_id: str = '',
        overlay_x: int = 32,
        overlay_y: int = 32,
        overlay_duration_ms: int = 2500,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.min_interval_s = max(0.0, float(min_interval_s))
        self.mirror_overlay = bool(mirror_overlay)
        self.agent_name = str(agent_name or '')
        self.agent_id = str(agent_id or '')
        self.overlay_x = int(overlay_x)
        self.overlay_y = int(overlay_y)
        self.overlay_duration_ms = int(overlay_duration_ms)
        self._clock = clock

        self._last_cue: str = ''
        self._last_time: float | None = None

    def should_narrate(
        self,
        tool_name: str,
        label: str = '',
        *,
        details: dict[str, Any] | None = None,
        now: float | None = None,
        user_speaking: bool = False,
    ) -> str | None:
        """Return a spoken progress cue when allowed, else ``None``.

        Suppresses cues while ``user_speaking=True`` (never queuing them),
        suppresses consecutive duplicate cues, and enforces ``min_interval_s``.
        """
        if user_speaking:
            return None
        cue = format_progress_cue(tool_name, label, details)
        if not cue:
            return None
        ts = self._clock() if now is None else float(now)
        if cue == self._last_cue:
            return None
        if self._last_time is not None and (ts - self._last_time) < self.min_interval_s:
            return None

        self._last_cue = cue
        self._last_time = ts
        if self.mirror_overlay:
            self.emit_overlay_note(cue)
        return cue

    def emit_overlay_note(
        self,
        text: str,
        *,
        x: int | None = None,
        y: int | None = None,
        duration_ms: int | None = None,
        window_id: int | None = None,
    ) -> dict[str, Any] | None:
        """Emit a non-intrusive overlay note for this narrator's agent."""
        return emit_overlay_note(
            text,
            x=self.overlay_x if x is None else x,
            y=self.overlay_y if y is None else y,
            duration_ms=self.overlay_duration_ms if duration_ms is None else duration_ms,
            window_id=window_id,
            agent=self.agent_name or None,
            agent_id=self.agent_id or None,
        )

    def reset(self) -> None:
        """Clear rate-limit and duplicate history (e.g. for a new turn)."""
        self._last_cue = ''
        self._last_time = None
