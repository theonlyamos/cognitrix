"""Unit tests for core computer-use primitives, OS backend parity, and safety rules."""
from __future__ import annotations

import ctypes
import importlib
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from PIL import Image

from cognitrix.computer import (
    CONFIRMED,
    UNVERIFIED,
    Blocked,
    Driver,
    DriverError,
    Element,
    HumanControl,
    Unsupported,
    WindowInfo,
    _parse_key_chord,
    fingerprint_of,
)
from cognitrix.computer.safety import evaluate_action


class RichFakeBackend:
    """Fake backend implementing all core + new optional primitives."""

    def __init__(self):
        self.windows = {
            1: WindowInfo(1, 'Editor', 'editor.exe', 10, rect=(100, 50, 2660, 1650)),
            2: WindowInfo(2, 'Notes', 'notepad.exe', 11, rect=(0, 0, 800, 600)),
        }
        self.trees = {
            1: [Element('Button', 'Save', actions=['invoke'], rect=(120, 70, 220, 120))],
            2: [Element('Document', 'Body', value='', actions=['set_value'], rect=(10, 10, 790, 590))],
        }
        self.fg = 99
        self.calls: list[tuple] = []
        self.clipboard = 'initial'
        self.monitors = [
            {'id': 0, 'name': 'DP-1', 'x': 0, 'y': 0, 'width': 1920, 'height': 1080, 'primary': True},
        ]
        self.mutate_on_action = True

    def _bump(self, wid: int) -> None:
        if self.mutate_on_action:
            w = self.windows[wid]
            w.title = w.title + '*'

    def list_windows(self):
        return list(self.windows.values())

    def window(self, wid):
        return self.windows.get(wid)

    def foreground(self):
        return self.fg

    def launch(self, target, args=None):
        pass

    def prepare(self, wid):
        return ''

    def capture(self, wid):
        w = self.windows[wid]
        return Image.new('RGB', (w.rect[2] - w.rect[0], w.rect[3] - w.rect[1]), 'white'), w.rect[:2], ''

    def elements(self, wid):
        return list(self.trees.get(wid, []))

    def element_state(self, element):
        return element

    def perform(self, element, action, value=None):
        self.calls.append(('perform', element.name, action, value))

    def focused_element(self, wid):
        return None

    def post_click(self, wid, x, y, button, double, *, clicks=1, modifiers=()):
        self.calls.append(('post_click', wid, x, y, button, double, clicks, tuple(modifiers)))
        self._bump(wid)

    def post_move(self, wid, x, y):
        self.calls.append(('post_move', wid, x, y))
        self._bump(wid)

    def post_drag(self, wid, fx, fy, tx, ty, button='left', duration_ms=300, steps=12):
        self.calls.append(('post_drag', wid, fx, fy, tx, ty, button, duration_ms, steps))
        self._bump(wid)

    def post_mouse_button(self, wid, action, x, y, button='left'):
        self.calls.append(('post_mouse_button', wid, action, x, y, button))
        self._bump(wid)

    def post_text(self, wid, text):
        self.calls.append(('post_text', wid, text))

    def post_key(self, wid, key, mods=()):
        self.calls.append(('post_key', wid, key, tuple(mods)))
        self._bump(wid)

    def post_key_state(self, wid, key, action):
        self.calls.append(('post_key_state', wid, key, action))
        self._bump(wid)

    def post_scroll(self, wid, x, y, amount, horizontal=False):
        self.calls.append(('post_scroll', wid, x, y, amount, horizontal))
        self._bump(wid)

    def manage_window(self, wid, action, *, x=None, y=None, width=None, height=None):
        self.calls.append(('manage_window', wid, action, x, y, width, height))
        return f'done {action}'

    def clipboard_read(self):
        self.calls.append(('clipboard_read',))
        return self.clipboard

    def clipboard_write(self, text):
        self.calls.append(('clipboard_write', text))
        self.clipboard = text

    def list_monitors(self):
        return list(self.monitors)

    def fingerprint(self, wid):
        return fingerprint_of(self.windows[wid].title, self.trees[wid])

    def give_back_focus(self, wid):
        return True

    def bring_to_front(self, wid):
        self.fg = wid
        return True

    def idle_seconds(self):
        return 10.0

    def cursor_pos(self):
        return (10, 10)

    def set_cursor_pos(self, x, y):
        self.calls.append(('set_cursor_pos', x, y))

    def send_click(self, x, y, button, double, still_ok, *, clicks=1, modifiers=()):
        if not still_ok():
            return False
        self.calls.append(('send_click', x, y, button, double, clicks, tuple(modifiers)))
        self._bump(self.fg)
        return True

    def send_move(self, x, y, still_ok):
        if not still_ok():
            return False
        self.calls.append(('send_move', x, y))
        self._bump(self.fg)
        return True

    def send_drag(self, fx, fy, tx, ty, button, duration_ms, steps, still_ok):
        if not still_ok():
            return False
        self.calls.append(('send_drag', fx, fy, tx, ty, button, duration_ms, steps))
        self._bump(self.fg)
        return True

    def send_mouse_button(self, action, x, y, button, still_ok):
        if not still_ok():
            return False
        self.calls.append(('send_mouse_button', action, x, y, button))
        self._bump(self.fg)
        return True

    def send_scroll(self, x, y, amount, horizontal, still_ok):
        if not still_ok():
            return False
        self.calls.append(('send_scroll', x, y, amount, horizontal))
        self._bump(self.fg)
        return True

    def send_text(self, text, still_ok):
        return True

    def send_key(self, key, mods, still_ok):
        if not still_ok():
            return False
        self.calls.append(('send_key', key, tuple(mods)))
        self._bump(self.fg)
        return True

    def send_key_state(self, key, action, still_ok):
        if not still_ok():
            return False
        self.calls.append(('send_key_state', key, action))
        self._bump(self.fg)
        return True


class LegacyStubBackend:
    """Minimal 5-arg stub backend without new optional methods."""

    def __init__(self):
        self.win = WindowInfo(2, 'Notes', 'notepad.exe', 11, rect=(0, 0, 800, 600))
        self.calls = []

    def list_windows(self):
        return [self.win]

    def window(self, wid):
        return self.win if wid == 2 else None

    def foreground(self):
        return 99

    def launch(self, target, args=None):
        pass

    def prepare(self, wid):
        return ''

    def capture(self, wid):
        return Image.new('RGB', (800, 600), 'white'), (0, 0), ''

    def elements(self, wid):
        return []

    def element_state(self, el):
        return el

    def perform(self, el, action, value=None):
        pass

    def focused_element(self, wid):
        return None

    def post_click(self, wid, x, y, button, double):
        self.calls.append(('post_click', wid, x, y, button, double))

    def post_text(self, wid, text):
        pass

    def post_key(self, wid, key, mods=()):
        pass

    def post_scroll(self, wid, x, y, amount, horizontal=False):
        pass

    def fingerprint(self, wid):
        return 'fp'

    def give_back_focus(self, wid):
        return True


def _driver(backend=None) -> Driver:
    d = Driver(backend or RichFakeBackend())
    d.settle_s = 0
    d.screen_idle_s = 0
    return d


# -- Driver mouse primitives -------------------------------------------------

