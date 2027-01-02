"""'Ask first' for Codex (app-server) and the ACP CLIs (Copilot CLI,
OpenCode, Antigravity CLI): their permission prompts become Cognitrix cards.

Fake CLIs speak each protocol on stdio: they ask about a command and a file
change, and say what they were told."""

import asyncio
import json
import os
import stat
import sys
import textwrap

import pytest

from cognitrix.common.folders import WRITE, Folder
from cognitrix.common.process_security import HostProcessMode
from cognitrix.providers import harness as h
from cognitrix.providers import harness_rpc as rpc

FAKE_ACP = textwrap.dedent('''\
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
    def ask(rid, call):
        send({'id': rid, 'method': 'session/request_permission', 'params': {'sessionId': 'S1', 'toolCall': call,
              'options': [{'optionId': 'always', 'name': 'Always', 'kind': 'allow_always'},
                          {'optionId': 'once', 'name': 'Allow', 'kind': 'allow_once'},
                          {'optionId': 'no', 'name': 'Reject', 'kind': 'reject_once'}]}})
        while True:
            m = read()
            if m.get('id') == rid and 'method' not in m:
                return m['result']['outcome']
    while True:
        m = read()
        method, rid, p = m.get('method'), m.get('id'), m.get('params') or {}
        if method == 'initialize':
            send({'id': rid, 'result': {'protocolVersion': 1, 'agentCapabilities': {
                'loadSession': True, 'mcpCapabilities': {'http': True}}}})
        elif method == 'session/new':
            send({'id': rid, 'result': {'sessionId': 'S1'}})
        elif method == 'session/load':
            send({'method': 'session/update', 'params': {'sessionId': 'S1', 'update': {
                'sessionUpdate': 'agent_message_chunk', 'content': {'type': 'text', 'text': 'OLD HISTORY'}}}})
            send({'id': rid, 'result': {}})
        elif method == 'session/prompt':
            said = p['prompt'][0]['text']
            send({'method': 'session/update', 'params': {'sessionId': 'S1', 'update': {
                'sessionUpdate': 'agent_thought_chunk', 'content': {'type': 'text', 'text': 'thinking'}}}})
            a = ask(900, {'toolCallId': 'c1', 'title': 'make test', 'kind': 'execute',
                          'rawInput': {'command': 'make test'}})
            b = ask(901, {'toolCallId': 'c2', 'title': 'Edit notes.md', 'kind': 'edit',
                          'locations': [{'path': p.get('cwd_hint') or 'notes.md'}], 'rawInput': {'file_path': 'x/notes.md'}})
            c = ask(902, {'toolCallId': 'c3', 'title': 'cognitrix__Lookup', 'kind': 'other', 'rawInput': {'q': 1}})
            text = f"cmd={a.get('optionId')} edit={b.get('optionId')} own={c.get('optionId')} heard={len(said)}"
            send({'method': 'session/update', 'params': {'sessionId': 'S1', 'update': {
                'sessionUpdate': 'agent_message_chunk', 'content': {'type': 'text', 'text': text}}}})
            send({'id': rid, 'result': {'stopReason': 'end_turn', 'usage': {'inputTokens': 7, 'outputTokens': 3}}})
''')


FAKE_CODEX = textwrap.dedent('''\
    import json, sys
    log = open(sys.argv[1], 'a')
    log.write(json.dumps(sys.argv[2:]) + '\\n')
    def send(o):
        assert 'jsonrpc' not in o
        sys.stdout.write(json.dumps(o) + '\\n'); sys.stdout.flush()
    def read():
        line = sys.stdin.readline()
        if not line:
            sys.exit(0)
        m = json.loads(line)
        log.write(json.dumps(m) + '\\n'); log.flush()
        return m
    def ask(rid, method, params):
        send({'id': rid, 'method': method, 'params': params})
        while True:
            m = read()
            if m.get('id') == rid and 'method' not in m:
                return m['result']
    while True:
        m = read()
        method, rid, p = m.get('method'), m.get('id'), m.get('params') or {}
        if 'jsonrpc' in m:
            raise SystemExit('jsonrpc field sent')
        if method == 'initialize':
            send({'id': rid, 'result': {'userAgent': 'codex/1'}})
        elif method == 'thread/start':
            send({'id': rid, 'result': {'thread': {'id': 'T1'}}})
        elif method == 'thread/resume':
            send({'id': rid, 'result': {'thread': {'id': p['threadId']}}})
        elif method == 'turn/start':
            send({'id': rid, 'result': {'turn': {'id': 'U1', 'status': 'inProgress', 'items': []}}})
            base = {'threadId': 'T1', 'turnId': 'U1'}
            send({'method': 'item/started', 'params': {**base, 'item': {'id': 'i1', 'type': 'commandExecution', 'command': 'npm test'}}})
            a = ask(500, 'item/commandExecution/requestApproval', {**base, 'itemId': 'i1', 'command': 'npm test'})
            send({'method': 'item/started', 'params': {**base, 'item': {'id': 'i2', 'type': 'fileChange',
                  'changes': [{'path': sys.argv[2], 'kind': 'update', 'diff': ''}], 'status': 'inProgress'}}})
            b = ask(501, 'item/fileChange/requestApproval', {**base, 'itemId': 'i2'})
            c = ask(502, 'item/permissions/requestApproval', {**base, 'itemId': 'i3', 'cwd': '/', 'permissions': {}})
            send({'method': 'item/completed', 'params': {**base, 'item': {'id': 'r', 'type': 'reasoning', 'summary': ['**Plan**']}}})
            send({'method': 'item/completed', 'params': {**base, 'item': {'id': 'm', 'type': 'agentMessage',
                  'text': f"cmd={a['decision']} edit={b['decision']} perms={json.dumps(c['permissions'])}"}}})
            send({'method': 'thread/tokenUsage/updated', 'params': {**base, 'tokenUsage': {
                  'last': {'inputTokens': 11, 'outputTokens': 4, 'cachedInputTokens': 2}}}})
            send({'method': 'turn/completed', 'params': {'threadId': 'T1', 'turn': {'id': 'U1', 'status': 'completed'}}})
''')


@pytest.fixture
def workdir(tmp_path, monkeypatch):
    from cognitrix.config import settings

    monkeypatch.setattr(settings, 'workdir', tmp_path)
    return tmp_path


def _launcher(tmp_path, key: str, source: str, *extra: str):
    script = tmp_path / f'{key}.py'
    script.write_text(source)
    log = tmp_path / f'{key}.log'
    args = ' '.join(f'"{a}"' for a in (str(log), *extra))
    if os.name == 'nt':
        launcher = tmp_path / f'{key}.cmd'
        launcher.write_text(f'@"{sys.executable}" "{script}" {args} %*\n')
    else:
        launcher = tmp_path / key
        launcher.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" {args} "$@"\n')
        launcher.chmod(launcher.stat().st_mode | stat.S_IEXEC)
    return launcher, log


