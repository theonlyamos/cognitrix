import asyncio

import pytest

import cognitrix.questions.broker as broker
from cognitrix.questions.broker import (
    QuestionChannelUnavailable,
    QuestionTurnCancelled,
    QuestionTurnContext,
    ask_question,
    cancel_questions_for_stream,
    pending_question,
    question_turn_ctx,
    resolve_question,
)
from cognitrix.questions.models import QuestionAction, QuestionSpec


@pytest.fixture(autouse=True)
def clean_broker():
    broker._PENDING.clear()
    broker._PENDING_BY_STREAM.clear()
    yield
    broker._PENDING.clear()
    broker._PENDING_BY_STREAM.clear()


async def _start(spec):
    events = []

    async def emit(event):
        events.append(event)

    token = question_turn_ctx.set(QuestionTurnContext(
        emit=emit,
        session_id='session-1',
        stream_id='stream-1',
        user_key='user-1',
    ))
    task = asyncio.create_task(ask_question(spec))
    try:
        for _ in range(100):
            if events:
                break
            await asyncio.sleep(0)
        assert events
        return task, events
    finally:
        question_turn_ctx.reset(token)


def _choice(*, auto=False):
    return QuestionSpec.from_tool_args(
        prompt='Choose',
        options=[
            {'id': 'background', 'label': 'Background'},
            {'id': 'chat', 'label': 'Keep in chat'},
        ],
        recommended_option_id='background' if auto else None,
        auto_submit_recommended=auto,
    )


@pytest.mark.asyncio
async def test_ask_question_requires_an_interactive_channel():
    with pytest.raises(QuestionChannelUnavailable):
        await ask_question(_choice())


@pytest.mark.asyncio
async def test_option_answer_is_owner_scoped_single_use_and_cleans_up():
    task, events = await _start(_choice())
    request_id = events[0]['request_id']

    assert pending_question('user-1', 'stream-1')['request_id'] == request_id
    assert await resolve_question(
        request_id, 'intruder', QuestionAction.ANSWER, option_id='background',
    ) is False
    assert await resolve_question(
        request_id, 'user-1', QuestionAction.ANSWER, option_id='background',
    ) is True

    answer = await task
    assert answer.option_id == 'background'
    assert answer.text == 'Background'
    assert pending_question('user-1', 'stream-1') is None
    assert await resolve_question(
        request_id, 'user-1', QuestionAction.ANSWER, option_id='chat',
    ) is False


@pytest.mark.asyncio
async def test_free_text_is_always_accepted_and_bounded():
    task, events = await _start(QuestionSpec.from_tool_args(
        prompt='Explain', allow_free_text=True,
    ))
    request_id = events[0]['request_id']
    assert await resolve_question(
        request_id, 'user-1', QuestionAction.ANSWER, text='  My answer  ',
    ) is True
    assert (await task).text == 'My answer'

    # The card offers "Something else" on every question, and a reply typed
    # in the chat box answers the card, so words are always an answer.
    task, events = await _start(_choice())
    request_id = events[0]['request_id']
    assert await resolve_question(
        request_id, 'user-1', QuestionAction.ANSWER, text='x' * 4001,
    ) is False
    assert await resolve_question(
        request_id, 'user-1', QuestionAction.ANSWER, text='Neither, wait a day',
    ) is True
    answer = await task
    assert answer.answer_type == 'text' and answer.text == 'Neither, wait a day'


@pytest.mark.asyncio
async def test_only_one_question_can_wait_per_stream():
    first, _events = await _start(_choice())
    token = question_turn_ctx.set(QuestionTurnContext(
        emit=lambda _event: asyncio.sleep(0),
        session_id='session-1', stream_id='stream-1', user_key='user-1',
    ))
    try:
        with pytest.raises(RuntimeError, match='already pending'):
            await ask_question(_choice())
    finally:
        question_turn_ctx.reset(token)
        cancel_questions_for_stream('user-1', 'stream-1')
    with pytest.raises(QuestionTurnCancelled):
        await first


