"""Continuous local screen stream with zero-cloud change detection.

Captures frames locally at a configurable rate (default 5 fps, reusing
``screen_video.FPS``), applies any saved-sign-in masking *before* frames enter
the rolling buffer, and runs fast downsampled grayscale pixel diffing plus
accessibility fingerprint checks locally:

- Tracks animation vs. settled state (``is_animating``, ``stable_for_ms``) and
  keeps a rolling history of ``recent_changes`` with coarse changed-region
  bounding boxes.
- Serves a compact ``DecisionPacket`` via ``get_decision_packet(window_id)``
  containing the latest *masked* frame, merged changed regions, and a concise
  delta summary accumulated since the previous read.
- Streams delta-filtered, rate-limited encoded frames via ``iter_live_frames``
  ready for Gemini Live / OpenAI Realtime video input.

Uses only the Python standard library and Pillow so it imports cleanly inside
the sandbox desktop image as well as the main engine.
"""
from __future__ import annotations

import asyncio
import hashlib
import inspect
import io
import logging
import threading
import time
from collections import deque
from collections.abc import AsyncIterator, Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

from PIL import Image, ImageChops

from cognitrix.computer._app_setting import app_setting
from cognitrix.computer.screen_video import FPS as VIDEO_FPS, MAX_WIDTH

logger = logging.getLogger('cognitrix.computer.stream')

DEFAULT_FPS = float(VIDEO_FPS)
DEFAULT_BUFFER_SIZE = 30
DEFAULT_MAX_CHANGES = 100
DEFAULT_DOWNSAMPLE = (64, 36)
DEFAULT_GRID = (8, 6)
DEFAULT_PIXEL_THRESHOLD = 12
DEFAULT_DIFF_THRESHOLD = 0.005
DEFAULT_CELL_MEAN_THRESHOLD = 3.0

_BILINEAR = getattr(getattr(Image, 'Resampling', Image), 'BILINEAR')
_LANCZOS = getattr(getattr(Image, 'Resampling', Image), 'LANCZOS')


def configured_fps(default: float = DEFAULT_FPS) -> float:
    """Target local capture rate from app settings (default 5 fps)."""
    raw = app_setting('COGNITRIX_SCREEN_STREAM_FPS', str(default))
    try:
        value = float(str(raw).strip())
    except (TypeError, ValueError):
        return float(default)
    return max(0.2, min(30.0, value))


@dataclass(frozen=True)
class Region:
    """Coarse changed-region bounding box in source image pixel coordinates."""
    x: int
    y: int
    width: int
    height: int

    @property
    def rect(self) -> tuple[int, int, int, int]:
        return (self.x, self.y, self.x + self.width, self.y + self.height)

    @property
    def area(self) -> int:
        return max(0, self.width) * max(0, self.height)

    def to_dict(self) -> dict[str, int]:
        return {'x': self.x, 'y': self.y, 'width': self.width, 'height': self.height}


@dataclass(frozen=True)
class ChangeEvent:
    """One detected visual and/or accessibility transition on a window."""
    seq: int
    timestamp: float
    window_id: int | None
    pixel_delta: float
    changed_regions: tuple[Region, ...] = ()
    a11y_changed: bool = False
    a11y_fingerprint: str = ''
    a11y_summary: str = ''
    kind: str = 'none'  # 'initial' | 'visual' | 'a11y' | 'both' | 'none'

    def to_dict(self) -> dict[str, Any]:
        return {
            'seq': self.seq,
            'timestamp': self.timestamp,
            'window_id': self.window_id,
            'pixel_delta': round(self.pixel_delta, 4),
            'changed_regions': [r.to_dict() for r in self.changed_regions],
            'a11y_changed': self.a11y_changed,
            'a11y_fingerprint': self.a11y_fingerprint,
            'a11y_summary': self.a11y_summary,
            'kind': self.kind,
        }


def _encode_pil_image(
    img: Image.Image,
    fmt: str = 'jpeg',
    *,
    quality: int = 75,
    max_width: int = MAX_WIDTH,
) -> tuple[bytes, str]:
    """Encode a PIL image for model / realtime video transport."""
    if max_width and img.width > max_width:
        scale = max_width / float(img.width)
        new_h = max(1, round(img.height * scale))
        img = img.resize((int(max_width), new_h), _LANCZOS)
    buf = io.BytesIO()
    fmt_lower = (fmt or 'jpeg').strip().lower()
    if fmt_lower in ('jpg', 'jpeg'):
        img.convert('RGB').save(buf, format='JPEG', quality=int(quality), optimize=True)
        return buf.getvalue(), 'image/jpeg'
    img.convert('RGB').save(buf, format='PNG')
    return buf.getvalue(), 'image/png'


@dataclass
class StreamFrame:
    """A single masked frame stored in the monitor's rolling buffer."""
    seq: int
    timestamp: float
    window_id: int | None
    image: Image.Image | None
    size: tuple[int, int]
    pixel_delta: float = 0.0
    changed_regions: list[Region] = field(default_factory=list)
    a11y_fingerprint: str = ''
    a11y_changed: bool = False
    a11y_summary: str = ''
    masked: bool = False

    def encode(self, fmt: str = 'jpeg', *, quality: int = 75, max_width: int = MAX_WIDTH) -> tuple[bytes, str]:
        """Encode the masked frame for model / realtime video transport."""
        if self.image is None:
            raise ValueError('StreamFrame image has been released after being superseded.')
        return _encode_pil_image(self.image, fmt, quality=quality, max_width=max_width)


