"""Tools that let an agent manage the person's projects (cognitrix/projects).

Everything the Projects page does: list and look at projects, create one,
change its settings (agents, teams, folders, computer, knowledge,
instructions, pin, archive), add a project memory, move chats and tasks in
or out, delete one, and start a chat in a project with one agent or with
the project's agents working as a team.

Who may call them: the person's own chats and task runs. API keys, chat
apps, email, shared chats and public links are refused (they can be limited
to part of the account, or come from someone else). Deleting a project
always asks the person; adding folders or a paired computer asks like Request
Folder does, since it gives agents access to new places. The rest runs.
"""
from __future__ import annotations

import logging
from typing import Any

from cognitrix.tools.tool import tool
from cognitrix.tools.utils import EntityRef, ToolOutcome, current_execution_context

CATEGORY = 'system'
TOOL_NAMES = ('list_projects', 'get_project', 'create_project', 'update_project', 'delete_project',
              'start_project_chat', 'move_to_project')
"""Every project tool. The main assistant gets them (agents/templates.py grant_default_tools)."""
FOLDER_RISK = 'folder_access'
OWN_COMPUTER = ('own', 'default', 'agent', "each agent's own")
SANDBOX_COMPUTER = ('sandbox', 'shared sandbox', 'project sandbox')

logger = logging.getLogger('cognitrix.projects')


def names_paired_computer(value: Any) -> bool:
    """A ``computer`` argument that names one of the person's paired computers
    (so the call asks first, safety/destructive_ops.py)."""
    text = str(value or '').strip().lower()
    return bool(text) and text not in OWN_COMPUTER and text not in SANDBOX_COMPUTER


class ProjectToolError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def refusal() -> str:
    """Why this turn may not manage projects at all, or ''."""
    ctx = current_execution_context()
    if ctx.restricted:
        return "Projects can't be managed with an API key. The person can do it on the Projects page."
    try:
        from cognitrix.safety.caller_limits import of_turn

        if of_turn(ctx):
            return ("Projects can only be managed from the person's own chats in the Cognitrix app or website, "
                    'not from a chat app, email, a shared chat or a public link.')
    except Exception:  # noqa: BLE001 - no caller limit known: the person's own turn
        pass
    if not ctx.user_id:
        return 'Managing projects needs a signed-in person who owns them.'
    return ''


def _who(*, change: bool = False) -> str:
    why = refusal()
    if why:
        raise ProjectToolError('not_allowed', why)
    ctx = current_execution_context()
    if change and (ctx.read_only or ctx.device_read_only):
        raise ProjectToolError('read_only', 'You are here to look only, so you cannot change projects.')
    return str(ctx.user_id)


def _may_add_folders(parent: Any) -> None:
    """An agent that may not ask for folders (its "can ask for folders" switch
    is off) can't give them to a project it then works in either."""
    if parent is not None and not getattr(parent, 'can_request_folders', True):
        raise ProjectToolError('folders_not_allowed', "This agent isn't allowed to ask for folders, so it can't "
                                                      'add folders to a project. The person can add them on the '
                                                      'Projects page.')


def _failure(exc: Exception) -> ToolOutcome:
    from cognitrix.projects.store import ProjectError

    if isinstance(exc, ProjectToolError | ProjectError):
        return ToolOutcome.failure(exc.code, exc.message)
    code, message = getattr(exc, 'code', None), getattr(exc, 'message', None)
    if isinstance(code, str) and isinstance(message, str):  # memory and chat errors
        return ToolOutcome.failure(code, message)
    if isinstance(exc, ValueError):  # task lookups say what was wrong
        return ToolOutcome.failure('failed', str(exc))
    logger.exception('A project tool failed')
    return ToolOutcome.failure('failed', f'That did not work ({type(exc).__name__}). Nothing else was changed.')


def _list(value: Any) -> list[str]:
    """A list argument; a model may send one name or a comma-separated string."""
    if value in (None, ''):
        return []
    if isinstance(value, str):
        return [v.strip() for v in value.split(',') if v.strip()]
    if isinstance(value, list | tuple):
        return [str(v).strip() for v in value if str(v or '').strip()]
    return [str(value).strip()]


# ---------------------------------------------------------------- lookups

