"""Messages the person sends while a coding agent CLI works reach the CLI
mid-turn (steering), not only when its turn ends.

Claude Code reads them on its stdin (stream-json, kept open while it works)
and replays each as it reads it; Codex gets them with app-server
``turn/steer``; the ACP CLIs have their prompt stopped between tool calls and
go on with the message. A message counts as read only once the CLI shows it
took it; otherwise it waits again for the turn's end."""

import asyncio
import json
import os
import stat
import sys
import textwrap

import pytest

from cognitrix.common.folders import READ, WRITE, Folder
from cognitrix.common.process_security import HostProcessMode
from cognitrix.providers import harness as h
from cognitrix.providers import harness_rpc as rpc
from cognitrix.providers.base import STEER_NOTE
from tests.test_harness_rpc import FAKE_ACP, FAKE_CODEX, _launcher, _turn


@pytest.fixture
def workdir(tmp_path, monkeypatch):
    from cognitrix.config import settings

    monkeypatch.setattr(settings, 'workdir', tmp_path)
    return tmp_path


class StubSteer:
    """What the chat hands the CLI (sessions/base.py _CliSteering), recorded.

    Each argument is one message waiting. ``one_at_a_time``: the next waits
    until the one before was read (a person writing again after seeing it)."""

    def __init__(self, *messages: str, one_at_a_time: bool = False):
        self.messages = list(messages)
        self.one_at_a_time = one_at_a_time
        self.out: list[list[str]] = []
        self.read: list[str] = []
        self.refused: list[str] = []

    def waiting(self) -> bool:
        return bool(self.messages) and not (self.one_at_a_time and self.out)

    def take(self):
        if not self.messages:
            return None
        taken = [self.messages.pop(0)] if self.one_at_a_time else self.messages[:]
        if not self.one_at_a_time:
            self.messages = []
        self.out.append(taken)
        return taken, STEER_NOTE + '\n\n'.join(taken)

    def refuse(self, messages):
        self.out.remove(messages)
        self.refused += messages
        self.messages = [*messages, *self.messages]

    async def confirm(self, messages):
        self.out.remove(messages)
        self.read += messages


# --- Claude Code ----------------------------------------------------------------------

