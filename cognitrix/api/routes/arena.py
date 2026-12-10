"""Arena: contenders answer the same prompt side by side, the person votes.

GET    /api/arena/options                    agents, models and coding CLIs to pick from
GET    /api/arena/matches                    my matches, newest first
POST   /api/arena/matches                    start a match
GET    /api/arena/matches/{id}               one match, with answers being written
POST   /api/arena/matches/{id}/follow-up     another round for every contender
POST   /api/arena/matches/{id}/vote          vote on a round (a letter, tie, bad, or '' to take it back)
POST   /api/arena/matches/{id}/judge         ask the judge model about a round
POST   /api/arena/matches/{id}/rematch           the same lineup and first prompt again
POST   /api/arena/matches/{id}/stop          stop the round being answered
POST   /api/arena/matches/{id}/merge         code: merge a contender's branch, remove the copies
GET    /api/arena/matches/{id}/diff/{label} code: what a contender changed
POST   /api/arena/matches/{id}/discard       code: remove every copy, merge nothing
DELETE /api/arena/matches/{id}
GET    /api/arena/leaderboard?category=      my ratings
GET    /api/arena/sets, POST /api/arena/sets, PUT/DELETE /api/arena/sets/{id}
POST   /api/arena/sets/{id}/run              run every prompt as a judged match

See ``cognitrix/arena/service.py``.
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from cognitrix.agents import access as agent_access
from cognitrix.arena import service
from cognitrix.common.security import AuthContext, jwt_only

arena_api = APIRouter(prefix='/arena')


class Contender(BaseModel):
    agent_id: str = ''
    model: str = ''
    """'' for the agent's own model, else provider/model (a coding CLI is a provider)."""


class NewMatch(BaseModel):
    prompt: str
    contenders: list[Contender]
    kind: str = 'chat'
    blind: bool = True
    judge: str = 'off'
    category: str = ''
    folder: str = ''
    test_command: str = ''
    title: str = ''


class FollowUp(BaseModel):
    text: str


class Vote(BaseModel):
    round: int
    choice: str = ''


class RoundRef(BaseModel):
    round: int


class Pick(BaseModel):
    label: str
    commit: str = ''
    """The commit the person looked at: the merge is refused when the contender's change is newer."""


class PromptSet(BaseModel):
    name: str
    prompts: list[str] | str
    category: str = 'general'


class RunSet(BaseModel):
    contenders: list[Contender]


def _owner(ctx: AuthContext) -> str:
    return agent_access.owner_key(ctx.user)


def _fail(exc: service.ArenaError) -> HTTPException:
    missing = exc.code.endswith('_not_found')
    return HTTPException(status_code=404 if missing else 400, detail=exc.message)


def _specs(contenders: list[Contender]) -> list[dict[str, Any]]:
    return [c.model_dump() for c in contenders][:8]


@arena_api.get('/options')
async def arena_options(ctx: AuthContext = Depends(jwt_only)):
    return await service.options(_owner(ctx))


@arena_api.get('/matches')
async def list_matches(ctx: AuthContext = Depends(jwt_only)):
    return {'matches': [service.match_summary(m) for m in (await service.matches_of(_owner(ctx)))[:200]]}


@arena_api.post('/matches')
async def new_match(body: NewMatch, ctx: AuthContext = Depends(jwt_only)):
    try:
        match = await service.start_match(
            _owner(ctx), prompt=body.prompt, contenders=_specs(body.contenders), kind=body.kind, blind=body.blind,
            judge=body.judge, category=body.category, folder=body.folder, test_command=body.test_command,
            title=body.title)
    except service.ArenaError as exc:
        raise _fail(exc) from None
    return service.public_match(await service.get_match(_owner(ctx), str(match.id)) or match)


async def _view(ctx: AuthContext, match_id: str) -> dict[str, Any]:
    match = await service.get_match(_owner(ctx), match_id)
    if match is None:
        raise HTTPException(status_code=404, detail='Match not found')
    return service.public_match(match)


@arena_api.get('/matches/{match_id}')
async def get_match(match_id: str, ctx: AuthContext = Depends(jwt_only)):
    return await _view(ctx, match_id)


@arena_api.post('/matches/{match_id}/follow-up')
async def follow_up(match_id: str, body: FollowUp, ctx: AuthContext = Depends(jwt_only)):
    try:
        await service.follow_up(_owner(ctx), match_id, body.text)
    except service.ArenaError as exc:
        raise _fail(exc) from None
    return await _view(ctx, match_id)