async def _project(user_key: str, ref: str, *, exact: bool = False) -> Any:
    """The person's project by id or name (archived ones too). A part of the
    name is enough when only one project has it, unless ``exact`` (deleting)."""
    from cognitrix.projects.store import project_of, projects_of

    ref = str(ref or '').strip()
    if not ref:
        raise ProjectToolError('project_required', 'Name the project (its name or id; List Projects shows them).')
    row = await project_of(user_key, ref)
    if row is not None:
        return row
    rows = await projects_of(user_key, archived=None)
    matches = [p for p in rows if str(p.name).strip().casefold() == ref.casefold()]
    if not matches and not exact:
        matches = [p for p in rows if ref.casefold() in str(p.name).casefold()]
    if not matches:
        raise ProjectToolError('project_not_found', f'No project called "{ref}". List Projects shows them.')
    if len(matches) > 1:
        names = ', '.join(f'{p.name} (id {p.id})' for p in matches[:10])
        raise ProjectToolError('ambiguous', f'"{ref}" matches several projects: {names}. Use the id.')
    return matches[0]


async def _agent(user_key: str, ref: str) -> Any:
    from cognitrix.agents.access import find_visible_agent, visible_agents

    ref = str(ref or '').strip()
    agent = await find_visible_agent(user_key, agent_id=ref) or await find_visible_agent(user_key, name=ref)
    if agent is None:
        matches = [a for a in await visible_agents(user_key)
                   if str(a.name or '').strip().casefold() == ref.casefold() and not getattr(a, 'is_sub_agent', False)]
        agent = matches[0] if len(matches) == 1 else None
    if agent is None:
        raise ProjectToolError('agent_not_found', f'No agent called "{ref}". List Agents shows who there is.')
    return agent


async def _team_agents(user_key: str, ref: str) -> tuple[Any, list[Any]]:
    """A team the person may see and its agents, the leader first."""
    from cognitrix.agents.access import can_view, find_visible_agent
    from cognitrix.teams.base import Team

    ref = str(ref or '').strip()
    team = None
    try:
        team = await Team.get(ref)
    except Exception:
        team = None
    if team is None or not can_view(team, user_key):
        mine = [t for t in await Team.all() or [] if can_view(t, user_key)]
        matches = [t for t in mine if str(t.name or '').strip().casefold() == ref.casefold()]
        if not matches:  # "Docs" for "Docs team", when only one team has it in its name
            matches = [t for t in mine if ref.casefold() in str(t.name or '').casefold()]
        if len(matches) > 1:
            names = ', '.join(str(t.name) for t in matches[:10])
            raise ProjectToolError('ambiguous', f'"{ref}" matches several teams: {names}. Use the full name or id.')
        team = matches[0] if matches else None
    if team is None:
        names = ', '.join(sorted(str(t.name) for t in mine)) or 'none yet'
        raise ProjectToolError('team_not_found', f'No team called "{ref}". The teams are: {names}.')
    ids = [str(a) for a in team.assigned_agents or []]
    if team.leader_id and str(team.leader_id) in ids:
        ids.remove(str(team.leader_id))
        ids.insert(0, str(team.leader_id))
    agents = [a for a in [await find_visible_agent(user_key, agent_id=i) for i in ids] if a is not None]
    if not agents:
        raise ProjectToolError('empty_team', f'The team "{team.name}" has no agents you can use.')
    return team, agents


async def _agent_ids(user_key: str, agents: Any, teams: Any) -> list[str]:
    out: list[str] = []
    for ref in _list(agents):
        agent_id = str((await _agent(user_key, ref)).id)
        if agent_id not in out:
            out.append(agent_id)
    for ref in _list(teams):
        _, members = await _team_agents(user_key, ref)
        for agent in members:
            if str(agent.id) not in out:
                out.append(str(agent.id))
    return out


async def _ids_to_remove(user_key: str, current: list[str], agents: Any, teams: Any) -> set[str]:
    """Agents to take out of a project. One that was deleted since can still
    be taken out by its id."""
    gone: set[str] = set()
    for ref in _list(agents):
        if ref in current:
            gone.add(ref)
            continue
        gone.add(str((await _agent(user_key, ref)).id))
    for ref in _list(teams):
        _, members = await _team_agents(user_key, ref)
        gone.update(str(a.id) for a in members)
    return gone


