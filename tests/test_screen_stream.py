"""Tests for continuous local screen stream and zero-cloud change detection
(cognitrix/computer/screen_stream.py, screen_video.py)."""
from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image, ImageDraw

from cognitrix import app_settings
from cognitrix.computer import Element
from cognitrix.computer.screen_stream import (
    Region,
    ScreenStreamMonitor,
    compute_frame_diff,
    configured_fps,
    merge_regions,
)
from cognitrix.computer.screen_video import FPS as VIDEO_FPS, live_frame_args


def _blank(width: int = 320, height: int = 180, color: tuple[int, int, int] = (240, 240, 240)) -> Image.Image:
    return Image.new('RGB', (width, height), color)


def _with_box(
    box: tuple[int, int, int, int],
    color: tuple[int, int, int] = (20, 20, 20),
    *,
    width: int = 320,
    height: int = 180,
    bg: tuple[int, int, int] = (240, 240, 240),
) -> Image.Image:
    img = _blank(width, height, bg)
    ImageDraw.Draw(img).rectangle(box, fill=color)
    return img


def test_configured_fps_uses_app_setting_and_live_frame_args(monkeypatch):
    monkeypatch.setattr(app_settings, '_overrides', {})
    assert configured_fps() == float(VIDEO_FPS) == 5.0

    app_settings.override('COGNITRIX_SCREEN_STREAM_FPS', '10')
    try:
        assert configured_fps() == 10.0
        mon = ScreenStreamMonitor()
        assert mon.fps == 10.0
    finally:
        app_settings.override('COGNITRIX_SCREEN_STREAM_FPS', None)

    args = live_frame_args(fps=5, max_width=1280, platform='linux', env={'DISPLAY': ':99'})
    assert '-f' in args and 'x11grab' in args and 'mjpeg' in args and 'pipe:1' in args

    # Ensure screen_stream never uses raw os.getenv.
    src = Path('cognitrix/computer/screen_stream.py').read_text(encoding='utf-8')
    assert 'os.getenv' not in src and 'os.environ' not in src


def test_local_visual_change_detection_and_coarse_bounding_boxes():
    base = _blank(640, 360)
    # Paint two separate changed blocks: top-left and bottom-right.
    changed = base.copy()
    draw = ImageDraw.Draw(changed)
    draw.rectangle((10, 10, 90, 70), fill=(0, 0, 0))
    draw.rectangle((540, 280, 630, 350), fill=(0, 0, 0))

    delta, regions = compute_frame_diff(
        base.convert('L').resize((64, 36)),
        changed.convert('L').resize((64, 36)),
        base.size,
    )
    assert delta > 0.02
    assert len(regions) == 2
    # First region covers top-left quadrant, second covers bottom-right.
    r0, r1 = regions
    assert r0.x <= 10 and r0.y <= 10 and r0.x + r0.width >= 80
    assert r1.x <= 540 and r1.y <= 280 and r1.x + r1.width >= 620

    # Overlapping regions merge cleanly.
    merged = merge_regions([Region(0, 0, 100, 100), Region(80, 50, 100, 100), Region(400, 300, 50, 50)])
    assert merged == [Region(0, 0, 180, 150), Region(400, 300, 50, 50)]


def test_identical_frames_report_zero_delta_and_grow_stability():
    now = [100.0]
    img = _blank()
    mon = ScreenStreamMonitor(frame_source=lambda wid: img, window_id=1, fps=5.0, clock=lambda: now[0])

    f1 = mon.capture_once()
    assert f1 is not None and f1.seq == 1 and f1.pixel_delta == 0.0
    assert not mon.is_animating
    assert mon.stable_for_ms == 0.0

    now[0] += 0.2
    f2 = mon.capture_once()
    assert f2 is not None and f2.pixel_delta == 0.0 and f2.changed_regions == []
    assert not mon.is_animating
    assert mon.stable_for_ms == pytest.approx(200.0, abs=1.0)

    now[0] += 0.6
    f3 = mon.capture_once()
    assert f3 is not None and f3.pixel_delta == 0.0
    assert mon.stable_for_ms == pytest.approx(800.0, abs=1.0)
    assert mon.recent_changes == []


