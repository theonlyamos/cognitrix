"""Agents making and looking after other agents: Create Agent, Update Agent, Delete Agent.

The main assistant builds its own team (agents/all_tools.py, tools/delegate.py):
when the same kind of job keeps coming back and no saved agent fits, it makes
one. What it makes is an ordinary agent the person sees on the Agents page,
owned by the person, not a hidden sub-agent.

No escalation, the same rule as Call Agent sharing and swarm workers: a new
agent only gets tools its creator holds, a permission level no looser than
the creator's, and default folders the creator can use in this chat.
"""
from __future__ import annotations

import logging
from typing import Any

from cognitrix.swarms.tool_sets import BUNDLES
from cognitrix.tools.tool import tool
from cognitrix.tools.utils import ToolOutcome, current_execution_context

logger = logging.getLogger('cognitrix.log')

MAX_NAME = 60
MAX_DESCRIPTION = 300
MAX_INSTRUCTIONS = 20_000
# Looser to stricter: a new agent's level may not come before its creator's.
_LEVEL_ORDER = ('allow', 'auto', 'ask')


def _key(value: Any) -> str:
    return str(value or '').strip().lower().replace('_', ' ')


def _refusal(ctx: Any) -> str:
    """Why this turn may not make or change agents at all, or ''. Agents are
    the person's own setup, so only their own turns in the app touch them:
    not an API key's, and not a turn someone else started (a chat app, email,
    a shared chat, a public link)."""
    if getattr(ctx, 'restricted', False):
        return "Agents can't be made or changed with an API key. The person can do it on the Agents page."
    try:
        from cognitrix.safety.caller_limits import of_turn

        if of_turn(ctx):
            return ("Agents can only be made or changed from the person's own chats in the Cognitrix app or "
                    'website, not from a chat app, email, a shared chat or a public link.')
    except Exception:  # noqa: BLE001 - no caller limit known: the person's own turn
        pass
    if not getattr(ctx, 'user_id', None):
        return 'Making or changing agents needs a signed-in person who owns them.'
    return ''


def _level(creator: Any, wanted: str) -> str:
    own = str(getattr(creator, 'permission_level', None) or 'auto').lower() if creator is not None else 'auto'
    own = own if own in _LEVEL_ORDER else 'auto'
    wanted = str(wanted or '').strip().lower() or own
    if wanted not in _LEVEL_ORDER:
        raise ValueError(f'permission_level must be one of {", ".join(_LEVEL_ORDER)}')
    return wanted if _LEVEL_ORDER.index(wanted) >= _LEVEL_ORDER.index(own) else own


def _pick_tools(creator: Any, wanted: list[str] | str | None) -> tuple[list[Any], list[str]]:
    """Tools for the new agent from the creator's own (sets or names), and the names it lacks."""
    from cognitrix.swarms.tool_sets import check, select
    if isinstance(wanted, str):
        wanted = [w for w in wanted.replace(',', ' ').split() if w]
    words = check(wanted) or ['read', 'web']
    # No known creator: nothing to hand on (never every tool).
    from cognitrix.safety.permissions import tool_level

    # Tools the creator has set to never are not its to hand on.
    held = [t for t in (getattr(creator, 'tools', None) or [])
            if tool_level(creator, getattr(t, 'name', '')) != 'deny'] if creator is not None else []
    may_edit = any(w in ('edit', 'code', 'all') for w in words)
    tools, missing = select(held, words, may_edit=may_edit)
    # select() keeps the creator's always-kept helpers; a set name the creator
    # has no tool of is reported, not silently dropped.
    return tools, missing


def _carry_limits(creator: Any, tools: list[Any], current: dict[str, str] | None = None) -> dict[str, str]:
    """Per-tool settings for an agent given ``tools`` by ``creator``: where the
    creator's own setting for a tool is stricter (ask first, told, hand to the
    person), the agent gets the creator's, as swarm workers do."""
    from cognitrix.safety.permissions import tool_key, tool_level
    from cognitrix.swarms.tool_sets import _STRICT

    perms = dict(current or {})
    if creator is None:
        return perms
    for given in tools:
        name = str(getattr(given, 'name', '') or '')
        theirs = tool_level(creator, name)
        mine = next((lvl for key, lvl in perms.items() if tool_key(key) == tool_key(name)), 'auto')
        if _STRICT.get(theirs, 1) > _STRICT.get(mine, 1):
            perms = {k: v for k, v in perms.items() if tool_key(k) != tool_key(name)}
            perms[name] = theirs
    return perms


