"""One desktop's driver, inside the sandbox container.

Started by the supervisor with this desktop's DISPLAY, it hosts
``Driver(LinuxBackend(), sandbox=True)`` and answers ``POST /call`` on
127.0.0.1 only. The supervisor is the only caller: it hands the worker a
token (``COGNITRIX_WORKER_TOKEN``) and sends it with every call, so another
agent's programs in the same container can't drive this desktop:

    {"method": "look", "args": {...}, "actor": {...}}
    -> {"ok": true, "result": ..., "events": [...]}
    -> {"ok": false, "error": "stale", "message": "..."}

    python -m cognitrix.computer.sandbox.worker --port 9001
"""
from __future__ import annotations

import argparse
import hmac
import json
import logging
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from cognitrix.computer import (
    Actor,
    Blocked,
    Busy,
    Driver,
    DriverError,
    HumanControl,
    Stale,
    Unsupported,
    current_actor,
)
from cognitrix.computer.sandbox import (
    element_to_dict,
    event_to_dict,
    image_to_b64,
    result_to_dict,
    snapshot_to_dict,
    window_to_dict,
)

logger = logging.getLogger('cognitrix.sandbox.worker')

TOKEN_ENV = 'COGNITRIX_WORKER_TOKEN'

_ERRORS = ((HumanControl, 'human_control'), (Stale, 'stale'), (Busy, 'busy'), (Blocked, 'blocked'),
           (Unsupported, 'unsupported'), (DriverError, 'driver'))


