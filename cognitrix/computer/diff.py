"""Compact accessibility-tree diffs for act-and-observe computer use.

Compares before/after control snapshots and formats only added, removed, or
value/state/focus-changed controls using their new control indices from the
refreshed snapshot. Private driver state keys (starting with ``_``) are ignored.
"""
from __future__ import annotations

from collections import defaultdict, deque
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, NamedTuple

if TYPE_CHECKING:
    from cognitrix.computer import Element


class DiffEntry(NamedTuple):
    """A control together with its snapshot index."""

    index: int
    element: Any  # Element


@dataclass(frozen=True)
class ChangedElement:
    """A matched control whose value, enabled flag, visible state, or focus changed."""

    index: int  # new index in the refreshed snapshot
    before: Any  # Element
    after: Any  # Element
    changes: tuple[str, ...] = ()

    @property
    def element(self) -> Any:
        return self.after


@dataclass
class ElementDiff:
    """Structured difference between two accessibility snapshots."""

    added: list[DiffEntry] = field(default_factory=list)
    removed: list[DiffEntry] = field(default_factory=list)
    changed: list[ChangedElement] = field(default_factory=list)
    focused: DiffEntry | None = None
    summary_lines: list[str] = field(default_factory=list)
    total_after: int = 0

    @property
    def has_changes(self) -> bool:
        return bool(self.added or self.removed or self.changed)


def _visible_state(state: dict[str, Any] | None) -> dict[str, Any]:
    if not state:
        return {}
    return {k: v for k, v in state.items() if not str(k).startswith('_')}


def _norm_value(val: Any) -> str:
    return '' if val is None else str(val)


def _key(el: Any) -> tuple[str, str]:
    return (str(getattr(el, 'role', '') or '').lower(), str(getattr(el, 'name', '') or ''))


def _signature(el: Any) -> tuple[str, bool, tuple[tuple[str, Any], ...]]:
    vis = _visible_state(getattr(el, 'state', None))
    return (
        _norm_value(getattr(el, 'value', None)),
        bool(getattr(el, 'enabled', True)),
        tuple(sorted((k, repr(v)) for k, v in vis.items())),
    )


def _rect(el: Any) -> tuple[int, int, int, int]:
    r = getattr(el, 'rect', (0, 0, 0, 0)) or (0, 0, 0, 0)
    if len(r) == 4:
        return (int(r[0]), int(r[1]), int(r[2]), int(r[3]))
    return (0, 0, 0, 0)


def _rect_distance(a: tuple[int, int, int, int], b: tuple[int, int, int, int]) -> int:
    acx, acy = (a[0] + a[2]) // 2, (a[1] + a[3]) // 2
    bcx, bcy = (b[0] + b[2]) // 2, (b[1] + b[3]) // 2
    return abs(acx - bcx) + abs(acy - bcy)


def _is_focused_state(el: Any) -> bool:
    state = getattr(el, 'state', None) or {}
    return bool(state.get('focused'))


def _find_focused_index(elements: list[Any], focused: Any | None) -> int | None:
    """Locate the index of the focused control in ``elements``, if any."""
    if focused is not None:
        f_ref = getattr(focused, 'ref', None)
        if f_ref is not None:
            for idx, el in enumerate(elements):
                if getattr(el, 'ref', None) == f_ref:
                    return idx
        f_key = _key(focused)
        f_rect = _rect(focused)
        has_rect = f_rect[2] > f_rect[0] and f_rect[3] > f_rect[1]
        best_idx: int | None = None
        best_dist: int | None = None
        for idx, el in enumerate(elements):
            if _key(el) != f_key:
                continue
            if has_rect:
                r = _rect(el)
                dist = _rect_distance(f_rect, r)
                if best_dist is None or dist < best_dist:
                    best_dist = dist
                    best_idx = idx
            else:
                return idx
        if best_idx is not None:
            return best_idx
    for idx, el in enumerate(elements):
        if _is_focused_state(el):
            return idx
    return None


def _short(val: Any, limit: int = 80) -> str:
    if val is None:
        return "''"
    text = str(val)
    if len(text) > limit:
        text = text[:limit] + '...'
    return repr(text)