async def _turn(tmp_path, key: str, answers: dict[str, bool], messages=('hello',), session_id='chat-1',
                system: str = '', cards: list | None = None, mode: str = 'ask'):
    from cognitrix.providers.base import LLM

    asked: list[tuple[str, dict]] = []

    async def approve(name, params):
        asked.append((name, params))
        return answers.get(name, True), ''

    async def call_tool(name, args):
        return 'ok'

    llm = LLM(provider=key, model='', harness_mode=mode)
    h.turn.set(h.TurnInfo(session_id=session_id, folders=(Folder(str(tmp_path), WRITE, 'work', True),),
                          host_process_mode=HostProcessMode.TRUSTED_LOCAL, tools=(
                              {'type': 'function', 'function': {'name': 'Lookup', 'parameters': {
                                  'type': 'object', 'properties': {}}}},),
                          call_tool=call_tool, approve=approve,
                          show_tool=_collect(cards) if cards is not None else None))
    last = None
    sent = [{'role': 'system', 'content': system}] if system else []
    sent += [{'role': 'user', 'content': m} for m in messages]
    async for item in h.stream(llm, sent):
        last = item
    return last, asked


def _collect(cards: list):
    async def show(card):
        cards.append((card['status'], card['name'], card['params'], card['result']))
    return show


@pytest.mark.parametrize('key', sorted(rpc.ACP_KEYS))
@pytest.mark.asyncio
async def test_acp_cli_asks_through_cards(workdir, tmp_path, monkeypatch, key):
    launcher, log = _launcher(tmp_path, key, FAKE_ACP)
    monkeypatch.setenv(f"COGNITRIX_{key.upper().replace('-', '_')}_PATH", str(launcher))

    last, asked = await _turn(tmp_path, key, {'Bash': False})
    assert last.error is None, last.error
    reply = last.llm_response
    # The command was refused, the edit allowed once (never "always"), the
    # lent Cognitrix tool allowed without a card.
    assert 'cmd=no edit=once own=once' in reply
    assert asked == [('Bash', {'command': 'make test'}), ('Write', {'file_path': 'x/notes.md'})]
    assert last.usage['completion_tokens'] == 3
    argv = log.read_text().splitlines()[0]
    assert {'copilot-cli': '--acp', 'opencode': 'acp',
            'antigravity-cli': 'acp'}[key] in argv

    # Next turn reopens the same session; its replayed history isn't shown again.
    last, _ = await _turn(tmp_path, key, {}, messages=('hello', 'again'))
    assert 'OLD HISTORY' not in last.llm_response
    sent = [line for line in log.read_text().splitlines() if '"session/load"' in line]
    assert sent, 'the second turn should load the session'


@pytest.mark.asyncio
async def test_codex_asks_through_cards(workdir, tmp_path, monkeypatch):
    target = str(tmp_path / 'a.py')
    launcher, log = _launcher(tmp_path, 'codex', FAKE_CODEX, target)
    monkeypatch.setenv('COGNITRIX_CODEX_PATH', str(launcher))

    cards: list = []
    last, asked = await _turn(tmp_path, 'codex', {'Bash': True, 'Write': False}, cards=cards)
    assert last.error is None, last.error
    # Its command shows as a tool card, closed when the turn ends without a result.
    assert cards == [('started', 'Run command', {'command': 'npm test'}, ''),
                     ('done', 'Run command', {'command': 'npm test'}, '')]
    assert '›' not in last.llm_response
    assert 'cmd=accept edit=decline perms={}' in last.llm_response
    assert asked == [('Bash', {'command': 'npm test'}), ('Write', {'file_path': target})]
    assert last.usage == {'prompt_tokens': 11, 'completion_tokens': 4, 'cached_tokens': 2}
    lines = log.read_text().splitlines()
    assert 'app-server' in lines[0]
    start = next(line for line in lines if '"thread/start"' in line)
    assert '"approvalPolicy": "on-request"' in start and '"approvalsReviewer": "user"' in start

    last, _ = await _turn(tmp_path, 'codex', {}, messages=('hello', 'again'))
    assert any('"thread/resume"' in line for line in log.read_text().splitlines())


@pytest.mark.asyncio
async def test_codex_starts_a_new_thread_when_the_prompt_changes(workdir, tmp_path, monkeypatch):
    launcher, log = _launcher(tmp_path, 'codex', FAKE_CODEX, str(tmp_path / 'a.py'))
    monkeypatch.setenv('COGNITRIX_CODEX_PATH', str(launcher))

    await _turn(tmp_path, 'codex', {}, system='Be brief.')
    lines = log.read_text().splitlines()
    start = next(line for line in lines if '"thread/start"' in line)
    # Codex keeps the person's own developer instructions; ours go in the message.
    assert 'developerInstructions' not in start
    assert 'Be brief.' in next(line for line in lines if '"turn/start"' in line)

    # Codex keeps a thread's first instructions on resume, so an edit starts a new thread.
    await _turn(tmp_path, 'codex', {}, messages=('hello', 'again'), system='Answer in French.')
    lines = log.read_text().splitlines()
    assert not any('"thread/resume"' in line for line in lines)
    assert sum('"thread/start"' in line for line in lines) == 2
    assert 'Answer in French.' in [line for line in lines if '"turn/start"' in line][-1]


def test_permission_mapping():
    name, shown, own = rpc.acp_permission_call({'toolCall': {'kind': 'execute', 'title': 'ls',
                                                             'rawInput': {'command': ['ls', '-la']}}})
    assert (name, shown, own) == ('Bash', {'command': 'ls -la'}, False)
    # A command never passes as a lent tool, whatever its title says.
    name, _shown, own = rpc.acp_permission_call(
        {'toolCall': {'kind': 'execute', 'title': 'cognitrix rm -rf x', 'rawInput': {'command': 'rm -rf x'}}},
        frozenset({'Lookup'}))
    assert name == 'Bash' and not own
    assert rpc.acp_answer([{'optionId': 'a', 'kind': 'allow_always'}], True) == {
        'outcome': {'outcome': 'selected', 'optionId': 'a'}}
    assert rpc.acp_answer([{'optionId': 'a', 'kind': 'allow_always'}], False) == {'outcome': {'outcome': 'cancelled'}}


def test_every_cli_can_ask_first():
    assert set(h.HARNESSES) <= h.ASK_HARNESSES


@pytest.mark.asyncio
async def test_a_cli_that_dies_mid_turn_ends_the_turn(workdir, tmp_path, monkeypatch):
    dying = FAKE_CODEX.replace("    elif method == 'turn/start':\n", "    elif method == 'turn/start':\n        sys.exit(3)\n")
    assert dying != FAKE_CODEX
    launcher, _log = _launcher(tmp_path, 'codex', dying, 'x')
    monkeypatch.setenv('COGNITRIX_CODEX_PATH', str(launcher))
    last, asked = await _turn(tmp_path, 'codex', {})
    assert last.error and 'Codex failed' in last.error
    assert asked == []


