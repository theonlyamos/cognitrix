"""Overlay "show me" tool: point out controls and guide the person on screen
without clicking or typing on their behalf."""
from __future__ import annotations

from typing import Any

from cognitrix.computer import overlay
from cognitrix.tools.misc import coords_normalized
from cognitrix.tools.tool import tool
from cognitrix.tools.utils import ToolOutcome

VALID_KINDS = frozenset({'highlight', 'circle', 'note', 'clear'})


def _actor_meta(parent: Any) -> tuple[str | None, str | None]:
    from cognitrix.tools.utils import current_execution_context

    ctx = current_execution_context()
    agent_id = getattr(parent, 'id', None) or ctx.agent_id
    agent_name = getattr(parent, 'name', None)
    return (str(agent_name) if agent_name else None, str(agent_id) if agent_id else None)


def _map_window_coords(
    window_id: int | None,
    x: float,
    y: float,
    width: float,
    height: float,
    radius: float,
) -> tuple[float, float, float, float, float]:
    """Translate window-image coordinates to screen coordinates when a local
    snapshot for ``window_id`` is available; otherwise pass screen coordinates through."""
    if window_id is None:
        return x, y, width, height, radius
    try:
        import cognitrix.computer as computer

        driver = getattr(computer, '_driver', None)
        snap = (getattr(driver, '_snapshots', None) or {}).get(int(window_id)) if driver is not None else None
    except Exception:
        snap = None
    if snap is None:
        return x, y, width, height, radius

    scale = float(getattr(snap, 'scale', 1.0) or 1.0)
    origin = getattr(snap, 'origin', (0, 0)) or (0, 0)
    size = getattr(snap, 'size', (0, 0)) or (0, 0)
    if coords_normalized.get() and size[0] > 0 and size[1] > 0:
        img_w = size[0] / scale
        img_h = size[1] / scale
        x = (x / 1000.0) * img_w
        y = (y / 1000.0) * img_h
        width = (width / 1000.0) * img_w
        height = (height / 1000.0) * img_h
        radius = (radius / 1000.0) * min(img_w, img_h)

    return (
        origin[0] + x * scale,
        origin[1] + y * scale,
        width * scale,
        height * scale,
        radius * scale,
    )


@tool(category='system')
def show_on_screen(
    kind: str,
    x: float | None = None,
    y: float | None = None,
    label: str = '',
    width: float = 120,
    height: float = 44,
    radius: float = 36,
    duration_ms: int = 5000,
    window_id: int | None = None,
    *,
    parent: Any | None = None,
):
    """Draw a temporary visual pointer on the person's desktop overlay ("show me"
    mode) instead of clicking or typing for them.

    Args:
        kind (str): One of 'highlight' (pulsing rectangle), 'circle' (pulsing ring),
            'note' (floating callout label), or 'clear' (remove active annotations).
        x (float, optional): Horizontal coordinate (top-left for 'highlight', center
            for 'circle', anchor for 'note'). Required unless kind is 'clear'.
        y (float, optional): Vertical coordinate. Required unless kind is 'clear'.
        label (str, optional): Short caption shown next to the highlight/circle, or
            the text of a 'note'.
        width (float, optional): Box width for 'highlight' (default 120).
        height (float, optional): Box height for 'highlight' (default 44).
        radius (float, optional): Circle radius for 'circle' (default 36).
        duration_ms (int, optional): Auto-fade duration in milliseconds (default 5000).
        window_id (int, optional): Window id if coordinates are relative to a prior
            look_at_window snapshot on the person's computer.
    """
    norm_kind = str(kind or '').strip().lower()
    if norm_kind not in VALID_KINDS:
        return ToolOutcome.failure(
            'invalid_kind',
            f"Unsupported overlay kind {kind!r}. Choose one of: highlight, circle, note, clear.",
        )

    agent_name, agent_id = _actor_meta(parent)
    if norm_kind == 'clear':
        overlay.clear_annotations(agent_id=agent_id)
        return 'Cleared on-screen annotations.'

    if x is None or y is None:
        return ToolOutcome.failure(
            'missing_coordinates',
            f"x and y coordinates are required for kind={norm_kind!r}.",
        )

    if norm_kind == 'note' and not str(label or '').strip():
        return ToolOutcome.failure('missing_label', "A non-empty label is required for kind='note'.")

    sx, sy, sw, sh, sr = _map_window_coords(
        window_id, float(x), float(y), float(width), float(height), float(radius)
    )

    if norm_kind == 'highlight':
        ev = overlay.show_highlight(
            sx, sy, sw, sh, label=label, duration_ms=duration_ms,
            window_id=window_id, agent=agent_name, agent_id=agent_id,
        )
        suffix = f": {ev['label']!r}" if ev['label'] else ''
        return (
            f"Showing highlight at ({ev['x']}, {ev['y']}) ({ev['width']}x{ev['height']}) "
            f"for {ev['duration_ms']}ms{suffix}."
        )

    if norm_kind == 'circle':
        ev = overlay.show_circle(
            sx, sy, sr, label=label, duration_ms=duration_ms,
            window_id=window_id, agent=agent_name, agent_id=agent_id,
        )
        suffix = f": {ev['label']!r}" if ev['label'] else ''
        return (
            f"Showing circle at ({ev['x']}, {ev['y']}) (radius={ev['radius']}) "
            f"for {ev['duration_ms']}ms{suffix}."
        )

    ev = overlay.show_note(
        sx, sy, label=label, duration_ms=duration_ms,
        window_id=window_id, agent=agent_name, agent_id=agent_id,
    )
    return f"Showing note at ({ev['x']}, {ev['y']}) for {ev['duration_ms']}ms: {ev['label']!r}."
