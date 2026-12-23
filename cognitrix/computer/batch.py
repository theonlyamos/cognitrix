"""Batched action plans for background computer use.

Executes a short sequence of UI steps locally with change-detection settle
waits, per-step accessibility-tree assertions, and pre-step stop/safety checks.
Stops immediately on the first failure, assertion mismatch, or safety block,
returning a structured trace together with a single final diff and screenshot.
"""
from __future__ import annotations

import dataclasses
import inspect
import logging
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

from cognitrix.computer.diff import diff_elements, format_diff
from cognitrix.computer.pacing import PacingProfile, current_pacing

logger = logging.getLogger('cognitrix.computer')

SUPPORTED_ACTIONS = frozenset({
    'click', 'set_text', 'type', 'press_key', 'scroll', 'wait_for',
    'move', 'drag', 'mouse_down', 'mouse_up', 'key_down', 'key_up',
    'sleep', 'wait', 'manage_window',
})
SUPPORTED_EXPECTS = frozenset({'exists', 'not_exists', 'value_contains', 'focused', 'title_contains'})

_MAX_WAIT_FOR_MS = 30_000


def _as_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    if isinstance(value, (int, float)):
        return bool(value)
    return str(value).strip().lower() in ('true', '1', 'yes')


@dataclass
class StepSpec:
    """One step in a batched action plan."""

    action: str
    element: int | str | None = None
    name: str | None = None
    role: str | None = None
    text: str | None = None
    keys: str | None = None
    x: float | None = None
    y: float | None = None
    from_x: float | None = None
    from_y: float | None = None
    to_x: float | None = None
    to_y: float | None = None
    button: str = 'left'
    double: bool = False
    clicks: int = 1
    modifiers: list[str] | None = None
    repeat: int = 1
    duration_ms: int = 300
    steps: int = 12
    direction: str = 'down'
    amount: int = 3
    title: str | None = None
    use_screen: bool = False
    element_action: str = 'click'
    timeout_ms: int | None = None
    ms: int | None = None
    window_action: str | None = None
    width: int | None = None
    height: int | None = None
    url: str | None = None
    expect: dict[str, Any] | list[dict[str, Any]] | None = None
    label: str = ''

    @classmethod
    def from_dict(cls, raw: StepSpec | dict[str, Any]) -> StepSpec:
        if isinstance(raw, cls):
            return raw
        if not isinstance(raw, dict):
            raise ValueError(f'Each step must be a dict or StepSpec, got {type(raw).__name__}.')
        action = str(raw.get('action') or '').strip().lower()
        element = raw.get('element')
        if element is None and 'index' in raw:
            element = raw.get('index')
        text = raw.get('text')
        if text is None and 'value' in raw:
            text = raw.get('value')
        keys = raw.get('keys')
        if keys is None and 'key' in raw:
            keys = raw.get('key')
        element_action = raw.get('element_action') or raw.get('click_action') or 'click'
        timeout_raw = raw.get('timeout_ms')
        timeout_ms = int(timeout_raw) if timeout_raw is not None else None
        ms_raw = raw.get('ms')
        ms = int(ms_raw) if ms_raw is not None else (timeout_ms if action in ('sleep', 'wait') else None)
        x_val = float(raw['x']) if raw.get('x') is not None else None
        y_val = float(raw['y']) if raw.get('y') is not None else None
        from_x_val = float(raw['from_x']) if raw.get('from_x') is not None else None
        from_y_val = float(raw['from_y']) if raw.get('from_y') is not None else None
        to_x_val = float(raw['to_x']) if raw.get('to_x') is not None else None
        to_y_val = float(raw['to_y']) if raw.get('to_y') is not None else None
        amount_val = int(raw['amount']) if raw.get('amount') is not None else 3
        clicks_val = int(raw['clicks']) if raw.get('clicks') is not None else 1
        mods_raw = raw.get('modifiers')
        modifiers = [str(m) for m in mods_raw] if isinstance(mods_raw, (list, tuple)) else None
        repeat_val = int(raw['repeat']) if raw.get('repeat') is not None else 1
        duration_val = int(raw['duration_ms']) if raw.get('duration_ms') is not None else 300
        steps_val = int(raw['steps']) if raw.get('steps') is not None else 12
        win_act_raw = raw.get('window_action') if raw.get('window_action') is not None else raw.get('sub_action')
        window_action = str(win_act_raw).strip().lower() if win_act_raw is not None else None
        width_val = int(raw['width']) if raw.get('width') is not None else None
        height_val = int(raw['height']) if raw.get('height') is not None else None
        url_val = str(raw['url']) if raw.get('url') is not None else None
        return cls(
            action=action,
            element=element,
            name=str(raw['name']) if raw.get('name') is not None else None,
            role=str(raw['role']) if raw.get('role') is not None else None,
            text=str(text) if text is not None else None,
            keys=str(keys) if keys is not None else None,
            x=x_val,
            y=y_val,
            from_x=from_x_val,
            from_y=from_y_val,
            to_x=to_x_val,
            to_y=to_y_val,
            button=str(raw.get('button') or 'left'),
            double=_as_bool(raw.get('double', False)),
            clicks=clicks_val,
            modifiers=modifiers,
            repeat=repeat_val,
            duration_ms=duration_val,
            steps=steps_val,
            direction=str(raw.get('direction') or 'down'),
            amount=amount_val,
            title=str(raw['title']) if raw.get('title') is not None else None,
            use_screen=_as_bool(raw.get('use_screen', False)),
            element_action=str(element_action),
            timeout_ms=timeout_ms,
            ms=ms,
            window_action=window_action,
            width=width_val,
            height=height_val,
            url=url_val,
            expect=raw.get('expect'),
            label=str(raw.get('label') or ''),
        )


@dataclass
class StepOutcome:
    """Execution and assertion outcome of one step."""

    step_index: int
    action: str
    status: str
    message: str
    ok: bool
    settled_ms: float | None = None
    assertion_ok: bool | None = None
    assertion_error: str | None = None
    label: str = ''


@dataclass
class BatchPlanResult:
    """Result of executing a multi-step action plan."""

    ok: bool
    steps_completed: int
    steps_total: int
    outcomes: list[StepOutcome] = field(default_factory=list)
    stopped_reason: str | None = None
    diff_text: str = ''
    image_b64: str | None = None
    image_mime: str = 'image/jpeg'
    snapshot_id: str | None = None
    elements_after: list[Any] | None = None
    pacing: str = 'balanced'
    elapsed_ms: float = 0.0

    def trace_text(self) -> str:
        """Compact human/model-readable summary of executed steps."""
        if self.ok:
            head = (
                f'Action plan completed ({self.steps_completed}/{self.steps_total} steps, '
                f'pacing={self.pacing}, {round(self.elapsed_ms)}ms).'
            )
        else:
            head = (
                f'Action plan stopped ({self.steps_completed}/{self.steps_total} steps completed, '
                f'pacing={self.pacing}, {round(self.elapsed_ms)}ms): {self.stopped_reason or "stopped"}'
            )
        lines = [head]
        for out in self.outcomes:
            tag = 'ok' if out.ok else out.status
            prefix = f'{out.step_index + 1}. [{tag}] {out.action}'
            if out.label:
                prefix += f' ({out.label})'
            line = f'{prefix}: {out.message}'
            if out.assertion_error:
                line += f' | assertion: {out.assertion_error}'
            lines.append(line)
        if self.diff_text:
            lines.append(self.diff_text)
        return '\n'.join(lines)


