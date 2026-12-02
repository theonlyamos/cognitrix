"""One way to list and call a connection's tools, whatever is behind it.

A connection an agent uses (an ``MCPServerConfig``) is usually an MCP server.
Two kinds of tools aren't MCP, and callers shouldn't have to care:

- built-in tools added by an option on a connected app, such as "Send email"
  on Gmail (``cognitrix/mcp/native.py``), listed after the server's own;
- every tool of an app connected through Composio (``cognitrix/mcp/composio.py``);
- every tool of a "native" app with no MCP server at all, such as Outlook
  (``CatalogApp.native``, ``cognitrix/mcp/outlook.py``).

Some of a server's own tools belong to an option (``AppOption.tools``), such
as Google Calendar's create and update tools behind "Create and change
events". They stay hidden, and are refused, until the person turns the option
on and their sign-in covers its scopes; otherwise Google would only fail them.

``search`` ranks tools for a task, so an agent with many connected apps can
look up the few it needs instead of being handed every schema.
"""
from __future__ import annotations

import re
from typing import Any

from cognitrix.mcp import composio, native


async def _row(config: Any) -> Any | None:
    if not getattr(config, 'id', None):
        return None
    from cognitrix.models.mcp_server import MCPServer

    try:
        return await MCPServer.get(config.id)
    except Exception:
        return None


def _has_options(config: Any) -> bool:
    """Whether the connection may have built-in tools (``native.py``)."""
    from cognitrix.mcp import catalog

    app = catalog.get(getattr(config, 'catalog_id', None))
    auth = getattr(config, 'auth_type', None) or ''
    if app is None:
        return False
    if app.id in native.APP_TOOLS and auth in ('oauth', 'header'):
        return True
    return bool(app.options and auth == 'oauth')


def _locked(app: Any, row: Any) -> set[str]:
    """The server tools whose option isn't on (or isn't signed in for) yet."""
    from cognitrix.mcp import catalog

    gated = catalog.gated_tools(app)
    if not gated:
        return set()
    if row is None:
        return set(gated)
    unlocked = {o.id for o in catalog.chosen_options(app, row) if native.option_granted(row, o)}
    return {name for name, o in gated.items() if o.id not in unlocked}


def catalog_option(app: Any, tool_name: str) -> Any:
    from cognitrix.mcp import catalog

    return catalog.gated_tools(app)[tool_name]


def _app(config: Any) -> Any | None:
    from cognitrix.mcp import catalog

    return catalog.get(getattr(config, 'catalog_id', None))


class ToolsUnavailable(Exception):
    """The connection didn't answer when asked for its tools."""


async def list_tools(client: Any, config: Any, *, strict: bool = False) -> list[dict[str, Any]]:
    """Every tool of a ready connection: the server's own, then built-in ones.

    When the server can't be asked, the list is empty; with ``strict`` that
    raises ``ToolsUnavailable`` instead, for callers that show the difference
    between "no tools" and "couldn't find out".
    """
    if composio.is_app(config):
        row = await _row(config)
        if row is None:
            return []
        try:
            return await composio.list_tools(row)
        except composio.ComposioError:
            if strict:
                raise ToolsUnavailable(config.name)
            return []
    if native.is_native_app(config):
        row = await _row(config)
        if row is None:
            if strict:
                raise ToolsUnavailable(config.name)
            return []
        return [t.info() for t in native.tools_for(row)]
    found = await client.list_tools(config.key)
    if found is None and strict:
        raise ToolsUnavailable(config.name)
    tools = list(found or [])
    if _has_options(config):
        row = await _row(config)
        locked = _locked(_app(config), row)
        if locked:
            tools = [t for t in tools if t.get('name') not in locked]
        names = {t.get('name') for t in tools}
        tools.extend(t.info() for t in (native.tools_for(row) if row is not None else []) if t.name not in names)
    return tools


