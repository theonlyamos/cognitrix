"""Messages the person sends while a coding agent CLI works reach the CLI
mid-turn (steering), not only when its turn ends.

Claude Code reads them on its stdin (stream-json, kept open until its turn
ends), Codex gets them with app-server ``turn/steer``, and the ACP CLIs have
their prompt stopped between tool calls and go on with the message."""

import asyncio
import json
import textwrap

import pytest

from cognitrix.common.folders import WRITE, Folder
from cognitrix.common.process_security import HostProcessMode
from cognitrix.providers import harness as h
from cognitrix.providers import harness_rpc as rpc
from cognitrix.providers.base import STEER_NOTE
from tests.test_harness import fake_claude  # noqa: F401 - fixture
from tests.test_harness_rpc import FAKE_ACP, FAKE_CODEX, _launcher, _turn


@pytest.fixture
def workdir(tmp_path, monkeypatch):
    from cognitrix.config import settings

    monkeypatch.setattr(settings, 'workdir', tmp_path)
    return tmp_path


class StubSteer:
    """What the chat hands the CLI (sessions/base.py _CliSteering), recorded."""

    def __init__(self, *messages: str):
        self.messages = list(messages)
        self.sent: list[str] = []
        self.refused = 0

    def waiting(self) -> bool:
        return bool(self.messages)

    async def deliver(self, send) -> int:
        text = STEER_NOTE + '\n\n'.join(self.messages)
        if not await send(text):
            self.refused += 1
            return 0
        self.sent.append(text)
        taken, self.messages = len(self.messages), []
        return taken


async def _claude_turn(folder, messages, steer=None):
    from cognitrix.providers.base import LLM

    token = h.turn.set(h.TurnInfo(session_id='chat-1', folders=(folder,),
                                  host_process_mode=HostProcessMode.TRUSTED_LOCAL, steer=steer))
    try:
        shown, last = [], None
        async for item in h.stream(LLM(provider='claude-code', model='sonnet'), messages):
            shown.append(item.current_chunk)
            last = item
        return ''.join(shown), last
    finally:
        h.turn.reset(token)


# --- Claude Code ----------------------------------------------------------------------

