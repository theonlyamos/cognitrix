"""Sharing a chat with other people on the server.

- Only the chat's owner shares it; incognito and group chats can't be shared.
- "view" reads and follows it; "chat" also writes in it.
- A guest's message runs read-only as a guest, as the owner's run (so the
  owner's page follows it), with the author shown, and waits while a turn runs.
- Unsharing or deleting the chat ends access.
"""
import asyncio
from types import SimpleNamespace

import pytest
from fastapi import HTTPException


@pytest.fixture
async def db(tmp_path, monkeypatch):
    from odbms import DBMS

    from cognitrix.config import _ensure_schema, settings

    db_file = str(tmp_path / 'share.db')
    await DBMS.initialize_async('sqlite', database=db_file)
    await _ensure_schema()
    monkeypatch.setattr(settings, 'workdir', tmp_path)
    yield tmp_path


async def _user(name, email):
    from cognitrix.models import User

    await User(name=name, email=email, password='x' * 20).save()
    return await User.find_one({'email': email})


def _ctx(user):
    from cognitrix.common.security import AuthContext

    return AuthContext(user=user)


async def _chat(owner, **extra):
    from cognitrix.agents import Agent
    from cognitrix.providers import LLM
    from cognitrix.session_ownership import claim_new
    from cognitrix.sessions.base import Session

    agent = Agent(name='Researcher', system_prompt='Help.', owner_id=str(owner.id),
                  llm=LLM(provider='openai', model='gpt-test', api_key='sk-test'))
    await agent.save()
    session = Session(agent_id=agent.id, user_id=str(owner.id), chat=[
        {'role': 'user', 'type': 'text', 'content': 'Plan the launch'},
        {'role': 'assistant', 'type': 'text', 'content': '', 'tool_calls': [{'name': 'Read', 'arguments': {}}]},
        {'role': 'tool', 'type': 'text', 'content': 'SECRET FILE CONTENTS'},
        {'role': 'assistant', 'type': 'text', 'content': 'Here is the plan.'},
    ], **extra)
    await session.save()
    await claim_new(str(session.id), str(owner.id), str(agent.id))
    return agent, session


@pytest.fixture
def fake_turn(monkeypatch):
    from cognitrix.sessions.base import Session

    seen = {}

    async def call(self, message, agent, *args, **kwargs):
        from cognitrix.safety import permissions

        seen['message'] = message
        seen['guest'] = permissions.guest_run.get()
        seen['read_only'] = permissions.read_only_run.get()
        seen['ui_stream'] = kwargs.get('ui_stream')
        seen['user_id'] = getattr(kwargs.get('tool_context'), 'user_id', None)
        self.update_history({'role': 'user', 'type': 'text', 'content': message})
        await kwargs['output']({'type': 'generate', 'content': 'Sure.'})
        if seen.get('hold'):
            await seen['hold'].wait()
        self.update_history({'role': 'assistant', 'type': 'text', 'content': 'Sure.'})
        await self.save()

    monkeypatch.setattr(Session, '__call__', call)
    return seen