def test_animation_detection_and_settle_transition():
    now = [10.0]
    frames = [
        _blank(),
        _with_box((10, 10, 100, 90)),
        _with_box((120, 10, 210, 90)),
        _with_box((220, 10, 310, 90)),
        _with_box((220, 10, 310, 90)),
        _with_box((220, 10, 310, 90)),
        _with_box((220, 10, 310, 90)),
    ]
    idx = [0]

    def next_frame(wid):
        img = frames[min(idx[0], len(frames) - 1)]
        idx[0] += 1
        return img

    mon = ScreenStreamMonitor(
        frame_source=next_frame,
        window_id=7,
        fps=5.0,
        settle_ms=400.0,
        clock=lambda: now[0],
    )

    mon.capture_once()  # t=10.0 initial
    assert not mon.is_animating

    now[0] += 0.2
    mon.capture_once()  # t=10.2 visual change #1
    now[0] += 0.2
    mon.capture_once()  # t=10.4 visual change #2 -> animating
    assert mon.is_animating
    assert mon.stable_for_ms == 0.0
    assert len(mon.recent_changes) == 2

    now[0] += 0.2
    mon.capture_once()  # t=10.6 visual change #3 -> still animating
    assert mon.is_animating
    assert len(mon.recent_changes) == 3

    # Screen stops changing.
    now[0] += 0.2
    mon.capture_once()  # t=10.8 (200ms quiet -> still below settle_ms=400)
    assert mon.is_animating
    assert mon.stable_for_ms == pytest.approx(200.0, abs=1.0)

    now[0] += 0.25
    mon.capture_once()  # t=11.05 (450ms quiet -> settled)
    assert not mon.is_animating
    assert mon.stable_for_ms == pytest.approx(450.0, abs=1.0)


def test_a11y_fingerprint_transitions_recorded_without_pixel_change():
    now = [0.0]
    img = _blank()
    trees = [
        [Element('Text', 'Status', value='Loading...')],
        [Element('Text', 'Status', value='Loading...')],
        [Element('Text', 'Status', value='Done'), Element('Button', 'Continue')],
    ]
    step = [0]

    def a11y(wid):
        cur = trees[min(step[0], len(trees) - 1)]
        step[0] += 1
        return cur

    mon = ScreenStreamMonitor(
        frame_source=lambda wid: img,
        a11y_source=a11y,
        window_id=2,
        clock=lambda: now[0],
    )

    mon.capture_once()
    now[0] += 0.5
    mon.capture_once()
    assert mon.recent_changes == []
    assert mon.stable_for_ms == pytest.approx(500.0, abs=1.0)

    now[0] += 0.2
    f3 = mon.capture_once()
    assert f3 is not None and f3.a11y_changed is True and f3.pixel_delta == 0.0
    assert len(mon.recent_changes) == 1
    ev = mon.recent_changes[0]
    assert ev.kind == 'a11y'
    assert 'Continue' in ev.a11y_summary or 'Status' in ev.a11y_summary
    assert mon.stable_for_ms == 0.0


def test_saved_sign_in_masking_applied_before_buffering_and_fail_safe():
    now = [0.0]
    # Raw frames contain a bright red "password" box that changes color between ticks.
    raw_frames = [
        _with_box((40, 40, 140, 90), color=(220, 10, 10)),
        _with_box((40, 40, 140, 90), color=(10, 220, 10)),
    ]
    idx = [0]

    def source(wid):
        img = raw_frames[min(idx[0], len(raw_frames) - 1)]
        idx[0] += 1
        return img

    def mask(image: Image.Image, wid):
        masked = image.copy()
        ImageDraw.Draw(masked).rectangle((40, 40, 140, 90), fill=(128, 128, 128))
        return masked

    mon = ScreenStreamMonitor(
        frame_source=source,
        mask_frame=mask,
        window_id=3,
        clock=lambda: now[0],
    )

    f1 = mon.capture_once()
    assert f1 is not None and f1.masked is True
    assert f1.image.getpixel((80, 60)) == (128, 128, 128)  # secret red box is masked

    now[0] += 0.2
    f2 = mon.capture_once()
    assert f2 is not None and f2.masked is True
    assert f2.image.getpixel((80, 60)) == (128, 128, 128)
    # Changes strictly inside the masked region do not leak as visual diffs.
    assert f2.pixel_delta == 0.0

    packet = mon.get_decision_packet(3)
    assert packet.masked is True
    assert packet.frame is not None
    assert packet.frame.getpixel((80, 60)) == (128, 128, 128)

    # If mask_frame raises, the unmasked frame must be dropped (fail-safe).
    def broken_mask(image, wid):
        raise RuntimeError('masking error')

    bad_mon = ScreenStreamMonitor(
        frame_source=lambda wid: _with_box((40, 40, 140, 90), color=(255, 0, 0)),
        mask_frame=broken_mask,
        window_id=3,
    )
    assert bad_mon.capture_once() is None
    assert bad_mon.latest_frame(3) is None