def _supports_kwarg(fn: Callable[..., Any], name: str) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    for param in sig.parameters.values():
        if param.kind is inspect.Parameter.VAR_KEYWORD:
            return True
        if param.name == name:
            return True
    return False


def _call_with_supported(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    filtered = {k: v for k, v in kwargs.items() if _supports_kwarg(fn, k)}
    return fn(*args, **filtered)


def _check_stop(stop_check: Callable[[], Any] | None) -> str | None:
    if stop_check is None:
        return None
    try:
        got = stop_check()
    except Exception as exc:
        return str(exc) or 'Stopped.'
    if not got:
        return None
    return got if isinstance(got, str) else 'Stopped by stop_check.'


def _interpret_safety(verdict: Any) -> str | None:
    """Return a block reason string when unsafe, or None when allowed."""
    if verdict is None:
        return None
    if isinstance(verdict, bool):
        return None if verdict else 'Blocked by safety check.'
    if isinstance(verdict, str):
        return verdict.strip() or None
    if isinstance(verdict, tuple) and len(verdict) >= 2:
        ok, reason = verdict[0], verdict[1]
        return None if ok else (str(reason or '').strip() or 'Blocked by safety check.')
    if isinstance(verdict, dict):
        if verdict.get('blocked') is True:
            return str(verdict.get('reason') or verdict.get('message') or 'Blocked by safety check.')
        for key in ('allowed', 'safe', 'ok'):
            if key in verdict and not verdict[key]:
                return str(verdict.get('reason') or verdict.get('message') or 'Blocked by safety check.')
        return None
    if getattr(verdict, 'blocked', False) is True:
        return str(getattr(verdict, 'reason', None) or getattr(verdict, 'message', None) or 'Blocked by safety check.')
    for attr in ('allowed', 'safe', 'ok'):
        if hasattr(verdict, attr) and not getattr(verdict, attr):
            return str(getattr(verdict, 'reason', None) or getattr(verdict, 'message', None) or 'Blocked by safety check.')
    return None


def _run_safety(
    safety_check: Callable[..., Any] | None,
    step: StepSpec,
    step_index: int,
    win: Any,
) -> str | None:
    if safety_check is None:
        return None
    try:
        sig = inspect.signature(safety_check)
        pos = [
            p for p in sig.parameters.values()
            if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        ]
        has_varargs = any(p.kind is inspect.Parameter.VAR_POSITIONAL for p in sig.parameters.values())
        n = len(pos)
    except (TypeError, ValueError):
        n, has_varargs = 1, False
    try:
        if has_varargs or n >= 3:
            verdict = safety_check(step, step_index, win)
        elif n == 2:
            verdict = safety_check(step, win)
        else:
            verdict = safety_check(step)
    except Exception as exc:
        return str(exc) or 'Blocked by safety check.'
    return _interpret_safety(verdict)


def _read_window_state_with_sync(
    driver: Any,
    window_id: int,
    viewer: Any = None,
    *,
    refresh: bool = False,
) -> tuple[Any, list[Any], Any, bool]:
    """Read (window_info, elements, focused_element, snapshot_synced) without capturing a screenshot when possible."""
    wid = int(window_id)
    remote_elements = getattr(driver, 'elements', None)
    if callable(remote_elements):
        try:
            state = _call_with_supported(remote_elements, wid, viewer=viewer, refresh=refresh)
            if isinstance(state, dict):
                return (
                    state.get('window'),
                    list(state.get('elements') or []),
                    state.get('focused_element'),
                    bool(state.get('snapshot_synced', False)),
                )
        except Exception:
            logger.debug('batch remote elements read failed; falling back', exc_info=True)
    backend = getattr(driver, 'backend', None)
    win = None
    if backend is not None and callable(getattr(backend, 'window', None)):
        try:
            win = backend.window(wid)
        except Exception:
            win = None
    if backend is not None and callable(getattr(backend, 'elements', None)):
        elements = list(backend.elements(wid)) if win is not None else []
        focused = None
        if win is not None and callable(getattr(backend, 'focused_element', None)):
            try:
                focused = backend.focused_element(wid)
            except Exception:
                focused = None
        return win, elements, focused, False
    # Fallback path without direct backend.elements()
    if callable(getattr(driver, 'look', None)):
        _, snap, _, _ = driver.look(wid, None, 1_000_000, viewer=viewer)
        elements = list(snap.elements) if snap is not None else []
        focused = next((e for e in elements if (getattr(e, 'state', None) or {}).get('focused')), None)
        return win, elements, focused, True
    snap = (getattr(driver, '_snapshots', None) or {}).get(wid)
    elements = list(snap.elements) if snap is not None else []
    focused = next((e for e in elements if (getattr(e, 'state', None) or {}).get('focused')), None)
    return win, elements, focused, False


def _read_window_state(
    driver: Any,
    window_id: int,
    viewer: Any = None,
) -> tuple[Any, list[Any], Any]:
    """Read (window_info, elements, focused_element) without capturing a screenshot when possible."""
    win, elements, focused, _ = _read_window_state_with_sync(driver, window_id, viewer=viewer)
    return win, elements, focused


def _refresh_snapshot_elements(
    driver: Any,
    window_id: int,
    elements: list[Any],
    viewer: Any = None,
    *,
    win: Any = None,
) -> None:
    """Keep the driver's snapshot elements and geometry current between steps without re-capturing screenshots."""
    snapshots = getattr(driver, '_snapshots', None)
    if not isinstance(snapshots, dict):
        return
    from cognitrix.computer import _SHOT_MAX_H, _SHOT_MAX_W, Snapshot, _snapshot_ids

    wid = int(window_id)
    old = snapshots.get(wid)
    if win is None:
        backend = getattr(driver, 'backend', None)
        if backend is not None and callable(getattr(backend, 'window', None)):
            try:
                win = backend.window(wid)
            except Exception:
                win = None

    rect = getattr(win, 'rect', None) if win is not None else None
    old_wrect = getattr(old, 'window_rect', None) if old is not None else None
    has_old_wrect = isinstance(old_wrect, (list, tuple)) and len(old_wrect) == 4
    is_cropped = bool(
        old is not None
        and has_old_wrect
        and (
            tuple(old.origin) != (int(old_wrect[0]), int(old_wrect[1]))
            or tuple(old.size) != (max(0, int(old_wrect[2] - old_wrect[0])), max(0, int(old_wrect[3] - old_wrect[1])))
        )
    )
    window_rect: tuple[int, int, int, int] | None = (
        (int(old_wrect[0]), int(old_wrect[1]), int(old_wrect[2]), int(old_wrect[3])) if has_old_wrect else None
    )
    if is_cropped and old is not None:
        if isinstance(rect, (list, tuple)) and len(rect) == 4:
            new_wrect = (int(rect[0]), int(rect[1]), int(rect[2]), int(rect[3]))
            old_wh = (int(old_wrect[2]) - int(old_wrect[0]), int(old_wrect[3]) - int(old_wrect[1]))
            new_wh = (new_wrect[2] - new_wrect[0], new_wrect[3] - new_wrect[1])
            if new_wh == old_wh:
                dx = new_wrect[0] - int(old_wrect[0])
                dy = new_wrect[1] - int(old_wrect[1])
                origin = (int(old.origin[0]) + dx, int(old.origin[1]) + dy)
                size = tuple(old.size)
                scale = old.scale
                window_rect = new_wrect
            else:
                origin, size, scale = old.origin, old.size, old.scale
        else:
            origin, size, scale = old.origin, old.size, old.scale
    elif isinstance(rect, (list, tuple)) and len(rect) == 4:
        window_rect = (int(rect[0]), int(rect[1]), int(rect[2]), int(rect[3]))
        origin = (window_rect[0], window_rect[1])
        size = (max(0, window_rect[2] - window_rect[0]), max(0, window_rect[3] - window_rect[1]))
        if old is not None and tuple(old.size) == size:
            scale = old.scale
        elif size[0] > 0 and size[1] > 0:
            scale = max(size[0] / _SHOT_MAX_W, size[1] / _SHOT_MAX_H, 1.0)
        else:
            scale = old.scale if old is not None else 1.0
    elif old is not None:
        origin, size, scale = old.origin, old.size, old.scale
    else:
        return

    new_snap = Snapshot(f's{next(_snapshot_ids)}', wid, list(elements), origin, size, scale, window_rect)
    snapshots[wid] = new_snap
    seen = getattr(driver, '_seen', None)
    if viewer is not None and isinstance(seen, dict):
        seen[(viewer, wid)] = new_snap.id


def _apply_mask(
    mask_elements: Callable[[list[Any]], list[Any]] | None,
    elements: list[Any],
    focused: Any,
) -> tuple[list[Any], Any]:
    """Apply optional secret-masking hook to elements and focused element before assertions."""
    if mask_elements is None:
        return elements, focused
    masked = list(mask_elements(list(elements)))
    if focused is None:
        return masked, None
    f_ref = getattr(focused, 'ref', None)
    if f_ref is not None:
        for idx, el in enumerate(elements):
            if getattr(el, 'ref', None) == f_ref and idx < len(masked):
                return masked, masked[idx]
    for idx, el in enumerate(elements):
        if (
            getattr(el, 'role', None) == getattr(focused, 'role', None)
            and getattr(el, 'name', None) == getattr(focused, 'name', None)
            and getattr(el, 'rect', None) == getattr(focused, 'rect', None)
            and idx < len(masked)
        ):
            return masked, masked[idx]
    masked_single = list(mask_elements([focused]))
    return masked, (masked_single[0] if masked_single else None)


def _element_matches(el: Any, spec: Any) -> bool:
    if isinstance(spec, str):
        needle = spec.lower()
        name = str(getattr(el, 'name', '') or '').lower()
        val = str(getattr(el, 'value', '') or '').lower()
        return needle in name or needle in val
    if isinstance(spec, dict):
        if 'role' in spec and spec['role'] is not None:
            if str(spec['role']).lower() != str(getattr(el, 'role', '') or '').lower():
                return False
        if 'name' in spec and spec['name'] is not None:
            if str(spec['name']).lower() not in str(getattr(el, 'name', '') or '').lower():
                return False
        if 'text' in spec and spec['text'] is not None:
            needle = str(spec['text']).lower()
            name = str(getattr(el, 'name', '') or '').lower()
            val = str(getattr(el, 'value', '') or '').lower()
            if needle not in name and needle not in val:
                return False
        if 'value' in spec and spec['value'] is not None:
            if str(spec['value']).lower() not in str(getattr(el, 'value', '') or '').lower():
                return False
        if 'enabled' in spec and spec['enabled'] is not None:
            if bool(getattr(el, 'enabled', True)) != bool(spec['enabled']):
                return False
        if isinstance(spec.get('state'), dict):
            state = getattr(el, 'state', None) or {}
            for k, v in spec['state'].items():
                if state.get(k) != v:
                    return False
        return True
    return False


def _find_matching_index(
    elements: list[Any],
    *,
    name: str | None = None,
    role: str | None = None,
    text: str | None = None,
) -> int | None:
    spec: dict[str, Any] = {}
    if name is not None:
        spec['name'] = name
    if role is not None:
        spec['role'] = role
    if text is not None:
        spec['text'] = text
    for idx, el in enumerate(elements):
        if _element_matches(el, spec):
            return idx
    return None


def _matches_any(elements: list[Any], spec: Any) -> tuple[int, Any] | None:
    if isinstance(spec, int) and not isinstance(spec, bool):
        if 0 <= spec < len(elements):
            return spec, elements[spec]
        return None
    if isinstance(spec, dict) and 'element' in spec and isinstance(spec['element'], int):
        idx = spec['element']
        if not (0 <= idx < len(elements)):
            return None
        rest = {k: v for k, v in spec.items() if k != 'element'}
        return (idx, elements[idx]) if _element_matches(elements[idx], rest) else None
    for idx, el in enumerate(elements):
        if _element_matches(el, spec):
            return idx, el
    return None


def _focused_matches(focused: Any, elements: list[Any], spec: Any) -> tuple[bool, str]:
    actual = focused
    actual_idx: int | None = None
    if actual is None:
        for idx, el in enumerate(elements):
            if (getattr(el, 'state', None) or {}).get('focused'):
                actual = el
                actual_idx = idx
                break
    else:
        f_ref = getattr(actual, 'ref', None)
        if f_ref is not None:
            for idx, el in enumerate(elements):
                if getattr(el, 'ref', None) == f_ref:
                    actual_idx = idx
                    break
        if actual_idx is None:
            a_rect = getattr(actual, 'rect', None)
            if isinstance(a_rect, (list, tuple)) and len(a_rect) == 4 and a_rect[2] > a_rect[0] and a_rect[3] > a_rect[1]:
                for idx, el in enumerate(elements):
                    if (
                        str(getattr(el, 'role', '')).lower() == str(getattr(actual, 'role', '')).lower()
                        and str(getattr(el, 'name', '')) == str(getattr(actual, 'name', ''))
                        and getattr(el, 'rect', None) == a_rect
                    ):
                        actual_idx = idx
                        break
        if actual_idx is None:
            for idx, el in enumerate(elements):
                if (
                    str(getattr(el, 'role', '')).lower() == str(getattr(actual, 'role', '')).lower()
                    and str(getattr(el, 'name', '')) == str(getattr(actual, 'name', ''))
                ):
                    actual_idx = idx
                    break

    actual_desc = (
        f'[{actual_idx}] {actual.role} {actual.name!r}'
        if actual is not None and actual_idx is not None
        else (f'{actual.role} {actual.name!r}' if actual is not None else 'none')
    )

    if isinstance(spec, bool):
        ok = (actual is not None) if spec else (actual is None)
        if not ok:
            want = 'a focused control' if spec else 'no focused control'
            return False, f'expected {want}, got {actual_desc}.'
        return True, ''
    if actual is None:
        return False, f'expected focused control matching {spec!r}, got none.'
    if isinstance(spec, int):
        if actual_idx != spec:
            return False, f'expected control [{spec}] to be focused, got {actual_desc}.'
        return True, ''
    if isinstance(spec, str):
        needle = spec.lower()
        name = str(getattr(actual, 'name', '') or '').lower()
        role = str(getattr(actual, 'role', '') or '').lower()
        if needle not in name and needle != role:
            return False, f'expected focused control matching {spec!r}, got {actual_desc}.'
        return True, ''
    if isinstance(spec, dict):
        if 'element' in spec and isinstance(spec['element'], int) and actual_idx != spec['element']:
            return False, f'expected control [{spec["element"]}] to be focused, got {actual_desc}.'
        rest = {k: v for k, v in spec.items() if k != 'element'}
        if rest and not _element_matches(actual, rest):
            return False, f'expected focused control matching {spec!r}, got {actual_desc}.'
        return True, ''
    return False, f'unsupported focused expectation {spec!r}.'


def check_expect(
    expect: dict[str, Any] | list[dict[str, Any]],
    elements: list[Any],
    focused: Any,
    win: Any,
) -> str | None:
    """Evaluate per-step accessibility assertions. Returns error string or None."""
    specs = expect if isinstance(expect, list) else [expect]
    for item in specs:
        if not isinstance(item, dict):
            return f'Each expect entry must be a dict, got {type(item).__name__}.'
        for kind, target in item.items():
            if kind not in SUPPORTED_EXPECTS:
                allowed = ', '.join(sorted(SUPPORTED_EXPECTS))
                return f'Unknown expect assertion {kind!r} (supported: {allowed}).'
            if kind == 'exists':
                targets = target if isinstance(target, list) else [target]
                for t in targets:
                    if _matches_any(elements, t) is None:
                        return f'expected control matching {t!r} to exist.'
            elif kind == 'not_exists':
                targets = target if isinstance(target, list) else [target]
                for t in targets:
                    hit = _matches_any(elements, t)
                    if hit is not None:
                        idx, el = hit
                        return f'expected control matching {t!r} not to exist, but found [{idx}] {el.role} {el.name!r}.'
            elif kind == 'value_contains':
                if isinstance(target, str):
                    needle = target.lower()
                    if not any(needle in str(getattr(el, 'value', '') or '').lower() for el in elements):
                        return f'expected a control value containing {target!r}.'
                elif isinstance(target, dict):
                    needle = str(
                        target.get('text')
                        if target.get('text') is not None
                        else (target.get('value') if target.get('value') is not None else target.get('contains', ''))
                    )
                    selector = {k: v for k, v in target.items() if k in ('element', 'name', 'role')}
                    if selector:
                        hit = _matches_any(elements, selector)
                        if hit is None:
                            return f'expected control {selector!r} with value containing {needle!r}, but control was not found.'
                        idx, el = hit
                        actual_val = str(getattr(el, 'value', '') or '')
                        if needle.lower() not in actual_val.lower():
                            return f'expected control [{idx}] value to contain {needle!r}, got {actual_val[:80]!r}.'
                    else:
                        if not any(needle.lower() in str(getattr(el, 'value', '') or '').lower() for el in elements):
                            return f'expected a control value containing {needle!r}.'
                else:
                    return f'value_contains expects a string or dict, got {type(target).__name__}.'
            elif kind == 'focused':
                ok, err = _focused_matches(focused, elements, target)
                if not ok:
                    return err
            elif kind == 'title_contains':
                needle = str(target or '')
                actual_title = str(getattr(win, 'title', '') or '')
                if needle.lower() not in actual_title.lower():
                    return f'expected window title to contain {needle!r}, got {actual_title!r}.'
    return None


def _run_sleep(
    driver: Any,
    delay_ms: int,
    stop_check: Callable[[], Any] | None,
) -> tuple[str, str, float]:
    from cognitrix.computer import CONFIRMED

    clamped = max(0, min(int(delay_ms), _MAX_WAIT_FOR_MS))
    started = time.monotonic()
    deadline = started + clamped / 1000.0
    while True:
        stopped = _check_stop(stop_check)
        if stopped:
            return 'stopped', stopped, (time.monotonic() - started) * 1000.0
        if getattr(driver, 'held_by', None):
            return 'stopped', f'{driver.held_by} has taken over this computer.', (time.monotonic() - started) * 1000.0
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(0.05, remaining))
    elapsed_ms = (time.monotonic() - started) * 1000.0
    return CONFIRMED, f'Waited {clamped}ms.', elapsed_ms