@dataclass
class DecisionPacket:
    """Latest masked frame + accumulated delta since the previous decision point."""
    window_id: int | None
    seq: int
    timestamp: float
    frame: Image.Image | None
    image_size: tuple[int, int]
    changed_regions: list[Region]
    delta_summary: str
    changes_since_last: list[ChangeEvent]
    a11y_changed: bool
    a11y_fingerprint: str
    is_animating: bool
    stable_for_ms: float
    frame_count: int
    masked: bool

    def to_metadata_dict(self) -> dict[str, Any]:
        return {
            'window_id': self.window_id,
            'seq': self.seq,
            'timestamp': self.timestamp,
            'image_size': list(self.image_size),
            'changed_regions': [r.to_dict() for r in self.changed_regions],
            'delta_summary': self.delta_summary,
            'changes_since_last': [c.to_dict() for c in self.changes_since_last],
            'a11y_changed': self.a11y_changed,
            'a11y_fingerprint': self.a11y_fingerprint,
            'is_animating': self.is_animating,
            'stable_for_ms': round(self.stable_for_ms, 1),
            'frame_count': self.frame_count,
            'masked': self.masked,
        }


@dataclass(frozen=True)
class LiveFrame:
    """Rate-limited, delta-filtered masked frame for Gemini Live / OpenAI Realtime."""
    seq: int
    timestamp: float
    window_id: int | None
    image: Image.Image
    data: bytes
    mime_type: str
    pixel_delta: float
    changed_regions: tuple[Region, ...]
    a11y_changed: bool
    delta_summary: str


def _coerce_image(raw: Any) -> Image.Image | None:
    if raw is None:
        return None
    if isinstance(raw, Image.Image):
        return raw
    if isinstance(raw, (bytes, bytearray, memoryview)):
        with Image.open(io.BytesIO(bytes(raw))) as opened:
            return opened.copy()
    raise TypeError(f'Unsupported frame type: {type(raw).__name__}')


def _downsample_gray(image: Image.Image, size: tuple[int, int] = DEFAULT_DOWNSAMPLE) -> Image.Image:
    gray = image if image.mode == 'L' else image.convert('L')
    if gray.size != size:
        gray = gray.resize(size, _BILINEAR)
    return gray


def merge_regions(regions: Iterable[Region]) -> list[Region]:
    """Merge overlapping or adjacent bounding boxes into compact regions."""
    boxes = [list(r.rect) for r in regions if r.width > 0 and r.height > 0]
    if len(boxes) <= 1:
        return [Region(b[0], b[1], b[2] - b[0], b[3] - b[1]) for b in boxes]

    merged = True
    while merged:
        merged = False
        out: list[list[int]] = []
        while boxes:
            cur = boxes.pop(0)
            i = 0
            while i < len(boxes):
                other = boxes[i]
                if not (cur[2] < other[0] or other[2] < cur[0] or cur[3] < other[1] or other[3] < cur[1]):
                    cur = [min(cur[0], other[0]), min(cur[1], other[1]),
                           max(cur[2], other[2]), max(cur[3], other[3])]
                    boxes.pop(i)
                    merged = True
                else:
                    i += 1
            out.append(cur)
        boxes = out

    result = [Region(b[0], b[1], b[2] - b[0], b[3] - b[1]) for b in boxes]
    result.sort(key=lambda r: (r.y, r.x))
    return result