def test_decision_packet_accumulates_deltas_and_advances_cursor():
    now = [0.0]
    seq_imgs = [
        _blank(320, 180),
        _with_box((10, 10, 80, 60)),
        _with_box((220, 110, 310, 170)),
    ]
    i = [0]
    fps_vals = ['fp1', 'fp1', 'fp2']

    mon = ScreenStreamMonitor(
        frame_source=lambda wid: seq_imgs[min(i[0], len(seq_imgs) - 1)],
        a11y_source=lambda wid: fps_vals[min(i[0], len(fps_vals) - 1)],
        window_id=5,
        clock=lambda: now[0],
    )

    for step in range(3):
        i[0] = step
        mon.capture_once()
        now[0] += 0.2

    peeked = mon.get_decision_packet(5, peek=True)
    assert len(peeked.changes_since_last) == 2
    assert len(peeked.changed_regions) >= 2
    assert peeked.a11y_changed is True

    pkt1 = mon.get_decision_packet(5)
    assert pkt1.window_id == 5
    assert pkt1.seq == 3
    assert pkt1.frame is not None
    assert len(pkt1.changes_since_last) == 2
    assert pkt1.a11y_changed is True
    assert 'visual change' in pkt1.delta_summary

    # Second read with no new frames sees empty delta since last read.
    pkt2 = mon.get_decision_packet(5)
    assert pkt2.seq == 3
    assert pkt2.changes_since_last == []
    assert pkt2.changed_regions == []
    assert pkt2.a11y_changed is False
    assert 'No changes' in pkt2.delta_summary


async def test_async_background_loop_respects_buffer_limit():
    counter = [0]

    def src(wid):
        counter[0] += 1
        return _with_box((0, 0, min(300, counter[0] * 10), 40))

    mon = ScreenStreamMonitor(frame_source=src, window_id=1, fps=30.0, buffer_size=4, offload_sync=False)
    async with mon:
        assert mon.running
        await asyncio.sleep(0.22)
    assert not mon.running
    assert counter[0] >= 3
    assert len(mon.frames(1)) <= 4
    assert mon.latest_frame(1) is not None


async def test_iter_live_frames_delta_filtering_and_rate_limiting():
    now = [0.0]
    current_img = [_blank(320, 180)]
    current_fp = ['fp0']

    def mask(image: Image.Image, wid):
        out = image.copy()
        ImageDraw.Draw(out).rectangle((0, 0, 20, 20), fill=(99, 99, 99))
        return out

    mon = ScreenStreamMonitor(
        frame_source=lambda wid: current_img[0],
        a11y_source=lambda wid: current_fp[0],
        mask_frame=mask,
        window_id=9,
        clock=lambda: now[0],
    )

    received = []

    async def consumer():
        async for lf in mon.iter_live_frames(window_id=9, min_delta=0.02, max_fps=1.0, fmt='jpeg'):
            received.append(lf)
            if len(received) >= 3:
                break

    task = asyncio.create_task(consumer())
    await asyncio.sleep(0.01)

    # t=0.0: initial frame emitted immediately.
    mon.capture_once()
    await asyncio.sleep(0.02)
    assert len(received) == 1
    assert received[0].mime_type == 'image/jpeg'
    assert received[0].data[:2] == b'\xff\xd8'  # valid JPEG header
    assert received[0].image.getpixel((5, 5)) == (99, 99, 99)  # masked!

    # t=0.2: big visual change inside 1.0s cooldown -> held (not emitted yet).
    now[0] = 0.2
    current_img[0] = _with_box((50, 20, 280, 160), color=(0, 0, 0))
    mon.capture_once()
    await asyncio.sleep(0.02)
    assert len(received) == 1

    # t=0.5: another visual change inside cooldown -> coalesced into pending.
    now[0] = 0.5
    current_img[0] = _with_box((100, 40, 300, 170), color=(30, 30, 30))
    mon.capture_once()
    await asyncio.sleep(0.02)
    assert len(received) == 1

    # t=1.1: cooldown elapsed -> coalesced frame emitted.
    now[0] = 1.1
    mon.capture_once()  # identical pixels at t=1.1 triggers clock check & flush of pending
    await asyncio.sleep(0.02)
    assert len(received) == 2
    assert received[1].pixel_delta >= 0.02
    assert len(received[1].changed_regions) >= 1

    # t=2.2: unchanged pixels AND unchanged a11y -> NOT emitted.
    now[0] = 2.2
    mon.capture_once()
    await asyncio.sleep(0.02)
    assert len(received) == 2

    # t=2.4: a11y transition alone -> emitted!
    now[0] = 2.4
    current_fp[0] = 'fp1'
    mon.capture_once()
    await asyncio.wait_for(task, timeout=2.0)
    assert len(received) == 3
    assert received[2].a11y_changed is True


