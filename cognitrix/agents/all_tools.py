"""Every tool in the app, kept current, for agents that should have them all.

An agent with ``all_tools`` (the person's main assistant by default) doesn't
keep a frozen copy of the tool list: :func:`resolve_tools` works it out again
each time the agent is loaded, so a tool added in a later release reaches it
with no migration. Its owner's connected apps and MCP servers count too
(:func:`cognitrix.mcp.registry.agent_servers`).

What still applies: tools the person set to "never" on the agent are hidden
and refused as before (``tool_permissions``), and the approval policy asks for
risky calls as it always did. With tools on demand (the default) the model
sees only the core tools up front and loads the rest with Find Tools, so a
long list costs nothing per turn.
"""
from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger('cognitrix.log')

# Tools that only work in one kind of run, which adds them itself: Publish
# Brief belongs to morning-brief runs (tasks/orchestrator.py).
LEFT_OUT = frozenset({'publish brief'})


def _key(name: Any) -> str:
    return str(name or '').strip().lower().replace('_', ' ')


def every_tool() -> list[Any]:
    """Every registered tool an all-tools agent gets, sorted by name.

    Sorted so the tool list (and with it the provider's prompt cache) only
    changes when a tool is added or removed.
    """
    from cognitrix.tools.base import ToolManager

    tools = [t for t in ToolManager.list_all_tools() if _key(t.name) not in LEFT_OUT]
    return sorted(tools, key=lambda t: _key(t.name))


def _is_app_tool(tool: Any) -> bool:
    from cognitrix.models.agent import MCPTool

    return isinstance(tool, MCPTool) or str(getattr(tool, 'category', '') or '').startswith('mcp')


def resolve_tools(current: list[Any] | None) -> list[Any]:
    """The tool list of an all-tools agent: every registered tool, plus the
    connected-app (MCP) tools in ``current``, which are added at run time and
    aren't in the registry. Stored built-in tools that no longer exist drop out."""
    try:
        everything = every_tool()
    except Exception:
        logger.exception('Could not list every tool; keeping the agent\'s own list')
        return list(current or [])
    known = {_key(t.name) for t in everything}
    extra = [t for t in current or []
             if _key(getattr(t, 'name', '')) not in known and _is_app_tool(t)]
    return [*everything, *extra]


# ---------------------------------------------------------------------------
# The person's main assistant: every tool and, on the desktop app, home
# ---------------------------------------------------------------------------

def on_desktop() -> bool:
    """The desktop app runs on the person's own computer, so its home folder is theirs."""
    import os

    return os.environ.get('COGNITRIX_DESKTOP') == '1'


def home_folders() -> list[dict[str, Any]] | None:
    """The main assistant's default folders on the desktop app: the home folder,
    read and write, as the primary folder. None where home isn't the person's
    (a web server, whose home every user would share).

    Places inside home that hold keys and sign-ins (.ssh, .aws, browser
    profiles, the app's own data folder, ...) stay blocked: see
    ``common/folders.py`` ``blocked_paths``.
    """
    if not on_desktop():
        return None
    from pathlib import Path

    from cognitrix.common.folders import FolderError, folders_to_dicts, normalize_folders

    try:
        home = Path.home().resolve()
        return folders_to_dicts(normalize_folders([
            {'path': str(home), 'access': 'write', 'name': 'Home', 'primary': True}]))
    except (FolderError, OSError, RuntimeError):
        logger.warning('Could not give the main assistant the home folder', exc_info=True)
        return None


def apply_main_defaults(agent: Any) -> bool:
    """Give ``agent`` (a main assistant) every tool and, on the desktop app, the
    home folder with code running on this computer. Only settings never
    decided change: ``all_tools`` None and ``folders`` None. Returns whether
    anything changed."""
    changed = False
    if getattr(agent, 'all_tools', None) is None:
        agent.all_tools = True
        agent.tools = resolve_tools(agent.tools)
        changed = True
        if getattr(agent, 'folders', None) is None:
            home = home_folders()
            if home:
                agent.folders = home
                # Home is on this computer, so the assistant's shell and file
                # tools work here, not in the sandboxed computer. Helpers keep
                # the sandbox unless it shares a folder with them.
                agent.code_on_my_computer = True
                agent.run_in_sandbox = False
    return changed