def test_acp_tool_calls_become_cards():
    got: list = []
    turn = rpc.AcpTurn(key='copilot-cli', label='Copilot CLI', emit=got.extend, approve=None,
                       lent=frozenset({'Lookup'}), event_type=h.Event)

    def update(**u):
        turn.on_notification('session/update', {'sessionId': 'S', 'update': u})

    update(sessionUpdate='tool_call', toolCallId='a', title='ls -la', kind='execute', status='pending',
           rawInput={'command': 'ls -la'})
    update(sessionUpdate='tool_call_update', toolCallId='a', status='completed',
           content=[{'type': 'content', 'content': {'type': 'text', 'text': 'a.py'}}])
    update(sessionUpdate='tool_call', toolCallId='b', title='cognitrix__Lookup', kind='other', status='pending')
    update(sessionUpdate='tool_call_update', toolCallId='b', status='completed')
    update(sessionUpdate='tool_call', toolCallId='c', title='notion-search', kind='other', status='failed')
    update(sessionUpdate='usage_update', used=4000, size=1000000)
    cards = [e.tool for e in got if e.tool]
    assert [(c['id'], c['status'], c['name']) for c in cards] == [
        ('a', 'started', 'Run command'), ('a', 'done', 'Run command'), ('c', 'error', 'notion-search')]
    assert cards[0]['params'] == {'title': 'ls -la', 'command': 'ls -la'} and cards[1]['result'] == 'a.py'
    assert got[-1].context == 4000 and got[-1].window == 1000000


def test_acp_updates_add_up_by_call_id():
    """Updates bring only what changed: input from an in-progress update and
    output from a later one both reach the finished card."""
    got: list = []
    turn = rpc.AcpTurn(key='copilot-cli', label='Copilot CLI', emit=got.extend, approve=None,
                       lent=frozenset(), event_type=h.Event)

    def update(**u):
        turn.on_notification('session/update', {'sessionId': 'S', 'update': u})

    update(sessionUpdate='tool_call', toolCallId='a', title='Run', kind='execute', status='pending')
    update(sessionUpdate='tool_call_update', toolCallId='a', status='in_progress', rawInput={'command': 'make'})
    update(sessionUpdate='tool_call_update', toolCallId='a', status='in_progress',
           content=[{'type': 'content', 'content': {'type': 'text', 'text': 'built'}}])
    update(sessionUpdate='tool_call_update', toolCallId='a', status='completed')
    cards = [e.tool for e in got if e.tool]
    assert cards[-1]['status'] == 'done' and cards[-1]['result'] == 'built'
    assert cards[-1]['params'] == {'title': 'Run', 'command': 'make'}
    assert [c['status'] for c in cards] == ['started', 'started', 'done']


def _codex_item(turn, method, **item):
    turn.on_notification(method, {'item': item})


def test_codex_mcp_errors_sub_agents_and_stopped_turns():
    got: list = []
    turn = rpc.CodexTurn(label='Codex', emit=got.extend, approve=None, event_type=h.Event)
    # A failed MCP call that explains itself in result.content, with error empty.
    _codex_item(turn, 'item/started', type='mcpToolCall', id='m', server='github', tool='create_issue', arguments={})
    _codex_item(turn, 'item/completed', type='mcpToolCall', id='m', server='github', tool='create_issue',
                arguments={}, status='failed', error=None,
                result={'content': [{'type': 'text', 'text': 'Not allowed'}], 'isError': True})
    # A sub-agent call.
    _codex_item(turn, 'item/started', type='collabAgentToolCall', id='s', tool='spawn_agent', prompt='Look',
                status='inProgress')
    _codex_item(turn, 'item/completed', type='collabAgentToolCall', id='s', tool='spawn_agent', prompt='Look',
                status='completed', agentsStates={'t2': {'status': 'completed', 'message': 'Found it'}})
    # A command still running when the turn is stopped.
    _codex_item(turn, 'item/started', type='commandExecution', id='c', command='sleep 9')
    turn.on_notification('turn/completed', {'turn': {'status': 'interrupted'}})
    cards = [e.tool for e in got if e.tool]
    assert (cards[1]['status'], cards[1]['result']) == ('error', 'Not allowed')
    assert cards[2]['name'] == 'Start sub-agent' and cards[3]['result'] == 't2: completed - Found it'
    assert (cards[-1]['id'], cards[-1]['status'], cards[-1]['name']) == ('c', 'error', 'Run command')


def test_codex_exec_sub_agent_and_mcp_error_lines():
    lines = [
        {'type': 'item.completed', 'item': {'id': 'm', 'type': 'mcp_tool_call', 'server': 's', 'tool': 't',
                                            'arguments': {}, 'status': 'failed', 'error': None,
                                            'result': {'content': [{'type': 'text', 'text': 'Bad input'}]}}},
        {'type': 'item.started', 'item': {'id': 'x', 'type': 'collab_tool_call', 'tool': 'wait'}},
    ]
    events = [e for line in lines for e in h.parse_line('codex', json.dumps(line))]
    cards = [e.tool for e in events if e.tool]
    assert cards[0]['status'] == 'error' and cards[0]['result'] == 'Bad input'
    assert cards[-1]['name'] == 'Wait for sub-agents' and cards[-1]['status'] == 'started'


async def test_codex_writes_only_where_no_read_only_folder_sits_inside(monkeypatch):
    sent: dict = {}

    class FakePeer:
        closed = False

        async def request(self, method, params, timeout=None):
            sent[method] = params
            if method == 'thread/start':
                return {'thread': {'id': 'T'}}
            if method == 'turn/start':
                turn.on_notification('turn/completed', {'turn': {'status': 'completed'}})
                return {'turn': {'id': 'U'}}
            return {}

        def notify(self, *a):
            pass

    turn = rpc.CodexTurn(label='Codex', emit=lambda e: None, approve=None, event_type=h.Event)
    await turn.run(FakePeer(), cwd='/w', extra_dirs=['/x'], model='', resume=None, text='hi', full_text='hi',
                   mcp_servers=[], writable_roots=[])
    assert sent['thread/start']['sandbox'] == 'read-only'
    assert sent['turn/start']['sandboxPolicy'] == {'type': 'readOnly'}


@pytest.mark.parametrize('key', sorted(rpc.ACP_KEYS))
@pytest.mark.asyncio
async def test_every_cli_asks_the_person_in_edit_runs_too(workdir, tmp_path, monkeypatch, key):
    """What a CLI asks about in an 'edit' run reaches the person as a card, the
    same as in an 'ask' run, instead of being refused with nobody asked."""
    launcher, log = _launcher(tmp_path, key, FAKE_ACP)
    monkeypatch.setenv(f"COGNITRIX_{key.upper().replace('-', '_')}_PATH", str(launcher))
    last, asked = await _turn(tmp_path, key, {'Bash': False}, mode='edit')
    assert last.error is None, last.error
    assert asked == [('Bash', {'command': 'make test'}), ('Write', {'file_path': 'x/notes.md'})]


@pytest.mark.parametrize('key', sorted(rpc.ACP_KEYS) + ['codex'])
@pytest.mark.asyncio
async def test_a_read_only_run_keeps_the_clis_own_read_only_mode(workdir, tmp_path, monkeypatch, key):
    """Read-only runs stay one-shot, in the CLI's own read-only mode: protocol
    mode wouldn't keep it, and a card could let a command change things."""
    launcher, log = _launcher(tmp_path, key, FAKE_CODEX if key == 'codex' else FAKE_ACP, str(tmp_path / 'a.py'))
    monkeypatch.setenv(f"COGNITRIX_{key.upper().replace('-', '_')}_PATH", str(launcher))
    _last, asked = await _turn(tmp_path, key, {}, mode='read_only')
    argv = log.read_text().splitlines()[0]
    assert asked == []
    assert '--acp' not in argv and ' acp' not in argv and 'app-server' not in argv
    expected = {'antigravity-cli': '"plan"', 'codex': '"read-only"'}.get(key)
    if expected:
        assert expected in argv, argv


