"""Usage: how many tokens the signed-in person's agents used and roughly what
that cost. Browser sessions only.
"""
from __future__ import annotations

import asyncio

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field

from cognitrix import usage
from cognitrix.agents import access as agent_access
from cognitrix.common.security import AuthContext, jwt_only

usage_api = APIRouter(prefix='/usage')


@usage_api.get('')
async def get_usage(days: int = Query(30, ge=1, le=365), ctx: AuthContext = Depends(jwt_only)):
    owner = agent_access.owner_key(ctx.user)
    result = await usage.summary(owner, days)
    names = {str(a.id): a.name for a in await agent_access.visible_agents(owner)}
    for row in result['by_agent']:
        row['agent_name'] = names.get(row['agent_id']) or ('Deleted agent' if row['agent_id'] else 'Other')
    try:
        from cognitrix.usage import caps

        result['spending_cap'] = await caps.status(owner)
    except Exception:
        result['spending_cap'] = None
    return result


# --- Coding agent CLIs: plan limits (usage/harness_limits.py) -------------------------

@usage_api.get('/harness-limits')
async def get_harness_limits(refresh: bool = Query(False), force: bool = Query(False),
                             ctx: AuthContext = Depends(jwt_only)):
    """Each coding agent CLI on this computer: its plan and how much of each
    limit window is used. ``refresh`` asks the CLIs again (at most once a
    minute each, unless ``force``)."""
    from cognitrix.tools.utils import HostProcessMode, signed_in_host_process_mode
    from cognitrix.usage import harness_limits

    # A shared server never runs the CLIs for signed-in people, so readings
    # of its own CLIs aren't theirs to see; their own sandbox's are.
    local = signed_in_host_process_mode() != HostProcessMode.DENY
    person = sandbox_person(ctx)
    plan_clis = harness_limits.sandbox_plan_clis(person)
    if refresh or force:
        jobs = [harness_limits.refresh_sandbox(person, force=force)] if plan_clis else []
        if local:
            jobs.append(harness_limits.refresh(force=force))
        await asyncio.gather(*jobs)
    return harness_limits.snapshot(local=local, owner=harness_limits.sandbox_owner(person) if plan_clis else '',
                                   sandbox_clis=plan_clis)


def sandbox_person(ctx: AuthContext) -> str:
    """The key the sandbox computer uses for this person (routes/computer_sandbox.py)."""
    user = ctx.user
    return str(getattr(user, 'id', None) or getattr(user, 'email', 'anon'))


@usage_api.get('/harness-limits/fallbacks')
async def get_harness_fallbacks(provider: str = Query(..., max_length=40), model: str = Query('', max_length=200),
                                ctx: AuthContext = Depends(jwt_only)):
    """What a chat on this CLI can use while its limit is out: another plan, or the same model on an API key."""
    import asyncio

    from fastapi import HTTPException

    from cognitrix.providers import harness
    from cognitrix.tools.utils import HostProcessMode, signed_in_host_process_mode
    from cognitrix.usage import harness_limits

    key = provider.strip().lower()
    if key not in harness.HARNESSES or signed_in_host_process_mode() == HostProcessMode.DENY:
        raise HTTPException(status_code=404, detail='Not a coding agent CLI')
    return await asyncio.to_thread(harness_limits.fallbacks, key, model, agent_access.owner_key(ctx.user))


class HoldBody(BaseModel):
    session_id: str = Field(..., max_length=100)
    turn: int = Field(..., ge=0, le=1_000_000)
    """The failed turn, counted as rewind counts (the person's n-th message)."""
    expected: str = Field(..., min_length=1, max_length=100_000)
    """That message's text as the page shows it: it must still be the chat's last, unanswered turn."""
    provider: str = Field('', max_length=60)
    """The model the chat runs on now; pinned with the message (the agent's own if empty)."""
    model: str = Field('', max_length=200)
    at: str | None = Field(None, max_length=60)
    """When to send (ISO). Empty: when the limit on that model resets."""


