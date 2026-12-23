"""Computers a chat can work on, and linked browsers.

A chat's computer is one of the person's own devices that lends itself
(cognitrix/devices/computer.py, ``dev:<device id>``): the shell and file tools
(Bash, Bash Output, Kill Shell, Read, Write, Edit, Glob, Grep) and the window
tools run there instead of here, inside the folders its owner shared, over the
device group's own connection. A linked browser (the Cognitrix extension,
cognitrix/browser) connects to this server with a token of its own.

The limits live on the lending device: it only runs a tool when its owner
switched the power on (files, commands, apps) and only inside the shared
folders. Approvals still happen in the chat, before the call is sent.

- ``hub.py``: one connection per online computer or browser.
- ``turn.py``: which computer a chat turn uses, and sending tool calls to it.
- ``connector.py``: running a call on the lending device.
"""
from __future__ import annotations

import hashlib
import secrets
from typing import Any

TOKEN_PREFIX = 'cgxd_'
CODE_ALPHABET = 'ABCDEFGHJKMNPQRSTUVWXYZ23456789'  # no 0/O, 1/I/L
CODE_TTL_S = 600
# A paired PC that hasn't connected for this long has to pair again.
IDLE_DAYS = 30
PROTOCOL = 1

FILES = 'files'
COMMANDS = 'commands'
APPS = 'apps'  # work in app windows on the PC's own screen, in the background
# Record a video of the PC's whole screen while an agent works there in a
# recorded run or chat (cognitrix/computer/run_video.py). Off unless the
# person switches it on for this PC: the video shows everything on screen.
RECORD = 'record'
# A linked browser (the Cognitrix extension, cognitrix/browser) is a paired
# device too. Its powers: the person may send pages they are looking at, and
# (later) agents may act in tabs on sites the person allowed.
PAGE = 'page'
ACT = 'act'
POWERS = (FILES, COMMANDS, APPS, RECORD, PAGE, ACT)
BROWSER_POWERS = (PAGE, ACT)

# PairedDevice.client: what kind of device it is.
BROWSER = 'browser'

# In a linked browser the browser-capable window tools work on tabs (cognitrix/browser/act.py).
BROWSER_TOOLS = (
    'List Windows', 'Open App', 'Look At Window', 'Click Element', 'Set Text', 'Click In Window',
    'Type In Window', 'Press Key In Window', 'Scroll Window',
    'Move Mouse In Window', 'Drag In Window', 'Mouse Button In Window', 'Key Hold In Window',
    'Manage Window', 'Wait In Window', 'Upload File',
)
# The window tools (cognitrix/tools/computer.py): on a PC they always act on
# the PC's own screen. Includes desktop-only tools in addition to BROWSER_TOOLS.
APP_TOOLS = (
    *BROWSER_TOOLS,
    'Run Action Plan', 'Clipboard Read', 'Clipboard Write', 'List Monitors',
)
# Not a tool: the web's view of the PC's screen.
SCREEN = '__screen__'
# Not a tool: a video of the PC's screen while an agent works there
# (cognitrix/computer/run_video.py). Needs the apps power, like SCREEN.
SCREEN_VIDEO = '__screen_video__'
# Not a tool either: the person's own Settings › Memory reading what the coding
# agent CLIs on the PC keep about them (cognitrix/memory/harness_sources.py).
# Needs the files power; reads only those fixed places, never other files.
# 'list' gives names and sizes from file metadata; 'read' opens only the paths
# the person ticked. A new name (the first one, '__harness_memory__', read every
# file and ignored a selection), so a PC still on that build refuses instead
# of sending files nobody picked.
HARNESS_MEMORY = '__coding_agent_files__'

# The tools that run on a paired PC, and the power each one needs.
PC_TOOLS: dict[str, str] = {
    'Bash': COMMANDS,
    'Bash Output': COMMANDS,
    'Kill Shell': COMMANDS,
    'Read': FILES,
    'Write': FILES,
    'Edit': FILES,
    'Glob': FILES,
    'Grep': FILES,
    **{name: APPS for name in APP_TOOLS},
}
# Registered (snake case) names of the same tools, for adding them to a turn.
PC_TOOL_KEYS: dict[str, str] = {
    'bash': COMMANDS, 'bash_output': COMMANDS, 'kill_shell': COMMANDS,
    'read': FILES, 'write': FILES, 'edit': FILES, 'glob': FILES, 'grep': FILES,
    **{name.lower().replace(' ', '_'): APPS for name in APP_TOOLS},
    'show_screenshot': APPS,
}
# Seconds the server waits for a call's answer (Bash may run for 10 minutes).
CALL_TIMEOUT_S = {'Bash': 660.0}
DEFAULT_CALL_TIMEOUT_S = 900.0
MAX_RESULT_CHARS = 200_000


def tool_power(name: Any) -> str | None:
    """The power a tool needs on a paired PC, or None when it doesn't run there."""
    return PC_TOOLS.get(str(name or ''))


def new_token() -> str:
    return TOKEN_PREFIX + secrets.token_urlsafe(32)


def hash_token(token: str) -> str:
    return hashlib.sha256(str(token).encode('utf-8')).hexdigest()


def new_code() -> str:
    raw = ''.join(secrets.choice(CODE_ALPHABET) for _ in range(8))
    return f'{raw[:4]}-{raw[4:]}'


def normalize_code(code: Any) -> str:
    raw = ''.join(ch for ch in str(code or '').upper() if ch.isalnum())
    return f'{raw[:4]}-{raw[4:8]}' if len(raw) == 8 else ''


def clean_powers(value: Any) -> list[str]:
    items = value if isinstance(value, list | tuple | set) else []
    return [p for p in POWERS if p in {str(v) for v in items}]


def is_browser(device: Any) -> bool:
    """A linked browser, not a PC: no folders, no commands, never a chat's computer for files."""
    return str(getattr(device, 'client', '') or '') == BROWSER


def clean_folders(value: Any) -> list[dict[str, Any]]:
    """The folder list a PC reports: [{path, writable}] (shown on the web only;
    the PC enforces its own copy)."""
    out = []
    for item in (value if isinstance(value, list) else [])[:50]:
        if isinstance(item, str):
            item = {'path': item}
        if not isinstance(item, dict):
            continue
        path = str(item.get('path') or '').strip()[:1000]
        if path:
            out.append({'path': path, 'writable': bool(item.get('writable', True))})
    return out
