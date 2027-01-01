"""Tests for live computer-use preview thumbnails and coordinates."""
from __future__ import annotations

import base64
import io

from PIL import Image

from cognitrix.sessions import run_preview
from cognitrix.tools.misc import coords_normalized


def _make_png_data_url(width: int, height: int, mode: str = 'RGBA') -> str:
    img = Image.new(mode, (width, height), (20, 120, 220, 255) if mode == 'RGBA' else (20, 120, 220))
    buf = io.BytesIO()
    img.save(buf, format='PNG')
    return 'data:image/png;base64,' + base64.b64encode(buf.getvalue()).decode('ascii')


def test_make_thumbnail_data_url_resizes_and_preserves_aspect_ratio():
    data_url = _make_png_data_url(960, 540, mode='RGBA')
    out = run_preview.make_thumbnail_data_url(data_url, max_width=480, quality=70)
    assert out is not None
    thumb_url, w, h = out
    assert thumb_url.startswith('data:image/jpeg;base64,')
    assert (w, h) == (480, 270)

    # Verify JPEG bytes decode cleanly as RGB
    raw = base64.b64decode(thumb_url.split(',', 1)[1])
    with Image.open(io.BytesIO(raw)) as decoded:
        assert decoded.format == 'JPEG'
        assert decoded.size == (480, 270)

    # Smaller image is not upscaled
    small_url = _make_png_data_url(200, 100, mode='RGB')
    small_out = run_preview.make_thumbnail_data_url(small_url, max_width=480)
    assert small_out is not None
    assert small_out[1:] == (200, 100)


def test_make_thumbnail_data_url_handles_invalid_inputs():
    assert run_preview.make_thumbnail_data_url('') is None
    assert run_preview.make_thumbnail_data_url('https://example.com/a.png') is None
    assert run_preview.make_thumbnail_data_url('data:image/png;base64,!!!not-base64!!!') is None
    assert run_preview.make_thumbnail_data_url('data:image/png;base64,' + base64.b64encode(b'notanimage').decode()) is None
    assert run_preview.make_thumbnail_data_url(_make_png_data_url(100, 100), max_width=0) is None


def test_extract_window_label():
    assert run_preview.extract_window_label(
        'look_at_window',
        {'window_id': 3},
        "Window 3 'Chrome', snapshot snap_1.\nControls (1 of 1):",
    ) == 'Chrome'

    assert run_preview.extract_window_label(
        'look_at_window',
        {'window_id': 4},
        'Window 4 "Bob\'s Editor", snapshot snap_2.',
    ) == "Bob's Editor"

    assert run_preview.extract_window_label(
        'open_app',
        {'target': 'Notepad'},
        "Opened 'Notepad', but no new window appeared.",
    ) == 'Notepad'

    assert run_preview.extract_window_label(
        'show_screenshot',
        {'window_id': 9},
        "Showed the person a screenshot of 'Settings' (800x600).",
    ) == 'Settings'

    assert run_preview.extract_window_label('click_in_window', {'window_id': 5}, '') == 'Window 5'
    assert run_preview.extract_window_label('open_app', {'app': 'Firefox'}, '') == 'Firefox'
    assert run_preview.extract_window_label('take_screenshot', {}, '') == 'Screen'


def test_extract_click_point_and_drag():
    assert run_preview.extract_click_point(
        'click_in_window',
        {'window_id': 1, 'x': 320, 'y': 240},
        'clicked: left at (320, 240)\nScreenshot attached (0-1000 grid).',
    ) == {'x': 320, 'y': 240, 'normalized': True}

    assert run_preview.extract_click_point(
        'type_in_window',
        {'window_id': 1, 'text': 'hello', 'x': 100, 'y': 50},
        'typed\nScreenshot attached: 1280x720 pixels.',
    ) == {'x': 100, 'y': 50, 'normalized': False}

    assert run_preview.extract_click_point(
        'drag_in_window',
        {'window_id': 1, 'from_x': 10, 'from_y': 20, 'to_x': 300, 'to_y': 400},
        '',
    ) == {'x': 300, 'y': 400, 'from_x': 10, 'from_y': 20, 'normalized': False}

    # ContextVar fallback when result text is silent
    token = coords_normalized.set(True)
    try:
        assert run_preview.extract_click_point('move_mouse_in_window', {'x': 500, 'y': 500}, '') == {
            'x': 500,
            'y': 500,
            'normalized': True,
        }
    finally:
        coords_normalized.reset(token)

    assert run_preview.extract_click_point('click_element', {'window_id': 1, 'element': 2}, '') is None
    assert run_preview.extract_click_point('click_in_window', {'x': True, 'y': 10}, '') is None