def test_claude_code_reads_a_message_sent_while_it_works(workdir, fake_claude, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setenv('FAKE_STEER', '1')
    folder = Folder(str(tmp_path), WRITE, 'work', True)
    steer = StubSteer('Use the release build.')
    shown, last = asyncio.run(_claude_turn(folder, [{'role': 'user', 'content': 'Build it'}], steer))
    assert last.error is None, last.error
    # Read in the same turn, after the tool call it was in: the reply answers it.
    assert 'Heard: Use the release build.' in last.llm_response
    assert steer.sent and steer.sent[0].startswith(STEER_NOTE)
    logged = [json.loads(line) for line in fake_claude.read_text().splitlines()]
    call, end = logged[0], logged[-1]
    assert call['argv'][call['argv'].index('--input-format') + 1] == 'stream-json'
    # stdin was closed once its turn ended, so it exited instead of waiting.
    assert end == {'steer': steer.sent[0], 'eof': True, 'rest': ''}


def test_a_steered_turn_still_resumes_next_time(workdir, fake_claude, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setenv('FAKE_STEER', '1')
    folder = Folder(str(tmp_path), WRITE, 'work', True)
    asyncio.run(_claude_turn(folder, [{'role': 'user', 'content': 'Build it'}], StubSteer('Release build.')))
    monkeypatch.delenv('FAKE_STEER')
    # The chat now has the steered message as one of the person's.
    later = [{'role': 'user', 'content': 'Build it'}, {'role': 'user', 'content': STEER_NOTE + 'Release build.'},
             {'role': 'assistant', 'content': 'Heard it.'}, {'role': 'user', 'content': 'Now test it'}]
    asyncio.run(_claude_turn(folder, later))
    second = [json.loads(line) for line in fake_claude.read_text().splitlines() if '"argv"' in line][-1]
    assert second['argv'][second['argv'].index('--resume') + 1] == 'sess-1'
    assert second['stdin'] == 'Now test it'


def test_no_message_waiting_leaves_the_turn_as_it_was(workdir, fake_claude, tmp_path):  # noqa: F811
    folder = Folder(str(tmp_path), WRITE, 'work', True)
    steer = StubSteer()
    _shown, last = asyncio.run(_claude_turn(folder, [{'role': 'user', 'content': 'Hi'}], steer))
    assert last.llm_response == 'Four.' and steer.sent == []


# --- Codex ----------------------------------------------------------------------------

FAKE_CODEX_STEER = textwrap.dedent('''\
    import json, sys
    log = open(sys.argv[1], 'a')
    log.write(json.dumps(sys.argv[2:]) + '\\n')
    def send(o):
        sys.stdout.write(json.dumps(o) + '\\n'); sys.stdout.flush()
    def read():
        line = sys.stdin.readline()
        if not line:
            sys.exit(0)
        m = json.loads(line)
        log.write(json.dumps(m) + '\\n'); log.flush()
        return m
    while True:
        m = read()
        method, rid, p = m.get('method'), m.get('id'), m.get('params') or {}
        if method == 'initialize':
            send({'id': rid, 'result': {'userAgent': 'codex/1'}})
        elif method == 'thread/start':
            send({'id': rid, 'result': {'thread': {'id': 'T1'}}})
        elif method == 'turn/start':
            send({'id': rid, 'result': {'turn': {'id': 'U1', 'status': 'inProgress', 'items': []}}})
            base = {'threadId': 'T1', 'turnId': 'U1'}
            send({'method': 'item/started', 'params': {**base, 'item': {'id': 'i1', 'type': 'commandExecution', 'command': 'make'}}})
            while True:
                s = read()
                if s.get('method') == 'turn/steer':
                    break
            if s['params'].get('expectedTurnId') != 'U1':
                send({'id': s['id'], 'error': {'code': -32600, 'message': 'turn mismatch'}})
                continue
            send({'id': s['id'], 'result': {'turnId': 'U1'}})
            heard = s['params']['input'][0]['text'].splitlines()[-1]
            send({'method': 'item/completed', 'params': {**base, 'item': {'id': 'i1', 'type': 'commandExecution',
                  'command': 'make', 'status': 'completed', 'exitCode': 0, 'aggregatedOutput': 'built'}}})
            send({'method': 'item/completed', 'params': {**base, 'item': {'id': 'm', 'type': 'agentMessage',
                  'text': 'Heard: ' + heard}}})
            send({'method': 'turn/completed', 'params': {'threadId': 'T1', 'turn': {'id': 'U1', 'status': 'completed'}}})
''')


async def _rpc_turn(tmp_path, key, mode, steer):
    from cognitrix.providers.base import LLM

    asked = []

    async def approve(name, params):
        asked.append(name)
        return True, ''

    token = h.turn.set(h.TurnInfo(session_id='chat-1', folders=(Folder(str(tmp_path), WRITE, 'work', True),),
                                  host_process_mode=HostProcessMode.TRUSTED_LOCAL, approve=approve, steer=steer))
    try:
        last = None
        async for item in h.stream(LLM(provider=key, model='', harness_mode=mode), [{'role': 'user', 'content': 'go'}]):
            last = item
        return last, asked
    finally:
        h.turn.reset(token)


@pytest.mark.parametrize('mode', ['edit', 'full'])
@pytest.mark.asyncio
async def test_codex_takes_the_message_into_its_running_turn(workdir, tmp_path, monkeypatch, mode):
    launcher, log = _launcher(tmp_path, 'codex', FAKE_CODEX_STEER)
    monkeypatch.setenv('COGNITRIX_CODEX_PATH', str(launcher))
    steer = StubSteer('Skip the docs.')
    last, _asked = await _rpc_turn(tmp_path, 'codex', mode, steer)
    assert last.error is None, last.error
    assert 'Heard: Skip the docs.' in last.llm_response
    sent = [json.loads(line) for line in log.read_text().splitlines()[1:]]
    steered = next(m for m in sent if m.get('method') == 'turn/steer')
    assert steered['params']['threadId'] == 'T1' and steered['params']['expectedTurnId'] == 'U1'
    # No second turn: the message went into the one running.
    assert [m.get('method') for m in sent].count('turn/start') == 1


@pytest.mark.asyncio
async def test_codex_full_runs_use_the_app_server_without_asking(workdir, tmp_path, monkeypatch):
    launcher, log = _launcher(tmp_path, 'codex', FAKE_CODEX, str(tmp_path / 'a.py'))
    monkeypatch.setenv('COGNITRIX_CODEX_PATH', str(launcher))
    last, asked = await _turn(tmp_path, 'codex', {'Bash': False}, mode='full')
    assert last.error is None, last.error
    lines = log.read_text().splitlines()
    assert 'app-server' in lines[0]
    sent = [json.loads(line) for line in lines[1:]]
    thread = next(m for m in sent if m.get('method') == 'thread/start')['params']
    started = next(m for m in sent if m.get('method') == 'turn/start')['params']
    assert thread['approvalPolicy'] == 'never' and thread['sandbox'] == 'danger-full-access'
    assert started['approvalPolicy'] == 'never' and started['sandboxPolicy'] == {'type': 'dangerFullAccess'}
    # Nothing goes to the person; whatever it asks anyway is allowed.
    assert asked == [] and 'cmd=accept edit=accept' in last.llm_response


@pytest.mark.asyncio
async def test_codex_refusing_the_message_leaves_it_waiting():
    class Peer:
        closed = False

        async def request(self, method, params, timeout=None):
            raise rpc.RpcError('activeTurnNotSteerable')

    turn = rpc.CodexTurn(label='Codex', emit=lambda _e: None, approve=None)
    assert not turn.can_steer() and not await turn.steer('x')
    turn.peer, turn.turn_id, turn.thread_id = Peer(), 'U1', 'T1'
    turn._done = asyncio.get_running_loop().create_future()
    assert turn.can_steer()
    assert await turn.steer('x') is False  # the chat puts it back; the turn's end sends it
    turn._done.set_result('completed')
    assert not turn.can_steer()


# --- ACP CLIs ---------------------------------------------------------------------------

FAKE_ACP_STEER = textwrap.dedent('''\
    import json, sys
    log = open(sys.argv[1], 'a')
    log.write(json.dumps(sys.argv[2:]) + '\\n')
    def send(o):
        o['jsonrpc'] = '2.0'
        sys.stdout.write(json.dumps(o) + '\\n'); sys.stdout.flush()
    def read():
        line = sys.stdin.readline()
        if not line:
            sys.exit(0)
        m = json.loads(line)
        log.write(json.dumps(m) + '\\n'); log.flush()
        return m
    def update(u):
        send({'method': 'session/update', 'params': {'sessionId': 'S1', 'update': u}})
    prompts = 0
    while True:
        m = read()
        method, rid, p = m.get('method'), m.get('id'), m.get('params') or {}
        if method == 'initialize':
            send({'id': rid, 'result': {'protocolVersion': 1, 'agentCapabilities': {}}})
        elif method == 'session/new':
            send({'id': rid, 'result': {'sessionId': 'S1'}})
        elif method == 'session/prompt':
            prompts += 1
            said = p['prompt'][0]['text']
            if prompts == 1:
                update({'sessionUpdate': 'tool_call', 'toolCallId': 'c1', 'title': 'make', 'kind': 'execute',
                        'status': 'in_progress', 'rawInput': {'command': 'make'}})
                update({'sessionUpdate': 'tool_call_update', 'toolCallId': 'c1', 'status': 'completed',
                        'rawOutput': 'built'})
                update({'sessionUpdate': 'agent_message_chunk', 'content': {'type': 'text', 'text': 'Built. '}})
                while read().get('method') != 'session/cancel':
                    pass
                send({'id': rid, 'result': {'stopReason': 'cancelled', 'usage': {'inputTokens': 5, 'outputTokens': 1}}})
            else:
                update({'sessionUpdate': 'agent_message_chunk', 'content': {'type': 'text',
                        'text': 'Heard: ' + said.splitlines()[-1]}})
                send({'id': rid, 'result': {'stopReason': 'end_turn', 'usage': {'inputTokens': 7, 'outputTokens': 3}}})
''')


@pytest.mark.parametrize('key', sorted(rpc.ACP_KEYS))
@pytest.mark.asyncio
async def test_acp_cli_goes_on_with_the_message_in_the_same_session(workdir, tmp_path, monkeypatch, key):
    launcher, log = _launcher(tmp_path, key, FAKE_ACP_STEER)
    monkeypatch.setenv(f"COGNITRIX_{key.upper().replace('-', '_')}_PATH", str(launcher))
    steer = StubSteer('Use port 8080.')
    last, _asked = await _rpc_turn(tmp_path, key, 'edit', steer)
    assert last.error is None, last.error
    assert last.llm_response.endswith('Heard: Use port 8080.')
    sent = [json.loads(line) for line in log.read_text().splitlines()[1:]]
    prompts = [m['params'] for m in sent if m.get('method') == 'session/prompt']
    assert len(prompts) == 2 and prompts[1]['sessionId'] == 'S1'
    assert prompts[1]['prompt'][0]['text'].startswith(STEER_NOTE)
    assert [m.get('method') for m in sent].count('session/new') == 1
    # Both prompts' usage counts.
    assert last.usage['prompt_tokens'] == 12 and last.usage['completion_tokens'] == 4


@pytest.mark.parametrize('key', sorted(rpc.ACP_KEYS))
@pytest.mark.asyncio
async def test_acp_full_runs_use_protocol_mode_and_ask_nobody(workdir, tmp_path, monkeypatch, key):
    launcher, log = _launcher(tmp_path, key, FAKE_ACP)
    monkeypatch.setenv(f"COGNITRIX_{key.upper().replace('-', '_')}_PATH", str(launcher))
    last, asked = await _turn(tmp_path, key, {'Bash': False}, mode='full')
    assert last.error is None, last.error
    assert asked == [] and 'cmd=once edit=once own=once' in last.llm_response


def test_opencode_full_runs_allow_everything_in_protocol_mode():
    _argv, env, _servers = h.rpc_command('opencode', 'opencode', model='', effort='', cwd='/w', tools_url=None,
                                         settings_file=None, extra_dirs=[], mode='full')
    assert set(json.loads(env['OPENCODE_CONFIG_CONTENT'])['permission'].values()) == {'allow'}
    _argv, env, _servers = h.rpc_command('opencode', 'opencode', model='', effort='', cwd='/w', tools_url=None,
                                         settings_file=None, extra_dirs=[])
    assert json.loads(env['OPENCODE_CONFIG_CONTENT'])['permission']['bash'] == 'ask'


@pytest.mark.asyncio
async def test_acp_waits_for_a_running_tool_call_or_an_open_question():
    class Peer:
        closed = False
        notes: list = []

        def notify(self, method, params):
            self.notes.append(method)

    turn = rpc.AcpTurn(key='opencode', label='OpenCode', emit=lambda _e: None, approve=None,
                       event_type=h.Event)
    turn.peer, turn.session_id, turn._prompting = Peer(), 'S1', True
    turn.on_notification('session/update', {'update': {'sessionUpdate': 'tool_call', 'toolCallId': 'c1',
                                                       'kind': 'execute', 'status': 'in_progress'}})
    assert not turn.can_steer() and not await turn.steer('x')
    turn.on_notification('session/update', {'update': {'sessionUpdate': 'tool_call_update', 'toolCallId': 'c1',
                                                       'status': 'completed'}})
    turn._asking = 1
    assert not turn.can_steer()
    turn._asking = 0
    assert await turn.steer('x') and Peer.notes == ['session/cancel'] and turn._follow_ups == ['x']
    await turn.cancel()  # the person pressed Stop: nothing more is sent after it
    assert not turn.can_steer()


# --- the chat side ----------------------------------------------------------------------

@pytest.mark.asyncio
async def test_the_chat_saves_a_delivered_message_where_the_cli_read_it(monkeypatch):
    from cognitrix.sessions import runs as chat_runs
    from cognitrix.sessions.base import Session, _CliSteering, _ShownText

    session = Session(agent_id='a1')
    run = chat_runs.ChatRun(user_key='u', agent_id='a1', session_id=str(session.id), steerable=True)
    run.steer('Use the release build.')
    token = chat_runs.current_run.set(run)
    try:
        events = []

        async def output(event):
            events.append(event)

        class Agent:
            name = 'Pip'

        shown = _ShownText()
        shown.add('Building now.')
        steering = _CliSteering(session, Agent(), 'web', output, {'action': 'x'}, shown)
        assert steering.waiting()

        # Turned down: it waits again, nothing saved.
        async def refuse(_text):
            return False
        assert await steering.deliver(refuse) == 0
        assert [m.content for m in run.inbox] == ['Use the release build.'] and run.read == []
        assert session.chat == []

        got = []

        async def take(text):
            got.append(text)
            return True
        assert await steering.deliver(take) == 1
        assert got == [STEER_NOTE + 'Use the release build.']
        assert not steering.waiting() and [m.content for m in run.read] == ['Use the release build.']
        kinds = [(m.get('role'), m.get('type'), m.get('content')) for m in session.chat]
        # The words shown before it, then the message.
        assert kinds[-2:] == [('assistant', 'text', 'Building now.'),
                              ('User', 'steer', 'Use the release build.')]
        delivered = [e for e in events if e.get('type') == 'message_delivered']
        assert delivered and delivered[0]['ids'] == [run.read[0].id]
    finally:
        chat_runs.current_run.reset(token)


@pytest.mark.asyncio
async def test_a_message_stopped_mid_hand_over_is_not_lost():
    from cognitrix.sessions import runs as chat_runs
    from cognitrix.sessions.base import Session, _CliSteering

    session = Session(agent_id='a1')
    run = chat_runs.ChatRun(user_key='u', agent_id='a1', session_id=str(session.id), steerable=True)
    run.steer('Wait for me.')
    token = chat_runs.current_run.set(run)
    try:
        async def stopped(_text):
            raise asyncio.CancelledError

        async def output(_event):
            pass

        steering = _CliSteering(session, object(), 'web', output, {}, None)
        with pytest.raises(asyncio.CancelledError):
            await steering.deliver(stopped)
        run.finish({'type': 'turn_stopped', 'content': ''})
        assert [m['content'] for m in run.unsent] == ['Wait for me.']
    finally:
        chat_runs.current_run.reset(token)