FAKE_CLAUDE = textwrap.dedent('''\
    import json, os, sys, time
    log = open(os.environ['FAKE_LOG'], 'a')
    mode = os.environ.get('FAKE_MODE', 'fold')
    def out(o):
        print(json.dumps(o), flush=True)
    def take():
        line = sys.stdin.readline()
        m = json.loads(line)
        text = m['message']['content'][0]['text']
        # --replay-user-messages: what it reads comes back as it reads it.
        out({'type': 'user', 'message': {'role': 'user', 'content': m['message']['content']}, 'isReplay': True})
        return text
    def say(text):
        out({'type': 'stream_event', 'event': {'type': 'content_block_delta', 'delta': {'type': 'text_delta', 'text': text}}})
    def tool(cid):
        out({'type': 'assistant', 'message': {'content': [{'type': 'tool_use', 'id': cid, 'name': 'Bash', 'input': {'command': 'make'}}]}})
    def done(cid):
        out({'type': 'user', 'message': {'content': [{'type': 'tool_result', 'tool_use_id': cid, 'content': 'built'}]}})
    def result(text, usage, model_usage):
        out({'type': 'result', 'subtype': 'success', 'session_id': 'sess-1', 'result': text, 'usage': usage,
             'modelUsage': model_usage})
    log.write(json.dumps({'argv': sys.argv[1:]}) + '\\n'); log.flush()
    first = take()
    out({'type': 'system', 'subtype': 'init', 'session_id': 'sess-1', 'model': 'claude-sonnet-5-5'})
    if mode == 'noack':
        # Reads the request, then fails (signed out) without reading what came next.
        tool('n1')
        time.sleep(1.5)
        out({'type': 'result', 'subtype': 'error_during_execution', 'is_error': True, 'session_id': 'sess-1',
             'result': 'Not logged in', 'usage': {}})
        sys.exit(1)
    if mode == 'background':
        # Starts the tests in the background and answers; once stdin closes it
        # waits for them, then answers once more with how they went.
        out({'type': 'assistant', 'message': {'content': [{'type': 'tool_use', 'id': 'b1', 'name': 'Bash', 'input': {
            'command': 'pytest', 'description': 'Run the tests', 'run_in_background': True}}]}})
        out({'type': 'user', 'message': {'content': [{'type': 'tool_result', 'tool_use_id': 'b1',
                                                      'content': 'Command running in background with ID: bash_7'}]}})
        say('Started the tests.')
        result('Started the tests.', {'input_tokens': 5, 'output_tokens': 1},
               {'claude-sonnet-5-5': {'inputTokens': 5, 'outputTokens': 1}})
        rest = sys.stdin.read()
        log.write(json.dumps({'eof': True, 'rest': rest}) + '\\n'); log.flush()
        time.sleep(1.5)
        out({'type': 'system', 'subtype': 'task_notification', 'task_id': 'bash_7', 'status': 'completed'})
        say('All 12 tests passed.')
        result('All 12 tests passed.', {'input_tokens': 7, 'output_tokens': 2},
               {'claude-sonnet-5-5': {'inputTokens': 12, 'outputTokens': 3}})
        sys.exit(0)
    tool('s1')
    if mode == 'fold':
        steer = take()
        done('s1')
        say('Heard: ' + steer.splitlines()[-1])
        result('done', {'input_tokens': 10, 'output_tokens': 2},
               {'claude-sonnet-5-5': {'inputTokens': 10, 'outputTokens': 2}})
    else:  # 'late': the message is read only after this turn ends, as one more turn
        time.sleep(1.2)  # Cognitrix writes the message meanwhile; it waits in the pipe
        done('s1')
        say('First answer.')
        result('First answer.', {'input_tokens': 5, 'output_tokens': 1},
               {'claude-sonnet-5-5': {'inputTokens': 5, 'outputTokens': 1}})
        steer = take()
        tool('s2')
        again = take()  # a second message, sent while this second turn works
        done('s2')
        # No streamed text this time: the answer is only in the result.
        result('Second answer: ' + steer.splitlines()[-1] + ' / ' + again.splitlines()[-1],
               {'input_tokens': 9, 'output_tokens': 3},
               {'claude-sonnet-5-5': {'inputTokens': 14, 'outputTokens': 4}})  # the process's running total
    rest = sys.stdin.read()  # until Cognitrix closes stdin
    log.write(json.dumps({'eof': True, 'rest': rest}) + '\\n'); log.flush()
    time.sleep(float(os.environ.get('FAKE_EXIT_DELAY', '0')))  # stop hooks, saving its session
''')


@pytest.fixture
def fake_claude(tmp_path, monkeypatch):
    script = tmp_path / 'fake_claude.py'
    script.write_text(FAKE_CLAUDE)
    if os.name == 'nt':
        launcher = tmp_path / 'claude.cmd'
        launcher.write_text(f'@"{sys.executable}" "{script}" %*\n')
    else:
        launcher = tmp_path / 'claude'
        launcher.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n')
        launcher.chmod(launcher.stat().st_mode | stat.S_IEXEC)
    log = tmp_path / 'calls.jsonl'
    monkeypatch.setenv('COGNITRIX_CLAUDE_CODE_PATH', str(launcher))
    monkeypatch.setenv('FAKE_LOG', str(log))
    return log


async def _claude_turn(folder, messages, steer=None, wait_exit=True):
    from cognitrix.providers.base import LLM

    token = h.turn.set(h.TurnInfo(session_id='chat-1', folders=(folder,),
                                  host_process_mode=HostProcessMode.TRUSTED_LOCAL, steer=steer))
    try:
        shown, last = [], None
        async for item in h.stream(LLM(provider='claude-code', model='sonnet'), messages):
            shown.append(item.current_chunk)
            last = item
        # The turn ended on its answer; the CLI closes down on its own after.
        if wait_exit:
            await h._wait_exited('chat-1')
        return ''.join(shown), last
    finally:
        h.turn.reset(token)


def _log(path):
    return [json.loads(line) for line in path.read_text().splitlines()]


def test_claude_code_reads_a_message_sent_while_it_works(workdir, fake_claude, tmp_path):
    folder = Folder(str(tmp_path), WRITE, 'work', True)
    steer = StubSteer('Use the release build.')
    _shown, last = asyncio.run(_claude_turn(folder, [{'role': 'user', 'content': 'Build it'}], steer))
    assert last.error is None, last.error
    # Read in the same turn, after the tool call it was in: the reply answers it.
    assert 'Heard: Use the release build.' in last.llm_response
    assert steer.read == ['Use the release build.'] and steer.refused == []
    logged = _log(fake_claude)
    argv = logged[0]['argv']
    assert argv[argv.index('--input-format') + 1] == 'stream-json' and '--replay-user-messages' in argv
    # stdin was closed once its turn ended, so it exited instead of waiting.
    assert logged[-1] == {'eof': True, 'rest': ''}