@pytest.mark.asyncio
async def test_cancel_raises_turn_cancel_signal_and_cleans_up():
    task, events = await _start(_choice())
    assert await resolve_question(
        events[0]['request_id'], 'user-1', QuestionAction.CANCEL,
    ) is True
    with pytest.raises(QuestionTurnCancelled):
        await task
    assert not broker._PENDING


@pytest.mark.asyncio
async def test_stop_timer_reemits_state_and_keeps_question_pending(monkeypatch):
    monkeypatch.setattr(broker, 'AUTO_SUBMIT_SECONDS', 0.03)
    task, events = await _start(_choice(auto=True))
    request_id = events[0]['request_id']
    assert events[0]['auto_submit_at'] is not None

    assert await resolve_question(
        request_id, 'user-1', QuestionAction.STOP_TIMER,
    ) is True
    assert events[-1]['request_id'] == request_id
    assert events[-1]['auto_submit_at'] is None
    assert events[-1]['auto_submit_seconds'] is None
    await asyncio.sleep(0.05)
    assert not task.done(), 'the expired pre-stop wait must recheck the cleared deadline'

    assert await resolve_question(
        request_id, 'user-1', QuestionAction.ANSWER, option_id='chat',
    ) is True
    assert (await task).option_id == 'chat'


@pytest.mark.asyncio
async def test_deadline_auto_submits_recommended_answer_without_cancelling_future(monkeypatch):
    monkeypatch.setattr(broker, 'AUTO_SUBMIT_SECONDS', 0.01)
    task, events = await _start(_choice(auto=True))

    answer = await asyncio.wait_for(task, timeout=1)
    assert answer.option_id == 'background'
    assert answer.auto_submitted is True
    assert pending_question('user-1', 'stream-1') is None
    assert events[0]['auto_submit_at'].endswith('Z')


def _secret_spec():
    import dataclasses

    spec = QuestionSpec.from_tool_args(
        prompt='Share a token: GITHUB_TOKEN',
        options=[{'id': 'saved', 'label': 'Save'}],
    )
    return dataclasses.replace(spec, secret={'name': 'GITHUB_TOKEN', 'kind': 'token', 'hosts': ['api.github.com']})


@pytest.mark.asyncio
async def test_secret_question_rejects_default_answer_and_requires_allow_secret():
    task, events = await _start(_secret_spec())
    request_id = events[0]['request_id']

    assert await resolve_question(
        request_id, 'user-1', QuestionAction.ANSWER, text='ghp_plaintext_secret',
    ) is False
    assert await resolve_question(
        request_id, 'user-1', QuestionAction.ANSWER, option_id='saved',
    ) is False
    assert await resolve_question(
        request_id, 'user-1', QuestionAction.ANSWER,
        answers=[{'question_id': 'q1', 'option_ids': ['saved']}],
    ) is False
    assert not task.done()
    assert pending_question('user-1', 'stream-1') is not None

    assert await resolve_question(
        request_id, 'user-1', QuestionAction.ANSWER, option_id='saved', allow_secret=True,
    ) is True
    answer = await task
    assert answer.option_id == 'saved'
    assert answer.text == 'Save'


@pytest.mark.asyncio
async def test_secret_question_cancel_still_works_without_allow_secret():
    task, events = await _start(_secret_spec())
    request_id = events[0]['request_id']

    assert await resolve_question(request_id, 'user-1', QuestionAction.CANCEL) is True
    with pytest.raises(QuestionTurnCancelled):
        await task
    assert not broker._PENDING