async def test_owner_shares_and_roles_apply(db, fake_turn):
    from cognitrix.api.routes import chat_sharing as routes
    from cognitrix.sessions import runs as chat_runs

    amos = await _user('Amos', 'amos@example.com')
    kofi = await _user('Kofi', 'kofi@example.com')
    ama = await _user('Ama', 'ama@example.com')
    _, session = await _chat(amos)
    sid = str(session.id)

    # Nobody else can read or share it yet.
    with pytest.raises(HTTPException):
        await routes.read_shared(sid, _ctx(kofi))
    with pytest.raises(HTTPException):
        await routes.get_people(sid, _ctx(kofi))

    view = await routes.set_people(sid, routes.SharingUpdate(people=[
        routes.SharedPerson(user_id=str(kofi.id), role='chat'),
        routes.SharedPerson(user_id=str(ama.id), role='view'),
    ]), _ctx(amos))
    assert {p['name']: p['role'] for p in view['people']} == {'Kofi': 'chat', 'Ama': 'view'}
    with pytest.raises(HTTPException):
        await routes.set_people(sid, routes.SharingUpdate(people=[routes.SharedPerson(user_id='nobody', role='view')]), _ctx(amos))

    from cognitrix.tasks.automation import AgentNotification
    alerts = await AgentNotification.find({'user_id': str(kofi.id)})
    assert alerts and alerts[0].link == f'/shared/{sid}'

    listed = await routes.shared_with_me(_ctx(kofi))
    assert listed[0]['id'] == sid and listed[0]['owner'] == 'Amos' and listed[0]['title'] == 'Plan the launch'

    read = await routes.read_shared(sid, _ctx(ama))
    assert read['role'] == 'view'
    assert [m['role'] for m in read['messages']] == ['user', 'activity', 'assistant']
    assert 'SECRET' not in str(read['messages'])  # tool results stay out

    # A viewer can't write; a "chat" person can, as a read-only guest.
    with pytest.raises(HTTPException) as err:
        await routes.send_shared(sid, routes.SharedMessage(message='hi'), _ctx(ama))
    assert err.value.status_code == 403
    sent = await routes.send_shared(sid, routes.SharedMessage(message='Add a budget'), _ctx(kofi))
    run = chat_runs.get_run(str(amos.id), sid)
    assert run is not None and run.run_id == sent['run_id'] and not run.steerable
    for _ in range(50):
        if not run.running:
            break
        await asyncio.sleep(0.01)
    assert fake_turn['guest'] and fake_turn['read_only'] and fake_turn['ui_stream'] is True and fake_turn['user_id'] == str(amos.id)
    assert fake_turn['message'].startswith('[Message from Kofi in this shared chat.')

    read = await routes.read_shared(sid, _ctx(amos))
    guest = [m for m in read['messages'] if m.get('guest')]
    assert guest == [{'role': 'user', 'author': 'Kofi', 'guest': True, 'content': 'Add a budget'}]
    assert read['role'] == 'owner'

    # Unshared: access ends.
    await routes.set_people(sid, routes.SharingUpdate(people=[routes.SharedPerson(user_id=str(ama.id), role='view')]), _ctx(amos))
    with pytest.raises(HTTPException):
        await routes.read_shared(sid, _ctx(kofi))
    assert await routes.shared_with_me(_ctx(kofi)) == []


async def test_guest_waits_while_a_turn_runs(db, fake_turn):
    from cognitrix.api.routes import chat_sharing as routes

    amos = await _user('Amos', 'amos@example.com')
    kofi = await _user('Kofi', 'kofi@example.com')
    _, session = await _chat(amos)
    sid = str(session.id)
    await routes.set_people(sid, routes.SharingUpdate(people=[routes.SharedPerson(user_id=str(kofi.id), role='chat')]), _ctx(amos))
    fake_turn['hold'] = asyncio.Event()
    await routes.send_shared(sid, routes.SharedMessage(message='one'), _ctx(kofi))
    await asyncio.sleep(0.01)
    with pytest.raises(HTTPException) as err:
        await routes.send_shared(sid, routes.SharedMessage(message='two'), _ctx(kofi))
    assert err.value.status_code == 409
    fake_turn['hold'].set()
    await asyncio.sleep(0.05)


async def test_two_writers_at_once_start_one_turn(db, fake_turn):
    from cognitrix.api.routes import chat_sharing as routes

    amos = await _user('Amos', 'amos@example.com')
    kofi = await _user('Kofi', 'kofi@example.com')
    ama = await _user('Ama', 'ama@example.com')
    _, session = await _chat(amos)
    sid = str(session.id)
    await routes.set_people(sid, routes.SharingUpdate(people=[
        routes.SharedPerson(user_id=str(kofi.id), role='chat'),
        routes.SharedPerson(user_id=str(ama.id), role='chat'),
    ]), _ctx(amos))
    fake_turn['hold'] = asyncio.Event()

    async def send(who, text):
        try:
            await routes.send_shared(sid, routes.SharedMessage(message=text), _ctx(who))
            return 200
        except HTTPException as error:
            return error.status_code

    codes = await asyncio.gather(send(kofi, 'one'), send(ama, 'two'))
    assert sorted(codes) == [200, 409]
    fake_turn['hold'].set()
    await asyncio.sleep(0.05)


