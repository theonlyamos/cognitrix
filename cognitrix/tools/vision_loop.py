"""Fast-hands computer-use tool (``do_in_window``).

Delegates a concrete multi-step UI goal inside one window to
``FastHandsRunner`` so a fast small vision model drives the tight
screenshot-to-action loop while the main model stays focused on planning and
handles any escalations. Reuses the saved-sign-in masking and driver routing
from ``cognitrix.tools.computer``.
"""
from __future__ import annotations

import asyncio
import contextlib
import inspect
import logging
import sys
from typing import TYPE_CHECKING, Any

from cognitrix.computer import (
    AGENT,
    Actor,
    DriverError,
    Snapshot,
    Unsupported,
    current_actor,
    saved_sign_ins,
)
from cognitrix.computer import timing as computer_timing
from cognitrix.computer._app_setting import app_setting
from cognitrix.tools import computer as _computer_tools
from cognitrix.tools.computer import (
    _hidden_controls,
    _mask_image,
    queue_image,
)
from cognitrix.tools.misc import coords_normalized
from cognitrix.tools.tool import tool
from cognitrix.tools.utils import ToolOutcome

if TYPE_CHECKING:
    from cognitrix.computer.vision_loop import VisionLoopResult

logger = logging.getLogger('cognitrix.computer.vision_loop')

_ORIG_SAVED_VALUES = _computer_tools._saved_values


def _driver_for(actor: Actor, computer: str = AGENT) -> Any:
    """Resolve the desktop driver via ``cognitrix.tools.computer`` so sandbox,
    person, and cloud routing (as well as test patches) remain identical."""
    fn = getattr(_computer_tools, '_driver_for', None) or _computer_tools._driver
    return fn(actor, computer)


async def _load_saved_values() -> list[str]:
    """Load the person's saved secret values asynchronously for masking."""
    current_fn = getattr(_computer_tools, '_saved_values', None)
    if current_fn is not None and current_fn is not _ORIG_SAVED_VALUES:
        try:
            got = current_fn()
            if inspect.isawaitable(got):
                got = await got
            return list(got or [])
        except Exception:
            return []

    from cognitrix.credentials import redaction_map_for
    from cognitrix.tools.utils import current_execution_context

    owner = current_execution_context().user_id
    if not owner:
        return []
    try:
        return list(await redaction_map_for(str(owner)) or {})
    except Exception:
        return []


def _resolve_parent_llm(parent: Any) -> Any:
    llm = getattr(parent, 'llm', None) if parent is not None else None
    if llm is None:
        return None
    try:
        from cognitrix.providers.base import effective_turn_llm

        return effective_turn_llm(llm)
    except Exception:
        return llm


def _inside_resilient_timing() -> bool:
    """True when ``ResilientToolManager.run_tool`` is already timing this call."""
    frame = sys._getframe(1)
    for _ in range(16):
        if frame is None:
            break
        if (
            frame.f_code.co_name == 'run_tool'
            and frame.f_code.co_filename.endswith('resilient_tool_wrapper.py')
        ):
            return True
        frame = frame.f_back
    return False


def _timing_context(window_id: int, computer: str):
    """Record ``Do In Window`` in ``cognitrix.computer.timing`` when a turn is
    active and not already wrapped by ``ResilientToolManager``."""
    try:
        turn_stats = computer_timing._turn.get()
        if turn_stats is not None and not _inside_resilient_timing():
            return computer_timing.action('Do In Window', {'window_id': window_id, 'computer': computer})
    except Exception:
        pass
    return contextlib.nullcontext()


def _emit_loop_timing(result: VisionLoopResult, window_id: int, computer: str) -> None:
    try:
        from cognitrix.common import timing_log
        from cognitrix.tools.utils import current_execution_context

        ctx = current_execution_context()
        timing_log.emit(
            'vision_loop',
            session=getattr(ctx, 'session_id', None),
            agent=getattr(ctx, 'agent_id', None),
            window_id=window_id,
            computer=computer,
            status=result.status,
            steps_taken=result.steps_taken,
            max_steps=result.max_steps,
            pacing=result.pacing,
            elapsed_ms=result.elapsed_ms,
            model=result.model or None,
            provider=result.provider or None,
        )
    except Exception:
        logger.debug('Could not emit vision_loop timing record', exc_info=True)


