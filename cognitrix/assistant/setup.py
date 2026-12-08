"""Turning the proactive assistant on: at first sign-in, or later from the Dashboard banner.

The person's assistant becomes their main assistant and checks in on a starter
brief, every two hours by default, with offers on. Its check-ins may act on
safe work the brief covers (tasks/standing.py ``acts``); paying, deleting,
account changes and messages to new people still wait for the person.
"""
from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger('cognitrix.log')

STARTER_BRIEF = {
    'keep_true': (
        "Nothing I owe anyone slips: replies, promises and deadlines are handled or flagged in time. "
        "My tasks and automations keep running."
    ),
    'sources': (
        "My connected apps (mail, calendar and the rest), my tasks and their runs, the Inbox, "
        "and what I said in recent chats."
    ),
    'tell_me': (
        "Mail or messages that need my reply, meetings coming up today, things I said I'd do that are "
        "coming due, tasks that are failing or stuck, and anything with a deadline in the next day."
    ),
    'not_yet': (
        "Don't pay or buy, delete, change my accounts or passwords, or message people I haven't written "
        "to before on your own. Prepare those and offer them instead."
    ),
}
# The starter "not yet" before check-ins could act: upgraded when unchanged.
OLD_NOT_YET = (
    "Don't send, post, buy, delete or change anything on your own. Prepare it and offer it instead."
)
STARTER_EVERY_MINUTES = 120


async def enable_defaults(agent: Any, owner_key: str, *, requested_by: str | None,
                          authority_kind: str, authority_id: str | None) -> bool:
    """Make ``agent`` the person's main assistant with check-ins on a starter
    brief. A brief the person already wrote is kept. Returns False when the
    agent's model can't use tools (check-ins need them)."""
    from cognitrix.tasks import standing

    if not getattr(agent.llm, 'supports_tool_use', True):
        return False
    current = standing.settings_of(agent)
    body: dict[str, Any] = {'enabled': True, 'primary': True, 'offers': True}
    if current.get('acts') is None:
        body['acts'] = True
    if not standing.has_brief(current):
        body['brief'] = dict(STARTER_BRIEF)
        body['every_minutes'] = STARTER_EVERY_MINUTES
    settings = standing.clean_settings(body, current)
    await standing.sync_home_task(agent, settings, owner_key=owner_key, requested_by=requested_by,
                                  authority_kind=authority_kind, authority_id=authority_id)
    await standing.clear_other_primaries(agent, owner_key)
    await standing.save_settings(agent, settings)
    return True


async def _own_agents(owner_key: str) -> list[Any]:
    from cognitrix.agents import access as agent_access

    return [a for a in await agent_access.visible_agents(owner_key)
            if str(getattr(a, 'owner_id', '') or '') == owner_key and not getattr(a, 'is_sub_agent', False)]


async def marked_main_assistant(owner_key: str) -> Any | None:
    """The agent the person (or their first setup) marked as their main
    assistant, or None. Only this one gets every tool and, on the desktop app,
    the home folder (agents/all_tools.py): never a guess."""
    from cognitrix.tasks import standing

    for agent in await _own_agents(owner_key):
        if standing.settings_of(agent)['primary']:
            return agent
    return None


async def mark_main(agent: Any, owner_key: str) -> None:
    """Make ``agent`` the person's main assistant (one per person)."""
    from cognitrix.tasks import standing

    current = standing.settings_of(agent)
    await standing.clear_other_primaries(agent, owner_key)
    if not current['primary']:
        current['primary'] = True
        await standing.save_settings(agent, current)


# Descriptions the first-sign-in setup gave the assistant it made.
_SETUP_DESCRIPTION_START = 'your personal assistant'


async def first_main(owner_key: str) -> Any | None:
    """For someone set up before the main assistant was marked at first sign-in:
    the agent that is clearly theirs. Their only own agent, else the one the
    setup made. None when it isn't clear: they pick it themselves."""
    from cognitrix.agents.starter_team import SPECIALISTS

    specialists = {s.name.lower() for s in SPECIALISTS}
    own = [a for a in await _own_agents(owner_key) if str(a.name).strip().lower() not in specialists]
    if len(own) == 1:
        return own[0]
    made_by_setup = [a for a in own
                     if str(getattr(a, 'description', '') or '').strip().lower().startswith(_SETUP_DESCRIPTION_START)]
    if len(made_by_setup) == 1:
        return made_by_setup[0]
    return None


async def main_assistant(owner_key: str) -> Any | None:
    """The person's main assistant: the one marked as such, else their first own agent.

    The fallback is for showing and offering things (the Dashboard banner,
    chill mode). Granting every tool and home goes by
    :func:`marked_main_assistant` alone."""
    from cognitrix.agents import access as agent_access
    from cognitrix.agents.starter_team import SPECIALISTS
    from cognitrix.tasks import standing

    agents = [a for a in await agent_access.visible_agents(owner_key)
              if str(getattr(a, 'owner_id', '') or '') == owner_key and not getattr(a, 'is_sub_agent', False)]
    for agent in agents:
        if standing.settings_of(agent)['primary']:
            return agent
    specialists = {s.name.lower() for s in SPECIALISTS}
    own = [a for a in agents if str(a.name).strip().lower() not in specialists]
    if not own:
        return None
    return min(own, key=lambda a: (str(getattr(a, 'created_at', '') or ''), str(a.id)))


async def let_checkins_act(agent: Any) -> bool:
    """Once, for a main assistant whose check-ins never decided: let them act
    on safe work, and upgrade the old starter "not yet" when it is unchanged.
    Returns whether anything changed."""
    from cognitrix.tasks import standing

    current = standing.settings_of(agent)
    if current.get('acts') is not None or not current['enabled']:
        return False
    current['acts'] = True
    brief = dict(current['brief'])
    if brief.get('not_yet', '').strip() == OLD_NOT_YET:
        brief['not_yet'] = STARTER_BRIEF['not_yet']
        current['brief'] = brief
    await standing.save_settings(agent, current)
    task = await standing.home_task(agent)
    if task is not None:
        from cognitrix.tasks.base import Task

        description = standing.task_description(agent, current)
        await Task.update_one({'id': task.id}, {
            'description': description,
            'step_instructions': {'0': {'step': description, 'step_title': 'Check in'}},
        })
    owner = str(getattr(agent, 'owner_id', '') or '')
    if owner:
        # A change to what runs unattended: tell the person, with where to turn it off.
        try:
            from cognitrix.tasks.automation import create_notification

            await create_notification(
                owner, f"{agent.name}'s check-ins can now do safe work",
                'They can draft, file, tidy and research on their own, and list what they did under '
                '"Done for you" on the Dashboard, with Undo. Paying, deleting, account changes and messages '
                'to new people still wait for you. Turn it off on the agent\'s Check-ins tab.',
                link=f'/agents/{agent.id}', proactive=True)
        except Exception:
            logger.debug('Could not tell the person about acting check-ins', exc_info=True)
    return True