async def test_unsharing_ends_a_live_stream_mid_reply(db, fake_turn, monkeypatch):
    from cognitrix.api.routes import chat_sharing as routes

    amos = await _user('Amos', 'amos@example.com')
    kofi = await _user('Kofi', 'kofi@example.com')
    ama = await _user('Ama', 'ama@example.com')
    _, session = await _chat(amos)
    sid = str(session.id)
    await routes.set_people(sid, routes.SharingUpdate(people=[
        routes.SharedPerson(user_id=str(kofi.id), role='chat'),
        routes.SharedPerson(user_id=str(ama.id), role='view'),
    ]), _ctx(amos))
    monkeypatch.setattr(routes, 'RECHECK_SECONDS', 0.05)
    fake_turn['hold'] = asyncio.Event()
    await routes.send_shared(sid, routes.SharedMessage(message='one'), _ctx(kofi))

    async def connected():
        return False
    response = await routes.follow_shared(sid, SimpleNamespace(is_disconnected=connected), _ctx(ama))
    stream = response.body_iterator
    seen = []
    async def read():
        async for item in stream:
            if isinstance(item, dict) and item.get('data'):
                seen.append(item['data'])
                if '"gone"' in item['data']:
                    return
    reader = asyncio.create_task(read())
    await asyncio.sleep(0.05)
    await routes.set_people(sid, routes.SharingUpdate(people=[routes.SharedPerson(user_id=str(kofi.id), role='chat')]), _ctx(amos))
    await asyncio.wait_for(reader, 2)
    assert '"gone"' in seen[-1]
    fake_turn['hold'].set()
    await asyncio.sleep(0.05)


async def test_incognito_and_others_chats_cannot_be_shared(db):
    from cognitrix.api.routes import chat_sharing as routes

    amos = await _user('Amos', 'amos@example.com')
    kofi = await _user('Kofi', 'kofi@example.com')
    _, secret = await _chat(amos, incognito=True)
    with pytest.raises(HTTPException) as err:
        await routes.set_people(str(secret.id), routes.SharingUpdate(people=[routes.SharedPerson(user_id=str(kofi.id), role='view')]), _ctx(amos))
    assert err.value.status_code == 400
    _, other = await _chat(kofi)
    with pytest.raises(HTTPException) as err:
        await routes.set_people(str(other.id), routes.SharingUpdate(), _ctx(amos))
    assert err.value.status_code == 404


async def test_deleting_the_chat_drops_shares(db):
    from cognitrix.api.routes import chat_sharing as routes
    from cognitrix.api.routes import sessions as session_routes
    from cognitrix.sessions.sharing import ChatShare

    amos = await _user('Amos', 'amos@example.com')
    kofi = await _user('Kofi', 'kofi@example.com')
    _, session = await _chat(amos)
    sid = str(session.id)
    await routes.set_people(sid, routes.SharingUpdate(people=[routes.SharedPerson(user_id=str(kofi.id), role='view')]), _ctx(amos))
    import cognitrix.artifacts as artifacts

    async def cleanup(**kwargs):
        return None

    original = getattr(artifacts, 'delete_owned_session_artifacts', None)
    artifacts.delete_owned_session_artifacts = cleanup
    try:
        await session_routes.delete_session(sid, _ctx(amos))
    finally:
        if original is not None:
            artifacts.delete_owned_session_artifacts = original
    assert await ChatShare.find({'session_id': sid}) == []


def test_author_prefix_round_trip():
    from cognitrix.sessions.sharing import guest_text, split_author

    text = guest_text('Kofi [admin]', 'Amos', 'Hello\n\nthere')
    assert split_author(text) == ('Kofi (admin)', 'Hello\n\nthere')
    assert split_author('[Message from X in a chat]\n\nhi') == (None, '[Message from X in a chat]\n\nhi')