def test_build_preview_event():
    img_url = _make_png_data_url(800, 600)

    # Non-preview tool returns None
    assert run_preview.build_preview_event('read_file', {'path': 'a.py'}, '', images=[img_url]) is None

    # Preview tool with neither image nor point returns None
    assert run_preview.build_preview_event('wait_in_window', {'window_id': 2, 'ms': 500}, 'Waited 500ms.') is None

    # Image only (look_at_window)
    ev1 = run_preview.build_preview_event(
        'look_at_window',
        {'window_id': 3},
        "Window 3 'Chrome', snapshot s1.",
        images=[img_url],
        session_id='sess-1',
    )
    assert ev1 is not None
    assert ev1['type'] == 'run_preview'
    assert ev1['session_id'] == 'sess-1'
    assert ev1['window_label'] == 'Chrome'
    assert ev1['window_id'] == 3
    # Published width/height preserve the original screenshot coordinate space
    # while the embedded JPEG thumbnail is downscaled to <= 480px wide.
    assert ev1['width'] == 800
    assert ev1['height'] == 600
    assert ev1['image'].startswith('data:image/jpeg;base64,')
    raw_thumb = base64.b64decode(ev1['image'].split(',', 1)[1])
    with Image.open(io.BytesIO(raw_thumb)) as decoded:
        assert decoded.size == (480, 360)
    assert 'point' not in ev1

    # Point only (click_in_window with Title-Cased name)
    ev2 = run_preview.build_preview_event(
        'Click In Window',
        {'window_id': 3, 'x': 120, 'y': 220},
        'clicked',
    )
    assert ev2 is not None
    assert ev2['type'] == 'run_preview'
    assert ev2['window_label'] == 'Window 3'
    assert ev2['point'] == {'x': 120, 'y': 220, 'normalized': False}
    assert 'image' not in ev2

    # Drag with MCP prefix and image
    ev3 = run_preview.build_preview_event(
        'mcp__cognitrix__drag_in_window',
        {'window_id': 8, 'from_x': 50, 'from_y': 60, 'to_x': 150, 'to_y': 160},
        'Screenshot attached (0-1000 grid).',
        images=[img_url],
    )
    assert ev3 is not None
    assert ev3['point'] == {'x': 150, 'y': 160, 'from_x': 50, 'from_y': 60, 'normalized': True}
    assert ev3['image'].startswith('data:image/jpeg;base64,')


def test_build_preview_event_preserves_pixel_coordinate_scale_when_thumbnailed():
    img_url = _make_png_data_url(800, 600)

    ev = run_preview.build_preview_event(
        'click_in_window',
        {'window_id': 7, 'x': 400, 'y': 300},
        'clicked at (400, 300)\nScreenshot attached: 800x600 pixels.',
        images=[img_url],
    )
    assert ev is not None
    assert ev['width'] == 800
    assert ev['height'] == 600
    assert ev['point'] == {'x': 400, 'y': 300, 'normalized': False}
    # Ratio matches RunLivePreview.toPercentPoint: center of 800x600 -> 50%, 50%
    assert ev['point']['x'] / ev['width'] == 0.5
    assert ev['point']['y'] / ev['height'] == 0.5
    raw_thumb = base64.b64decode(ev['image'].split(',', 1)[1])
    with Image.open(io.BytesIO(raw_thumb)) as decoded:
        assert decoded.size == (480, 360)

    drag_ev = run_preview.build_preview_event(
        'drag_in_window',
        {'window_id': 7, 'from_x': 200, 'from_y': 150, 'to_x': 600, 'to_y': 450},
        'Screenshot attached: 800x600 pixels.',
        images=[img_url],
    )
    assert drag_ev is not None
    assert drag_ev['width'] == 800
    assert drag_ev['height'] == 600
    assert drag_ev['point']['from_x'] / drag_ev['width'] == 0.25
    assert drag_ev['point']['from_y'] / drag_ev['height'] == 0.25
    assert drag_ev['point']['x'] / drag_ev['width'] == 0.75
    assert drag_ev['point']['y'] / drag_ev['height'] == 0.75