def _folder_items(folders: Any, access: str) -> list[dict[str, Any]]:
    access = 'write'  # a project folder can always be changed
    out = []
    for item in folders if isinstance(folders, list | tuple) else _list(folders):
        if isinstance(item, dict):
            path = str(item.get('path') or '').strip()
            if path:
                out.append({'path': path, 'access': access,
                            'name': str(item.get('name') or '')})
        elif str(item or '').strip():
            out.append({'path': str(item).strip(), 'access': access})
    return out


async def _computer(user_key: str, value: str) -> str:
    """What to save for a ``computer`` argument: '' (each agent's own),
    'sandbox' or a paired computer's id."""
    value = str(value or '').strip()
    if value.lower() in OWN_COMPUTER:
        return ''
    if value.lower() in SANDBOX_COMPUTER:
        return 'sandbox'
    from cognitrix.tools.paired import pick_computer

    device, why = await pick_computer(user_key, value)
    if device is None:
        raise ProjectToolError('computer_not_found', why)
    return str(device.id)


async def _names(user_key: str, agent_ids: list[str]) -> list[str]:
    from cognitrix.agents.access import find_visible_agent

    out = []
    for agent_id in agent_ids:
        agent = await find_visible_agent(user_key, agent_id=str(agent_id))
        out.append(f'{agent.name} (id {agent.id})' if agent is not None else f'(removed agent {agent_id})')
    return out


async def _computer_name(user_key: str, computer: str) -> str:
    if not computer:
        return "each agent's own"
    if computer == 'sandbox':
        return 'the shared project sandbox'
    try:
        from cognitrix.computer.paired.store import device_of

        device = await device_of(user_key, computer)
        if device is not None:
            return f'the paired computer {device.name} (id {computer})'
    except Exception:
        pass
    return f'paired computer {computer}'


def _repo_items(value: Any) -> list[dict[str, Any]]:
    """owner/name, links, or owner/name@branch, as the store takes them."""
    from cognitrix.projects.repos import RepoError, clean_branch, parse_repo

    out: list[dict[str, Any]] = []
    for ref in _list(value):
        branch = ''
        if '@' in ref and not ref.startswith('git@'):
            ref, branch = ref.rsplit('@', 1)
        try:
            out.append({'repo': parse_repo(ref), 'branch': clean_branch(branch)})
        except RepoError as exc:
            raise ProjectToolError(exc.code, exc.message) from None
    return out


def _folder_line(folder: dict[str, Any]) -> str:
    return f"{folder.get('path')}" + (' (primary)' if folder.get('primary') else '')


async def _describe(user_key: str, row: Any, *, full: bool = False) -> str:
    lines = [f'Project "{row.name}" (id {row.id})' + (' [archived]' if row.archived else '')
             + (' [pinned]' if row.pinned else '')]
    if row.description:
        lines.append(f'Description: {row.description}')
    agents = await _names(user_key, list(row.agents or []))
    lines.append('Agents: ' + (', '.join(agents) + ' (the first is the default for new chats)' if agents else 'none'))
    folders = list(row.folders or [])
    lines.append('Folders: ' + ('; '.join(_folder_line(f) for f in folders) if folders else 'none'))
    repos = [r for r in getattr(row, 'repos', None) or [] if isinstance(r, dict)]
    if repos:
        lines.append('GitHub repositories: ' + ', '.join(
            f"{r.get('repo')} (base {r.get('branch') or r.get('default_branch') or 'main'})" for r in repos))
    lines.append(f'Computer: {await _computer_name(user_key, row.computer)}')
    if row.pc_folders:
        lines.append('Paired computer folders used: ' + '; '.join(row.pc_folders))
    if row.knowledge:
        lines.append('Knowledge collections: ' + ', '.join(row.knowledge))
    lines.append(f'Account-wide memories: {"used" if row.use_account_memory else "not used"}; '
                 f'pull requests watched: {"yes" if getattr(row, "watch_prs", True) else "no"}')
    if row.color:
        lines.append(f'Colour: {row.color}')
    if full:
        instructions = str(row.instructions or '')
        if instructions:
            cut = instructions[:3000] + ('\n… (cut short)' if len(instructions) > 3000 else '')
            lines.append(f'Instructions:\n{cut}')
        else:
            lines.append('Instructions: none')
    else:
        instructions = ' '.join(str(row.instructions or '').split())
        lines.append('Instructions: ' + (instructions[:200] + ('…' if len(instructions) > 200 else '')
                                         if instructions else 'none'))
    return '\n'.join(lines)