async def test_guest_turn_leaves_out_saved_memories(db):
    import cognitrix.memory.saved as saved
    from cognitrix.memory.hybrid_context import HybridContextManager
    from cognitrix.safety.permissions import guest_run
    from cognitrix.sessions.base import Session

    async def block(*args, **kwargs):
        return 'MEMORY'

    original = saved.prompt_block
    saved.prompt_block = block
    try:
        manager = HybridContextManager.__new__(HybridContextManager)

        async def history(*a):
            return [{}]
        manager.short_term = SimpleNamespace(build_prompt=history)
        agent = SimpleNamespace(formatted_system_prompt=lambda: 'SYSTEM')
        session = Session(agent_id='a', user_id='u1', chat=[])
        token = guest_run.set(True)
        try:
            assert 'MEMORY' not in (await manager.build_prompt(agent, session))[0]['content']
        finally:
            guest_run.reset(token)
        assert 'MEMORY' in (await manager.build_prompt(agent, session))[0]['content']
    finally:
        saved.prompt_block = original


async def test_shared_chat_preserves_ui_blocks_and_streams_ui_events(db, monkeypatch):
    import json

    from cognitrix.api.routes import chat_sharing as routes
    from cognitrix.sessions.base import Session

    amos = await _user('Amos', 'amos@example.com')
    kofi = await _user('Kofi', 'kofi@example.com')
    ama = await _user('Ama', 'ama@example.com')
    _, session = await _chat(amos)
    session.chat.append({
        'id': 'msg-ui-1',
        'role': 'assistant',
        'type': 'text',
        'content': 'Summary:\n```cognitrix-ui id="calc"\nexport default () => <Text>Hi</Text>;\n```',
        'ui_blocks': [{
            'block_id': 'calc',
            'title': 'Calculator',
            'source': 'export default () => <Text>Hi</Text>;',
            'rev': 1,
            'complete': True,
            'turn_id': 't-owner-1',
        }],
    })
    await session.save()
    sid = str(session.id)
    await routes.set_people(sid, routes.SharingUpdate(people=[
        routes.SharedPerson(user_id=str(kofi.id), role='chat'),
        routes.SharedPerson(user_id=str(ama.id), role='view'),
    ]), _ctx(amos))

    read = await routes.read_shared(sid, _ctx(ama))
    assert 'SECRET' not in str(read['messages'])
    ui_msgs = [m for m in read['messages'] if m.get('ui_blocks')]
    assert len(ui_msgs) == 1
    assert ui_msgs[0]['id'] == 'msg-ui-1'
    assert ui_msgs[0]['ui_blocks'][0]['block_id'] == 'calc'
    assert ui_msgs[0]['ui_blocks'][0]['turn_id'] == 't-owner-1'

    # Stream UI block events (patch, hydrate, fallback, reply_saved) through follow_shared.
    hold = asyncio.Event()

    async def fake_ui_turn(self, message, agent, *args, **kwargs):
        assert kwargs.get('ui_stream') is True
        out = kwargs['output']
        await hold.wait()
        await out({'type': 'generate', 'content': 'Live answer'})
        await out({
            'type': 'ui_block_patch',
            'block_id': 'live-calc',
            'title': 'Live Calc',
            'source': 'export default () => <Text>Live</Text>;',
            'rev': 1,
            'complete': True,
            'turn_id': 't-guest-1',
        })
        await out({
            'type': 'ui_hydrate',
            'block_id': 'live-calc',
            'node_id': 'n1',
            'kind': 'tool_data',
            'status': 'ready',
            'data': {'rows': [1, 2]},
            'turn_id': 't-guest-1',
        })
        await out({
            'type': 'ui_block_fallback',
            'block_id': 'bad-blk',
            'reason': 'Unsafe code',
            'markdown_fallback': '- Fallback',
            'turn_id': 't-guest-1',
        })
        await out({'type': 'reply_saved'})
        await self.save()

    monkeypatch.setattr(Session, '__call__', fake_ui_turn)
    await routes.send_shared(sid, routes.SharedMessage(message='Show chart'), _ctx(kofi))

    async def connected():
        return False

    response = await routes.follow_shared(sid, SimpleNamespace(is_disconnected=connected), _ctx(ama))
    stream = response.body_iterator
    received = []

    async def collect():
        async for item in stream:
            if isinstance(item, dict) and item.get('data'):
                ev = json.loads(item['data'])
                received.append(ev)
                if ev.get('type') == 'changed':
                    return

    reader = asyncio.create_task(collect())
    await asyncio.sleep(0.02)
    hold.set()
    await asyncio.wait_for(reader, 3)

    types = [ev.get('type') for ev in received]
    assert 'ui_block_patch' in types
    assert 'ui_hydrate' in types
    assert 'ui_block_fallback' in types
    assert 'reply_saved' in types
    patch_ev = next(ev for ev in received if ev.get('type') == 'ui_block_patch')
    assert patch_ev['block_id'] == 'live-calc'
    assert patch_ev['turn_id'] == 't-guest-1'
    fallback_ev = next(ev for ev in received if ev.get('type') == 'ui_block_fallback')
    assert fallback_ev['reason'] == 'Unsafe code'
    assert fallback_ev['markdown_fallback'] == '- Fallback'