@pytest.mark.asyncio
async def test_respect_timeout_preference_honors_recommended_and_wait_modes(monkeypatch):
    import dataclasses

    from cognitrix.assistant import proactivity

    monkeypatch.setattr(broker, 'AUTO_SUBMIT_SECONDS', 0.01)

    # Default 'recommended' auto-submits even when auto_submit_recommended=False.
    async def rec_action(_user_key):
        return 'recommended'

    monkeypatch.setattr(proactivity, 'question_timeout_action_for', rec_action)
    spec = dataclasses.replace(
        QuestionSpec.from_tool_args(
            prompt='Choose',
            options=[
                {'id': 'background', 'label': 'Background'},
                {'id': 'chat', 'label': 'Keep in chat'},
            ],
            recommended_option_id='background',
            auto_submit_recommended=False,
        ),
        respect_timeout_preference=True,
    )
    assert spec.can_auto_submit_recommended is True
    task, events = await _start(spec)
    assert events[0]['auto_submit_at'] is not None
    assert events[0]['auto_submit_seconds'] == 1
    answer = await asyncio.wait_for(task, timeout=1)
    assert answer.option_id == 'background'
    assert answer.auto_submitted is True

    # 'wait' disables auto-submit even when auto_submit_recommended=True.
    async def wait_action(_user_key):
        return 'wait'

    monkeypatch.setattr(proactivity, 'question_timeout_action_for', wait_action)
    spec_wait = dataclasses.replace(_choice(auto=True), respect_timeout_preference=True)
    task, events = await _start(spec_wait)
    assert events[0]['auto_submit_at'] is None
    assert events[0]['auto_submit_seconds'] is None
    await asyncio.sleep(0.03)
    assert not task.done()
    assert await resolve_question(events[0]['request_id'], 'user-1', QuestionAction.CANCEL) is True
    with pytest.raises(QuestionTurnCancelled):
        await task


@pytest.mark.asyncio
async def test_unrecommended_free_text_secret_and_direct_specs_do_not_auto_submit(monkeypatch):
    import dataclasses

    from cognitrix.assistant import proactivity

    monkeypatch.setattr(broker, 'AUTO_SUBMIT_SECONDS', 0.01)

    async def rec_action(_user_key):
        return 'recommended'

    monkeypatch.setattr(proactivity, 'question_timeout_action_for', rec_action)

    # Unrecommended choice question waits cleanly.
    unrec = dataclasses.replace(_choice(auto=False), respect_timeout_preference=True)
    assert unrec.can_auto_submit_recommended is False
    task, events = await _start(unrec)
    assert events[0]['auto_submit_at'] is None
    assert events[0]['auto_submit_seconds'] is None
    await asyncio.sleep(0.03)
    assert not task.done()
    await resolve_question(events[0]['request_id'], 'user-1', QuestionAction.CANCEL)
    with pytest.raises(QuestionTurnCancelled):
        await task

    # Free-text question waits cleanly.
    free = dataclasses.replace(
        QuestionSpec.from_tool_args(prompt='Name?', allow_free_text=True),
        respect_timeout_preference=True,
    )
    assert free.can_auto_submit_recommended is False
    task, events = await _start(free)
    assert events[0]['auto_submit_at'] is None
    assert events[0]['auto_submit_seconds'] is None
    await asyncio.sleep(0.03)
    assert not task.done()
    await resolve_question(events[0]['request_id'], 'user-1', QuestionAction.CANCEL)
    with pytest.raises(QuestionTurnCancelled):
        await task

    # Secret prompt never auto-submits even with a recommended option and respect_timeout_preference=True.
    secret = dataclasses.replace(
        QuestionSpec.from_tool_args(
            prompt='Share token',
            options=[{'id': 'saved', 'label': 'Save'}],
            recommended_option_id='saved',
            auto_submit_recommended=True,
        ),
        secret={'name': 'TOKEN', 'kind': 'token', 'hosts': ['example.com']},
        respect_timeout_preference=True,
    )
    assert secret.can_auto_submit_recommended is False
    task, events = await _start(secret)
    assert events[0]['auto_submit_at'] is None
    assert events[0]['auto_submit_seconds'] is None
    await asyncio.sleep(0.03)
    assert not task.done()
    await resolve_question(events[0]['request_id'], 'user-1', QuestionAction.CANCEL)
    with pytest.raises(QuestionTurnCancelled):
        await task

    # Direct caller (like swarm._confirm) without respect_timeout_preference=True never silently auto-submits.
    direct = QuestionSpec.from_tool_args(
        prompt='Start 5 workers?',
        options=[{'id': 'start', 'label': 'Start'}, {'id': 'no', 'label': 'No'}],
        recommended_option_id='start',
        auto_submit_recommended=False,
    )
    task, events = await _start(direct)
    assert events[0]['auto_submit_at'] is None
    assert events[0]['auto_submit_seconds'] is None
    await asyncio.sleep(0.03)
    assert not task.done()
    await resolve_question(events[0]['request_id'], 'user-1', QuestionAction.CANCEL)
    with pytest.raises(QuestionTurnCancelled):
        await task