@pytest.mark.asyncio
async def test_codex_edit_runs_ask_through_cards(workdir, tmp_path, monkeypatch):
    target = str(tmp_path / 'a.py')
    launcher, log = _launcher(tmp_path, 'codex', FAKE_CODEX, target)
    monkeypatch.setenv('COGNITRIX_CODEX_PATH', str(launcher))
    last, asked = await _turn(tmp_path, 'codex', {'Bash': True, 'Write': False}, mode='edit')
    assert last.error is None, last.error
    assert asked == [('Bash', {'command': 'npm test'}), ('Write', {'file_path': target})]
    assert 'app-server' in log.read_text().splitlines()[0]


def test_acp_reads_keep_every_target():
    name, shown, own = rpc.acp_permission_call({'toolCall': {
        'kind': 'read', 'title': 'ReadManyFiles', 'rawInput': {'paths': ['/a/x.py', '/b/y.py']},
        'locations': [{'path': '/c/z.py'}]}})
    assert (name, own) == ('Read', False) and shown == {'paths': ['/c/z.py', '/a/x.py', '/b/y.py']}
    _name, shown, _own = rpc.acp_permission_call({'toolCall': {'kind': 'search', 'title': 'Search', 'rawInput': {}}})
    assert shown == {'paths': []}


@pytest.mark.parametrize('key,prompt', [('opencode', 140), ('copilot-cli', 140)])
@pytest.mark.asyncio
async def test_acp_usage_counts_cached_tokens_once(key, prompt):
    """The input count leaves the cached tokens out: they are added once."""
    got: list = []

    class FakePeer:
        closed = False

        async def request(self, method, params, timeout=None):
            if method == 'session/new':
                return {'sessionId': 'S'}
            if method == 'session/prompt':
                return {'stopReason': 'end_turn',
                        'usage': {'inputTokens': 100, 'cachedReadTokens': 40, 'outputTokens': 5}}
            return {}

    turn = rpc.AcpTurn(key=key, label=key, emit=got.extend, approve=None, event_type=h.Event)
    await turn.run(FakePeer(), cwd='/w', extra_dirs=[], model='', resume=None, text='hi', full_text='hi',
                   mcp_servers=[])
    usage = next(e.usage for e in got if e.usage)
    assert usage['prompt_tokens'] == prompt and usage['cached_tokens'] == 40


def test_effort_survives_protocol_mode():
    for effort in ('low', 'medium', 'high', 'xhigh', 'max'):
        for model in ('', 'gemini-4-carbon', 'gemini-3.8-flash-medium'):
            argv = rpc.acp_argv('antigravity-cli', 'agy', model=model, extra_dirs=[], effort=effort)
            assert argv == ['agy', 'acp', '--process-per-session']
            assert '--effort' not in argv
    assert '--reasoning-effort=minimal' in rpc.acp_argv('copilot-cli', 'copilot', model='', extra_dirs=[],
                                                        effort='minimal')


def test_max_effort_in_acp_protocol_mode():
    argv = rpc.acp_argv('copilot-cli', 'copilot', model='claude-opus-5.6', extra_dirs=[], effort='max')
    assert '--reasoning-effort=xhigh' in argv
    rpc_argv, _, _ = h.rpc_command('copilot-cli', 'copilot', model='claude-opus-5.6', effort='max',
                                   cwd='/w', tools_url=None, extra_dirs=[])
    assert '--reasoning-effort=xhigh' in rpc_argv
    agy_argv = rpc.acp_argv('antigravity-cli', 'agy', model='gemini-4-hydrogen', extra_dirs=[], effort='max')
    assert agy_argv == ['agy', 'acp', '--process-per-session']
    assert '--effort' not in agy_argv
    agy_rpc_argv, _, _ = h.rpc_command('antigravity-cli', 'agy', model='gemini-4-hydrogen', effort='max',
                                       cwd='/w', tools_url=None, extra_dirs=[])
    assert '--effort' not in agy_rpc_argv


@pytest.mark.asyncio
async def test_acp_turn_applies_effort_via_thought_level_config_option():
    sent: list[tuple[str, dict]] = []

    class FakePeer:
        closed = False

        async def request(self, method, params, timeout=None):
            sent.append((method, params))
            if method == 'initialize':
                return {'protocolVersion': 1, 'agentCapabilities': {}}
            if method == 'session/new':
                return {
                    'sessionId': 'S1',
                    'configOptions': [
                        {
                            'id': 'model',
                            'category': 'model',
                            'type': 'select',
                            'currentValue': 'gemini-4-neon',
                            'options': [{'value': 'gemini-4-neon'}, {'value': 'gemini-4-carbon'}],
                        },
                        {
                            'id': 'thought_level',
                            'category': 'thought_level',
                            'type': 'select',
                            'currentValue': 'low',
                            'options': [
                                {'value': 'low'}, {'value': 'medium'}, {'value': 'high'}, {'value': 'xhigh'},
                            ],
                        },
                    ],
                }
            if method == 'session/set_config_option' and params.get('configId') == 'model':
                # Switching model resets thought_level to high (mirrors live agy acp).
                return {
                    'configOptions': [
                        {
                            'id': 'model',
                            'category': 'model',
                            'type': 'select',
                            'currentValue': params['value'],
                            'options': [{'value': 'gemini-4-neon'}, {'value': 'gemini-4-carbon'}],
                        },
                        {
                            'id': 'thought_level',
                            'category': 'thought_level',
                            'type': 'select',
                            'currentValue': 'high',
                            'options': [{'value': 'low'}, {'value': 'medium'}, {'value': 'high'}],
                        },
                    ],
                }
            if method == 'session/prompt':
                return {'stopReason': 'end_turn'}
            return {}

    turn = rpc.AcpTurn(key='antigravity-cli', label='Antigravity CLI', emit=lambda _e: None,
                       approve=None, event_type=h.Event)
    await turn.run(
        FakePeer(),
        cwd='/w',
        extra_dirs=[],
        model='gemini-4-carbon',
        effort='low',
        resume=None,
        text='hi',
        full_text='hi',
        mcp_servers=[],
    )
    config_calls = [p for m, p in sent if m == 'session/set_config_option']
    assert config_calls == [
        {'sessionId': 'S1', 'configId': 'model', 'value': 'gemini-4-carbon'},
        {'sessionId': 'S1', 'configId': 'thought_level', 'value': 'low'},
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'model,effort,current_value,options,expected_value',
    [
        # Maps max -> xhigh when max is not advertised.
        ('gemini-4-neon', 'max', 'high', ['low', 'medium', 'high', 'xhigh'], 'xhigh'),
        # Keeps max when max is explicitly advertised.
        ('gemini-4-neon', 'max', 'high', ['low', 'medium', 'high', 'max'], 'max'),
        # Skips when currentValue already matches (direct and after max -> xhigh mapping).
        ('gemini-4-neon', 'high', 'high', ['low', 'medium', 'high', 'xhigh'], None),
        ('gemini-4-neon', 'max', 'xhigh', ['low', 'medium', 'high', 'xhigh'], None),
        # Skips when model slug already encodes effort suffix.
        ('gemini-3.8-flash-medium', 'low', 'high', ['low', 'medium', 'high', 'xhigh'], None),
        ('gemini-4-hydrogen-max', 'low', 'high', ['low', 'medium', 'high', 'xhigh'], None),
    ],
)
async def test_acp_turn_effort_mapping_and_skips(model, effort, current_value, options, expected_value):
    sent: list[tuple[str, dict]] = []

    class FakePeer:
        closed = False

        async def request(self, method, params, timeout=None):
            sent.append((method, params))
            if method == 'initialize':
                return {'protocolVersion': 1, 'agentCapabilities': {}}
            if method == 'session/new':
                return {
                    'sessionId': 'S1',
                    'configOptions': [{
                        'id': 'thought_level',
                        'category': 'thought_level',
                        'type': 'select',
                        'currentValue': current_value,
                        'options': [{'value': v} for v in options],
                    }],
                }
            if method == 'session/prompt':
                return {'stopReason': 'end_turn'}
            return {}

    turn = rpc.AcpTurn(key='antigravity-cli', label='Antigravity CLI', emit=lambda _e: None,
                       approve=None, event_type=h.Event)
    await turn.run(
        FakePeer(),
        cwd='/w',
        extra_dirs=[],
        model=model,
        effort=effort,
        resume=None,
        text='hi',
        full_text='hi',
        mcp_servers=[],
    )
    effort_calls = [
        p for m, p in sent
        if m == 'session/set_config_option' and p.get('configId') == 'thought_level'
    ]
    if expected_value is None:
        assert effort_calls == []
    else:
        assert effort_calls == [{'sessionId': 'S1', 'configId': 'thought_level', 'value': expected_value}]