async def _app_servers(creator: Any, wanted: list[str] | str | None) -> list[str]:
    """Connection ids for the "app:<name>" words in ``wanted``, from the
    connections the creator itself may use (every one for "all")."""
    from cognitrix.mcp import registry
    from cognitrix.swarms.tool_sets import check

    if isinstance(wanted, str):
        wanted = [w for w in wanted.replace(',', ' ').split() if w]
    words = check(wanted)
    apps = [w[4:].strip().lower() for w in words if w.startswith('app:') and w[4:].strip()]
    if creator is None or not (apps or 'all' in words):
        return []
    refs: list[str] = []
    for config in await registry.agent_servers(creator):
        name = str(config.name or '').strip().lower()
        if 'all' in words or any(name == a or name.startswith(a) for a in apps):
            ref = str(config.id or config.name)
            if ref not in refs:
                refs.append(ref)
    return refs


def _folders(wanted: list[str] | None) -> list[dict[str, Any]] | None:
    """Default folders for the new agent: folders of this chat (by path, name or
    'primary'), keeping their access. None when none were asked for."""
    if not wanted:
        return None
    from pathlib import Path

    turn = list(current_execution_context().folders or ())
    out: list[dict[str, Any]] = []
    for ref in wanted:
        ref_text = str(ref or '').strip()
        match = None
        for folder in turn:
            if ref_text.lower() == 'primary' and folder.primary:
                match = folder
            elif ref_text and (ref_text == folder.path or ref_text.lower() == folder.label.lower()):
                match = folder
            elif ref_text:
                try:
                    inside = Path(ref_text).resolve()
                    if inside == folder.root or folder.root in inside.parents:
                        match = type(folder)(str(inside), folder.access, inside.name, False)
                except (OSError, ValueError):
                    pass
            if match is not None:
                break
        if match is None:
            raise ValueError(f'"{ref_text}" is not one of the working folders of this chat')
        out.append({'path': match.path, 'access': match.access, 'name': match.label,
                    'primary': not out})
    return out


def _model(creator: Any, model: str, kind: str, provider: str) -> dict[str, str]:
    """{'provider', 'model'} for the new agent. Empty model and kind: the
    creator's own (or what the agent page set for agents it makes)."""
    from cognitrix.providers import catalog
    from cognitrix.swarms.service import parse_model

    llm = getattr(creator, 'llm', None)
    own = {'provider': str(getattr(llm, 'provider', '') or ''), 'model': str(getattr(llm, 'model', '') or '')}
    choice = str(getattr(creator, 'sub_agent_model', '') or '').strip() if creator is not None else ''
    if choice:
        # The person picked the helpers' model on the agent page: it wins.
        return own if choice == 'same' else {'provider': own['provider'], 'model': choice}
    if provider and not model:
        return {'provider': provider.strip().lower(), 'model': ''}
    if model and str(model).strip().lower() not in ('auto', ''):
        picked = parse_model(model, llm, catalog.menu(llm))
        return picked or own
    if kind:
        found = catalog.pick_for_kind(catalog.menu(llm), catalog.kind_of(kind), lead_provider=own['provider'])
        if found is not None:
            return {'provider': found.provider, 'model': found.model}
    return own