def compute_frame_diff(
    prev_gray: Image.Image,
    cur_gray: Image.Image,
    orig_size: tuple[int, int],
    *,
    grid: tuple[int, int] = DEFAULT_GRID,
    pixel_threshold: int = DEFAULT_PIXEL_THRESHOLD,
    cell_mean_threshold: float = DEFAULT_CELL_MEAN_THRESHOLD,
) -> tuple[float, list[Region]]:
    """Compute normalized pixel delta and coarse changed-region bounding boxes.

    Runs strictly on small downsampled grayscale frames with Pillow + stdlib.
    """
    w, h = cur_gray.size
    if prev_gray.size != (w, h):
        prev_gray = prev_gray.resize((w, h), _BILINEAR)
    diff_bytes = ImageChops.difference(prev_gray, cur_gray).tobytes()
    total = len(diff_bytes)
    if total == 0:
        return 0.0, []

    changed_px = sum(1 for b in diff_bytes if b >= pixel_threshold)
    pixel_delta = changed_px / float(total)
    if changed_px == 0:
        return 0.0, []

    cols, rows = max(1, int(grid[0])), max(1, int(grid[1]))
    active: list[list[bool]] = [[False] * cols for _ in range(rows)]
    for r in range(rows):
        y0 = (r * h) // rows
        y1 = max(y0 + 1, ((r + 1) * h) // rows)
        for c in range(cols):
            x0 = (c * w) // cols
            x1 = max(x0 + 1, ((c + 1) * w) // cols)
            cell_sum = 0
            cell_changed = 0
            cell_n = 0
            for yy in range(y0, y1):
                row_off = yy * w
                for xx in range(x0, x1):
                    val = diff_bytes[row_off + xx]
                    cell_sum += val
                    if val >= pixel_threshold:
                        cell_changed += 1
                    cell_n += 1
            if cell_n > 0 and cell_changed > 0:
                cell_mean = cell_sum / float(cell_n)
                if cell_mean >= cell_mean_threshold or (cell_changed / float(cell_n)) >= 0.05:
                    active[r][c] = True

    # Connected-component clustering over active grid cells (4-connected).
    orig_w, orig_h = max(1, int(orig_size[0])), max(1, int(orig_size[1]))
    visited = [[False] * cols for _ in range(rows)]
    regions: list[Region] = []
    for r in range(rows):
        for c in range(cols):
            if not active[r][c] or visited[r][c]:
                continue
            stack = [(r, c)]
            visited[r][c] = True
            min_r = max_r = r
            min_c = max_c = c
            while stack:
                cr, cc = stack.pop()
                min_r, max_r = min(min_r, cr), max(max_r, cr)
                min_c, max_c = min(min_c, cc), max(max_c, cc)
                for dr, dc in ((-1, 0), (1, 0), (0, -1), (0, 1)):
                    nr, nc = cr + dr, cc + dc
                    if 0 <= nr < rows and 0 <= nc < cols and active[nr][nc] and not visited[nr][nc]:
                        visited[nr][nc] = True
                        stack.append((nr, nc))
            rx0 = int(round(min_c * orig_w / cols))
            ry0 = int(round(min_r * orig_h / rows))
            rx1 = min(orig_w, int(round((max_c + 1) * orig_w / cols)))
            ry1 = min(orig_h, int(round((max_r + 1) * orig_h / rows)))
            regions.append(Region(rx0, ry0, max(1, rx1 - rx0), max(1, ry1 - ry0)))

    return pixel_delta, merge_regions(regions)


def _element_key_value(el: Any) -> tuple[tuple[str, str], str]:
    if isinstance(el, dict):
        role = str(el.get('role') or '')
        name = str(el.get('name') or '')
        val = el.get('value')
        state = el.get('state') or {}
    else:
        role = str(getattr(el, 'role', '') or '')
        name = str(getattr(el, 'name', '') or '')
        val = getattr(el, 'value', None)
        state = getattr(el, 'state', None) or {}
    visible_state = sorted((k, v) for k, v in state.items() if not str(k).startswith('_'))
    return (role, name), f'{val}|{visible_state}'


def _parse_a11y(raw: Any) -> tuple[str, dict[tuple[str, str], str] | None]:
    if raw is None:
        return '', None
    if isinstance(raw, str):
        return raw, None
    title = ''
    elements: Any = None
    if isinstance(raw, dict):
        if 'elements' not in raw and 'fingerprint' in raw:
            return str(raw.get('fingerprint') or ''), None
        title = str(raw.get('title') or '')
        elements = raw.get('elements')
        if elements is None:
            return str(raw.get('fingerprint') or ''), None
    elif isinstance(raw, tuple) and len(raw) == 2 and isinstance(raw[0], str) and isinstance(raw[1], list):
        title, elements = raw
    elif isinstance(raw, list):
        elements = raw
    else:
        return str(raw), None

    h = hashlib.sha1(title.encode('utf-8', 'replace'))
    el_map: dict[tuple[str, str], str] = {}
    for el in elements:
        key, desc = _element_key_value(el)
        h.update(f'{key[0]}|{key[1]}|{desc}\n'.encode('utf-8', 'replace'))
        el_map[key] = desc
    return h.hexdigest(), el_map


def _summarize_a11y_diff(
    prev_map: dict[tuple[str, str], str] | None,
    cur_map: dict[tuple[str, str], str] | None,
) -> str:
    if prev_map is None or cur_map is None:
        return 'a11y fingerprint changed'
    added = [k for k in cur_map if k not in prev_map]
    removed = [k for k in prev_map if k not in cur_map]
    changed = [k for k in cur_map if k in prev_map and cur_map[k] != prev_map[k]]
    bits: list[str] = []
    if added:
        names = ', '.join(f'{r} {n!r}'.strip() for r, n in added[:3])
        bits.append(f'+{len(added)} ({names})')
    if removed:
        bits.append(f'-{len(removed)} removed')
    if changed:
        names = ', '.join(f'{r} {n!r}'.strip() for r, n in changed[:3])
        bits.append(f'~{len(changed)} ({names})')
    return 'a11y ' + '; '.join(bits) if bits else 'a11y fingerprint changed'


def _accepts_arg_count(fn: Callable[..., Any]) -> int | None:
    """Return max positional parameters accepted, or None if varargs (*args)."""
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return None
    count = 0
    for param in sig.parameters.values():
        if param.kind is inspect.Parameter.VAR_POSITIONAL:
            return None
        if param.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD):
            count += 1
    return count


def _call_source(fn: Callable[..., Any], argc: int | None, window_id: int | None) -> Any:
    if argc == 0:
        return fn()
    return fn(window_id)


def _call_mask(fn: Callable[..., Any], argc: int | None, image: Image.Image, window_id: int | None) -> Any:
    if argc == 1:
        return fn(image)
    return fn(image, window_id)


class _WindowState:
    __slots__ = (
        'window_id', 'frames', 'changes', 'prev_gray', 'prev_size',
        'prev_a11y_fp', 'prev_a11y_map', 'first_frame_at', 'last_frame_at',
        'last_change_at', 'recent_visual_changes', 'seq', 'last_read_seq',
    )

    def __init__(self, window_id: int | None, buffer_size: int, max_changes: int):
        self.window_id = window_id
        self.frames: deque[StreamFrame] = deque(maxlen=max(1, int(buffer_size)))
        self.changes: deque[ChangeEvent] = deque(maxlen=max(1, int(max_changes)))
        self.prev_gray: Image.Image | None = None
        self.prev_size: tuple[int, int] | None = None
        self.prev_a11y_fp: str = ''
        self.prev_a11y_map: dict[tuple[str, str], str] | None = None
        self.first_frame_at: float | None = None
        self.last_frame_at: float | None = None
        self.last_change_at: float | None = None
        self.recent_visual_changes: deque[float] = deque()
        self.seq: int = 0
        self.last_read_seq: int = 0


class ScreenStreamMonitor:
    """Continuous local screen monitor with downsampled diffing, a11y tracking,
    saved-sign-in masking, decision packets, and live-frame iteration.

    No cloud calls are made inside this monitor. Every captured frame passes
    through ``mask_frame`` (when provided) before diffing, buffering, or
    streaming so masked sign-in pixels never enter the rolling buffer.
    """

    def __init__(
        self,
        *,
        frame_source: Callable[..., Any] | None = None,
        a11y_source: Callable[..., Any] | None = None,
        mask_frame: Callable[..., Any] | None = None,
        window_id: int | None = None,
        fps: float | None = None,
        buffer_size: int = DEFAULT_BUFFER_SIZE,
        max_changes: int = DEFAULT_MAX_CHANGES,
        downsample_size: tuple[int, int] = DEFAULT_DOWNSAMPLE,
        grid: tuple[int, int] = DEFAULT_GRID,
        pixel_threshold: int = DEFAULT_PIXEL_THRESHOLD,
        diff_threshold: float = DEFAULT_DIFF_THRESHOLD,
        cell_mean_threshold: float = DEFAULT_CELL_MEAN_THRESHOLD,
        settle_ms: float | None = None,
        animation_window_ms: float | None = None,
        animation_min_changes: int = 2,
        clock: Callable[[], float] = time.monotonic,
        offload_sync: bool = True,
    ) -> None:
        self._frame_source = frame_source
        self._a11y_source = a11y_source
        self._mask_frame = mask_frame
        self._frame_argc = _accepts_arg_count(frame_source) if frame_source is not None else None
        self._a11y_argc = _accepts_arg_count(a11y_source) if a11y_source is not None else None
        self._mask_argc = _accepts_arg_count(mask_frame) if mask_frame is not None else None

        self.default_window_id = window_id
        self.fps = max(0.2, min(30.0, float(fps if fps is not None else configured_fps())))
        self.buffer_size = max(1, int(buffer_size))
        self.max_changes = max(1, int(max_changes))
        self.downsample_size = downsample_size
        self.grid = grid
        self.pixel_threshold = int(pixel_threshold)
        self.diff_threshold = float(diff_threshold)
        self.cell_mean_threshold = float(cell_mean_threshold)
        self.settle_ms = float(settle_ms if settle_ms is not None else max(350.0, 2000.0 / self.fps))
        self.animation_window_ms = float(
            animation_window_ms if animation_window_ms is not None else max(1000.0, 5000.0 / self.fps)
        )
        self.animation_min_changes = max(1, int(animation_min_changes))
        self._clock = clock
        self._offload_sync = bool(offload_sync)

        self._lock = threading.RLock()
        self._windows: dict[int | None, _WindowState] = {}
        self._waiters: list[tuple[asyncio.AbstractEventLoop, asyncio.Event]] = []
        self._task: asyncio.Task | None = None
        self._running = False
        self._stop_event: asyncio.Event | None = None

    @classmethod
    def from_driver(
        cls,
        driver: Any,
        window_id: int,
        *,
        fps: float | None = None,
        mask_frame: Callable[..., Any] | None = None,
        viewer: Any = None,
        **kwargs: Any,
    ) -> ScreenStreamMonitor:
        """Build a monitor backed by a ``Driver`` or ``RemoteDriver`` instance.

        Respects ``driver.held_by`` (skips capture while a human holds control)
        and falls back to ``driver.look`` when ``backend.capture`` is absent
        (e.g. ``RemoteDriver``). Raises ``Unsupported`` when neither capture nor
        ``look`` is available.
        """
        backend = getattr(driver, 'backend', None)
        has_capture = backend is not None and callable(getattr(backend, 'capture', None))
        has_fingerprint = backend is not None and callable(getattr(backend, 'fingerprint', None))
        has_look = callable(getattr(driver, 'look', None))

        if not has_capture and not has_look:
            from cognitrix.computer import Unsupported

            raise Unsupported('Driver does not support screen capture or look() for screen streaming.')

        look_cache: dict[int, Any] = {}
        stream_viewer = viewer if viewer is not None else ('screen_stream', id(driver))

        def _is_held() -> bool:
            return bool(getattr(driver, 'held_by', None))

        def _call_look(target: int) -> tuple[Any, Any]:
            look_fn = driver.look
            try:
                sig = inspect.signature(look_fn)
                params = sig.parameters
                has_varkw = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())
                pos = [
                    p for p in params.values()
                    if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
                ]
            except (TypeError, ValueError):
                params = {}
                has_varkw = False
                pos = []

            kw: dict[str, Any] = {}
            if 'viewer' in params or has_varkw:
                kw['viewer'] = stream_viewer
            if len(pos) >= 3:
                out = look_fn(target, None, 1_000_000, **kw)
            else:
                out = look_fn(target, **kw)
            if isinstance(out, tuple) and len(out) >= 2:
                return out[0], out[1]
            return out, None

        def _capture(wid: int | None) -> Any:
            if _is_held():
                return None
            target = int(window_id if wid is None else wid)
            if has_capture:
                image, _origin, _note = backend.capture(target)
                return image
            image, snap = _call_look(target)
            if snap is not None:
                title = ''
                if backend is not None and callable(getattr(backend, 'window', None)):
                    try:
                        win = backend.window(target)
                        if win is not None:
                            title = str(getattr(win, 'title', '') or '')
                    except Exception:
                        title = ''
                elements = list(getattr(snap, 'elements', None) or [])
                look_cache[target] = (title, elements) if title else elements
            return image

        def _a11y(wid: int | None) -> Any:
            if _is_held():
                return None
            target = int(window_id if wid is None else wid)
            if has_fingerprint:
                return str(backend.fingerprint(target) or '')
            if target in look_cache:
                return look_cache.pop(target)
            snap = (getattr(driver, '_snapshots', None) or {}).get(target)
            if snap is not None:
                return list(getattr(snap, 'elements', None) or [])
            return ''

        return cls(
            frame_source=_capture,
            a11y_source=_a11y,
            mask_frame=mask_frame,
            window_id=window_id,
            fps=fps,
            **kwargs,
        )

    # -- lifecycle ------------------------------------------------------------

    @property
    def running(self) -> bool:
        return self._running and (self._task is None or not self._task.done())

    async def start(self, window_id: int | None = None) -> None:
        """Start the background capture loop at ``self.fps``."""
        if self.running:
            return
        if window_id is not None:
            self.default_window_id = window_id
        self._running = True
        self._stop_event = asyncio.Event()
        self._task = asyncio.create_task(self._loop(), name='screen-stream-monitor')

    async def stop(self) -> None:
        """Stop the background capture loop and wake live-frame consumers."""
        self._running = False
        if self._stop_event is not None:
            self._stop_event.set()
        task = self._task
        self._task = None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        self._notify_waiters()

    async def __aenter__(self) -> ScreenStreamMonitor:
        await self.start()
        return self

    async def __aexit__(self, *exc_info: Any) -> None:
        await self.stop()

    async def _loop(self) -> None:
        interval = 1.0 / self.fps
        stop_ev = self._stop_event
        while self._running:
            started = self._clock()
            try:
                await self.acapture_once(self.default_window_id)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.debug('ScreenStreamMonitor capture tick failed', exc_info=True)
            elapsed = max(0.0, self._clock() - started)
            sleep_s = max(0.005, interval - elapsed)
            if stop_ev is None:
                await asyncio.sleep(sleep_s)
            else:
                try:
                    await asyncio.wait_for(stop_ev.wait(), timeout=sleep_s)
                    break
                except TimeoutError:
                    continue

    # -- single-tick capture & ingestion --------------------------------------

    def capture_once(self, window_id: int | None = None) -> StreamFrame | None:
        """Synchronously capture and process one frame from the injected sources."""
        if self._frame_source is None:
            return None
        wid = self.default_window_id if window_id is None else window_id
        raw_frame = _call_source(self._frame_source, self._frame_argc, wid)
        if inspect.isawaitable(raw_frame):
            raise RuntimeError('frame_source is async; use await acapture_once()')
        raw_a11y = None
        if self._a11y_source is not None:
            raw_a11y = _call_source(self._a11y_source, self._a11y_argc, wid)
            if inspect.isawaitable(raw_a11y):
                raise RuntimeError('a11y_source is async; use await acapture_once()')
        image = _coerce_image(raw_frame)
        if image is None:
            return None
        masked_flag = False
        if self._mask_frame is not None:
            try:
                masked_out = _call_mask(self._mask_frame, self._mask_argc, image, wid)
                if inspect.isawaitable(masked_out):
                    raise RuntimeError('mask_frame is async; use await acapture_once()')
                image = _coerce_image(masked_out)
                if image is None:
                    return None
                masked_flag = True
            except Exception:
                logger.warning('mask_frame failed; dropping frame to avoid leaking unmasked pixels', exc_info=True)
                return None
        return self._ingest(image, wid, raw_a11y, masked=masked_flag)

    async def acapture_once(self, window_id: int | None = None) -> StreamFrame | None:
        """Asynchronously capture and process one frame (supports sync or async sources)."""
        if self._frame_source is None:
            return None
        wid = self.default_window_id if window_id is None else window_id
        raw_frame = await self._run_callable(self._frame_source, self._frame_argc, wid)
        if raw_frame is None:
            return None
        raw_a11y = None
        if self._a11y_source is not None:
            raw_a11y = await self._run_callable(self._a11y_source, self._a11y_argc, wid)
        image = await asyncio.to_thread(_coerce_image, raw_frame)
        if image is None:
            return None
        masked_flag = False
        if self._mask_frame is not None:
            try:
                masked_out = await self._run_mask(image, wid)
                if masked_out is None:
                    return None
                image = await asyncio.to_thread(_coerce_image, masked_out)
                if image is None:
                    return None
                masked_flag = True
            except Exception:
                logger.warning('mask_frame failed; dropping frame to avoid leaking unmasked pixels', exc_info=True)
                return None
        return await asyncio.to_thread(self._ingest, image, wid, raw_a11y, masked=masked_flag)

    async def _run_callable(self, fn: Callable[..., Any], argc: int | None, wid: int | None) -> Any:
        if inspect.iscoroutinefunction(fn):
            return await _call_source(fn, argc, wid)
        if self._offload_sync:
            res = await asyncio.to_thread(_call_source, fn, argc, wid)
        else:
            res = _call_source(fn, argc, wid)
        return await res if inspect.isawaitable(res) else res

    async def _run_mask(self, image: Image.Image, wid: int | None) -> Any:
        fn = self._mask_frame
        assert fn is not None
        if inspect.iscoroutinefunction(fn):
            return await _call_mask(fn, self._mask_argc, image, wid)
        if self._offload_sync:
            res = await asyncio.to_thread(_call_mask, fn, self._mask_argc, image, wid)
        else:
            res = _call_mask(fn, self._mask_argc, image, wid)
        return await res if inspect.isawaitable(res) else res

    def _state(self, window_id: int | None) -> _WindowState:
        st = self._windows.get(window_id)
        if st is None:
            st = _WindowState(window_id, self.buffer_size, self.max_changes)
            self._windows[window_id] = st
        return st

    def _ingest(
        self,
        image: Image.Image,
        window_id: int | None,
        raw_a11y: Any = None,
        *,
        masked: bool = False,
    ) -> StreamFrame:
        now = float(self._clock())
        cur_gray = _downsample_gray(image, self.downsample_size)
        cur_size = image.size
        a11y_fp, a11y_map = _parse_a11y(raw_a11y)

        with self._lock:
            st = self._state(window_id)
            st.seq += 1
            seq = st.seq
            is_initial = st.prev_gray is None

            if is_initial:
                pixel_delta = 0.0
                regions: list[Region] = []
                visual_changed = False
                a11y_changed = False
                a11y_summary = ''
                st.first_frame_at = now
            else:
                if st.prev_size != cur_size:
                    pixel_delta = 1.0
                    regions = [Region(0, 0, cur_size[0], cur_size[1])]
                else:
                    pixel_delta, regions = compute_frame_diff(
                        st.prev_gray,
                        cur_gray,
                        cur_size,
                        grid=self.grid,
                        pixel_threshold=self.pixel_threshold,
                        cell_mean_threshold=self.cell_mean_threshold,
                    )
                visual_changed = pixel_delta >= self.diff_threshold
                a11y_changed = bool(a11y_fp and st.prev_a11y_fp and a11y_fp != st.prev_a11y_fp)
                a11y_summary = _summarize_a11y_diff(st.prev_a11y_map, a11y_map) if a11y_changed else ''

            st.prev_gray = cur_gray
            st.prev_size = cur_size
            if a11y_fp:
                st.prev_a11y_fp = a11y_fp
                st.prev_a11y_map = a11y_map
            st.last_frame_at = now

            if visual_changed:
                st.recent_visual_changes.append(now)
                cutoff = now - (self.animation_window_ms / 1000.0)
                while st.recent_visual_changes and st.recent_visual_changes[0] < cutoff:
                    st.recent_visual_changes.popleft()

            if visual_changed or a11y_changed:
                st.last_change_at = now
                kind = 'both' if (visual_changed and a11y_changed) else ('visual' if visual_changed else 'a11y')
                st.changes.append(ChangeEvent(
                    seq=seq,
                    timestamp=now,
                    window_id=window_id,
                    pixel_delta=pixel_delta,
                    changed_regions=tuple(regions),
                    a11y_changed=a11y_changed,
                    a11y_fingerprint=st.prev_a11y_fp,
                    a11y_summary=a11y_summary,
                    kind=kind,
                ))

            frame = StreamFrame(
                seq=seq,
                timestamp=now,
                window_id=window_id,
                image=image,
                size=cur_size,
                pixel_delta=pixel_delta,
                changed_regions=regions,
                a11y_fingerprint=st.prev_a11y_fp,
                a11y_changed=a11y_changed,
                a11y_summary=a11y_summary,
                masked=masked,
            )
            if st.frames:
                st.frames[-1].image = None
            st.frames.append(frame)

        self._notify_waiters()
        return frame

    # -- status & inspection --------------------------------------------------

    def _resolve_state(self, window_id: int | None = None) -> _WindowState | None:
        if window_id is not None:
            return self._windows.get(window_id)
        if self.default_window_id in self._windows:
            return self._windows[self.default_window_id]
        if self._windows:
            return next(iter(self._windows.values()))
        return None

    def _stable_ms_locked(self, st: _WindowState | None, now: float) -> float:
        if st is None or st.first_frame_at is None:
            return 0.0
        anchor = st.last_change_at if st.last_change_at is not None else st.first_frame_at
        return max(0.0, (now - anchor) * 1000.0)

    def _is_animating_locked(self, st: _WindowState | None, now: float) -> bool:
        if st is None or st.first_frame_at is None:
            return False
        cutoff = now - (self.animation_window_ms / 1000.0)
        while st.recent_visual_changes and st.recent_visual_changes[0] < cutoff:
            st.recent_visual_changes.popleft()
        stable_ms = self._stable_ms_locked(st, now)
        return len(st.recent_visual_changes) >= self.animation_min_changes and stable_ms < self.settle_ms

    @property
    def is_animating(self) -> bool:
        return self.is_window_animating(self.default_window_id)

    def is_window_animating(self, window_id: int | None = None) -> bool:
        now = float(self._clock())
        with self._lock:
            return self._is_animating_locked(self._resolve_state(window_id), now)

    @property
    def stable_for_ms(self) -> float:
        return self.window_stable_for_ms(self.default_window_id)

    def window_stable_for_ms(self, window_id: int | None = None) -> float:
        now = float(self._clock())
        with self._lock:
            return self._stable_ms_locked(self._resolve_state(window_id), now)

    @property
    def recent_changes(self) -> list[ChangeEvent]:
        return self.get_recent_changes(self.default_window_id)

    def get_recent_changes(self, window_id: int | None = None, limit: int | None = None) -> list[ChangeEvent]:
        with self._lock:
            st = self._resolve_state(window_id)
            if st is None:
                return []
            items = list(st.changes)
            return items[-int(limit):] if limit is not None and limit > 0 else items

    def latest_frame(self, window_id: int | None = None) -> StreamFrame | None:
        with self._lock:
            st = self._resolve_state(window_id)
            if st is None or not st.frames:
                return None
            return st.frames[-1]

    def frames(self, window_id: int | None = None) -> list[StreamFrame]:
        with self._lock:
            st = self._resolve_state(window_id)
            return list(st.frames) if st is not None else []

    def drop_window(self, window_id: int | None) -> bool:
        """Release buffered frames and diff state for ``window_id``."""
        with self._lock:
            st = self._windows.pop(window_id, None)
            if st is None:
                return False
            for frame in st.frames:
                frame.image = None
            st.frames.clear()
            st.changes.clear()
            st.recent_visual_changes.clear()
            st.prev_gray = None
            st.prev_a11y_map = None
            return True

    # -- decision packet ------------------------------------------------------

    def get_decision_packet(self, window_id: int | None = None, *, peek: bool = False) -> DecisionPacket:
        """Return the latest *masked* frame, merged changed regions, and a concise
        delta summary accumulated since the previous call for ``window_id``."""
        now = float(self._clock())
        with self._lock:
            st = self._resolve_state(window_id)
            if st is None or not st.frames:
                return DecisionPacket(
                    window_id=window_id if window_id is not None else self.default_window_id,
                    seq=0,
                    timestamp=now,
                    frame=None,
                    image_size=(0, 0),
                    changed_regions=[],
                    delta_summary='No frames captured yet.',
                    changes_since_last=[],
                    a11y_changed=False,
                    a11y_fingerprint='',
                    is_animating=False,
                    stable_for_ms=0.0,
                    frame_count=0,
                    masked=False,
                )

            latest = st.frames[-1]
            prev_read = st.last_read_seq
            since_changes = [c for c in st.changes if c.seq > prev_read]
            frame_count = max(0, latest.seq - prev_read)
            all_regions = [r for c in since_changes for r in c.changed_regions]
            merged = merge_regions(all_regions)
            a11y_changed = any(c.a11y_changed for c in since_changes)
            animating = self._is_animating_locked(st, now)
            stable_ms = self._stable_ms_locked(st, now)
            summary = _format_delta_summary(
                prev_read=prev_read,
                latest=latest,
                changes=since_changes,
                regions=merged,
                a11y_changed=a11y_changed,
                is_animating=animating,
                stable_for_ms=stable_ms,
            )
            if not peek:
                st.last_read_seq = latest.seq

            return DecisionPacket(
                window_id=st.window_id,
                seq=latest.seq,
                timestamp=latest.timestamp,
                frame=latest.image,
                image_size=latest.size,
                changed_regions=merged,
                delta_summary=summary,
                changes_since_last=since_changes,
                a11y_changed=a11y_changed,
                a11y_fingerprint=st.prev_a11y_fp,
                is_animating=animating,
                stable_for_ms=stable_ms,
                frame_count=frame_count,
                masked=latest.masked,
            )

    # -- live frame iterator (Gemini Live / OpenAI Realtime) ------------------

    def _register_waiter(self) -> tuple[asyncio.AbstractEventLoop, asyncio.Event]:
        entry = (asyncio.get_running_loop(), asyncio.Event())
        with self._lock:
            self._waiters.append(entry)
        return entry

    def _unregister_waiter(self, entry: tuple[asyncio.AbstractEventLoop, asyncio.Event]) -> None:
        with self._lock:
            self._waiters = [w for w in self._waiters if w is not entry]

    def _notify_waiters(self) -> None:
        with self._lock:
            waiters = list(self._waiters)
        for loop, ev in waiters:
            try:
                loop.call_soon_threadsafe(ev.set)
            except RuntimeError:
                self._unregister_waiter((loop, ev))

    async def iter_live_frames(
        self,
        window_id: int | None = None,
        *,
        min_delta: float = 0.01,
        max_fps: float = 1.0,
        fmt: str = 'jpeg',
        quality: int = 75,
        max_width: int = MAX_WIDTH,
        include_initial: bool = True,
        include_a11y_changes: bool = True,
        heartbeat_s: float | None = None,
    ) -> AsyncIterator[LiveFrame]:
        """Yield delta-filtered, rate-limited encoded masked frames ready for
        Gemini Live / OpenAI Realtime video input.

        Stops cleanly when the monitor is stopped or the consumer exits.
        """
        min_interval = 1.0 / max(0.05, float(max_fps))
        waiter = self._register_waiter()
        _, event = waiter
        last_seen_seq = 0
        last_emitted_at: float | None = None
        pending_frame: StreamFrame | None = None
        pending_image: Image.Image | None = None
        pending_max_delta = 0.0
        pending_regions: list[Region] = []
        pending_a11y = False

        try:
            while True:
                event.clear()
                new_frames: list[tuple[StreamFrame, Image.Image | None]] = []
                latest_img: Image.Image | None = None
                with self._lock:
                    st = self._resolve_state(window_id)
                    if st is not None:
                        new_frames = [(f, f.image) for f in st.frames if f.seq > last_seen_seq]
                        if st.frames:
                            latest_img = st.frames[-1].image

                for frame, frame_img in new_frames:
                    last_seen_seq = frame.seq
                    is_first = last_emitted_at is None and include_initial
                    triggered = (
                        is_first
                        or frame.pixel_delta >= min_delta
                        or (include_a11y_changes and frame.a11y_changed)
                    )
                    if triggered:
                        pending_frame = frame
                        if frame_img is not None:
                            pending_image = frame_img
                        elif latest_img is not None:
                            pending_image = latest_img
                        pending_max_delta = max(pending_max_delta, frame.pixel_delta)
                        pending_regions.extend(frame.changed_regions)
                        pending_a11y = pending_a11y or frame.a11y_changed

                now = float(self._clock())
                if (
                    pending_frame is None
                    and heartbeat_s is not None
                    and heartbeat_s > 0
                    and last_emitted_at is not None
                    and now - last_emitted_at >= heartbeat_s
                ):
                    with self._lock:
                        st = self._resolve_state(window_id)
                        if st is not None and st.frames:
                            pending_frame = st.frames[-1]
                            pending_image = st.frames[-1].image

                if pending_frame is not None:
                    elapsed = min_interval if last_emitted_at is None else max(0.0, now - last_emitted_at)
                    if elapsed >= min_interval:
                        emit_image = pending_image or pending_frame.image
                        if emit_image is None:
                            with self._lock:
                                st = self._resolve_state(window_id)
                                if st is not None and st.frames:
                                    emit_image = st.frames[-1].image
                        if emit_image is None:
                            pending_frame = None
                            pending_image = None
                            pending_max_delta = 0.0
                            pending_regions = []
                            pending_a11y = False
                            continue
                        merged = tuple(merge_regions(pending_regions))
                        data, mime = await asyncio.to_thread(
                            _encode_pil_image, emit_image, fmt, quality=quality, max_width=max_width
                        )
                        summary = (
                            f'initial frame ({pending_frame.size[0]}x{pending_frame.size[1]})'
                            if last_emitted_at is None
                            else _live_summary(pending_max_delta, merged, pending_a11y)
                        )
                        out = LiveFrame(
                            seq=pending_frame.seq,
                            timestamp=pending_frame.timestamp,
                            window_id=pending_frame.window_id,
                            image=emit_image,
                            data=data,
                            mime_type=mime,
                            pixel_delta=pending_max_delta,
                            changed_regions=merged,
                            a11y_changed=pending_a11y,
                            delta_summary=summary,
                        )
                        last_emitted_at = max(now, pending_frame.timestamp)
                        pending_frame = None
                        pending_image = None
                        pending_max_delta = 0.0
                        pending_regions = []
                        pending_a11y = False
                        yield out
                        continue

                if self._stop_event is not None and self._stop_event.is_set():
                    return

                timeout: float | None = None
                if pending_frame is not None and last_emitted_at is not None:
                    timeout = max(0.005, min_interval - max(0.0, float(self._clock()) - last_emitted_at))
                elif heartbeat_s is not None and heartbeat_s > 0 and last_emitted_at is not None:
                    timeout = max(0.01, heartbeat_s - max(0.0, float(self._clock()) - last_emitted_at))

                try:
                    await asyncio.wait_for(event.wait(), timeout=timeout)
                except TimeoutError:
                    continue
        finally:
            self._unregister_waiter(waiter)


