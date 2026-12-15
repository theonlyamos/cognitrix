"""Web push: message encryption, where the server will post, and the routes."""
import json

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi import HTTPException

from tests.test_session_ownership_routes import _ctx, _initialize_routes_db

ENDPOINT = 'https://fcm.googleapis.com/fcm/send/abc'


def _browser():
    from cognitrix.common import webpush

    key = ec.generate_private_key(ec.SECP256R1())
    raw = key.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    return key, webpush.b64url(raw), webpush.b64url(b'0123456789abcdef')


@pytest.fixture
async def db(tmp_path, monkeypatch):
    from cognitrix.common import webpush
    from cognitrix.models.push_subscription import PushSubscription

    await _initialize_routes_db(tmp_path)
    await PushSubscription.create_table_async()
    monkeypatch.delenv('COGNITRIX_DESKTOP', raising=False)
    monkeypatch.delenv('COGNITRIX_VAPID_PRIVATE_KEY', raising=False)
    monkeypatch.setattr(webpush, '_key_file', lambda: tmp_path / 'vapid.pem')
    monkeypatch.setattr(webpush, '_private_key', None)
    yield


def test_a_browser_can_read_what_the_server_encrypts():
    from cognitrix.common import webpush

    key, p256dh, auth = _browser()
    message = webpush.encrypt(b'{"title":"Hi"}', p256dh, auth)
    assert message[16:20] == (4096).to_bytes(4, 'big') and message[20] == 65
    assert webpush.decrypt(message, key, auth) == b'{"title":"Hi"}'
    # Another browser's keys can't.
    other, _, _ = _browser()
    with pytest.raises(Exception):  # noqa: B017 - any failure to decrypt will do
        webpush.decrypt(message, other, auth)


def test_only_real_push_services_are_posted_to():
    from cognitrix.common.webpush import endpoint_allowed

    assert endpoint_allowed(ENDPOINT)
    assert endpoint_allowed('https://updates.push.services.mozilla.com/wpush/v2/x')
    assert endpoint_allowed('https://web.push.apple.com/abc')
    assert endpoint_allowed('https://wns2-by3p.notify.windows.com/w/?token=x')
    for bad in (
        'http://fcm.googleapis.com/fcm/send/abc',
        'https://169.254.169.254/latest/meta-data',
        'https://localhost:8000/api',
        'https://fcm.googleapis.com.evil.example/x',
        'https://evil.example/fcm.googleapis.com',
        'https://user@fcm.googleapis.com/x',
        'https://fcm.googleapis.com:8443/x',
    ):
        assert not endpoint_allowed(bad), bad


async def test_vapid_header_is_signed_for_the_push_service(db):
    import jwt

    from cognitrix.common import webpush

    header = webpush.vapid_header(ENDPOINT)
    token = header.split('t=')[1].split(',')[0]
    claims = jwt.decode(token, webpush.private_key().public_key(), algorithms=['ES256'],
                        audience='https://fcm.googleapis.com')
    assert claims['sub'].startswith('https://')
    assert header.endswith(f'k={webpush.public_key()}')
    assert len(webpush.b64url_decode(webpush.public_key())) == 65