@usage_api.post('/harness-limits/waiting')
async def hold_message(body: HoldBody, ctx: AuthContext = Depends(jwt_only)):
    """Send the chat's failed turn again once its CLI's limit resets."""
    from datetime import UTC, datetime, timedelta

    from fastapi import HTTPException

    from cognitrix.providers import harness
    from cognitrix.providers.base import build_turn_llm
    from cognitrix.session_ownership import (
        OwnershipConflict,
        OwnershipNotFound,
        principal_key,
        require_active_owned,
    )
    from cognitrix.sessions.base import Session
    from cognitrix.usage import harness_limits

    # The same check as sending a message now: an active chat this person
    # owns (not a task attempt's saved transcript, which they may only read).
    user_key = principal_key(ctx.user)
    try:
        binding = await require_active_owned(body.session_id, user_key)
    except (OwnershipNotFound, OwnershipConflict):
        raise HTTPException(status_code=404, detail='Chat not found') from None
    if not ctx.agent_allowed(binding.agent_id):
        raise HTTPException(status_code=403, detail='API key not allowed for this session agent')
    session = await Session.get(body.session_id)
    if session is None or str(session.agent_id or '') != binding.agent_id or session.task_id or session.run_id:
        raise HTTPException(status_code=404, detail='Chat not found')
    pending = harness_limits.failed_turn(list(session.chat or []))
    if pending is None or pending[0] != body.turn or not body.expected.strip().startswith(pending[1].strip()):
        raise HTTPException(status_code=409, detail='That message already has an answer, or the chat moved on.')

    agent = await agent_access.find_visible_agent(agent_access.owner_key(ctx.user), agent_id=binding.agent_id)
    agent_llm = getattr(agent, 'llm', None)
    # Pin what the chat is on now, the agent's own model included: a later
    # change to the agent mustn't move a message held for this plan.
    own = (str(getattr(agent_llm, 'provider', '') or '').lower(), str(getattr(agent_llm, 'model', '') or ''))
    picked = (body.provider.strip().lower(), body.model.strip()) if body.provider.strip() else own
    if picked != own:
        try:
            build_turn_llm(agent_llm, *picked)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    when = harness_limits.parse_time(body.at) if body.at else None
    if when is None:
        if not harness.is_harness(picked[0]):
            raise HTTPException(status_code=400, detail="This chat isn't on a coding agent CLI.")
        when = harness_limits.back_at(picked[0], picked[1])
        if when is None:
            raise HTTPException(status_code=400, detail='No reset time is known yet. Pick a time.')
    now = datetime.now(UTC)
    if when < now:
        when = now + timedelta(seconds=5)
    if when > now + timedelta(days=31):
        raise HTTPException(status_code=400, detail='Pick a time within a month.')
    try:
        # A minute's grace: the plan's clock and this computer's can differ a little.
        item = harness_limits.add_waiting(
            user_key=agent_access.owner_key(ctx.user), session_id=str(session.id), agent_id=binding.agent_id,
            text=pending[1], at=when + timedelta(minutes=1), provider=picked[0], model=picked[1],
            turn=pending[0], generation=int(getattr(binding, 'generation', 0) or 0))
    except harness_limits.WaitingFull as exc:
        raise HTTPException(status_code=429, detail=str(exc)) from exc
    return harness_limits._public(item)


@usage_api.get('/harness-limits/waiting')
async def list_held(session_id: str | None = Query(None, max_length=100), ctx: AuthContext = Depends(jwt_only)):
    from cognitrix.usage import harness_limits

    return {'waiting': harness_limits.waiting_for(agent_access.owner_key(ctx.user), session_id)}


@usage_api.delete('/harness-limits/waiting/{item_id}')
async def cancel_held(item_id: str, ctx: AuthContext = Depends(jwt_only)):
    from fastapi import HTTPException

    from cognitrix.usage import harness_limits

    if not harness_limits.cancel_waiting(agent_access.owner_key(ctx.user), item_id):
        raise HTTPException(status_code=404, detail='Not found')
    return {'ok': True}
