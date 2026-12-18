"""
MCP tool wrapper creation and dynamic tool management.
Handles creation of Tool wrappers for MCP server tools and agent integration.
"""

import logging
import re
from typing import Any

from cognitrix.tools.base import Tool
from cognitrix.tools.tool import tool

logger = logging.getLogger('cognitrix.log')

# Store dynamically created MCP tools
_dynamic_mcp_tools: dict[str, Tool] = {}

# JSON-schema type -> the Python type-name string Tool.to_dict_format expects.
_JSON_TO_PYNAME = {
    'string': 'str', 'integer': 'int', 'number': 'float',
    'boolean': 'bool', 'array': 'list', 'object': 'dict',
}

# Provider tool names must be [A-Za-z0-9_-]; sanitize server/tool names that
# come from an external MCP server before using them in a tool name.
_NAME_SANITIZE = re.compile(r'[^A-Za-z0-9_-]')


def wrapper_name(server_name: str, tool_name: str) -> str:
    """The name an MCP tool has inside Cognitrix (and in permission settings)."""
    return _NAME_SANITIZE.sub('_', f"{server_name}_{tool_name}")


def create_mcp_tool_wrapper(
    server_name: str, tool_info: dict[str, Any], connection_key: str | None = None,
    time_limit: float | None = None,
) -> Tool:
    """Create a Tool wrapper for an MCP server tool.

    The wrapper's advertised schema is taken from the server's input_schema so
    the model sees the real parameter names (the old version advertised a single
    catch-all `kwargs` param, making argument-taking MCP tools uncallable).

    ``server_name`` is the name people see (and goes into the tool name);
    ``connection_key`` is the live connection to call (a database server's id).
    Only tools that delete, send something out, or whose effect can't be
    told from their name and annotations ask before running.
    """
    from cognitrix.safety.destructive_ops import RiskLevel, mcp_tool_risk

    connection_key = connection_key or server_name
    annotations = tool_info.get('annotations')
    tool_name = str(tool_info.get('name', 'unknown'))
    description = str(tool_info.get('description', 'No description available'))
    input_schema = tool_info.get('input_schema')
    if not isinstance(input_schema, dict):
        input_schema = {}

    unique_name = wrapper_name(server_name, tool_name)

    properties = input_schema.get('properties')
    if not isinstance(properties, dict):
        properties = {}
    required = input_schema.get('required')
    if not isinstance(required, list):
        required = []

    async def mcp_tool_wrapper(**kwargs):
        """Dynamically generated wrapper for MCP tool"""
        try:
            from cognitrix.mcp.client import get_dynamic_client
            from cognitrix.mcp.registry import prepare_key
            problem = await prepare_key(connection_key)
            if problem:
                return problem
            client = await get_dynamic_client()

            # Filter out None values for optional parameters
            filtered_args = {k: v for k, v in kwargs.items() if v is not None}

            result = await _call(client, connection_key, tool_name, filtered_args)
            from cognitrix.mcp import app_views
            view = await app_views.after_tool_call(connection_key, server_name, tool_name, filtered_args, result)
            text = _result_text(result)
            if view is None:
                return text
            from cognitrix.tools.utils import EntityRef, ToolOutcome
            return ToolOutcome.success(
                f'{app_views.shown_note(view)}\n\n{text}',
                entities=[EntityRef(type='app_view', id=str(view.id), name=view.title or server_name)],
            )

        except Exception as e:
            return f"Error calling MCP tool '{tool_name}': {e}"

    # Docstring carries per-param descriptions (:param) so to_dict_format picks
    # them up; the flat parameters/required below fix the advertised schema.
    doc_lines = [description, ""]
    for pname, pinfo in properties.items():
        pdesc = pinfo.get('description', '') if isinstance(pinfo, dict) else ''
        if pdesc:
            doc_lines.append(f":param {pname}: {pdesc}")
    mcp_tool_wrapper.__name__ = unique_name
    mcp_tool_wrapper.__doc__ = "\n".join(doc_lines)

    wrapped_tool = tool(category="mcp_dynamic", name=unique_name)(mcp_tool_wrapper)
    # The generic decorator derives a human-readable title from the Python
    # function name. MCP capabilities use the canonical server_tool identifier
    # as an authority boundary, so retain that exact sanitized name instead.
    wrapped_tool.name = unique_name
    # Override the (kwargs-only) introspected schema with the server's real one.
    wrapped_tool.parameters = {
        pname: _JSON_TO_PYNAME.get((pinfo or {}).get('type', 'string'), 'str')
        if isinstance(pinfo, dict) else 'str'
        for pname, pinfo in properties.items()
    }
    wrapped_tool.required_params = [r for r in required if r in properties]
    if mcp_tool_risk(tool_name, annotations).risk_level != RiskLevel.LOW:
        wrapped_tool.approval_mode = 'always'
    # Calls to one server in a batch run in order (a browser can't fill
    # two fields at once); see AgentManager.call_tools.
    object.__setattr__(wrapped_tool, '_mcp_server', connection_key)
    # The server's own tool time limit, if it has one, for the caller's outer
    # limit (the connection may not be open yet when that is worked out).
    object.__setattr__(wrapped_tool, '_mcp_time_limit', float(time_limit) if time_limit else None)

    return wrapped_tool

def _result_text(result: Any) -> str:
    """MCP content blocks as the text an agent reads."""
    if not result:
        return "Tool call completed with no result"
    if isinstance(result, str):
        return result
    # Text blocks go in as text; image blocks (e.g. a browser
    # screenshot) are shown to the model as images, not base64 text.
    from cognitrix.tools import misc as _misc
    parts = []
    for block in result:
        if getattr(block, 'type', None) == 'image' and getattr(block, 'data', None):
            shown = _misc.queue_image(
                f"data:{getattr(block, 'mime_type', None) or 'image/png'};base64,{block.data}"
            )
            parts.append('[Image attached as the next message]' if shown
                         else '[Image returned; this chat cannot show images]')
        elif getattr(block, 'text', None) is not None:
            parts.append(block.text)
        else:
            parts.append(str(block)[:2000])
    return '\n'.join(parts)