def test_move_pointer_background_and_screen():
    b = RichFakeBackend()
    d = _driver(b)
    d.look(2)

    r1 = d.move_pointer(2, 100, 200)
    assert r1.status == CONFIRMED
    assert ('post_move', 2, 100, 200) in b.calls

    r2 = d.move_pointer(2, 150, 250, use_screen=True)
    assert r2.status == CONFIRMED
    assert ('send_move', 150, 250) in b.calls

    with pytest.raises(DriverError):
        d.move_pointer(2, 900, 100)


def test_drag_background_and_screen():
    b = RichFakeBackend()
    d = _driver(b)
    d.look(2)

    r1 = d.drag(2, 10, 20, 200, 300, button='right', duration_ms=150, steps=6)
    assert r1.status == CONFIRMED
    assert ('post_drag', 2, 10, 20, 200, 300, 'right', 150, 6) in b.calls

    r2 = d.drag(2, 20, 30, 100, 120, use_screen=True)
    assert r2.status == CONFIRMED
    assert ('send_drag', 20, 30, 100, 120, 'left', 300, 12) in b.calls

    with pytest.raises(DriverError):
        d.drag(2, 10, 10, 999, 10)
    with pytest.raises(DriverError):
        d.drag(2, 10, 10, 50, 50, button='invalid')


def test_mouse_button_down_up():
    b = RichFakeBackend()
    d = _driver(b)
    d.look(2)

    r1 = d.mouse_button(2, 'down', 50, 60, button='middle')
    assert r1.status == CONFIRMED
    assert ('post_mouse_button', 2, 'down', 50, 60, 'middle') in b.calls

    r2 = d.mouse_button(2, 'up', 50, 60, button='middle', use_screen=True)
    assert r2.status == CONFIRMED
    assert ('send_mouse_button', 'up', 50, 60, 'middle') in b.calls

    with pytest.raises(DriverError):
        d.mouse_button(2, 'hold', 50, 60)


def test_click_point_middle_triple_and_modifiers():
    b = RichFakeBackend()
    d = _driver(b)
    d.look(2)

    d.click_point(2, 40, 50, button='middle', clicks=3, modifiers=['control', 'shift'])
    assert ('post_click', 2, 40, 50, 'middle', True, 3, ('ctrl', 'shift')) in b.calls

    # Backwards compatibility: double=True sets clicks >= 2
    d.click_point(2, 40, 50, double=True, use_screen=True)
    assert ('send_click', 40, 50, 'left', True, 2, ()) in b.calls


def test_legacy_stub_backend_compatibility_and_unsupported():
    stub = LegacyStubBackend()
    d = _driver(stub)
    d.look(2)

    res = d.click_point(2, 10, 20, double=True)
    assert res.status == UNVERIFIED
    assert ('post_click', 2, 10, 20, 'left', True) in stub.calls

    with pytest.raises(Unsupported):
        d.click_point(2, 10, 20, clicks=3)
    with pytest.raises(Unsupported):
        d.click_point(2, 10, 20, modifiers=['ctrl'])
    with pytest.raises(Unsupported):
        d.move_pointer(2, 10, 20)
    with pytest.raises(Unsupported):
        d.manage_window(2, 'minimize')
    with pytest.raises(Unsupported):
        d.clipboard_read()
    with pytest.raises(Unsupported):
        d.list_monitors()


# -- Keyboard chord parsing & key_hold ---------------------------------------

@pytest.mark.parametrize(
    ('raw', 'expected'),
    [
        ('+', ([], '+')),
        ('ctrl++', (['ctrl'], '+')),
        ('ctrl + +', (['ctrl'], '+')),
        ('ctrl+=', (['ctrl'], '=')),
        (' ', ([], 'space')),
        ('space', ([], 'space')),
        ('ctrl+shift+pgup', (['ctrl', 'shift'], 'pageup')),
        ('cmd+bs', (['cmd'], 'backspace')),
        ('option+ins', (['alt'], 'insert')),
        ('meta+pgdn', (['meta'], 'pagedown')),
    ],
)
def test_parse_key_chord_edge_cases(raw, expected):
    assert _parse_key_chord(raw) == expected


def test_press_key_repeat_and_key_hold():
    b = RichFakeBackend()
    d = _driver(b)

    r = d.press_key(2, 'ctrl++', repeat=3)
    assert r.status == CONFIRMED
    key_calls = [c for c in b.calls if c[0] == 'post_key']
    assert key_calls == [('post_key', 2, '+', ('ctrl',))] * 3

    h1 = d.key_hold(2, 'shift', 'down')
    assert h1.status == CONFIRMED
    assert ('post_key_state', 2, 'shift', 'down') in b.calls

    h2 = d.key_hold(2, 'shift', 'up', use_screen=True)
    assert h2.status == CONFIRMED
    assert ('send_key_state', 'shift', 'up') in b.calls

    with pytest.raises(DriverError):
        d.key_hold(2, 'ctrl+a', 'down')
    with pytest.raises(DriverError):
        d.key_hold(2, 'a', 'tap')


# -- Scroll with (x, y) & use_screen -----------------------------------------

def test_scroll_with_coordinates_and_use_screen():
    b = RichFakeBackend()
    d = _driver(b)
    d.look(2)

    r1 = d.scroll(2, 'down', 4, x=120, y=240)
    assert r1.status == CONFIRMED
    assert ('post_scroll', 2, 120, 240, -4, False) in b.calls

    r2 = d.scroll(2, 'right', 2, x=120, y=240, use_screen=True)
    assert r2.status == CONFIRMED
    assert ('send_scroll', 120, 240, 2, True) in b.calls


# -- Window management, clipboard, monitors, crop ----------------------------

def test_manage_window_and_snapshot_invalidation():
    b = RichFakeBackend()
    d = _driver(b)
    d.look(2)

    r = d.manage_window(2, 'move', x=50, y=60)
    assert r.status == CONFIRMED
    assert ('manage_window', 2, 'move', 50, 60, None, None) in b.calls
    assert 2 not in d._snapshots

    with pytest.raises(DriverError):
        d.manage_window(2, 'move', x=50)
    with pytest.raises(DriverError):
        d.manage_window(2, 'resize', width=0, height=100)
    with pytest.raises(DriverError):
        d.manage_window(2, 'explode')


def test_clipboard_and_monitors():
    b = RichFakeBackend()
    d = _driver(b)

    assert d.clipboard_read() == 'initial'
    res = d.clipboard_write('hello')
    assert res.status == CONFIRMED
    assert d.clipboard_read() == 'hello'
    assert d.list_monitors()[0]['primary'] is True

    d.hold('Amos')
    with pytest.raises(HumanControl):
        d.clipboard_read()
    d.release()


def test_look_crop_zooms_without_false_stale_on_click():
    b = RichFakeBackend()
    d = _driver(b)

    # Window 1 is 2560x1600 -> normally downscaled (scale=2.0).
    # Cropping a 400x300 region keeps scale=1.0 and shifts origin by (200, 100).
    img, snap, _, _ = d.look(1, crop=(200, 100, 400, 300))
    assert img.size == (400, 300)
    assert snap.scale == 1.0
    assert snap.origin == (300, 150)  # win.rect[:2]=(100, 50) + (200, 100)

    # Clicking (50, 60) in the cropped image should hit (350, 210) in screen coords.
    d.click_point(1, 50, 60)
    assert ('post_click', 1, 350, 210, 'left', False, 1, ()) in b.calls


# -- Safety gate classification ----------------------------------------------

