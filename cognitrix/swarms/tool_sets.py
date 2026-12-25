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

import contextvars
import re
from typing import Any

from cognitrix.app_control.guard import APP_CONTROL_DISPLAY_NAMES

worker_scope: contextvars.ContextVar[Scope | None] = contextvars.ContextVar('cognitrix_swarm_worker_scope',
                                                                             default=None)
"""The :class:`Scope` of the swarm worker whose turn runs now (None outside one)."""

# Tool names (lower case), by set.
BUNDLES: dict[str, frozenset[str]] = {
    'read': frozenset({'read', 'glob', 'grep'}),
    'web': frozenset({'search', 'tavily search', 'webfetch', 'http request', 'learn from website'}),
    'edit': frozenset({'edit', 'write', 'done with files'}),
    'code': frozenset({'bash', 'bash output', 'kill shell', 'run tests', 'sandbox changes', 'copy into sandbox',
                       'copy back from sandbox', 'switch computer for code', 'coding agent',
                       'edit', 'write', 'done with files', 'read', 'glob', 'grep'}),
    'computer': frozenset({'take screenshot', 'show screenshot', 'mouse click', 'mouse double click',
                           'mouse right click', 'mouse middle click', 'mouse move', 'mouse drag',
                           'mouse scroll', 'key press', 'hot key', 'text input',
                           'click element', 'set text', 'list windows', 'list monitors', 'look at window',
                           'click in window', 'move mouse in window', 'drag in window', 'mouse button in window',
                           'type in window', 'press key in window', 'key hold in window', 'scroll window',
                           'manage window', 'clipboard read', 'clipboard write', 'wait in window', 'upload file', 'open app',
                           'run page script', 'run action plan', 'do in window', 'show on screen',
                           'ask for sign in', 'ask to take over'}),
    'knowledge': frozenset({'search knowledge'}),
    'artifacts': frozenset({'publish artifact', 'read artifact', 'list artifacts', 'check artifact', 'share file'}),
    'media': frozenset({'generate image'}),
}
BUNDLES['browser'] = BUNDLES['computer']
BUNDLES['files'] = BUNDLES['read']

# Tools on demand and the tool-loading helpers: kept whenever the lead has them,
# so a small set still works the way the agent is used to.
ALWAYS = frozenset({'find tools', 'run code', 'request access', 'list mcp tools', 'run mcp tool', 'load skill'})

# Act in the person's name: never a worker's unless the lead names one.
PERSONAL = frozenset({'memory', 'follow up later', 'search chats', 'read chat', 'set theme', 'send email',
                      'notify me', 'offer help', 'schedule next check', 'update notes', 'read notes',
                      'publish brief', 'manage paired computers'})

# The lead's own swarm tools; a worker gets Swarm Team instead.
# Delegate too: helpers do their job themselves, so work never fans out
# more than one level from the person's assistant (tools/delegate.py).
# App self-control tools stay exclusively with the lead assistant.
LEAD_ONLY = frozenset({'spawn workers', 'swarm', 'delegate'}) | APP_CONTROL_DISPLAY_NAMES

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


def _normalize_name(value: Any) -> str:
    return re.sub(r'[\s\-_]+', ' ', str(value or '').strip()).lower()


def _name(tool: Any) -> str:
    return _normalize_name(getattr(tool, 'name', ''))


def _app_of(tool: Any) -> str:
    """The connected app (MCP server) a tool comes from, '' for built-in tools."""
    if str(getattr(tool, 'category', '') or '') not in ('mcp', 'mcp_dynamic'):
        return ''
    # mcp/tools.py keeps the live connection on the wrapper as ``_mcp_server``.
    for attr in ('_mcp_server', 'server_name', 'server', 'mcp_server'):
        value = getattr(tool, attr, None)
        if value:
            return str(value).strip().lower()
    return ''


# The generic connected-app tools: they reach every app the agent has, so a
# worker limited to some apps (or none) gets them only with its app scope set
# (see ``Scope.apps`` and tools/mcp.py ``allowed_apps``).
GENERIC_MCP = frozenset({'list mcp tools', 'run mcp tool'})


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


class Scope:
    """What a worker may use, beyond the tools it is handed: ``names`` (lower
    case) is every tool name it may be offered, the session's own additions
    included, or None for no limit; ``apps`` the connected apps it may reach
    through the generic app tools, or None for every app its agent has."""

    __slots__ = ('names', 'apps')

    def __init__(self, names: frozenset[str] | None, apps: tuple[str, ...] | None) -> None:
        self.names = names
        self.apps = apps

    def allows(self, name: str) -> bool:
        return self.names is None or _normalize_name(name) in self.names


