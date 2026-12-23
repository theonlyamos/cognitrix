"""Background computer use: drive app windows without taking the screen.

The driver reads a window (screenshot + accessibility elements) and acts on it
through accessibility patterns or posted window messages, so the person keeps
their keyboard, mouse and foreground window. Every action reads state back and
reports one of:

- ``confirmed``: the effect was seen (value, element state, title or tree changed)
- ``unverified``: the action was delivered but no change could be seen
- ``needs_screen``: this target can't take the action in the background
- ``failed``: the action did not land (for example typed text is missing)

Only Windows has a backend today; elsewhere ``get_driver()`` raises
``Unsupported``. Platform code is imported lazily so servers never load it.
"""
from __future__ import annotations

import asyncio
import base64
import contextvars
import hashlib
import inspect
import io
import itertools
import logging
import sys
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

from cognitrix.computer._app_setting import app_setting
from cognitrix.computer.diff import ElementDiff, diff_elements, format_diff
from cognitrix.computer.pacing import (
    PacingProfile,
    current_pacing,
    normalize_pacing,
    turn_action_pacing,
)

logger = logging.getLogger('cognitrix.computer')

CONFIRMED = 'confirmed'
UNVERIFIED = 'unverified'
NEEDS_SCREEN = 'needs_screen'
FAILED = 'failed'

UNSUPPORTED_MESSAGE = (
    'Background computer use is only available on Windows and Linux (X11) for now. '
    'Use take_screenshot, mouse_click and text_input to control the screen instead.'
)


class Unsupported(RuntimeError):
    """No background driver on this platform."""


class DriverError(RuntimeError):
    """A request the driver refuses or can't serve (message is model-facing)."""


class Busy(DriverError):
    pass


class HumanControl(DriverError):
    """A person has taken over the agent's desktop."""


class Stale(DriverError):
    pass


class Blocked(DriverError):
    pass


@dataclass
class WindowInfo:
    id: int
    title: str
    app: str  # executable name, e.g. 'notepad.exe' (the real app for UWP frames)
    pid: int
    minimized: bool = False
    rect: tuple[int, int, int, int] = (0, 0, 0, 0)  # screen left, top, right, bottom
    kind: str = 'win32'  # 'win32' | 'uwp' | 'chromium' | 'console'
    blocked: str | None = None  # why the agent may not act on it
    own: bool = False  # a window of Cognitrix itself (see own_app_busy)


@dataclass
class Element:
    role: str
    name: str = ''
    value: str | None = None
    enabled: bool = True
    actions: list[str] = field(default_factory=list)
    rect: tuple[int, int, int, int] = (0, 0, 0, 0)  # screen coordinates
    state: dict[str, Any] = field(default_factory=dict)  # toggle/expanded/selected
    accelerator: str = ''
    ref: Any = None  # backend handle

    def describe(self) -> str:
        bits = [self.role]
        if self.name:
            bits.append(repr(self.name[:80]))
        if self.value not in (None, ''):
            bits.append(f'value={self.value[:120]!r}')
        for key, val in self.state.items():
            if not key.startswith('_'):  # driver notes, not for the control list
                bits.append(f'{key}={val}')
        if not self.enabled:
            bits.append('disabled')
        if self.actions:
            bits.append('actions=' + ','.join(self.actions))
        return ' '.join(bits)


@dataclass
class Snapshot:
    id: str
    window_id: int
    elements: list[Element]
    origin: tuple[int, int]  # screen position of the image's top-left pixel
    size: tuple[int, int]  # window image size in physical pixels
    scale: float  # physical pixels per pixel of the image the model saw
    window_rect: tuple[int, int, int, int] | None = None  # full window rect when cropped


@dataclass
class ActionResult:
    status: str
    message: str
    focus_changed: bool = False
    diff_text: str = ''
    image_b64: str | None = None
    image_mime: str = 'image/jpeg'
    settled_ms: float | None = None
    snapshot_id: str | None = None
    elements_after: list[Element] | None = None
    snapshot_origin: tuple[int, int] | None = None
    snapshot_size: tuple[int, int] | None = None
    snapshot_scale: float | None = None

    def text(self) -> str:
        out = f'{self.status}: {self.message}'
        if self.focus_changed:
            out += ' Note: the foreground window changed during this action.'
        if self.diff_text:
            out += '\n' + self.diff_text
        return out


@dataclass
class Actor:
    """Who is acting: set by the tools for each call (see current_actor)."""
    agent_id: str | None = None
    agent: str | None = None  # display name
    session_id: str | None = None
    user_id: str | None = None


current_actor: contextvars.ContextVar[Actor | None] = contextvars.ContextVar('computer_actor', default=None)


@dataclass
class ActionEvent:
    """Emitted before each action, e.g. for an on-screen agent cursor."""
    window_id: int
    action: str
    x: int | None = None  # screen coordinates, when the action has a point
    y: int | None = None
    label: str = ''  # e.g. "Clicking Save in Notepad"
    agent: str | None = None
    agent_id: str | None = None
    session_id: str | None = None
    user_id: str | None = None
    desktop: str | None = None  # set for a sandbox desktop (not the person's own screen)


# Listeners for every driver (the desktop app's agent cursor subscribes here).
_global_listeners: list[Callable[[ActionEvent], None]] = []


def add_global_listener(callback: Callable[[ActionEvent], None]) -> None:
    _global_listeners.append(callback)


def remove_global_listener(callback: Callable[[ActionEvent], None]) -> None:
    if callback in _global_listeners:
        _global_listeners.remove(callback)


_VERBS = {'click': 'Clicking', 'element': 'Clicking', 'screen': 'Clicking', 'set_text': 'Writing',
          'type': 'Typing', 'key': 'Pressing', 'scroll': 'Scrolling', 'move': 'Moving pointer',
          'drag': 'Dragging', 'mouse_button': 'Pressing mouse button', 'key_hold': 'Holding key',
          'window': 'Managing window'}


def _app_label(win: WindowInfo) -> str:
    """'Notepad' from 'notes.txt - Notepad', else the exe name."""
    if ' - ' in win.title:
        return win.title.rsplit(' - ', 1)[-1].strip()
    return win.title.strip() or win.app.rsplit('.', 1)[0]


def describe_action(action: str, win: WindowInfo, target: str | None = None) -> str:
    kind = action.split(':')[0]
    if kind == 'screen' and ':' in action:
        kind = action.split(':')[1]
    verb = _VERBS.get(kind, 'Working')
    if kind == 'key' and ':' in action:
        verb = f'Pressing {action.rsplit(":", 1)[-1]}'
    what = f' {target[:40]}' if target else ''
    return f'{verb}{what} in {_app_label(win)}'


class Backend(Protocol):
    def list_windows(self) -> list[WindowInfo]: ...
    def window(self, window_id: int) -> WindowInfo | None: ...
    def foreground(self) -> int: ...
    def launch(self, target: str, args: str | None = None) -> None: ...
    def prepare(self, window_id: int) -> str: ...  # e.g. restore a minimized window; returns a note
    def capture(self, window_id: int) -> tuple[Any, tuple[int, int], str]: ...  # image, origin, note
    def elements(self, window_id: int) -> list[Element]: ...
    def element_state(self, element: Element) -> Element | None: ...  # fresh read; None when gone
    def perform(self, element: Element, action: str, value: str | None = None) -> None: ...
    def focused_element(self, window_id: int) -> Element | None: ...
    def post_click(self, window_id: int, x: int, y: int, button: str, double: bool, *,
                   clicks: int = 1, modifiers: Sequence[str] = ()) -> None: ...
    def post_move(self, window_id: int, x: int, y: int) -> None: ...
    def post_drag(self, window_id: int, from_x: int, from_y: int, to_x: int, to_y: int,
                  button: str = 'left', duration_ms: int = 300, steps: int = 12) -> None: ...
    def post_mouse_button(self, window_id: int, action: str, x: int, y: int, button: str = 'left') -> None: ...
    def post_text(self, window_id: int, text: str) -> None: ...
    def post_key(self, window_id: int, key: str, mods: Sequence[str] = ()) -> None: ...
    def post_key_state(self, window_id: int, key: str, action: str) -> None: ...
    def post_scroll(self, window_id: int, x: int, y: int, amount: int, horizontal: bool = False) -> None: ...
    def fingerprint(self, window_id: int) -> str: ...
    def give_back_focus(self, window_id: int) -> bool: ...
    def wake(self, window_id: int) -> None: ...  # optional
    def manage_window(self, window_id: int, action: str, *, x: int | None = None, y: int | None = None,
                      width: int | None = None, height: int | None = None) -> str: ...
    def clipboard_read(self) -> str: ...
    def clipboard_write(self, text: str) -> None: ...
    def list_monitors(self) -> list[dict[str, Any]]: ...
    # Real input for use_screen (takes the screen for a moment).
    def bring_to_front(self, window_id: int) -> bool: ...
    def idle_seconds(self) -> float: ...  # since the person's last keyboard/mouse input
    def cursor_pos(self) -> tuple[int, int]: ...
    def set_cursor_pos(self, x: int, y: int) -> None: ...
    # send_* stop and return False as soon as still_ok() is False.
    def send_click(self, x: int, y: int, button: str, double: bool, still_ok: Callable[[], bool], *,
                   clicks: int = 1, modifiers: Sequence[str] = ()) -> bool: ...
    def send_move(self, x: int, y: int, still_ok: Callable[[], bool]) -> bool: ...
    def send_drag(self, from_x: int, from_y: int, to_x: int, to_y: int, button: str,
                  duration_ms: int, steps: int, still_ok: Callable[[], bool]) -> bool: ...
    def send_mouse_button(self, action: str, x: int, y: int, button: str, still_ok: Callable[[], bool]) -> bool: ...
    def send_text(self, text: str, still_ok: Callable[[], bool]) -> bool: ...
    def send_key(self, key: str, mods: tuple[str, ...], still_ok: Callable[[], bool]) -> bool: ...
    def send_key_state(self, key: str, action: str, still_ok: Callable[[], bool]) -> bool: ...
    def send_scroll(self, x: int, y: int, amount: int, horizontal: bool, still_ok: Callable[[], bool]) -> bool: ...