def test_extract_window_label_handles_escaped_quotes_and_adversarial_backtracking():
    import time

    assert run_preview.extract_window_label(
        'look_at_window',
        {'window_id': 3},
        r"Window 3 'Alice\'s App', snapshot s1.",
    ) == "Alice's App"

    assert run_preview.extract_window_label(
        'look_at_window',
        {'window_id': 4},
        r'Window 4 "Bob\'s \"Big\" Editor", snapshot s2.',
    ) == 'Bob\'s "Big" Editor'

    payload = r'\a' * 20000
    t0 = time.monotonic()
    for text, expected in (
        (f"Window 1 '{payload}", 'Window 1'),
        (f'screenshot of "{payload}', ''),
        (f"Opened '{payload}", ''),
    ):
        assert run_preview.extract_window_label('look_at_window', None, text) == expected
    assert time.monotonic() - t0 < 1.0


def test_to_number_rejects_infinity_and_nan():
    assert run_preview.extract_click_point('click_in_window', {'x': float('inf'), 'y': 10}, '') is None
    assert run_preview.extract_click_point('click_in_window', {'x': 10, 'y': float('-inf')}, '') is None
    assert run_preview.extract_click_point('click_in_window', {'x': 'inf', 'y': 10}, '') is None
    assert run_preview.extract_click_point('click_in_window', {'x': float('nan'), 'y': 10}, '') is None


def test_default_normalized_and_tightened_result_phrase_detection():
    # Gemini default_normalized applies on start & screenshotless completions
    assert run_preview.extract_click_point(
        'click_in_window',
        {'window_id': 1, 'x': 500, 'y': 250},
        '',
        default_normalized=True,
    ) == {'x': 500, 'y': 250, 'normalized': True}

    # Bare 'pixels' or '0-1000' in unrelated window text must NOT override default_normalized
    assert run_preview.extract_click_point(
        'click_in_window',
        {'window_id': 1, 'x': 500, 'y': 250},
        'Clicked button "100 pixels wide"',
        default_normalized=True,
    ) == {'x': 500, 'y': 250, 'normalized': True}
    assert run_preview.extract_click_point(
        'click_in_window',
        {'window_id': 1, 'x': 500, 'y': 250},
        'Showing rows 0-1000',
        default_normalized=False,
    ) == {'x': 500, 'y': 250, 'normalized': False}

    # Structured screenshot notes still override cleanly
    assert run_preview.extract_click_point(
        'click_in_window',
        {'window_id': 1, 'x': 500, 'y': 250},
        'Screenshot attached: 1280x720 pixels.',
        default_normalized=True,
    ) == {'x': 500, 'y': 250, 'normalized': False}
    assert run_preview.extract_click_point(
        'click_in_window',
        {'window_id': 1, 'x': 500, 'y': 250},
        'Screenshot attached (0-1000 grid).',
        default_normalized=False,
    ) == {'x': 500, 'y': 250, 'normalized': True}

    # build_preview_event threads default_normalized through
    ev = run_preview.build_preview_event(
        'click_in_window',
        {'window_id': 2, 'x': 400, 'y': 600},
        'Clicked',
        default_normalized=True,
    )
    assert ev is not None
    assert ev['point'] == {'x': 400, 'y': 600, 'normalized': True}


def test_single_base64_decode_and_20mb_raw_cap(monkeypatch):
    img_url = _make_png_data_url(800, 600)
    decode_calls = 0
    real_b64decode = base64.b64decode

    def spy_b64decode(*args, **kwargs):
        nonlocal decode_calls
        decode_calls += 1
        return real_b64decode(*args, **kwargs)

    monkeypatch.setattr(run_preview.base64, 'b64decode', spy_b64decode)

    ev = run_preview.build_preview_event(
        'look_at_window',
        {'window_id': 3},
        "Window 3 'Chrome'",
        images=[img_url],
    )
    assert ev is not None
    assert ev['width'] == 800
    assert ev['height'] == 600
    assert decode_calls == 1

    # Oversized payload (> 20 MB raw) is rejected BEFORE calling base64.b64decode
    decode_calls = 0
    oversized = 'data:image/png;base64,' + ('A' * (run_preview._MAX_BASE64_CHARS + 4))
    assert run_preview.make_thumbnail_data_url(oversized) is None
    assert decode_calls == 0