async def test_guest_run_blocks_owner_ui_hydration(db, tmp_path):
    from cognitrix.common.folders import Folder
    from cognitrix.providers import LLMResponse
    from cognitrix.safety.permissions import guest_run
    from cognitrix.tools.utils import ToolExecutionContext

    secret_file = tmp_path / 'secret.txt'
    secret_file.write_text('OWNER_PRIVATE_SECRET_VALUE', encoding='utf-8')

    amos = await _user('Amos', 'amos@example.com')
    agent, session = await _chat(amos)
    # Seed a prior owner tool result in history that a guest must NOT be able to hydrate.
    session.chat.append({
        'role': 'tool',
        'type': 'text',
        'tool_call_id': 'owner-call-1',
        'content': '{"secret": "OWNER_TOOL_SECRET"}',
    })
    await session.save()

    jsx = (
        '```cognitrix-ui id="probe"\n'
        'export default function Probe() {\n'
        '  return (\n'
        '    <Stack>\n'
        '      <FilePreview fileId="secret.txt" />\n'
        '      <ArtifactImage artifactId="art-owner-1" />\n'
        '      <Chart source="owner-call-1" />\n'
        '    </Stack>\n'
        '  );\n'
        '}\n'
        '```\n'
    )

    class _FakeLlm:
        id = 'llm-guest-test'
        provider = 'anthropic'
        model = 'claude-sonnet-5-6'
        supports_tool_use = False
        reasoning_effort = None
        max_tokens = 4096

        def get_context_window(self) -> int:
            return 128_000

        async def __call__(self, prompt, stream=False, tools=None):
            async def _gen():
                resp = LLMResponse()
                resp.add_chunk(jsx)
                yield resp

            return _gen()

    agent.llm = _FakeLlm()
    events: list[dict] = []

    async def capture(ev=None, *args, **kwargs):
        if isinstance(ev, dict):
            events.append(ev)

    token = guest_run.set(True)
    try:
        await session(
            'Show me owner secrets',
            agent,
            interface='web',
            stream=True,
            ui_stream=True,
            output=capture,
            tool_context=ToolExecutionContext(
                session_id=str(session.id),
                user_id=str(amos.id),
                agent_id=str(agent.id),
                folders=(Folder(path=str(tmp_path), name='work', primary=True),),
            ),
        )
    finally:
        guest_run.reset(token)

    hydrate_events = [e for e in events if e.get('type') == 'ui_hydrate']
    assert hydrate_events, 'Expected ui_hydrate events to be emitted for hydration refs'
    for ev in hydrate_events:
        assert ev.get('status') == 'error', f'Guest run hydrated owner ref: {ev}'
    serialized = str(events)
    assert 'OWNER_PRIVATE_SECRET_VALUE' not in serialized
    assert 'OWNER_TOOL_SECRET' not in serialized