def test_safety_new_actions():
    assert evaluate_action('move_mouse_in_window', window_title='1Password Vault').verdict == 'allow'
    assert evaluate_action('move_pointer', window_title='Bitwarden').verdict == 'allow'
    assert evaluate_action('list_monitors', window_title='Bitwarden').verdict == 'allow'

    assert evaluate_action('clipboard_read', window_title='Bitwarden - Vault').verdict == 'block'
    assert evaluate_action('clipboard_read', window_title='Notes').verdict == 'allow'

    assert evaluate_action('clipboard_write', text='ghp_1234567890123456789012345').verdict == 'block'
    assert evaluate_action('clipboard_write', text='hello world').verdict == 'allow'

    assert evaluate_action('manage_window', label='close', window_title='Notes').verdict == 'allow'
    assert evaluate_action('manage_window', label='close', window_title='1Password').verdict == 'block'
    assert evaluate_action('manage_window', label='close my account').verdict == 'escalate'

    assert evaluate_action('drag_in_window', window_title='KeePassXC').verdict == 'block'
    assert evaluate_action('mouse_button_in_window', window_title='KeePassXC').verdict == 'block'
    assert evaluate_action('key_hold_in_window', text='shift+delete').verdict == 'escalate'


# -- macOS UTF-16 fix & backend parity (mocked Quartz/AppKit/AS) -------------

def test_macos_post_text_utf16_length_and_primitives(monkeypatch):
    fake_q = MagicMock()
    fake_q.kCGEventLeftMouseDown = 1
    fake_q.kCGEventLeftMouseUp = 2
    fake_q.kCGEventLeftMouseDragged = 6
    fake_q.kCGEventMouseMoved = 5
    fake_q.kCGMouseButtonLeft = 0
    fake_q.kCGEventFlagMaskCommand = 1 << 20
    fake_q.kCGScrollEventUnitLine = 0
    fake_q.kCGHIDEventTap = 0

    fake_as = MagicMock()
    fake_as.AXIsProcessTrusted.return_value = True

    fake_appkit = MagicMock()

    monkeypatch.setitem(sys.modules, 'Quartz', fake_q)
    monkeypatch.setitem(sys.modules, 'ApplicationServices', fake_as)
    monkeypatch.setitem(sys.modules, 'AppKit', fake_appkit)

    import cognitrix.computer.macos as macos_mod
    importlib.reload(macos_mod)

    backend = macos_mod.MacBackend()
    backend._windows[7] = (MagicMock(), 4242)

    # 'Hi 🚀' has len == 4, but UTF-16 code-unit count == 5 (surrogate pair for 🚀).
    backend.post_text(7, 'Hi 🚀')
    unicode_calls = fake_q.CGEventKeyboardSetUnicodeString.call_args_list
    assert len(unicode_calls) == 2  # key down + key up
    assert unicode_calls[0].args[1] == 5
    assert unicode_calls[0].args[2] == 'Hi 🚀'

    backend.post_click(7, 10, 20, 'left', False, clicks=3, modifiers=('cmd',))
    assert fake_q.CGEventPostToPid.call_count >= 6

    backend.post_drag(7, 0, 0, 30, 30, steps=3, duration_ms=0)
    assert backend.send_scroll(10, 20, -3, False, lambda: True) is True


# -- Linux backend mocked X11 primitives -------------------------------------

def test_linux_prepare_unminimizes_and_new_primitives(monkeypatch):
    import cognitrix.computer.linux as linux_mod

    backend = linux_mod.LinuxBackend.__new__(linux_mod.LinuxBackend)
    backend._guard = __import__('threading').RLock()
    backend._redirected = set()
    backend._focus = {}
    backend._last = {}
    backend._uid = 1000
    backend.atspi = None

    fake_lib = MagicMock()
    fake_lib.XStringToKeysym.return_value = 0xFFE1
    fake_lib.XKeysymToKeycode.return_value = 50
    fake_x = SimpleNamespace(
        lib=fake_lib,
        dpy=1,
        root=10,
        xtest=MagicMock(),
        atom=lambda name: 100,
        deepest=lambda wid, x, y: (wid, x, y),
        attrs=lambda wid: SimpleNamespace(width=1920, height=1080, override_redirect=False, map_state=2),
        prop=lambda wid, name: None,
        text_prop=lambda wid, *names: 'App',
        to_root=lambda wid: (0, 0),
    )
    backend.x = fake_x

    states = [
        WindowInfo(5, 'App', 'app', 1, minimized=True, rect=(0, 0, 800, 600)),
        WindowInfo(5, 'App', 'app', 1, minimized=False, rect=(0, 0, 800, 600)),
    ]
    backend.window = lambda wid: states.pop(0) if states else None
    note = backend.prepare(5)
    assert 'restored' in note.lower()
    fake_lib.XMapWindow.assert_called_once_with(1, 5)

    backend.post_move(5, 10, 20)
    backend.post_mouse_button(5, 'down', 10, 20, 'middle')
    backend.post_drag(5, 0, 0, 20, 20, steps=2, duration_ms=0)
    backend.post_key_state(5, 'shift', 'down')
    assert backend.send_scroll(10, 20, 2, False, lambda: True) is True
    assert backend.list_monitors()[0]['width'] == 1920


# -- Windows backend mocked WinDLL check -------------------------------------

def test_windows_backend_primitives_mocked(monkeypatch):
    fake_user32 = MagicMock()
    fake_user32.ScreenToClient.return_value = 1
    fake_user32.ChildWindowFromPointEx.return_value = 0
    fake_user32.PostMessageW.return_value = 1
    fake_user32.SetWindowPos.return_value = 1
    fake_user32.ShowWindow.return_value = 1
    fake_user32.SendInput.return_value = 1
    fake_user32.MapVirtualKeyW.return_value = 30

    fake_kernel32 = MagicMock()
    fake_gdi32 = MagicMock()
    fake_dwmapi = MagicMock()
    fake_advapi32 = MagicMock()

    dlls = {
        'user32': fake_user32,
        'kernel32': fake_kernel32,
        'gdi32': fake_gdi32,
        'dwmapi': fake_dwmapi,
        'advapi32': fake_advapi32,
    }
    import _ctypes
    monkeypatch.setattr(_ctypes, 'COMError', Exception, raising=False)
    monkeypatch.setattr(ctypes, 'WINFUNCTYPE', ctypes.CFUNCTYPE, raising=False)
    monkeypatch.setattr(ctypes, 'WinDLL', lambda name, **kw: dlls[name], raising=False)
    if not hasattr(ctypes, 'wintypes'):
        class _RECT(ctypes.Structure):
            _fields_ = [('left', ctypes.c_long), ('top', ctypes.c_long),
                        ('right', ctypes.c_long), ('bottom', ctypes.c_long)]

        class _POINT(ctypes.Structure):
            _fields_ = [('x', ctypes.c_long), ('y', ctypes.c_long)]

        fake_wt = SimpleNamespace(
            HWND=ctypes.c_void_p, LPWSTR=ctypes.c_wchar_p, LPCWSTR=ctypes.c_wchar_p,
            BOOL=ctypes.c_int, DWORD=ctypes.c_uint32, UINT=ctypes.c_uint, WORD=ctypes.c_uint16,
            LONG=ctypes.c_long, WPARAM=ctypes.c_size_t, LPARAM=ctypes.c_ssize_t,
            HDC=ctypes.c_void_p, HBITMAP=ctypes.c_void_p, HGDIOBJ=ctypes.c_void_p,
            HANDLE=ctypes.c_void_p, HGLOBAL=ctypes.c_void_p, WCHAR=ctypes.c_wchar,
            RECT=_RECT, POINT=_POINT,
        )
        monkeypatch.setitem(sys.modules, 'ctypes.wintypes', fake_wt)

    import cognitrix.computer.windows as win_mod
    importlib.reload(win_mod)

    b = win_mod.WindowsBackend.__new__(win_mod.WindowsBackend)
    b._own_pid = 1
    b._self_elevated = False
    b._focus_hwnd = lambda hwnd: hwnd

    b.post_click(100, 10, 20, 'middle', False, clicks=3)
    assert fake_user32.PostMessageW.call_count >= 7

    b.post_move(100, 15, 25)
    b.post_mouse_button(100, 'down', 15, 25, 'middle')
    b.post_drag(100, 0, 0, 20, 20, steps=2, duration_ms=0)
    b.post_key_state(100, 'enter', 'down')
    b.post_key_state(100, 'shift', 'down')
    b.post_key_state(100, 'ctrl', 'up')
    assert b.send_key_state('shift', 'down', lambda: True) is True
    assert b.send_key_state('meta', 'up', lambda: True) is True
    assert b.send_scroll(10, 20, 2, True, lambda: True) is True
    assert 'Minimized' in b.manage_window(100, 'minimize')
    assert 'win' in win_mod._MOD_VK


