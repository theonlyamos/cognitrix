"""Feed of agent actions, "show me" annotations, and safety countdowns for the
desktop app's on-screen overlay.

The desktop app starts the engine with a random COGNITRIX_DESKTOP_TOKEN and
reads ``/computer/overlay/events`` with it; the feed is off (404) without one.
Each event says where an agent is about to act (cursor pointer), where it is
pointing for the person ("show me" highlight / circle / note), or starts a
cancelable countdown before an irreversible action. ``/computer/overlay/stop``
is its Stop button and ``/computer/overlay/countdown/cancel`` cancels a live
countdown.
"""
from __future__ import annotations

import asyncio
import hmac
import inspect
import os
import re
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from cognitrix.computer import ActionEvent, add_global_listener, current_actor

TOKEN_ENV = 'COGNITRIX_DESKTOP_TOKEN'
DEFAULT_DURATION_MS = 5000
MIN_DURATION_MS = 250
MAX_DURATION_MS = 60_000

_SECRET_PLACEHOLDER_RE = re.compile(r'\{\{[ \t]{0,16}secret:[^}{]{0,256}\}\}', re.IGNORECASE)
_RAW_SECRET_VALUE_RE = re.compile(
    r'(-----BEGIN[ \t]{1,4}(?:[A-Z0-9]{1,32}[ \t]{1,4}){0,4}PRIVATE[ \t]{1,4}KEY-----|'
    r'\b(?:sk-(?:live|proj|ant)-[A-Za-z0-9_-]{16,}|sk-[A-Za-z0-9]{20,}|'
    r'gh[po]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|'
    r'glpat-[A-Za-z0-9_-]{10,}|AKIA[0-9A-Z]{16}|'
    r'xox[baprs]-[A-Za-z0-9-]{10,}|AIza[0-9A-Za-z_-]{35})\b)'
)


def _scrub_label(label: Any) -> str:
    """Defensive scrubbing of secret placeholders and raw secret tokens in overlay labels."""
    text = str(label or '')
    if not text:
        return ''
    text = _SECRET_PLACEHOLDER_RE.sub('[hidden]', text)
    return _RAW_SECRET_VALUE_RE.sub('[hidden]', text)


def token_ok(given: str | None) -> bool:
    expected = os.environ.get(TOKEN_ENV)
    return bool(expected and given and hmac.compare_digest(expected.encode(), given.encode()))


def _payload(event: ActionEvent) -> dict[str, Any]:
    return {'window_id': event.window_id, 'action': event.action, 'x': event.x, 'y': event.y,
            'label': event.label, 'agent': event.agent or 'Agent', 'agent_id': event.agent_id or ''}


def _resolve_actor(agent: str | None = None, agent_id: str | None = None) -> tuple[str, str]:
    actor = current_actor.get()
    resolved_agent = agent if agent is not None else (actor.agent if actor and actor.agent else 'Agent')
    resolved_id = agent_id if agent_id is not None else (actor.agent_id if actor and actor.agent_id else '')
    return str(resolved_agent or 'Agent'), str(resolved_id or '')


def _clamp_duration(duration_ms: int | float) -> int:
    try:
        value = int(round(float(duration_ms)))
    except (TypeError, ValueError):
        return DEFAULT_DURATION_MS
    return max(MIN_DURATION_MS, min(MAX_DURATION_MS, value))


@dataclass(frozen=True)
class CountdownResult:
    """Outcome of a cancelable safety countdown on the overlay."""
    completed: bool
    cancelled: bool
    countdown_id: str
    reason: str = ''
    elapsed_s: float = 0.0

    def __bool__(self) -> bool:
        return self.completed


class _PendingCountdown:
    __slots__ = ('countdown_id', 'agent_id', 'loop', 'event', 'cancelled', 'reason', 'end_emitted')

    def __init__(self, countdown_id: str, agent_id: str, loop: asyncio.AbstractEventLoop) -> None:
        self.countdown_id = countdown_id
        self.agent_id = agent_id
        self.loop = loop
        self.event = asyncio.Event()
        self.cancelled = False
        self.reason = ''
        self.end_emitted = False