@pytest.mark.asyncio
async def test_acp_turn_effort_rpc_error_is_handled_gracefully():
    got: list = []

    class FakePeer:
        closed = False

        async def request(self, method, params, timeout=None):
            if method == 'initialize':
                return {'protocolVersion': 1, 'agentCapabilities': {}}
            if method == 'session/new':
                return {
                    'sessionId': 'S1',
                    'configOptions': [{
                        'id': 'thought_level',
                        'category': 'thought_level',
                        'type': 'select',
                        'currentValue': 'high',
                        'options': [{'value': 'low'}, {'value': 'medium'}, {'value': 'high'}],
                    }],
                }
            if method == 'session/set_config_option':
                raise rpc.RpcError('Thinking level "xhigh" is not offered', code=-32602)
            if method == 'session/prompt':
                return {'stopReason': 'end_turn'}
            return {}

    turn = rpc.AcpTurn(key='antigravity-cli', label='Antigravity CLI', emit=got.extend,
                       approve=None, event_type=h.Event)
    await turn.run(
        FakePeer(),
        cwd='/w',
        extra_dirs=[],
        model='gemini-4-carbon',
        effort='max',
        resume=None,
        text='hi',
        full_text='hi',
        mcp_servers=[],
    )
    assert any(e.activity and 'Could not pick the effort' in e.activity for e in got)
    assert not any(e.error for e in got)


def test_stderr_hint_ignores_cli_flag_help_lines():
    from types import SimpleNamespace

    proc = SimpleNamespace(stderr_lines=[
        'Usage: agy acp [flags]\n',
        'Flags:\n',
        '  --login                           Log in with Google interactively, then exit (ACP terminal auth)\n',
        '  --process-per-session             Serve each session from an isolated worker process\n',
        '  --use_stubby_auth                 Use LOAS auth\n',
        '  --worker                          Serve a single session for an ACP front process (internal)\n',
        'Error: flags provided but not defined: -effort\n',
    ])
    assert h._stderr_hint(proc) == 'Error: flags provided but not defined: -effort'

    auth_proc = SimpleNamespace(stderr_lines=[
        '  --use_stubby_auth                 Use LOAS auth\n',
        'Error: Unauthorized — please sign in first\n',
        'Some trailing diagnostic\n',
    ])
    assert h._stderr_hint(auth_proc) == 'Error: Unauthorized — please sign in first'


@pytest.mark.asyncio
async def test_codex_rpc_normalizes_max_effort_to_xhigh():
    sent: dict = {}

    class FakePeer:
        closed = False

        async def request(self, method, params, timeout=None):
            sent[method] = params
            if method == 'thread/start':
                return {'thread': {'id': 'T'}}
            if method == 'turn/start':
                turn.on_notification('turn/completed', {'turn': {'status': 'completed'}})
                return {'turn': {'id': 'U'}}
            return {}

        def notify(self, *a):
            pass

    turn = rpc.CodexTurn(label='Codex', emit=lambda e: None, approve=None, event_type=h.Event)
    await turn.run(FakePeer(), cwd='/w', extra_dirs=[], model='gpt-6.2-sol', effort='max',
                   resume=None, text='hi', full_text='hi', mcp_servers=[])
    assert sent['turn/start']['effort'] == 'xhigh'


@pytest.mark.parametrize('refuse', [False, True])
@pytest.mark.asyncio
async def test_codex_gets_attached_images_as_local_images(refuse):
    from cognitrix.providers.harness_attach import Attached

    sent: list = []

    class FakePeer:
        closed = False

        async def request(self, method, params, timeout=None):
            if method == 'thread/start':
                return {'thread': {'id': 'T'}}
            if method == 'turn/start':
                sent.append(params)
                if refuse and len(params['input']) > 1:
                    raise rpc.RpcError('unknown variant localImage')
                turn.on_notification('turn/completed', {'turn': {'status': 'completed'}})
                return {'turn': {'id': 'U'}}
            return {}

        def notify(self, *a):
            pass

    images = [Attached(path='/d/image-1.png', mime='image/png', data='AA=='), Attached(path='/d/a.pdf')]
    turn = rpc.CodexTurn(label='Codex', emit=lambda e: None, approve=None, event_type=h.Event)
    await turn.run(FakePeer(), cwd='/w', extra_dirs=[], model='', resume=None, text='hi', full_text='hi',
                   mcp_servers=[], images=images)
    assert sent[0]['input'] == [{'type': 'text', 'text': 'hi'}, {'type': 'localImage', 'path': '/d/image-1.png'}]
    # An app-server that won't take them still gets the message (with the paths).
    assert len(sent) == (2 if refuse else 1)
    assert sent[-1]['input'][0] == {'type': 'text', 'text': 'hi'}