def _run_wait_for(
    driver: Any,
    window_id: int,
    step: StepSpec,
    profile: PacingProfile,
    stop_check: Callable[[], Any] | None,
    viewer: Any,
    mask_elements: Callable[[list[Any]], list[Any]] | None = None,
) -> tuple[str, str, float]:
    """Poll until the wait_for target (element/text/title/expect) appears or timeout expires."""
    from cognitrix.computer import CONFIRMED, FAILED

    raw_timeout = step.timeout_ms if step.timeout_ms is not None else step.ms
    timeout_ms = profile.settle_timeout_ms if raw_timeout is None else max(0, min(raw_timeout, _MAX_WAIT_FOR_MS))
    poll_s = max(0.005, profile.settle_poll_s) if timeout_ms > 0 else 0.0
    if getattr(driver, 'settle_s', None) == 0 and raw_timeout is None:
        poll_s = 0.005

    started = time.monotonic()
    deadline = started + timeout_ms / 1000.0

    def _condition_met(win: Any, elements: list[Any], focused: Any) -> tuple[bool, str]:
        if step.title is not None:
            actual_title = str(getattr(win, 'title', '') or '')
            if step.title.lower() not in actual_title.lower():
                return False, f'window title {actual_title!r} does not contain {step.title!r}'
        if step.text is not None:
            needle = step.text.lower()
            title_hit = needle in str(getattr(win, 'title', '') or '').lower()
            el_hit = any(
                needle in str(getattr(e, 'name', '') or '').lower()
                or needle in str(getattr(e, 'value', '') or '').lower()
                for e in elements
            )
            if not (title_hit or el_hit):
                return False, f'text {step.text!r} not found'
        if step.element is not None:
            if isinstance(step.element, int) and not isinstance(step.element, bool):
                if not (0 <= step.element < len(elements)):
                    return False, f'element [{step.element}] not present'
            else:
                if _matches_any(elements, str(step.element)) is None:
                    return False, f'element {step.element!r} not found'
        if step.name is not None or step.role is not None:
            if _find_matching_index(elements, name=step.name, role=step.role) is None:
                return False, f'control (name={step.name!r}, role={step.role!r}) not found'
        if step.expect is not None:
            err = check_expect(step.expect, elements, focused, win)
            if err is not None:
                return False, err
        return True, 'condition met'

    if (
        step.title is None
        and step.text is None
        and step.element is None
        and step.name is None
        and step.role is None
        and step.expect is None
    ):
        if step.ms is not None:
            return _run_sleep(driver, step.ms, stop_check)
        return FAILED, 'wait_for requires element, name, role, text, title, or expect.', 0.0

    last_reason = 'timed out'
    while True:
        stopped = _check_stop(stop_check)
        if stopped:
            return 'stopped', stopped, (time.monotonic() - started) * 1000.0
        if getattr(driver, 'held_by', None):
            return 'stopped', f'{driver.held_by} has taken over this computer.', (time.monotonic() - started) * 1000.0
        win, elements, focused, synced = _read_window_state_with_sync(driver, window_id, viewer=viewer, refresh=False)
        eval_elements, eval_focused = _apply_mask(mask_elements, elements, focused)
        met, reason = _condition_met(win, eval_elements, eval_focused)
        elapsed_ms = (time.monotonic() - started) * 1000.0
        if met:
            if win is not None:
                if callable(getattr(driver, 'elements', None)):
                    _read_window_state_with_sync(driver, window_id, viewer=viewer, refresh=True)
                elif not synced:
                    _refresh_snapshot_elements(driver, window_id, elements, viewer=viewer, win=win)
            return CONFIRMED, f'Wait condition met in {round(elapsed_ms)}ms.', elapsed_ms
        last_reason = reason
        now = time.monotonic()
        if now >= deadline:
            if win is not None and not synced and not callable(getattr(driver, 'elements', None)):
                _refresh_snapshot_elements(driver, window_id, elements, viewer=viewer, win=win)
            return FAILED, f'Timed out after {timeout_ms}ms waiting: {last_reason}.', elapsed_ms
        remaining = deadline - now
        if poll_s > 0:
            time.sleep(min(poll_s, remaining))