def _mode_cap(creator: Any) -> str:
    """The loosest CLI mode an agent made or changed by ``creator`` may get:
    read_only unless the creator itself holds edit or code tools and runs on
    auto or allow, and never looser than the creator's own mode when the
    creator is on a coding agent CLI. No known creator: read_only."""
    from cognitrix.providers import harness
    from cognitrix.safety.permissions import tool_level

    if creator is None:
        return 'read_only'
    writes = BUNDLES['edit'] | (BUNDLES['code'] - BUNDLES['read'])
    held = {_key(getattr(t, 'name', '')) for t in (getattr(creator, 'tools', None) or [])
            if tool_level(creator, getattr(t, 'name', '')) != 'deny'}
    level = str(getattr(creator, 'permission_level', None) or 'auto').lower()
    cap = 'edit' if held & writes and level in ('auto', 'allow') else 'read_only'
    llm = getattr(creator, 'llm', None)
    if harness.is_harness(str(getattr(llm, 'provider', '') or '')):
        own = harness.normalize_mode(getattr(llm, 'harness_mode', ''))
        if harness.MODES.index(own) < harness.MODES.index(cap):
            cap = own
    return cap


def _capped(mode: Any, creator: Any) -> str:
    """``mode``, or ``_mode_cap(creator)`` when that is stricter."""
    from cognitrix.providers import harness

    mode, cap = harness.normalize_mode(mode), _mode_cap(creator)
    return mode if harness.MODES.index(mode) <= harness.MODES.index(cap) else cap


def _harness_llm(choice: dict[str, str], creator: Any, current: Any = None) -> Any:
    """A new LLM on the coding agent CLI ``choice`` names, or a ToolOutcome
    failure when that CLI can't run here (not installed, or a shared server)
    or no model is named. Its mode is ``current``'s (an agent moving between
    CLIs keeps its own), else edit, never looser than ``_mode_cap(creator)``."""
    from cognitrix.providers import harness
    from cognitrix.providers.base import LLM

    key = choice['provider']
    spec = harness.get_harness(key)
    if spec is None:
        return ToolOutcome.failure('unknown_provider', f'{key} is not an enabled coding agent CLI.')
    if not choice.get('model'):
        return ToolOutcome.failure('invalid_model', f'Name a {spec.label} model ("{key}/<model>").')
    from cognitrix.tools.utils import HostProcessMode, signed_in_host_process_mode

    why = harness.cannot_run_here(key)
    if why and signed_in_host_process_mode() == HostProcessMode.DENY:
        # A shared server: installing it here wouldn't help.
        return ToolOutcome.failure('not_here', f'{why}, so no agent can run on {key}/{choice["model"]} here.')
    if why or not harness.find_program(key):
        return ToolOutcome.failure(
            'not_installed', f'{spec.label} is not installed on this computer, so no agent can run on '
                             f'{key}/{choice["model"]}. Install it with: {spec.install_hint}.')
    wanted = harness.DEFAULT_MODE
    if current is not None and harness.is_harness(str(getattr(current, 'provider', '') or '')):
        wanted = harness.normalize_mode(getattr(current, 'harness_mode', ''))
    try:
        return LLM(provider=key, model=choice['model'], harness_mode=_capped(wanted, creator))
    except ValueError as exc:
        return ToolOutcome.failure('invalid_model', str(exc))


async def _same_name(name: str, user_key: str | None) -> Any | None:
    from cognitrix.agents import access as agent_access

    wanted = name.strip().lower()
    for agent in await agent_access.visible_agents(user_key):
        if str(getattr(agent, 'name', '')).strip().lower() == wanted:
            return agent
    return None