def _scrub_secrets(text: str, secrets: list[str]) -> str:
    if not text or not secrets:
        return text
    if not _computer_tools._secret_overlap(text, secrets):
        return text
    try:
        from cognitrix.credentials import redact

        return redact(text, {s: 'saved sign-in' for s in secrets})
    except Exception:
        return text


def _build_outcome(result: VisionLoopResult, secrets: list[str]) -> ToolOutcome:
    """Format a ``VisionLoopResult`` into a multimodal ``ToolOutcome``."""
    lines = [result.trace_text()]

    if result.final_image_b64:
        mime = result.final_image_mime or 'image/jpeg'
        if queue_image(f'data:{mime};base64,{result.final_image_b64}'):
            if coords_normalized.get():
                lines.append('Screenshot attached (0-1000 grid).')
            else:
                lines.append('Screenshot attached.')
        else:
            lines.append('(This chat cannot show images; use the control diff.)')

    text = _scrub_secrets('\n'.join(lines), secrets)

    if result.status == 'done':
        return ToolOutcome.success(text)
    if result.status == 'blocked':
        return ToolOutcome.failure('vision_loop_blocked', text, denied=True)
    if result.status == 'stopped':
        return ToolOutcome.failure('vision_loop_stopped', text)
    if (
        result.escalation_reason
        and 'look_at_window' not in text
        and 'no vision model' in result.escalation_reason.lower()
    ):
        text = (
            f'{text}\nNext step: call look_at_window to inspect controls and '
            'run_action_plan (or click_element / set_text / type_in_window) to act.'
        )
    return ToolOutcome.failure('vision_loop_escalated', text)


def _screen_stream_enabled() -> bool:
    raw = str(app_setting('COGNITRIX_SCREEN_STREAM_FPS', '5') or '').strip().lower()
    if not raw or raw in ('false', 'off', 'no'):
        return False
    try:
        return float(raw) > 0.0
    except ValueError:
        return True


async def _maybe_start_stream_monitor(driver: Any, window_id: int, secrets: list[str]) -> Any:
    """Optionally start a local ``ScreenStreamMonitor`` for local backends with
    fail-closed saved-sign-in masking. Skips remote HTTP drivers to avoid
    extra RPC load while keeping ``ScreenStreamMonitor`` wired in production."""
    if not _screen_stream_enabled():
        return None
    backend = getattr(driver, 'backend', None)
    if backend is None or not callable(getattr(backend, 'capture', None)):
        return None
    try:
        from cognitrix.computer.screen_stream import ScreenStreamMonitor
        from cognitrix.computer.vision_loop import _builtin_hidden_indices
    except Exception:
        return None

    def _mask_stream_frame(image: Any, target_wid: int | None) -> Any:
        wid = int(window_id if target_wid is None else target_wid)
        win = backend.window(wid) if callable(getattr(backend, 'window', None)) else None
        elements = list(backend.elements(wid)) if callable(getattr(backend, 'elements', None)) else []
        hidden = _hidden_controls(driver, wid, elements, secrets) | _builtin_hidden_indices(driver, wid, elements)
        if not hidden:
            return image
        if win is not None and getattr(win, 'rect', None) and len(win.rect) == 4:
            origin = (int(win.rect[0]), int(win.rect[1]))
            win_w = max(1, int(win.rect[2] - win.rect[0]))
            win_h = max(1, int(win.rect[3] - win.rect[1]))
        else:
            origin = (0, 0)
            win_w, win_h = max(1, image.width), max(1, image.height)
        scale = max(win_w / max(1, image.width), win_h / max(1, image.height), 1.0)
        snap = Snapshot('stream', wid, elements, origin, (win_w, win_h), scale)
        return _mask_image(image, snap, elements, hidden)

    try:
        monitor = ScreenStreamMonitor.from_driver(driver, window_id, mask_frame=_mask_stream_frame)
        await monitor.start(window_id)
        return monitor
    except Exception:
        logger.debug('Could not start ScreenStreamMonitor for do_in_window', exc_info=True)
        return None


