"""App self-control Undo API routes (``/api/v1/app-control/undo/*``).

All endpoints require a signed-in browser session (``Depends(jwt_only)``).
"""
from __future__ import annotations

from fastapi import APIRouter, Body, Depends, HTTPException

from cognitrix.agents import access as agent_access
from cognitrix.app_control import undo as undo_store
from cognitrix.app_control.models import UndoBatchStatusRequest, UndoExecuteRequest
from cognitrix.common.security import AuthContext, jwt_only

app_control_api = APIRouter(prefix='/app-control')


def _owner(ctx: AuthContext) -> str:
    return agent_access.owner_key(ctx.user)


@app_control_api.get('/undo')
async def list_pending_undos(
    session_id: str | None = None,
    ctx: AuthContext = Depends(jwt_only),
):
    items = await undo_store.list_pending(_owner(ctx), session_id=session_id)
    return {'items': items}


# Registered before /undo/{undo_id} so FastAPI never treats "status" as an undo_id.
@app_control_api.post('/undo/status')
async def undo_batch_status(
    body: UndoBatchStatusRequest,
    ctx: AuthContext = Depends(jwt_only),
):
    states = await undo_store.batch_status(_owner(ctx), body.undo_ids)
    return {'states': states}


@app_control_api.post('/undo/{undo_id}')
async def execute_undo_route(
    undo_id: str,
    body: UndoExecuteRequest | None = Body(default=None),
    ctx: AuthContext = Depends(jwt_only),
):
    force = bool(body.force) if body is not None else False
    is_admin = await agent_access.is_admin(ctx.user)
    actor = str(getattr(ctx.user, 'email', '') or getattr(ctx.user, 'name', '') or '')
    try:
        return await undo_store.execute_undo(
            undo_id,
            user_id=_owner(ctx),
            is_admin=is_admin,
            force=force,
            actor=actor,
        )
    except undo_store.UndoNotFound:
        raise HTTPException(status_code=404, detail='Undo record not found.') from None
    except undo_store.UndoForbidden:
        raise HTTPException(
            status_code=403,
            detail='Admin access is required to undo this change.',
        ) from None
    except undo_store.UndoExpired:
        raise HTTPException(
            status_code=410,
            detail={
                'message': 'This undo window has expired.',
                'code': 'expired',
            },
        ) from None
    except undo_store.UndoInProgress:
        raise HTTPException(
            status_code=409,
            detail={
                'message': 'This undo is already in progress.',
                'code': 'undo_in_progress',
            },
        ) from None
    except undo_store.UndoStale as exc:
        raise HTTPException(
            status_code=409,
            detail={
                'message': 'Changed since then — review before reverting.',
                'code': 'stale_undo',
                'current': exc.current,
                'saved_before': exc.saved_before,
                'stage_link': exc.stage_link,
            },
        ) from None
    except undo_store.UndoConflict as exc:
        raise HTTPException(
            status_code=409,
            detail={
                'message': str(exc),
                'code': 'undo_conflict',
            },
        ) from None
    except undo_store.UndoError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