@tool(category='system', retryable=False, max_attempts=1)
async def create_agent(name: str, description: str, tools: list[str] | None = None, instructions: str = '',
                       model: str = '', kind: str = '', folders: list[str] | None = None,
                       permission_level: str = '', provider: str = '', temperature: float | None = None,
                       *, parent: Any | None = None):
    """Make a new saved agent for a kind of job that keeps coming back and that no agent you have fits. Check List
    Agents first: an agent with the same name is refused. The person sees it on their Agents page and can change
    it. Give it a clear name ("Invoice Checker"), a one-line description of what it is for (Delegate matches jobs
    against it), and the tools it needs. It gets only tools you have, a permission level no looser than yours, and
    default folders from this chat's working folders.

    Args:
        name (str): Short, clear name, unique among the person's agents
        description (str): One line: what it does and when to use it (at most 300 characters)
        tools (list[str]): Tool sets (read, web, edit, code, computer, browser, knowledge, artifacts, media, all), "app:<connected app>", or tool names
        instructions (str): Its system prompt: role, how it works, what it sends back. Empty uses the description
        model (str): "auto" or empty (yours, or one picked from kind), "small", "medium", "large", or "provider/model"
        kind (str): research, extract, code, review, write, vision or reason: picks its model when model is empty
        folders (list[str]): Default working folders from this chat's folders: paths, names or "primary"
        permission_level (str): auto, ask or allow; never looser than yours
        provider (str): Older form: a provider name to use its default model
        temperature (float): Sampling temperature; empty for the provider's default

    Returns:
        str: The new agent's name and id, or why it wasn't made
    """
    from cognitrix.agents import Agent
    from cognitrix.providers import harness
    from cognitrix.providers.base import LLM

    ctx = current_execution_context()
    if not ctx.has_scope('write'):
        return ToolOutcome.failure('missing_scope', 'This key may not create agents.')
    refused = _refusal(ctx)
    if refused:
        return ToolOutcome.failure('not_here', refused)
    if parent is not None and getattr(parent, 'can_create_sub_agents', True) is False:
        return ToolOutcome.failure('not_allowed', "This agent isn't allowed to create agents")
    name = ' '.join(str(name or '').split())[:MAX_NAME]
    description = ' '.join(str(description or '').split())
    if not name or not description:
        return ToolOutcome.failure('invalid_agent', 'A new agent needs a name and a one-line description.')
    if len(description) > MAX_DESCRIPTION:
        return ToolOutcome.failure('invalid_agent', f'Keep the description under {MAX_DESCRIPTION} characters.')
    if len(str(instructions or '')) > MAX_INSTRUCTIONS:
        return ToolOutcome.failure('invalid_agent', f'Instructions hold at most {MAX_INSTRUCTIONS} characters.')
    existing = await _same_name(name, ctx.user_id)
    if existing is not None:
        return ToolOutcome.failure(
            'agent_exists', f'There is already an agent called "{existing.name}". Give the job to it '
                            '(Delegate or Call Agent), change it with Update Agent, or pick another name.')
    try:
        level = _level(parent, permission_level)
        picked_tools, missing = _pick_tools(parent, tools)
        default_folders = _folders(folders)
        servers = await _app_servers(parent, tools)
        model_choice = _model(parent, model, kind, provider)
    except ValueError as exc:
        return ToolOutcome.failure('invalid_agent', str(exc))
    if not model_choice.get('provider'):
        return ToolOutcome.failure('invalid_agent', 'Name a model ("provider/model") for the new agent.')

    base = getattr(parent, 'llm', None)
    if harness.is_harness(model_choice['provider']) and model_choice['provider'] != str(
            getattr(base, 'provider', '') or ''):
        llm = _harness_llm(model_choice, parent)
        if isinstance(llm, ToolOutcome):
            return llm
    elif base is not None and model_choice['provider'] == str(getattr(base, 'provider', '') or ''):
        llm = base.model_copy(deep=True) if hasattr(base, 'model_copy') else LLM.load_llm(model_choice['provider'])
        if llm is not None and harness.is_harness(model_choice['provider']):
            # On the creator's own CLI: its mode, still within the cap.
            llm.harness_mode = _capped(getattr(llm, 'harness_mode', ''), parent)
    else:
        llm = LLM.load_llm(model_choice['provider'])
    if llm is None:
        return ToolOutcome.failure('no_provider', f'{model_choice["provider"]} is not available here.')
    if model_choice.get('model'):
        llm.model = model_choice['model']
    if temperature is not None:
        llm.temperature = temperature

    agent = Agent(
        name=name,
        llm=llm,
        system_prompt=str(instructions or '').strip() or f'You are {{name}}. {description}',
        description=description,
        tools=picked_tools,
        all_tools=False,
        mcp_servers=servers,
        tool_permissions=_carry_limits(parent, picked_tools),
        folders=default_folders,
        permission_level=level,
        owner_id=ctx.user_id,
        is_sub_agent=False,
        # Who made it, for "made by" lines and List Agents.
        parent_id=str(getattr(parent, 'id', '') or '') or None,
    )
    await agent.save()
    if ctx.user_id:
        try:
            from cognitrix.tasks.automation import create_notification

            maker = str(getattr(parent, 'name', '') or 'Your assistant')
            await create_notification(ctx.user_id, f'New agent: {name}',
                                      f'{maker} made it: {description}', link=f'/agents/{agent.id}', proactive=True)
        except Exception:
            logger.debug('Could not tell the person about the new agent', exc_info=True)
    note = f' Not given (you don\'t have them): {", ".join(missing)}.' if missing else ''
    return (f'Created agent "{name}" (id {agent.id}) on {llm.provider}/{llm.model} with '
            f'{len(picked_tools)} tools, permission level {level}.{note} Give it work with Delegate '
            f'(agent="{name}"), Call Agent or Create Task.')