def test_manage_window_focus_preserves_foreground_without_giving_back():
    b = RichFakeBackend()
    b.fg = 99

    def focus_manage(wid, action, *, x=None, y=None, width=None, height=None):
        b.calls.append(('manage_window', wid, action, x, y, width, height))
        if action == 'focus':
            b.fg = wid
        return f'done {action}'

    b.manage_window = focus_manage
    give_back_calls = []
    b.give_back_focus = lambda wid: (give_back_calls.append(wid), setattr(b, 'fg', wid))[0] or True

    d = Driver(b)
    d.settle_s = 0.0
    res = d.manage_window(1, 'focus')
    assert res.status == CONFIRMED
    assert b.fg == 1
    assert give_back_calls == []
    assert 'handed back' not in res.message.lower()


def test_screen_mouse_button_hold_defers_restore_until_up_and_releases_on_takeover():
    b = RichFakeBackend()
    b.fg = 99
    cursor = [500, 600]
    set_cursor_calls = []
    give_back_calls = []

    b.cursor_pos = lambda: tuple(cursor)
    b.set_cursor_pos = lambda x, y: (set_cursor_calls.append((x, y)), cursor.__setitem__(0, x), cursor.__setitem__(1, y))
    b.give_back_focus = lambda wid: (give_back_calls.append(wid), setattr(b, 'fg', wid))[0] or True
    b.bring_to_front = lambda wid: (setattr(b, 'fg', wid), True)[1]

    d = Driver(b)
    d.settle_s = 0.0
    d.look(2)

    # Mouse down with use_screen=True must NOT restore cursor or focus while held.
    res_down = d.mouse_button(2, 'down', 50, 60, button='left', use_screen=True)
    assert res_down.status == CONFIRMED
    assert b.fg == 2
    assert set_cursor_calls == []
    assert give_back_calls == []

    # Intermediate move while held keeps screen ownership and updates release position.
    res_move = d.move_pointer(2, 120, 140, use_screen=True)
    assert res_move.status == CONFIRMED
    assert b.fg == 2
    assert set_cursor_calls == []
    assert give_back_calls == []

    # Mouse up releases the hold and restores original cursor + foreground window.
    res_up = d.mouse_button(2, 'up', 120, 140, button='left', use_screen=True)
    assert res_up.status == CONFIRMED
    assert set_cursor_calls == [(500, 600)]
    assert give_back_calls == [99]
    assert b.fg == 99

    # Emergency release on human takeover releases stuck buttons/keys without yanking cursor/focus.
    set_cursor_calls.clear()
    give_back_calls.clear()
    b.calls.clear()
    d.mouse_button(2, 'down', 50, 60, button='right', use_screen=True)
    d.key_hold(2, 'shift', 'down', use_screen=True)
    d.hold('Amos')
    assert ('send_mouse_button', 'up', 50, 60, 'right') in b.calls
    assert ('send_key_state', 'shift', 'up') in b.calls
    assert set_cursor_calls == []
    assert give_back_calls == []


def test_linux_and_macos_key_state_resolve_standalone_modifiers():
    # Linux: XStringToKeysym only recognizes X11 names like Shift_L / Control_L / Alt_L / Super_L
    from cognitrix.computer.linux import LinuxBackend

    x11_syms = {b'Shift_L': 0xFFE1, b'Control_L': 0xFFE3, b'Alt_L': 0xFFE9, b'Super_L': 0xFFEB}
    fake_lib = MagicMock()
    fake_lib.XStringToKeysym.side_effect = lambda name: x11_syms.get(name, 0)
    fake_lib.XKeysymToKeycode.side_effect = lambda dpy, sym: (sym & 0xFF) or 1
    fake_xt = MagicMock()

    lb = LinuxBackend.__new__(LinuxBackend)
    lb._guard = MagicMock()
    lb._guard.__enter__ = lambda s: s
    lb._guard.__exit__ = lambda s, *a: False
    lb.x = SimpleNamespace(lib=fake_lib, dpy=1)
    lb._xtest = lambda: fake_xt
    lb._keycode_for = lambda sym: ((sym & 0xFF) or 1, 0, False)
    lb._key_target = lambda wid: (wid, 0, 0, 0, 0)
    lb._send = MagicMock()

    for mod in ('shift', 'ctrl', 'alt', 'meta'):
        lb.post_key_state(10, mod, 'down')
        assert lb.send_key_state(mod, 'up', lambda: True) is True
    assert lb._send.call_count == 4
    assert fake_xt.XTestFakeKeyEvent.call_count == 4

    # macOS: _KEYCODES resolves shift/ctrl/alt/cmd/meta for post_key_state and send_key_state
    from cognitrix.computer.macos import MacBackend

    posted_pid = []
    posted_hid = []
    fake_q = SimpleNamespace(
        kCGHIDEventTap=0,
        kCGEventFlagsChanged=12,
        kCGEventFlagMaskShift=1 << 17,
        kCGEventFlagMaskControl=1 << 18,
        kCGEventFlagMaskAlternate=1 << 19,
        kCGEventFlagMaskCommand=1 << 20,
        CGEventCreateKeyboardEvent=lambda src, code, down: {'code': code, 'down': down, 'type': None, 'flags': 0},
        CGEventSetType=lambda ev, etype: ev.__setitem__('type', etype),
        CGEventSetFlags=lambda ev, flags: ev.__setitem__('flags', flags),
        CGEventPostToPid=lambda pid, ev: posted_pid.append((pid, dict(ev))),
        CGEventPost=lambda tap, ev: posted_hid.append((tap, dict(ev))),
    )
    mb = MacBackend.__new__(MacBackend)
    mb.Q = fake_q
    mb._guard = lb._guard
    mb._pid = lambda wid: 4242
    mb._held_mod_flags = 0

    for mod, expected_code, expected_bit in (
        ('shift', 56, 1 << 17),
        ('ctrl', 59, 1 << 18),
        ('alt', 58, 1 << 19),
        ('cmd', 55, 1 << 20),
        ('meta', 55, 1 << 20),
    ):
        mb.post_key_state(1, mod, 'down')
        assert mb.send_key_state(mod, 'up', lambda: True) is True
        assert (4242, {'code': expected_code, 'down': True, 'type': 12, 'flags': expected_bit}) in posted_pid
        assert (0, {'code': expected_code, 'down': False, 'type': 12, 'flags': 0}) in posted_hid


