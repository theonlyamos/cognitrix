import asyncio
import json
import types

import pytest

import cognitrix.api.routes.agents as agent_routes
from cognitrix.questions.broker import (
    QuestionTurnContext,
    ask_question,
    question_turn_ctx,
    resolve_question,
)
from cognitrix.questions.models import QuestionSpec
from cognitrix.utils.sse import SSEManager, get_sse_manager


class JsonRequest:
    def __init__(self, payload):
        self.payload = payload

    async def json(self):
        return self.payload


class SSERequest:
    async def is_disconnected(self):
        return False


async def _pending_question(user_key='user-1', stream_id='stream-1'):
    emitted = []

    async def emit(event):
        emitted.append(event)

    token = question_turn_ctx.set(QuestionTurnContext(
        emit=emit,
        session_id='session-1',
        stream_id=stream_id,
        user_key=user_key,
    ))
    task = asyncio.create_task(ask_question(QuestionSpec.from_tool_args(
        prompt='Continue?',
        options=[{'id': 'yes', 'label': 'Yes'}, {'id': 'no', 'label': 'No'}],
        recommended_option_id='yes',
    )))
    await asyncio.sleep(0)
    question_turn_ctx.reset(token)
    return task, emitted[0]


@pytest.mark.asyncio
async def test_question_endpoint_resolves_only_the_owners_answer():
    task, event = await _pending_question()
    try:
        with pytest.raises(agent_routes.HTTPException) as denied:
            await agent_routes.question_endpoint(
                JsonRequest({
                    'request_id': event['request_id'],
                    'action': 'answer',
                    'option_id': 'yes',
                }),
                user=types.SimpleNamespace(id='intruder'),
            )
        assert denied.value.status_code == 404

        result = await agent_routes.question_endpoint(
            JsonRequest({
                'request_id': event['request_id'],
                'action': 'answer',
                'option_id': 'yes',
            }),
            user=types.SimpleNamespace(id='user-1'),
        )
        assert result == {'status': 'resolved'}
        assert (await task).option_id == 'yes'
    finally:
        if not task.done():
            await resolve_question(event['request_id'], 'user-1', 'cancel')


@pytest.mark.asyncio
@pytest.mark.parametrize('payload', [
    {'request_id': 'x', 'action': 'answer'},
    {'request_id': 'x', 'action': 'answer', 'option_id': 'a', 'text': 'both'},
    {'request_id': 'x', 'action': 'answer', 'option_id': 'a', 'auto_submitted': 'yes'},
    {'request_id': 'x', 'action': 'answer', 'option_id': 'a', 'auto_submitted': 1},
    {'request_id': 'x', 'action': 'cancel', 'text': 'not allowed'},
    {'request_id': 'x', 'action': 'cancel', 'auto_submitted': True},
    {'request_id': 'x', 'action': 'stop_timer', 'auto_submitted': False},
    {'request_id': 'x', 'action': 'unknown'},
    {'request_id': 'x', 'action': 'cancel', 'extra': True},
])
async def test_question_endpoint_rejects_malformed_actions(payload):
    with pytest.raises(agent_routes.HTTPException) as exc:
        await agent_routes.question_endpoint(
            JsonRequest(payload), user=types.SimpleNamespace(id='user-1'),
        )
    assert exc.value.status_code == 400


@pytest.mark.asyncio
async def test_stop_current_turn_cancels_pending_question():
    task, _ = await _pending_question()
    manager = SSEManager(types.SimpleNamespace(id='agent-1'))
    manager.user_key = 'user-1'
    manager.stream_id = 'stream-1'
    manager.begin_turn()

    assert manager.stop_current_turn()
    with pytest.raises(asyncio.CancelledError):
        await task


@pytest.mark.asyncio
async def test_reconnecting_stream_replays_pending_question_snapshot():
    task, event = await _pending_question()
    manager = get_sse_manager(
        'user-1', 'agent-1', types.SimpleNamespace(id='agent-1'),
        stream_id='stream-1',
    )
    response = await manager.sse_endpoint(SSERequest())
    try:
        replay = await asyncio.wait_for(anext(response.body_iterator), timeout=1)
        assert json.loads(replay['data']) == event
    finally:
        await resolve_question(event['request_id'], 'user-1', 'cancel')
        with pytest.raises(asyncio.CancelledError):
            await task
        await response.body_iterator.aclose()


@pytest.mark.asyncio
async def test_direct_sse_chat_binds_question_context(monkeypatch):
    captured = {}

    class Session:
        id = 'session-1'
        agent_id = 'agent-1'

        async def __call__(self, *args, **kwargs):
            captured['context'] = question_turn_ctx.get()

    manager = SSEManager(types.SimpleNamespace(id='agent-1', llm=object()))
    manager.user_key = 'user-1'
    manager.stream_id = 'stream-1'
    monkeypatch.setattr(manager, '_resolve_session', lambda _sid: asyncio.sleep(0, result=Session()))
    monkeypatch.setattr(
        'cognitrix.utils.sse.load_turn_document_capabilities',
        lambda *args, **kwargs: asyncio.sleep(0, result=()),
    )
    output_queue, terminal_event = manager._open_turn_output()

    await manager._process_chat_action(
        {
            'content': 'hello',
            'session_id': 'session-1',
            'execution_mode': 'chat',
        },
        output_queue,
        terminal_event,
    )

    assert captured['context'].session_id == 'session-1'
    assert captured['context'].stream_id == 'stream-1'
    assert captured['context'].user_key == 'user-1'


