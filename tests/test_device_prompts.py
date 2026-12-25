"""Pending approvals and questions forwarded from a device running a chat."""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from cognitrix.api.routes import agents, credentials
from cognitrix.devices import turns
from cognitrix.safety.approval_gate import DEVICE_BOUND_CATEGORY


def request(**data):
    return SimpleNamespace(json=AsyncMock(return_value=data))


@pytest.fixture
def forward(monkeypatch):
    """Run checks while the sender is displaying a real forwarded prompt."""
    owner = SimpleNamespace(id='chat-owner')
    chat = SimpleNamespace(id='chat', agent_id='agent', user_id=owner.id, save=AsyncMock())
    service = SimpleNamespace(engine=SimpleNamespace(owner=owner.id))
    monkeypatch.setattr(turns, 'sync', lambda: service)
    monkeypatch.setattr(turns, 'name_of', lambda _: 'Laptop')
    monkeypatch.setattr(turns, 'members', lambda: {'device-id': {}})

    async def run(event, check):
        shown = []
        calls = []

        async def emit(item):
            shown.append(item)

        async def call(device, operation, args, *, on_event=None, timeout=None, sync_first=False):
            if operation == 'chat_turn':
                await on_event(event)
                await check(owner, shown, calls, on_event)
                return {'type': 'turn_complete'}
            calls.append((operation, args))
            return True

        service.call = call
        terminal = await turns.forward('device-id', chat, 'hi', emit)
        assert terminal['type'] == 'turn_complete' and shown
        assert not turns.pending_remote(owner.id, event['type'].removesuffix('_request'), event['request_id'])

    return run


async def test_approval_checks_account_and_kind_before_relaying_seen_or_answer(forward):
    event = {'type': 'approval_request', 'request_id': 'approval-1'}
    other = SimpleNamespace(id='other-person')
    auth = SimpleNamespace(sid='signed-in-browser')
    action = request(request_id='approval-1', approved=True)
    seen = request(request_id='approval-1')

    async def check(owner, shown, calls, on_event):
        with pytest.raises(HTTPException) as denied:
            await agents.approval_endpoint(action, other, auth)
        assert denied.value.status_code == 404
        with pytest.raises(HTTPException) as wrong_kind:
            await agents.question_endpoint(request(request_id='approval-1', action='cancel'), owner)
        assert wrong_kind.value.status_code == 404
        with pytest.raises(HTTPException) as hidden:
            await agents.approval_seen_endpoint(seen, other)
        assert hidden.value.status_code == 404
        assert not calls
        assert await agents.approval_seen_endpoint(seen, owner) == {'status': 'seen'}
        assert await agents.approval_endpoint(action, owner, auth) == {'status': 'resolved'}
        assert [op for op, _ in calls] == ['approval_seen', 'approval']
        assert not turns.pending_remote(owner.id, 'approval', 'approval-1')

    await forward(event, check)


async def test_stopping_question_timer_keeps_the_route_until_answered(forward):
    event = {'type': 'question_request', 'request_id': 'question-1'}

    async def check(owner, shown, calls, on_event):
        await agents.question_endpoint(request(request_id='question-1', action='stop_timer'), owner)
        assert turns.pending_remote(owner.id, 'question', 'question-1')
        await agents.question_endpoint(request(request_id='question-1', action='answer', text='Yes'), owner)
        assert not turns.pending_remote(owner.id, 'question', 'question-1')
        assert [args['action'] for _, args in calls] == ['stop_timer', 'answer']

    await forward(event, check)


@pytest.mark.parametrize('kind,metadata', [
    ('approval', {'categories': [DEVICE_BOUND_CATEGORY]}),
    ('approval', {'categories': ['app_control']}),
    ('question', {'secret': {'name': 'account', 'kind': 'token'}}),
])
async def test_runner_only_cards_direct_the_owner_to_the_runner(forward, kind, metadata):
    event = {'type': f'{kind}_request', 'request_id': 'on-runner', **metadata}

    async def check(owner, shown, calls, on_event):
        assert shown[0]['answer_on_device'] == 'Laptop'
        with pytest.raises(HTTPException) as redirect:
            if kind == 'approval':
                await agents.approval_endpoint(request(request_id='on-runner', approved=True),
                                               owner, SimpleNamespace(sid='local-only'))
            else:
                await credentials.answer_sign_in_request('on-runner', credentials.SignInAnswer(value='example'),
                                                         SimpleNamespace(user=owner))
        assert redirect.value.status_code == 409 and 'Laptop' in redirect.value.detail
        assert not await turns.answer(owner.id, kind, 'on-runner', {})
        assert not calls
        decline = {'approved': False} if kind == 'approval' else {'action': 'cancel'}
        assert await turns.answer(owner.id, kind, 'on-runner', decline)
        assert calls == [(kind, {'request_id': 'on-runner', **decline})]
        await on_event({'type': f'{kind}_resolved', 'request_id': 'on-runner'})
        assert not turns.pending_remote(owner.id, kind, 'on-runner')

    await forward(event, check)