def _wanted(wanted: list[str] | None, kind: str, may_edit: bool, temporary: bool) -> list[str]:
    wanted = check(wanted)
    if not wanted and temporary and kind in KIND_TOOLS:
        wanted = list(KIND_TOOLS[kind]) + (['code'] if may_edit and kind != 'code' else [])
    return wanted


def scope(wanted: list[str] | None, *, kind: str = '', may_edit: bool = False, temporary: bool = False,
          held: list[Any] | None = None) -> Scope:
    """The worker's :class:`Scope`. ``held`` is the tools it was handed (after
    :func:`select`): with a limited selection only those, the tool sets'
    names and the always-kept helpers may be offered to it."""
    wanted = _wanted(wanted, kind, may_edit, temporary)
    if not wanted or 'all' in wanted:
        return Scope(None, None)
    names: set[str] = set(ALWAYS)
    apps: list[str] = []
    for word in wanted:
        if word in BUNDLES:
            names |= BUNDLES[word]
        elif word.startswith('app:'):
            apps.append(word[4:].strip())
        else:
            names.add(_normalize_name(word))
    if not apps:
        names -= GENERIC_MCP
    names |= {_name(t) for t in held or []}
    names -= LEAD_ONLY
    return Scope(frozenset(names), tuple(apps))


def select(lead_tools: list[Any], wanted: list[str] | None, *, kind: str = '', may_edit: bool = False,
           temporary: bool = False) -> tuple[list[Any], list[str]]:
    """The worker's tools from ``lead_tools``, and the names asked for that
    the lead doesn't hold (so the lead can be told).

    ``wanted`` empty: a temporary worker gets its kind's sets; any other
    worker gets everything except personal tools. The
    generic app tools stay only when the selection names an app (or is
    everything), and then reach only the named apps (see :class:`Scope`)."""
    wanted = _wanted(wanted, kind, may_edit, temporary)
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
    held = {_name(t) for t in lead_tools}
    missing = sorted(n for n in explicit if n not in held and n not in ALWAYS)
    # A set the lead holds none of is worth saying too ("web": no web tools).
    missing += [f'{s} (you have none of these tools)' for s in sets
                if not ((BUNDLES[s] - ALWAYS) & held) and s not in ('edit', 'artifacts', 'media')]
    out = []
    for tool in lead_tools:
        name = _name(tool)
        if name in LEAD_ONLY:
            continue
        if name in PERSONAL and name not in names:
            continue
        if name in GENERIC_MCP and not everything and not apps:
            continue
        if everything or name in names or name in ALWAYS:
            out.append(tool)
            continue
        app = _app_of(tool)
        if app and (app in apps or any(app.startswith(a) or name.startswith(a) for a in apps)):
            out.append(tool)
    return out, missing


# How strict a per-tool level is (permissions.py TOOL_LEVELS).
_STRICT = {'allow': 0, 'auto': 1, 'ask': 2, 'told': 3, 'handoff': 4, 'deny': 5}
_AGENT_STRICT = {'allow': 0, 'auto': 1, 'ask': 2}


def under_lead(agent: Any, lead: Any) -> dict[str, Any]:
    """Changes that keep a saved agent working for ``lead`` within the lead's
    own access: tools the lead doesn't hold (or has set to never) are taken
    away, and where the lead's setting for a tool or its overall level is
    stricter, the worker gets the lead's. {} when nothing changes."""
    from cognitrix.safety.permissions import agent_level, stored_tool_permissions, tool_key, tool_level

    if agent is None or lead is None or str(getattr(agent, 'id', '')) == str(getattr(lead, 'id', '')):
        return {}
    lead_names = {tool_key(getattr(t, 'name', '')) for t in getattr(lead, 'tools', None) or []}
    tools = [t for t in getattr(agent, 'tools', None) or []
             if tool_key(getattr(t, 'name', '')) in lead_names
             and tool_level(lead, getattr(t, 'name', '')) != 'deny']
    update: dict[str, Any] = {}
    if len(tools) != len(getattr(agent, 'tools', None) or []):
        update['tools'] = tools
    perms = dict(stored_tool_permissions(agent))
    changed = False
    for tool in tools:
        name = str(getattr(tool, 'name', ''))
        theirs, mine = tool_level(lead, name), tool_level(agent, name)
        if _STRICT.get(theirs, 1) > _STRICT.get(mine, 1):
            perms = {k: v for k, v in perms.items() if tool_key(k) != tool_key(name)}
            perms[name] = theirs
            changed = True
    if changed:
        update['tool_permissions'] = perms
    if _AGENT_STRICT.get(agent_level(lead), 1) > _AGENT_STRICT.get(agent_level(agent), 1):
        update['permission_level'] = agent_level(lead)
    return update


def named_personal(wanted: list[str] | None) -> list[str]:
    """Personal tools the lead named for a worker (the chat keeps adding them)."""
    return [w for w in check(wanted) if w in PERSONAL]
