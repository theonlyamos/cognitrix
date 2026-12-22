"""Batched action plans for background computer use.

Executes a short sequence of UI steps locally with change-detection settle
waits, per-step accessibility-tree assertions, and pre-step stop/safety checks.
Stops immediately on the first failure, assertion mismatch, or safety block,
returning a structured trace together with a single final diff and screenshot.
"""
from __future__ import annotations

import inspect
import logging
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

from cognitrix.computer.diff import diff_elements, format_diff
from cognitrix.computer.pacing import PacingProfile, current_pacing

logger = logging.getLogger('cognitrix.computer')

SUPPORTED_ACTIONS = frozenset({'click', 'set_text', 'type', 'press_key', 'scroll', 'wait_for'})
SUPPORTED_EXPECTS = frozenset({'exists', 'not_exists', 'value_contains', 'focused', 'title_contains'})

_MAX_WAIT_FOR_MS = 30_000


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
    button: str = 'left'
    double: bool = False
    direction: str = 'down'
    amount: int = 3
    title: str | None = None
    use_screen: bool = False
    element_action: str = 'click'
    timeout_ms: int | None = None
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
        x_val = float(raw['x']) if raw.get('x') is not None else None
        y_val = float(raw['y']) if raw.get('y') is not None else None
        amount_val = int(raw['amount']) if raw.get('amount') is not None else 3
        return cls(
            action=action,
            element=element,
            name=str(raw['name']) if raw.get('name') is not None else None,
            role=str(raw['role']) if raw.get('role') is not None else None,
            text=str(text) if text is not None else None,
            keys=str(keys) if keys is not None else None,
            x=x_val,
            y=y_val,
            button=str(raw.get('button') or 'left'),
            double=bool(raw.get('double', False)),
            direction=str(raw.get('direction') or 'down'),
            amount=amount_val,
            title=str(raw['title']) if raw.get('title') is not None else None,
            use_screen=bool(raw.get('use_screen', False)),
            element_action=str(element_action),
            timeout_ms=timeout_ms,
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


def _read_window_state(
    driver: Any,
    window_id: int,
    viewer: Any = None,
) -> tuple[Any, list[Any], Any]:
    """Read (window_info, elements, focused_element) without capturing a screenshot when possible."""
    backend = getattr(driver, 'backend', None)
    win = None
    if backend is not None and callable(getattr(backend, 'window', None)):
        try:
            win = backend.window(int(window_id))
        except Exception:
            win = None
    if backend is not None and callable(getattr(backend, 'elements', None)):
        elements = list(backend.elements(int(window_id))) if win is not None else []
        focused = None
        if win is not None and callable(getattr(backend, 'focused_element', None)):
            try:
                focused = backend.focused_element(int(window_id))
            except Exception:
                focused = None
        return win, elements, focused
    # RemoteDriver / fallback path without direct backend.elements()
    if callable(getattr(driver, 'look', None)):
        _, snap, _, _ = driver.look(int(window_id), None, 1_000_000, viewer=viewer)
        elements = list(snap.elements) if snap is not None else []
        focused = next((e for e in elements if (getattr(e, 'state', None) or {}).get('focused')), None)
        return win, elements, focused
    snap = (getattr(driver, '_snapshots', None) or {}).get(int(window_id))
    elements = list(snap.elements) if snap is not None else []
    focused = next((e for e in elements if (getattr(e, 'state', None) or {}).get('focused')), None)
    return win, elements, focused


def _refresh_snapshot_elements(driver: Any, window_id: int, elements: list[Any], viewer: Any = None) -> None:
    """Keep the driver's snapshot elements current between steps without re-capturing screenshots."""
    snapshots = getattr(driver, '_snapshots', None)
    if not isinstance(snapshots, dict):
        return
    from cognitrix.computer import Snapshot, _snapshot_ids

    old = snapshots.get(int(window_id))
    if old is not None:
        origin, size, scale = old.origin, old.size, old.scale
    else:
        backend = getattr(driver, 'backend', None)
        win = backend.window(int(window_id)) if backend is not None and callable(getattr(backend, 'window', None)) else None
        if win is None:
            return
        origin = (int(win.rect[0]), int(win.rect[1]))
        size = (max(0, int(win.rect[2] - win.rect[0])), max(0, int(win.rect[3] - win.rect[1])))
        scale = 1.0

    new_snap = Snapshot(f's{next(_snapshot_ids)}', int(window_id), list(elements), origin, size, scale)
    snapshots[int(window_id)] = new_snap
    seen = getattr(driver, '_seen', None)
    if viewer is not None and isinstance(seen, dict):
        seen[(viewer, int(window_id))] = new_snap.id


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
        for idx, el in enumerate(elements):
            if (f_ref is not None and getattr(el, 'ref', None) == f_ref) or (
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


def _run_wait_for(
    driver: Any,
    window_id: int,
    step: StepSpec,
    profile: PacingProfile,
    stop_check: Callable[[], Any] | None,
    viewer: Any,
) -> tuple[str, str, float]:
    """Poll until the wait_for target (element/text/title/expect) appears or timeout expires."""
    from cognitrix.computer import CONFIRMED, FAILED

    timeout_ms = profile.settle_timeout_ms if step.timeout_ms is None else max(0, min(step.timeout_ms, _MAX_WAIT_FOR_MS))
    poll_s = max(0.005, profile.settle_poll_s) if timeout_ms > 0 else 0.0
    if getattr(driver, 'settle_s', None) == 0 and step.timeout_ms is None:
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
        return FAILED, 'wait_for requires element, name, role, text, title, or expect.', 0.0

    last_reason = 'timed out'
    while True:
        stopped = _check_stop(stop_check)
        if stopped:
            return 'stopped', stopped, (time.monotonic() - started) * 1000.0
        if getattr(driver, 'held_by', None):
            return 'stopped', f'{driver.held_by} has taken over this computer.', (time.monotonic() - started) * 1000.0
        win, elements, focused = _read_window_state(driver, window_id, viewer=viewer)
        if win is not None:
            _refresh_snapshot_elements(driver, window_id, elements, viewer=viewer)
        met, reason = _condition_met(win, elements, focused)
        elapsed_ms = (time.monotonic() - started) * 1000.0
        if met:
            return CONFIRMED, f'Wait condition met in {round(elapsed_ms)}ms.', elapsed_ms
        last_reason = reason
        now = time.monotonic()
        if now >= deadline:
            return FAILED, f'Timed out after {timeout_ms}ms waiting: {last_reason}.', elapsed_ms
        remaining = deadline - now
        if poll_s > 0:
            time.sleep(min(poll_s, remaining))


def _resolve_step_element_index(
    driver: Any,
    window_id: int,
    step: StepSpec,
    viewer: Any,
) -> tuple[int | None, str | None]:
    """Resolve an element index from step.element (int or name str) or step.name/role."""
    if isinstance(step.element, int) and not isinstance(step.element, bool):
        return step.element, None
    name = step.element if isinstance(step.element, str) else step.name
    if name is None and step.role is None:
        return None, None
    _, elements, _ = _read_window_state(driver, window_id, viewer=viewer)
    idx = _find_matching_index(elements, name=name, role=step.role)
    if idx is None:
        return None, f'No control matching name={name!r}, role={step.role!r}.'
    _refresh_snapshot_elements(driver, window_id, elements, viewer=viewer)
    return idx, None


def _execute_one_step(
    driver: Any,
    window_id: int,
    step: StepSpec,
    profile: PacingProfile,
    step_pacing: PacingProfile | None,
    stop_check: Callable[[], Any] | None,
    viewer: Any,
) -> tuple[str, str, float | None]:
    from cognitrix.computer import FAILED

    action = step.action
    if action == 'wait_for':
        return _run_wait_for(driver, window_id, step, profile, stop_check, viewer)

    if action == 'click':
        idx, err = _resolve_step_element_index(driver, window_id, step, viewer)
        if err is not None:
            return FAILED, err, None
        if idx is not None:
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
            )
            return res.status, res.message, getattr(res, 'settled_ms', None)
        return FAILED, 'click step requires element, name/role, or x and y.', None

    if action == 'set_text':
        if step.text is None:
            return FAILED, 'set_text step requires text.', None
        idx, err = _resolve_step_element_index(driver, window_id, step, viewer)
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
        )
        return res.status, res.message, getattr(res, 'settled_ms', None)

    if action == 'scroll':
        idx, err = _resolve_step_element_index(driver, window_id, step, viewer)
        if err is not None:
            return FAILED, err, None
        res = _call_with_supported(
            driver.scroll,
            window_id,
            step.direction,
            step.amount,
            idx,
            viewer=viewer,
            observe=False,
            pacing=step_pacing,
        )
        return res.status, res.message, getattr(res, 'settled_ms', None)

    return FAILED, f'Unsupported action {action!r}.', None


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
                w, h = image.size
                extra_scale = max(w / max(1, profile.observe_max_dim), h / max(1, profile.observe_max_dim), 1.0)
                obs = (
                    image.resize((max(1, round(w / extra_scale)), max(1, round(h / extra_scale))))
                    if extra_scale > 1.0
                    else image
                )
                if snap is not None and extra_scale > 1.0:
                    from cognitrix.computer import Snapshot
                    snapshots = getattr(driver, '_snapshots', None)
                    if isinstance(snapshots, dict):
                        snapshots[int(window_id)] = Snapshot(
                            snap.id, snap.window_id, snap.elements, snap.origin, snap.size, snap.scale * extra_scale
                        )
                buf = io.BytesIO()
                obs.convert('RGB').save(buf, format='JPEG', quality=75)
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
        except ValueError as exc:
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

        win_now = None
        backend = getattr(driver, 'backend', None)
        if backend is not None and callable(getattr(backend, 'window', None)):
            try:
                win_now = backend.window(int(window_id))
            except Exception:
                win_now = None

        safety_msg = _run_safety(safety_check, step, idx, win_now)
        if safety_msg:
            outcomes.append(StepOutcome(idx, step.action, 'blocked', safety_msg, ok=False, label=step.label))
            stopped_reason = safety_msg
            break

        try:
            status, message, settled_ms = _execute_one_step(
                driver, int(window_id), step, profile, step_pacing, stop_check, viewer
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

        assertion_ok: bool | None = None
        assertion_err: str | None = None
        # Refresh elements after the step for assertions or subsequent steps.
        needs_state = (step.expect is not None and step.action != 'wait_for') or (idx + 1 < total)
        if needs_state:
            win_after, elements_after, focused_after = _read_window_state(driver, window_id, viewer=viewer)
            if win_after is not None:
                _refresh_snapshot_elements(driver, window_id, elements_after, viewer=viewer)
            if step.expect is not None and step.action != 'wait_for':
                assertion_err = check_expect(step.expect, elements_after, focused_after, win_after)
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
]