async def test_subscribe_send_and_forget_gone_browsers(db, monkeypatch):
    from cognitrix.api.routes import push
    from cognitrix.common import webpush
    from cognitrix.models.push_subscription import PushSubscription

    ctx = _ctx('u1')
    key, p256dh, auth = _browser()
    with pytest.raises(HTTPException):
        await push.subscribe(push.SubscriptionBody(
            endpoint='https://internal.example/hook', keys={'p256dh': p256dh, 'auth': auth}), ctx)
    saved = await push.subscribe(push.SubscriptionBody(
        endpoint=ENDPOINT, keys={'p256dh': p256dh, 'auth': auth}, label='Chrome on Android'), ctx)
    gone = await push.subscribe(push.SubscriptionBody(
        endpoint=ENDPOINT + '-gone', keys={'p256dh': p256dh, 'auth': auth}), ctx)
    state = await push.push_state(ctx)
    assert state['available'] and len(state['subscriptions']) == 2
    assert 'p256dh' not in json.dumps(state)
    assert (await push.push_state(_ctx('u2')))['subscriptions'] == []

    posted = []

    class Client:
        def __init__(self, **_kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return False

        async def post(self, url, content, headers):
            posted.append((url, content, headers))

            class Response:
                status_code = 410 if url.endswith('-gone') else 201
            return Response()

    monkeypatch.setattr(webpush.httpx, 'AsyncClient', Client)
    assert await webpush.send_to_user(str(ctx.user.id), 'Approval needed', 'Run shell?', url='/tasks/1') == 1
    assert len(posted) == 2
    url, content, headers = posted[0]
    assert headers['Content-Encoding'] == 'aes128gcm' and headers['Authorization'].startswith('vapid t=')
    assert json.loads(webpush.decrypt(content, key, auth)) == {
        'title': 'Approval needed', 'body': 'Run shell?', 'url': '/tasks/1', 'tag': ''}
    left = await PushSubscription.find({'user_id': str(ctx.user.id)})
    assert [str(r.id) for r in left] == [saved['id']] and gone['id'] != saved['id']

    # Nobody else can remove it; the owner can.
    with pytest.raises(HTTPException):
        await push.remove(saved['id'], _ctx('u2'))
    await push.remove(saved['id'], ctx)
    assert await webpush.send_to_user(str(ctx.user.id), 'x') == 0


async def test_an_agent_alert_is_pushed(db, monkeypatch):
    from cognitrix.common import webpush
    from cognitrix.tasks.automation import AgentNotification, create_notification

    await AgentNotification.create_table_async()
    seen = []
    monkeypatch.setattr(webpush, 'send_soon', lambda user, title, body='', **kw: seen.append((user, title, body, kw['url'])))
    await create_notification('u1', 'Stock is low', 'Only 3 left')
    assert seen == [('u1', 'Stock is low', 'Only 3 left', '/inbox')]


class _FakeClient:
    posted: list = []

    def __init__(self, **_kw):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False

    async def post(self, url, content, headers):
        _FakeClient.posted.append((url, content, headers))

        class Response:
            status_code = 201
        return Response()


async def test_a_browser_can_mute_kinds_of_event(db, monkeypatch):
    from cognitrix.api.routes import push
    from cognitrix.common import webpush

    ctx = _ctx('u1')
    key, p256dh, auth = _browser()
    saved = await push.subscribe(push.SubscriptionBody(
        endpoint=ENDPOINT, keys={'p256dh': p256dh, 'auth': auth}, muted=['chat_reply', 'nonsense']), ctx)
    assert saved['muted'] == ['chat_reply']
    _FakeClient.posted = []
    monkeypatch.setattr(webpush.httpx, 'AsyncClient', _FakeClient)
    user = str(ctx.user.id)
    assert await webpush.send_to_user(user, 'Agent replied', event='chat_reply') == 0
    assert await webpush.send_to_user(user, 'Task finished', event='task_finished', tag='task-1') == 1
    assert json.loads(webpush.decrypt(_FakeClient.posted[0][1], key, auth))['event'] == 'task_finished'

    assert (await push.set_muted(push.MutedBody(endpoint=ENDPOINT, muted=['task_finished']), ctx)) == {
        'muted': ['task_finished']}
    assert await webpush.send_to_user(user, 'Agent replied', event='chat_reply') == 1
    assert await webpush.send_to_user(user, 'Task finished', event='task_finished') == 0
    # Someone else can't change this browser's choices.
    with pytest.raises(HTTPException):
        await push.set_muted(push.MutedBody(endpoint=ENDPOINT, muted=[]), _ctx('u2'))


def test_a_finished_reply_is_pushed_only_when_it_finished_by_itself(monkeypatch):
    from types import SimpleNamespace

    from cognitrix.common import push_alerts, webpush

    seen = []
    monkeypatch.setattr(webpush, 'send_soon', lambda user, title, body='', **kw: seen.append((user, title, body, kw)))
    hook = push_alerts.reply_hook('Ada', '/home?chat=s1')

    def run(**kw):
        base = dict(status='complete', started_by_agent=False, swarm_id='', forwarded_from=None,
                    user_key='u1', session_id='s1',
                    events=[{'type': 'generate', 'content': 'Looking.'}, {'type': 'tool_call'},
                            {'type': 'generate', 'content': 'All  done,\nthe tests pass.'},
                            {'type': 'turn_complete'}])
        return SimpleNamespace(**{**base, **kw})

    hook(run())
    assert seen == [('u1', 'Ada replied', 'All done, the tests pass.',
                     {'url': '/home?chat=s1', 'tag': 'reply-s1', 'event': 'chat_reply',
                      'extra': {'renotify': True}, 'session_id': 's1'})]
    for other in (run(status='stopped'), run(status='error'), run(started_by_agent=True),
                  run(swarm_id='w'), run(forwarded_from=('dev', 'r'))):
        hook(other)
    assert len(seen) == 1


async def test_an_unanswered_question_is_pushed(monkeypatch):
    import asyncio

    from cognitrix.common import webpush
    from cognitrix.questions import broker
    from cognitrix.questions.models import QuestionSpec
    from cognitrix.safety import approval_alerts

    monkeypatch.setattr(approval_alerts, 'alert_delay', lambda: 0.0)
    monkeypatch.setattr(webpush, 'enabled', lambda: True)
    sent = []

    async def send(user, title, body='', **kw):
        sent.append((user, title, body, kw['url'], kw['tag'], kw['event']))
        return 1

    monkeypatch.setattr(webpush, 'send_to_user', send)

    async def emit(_event):
        pass

    spec = QuestionSpec.from_tool_args(prompt='Which branch?', options=[{'id': 'main', 'label': 'main'}, {'id': 'dev', 'label': 'dev'}])
    context = broker.QuestionTurnContext(emit=emit, session_id='s1', stream_id='x', user_key='u1',
                                         push=True, agent_name='Ada')
    token = broker.question_turn_ctx.set(context)
    try:
        asking = asyncio.create_task(broker.ask_question(spec))
        for _ in range(50):
            await asyncio.sleep(0.01)
            if sent:
                break
        request_id = next(iter(broker._PENDING))
        assert sent == [('u1', 'Ada asked you a question', 'Which branch?', '/home?chat=s1',
                         request_id, 'question')]
        assert request_id.startswith('question-') and not request_id.startswith('question-question-')
        await broker.resolve_question(request_id, 'u1', 'cancel')
        with pytest.raises(asyncio.CancelledError):
            await asking
    finally:
        broker.question_turn_ctx.reset(token)


# ------------------------------------------------- PR #339 review follow-ups

@pytest.fixture(autouse=True)
def _no_presence():
    from cognitrix.common import webpush

    webpush._presence.clear()
    yield
    webpush._presence.clear()


async def _subscribed(ctx, endpoint=ENDPOINT):
    from cognitrix.api.routes import push

    key, p256dh, auth = _browser()
    await push.subscribe(push.SubscriptionBody(endpoint=endpoint, keys={'p256dh': p256dh, 'auth': auth}), ctx)
    return key, auth


def _hook_run(**kw):
    from types import SimpleNamespace

    base = dict(status='complete', failed=False, started_by_agent=False, swarm_id='', forwarded_from=None,
                user_key='u1', session_id='s1',
                events=[{'type': 'generate', 'content': 'Done.'}, {'type': 'turn_complete'}])
    return SimpleNamespace(**{**base, **kw})


def test_no_replied_push_for_a_turn_that_failed(monkeypatch):
    from cognitrix.common import push_alerts, webpush

    seen = []
    monkeypatch.setattr(webpush, 'send_soon', lambda *a, **kw: seen.append((a, kw)))
    hook = push_alerts.reply_hook('Ada', '/home?chat=s1')
    hook(_hook_run(failed=True))
    hook(_hook_run(events=[{'type': 'generate', 'content': 'x'}, {'type': 'error', 'content': 'boom'},
                           {'type': 'turn_complete'}]))
    hook(_hook_run(events=[{'type': 'generate', 'content': 'x'}, {'type': 'multistep_result'}]))
    hook(_hook_run(events=[]))
    hook(_hook_run(status='error', events=[{'type': 'error', 'content': 'boom'}]))
    assert seen == []
    hook(_hook_run())
    assert len(seen) == 1


def test_reply_text_never_includes_thinking():
    from cognitrix.common.push_alerts import last_reply_text

    assert last_reply_text([{'type': 'generate', 'content': '<think>secret plan</think>Hello there'}]) == 'Hello there'
    assert last_reply_text([{'type': 'generate', 'content': '<THINK>\nmulti\nline</Think> Hi'}]) == 'Hi'
    assert last_reply_text([{'type': 'generate', 'content': 'Answer.'},
                            {'type': 'generate', 'content': '<think>still thinking, unclosed'}]) == 'Answer.'
    assert last_reply_text([{'type': 'generate', 'content': '<think>only thoughts'}]) == ''
    # The saved reply's words win over streamed text.
    assert last_reply_text([
        {'type': 'generate', 'content': '<think>x</think>streamed'},
        {'type': 'reply_saved', 'words': 'The saved answer', 'thinking': 'private'},
        {'type': 'reply_saved', 'words': ''},
    ]) == 'The saved answer'


def test_question_tag_is_not_prefixed_twice():
    from cognitrix.common.push_alerts import question_tag

    assert question_tag('question-abc') == 'question-abc'
    assert question_tag('abc') == 'question-abc'


def test_safe_url_keeps_people_on_this_site():
    from cognitrix.common.webpush import _safe_url

    assert _safe_url('/tasks/1?x=2#y') == '/tasks/1?x=2#y'
    for bad in (None, 3, '', 'https://evil.example/', '//evil.example/x', '/\\evil.example', '\\\\evil',
                'javascript:alert(1)', '/ok\n', '/ok\x00', '/ok\x7f', 'tasks/1', '/' + 'a' * 600,
                '/\t/evil.example'):
        assert _safe_url(bad) == '/inbox', bad


def test_oversized_payloads_stay_valid_json_under_the_limit():
    from cognitrix.common import webpush

    for title, body in (('T', '😀' * 2000), ('é' * 2000, '漢' * 2000), ('x' * 5000, 'y' * 5000)):
        message = {'title': title, 'body': body, 'url': '/inbox', 'tag': 't'}
        payload = webpush._fit(message)
        assert len(payload) <= webpush.MAX_PAYLOAD_BYTES
        decoded = json.loads(payload.decode('utf-8'))
        assert decoded['url'] == '/inbox' and body.startswith(decoded['body'].rstrip('…'))
    # A huge title alone: the body goes first, then the title shrinks.
    payload = webpush._fit({'title': '😀' * 1000, 'body': 'b' * 100, 'url': '/inbox', 'tag': ''})
    decoded = json.loads(payload)
    assert decoded['body'] == '' and decoded['title'] and len(payload) <= webpush.MAX_PAYLOAD_BYTES
    # Non-ASCII text is sent as itself, not as \\u escapes.
    assert 'é'.encode() in webpush._fit({'title': 'é', 'body': '', 'url': '/', 'tag': ''})


async def test_push_carries_renotify_and_urgency(db, monkeypatch):
    from cognitrix.common import webpush

    ctx = _ctx('u1')
    key, auth = await _subscribed(ctx)
    _FakeClient.posted = []
    monkeypatch.setattr(webpush.httpx, 'AsyncClient', _FakeClient)
    user = str(ctx.user.id)
    assert await webpush.send_to_user(user, 'Ada replied', 'Hi', url='https://evil.example', tag='reply-s1',
                                      extra={'renotify': True}, event='chat_reply') == 1
    _, content, headers = _FakeClient.posted[-1]
    message = json.loads(webpush.decrypt(content, key, auth))
    assert message['renotify'] is True and message['url'] == '/inbox' and headers['Urgency'] == 'normal'
    assert await webpush.send_to_user(user, 'Approve?', extra={'require_interaction': True}, event='approval') == 1
    _, content, headers = _FakeClient.posted[-1]
    assert headers['Urgency'] == 'high'
    assert json.loads(webpush.decrypt(content, key, auth))['require_interaction'] is True


async def test_a_browser_in_front_gets_no_push(db, monkeypatch):
    from cognitrix.api.routes import push
    from cognitrix.common import webpush

    ctx = _ctx('u1')
    await _subscribed(ctx)
    await _subscribed(ctx, ENDPOINT + '-laptop')
    _FakeClient.posted = []
    monkeypatch.setattr(webpush.httpx, 'AsyncClient', _FakeClient)
    user = str(ctx.user.id)

    await push.set_presence(push.PresenceBody(endpoint=ENDPOINT, focused=True, session_id='s1'), ctx)
    # Only the browser in the background is told.
    assert await webpush.send_to_user(user, 'Task finished', event='task_finished') == 1
    assert _FakeClient.posted[-1][0] == ENDPOINT + '-laptop'
    # A reply to the chat open in front goes nowhere; another chat's reply goes on.
    assert await webpush.send_to_user(user, 'Ada replied', event='chat_reply', session_id='s1') == 0
    assert await webpush.send_to_user(user, 'Ada replied', event='chat_reply', session_id='s2') == 1
    # A test always goes to every browser.
    assert await webpush.send_to_user(user, 'Cognitrix', tag='test') == 2

    # Expired reports don't count.
    real_clock = webpush.time.monotonic
    monkeypatch.setattr(webpush.time, 'monotonic', lambda: real_clock() + webpush.PRESENCE_TTL_SECONDS + 1)
    assert await webpush.send_to_user(user, 'Ada replied', event='chat_reply', session_id='s1') == 2
    monkeypatch.setattr(webpush.time, 'monotonic', real_clock)

    # Going to the background clears it; so does turning push off.
    await push.set_presence(push.PresenceBody(endpoint=ENDPOINT, focused=True, session_id='s1'), ctx)
    await push.set_presence(push.PresenceBody(endpoint=ENDPOINT, focused=False), ctx)
    assert (user, ENDPOINT) not in webpush._presence
    await push.set_presence(push.PresenceBody(endpoint=ENDPOINT, focused=True), ctx)
    await push.unsubscribe(push.EndpointBody(endpoint=ENDPOINT), ctx)
    assert (user, ENDPOINT) not in webpush._presence

    # Another person's report doesn't hide this person's pushes.
    webpush.set_presence('u2', ENDPOINT + '-laptop', True, 's1')
    assert await webpush.send_to_user(user, 'Ada replied', event='chat_reply', session_id='s1') == 1


async def test_removing_a_browser_clears_its_presence(db):
    from cognitrix.api.routes import push
    from cognitrix.common import webpush

    ctx = _ctx('u1')
    await _subscribed(ctx)
    row = (await push.push_state(ctx))['subscriptions'][0]
    webpush.set_presence('u1', ENDPOINT, True, 's1')
    await push.remove(row['id'], ctx)
    assert webpush._presence == {}


def test_presence_body_limits():
    from pydantic import ValidationError

    from cognitrix.api.routes import push

    with pytest.raises(ValidationError):
        push.PresenceBody(endpoint='x' * 2049, focused=True)
    with pytest.raises(ValidationError):
        push.PresenceBody(endpoint=ENDPOINT, focused=True, session_id='s' * 129)
    with pytest.raises(ValidationError):
        push.MutedBody(endpoint=ENDPOINT, muted=['x' * 41])
    with pytest.raises(ValidationError):
        push.MutedBody(endpoint=ENDPOINT, muted=['chat_reply'] * 21)
    with pytest.raises(ValidationError):
        push.SubscriptionBody(endpoint=ENDPOINT, keys={'p256dh': 'a' * 20, 'auth': 'b' * 8}, muted=['x' * 41])


async def test_signing_out_forgets_every_browser(db, monkeypatch):
    from cognitrix import signins
    from cognitrix.api.routes import auth
    from cognitrix.common import webpush
    from cognitrix.models import User
    from cognitrix.models.push_subscription import PushSubscription

    async def nothing(*_a, **_kw):
        return 0

    monkeypatch.setattr(User, 'update_one', nothing)
    monkeypatch.setattr(signins, 'end_all', nothing)
    ctx = _ctx('u1')
    other = _ctx('u2')
    await _subscribed(ctx)
    await _subscribed(ctx, ENDPOINT + '-2')
    await _subscribed(other, ENDPOINT + '-other')
    webpush.set_presence('u1', ENDPOINT, True)
    webpush.set_presence('u2', ENDPOINT + '-other', True)
    assert (await auth.logout(ctx))['message']
    assert await PushSubscription.find({'user_id': 'u1'}) in (None, [])
    assert len(await PushSubscription.find({'user_id': 'u2'})) == 1
    assert list(webpush._presence) == [('u2', ENDPOINT + '-other')]


async def test_subscribing_at_the_limit_deletes_nothing(db, monkeypatch):
    from cognitrix.common import webpush
    from cognitrix.models.push_subscription import PushSubscription

    monkeypatch.setattr(webpush, 'MAX_SUBSCRIPTIONS_PER_USER', 2)
    ctx = _ctx('u1')
    await _subscribed(ctx, ENDPOINT + '-a')
    await _subscribed(ctx, ENDPOINT + '-b')
    # Another person's browser, now used by u1, at u1's limit: refused, and
    # the other person's row stays.
    await _subscribed(_ctx('u2'), ENDPOINT + '-shared')
    with pytest.raises(HTTPException):
        await _subscribed(ctx, ENDPOINT + '-shared')
    assert len(await PushSubscription.find({'endpoint': ENDPOINT + '-shared'})) == 1
    # The same browser subscribing again at the limit replaces its own row.
    await _subscribed(ctx, ENDPOINT + '-a')
    assert sorted(r.endpoint for r in await PushSubscription.find({'user_id': 'u1'})) == [
        ENDPOINT + '-a', ENDPOINT + '-b']


async def test_muting_saves_only_the_muted_list(db, monkeypatch):
    from cognitrix.api.routes import push
    from cognitrix.models.push_subscription import PushSubscription

    ctx = _ctx('u1')
    await _subscribed(ctx)
    calls = []
    real = PushSubscription.update_one

    async def update_one(conditions, data):
        calls.append(data)
        return await real(conditions, data)

    monkeypatch.setattr(PushSubscription, 'update_one', update_one)
    await push.set_muted(push.MutedBody(endpoint=ENDPOINT, muted=['question', 'question', 'x']), ctx)
    assert calls == [{'muted': ['question']}]
    assert (await PushSubscription.find({'user_id': 'u1'}))[0].muted == ['question']


def test_approval_previews_hide_secrets():
    from cognitrix.safety.approval_alerts import params_preview

    text = params_preview({'url': 'https://api.example', 'headers': {'Authorization': 'Bearer sk-live-123'},
                           'api_key': 'sk-live-456', 'password': 'hunter2'})
    assert 'sk-live' not in text and 'hunter2' not in text
    assert json.loads(text)['url'] == 'https://api.example'


def test_inbox_items_link_to_where_they_wait():
    from types import SimpleNamespace

    from cognitrix.api.routes import system
    from cognitrix.questions import broker
    from cognitrix.tasks.approvals import approval_payload

    row = SimpleNamespace(id='a1', run_id='r1', task_id='t1', step_index=0, tool_name='bash', params={},
                          risk_level='high', details='', status='pending', created_at='', decided_at=None)
    assert approval_payload(row)['href'] == '/tasks/t1'
    row.task_id = ''
    assert approval_payload(row)['href'] == '/inbox'

    class Future:
        def done(self):
            return False

    def pending(request_id, **context):
        ctx = SimpleNamespace(user_key='u1', session_id='s1', stream_id='x', agent_name='', href='', **context)
        return SimpleNamespace(request_id=request_id, context=ctx, future=Future(), event=lambda: {'prompt': '?'})

    saved = dict(broker._PENDING)
    broker._PENDING.clear()
    try:
        broker._PENDING['question-1'] = pending('question-1')
        broker._PENDING['question-2'] = pending('question-2', **{})
        broker._PENDING['question-2'].context.href = '/home?team=t&chat=s1'
        broker._PENDING['question-2'].context.agent_name = 'Team A'
        items = {i['id']: i for i in system._pending_questions('u1')}
    finally:
        broker._PENDING.clear()
        broker._PENDING.update(saved)
    assert items['question-1']['href'] == '/home?chat=s1' and items['question-1']['agent_name'] == ''
    assert items['question-2']['href'] == '/home?team=t&chat=s1' and items['question-2']['agent_name'] == 'Team A'


def test_task_results_have_one_tag_per_outcome(monkeypatch):
    from types import SimpleNamespace

    from cognitrix.common import webpush
    from cognitrix.tasks import completion

    seen = []
    monkeypatch.setattr(webpush, 'send_soon', lambda *a, **kw: seen.append(kw))
    task = SimpleNamespace(owner_id='u1', title='Nightly')
    completion._push_completion(task, SimpleNamespace(status='completed', task_id='t1', requested_by=None))
    completion._push_completion(task, SimpleNamespace(status='failed', task_id='t1', requested_by=None))
    assert [(kw['tag'], kw['event'], kw['extra']) for kw in seen] == [
        ('task-t1-completed', 'task_finished', {'renotify': True}),
        ('task-t1-failed', 'task_failed', {'renotify': True})]


async def test_a_skill_draft_is_pushed(db, monkeypatch):
    from cognitrix.common import webpush
    from cognitrix.skills import drafts

    await drafts.SkillDraft.create_table_async()
    seen = []
    monkeypatch.setattr(webpush, 'send_soon', lambda *a, **kw: seen.append((a, kw)))
    body = ('Read the notes, group them by topic, list decisions and owners, '
            'and return a short summary with action items at the end.\n') * 2
    row = await drafts.create_draft('u1', 'tidy-notes', 'Use when tidying meeting notes', body)
    assert seen == [(('u1', f'Skill to review: {row.name}', row.description),
                     {'url': '/inbox', 'tag': f'skill-{row.id}', 'event': 'agent_alert'})]

    # A push that can't be sent never stops the draft.
    def broken(*_a, **_kw):
        raise RuntimeError('no')

    monkeypatch.setattr(webpush, 'send_soon', broken)
    assert (await drafts.create_draft('u1', 'other-skill', 'Use when doing other things', body)).id


def test_a_team_turn_with_no_answer_is_not_a_reply():
    from cognitrix.api.routes.team_chat import _anyone_replied

    assert not _anyone_replied([])
    assert not _anyone_replied([{'role': 'assistant', 'type': 'text', 'content': 'Error: x', 'turn_error': True}])
    assert not _anyone_replied([{'role': 'assistant', 'type': 'text', 'content': '<think>hmm</think>'}])
    assert _anyone_replied([{'role': 'assistant', 'type': 'text', 'content': 'Sure.', 'speaker_id': 'a'}])


# --------------------------------------------------- the web chat's turns

async def _chat_turn(monkeypatch, *, session_kw=None, action_kw=None, call=None):
    import asyncio
    import types

    from cognitrix.common import webpush
    from cognitrix.questions.broker import question_turn_ctx
    from cognitrix.utils.sse import SSEManager

    pushed, captured = [], {}
    monkeypatch.setattr(webpush, 'send_soon', lambda *a, **kw: pushed.append((a, kw)))

    class Session:
        id = 'session-push'
        agent_id = 'agent-1'
        incognito = None
        last_turn_error = None
        chat: list = []

        async def __call__(self, *args, output=None, **kwargs):
            captured['context'] = question_turn_ctx.get()
            if call is not None:
                await call(self, output)
            else:
                await output({'type': 'generate', 'content': 'All done.'})

    session = Session()
    for key, value in (session_kw or {}).items():
        setattr(session, key, value)
    manager = SSEManager(types.SimpleNamespace(id='agent-1', llm=object(), name='Ada'))
    manager.user_key = 'user-push'
    manager.stream_id = 'stream-1'
    monkeypatch.setattr(manager, '_resolve_session', lambda *_a, **_kw: asyncio.sleep(0, result=session))
    monkeypatch.setattr('cognitrix.utils.sse.load_turn_document_capabilities',
                        lambda *args, **kwargs: asyncio.sleep(0, result=()))
    output_queue, terminal_event = manager._open_turn_output()
    manager.active_task = asyncio.current_task()
    await manager._process_chat_action(
        {'content': 'hello', 'session_id': 'session-push', 'execution_mode': 'chat', **(action_kw or {})},
        output_queue, terminal_event)
    await asyncio.sleep(0)
    return pushed, captured, manager.turn_terminal


async def test_a_web_chat_reply_is_pushed(monkeypatch):
    pushed, captured, terminal = await _chat_turn(monkeypatch)
    assert terminal['type'] == 'turn_complete'
    assert captured['context'].push is True
    assert [(a[1], a[2], kw['tag'], kw['session_id']) for a, kw in pushed] == [
        ('Ada replied', 'All done.', 'reply-session-push', 'session-push')]


async def test_an_incognito_chat_pushes_nothing(monkeypatch):
    pushed, captured, _terminal = await _chat_turn(monkeypatch, session_kw={'incognito': True})
    assert pushed == [] and captured['context'].push is False


async def test_a_turn_that_reported_an_error_is_not_pushed(monkeypatch):
    async def fail(session, output):
        session.last_turn_error = 'Error: the turn failed'
        await output({'type': 'generate', 'content': 'Error: the turn failed'})

    pushed, _captured, terminal = await _chat_turn(monkeypatch, call=fail)
    # The page still sees the turn end normally, with the error text in it.
    assert terminal['type'] == 'turn_complete'
    assert pushed == []


async def test_a_turn_that_raised_is_not_pushed(monkeypatch):
    async def boom(_session, output):
        await output({'type': 'generate', 'content': 'partial'})
        raise RuntimeError('boom')

    pushed, _captured, terminal = await _chat_turn(monkeypatch, call=boom)
    # The error goes out as its own event and the turn ends as before.
    assert terminal['type'] == 'turn_complete'
    assert pushed == []


async def test_a_chat_of_another_agent_is_not_pushed(monkeypatch):
    pushed, _captured, terminal = await _chat_turn(monkeypatch, session_kw={'agent_id': 'agent-2'})
    assert terminal['type'] == 'turn_complete' and pushed == []


async def test_a_task_mode_turn_pushes_no_reply(monkeypatch):
    import cognitrix.utils.sse as sse

    async def plan(*_a, **_kw):
        return 'Task planned.'

    monkeypatch.setattr(sse, 'handle_multi_step_task', plan)
    pushed, _captured, terminal = await _chat_turn(monkeypatch, action_kw={'execution_mode': 'task'})
    assert terminal['type'] == 'multistep_result' and pushed == []