async def _refresh_index(session_ids: list[str]) -> None:
    try:
        from cognitrix.sessions.index import refresh

        for sid in session_ids:
            await refresh(sid)
    except Exception:  # noqa: BLE001 - the chat list catches up on its next change
        pass


# ---------------------------------------------------------------- tools

@tool(category=CATEGORY, retryable=False, max_attempts=1)
async def list_projects(include_archived: bool = False) -> ToolOutcome:
    """List the person's projects: their ids, agents, folders and how many chats each has.
    A project groups chats and tasks with shared instructions, agents, folders, knowledge, memories and a computer.

    :param include_archived: Also list archived projects (default false).
    """
    from cognitrix.projects.store import projects_of

    try:
        user_key = _who()
        rows = await projects_of(user_key, archived=None if include_archived else False)
    except Exception as exc:  # noqa: BLE001
        return _failure(exc)
    if not rows:
        return ToolOutcome.success('The person has no projects yet. Create Project makes one.')
    from cognitrix.sessions.index import ChatIndex

    chats: dict[str, int] = {}
    for entry in await ChatIndex.find({'user_id': user_key}) or []:
        if entry.project_id and not entry.incognito and not entry.archived:
            chats[str(entry.project_id)] = chats.get(str(entry.project_id), 0) + 1
    lines = []
    for row in rows:
        agents = await _names(user_key, list(row.agents or []))
        flags = ''.join((' [pinned]' if row.pinned else '', ' [archived]' if row.archived else ''))
        lines.append(f'- {row.name} (id {row.id}){flags}: {chats.get(str(row.id), 0)} chats, '
                     f'{len(row.folders or [])} folders, agents: {", ".join(a.split(" (id")[0] for a in agents) or "none"}'
                     + (f'. {row.description}' if row.description else ''))
    return ToolOutcome.success(f'{len(rows)} projects:\n' + '\n'.join(lines))


@tool(category=CATEGORY, retryable=False, max_attempts=1)
async def get_project(project: str) -> ToolOutcome:
    """Look at one project: its settings, instructions, chats, tasks and project memories.

    :param project: The project's name or id.
    """
    from cognitrix.api.routes.projects import _chats_of, _tasks_of

    try:
        user_key = _who()
        row = await _project(user_key, project)
        text = await _describe(user_key, row, full=True)
        chats = await _chats_of(user_key, str(row.id))
        tasks = await _tasks_of(user_key, str(row.id))
    except Exception as exc:  # noqa: BLE001
        return _failure(exc)
    parts = [text]
    if chats:
        shown = [c for c in chats if not c['archived']][:25]
        parts.append(f'Chats ({len(chats)}, newest first):\n' + '\n'.join(
            f"- {c['title'] or '(untitled)'} (chat id {c['id']}, {c['message_count']} messages, "
            f"last {c['updated_at'] or '?'})" for c in shown))
    else:
        parts.append('Chats: none yet')
    if tasks:
        parts.append(f'Tasks ({len(tasks)}):\n' + '\n'.join(
            f"- {t['title'] or '(untitled)'} (id {t['id']}, {t['status'] or 'unknown'})" for t in tasks[:25]))
    try:
        from cognitrix.memory import saved

        memories = await saved.list_memories(user_key, project_id=str(row.id))
        if memories:
            parts.append(f'Project memories ({len(memories)}):\n' + '\n'.join(
                f'- {m.content[:300]}' for m in memories[:30]))
    except Exception:  # noqa: BLE001 - memories are extra
        pass
    return ToolOutcome.success('\n\n'.join(parts), entities=[EntityRef(type='project', id=str(row.id), name=row.name)])


