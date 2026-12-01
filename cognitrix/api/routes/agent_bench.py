"""An agent's test bench: example requests, test runs and their results.

See ``cognitrix/agents/bench.py``.
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from cognitrix.agents import access as agent_access
from cognitrix.agents import bench
from cognitrix.common.security import AuthContext, jwt_only

agent_bench_api = APIRouter(prefix='/agents', dependencies=[Depends(jwt_only)])


def _me(ctx: AuthContext) -> str:
    return agent_access.owner_key(ctx.user)


async def _agent(agent_id: str, ctx: AuthContext):
    agent = await agent_access.find_visible_agent(_me(ctx), agent_id=agent_id)
    if agent is None:
        raise HTTPException(status_code=404, detail='Agent not found')
    if not await agent_access.can_edit(agent, ctx.user):
        raise HTTPException(status_code=403, detail='Only people who can edit this agent can test it')
    return agent


async def _view(agent: Any, ctx: AuthContext) -> dict[str, Any]:
    return {
        'cases': [bench.public_case(c) for c in await bench.cases_for(_me(ctx), str(agent.id))],
        'runs': [bench.public_run(r) for r in await bench.runs_for(_me(ctx), str(agent.id))],
        'max_cases': bench.MAX_CASES,
        'pass_score': bench.PASS_SCORE,
    }


class CaseBody(BaseModel):
    prompt: str
    done_when: str = ''


class RunBody(BaseModel):
    proposed: dict[str, Any] | None = None


@agent_bench_api.get('/{agent_id}/bench')
async def get_bench(agent_id: str, ctx: AuthContext = Depends(jwt_only)):
    return await _view(await _agent(agent_id, ctx), ctx)


@agent_bench_api.post('/{agent_id}/bench/cases')
async def add_case(agent_id: str, body: CaseBody, ctx: AuthContext = Depends(jwt_only)):
    agent = await _agent(agent_id, ctx)
    try:
        await bench.add_case(_me(ctx), str(agent.id), body.prompt, body.done_when)
    except bench.BenchError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return await _view(agent, ctx)


@agent_bench_api.delete('/{agent_id}/bench/cases/{case_id}')
async def remove_case(agent_id: str, case_id: str, ctx: AuthContext = Depends(jwt_only)):
    agent = await _agent(agent_id, ctx)
    if not await bench.remove_case(_me(ctx), str(agent.id), case_id):
        raise HTTPException(status_code=404, detail='Request not found')
    return await _view(agent, ctx)


@agent_bench_api.post('/{agent_id}/bench/run')
async def start_run(agent_id: str, body: RunBody, ctx: AuthContext = Depends(jwt_only)):
    agent = await _agent(agent_id, ctx)
    try:
        await bench.start(_me(ctx), agent, body.proposed)
    except bench.BenchError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return await _view(agent, ctx)


@agent_bench_api.post('/{agent_id}/bench/runs/{run_id}/stop')
async def stop_run(agent_id: str, run_id: str, ctx: AuthContext = Depends(jwt_only)):
    agent = await _agent(agent_id, ctx)
    if not any(str(r.id) == run_id for r in await bench.runs_for(_me(ctx), str(agent.id), 20)):
        raise HTTPException(status_code=404, detail='Run not found')
    bench.stop(run_id)
    return await _view(agent, ctx)