class _Hub:
    """Fans driver events and overlay annotations out to open desktop feeds."""

    def __init__(self) -> None:
        self._feeds: list[tuple[asyncio.AbstractEventLoop, asyncio.Queue]] = []
        self._guard = threading.Lock()
        self._listening = False
        # agent id -> (user id, chat session id) of its latest action, for Stop.
        self.last_seen: dict[str, tuple[str | None, str | None]] = {}
        self._countdowns: dict[str, _PendingCountdown] = {}

    def subscribe(self) -> asyncio.Queue:
        queue: asyncio.Queue = asyncio.Queue(maxsize=200)
        with self._guard:
            self._feeds.append((asyncio.get_running_loop(), queue))
            if not self._listening:
                add_global_listener(self._on_event)
                self._listening = True
        return queue

    def unsubscribe(self, queue: asyncio.Queue) -> None:
        with self._guard:
            self._feeds = [(loop, q) for loop, q in self._feeds if q is not queue]

    def emit_overlay(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Broadcast an overlay event (annotation, clear, countdown, etc.) to
        every open desktop feed. Thread-safe."""
        out = dict(payload)
        with self._guard:
            feeds = list(self._feeds)
        for loop, queue in feeds:
            try:
                loop.call_soon_threadsafe(_offer, queue, out)
            except RuntimeError:  # that feed's loop has closed
                self.unsubscribe(queue)
        return out

    def _on_event(self, event: ActionEvent) -> None:
        if event.desktop:
            return  # it happened in the agents' sandbox, not on this screen
        if event.agent_id:
            self.last_seen[event.agent_id] = (event.user_id, event.session_id)
        self.emit_overlay(_payload(event))

    def _register_countdown(self, countdown_id: str, agent_id: str,
                            loop: asyncio.AbstractEventLoop) -> _PendingCountdown:
        pending = _PendingCountdown(countdown_id, agent_id, loop)
        with self._guard:
            self._countdowns[countdown_id] = pending
        return pending

    def _unregister_countdown(self, countdown_id: str) -> _PendingCountdown | None:
        with self._guard:
            return self._countdowns.pop(countdown_id, None)

    def cancel_countdown(
        self,
        countdown_id: str | None = None,
        *,
        reason: str = 'cancelled',
        agent_id: str | None = None,
    ) -> list[str]:
        """Cancel one pending countdown (by id), all countdowns for an agent,
        or every active countdown when both are None."""
        matched: list[_PendingCountdown] = []
        with self._guard:
            if countdown_id:
                item = self._countdowns.get(str(countdown_id))
                if item is not None:
                    matched.append(item)
            elif agent_id:
                target = str(agent_id)
                matched = [p for p in self._countdowns.values() if p.agent_id == target]
            else:
                matched = list(self._countdowns.values())

            to_notify: list[tuple[_PendingCountdown, bool]] = []
            for pending in matched:
                if not pending.cancelled:
                    pending.cancelled = True
                    pending.reason = reason or 'cancelled'
                emit_end = not pending.end_emitted
                pending.end_emitted = True
                to_notify.append((pending, emit_end))

        cancelled_ids: list[str] = []
        for pending, emit_end in to_notify:
            cancelled_ids.append(pending.countdown_id)
            try:
                pending.loop.call_soon_threadsafe(pending.event.set)
            except RuntimeError:
                pass
            if emit_end:
                self.emit_overlay({
                    'kind': 'countdown_end',
                    'action': 'overlay:countdown_cancel',
                    'window_id': 0,
                    'x': None,
                    'y': None,
                    'countdown_id': pending.countdown_id,
                    'seconds': 0.0,
                    'label': 'Cancelled',
                    'agent': '',
                    'agent_id': pending.agent_id,
                })
        return cancelled_ids

    def active_countdowns(self) -> list[str]:
        with self._guard:
            return list(self._countdowns)


def _offer(queue: asyncio.Queue, payload: dict[str, Any]) -> None:
    if queue.full():  # a slow reader only misses old pointer moves
        queue.get_nowait()
    queue.put_nowait(payload)


hub = _Hub()


# -- "show me" overlay helpers ------------------------------------------------

def show_highlight(
    x: int | float,
    y: int | float,
    width: int | float = 120,
    height: int | float = 44,
    label: str = '',
    *,
    duration_ms: int = DEFAULT_DURATION_MS,
    window_id: int | None = None,
    agent: str | None = None,
    agent_id: str | None = None,
) -> dict[str, Any]:
    """Draw a pulsing highlight box on the desktop overlay at physical screen coordinates."""
    actor_name, actor_id = _resolve_actor(agent, agent_id)
    return hub.emit_overlay({
        'kind': 'highlight',
        'action': 'overlay:highlight',
        'window_id': int(window_id or 0),
        'x': int(round(x)),
        'y': int(round(y)),
        'width': max(1, int(round(width))),
        'height': max(1, int(round(height))),
        'duration_ms': _clamp_duration(duration_ms),
        'label': str(label or ''),
        'agent': actor_name,
        'agent_id': actor_id,
    })


def show_circle(
    x: int | float,
    y: int | float,
    radius: int | float = 36,
    label: str = '',
    *,
    duration_ms: int = DEFAULT_DURATION_MS,
    window_id: int | None = None,
    agent: str | None = None,
    agent_id: str | None = None,
) -> dict[str, Any]:
    """Draw a pulsing circle centered at ``(x, y)`` on the desktop overlay."""
    actor_name, actor_id = _resolve_actor(agent, agent_id)
    return hub.emit_overlay({
        'kind': 'circle',
        'action': 'overlay:circle',
        'window_id': int(window_id or 0),
        'x': int(round(x)),
        'y': int(round(y)),
        'radius': max(4, int(round(radius))),
        'duration_ms': _clamp_duration(duration_ms),
        'label': str(label or ''),
        'agent': actor_name,
        'agent_id': actor_id,
    })


def show_note(
    x: int | float,
    y: int | float,
    label: str,
    *,
    duration_ms: int = DEFAULT_DURATION_MS,
    window_id: int | None = None,
    agent: str | None = None,
    agent_id: str | None = None,
) -> dict[str, Any]:
    """Show a floating callout note anchored at ``(x, y)`` on the desktop overlay."""
    actor_name, actor_id = _resolve_actor(agent, agent_id)
    return hub.emit_overlay({
        'kind': 'note',
        'action': 'overlay:note',
        'window_id': int(window_id or 0),
        'x': int(round(x)),
        'y': int(round(y)),
        'duration_ms': _clamp_duration(duration_ms),
        'label': str(label or ''),
        'agent': actor_name,
        'agent_id': actor_id,
    })


def clear_annotations(agent_id: str | None = None) -> dict[str, Any]:
    """Clear on-screen annotations (for one agent or all when ``agent_id`` is None)."""
    return hub.emit_overlay({
        'kind': 'clear',
        'action': 'overlay:clear',
        'window_id': 0,
        'x': None,
        'y': None,
        'label': '',
        'agent': '',
        'agent_id': str(agent_id or ''),
    })


# -- live status badge ------------------------------------------------------

def emit_status(
    label: str,
    *,
    step: int | None = None,
    max_steps: int | None = None,
    window_id: int | None = None,
    agent: str | None = None,
    agent_id: str | None = None,
) -> dict[str, Any]:
    """Show or update a live status badge on the desktop overlay."""
    actor_name, actor_id = _resolve_actor(agent, agent_id)
    actor = current_actor.get()
    if actor_id and actor is not None and actor.agent_id and actor.session_id:
        if str(actor.agent_id) == actor_id:
            hub.last_seen[actor_id] = (actor.user_id, actor.session_id)
    return hub.emit_overlay({
        'kind': 'status',
        'action': 'overlay:status',
        'window_id': int(window_id or 0),
        'x': None,
        'y': None,
        'step': max(0, int(step)) if step is not None else None,
        'max_steps': max(0, int(max_steps)) if max_steps is not None else None,
        'label': _scrub_label(label),
        'agent': actor_name,
        'agent_id': actor_id,
    })


def clear_status(agent_id: str | None = None) -> dict[str, Any]:
    """Clear the live status badge on the desktop overlay."""
    return hub.emit_overlay({
        'kind': 'status_clear',
        'action': 'overlay:status_clear',
        'window_id': 0,
        'x': None,
        'y': None,
        'label': '',
        'agent': '',
        'agent_id': str(agent_id or ''),
    })


# -- cancelable safety countdown ---------------------------------------------

def cancel_countdown(countdown_id: str | None = None, *, reason: str = 'cancelled') -> list[str]:
    """Cancel an active countdown by id (or all active countdowns if None)."""
    return hub.cancel_countdown(countdown_id, reason=reason)


async def wait_countdown(
    seconds: float,
    label: str = '',
    *,
    countdown_id: str | None = None,
    window_id: int | None = None,
    x: int | None = None,
    y: int | None = None,
    agent: str | None = None,
    agent_id: str | None = None,
    poll_s: float = 0.05,
    cancel_check: Callable[[], Any] | None = None,
) -> CountdownResult:
    """Show a cancelable countdown on the desktop overlay and wait for it to finish.

    Returns a ``CountdownResult`` (truthy when completed without cancellation,
    falsy when cancelled via ``cancel_countdown``, ``stop``, or ``cancel_check``).
    """
    cid = str(countdown_id or uuid.uuid4().hex[:12])
    duration = max(0.0, float(seconds))
    if duration <= 0.0:
        return CountdownResult(completed=True, cancelled=False, countdown_id=cid, reason='completed', elapsed_s=0.0)

    actor_name, actor_id = _resolve_actor(agent, agent_id)
    loop = asyncio.get_running_loop()
    pending = hub._register_countdown(cid, actor_id, loop)
    started = time.monotonic()
    deadline = started + duration
    step_s = max(0.01, float(poll_s))

    hub.emit_overlay({
        'kind': 'countdown',
        'action': 'overlay:countdown',
        'window_id': int(window_id or 0),
        'x': int(round(x)) if x is not None else None,
        'y': int(round(y)) if y is not None else None,
        'countdown_id': cid,
        'seconds': round(duration, 3),
        'duration_ms': max(1, int(round(duration * 1000))),
        'label': _scrub_label(label),
        'agent': actor_name,
        'agent_id': actor_id,
    })

    try:
        while True:
            if pending.cancelled:
                return CountdownResult(
                    completed=False,
                    cancelled=True,
                    countdown_id=cid,
                    reason=pending.reason or 'cancelled',
                    elapsed_s=max(0.0, time.monotonic() - started),
                )
            if cancel_check is not None:
                triggered = cancel_check()
                if inspect.isawaitable(triggered):
                    triggered = await triggered
                if triggered:
                    reason = triggered if isinstance(triggered, str) else 'takeover'
                    hub.cancel_countdown(cid, reason=reason)
                    return CountdownResult(
                        completed=False,
                        cancelled=True,
                        countdown_id=cid,
                        reason=reason,
                        elapsed_s=max(0.0, time.monotonic() - started),
                    )
            remaining = deadline - time.monotonic()
            if remaining <= 0.0:
                return CountdownResult(
                    completed=True,
                    cancelled=False,
                    countdown_id=cid,
                    reason='completed',
                    elapsed_s=max(0.0, time.monotonic() - started),
                )
            wait_for = min(remaining, step_s) if cancel_check is not None else remaining
            try:
                await asyncio.wait_for(pending.event.wait(), timeout=wait_for)
            except TimeoutError:
                continue
    except asyncio.CancelledError:
        hub.cancel_countdown(cid, reason='task_cancelled')
        raise
    finally:
        hub._unregister_countdown(cid)
        emit_end = False
        with hub._guard:
            if not pending.end_emitted:
                pending.end_emitted = True
                emit_end = True
        if emit_end:
            hub.emit_overlay({
                'kind': 'countdown_end',
                'action': 'overlay:countdown_cancel' if pending.cancelled else 'overlay:countdown_done',
                'window_id': int(window_id or 0),
                'x': None,
                'y': None,
                'countdown_id': cid,
                'seconds': 0.0,
                'label': 'Cancelled' if pending.cancelled else '',
                'agent': actor_name,
                'agent_id': actor_id,
            })


def stop(agent_id: str | None = None) -> list[str]:
    """Keep the agent (or every agent seen acting) off the computer and stop
    its chat turn when it has one. Also cancels any active countdowns and
    clears live status for the stopped agent(s). Returns the agents stopped."""
    from cognitrix.computer import get_driver

    hub.cancel_countdown(reason='agent_stopped', agent_id=agent_id)
    clear_status(agent_id)
    targets = [agent_id] if agent_id else list(hub.last_seen)
    try:
        driver = get_driver()
    except Exception:
        driver = None
    for target in targets:
        if driver is not None:
            driver.stop_agent(target)
        user_id, session_id = hub.last_seen.get(target, (None, None))
        if session_id:
            try:
                from cognitrix.sessions import runs

                runs.stop_run(str(user_id or 'local'), session_id)
            except Exception:
                pass
    return targets