# Executables the agent never drives in the background.
TERMINAL_APPS = frozenset({
    'cmd.exe', 'powershell.exe', 'pwsh.exe', 'windowsterminal.exe', 'wt.exe', 'openconsole.exe',
    'conhost.exe', 'mintty.exe', 'alacritty.exe', 'wezterm-gui.exe', 'conemu.exe', 'conemu64.exe',
    'hyper.exe', 'tabby.exe', 'warp.exe', 'putty.exe', 'kitty.exe', 'cmder.exe', 'bash.exe', 'wsl.exe',
})
PASSWORD_MANAGERS = frozenset({
    '1password.exe', 'bitwarden.exe', 'keepass.exe', 'keepassxc.exe', 'dashlane.exe', 'lastpass.exe',
    'enpass.exe', 'nordpass.exe', 'roboform.exe', 'keeper.exe', 'keeperpasswordmanager.exe',
    'protonpass.exe', 'passwordsafe.exe', 'credentialuibroker.exe',
})
OWN_APPS = frozenset({'cognitrix-desktop.exe', 'cognitrix-engine.exe', 'cognitrix.exe'})
SECURE_APPS = frozenset({'consent.exe', 'logonui.exe', 'lockapp.exe'})


def is_own_app(app: Any) -> bool:
    """Cognitrix itself: the desktop app, its engine, or an app it installed."""
    app = str(app or '').strip().lower()
    return app in OWN_APPS or app.startswith('cognitrix')


OWN_APP_BUSY = (
    "an approval or question card is waiting for the person, and agents can't use Cognitrix while one is "
    "open, so no agent can answer it for them. Wait until they have answered, then try again")


_main_loop: asyncio.AbstractEventLoop | None = None


def remember_loop(loop: asyncio.AbstractEventLoop) -> None:
    """The event loop that owns the database, so a window tool running in a
    worker thread can check task approvals right before it acts."""
    global _main_loop
    _main_loop = loop


def _task_approval_waiting() -> bool:
    loop = _main_loop
    if loop is None or loop.is_closed():
        return False
    try:
        running = asyncio.get_running_loop()
    except RuntimeError:
        running = None
    if running is loop:
        return False  # can't wait on our own loop; the async check ran before
    from cognitrix.tasks.approvals import any_waiting

    try:
        return bool(asyncio.run_coroutine_threadsafe(any_waiting(), loop).result(timeout=5))
    except Exception:
        logger.debug('computer-use: task approval check failed', exc_info=True)
        return True  # unsure: don't act in Cognitrix


def own_app_busy() -> str | None:
    """Why agents may not act in Cognitrix's own window right now, or None.

    Agents may drive the app like any other, but never while it shows a card
    that only the person may answer (an approval or a question): a click
    there would approve an agent's action on their behalf."""
    try:
        from cognitrix.safety.approval_gate import _WEB_PENDING

        for entry in list(_WEB_PENDING.values()):
            future = (entry or {}).get('future')
            if future is None or not future.done():
                return OWN_APP_BUSY
    except Exception:
        logger.debug('computer-use: approval check failed', exc_info=True)
    try:
        from cognitrix.questions import broker

        if any(not pending.future.done() for pending in list(broker._PENDING.values())):
            return OWN_APP_BUSY
    except Exception:
        logger.debug('computer-use: question check failed', exc_info=True)
    if _task_approval_waiting():
        return OWN_APP_BUSY
    return None


def blocked_reason(app: str, kind: str = 'win32', title: str = '', elevated: bool = False) -> str | None:
    """Why the agent may not act on a window, or None."""
    app = (app or '').lower()
    if kind == 'console' or app in TERMINAL_APPS:
        return 'it is a terminal; use the shell tool instead'
    if app in PASSWORD_MANAGERS:
        return 'it is a password manager'
    if app in SECURE_APPS:
        return 'it is a Windows security prompt'
    if elevated:
        return 'it runs as administrator, and Windows blocks input from normal apps to it'
    return None


SCREEN_RETRY = (' To do it anyway, retry with use_screen=true: that brings the window to the front for a '
                'moment and uses the real mouse and keyboard, and the person is asked first.')
SCREEN_USED = ' The screen was used for a moment; the pointer and the foreground window were put back.'
SCREEN_ABORTED = ('Stopped: another window came to the front (the person may be using the computer), so the '
                  'rest was not sent. Look at the window to see what happened.')

_snapshot_ids = itertools.count(1)
_SHOT_MAX_W, _SHOT_MAX_H = 1280, 800