def _resolve_step_element_index(
    driver: Any,
    window_id: int,
    step: StepSpec,
    viewer: Any,
    mask_elements: Callable[[list[Any]], list[Any]] | None = None,
) -> tuple[int | None, str | None]:
    """Resolve an element index from step.element (int or name str) or step.name/role."""
    if isinstance(step.element, int) and not isinstance(step.element, bool):
        return step.element, None
    name = step.element if isinstance(step.element, str) else step.name
    if name is None and step.role is None:
        return None, None
    win, elements, _, synced = _read_window_state_with_sync(driver, window_id, viewer=viewer, refresh=True)
    eval_elements, _ = _apply_mask(mask_elements, elements, None)
    idx = _find_matching_index(eval_elements, name=name, role=step.role)
    if idx is None:
        return None, f'No control matching name={name!r}, role={step.role!r}.'
    if not synced:
        _refresh_snapshot_elements(driver, window_id, elements, viewer=viewer, win=win)
    return idx, None


def _has_held_modifiers(driver: Any) -> bool:
    fn = getattr(driver, '_held_modifier_keys', None)
    if callable(fn):
        res = fn()
        if isinstance(res, (list, tuple, set, frozenset)):
            return bool(res)
    hk = getattr(driver, 'held_keys', None)
    if callable(hk):
        res = hk()
        if isinstance(res, (list, tuple, set, frozenset)):
            return any(
                str(k).strip().lower() in ('shift', 'ctrl', 'control', 'alt', 'option', 'meta', 'cmd', 'command', 'win', 'super')
                for k in res
            )
    return False