async def _own_agent(ref: str, ctx: Any) -> Any:
    from cognitrix.agents import access as agent_access

    ref = str(ref or '').strip()
    agent = (await agent_access.find_visible_agent(ctx.user_id, agent_id=ref)
             or await agent_access.find_visible_agent(ctx.user_id, name=ref))
    if agent is None:
        raise LookupError(f'No agent called "{ref}"')
    if not ctx.user_id or str(getattr(agent, 'owner_id', '') or '') != str(ctx.user_id):
        raise PermissionError(f'"{agent.name}" is not one of the person\'s own agents, so it can\'t be changed here')
    return agent


@tool(category='system', retryable=False, max_attempts=1)
async def update_agent(agent: str, description: str | None = None, instructions: str | None = None,
                       add_tools: list[str] | None = None, remove_tools: list[str] | None = None,
                       model: str = '', name: str = '', *, parent: Any | None = None):
    """Change one of the person's own agents: its name, description, instructions (system prompt), tools or model.
    Use it to fix an agent whose results keep falling short, or to give it a tool a job needs. You can give only
    tools you have. You can't change yourself or an agent with every tool.

    Args:
        agent (str): The agent's name or id
        description (str): New one-line description
        instructions (str): New system prompt
        add_tools (list[str]): Tool sets or names to add (only ones you have)
        remove_tools (list[str]): Tool names to take away
        model (str): New model: "small", "medium", "large" or "provider/model"
        name (str): New name

    Returns:
        str: What changed
    """
    ctx = current_execution_context()
    if not ctx.has_scope('write'):
        return ToolOutcome.failure('missing_scope', 'This key may not change agents.')
    refused = _refusal(ctx)
    if refused:
        return ToolOutcome.failure('not_here', refused)
    try:
        target = await _own_agent(agent, ctx)
    except (LookupError, PermissionError) as exc:
        return ToolOutcome.failure('agent_not_found', str(exc))
    if parent is not None and str(target.id) == str(getattr(parent, 'id', '')):
        return ToolOutcome.failure('not_yourself', "An agent can't change itself; the person can on its page.")
    if getattr(target, 'all_tools', None):
        return ToolOutcome.failure('all_tools_agent', f'"{target.name}" has every tool; the person changes it on its page.')
    changed: list[str] = []
    if name and ' '.join(name.split()) != target.name:
        new_name = ' '.join(name.split())[:MAX_NAME]
        other = await _same_name(new_name, ctx.user_id)
        if other is not None and str(other.id) != str(target.id):
            return ToolOutcome.failure('agent_exists', f'There is already an agent called "{other.name}".')
        target.name = new_name
        changed.append('name')
    if description is not None:
        text = ' '.join(str(description).split())
        if len(text) > MAX_DESCRIPTION:
            return ToolOutcome.failure('invalid_agent', f'Keep the description under {MAX_DESCRIPTION} characters.')
        target.description = text
        changed.append('description')
    if instructions is not None:
        if len(instructions) > MAX_INSTRUCTIONS:
            return ToolOutcome.failure('invalid_agent', f'Instructions hold at most {MAX_INSTRUCTIONS} characters.')
        target.system_prompt = instructions.strip() or target.system_prompt
        changed.append('instructions')
    missing: list[str] = []
    if add_tools:
        extra, missing = _pick_tools(parent, add_tools)
        have = {_key(t.name) for t in target.tools}
        new = [t for t in extra if _key(t.name) not in have]
        target.tools = [*target.tools, *new]
        if new:
            # No way around the caller's own limits: a tool it must ask for
            # stays ask-first on the agent it is given to, and the agent's
            # overall level is never looser than the caller's.
            target.tool_permissions = _carry_limits(parent, new, dict(target.tool_permissions or {}))
            target.permission_level = _level(parent, str(getattr(target, 'permission_level', '') or 'auto'))
            for ref in await _app_servers(parent, add_tools):
                if ref not in (target.mcp_servers or []):
                    target.mcp_servers = [*(target.mcp_servers or []), ref]
            changed.append(f'added {", ".join(t.name for t in new)}')
    if remove_tools:
        drop = {_key(n) for n in remove_tools}
        drop |= {n for word in list(drop) for n in BUNDLES.get(word, ())}
        before = len(target.tools)
        target.tools = [t for t in target.tools if _key(t.name) not in drop]
        if len(target.tools) != before:
            changed.append(f'removed {before - len(target.tools)} tool(s)')
    if model:
        try:
            choice = _model(parent, model, '', '')
        except ValueError as exc:
            return ToolOutcome.failure('invalid_model', str(exc))
        from cognitrix.providers import harness

        if harness.is_harness(choice.get('provider')) and choice['provider'] != target.llm.provider:
            llm = _harness_llm(choice, parent, target.llm)
            if isinstance(llm, ToolOutcome):
                return llm
            target.llm = llm
        elif choice.get('provider') and choice['provider'] != target.llm.provider:
            from cognitrix.providers.base import LLM

            llm = LLM.load_llm(choice['provider'])
            if llm is None:
                return ToolOutcome.failure('no_provider', f'{choice["provider"]} is not available here.')
            target.llm = llm
        if choice.get('model'):
            target.llm.model = choice['model']
        changed.append(f'model {target.llm.provider}/{target.llm.model}')
    if not changed:
        return 'Nothing to change.'
    await target.save()
    note = f' Not given (you don\'t have them): {", ".join(missing)}.' if missing else ''
    return f'Updated "{target.name}": {"; ".join(changed)}.{note}'