def _describe_changes(
    before_el: Any,
    after_el: Any,
    *,
    was_focused: bool,
    is_focused: bool,
) -> tuple[str, ...]:
    changes: list[str] = []
    b_val = _norm_value(getattr(before_el, 'value', None))
    a_val = _norm_value(getattr(after_el, 'value', None))
    if b_val != a_val:
        changes.append(f'value: {_short(b_val)} -> {_short(a_val)}')

    b_enabled = bool(getattr(before_el, 'enabled', True))
    a_enabled = bool(getattr(after_el, 'enabled', True))
    if b_enabled != a_enabled:
        changes.append(f'enabled: {b_enabled} -> {a_enabled}')

    b_state = _visible_state(getattr(before_el, 'state', None))
    a_state = _visible_state(getattr(after_el, 'state', None))
    for key in sorted(set(b_state) | set(a_state)):
        if key == 'focused':
            continue  # handled uniformly via was_focused / is_focused
        if key not in b_state:
            changes.append(f'{key}: {a_state[key]!r}')
        elif key not in a_state:
            changes.append(f'{key}: {b_state[key]!r} -> removed')
        elif b_state[key] != a_state[key]:
            changes.append(f'{key}: {b_state[key]!r} -> {a_state[key]!r}')

    if was_focused != is_focused:
        changes.append(f'focused: {was_focused} -> {is_focused}')

    return tuple(changes)


def _pair_bucket(
    before_items: list[tuple[int, Any]],
    after_items: list[tuple[int, Any]],
) -> tuple[list[tuple[tuple[int, Any], tuple[int, Any]]], list[tuple[int, Any]], list[tuple[int, Any]]]:
    """Pair elements sharing the same (role, name) key.

    Pass 1: exact match on value/enabled/visible state + rect.
    Pass 2: exact match on value/enabled/visible state (survives scrolling/shifts).
    Pass 3: match remaining by closest rect (or order when rects are empty).
    """
    if len(before_items) == 1 and len(after_items) == 1:
        return [(before_items[0], after_items[0])], [], []

    matched_b: set[int] = set()
    matched_a: set[int] = set()
    pairs: list[tuple[tuple[int, Any], tuple[int, Any]]] = []

    b_sigs = [(_signature(el), _rect(el)) for _, el in before_items]
    a_sigs = [(_signature(el), _rect(el)) for _, el in after_items]

    # Pass 1: exact signature + rect (O(N) hash index)
    by_sig_rect: dict[tuple[Any, tuple[int, int, int, int]], deque[int]] = defaultdict(deque)
    for ai, (asig, arect) in enumerate(a_sigs):
        by_sig_rect[(asig, arect)].append(ai)

    for bi, (bsig, brect) in enumerate(b_sigs):
        bucket = by_sig_rect.get((bsig, brect))
        if bucket:
            ai = bucket.popleft()
            matched_b.add(bi)
            matched_a.add(ai)
            pairs.append((before_items[bi], after_items[ai]))

    # Pass 2: exact signature (value/enabled/state, O(N) hash index)
    by_sig: dict[Any, deque[int]] = defaultdict(deque)
    for ai, (asig, _) in enumerate(a_sigs):
        if ai not in matched_a:
            by_sig[asig].append(ai)

    for bi, (bsig, _) in enumerate(b_sigs):
        if bi in matched_b:
            continue
        bucket = by_sig.get(bsig)
        if bucket:
            ai = bucket.popleft()
            matched_b.add(bi)
            matched_a.add(ai)
            pairs.append((before_items[bi], after_items[ai]))

    # Pass 3: pair remaining by closest rect (preserving order on ties)
    rem_b = [bi for bi in range(len(before_items)) if bi not in matched_b]
    rem_a = [ai for ai in range(len(after_items)) if ai not in matched_a]
    if rem_b and rem_a:
        candidates: list[tuple[int, int, int, int]] = []
        for bi in rem_b:
            brect = b_sigs[bi][1]
            b_has = brect[2] > brect[0] and brect[3] > brect[1]
            for ai in rem_a:
                arect = a_sigs[ai][1]
                a_has = arect[2] > arect[0] and arect[3] > arect[1]
                dist = _rect_distance(brect, arect) if (b_has and a_has) else abs(bi - ai) * 1000
                candidates.append((dist, abs(bi - ai), bi, ai))
        candidates.sort()
        for _, _, bi, ai in candidates:
            if bi in matched_b or ai in matched_a:
                continue
            matched_b.add(bi)
            matched_a.add(ai)
            pairs.append((before_items[bi], after_items[ai]))

    unmatched_b = [before_items[bi] for bi in range(len(before_items)) if bi not in matched_b]
    unmatched_a = [after_items[ai] for ai in range(len(after_items)) if ai not in matched_a]
    return pairs, unmatched_b, unmatched_a