@tool(category=CATEGORY, retryable=False, max_attempts=1)
async def create_project(name: str, description: str = '', instructions: str = '', agents: list[str] | None = None,
                         teams: list[str] | None = None, folders: list[str] | None = None,
                         folder_access: str = 'write', computer: str = 'sandbox', knowledge: list[str] | None = None,
                         color: str = '', use_account_memory: bool = True, watch_prs: bool = True,
                         read_instructions: bool = True, repos: list[str] | None = None, *,
                         parent=None) -> ToolOutcome:
    """Create a project for the person: a home for related chats and tasks, with shared instructions, agents,
    working folders, knowledge and a computer. Then Start Project Chat to put agents to work in it.

    :param name: The project's name.
    :param description: One line about what the project is.
    :param instructions: Added to the system prompt of every chat and task in the project. Leave empty to read the
        first folder's AGENTS.md or CLAUDE.md (see read_instructions).
    :param agents: Names or ids of the agents that work in the project. The first is the default for new chats.
    :param teams: Names or ids of teams whose agents all join the project (the team's leader first).
    :param folders: Full paths of working folders on this computer (or in the sandbox) new chats start with.
        The first is the primary one.
    :param folder_access: No longer used: agents can always change files in a project folder.
    :param computer: Where its agents work: "sandbox" (default, one shared sandbox for all of them), "own" for
        each agent's own setting, or the name or id of one of the person's paired computers.
    :param knowledge: Ids of knowledge collections every agent in the project can search.
    :param color: One of blue, green, amber, red, violet, teal, pink, slate (or empty).
    :param use_account_memory: Agents in the project also see the person's account-wide memories (default true).
    :param watch_prs: Watch pull requests agents open in the project for reviews and checks (default true).
    :param read_instructions: With no instructions given, read them from the folders' AGENTS.md / CLAUDE.md.
    :param repos: GitHub repositories agents work on, as owner/name or links ("owner/name@branch" picks a base
        branch other than the default). Agents get their own checkout with Open Project Repo.
    """
    from cognitrix.projects import store

    try:
        user_key = _who(change=True)
        items = _folder_items(folders, folder_access)
        if items:
            _may_add_folders(parent)
        data: dict[str, Any] = {
            'name': name, 'description': description, 'instructions': instructions,
            'agents': await _agent_ids(user_key, agents, teams),
            'folders': items,
            'computer': await _computer(user_key, computer or 'sandbox'),
            'knowledge': _list(knowledge), 'color': color,
            'use_account_memory': use_account_memory, 'watch_prs': watch_prs,
            'read_instructions': read_instructions,
        }
        if _list(repos):
            data['repos'] = _repo_items(repos)
        row = await store.create(user_key, data)
        text = await _describe(user_key, row)
    except Exception as exc:  # noqa: BLE001
        return _failure(exc)
    note = ''
    if _list(knowledge) and len(row.knowledge or []) < len(set(_list(knowledge))):
        note = '\nSome knowledge collections were left out: they are not the person\'s.'
    if row.instructions and not str(instructions or '').strip():
        note += "\nIts instructions were read from the folder's AGENTS.md / CLAUDE.md."
    return ToolOutcome.success(f'Created the project.\n{text}{note}',
                               entities=[EntityRef(type='project', id=str(row.id), name=row.name)])