class Driver:
    """Platform-neutral logic: snapshots, locks, safety, verification."""

    settle_s = 0.25  # wait before reading an action's effect back
    lock_timeout_s = 15.0
    open_watch_s = 2.0  # how long open() watches for a late focus grab
    stop_hold_s = 600.0  # how long Stop on the agent cursor keeps that agent off the computer
    screen_idle_s = 1.0  # use_screen waits for the person to pause this long...
    screen_wait_s = 6.0  # ...for at most this long
    hold_wait_s = 90.0  # sandbox: how long an action waits for a person to hand the desktop back

    def __init__(self, backend: Backend, sandbox: bool = False):
        self.backend = backend
        # In a sandbox the screen belongs to the agent: real input is used
        # whenever it works better, without waiting for anyone to pause.
        self.sandbox = sandbox
        if sandbox:
            self.screen_idle_s = 0.0
        self._held_by: str | None = None  # a person took over this desktop
        self._screen_busy = threading.Lock()  # held while real input is being sent
        self._screen_hold_state: dict[str, Any] | None = None  # active use_screen mouse/key holds
        self._bg_held_keys: set[str] = set()  # active background key holds
        self._snapshots: dict[int, Snapshot] = {}
        # (viewer, window) -> the snapshot id that viewer last looked at
        self._seen: dict[tuple[Any, int], str] = {}
        self._locks: dict[int, threading.Lock] = {}
        self._locks_guard = threading.Lock()
        self._listeners: list[Callable[[ActionEvent], None]] = []
        self._stopped: dict[str, float] = {}  # agent id -> when the person pressed Stop

    # -- hooks ------------------------------------------------------------
    def add_listener(self, callback: Callable[[ActionEvent], None]) -> None:
        self._listeners.append(callback)

    def remove_listener(self, callback: Callable[[ActionEvent], None]) -> None:
        if callback in self._listeners:
            self._listeners.remove(callback)

    def stop_agent(self, agent_id: str) -> None:
        """The person pressed Stop on the agent cursor: refuse that agent's
        next actions for a while."""
        self._stopped[str(agent_id)] = time.monotonic()
        if self._screen_busy.acquire(timeout=10):
            try:
                self._release_screen_holds(restore=True)
            finally:
                self._screen_busy.release()

    # -- take over ----------------------------------------------------------
    def hold(self, by: str = 'the person') -> None:
        """A person took over this desktop: refuse agent actions and looks
        until release(), so the two never fight over the mouse and nothing the
        person types reaches the model. Input already being sent stops at its
        next character, and this returns only once it has, so the person never
        gets control while the agent is still typing."""
        self._held_by = by or 'the person'
        if self._screen_busy.acquire(timeout=10):
            try:
                # Release any physically held buttons/keys so nothing stays stuck,
                # without yanking the person's cursor or foreground window away.
                self._release_screen_holds(restore=False)
            finally:
                self._screen_busy.release()

    def _release_screen_holds(self, *, restore: bool) -> None:
        """Release any active use_screen mouse-button or key holds. Caller holds _screen_busy."""
        state = self._screen_hold_state
        if not state:
            return
        self._screen_hold_state = None
        b = self.backend
        send_btn = getattr(b, 'send_mouse_button', None)
        for btn, (bx, by) in list(state['buttons'].items()):
            if send_btn is not None:
                try:
                    send_btn('up', bx, by, btn, lambda: True)
                except Exception:
                    logger.debug('computer-use: failed releasing held mouse button %s', btn, exc_info=True)
        send_key_state = getattr(b, 'send_key_state', None)
        for k in list(state['keys']):
            if send_key_state is not None:
                try:
                    send_key_state(k, 'up', lambda: True)
                except Exception:
                    logger.debug('computer-use: failed releasing held key %s', k, exc_info=True)
        if restore:
            try:
                b.set_cursor_pos(*state['cursor'])
            except Exception:
                logger.debug('computer-use: failed restoring cursor after hold release', exc_info=True)
            fg_before = state.get('fg_before')
            win_id = state.get('window_id')
            if fg_before and fg_before != win_id:
                try:
                    b.give_back_focus(fg_before)
                except Exception:
                    logger.debug('computer-use: failed restoring focus after hold release', exc_info=True)

    def release(self) -> None:
        self._held_by = None

    @property
    def held_by(self) -> str | None:
        return self._held_by

    def held_keys(self) -> tuple[str, ...]:
        """Currently held keys from active screen or background key_hold calls."""
        keys: set[str] = set(getattr(self, '_bg_held_keys', ()) or ())
        state = self._screen_hold_state
        if state:
            keys.update(state.get('keys') or ())
        return tuple(sorted(keys))

    def _held_modifier_keys(self) -> tuple[str, ...]:
        return tuple(
            k for k in self.held_keys()
            if _KEY_ALIASES.get(k, k) in ('shift', 'ctrl', 'alt', 'meta')
            or k in ('shift', 'ctrl', 'control', 'alt', 'option', 'meta', 'cmd', 'command', 'win', 'super')
        )

    def _check_held(self) -> None:
        # The agent pauses here while the person has control, and carries on
        # when they hand back (up to hold_wait_s; then it is told to wait).
        deadline = time.monotonic() + (self.hold_wait_s if self.sandbox else 0)
        while self._held_by and time.monotonic() < deadline:
            time.sleep(0.5)
        if self._held_by:
            raise HumanControl(f'{self._held_by} has taken over this computer. Wait until they hand it back, '
                               'then look at the window again; don\'t act until then.')

    def _check_stopped(self) -> None:
        self._check_held()
        actor = current_actor.get()
        when = self._stopped.get(str(actor.agent_id)) if actor and actor.agent_id else None
        if when is not None and time.monotonic() - when < self.stop_hold_s:
            raise Blocked('The person pressed Stop on the agent cursor. Do not use the computer again in '
                          'this task unless they ask you to.')

    def _announce(self, win: WindowInfo, action: str, point: tuple[int, int] | None = None,
                  target: str | None = None) -> None:
        actor = current_actor.get() or Actor()
        self._emit(ActionEvent(win.id, action, *(point or (None, None)), label=describe_action(action, win, target),
                               agent=actor.agent, agent_id=actor.agent_id, session_id=actor.session_id,
                               user_id=actor.user_id))

    def _emit(self, event: ActionEvent) -> None:
        for callback in list(self._listeners) + list(_global_listeners):
            try:
                callback(event)
            except Exception:
                logger.exception('computer-use listener failed')

    # -- windows ----------------------------------------------------------
    def list_windows(self, query: str | None = None) -> list[WindowInfo]:
        windows = self.backend.list_windows()
        if query:
            q = query.lower()
            windows = [w for w in windows if q in w.title.lower() or q in w.app.lower()]
        return windows

    def _window(self, window_id: int, acting: bool = True) -> WindowInfo:
        win = self.backend.window(int(window_id))
        if win is None:
            raise DriverError(f'No window with id {window_id}. Call list_windows to see open windows.')
        if acting and win.blocked:
            raise Blocked(f"Can't control '{win.title}' because {win.blocked}.")
        if acting and win.own and (busy := own_app_busy()):
            raise Blocked(f"Can't control '{win.title}' right now: {busy}.")
        return win

    def open(self, target: str, timeout_s: float = 12.0, args: str | None = None) -> WindowInfo | None:
        """Start an app or open a file without activating it. Returns the window
        it opened, found by diffing the window list (launch pids are unreliable
        for Explorer and UWP apps)."""
        before = {w.id: w.title for w in self.backend.list_windows()}
        fg_before = self.backend.foreground()
        win = self._find_opened(target, before, timeout_s, args)
        if win is None or not fg_before:
            return win
        # Some apps (e.g. Notepad restoring its tabs) pull themselves to the
        # front a moment after their window appears: watch briefly and hand
        # focus back to the person's window.
        watch_until = time.monotonic() + self.open_watch_s
        while True:
            fg_after = self.backend.foreground()
            grabbed = self.backend.window(fg_after) if fg_after and fg_after != fg_before else None
            if grabbed is not None and grabbed.app == win.app:
                back = self.backend.give_back_focus(fg_before)
                logger.info('computer-use open: %s took focus; handed back=%s', win.app, back)
                break
            if time.monotonic() >= watch_until:
                break
            time.sleep(0.1)
        return win

    def _find_opened(self, target: str, before: dict[int, str], timeout_s: float = 12.0,
                     args: str | None = None) -> WindowInfo | None:
        if args:
            self.backend.launch(target, args)
        else:
            self.backend.launch(target)
        base = target.replace('\\', '/').rstrip('/').rsplit('/', 1)[-1].lower()
        stem = base.rsplit('.', 1)[0]
        deadline = time.monotonic() + timeout_s
        gone: set[int] = set()
        while time.monotonic() < deadline:
            time.sleep(0.4)
            now = self.backend.list_windows()
            new = [w for w in now if w.id not in before and w.id not in gone and w.title]
            # Prefer a window of the program that was started (not a splash or helper).
            new.sort(key=lambda w: w.app != base)
            if new:
                win = self._settled_window(new[0], stem, deadline)
                if win is not None:
                    return win
                gone.add(new[0].id)  # a short-lived window (e.g. a splash screen); keep looking
                continue
            # Apps that reuse a window (e.g. a new tab) only change its title.
            renamed = [w for w in now if w.id in before and before[w.id] != w.title
                       and stem and stem in w.title.lower()]
            if renamed:
                return renamed[0]
        return None

    def _settled_window(self, win: WindowInfo, stem: str, deadline: float) -> WindowInfo | None:
        """Apps set their final title a moment after the window appears (e.g.
        'Notepad' then 'file.txt - Notepad'). Wait for the file name, or for the
        title to stop changing."""
        last, stable_since = win, time.monotonic()
        while time.monotonic() < deadline:
            time.sleep(0.3)
            fresh = self.backend.window(win.id)
            if fresh is None:
                return None  # it closed again
            if stem and stem in fresh.title.lower():
                return fresh
            if fresh.title != last.title:
                last, stable_since = fresh, time.monotonic()
            elif time.monotonic() - stable_since > 1.5:
                return fresh
        return last

    # -- reading ----------------------------------------------------------
    def look(self, window_id: int, query: str | None = None, limit: int = 60, viewer: Any = None,
             crop: tuple[int, int, int, int] | None = None):
        """Screenshot + numbered elements. Returns (image, snapshot, shown, note).
        `viewer` names the caller (an agent): its later actions are refused when
        someone else's look has replaced the snapshot it saw."""
        self._check_held()
        win = self._window(window_id, acting=False)
        notes = [self.backend.prepare(win.id)]
        image, origin, cap_note = self.backend.capture(win.id)
        notes.append(cap_note)
        elements = self.backend.elements(win.id)
        if win.kind == 'chromium' and not any(e.role == 'Document' for e in elements):
            # Chromium/Electron build the page's tree only once asked for it.
            wake = getattr(self.backend, 'wake', None)
            for _ in range(6):  # a freshly loaded page can take a few seconds
                if wake:
                    wake(win.id)
                time.sleep(0.8)
                elements = self.backend.elements(win.id)
                if any(e.role == 'Document' for e in elements):
                    break
        if crop is not None:
            if isinstance(crop, (str, bytes)) or not isinstance(crop, Sequence) or len(crop) != 4:
                raise DriverError('crop must be a 4-item sequence (x, y, width, height).')
            try:
                cx, cy, cw, ch = (int(v) for v in crop)
            except (TypeError, ValueError) as exc:
                raise DriverError('crop values must be integers (x, y, width, height).') from exc
            if cw <= 0 or ch <= 0:
                raise DriverError('crop width and height must be positive.')
            if image is not None:
                iw, ih = image.size
                x0 = max(0, min(cx, iw))
                y0 = max(0, min(cy, ih))
                x1 = max(x0, min(cx + cw, iw))
                y1 = max(y0, min(cy + ch, ih))
                if x1 <= x0 or y1 <= y0:
                    raise DriverError('crop region is outside the captured window.')
                image = image.crop((x0, y0, x1, y1))
                origin = (origin[0] + x0, origin[1] + y0)
            else:
                origin = (origin[0] + cx, origin[1] + cy)
            size = image.size if image is not None else (cw, ch)
        else:
            size = image.size if image is not None else (win.rect[2] - win.rect[0], win.rect[3] - win.rect[1])
        scale = max(size[0] / _SHOT_MAX_W, size[1] / _SHOT_MAX_H, 1.0)
        snap = Snapshot(f's{next(_snapshot_ids)}', win.id, elements, origin, size, scale, tuple(win.rect))
        self._snapshots[win.id] = snap
        if viewer is not None:
            self._seen[(viewer, win.id)] = snap.id
        if image is not None and scale > 1.0:
            image = image.resize((round(size[0] / scale), round(size[1] / scale)))
        shown = list(enumerate(elements))
        if query:
            q = query.lower()
            shown = [(i, e) for i, e in shown if q in e.name.lower() or q in (e.value or '').lower()]
        return image, snap, shown[:max(1, int(limit))], ' '.join(n for n in notes if n)

    def _snapshot(self, window_id: int, viewer: Any = None) -> Snapshot:
        """The window's latest snapshot, refused when this viewer hasn't seen it."""
        snap = self._snapshots.get(int(window_id))
        if snap is None:
            raise Stale('Look at the window first (look_at_window).')
        if viewer is not None and self._seen.get((viewer, int(window_id))) != snap.id:
            raise Stale('This window has been looked at again since your last look, so your element numbers '
                        'and coordinates are out of date. Look at the window again (look_at_window).')
        return snap

    @staticmethod
    def _moved(win: WindowInfo, snap: Snapshot) -> tuple[int, int]:
        """How far the window moved since the snapshot; a resized window is stale."""
        if snap.window_rect is not None:
            orig_w = snap.window_rect[2] - snap.window_rect[0]
            orig_h = snap.window_rect[3] - snap.window_rect[1]
            if (win.rect[2] - win.rect[0], win.rect[3] - win.rect[1]) != (orig_w, orig_h):
                raise Stale('The window was resized since your last look. Look at it again (look_at_window).')
            return win.rect[0] - snap.window_rect[0], win.rect[1] - snap.window_rect[1]
        if (win.rect[2] - win.rect[0], win.rect[3] - win.rect[1]) != tuple(snap.size):
            raise Stale('The window was resized since your last look. Look at it again (look_at_window).')
        return win.rect[0] - snap.origin[0], win.rect[1] - snap.origin[1]

    def _backend_method(self, name: str) -> Callable[..., Any]:
        fn = getattr(self.backend, name, None)
        if fn is None:
            raise Unsupported(f'This backend does not support {name}.')
        return fn

    def _resolve_point(self, snap: Snapshot, x: float, y: float) -> tuple[int, int]:
        px, py = round(x * snap.scale), round(y * snap.scale)
        if not (0 <= px < snap.size[0] and 0 <= py < snap.size[1]):
            raise DriverError(f'({x}, {y}) is outside the window image.')
        return snap.origin[0] + px, snap.origin[1] + py

    def _element(self, window_id: int, index: int, snapshot_id: str | None,
                 viewer: Any = None) -> tuple[Snapshot, Element]:
        snap = self._snapshot(window_id, viewer)
        if snapshot_id and snapshot_id != snap.id:
            raise Stale(f'Element numbers from {snapshot_id} are out of date; use the latest look ({snap.id}).')
        if not 0 <= int(index) < len(snap.elements):
            raise Stale(f'There is no element {index} in {snap.id}. Look at the window again.')
        element = snap.elements[int(index)]
        fresh = self.backend.element_state(element)
        if fresh is None or fresh.role != element.role:
            raise Stale(f'Element {index} is gone or changed. Look at the window again.')
        return snap, fresh

    # -- locking + focus accounting -----------------------------------------
    def _lock(self, window_id: int) -> threading.Lock:
        with self._locks_guard:
            return self._locks.setdefault(int(window_id), threading.Lock())

    def _act(self, window_id: int, action: str, body: Callable[[WindowInfo], ActionResult],
             point: tuple[int, int] | None = None, *, observe: bool = False,
             viewer: Any = None, pacing: Any = None, restore_focus: bool = True) -> ActionResult:
        lock = self._lock(window_id)
        if not lock.acquire(timeout=self.lock_timeout_s):
            raise Busy('Another action is using this window right now. Try again in a moment.')
        try:
            self._check_stopped()
            win = self._window(window_id)
            before_elements: list[Element] = []
            focused_before: Element | None = None
            if observe:
                snap_before = self._snapshots.get(win.id)
                if snap_before is not None:
                    before_elements = list(snap_before.elements)
                else:
                    try:
                        before_elements = list(self.backend.elements(win.id))
                    except Exception:
                        logger.debug('computer-use pre-action elements read failed on %s', win.app, exc_info=True)
                        before_elements = []
                try:
                    focused_before = self.backend.focused_element(win.id)
                except Exception:
                    focused_before = None
            if not action.startswith(('element', 'screen:click')) or point:
                self._announce(win, action, point)
            fg_before = self.backend.foreground()
            try:
                result = body(win)
            except (DriverError, Unsupported):
                raise
            except Exception as exc:  # the app or UI Automation rejected the call
                logger.info('computer-use %s on %s raised %r', action, win.app, exc)
                result = ActionResult(FAILED, f'The app rejected the action ({type(exc).__name__}). '
                                      'Look at the window and try another way.')
            fg_after = self.backend.foreground()
            result.focus_changed = fg_before != fg_after
            if restore_focus and not self._held_by and not self._screen_hold_state and result.focus_changed and fg_after == win.id and fg_before:
                # The app pulled itself to the front (e.g. modern menus do);
                # hand focus back to the window the person was using.
                back = self.backend.give_back_focus(fg_before)
                result.message += (' The app took focus; it was handed back to your previous window.'
                                    if back else ' The app took focus and it could not be handed back.')
            if observe and result.status != NEEDS_SCREEN and not self._held_by:
                try:
                    result = self._observe_window(
                        win, before_elements, focused_before, result, viewer=viewer, pacing=pacing
                    )
                except Exception:
                    logger.warning('computer-use post-action observe failed on %s', win.app, exc_info=True)
            logger.info('computer-use %s on %s: %s (focus_changed=%s)',
                        action, win.app, result.status, result.focus_changed)
            return result
        finally:
            lock.release()

    def _observe_window(
        self,
        win: WindowInfo,
        before_elements: list[Element],
        focused_before: Element | None,
        result: ActionResult,
        *,
        viewer: Any = None,
        pacing: Any = None,
    ) -> ActionResult:
        """Compute before/after accessibility diff, refresh latest snapshot, and
        capture a compact JPEG screenshot after an action has settled."""
        if self._held_by:
            return result
        try:
            fresh_win = self.backend.window(win.id)
        except Exception:
            logger.warning('computer-use observe window lookup failed on %s', win.app, exc_info=True)
            return result
        if fresh_win is None:
            self._snapshots.pop(win.id, None)
            result.elements_after = []
            result.diff_text = 'Window closed.'
            return result
        try:
            elements_after = self.backend.elements(win.id)
        except Exception:
            logger.warning('computer-use observe elements read failed on %s', win.app, exc_info=True)
            try:
                if self.backend.window(win.id) is None:
                    self._snapshots.pop(win.id, None)
                    result.elements_after = []
                    result.diff_text = 'Window closed.'
            except Exception:
                pass
            return result
        try:
            focused_after = self.backend.focused_element(win.id)
        except Exception:
            focused_after = None
        diff = diff_elements(
            before_elements,
            elements_after,
            focused_before=focused_before,
            focused_after=focused_after,
        )
        result.elements_after = elements_after
        result.diff_text = format_diff(diff)

        profile = current_pacing(pacing)
        max_dim = max(1, int(profile.observe_max_dim))
        try:
            image, origin, _cap_note = self.backend.capture(win.id)
        except Exception:
            logger.debug('computer-use observe capture failed', exc_info=True)
            image, origin = None, fresh_win.rect[:2]
        size = image.size if image is not None else (
            max(0, fresh_win.rect[2] - fresh_win.rect[0]),
            max(0, fresh_win.rect[3] - fresh_win.rect[1]),
        )
        scale = max(size[0] / max_dim, size[1] / max_dim, 1.0) if (size[0] > 0 and size[1] > 0) else 1.0
        snap = Snapshot(f's{next(_snapshot_ids)}', win.id, elements_after, origin, size, scale, tuple(fresh_win.rect))
        self._snapshots[win.id] = snap
        if viewer is not None:
            self._seen[(viewer, win.id)] = snap.id
        result.snapshot_id = snap.id
        result.snapshot_origin = (int(origin[0]), int(origin[1]))
        result.snapshot_size = (int(size[0]), int(size[1]))
        result.snapshot_scale = float(scale)
        if image is not None:
            try:
                obs_img = (
                    image.resize((max(1, round(size[0] / scale)), max(1, round(size[1] / scale))))
                    if scale > 1.0
                    else image
                )
                buf = io.BytesIO()
                obs_img.convert('RGB').save(buf, format='JPEG', quality=75)
                result.image_b64 = base64.b64encode(buf.getvalue()).decode()
                result.image_mime = 'image/jpeg'
            except Exception:
                logger.warning('computer-use observe image encode failed on %s', win.app, exc_info=True)
        return result

    def _wait_settle(self, window_id: int, before: str, *, pacing: Any = None) -> tuple[str, float]:
        """Poll window fingerprint until it changes and stays stable, bounded by timeout.

        Returns ``(after_fingerprint, elapsed_ms)``. When ``self.settle_s == 0``
        and no explicit ``pacing`` override was supplied (test fixtures), checks
        immediately without sleeping.
        """
        started = time.monotonic()
        if pacing is None and self.settle_s == 0:
            after = self.backend.fingerprint(window_id)
            return after, round((time.monotonic() - started) * 1000.0, 1)

        profile = current_pacing(pacing)
        poll_s = max(0.0, profile.settle_poll_ms / 1000.0)
        stable_s = max(0.0, profile.settle_stable_ms / 1000.0)
        timeout_s = max(0.0, profile.settle_timeout_ms / 1000.0)
        deadline = started + timeout_s
        last = before
        changed = False
        changed_at = started

        while True:
            now_fp = self.backend.fingerprint(window_id)
            now = time.monotonic()
            if now_fp != last:
                last = now_fp
                if now_fp != before:
                    changed = True
                changed_at = now
            if changed and (now - changed_at) >= stable_s:
                return last, round((now - started) * 1000.0, 1)
            if now >= deadline:
                return last, round((now - started) * 1000.0, 1)
            remaining = deadline - now
            if changed:
                until_stable = max(0.0, (changed_at + stable_s) - now)
                wait = min(poll_s, remaining, until_stable) if poll_s > 0 else min(remaining, until_stable)
            else:
                wait = min(poll_s, remaining) if poll_s > 0 else remaining
            if wait <= 0:
                return last, round((time.monotonic() - started) * 1000.0, 1)
            time.sleep(wait)

    def _settled_fingerprint(self, window_id: int, before: str, *, pacing: Any = None) -> str:
        """Poll briefly for the window to change and settle."""
        after, _ = self._wait_settle(window_id, before, pacing=pacing)
        return after

    def _with_screen(self, win: WindowInfo, send: Callable[[Callable[[], bool]], bool], *,
                     hold_button: tuple[str, str, int, int] | None = None,
                     hold_key: tuple[str, str] | None = None,
                     move_pos: tuple[int, int] | None = None) -> ActionResult | None:
        """Bring one window to the front, run `send` with real input, then put
        the pointer and the person's foreground window back (deferred while a
        stateful mouse-button or key hold remains active). `send` gets a
        still_ok() check and stops when another window takes the front.
        Returns a result when nothing (or not everything) could be sent."""
        with self._screen_busy:
            if self._held_by:
                return ActionResult(FAILED, f'{self._held_by} has taken over this computer, so nothing was sent.')
            return self._send_on_screen(win, send, hold_button=hold_button, hold_key=hold_key, move_pos=move_pos)

    def _send_on_screen(self, win: WindowInfo, send: Callable[[Callable[[], bool]], bool], *,
                        hold_button: tuple[str, str, int, int] | None = None,
                        hold_key: tuple[str, str] | None = None,
                        move_pos: tuple[int, int] | None = None) -> ActionResult | None:
        b = self.backend
        existing = self._screen_hold_state
        if existing is None:
            deadline = time.monotonic() + self.screen_wait_s
            while b.idle_seconds() < self.screen_idle_s:
                if time.monotonic() >= deadline:
                    return ActionResult(FAILED, 'The person is using the keyboard or mouse right now, so the screen '
                                        'was not taken. Try again in a moment.')
                time.sleep(0.2)
            fg_before, cursor = b.foreground(), b.cursor_pos()
            if not b.bring_to_front(win.id):
                return ActionResult(FAILED, "Couldn't bring the window to the front, so nothing was sent.")
        else:
            fg_before, cursor = existing['fg_before'], existing['cursor']
            if b.foreground() != win.id and not b.bring_to_front(win.id):
                self._release_screen_holds(restore=False)
                return ActionResult(FAILED, "Couldn't bring the window to the front, so nothing was sent.")

        def still_ok() -> bool:
            if self._held_by:  # a person took over mid-action
                return False
            fg = b.foreground()
            if fg == win.id:
                return True
            other = b.window(fg) if fg else None
            return other is not None and other.pid == win.pid  # the app's own menus and dialogs

        done = False
        try:
            done = send(still_ok)
        finally:
            state = self._screen_hold_state
            if done:
                if hold_button is not None:
                    h_action, h_btn, hx, hy = hold_button
                    if h_action == 'down':
                        if state is None:
                            state = {'window_id': win.id, 'fg_before': fg_before, 'cursor': cursor,
                                     'buttons': {}, 'keys': set()}
                            self._screen_hold_state = state
                        state['buttons'][h_btn] = (hx, hy)
                    elif state is not None:
                        state['buttons'].pop(h_btn, None)
                if hold_key is not None:
                    k_action, k_name = hold_key
                    if k_action == 'down':
                        if state is None:
                            state = {'window_id': win.id, 'fg_before': fg_before, 'cursor': cursor,
                                     'buttons': {}, 'keys': set()}
                            self._screen_hold_state = state
                        state['keys'].add(k_name)
                    elif state is not None:
                        state['keys'].discard(k_name)
                if move_pos is not None and state is not None and state['buttons']:
                    for btn in list(state['buttons']):
                        state['buttons'][btn] = move_pos
                if state is not None and not state['buttons'] and not state['keys']:
                    self._screen_hold_state = None
                    state = None
                if state is None:
                    b.set_cursor_pos(*cursor)
                    if fg_before and fg_before != win.id:
                        b.give_back_focus(fg_before)
            else:
                if state is not None:
                    # Aborted or failed while a hold was open: release any stuck inputs.
                    self._release_screen_holds(restore=False)
                else:
                    b.set_cursor_pos(*cursor)
                    if fg_before and fg_before != win.id:
                        b.give_back_focus(fg_before)
        return None if done else ActionResult(FAILED, SCREEN_ABORTED)

    # -- actions ----------------------------------------------------------
    def act_on_element(self, window_id: int, index: int, action: str = 'click',
                       snapshot_id: str | None = None, viewer: Any = None,
                       use_screen: bool = False, observe: bool = False,
                       pacing: Any = None) -> ActionResult:
        result = self._act_on_element(window_id, index, action, snapshot_id, viewer, use_screen,
                                      observe=observe, pacing=pacing)
        if self.sandbox and not use_screen and result.status == NEEDS_SCREEN and action == 'click':
            return self._act_on_element(window_id, index, action, snapshot_id, viewer, True,
                                        observe=observe, pacing=pacing)
        return result

    def _act_on_element(self, window_id: int, index: int, action: str, snapshot_id: str | None,
                        viewer: Any, use_screen: bool, *, observe: bool = False,
                        pacing: Any = None) -> ActionResult:
        def body(win: WindowInfo) -> ActionResult:
            snap, element = self._element(win.id, index, snapshot_id, viewer)
            if element.rect[2] > element.rect[0]:
                dx, dy = self._moved(win, snap)
                cx, cy = _center(element.rect)
                self._announce(win, f'{"screen" if use_screen else "element"}:{action}', (cx + dx, cy + dy),
                               element.name or element.role)
            if not element.enabled:
                return ActionResult(FAILED, f'Element {index} ({element.role} {element.name!r}) is disabled.')
            if use_screen:
                if element.rect[2] <= element.rect[0]:
                    return ActionResult(FAILED, f'Element {index} has no position on screen to click.')
                cx, cy = _center(element.rect)
                dx, dy = self._moved(win, snap)
                before_fp = self.backend.fingerprint(win.id)
                stopped = self._with_screen(
                    win, lambda ok: self.backend.send_click(cx + dx, cy + dy, 'left', False, ok))
                if stopped:
                    return stopped
                what = f'clicked {element.role} {element.name!r} with the screen'
                after_fp, settled_ms = self._wait_settle(win.id, before_fp, pacing=pacing)
                if after_fp != before_fp:
                    return ActionResult(CONFIRMED, f'{what}; the window changed.' + SCREEN_USED,
                                        settled_ms=settled_ms)
                return ActionResult(UNVERIFIED, f'{what}, but nothing visible changed.' + SCREEN_USED,
                                    settled_ms=settled_ms)
            chosen = _pick_action(element, action)
            if win.kind == 'chromium' and action == 'click' and element.rect[2] > element.rect[0]:
                # Chromium pulls its window to the front on accessibility
                # actions; a posted click at the control does not.
                chosen = 'pixel'
            if chosen is None:
                return ActionResult(
                    NEEDS_SCREEN if action == 'click' else FAILED,
                    f'Element {index} ({element.role} {element.name!r}) has no {action} action'
                    + ('; try click_in_window on it.' + SCREEN_RETRY if action == 'click' else '.'))
            before_fp = self.backend.fingerprint(win.id)
            if chosen == 'pixel':
                cx, cy = _center(element.rect)
                dx, dy = self._moved(win, snap)
                self.backend.post_click(win.id, cx + dx, cy + dy, 'left', False)
            else:
                self.backend.perform(element, chosen)
            after_fp, settled_ms = self._wait_settle(win.id, before_fp, pacing=pacing)
            after = self.backend.element_state(element)
            what = f'{chosen} on {element.role} {element.name!r}'
            if after is not None and _visible(after.state) != _visible(element.state):
                return ActionResult(CONFIRMED, f'{what}; it is now ' + _state_text(after.state) + '.',
                                    settled_ms=settled_ms)
            if after_fp != before_fp:
                return ActionResult(CONFIRMED, f'{what}; the window changed. Look again to see it.',
                                    settled_ms=settled_ms)
            return ActionResult(UNVERIFIED, f'{what} was sent but nothing visible changed. '
                                'Look at the window to check.', settled_ms=settled_ms)
        return self._act(window_id, f'{"screen" if use_screen else "element"}:{action}', body,
                         observe=observe, viewer=viewer, pacing=pacing)

    def set_text(self, window_id: int, text: str, index: int | None = None,
                 snapshot_id: str | None = None, viewer: Any = None,
                 observe: bool = False, pacing: Any = None) -> ActionResult:
        def body(win: WindowInfo) -> ActionResult:
            if index is None:
                element = self.backend.focused_element(win.id)
                if element is None:
                    return ActionResult(FAILED, 'No text field has focus in that window; give an element number.')
            else:
                _, element = self._element(win.id, index, snapshot_id, viewer)
            if self.sandbox and element.rect[2] > element.rect[0] and (
                    'set_value' not in element.actions or win.kind == 'chromium'):
                return self._fill_on_screen(win, element, text, index is None, pacing=pacing)
            if 'set_value' not in element.actions:
                return ActionResult(FAILED, f'{element.role} {element.name!r} does not accept text directly; '
                                    'use type_in_window instead.')
            before_fp = self.backend.fingerprint(win.id)
            self.backend.perform(element, 'set_value', text)
            _, settled_ms = self._wait_settle(win.id, before_fp, pacing=pacing)
            after = self.backend.element_state(element)
            if after is not None and (after.value or '') == text:
                return ActionResult(CONFIRMED, f'{element.role} {element.name!r} now holds the text.',
                                    settled_ms=settled_ms)
            if after is None:
                # Some fields (e.g. a rename box) disappear once the value is committed.
                return ActionResult(UNVERIFIED, 'The field closed after the change; look at the window to check.',
                                    settled_ms=settled_ms)
            if self.sandbox and element.rect[2] > element.rect[0]:
                return self._fill_on_screen(win, element, text, index is None, pacing=pacing)
            if win.kind == 'chromium':
                return ActionResult(NEEDS_SCREEN, 'This app did not accept the text in the background. Use '
                                    'type_in_window on the field instead.' + SCREEN_RETRY,
                                    settled_ms=settled_ms)
            return ActionResult(FAILED, f'The field reads {(after.value or "")[:80]!r}, not the new text.',
                                settled_ms=settled_ms)
        return self._act(window_id, 'set_text', body, observe=observe, viewer=viewer, pacing=pacing)

    def _fill_on_screen(self, win: WindowInfo, element: Element, text: str, live: bool,
                        *, pacing: Any = None) -> ActionResult:
        """Sandbox only: click the field, select all, type the text with real input.
        `live` means the element was just read, so its position is current."""
        dx, dy = (0, 0) if live else self._moved(win, self._snapshots[win.id])
        cx, cy = _center(element.rect)
        before_fp = self.backend.fingerprint(win.id)

        def send(ok: Callable[[], bool]) -> bool:
            if not self.backend.send_click(cx + dx, cy + dy, 'left', False, ok):
                return False
            time.sleep(0.3)
            return self.backend.send_key('a', ('ctrl',), ok) and self.backend.send_text(text, ok)

        stopped = self._with_screen(win, send)
        if stopped:
            return stopped
        _, settled_ms = self._wait_settle(win.id, before_fp, pacing=pacing)
        after = self.backend.element_state(element)
        if after is not None and after.value is not None:
            if (after.value or '') == text or (text.strip() and text.strip() in after.value):
                return ActionResult(CONFIRMED, f'{element.role} {element.name!r} now holds the text.',
                                    settled_ms=settled_ms)
            if after.value:
                return ActionResult(FAILED, f'Typed the text, but {element.role} {element.name!r} reads '
                                    f'{after.value[:80]!r}. Look at the window and try again.',
                                    settled_ms=settled_ms)
        return ActionResult(UNVERIFIED, 'Typed the text into the field; it could not be read back. Look at the '
                            'window to check.', settled_ms=settled_ms)

    def click_point(self, window_id: int, x: float, y: float, button: str = 'left',
                    double: bool = False, viewer: Any = None, use_screen: bool = False,
                    observe: bool = False, pacing: Any = None,
                    clicks: int = 1, modifiers: Sequence[str] | None = None) -> ActionResult:
        """Click at (x, y) in the latest look's image coordinates."""
        result = self._click_point(window_id, x, y, button, double, viewer, use_screen,
                                   observe=observe, pacing=pacing, clicks=clicks, modifiers=modifiers)
        if self.sandbox and not use_screen and result.status == NEEDS_SCREEN:
            return self._click_point(window_id, x, y, button, double, viewer, True,
                                     observe=observe, pacing=pacing, clicks=clicks, modifiers=modifiers)
        return result

    def _click_point(self, window_id: int, x: float, y: float, button: str, double: bool, viewer: Any,
                     use_screen: bool, *, observe: bool = False, pacing: Any = None,
                     clicks: int = 1, modifiers: Sequence[str] | None = None) -> ActionResult:
        button = (button or 'left').strip().lower()
        if button not in ('left', 'right', 'middle'):
            raise DriverError("button must be 'left', 'right', or 'middle'.")
        clicks = max(1, int(clicks))
        if double:
            clicks = max(clicks, 2)
        norm_mods = tuple(_KEY_ALIASES.get(m.strip().lower(), m.strip().lower())
                          for m in (modifiers or ()) if m and m.strip())
        snap = self._snapshot(window_id, viewer)
        sx, sy = self._resolve_point(snap, x, y)

        click_word = {1: '', 2: 'double-', 3: 'triple-'}.get(clicks, f'{clicks}x ')
        mod_prefix = '+'.join(norm_mods) + '+' if norm_mods else ''

        def _invoke_click(fn: Callable[..., Any], *args: Any) -> Any:
            kwargs: dict[str, Any] = {}
            if _accepts_kwarg(fn, 'clicks'):
                kwargs['clicks'] = clicks
            elif clicks > 2:
                raise Unsupported('This backend does not support multi-click beyond double-click.')
            if _accepts_kwarg(fn, 'modifiers'):
                kwargs['modifiers'] = norm_mods
            elif norm_mods:
                raise Unsupported('This backend does not support modifier clicks.')
            return fn(*args, **kwargs)

        def body(win: WindowInfo) -> ActionResult:
            before_fp = self.backend.fingerprint(win.id)
            if use_screen:
                dx, dy = self._moved(win, snap)
                stopped = self._with_screen(
                    win, lambda ok: bool(_invoke_click(self.backend.send_click, sx + dx, sy + dy,
                                                       button, clicks >= 2, ok)))
                if stopped:
                    return stopped
                how = f'{mod_prefix}{click_word}{button} click at ({x}, {y}) with the screen'
                after_fp, settled_ms = self._wait_settle(win.id, before_fp, pacing=pacing)
                if after_fp != before_fp:
                    return ActionResult(CONFIRMED, f'{how}; the window changed.' + SCREEN_USED,
                                        settled_ms=settled_ms)
                return ActionResult(UNVERIFIED, f'{how}, but nothing visible changed.' + SCREEN_USED,
                                    settled_ms=settled_ms)
            held_mods = self._held_modifier_keys()
            hit = None if (button != 'left' or clicks != 1 or norm_mods or held_mods or win.kind == 'chromium') else _hit(snap.elements, sx, sy)
            if hit is not None:
                live = self.backend.element_state(hit)
                chosen = _pick_action(live, 'click') if live is not None else None
                if chosen and chosen != 'pixel':
                    self.backend.perform(live, chosen)
                    how = f'{chosen} on {live.role} {live.name!r}'
                else:
                    hit = None
            if hit is None:
                # The window may have been moved since the look.
                dx, dy = self._moved(win, snap)
                try:
                    _invoke_click(self.backend.post_click, win.id, sx + dx, sy + dy, button, clicks >= 2)
                except Unsupported:
                    raise
                except RuntimeError as exc:
                    if norm_mods or held_mods:
                        return ActionResult(
                            NEEDS_SCREEN,
                            f"{mod_prefix}{click_word}{button} click can't be sent in the background here ({exc})."
                            + SCREEN_RETRY,
                        )
                    raise
                how = f'{mod_prefix}{click_word}{button} click at ({x}, {y})'
            after_fp, settled_ms = self._wait_settle(win.id, before_fp, pacing=pacing)
            if after_fp != before_fp:
                return ActionResult(CONFIRMED, f'{how}; the window changed. Look again to see it.',
                                    settled_ms=settled_ms)
            return ActionResult(UNVERIFIED, f'{how} was sent but nothing visible changed. Look at the window '
                                'to check; if it should have reacted, this app may need the screen.' + SCREEN_RETRY,
                                settled_ms=settled_ms)
        return self._act(window_id, 'screen:click' if use_screen else 'click', body, (sx, sy),
                         observe=observe, viewer=viewer, pacing=pacing)

    def move_pointer(self, window_id: int, x: float, y: float, *,
                     use_screen: bool = False, viewer: Any = None,
                     observe: bool = False, pacing: Any = None) -> ActionResult:
        """Move/hover the pointer to (x, y) in the latest look's image coordinates."""
        use_screen = use_screen or self.sandbox
        snap = self._snapshot(window_id, viewer)
        sx, sy = self._resolve_point(snap, x, y)

        def body(win: WindowInfo) -> ActionResult:
            before_fp = self.backend.fingerprint(win.id)
            dx, dy = self._moved(win, snap)
            if use_screen:
                fn = self._backend_method('send_move')
                tx, ty = sx + dx, sy + dy
                stopped = self._with_screen(win, lambda ok: fn(tx, ty, ok), move_pos=(tx, ty))
                if stopped:
                    return stopped
                how = f'moved pointer to ({x}, {y}) with the screen'
            else:
                fn = self._backend_method('post_move')
                fn(win.id, sx + dx, sy + dy)
                how = f'moved pointer to ({x}, {y})'
            after_fp, settled_ms = self._wait_settle(win.id, before_fp, pacing=pacing)
            suffix = SCREEN_USED if use_screen else ''
            if after_fp != before_fp:
                return ActionResult(CONFIRMED, f'{how}; the window changed.' + suffix, settled_ms=settled_ms)
            return ActionResult(UNVERIFIED, f'{how}, but nothing visible changed.' + suffix, settled_ms=settled_ms)

        return self._act(window_id, 'screen:move' if use_screen else 'move', body, (sx, sy),
                         observe=observe, viewer=viewer, pacing=pacing)

    def drag(self, window_id: int, from_x: float, from_y: float, to_x: float, to_y: float, *,
             button: str = 'left', duration_ms: int = 300, steps: int = 12,
             use_screen: bool = False, viewer: Any = None,
             observe: bool = False, pacing: Any = None) -> ActionResult:
        """Drag from (from_x, from_y) to (to_x, to_y) in the latest look's image coordinates."""
        button = (button or 'left').strip().lower()
        if button not in ('left', 'right', 'middle'):
            raise DriverError("button must be 'left', 'right', or 'middle'.")
        duration_ms = max(0, min(10000, int(duration_ms)))
        steps = max(1, min(100, int(steps)))
        use_screen = use_screen or self.sandbox
        snap = self._snapshot(window_id, viewer)
        fx, fy = self._resolve_point(snap, from_x, from_y)
        tx, ty = self._resolve_point(snap, to_x, to_y)

        def body(win: WindowInfo) -> ActionResult:
            before_fp = self.backend.fingerprint(win.id)
            dx, dy = self._moved(win, snap)
            if use_screen:
                fn = self._backend_method('send_drag')
                stopped = self._with_screen(
                    win, lambda ok: fn(fx + dx, fy + dy, tx + dx, ty + dy, button, duration_ms, steps, ok))
                if stopped:
                    return stopped
                how = f'dragged {button} from ({from_x}, {from_y}) to ({to_x}, {to_y}) with the screen'
            else:
                fn = self._backend_method('post_drag')
                fn(win.id, fx + dx, fy + dy, tx + dx, ty + dy, button, duration_ms, steps)
                how = f'dragged {button} from ({from_x}, {from_y}) to ({to_x}, {to_y})'
            after_fp, settled_ms = self._wait_settle(win.id, before_fp, pacing=pacing)
            suffix = SCREEN_USED if use_screen else ''
            if after_fp != before_fp:
                return ActionResult(CONFIRMED, f'{how}; the window changed.' + suffix, settled_ms=settled_ms)
            return ActionResult(UNVERIFIED, f'{how}, but nothing visible changed.' + suffix, settled_ms=settled_ms)

        return self._act(window_id, 'screen:drag' if use_screen else 'drag', body, (fx, fy),
                         observe=observe, viewer=viewer, pacing=pacing)

    def mouse_button(self, window_id: int, action: str, x: float, y: float, *,
                     button: str = 'left', use_screen: bool = False, viewer: Any = None,
                     observe: bool = False, pacing: Any = None) -> ActionResult:
        """Press ('down') or release ('up') a mouse button at (x, y)."""
        action = (action or '').strip().lower()
        if action not in ('down', 'up'):
            raise DriverError("action must be 'down' or 'up'.")
        button = (button or 'left').strip().lower()
        if button not in ('left', 'right', 'middle'):
            raise DriverError("button must be 'left', 'right', or 'middle'.")
        use_screen = use_screen or self.sandbox
        snap = self._snapshot(window_id, viewer)
        sx, sy = self._resolve_point(snap, x, y)

        def body(win: WindowInfo) -> ActionResult:
            before_fp = self.backend.fingerprint(win.id)
            dx, dy = self._moved(win, snap)
            if use_screen:
                fn = self._backend_method('send_mouse_button')
                tx, ty = sx + dx, sy + dy
                stopped = self._with_screen(
                    win,
                    lambda ok: fn(action, tx, ty, button, ok),
                    hold_button=(action, button, tx, ty),
                )
                if stopped:
                    return stopped
                how = f'{button} mouse {action} at ({x}, {y}) with the screen'
            else:
                fn = self._backend_method('post_mouse_button')
                fn(win.id, action, sx + dx, sy + dy, button)
                how = f'{button} mouse {action} at ({x}, {y})'
            after_fp, settled_ms = self._wait_settle(win.id, before_fp, pacing=pacing)
            suffix = SCREEN_USED if use_screen else ''
            if after_fp != before_fp:
                return ActionResult(CONFIRMED, f'{how}; the window changed.' + suffix, settled_ms=settled_ms)
            return ActionResult(UNVERIFIED, f'{how}, but nothing visible changed.' + suffix, settled_ms=settled_ms)

        return self._act(window_id, 'screen:mouse_button' if use_screen else 'mouse_button', body, (sx, sy),
                         observe=observe, viewer=viewer, pacing=pacing)

    def type_text(self, window_id: int, text: str, x: float | None = None,
                  y: float | None = None, viewer: Any = None, use_screen: bool = False,
                  observe: bool = False, pacing: Any = None) -> ActionResult:
        if use_screen or self.sandbox:
            return self._type_on_screen(window_id, text, x, y, viewer, observe=observe, pacing=pacing)
        if x is not None and y is not None:
            focus = self.click_point(window_id, x, y, viewer=viewer, observe=False, pacing=pacing)
            if focus.status == NEEDS_SCREEN:
                return focus

        def body(win: WindowInfo) -> ActionResult:
            if win.kind == 'chromium':
                return ActionResult(NEEDS_SCREEN, 'Typing into this app (Chromium/Electron) only works with the '
                                    'screen. Try set_text on a field.' + SCREEN_RETRY)
            field_el = self.backend.focused_element(win.id)
            before_value = field_el.value if field_el is not None else None
            before_fp = self.backend.fingerprint(win.id)
            self.backend.post_text(win.id, text)
            after_fp, settled_ms = self._wait_settle(win.id, before_fp, pacing=pacing)
            after = self.backend.element_state(field_el) if field_el is not None else None
            if after is not None and after.value is not None and before_value is not None:
                if text.strip() and text.strip() in after.value and text.strip() not in before_value:
                    return ActionResult(CONFIRMED, f'The text is in {after.role} {after.name!r}.',
                                        settled_ms=settled_ms)
                if after.value == before_value:
                    return ActionResult(FAILED, 'The text did not land: the focused field is unchanged. '
                                        'Click the field first (pass x and y) or use set_text.',
                                        settled_ms=settled_ms)
            if after_fp != before_fp:
                return ActionResult(UNVERIFIED, 'Typed, and the window changed, but the text could not be '
                                    'read back. Look at the window to check.', settled_ms=settled_ms)
            return ActionResult(UNVERIFIED, 'Typed, but nothing visible changed. Look at the window to check; '
                                'click the field first (pass x and y) if it was not focused.',
                                settled_ms=settled_ms)
        return self._act(window_id, 'type', body, observe=observe, viewer=viewer, pacing=pacing)

    def _type_on_screen(self, window_id: int, text: str, x: float | None, y: float | None,
                        viewer: Any, *, observe: bool = False, pacing: Any = None) -> ActionResult:
        point = None
        if x is not None and y is not None:
            snap = self._snapshot(window_id, viewer)
            point = (snap.origin[0] + round(x * snap.scale), snap.origin[1] + round(y * snap.scale))

        def body(win: WindowInfo) -> ActionResult:
            if point is None:
                field_el = self.backend.focused_element(win.id)
            else:
                # The field under the point, to read the text back afterwards.
                fields = [e for e in self._snapshots[win.id].elements if e.value is not None
                          and e.rect[0] <= point[0] < e.rect[2] and e.rect[1] <= point[1] < e.rect[3]]
                field_el = min(fields, key=_area) if fields else None
            before_value = field_el.value if field_el is not None else None
            before_fp = self.backend.fingerprint(win.id)

            def send(ok: Callable[[], bool]) -> bool:
                if point is not None:
                    dx, dy = self._moved(win, self._snapshots[win.id])
                    if not self.backend.send_click(point[0] + dx, point[1] + dy, 'left', False, ok):
                        return False
                    time.sleep(0.4)  # let the field take focus before typing
                return self.backend.send_text(text, ok)

            stopped = self._with_screen(win, send)
            if stopped:
                return stopped
            after_fp, settled_ms = self._wait_settle(win.id, before_fp, pacing=pacing)
            # Text ending in a new line submits it, which usually changes the field again.
            if field_el is not None and not text.endswith('\n'):
                after = self.backend.element_state(field_el)
                if after is not None and after.value is not None:
                    if text.strip() in after.value and text.strip() not in (before_value or ''):
                        return ActionResult(CONFIRMED, f'Typed with the screen; the text is in {after.role} '
                                            f'{after.name!r}.' + SCREEN_USED, settled_ms=settled_ms)
                    if after.value != (before_value or ''):
                        # It changed, but not to the text (e.g. characters were lost).
                        return ActionResult(FAILED, f'Typed with the screen, but {after.role} {after.name!r} '
                                            f'reads {after.value[:80]!r}. Look at the window and try again.'
                                            + SCREEN_USED, settled_ms=settled_ms)
                    # An unchanged value may just be a field that doesn't expose its text
                    # (e.g. VS Code's editor): judge by the window below.
            if after_fp != before_fp:
                return ActionResult(CONFIRMED, 'Typed with the screen; the window changed. Look again to check '
                                    'the text.' + SCREEN_USED, settled_ms=settled_ms)
            return ActionResult(UNVERIFIED, 'Typed with the screen, but nothing visible changed. Look at the '
                                'window to check.' + SCREEN_USED, settled_ms=settled_ms)
        return self._act(window_id, 'screen:type', body, point, observe=observe, viewer=viewer, pacing=pacing)

    def press_key(self, window_id: int, keys: str, use_screen: bool = False,
                  viewer: Any = None, observe: bool = False, pacing: Any = None,
                  repeat: int = 1) -> ActionResult:
        use_screen = use_screen or self.sandbox
        mods, key = _parse_key_chord(keys)
        repeat = max(1, min(50, int(repeat)))

        def body(win: WindowInfo) -> ActionResult:
            if use_screen:
                before_fp = self.backend.fingerprint(win.id)
                stopped = self._with_screen(
                    win,
                    lambda ok: all(self.backend.send_key(key, tuple(mods), ok) for _ in range(repeat)),
                )
                if stopped:
                    return stopped
                after_fp, settled_ms = self._wait_settle(win.id, before_fp, pacing=pacing)
                rep = f' ({repeat}x)' if repeat > 1 else ''
                if after_fp != before_fp:
                    return ActionResult(CONFIRMED, f'Pressed {keys}{rep} with the screen; the window changed.'
                                        + SCREEN_USED, settled_ms=settled_ms)
                return ActionResult(UNVERIFIED, f'Pressed {keys}{rep} with the screen, but nothing visible changed.'
                                    + SCREEN_USED, settled_ms=settled_ms)
            if win.kind == 'chromium':
                return ActionResult(NEEDS_SCREEN, 'Keys can only be pressed in this app (Chromium/Electron) with '
                                    'the screen. Click a control with click_element instead.' + SCREEN_RETRY)
            before_fp = self.backend.fingerprint(win.id)
            target = _accelerator(self.backend.elements(win.id), mods, key) if mods else None
            if target is not None:
                for _ in range(repeat):
                    self.backend.perform(target, _pick_action(target, 'click') or 'invoke')
                how = f'{keys} ({target.role} {target.name!r})'
            elif mods:
                try:
                    for _ in range(repeat):
                        self.backend.post_key(win.id, key, tuple(mods))
                except (RuntimeError, ValueError) as exc:
                    return ActionResult(NEEDS_SCREEN, f"{keys} can't be sent in the background here ({exc}). "
                                        'Look for the command as an element instead.' + SCREEN_RETRY)
                how = f'pressed {keys}'
            else:
                for _ in range(repeat):
                    self.backend.post_key(win.id, key)
                how = f'pressed {key}'
            if repeat > 1:
                how += f' ({repeat}x)'
            after_fp, settled_ms = self._wait_settle(win.id, before_fp, pacing=pacing)
            if after_fp != before_fp:
                return ActionResult(CONFIRMED, f'{how}; the window changed.', settled_ms=settled_ms)
            return ActionResult(UNVERIFIED, f'{how}, but nothing visible changed. Look at the window to check.',
                                settled_ms=settled_ms)
        return self._act(window_id, f'{"screen:" if use_screen else ""}key:{keys}', body,
                         observe=observe, viewer=viewer, pacing=pacing)

    def key_hold(self, window_id: int, key: str, action: str, *,
                 use_screen: bool = False, viewer: Any = None,
                 observe: bool = False, pacing: Any = None) -> ActionResult:
        """Press ('down') or release ('up') a single key."""
        action = (action or '').strip().lower()
        if action not in ('down', 'up'):
            raise DriverError("action must be 'down' or 'up'.")
        mods, norm_key = _parse_key_chord(key)
        if mods:
            raise DriverError('key_hold takes a single key, not a chord.')
        use_screen = use_screen or self.sandbox

        def body(win: WindowInfo) -> ActionResult:
            before_fp = self.backend.fingerprint(win.id)
            if use_screen:
                fn = self._backend_method('send_key_state')
                stopped = self._with_screen(
                    win,
                    lambda ok: fn(norm_key, action, ok),
                    hold_key=(action, norm_key),
                )
                if stopped:
                    return stopped
                how = f'key {norm_key} {action} with the screen'
            else:
                fn = self._backend_method('post_key_state')
                fn(win.id, norm_key, action)
                bg_keys = getattr(self, '_bg_held_keys', None)
                if bg_keys is None:
                    bg_keys = set()
                    self._bg_held_keys = bg_keys
                if action == 'down':
                    bg_keys.add(norm_key)
                else:
                    bg_keys.discard(norm_key)
                how = f'key {norm_key} {action}'
            after_fp, settled_ms = self._wait_settle(win.id, before_fp, pacing=pacing)
            suffix = SCREEN_USED if use_screen else ''
            if after_fp != before_fp:
                return ActionResult(CONFIRMED, f'{how}; the window changed.' + suffix, settled_ms=settled_ms)
            return ActionResult(UNVERIFIED, f'{how}, but nothing visible changed.' + suffix, settled_ms=settled_ms)

        return self._act(window_id, 'screen:key_hold' if use_screen else 'key_hold', body,
                         observe=observe, viewer=viewer, pacing=pacing)

    def scroll(self, window_id: int, direction: str = 'down', amount: int = 3,
               index: int | None = None, snapshot_id: str | None = None,
               x: float | None = None, y: float | None = None,
               use_screen: bool = False,
               viewer: Any = None, observe: bool = False, pacing: Any = None) -> ActionResult:
        direction = direction.lower()
        if direction not in ('up', 'down', 'left', 'right'):
            raise DriverError('direction must be up, down, left or right.')
        snap: Snapshot | None = None
        point: tuple[int, int] | None = None
        if x is not None and y is not None:
            snap = self._snapshot(window_id, viewer)
            point = self._resolve_point(snap, x, y)
        use_screen = use_screen or (self.sandbox and point is not None)

        def body(win: WindowInfo) -> ActionResult:
            before_fp = self.backend.fingerprint(win.id)
            sign = 1 if direction in ('up', 'right') else -1
            horiz = direction in ('left', 'right')
            if use_screen:
                if point is not None and snap is not None:
                    dx, dy = self._moved(win, snap)
                    cx, cy = point[0] + dx, point[1] + dy
                else:
                    target = None
                    if index is not None:
                        _, target = self._element(win.id, index, snapshot_id, viewer)
                    rect = target.rect if target is not None else win.rect
                    cx, cy = _center(rect)
                fn = self._backend_method('send_scroll')
                stopped = self._with_screen(win, lambda ok: fn(cx, cy, sign * int(amount), horiz, ok))
                if stopped:
                    return stopped
                after_fp, settled_ms = self._wait_settle(win.id, before_fp, pacing=pacing)
                if after_fp != before_fp:
                    return ActionResult(CONFIRMED, f'Scrolled {direction} with the screen; the window changed.'
                                        + SCREEN_USED, settled_ms=settled_ms)
                return ActionResult(UNVERIFIED, f'Scrolled {direction} with the screen, but nothing visible changed.'
                                    + SCREEN_USED, settled_ms=settled_ms)

            if point is not None and snap is not None:
                dx, dy = self._moved(win, snap)
                cx, cy = point[0] + dx, point[1] + dy
                self.backend.post_scroll(win.id, cx, cy, sign * int(amount), horiz)
                after_fp, settled_ms = self._wait_settle(win.id, before_fp, pacing=pacing)
                if after_fp != before_fp:
                    return ActionResult(CONFIRMED, f'Scrolled {direction}; the window changed.',
                                        settled_ms=settled_ms)
                return ActionResult(UNVERIFIED, f'Scrolled {direction}, but nothing visible changed (maybe already at '
                                    'the end). Look at the window to check.', settled_ms=settled_ms)

            target = None
            if index is not None:
                _, target = self._element(win.id, index, snapshot_id, viewer)
            else:
                latest = self._snapshots.get(win.id)
                scrollable = [e for e in (latest.elements if latest else []) if 'scroll' in e.actions]
                if scrollable:
                    target = self.backend.element_state(max(scrollable, key=_area))
            # Chromium ignores posted wheel messages, so its scroll pattern is
            # used even though it briefly pulls the window forward (focus is
            # handed back by _act).
            if target is not None and 'scroll' in target.actions:
                self.backend.perform(target, f'scroll_{direction}', str(int(amount)))
                after_fp, settled_ms = self._wait_settle(win.id, before_fp, pacing=pacing)
                after = self.backend.element_state(target)
                if after is not None and _visible(after.state) != _visible(target.state):
                    return ActionResult(CONFIRMED, f'Scrolled {direction}; ' + _state_text(after.state) + '.',
                                        settled_ms=settled_ms)
                if after_fp != before_fp:
                    return ActionResult(CONFIRMED, f'Scrolled {direction}; the window changed.',
                                        settled_ms=settled_ms)
                return ActionResult(UNVERIFIED, f'Scrolled {direction}, but nothing visible changed (maybe already at '
                                    'the end). Look at the window to check.', settled_ms=settled_ms)
            rect = target.rect if target is not None else win.rect
            cx, cy = _center(rect)
            latest = self._snapshots.get(win.id)
            if target is not None and latest is not None:
                dx, dy = self._moved(win, latest)
                cx, cy = cx + dx, cy + dy
            # Wheel deltas: positive is up, or right on the horizontal wheel.
            self.backend.post_scroll(win.id, cx, cy, sign * int(amount), horiz)
            after_fp, settled_ms = self._wait_settle(win.id, before_fp, pacing=pacing)
            if after_fp != before_fp:
                return ActionResult(CONFIRMED, f'Scrolled {direction}; the window changed.',
                                    settled_ms=settled_ms)
            return ActionResult(UNVERIFIED, f'Scrolled {direction}, but nothing visible changed (maybe already at '
                                'the end). Look at the window to check.', settled_ms=settled_ms)
        return self._act(window_id, 'screen:scroll' if use_screen else 'scroll', body, point,
                         observe=observe, viewer=viewer, pacing=pacing)

    def manage_window(self, window_id: int, action: str, *,
                      x: int | None = None, y: int | None = None,
                      width: int | None = None, height: int | None = None,
                      viewer: Any = None) -> ActionResult:
        """Manage a window: focus, minimize, maximize, restore, close, move, or resize."""
        action = (action or '').strip().lower()
        if action not in ('focus', 'minimize', 'maximize', 'restore', 'close', 'move', 'resize'):
            raise DriverError(
                "action must be 'focus', 'minimize', 'maximize', 'restore', 'close', 'move', or 'resize'.")
        if action == 'move' and (x is None or y is None):
            raise DriverError('move requires both x and y.')
        if action == 'resize' and (width is None or height is None or int(width) <= 0 or int(height) <= 0):
            raise DriverError('resize requires positive width and height.')

        def body(win: WindowInfo) -> ActionResult:
            fn = self._backend_method('manage_window')
            note = fn(
                win.id,
                action,
                x=None if x is None else int(x),
                y=None if y is None else int(y),
                width=None if width is None else int(width),
                height=None if height is None else int(height),
            )
            if action in ('move', 'resize', 'close', 'minimize', 'maximize', 'restore'):
                self._snapshots.pop(win.id, None)
            return ActionResult(CONFIRMED, note or f'Window {action} completed.')

        return self._act(window_id, f'window:{action}', body, viewer=viewer, restore_focus=(action != 'focus'))

    def clipboard_read(self) -> str:
        """Read text from the system clipboard."""
        self._check_stopped()
        fn = self._backend_method('clipboard_read')
        return str(fn())

    def clipboard_write(self, text: str) -> ActionResult:
        """Write text to the system clipboard."""
        self._check_stopped()
        fn = self._backend_method('clipboard_write')
        fn(str(text))
        return ActionResult(CONFIRMED, f'Wrote {len(str(text))} characters to clipboard.')

    def list_monitors(self) -> list[dict[str, Any]]:
        """List connected monitors/displays with geometry."""
        fn = self._backend_method('list_monitors')
        return list(fn())