@tool(category='system', retryable=False, max_attempts=1, approval_mode='always')
async def delete_agent(agent: str, *, parent: Any | None = None):
    """Delete one of the person's own agents, for good: its settings, check-ins and public link go with it (its
    chats stay). The person always approves this first. Use it only for an agent you made that is no longer
    needed, or when the person asks.

    Args:
        agent (str): The agent's name or id

    Returns:
        str: Whether it was deleted
    """
    from fastapi import HTTPException

    from cognitrix.api.routes.agents import delete_agent as delete_route
    from cognitrix.common.security import AuthContext
    from cognitrix.models import User

    ctx = current_execution_context()
    if not ctx.has_scope('write'):
        return ToolOutcome.failure('missing_scope', 'This key may not delete agents.')
    refused = _refusal(ctx)
    if refused:
        return ToolOutcome.failure('not_here', refused)
    try:
        target = await _own_agent(agent, ctx)
    except (LookupError, PermissionError) as exc:
        return ToolOutcome.failure('agent_not_found', str(exc))
    if parent is not None and str(target.id) == str(getattr(parent, 'id', '')):
        return ToolOutcome.failure('not_yourself', "An agent can't delete itself.")
    user = await User.get(ctx.user_id)
    if user is None:
        return ToolOutcome.failure('no_person', 'Only a signed-in person can delete agents.')
    try:
        await delete_route(str(target.id), AuthContext(user=user))
    except HTTPException as exc:
        return ToolOutcome.failure('not_deleted', str(exc.detail))
    return f'Deleted agent "{target.name}".'