@tool(category='system')
async def do_in_window(
    window_id: str | int,
    goal: str,
    max_steps: int = 12,
    pacing: str | None = None,
    computer: str = AGENT,
    *,
    parent: Any | None = None,
) -> ToolOutcome:
    """Delegate a concrete multi-step UI goal in one window to the fast-hands
    vision loop (a fast small vision model running tight screenshot-to-action
    steps locally with safety gating and saved-sign-in masking).

    Returns a structured status (done, escalated, blocked, or stopped), a step
    trace, the final accessibility diff, and a masked screenshot so you can
    continue seamlessly if fast hands escalates. Saved sign-in placeholders
    ({{secret:...}}) are not allowed here; use set_text or type_in_window one
    field per call for sign-ins.

    Args:
        window_id (str): Window id from list_windows or open_app.
        goal (str): Concrete UI goal to complete in that window.
        max_steps (int, optional): Step budget (clamped to 1..25, default 12).
        pacing (str, optional): Optional pacing override: 'deliberate', 'balanced', or 'fast'.
        computer (str, optional): 'agent' (default) for your sandboxed computer, or 'person'
            only when the person explicitly asked you to work on their computer.
    """
    from cognitrix.computer.vision_loop import FastHandsRunner, fast_hands_enabled
    from cognitrix.tools.utils import current_execution_context

    if not fast_hands_enabled():
        return ToolOutcome.failure(
            'fast_hands_disabled',
            'Fast hands vision loop is disabled (COGNITRIX_FAST_HANDS is off). '
            'Use run_action_plan or individual window tools (look_at_window, click_element, '
            'set_text, type_in_window) instead.',
        )

    computer_norm = str(computer or '').strip().lower().replace('_', ' ')
    ctx = current_execution_context()
    if computer_norm in ('browser', 'linked browser') or getattr(ctx, 'browser', None):
        return ToolOutcome.failure(
            'unsupported',
            'do_in_window is not supported for a linked browser; use individual window tools '
            '(look_at_window, click_element, set_text, type_in_window) instead.',
        )
    if getattr(ctx, 'device', None):
        return ToolOutcome.failure(
            'unsupported',
            'do_in_window is not supported on a paired PC; use individual window tools '
            '(look_at_window, click_element, set_text, type_in_window) instead.',
        )

    clean_goal = str(goal or '').strip()
    if not clean_goal:
        return ToolOutcome.failure(
            'invalid_arguments',
            'goal must be a non-empty description of what to do in the window.',
        )

    if saved_sign_ins.has_secrets(clean_goal):
        return ToolOutcome.failure(
            'sign_in',
            'Saved sign-in placeholders ({{secret:...}}) cannot be used in do_in_window. '
            'Use set_text or type_in_window one field per call instead.',
        )

    try:
        wid = int(str(window_id).strip())
    except (TypeError, ValueError):
        return ToolOutcome.failure(
            'invalid_arguments',
            f'window_id must be a valid integer window id, got {window_id!r}.',
        )

    actor = _computer_tools._actor(parent)
    viewer = _computer_tools._viewer(parent)
    secrets = await _load_saved_values()

    token = current_actor.set(actor)
    stream_monitor = None
    try:
        try:
            driver = await asyncio.to_thread(_driver_for, actor, computer)
        except _computer_tools._Refused as exc:
            return exc.outcome
        except Unsupported as exc:
            return ToolOutcome.failure('unsupported', str(exc))
        except DriverError as exc:
            return ToolOutcome.failure('computer_use', str(exc))

        def _mask_controls_cb(elements: list[Any]) -> tuple[list[Any], set[int]]:
            hidden = _hidden_controls(driver, wid, elements, secrets)
            masked = _computer_tools._mask_elements(elements, hidden, secrets)
            return masked, hidden

        def _mask_image_cb(image: Any, snap: Any, elements: list[Any], hidden: set[int]) -> Any:
            return _mask_image(image, snap, elements, hidden)

        stream_monitor = await _maybe_start_stream_monitor(driver, wid, secrets)
        runner = FastHandsRunner(llm=_resolve_parent_llm(parent))

        with _timing_context(wid, computer):
            result = await runner.run(
                driver,
                wid,
                clean_goal,
                max_steps=max_steps,
                pacing=pacing,
                stream_monitor=stream_monitor,
                mask_controls=_mask_controls_cb,
                mask_image=_mask_image_cb,
                viewer=viewer,
                secrets=secrets,
            )

        _emit_loop_timing(result, wid, computer)
        return _build_outcome(result, secrets)
    finally:
        if stream_monitor is not None:
            try:
                await stream_monitor.stop()
            finally:
                stream_monitor.drop_window(wid)
        current_actor.reset(token)


__all__ = ['do_in_window']