def _area(e: Element) -> int:
    return max(0, e.rect[2] - e.rect[0]) * max(0, e.rect[3] - e.rect[1])


def _center(rect: tuple[int, int, int, int]) -> tuple[int, int]:
    return (rect[0] + rect[2]) // 2, (rect[1] + rect[3]) // 2


def _hit(elements: list[Element], x: int, y: int) -> Element | None:
    """Smallest element with an action under a screen point (works when the
    window is covered, unlike an on-screen hit test)."""
    hits = [e for e in elements if e.actions and e.rect[0] <= x < e.rect[2] and e.rect[1] <= y < e.rect[3]]
    return min(hits, key=_area) if hits else None


def _pick_action(element: Element, action: str) -> str | None:
    acts = element.actions
    if action == 'click':
        for candidate in ('invoke', 'toggle', 'select', 'expand'):
            if candidate in acts:
                return candidate
        return 'pixel' if element.rect[2] > element.rect[0] else None
    if action == 'expand' and 'expand' in acts and element.state.get('expanded') is True:
        return 'collapse'
    return action if action in acts else None


def _visible(state: dict[str, Any]) -> dict[str, Any]:
    """An element's state without the driver's own notes (keys starting with _)."""
    return {k: v for k, v in (state or {}).items() if not str(k).startswith('_')}