async def _call(client: Any, connection_key: str, tool_name: str, arguments: dict[str, Any]) -> Any:
    """Call a tool by connection key; built-in and Composio tools aren't MCP calls."""
    from cognitrix.mcp import apps
    from cognitrix.mcp.registry import config_from_row
    from cognitrix.models.mcp_server import MCPServer

    try:
        row = await MCPServer.get(connection_key)
    except Exception:
        row = None
    if row is None:
        return await client.call_tool(connection_key, tool_name, arguments)
    return await apps.call_tool(client, config_from_row(row), tool_name, arguments)


def _sign_in_tool(server_name: str, message: str) -> Tool:
    """Stand-in for an app whose sign-in has to be renewed."""
    unique_name = _NAME_SANITIZE.sub('_', f"{server_name}_sign_in_needed")

    async def sign_in_needed():
        return message

    sign_in_needed.__name__ = unique_name
    sign_in_needed.__doc__ = (
        f"{server_name} is connected to this agent, but it has to be signed in again before its tools work. "
        f"Call this when you need {server_name}; it tells the person how to reconnect."
    )
    wrapped = tool(category="mcp_dynamic", name=unique_name)(sign_in_needed)
    wrapped.name = unique_name
    wrapped.parameters = {}
    wrapped.required_params = []
    wrapped.approval_mode = 'assigned_only'  # only explains; never needs approval
    return wrapped


async def sync_mcp_tools_for_agent(agent) -> list[Tool]:
    """Build tool wrappers for the servers this agent may use.

    Only the agent's own ``mcp_servers`` count (shared ones, or its owner's),
    never every server that happens to be connected in this process.
    """
    new_tools = []

    try:
        from cognitrix.mcp.client import get_dynamic_client
        from cognitrix.mcp.registry import SIGN_IN_NEEDED, agent_servers, prepare
        client = await get_dynamic_client()

        for config in await agent_servers(agent):
            try:
                problem = await prepare(client, config)
                if problem:
                    if problem.startswith(SIGN_IN_NEEDED):
                        # Keep the app visible to the agent, so it can tell
                        # the person to reconnect instead of acting as if the
                        # app doesn't exist.
                        new_tools.append(_sign_in_tool(config.name, problem))
                    continue
                from cognitrix.mcp import apps
                tools_list = await apps.list_tools(client, config)
                if not tools_list:
                    continue

                from cognitrix.mcp.app_views import model_visible
                for tool_info in tools_list:
                    if not model_visible(tool_info):
                        continue
                    tool_wrapper = create_mcp_tool_wrapper(config.name, tool_info, config.key, config.tool_timeout)
                    _dynamic_mcp_tools[tool_wrapper.name] = tool_wrapper
                    new_tools.append(tool_wrapper)

            except Exception as e:
                logger.error(f"Error syncing tools from server {config.name}: {e}")

    except Exception as e:
        logger.error(f"Error syncing MCP tools: {e}")

    return new_tools

async def refresh_agent_mcp_tools(agent) -> str:
    """Refresh an agent's MCP tools by syncing with connected servers"""
    try:
        # Remove existing dynamic MCP tools from agent
        agent.tools = [tool for tool in agent.tools if not (hasattr(tool, 'category') and tool.category == 'mcp_dynamic')]

        # Add new dynamic tools
        new_tools = await sync_mcp_tools_for_agent(agent)
        agent.tools.extend(new_tools)

        # Save agent if it has a save method
        if hasattr(agent, 'save'):
            await agent.save()

        return f"Refreshed {len(new_tools)} MCP tools for agent '{agent.name}'"

    except Exception as e:
        return f"Error refreshing MCP tools: {e}"

async def auto_sync_mcp_tools_on_connect(server_name: str):
    """Auto-sync MCP tools when a server connects (internal helper)"""
    try:
        # This would be called after successful connection
        # For now, we'll implement the enhanced connection function below
        pass
    except Exception as e:
        logger.error(f"Error auto-syncing tools for server {server_name}: {e}")

def get_dynamic_mcp_tools() -> dict[str, Tool]:
    """Get all registered dynamic MCP tools"""
    return _dynamic_mcp_tools.copy()

def clear_dynamic_mcp_tools():
    """Clear all dynamic MCP tools"""
    global _dynamic_mcp_tools
    _dynamic_mcp_tools.clear()

def remove_server_tools(server_name: str, display_name: str | None = None) -> int:
    """Remove all dynamic MCP tools belonging to a server (by connection key or name prefix)."""
    global _dynamic_mcp_tools
    prefixes = {f"{server_name}_", f"{_NAME_SANITIZE.sub('_', server_name)}_"}
    if display_name:
        prefixes.add(f"{display_name}_")
        prefixes.add(f"{_NAME_SANITIZE.sub('_', display_name)}_")
    prefix_tuple = tuple(prefixes)
    to_remove = []
    for name, wrapped in _dynamic_mcp_tools.items():
        owner = getattr(wrapped, '_mcp_server', None)
        if owner is not None:
            if owner == server_name:
                to_remove.append(name)
        elif name.startswith(prefix_tuple):
            to_remove.append(name)
    for name in to_remove:
        del _dynamic_mcp_tools[name]
    logger.debug(f"Removed {len(to_remove)} tools from server {server_name}")
    return len(to_remove)