@pytest.mark.parametrize('takes_images', [False, True])
@pytest.mark.asyncio
async def test_acp_clis_get_images_when_they_take_them(takes_images):
    from cognitrix.providers.harness_attach import Attached

    sent: dict = {}

    class FakePeer:
        closed = False

        async def request(self, method, params, timeout=None):
            sent[method] = params
            if method == 'initialize':
                return {'agentCapabilities': {'promptCapabilities': {'image': takes_images}}}
            if method == 'session/new':
                return {'sessionId': 'S'}
            if method == 'session/prompt':
                return {'stopReason': 'end_turn'}
            return {}

    images = [Attached(path='/d/image-1.png', mime='image/png', data='AA==')]
    turn = rpc.AcpTurn(key='opencode', label='OpenCode', emit=lambda e: None, approve=None, event_type=h.Event)
    await turn.run(FakePeer(), cwd='/w', extra_dirs=[], model='', resume=None, text='hi', full_text='hi',
                   mcp_servers=[], images=images)
    prompt = sent['session/prompt']['prompt']
    assert prompt[0] == {'type': 'text', 'text': 'hi'}
    assert prompt[1:] == ([{'type': 'image', 'mimeType': 'image/png', 'data': 'AA=='}] if takes_images else [])


@pytest.mark.asyncio
async def test_a_slow_cli_reader_does_not_block_the_event_loop():
    """A big prompt (images) is written by the writer thread, not the loop."""
    import threading
    import time as _time

    class SlowPipe:
        def __init__(self):
            self.got: list = []
            self.release = threading.Event()

        def write(self, data):
            self.release.wait(2)
            self.got.append(data)

        def flush(self):
            pass

    class Proc:
        stdin = SlowPipe()

    peer = rpc.Peer(Proc(), asyncio.Queue())
    started = _time.monotonic()
    peer.notify('session/prompt', {'data': 'x' * 600_000})
    peer.notify('second', {})
    await asyncio.sleep(0.03)
    assert _time.monotonic() - started < 0.5  # the loop kept running
    Proc.stdin.release.set()
    for _ in range(100):
        if len(Proc.stdin.got) == 2:
            break
        await asyncio.sleep(0.01)
    # In order.
    assert [json.loads(d)['method'] for d in Proc.stdin.got] == ['session/prompt', 'second']


@pytest.mark.asyncio
async def test_a_failed_write_ends_waiting_requests():
    class Broken:
        def write(self, data):
            raise BrokenPipeError('gone')

        def flush(self):
            pass

    class Proc:
        stdin = Broken()

    peer = rpc.Peer(Proc(), asyncio.Queue())
    with pytest.raises(rpc.Closed):
        await peer.request('initialize', {}, timeout=2)


def test_opencode_reads_the_attached_files_without_asking():
    argv, env, _ = h.rpc_command('opencode', 'opencode', model='', effort='', cwd='/w', tools_url=None,
                                 extra_dirs=[], read_files=['/d/t/a.pdf'])
    outside = json.loads(env['OPENCODE_CONFIG_CONTENT'])['permission']['external_directory']
    assert outside == {'*': 'ask', '/d/t/*': 'allow', '/d/t/**': 'allow'}
    _, env, _ = h.rpc_command('opencode', 'opencode', model='', effort='', cwd='/w', tools_url=None,
                              extra_dirs=[])
    assert json.loads(env['OPENCODE_CONFIG_CONTENT'])['permission']['external_directory'] == 'ask'


def test_antigravity_gets_the_lent_tools_on_the_session(tmp_path):
    # Not through a per-turn workspace folder: a resumed session keeps the
    # first turn's folder, deleted by then, and loses call_mcp_tool.
    argv, _, servers = h.rpc_command('antigravity-cli', 'agy', model='', effort='', cwd='/w',
                                     tools_url='http://127.0.0.1:9/mcp',
                                     extra_dirs=['/other'])
    assert servers == [{'type': 'http', 'name': 'cognitrix', 'url': 'http://127.0.0.1:9/mcp', 'headers': []}]
    assert not any(h.AGY_TOOLS_DIR_PREFIX in a for a in argv)
    assert argv[argv.index('--add-dir') + 1] == '/other'


@pytest.mark.asyncio
async def test_codex_sends_no_image_input_for_a_text_only_model():
    from cognitrix.providers.harness_attach import Attached

    sent: list = []

    class FakePeer:
        closed = False

        async def request(self, method, params, timeout=None):
            if method == 'thread/start':
                return {'thread': {'id': 'T'}}
            if method == 'turn/start':
                sent.append(params)
                turn.on_notification('turn/completed', {'turn': {'status': 'completed'}})
                return {'turn': {'id': 'U'}}
            return {}

        def notify(self, *a):
            pass

    # Staged for a text-only model: the file, no preview.
    images = [Attached(path='/d/image-1.png', mime='image/png')]
    turn = rpc.CodexTurn(label='Codex', emit=lambda e: None, approve=None, event_type=h.Event)
    await turn.run(FakePeer(), cwd='/w', extra_dirs=[], model='', resume=None, text='hi', full_text='hi',
                   mcp_servers=[], images=images)
    assert sent[0]['input'] == [{'type': 'text', 'text': 'hi'}]


def test_codex_reasoning_summary_is_timed_from_its_item_start(monkeypatch):
    """The summary comes when the reasoning item completes: its time is the
    item's own, whatever the wait before the next card or word."""
    now = [5.0]
    monkeypatch.setattr(rpc.time, 'monotonic', lambda: now[0])
    got: list = []
    turn = rpc.CodexTurn(label='Codex', emit=got.extend, approve=None, event_type=h.Event)
    turn.on_notification('item/started', {'item': {'type': 'reasoning', 'id': 'r1'}})
    now[0] = 20.0
    turn.on_notification('item/completed', {'item': {'type': 'reasoning', 'id': 'r1', 'summary': ['Plan it']}})
    assert [(e.activity, e.thought_done, e.thought_ms) for e in got] == [('Plan it\n', True, 15000)]
    # One whose start was never seen stays untimed.
    got.clear()
    turn.on_notification('item/completed', {'item': {'type': 'reasoning', 'id': 'r2', 'summary': ['More']}})
    assert got[0].thought_done and got[0].thought_ms is None


def _wrapper(server='cognitrix', tool='Lookup', kind='other', **extra):
    return {'toolCall': {'toolCallId': 'w', 'title': 'call_mcp_tool', 'kind': kind,
                         'rawInput': {'ServerName': server, 'ToolName': tool, 'Arguments': {'q': 'x'}, **extra}},
            'options': [{'optionId': 'y', 'kind': 'allow_once'}, {'optionId': 'n', 'kind': 'reject_once'}]}


async def _ask(key, params, lent=frozenset({'Lookup'})):
    asked: list = []

    async def approve(name, shown):
        asked.append(name)
        return False, 'no'

    turn = rpc.AcpTurn(key=key, label=key, emit=lambda e: None, approve=approve, lent=lent, event_type=h.Event)
    answer = await turn.on_request('session/request_permission', params)
    return answer, asked


@pytest.mark.asyncio
async def test_antigravity_call_mcp_tool_on_a_lent_tool_needs_no_card():
    answer, asked = await _ask('antigravity-cli', _wrapper())
    assert asked == [] and answer['outcome']['optionId'] == 'y'