def _state_text(state: dict[str, Any]) -> str:
    return ', '.join(f'{k}={v}' for k, v in _visible(state).items()) or 'changed'


_KEY_ALIASES = {
    'control': 'ctrl',
    'del': 'delete',
    'esc': 'escape',
    'return': 'enter',
    'option': 'alt',
    'command': 'cmd',
    'cmd': 'cmd',
    'meta': 'meta',
    'super': 'super',
    'win': 'win',
    'pgup': 'pageup',
    'pgdn': 'pagedown',
    'page_up': 'pageup',
    'page_down': 'pagedown',
    'bs': 'backspace',
    'ins': 'insert',
    ' ': 'space',
    'spacebar': 'space',
}


def _accepts_kwarg(fn: Callable[..., Any], name: str) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    return name in sig.parameters or any(
        p.kind is inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
    )


def _parse_key_chord(keys: str) -> tuple[list[str], str]:
    raw = str(keys or '')
    if not raw:
        raise DriverError('Give a key, e.g. "enter" or "ctrl+s".')
    if raw == ' ':
        return [], 'space'
    stripped = raw.strip()
    if not stripped:
        return [], 'space'
    if stripped == '+':
        return [], '+'
    if stripped.endswith('++'):
        prefix = stripped[:-2].strip()
        if prefix.endswith('+'):
            prefix = prefix[:-1].strip()
        mods_raw = [p.strip().lower() for p in prefix.split('+') if p.strip()]
        return [_KEY_ALIASES.get(m, m) for m in mods_raw], '+'
    parts = [p.strip().lower() for p in stripped.split('+')]
    if len(parts) >= 2 and parts[-1] == '' and parts[-2] == '':
        mods_raw = [p for p in parts[:-2] if p]
        return [_KEY_ALIASES.get(m, m) for m in mods_raw], '+'
    combo = [p for p in parts if p]
    if not combo:
        raise DriverError('Give a key, e.g. "enter" or "ctrl+s".')
    mods = [_KEY_ALIASES.get(m, m) for m in combo[:-1]]
    key = _KEY_ALIASES.get(combo[-1], combo[-1])
    return mods, key