@pytest.mark.asyncio
async def test_resolve_question_honors_auto_submitted_only_when_active_and_recommended(monkeypatch):
    monkeypatch.setattr(broker, 'AUTO_SUBMIT_SECONDS', 60.0)

    # 1. Active deadline + matching recommended option -> auto_submitted=True.
    task, events = await _start(_choice(auto=True))
    assert await resolve_question(
        events[0]['request_id'], 'user-1', QuestionAction.ANSWER,
        option_id='background', auto_submitted=True,
    ) is True
    answer = await task
    assert answer.option_id == 'background'
    assert answer.auto_submitted is True

    # 2. Active deadline + non-recommended option -> auto_submitted=False (cannot spoof).
    task, events = await _start(_choice(auto=True))
    assert await resolve_question(
        events[0]['request_id'], 'user-1', QuestionAction.ANSWER,
        option_id='chat', auto_submitted=True,
    ) is True
    answer = await task
    assert answer.option_id == 'chat'
    assert answer.auto_submitted is False

    # 3. Stopped timer + recommended option -> auto_submitted=False.
    task, events = await _start(_choice(auto=True))
    rid = events[0]['request_id']
    assert await resolve_question(rid, 'user-1', QuestionAction.STOP_TIMER) is True
    assert await resolve_question(
        rid, 'user-1', QuestionAction.ANSWER,
        option_id='background', auto_submitted=True,
    ) is True
    answer = await task
    assert answer.option_id == 'background'
    assert answer.auto_submitted is False

    # 4. Multi-question answers: all recommended -> True; any non-recommended -> False.
    batch = QuestionSpec.from_tool_args(
        questions=[
            {
                'id': 'q1', 'prompt': 'One?',
                'options': [{'id': 'a', 'label': 'A'}, {'id': 'b', 'label': 'B'}],
                'recommended_option_id': 'a',
            },
            {
                'id': 'q2', 'prompt': 'Two?', 'multiple': True,
                'options': [{'id': 'x', 'label': 'X'}, {'id': 'y', 'label': 'Y'}],
                'recommended_option_ids': ['x', 'y'],
            },
        ],
        auto_submit_recommended=True,
    )
    task, events = await _start(batch)
    assert await resolve_question(
        events[0]['request_id'], 'user-1', QuestionAction.ANSWER,
        answers=[
            {'question_id': 'q1', 'option_ids': ['a']},
            {'question_id': 'q2', 'option_ids': ['y', 'x']},
        ],
        auto_submitted=True,
    ) is True
    answer = await task
    assert answer.auto_submitted is True

    task, events = await _start(batch)
    assert await resolve_question(
        events[0]['request_id'], 'user-1', QuestionAction.ANSWER,
        answers=[
            {'question_id': 'q1', 'option_ids': ['b']},
            {'question_id': 'q2', 'option_ids': ['x', 'y']},
        ],
        auto_submitted=True,
    ) is True
    answer = await task
    assert answer.auto_submitted is False

    # 5. Non-answer actions reject auto_submitted=True.
    task, events = await _start(_choice(auto=True))
    rid = events[0]['request_id']
    assert await resolve_question(rid, 'user-1', QuestionAction.STOP_TIMER, auto_submitted=True) is False
    assert await resolve_question(rid, 'user-1', QuestionAction.CANCEL, auto_submitted=True) is False
    assert await resolve_question(rid, 'user-1', QuestionAction.CANCEL) is True
    with pytest.raises(QuestionTurnCancelled):
        await task