def _execute_one_step(
    driver: Any,
    window_id: int,
    step: StepSpec,
    profile: PacingProfile,
    step_pacing: PacingProfile | None,
    stop_check: Callable[[], Any] | None,
    viewer: Any,
    mask_elements: Callable[[list[Any]], list[Any]] | None = None,
) -> tuple[str, str, float | None]:
    from cognitrix.computer import FAILED

    action = step.action
    if action == 'wait_for':
        return _run_wait_for(driver, window_id, step, profile, stop_check, viewer, mask_elements=mask_elements)

    if action in ('sleep', 'wait'):
        delay_ms = step.ms if step.ms is not None else (step.timeout_ms if step.timeout_ms is not None else 500)
        return _run_sleep(driver, delay_ms, stop_check)

    if action == 'click':
        idx, err = _resolve_step_element_index(driver, window_id, step, viewer, mask_elements=mask_elements)
        if err is not None:
            return FAILED, err, None
        if idx is not None:
            needs_point_click = (
                step.element_action == 'click'
                and (
                    (step.button or 'left').strip().lower() != 'left'
                    or bool(step.double)
                    or int(step.clicks) != 1
                    or bool(step.modifiers)
                    or _has_held_modifiers(driver)
                )
            )
            if needs_point_click:
                snap = (getattr(driver, '_snapshots', None) or {}).get(int(window_id))
                el = (
                    snap.elements[idx]
                    if snap is not None and 0 <= idx < len(getattr(snap, 'elements', ()))
                    else None
                )
                rect = getattr(el, 'rect', None) if el is not None else None
                if snap is not None and rect and len(rect) == 4 and rect[2] > rect[0] and rect[3] > rect[1]:
                    scale = float(getattr(snap, 'scale', 1.0) or 1.0)
                    origin = getattr(snap, 'origin', (0, 0)) or (0, 0)
                    ix = ((rect[0] + rect[2]) / 2.0 - origin[0]) / scale
                    iy = ((rect[1] + rect[3]) / 2.0 - origin[1]) / scale
                    res = _call_with_supported(
                        driver.click_point,
                        window_id,
                        ix,
                        iy,
                        step.button,
                        step.double,
                        viewer=viewer,
                        use_screen=step.use_screen,
                        observe=False,
                        pacing=step_pacing,
                        clicks=step.clicks,
                        modifiers=step.modifiers,
                    )
                    return res.status, res.message, getattr(res, 'settled_ms', None)
                return (
                    FAILED,
                    'Cannot perform non-default click (button/double/clicks/modifiers) without valid element bounds and snapshot.',
                    None,
                )
            res = _call_with_supported(
                driver.act_on_element,
                window_id,
                idx,
                step.element_action,
                viewer=viewer,
                use_screen=step.use_screen,
                observe=False,
                pacing=step_pacing,
            )
            return res.status, res.message, getattr(res, 'settled_ms', None)
        if step.x is not None and step.y is not None:
            res = _call_with_supported(
                driver.click_point,
                window_id,
                step.x,
                step.y,
                step.button,
                step.double,
                viewer=viewer,
                use_screen=step.use_screen,
                observe=False,
                pacing=step_pacing,
                clicks=step.clicks,
                modifiers=step.modifiers,
            )
            return res.status, res.message, getattr(res, 'settled_ms', None)
        return FAILED, 'click step requires element, name/role, or x and y.', None

    if action == 'move':
        if step.x is None or step.y is None:
            return FAILED, 'move step requires x and y.', None
        res = _call_with_supported(
            driver.move_pointer,
            window_id,
            step.x,
            step.y,
            use_screen=step.use_screen,
            viewer=viewer,
            observe=False,
            pacing=step_pacing,
        )
        return res.status, res.message, getattr(res, 'settled_ms', None)

    if action == 'drag':
        if step.from_x is None or step.from_y is None or step.to_x is None or step.to_y is None:
            return FAILED, 'drag step requires from_x, from_y, to_x, and to_y.', None
        res = _call_with_supported(
            driver.drag,
            window_id,
            step.from_x,
            step.from_y,
            step.to_x,
            step.to_y,
            button=step.button,
            duration_ms=step.duration_ms,
            steps=step.steps,
            use_screen=step.use_screen,
            viewer=viewer,
            observe=False,
            pacing=step_pacing,
        )
        return res.status, res.message, getattr(res, 'settled_ms', None)

    if action in ('mouse_down', 'mouse_up'):
        if step.x is None or step.y is None:
            return FAILED, f'{action} step requires x and y.', None
        btn_action = 'down' if action == 'mouse_down' else 'up'
        res = _call_with_supported(
            driver.mouse_button,
            window_id,
            btn_action,
            step.x,
            step.y,
            button=step.button,
            use_screen=step.use_screen,
            viewer=viewer,
            observe=False,
            pacing=step_pacing,
        )
        return res.status, res.message, getattr(res, 'settled_ms', None)

    if action in ('key_down', 'key_up'):
        if not step.keys:
            return FAILED, f'{action} step requires keys.', None
        key_action = 'down' if action == 'key_down' else 'up'
        res = _call_with_supported(
            driver.key_hold,
            window_id,
            step.keys,
            key_action,
            use_screen=step.use_screen,
            viewer=viewer,
            observe=False,
            pacing=step_pacing,
        )
        return res.status, res.message, getattr(res, 'settled_ms', None)

    if action == 'set_text':
        if step.text is None:
            return FAILED, 'set_text step requires text.', None
        idx, err = _resolve_step_element_index(driver, window_id, step, viewer, mask_elements=mask_elements)
        if err is not None:
            return FAILED, err, None
        res = _call_with_supported(
            driver.set_text,
            window_id,
            step.text,
            idx,
            viewer=viewer,
            observe=False,
            pacing=step_pacing,
        )
        return res.status, res.message, getattr(res, 'settled_ms', None)

    if action == 'type':
        if step.text is None:
            return FAILED, 'type step requires text.', None
        res = _call_with_supported(
            driver.type_text,
            window_id,
            step.text,
            step.x,
            step.y,
            viewer=viewer,
            use_screen=step.use_screen,
            observe=False,
            pacing=step_pacing,
        )
        return res.status, res.message, getattr(res, 'settled_ms', None)

    if action == 'press_key':
        if not step.keys:
            return FAILED, 'press_key step requires keys.', None
        res = _call_with_supported(
            driver.press_key,
            window_id,
            step.keys,
            use_screen=step.use_screen,
            viewer=viewer,
            observe=False,
            pacing=step_pacing,
            repeat=step.repeat,
        )
        return res.status, res.message, getattr(res, 'settled_ms', None)

    if action == 'scroll':
        idx, err = _resolve_step_element_index(driver, window_id, step, viewer, mask_elements=mask_elements)
        if err is not None:
            return FAILED, err, None
        res = _call_with_supported(
            driver.scroll,
            window_id,
            step.direction,
            step.amount,
            idx,
            x=step.x,
            y=step.y,
            use_screen=step.use_screen,
            viewer=viewer,
            observe=False,
            pacing=step_pacing,
        )
        return res.status, res.message, getattr(res, 'settled_ms', None)

    if action == 'manage_window':
        win_act = str(step.window_action or step.name or step.text or '').strip().lower()
        if not win_act:
            return FAILED, 'manage_window step requires window_action (or name).', None
        if win_act in ('navigate', 'back', 'forward', 'reload'):
            res = manage_window_navigation(
                driver,
                window_id,
                win_act,
                url=step.url or step.text,
                viewer=viewer,
                pacing=step_pacing,
            )
            return res.status, res.message, getattr(res, 'settled_ms', None)
        res = _call_with_supported(
            driver.manage_window,
            window_id,
            win_act,
            x=None if step.x is None else int(step.x),
            y=None if step.y is None else int(step.y),
            width=step.width,
            height=step.height,
            viewer=viewer,
        )
        return res.status, res.message, getattr(res, 'settled_ms', None)

    return FAILED, f'Unsupported action {action!r}.', None