def test_the_turn_ends_on_its_answer_not_when_the_cli_exits(workdir, fake_claude, tmp_path, monkeypatch):
    # Claude Code's exit (stop hooks, saving its session) took up to half a
    # minute, and the chat showed "Still working…" under the finished reply.
    import time

    monkeypatch.setenv('FAKE_EXIT_DELAY', '4')
    folder = Folder(str(tmp_path), WRITE, 'work', True)

    async def run():
        began = time.monotonic()
        _shown, last = await _claude_turn(folder, [{'role': 'user', 'content': 'Build it'}],
                                          StubSteer('Use the release build.'), wait_exit=False)
        took = time.monotonic() - began
        assert 'chat-1' in h._EXITING and h._EXITING['chat-1'].poll() is None  # still closing down
        await h._wait_exited('chat-1')  # the chat's next turn waits for it first
        return last, took

    last, took = asyncio.run(run())
    assert last.error is None, last.error
    assert 'Heard: Use the release build.' in last.llm_response
    assert took < 3.5
    assert _log(fake_claude)[-1] == {'eof': True, 'rest': ''}


def test_the_turn_waits_for_a_background_command_and_its_follow_up(workdir, fake_claude, tmp_path, monkeypatch):
    # Claude Code waits for a command it left running, then answers again with
    # its outcome: ending the turn on its first answer would lose that answer
    # and stop the command.
    monkeypatch.setenv('FAKE_MODE', 'background')
    folder = Folder(str(tmp_path), WRITE, 'work', True)
    statuses = []

    async def status(text):
        statuses.append(text)

    async def run():
        from cognitrix.providers.base import LLM

        token = h.turn.set(h.TurnInfo(session_id='chat-1', folders=(folder,),
                                      host_process_mode=HostProcessMode.TRUSTED_LOCAL, steer=StubSteer(),
                                      show_status=status))
        try:
            last = None
            async for item in h.stream(LLM(provider='claude-code', model='sonnet'),
                                       [{'role': 'user', 'content': 'Run the tests'}]):
                last = item
            await h._wait_exited('chat-1')
            return last
        finally:
            h.turn.reset(token)

    last = asyncio.run(run())
    assert last.error is None, last.error
    assert 'Started the tests.' in last.llm_response and 'All 12 tests passed.' in last.llm_response
    assert statuses == ['Waiting for a background command to finish: Run the tests. Stop ends it.']


def test_background_work_events_are_read():
    started = h.parse_line('claude-code', json.dumps({'type': 'system', 'subtype': 'task_started', 'task_id': 't1',
                                                      'tool_use_id': 'u1', 'description': 'Watch build'}))
    assert started[0].bg_start == (('u1', 't1'), 'Watch build')
    ended = h.parse_line('claude-code', json.dumps({'type': 'system', 'subtype': 'task_notification',
                                                    'task_id': 't1', 'status': 'failed'}))
    assert ended[0].bg_end == ('t1',)
    running = h.parse_line('claude-code', json.dumps({'type': 'system', 'subtype': 'task_progress', 'task_id': 't1'}))
    assert running == []
    # A plain command starts nothing in the background.
    plain = h.parse_line('claude-code', json.dumps({'type': 'assistant', 'message': {'content': [
        {'type': 'tool_use', 'id': 'u2', 'name': 'Bash', 'input': {'command': 'ls'}}]}}))
    assert not any(e.bg_start for e in plain)


def test_a_message_it_never_read_waits_again(workdir, fake_claude, tmp_path, monkeypatch):
    # Written to its stdin, then it failed before reading it: not delivered.
    monkeypatch.setenv('FAKE_MODE', 'noack')
    folder = Folder(str(tmp_path), WRITE, 'work', True)
    steer = StubSteer('Also run the linter.')
    _shown, last = asyncio.run(_claude_turn(folder, [{'role': 'user', 'content': 'Build it'}], steer))
    assert last.error
    assert steer.read == [] and steer.refused == ['Also run the linter.']