@pytest.mark.asyncio
async def test_question_endpoint_takes_the_cards_answers_list():
    task, event = await _pending_question()
    user = types.SimpleNamespace(id='user-1')
    try:
        with pytest.raises(agent_routes.HTTPException) as both:
            await agent_routes.question_endpoint(JsonRequest({
                'request_id': event['request_id'], 'action': 'answer',
                'option_id': 'yes', 'answers': [],
            }), user=user)
        assert both.value.status_code == 400
        result = await agent_routes.question_endpoint(JsonRequest({
            'request_id': event['request_id'], 'action': 'answer',
            'answers': [{'question_id': 'q1', 'option_ids': ['no']}],
        }), user=user)
        assert result == {'status': 'resolved'}
        assert (await task).option_id == 'no'
    finally:
        if not task.done():
            await resolve_question(event['request_id'], 'user-1', 'cancel')


@pytest.mark.asyncio
async def test_question_endpoint_auto_submitted_validation_and_remote_passthrough(monkeypatch):
    user = types.SimpleNamespace(id='user-1')
    emitted = []

    async def emit(event):
        emitted.append(event)

    token = question_turn_ctx.set(QuestionTurnContext(
        emit=emit, session_id='session-1', stream_id='stream-auto', user_key='user-1',
    ))
    task = asyncio.create_task(ask_question(QuestionSpec.from_tool_args(
        prompt='Continue?',
        options=[{'id': 'yes', 'label': 'Yes'}, {'id': 'no', 'label': 'No'}],
        recommended_option_id='yes',
        auto_submit_recommended=True,
    )))
    await asyncio.sleep(0)
    question_turn_ctx.reset(token)
    try:
        result = await agent_routes.question_endpoint(JsonRequest({
            'request_id': emitted[0]['request_id'],
            'action': 'answer',
            'option_id': 'yes',
            'auto_submitted': True,
        }), user=user)
        assert result == {'status': 'resolved'}
        answer = await task
        assert answer.option_id == 'yes'
        assert answer.auto_submitted is True
    finally:
        if not task.done():
            await resolve_question(emitted[0]['request_id'], 'user-1', 'cancel')

    # Spoofed auto_submitted=True with non-recommended option records False.
    emitted.clear()
    token = question_turn_ctx.set(QuestionTurnContext(
        emit=emit, session_id='session-1', stream_id='stream-spoof', user_key='user-1',
    ))
    task = asyncio.create_task(ask_question(QuestionSpec.from_tool_args(
        prompt='Continue?',
        options=[{'id': 'yes', 'label': 'Yes'}, {'id': 'no', 'label': 'No'}],
        recommended_option_id='yes',
        auto_submit_recommended=True,
    )))
    await asyncio.sleep(0)
    question_turn_ctx.reset(token)
    try:
        result = await agent_routes.question_endpoint(JsonRequest({
            'request_id': emitted[0]['request_id'],
            'action': 'answer',
            'option_id': 'no',
            'auto_submitted': True,
        }), user=user)
        assert result == {'status': 'resolved'}
        answer = await task
        assert answer.option_id == 'no'
        assert answer.auto_submitted is False
    finally:
        if not task.done():
            await resolve_question(emitted[0]['request_id'], 'user-1', 'cancel')

    # Remote passthrough carries auto_submitted to _answer_remote and devices/turns._question.
    forwarded = []

    async def fake_remote(user_key, kind, request_id, args):
        forwarded.append((user_key, kind, request_id, args))
        return True

    monkeypatch.setattr(agent_routes, '_answer_remote', fake_remote)
    result = await agent_routes.question_endpoint(JsonRequest({
        'request_id': 'remote-q1',
        'action': 'answer',
        'option_id': 'yes',
        'auto_submitted': True,
    }), user=user)
    assert result == {'status': 'resolved'}
    assert forwarded == [('user-1', 'question', 'remote-q1', {
        'action': 'answer', 'option_id': 'yes', 'text': None, 'answers': None, 'auto_submitted': True,
    })]

    from cognitrix.devices import turns

    monkeypatch.setattr(turns, 'sync', lambda: types.SimpleNamespace(engine=types.SimpleNamespace(owner='user-1')))
    emitted.clear()
    token = question_turn_ctx.set(QuestionTurnContext(
        emit=emit, session_id='session-1', stream_id='stream-remote-op', user_key='user-1',
    ))
    task = asyncio.create_task(ask_question(QuestionSpec.from_tool_args(
        prompt='Continue?',
        options=[{'id': 'yes', 'label': 'Yes'}, {'id': 'no', 'label': 'No'}],
        recommended_option_id='yes',
        auto_submit_recommended=True,
    )))
    await asyncio.sleep(0)
    question_turn_ctx.reset(token)
    try:
        rid = emitted[0]['request_id']
        assert await turns._question('peer', {
            'request_id': rid, 'action': 'answer', 'option_id': 'yes', 'auto_submitted': 'yes',
        }, None) is False
        assert await turns._question('peer', {
            'request_id': rid, 'action': 'cancel', 'auto_submitted': True,
        }, None) is False
        assert await turns._question('peer', {
            'request_id': rid, 'action': 'answer', 'option_id': 'yes', 'auto_submitted': True,
        }, None) is True
        answer = await task
        assert answer.option_id == 'yes'
        assert answer.auto_submitted is True
    finally:
        if not task.done():
            await resolve_question(emitted[0]['request_id'], 'user-1', 'cancel')