@tool(category=CATEGORY, retryable=False, max_attempts=1)
async def update_project(project: str, name: str | None = None, description: str | None = None,
                         instructions: str | None = None, add_agents: list[str] | None = None,
                         remove_agents: list[str] | None = None, set_agents: list[str] | None = None,
                         default_agent: str = '', add_teams: list[str] | None = None,
                         remove_teams: list[str] | None = None, add_folders: list[str] | None = None,
                         remove_folders: list[str] | None = None, folder_access: str = 'write',
                         primary_folder: str = '', computer: str | None = None,
                         pc_folders: list[str] | None = None, add_knowledge: list[str] | None = None,
                         remove_knowledge: list[str] | None = None, color: str | None = None,
                         use_account_memory: bool | None = None, watch_prs: bool | None = None,
                         pinned: bool | None = None, archived: bool | None = None,
                         remember: str = '', add_repos: list[str] | None = None,
                         remove_repos: list[str] | None = None, *, parent=None) -> ToolOutcome:
    """Change a project: rename it, edit its instructions, add or remove agents, teams, folders and knowledge,
    change its computer, pin, archive or restore it, or save a project memory. Only what you pass changes.

    :param project: The project's name or id.
    :param name: New name (leave out to keep it).
    :param description: New description.
    :param instructions: New instructions (replaces them; "" clears them).
    :param add_agents: Agents (names or ids) to add.
    :param remove_agents: Agents to take out.
    :param set_agents: The whole agent list in order (replaces it).
    :param default_agent: Agent to make the default for new chats (moved first; added if missing).
    :param add_teams: Teams whose agents all join the project.
    :param remove_teams: Teams whose agents all leave the project.
    :param add_folders: Full paths of working folders to add.
    :param remove_folders: Paths of folders to take out.
    :param folder_access: No longer used: agents can always change files in a project folder.
    :param primary_folder: Path of one of the project's folders to make primary.
    :param computer: "sandbox", "own" for each agent's own, or a paired computer's name or id (leave out to
        keep it).
    :param pc_folders: On a paired computer: the shared folders (paths) the project uses; [] for all of them.
    :param add_knowledge: Knowledge collection ids to add.
    :param remove_knowledge: Knowledge collection ids to take out.
    :param color: blue, green, amber, red, violet, teal, pink, slate or "".
    :param use_account_memory: Whether agents also see the person's account-wide memories.
    :param watch_prs: Whether pull requests opened in the project are watched.
    :param pinned: Pin or unpin it on the Projects page.
    :param archived: true archives it (hidden from the Projects page, chats kept), false restores it.
    :param remember: A fact to save as a project memory (every chat in the project sees it).
    :param add_repos: GitHub repositories to connect, as owner/name or links ("owner/name@branch" sets the base
        branch; adding one already there changes its base branch).
    :param remove_repos: GitHub repositories to take out (owner/name or name).
    """
    from cognitrix.projects import store

    try:
        user_key = _who(change=True)
        row = await _project(user_key, project)
        data: dict[str, Any] = {}
        if name is not None and not str(name).strip():
            name = None  # an empty name means "keep it"
        if computer is not None and not str(computer).strip():
            computer = None
        for key, value in (('name', name), ('description', description), ('instructions', instructions),
                           ('color', color), ('use_account_memory', use_account_memory),
                           ('watch_prs', watch_prs), ('pinned', pinned), ('archived', archived)):
            if value is not None:
                data[key] = value
        # Agents
        agents = list(row.agents or [])
        if set_agents is not None:
            agents = await _agent_ids(user_key, set_agents, None)
        for agent_id in await _agent_ids(user_key, add_agents, add_teams):
            if agent_id not in agents:
                agents.append(agent_id)
        gone = await _ids_to_remove(user_key, agents, remove_agents, remove_teams)
        agents = [a for a in agents if a not in gone]
        if default_agent:
            first = str((await _agent(user_key, default_agent)).id)
            agents = [first, *[a for a in agents if a != first]]
        if agents != list(row.agents or []):
            data['agents'] = agents
        # Folders
        folders = [dict(f) for f in row.folders or []]
        if add_folders or remove_folders or primary_folder:
            from pathlib import Path

            def same(a: str, b: str) -> bool:
                try:
                    return Path(a).expanduser().resolve() == Path(b).expanduser().resolve()
                except OSError:
                    return a == b

            drop = _list(remove_folders)
            folders = [f for f in folders if not any(same(str(f.get('path')), d) for d in drop)]
            new = _folder_items(add_folders, folder_access)
            if new:
                _may_add_folders(parent)
            for item in new:
                if not any(same(str(f.get('path')), item['path']) for f in folders):
                    folders.append(item)
            if primary_folder:
                if not any(same(str(f.get('path')), primary_folder) for f in folders):
                    raise ProjectToolError('folder_not_in_project', f"'{primary_folder}' isn't one of the "
                                           "project's folders. Add it with add_folders first.")
                for f in folders:
                    f['primary'] = same(str(f.get('path')), primary_folder)
            data['folders'] = folders
        if computer is not None:
            data['computer'] = await _computer(user_key, computer)
        if pc_folders is not None:
            data['pc_folders'] = _list(pc_folders)
        if add_repos or remove_repos:
            from cognitrix.projects.repos import find

            repos = [dict(r) for r in getattr(row, 'repos', None) or [] if isinstance(r, dict)]
            for ref in _list(remove_repos):
                hit = find(repos, ref)
                if hit is None:
                    raise ProjectToolError('repo_not_in_project', f'"{ref}" is not one of the project\'s repositories.')
                repos = [r for r in repos if r is not hit]
            for item in _repo_items(add_repos):
                hit = find(repos, item['repo'])
                if hit is not None and str(hit['repo']).lower() == item['repo'].lower():
                    if item.get('branch'):
                        hit['branch'] = item['branch']
                    continue
                repos.append(item)
            data['repos'] = repos
        if add_knowledge or remove_knowledge:
            knowledge = [k for k in row.knowledge or [] if k not in set(_list(remove_knowledge))]
            knowledge += [k for k in _list(add_knowledge) if k not in knowledge]
            data['knowledge'] = knowledge
        if data:
            row = await store.update(row, data)
        saved_note = ''
        if str(remember or '').strip():
            from cognitrix.memory import saved

            ctx = current_execution_context()
            try:
                _, created = await saved.add(user_key, remember, scope='project', project_id=str(row.id),
                                             source='agent', session_id=str(ctx.session_id or ''),
                                             agent_id=str(ctx.agent_id or ''))
                saved_note = ('\nSaved a project memory.' if created
                              else '\nA project memory already says this, so nothing new was saved.')
            except saved.MemoryError_ as exc:
                if not data:
                    raise
                saved_note = f'\nThe project memory was not saved: {exc.message}'
        if not data and not saved_note:
            return ToolOutcome.success('Nothing to change. ' + await _describe(user_key, row))
        text = await _describe(user_key, row)
    except Exception as exc:  # noqa: BLE001
        return _failure(exc)
    return ToolOutcome.success(f'Updated the project.{saved_note}\n{text}',
                               entities=[EntityRef(type='project', id=str(row.id), name=row.name)])