def test_linux_post_drag_keeps_coordinates_relative_to_original_target():
    from cognitrix.computer.linux import LinuxBackend

    fake_lib = MagicMock()
    sent = []

    def deepest(wid, x, y):
        # Child A has origin (20, 30); Child B (x >= 100) has origin (100, 30).
        if x < 100:
            return (101, x - 20, y - 30)
        return (202, x - 100, y - 30)

    lb = LinuxBackend.__new__(LinuxBackend)
    lb._guard = MagicMock()
    lb._guard.__enter__ = lambda s: s
    lb._guard.__exit__ = lambda s, *a: False
    lb.x = SimpleNamespace(lib=fake_lib, dpy=1, deepest=MagicMock(side_effect=deepest))
    lb._send = lambda target, etype, detail, state, rx, ry, wx, wy, mask: sent.append(
        (target, etype, rx, ry, wx, wy)
    )

    # Drag from root (40, 50) in Child A (local 20, 20) to root (120, 90) inside Child B.
    lb.post_drag(10, 40, 50, 120, 90, button='left', duration_ms=0, steps=2)

    # deepest() is only consulted once for the initial target, and all events stay relative to Child A's origin (20, 30).
    assert lb.x.deepest.call_count == 1
    assert sent[0] == (101, 4, 40, 50, 20, 20)    # ButtonPress
    assert sent[1] == (101, 6, 80, 70, 60, 40)    # MotionNotify midpoint
    assert sent[2] == (101, 6, 120, 90, 100, 60)  # MotionNotify endpoint (NOT 20, 60!)
    assert sent[3] == (101, 5, 120, 90, 100, 60)  # ButtonRelease (NOT 20, 60!)


# -- PR #369 Audit Regressions (Slice 1) -------------------------------------

def test_driver_drag_clamp_scroll_sandbox_held_keys_crop_and_click_runtime_error():
    from cognitrix.computer import NEEDS_SCREEN

    b = RichFakeBackend()
    d = _driver(b)
    d.look(2)

    # P2-6: drag clamps duration_ms (0..10000) and steps (1..100)
    d.drag(2, 10, 20, 100, 120, duration_ms=999999, steps=500)
    assert ('post_drag', 2, 10, 20, 100, 120, 'left', 10000, 100) in b.calls
    d.drag(2, 10, 20, 100, 120, duration_ms=-50, steps=0)
    assert ('post_drag', 2, 10, 20, 100, 120, 'left', 0, 1) in b.calls

    # P3-6: crop validation raises DriverError on bad crop
    for bad_crop in ('1234', (1, 2, 3), (1, 2, 'x', 4), 42):
        with pytest.raises(DriverError):
            d.look(2, crop=bad_crop)

    # P2-8: _click_point catches RuntimeError when modifiers are non-empty -> NEEDS_SCREEN
    def fail_post_click(*a, **kw):
        raise RuntimeError('bg mod click unsupported')

    b.post_click = fail_post_click
    r_mod = d.click_point(2, 50, 60, modifiers=['ctrl'])
    assert r_mod.status == NEEDS_SCREEN

    # P2-8: Driver.scroll promotes use_screen when sandbox=True and point is given
    b2 = RichFakeBackend()
    d2 = Driver(b2, sandbox=True)
    d2.settle_s = 0
    d2.look(2)
    r_scroll = d2.scroll(2, 'down', 3, x=100, y=100)
    assert r_scroll.status == CONFIRMED
    assert any(c[0] == 'send_scroll' for c in b2.calls)

    # P2-12: Driver.held_keys returns sorted held keys from _screen_hold_state
    assert d2.held_keys() == ()
    d2.key_hold(2, 'shift', 'down', use_screen=True)
    assert d2.held_keys() == ('shift',)
    d2.key_hold(2, 'shift', 'up', use_screen=True)
    assert d2.held_keys() == ()

    # P3-6: _act does not restore focus when _held_by is set mid-action
    b3 = RichFakeBackend()
    b3.fg = 99
    give_back_calls = []
    b3.give_back_focus = lambda wid: give_back_calls.append(wid) or True
    d3 = _driver(b3)
    d3.look(2)

    def grab_and_hold(win):
        b3.fg = win.id
        d3._held_by = 'Amos'
        return d3._act_on_element if False else __import__('cognitrix.computer').computer.ActionResult(CONFIRMED, 'ok')

    d3._act(2, 'click', grab_and_hold)
    assert give_back_calls == []


def test_linux_xclip_devnull_xrandr_prepare_focus_and_send_click_validation(monkeypatch):
    import subprocess
    import cognitrix.computer.linux as linux_mod

    lb = linux_mod.LinuxBackend.__new__(linux_mod.LinuxBackend)
    lb._guard = __import__('threading').RLock()
    lb._focus = {}
    lb.atspi = None

    # P0-4: clipboard_write uses DEVNULL on xclip
    monkeypatch.setattr(linux_mod.shutil, 'which', lambda cmd: '/usr/bin/xclip' if cmd == 'xclip' else None)
    run_calls = []

    def fake_run(cmd, **kw):
        run_calls.append((cmd, kw))
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(linux_mod.subprocess, 'run', fake_run)
    lb.clipboard_write('hello')
    assert run_calls[0][1]['stdout'] == subprocess.DEVNULL
    assert run_calls[0][1]['stderr'] == subprocess.DEVNULL
    assert 'capture_output' not in run_calls[0][1]

    # P2-11: list_monitors parses negative xrandr offsets
    monkeypatch.setattr(linux_mod.shutil, 'which', lambda cmd: '/usr/bin/xrandr' if cmd == 'xrandr' else None)
    xrandr_out = (
        'DP-1 connected primary 1920x1080+0+0 (normal left inverted right x axis y axis)\n'
        'HDMI-1 connected 1920x1080-1920-1080 (normal left inverted right x axis y axis)\n'
    )
    monkeypatch.setattr(linux_mod.subprocess, 'run', lambda *a, **kw: SimpleNamespace(returncode=0, stdout=xrandr_out))
    mons = lb.list_monitors()
    assert len(mons) == 2
    assert (mons[1]['x'], mons[1]['y']) == (-1920, -1080)

    # P3-4: prepare saves foreground and restores focus after XMapWindow
    fake_lib = MagicMock()
    fake_xt = MagicMock()
    lb.x = SimpleNamespace(
        lib=fake_lib, dpy=1, root=10, xtest=fake_xt,
        atom=lambda n: 100, deepest=lambda w, x, y: (w, x, y),
    )
    fg_seq = [99, 5]
    lb.foreground = lambda: fg_seq.pop(0) if fg_seq else 99
    given_back = []
    lb.give_back_focus = lambda wid: given_back.append(wid) or True
    states = [
        WindowInfo(5, 'App', 'app', 1, minimized=True, rect=(0, 0, 800, 600)),
        WindowInfo(5, 'App', 'app', 1, minimized=False, rect=(0, 0, 800, 600)),
    ]
    lb.window = lambda wid: states.pop(0) if states else None
    lb.prepare(5)
    assert given_back == [99]

    # P1-15 & P3-5: send_click checks still_ok() at entry and rejects code == 0
    assert lb.send_click(10, 20, 'left', False, lambda: False, modifiers=['ctrl']) is False
    fake_xt.XTestFakeMotionEvent.assert_not_called()
    fake_lib.XKeysymToKeycode.return_value = 0
    with pytest.raises(ValueError):
        lb.send_click(10, 20, 'left', False, lambda: True, modifiers=['ctrl'])

    # P3-5: _MOD_MASKS has control/option; send_key_state/send_mouse_button validate action
    assert linux_mod._MOD_MASKS['control'] == 4 and linux_mod._MOD_MASKS['option'] == 8
    with pytest.raises(ValueError):
        lb.send_key_state('a', 'tap', lambda: True)
    with pytest.raises(ValueError):
        lb.send_mouse_button('hold', 10, 20, 'left', lambda: True)