class Worker:
    def __init__(self, driver: Driver):
        self.driver = driver
        self._local = threading.local()
        self._recorder = None
        self._last_recording: dict | None = None
        self._video = None  # this desktop's screen video (cognitrix/computer/screen_video.py)
        driver.add_listener(self._on_event)

    def _on_event(self, event) -> None:
        bucket = getattr(self._local, 'events', None)
        if bucket is not None:
            bucket.append(event_to_dict(event))

    # Each method takes keyword arguments from JSON and returns JSON.
    def list_windows(self, query: str | None = None) -> list:
        return [window_to_dict(w) for w in self.driver.list_windows(query)]

    def window(self, window_id: int) -> dict | None:
        return window_to_dict(self.driver.backend.window(int(window_id)))

    def elements(self, window_id: int, viewer: Any = None, refresh: bool = False) -> dict:
        """Lightweight read of window info, accessibility elements, and focused control without capturing a PNG."""
        wid = int(window_id)
        win = self.driver.backend.window(wid)
        if win is None:
            if refresh:
                self.driver._snapshots.pop(wid, None)
            return {'window': None, 'elements': [], 'focused_element': None}
        if self.driver.held_by:
            return {
                'window': window_to_dict(win),
                'elements': [],
                'focused_element': None,
                'held_by': self.driver.held_by,
            }
        els = self.driver.backend.elements(wid)
        try:
            focused = self.driver.backend.focused_element(wid)
        except Exception:
            focused = None
        out: dict[str, Any] = {
            'window': window_to_dict(win),
            'elements': [element_to_dict(e) for e in els],
            'focused_element': element_to_dict(focused) if focused is not None else None,
        }
        if refresh:
            from cognitrix.computer import _SHOT_MAX_H, _SHOT_MAX_W, Snapshot, _snapshot_ids

            old = self.driver._snapshots.get(wid)
            origin = (int(win.rect[0]), int(win.rect[1]))
            size = (max(0, int(win.rect[2] - win.rect[0])), max(0, int(win.rect[3] - win.rect[1])))
            if old is not None and tuple(old.size) == size:
                scale = old.scale
            elif size[0] > 0 and size[1] > 0:
                scale = max(size[0] / _SHOT_MAX_W, size[1] / _SHOT_MAX_H, 1.0)
            else:
                scale = old.scale if old is not None else 1.0
            snap = Snapshot(f's{next(_snapshot_ids)}', wid, list(els), origin, size, scale)
            self.driver._snapshots[wid] = snap
            if viewer is not None:
                self.driver._seen[(viewer, wid)] = snap.id
            out['snapshot'] = {
                'id': snap.id,
                'origin': [origin[0], origin[1]],
                'size': [size[0], size[1]],
                'scale': float(scale),
            }
        return out

    def open(self, target: str, args: str | None = None, timeout_s: float = 12.0) -> dict | None:
        return window_to_dict(self.driver.open(target, timeout_s=float(timeout_s), args=args))

    def look(self, window_id: int, query: str | None = None, limit: int = 60, viewer: Any = None,
             crop: list[int] | tuple[int, int, int, int] | None = None) -> dict:
        crop_tuple = tuple(int(v) for v in crop) if crop is not None else None
        if crop_tuple is not None:
            image, snap, shown, note = self.driver.look(
                int(window_id), query, int(limit), viewer=viewer, crop=crop_tuple
            )
        else:
            image, snap, shown, note = self.driver.look(int(window_id), query, int(limit), viewer=viewer)
        return {'image': image_to_b64(image), 'snapshot': snapshot_to_dict(snap),
                'shown': [i for i, _ in shown], 'note': note}

    def act_on_element(self, window_id: int, index: int, action: str = 'click', snapshot_id: str | None = None,
                       viewer: Any = None, use_screen: bool = False, observe: bool = False,
                       pacing: str | None = None) -> dict:
        return result_to_dict(self.driver.act_on_element(int(window_id), int(index), action, snapshot_id,
                                                         viewer, bool(use_screen), observe=bool(observe),
                                                         pacing=None if pacing is None else str(pacing)))

    def set_text(self, window_id: int, text: str, index: int | None = None, snapshot_id: str | None = None,
                 viewer: Any = None, observe: bool = False, pacing: str | None = None) -> dict:
        return result_to_dict(self.driver.set_text(int(window_id), text, None if index is None else int(index),
                                                   snapshot_id, viewer, observe=bool(observe),
                                                   pacing=None if pacing is None else str(pacing)))

    def click_point(self, window_id: int, x: float, y: float, button: str = 'left', double: bool = False,
                    viewer: Any = None, use_screen: bool = False, observe: bool = False,
                    pacing: str | None = None, clicks: int = 1,
                    modifiers: list[str] | tuple[str, ...] | None = None) -> dict:
        kwargs: dict[str, Any] = {
            'observe': bool(observe),
            'pacing': None if pacing is None else str(pacing),
        }
        if int(clicks) != 1:
            kwargs['clicks'] = int(clicks)
        if modifiers:
            kwargs['modifiers'] = list(modifiers)
        return result_to_dict(self.driver.click_point(int(window_id), float(x), float(y), button, bool(double),
                                                      viewer, bool(use_screen), **kwargs))

    def move_pointer(self, window_id: int, x: float, y: float, use_screen: bool = False,
                     viewer: Any = None, observe: bool = False, pacing: str | None = None) -> dict:
        return result_to_dict(self.driver.move_pointer(
            int(window_id), float(x), float(y),
            use_screen=bool(use_screen), viewer=viewer, observe=bool(observe),
            pacing=None if pacing is None else str(pacing),
        ))

    def drag(self, window_id: int, from_x: float, from_y: float, to_x: float, to_y: float,
             button: str = 'left', duration_ms: int = 300, steps: int = 12,
             use_screen: bool = False, viewer: Any = None, observe: bool = False,
             pacing: str | None = None) -> dict:
        return result_to_dict(self.driver.drag(
            int(window_id), float(from_x), float(from_y), float(to_x), float(to_y),
            button=button, duration_ms=int(duration_ms), steps=int(steps),
            use_screen=bool(use_screen), viewer=viewer, observe=bool(observe),
            pacing=None if pacing is None else str(pacing),
        ))

    def mouse_button(self, window_id: int, action: str, x: float, y: float,
                     button: str = 'left', use_screen: bool = False, viewer: Any = None,
                     observe: bool = False, pacing: str | None = None) -> dict:
        return result_to_dict(self.driver.mouse_button(
            int(window_id), action, float(x), float(y),
            button=button, use_screen=bool(use_screen), viewer=viewer,
            observe=bool(observe), pacing=None if pacing is None else str(pacing),
        ))

    def type_text(self, window_id: int, text: str, x: float | None = None, y: float | None = None,
                  viewer: Any = None, use_screen: bool = False, observe: bool = False,
                  pacing: str | None = None) -> dict:
        return result_to_dict(self.driver.type_text(int(window_id), text, x, y, viewer, bool(use_screen),
                                                    observe=bool(observe),
                                                    pacing=None if pacing is None else str(pacing)))

    def press_key(self, window_id: int, keys: str, use_screen: bool = False, viewer: Any = None,
                  observe: bool = False, pacing: str | None = None, repeat: int = 1) -> dict:
        kwargs: dict[str, Any] = {
            'viewer': viewer,
            'observe': bool(observe),
            'pacing': None if pacing is None else str(pacing),
        }
        if int(repeat) != 1:
            kwargs['repeat'] = int(repeat)
        return result_to_dict(self.driver.press_key(int(window_id), keys, bool(use_screen), **kwargs))

    def _driver_held_keys(self) -> list[str]:
        fn = getattr(self.driver, 'held_keys', None)
        return list(fn()) if callable(fn) else []

    def key_hold(self, window_id: int, key: str, action: str, use_screen: bool = False,
                 viewer: Any = None, observe: bool = False, pacing: str | None = None) -> dict:
        out = result_to_dict(self.driver.key_hold(
            int(window_id), key, action,
            use_screen=bool(use_screen), viewer=viewer, observe=bool(observe),
            pacing=None if pacing is None else str(pacing),
        ))
        out['held_keys'] = self._driver_held_keys()
        return out

    def held_keys(self) -> list[str]:
        return self._driver_held_keys()

    def scroll(self, window_id: int, direction: str = 'down', amount: int = 3, index: int | None = None,
               viewer: Any = None, observe: bool = False, pacing: str | None = None,
               x: float | None = None, y: float | None = None, use_screen: bool = False) -> dict:
        kwargs: dict[str, Any] = {
            'viewer': viewer,
            'observe': bool(observe),
            'pacing': None if pacing is None else str(pacing),
        }
        if x is not None and y is not None:
            kwargs['x'] = float(x)
            kwargs['y'] = float(y)
        if use_screen:
            kwargs['use_screen'] = True
        return result_to_dict(self.driver.scroll(int(window_id), direction, int(amount),
                                                 None if index is None else int(index), **kwargs))

    def manage_window(self, window_id: int, action: str, x: int | None = None, y: int | None = None,
                      width: int | None = None, height: int | None = None, viewer: Any = None) -> dict:
        return result_to_dict(self.driver.manage_window(
            int(window_id), action,
            x=None if x is None else int(x),
            y=None if y is None else int(y),
            width=None if width is None else int(width),
            height=None if height is None else int(height),
            viewer=viewer,
        ))

    def clipboard_read(self) -> str:
        return self.driver.clipboard_read()

    def clipboard_write(self, text: str) -> dict:
        return result_to_dict(self.driver.clipboard_write(text))

    def list_monitors(self) -> list:
        return self.driver.list_monitors()

    def run_action_plan(self, window_id: int, steps: list[dict[str, Any]],
                        pacing: str | None = None, viewer: Any = None) -> dict:
        import dataclasses
        from cognitrix.computer.batch import execute_action_plan

        plan = execute_action_plan(self.driver, int(window_id), steps, pacing=pacing, viewer=viewer)
        out = {
            'ok': plan.ok,
            'steps_completed': plan.steps_completed,
            'steps_total': plan.steps_total,
            'outcomes': [dataclasses.asdict(o) for o in plan.outcomes],
            'stopped_reason': plan.stopped_reason,
            'diff_text': plan.diff_text,
            'image_b64': plan.image_b64,
            'image_mime': plan.image_mime,
            'snapshot_id': plan.snapshot_id,
            'elements_after': [element_to_dict(e) for e in plan.elements_after] if plan.elements_after is not None else None,
            'pacing': plan.pacing,
            'elapsed_ms': plan.elapsed_ms,
            'held_keys': self._driver_held_keys(),
        }
        snap = self.driver._snapshots.get(int(window_id))
        if snap is not None and snap.id == plan.snapshot_id:
            out['snapshot_origin'] = list(snap.origin)
            out['snapshot_size'] = list(snap.size)
            out['snapshot_scale'] = snap.scale
            if snap.window_rect is not None:
                out['snapshot_window_rect'] = list(snap.window_rect)
        return out

    def stop_agent(self, agent_id: str) -> None:
        self.driver.stop_agent(str(agent_id))

    def hold(self, by: str = 'the person') -> None:
        self.driver.hold(by)

    def release(self) -> None:
        # Handing back ends a recording; its steps wait for record_stop.
        if self._recorder is not None and self._recorder.recording:
            self._last_recording = self._recorder.stop()
        self.driver.release()

    def status(self) -> dict:
        return {'held_by': self.driver.held_by, 'windows': len(self.driver.list_windows()),
                'recording': bool(self._recorder and self._recorder.recording),
                'held_keys': self._driver_held_keys()}

    # Teach a task: record what the person does while they have control.
    def record_start(self) -> dict:
        if self.driver.held_by is None:
            raise HumanControl('Take over the desktop first, then show the task.')
        from cognitrix.computer.sandbox.recorder import Recorder

        if self._recorder is None:
            self._recorder = Recorder(backend=self.driver.backend)
        try:
            self._last_recording = None
            self._recorder.start()
        except ImportError:
            raise Unsupported('This computer is too old to record. Update it (Settings, Computer).') from None
        except RuntimeError as exc:
            raise Unsupported(str(exc)) from None
        return {'recording': True}

    def record_status(self) -> dict:
        rec = self._recorder
        return {'recording': bool(rec and rec.recording), 'steps': rec.steps() if rec else [],
                'error': rec.error if rec else ''}

    def record_stop(self) -> dict:
        rec = self._recorder
        if rec is not None and rec.recording:
            return rec.stop()
        last, self._last_recording = self._last_recording, None
        return last or {'steps': [], 'truncated': False}

    # A run's video of this desktop (cognitrix/computer/run_video.py).
    def _screen_video(self):
        if self._video is None:
            from cognitrix.computer.screen_video import ScreenVideo
            self._video = ScreenVideo()
        return self._video

    def video_start(self, max_seconds: float = 0, token: str = '') -> dict:
        from cognitrix.computer.screen_video import VideoUnavailable
        try:
            return self._screen_video().start(float(max_seconds or 0), token=str(token or ''))
        except VideoUnavailable as exc:
            raise Unsupported(str(exc)) from None

    def video_stop(self, token: str | None = None) -> dict:
        return self._screen_video().stop(token)

    def video_read(self, offset: int = 0, length: int = 1 << 20, token: str | None = None) -> dict:
        import base64
        data = self._screen_video().read(int(offset), int(length), token)
        return {'data': base64.b64encode(data).decode(), 'size': len(data)}

    def video_discard(self, token: str | None = None) -> None:
        self._screen_video().discard(token)

    # Code in a page of this desktop's own browser (see sandbox/pages.py).
    def _browser_window(self, window_id: int):
        info = self.driver.backend.window(int(window_id))
        if info is None:
            raise Stale('That window is gone. List the windows again.')
        return info, 'chrom' in (info.app or '').lower()

    def page_script(self, window_id: int, code: str, timeout_s: float = 10.0, url: str | None = None,
                    guarded: bool = True, one: bool = False) -> dict:
        """``guarded`` (an agent's own code): never in a page a saved sign-in
        was typed into. Cognitrix's own code, reading a call's page, isn't."""
        from cognitrix.computer.sandbox import pages

        # Code in a page can click and submit like any other action: the same
        # guards apply (the person has the computer, or pressed Stop on this agent).
        self.driver._check_stopped()
        info, chromium = self._browser_window(window_id)
        if info.blocked:
            raise Blocked(f"Can't run code in this window: {info.blocked}.")
        if not chromium:
            raise Unsupported("Code only runs in pages of this computer's Chromium browser.")
        try:
            reply = pages.run(str(code), title=info.title or '', url=url or '', timeout_s=float(timeout_s),
                              guarded=bool(guarded), details=True, **({'one': True} if one else {}))
        except pages.PagesError as exc:
            if exc.kind == 'unavailable':
                raise Unsupported("This browser was started without page scripts. Close it and open it again; "
                                  "if that doesn't help, update the agent's computer (Settings, Computer).") from None
            if exc.kind == 'no_page':
                raise Stale("The page isn't open in that window any more. Look at the window again.") from None
            if exc.kind == 'ambiguous':
                raise Unsupported('More than one tab matches that window, so none was chosen.') from None
            if exc.kind == 'sealed':
                raise Blocked(str(exc)) from None
            raise DriverError(str(exc)) from None
        return {'value': reply.get('value'), 'url': reply.get('url') or '', 'title': reply.get('title') or ''}

    def page_seal(self, window_id: int, url: str | None = None) -> dict:
        """A saved sign-in is about to be typed into this window's page: keep
        the agent's own code out of that page, and refuse (Blocked) when it
        already ran code there."""
        from cognitrix.computer.sandbox import pages

        info, chromium = self._browser_window(window_id)
        if not chromium:
            return {'sealed': False}  # code runs in no other browser's pages
        try:
            pages.seal(title=info.title or '', url=url or '')
        except pages.PagesError as exc:
            if exc.kind == 'unavailable':
                return {'sealed': False}  # started without page scripts: no code runs here either
            if exc.kind == 'scripted':
                raise Blocked(str(exc)) from None
            raise DriverError(f"Couldn't check the page before typing a saved sign-in: {exc}") from None
        return {'sealed': True}

    METHODS = frozenset({'list_windows', 'window', 'elements', 'open', 'look', 'act_on_element', 'set_text',
                         'click_point', 'move_pointer', 'drag', 'mouse_button', 'type_text', 'press_key',
                         'key_hold', 'held_keys', 'scroll', 'manage_window', 'clipboard_read', 'clipboard_write',
                         'list_monitors', 'run_action_plan', 'stop_agent', 'hold', 'release',
                         'status', 'record_start', 'record_status', 'record_stop', 'page_script', 'page_seal',
                         'video_start', 'video_stop', 'video_read', 'video_discard'})

    def call(self, method: str, args: dict, actor: dict | None) -> dict:
        if method not in self.METHODS:
            return {'ok': False, 'error': 'bad_method', 'message': f'unknown method {method!r}'}
        token = current_actor.set(Actor(**actor) if actor else None)
        self._local.events = []
        try:
            result = getattr(self, method)(**(args or {}))
            return {'ok': True, 'result': result, 'events': self._local.events}
        except TypeError as exc:
            return {'ok': False, 'error': 'bad_args', 'message': str(exc)}
        except (DriverError, Unsupported) as exc:  # Unsupported is not a DriverError
            kind = next(name for cls, name in _ERRORS if isinstance(exc, cls))
            return {'ok': False, 'error': kind, 'message': str(exc), 'events': self._local.events}
        except Exception as exc:  # keep the worker alive
            logger.exception('sandbox worker %s failed', method)
            return {'ok': False, 'error': 'internal', 'message': f'{type(exc).__name__}: {exc}'}
        finally:
            self._local.events = None
            current_actor.reset(token)