def manage_window_navigation(
    driver: Any,
    window_id: int,
    act: str,
    url: str | None = None,
    *,
    viewer: Any = None,
    pacing: Any = None,
) -> Any:
    """Handle browser navigation actions (navigate/back/forward/reload) via keyboard shortcuts."""
    import sys
    from cognitrix.computer import ActionResult, FAILED, NEEDS_SCREEN

    is_macos = not getattr(driver, 'sandbox', False) and sys.platform == 'darwin'
    if act == 'navigate':
        clean_url = str(url or '').strip()
        if not clean_url:
            return ActionResult(FAILED, "manage_window with action='navigate' requires url.")
        addr_key = 'cmd+l' if is_macos else 'ctrl+l'
        focus_res = _call_with_supported(
            driver.press_key,
            window_id,
            addr_key,
            use_screen=True,
            viewer=viewer,
            observe=False,
            pacing=pacing,
        )
        if getattr(focus_res, 'status', None) in (FAILED, NEEDS_SCREEN, 'stopped', 'blocked'):
            return focus_res
        return _call_with_supported(
            driver.type_text,
            window_id,
            clean_url + '\n',
            use_screen=True,
            viewer=viewer,
            observe=False,
            pacing=pacing,
        )
    key_map = (
        {'back': 'cmd+[', 'forward': 'cmd+]', 'reload': 'cmd+r'}
        if is_macos
        else {'back': 'alt+left', 'forward': 'alt+right', 'reload': 'f5'}
    )
    key = key_map.get(act)
    if not key:
        return ActionResult(FAILED, f'Unsupported navigation action {act!r}.')
    return _call_with_supported(
        driver.press_key,
        window_id,
        key,
        use_screen=True,
        viewer=viewer,
        observe=False,
        pacing=pacing,
    )


