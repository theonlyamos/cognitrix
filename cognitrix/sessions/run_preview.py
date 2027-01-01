"""Live computer-use preview thumbnails and click/drag coordinate extraction.

Produces lightweight ``run_preview`` payloads for the chat UI when window or
screenshot tools run, resizing images to compact JPEG thumbnails and extracting
window titles and action coordinates.
"""
from __future__ import annotations

import base64
import binascii
import io
import re
from typing import Any

from cognitrix.tools.misc import coords_normalized

WINDOW_PREVIEW_TOOLS: frozenset[str] = frozenset({
    'look_at_window',
    'click_in_window',
    'click_element',
    'type_in_window',
    'set_text',
    'wait_in_window',
    'scroll_window',
    'drag_in_window',
    'move_mouse_in_window',
    'press_key_in_window',
    'do_in_window',
    'open_app',
    'take_screenshot',
    'show_screenshot',
})

_DATA_URL_RE = re.compile(r'^\s*data:image/[^;]+;base64,(.+)\s*$', re.S | re.I)
_QUOTED_TITLE = r"""(?:'((?:\\.|[^'\\\n])*)'|"((?:\\.|[^"\\\n])*)")"""
_WINDOW_TITLE_RE = re.compile(rf'\bWindow\s+\d+\s+{_QUOTED_TITLE}', re.I)
_SHOT_TITLE_RE = re.compile(rf'\bscreenshot\s+of\s+{_QUOTED_TITLE}', re.I)
_OPENED_TITLE_RE = re.compile(rf'\bOpened\s+{_QUOTED_TITLE}', re.I)
_WINDOW_ID_RE = re.compile(r'\bwindow\s+(\d+)\b', re.I)


def _norm_tool_name(tool_name: Any) -> str:
    s = str(tool_name or '').strip().lower()
    if s.startswith('mcp__'):
        parts = s.split('__', 2)
        if len(parts) == 3:
            s = parts[2]
    for prefix in ('cognitrix__', 'cognitrix_', 'cognitrix.', 'cognitrix/', 'cognitrix:'):
        if s.startswith(prefix):
            s = s[len(prefix):]
            break
    return s.replace(' ', '_').replace('-', '_')


def _to_number(value: Any) -> int | float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    if num != num:  # NaN
        return None
    return int(num) if num.is_integer() else num


def make_thumbnail_data_url(
    image_data_url: str,
    *,
    max_width: int = 480,
    quality: int = 70,
) -> tuple[str, int, int] | None:
    """Decode a ``data:image/...;base64,...`` URL, resize preserving aspect
    ratio, encode as JPEG, and return ``(data_url, width, height)`` or ``None``.
    """
    if not isinstance(image_data_url, str) or max_width <= 0:
        return None
    match = _DATA_URL_RE.match(image_data_url)
    if not match:
        return None
    try:
        raw_bytes = base64.b64decode(match.group(1), validate=True)
    except (binascii.Error, ValueError):
        return None
    if not raw_bytes:
        return None
    try:
        from PIL import Image

        with Image.open(io.BytesIO(raw_bytes)) as img:
            rgb = img.convert('RGB')
            w, h = rgb.size
            if w <= 0 or h <= 0:
                return None
            if w > max_width:
                new_w = int(max_width)
                new_h = max(1, round(h * (new_w / w)))
                resample = getattr(getattr(Image, 'Resampling', Image), 'LANCZOS')
                rgb = rgb.resize((new_w, new_h), resample)
                w, h = rgb.size
            buf = io.BytesIO()
            clamped_q = max(1, min(95, int(quality)))
            rgb.save(buf, format='JPEG', quality=clamped_q, optimize=True)
            encoded = base64.b64encode(buf.getvalue()).decode('ascii')
            return f'data:image/jpeg;base64,{encoded}', w, h
    except Exception:
        return None


def _extract_image_dimensions(image_data_url: str) -> tuple[int, int] | None:
    """Return the original ``(width, height)`` of a base64 image data URL without
    decoding pixel data, or ``None`` if invalid."""
    if not isinstance(image_data_url, str):
        return None
    match = _DATA_URL_RE.match(image_data_url)
    if not match:
        return None
    try:
        raw_bytes = base64.b64decode(match.group(1), validate=True)
    except (binascii.Error, ValueError):
        return None
    if not raw_bytes:
        return None
    try:
        from PIL import Image

        with Image.open(io.BytesIO(raw_bytes)) as img:
            w, h = img.size
            if w <= 0 or h <= 0:
                return None
            return int(w), int(h)
    except Exception:
        return None