def serve(worker: Worker, port: int, host: str = '127.0.0.1', token: str = '') -> ThreadingHTTPServer:
    """``token``: what every call must carry (``X-Worker-Token``); none asked for when empty."""

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):  # quiet
            pass

        def do_POST(self):  # noqa: N802
            if self.path != '/call':
                self.send_error(404)
                return
            if token and not hmac.compare_digest(self.headers.get('X-Worker-Token') or '', token):
                self.send_error(403)
                return
            try:
                length = int(self.headers.get('Content-Length') or 0)
                body = json.loads(self.rfile.read(length) or b'{}')
                out = worker.call(str(body.get('method', '')), body.get('args') or {}, body.get('actor'))
            except (ValueError, json.JSONDecodeError):
                out = {'ok': False, 'error': 'bad_request', 'message': 'invalid JSON'}
            data = json.dumps(out).encode()
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    server = ThreadingHTTPServer((host, port), Handler)
    server.daemon_threads = True
    return server


def start_a11y_bus() -> None:
    """The accessibility bus for this desktop's session (the supervisor
    started us inside our own D-Bus session), switched on so apps expose
    their controls."""
    import shutil
    import subprocess
    import time

    launcher = next((p for p in ('/usr/libexec/at-spi-bus-launcher', '/usr/lib/at-spi2-core/at-spi-bus-launcher')
                     if os.path.exists(p)), None) or shutil.which('at-spi-bus-launcher')
    if launcher:
        subprocess.Popen([launcher, '--launch-immediately'], stdout=subprocess.DEVNULL,  # noqa: S603
                         stderr=subprocess.DEVNULL, start_new_session=True)
        time.sleep(1)
    subprocess.run(['dbus-send', '--session', '--print-reply', '--dest=org.a11y.Bus', '/org/a11y/bus',  # noqa: S603,S607
                    'org.freedesktop.DBus.Properties.Set', 'string:org.a11y.Status', 'string:IsEnabled',
                    'variant:boolean:true'], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10,
                   check=False)


def main() -> None:
    parser = argparse.ArgumentParser(description='Driver worker for one sandbox desktop')
    parser.add_argument('--port', type=int, required=True)
    parser.add_argument('--own-a11y', action='store_true',
                        help="start this desktop's own accessibility bus (the agent has its own user)")
    opts = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    # Taken out of the environment at once: the apps this worker opens don't get it.
    token = os.environ.pop(TOKEN_ENV, '')
    if opts.own_a11y:
        start_a11y_bus()
    from cognitrix.computer.linux import LinuxBackend

    worker = Worker(Driver(LinuxBackend(), sandbox=True))
    serve(worker, opts.port, token=token).serve_forever()


if __name__ == '__main__':
    main()