def test_a_message_read_after_its_turn_ends_gets_one_more_steerable_turn(workdir, fake_claude, tmp_path,
                                                                       monkeypatch):
    monkeypatch.setenv('FAKE_MODE', 'late')
    from cognitrix.providers import base

    recorded = []
    monkeypatch.setattr(base, 'record_usage', lambda u: recorded.append(dict(u)))
    folder = Folder(str(tmp_path), WRITE, 'work', True)
    steer = StubSteer('Use port 8080.', 'And log it.', one_at_a_time=True)
    _shown, last = asyncio.run(_claude_turn(folder, [{'role': 'user', 'content': 'Build it'}], steer))
    assert last.error is None, last.error
    # stdin stayed open after the first result: the second message reached the second turn.
    assert steer.read == ['Use port 8080.', 'And log it.'] and steer.refused == []
    # Each result's answer counts: the second one only came in its result.
    assert 'First answer.' in last.llm_response
    assert 'Second answer: Use port 8080. / And log it.' in last.llm_response
    assert _log(fake_claude)[-1] == {'eof': True, 'rest': ''}
    # Per-turn usage adds up; per-model usage is the process's running total, kept as is.
    assert last.usage['prompt_tokens'] == 14 and last.usage['completion_tokens'] == 4
    assert sum(u.get('prompt_tokens', 0) for u in recorded) == 14