def _final_observe(
    driver: Any,
    window_id: int,
    before_elements: list[Any],
    focused_before: Any,
    profile: PacingProfile,
    viewer: Any,
) -> tuple[str, str | None, str, str | None, list[Any] | None]:
    """Capture a single end-of-plan diff and compact screenshot, refreshing the snapshot."""
    if getattr(driver, 'held_by', None):
        return '', None, 'image/jpeg', None, None

    from cognitrix.computer import CONFIRMED, ActionResult

    observe_fn = getattr(driver, '_observe_window', None)
    backend = getattr(driver, 'backend', None)
    if callable(observe_fn) and backend is not None and callable(getattr(backend, 'window', None)):
        try:
            win = backend.window(int(window_id))
            if win is None:
                return 'Window closed.', None, 'image/jpeg', None, []
            dummy = ActionResult(CONFIRMED, '')
            observed = observe_fn(
                win,
                before_elements,
                focused_before,
                dummy,
                viewer=viewer,
                pacing=profile,
            )
            return (
                observed.diff_text,
                observed.image_b64,
                observed.image_mime,
                observed.snapshot_id,
                observed.elements_after,
            )
        except Exception:
            logger.debug('batch final observe failed', exc_info=True)

    # Fallback for RemoteDriver or lightweight test stubs
    if callable(getattr(driver, 'look', None)):
        try:
            import base64
            import io

            image, snap, _, _ = driver.look(int(window_id), None, 1_000_000, viewer=viewer)
            elements_after = list(snap.elements) if snap is not None else []
            focused_after = next((e for e in elements_after if (getattr(e, 'state', None) or {}).get('focused')), None)
            diff = diff_elements(
                before_elements,
                elements_after,
                focused_before=focused_before,
                focused_after=focused_after,
            )
            image_b64 = None
            if image is not None:
                # Keep driver.look()'s image dimensions and snapshot scale untouched:
                # for RemoteDriver, the worker owns the authoritative snapshot scale
                # and mutating client-only scale causes click/masking offsets.
                buf = io.BytesIO()
                image.convert('RGB').save(buf, format='JPEG', quality=75)
                image_b64 = base64.b64encode(buf.getvalue()).decode()
            return (
                format_diff(diff),
                image_b64,
                'image/jpeg',
                snap.id if snap is not None else None,
                elements_after,
            )
        except Exception:
            logger.debug('batch fallback look failed', exc_info=True)

    win, elements_after, focused_after = _read_window_state(driver, window_id, viewer=viewer)
    if win is None and not elements_after:
        return '', None, 'image/jpeg', None, None
    diff = diff_elements(
        before_elements,
        elements_after,
        focused_before=focused_before,
        focused_after=focused_after,
    )
    snap = (getattr(driver, '_snapshots', None) or {}).get(int(window_id))
    return format_diff(diff), None, 'image/jpeg', snap.id if snap is not None else None, elements_after