def test_linux_send_click_preserves_existing_modifier_hold():
    from cognitrix.computer.linux import LinuxBackend

    x11_syms = {b'Shift_L': 0xFFE1, b'Control_L': 0xFFE3, b'Alt_L': 0xFFE9, b'Super_L': 0xFFEB}
    fake_lib = MagicMock()
    fake_lib.XStringToKeysym.side_effect = lambda name: x11_syms.get(name, 0)
    fake_lib.XKeysymToKeycode.side_effect = lambda dpy, sym: (sym & 0xFF) or 1
    fake_xt = MagicMock()

    lb = LinuxBackend.__new__(LinuxBackend)
    lb._guard = __import__('threading').RLock()
    lb.x = SimpleNamespace(lib=fake_lib, dpy=1)
    lb._xtest = lambda: fake_xt
    lb._keycode_for = lambda sym: ((sym & 0xFF) or 1, 0, False)

    ctrl_code = 0xFFE3 & 0xFF
    # Ctrl is already held through key_hold(use_screen=True): the click must not release it.
    assert lb.send_key_state('ctrl', 'down', lambda: True) is True
    fake_xt.XTestFakeKeyEvent.reset_mock()
    assert lb.send_click(10, 20, 'left', False, lambda: True, modifiers=['ctrl']) is True
    ctrl_events = [c.args for c in fake_xt.XTestFakeKeyEvent.call_args_list if c.args[1] == ctrl_code]
    assert ctrl_events == []  # no extra Ctrl down/up from the click
    assert lb._modifier_is_down(ctrl_code) is True

    # After releasing the hold, a modified click acquires and releases Ctrl itself.
    assert lb.send_key_state('ctrl', 'up', lambda: True) is True
    fake_xt.XTestFakeKeyEvent.reset_mock()
    assert lb.send_click(10, 20, 'left', False, lambda: True, modifiers=['ctrl']) is True
    ctrl_events = [c.args for c in fake_xt.XTestFakeKeyEvent.call_args_list if c.args[1] == ctrl_code]
    assert [e[2] for e in ctrl_events] == [1, 0]  # down then up
    assert lb._modifier_is_down(ctrl_code) is False


def test_macos_drag_utf16_chunks_move_scroll_manage_and_monitors(monkeypatch):
    fake_q = MagicMock()
    fake_q.kCGEventLeftMouseDown = 1
    fake_q.kCGEventLeftMouseUp = 2
    fake_q.kCGEventLeftMouseDragged = 6
    fake_q.kCGEventMouseMoved = 5
    fake_q.kCGMouseButtonLeft = 0
    fake_q.kCGEventFlagMaskShift = 1 << 17
    fake_q.kCGEventFlagMaskCommand = 1 << 20
    fake_q.kCGScrollEventUnitLine = 0
    fake_q.kCGHIDEventTap = 0
    fake_q.CGGetActiveDisplayList.side_effect = RuntimeError('no cg')

    created_mouse = []
    fake_q.CGEventCreateMouseEvent.side_effect = lambda src, kind, pt, btn: (created_mouse.append((kind, pt)) or ('mouse', kind, pt))

    fake_as = MagicMock()
    fake_as.AXIsProcessTrusted.return_value = True
    fake_as.AXUIElementSetAttributeValue.return_value = 0
    fake_as.AXUIElementPerformAction.return_value = 0

    scr0 = SimpleNamespace(frame=lambda: SimpleNamespace(origin=SimpleNamespace(x=0, y=0), size=SimpleNamespace(width=1920, height=1080)))
    scr1 = SimpleNamespace(frame=lambda: SimpleNamespace(origin=SimpleNamespace(x=0, y=1080), size=SimpleNamespace(width=1920, height=1080)))
    fake_appkit = MagicMock()
    fake_appkit.NSScreen.screens.return_value = [scr0, scr1]

    monkeypatch.setitem(sys.modules, 'Quartz', fake_q)
    monkeypatch.setitem(sys.modules, 'ApplicationServices', fake_as)
    monkeypatch.setitem(sys.modules, 'AppKit', fake_appkit)

    import cognitrix.computer.macos as macos_mod
    importlib.reload(macos_mod)

    mb = macos_mod.MacBackend()
    mb._windows[7] = (MagicMock(), 4242)

    # P2-9: + and insert in _KEYCODES; + sets Shift flag
    assert macos_mod._KEYCODES['+'] == 24 and macos_mod._KEYCODES['insert'] == 114
    mb.post_key(7, '+')
    assert any(c.args[1] & (1 << 17) for c in fake_q.CGEventSetFlags.call_args_list)

    # P1-14: send_text chunks 10 emojis (20 UTF-16 units) into <=16 unit chunks without splitting surrogates
    fake_q.CGEventKeyboardSetUnicodeString.reset_mock()
    assert mb.send_text('🚀' * 10, lambda: True) is True
    lengths = [c.args[1] for c in fake_q.CGEventKeyboardSetUnicodeString.call_args_list]
    assert all(u <= 16 and u % 2 == 0 for u in lengths)

    # P1-14: send_drag posts MouseUp at last_x, last_y when aborted mid-drag
    created_mouse.clear()
    checks = iter([True, True, False])  # entry ok, step 1 ok, step 2 aborts
    assert mb.send_drag(0, 0, 100, 100, 'left', 0, 4, lambda: next(checks)) is False
    assert created_mouse[-1] == (fake_q.kCGEventLeftMouseUp, (25.0, 25.0))

    # P2-9: send_scroll calls set_cursor_pos
    mb.send_scroll(33, 44, -2, False, lambda: True)
    fake_q.CGWarpMouseCursorPosition.assert_called_with((33.0, 44.0))

    # P2-9: send_move emits *MouseDragged while button is held
    created_mouse.clear()
    mb.send_mouse_button('down', 10, 10, 'left', lambda: True)
    mb.send_move(50, 60, lambda: True)
    assert created_mouse[-1][0] == fake_q.kCGEventLeftMouseDragged
    mb.send_mouse_button('up', 50, 60, 'left', lambda: True)
    mb.send_move(70, 80, lambda: True)
    assert created_mouse[-1][0] == fake_q.kCGEventMouseMoved

    # P1-15: send_click checks still_ok() at entry before moving cursor
    fake_q.CGWarpMouseCursorPosition.reset_mock()
    assert mb.send_click(10, 20, 'left', False, lambda: False) is False
    fake_q.CGWarpMouseCursorPosition.assert_not_called()

    # P3-3: manage_window raises RuntimeError when AX button missing or AX returns error
    mb._attr = lambda ax, name, default=None: None
    with pytest.raises(RuntimeError):
        mb.manage_window(7, 'maximize')
    fake_as.AXUIElementSetAttributeValue.return_value = -25200
    with pytest.raises(RuntimeError):
        mb.manage_window(7, 'minimize')

    # P3-7: NSScreen fallback converts Y to top-left origin
    mons = mb.list_monitors()
    assert mons[0]['y'] == 0 and mons[1]['y'] == -1080