def _describe_element(el: Any) -> str:
    describe = getattr(el, 'describe', None)
    if callable(describe):
        return describe()
    role = str(getattr(el, 'role', '') or '')
    name = str(getattr(el, 'name', '') or '')
    return f'{role} {name!r}'.strip()


def diff_elements(
    before: list[Element],
    after: list[Element],
    *,
    focused_before: Element | None = None,
    focused_after: Element | None = None,
) -> ElementDiff:
    """Compare before and after control lists into a compact ``ElementDiff``."""
    before_list = list(before or [])
    after_list = list(after or [])

    foc_b_idx = _find_focused_index(before_list, focused_before)
    foc_a_idx = _find_focused_index(after_list, focused_after)

    before_buckets: dict[tuple[str, str], list[tuple[int, Any]]] = defaultdict(list)
    after_buckets: dict[tuple[str, str], list[tuple[int, Any]]] = defaultdict(list)
    for idx, el in enumerate(before_list):
        before_buckets[_key(el)].append((idx, el))
    for idx, el in enumerate(after_list):
        after_buckets[_key(el)].append((idx, el))

    added: list[DiffEntry] = []
    removed: list[DiffEntry] = []
    changed: list[ChangedElement] = []

    all_keys = list(dict.fromkeys([*before_buckets.keys(), *after_buckets.keys()]))
    for key in all_keys:
        b_items = before_buckets.get(key, [])
        a_items = after_buckets.get(key, [])
        if not b_items:
            added.extend(DiffEntry(ai, ael) for ai, ael in a_items)
            continue
        if not a_items:
            removed.extend(DiffEntry(bi, bel) for bi, bel in b_items)
            continue
        pairs, rem_b, rem_a = _pair_bucket(b_items, a_items)
        removed.extend(DiffEntry(bi, bel) for bi, bel in rem_b)
        added.extend(DiffEntry(ai, ael) for ai, ael in rem_a)
        for (bi, bel), (ai, ael) in pairs:
            was_foc = (bi == foc_b_idx) or _is_focused_state(bel)
            is_foc = (ai == foc_a_idx) or _is_focused_state(ael)
            delta = _describe_changes(bel, ael, was_focused=was_foc, is_focused=is_foc)
            if delta:
                changed.append(ChangedElement(index=ai, before=bel, after=ael, changes=delta))

    added.sort(key=lambda item: item.index)
    removed.sort(key=lambda item: item.index)
    changed.sort(key=lambda item: item.index)

    focused_entry = DiffEntry(foc_a_idx, after_list[foc_a_idx]) if foc_a_idx is not None else None
    summary_lines = _build_lines(added, changed, removed)

    return ElementDiff(
        added=added,
        removed=removed,
        changed=changed,
        focused=focused_entry,
        summary_lines=summary_lines,
        total_after=len(after_list),
    )


def _build_lines(
    added: list[DiffEntry],
    changed: list[ChangedElement],
    removed: list[DiffEntry],
) -> list[str]:
    lines: list[str] = []
    for item in changed:
        delta = '; '.join(item.changes)
        lines.append(f'~ [{item.index}] {_describe_element(item.after)} ({delta})')
    for item in added:
        lines.append(f'+ [{item.index}] {_describe_element(item.element)}')
    for item in removed:
        lines.append(f'- {_describe_element(item.element)}')
    return lines


def format_diff(diff: ElementDiff, *, max_items: int = 25) -> str:
    """Render a compact text diff of control changes with refreshed control numbers."""
    if not diff.has_changes:
        return ''
    limit = max(0, int(max_items))
    if limit == 0:
        return ''
    all_lines = diff.summary_lines or _build_lines(diff.added, diff.changed, diff.removed)
    shown = all_lines[:limit]
    omitted = len(all_lines) - len(shown)

    header = f'Control changes ({diff.total_after} controls total):'
    out = [header, *shown]
    if omitted > 0:
        out.append(f'... (+{omitted} more control changes)')
    if diff.focused is not None:
        out.append(f'Focused: [{diff.focused.index}] {_describe_element(diff.focused.element)}')
    return '\n'.join(out)


__all__ = [
    'ChangedElement',
    'DiffEntry',
    'ElementDiff',
    'diff_elements',
    'format_diff',
]