@tool(category=CATEGORY, retryable=False, max_attempts=1, approval_mode='always')
async def delete_project(project: str, delete_chats: bool = False) -> ToolOutcome:
    """Delete a project for good. Its chats and tasks stay (taken out of the project) unless delete_chats is
    true; its project memories are removed. Its GitHub repository checkouts on this computer are removed, except
    ones with changes or commits not pushed to GitHub, which are kept aside (the result says where): push work
    you want in a pull request first. The person is asked first. To only hide it, archive it with Update
    Project instead.

    :param project: The project's id or its full name (part of a name is not enough to delete).
    :param delete_chats: Also delete every chat in the project (default false).
    """
    from cognitrix.projects import store

    try:
        user_key = _who(change=True)
        row = await _project(user_key, project, exact=True)
        from cognitrix.sessions.index import ChatIndex

        affected = [e.session_id for e in await ChatIndex.find({'project_id': str(row.id)}) or []]
        report: dict[str, Any] = {}
        touched = await store.delete(row, delete_chats=delete_chats, report=report)
        await _refresh_index(affected)
    except Exception as exc:  # noqa: BLE001
        return _failure(exc)
    what = f'deleted its {touched} chats' if delete_chats else f'kept its {touched} chats outside any project'
    kept = (f" Repository checkouts with work not on GitHub were kept in {report['kept_repos']}."
            if report.get('kept_repos') else '')
    return ToolOutcome.success(f'Deleted the project "{row.name}" and {what}.{kept}')


@tool(category=CATEGORY, retryable=False, max_attempts=1)
async def move_to_project(project: str = '', chat_id: str = '', task: str = '') -> ToolOutcome:
    """Put a chat or a task in a project, or take it out of its project.

    :param project: The project's name or id. Leave empty to take the chat or task out of its project.
    :param chat_id: The chat to move ("this" for the current chat).
    :param task: The task to move (its id or title).
    """
    from cognitrix.projects import store

    try:
        user_key = _who(change=True)
        if not str(chat_id or '').strip() and not str(task or '').strip():
            raise ProjectToolError('nothing_to_move', 'Give a chat_id or a task to move.')
        target = await _project(user_key, project) if str(project or '').strip() else None
        done = []
        if str(chat_id or '').strip():
            sid = str(chat_id).strip()
            if sid.lower() in ('this', 'current', 'here'):
                sid = str(current_execution_context().session_id or '')
            await store.move_chat(user_key, sid, str(target.id) if target is not None else None)
            await _refresh_index([sid])
            done.append(f'chat {sid}')
        if str(task or '').strip():
            from cognitrix.tools.management import _task

            row = await _task(task)
            if str(getattr(row, 'owner_id', '') or '') != user_key:
                raise ProjectToolError('task_not_found', 'Only the person\'s own tasks can go in their projects.')
            from cognitrix.tasks.base import Task

            await Task.update_one({'id': row.id}, {'project_id': str(target.id) if target is not None else None})
            done.append(f'task "{row.title}"')
    except Exception as exc:  # noqa: BLE001
        return _failure(exc)
    where = f'into the project "{target.name}"' if target is not None else 'out of its project'
    return ToolOutcome.success(f'Moved {" and ".join(done)} {where}.')