def test_windows_vkkeyscan_minus_one_and_manage_window_errors(monkeypatch):
    fake_user32 = MagicMock()
    fake_user32.VkKeyScanW.return_value = -1
    fake_user32.PostMessageW.return_value = 0
    fake_user32.SetWindowPos.return_value = 0

    dlls = {'user32': fake_user32, 'kernel32': MagicMock(), 'gdi32': MagicMock(),
            'dwmapi': MagicMock(), 'advapi32': MagicMock()}
    import _ctypes
    monkeypatch.setattr(_ctypes, 'COMError', Exception, raising=False)
    monkeypatch.setattr(ctypes, 'WINFUNCTYPE', ctypes.CFUNCTYPE, raising=False)
    monkeypatch.setattr(ctypes, 'WinDLL', lambda name, **kw: dlls[name], raising=False)

    import cognitrix.computer.windows as win_mod
    importlib.reload(win_mod)

    b = win_mod.WindowsBackend.__new__(win_mod.WindowsBackend)
    assert b._resolve_vk('?') is None
    with pytest.raises(ValueError):
        b.post_key(100, '?')
    with pytest.raises(ValueError):
        b.send_key('?', (), lambda: True)

    assert b.send_click(10, 20, 'left', False, lambda: False, modifiers=['ctrl']) is False
    fake_user32.SetCursorPos.assert_not_called()

    with pytest.raises(ValueError):
        b.send_mouse_button('hold', 10, 20, 'left', lambda: True)
    with pytest.raises(RuntimeError):
        b.manage_window(100, 'close')
    with pytest.raises(RuntimeError):
        b.manage_window(100, 'move', x=10, y=20)
    with pytest.raises(RuntimeError):
        b.manage_window(100, 'resize', width=100, height=100)


def test_linux_post_mouse_button_preserves_state_and_target_across_post_move():
    from cognitrix.computer.linux import LinuxBackend

    fake_lib = MagicMock()
    sent = []

    def deepest(wid, x, y):
        if x < 100:
            return (101, x - 20, y - 30)
        return (202, x - 100, y - 30)

    lb = LinuxBackend.__new__(LinuxBackend)
    lb._guard = MagicMock()
    lb._guard.__enter__ = lambda s: s
    lb._guard.__exit__ = lambda s, *a: False
    lb.x = SimpleNamespace(lib=fake_lib, dpy=1, deepest=MagicMock(side_effect=deepest))
    lb._send = lambda target, etype, detail, state, rx, ry, wx, wy, mask: sent.append(
        (target, etype, detail, state, rx, ry, wx, wy, mask)
    )

    lb.post_mouse_button(10, 'down', 40, 50, button='left')
    lb.post_move(10, 120, 90)
    lb.post_mouse_button(10, 'up', 120, 90, button='left')
    # Subsequent move with no held button re-queries deepest and uses state=0
    lb.post_move(10, 130, 95)

    assert lb.x.deepest.call_count == 2  # initial down + post-release move
    btn1_mask = 1 << 8
    assert sent[0] == (101, 4, 1, 0, 40, 50, 20, 20, 1 << 2)
    assert sent[1] == (101, 6, 0, btn1_mask, 120, 90, 100, 60, (1 << 6) | btn1_mask | (1 << 13))
    assert sent[2] == (101, 5, 1, btn1_mask, 120, 90, 100, 60, 1 << 3)
    assert sent[3] == (202, 6, 0, 0, 130, 95, 30, 65, 1 << 6)


def test_windows_post_mouse_button_preserves_state_and_target_across_post_move(monkeypatch):
    fake_user32 = MagicMock()
    dlls = {'user32': fake_user32, 'kernel32': MagicMock(), 'gdi32': MagicMock(),
            'dwmapi': MagicMock(), 'advapi32': MagicMock()}
    import _ctypes
    monkeypatch.setattr(_ctypes, 'COMError', Exception, raising=False)
    monkeypatch.setattr(ctypes, 'WINFUNCTYPE', ctypes.CFUNCTYPE, raising=False)
    monkeypatch.setattr(ctypes, 'WinDLL', lambda name, **kw: dlls[name], raising=False)

    import cognitrix.computer.windows as win_mod
    importlib.reload(win_mod)

    b = win_mod.WindowsBackend.__new__(win_mod.WindowsBackend)

    def fake_deepest(hwnd, sx, sy):
        # Child 101 has origin (20, 30); Child 202 (sx >= 100) has origin (100, 30).
        if sx < 100:
            return (101, sx - 20, sy - 30)
        return (202, sx - 100, sy - 30)

    b._deepest_child = MagicMock(side_effect=fake_deepest)

    b.post_mouse_button(10, 'down', 40, 50, 'left')
    b.post_move(10, 120, 90)
    b.post_mouse_button(10, 'up', 120, 90, 'left')
    b.post_move(10, 130, 95)

    assert b._deepest_child.call_count == 2  # down + post-release move
    calls = [c.args for c in fake_user32.PostMessageW.call_args_list]
    lp_start = (20 & 0xFFFF) << 16 | (20 & 0xFFFF)
    lp_end = (60 & 0xFFFF) << 16 | (100 & 0xFFFF)
    lp_after = (65 & 0xFFFF) << 16 | (30 & 0xFFFF)
    assert calls[0] == (101, win_mod.WM_MOUSEMOVE, 0, lp_start)
    assert calls[1] == (101, win_mod.WM_LBUTTONDOWN, win_mod.MK_LBUTTON, lp_start)
    assert calls[2] == (101, win_mod.WM_MOUSEMOVE, win_mod.MK_LBUTTON, lp_end)
    assert calls[3] == (101, win_mod.WM_LBUTTONUP, 0, lp_end)
    assert calls[4] == (202, win_mod.WM_MOUSEMOVE, 0, lp_after)