def execute_action_plan(
    driver: Any,
    window_id: int,
    steps: Sequence[StepSpec | dict[str, Any]],
    *,
    pacing: str | PacingProfile | None = None,
    safety_check: Callable[..., Any] | None = None,
    stop_check: Callable[[], Any] | None = None,
    mask_elements: Callable[[list[Any]], list[Any]] | None = None,
    resolve_point: Callable[[float, float], tuple[float, float]] | None = None,
    viewer: Any = None,
) -> BatchPlanResult:
    """Execute a short multi-step UI plan locally with per-step a11y checks.

    Enforces ``pacing.max_batch_steps``, runs ``stop_check`` and optional
    ``safety_check`` before every step, settles each step via the driver's
    change-detection wait, evaluates optional ``expect`` assertions, and stops
    immediately on mismatch, error, or safety/stop refusal.
    """
    from cognitrix.computer import FAILED, NEEDS_SCREEN

    started = time.monotonic()
    profile = current_pacing(pacing)
    raw_steps = list(steps or [])
    total = len(raw_steps)

    if total == 0:
        return BatchPlanResult(
            ok=False,
            steps_completed=0,
            steps_total=0,
            stopped_reason='Action plan has no steps.',
            pacing=profile.name,
            elapsed_ms=(time.monotonic() - started) * 1000.0,
        )

    if total > profile.max_batch_steps:
        return BatchPlanResult(
            ok=False,
            steps_completed=0,
            steps_total=total,
            stopped_reason=(
                f'Plan has {total} steps, exceeding the {profile.name} pacing limit '
                f'of {profile.max_batch_steps} steps.'
            ),
            pacing=profile.name,
            elapsed_ms=(time.monotonic() - started) * 1000.0,
        )

    parsed: list[StepSpec] = []
    for idx, raw in enumerate(raw_steps):
        try:
            spec = StepSpec.from_dict(raw)
        except (ValueError, TypeError) as exc:
            return BatchPlanResult(
                ok=False,
                steps_completed=0,
                steps_total=total,
                stopped_reason=f'Step {idx + 1} invalid: {exc}',
                pacing=profile.name,
                elapsed_ms=(time.monotonic() - started) * 1000.0,
            )
        if spec.action not in SUPPORTED_ACTIONS:
            allowed = ', '.join(sorted(SUPPORTED_ACTIONS))
            return BatchPlanResult(
                ok=False,
                steps_completed=0,
                steps_total=total,
                stopped_reason=f'Step {idx + 1} has unsupported action {spec.action!r} (supported: {allowed}).',
                pacing=profile.name,
                elapsed_ms=(time.monotonic() - started) * 1000.0,
            )
        parsed.append(spec)

    # Capture pre-plan baseline so the final diff reflects the whole batch.
    snap_before = (getattr(driver, '_snapshots', None) or {}).get(int(window_id))
    if snap_before is not None:
        before_elements = list(snap_before.elements)
        backend = getattr(driver, 'backend', None)
        focused_before = None
        if backend is not None and callable(getattr(backend, 'focused_element', None)):
            try:
                focused_before = backend.focused_element(int(window_id))
            except Exception:
                focused_before = None
    else:
        _, before_elements, focused_before = _read_window_state(driver, window_id, viewer=viewer)

    step_pacing = profile if pacing is not None else None
    outcomes: list[StepOutcome] = []
    completed = 0
    stopped_reason: str | None = None
    held_buttons: dict[str, tuple[float, float, bool]] = {}
    held_keys: dict[str, bool] = {}

    def _release_batch_holds() -> None:
        for key, use_scr in list(reversed(list(held_keys.items()))):
            try:
                _call_with_supported(
                    driver.key_hold,
                    int(window_id),
                    key,
                    'up',
                    use_screen=use_scr,
                    viewer=viewer,
                    observe=False,
                )
            except Exception:
                logger.debug('batch cleanup key_up failed for %s', key, exc_info=True)
        held_keys.clear()
        for btn, (hx, hy, use_scr) in list(reversed(list(held_buttons.items()))):
            try:
                _call_with_supported(
                    driver.mouse_button,
                    int(window_id),
                    'up',
                    hx,
                    hy,
                    button=btn,
                    use_screen=use_scr,
                    viewer=viewer,
                    observe=False,
                )
            except Exception:
                logger.debug('batch cleanup mouse_up failed for %s', btn, exc_info=True)
        held_buttons.clear()
        release_fn = getattr(driver, '_release_screen_holds', None)
        if callable(release_fn):
            try:
                release_fn(restore=True)
            except Exception:
                logger.debug('batch cleanup _release_screen_holds failed', exc_info=True)

    try:
      for idx, step in enumerate(parsed):
        stop_msg = _check_stop(stop_check)
        if stop_msg:
            outcomes.append(StepOutcome(idx, step.action, 'stopped', stop_msg, ok=False, label=step.label))
            stopped_reason = stop_msg
            break

        if getattr(driver, 'held_by', None):
            msg = f'{driver.held_by} has taken over this computer.'
            outcomes.append(StepOutcome(idx, step.action, 'stopped', msg, ok=False, label=step.label))
            stopped_reason = msg
            break

        # Convert normalized step coordinates lazily against the current snapshot right before each step runs.
        exec_step = step
        if resolve_point is not None and step.action != 'manage_window':
            try:
                updates: dict[str, Any] = {}
                if step.x is not None and step.y is not None:
                    updates['x'], updates['y'] = resolve_point(step.x, step.y)
                if step.from_x is not None and step.from_y is not None:
                    updates['from_x'], updates['from_y'] = resolve_point(step.from_x, step.from_y)
                if step.to_x is not None and step.to_y is not None:
                    updates['to_x'], updates['to_y'] = resolve_point(step.to_x, step.to_y)
                if updates:
                    exec_step = dataclasses.replace(step, **updates)
            except Exception as exc:
                msg = str(exc) or type(exc).__name__
                outcomes.append(StepOutcome(idx, step.action, FAILED, msg, ok=False, label=step.label))
                stopped_reason = f'Step {idx + 1} ({step.action}) error: {msg}'
                break

        win_now = None
        backend = getattr(driver, 'backend', None)
        if backend is not None and callable(getattr(backend, 'window', None)):
            try:
                win_now = backend.window(int(window_id))
            except Exception:
                win_now = None

        safety_msg = _run_safety(safety_check, exec_step, idx, win_now)
        if safety_msg:
            outcomes.append(StepOutcome(idx, step.action, 'blocked', safety_msg, ok=False, label=step.label))
            stopped_reason = safety_msg
            break

        try:
            status, message, settled_ms = _execute_one_step(
                driver,
                int(window_id),
                exec_step,
                profile,
                step_pacing,
                stop_check,
                viewer,
                mask_elements=mask_elements,
            )
        except Exception as exc:
            msg = str(exc) or type(exc).__name__
            outcomes.append(StepOutcome(idx, step.action, FAILED, msg, ok=False, label=step.label))
            stopped_reason = f'Step {idx + 1} ({step.action}) error: {msg}'
            break

        if status in (FAILED, NEEDS_SCREEN, 'stopped', 'blocked'):
            outcomes.append(
                StepOutcome(
                    idx,
                    step.action,
                    status,
                    message,
                    ok=False,
                    settled_ms=settled_ms,
                    label=step.label,
                )
            )
            stopped_reason = f'Step {idx + 1} ({step.action}) {status}: {message}'
            break

        if exec_step.action == 'mouse_down' and exec_step.x is not None and exec_step.y is not None:
            held_buttons[str(exec_step.button or 'left').strip().lower()] = (
                exec_step.x, exec_step.y, bool(exec_step.use_screen),
            )
        elif exec_step.action == 'move' and exec_step.x is not None and exec_step.y is not None and held_buttons:
            for btn, (_, _, use_scr) in list(held_buttons.items()):
                held_buttons[btn] = (exec_step.x, exec_step.y, use_scr)
        elif exec_step.action == 'drag' and exec_step.to_x is not None and exec_step.to_y is not None and held_buttons:
            for btn, (_, _, use_scr) in list(held_buttons.items()):
                held_buttons[btn] = (exec_step.to_x, exec_step.to_y, use_scr)
        elif exec_step.action == 'mouse_up':
            held_buttons.pop(str(exec_step.button or 'left').strip().lower(), None)
        elif exec_step.action == 'key_down' and exec_step.keys:
            held_keys[str(exec_step.keys)] = bool(exec_step.use_screen)
        elif exec_step.action == 'key_up' and exec_step.keys:
            held_keys.pop(str(exec_step.keys), None)

        assertion_ok: bool | None = None
        assertion_err: str | None = None
        # Refresh elements after the step for assertions or subsequent steps.
        needs_state = (step.expect is not None and step.action != 'wait_for') or (idx + 1 < total)
        if needs_state:
            win_after, elements_after, focused_after, synced = _read_window_state_with_sync(
                driver, window_id, viewer=viewer, refresh=True
            )
            if win_after is not None and not synced:
                _refresh_snapshot_elements(driver, window_id, elements_after, viewer=viewer, win=win_after)
            if step.expect is not None and step.action != 'wait_for':
                eval_elements, eval_focused = _apply_mask(mask_elements, elements_after, focused_after)
                assertion_err = check_expect(step.expect, eval_elements, eval_focused, win_after)
                assertion_ok = assertion_err is None
                if not assertion_ok:
                    outcomes.append(
                        StepOutcome(
                            idx,
                            step.action,
                            'assertion_failed',
                            message,
                            ok=False,
                            settled_ms=settled_ms,
                            assertion_ok=False,
                            assertion_error=assertion_err,
                            label=step.label,
                        )
                    )
                    stopped_reason = f'Step {idx + 1} ({step.action}) assertion failed: {assertion_err}'
                    break
        elif step.expect is not None and step.action == 'wait_for':
            assertion_ok = True

        outcomes.append(
            StepOutcome(
                idx,
                step.action,
                status,
                message,
                ok=True,
                settled_ms=settled_ms,
                assertion_ok=assertion_ok,
                label=step.label,
            )
        )
        completed += 1

    except Exception:
        _release_batch_holds()
        raise
    else:
        if stopped_reason is not None and (held_buttons or held_keys):
            _release_batch_holds()

    diff_text, image_b64, image_mime, snapshot_id, elements_after = _final_observe(
        driver, int(window_id), before_elements, focused_before, profile, viewer
    )

    elapsed_ms = round((time.monotonic() - started) * 1000.0, 1)
    return BatchPlanResult(
        ok=stopped_reason is None and completed == total,
        steps_completed=completed,
        steps_total=total,
        outcomes=outcomes,
        stopped_reason=stopped_reason,
        diff_text=diff_text,
        image_b64=image_b64,
        image_mime=image_mime,
        snapshot_id=snapshot_id,
        elements_after=elements_after,
        pacing=profile.name,
        elapsed_ms=elapsed_ms,
    )


__all__ = [
    'BatchPlanResult',
    'SUPPORTED_ACTIONS',
    'SUPPORTED_EXPECTS',
    'StepOutcome',
    'StepSpec',
    'check_expect',
    'execute_action_plan',
    'manage_window_navigation',
]
