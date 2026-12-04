"""Terminals: a real shell in the app, opened next to a chat.

A person opens a terminal in the drawer under a chat (Ctrl+J). It runs where
the chat works and starts in one of its folders:

- ``this_pc``: the person's own computer, only in the desktop app and only
  from the app's own window on that PC (never a shared web server's shell,
  the same rule as the Bash tool).
- ``sandbox``: the person's sandboxed computer (``docker exec`` into it).
- ``pc:<id>``: one of the person's paired PCs, over the PC's existing
  connection, when its owner switched Terminal on there (a power of its
  own: the shell starts in a shared folder but isn't kept in it).

The engine owns every shell (``pty.py`` locally, ``places.py`` picks where)
and keeps their recent output, so the drawer can close, the chat can change
and the page can reload without losing a running shell. The browser talks to
a shell over ``WS /terminals/socket`` with a one-use ticket.

Commands agents run in the background show up too, as read-only "live" tabs
(``jobs.py``).
"""
from __future__ import annotations

THIS_PC = 'this_pc'
SANDBOX = 'sandbox'
PC_PREFIX = 'pc:'

# What a terminal keeps of its recent output, for whoever opens it next.
SCROLLBACK_CHARS = 256_000
# Open terminals one person may have at once (each is a running shell).
MAX_PER_PERSON = 16
# A terminal nobody has looked at for this long is closed.
IDLE_CLOSE_S = 24 * 3600
TICKET_TTL_S = 60
# Output waiting for one slow reader (a browser, or a PC's link to the server)
# at most; past this it is dropped and the reader catches up from the scrollback.
OUTBOX_CHARS = 1_000_000
DEFAULT_COLS = 100
DEFAULT_ROWS = 28
# One write from the browser (a paste) at most this long.
MAX_INPUT_CHARS = 64_000

# Terminal messages on a paired PC's connection (cognitrix/computer/paired).
# Server -> PC: term_open {id, cwd, cols, rows}, term_input {id, data},
# term_resize {id, cols, rows}, term_close {id}.
# PC -> server: term_opened {id, ok, error?, cwd?, shell?}, term_data {id, data},
# term_exit {id, code}.
PC_MESSAGES = ('term_opened', 'term_data', 'term_exit')