def test_linux_background_held_modifiers_and_macos_background_drag_motion():
    from cognitrix.computer.linux import LinuxBackend
    from cognitrix.computer.macos import MacBackend

    fake_lib = MagicMock()
    fake_lib.XKeysymToKeycode.side_effect = lambda dpy, sym: (sym & 0xFF) or 1
    fake_lib.XStringToKeysym.side_effect = lambda b: 65 if b == b'a' else 0xFFE3
    fake_lib.XkbKeycodeToKeysym.return_value = 65
    sent = []

    lb = LinuxBackend.__new__(LinuxBackend)
    lb._guard = MagicMock()
    lb._guard.__enter__ = lambda s: s
    lb._guard.__exit__ = lambda s, *a: False
    lb.x = SimpleNamespace(lib=fake_lib, dpy=1, deepest=lambda wid, x, y: (wid, x, y))
    lb._key_target = lambda wid: (wid, 10, 10, 10, 10)
    lb._focus = {}
    lb._focus_at = lambda wid, x, y: None
    lb._send = lambda target, etype, detail, state, rx, ry, wx, wy, mask: sent.append(
        (etype, detail, state)
    )

    lb.post_key_state(10, 'ctrl', 'down')
    lb.post_click(10, 30, 40, 'left', False)
    lb.post_key(10, 'a')
    lb.post_move(10, 50, 60)
    lb.post_key_state(10, 'ctrl', 'up')
    lb.post_click(10, 30, 40, 'left', False)

    ctrl_mask = 1 << 2
    assert sent[1] == (4, 1, ctrl_mask)              # ButtonPress carries ControlMask
    assert sent[2] == (5, 1, ctrl_mask | (1 << 8))   # ButtonRelease carries ControlMask + Button1Mask
    assert sent[3] == (2, 65, ctrl_mask)             # KeyPress 'a' carries ControlMask
    assert sent[5] == (6, 0, ctrl_mask)              # MotionNotify carries ControlMask
    assert sent[7] == (4, 1, 0)                      # After ctrl up, ButtonPress has state 0

    # macOS: post_move emits drag-motion events while post_mouse_button holds a button
    posted = []
    fake_q = SimpleNamespace(
        kCGEventMouseMoved=5,
        kCGEventLeftMouseDown=1,
        kCGEventLeftMouseUp=2,
        kCGEventLeftMouseDragged=6,
        kCGEventRightMouseDown=3,
        kCGEventRightMouseUp=4,
        kCGEventRightMouseDragged=7,
        kCGEventOtherMouseDown=25,
        kCGEventOtherMouseUp=26,
        kCGEventOtherMouseDragged=27,
        kCGMouseButtonLeft=0,
        kCGMouseButtonRight=1,
        kCGMouseButtonCenter=2,
        CGEventCreateMouseEvent=lambda src, kind, pt, which: {'kind': kind, 'pt': pt, 'which': which},
        CGEventPostToPid=lambda pid, ev: posted.append(dict(ev)),
    )
    mb = MacBackend.__new__(MacBackend)
    mb.Q = fake_q
    mb._guard = lb._guard
    mb._pid = lambda wid: 4242

    mb.post_mouse_button(1, 'down', 10, 20, 'right')
    mb.post_move(1, 50, 60)
    mb.post_mouse_button(1, 'up', 50, 60, 'right')
    mb.post_move(1, 70, 80)

    assert [p['kind'] for p in posted] == [3, 7, 4, 5]
    assert posted[1]['which'] == 1  # Right mouse dragged with Right button
    assert posted[3]['which'] == 0  # Unheld move uses kCGEventMouseMoved + Left


def test_macos_held_modifiers_carried_to_keys_and_windows_held_modifiers(monkeypatch):
    from cognitrix.computer.macos import MacBackend

    posted_pid = []
    posted_hid = []
    shift_flag = 1 << 17
    fake_q = SimpleNamespace(
        kCGEventFlagsChanged=12,
        kCGEventFlagMaskShift=shift_flag,
        kCGEventFlagMaskControl=1 << 18,
        kCGEventFlagMaskAlternate=1 << 19,
        kCGEventFlagMaskCommand=1 << 20,
        CGEventCreateKeyboardEvent=lambda src, code, down: {'code': code, 'down': down, 'type': None, 'flags': 0},
        CGEventSetType=lambda ev, etype: ev.__setitem__('type', etype),
        CGEventSetFlags=lambda ev, flags: ev.__setitem__('flags', flags),
        CGEventPostToPid=lambda pid, ev: posted_pid.append(dict(ev)),
        CGEventPost=lambda tap, ev: posted_hid.append(dict(ev)),
        kCGHIDEventTap=0,
    )
    mb = MacBackend.__new__(MacBackend)
    mb.Q = fake_q
    mb._guard = MagicMock()
    mb._guard.__enter__ = lambda s: s
    mb._guard.__exit__ = lambda s, *a: False
    mb._pid = lambda wid: 4242

    mb.post_key_state(1, 'shift', 'down')
    mb.post_key(1, 'a')
    mb.send_key('a', (), lambda: True)
    mb.post_key_state(1, 'shift', 'up')
    mb.post_key(1, 'a')

    assert posted_pid[0]['flags'] == shift_flag   # shift down
    assert posted_pid[1]['flags'] == shift_flag   # post_key 'a' down
    assert posted_pid[2]['flags'] == shift_flag   # post_key 'a' up
    assert posted_hid[0]['flags'] == shift_flag   # send_key 'a' down
    assert posted_hid[1]['flags'] == shift_flag   # send_key 'a' up
    assert posted_pid[3]['flags'] == 0            # shift up
    assert posted_pid[4]['flags'] == 0            # post_key 'a' after release

    # Windows: post_key_state('ctrl', 'down') merges MK_CONTROL and attaches thread keyboard state
    fake_user32 = MagicMock()
    fake_user32.GetForegroundWindow.return_value = 999
    fake_user32.GetWindowThreadProcessId.side_effect = lambda h, p=None: 111 if h == 10 else 222
    fake_user32.MapVirtualKeyW.return_value = 30
    fake_kernel32 = MagicMock()
    fake_kernel32.GetCurrentThreadId.return_value = 333
    dlls = {'user32': fake_user32, 'kernel32': fake_kernel32, 'gdi32': MagicMock(),
            'dwmapi': MagicMock(), 'advapi32': MagicMock()}
    import _ctypes
    monkeypatch.setattr(_ctypes, 'COMError', Exception, raising=False)
    monkeypatch.setattr(ctypes, 'WINFUNCTYPE', ctypes.CFUNCTYPE, raising=False)
    monkeypatch.setattr(ctypes, 'WinDLL', lambda name, **kw: dlls[name], raising=False)

    import cognitrix.computer.windows as win_mod
    importlib.reload(win_mod)

    wb = win_mod.WindowsBackend.__new__(win_mod.WindowsBackend)
    wb._focus_hwnd = lambda hwnd: hwnd
    wb._deepest_child = lambda hwnd, sx, sy: (hwnd, sx, sy)

    wb.post_key_state(10, 'ctrl', 'down')
    wb.post_click(10, 20, 30, 'left', False)
    wb.post_key_state(10, 'ctrl', 'up')
    wb.post_click(10, 20, 30, 'left', False)

    calls = [c.args for c in fake_user32.PostMessageW.call_args_list]
    down_calls = [c for c in calls if c[1] == win_mod.WM_LBUTTONDOWN]
    assert len(down_calls) == 2
    assert down_calls[0][2] == (win_mod.MK_LBUTTON | win_mod.MK_CONTROL)
    assert down_calls[1][2] == win_mod.MK_LBUTTON
    assert fake_user32.SetKeyboardState.call_count >= 2


def test_driver_held_modifier_bypasses_accessibility_perform():
    b = RichFakeBackend()
    b.trees[2] = [Element('Button', 'Item', actions=['invoke'], rect=(350, 280, 450, 320))]
    d = Driver(b)
    d.look(2)

    d.key_hold(2, 'ctrl', 'down')
    d.click_point(2, 400, 300)  # hits Item while ctrl is held -> must use post_click
    d.key_hold(2, 'ctrl', 'up')
    d.click_point(2, 400, 300)  # unmodified click after ctrl-up -> uses accessibility perform

    perform_calls = [c for c in b.calls if c[0] == 'perform']
    post_click_calls = [c for c in b.calls if c[0] == 'post_click']
    assert len(post_click_calls) == 1  # held-modifier click bypassed perform and used post_click
    assert len(perform_calls) == 1     # unmodified click after ctrl-up used accessibility perform
