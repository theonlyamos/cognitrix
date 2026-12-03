"""Usage: how many tokens the signed-in person's agents used and roughly what
that cost. Browser sessions only.
"""
from __future__ import annotations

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
    from cognitrix.usage import harness_limits

    if refresh or force:
        await harness_limits.refresh(force=force)
    return harness_limits.snapshot()


@usage_api.get('/harness-limits/fallbacks')
async def get_harness_fallbacks(provider: str = Query(..., max_length=40), model: str = Query('', max_length=200),
                                ctx: AuthContext = Depends(jwt_only)):
    """What a chat on this CLI can use while its limit is out: another plan, or the same model on an API key."""
    import asyncio

    from fastapi import HTTPException

    from cognitrix.providers import harness
    from cognitrix.usage import harness_limits

    key = provider.strip().lower()
    if key not in harness.HARNESSES:
        raise HTTPException(status_code=404, detail='Not a coding agent CLI')
    return await asyncio.to_thread(harness_limits.fallbacks, key, model)


class HoldBody(BaseModel):
    session_id: str = Field(..., max_length=100)
    text: str = Field(..., min_length=1, max_length=100_000)
    at: str | None = Field(None, max_length=60)
    """When to send (ISO). Empty: when the chat's CLI limit resets."""
    provider: str = Field('', max_length=60)
    """The model the chat runs on now (a model picked for the chat), if not the agent's own."""
    model: str = Field('', max_length=200)


@usage_api.post('/harness-limits/waiting')
async def hold_message(body: HoldBody, ctx: AuthContext = Depends(jwt_only)):
    """Send this message in the chat once its CLI's limit resets."""
    from datetime import UTC, datetime, timedelta

    from fastapi import HTTPException

    from cognitrix.api.routes.sessions import _load_authorized_session
    from cognitrix.providers import harness
    from cognitrix.providers.base import build_turn_llm
    from cognitrix.usage import harness_limits

    binding, session = await _load_authorized_session(body.session_id, ctx)
    agent = await agent_access.find_visible_agent(agent_access.owner_key(ctx.user), agent_id=binding.agent_id)
    agent_llm = getattr(agent, 'llm', None)
    # The chat's own model when one was picked for it: its CLI's limit, and it's
    # what the message goes out on.
    picked = (body.provider.strip().lower(), body.model.strip())
    own = (str(getattr(agent_llm, 'provider', '') or '').lower(), str(getattr(agent_llm, 'model', '') or ''))
    if not all(picked) or picked == own:
        picked = ('', '')
    if picked[0]:
        try:
            build_turn_llm(agent_llm, *picked)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    key = picked[0] or own[0]
    when = harness_limits.parse_time(body.at) if body.at else None
    if when is None:
        if not harness.is_harness(key):
            raise HTTPException(status_code=400, detail="This chat isn't on a coding agent CLI.")
        when = harness_limits.back_at(key)
        if when is None:
            raise HTTPException(status_code=400, detail='No reset time is known yet. Pick a time.')
    now = datetime.now(UTC)
    if when < now:
        when = now + timedelta(seconds=5)
    if when > now + timedelta(days=31):
        raise HTTPException(status_code=400, detail='Pick a time within a month.')
    # A minute's grace: the plan's clock and this computer's can differ a little.
    item = harness_limits.add_waiting(user_key=agent_access.owner_key(ctx.user), session_id=str(session.id),
                                      agent_id=binding.agent_id, text=body.text, at=when + timedelta(minutes=1),
                                      provider=picked[0], model=picked[1])
    return {k: v for k, v in item.items() if k != 'user_key'}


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