@arena_api.post('/matches/{match_id}/vote')
async def vote(match_id: str, body: Vote, ctx: AuthContext = Depends(jwt_only)):
    try:
        await service.vote(_owner(ctx), match_id, body.round, body.choice)
    except service.ArenaError as exc:
        raise _fail(exc) from None
    return await _view(ctx, match_id)


@arena_api.post('/matches/{match_id}/judge')
async def judge(match_id: str, body: RoundRef, ctx: AuthContext = Depends(jwt_only)):
    try:
        await service.request_judge(_owner(ctx), match_id, body.round)
    except service.ArenaError as exc:
        raise _fail(exc) from None
    return await _view(ctx, match_id)


@arena_api.post('/matches/{match_id}/rematch')
async def rematch(match_id: str, ctx: AuthContext = Depends(jwt_only)):
    try:
        match = await service.rematch(_owner(ctx), match_id)
    except service.ArenaError as exc:
        raise _fail(exc) from None
    return await _view(ctx, str(match.id))


@arena_api.post('/matches/{match_id}/stop')
async def stop(match_id: str, ctx: AuthContext = Depends(jwt_only)):
    try:
        await service.stop(_owner(ctx), match_id)
    except service.ArenaError as exc:
        raise _fail(exc) from None
    return await _view(ctx, match_id)


@arena_api.post('/matches/{match_id}/merge')
async def merge(match_id: str, body: Pick, ctx: AuthContext = Depends(jwt_only)):
    try:
        ok, summary = await service.merge(_owner(ctx), match_id, body.label, body.commit)
    except service.ArenaError as exc:
        raise _fail(exc) from None
    if not ok:
        raise HTTPException(status_code=409, detail=summary)
    return {**await _view(ctx, match_id), 'merge_summary': summary}


@arena_api.get('/matches/{match_id}/diff/{label}')
async def diff(match_id: str, label: str, ctx: AuthContext = Depends(jwt_only)):
    try:
        text = await service.diff_of(_owner(ctx), match_id, label.upper()[:1])
    except service.ArenaError as exc:
        raise _fail(exc) from None
    return {'label': label.upper()[:1], 'diff': text}


@arena_api.post('/matches/{match_id}/discard')
async def discard(match_id: str, ctx: AuthContext = Depends(jwt_only)):
    try:
        await service.discard(_owner(ctx), match_id)
    except service.ArenaError as exc:
        raise _fail(exc) from None
    return await _view(ctx, match_id)


@arena_api.delete('/matches/{match_id}')
async def delete_match(match_id: str, ctx: AuthContext = Depends(jwt_only)):
    try:
        await service.delete(_owner(ctx), match_id)
    except service.ArenaError as exc:
        raise _fail(exc) from None
    return {'deleted': True}


@arena_api.get('/leaderboard')
async def leaderboard(category: str = '', ctx: AuthContext = Depends(jwt_only)):
    return await service.leaderboard(_owner(ctx), category)


@arena_api.get('/sets')
async def list_sets(ctx: AuthContext = Depends(jwt_only)):
    return {'sets': [service.public_set(s) for s in await service.sets_of(_owner(ctx))]}


@arena_api.post('/sets')
async def new_set(body: PromptSet, ctx: AuthContext = Depends(jwt_only)):
    try:
        row = await service.save_set(_owner(ctx), name=body.name, prompts=body.prompts, category=body.category)
    except service.ArenaError as exc:
        raise _fail(exc) from None
    return service.public_set(row)


@arena_api.put('/sets/{set_id}')
async def edit_set(set_id: str, body: PromptSet, ctx: AuthContext = Depends(jwt_only)):
    try:
        row = await service.save_set(_owner(ctx), name=body.name, prompts=body.prompts, category=body.category,
                                     set_id=set_id)
    except service.ArenaError as exc:
        raise _fail(exc) from None
    return service.public_set(row)


@arena_api.delete('/sets/{set_id}')
async def remove_set(set_id: str, ctx: AuthContext = Depends(jwt_only)):
    try:
        await service.delete_set(_owner(ctx), set_id)
    except service.ArenaError as exc:
        raise _fail(exc) from None
    return {'deleted': True}


@arena_api.post('/sets/{set_id}/run')
async def run_set(set_id: str, body: RunSet, ctx: AuthContext = Depends(jwt_only)):
    try:
        state = await service.run_set(_owner(ctx), set_id, _specs(body.contenders))
    except service.ArenaError as exc:
        raise _fail(exc) from None
    return {'last_run': state}
