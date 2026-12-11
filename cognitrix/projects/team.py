"""Project team: one chat's agent leads the other agents of its project.

Project team is on by default in a person's project chat; the person can
turn it off (``Session.project_team``: None = the default, see :func:`team_on`).
The chat's agent then leads: it plans the feature as a swarm whose workers
are the project's agents (``tools/swarm.py``), the person checks the plan on
the Swarm card and presses Start, the parts run at the same time on their own
branches, and the lead merges them and reports back.
"""
from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger('cognitrix.projects')


async def team_agents(project: Any, user_key: str) -> list[Any]:
    """The project's agents the person may still see, in the project's order."""
    from cognitrix.agents.access import find_visible_agent

    out: list[Any] = []
    seen: set[str] = set()
    for agent_id in getattr(project, 'agents', None) or ():
        agent_id = str(agent_id or '')
        if not agent_id or agent_id in seen:
            continue
        seen.add(agent_id)
        try:
            agent = await find_visible_agent(user_key, agent_id=agent_id)
        except Exception:
            logger.debug('Could not load project agent %s', agent_id, exc_info=True)
            agent = None
        if agent is not None:
            out.append(agent)
    return out


def team_on(session: Any) -> bool:
    """Project team is wanted in this chat: the person's choice, else on in a
    person's own project chat (never in chats agents, tasks or teams run, or
    incognito). Whether the project has a team is checked separately."""
    choice = getattr(session, 'project_team', None)
    if choice is not None:
        return bool(choice)
    return bool(getattr(session, 'project_id', None)) and not any(
        getattr(session, field, None) for field in ('started_by', 'task_id', 'run_id', 'team_id',
                                                    'group_chat', 'incognito'))


def can_lead(project: Any, agents: list[Any]) -> bool:
    """A team needs at least two agents."""
    return project is not None and len(agents) >= 2


def _about(agent: Any) -> str:
    for attr in ('description', 'role', 'system_prompt'):
        text = ' '.join(str(getattr(agent, attr, '') or '').split())
        if text:
            return text[:160] + ('…' if len(text) > 160 else '')
    return ''


def team_note(project: Any, agents: list[Any], lead: Any) -> str:
    """What the lead is told on every turn of a Project team chat."""
    lead_id = str(getattr(lead, 'id', '') or '')
    lines = [
        '## Project team',
        f'You lead the agents of the project "{getattr(project, "name", "")}". The person asked them to work '
        'together through you. Your team:',
    ]
    for agent in agents:
        me = ' (you)' if str(agent.id) == lead_id else ''
        about = _about(agent)
        lines.append(f'- {agent.name}{me}' + (f': {about}' if about else ''))
    lines += [
        '',
        'For a feature or any job with separate parts:',
        '1. Look at the code first, enough to split the job well.',
        '2. Plan it with Spawn Workers and plan=true: one worker per part, role = the name of the team agent '
        'best suited to it (you may take a part yourself with role "self"), may_edit=true for parts that change '
        'files (every worker can change files; this gives the part a copy of its own to work in), depends_on for parts that need another part first, review=true. Each brief must stand alone. '
        'For a part no team agent fits, make a temporary worker instead: give it instructions, and a kind, '
        'model, effort and tools that suit the part.',
        '3. The person sees the plan on a card, can change who does what, and presses Start. End your turn '
        'after planning with a line or two about the plan. If the person told you to just go ahead, leave '
        'plan out and the workers start at once.',
        '4. When the report comes, read the results, merge each worker\'s branch with Swarm (action "merge"), '
        'run the tests, fix what is left, and tell the person what was done. Open a pull request if the '
        'project works that way.',
        'Questions between agents go on the project\'s board channel (Board tool). For a question or a small '
        'job, answer it yourself without a team.',
    ]
    return '\n'.join(lines)


def role_for(agents: list[Any], lead: Any, role: str) -> tuple[str, str]:
    """Match a worker's role to a team agent: (role to save, error).

    '' or self/me/copy is the lead itself. Anything else must name a team
    agent (case does not matter)."""
    wanted = str(role or '').strip()
    if not wanted or wanted.lower() in ('self', 'me', 'copy'):
        return 'self', ''
    for agent in agents:
        if str(agent.name or '').strip().lower() == wanted.lower():
            return str(agent.name), ''
    names = ', '.join(str(a.name) for a in agents)
    return '', (f'"{wanted}" is not an agent of this project. In a Project team chat a worker\'s role is one '
                f'of: {names}, or "self" for you; or give the worker instructions to make a temporary worker.')