def test_no_message_waiting_leaves_the_turn_as_it_was(workdir, tmp_path, monkeypatch):
    from tests.test_harness import FAKE_CLAUDE as PLAIN

    script = tmp_path / 'plain.py'
    script.write_text(PLAIN)
    launcher = tmp_path / 'claude'
    launcher.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n')
    launcher.chmod(launcher.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv('COGNITRIX_CLAUDE_CODE_PATH', str(launcher))
    monkeypatch.setenv('FAKE_LOG', str(tmp_path / 'plain.log'))
    if os.name == 'nt':
        pytest.skip('sh launcher')
    steer = StubSteer()
    _shown, last = asyncio.run(_claude_turn(Folder(str(tmp_path), WRITE, 'work', True),
                                            [{'role': 'user', 'content': 'Hi'}], steer))
    assert last.llm_response == 'Four.' and steer.read == []


def test_steering_reaches_only_the_call_it_was_given_to(workdir, tmp_path):
    # A later call in the same turn (the chat's summary on the same CLI) must not read the inbox.
    info = h.TurnInfo(session_id='c', folders=(), host_process_mode=HostProcessMode.DENY,
                      steer=StubSteer('x'))
    token = h.turn.set(info)
    try:
        async def one():
            from cognitrix.providers.base import LLM
            async for _ in h.stream(LLM(provider='claude-code', model='sonnet'), [{'role': 'user', 'content': 'x'}]):
                pass
        asyncio.run(one())  # refused at once (no shell here); it still took the steering
    finally:
        h.turn.reset(token)
    assert info.steer is None


# --- Codex ----------------------------------------------------------------------------

FAKE_CODEX_STEER = textwrap.dedent('''\
    import json, os, sys
    log = open(sys.argv[1], 'a')
    log.write(json.dumps(sys.argv[2:]) + '\\n')
    mode = os.environ.get('FAKE_MODE', 'take')
    def send(o):
        sys.stdout.write(json.dumps(o) + '\\n'); sys.stdout.flush()
    def read():
        line = sys.stdin.readline()
        if not line:
            sys.exit(0)
        m = json.loads(line)
        log.write(json.dumps(m) + '\\n'); log.flush()
        return m
    base = {'threadId': 'T1', 'turnId': 'U1'}
    def finish(text):
        send({'method': 'item/completed', 'params': {**base, 'item': {'id': 'm', 'type': 'agentMessage', 'text': text}}})
        send({'method': 'turn/completed', 'params': {'threadId': 'T1', 'turn': {'id': 'U1', 'status': 'completed'}}})
    while True:
        m = read()
        method, rid, p = m.get('method'), m.get('id'), m.get('params') or {}
        if method == 'initialize':
            send({'id': rid, 'result': {'userAgent': 'codex/1'}})
        elif method == 'thread/start':
            send({'id': rid, 'result': {'thread': {'id': 'T1'}}})
        elif method == 'turn/start':
            send({'id': rid, 'result': {'turn': {'id': 'U1', 'status': 'inProgress', 'items': []}}})
            if mode == 'late':
                # Its answer is out before the message arrives; then it says no.
                send({'method': 'item/completed', 'params': {**base, 'item': {'id': 'm', 'type': 'agentMessage',
                      'text': 'Tests passed.'}}})
            else:
                send({'method': 'item/started', 'params': {**base, 'item': {'id': 'i1', 'type': 'commandExecution', 'command': 'make'}}})
            s = read()
            while s.get('method') != 'turn/steer':
                s = read()
            if mode in ('refuse', 'late'):
                send({'id': s['id'], 'error': {'code': -32600, 'message': 'activeTurnNotSteerable'}})
                if mode == 'late':
                    send({'method': 'turn/completed', 'params': {'threadId': 'T1', 'turn': {'id': 'U1', 'status': 'completed'}}})
                    continue
                # Anything more would be a retry: give it a moment to arrive.
                import select
                if select.select([sys.stdin], [], [], 1.5)[0]:
                    read()
                finish('Done.')
                continue
            send({'id': s['id'], 'result': {'turnId': 'U1'}})
            send({'method': 'item/completed', 'params': {**base, 'item': {'id': 'i1', 'type': 'commandExecution',
                  'command': 'make', 'status': 'completed', 'exitCode': 0, 'aggregatedOutput': 'built'}}})
            finish('Heard: ' + s['params']['input'][0]['text'].splitlines()[-1])
''')


async def _rpc_turn(tmp_path, key, mode, steer, folders=None):
    from cognitrix.providers.base import LLM

    asked = []

    async def approve(name, params):
        asked.append(name)
        return True, ''

    token = h.turn.set(h.TurnInfo(session_id='chat-1',
                                  folders=folders or (Folder(str(tmp_path), WRITE, 'work', True),),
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
    assert 'Heard: Skip the docs.' in last.llm_response and steer.read == ['Skip the docs.']
    sent = [json.loads(line) for line in log.read_text().splitlines()[1:]]
    steered = next(m for m in sent if m.get('method') == 'turn/steer')
    assert steered['params']['threadId'] == 'T1' and steered['params']['expectedTurnId'] == 'U1'
    # No second turn: the message went into the one running.
    assert [m.get('method') for m in sent].count('turn/start') == 1


@pytest.mark.asyncio
async def test_codex_turning_a_message_down_is_not_retried(workdir, tmp_path, monkeypatch):
    launcher, log = _launcher(tmp_path, 'codex', FAKE_CODEX_STEER)
    monkeypatch.setenv('COGNITRIX_CODEX_PATH', str(launcher))
    monkeypatch.setenv('FAKE_MODE', 'refuse')
    steer = StubSteer('Skip the docs.')
    last, _asked = await _rpc_turn(tmp_path, 'codex', 'edit', steer)
    assert last.error is None, last.error
    sent = [json.loads(line) for line in log.read_text().splitlines()[1:]]
    assert [m.get('method') for m in sent].count('turn/steer') == 1
    # It waits for the turn's end instead (the chat sends it as the next turn).
    assert steer.read == [] and steer.messages == ['Skip the docs.']


@pytest.mark.asyncio
async def test_codex_answer_stays_the_answer_when_a_late_message_is_refused(workdir, tmp_path, monkeypatch):
    launcher, _log = _launcher(tmp_path, 'codex', FAKE_CODEX_STEER)
    monkeypatch.setenv('COGNITRIX_CODEX_PATH', str(launcher))
    monkeypatch.setenv('FAKE_MODE', 'late')
    steer = StubSteer('One more thing.')
    last, _asked = await _rpc_turn(tmp_path, 'codex', 'edit', steer)
    assert last.error is None, last.error
    assert last.llm_response == 'Tests passed.'
    assert steer.messages == ['One more thing.']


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
    # Nothing goes to the person; what it asks anyway is answered in the chat's folders.
    assert asked == [] and 'cmd=accept edit=accept' in last.llm_response


SILENT = textwrap.dedent('''\
    import sys, time
    sys.stdin.readline()
    time.sleep(30)
''')


@pytest.mark.asyncio
async def test_a_protocol_start_that_times_out_fails_the_turn(workdir, tmp_path, monkeypatch):
    launcher, _log = _launcher(tmp_path, 'codex', SILENT)
    monkeypatch.setenv('COGNITRIX_CODEX_PATH', str(launcher))
    real = rpc.Peer.request

    async def quick(self, method, params=None, timeout=None):
        return await real(self, method, params, timeout=0.3 if timeout else None)
    monkeypatch.setattr(rpc.Peer, 'request', quick)
    last, _asked = await _turn(tmp_path, 'codex', {}, mode='full')
    assert last.error and 'TimeoutError' in last.error


# --- ACP CLIs ---------------------------------------------------------------------------

FAKE_ACP_STEER = textwrap.dedent('''\
    import json, os, sys
    log = open(sys.argv[1], 'a')
    log.write(json.dumps(sys.argv[2:]) + '\\n')
    mode = os.environ.get('FAKE_MODE', 'take')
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
                # A call that started as the cancel arrived, never finished.
                update({'sessionUpdate': 'tool_call', 'toolCallId': 'c2', 'title': 'make test', 'kind': 'execute',
                        'status': 'in_progress', 'rawInput': {'command': 'make test'}})
                send({'id': rid, 'result': {'stopReason': 'cancelled', 'usage': {
                    'inputTokens': 5, 'outputTokens': 1, 'cachedReadTokens': 100, 'cachedWriteTokens': 20,
                    'thoughtTokens': 4}}})
            elif mode == 'fail':
                send({'id': rid, 'error': {'code': -32603, 'message': 'model overloaded'}})
            else:
                update({'sessionUpdate': 'agent_message_chunk', 'content': {'type': 'text',
                        'text': 'Heard: ' + said.splitlines()[-1]}})
                send({'id': rid, 'result': {'stopReason': 'end_turn', 'usage': {'inputTokens': 7, 'outputTokens': 3}}})
''')


async def _yes(_name, _params):
    return True, ''


@pytest.mark.parametrize('key', sorted(rpc.ACP_KEYS))
@pytest.mark.asyncio
async def test_acp_cli_goes_on_with_the_message_in_the_same_session(workdir, tmp_path, monkeypatch, key):
    launcher, log = _launcher(tmp_path, key, FAKE_ACP_STEER)
    monkeypatch.setenv(f"COGNITRIX_{key.upper().replace('-', '_')}_PATH", str(launcher))
    cards = []

    async def show(card):
        cards.append((card['status'], card.get('params', {}).get('command'), card.get('result')))
    steer = StubSteer('Use port 8080.')
    from cognitrix.providers.base import LLM
    token = h.turn.set(h.TurnInfo(session_id='chat-1', folders=(Folder(str(tmp_path), WRITE, 'work', True),),
                                  host_process_mode=HostProcessMode.TRUSTED_LOCAL, steer=steer, show_tool=show,
                                  approve=_yes))
    try:
        last = None
        async for item in h.stream(LLM(provider=key, model='', harness_mode='edit'),
                                   [{'role': 'user', 'content': 'go'}]):
            last = item
    finally:
        h.turn.reset(token)
    assert last.error is None, last.error
    assert last.llm_response.endswith('Heard: Use port 8080.') and steer.read == ['Use port 8080.']
    sent = [json.loads(line) for line in log.read_text().splitlines()[1:]]
    prompts = [m['params'] for m in sent if m.get('method') == 'session/prompt']
    assert len(prompts) == 2 and prompts[1]['sessionId'] == 'S1'
    assert prompts[1]['prompt'][0]['text'].startswith(STEER_NOTE)
    assert [m.get('method') for m in sent].count('session/new') == 1
    # Both prompts' usage counts, with cached reads/writes and thinking.
    assert last.usage['prompt_tokens'] == 5 + 100 + 20 + 7
    assert last.usage['completion_tokens'] == 1 + 4 + 3
    assert last.usage['cache_write_tokens'] == 20 and last.usage['cached_tokens'] == 100
    # The call the cancel cut short says it stopped, not done.
    assert ('error', 'make test', 'Stopped before it finished.') in cards
    assert not any(c[0] == 'done' and c[1] == 'make test' for c in cards)


@pytest.mark.asyncio
async def test_acp_usage_of_a_stopped_prompt_counts_when_the_next_fails(workdir, tmp_path, monkeypatch):
    launcher, _log = _launcher(tmp_path, 'opencode', FAKE_ACP_STEER)
    monkeypatch.setenv('COGNITRIX_OPENCODE_PATH', str(launcher))
    monkeypatch.setenv('FAKE_MODE', 'fail')
    from cognitrix.providers import base

    recorded = []
    monkeypatch.setattr(base, 'record_usage', lambda u: recorded.append(dict(u)))
    last, _asked = await _rpc_turn(tmp_path, 'opencode', 'edit', StubSteer('Use port 8080.'))
    assert last.error and 'overloaded' in last.error
    assert sum(u.get('prompt_tokens', 0) for u in recorded) == 125


@pytest.mark.asyncio
async def test_acp_message_counts_as_sent_only_once_the_new_prompt_went_out():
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
    steering = asyncio.ensure_future(turn.steer('x', timeout=5))
    await asyncio.sleep(0.05)
    assert Peer.notes == ['session/cancel'] and not steering.done()
    # Stop pressed before the old prompt ended: the new one never goes out.
    await turn.cancel()
    for _text, future in turn._follow_ups:
        future.set_result(False)  # what _run's cleanup does as the stopped prompt returns
    assert await steering is False
    assert not turn.can_steer()


def test_acp_usage_reads_every_field():
    assert rpc.acp_usage({'inputTokens': 10, 'outputTokens': 5, 'cachedReadTokens': 30, 'cachedWriteTokens': 7,
                          'thoughtTokens': 2}) == {'prompt_tokens': 47, 'completion_tokens': 7,
                                                   'cached_tokens': 30, 'cache_write_tokens': 7}


@pytest.mark.parametrize('key', sorted(rpc.ACP_KEYS))
@pytest.mark.asyncio
async def test_acp_full_runs_use_protocol_mode_and_ask_nobody(workdir, tmp_path, monkeypatch, key):
    launcher, _log = _launcher(tmp_path, key, FAKE_ACP)
    monkeypatch.setenv(f"COGNITRIX_{key.upper().replace('-', '_')}_PATH", str(launcher))
    last, asked = await _turn(tmp_path, key, {'Bash': False}, mode='full')
    assert last.error is None, last.error
    assert asked == [] and 'cmd=once edit=once own=once' in last.llm_response


def test_opencode_full_runs_keep_the_chats_folders_as_limits():
    _argv, env, _servers = h.rpc_command('opencode', 'opencode', model='', effort='', cwd='/w', tools_url=None,
                                         settings_file=None, extra_dirs=['/other'], mode='full')
    permission = json.loads(env['OPENCODE_CONFIG_CONTENT'])['permission']
    assert permission['edit'] == permission['bash'] == 'allow'
    # Only the chat's other folders are open; anything else is asked (and answered by full_approver).
    assert permission['external_directory'] == {'*': 'ask', '/other/**': 'allow'}
    _argv, env, _servers = h.rpc_command('opencode', 'opencode', model='', effort='', cwd='/w', tools_url=None,
                                         settings_file=None, extra_dirs=[])
    assert json.loads(env['OPENCODE_CONFIG_CONTENT'])['permission']['bash'] == 'ask'


@pytest.mark.asyncio
async def test_full_runs_never_write_a_read_only_folder(tmp_path):
    work, notes = tmp_path / 'work', tmp_path / 'notes'
    answer = h.full_approver(str(work), [work, notes], [work])
    assert (await answer('Bash', {'command': 'make'}))[0]
    assert (await answer('Write', {'file_path': 'src/a.py'}))[0]
    assert not (await answer('Write', {'file_path': str(notes / 'a.md')}))[0]
    assert not (await answer('Delete', {'file_path': str(tmp_path / 'elsewhere.txt')}))[0]
    assert (await answer('Read', {'paths': [str(notes / 'a.md')]}))[0]
    assert not (await answer('Read', {'paths': ['/etc/passwd']}))[0]


@pytest.mark.asyncio
async def test_a_full_opencode_run_refuses_edits_in_a_read_only_sibling_folder(workdir, tmp_path, monkeypatch):
    # FAKE_ACP asks to edit a file in the folder it is pointed at: here, a read-only one.
    work, notes = tmp_path / 'work', tmp_path / 'notes'
    work.mkdir()
    notes.mkdir()
    source = FAKE_ACP.replace("'rawInput': {'file_path': 'x/notes.md'}", f"'rawInput': {{'file_path': {str(notes / 'n.md')!r}}}")
    launcher, _log = _launcher(tmp_path, 'opencode', source)
    monkeypatch.setenv('COGNITRIX_OPENCODE_PATH', str(launcher))
    folders = (Folder(str(work), WRITE, 'work', True), Folder(str(notes), READ, 'notes', False))
    last, asked = await _rpc_turn(tmp_path, 'opencode', 'full', None, folders=folders)
    assert last.error is None, last.error
    assert 'cmd=once edit=no' in last.llm_response and asked == []


# --- the chat side ----------------------------------------------------------------------

@pytest.mark.asyncio
async def test_the_chat_saves_a_read_message_where_the_cli_read_it(monkeypatch):
    from cognitrix.sessions import runs as chat_runs
    from cognitrix.sessions.base import Session, _CliSteering, _ShownText

    session = Session(agent_id='a1')
    run = chat_runs.ChatRun(user_key='u', agent_id='a1', session_id=str(session.id), steerable=True)
    run.steer('Use the release build.')
    token = chat_runs.current_run.set(run)
    try:
        events, order = [], []

        async def output(event):
            events.append(event)
            order.append(event.get('type'))

        async def checkpoint():
            order.append('saved')

        class Agent:
            name = 'Pip'

        shown = _ShownText()
        shown.add('Building now.')
        steering = _CliSteering(session, Agent(), 'web', output, {'action': 'x'}, shown, checkpoint=checkpoint)
        assert steering.waiting()

        # Turned down: it waits again, nothing saved.
        messages, text = steering.take()
        assert text == STEER_NOTE + 'Use the release build.'
        assert not steering.waiting() and run.summary()['inbox'][0]['content'] == 'Use the release build.'
        steering.refuse(messages)
        assert [m.content for m in run.inbox] == ['Use the release build.'] and run.read == []
        assert session.chat == []

        messages, _text = steering.take()
        await steering.confirm(messages)
        assert not steering.waiting() and [m.content for m in run.read] == ['Use the release build.']
        assert run.in_flight == []
        kinds = [(m.get('role'), m.get('type'), m.get('content')) for m in session.chat]
        # The words shown before it, then the message.
        assert kinds[-2:] == [('assistant', 'text', 'Building now.'),
                              ('User', 'steer', 'Use the release build.')]
        # Saved before the page hears it was delivered.
        assert order == ['saved', 'message_delivered']
        delivered = [e for e in events if e.get('type') == 'message_delivered']
        assert delivered[0]['ids'] == [run.read[0].id]
    finally:
        chat_runs.current_run.reset(token)


def test_messages_on_their_way_count_toward_the_inbox_limit():
    from cognitrix.sessions import runs as chat_runs

    run = chat_runs.ChatRun(user_key='u', agent_id='a', session_id='s', steerable=True)
    for i in range(chat_runs.MAX_INBOX):
        run.steer(f'm{i}')
    taken = run.reserve()
    with pytest.raises(chat_runs.InboxFull):
        run.steer('one too many')
    run.put_back(taken)
    assert len(run.inbox) == chat_runs.MAX_INBOX and run.in_flight == []
    # Never confirmed when the turn ends: they come back unsent.
    taken = run.reserve()
    run.finish({'type': 'turn_stopped', 'content': ''})
    assert len(run.unsent) == chat_runs.MAX_INBOX


def test_a_closing_cli_is_one_shared_signal_reaped_and_quiet_after_the_loop_closes(workdir, fake_claude, tmp_path,
                                                                                    monkeypatch):
    # Waiters share one exit signal (a cancelled or second waiter takes no
    # guard away), the registry lets go of it once it exits, its pipes are
    # closed, and its reader posts nothing to the turn's loop once that closed.
    import threading

    monkeypatch.setenv('FAKE_EXIT_DELAY', '1.5')
    errors = []
    monkeypatch.setattr(threading, 'excepthook', lambda args: errors.append(args.exc_value))
    folder = Folder(str(tmp_path), WRITE, 'work', True)
    _shown, last = asyncio.run(_claude_turn(folder, [{'role': 'user', 'content': 'Build it'}],
                                            StubSteer('Use the release build.'), wait_exit=False))
    assert last.error is None, last.error
    proc = h._EXITING['chat-1']
    assert proc.poll() is None

    async def two_waiters():
        first = asyncio.create_task(h.wait_exited('chat-1', 10))
        await asyncio.sleep(0.05)
        first.cancel()  # a waiter that gives up
        return await h.wait_exited('chat-1', 10)

    assert asyncio.run(two_waiters()) is True
    assert proc.exited.wait(5) and proc.poll() is not None
    for _ in range(50):
        if 'chat-1' not in h._EXITING:
            break
        import time
        time.sleep(0.05)
    assert 'chat-1' not in h._EXITING
    assert proc.stdout.closed
    assert not [e for e in errors if isinstance(e, RuntimeError)]