@pytest.mark.asyncio
@pytest.mark.parametrize('key,params,lent', [
    ('copilot-cli', _wrapper(), frozenset({'Lookup'})),            # not Antigravity
    ('opencode', _wrapper(), frozenset({'Lookup'})),
    ('antigravity-cli', _wrapper(server='other'), frozenset({'Lookup'})),
    ('antigravity-cli', _wrapper(tool='Delete_All'), frozenset({'Lookup'})),  # not lent this turn
    ('antigravity-cli', _wrapper(), frozenset()),                   # no bridge this turn
    ('antigravity-cli', _wrapper(kind='read'), frozenset({'Lookup'})),
    ('antigravity-cli', _wrapper(command='rm -rf x'), frozenset({'Lookup'})),
    ('antigravity-cli', _wrapper(path='/etc/passwd'), frozenset({'Lookup'})),
])
async def test_other_calls_shaped_like_the_wrapper_still_ask(key, params, lent):
    answer, asked = await _ask(key, params, lent)
    assert asked and answer['outcome']['optionId'] == 'n'


def test_antigravity_wrapper_cards_hide_success_but_keep_failures():
    got: list = []
    turn = rpc.AcpTurn(key='antigravity-cli', label='agy', emit=got.extend, approve=None,
                       lent=frozenset({'Lookup'}), event_type=h.Event)

    def update(**u):
        turn.on_notification('session/update', {'sessionId': 'S', 'update': u})

    raw = {'ServerName': 'cognitrix', 'ToolName': 'Lookup', 'Arguments': {'q': 'x'}}
    update(sessionUpdate='tool_call', toolCallId='ok', title='call_mcp_tool', kind='other', status='pending',
           rawInput=raw)
    update(sessionUpdate='tool_call_update', toolCallId='ok', status='completed')
    assert not [e for e in got if e.tool]  # the bridge shows this one itself
    update(sessionUpdate='tool_call', toolCallId='bad', title='call_mcp_tool', kind='other', status='pending',
           rawInput=raw)
    update(sessionUpdate='tool_call_update', toolCallId='bad', status='failed',
           content=[{'type': 'content', 'content': {'type': 'text', 'text': 'connection refused'}}])
    cards = [e.tool for e in got if e.tool]
    assert [(c['id'], c['status'], c['result']) for c in cards] == [('bad', 'error', 'connection refused')]


def test_antigravity_tools_note_says_how_to_call_lazy_tools():
    from cognitrix.providers.harness import tools_note

    note = tools_note('Antigravity CLI', ['Read', 'List_Mcp_Tools', 'Run_Mcp_Tool'], key='antigravity-cli')
    assert 'call_mcp_tool' in note and 'List_Mcp_Tools' in note and 'Run_Mcp_Tool' in note
    assert 'call_mcp_tool' not in tools_note('Claude Code', ['Read'], key='claude-code')
    assert 'Google Colab' not in tools_note('Antigravity CLI', ['Read'], key='antigravity-cli')


def test_resumed_sessions_get_a_changed_tools_note_once():
    from cognitrix.providers.harness import resend_tools_note

    assert resend_tools_note('antigravity-cli', {'session': 's'}, 'd1')   # from before notes were tracked
    assert not resend_tools_note('claude-code', {'session': 's'}, 'd1')
    assert resend_tools_note('codex', {'session': 's', 'note': 'd0'}, 'd1')  # tools or wording changed
    assert not resend_tools_note('antigravity-cli', {'session': 's', 'note': 'd1'}, 'd1')
    assert not resend_tools_note('antigravity-cli', None, 'd1')


@pytest.mark.asyncio
async def test_antigravity_acp_session_new_and_load_carry_mcp_servers(workdir, tmp_path, monkeypatch):
    launcher, log = _launcher(tmp_path, 'antigravity-cli', FAKE_ACP)
    monkeypatch.setenv('COGNITRIX_ANTIGRAVITY_CLI_PATH', str(launcher))

    last, _ = await _turn(tmp_path, 'antigravity-cli', {}, session_id='agy-acp-1')
    assert last.error is None, last.error

    # Second turn resumes via session/load and must also carry mcpServers.
    last, _ = await _turn(tmp_path, 'antigravity-cli', {}, messages=('hello', 'again'), session_id='agy-acp-1')
    assert last.error is None, last.error

    # RPC mode must not allocate any .agy-tools-* folder in workdir.
    assert not list(workdir.glob(f'{h.AGY_TOOLS_DIR_PREFIX}*'))

    messages = [json.loads(line) for line in log.read_text().splitlines() if line.startswith('{')]
    new_req = [m for m in messages if m.get('method') == 'session/new']
    load_req = [m for m in messages if m.get('method') == 'session/load']
    assert len(new_req) == 1
    assert len(load_req) == 1
    for req in (new_req[0], load_req[0]):
        servers = req['params'].get('mcpServers') or []
        assert len(servers) == 1
        assert servers[0]['type'] == 'http'
        assert servers[0]['name'] == 'cognitrix'
        assert servers[0]['url'].startswith('http://127.0.0.1:')
        assert servers[0]['headers'] == []


@pytest.mark.asyncio
async def test_acp_logs_warning_when_http_mcp_servers_are_dropped(caplog):
    sent: list[tuple[str, dict]] = []

    class FakePeer:
        closed = False

        async def request(self, method, params, timeout=None):
            sent.append((method, params))
            if method == 'initialize':
                return {'protocolVersion': 1, 'agentCapabilities': {'mcpCapabilities': {'http': False}}}
            if method == 'session/new':
                return {'sessionId': 'S1'}
            if method == 'session/prompt':
                return {'stopReason': 'end_turn'}
            return {}

    turn = rpc.AcpTurn(key='antigravity-cli', label='Antigravity CLI', emit=lambda e: None,
                       approve=None, lent=frozenset({'Lookup'}), event_type=h.Event)
    with caplog.at_level('WARNING', logger='cognitrix.log'):
        await turn.run(
            FakePeer(),
            cwd='/w',
            extra_dirs=[],
            model='',
            resume=None,
            text='hi',
            full_text='hi',
            mcp_servers=[{'type': 'http', 'name': 'cognitrix', 'url': 'http://127.0.0.1:9/mcp', 'headers': []}],
        )

    new_params = dict(sent)['session/new']
    assert new_params['mcpServers'] == []
    assert any('mcpCapabilities.http' in rec.message and 'cognitrix' in rec.message for rec in caplog.records)


FAKE_AGY_ONESHOT = textwrap.dedent('''\
    import json, os, sys
    log_path = sys.argv[1]
    argv = sys.argv[2:]
    stdin = sys.stdin.read()
    tools_dir = None
    cfg_url = None
    for i, a in enumerate(argv):
        if a == '--add-dir' and i + 1 < len(argv) and os.path.basename(argv[i + 1]).startswith('.agy-tools-'):
            tools_dir = argv[i + 1]
            cfg = os.path.join(tools_dir, '.agents', 'mcp_config.json')
            if os.path.exists(cfg):
                cfg_url = json.loads(open(cfg, encoding='utf-8').read())['mcpServers']['cognitrix']['serverUrl']
    with open(log_path, 'a', encoding='utf-8') as fh:
        fh.write(json.dumps({'argv': argv, 'tools_dir': tools_dir, 'cfg_url': cfg_url, 'stdin': stdin}) + '\\n')
    conv = 'conv-oneshot-1'
    if '--conversation' in argv:
        conv = argv[argv.index('--conversation') + 1]
    sys.stdout.write(json.dumps({
        'event': 'result',
        'result': {'conversation_id': conv, 'status': 'SUCCESS', 'response': 'oneshot ok', 'usage': {}},
    }) + '\\n')
    sys.stdout.flush()
''')