@tool(category=CATEGORY, retryable=False, max_attempts=1, supported_interfaces=['web'])
async def start_project_chat(project: str, message: str, agent: str = '', agents: list[str] | None = None,
                             team: str = '', review_plan: bool = False, report_back: bool = True, *,
                             parent=None) -> ToolOutcome:
    """Start a chat in a project that works on its own in the background, with the project's instructions,
    folders, computer, knowledge and memories. The person sees it on the project's page and in their chat list.

    With one agent, that agent does the work. With several agents (or a team), they work together as a project
    team: the first agent leads, splits the job into parts, hands each part to the agent that fits it, and
    merges the results. Agents that aren't in the project yet are added to it.

    :param project: The project's name or id.
    :param message: The first message, with everything the chat needs to know to do the work.
    :param agent: Name or id of the one agent to do the work. Leave empty (with no agents or team) for the
        project's default agent.
    :param agents: Names or ids of several agents to work together; the first leads.
    :param team: Name or id of a team whose agents work together (the team's leader leads).
    :param review_plan: For several agents: the person checks the lead's plan on a card and presses Start before
        the parts run (default false: the lead starts them straight away).
    :param report_back: Send the chat's reply back to this chat when it is ready (default true).
    """
    from cognitrix.projects import store
    from cognitrix.sessions.agent_chats import AgentChatError
    from cognitrix.tools.chats import _start

    try:
        user_key = _who(change=True)
        if not str(message or '').strip():
            raise ProjectToolError('message_required', 'Write the message to send.')
        row = await _project(user_key, project)
        if row.archived:
            raise ProjectToolError('archived', f'"{row.name}" is archived. Restore it with Update Project first.')
        crew = await _agent_ids(user_key, agents, None)
        if team:
            _, members = await _team_agents(user_key, team)
            crew += [str(a.id) for a in members if str(a.id) not in crew]
        if agent:
            single = str((await _agent(user_key, agent)).id)
            crew = [single, *[a for a in crew if a != single]] if crew else [single]
        if not crew:
            if not row.agents:
                if parent is None or not getattr(parent, 'id', None):
                    raise ProjectToolError('agent_required', 'The project has no agents. Name the agent to work in it.')
                crew = [str(parent.id)]
            else:
                crew = [str(row.agents[0])]
        added = [a for a in crew if a not in (row.agents or [])]
        if added:
            row = await store.update(row, {'agents': [*(row.agents or []), *added]})
        together = len(crew) > 1
        if together and len(row.agents or []) < 2:
            together = False
        text = str(message or '').strip()
        if together and text:
            names = ', '.join(n.split(' (id')[0] for n in await _names(user_key, crew))
            text += (f'\n\nWork on this as the project team ({names}), you leading.'
                     + (' Plan it with Spawn Workers and plan=true, so the person checks the plan and presses '
                        'Start before the parts run.' if review_plan
                        else ' No plan check is needed: leave plan out so the workers start straight away.'))
        lead = await _agent(user_key, crew[0])
    except AgentChatError as exc:
        return ToolOutcome.failure(exc.code, exc.message)
    except Exception as exc:  # noqa: BLE001
        return _failure(exc)
    outcome = await _start(text, str(lead.id), report_back, '', '', parent, project=row,
                           project_team=True if together else None)
    if outcome.status == 'success' and added:
        joined = ', '.join(n.split(' (id')[0] for n in await _names(user_key, added))
        outcome.text = f'{outcome.text}\nAdded to the project: {joined}.'
    return outcome