_ONCE_FILE = 'main_assistant_setup.json'


def _once_path():
    from cognitrix.config import settings

    return settings.workdir / _ONCE_FILE


def _once_done() -> dict[str, list[str]]:
    import json

    try:
        data = json.loads(_once_path().read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}
    return {k: [str(v) for v in vals] for k, vals in data.items() if isinstance(vals, list)} \
        if isinstance(data, dict) else {}


def _once_save(done: dict[str, list[str]]) -> None:
    import json

    try:
        path = _once_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(done, indent=2, sort_keys=True), encoding='utf-8')
    except OSError:
        logger.warning('Could not record the main assistant setup', exc_info=True)


async def _notify(owner: str, title: str, body: str, link: str) -> None:
    try:
        from cognitrix.tasks.automation import create_notification

        await create_notification(owner, title, body, link=link, proactive=True)
    except Exception:
        logger.debug('Could not send the main assistant note', exc_info=True)


async def _mark_first_main(owner: str) -> None:
    """Once per person set up before the first sign-in marked a main assistant:
    mark the agent that is clearly theirs, or ask them to pick one."""
    from cognitrix.assistant.setup import first_main, mark_main

    agent = await first_main(owner)
    if agent is not None:
        await mark_main(agent, owner)
        await _notify(
            owner, f'{agent.name} is now your main assistant',
            'It has every tool in the app and hands bigger jobs to your other agents. '
            "Pick another one on that agent's Check-ins tab.", f'/agents/{agent.id}')
    else:
        await _notify(
            owner, 'Pick your main assistant',
            "Your main assistant gets every tool in the app and leads your other agents. Open the agent you "
            "talk to most and turn on \"This is my main assistant\" on its Check-ins tab.", '/agents')


async def _offer_eager(owner: str, agent: Any) -> None:
    """Once per person on the Balanced default: offer the Eager level that new setups start on."""
    from cognitrix.assistant import proactivity

    settings = await proactivity.get_settings(owner)
    if settings.level != 'balanced':
        return
    await _notify(
        owner, f'Let {agent.name} take more initiative?',
        'New setups now start on Eager: it checks in more often and does more safe work on its own, with '
        'a higher daily limit. Switch in Settings, Assistant if you want that too.', '/settings/assistant')


async def upgrade_main_assistants() -> int:
    """At startup: every person's main assistant gets every tool (and home on
    the desktop app) once. A choice the person made later is kept, because
    only never-decided settings change. Only a marked main assistant counts
    (never a guess); people set up before the first sign-in marked one get it
    marked once, here. Returns how many changed."""
    from cognitrix.assistant.setup import marked_main_assistant
    from cognitrix.models.agent import Agent

    owners = {str(a.owner_id) for a in await Agent.all() or []
              if getattr(a, 'owner_id', None) and not getattr(a, 'is_sub_agent', False)}
    done = _once_done()
    before = {k: list(v) for k, v in done.items()}
    changed = 0
    for owner in sorted(owners):
        try:
            agent = await marked_main_assistant(owner)
            if agent is None and owner not in done.get('marked', []):
                done.setdefault('marked', []).append(owner)
                await _mark_first_main(owner)
                agent = await marked_main_assistant(owner)
            if agent is None:
                continue
            done.setdefault('marked', [])
            if owner not in done['marked']:
                done['marked'].append(owner)
            if apply_main_defaults(agent):
                await agent.save()
                changed += 1
            from cognitrix.assistant.setup import let_checkins_act

            await let_checkins_act(agent)
            if owner not in done.get('eager_offer', []):
                done.setdefault('eager_offer', []).append(owner)
                await _offer_eager(owner, agent)
        except Exception:
            logger.exception('Could not update the main assistant of %s', owner)
    if done != before:
        _once_save(done)
    if changed:
        logger.info('Gave %s main assistant(s) every tool', changed)
    return changed
