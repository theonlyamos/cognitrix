"""Push notifications to a person's browsers and installed web apps.

``GET /push`` says whether push is on for this server, the key a browser
subscribes with, and which browsers this person already switched on.
``POST /push/subscriptions`` saves a browser, ``DELETE`` forgets one,
``PUT /push/muted`` sets which kinds of event a browser doesn't want,
``PUT /push/presence`` says whether a Cognitrix window is in front of the
person (and which chat), and ``POST /push/test`` sends a test. Browser
sessions only.
"""
from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from cognitrix.agents import access as agent_access
from cognitrix.common import webpush
from cognitrix.common.security import AuthContext, jwt_only
from cognitrix.models.push_subscription import PushSubscription

push_api = APIRouter(prefix='/push')


class SubscriptionKeys(BaseModel):
    p256dh: str = Field(min_length=20, max_length=200)
    auth: str = Field(min_length=8, max_length=100)


EventName = Annotated[str, Field(max_length=40)]


class SubscriptionBody(BaseModel):
    endpoint: str = Field(min_length=10, max_length=2000)
    keys: SubscriptionKeys
    label: str = Field(default='', max_length=80)
    muted: list[EventName] = Field(default_factory=list, max_length=20)


class EndpointBody(BaseModel):
    endpoint: str = Field(min_length=10, max_length=2000)


class MutedBody(EndpointBody):
    muted: list[EventName] = Field(default_factory=list, max_length=20)


class PresenceBody(BaseModel):
    endpoint: str = Field(min_length=1, max_length=2048)
    focused: bool
    session_id: str | None = Field(default=None, max_length=128)


def _muted(values: list[str]) -> list[str]:
    """Known event names only, each once, in a steady order."""
    return sorted({v for v in values if v in webpush.EVENTS})


def _row(row: PushSubscription) -> dict[str, Any]:
    return {'id': str(row.id), 'label': row.label or 'Browser', 'endpoint': row.endpoint,
            'muted': list(getattr(row, 'muted', None) or [])}


@push_api.get('')
async def push_state(ctx: AuthContext = Depends(jwt_only)) -> dict[str, Any]:
    if not webpush.enabled():
        return {'available': False, 'public_key': '', 'subscriptions': []}
    rows = await PushSubscription.find({'user_id': agent_access.owner_key(ctx.user)}) or []
    return {'available': True, 'public_key': webpush.public_key(), 'subscriptions': [_row(r) for r in rows]}


@push_api.post('/subscriptions')
async def subscribe(body: SubscriptionBody, ctx: AuthContext = Depends(jwt_only)) -> dict[str, Any]:
    if not webpush.enabled():
        raise HTTPException(status_code=400, detail='Push notifications are turned off on this server.')
    if not webpush.endpoint_allowed(body.endpoint):
        raise HTTPException(status_code=400, detail="This browser's push service isn't one Cognitrix knows.")
    try:
        if len(webpush.b64url_decode(body.keys.p256dh)) != 65 or len(webpush.b64url_decode(body.keys.auth)) != 16:
            raise ValueError
    except Exception:
        raise HTTPException(status_code=400, detail="The browser's push keys look wrong.") from None
    user_key = agent_access.owner_key(ctx.user)
    # Checked before anything is deleted: a refused request changes nothing.
    # This browser's own row is replaced, so it doesn't count.
    rows = await PushSubscription.find({'user_id': user_key}) or []
    others = [r for r in rows if r.endpoint != body.endpoint]
    if len(others) >= webpush.MAX_SUBSCRIPTIONS_PER_USER:
        raise HTTPException(status_code=400, detail='Too many browsers are switched on. Turn one off first.')
    # The same browser subscribing again (or after another person signed in
    # on it) replaces the old row.
    await PushSubscription.delete_many({'endpoint': body.endpoint})
    row = PushSubscription(
        user_id=user_key, endpoint=body.endpoint, p256dh=body.keys.p256dh, auth=body.keys.auth,
        label=' '.join(body.label.split()), muted=_muted(body.muted))
    await row.save()
    return _row(row)


@push_api.put('/muted')
async def set_muted(body: MutedBody, ctx: AuthContext = Depends(jwt_only)) -> dict[str, Any]:
    """The events this browser doesn't want pushed (Settings › Notifications
    on that browser). Unknown names are dropped."""
    user_key = agent_access.owner_key(ctx.user)
    rows = await PushSubscription.find({'user_id': user_key, 'endpoint': body.endpoint}) or []
    if not rows:
        raise HTTPException(status_code=404, detail='Push is not on for this browser.')
    muted = _muted(body.muted)
    for row in rows:
        await PushSubscription.update_one({'id': row.id}, {'muted': muted})
    return {'muted': muted}


@push_api.put('/presence')
async def set_presence(body: PresenceBody, ctx: AuthContext = Depends(jwt_only)) -> dict[str, bool]:
    """An open page says whether it is in front of the person, and which chat
    it shows. Pushes skip a browser in front (it shows its own notice) and a
    reply to a chat that is open in front. Reported again every few seconds;
    a report counts for ``webpush.PRESENCE_TTL_SECONDS``."""
    webpush.set_presence(agent_access.owner_key(ctx.user), body.endpoint, body.focused, body.session_id)
    return {'focused': body.focused}


@push_api.post('/unsubscribe')
async def unsubscribe(body: EndpointBody, ctx: AuthContext = Depends(jwt_only)) -> dict[str, str]:
    user_key = agent_access.owner_key(ctx.user)
    await PushSubscription.delete_many({'user_id': user_key, 'endpoint': body.endpoint})
    webpush.clear_presence(user_key, body.endpoint)
    return {'message': 'Turned off'}


@push_api.delete('/subscriptions/{subscription_id}')
async def remove(subscription_id: str, ctx: AuthContext = Depends(jwt_only)) -> dict[str, str]:
    row = await PushSubscription.get(subscription_id)
    if row is None or row.user_id != agent_access.owner_key(ctx.user):
        raise HTTPException(status_code=404, detail='Not found')
    await PushSubscription.delete_many({'id': row.id})
    webpush.clear_presence(row.user_id, row.endpoint)
    return {'message': 'Turned off'}


@push_api.post('/test')
async def test(ctx: AuthContext = Depends(jwt_only)) -> dict[str, int]:
    sent = await webpush.send_to_user(
        agent_access.owner_key(ctx.user), 'Cognitrix', 'Push notifications are working.', url='/notifications', tag='test')
    if not sent:
        raise HTTPException(
            status_code=400,
            detail='No browser accepted the test. Turn push off and on again on this device.')
    return {'sent': sent}


class ApprovalActionBody(BaseModel):
    token: str = Field(min_length=20, max_length=2000)
    approved: bool


@push_api.post('/approval')
async def approval_action(body: ApprovalActionBody) -> dict[str, str]:
    """Approve or Deny pressed on a notification. The service worker has no
    sign-in, so the signed token the notification carries is the proof."""
    from cognitrix.safety import approval_alerts

    outcome = await approval_alerts.answer_with_token(body.token, body.approved)
    if outcome == 'invalid':
        raise HTTPException(status_code=403, detail='This notification has expired. Open Cognitrix to answer.')
    if outcome == 'needs_device':
        raise HTTPException(status_code=409, detail='Open Cognitrix and approve this on its card there.')
    if outcome == 'gone':
        raise HTTPException(status_code=409, detail='This request was already answered or has ended.')
    return {'status': outcome}