async def call_tool(client: Any, config: Any, tool_name: str, arguments: dict[str, Any]) -> Any:
    """Call a tool of a ready connection. Returns MCP content blocks or text."""
    if composio.is_app(config):
        row = await _row(config)
        if row is None:
            return f"'{config.name}' was removed."
        return await composio.call_tool(row, tool_name, arguments)
    app = _app(config)
    if native.is_native_app(config):
        row = await _row(config)
        if row is None:
            return f"'{config.name}' was removed."
        tool = native.find(row, tool_name)
        if tool is not None:
            return await native.call(row, tool, arguments)
        option = native.option_for_tool(app, tool_name)
        if option is not None:
            return (f'Error: {tool_name} needs "{option.label}" on this {app.name} connection. Ask the person to '
                    f'turn it on in Settings > Connected apps and reconnect {app.name}.')
        return f'Error: {app.name} has no tool named {tool_name}.'
    if _has_options(config) and tool_name in _locked(app, await _row(config)):
        option = catalog_option(app, tool_name)
        return (f'Error: {tool_name} needs "{option.label}" on this {app.name} connection. Ask the person to '
                f'turn it on in Settings > Connected apps and reconnect {app.name}.')
    if _has_options(config) and tool_name not in (client.tool_annotations.get(config.key) or {}):
        row = await _row(config)
        tool = native.find(row, tool_name) if row is not None else None
        if tool is not None:
            return await native.call(row, tool, arguments)
    result = await client.call_tool(config.key, tool_name, arguments)
    if getattr(config, 'catalog_id', None) == 'github' and getattr(config, 'id', None):
        # Lets watched pull requests tell the agent's own comments apart.
        try:
            from cognitrix.tasks import pr_watch

            hints = (client.tool_annotations.get(config.key) or {}).get(tool_name)
            await pr_watch.record_agent_write(str(config.id), tool_name, hints, result)
        except Exception:
            pass
    return result


async def annotations(client: Any, config: Any, tool_name: str) -> dict[str, Any] | None:
    """A tool's hints (read-only, destructive), or None when it isn't known yet."""
    if composio.is_app(config):
        row = await _row(config)
        try:
            tools = await composio.list_tools(row) if row is not None else []
        except composio.ComposioError:
            tools = []
        return next((t.get('annotations') for t in tools if t.get('name') == tool_name), None)
    if native.is_native_app(config):
        row = await _row(config)
        tool = native.find(row, tool_name) if row is not None else None
        return dict(tool.annotations) if tool is not None else None
    known = (client.tool_annotations.get(config.key) or {}).get(tool_name)
    if known is not None or not _has_options(config):
        return known
    row = await _row(config)
    tool = native.find(row, tool_name) if row is not None else None
    return dict(tool.annotations) if tool is not None else None


# --- search -------------------------------------------------------------------

_WORD = re.compile(r'[a-z0-9]+')
_STOP = frozenset({'a', 'an', 'the', 'to', 'of', 'in', 'on', 'for', 'and', 'or', 'my', 'me', 'with', 'from', 'by'})


def _words(text: str) -> list[str]:
    # camelCase and snake_case names split into their words.
    spaced = re.sub(r'([a-z0-9])([A-Z])', r'\1 \2', str(text or ''))
    return [w for w in _WORD.findall(spaced.lower()) if w not in _STOP]


def _stem(word: str) -> str:
    for ending in ('ing', 'es', 's', 'ed'):
        if len(word) > len(ending) + 2 and word.endswith(ending):
            return word[: -len(ending)]
    return word


def score(query: str, server: str, tool: dict[str, Any]) -> float:
    """How well a tool fits a search. 0 means no match."""
    name = str(tool.get('name') or '')
    wanted = {_stem(w) for w in _words(query)}
    if not wanted:
        return 0.0
    if query.strip().lower() in (name.lower(), f'{server}.{name}'.lower()):
        return 100.0
    in_name = {_stem(w) for w in _words(name)}
    in_server = {_stem(w) for w in _words(server)}
    in_text = {_stem(w) for w in _words(str(tool.get('description') or '')[:600])}
    title = str((tool.get('annotations') or {}).get('title') or '')
    in_name |= {_stem(w) for w in _words(title)}
    total = 0.0
    for word in wanted:
        if word in in_name:
            total += 3.0
        elif word in in_server:
            total += 2.0
        elif word in in_text:
            total += 1.0
        elif any(word in other or other in word for other in in_name if len(other) > 3 and len(word) > 3):
            total += 1.5
    return total / len(wanted)


def search(query: str, tools_by_server: dict[str, list[dict[str, Any]]], limit: int = 8) -> list[tuple[str, dict[str, Any]]]:
    """The best matching (server name, tool) pairs for a task, best first."""
    ranked: list[tuple[float, str, dict[str, Any]]] = []
    for server, tools in tools_by_server.items():
        for tool in tools:
            points = score(query, server, tool)
            if points > 0:
                ranked.append((points, server, tool))
    ranked.sort(key=lambda item: (-item[0], item[1], str(item[2].get('name') or '')))
    return [(server, tool) for _points, server, tool in ranked[:limit]]