def _live_summary(pixel_delta: float, regions: tuple[Region, ...], a11y_changed: bool) -> str:
    parts: list[str] = []
    if pixel_delta > 0:
        parts.append(f'delta={pixel_delta * 100:.1f}%')
    if regions:
        parts.append(f'{len(regions)} region{"s" if len(regions) != 1 else ""}')
    if a11y_changed:
        parts.append('a11y changed')
    return ', '.join(parts) or 'heartbeat'


def _format_delta_summary(
    *,
    prev_read: int,
    latest: StreamFrame,
    changes: list[ChangeEvent],
    regions: list[Region],
    a11y_changed: bool,
    is_animating: bool,
    stable_for_ms: float,
) -> str:
    state_note = 'animating' if is_animating else f'stable for {round(stable_for_ms)} ms'
    if prev_read == 0 and not changes:
        return f'Initial frame ({latest.size[0]}x{latest.size[1]}); {state_note}.'
    if not changes:
        return f'No changes since last check; {state_note}.'
    visual_changes = [c for c in changes if c.kind in ('visual', 'both')]
    parts: list[str] = []
    if visual_changes:
        max_delta = max(c.pixel_delta for c in visual_changes)
        parts.append(
            f'{len(visual_changes)} visual change{"s" if len(visual_changes) != 1 else ""} '
            f'(max {max_delta * 100:.1f}%)'
        )
    if regions:
        parts.append(f'{len(regions)} changed region{"s" if len(regions) != 1 else ""}')
    if a11y_changed:
        last_a11y = next((c.a11y_summary for c in reversed(changes) if c.a11y_summary), 'a11y updated')
        parts.append(last_a11y)
    return '; '.join(parts) + f'; {state_note}.'