@pytest.mark.asyncio
async def test_antigravity_oneshot_persists_tools_dir_cleans_evicted_and_separates_session_keys(
    workdir, tmp_path, monkeypatch
):
    from cognitrix.providers.base import LLM

    oneshot_launcher, oneshot_log = _launcher(tmp_path, 'agy-oneshot', FAKE_AGY_ONESHOT)
    monkeypatch.setenv('COGNITRIX_ANTIGRAVITY_CLI_PATH', str(oneshot_launcher))

    async def call_tool(name, args):
        return 'ok'

    async def run_oneshot(messages, mode='read_only', session_id='chat-agy', system=''):
        llm = LLM(provider='antigravity-cli', model='', harness_mode=mode)
        h.turn.set(h.TurnInfo(
            session_id=session_id,
            folders=(Folder(str(tmp_path), WRITE, 'work', True),),
            host_process_mode=HostProcessMode.TRUSTED_LOCAL,
            tools=({'type': 'function', 'function': {'name': 'Lookup', 'parameters': {'type': 'object', 'properties': {}}}},),
            call_tool=call_tool,
            approve=None,
        ))
        sent = ([{'role': 'system', 'content': system}] if system else []) + [{'role': 'user', 'content': m} for m in messages]
        last = None
        async for item in h.stream(llm, sent):
            last = item
        return last

    # Turn 1 (read_only one-shot): creates .agy-tools-* dir and keeps it after the turn.
    last = await run_oneshot(['first'], mode='read_only')
    assert last.error is None, last.error
    calls = [json.loads(line) for line in oneshot_log.read_text().splitlines()]
    dir1 = calls[0]['tools_dir']
    assert dir1 and os.path.isdir(dir1)
    assert calls[0]['cfg_url'] and calls[0]['cfg_url'].startswith('http://127.0.0.1:')

    # Turn 2 (resumed --conversation): reuses the exact same tools dir and refreshes its URL.
    last = await run_oneshot(['first', 'second'], mode='read_only')
    assert last.error is None, last.error
    calls = [json.loads(line) for line in oneshot_log.read_text().splitlines()]
    assert '--conversation' in calls[1]['argv']
    assert calls[1]['tools_dir'] == dir1
    assert os.path.isdir(dir1)
    assert calls[1]['cfg_url'] and calls[1]['cfg_url'] != calls[0]['cfg_url']

    # ACP mode on the SAME chat_id uses a separate key in harness_sessions.json and does not clobber one-shot.
    acp_launcher, acp_log = _launcher(tmp_path, 'agy-acp', FAKE_ACP)
    monkeypatch.setenv('COGNITRIX_ANTIGRAVITY_CLI_PATH', str(acp_launcher))
    last_acp, _ = await _turn(tmp_path, 'antigravity-cli', {}, messages=('acp-1',), session_id='chat-agy', mode='ask')
    assert last_acp.error is None, last_acp.error
    store = h._load_store()
    assert 'chat-agy' in store and 'chat-agy|rpc' in store
    assert store['chat-agy']['session'] == 'conv-oneshot-1'
    assert store['chat-agy|rpc']['session'] == 'S1'
    assert os.path.isdir(dir1)

    # Replacing the one-shot session (edited prompt -> new session) cleans up the old tools dir.
    monkeypatch.setenv('COGNITRIX_ANTIGRAVITY_CLI_PATH', str(oneshot_launcher))
    last = await run_oneshot(['first', 'second', 'third'], mode='read_only', system='New instructions')
    assert last.error is None, last.error
    calls = [json.loads(line) for line in oneshot_log.read_text().splitlines()]
    dir2 = calls[2]['tools_dir']
    assert dir2 and dir2 != dir1 and os.path.isdir(dir2)
    assert not os.path.exists(dir1)

    # Eviction past 500 entries also cleans up the evicted session's tools dir.
    evict_dir = workdir / f'{h.AGY_TOOLS_DIR_PREFIX}evictme'
    evict_dir.mkdir(parents=True, exist_ok=True)
    h.remember('old-chat', 'antigravity-cli', '', '/w', 's-old', 1, rpc=False, tools_dir=str(evict_dir))
    data = h._load_store()
    data['old-chat']['at'] = 1.0
    for i in range(500):
        data[f'fill-{i}'] = {'harness': 'codex', 'model': '', 'cwd': '/w', 'session': f's-{i}', 'users': 1, 'at': 100.0 + i}
    h._store_file().write_text(json.dumps(data), encoding='utf-8')
    assert evict_dir.exists()
    h.remember('newest-chat', 'codex', '', '/w', 's-new', 1)
    assert not evict_dir.exists()


@pytest.mark.asyncio
async def test_peer_close_from_worker_thread_dispatches_to_event_loop():
    """Off-loop Peer.close() must safely dispatch future/task/on_close ops via call_soon_threadsafe."""
    import threading
    from types import SimpleNamespace

    loop = asyncio.get_running_loop()
    loop_thread_id = threading.get_ident()
    on_close_threads: list[int] = []

    proc = SimpleNamespace(stdin=SimpleNamespace(write=lambda _b: None, flush=lambda: None))
    peer = rpc.Peer(
        proc,  # type: ignore[arg-type]
        asyncio.Queue(),
        jsonrpc=True,
        on_close=lambda: on_close_threads.append(threading.get_ident()),
    )

    waiter = loop.create_future()
    peer._waiting[1] = waiter

    async def _hang() -> None:
        await asyncio.sleep(30.0)

    handler_task = loop.create_task(_hang())
    peer._tasks.add(handler_task)
    await asyncio.sleep(0)

    await asyncio.to_thread(peer.close, 'worker shutdown')
    # Yield to let call_soon_threadsafe callbacks run on the event loop thread.
    await asyncio.sleep(0)

    assert peer.closed is True
    assert waiter.done()
    with pytest.raises(rpc.Closed, match='worker shutdown'):
        waiter.result()
    with pytest.raises(asyncio.CancelledError):
        await handler_task
    assert on_close_threads == [loop_thread_id]


def test_peer_close_from_worker_thread_handles_closed_loop_cleanly():
    """Off-loop Peer.close() falls back cleanly when the future/task event loop is already closed."""
    from types import SimpleNamespace

    closed_loop = asyncio.new_event_loop()
    fut = closed_loop.create_future()
    proc = SimpleNamespace(stdin=SimpleNamespace(write=lambda _b: None, flush=lambda: None))
    peer = rpc.Peer(proc, asyncio.Queue(), jsonrpc=True, on_close=lambda: None)  # type: ignore[arg-type]
    peer._loop = closed_loop
    peer._waiting[1] = fut
    closed_loop.close()

    # Must not raise RuntimeError("Event loop is closed").
    peer.close('loop already gone')
    assert peer.closed is True