def test_from_driver_factory():
    img = _blank(200, 100)
    fake_driver = SimpleNamespace(
        backend=SimpleNamespace(
            capture=lambda wid: (img, (0, 0), ''),
            fingerprint=lambda wid: f'fp-{wid}',
        )
    )
    mon = ScreenStreamMonitor.from_driver(fake_driver, window_id=42)
    frame = mon.capture_once()
    assert frame is not None
    assert frame.window_id == 42
    assert frame.a11y_fingerprint == 'fp-42'
    pkt = mon.get_decision_packet(42)
    assert pkt.frame is img and pkt.a11y_fingerprint == 'fp-42'


def test_from_driver_supports_remote_driver_held_by_and_unsupported():
    from cognitrix.computer import Snapshot, Unsupported

    # 1. RemoteDriver-like object (no backend.capture / backend.fingerprint; uses driver.look once per tick).
    look_calls = [0]
    img1 = _blank(200, 100)
    img2 = _with_box((10, 10, 90, 60), width=200, height=100)
    trees = [
        [Element('Text', 'State', value='v1')],
        [Element('Text', 'State', value='v2')],
    ]

    class FakeRemoteDriver:
        def __init__(self) -> None:
            self.backend = SimpleNamespace(window=lambda wid: SimpleNamespace(title='Remote'))
            self.held_by = None
            self._snapshots = {}

        def look(self, wid, query=None, limit=60, viewer=None):
            idx = min(look_calls[0], 1)
            look_calls[0] += 1
            snap = Snapshot(f's{look_calls[0]}', wid, trees[idx], (0, 0), (200, 100), 1.0)
            self._snapshots[wid] = snap
            return (img1 if idx == 0 else img2), snap, [], ''

    remote = FakeRemoteDriver()
    mon = ScreenStreamMonitor.from_driver(remote, window_id=10, offload_sync=False)
    f1 = mon.capture_once()
    assert f1 is not None and f1.image is img1 and f1.a11y_fingerprint != ''
    assert look_calls[0] == 1  # single look() call feeds both frame and a11y!

    # Respects driver.held_by (skips capture while a human holds control).
    remote.held_by = 'Amos'
    assert mon.capture_once() is None
    assert look_calls[0] == 1

    remote.held_by = None
    f2 = mon.capture_once()
    assert f2 is not None and f2.a11y_changed is True and f2.pixel_delta > 0.0
    assert look_calls[0] == 2

    # 2. Driver with neither backend.capture nor look raises Unsupported.
    with pytest.raises(Unsupported):
        ScreenStreamMonitor.from_driver(SimpleNamespace(backend=SimpleNamespace()), window_id=1)


def test_superseded_frames_strip_image_and_drop_window_clears_state():
    now = [0.0]
    imgs = [_blank(160, 90), _with_box((10, 10, 60, 50), width=160, height=90), _with_box((80, 20, 140, 70), width=160, height=90)]
    i = [0]

    def src(wid):
        cur = imgs[min(i[0], len(imgs) - 1)]
        i[0] += 1
        return cur

    mon = ScreenStreamMonitor(frame_source=src, window_id=7, buffer_size=5, clock=lambda: now[0])
    for _ in range(3):
        mon.capture_once()
        now[0] += 0.2

    buffered = mon.frames(7)
    assert len(buffered) == 3
    assert buffered[0].image is None
    assert buffered[1].image is None
    assert buffered[2].image is imgs[2]
    with pytest.raises(ValueError, match='superseded'):
        buffered[0].encode()

    # Decision packet still carries the latest image.
    assert mon.get_decision_packet(7).frame is imgs[2]

    # drop_window releases all window state and returns True once.
    assert mon.drop_window(7) is True
    assert mon.drop_window(7) is False
    assert mon.frames(7) == []
    assert mon.latest_frame(7) is None


async def test_acapture_once_and_iter_live_frames_offload_pillow_to_thread(monkeypatch):
    to_thread_calls: list[str] = []
    real_to_thread = asyncio.to_thread

    async def spy_to_thread(func, *args, **kwargs):
        to_thread_calls.append(getattr(func, '__name__', repr(func)))
        return await real_to_thread(func, *args, **kwargs)

    monkeypatch.setattr(asyncio, 'to_thread', spy_to_thread)

    now = [0.0]
    img = _blank(200, 120)
    mon = ScreenStreamMonitor(frame_source=lambda wid: img, window_id=3, clock=lambda: now[0])
    frame = await mon.acapture_once()
    assert frame is not None
    assert '_coerce_image' in to_thread_calls
    assert '_ingest' in to_thread_calls

    got = []
    async for lf in mon.iter_live_frames(window_id=3, min_delta=0.01, max_fps=5.0):
        got.append(lf)
        break
    assert len(got) == 1
    assert '_encode_pil_image' in to_thread_calls
