"""Which tools a swarm worker gets.

A lead can give a worker a small set of tools ("web", "read", "code"...) or
exact tool names. Every tool a worker gets is one its lead holds: the person
chose each agent's tools and permission levels, and a lead handing its
helpers tools it doesn't have would step around that choice. A lead that
needs more asks with Request Access, and what the person allows reaches its
workers too.

Personal tools (Memory, Follow Up Later, Search Chats...) act in the person's
name and stay with the agent the person talks to: no worker gets them unless
the lead names one.
"""
from __future__ import annotations

from typing import Any

# Tool names (lower case), by set.
BUNDLES: dict[str, frozenset[str]] = {
    'read': frozenset({'read', 'glob', 'grep'}),
    'web': frozenset({'search', 'tavily search', 'webfetch', 'http request', 'learn from website'}),
    'edit': frozenset({'edit', 'write', 'done with files'}),
    'code': frozenset({'bash', 'bash output', 'kill shell', 'run tests', 'sandbox changes', 'copy into sandbox',
                       'copy back from sandbox', 'switch computer for code', 'coding agent',
                       'edit', 'write', 'done with files', 'read', 'glob', 'grep'}),
    'computer': frozenset({'take screenshot', 'show screenshot', 'mouse click', 'mouse double click',
                           'mouse right click', 'mouse scroll', 'key press', 'hot key', 'text input',
                           'click element', 'set text', 'list windows', 'look at window', 'click in window',
                           'type in window', 'press key in window', 'scroll window', 'open app',
                           'run page script', 'ask for sign in', 'ask to take over'}),
    'knowledge': frozenset({'search knowledge'}),
    'artifacts': frozenset({'publish artifact', 'read artifact', 'list artifacts', 'check artifact', 'share file'}),
    'media': frozenset({'generate image'}),
}
BUNDLES['browser'] = BUNDLES['computer']
BUNDLES['files'] = BUNDLES['read']

# Tools on demand and the tool-loading helpers: kept whenever the lead has them,
# so a small set still works the way the agent is used to.
ALWAYS = frozenset({'find tools', 'run code', 'request access', 'list mcp tools', 'run mcp tool'})

# Act in the person's name: never a worker's unless the lead names one.
PERSONAL = frozenset({'memory', 'follow up later', 'search chats', 'read chat', 'set theme', 'send email',
                      'notify me', 'offer help', 'schedule next check', 'update notes', 'read notes',
                      'publish brief', 'manage paired computers'})

# The lead's own swarm tools; a worker gets Swarm Team instead.
LEAD_ONLY = frozenset({'spawn workers', 'swarm'})

# What each kind of job gets when the lead names no tools.
KIND_TOOLS: dict[str, tuple[str, ...]] = {
    'research': ('read', 'web', 'knowledge'),
    'extract': ('read', 'web', 'knowledge'),
    'code': ('read', 'code'),
    'review': ('read', 'web', 'knowledge'),
    'write': ('read', 'web', 'knowledge', 'artifacts'),
    'vision': ('read', 'web', 'computer'),
    'reason': ('read', 'web', 'knowledge'),
}


def _name(tool: Any) -> str:
    return str(getattr(tool, 'name', '') or '').strip().lower()


def _app_of(tool: Any) -> str:
    """The connected app (MCP server) a tool comes from, '' for built-in tools."""
    if str(getattr(tool, 'category', '') or '') not in ('mcp', 'mcp_dynamic'):
        return ''
    for attr in ('server_name', 'server', 'mcp_server'):
        value = getattr(tool, attr, None)
        if value:
            return str(value).strip().lower()
    return ''


def check(wanted: list[str] | None) -> list[str]:
    """The lead's ``tools`` argument, cleaned. Raises ValueError on a word
    that is neither a set nor plausibly a tool name."""
    out: list[str] = []
    for item in wanted or []:
        word = str(item or '').strip().lower()
        if not word:
            continue
        if len(word) > 80:
            raise ValueError(f'"{word[:40]}…" is not a tool set or tool name.')
        if word not in out:
            out.append(word)
    return out


def select(lead_tools: list[Any], wanted: list[str] | None, *, kind: str = '', may_edit: bool = False,
           temporary: bool = False) -> tuple[list[Any], list[str]]:
    """The worker's tools from ``lead_tools``, and the names asked for that
    the lead doesn't hold (so the lead can be told).

    ``wanted`` empty: a temporary worker gets its kind's sets; any other
    worker gets everything except personal tools. Workers that may not edit
    lose edit tools even when asked for (they would be refused anyway)."""
    wanted = check(wanted)
    if not wanted and temporary and kind in KIND_TOOLS:
        wanted = list(KIND_TOOLS[kind]) + (['code'] if may_edit and kind != 'code' else [])
    everything = not wanted or 'all' in wanted
    names: set[str] = set()
    apps: set[str] = set()
    explicit: set[str] = set()
    sets: list[str] = []
    for word in wanted:
        if word in BUNDLES:
            names |= BUNDLES[word]
            sets.append(word)
        elif word.startswith('app:'):
            apps.add(word[4:].strip())
        elif word != 'all':
            names.add(word)
            explicit.add(word)
    if not may_edit:
        names -= BUNDLES['edit'] - {'done with files'}
    held = {_name(t) for t in lead_tools}
    missing = sorted(n for n in explicit if n not in held and n not in ALWAYS)
    # A set the lead holds none of is worth saying too ("web": no web tools).
    missing += [f'{s} (you have none of these tools)' for s in sets
                if not ((BUNDLES[s] - ALWAYS) & held) and s not in ('edit',)]
    out = []
    for tool in lead_tools:
        name = _name(tool)
        if name in LEAD_ONLY:
            continue
        if name in PERSONAL and name not in names:
            continue
        if everything or name in names or name in ALWAYS:
            out.append(tool)
            continue
        app = _app_of(tool)
        if app and (app in apps or any(app.startswith(a) or name.startswith(a) for a in apps)):
            out.append(tool)
    return out, missing


def named_personal(wanted: list[str] | None) -> list[str]:
    """Personal tools the lead named for a worker (the chat keeps adding them)."""
    return [w for w in check(wanted) if w in PERSONAL]