def _unescape_quoted(text: str) -> str:
    return text.replace("\\'", "'").replace('\\"', '"').strip()


def extract_window_label(tool_name: str, params: dict[str, Any] | None, result: str = '') -> str:
    """Extract a readable window/app label from tool result or params."""
    res_text = str(result or '')
    for pattern in (_WINDOW_TITLE_RE, _SHOT_TITLE_RE, _OPENED_TITLE_RE):
        m = pattern.search(res_text)
        if m:
            raw_title = m.group(1) if m.group(1) is not None else (m.group(2) or '')
            title = _unescape_quoted(raw_title)
            if title:
                return title

    if isinstance(params, dict):
        for key in ('window_title', 'title', 'app', 'target'):
            val = params.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
        wid = params.get('window_id')
        if wid is not None and str(wid).strip():
            return f'Window {str(wid).strip()}'

    m_wid = _WINDOW_ID_RE.search(res_text)
    if m_wid:
        return f'Window {m_wid.group(1)}'

    if _norm_tool_name(tool_name) == 'take_screenshot':
        return 'Screen'
    return ''


def _is_normalized(params: dict[str, Any], result: str) -> bool:
    res_lower = str(result or '').lower()
    if '0-1000' in res_lower:
        return True
    if 'pixels' in res_lower:
        return False
    if isinstance(params.get('normalized'), bool):
        return params['normalized']
    try:
        return bool(coords_normalized.get())
    except Exception:
        return False


def extract_click_point(
    tool_name: str,
    params: dict[str, Any] | None,
    result: str = '',
) -> dict[str, Any] | None:
    """Extract click or drag coordinates as ``{'x', 'y', 'normalized'}``
    (plus ``'from_x'``, ``'from_y'`` for drags), or ``None``."""
    if not isinstance(params, dict):
        return None
    norm_name = _norm_tool_name(tool_name)
    normalized = _is_normalized(params, result)

    if norm_name == 'drag_in_window':
        fx = _to_number(params.get('from_x'))
        fy = _to_number(params.get('from_y'))
        tx = _to_number(params.get('to_x', params.get('x')))
        ty = _to_number(params.get('to_y', params.get('y')))
        if fx is not None and fy is not None and tx is not None and ty is not None:
            return {
                'x': tx,
                'y': ty,
                'from_x': fx,
                'from_y': fy,
                'normalized': normalized,
            }
        return None

    x = _to_number(params.get('x'))
    y = _to_number(params.get('y'))
    if x is not None and y is not None:
        return {'x': x, 'y': y, 'normalized': normalized}
    return None


def build_preview_event(
    tool_name: str,
    params: dict[str, Any] | None,
    result: str = '',
    *,
    images: list[str] | None = None,
    session_id: str | None = None,
) -> dict[str, Any] | None:
    """Build a ``{'type': 'run_preview', ...}`` event when a window tool
    produces a valid thumbnail or click point, else ``None``."""
    if _norm_tool_name(tool_name) not in WINDOW_PREVIEW_TOOLS:
        return None

    thumb: tuple[str, int, int] | None = None
    source_size: tuple[int, int] | None = None
    if images:
        for img_url in reversed(images):
            thumb = make_thumbnail_data_url(img_url)
            if thumb is not None:
                source_size = _extract_image_dimensions(img_url)
                break

    point = extract_click_point(tool_name, params, result)
    if thumb is None and point is None:
        return None

    event: dict[str, Any] = {
        'type': 'run_preview',
        'tool_name': str(tool_name or ''),
    }
    if session_id:
        event['session_id'] = str(session_id)
    label = extract_window_label(tool_name, params, result)
    if label:
        event['window_label'] = label
    if isinstance(params, dict) and params.get('window_id') is not None:
        event['window_id'] = params['window_id']
    if thumb is not None:
        thumb_url, thumb_width, thumb_height = thumb
        event['image'] = thumb_url
        coord_w, coord_h = source_size if source_size is not None else (thumb_width, thumb_height)
        event['width'] = coord_w
        event['height'] = coord_h
    if point is not None:
        event['point'] = point
    return event