def _accelerator(elements: list[Element], mods: list[str], key: str) -> Element | None:
    want = '+'.join([_KEY_ALIASES.get(m, m) for m in mods] + [key]).lower()
    for e in elements:
        acc = e.accelerator.replace(' ', '').lower()
        if acc and acc == want and e.actions:
            return e
    return None


def fingerprint_of(title: str, elements: list[Element]) -> str:
    """Cheap change detector: title plus names, values and states."""
    h = hashlib.sha1(title.encode('utf-8', 'replace'))
    for e in elements:
        h.update(f'{e.role}|{e.name}|{e.value}|{sorted(e.state.items())}\n'.encode('utf-8', 'replace'))
    return h.hexdigest()


# Which computer a tool call acts on: the agent's own sandboxed computer
# (always, unless the person asked for theirs by name) or the person's own.
AGENT, PERSON = 'agent', 'person'
_PERSON_WORDS = frozenset({'person', 'mine', 'my', 'my computer', 'user', 'host', 'local', 'their computer'})


def which_computer(computer: Any) -> str:
    """'person' when a tool's computer argument names the person's own
    computer, else 'agent'."""
    text = str(computer or '').strip().lower().replace('_', ' ').replace("'s", '')
    return PERSON if text in _PERSON_WORDS or text.startswith('person') else AGENT


_driver: Driver | None = None
_driver_guard = threading.Lock()


def driver_for(actor: Actor | None = None) -> Any:
    """The driver the computer tools use: the agent's desktop in the user's
    sandbox when the sandboxed computer is on, else this machine's screen."""
    from cognitrix.computer.sandbox.client import sandbox_driver, sandbox_mode

    if sandbox_mode():
        return sandbox_driver(actor)
    return get_driver()


def get_driver() -> Driver:
    global _driver
    with _driver_guard:
        if _driver is None:
            if sys.platform == 'win32':
                from cognitrix.computer.windows import WindowsBackend
                _driver = Driver(WindowsBackend())
            elif sys.platform.startswith('linux'):
                from cognitrix.computer.linux import LinuxBackend
                _driver = Driver(LinuxBackend())  # raises Unsupported without an X11 session
            elif sys.platform == 'darwin' and app_setting('COGNITRIX_MAC_BACKGROUND') == '1':
                # Experimental (not yet run on a Mac), so it has to be switched on.
                from cognitrix.computer.macos import MacBackend
                _driver = Driver(MacBackend())
            else:
                raise Unsupported(UNSUPPORTED_MESSAGE)
        return _driver
