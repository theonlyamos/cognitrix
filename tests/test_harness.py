"""Agents that run on a coding agent CLI signed in on this computer."""
import asyncio
import json
import os
import stat
import sys
import textwrap
import time
from pathlib import Path

import pytest

from cognitrix.common.folders import WRITE, Folder
from cognitrix.common.process_security import HostProcessMode
from cognitrix.providers import harness as h


@pytest.fixture
def workdir(tmp_path, monkeypatch):
    from cognitrix.config import settings

    monkeypatch.setattr(settings, 'workdir', tmp_path)
    return tmp_path


# --- config ------------------------------------------------------------------

def test_agent_config_needs_no_key_or_endpoint():
    from cognitrix.providers.base import LLM

    llm = LLM(provider='claude-code', model='sonnet', harness_mode='full', api_key='x', base_url='https://e.example')
    assert llm.provider == 'claude-code'
    assert llm.api_key == h.PLACEHOLDER_KEY
    assert llm.base_url == ''
    assert llm.harness_mode == 'full'


def test_modes_fall_back_to_edit():
    assert h.normalize_mode('read-only') == 'read_only'
    assert h.normalize_mode('FULL') == 'full'
    assert h.normalize_mode('anything') == 'edit'
    assert h.normalize_mode(None) == 'edit'


# --- command lines -------------------------------------------------------------

def _cmd(key, **kw):
    args = dict(mode='edit', model='', effort='', resume=None, new_session=None, cwd='/w')
    args.update(kw)
    return h.build_command(key, 'prog', **args)


def test_every_cli_gets_the_apps_folder():
    apps = '/data/apps'
    argv, _ = _cmd('claude-code', extra_dirs=[apps])
    assert f'--add-dir={apps}' in argv
    argv, _ = _cmd('codex', extra_dirs=[apps])
    assert argv[argv.index('--add-dir') + 1] == apps and argv[-1] == '-'
    argv, _ = _cmd('copilot-cli', extra_dirs=[apps])
    assert f'--add-dir={apps}' in argv
    _, env = _cmd('opencode', extra_dirs=[apps])
    assert json.loads(env['OPENCODE_CONFIG_CONTENT'])['permission']['external_directory'] == {f'{apps}/**': 'allow'}
    plain, _ = _cmd('claude-code')
    assert not any(a.startswith('--add-dir') for a in plain)


def test_claude_code_command():
    argv, env = _cmd('claude-code', mode='read_only', model='opus', resume='s1')
    assert argv[:2] == ['prog', '-p']
    assert argv[argv.index('--permission-mode') + 1] == 'plan'
    assert argv[argv.index('--model') + 1] == 'opus'
    assert argv[argv.index('--resume') + 1] == 's1'
    assert env == {}
    full, _ = _cmd('claude-code', mode='full')
    assert full[full.index('--permission-mode') + 1] == 'bypassPermissions'


def test_codex_command_new_and_resumed():
    argv, _ = _cmd('codex', effort='high', model='gpt-6.1-sol')
    assert argv[:3] == ['prog', 'exec', '--json']
    assert argv[argv.index('--sandbox') + 1] == 'workspace-write'
    assert argv[argv.index('-C') + 1] == '/w'
    assert 'model_reasoning_effort="high"' in argv
    assert argv[-1] == '-'
    resumed, _ = _cmd('codex', mode='read_only', resume='th-1')
    assert resumed[:3] == ['prog', 'exec', 'resume']
    assert 'sandbox_mode="read-only"' in resumed
    assert resumed[-2:] == ['th-1', '-']


def test_gemini_cli_is_gone():
    assert 'gemini-cli' not in h.HARNESSES and not h.is_harness('gemini-cli')
    assert 'no longer supported' in h.removed_message('gemini-cli')
    assert h.removed_message('codex') == ''


def test_copilot_picks_session_ids_up_front():
    argv, _ = _cmd('copilot-cli', new_session='cid', effort='low')
    assert argv[argv.index('--session-id') + 1] == 'cid'
    assert argv[argv.index('--allow-tool') + 1] == 'write'
    assert argv[argv.index('--reasoning-effort') + 1] == 'low'
    read_only, _ = _cmd('copilot-cli', mode='read_only', resume='cid')
    assert '--allow-tool' not in read_only and '--allow-all' not in read_only
    assert '--allow-all' in _cmd('copilot-cli', mode='full')[0]


def test_opencode_permissions_go_in_the_environment():
    argv, env = _cmd('opencode', mode='read_only', resume='ses_1')
    assert json.loads(env['OPENCODE_CONFIG_CONTENT'])['permission'] == {'edit': 'deny', 'bash': 'deny'}
    assert argv[argv.index('--session') + 1] == 'ses_1'
    assert argv[argv.index('--dir') + 1] == '/w'


# --- reading output ----------------------------------------------------------------

def _events(key, *lines):
    out = []
    for line in lines:
        out += h.parse_line(key, json.dumps(line) if not isinstance(line, str) else line)
    return out


def test_parse_claude_code():
    ev = _events(
        'claude-code',
        {'type': 'system', 'subtype': 'init', 'session_id': 's1', 'model': 'claude-sonnet-5-5'},
        {'type': 'stream_event', 'event': {'type': 'message_start', 'message': {'usage': {
            'input_tokens': 5, 'cache_read_input_tokens': 900, 'cache_creation_input_tokens': 100}}}},
        {'type': 'stream_event', 'event': {'type': 'content_block_delta', 'delta': {'type': 'text_delta', 'text': 'Hi'}}},
        {'type': 'stream_event', 'parent_tool_use_id': 't', 'event': {'type': 'content_block_delta',
                                                                       'delta': {'type': 'text_delta', 'text': 'sub'}}},
        {'type': 'assistant', 'message': {'content': [
            {'type': 'tool_use', 'id': 'tu1', 'name': 'Bash', 'input': {'command': 'ls'}}]}},
        {'type': 'assistant', 'parent_tool_use_id': 't', 'message': {'content': [
            {'type': 'tool_use', 'id': 'sub1', 'name': 'Read', 'input': {}}]}},
        {'type': 'user', 'message': {'content': [
            {'type': 'tool_result', 'tool_use_id': 'tu1', 'content': [{'type': 'text', 'text': 'a.py'}]}]}},
        {'type': 'result', 'subtype': 'success', 'session_id': 's1', 'result': 'Hi',
         'usage': {'input_tokens': 3, 'cache_read_input_tokens': 7, 'output_tokens': 2},
         'modelUsage': {'claude-sonnet-5-5': {'inputTokens': 3, 'outputTokens': 2, 'cacheReadInputTokens': 7,
                                              'cacheCreationInputTokens': 0, 'contextWindow': 1000000}}},
        'not json',
    )
    assert ev[0].session == 's1' and ev[0].model == 'claude-sonnet-5-5'
    assert ev[1].context == 1005
    assert ev[2].text == 'Hi'
    # The CLI's own tool calls are cards, not log lines; a sub-agent's are left out.
    assert ev[3].tool == {'id': 'tu1', 'raw_name': 'Bash', 'server': '', 'name': 'Run command',
                          'params': {'command': 'ls'}, 'status': 'started', 'result': ''}
    assert ev[4].tool['id'] == 'tu1' and ev[4].tool['status'] == 'done' and ev[4].tool['result'] == 'a.py'
    assert ev[5].usage == {'prompt_tokens': 10, 'completion_tokens': 2, 'cached_tokens': 7, 'cache_write_tokens': 0}
    assert ev[5].by_model == {'claude-sonnet-5-5': ev[5].usage} and ev[5].windows == {'claude-sonnet-5-5': 1000000}
    assert ev[6].final_text == 'Hi'
    assert len(ev) == 7

    err = _events('claude-code', {'type': 'result', 'subtype': 'error_during_execution', 'is_error': True,
                                  'result': 'Invalid API key · Please run /login'})
    assert 'login' in err[-1].error


def test_parse_codex():
    ev = _events(
        'codex',
        {'type': 'thread.started', 'thread_id': 'th'},
        {'type': 'item.started', 'item': {'id': 'i1', 'type': 'command_execution', 'command': 'ls -la'}},
        {'type': 'item.completed', 'item': {'id': 'i1', 'type': 'command_execution', 'command': 'ls -la',
                                            'aggregated_output': 'x', 'exit_code': 2, 'status': 'failed'}},
        {'type': 'item.completed', 'item': {'id': 'i2', 'type': 'mcp_tool_call', 'server': 'github',
                                            'tool': 'create_issue', 'arguments': {'title': 'Bug'},
                                            'result': {'content': [{'type': 'text', 'text': '#12'}]},
                                            'status': 'completed'}},
        {'type': 'item.completed', 'item': {'type': 'agent_message', 'text': 'Done.'}},
        {'type': 'turn.completed', 'usage': {'input_tokens': 5, 'cached_input_tokens': 1, 'output_tokens': 2}},
        {'type': 'turn.failed', 'error': {'message': 'boom'}},
    )
    assert [e.session for e in ev][0] == 'th'
    assert ev[1].tool['name'] == 'Run command' and ev[1].tool['params'] == {'command': 'ls -la'}
    assert ev[2].tool['status'] == 'error' and ev[2].tool['result'] == 'x'
    assert ev[3].tool['name'] == 'github create_issue' and ev[3].tool['result'] == '#12'
    assert ev[4].text == 'Done.\n\n'
    assert ev[5].usage['cached_tokens'] == 1
    assert ev[6].error == 'boom'


def test_parse_copilot_opencode():
    c = _events('copilot-cli',
                {'type': 'assistant.message_delta', 'data': {'deltaContent': 'Hel'}},
                {'type': 'tool.execution_start', 'data': {'toolCallId': 'k', 'toolName': 'view',
                                                          'arguments': '{"path": "a.py"}'}},
                {'type': 'tool.execution_start', 'data': {'toolCallId': 'x', 'toolName': 'report_intent'}},
                {'type': 'tool.execution_complete', 'data': {'toolCallId': 'k', 'success': True,
                                                             'result': {'content': 'print(1)'}}},
                {'type': 'assistant.usage', 'data': {'model': 'claude-sonnet-5-5', 'inputTokens': 9, 'outputTokens': 2}},
                {'type': 'session.error', 'data': {'message': 'Not logged in'}})
    assert c[0].text == 'Hel' and c[1].tool['name'] == 'Read file' and c[1].tool['params'] == {'path': 'a.py'}
    assert c[2].tool['raw_name'] == 'report_intent'
    assert c[3].tool['status'] == 'done' and c[3].tool['result'] == 'print(1)'
    assert c[4].usage_step and c[4].context == 9 and c[4].model == 'claude-sonnet-5-5'
    assert c[5].error == 'Not logged in'

    o = _events('opencode',
                {'type': 'text', 'sessionID': 'ses', 'part': {'text': 'Answer'}},
                {'type': 'tool_use', 'sessionID': 'ses', 'part': {'callID': 'c1', 'tool': 'bash', 'state': {
                    'status': 'completed', 'input': {'command': 'ls'}, 'output': 'a.py'}}},
                {'type': 'step_finish', 'sessionID': 'ses', 'part': {'tokens': {'input': 2, 'output': 3, 'cache': {'read': 4}}}})
    assert o[0].session == 'ses' and o[1].text == 'Answer\n\n'
    assert [e.tool['status'] for e in o if e.tool] == ['started', 'done']
    assert o[-1].usage == {'prompt_tokens': 6, 'completion_tokens': 3, 'cached_tokens': 4, 'cache_write_tokens': 0}
    assert o[-1].usage_step


def test_tool_labels_and_lent_tools():
    from cognitrix.providers import harness_tools as ht

    assert ht.label('Bash') == 'Run command' and ht.label('mcp__notion__search') == 'notion search'
    assert ht.label('', kind='execute') == 'Run command' and ht.label('weird:name!') == 'weird name'
    assert ht.is_lent('mcp__cognitrix__Memory') and ht.is_lent('x', 'cognitrix')
    assert ht.is_lent('Memory', lent={'Memory'}) and not ht.is_lent('Bash', lent={'Memory'})
    assert not ht.is_lent('mcp__notion__search')
    assert ht.result_text([{'type': 'text', 'text': 'a'}, {'type': 'text', 'text': 'b'}]) == 'a\nb'
    assert ht.result_text('x' * 5000).endswith('(1000 more characters)')


# --- what gets sent ---------------------------------------------------------------

def test_first_turn_carries_instructions_and_history():
    messages = [
        {'role': 'system', 'content': 'Be brief.'},
        {'role': 'user', 'content': 'Hi'},
        {'role': 'assistant', 'content': 'Hello'},
        {'role': 'user', 'content': [{'type': 'text', 'text': 'What is 2+2?'}]},
        {'role': 'system', 'content': 'Today is Tuesday.'},
    ]
    instructions, earlier, new, users = h.split_prompt(messages)
    assert instructions == 'Be brief.'
    assert users == 2
    assert new == 'What is 2+2?\n\nToday is Tuesday.'
    text = h.first_message(instructions, earlier, new)
    assert '<instructions>\nBe brief.\n</instructions>' in text
    assert 'User: Hi' in text and 'You: Hello' in text
    assert text.endswith('The new message:\nWhat is 2+2?\n\nToday is Tuesday.')
    assert h.first_message('', [], 'Just this') == 'Just this'


def test_remembered_sessions_match_harness_model_and_folder(workdir):
    h.remember('chat1', 'codex', 'm', '/w', 'th', 1)
    assert h.remembered('chat1', 'codex', 'm', '/w')['session'] == 'th'
    assert h.remembered('chat1', 'codex', 'other', '/w') is None
    assert h.remembered('chat1', 'claude-code', 'm', '/w') is None
    assert h.remembered(None, 'codex', 'm', '/w') is None
    # Group chat teammates on the same CLI keep separate sessions.
    h.remember('chat1:agent-b', 'codex', 'm', '/w', 'th-b', 1)
    assert h.remembered('chat1:agent-a', 'codex', 'm', '/w') is None
    assert h.remembered('chat1', 'codex', 'm', '/w')['session'] == 'th'


def test_remembered_rejects_legacy_oneshot_entries_without_transport(workdir):
    h.remember('chat-legacy', 'antigravity-cli', 'm', '/w', 'acp-session', 1)
    data = h._load_store()
    data['chat-legacy'].pop('transport')  # saved before entries said their transport
    data['chat-claude'] = {'harness': 'claude-code', 'model': 'm', 'cwd': '/w', 'session': 's', 'at': 1}
    h._store_file().write_text(json.dumps(data), encoding='utf-8')
    assert h.remembered('chat-legacy', 'antigravity-cli', 'm', '/w') is None
    # CLIs that only ever run one-shot keep their legacy entries.
    assert h.remembered('chat-claude', 'claude-code', 'm', '/w')['session'] == 's'
    h.remember('chat-legacy', 'antigravity-cli', 'm', '/w', 'conv', 1)
    assert h.remembered('chat-legacy', 'antigravity-cli', 'm', '/w')['session'] == 'conv'


def test_valid_agy_tools_dir_rejects_symlinks_and_outsiders(workdir, tmp_path_factory, monkeypatch):
    inside = workdir / f'{h.AGY_TOOLS_DIR_PREFIX}ok'
    inside.mkdir()
    assert h._valid_agy_tools_dir(str(inside)) == str(inside.resolve())
    with monkeypatch.context() as m:  # what a link looks like, where real ones need privileges
        m.setattr(Path, 'is_symlink', lambda self: self.name == inside.name)
        assert h._valid_agy_tools_dir(str(inside)) is None
    outside = tmp_path_factory.mktemp('elsewhere')
    assert h._valid_agy_tools_dir(str(outside / f'{h.AGY_TOOLS_DIR_PREFIX}x')) is None
    assert h._valid_agy_tools_dir(str(workdir / 'not-tools')) is None
    link = workdir / f'{h.AGY_TOOLS_DIR_PREFIX}link'
    try:
        os.symlink(outside, link, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip('symlinks not available here')
    (outside / 'keep.txt').write_text('x')
    assert h._valid_agy_tools_dir(str(link)) is None
    h.remember('chat-l', 'antigravity-cli', '', '/w', 's', 1, tools_dir=str(link))
    assert 'tools_dir' not in h._load_store()['chat-l']
    h._remove_agy_tools_dir(str(link), set())
    assert (outside / 'keep.txt').exists()


def test_tools_dir_in_use_survives_eviction_and_replacement(workdir):
    busy = workdir / f'{h.AGY_TOOLS_DIR_PREFIX}busy'
    busy.mkdir()
    h.remember('chat-busy', 'antigravity-cli', '', '/w', 's1', 1, tools_dir=str(busy))
    assert h._hold_tools_dir(str(busy), must_exist=True)
    try:
        # A new session replaces the entry while the old turn still runs.
        h.remember('chat-busy', 'antigravity-cli', '', '/w', 's2', 1)
        assert busy.exists()
    finally:
        h._release_tools_dir(str(busy))
    assert h._tools_dirs_in_use == {}
    gone = workdir / f'{h.AGY_TOOLS_DIR_PREFIX}gone'
    assert not h._hold_tools_dir(str(gone), must_exist=True)
    assert h._tools_dirs_in_use == {}


def test_remember_eviction_tolerates_non_dict_entries(workdir):
    data = {f'junk-{i}': 'not-a-dict' for i in range(3)}
    data.update({f'fill-{i}': {'harness': 'codex', 'at': 100.0 + i} for i in range(500)})
    h._store_file().write_text(json.dumps(data), encoding='utf-8')
    h.remember('newest', 'codex', '', '/w', 's', 1)
    store = h._load_store()
    assert len(store) == 500 and 'newest' in store
    assert not any(k.startswith('junk-') for k in store)


# --- running a turn ---------------------------------------------------------------

FAKE_CLAUDE = textwrap.dedent('''\
    import json, os, sys
    # Claude Code reads stream-json: one message per line, stdin open while it works.
    first = sys.stdin.readline()
    try:
        blocks = json.loads(first)['message']['content']
        texts = [b['text'] for b in blocks if b.get('type') == 'text']
        prompt = texts[0] if len(blocks) == 1 and texts else first
    except (ValueError, KeyError, TypeError):
        prompt = first
    added = ''
    if '--append-system-prompt-file' in sys.argv:
        with open(sys.argv[sys.argv.index('--append-system-prompt-file') + 1], encoding='utf-8') as fh:
            added = fh.read()
    with open(os.environ['FAKE_LOG'], 'a') as fh:
        fh.write(json.dumps({'argv': sys.argv[1:], 'stdin': prompt, 'cwd': os.getcwd(), 'system': added}) + '\\n')
    if os.environ.get('FAKE_FAIL'):
        sys.stderr.write('Not logged in. Please run /login\\n')
        sys.exit(1)
    def out(o):
        print(json.dumps(o), flush=True)
    out({'type': 'system', 'subtype': 'init', 'session_id': 'sess-1', 'model': 'claude-sonnet-5-5'})
    if os.environ.get('FAKE_CARDS'):
        def think(text):
            out({'type': 'stream_event', 'event': {'type': 'content_block_delta',
                 'delta': {'type': 'thinking_delta', 'thinking': text}}})
        def call(cid, name, args, result):
            out({'type': 'assistant', 'message': {'content': [{'type': 'tool_use', 'id': cid, 'name': name, 'input': args}]}})
            out({'type': 'user', 'message': {'content': [{'type': 'tool_result', 'tool_use_id': cid, 'content': result}]}})
        out({'type': 'stream_event', 'event': {'type': 'message_start', 'message': {'usage': {
            'input_tokens': 4, 'cache_read_input_tokens': 40000}}}})
        think('Look first.')
        call('t0', 'report_intent', {'intent': 'Looking'}, 'ok')
        call('t1', 'Bash', {'command': 'ls'}, 'a.py')
        think('Remember it.')
        call('t2', 'mcp__cognitrix__Memory', {'q': 'x'}, 'saved')
        call('t3', 'mcp__github__get_issue', {'n': 1}, 'Issue 1')
        out({'type': 'stream_event', 'event': {'type': 'message_start', 'message': {'usage': {
            'input_tokens': 6, 'cache_read_input_tokens': 52000}}}})
    if os.environ.get('FAKE_THINK'):
        out({'type': 'stream_event', 'event': {'type': 'content_block_delta',
             'delta': {'type': 'thinking_delta', 'thinking': 'Weigh it.'}}})
        out({'type': 'stream_event', 'event': {'type': 'content_block_delta', 'delta': {'type': 'text_delta', 'text': 'Four.'}}})
        out({'type': 'result', 'subtype': 'success', 'session_id': 'sess-1', 'result': 'Four.',
             'usage': {'input_tokens': 10, 'output_tokens': 2}})
        sys.exit(0)
    if os.environ.get('FAKE_ORDER'):
        def say(text):
            out({'type': 'stream_event', 'event': {'type': 'content_block_delta', 'delta': {'type': 'text_delta', 'text': text}}})
        say('Checking the files.')
        out({'type': 'assistant', 'message': {'content': [{'type': 'tool_use', 'id': 'o1', 'name': 'Bash', 'input': {'command': 'ls'}}]}})
        out({'type': 'user', 'message': {'content': [{'type': 'tool_result', 'tool_use_id': 'o1', 'content': 'a.py'}]}})
        say('Found a.py, reading it.')
        out({'type': 'assistant', 'message': {'content': [{'type': 'tool_use', 'id': 'o2', 'name': 'Read', 'input': {'file_path': 'a.py'}}]}})
        out({'type': 'user', 'message': {'content': [{'type': 'tool_result', 'tool_use_id': 'o2', 'content': 'x = 4'}]}})
        say('It sets x.')
        out({'type': 'result', 'subtype': 'success', 'session_id': 'sess-1', 'result': 'It sets x.',
             'usage': {'input_tokens': 10, 'output_tokens': 2}})
        sys.exit(0)
    out({'type': 'assistant', 'message': {'content': [{'type': 'tool_use', 'name': 'Read', 'input': {'file_path': 'a.py'}}]}})
    for word in ['Four', '.']:
        out({'type': 'stream_event', 'event': {'type': 'content_block_delta', 'delta': {'type': 'text_delta', 'text': word}}})
    out({'type': 'result', 'subtype': 'success', 'session_id': 'sess-1', 'result': 'Four.',
         'usage': {'input_tokens': 10, 'output_tokens': 2},
         **({'modelUsage': {
             'claude-sonnet-5-5': {'inputTokens': 8, 'outputTokens': 2, 'contextWindow': 200000},
             'claude-haiku-5-5': {'inputTokens': 2, 'outputTokens': 0, 'contextWindow': 200000}}}
            if os.environ.get('FAKE_CARDS') else {})})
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


def _llm(**kw):
    from cognitrix.providers.base import LLM

    return LLM(provider='claude-code', model='sonnet', **kw)


async def _run(llm, messages, folder, chat='chat-1', mode=HostProcessMode.TRUSTED_LOCAL, read_only=False):
    token = h.turn.set(h.TurnInfo(session_id=chat, folders=(folder,), host_process_mode=mode, read_only=read_only))
    try:
        chunks, last = [], None
        async for item in h.stream(llm, messages):
            chunks.append(item.current_chunk)
            last = item
        return ''.join(chunks), last
    finally:
        h.turn.reset(token)


def test_turn_streams_then_resumes_the_cli_session(workdir, fake_claude, tmp_path):
    folder = Folder(str(tmp_path), WRITE, 'work', True)
    first = [{'role': 'system', 'content': 'Be brief.'}, {'role': 'user', 'content': 'What is 2+2?'}]
    shown, last = asyncio.run(_run(_llm(), first, folder))
    assert shown == '<think>› Read file: a.py\n\n</think>\nFour.'
    assert last.llm_response == 'Four.'
    assert last.usage == {'prompt_tokens': 10, 'completion_tokens': 2, 'cached_tokens': 0, 'cache_write_tokens': 0}

    second = first + [{'role': 'assistant', 'content': 'Four.'}, {'role': 'user', 'content': 'And 3+3?'}]
    asyncio.run(_run(_llm(), second, folder))
    calls = [json.loads(line) for line in fake_claude.read_text().splitlines()]
    # The instructions go in Claude Code's system prompt, not the message.
    assert 'Be brief.' in calls[0]['system'] and 'Be brief.' not in calls[0]['stdin']
    assert calls[0]['stdin'] == 'What is 2+2?'
    assert '--resume' not in calls[0]['argv']
    assert calls[0]['argv'][calls[0]['argv'].index('--permission-mode') + 1] == 'acceptEdits'
    assert os.path.realpath(calls[0]['cwd']) == os.path.realpath(tmp_path)
    # The CLI remembers the chat, so only the new message goes.
    assert calls[1]['stdin'] == 'And 3+3?'
    assert calls[1]['argv'][calls[1]['argv'].index('--resume') + 1] == 'sess-1'
    assert 'Be brief.' in calls[1]['system']
    # The same file both turns (a stable prompt prefix), readable by this user only.
    path = calls[0]['argv'][calls[0]['argv'].index('--append-system-prompt-file') + 1]
    assert calls[1]['argv'][calls[1]['argv'].index('--append-system-prompt-file') + 1] == path
    if os.name != 'nt':
        assert stat.S_IMODE(os.stat(path).st_mode) == 0o600


def test_an_edited_prompt_starts_a_new_cli_session_with_the_chat(workdir, fake_claude, tmp_path):
    folder = Folder(str(tmp_path), WRITE, 'work', True)
    first = [{'role': 'system', 'content': 'Be brief.'}, {'role': 'user', 'content': 'Hi'}]
    asyncio.run(_run(_llm(), first, folder))
    second = [{'role': 'system', 'content': 'Answer in French.'}, {'role': 'user', 'content': 'Hi'},
              {'role': 'assistant', 'content': 'Four.'}, {'role': 'user', 'content': 'Again'}]
    asyncio.run(_run(_llm(), second, folder))
    calls = [json.loads(line) for line in fake_claude.read_text().splitlines()]
    # Claude Code keeps the prompt a session started with when resuming it,
    # so the edit starts a new session that gets the chat so far.
    assert '--resume' not in calls[1]['argv']
    assert 'Answer in French.' in calls[1]['system'] and 'Be brief.' not in calls[1]['system']
    assert '<conversation>' in calls[1]['stdin'] and 'Again' in calls[1]['stdin']
    # The next turn with the same prompt resumes the new session.
    third = second + [{'role': 'assistant', 'content': 'Four.'}, {'role': 'user', 'content': 'Once more'}]
    asyncio.run(_run(_llm(), third, folder))
    calls = [json.loads(line) for line in fake_claude.read_text().splitlines()]
    assert '--resume' in calls[2]['argv'] and calls[2]['stdin'] == 'Once more'


def test_a_session_saved_before_the_digest_still_resumes(workdir, fake_claude, tmp_path):
    folder = Folder(str(tmp_path), WRITE, 'work', True)
    h.remember('chat-1', 'claude-code', 'sonnet', str(tmp_path), 'old', 1)
    data = h._load_store()
    data['chat-1'].pop('prompt')
    h._store_file().write_text(json.dumps(data))
    messages = [{'role': 'system', 'content': 'Be brief.'}, {'role': 'user', 'content': 'Hi'},
                {'role': 'assistant', 'content': 'Hello'}, {'role': 'user', 'content': 'Again'}]
    asyncio.run(_run(_llm(), messages, folder))
    call = json.loads(fake_claude.read_text().splitlines()[0])
    assert call['argv'][call['argv'].index('--resume') + 1] == 'old'


def test_system_prompt_options_per_cli():
    argv, _ = _cmd('claude-code', prompt_file='/d/p.md')
    assert argv[argv.index('--append-system-prompt-file') + 1] == '/d/p.md'
    _, env = _cmd('opencode', prompt_file='/d/p.md')
    assert json.loads(env['OPENCODE_CONFIG_CONTENT'])['instructions'] == ['/d/p.md']
    _, env, _ = h.rpc_command('opencode', 'prog', model='', effort='', cwd='/w', tools_url=None,
                              extra_dirs=(), prompt_file='/d/p.md')
    assert json.loads(env['OPENCODE_CONFIG_CONTENT'])['instructions'] == ['/d/p.md']
    # Without them, nothing is added.
    assert '--append-system-prompt-file' not in _cmd('claude-code')[0]


def test_which_runs_take_a_system_prompt():
    assert h.takes_system_prompt('claude-code') and h.takes_system_prompt('opencode')
    # Codex's developer_instructions would replace the person's own.
    for key in ('codex', 'copilot-cli', 'antigravity-cli'):
        assert not h.takes_system_prompt(key)


def test_prompt_files_are_shared_by_content_and_old_ones_pruned(workdir):
    a = h.prompt_file_for('one')
    assert h.prompt_file_for('one') == a and h.prompt_file_for('two') != a
    old = Path(h.prompt_file_for('old'))
    stale = time.time() - (h.PROMPT_FILE_DAYS + 1) * 86400
    os.utime(old, (stale, stale))
    h.prompt_file_for('one')
    assert not old.exists() and Path(a).exists()


def test_cli_tool_calls_show_as_tool_cards(workdir, fake_claude, tmp_path, monkeypatch):
    """The CLI's own tool calls go out as the chat's tool cards (not log lines),
    after the reasoning before them is closed; a lent Cognitrix tool is left to
    its own card; usage goes under the models the CLI really used."""
    from cognitrix import usage as usage_log

    monkeypatch.setenv('FAKE_CARDS', '1')
    seen: list = []
    recorded: list = []

    async def show(card):
        seen.append(('card', card['status'], card['name'], card['params'], card['result']))

    def sink(u):
        recorded.append((usage_log.current_model(), u))

    async def run():
        usage_log.note_model('claude-code', 'sonnet')
        token = usage_log.set_sink(sink)
        h.turn.set(h.TurnInfo(session_id='chat-1', folders=(Folder(str(tmp_path), WRITE, 'w', True),),
                              host_process_mode=HostProcessMode.TRUSTED_LOCAL, show_tool=show))
        last = None
        try:
            async for item in h.stream(_llm(), [{'role': 'user', 'content': 'Hi'}]):
                seen.append(('chunk', item.current_chunk))
                last = item
        finally:
            usage_log.reset_sink(token)
        return last

    last = asyncio.run(run())
    chunks = ''.join(x[1] for x in seen if x[0] == 'chunk')
    assert '›' not in chunks and 'mcp__' not in chunks
    cards = [x for x in seen if x[0] == 'card']
    assert [(c[1], c[2]) for c in cards] == [
        ('started', 'Run command'), ('done', 'Run command'),
        ('started', 'github get_issue'), ('done', 'github get_issue'),
        ('started', 'Read file'), ('done', 'Read file'),
    ]
    assert cards[1][3] == {'command': 'ls'} and cards[1][4] == 'a.py'
    # Reasoning before a card is closed first, and what follows opens its own.
    first_card = seen.index(cards[0])
    assert seen[first_card - 1] == ('chunk', '\n</think>\n')
    assert seen[first_card - 2][1].startswith('<think>Look first.')
    assert any(x[0] == 'chunk' and x[1].startswith('<think>Remember it.') for x in seen)
    assert last.llm_response == 'Four.' and not last.error
    # Usage per model the CLI used; the context meter gets its latest call, not the turn's sum.
    assert [(m, u['prompt_tokens'], u.get('context_tokens')) for m, u in recorded] == [
        (('claude-code', 'claude-sonnet-5-5'), 8, 52006), (('claude-code', 'claude-haiku-5-5'), 2, None)]
    assert recorded[1][1]['context_skip'] is True
    assert recorded[0][1]['context_window'] == 200000


def test_edited_history_starts_a_fresh_cli_session(workdir, fake_claude, tmp_path):
    folder = Folder(str(tmp_path), WRITE, 'work', True)
    h.remember('chat-1', 'claude-code', 'sonnet', str(tmp_path), 'old', 5)
    asyncio.run(_run(_llm(), [{'role': 'user', 'content': 'Hi'}], folder))
    call = json.loads(fake_claude.read_text().splitlines()[0])
    assert '--resume' not in call['argv']


def test_read_only_folder_forces_read_only_mode(workdir, fake_claude, tmp_path):
    folder = Folder(str(tmp_path), 'read', 'docs', True)
    shown, _ = asyncio.run(_run(_llm(harness_mode='full'), [{'role': 'user', 'content': 'Hi'}], folder))
    call = json.loads(fake_claude.read_text().splitlines()[0])
    assert call['argv'][call['argv'].index('--permission-mode') + 1] == 'plan'
    assert "'docs' is read only" in shown


def test_sign_in_failure_says_how_to_sign_in(workdir, fake_claude, tmp_path, monkeypatch):
    monkeypatch.setenv('FAKE_FAIL', '1')
    _, last = asyncio.run(_run(_llm(), [{'role': 'user', 'content': 'Hi'}], Folder(str(tmp_path), WRITE, 'w', True)))
    assert last.error.startswith('Claude Code failed: Not logged in')
    assert 'Sign in to Claude Code on this computer first' in last.error


def test_refused_on_a_shared_server(workdir, fake_claude, tmp_path):
    _, last = asyncio.run(_run(_llm(), [{'role': 'user', 'content': 'Hi'}], Folder(str(tmp_path), WRITE, 'w', True),
                               mode=HostProcessMode.DENY))
    assert 'not on a shared server' in last.error
    assert not fake_claude.exists()


def test_a_look_only_turn_on_this_computer_runs_read_only(workdir, fake_claude, tmp_path, monkeypatch):
    """A swarm reviewer is denied shell access, but on the person's own
    computer Claude Code still runs for it, in read-only mode."""
    from cognitrix.tools.utils import ToolExecutionContext, reset_execution_context, set_execution_context

    # A background turn: this context knows nothing; the turn itself says read only.
    token = set_execution_context(ToolExecutionContext(user_id='u1'))
    try:
        monkeypatch.setenv('COGNITRIX_DESKTOP', '1')
        _, last = asyncio.run(_run(_llm(harness_mode='full'), [{'role': 'user', 'content': 'Hi'}],
                                   Folder(str(tmp_path), WRITE, 'w', True), mode=HostProcessMode.DENY,
                                   read_only=True))
        assert not last.error
        call = json.loads(fake_claude.read_text().splitlines()[0])
        assert call['argv'][call['argv'].index('--permission-mode') + 1] == 'plan'
        # No commands either, not even ones that only read.
        assert 'Bash' in call['argv'][call['argv'].index('--disallowedTools'):]
        # A shared server still refuses it.
        fake_claude.unlink()
        monkeypatch.delenv('COGNITRIX_DESKTOP')
        _, last = asyncio.run(_run(_llm(), [{'role': 'user', 'content': 'Hi'}],
                                   Folder(str(tmp_path), WRITE, 'w', True), mode=HostProcessMode.DENY))
        assert 'not on a shared server' in last.error and not fake_claude.exists()
    finally:
        reset_execution_context(token)


def test_missing_cli_says_how_to_install(workdir, tmp_path, monkeypatch):
    monkeypatch.setenv('COGNITRIX_CLAUDE_CODE_PATH', str(tmp_path / 'nope'))
    _, last = asyncio.run(_run(_llm(), [{'role': 'user', 'content': 'Hi'}], Folder(str(tmp_path), WRITE, 'w', True)))
    assert 'not installed here' in last.error and 'npm install -g @anthropic-ai/claude-code' in last.error


# --- lending Cognitrix's tools to the CLI (harness_bridge.py) -------------------------

def _tool_dict(name, **props):
    return {'type': 'function', 'function': {
        'name': name, 'description': f'{name} tool',
        'parameters': {'type': 'object', 'properties': props}}}


def test_lendable_leaves_out_what_the_cli_does_itself():
    from cognitrix.providers.harness_bridge import lendable

    tools = lendable([_tool_dict('Memory'), _tool_dict('Bash'), _tool_dict('Read'), _tool_dict('Coding_Agent'),
                      _tool_dict('Update Task'), _tool_dict('Memory'), {'bad': 1}])
    assert [t['name'] for t in tools] == ['Memory', 'Update_Task']
    assert tools[1]['source_name'] == 'Update Task'


def test_commands_carry_the_tools_server(tmp_path):
    url = 'http://127.0.0.1:1/mcp/tok'
    cfg = str(tmp_path / 'cfg.json')
    claude, _ = _cmd('claude-code', mode='ask', tools_url=url, settings_file=cfg)
    assert claude[claude.index('--mcp-config') + 1] == cfg
    assert json.loads((tmp_path / 'cfg.json').read_text())['mcpServers']['cognitrix']['url'] == url
    assert claude[claude.index('--permission-mode') + 1] == 'default'
    assert claude[claude.index('--permission-prompt-tool') + 1] == 'mcp__cognitrix__approve'
    assert claude[claude.index('--allowedTools') + 1] == 'mcp__cognitrix'
    # Plan mode would refuse the lent tools, so read only is enforced another way.
    read_only, _ = _cmd('claude-code', mode='read_only', tools_url=url, settings_file=cfg)
    assert read_only[read_only.index('--permission-mode') + 1] == 'default'
    assert '--disallowedTools' in read_only and '--permission-prompt-tool' not in read_only
    # Nobody to ask without the server: 'ask' becomes 'edit'.
    alone, _ = _cmd('claude-code', mode='ask')
    assert alone[alone.index('--permission-mode') + 1] == 'acceptEdits'

    codex, _ = _cmd('codex', mode='ask', tools_url=url)
    assert f'mcp_servers.cognitrix.url={url}' in codex
    assert 'mcp_servers.cognitrix.default_tools_approval_mode=approve' in codex
    assert codex[codex.index('--sandbox') + 1] == 'workspace-write'

    copilot, _ = _cmd('copilot-cli', tools_url=url, settings_file=cfg)
    assert copilot[copilot.index('--additional-mcp-config') + 1] == '@' + cfg
    assert json.loads((tmp_path / 'cfg.json').read_text())['mcpServers']['cognitrix']['tools'] == ['*']
    assert copilot[-2:] == ['--allow-tool', 'cognitrix']

    _, env = _cmd('opencode', tools_url=url)
    assert json.loads(env['OPENCODE_CONFIG_CONTENT'])['mcp']['cognitrix']['url'] == url


async def _rpc(url, method, params=None, id_=1):
    import httpx

    async with httpx.AsyncClient(trust_env=False) as client:
        response = await client.post(
            url, json={'jsonrpc': '2.0', 'id': id_, 'method': method, 'params': params or {}},
            headers={'Accept': 'application/json, text/event-stream', 'MCP-Protocol-Version': '2025-06-18'})
    return response


async def test_bridge_serves_tools_and_keeps_the_turn_context():
    import contextvars

    from cognitrix.providers.harness_bridge import Bridge, lendable

    who = contextvars.ContextVar('who', default='nobody')
    asked = []

    async def call(name, args):
        if args.get('image'):
            return 'A screenshot', True, ['data:image/png;base64,QUJD', 'not an image']
        return f'{name} {args} for {who.get()}', args.get('ok', True)

    async def approve(name, params):
        asked.append((name, params))
        return 'rm' not in params.get('command', ''), 'No.'

    who.set('amos')
    bridge = await Bridge(tools=lendable([_tool_dict('Update Task', ok={'type': 'boolean'})]), call_tool=call,
                          approve=approve, context=contextvars.copy_context()).start()
    who.set('someone else')
    try:
        listed = (await _rpc(bridge.url, 'tools/list')).json()['result']['tools']
        assert [t['name'] for t in listed] == ['Update_Task', 'approve']
        ran = (await _rpc(bridge.url, 'tools/call', {'name': 'Update_Task', 'arguments': {}})).json()['result']
        assert ran['content'][0]['text'] == 'Update Task {} for amos' and not ran['isError']
        shot = (await _rpc(bridge.url, 'tools/call', {'name': 'Update_Task', 'arguments': {'image': True}})).json()
        assert shot['result']['content'][1] == {'type': 'image', 'mimeType': 'image/png', 'data': 'QUJD'}
        failed = (await _rpc(bridge.url, 'tools/call', {'name': 'Update_Task', 'arguments': {'ok': False}})).json()
        assert failed['result']['isError']
        missing = (await _rpc(bridge.url, 'tools/call', {'name': 'Bash', 'arguments': {}})).json()['result']
        assert missing['isError']
        yes = (await _rpc(bridge.url, 'tools/call', {'name': 'approve', 'arguments': {
            'tool_name': 'Bash', 'input': {'command': 'ls'}}})).json()['result']
        assert json.loads(yes['content'][0]['text']) == {'behavior': 'allow', 'updatedInput': {'command': 'ls'}}
        no = (await _rpc(bridge.url, 'tools/call', {'name': 'approve', 'arguments': {
            'tool_name': 'Bash', 'input': {'command': 'rm -rf x'}}})).json()['result']
        assert json.loads(no['content'][0]['text']) == {'behavior': 'deny', 'message': 'No.'}
        # Only the address with this turn's token works.
        assert (await _rpc(bridge.url + 'x', 'tools/list')).status_code == 404
        assert (await _rpc(bridge.url.rsplit('/', 1)[0], 'tools/list')).status_code == 404
    finally:
        await bridge.stop()
    import httpx
    with pytest.raises(httpx.HTTPError):
        await _rpc(bridge.url, 'tools/list')


FAKE_TOOL_USER = textwrap.dedent('''\
    import json, sys, urllib.request
    sys.stdin.readline()  # stream-json: one message per line
    argv = sys.argv[1:]
    url = json.load(open(argv[argv.index('--mcp-config') + 1]))['mcpServers']['cognitrix']['url']
    def rpc(method, params):
        req = urllib.request.Request(url, data=json.dumps(
            {'jsonrpc': '2.0', 'id': 1, 'method': method, 'params': params}).encode(), headers={
            'Content-Type': 'application/json', 'Accept': 'application/json, text/event-stream',
            'MCP-Protocol-Version': '2025-06-18'})
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        return json.loads(opener.open(req, timeout=20).read())['result']
    names = [t['name'] for t in rpc('tools/list', {})['tools']]
    got = rpc('tools/call', {'name': 'Lookup', 'arguments': {'q': 'colour'}})
    said = 'Tools: ' + ','.join(names) + '. Lookup said: ' + got['content'][0]['text']
    if '--permission-prompt-tool' in argv:
        asked = rpc('tools/call', {'name': 'approve', 'arguments': {'tool_name': 'Bash', 'input': {'command': 'make'}}})
        said += ' Asked: ' + json.loads(asked['content'][0]['text'])['behavior']
    def out(o):
        print(json.dumps(o), flush=True)
    out({'type': 'system', 'subtype': 'init', 'session_id': 's'})
    out({'type': 'result', 'subtype': 'success', 'session_id': 's', 'result': said, 'usage': {}})
''')


async def test_a_chat_turn_lends_the_agents_tools_and_asks_first(workdir, tmp_path, monkeypatch):
    from cognitrix.models.agent import Agent
    from cognitrix.models.tool import Tool
    from cognitrix.providers.base import LLM
    from cognitrix.safety.approval_gate import ApprovalResult
    from cognitrix.sessions.base import Session
    from cognitrix.tools.resilient_tool_wrapper import ToolResult
    from cognitrix.tools.utils import ToolExecutionContext

    script = tmp_path / 'fake.py'
    script.write_text(FAKE_TOOL_USER)
    if os.name == 'nt':
        launcher = tmp_path / 'claude.cmd'
        launcher.write_text(f'@"{sys.executable}" "{script}" %*\n')
    else:
        launcher = tmp_path / 'claude'
        launcher.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n')
        launcher.chmod(launcher.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv('COGNITRIX_CLAUDE_CODE_PATH', str(launcher))

    lookup = Tool(name='Lookup', description='Look something up', parameters={'q': 'str'})
    shell = Tool(name='Bash', description='Shell', parameters={})
    agent = Agent(name='Pip', system_prompt='Test', tools=[lookup, shell],
                  llm=LLM(provider='claude-code', model='sonnet', harness_mode='ask'))
    session = Session(agent_id=str(agent.id))
    ran, asked, events = [], [], []

    async def fake_run_tool(self, tool, params, **kwargs):
        ran.append((tool.name, dict(params)))
        return ToolResult(success=True, data='teal')

    async def fake_check(tool_call, risk, interface='cli', **kwargs):
        asked.append((tool_call.tool_name, tool_call.params, kwargs.get('person_only')))
        return ApprovalResult(approved=True)

    async def no_save(self):
        return None

    async def sink(event):
        events.append(event)

    monkeypatch.setattr('cognitrix.agents.base.ToolManager.get_by_name', staticmethod(lambda name: None))
    monkeypatch.setattr('cognitrix.tools.resilient_tool_wrapper.ResilientToolManager.run_tool', fake_run_tool)
    from cognitrix.agents.base import AgentManager as _Manager
    monkeypatch.setattr(_Manager.approval_gate, 'check_approval', fake_check)
    monkeypatch.setattr(Session, 'save', no_save)

    context = ToolExecutionContext(host_process_mode=HostProcessMode.TRUSTED_LOCAL,
                                   folders=(Folder(str(tmp_path), WRITE, 'work', True),))
    await session('What is my favourite colour?', agent, 'web', True, sink, {'type': 'chat', 'action': 'x'}, True,
                  tool_context=context)

    said = ''.join(str(e.get('content') or '') for e in events if e.get('type') == 'chat')
    assert 'Tools: Lookup,approve.' in said  # Bash stays the CLI's own
    assert 'Lookup said: teal' in said and 'Asked: allow' in said
    assert ran == [('Lookup', {'q': 'colour'})]
    assert asked == [('Claude Code: Bash', {'command': 'make'}, True)]
    cards = [(e['status'], e['tool_name']) for e in events if e.get('type') == 'tool']
    assert cards == [('started', 'Lookup'), ('completed', 'Lookup')]
    # Kept in the chat so the cards come back after a reload.
    kinds = [(m.get('role'), m.get('type')) for m in session.chat]
    called = next(m for m in session.chat if m.get('tool_calls'))
    assert called['tool_calls'][0]['name'] == 'Lookup'
    assert kinds.index(('assistant', 'tool_calls')) < len(kinds) - 1
    assert any(m.get('tool_call_id') == called['tool_calls'][0]['tool_call_id'] for m in session.chat)


async def test_file_changes_in_the_working_folder_are_not_asked_about(tmp_path, monkeypatch):
    from cognitrix.agents.base import AgentManager
    from cognitrix.models.agent import Agent
    from cognitrix.providers.base import LLM
    from cognitrix.safety.approval_gate import ApprovalResult

    asked = []

    async def fake_check(tool_call, risk, interface='cli', **kwargs):
        asked.append((tool_call.tool_name, risk.risk_level.value, kwargs.get('person_only')))
        return ApprovalResult(approved=False)

    from cognitrix.agents.base import AgentManager as _Manager
    monkeypatch.setattr(_Manager.approval_gate, 'check_approval', fake_check)
    manager = AgentManager(Agent(name='Pip', system_prompt='T', tools=[],
                                 llm=LLM(provider='claude-code', model='sonnet')))
    folders = (Folder(str(tmp_path), WRITE, 'work', True),)
    inside = await manager.approve_cli_action('Claude Code', 'Write', {'file_path': str(tmp_path / 'a.txt')},
                                              'web', folders)
    outside = await manager.approve_cli_action('Claude Code', 'Edit', {'file_path': str(tmp_path.parent / 'b.txt')},
                                               'web', folders)
    secret = await manager.approve_cli_action('Claude Code', 'Bash', {'command': 'cat .env'}, 'web', folders)
    assert inside == (True, '')
    assert outside[0] is False and secret[0] is False
    assert asked == [('Claude Code: Edit', 'medium', False), ('Claude Code: Bash', 'high', True)]

    # A link inside the folder that leads out of it is asked about too.
    if os.name != 'nt':
        work, elsewhere = tmp_path / 'work', tmp_path / 'elsewhere'
        work.mkdir()
        elsewhere.mkdir()
        (work / 'link').symlink_to(elsewhere)
        asked.clear()
        linked = await manager.approve_cli_action(
            'Claude Code', 'Write', {'file_path': str(work / 'link' / 'x.txt')}, 'web',
            (Folder(str(work), WRITE, 'work', True),))
        assert linked[0] is False and asked == [
            ('Claude Code: Write', 'medium', False)]


def test_newer_openai_models_use_the_responses_api_for_tools():
    from cognitrix.providers import base
    from cognitrix.providers.base import LLM

    assert base._wants_responses_api(LLM(provider='openai', model='gpt-6.1-sol', api_key='k'))
    assert not base._wants_responses_api(LLM(provider='openai', model='gpt-5.5', api_key='k'))
    # Other OpenAI-compatible servers keep chat completions.
    assert not base._wants_responses_api(
        LLM(provider='openai', model='gpt-6.1-sol', api_key='k', base_url='http://localhost:1234/v1'))
    assert not base._wants_responses_api(LLM(provider='openrouter', model='openai/gpt-6.1-sol', api_key='k'))


# --- fast mode -----------------------------------------------------------------

def test_claude_code_fast_mode_uses_a_settings_file(tmp_path):
    fast_file = tmp_path / h.FAST_SETTINGS_NAME
    argv, _ = _cmd('claude-code', model='opus', fast=True, fast_settings_file=str(fast_file))
    assert argv[argv.index('--settings') + 1] == str(fast_file)
    assert json.loads(fast_file.read_text(encoding='utf-8')) == {'fastMode': True}
    plain, _ = _cmd('claude-code', model='opus')
    assert '--settings' not in plain


def test_codex_fast_mode_sets_the_service_tier():
    argv, _ = _cmd('codex', fast=True)
    assert 'service_tier=fast' in argv and argv[argv.index('service_tier=fast') - 1] == '-c'
    assert argv[-1] == '-'
    resumed, _ = _cmd('codex', fast=True, resume='t1')
    assert 'service_tier=fast' in resumed and resumed[-2:] == ['t1', '-']
    assert 'service_tier=fast' not in _cmd('codex')[0]


def test_other_clis_ignore_fast_mode():
    for key in ('copilot-cli', 'opencode', 'antigravity-cli'):
        assert _cmd(key, fast=True, new_session='s') == _cmd(key, new_session='s')


def test_fast_mode_follows_the_chat_switch_then_the_agent():
    from types import SimpleNamespace

    from cognitrix.providers.base import turn_fast_mode

    on = SimpleNamespace(provider='claude-code', fast_mode=True)
    off = SimpleNamespace(provider='codex', fast_mode=False)
    other = SimpleNamespace(provider='opencode', fast_mode=True)
    assert h.fast_mode_for(on) is True
    assert h.fast_mode_for(off) is False
    assert h.fast_mode_for(other) is False
    token = turn_fast_mode.set(False)
    try:
        assert h.fast_mode_for(on) is False
    finally:
        turn_fast_mode.reset(token)
    token = turn_fast_mode.set(True)
    try:
        assert h.fast_mode_for(off) is True
        assert h.fast_mode_for(other) is False
    finally:
        turn_fast_mode.reset(token)


def test_llm_keeps_fast_mode():
    from cognitrix.providers.base import LLM

    llm = LLM(provider='claude-code', model='opus', fast_mode=True)
    assert llm.fast_mode is True
    assert LLM(**llm.model_dump(exclude={'client'})).fast_mode is True


def test_the_chats_other_folders_go_to_the_cli(workdir, tmp_path):
    from cognitrix.common.folders import READ

    main, more, docs = tmp_path / 'main', tmp_path / 'more', tmp_path / 'docs'
    for d in (main, more, docs):
        d.mkdir()
    folders = (Folder(str(main), WRITE, 'main', True), Folder(str(more), WRITE, 'more'),
               Folder(str(docs), READ, 'docs'), Folder(str(more), WRITE, 'again'))
    # Writable ones only: a folder the CLI is given is one it may change. A
    # read-only one is held back (read through Cognitrix's lent tools).
    dirs, held = h.extra_folders(folders, str(main), 'edit', 'claude-code')
    assert dirs[:1] == [str(more)] and str(docs) not in dirs and [f.path for f in held] == [str(docs)]
    assert str(docs) not in h.extra_folders(folders, str(main), 'full', 'claude-code')[0]
    # A read-only run, or one where Cognitrix answers every change, may be given them all.
    assert h.extra_folders(folders, str(main), 'read_only', 'claude-code')[0][:2] == [str(more), str(docs)]
    assert h.extra_folders(folders, str(main), 'ask', 'opencode') == ([str(more), str(docs), dirs[-1]], [])
    # Codex reads everywhere anyway, and a folder it is given is writable.
    assert h.extra_folders(folders, str(main), 'read_only', 'codex') == ([str(more), dirs[-1]], [])
    argv, _ = _cmd('claude-code', extra_dirs=h.extra_folders(folders, str(main), 'edit')[0])
    assert f'--add-dir={more}' in argv


# --- review fixes: folders, cards and usage ------------------------------------

def test_codex_resume_takes_extra_folders_before_the_subcommand():
    # `codex exec resume` rejects --add-dir: it belongs to `exec`.
    argv, _ = _cmd('codex', resume='th-1', extra_dirs=['/more'])
    assert argv[:5] == ['prog', 'exec', '--add-dir', '/more', 'resume']
    new, _ = _cmd('codex', extra_dirs=['/more'])
    assert new[new.index('--add-dir') + 1] == '/more' and new.index('--add-dir') > new.index('-C')


def test_read_only_folders_inside_writable_ones(tmp_path):
    from cognitrix.common.folders import READ

    main, docs, other = tmp_path / 'main', tmp_path / 'main' / 'docs', tmp_path / 'other'
    for d in (main, docs, other):
        d.mkdir(parents=True)
    folders = (Folder(str(main), WRITE, 'main', True), Folder(str(docs), READ, 'docs'),
               Folder(str(other), WRITE, 'other'))
    nested = h.nested_read_only(folders)
    assert [(i.label, o.label) for i, o in nested] == [('docs', 'main')]
    assert h.writable_roots(str(main), [str(other)], nested) == [str(other)]
    assert h.nested_read_only(folders[::2]) == []


async def test_a_full_run_still_checks_changes_near_read_only_folders():
    asked = []

    async def approve(name, params):
        asked.append(name)
        return False, 'no'

    check = h.checked_approver(approve, 'full')
    assert await check('Bash', {'command': 'ls'}) == (True, '')
    assert await check('Write', {'file_path': '/w/docs/a'}) == (False, 'no')
    assert asked == ['Write']
    assert await h.checked_approver(approve, 'edit')('Bash', {'command': 'ls'}) == (False, 'no')


def test_nested_read_only_folder_with_nobody_to_ask_only_reads(workdir, fake_claude, tmp_path):
    from cognitrix.common.folders import READ

    (tmp_path / 'docs').mkdir()
    folders = (Folder(str(tmp_path), WRITE, 'work', True), Folder(str(tmp_path / 'docs'), READ, 'docs'))

    async def run():
        token = h.turn.set(h.TurnInfo(session_id='c', folders=folders,
                                      host_process_mode=HostProcessMode.TRUSTED_LOCAL))
        try:
            return ''.join([i.current_chunk async for i in h.stream(_llm(harness_mode='edit'),
                                                                    [{'role': 'user', 'content': 'Hi'}])])
        finally:
            h.turn.reset(token)

    shown = asyncio.run(run())
    call = json.loads(fake_claude.read_text().splitlines()[0])
    assert call['argv'][call['argv'].index('--permission-mode') + 1] == 'plan'
    assert "'docs' is read only inside 'work'" in shown


def test_a_chat_that_works_in_the_sandbox_keeps_the_cli_read_only(workdir, fake_claude, tmp_path):
    folder = Folder(str(tmp_path), WRITE, 'work', True)

    async def run():
        token = h.turn.set(h.TurnInfo(session_id='c', folders=(folder,), host_process_mode=HostProcessMode.TRUSTED_LOCAL,
                                      works_elsewhere="the agent's sandbox computer"))
        try:
            return ''.join([i.current_chunk async for i in h.stream(_llm(harness_mode='full'),
                                                                    [{'role': 'user', 'content': 'Hi'}])])
        finally:
            h.turn.reset(token)

    shown = asyncio.run(run())
    call = json.loads(fake_claude.read_text().splitlines()[0])
    assert call['argv'][call['argv'].index('--permission-mode') + 1] == 'plan'
    assert "sandbox computer" in shown


def test_an_unreadable_cli_line_ends_the_turn_at_once(workdir, fake_claude, tmp_path, monkeypatch):
    def broken(key, line):
        raise KeyError('surprise')

    monkeypatch.setattr(h, 'parse_line', broken)
    started = time.monotonic()
    _shown, last = asyncio.run(_run(_llm(), [{'role': 'user', 'content': 'Hi'}],
                                    Folder(str(tmp_path), WRITE, 'work', True)))
    assert last.error and 'could not read its output' in last.error
    assert time.monotonic() - started < 30


def test_mcp_prefixed_lent_tool_names_are_known():
    from cognitrix.providers import harness_tools as ht

    assert ht.is_lent('mcp_cognitrix_Lookup')
    assert not ht.is_lent('mcp_github_search')


async def test_cli_words_and_cards_are_saved_in_the_order_they_showed(workdir, fake_claude, tmp_path, monkeypatch):
    """Reloaded, a CLI chat shows its words and tool cards in the order they
    streamed: each card's entry carries the words shown before it, and the
    final reply only what came after the last card."""
    from cognitrix.models.agent import Agent
    from cognitrix.sessions.base import Session
    from cognitrix.tools.utils import ToolExecutionContext

    monkeypatch.setenv('FAKE_ORDER', '1')
    agent = Agent(name='Pip', system_prompt='Test', tools=[], llm=_llm())
    session = Session(agent_id=str(agent.id))

    async def no_save(self):
        return None

    async def sink(event):
        pass

    monkeypatch.setattr(Session, 'save', no_save)
    context = ToolExecutionContext(host_process_mode=HostProcessMode.TRUSTED_LOCAL,
                                   folders=(Folder(str(tmp_path), WRITE, 'work', True),))
    await session('What is in a.py?', agent, 'web', True, sink, {'type': 'chat', 'action': 'x'}, True,
                  tool_context=context)

    rows = [(m.get('type') or m.get('role'), str(m.get('content') or ''))
            for m in session.chat if str(m.get('role', '')).lower() in ('assistant', 'tool')]
    assert [kind for kind, _ in rows] == ['tool_calls', 'tool', 'tool_calls', 'tool', 'text']
    assert rows[0][1] == 'Checking the files.'
    assert rows[2][1] == 'Found a.py, reading it.'
    assert rows[4][1] == 'It sets x.'


def test_shown_text_keeps_reasoning_tags_balanced():
    from cognitrix.sessions.base import _ShownText

    assert _ShownText.balanced('<think>plan') == '<think>plan\n</think>'
    assert _ShownText.balanced('\n</think>\nAnswer') == 'Answer'
    assert _ShownText.balanced('<think> </think>\nHi') == 'Hi'
    shown = _ShownText()
    shown.add('<think>Look')
    assert shown.take() == '<think>Look\n</think>' and shown.taken
    shown.add('\n</think>\nDone.')
    assert shown.take() == 'Done.'


async def test_cli_cards_are_saved_as_they_start_and_updated_by_id():
    from types import SimpleNamespace

    from cognitrix.sessions.base import Session

    chat: list = []
    fake = SimpleNamespace(update_history=lambda m: chat.extend(m if isinstance(m, list) else [m]))
    out: list = []

    async def output(x):
        out.append(x)

    show = Session._cli_tool_cards(fake, SimpleNamespace(name='Pip'), 'web', output, True)
    card = {'name': 'Run command', 'params': {'command': 'a'}, 'result': ''}
    await show({**card, 'id': 'one', 'status': 'started'})
    await show({**card, 'id': 'two', 'status': 'started', 'params': {'command': 'b'}})
    await show({**card, 'id': 'two', 'status': 'done', 'result': 'B', 'params': {'command': 'b'}})
    # 'one' never finishes (the turn was stopped): it stays, as stopped.
    ids = [m.get('tool_call_id') or m['tool_calls'][0]['tool_call_id'] for m in chat]
    assert ids == ['one', 'one', 'two', 'two']
    assert chat[1]['outcome']['status'] == 'stopped'
    assert chat[3]['outcome'] == {'status': 'success', 'text': 'B'} and chat[3]['content'] == 'B'


def test_copilot_turns_are_counted_by_the_model_each_call_used(workdir, tmp_path, monkeypatch):
    """Each Copilot call says its model: the turn splits its usage by it
    instead of charging everything to the last one."""
    lines = [
        {'type': 'assistant.usage', 'data': {'model': 'gpt-6.2-sol', 'inputTokens': 100, 'outputTokens': 10}},
        {'type': 'assistant.usage', 'data': {'model': 'gpt-6.2-mini', 'inputTokens': 7, 'outputTokens': 1}},
        {'type': 'assistant.usage', 'data': {'model': 'gpt-6.2-sol', 'inputTokens': 300, 'outputTokens': 20}},
    ]
    events = [e for line in lines for e in h.parse_line('copilot-cli', json.dumps(line))]
    assert [e.model for e in events] == ['gpt-6.2-sol', 'gpt-6.2-mini', 'gpt-6.2-sol']


# --- reading outside the chat's folders ----------------------------------------

def test_claude_code_asks_cognitrix_about_reads_in_edit_and_read_only_runs():
    for mode in ('edit', 'read_only'):
        argv, _ = _cmd('claude-code', mode=mode, tools_url='http://127.0.0.1:1/mcp', settings_file='/tmp/x.json',
                       ask_reads=True)
        assert '--permission-prompt-tool' in argv, mode
    full, _ = _cmd('claude-code', mode='full', tools_url='http://127.0.0.1:1/mcp', settings_file='/tmp/x.json',
                   ask_reads=True)
    assert '--permission-prompt-tool' not in full
    plain, _ = _cmd('claude-code', tools_url='http://127.0.0.1:1/mcp', settings_file='/tmp/x.json')
    assert '--permission-prompt-tool' not in plain


async def test_every_ask_reaches_the_person_and_read_only_runs_never_write():
    asked = []

    async def approve(name, params):
        asked.append(name)
        return True, ''

    edit = h.mode_approver(approve, 'Claude Code', 'edit')
    assert await edit('Glob', {'path': '/elsewhere'}) == (True, '')
    assert await edit('Bash', {'command': 'ls'}) == (True, '')
    assert await edit('Write', {'file_path': '/w/a'}) == (True, '')
    # A read-only run asks only about reads: no command or change, even with a yes.
    reading = h.mode_approver(approve, 'Claude Code', 'read_only')
    for name, params in (('Edit', {'file_path': '/w/a'}), ('Bash', {'command': 'ls'}), ('WebFetch', {'url': 'x'})):
        allowed, why = await reading(name, params)
        assert allowed is False and 'only reads' in why
    assert await reading('Read', {'file_path': '/elsewhere/a'}) == (True, '')
    assert asked == ['Glob', 'Bash', 'Write', 'Read']


async def test_reading_outside_the_chat_gets_a_folder_card(tmp_path, monkeypatch):
    from cognitrix.agents.base import AgentManager
    from cognitrix.models.agent import Agent
    from cognitrix.providers.base import LLM
    from cognitrix.safety.approval_gate import ApprovalResult

    work, other = tmp_path / 'work', tmp_path / 'other'
    work.mkdir()
    other.mkdir()
    (other / 'a.py').write_text('x')
    cards, answers = [], []

    async def fake_check(tool_call, risk, interface='cli', **kwargs):
        cards.append((tool_call.access, risk.categories))
        return answers.pop(0)

    monkeypatch.setattr(AgentManager.approval_gate, 'check_approval', fake_check)
    monkeypatch.setenv('COGNITRIX_DESKTOP', '1')  # the person's own computer: any folder not blocked
    manager = AgentManager(Agent(name='Pip', system_prompt='T', tools=[],
                                 llm=LLM(provider='claude-code', model='sonnet')))
    folders = (Folder(str(work), WRITE, 'work', True),)
    granted, reads = [], []
    ask = lambda name, params: manager.approve_cli_action(  # noqa: E731
        'Claude Code', name, params, 'web', folders, on_grant=granted.append, turn_reads=reads)

    # Inside the chat's folders: no card. Relative and missing paths start where
    # the CLI runs (the chat's primary folder), not the engine's own folder.
    assert await ask('Read', {'file_path': str(work / 'x.py')}) == (True, '')
    assert await ask('Read', {'file_path': 'x.py'}) == (True, '')
    assert await ask('Glob', {'pattern': '*.py'}) == (True, '')
    assert cards == []
    # Outside: a folder card; "Allow once" covers the rest of the turn.
    answers.append(ApprovalResult(approved=True, grant='once'))
    assert await ask('Glob', {'pattern': '*/a.py', 'path': str(other)}) == (True, '')
    access, categories = cards[0]
    assert access['kind'] == 'folder' and access['name'] == str(other) and access['can_add'] is True
    assert 'access_request' in categories and granted == [] and reads == [str(other)]
    assert await ask('Read', {'file_path': str(other / 'a.py')}) == (True, '')
    assert len(cards) == 1
    # "Add to this chat" adds the folder (folders are never read only).
    reads.clear()
    answers.append(ApprovalResult(approved=True, grant='chat'))
    assert await ask('Read', {'file_path': str(other / 'a.py')}) == (True, '')
    assert [(f.path, f.writable) for f in granted] == [(str(other), True)]
    # A no is a no.
    answers.append(ApprovalResult(approved=False))
    allowed, why = await ask('Grep', {'pattern': 'x', 'path': str(tmp_path)})
    assert allowed is False and "didn't allow" in why


def test_a_folder_card_answer_is_once_unless_added():
    from cognitrix.safety.approval_gate import _grant_answer

    entry = {'access': {'kind': 'folder', 'can_add': True}}
    assert _grant_answer(entry, True, 'chat') == 'chat'
    assert _grant_answer(entry, True, None) == 'once'
    assert _grant_answer({'access': {'kind': 'folder', 'can_add': False}}, True, 'chat') == 'once'
    assert _grant_answer(entry, False, 'chat') is None


def test_an_edit_run_hands_claude_codes_read_asks_to_cognitrix(workdir, fake_claude, tmp_path):
    """The screenshot bug: in 'edit' mode -p refused a read outside the folder
    ("haven't granted it yet") with no card. It now asks Cognitrix."""
    async def approve(name, params):
        return True, ''

    async def run():
        token = h.turn.set(h.TurnInfo(session_id='c', folders=(Folder(str(tmp_path), WRITE, 'work', True),),
                                      host_process_mode=HostProcessMode.TRUSTED_LOCAL, approve=approve))
        try:
            return [i async for i in h.stream(_llm(harness_mode='edit'), [{'role': 'user', 'content': 'Hi'}])]
        finally:
            h.turn.reset(token)

    asyncio.run(run())
    argv = json.loads(fake_claude.read_text().splitlines()[0])['argv']
    assert argv[argv.index('--permission-mode') + 1] == 'acceptEdits'
    assert argv[argv.index('--permission-prompt-tool') + 1] == 'mcp__cognitrix__approve'


async def test_cli_reads_check_every_target_and_need_a_known_one(tmp_path, monkeypatch):
    from cognitrix.agents.base import AgentManager
    from cognitrix.models.agent import Agent
    from cognitrix.providers.base import LLM
    from cognitrix.safety.approval_gate import ApprovalResult

    work, a, b = tmp_path / 'work', tmp_path / 'a', tmp_path / 'b'
    for d in (work, a, b):
        d.mkdir()
    asked = []

    async def fake_check(tool_call, risk, interface='cli', **kwargs):
        asked.append(tool_call.params['path'])
        return ApprovalResult(approved=True, grant='once')

    monkeypatch.setattr(AgentManager.approval_gate, 'check_approval', fake_check)
    monkeypatch.setenv('COGNITRIX_DESKTOP', '1')
    agent = Agent(name='Pip', system_prompt='T', tools=[], llm=LLM(provider='claude-code', model='sonnet'))
    manager = AgentManager(agent)
    folders = (Folder(str(work), WRITE, 'work', True),)

    # Every target is checked: one card per folder outside the chat.
    ok = await manager.approve_cli_action('Gemini CLI', 'Read', {'paths': [str(work / 'x'), str(a / 'y'), str(b)]},
                                          'web', folders, turn_reads=[])
    assert ok == (True, '') and asked == [str(a), str(b)]
    # Targets named but none usable: refused, nothing granted.
    asked.clear()
    allowed, why = await manager.approve_cli_action('Gemini CLI', 'Grep', {'paths': []}, 'web', folders)
    assert allowed is False and "isn't clear" in why and asked == []
    # The CLI's start folder is fixed by the caller, not by the (changing) folder list.
    assert await manager.approve_cli_action('Claude Code', 'Read', {'file_path': 'y'}, 'web', (), base=a,
                                            turn_reads=[str(a)]) == (True, '')
    # An agent that may not ask for folders doesn't.
    agent.can_request_folders = False
    allowed, why = await manager.approve_cli_action('Claude Code', 'Read', {'file_path': str(a / 'y')},
                                                    'web', folders)
    assert allowed is False and "isn't allowed to ask" in why and asked == []


def test_a_plain_yes_on_a_folder_card_is_once():
    from cognitrix.safety.approval_gate import ToolCall, _plain_grant

    assert _plain_grant(ToolCall('x', {}, access={'kind': 'folder'})) == 'once'
    assert _plain_grant(ToolCall('x', {}, access={'kind': 'tool'})) == 'chat'


def test_team_chats_and_helpers_only_allow_once(monkeypatch):
    from types import SimpleNamespace

    from cognitrix.sessions.base import Session

    seen = {}

    async def approve_cli_action(label, name, params, **kw):
        seen.update(kw)
        return True, ''

    agent = SimpleNamespace(manager=SimpleNamespace(approve_cli_action=approve_cli_action))
    folders = [Folder('/w', WRITE, 'w', True)]
    team = SimpleNamespace(team_id='t1', _folder_grant_sink=lambda f: 'sink')
    asyncio.run(Session._cli_approver(team, agent, 'Claude Code', 'web', folders, ())('Read', {}))
    assert seen['on_grant'] is None and str(seen['base']) == os.path.abspath('/w')
    solo = SimpleNamespace(team_id=None, _folder_grant_sink=lambda f: 'sink')
    asyncio.run(Session._cli_approver(solo, agent, 'Claude Code', 'web', folders, ())('Read', {}))
    assert seen['on_grant'] == 'sink'


async def test_lent_calls_keep_their_start_order_and_preambles():
    """Calls the CLI runs side by side are saved as they start, each with the
    words shown before it, and get their results by id when they finish."""
    from types import SimpleNamespace

    from cognitrix.sessions.base import Session, _ShownText

    chat: list = []
    fake = SimpleNamespace(id='chat-1', update_history=lambda m: chat.extend(m if isinstance(m, list) else [m]))
    gates = {'Slow': asyncio.Event(), 'Fast': asyncio.Event()}

    async def call_tools(calls, interface='web'):
        await gates[calls[0]['name']].wait()
        cid = calls[0]['tool_call_id']
        return {'type': 'tool_calls_result', 'result': [
            {'tool_call_id': cid, 'data': calls[0]['name'] + ' done', 'outcome': {'status': 'success'}}]}

    def process_prompt(result):
        return [{'role': 'tool', 'tool_call_id': r['tool_call_id'], 'content': r['data'], 'outcome': r['outcome']}
                for r in result['result']]

    agent = SimpleNamespace(id='a1', name='Pip', call_tools=call_tools, process_prompt=process_prompt)

    async def output(x):
        pass

    shown = _ShownText()
    call = Session._cli_tool_caller(fake, agent, 'web', output, None, [], (), True, False, '', shown)
    shown.add('First the slow one.')
    slow = asyncio.create_task(call('Slow', {}))
    await asyncio.sleep(0)
    shown.add('Now the fast one.')
    fast = asyncio.create_task(call('Fast', {}))
    await asyncio.sleep(0)
    gates['Fast'].set()
    await fast
    gates['Slow'].set()
    await slow

    calls = [m for m in chat if m.get('tool_calls')]
    assert [(m['tool_calls'][0]['name'], m['content']) for m in calls] == [
        ('Slow', 'First the slow one.'), ('Fast', 'Now the fast one.')]
    results = {m['tool_call_id']: m for m in chat if m.get('role') == 'tool'}
    assert sorted(r['content'] for r in results.values()) == ['Fast done', 'Slow done']
    assert all(r['outcome']['status'] == 'success' for r in results.values())


def test_a_cli_in_a_sandbox_chat_is_told_it_can_change_files_there(tmp_path):
    """The chat's files are in the sandbox (or on a paired PC) and the CLI runs
    here: it is lent Cognitrix's shell and file tools, which work there, told
    so, and its own search and shell are kept off this computer's copies."""
    from cognitrix.providers import harness

    note = harness.elsewhere_note('Claude Code', 'the sandbox', ['Read', 'Edit', 'Bash', 'Memory'])
    assert 'Read, Edit, Bash tools' in note and 'the sandbox' in note
    assert "don't report that you are read-only" in note
    assert {'Write', 'Edit', 'Bash'} <= harness.ELSEWHERE_TOOLS
    assert 'Keep using your own' not in harness.tools_note('Claude Code', ['Read'], own_files=False)

    argv, _env = harness.build_command(
        'claude-code', 'claude', mode='read_only', model='sonnet', effort='', resume=None, new_session=None,
        cwd=str(tmp_path), tools_url='http://127.0.0.1:1/mcp', settings_file=str(tmp_path / 'mcp.json'),
        no_commands=True, no_search=True)
    blocked = argv[argv.index('--disallowedTools') + 1:]
    assert {'Edit', 'Write', 'Bash', 'Glob', 'Grep'} <= set(blocked[:6])


def test_shown_text_times_cli_thinking(monkeypatch):
    """A coding agent CLI reports no thinking time: it is timed as its reasoning
    streams in, sent once per finished block, and saved with the entry."""
    from cognitrix.sessions import base

    now = [100.0]
    monkeypatch.setattr(base.time, 'monotonic', lambda: now[0])
    shown = base._ShownText()
    shown.add('<think>Reading the tests')
    assert shown.closed_ms() is None
    now[0] = 104.5
    shown.add(' first')
    assert shown.closed_ms() is None
    shown.add('\n</think>\nRunning them.')
    assert shown.closed_ms() == 4500
    assert shown.closed_ms() is None  # once per block
    entry = shown.take_entry()
    assert entry['reasoning_ms'] == 4500 and entry['content'].startswith('<think>Reading the tests first')
    # Words with no thinking carry no time; the clock starts over after a take.
    shown.add('Done.')
    assert shown.take_entry() == {'content': 'Done.'}
    # A block still open when its words are saved (a tool card starts) counts up to then.
    shown.add('<think>Plan')
    now[0] = 106.0
    entry = shown.take_entry()
    assert entry['reasoning_ms'] == 1500
    now[0] = 107.0
    shown.add(' more\n</think>\nOK')
    assert shown.closed_ms() == 1000


async def test_a_cli_reply_with_no_tool_card_keeps_its_thinking_and_time(workdir, fake_claude, tmp_path, monkeypatch):
    """Session to storage: a CLI answer with no card before it is saved as its
    words, with the thinking it showed (and its time) beside them, so a reload
    still shows the thinking line. The live time matches the saved one and
    comes after the row it times."""
    from cognitrix.models.agent import Agent
    from cognitrix.sessions.base import Session
    from cognitrix.tools.utils import ToolExecutionContext

    monkeypatch.setenv('FAKE_THINK', '1')
    agent = Agent(name='Pip', system_prompt='Test', tools=[], llm=_llm())
    session = Session(agent_id=str(agent.id))
    events: list = []

    async def no_save(self):
        return None

    async def sink(event):
        if isinstance(event, dict):
            events.append(event)

    monkeypatch.setattr(Session, 'save', no_save)
    context = ToolExecutionContext(host_process_mode=HostProcessMode.TRUSTED_LOCAL,
                                   folders=(Folder(str(tmp_path), WRITE, 'work', True),))
    await session('What is 2+2?', agent, 'web', True, sink, {'type': 'chat', 'action': 'x'}, True,
                  tool_context=context)

    reply = next(m for m in reversed(session.chat) if m.get('role') == 'assistant' and m.get('type') == 'text')
    assert reply['content'] == 'Four.'
    assert reply['reasoning'] == 'Weigh it.'
    assert reply['reasoning_ms'] >= 1
    times = [i for i, e in enumerate(events) if e.get('type') == 'thinking_time']
    assert [events[i]['ms'] for i in times] == [reply['reasoning_ms']]
    opened = next(i for i, e in enumerate(events) if e.get('type') == 'thinking' or '<think>' in str(e.get('content') or ''))
    assert opened < times[0]


def test_shown_text_done_blocks_and_zero_ms(monkeypatch):
    """A Codex summary that arrives once its reasoning is over counts its own
    time or none, never the wait until the next card; a block that closes in
    the same clock tick still reads as timed after a reload."""
    from cognitrix.sessions import base

    now = [10.0]
    monkeypatch.setattr(base.time, 'monotonic', lambda: now[0])
    shown = base._ShownText()
    shown.add('<think>Summary of what it thought\n', done=True, done_ms=15000)
    now[0] = 40.0  # a long wait before the next card
    shown.add('\n</think>\n')
    assert shown.closed_ms() == 15000
    assert shown.take_entry()['reasoning_ms'] == 15000

    shown.add('<think>Untimed summary\n', done=True)
    now[0] = 70.0
    shown.add('\n</think>\nOK')
    assert shown.closed_ms() is None
    assert 'reasoning_ms' not in shown.take_entry()

    shown.add('<think>note')
    shown.add('\n</think>\n')  # same tick
    assert shown.closed_ms() == 1
    assert shown.take_reasoning() == {'reasoning': 'note', 'reasoning_ms': 1}


def test_codex_defaults_to_gpt_6_3_astra_and_catalog_excludes_it(monkeypatch):
    from cognitrix.config import settings
    from cognitrix.providers import catalog

    assert h.HARNESSES['codex'].models == (
        'gpt-6.3-astra', 'gpt-6.2-sol', 'gpt-6.2-astra', 'gpt-6.1-sol', 'gpt-6.1-terra', 'gpt-5.5',
    )
    assert h.HARNESSES['codex'].models[0] == 'gpt-6.3-astra'

    # gpt-6.3-astra is Codex-only: not projected onto OpenAI or OpenRouter and never auto-picked.
    assert catalog.note_for('openai', 'gpt-6.3-astra') is None
    assert catalog.note_for('openrouter', 'openai/gpt-6.3-astra') is None
    assert all(n.model != 'gpt-6.3-astra' and not n.model.endswith('/gpt-6.3-astra') for n in catalog.all_notes())

    monkeypatch.setattr(catalog, '_usable', lambda provider, model='': provider in ('openai', 'openrouter'))
    monkeypatch.setattr(catalog, '_prices', lambda: {})
    choices = catalog.menu()
    assert all('gpt-6.3-astra' not in c.model for c in choices)
    picked = catalog.pick(choices, size='large', tags=('reasoning', 'coding'))
    assert picked is not None and picked.model != 'gpt-6.3-astra'

    # OpenAI and ChatGPT API defaults remain unchanged.
    assert settings.get_default_model('openai') == 'gpt-6.2-sol'
    assert settings.get_default_model('chatgpt') == 'gpt-6.2-sol'


def test_claude_5_6_and_copilot_dotted_harness_models():
    assert h.HARNESSES['claude-code'].models == (
        'claude-opus-5-6', 'claude-sonnet-5-6', 'claude-haiku-5-5', 'claude-fable-5-2',
    )
    assert h.HARNESSES['copilot-cli'].models == (
        'auto', 'claude-sonnet-5.6', 'claude-opus-5.6', 'gpt-6.2-sol',
    )
    assert h.HARNESSES['opencode'].models == (
        'openai/gpt-6.2-sol', 'anthropic/claude-sonnet-5-6', 'anthropic/claude-opus-5-6', 'github-copilot/gpt-5.5',
    )


def test_copilot_cli_normalizes_max_effort_to_xhigh():
    argv, _ = _cmd('copilot-cli', new_session='cid', effort='max')
    assert argv[argv.index('--reasoning-effort') + 1] == 'xhigh'


def test_codex_one_shot_normalizes_max_effort_to_xhigh():
    argv, _ = _cmd('codex', effort='max', model='gpt-6.2-sol')
    assert 'model_reasoning_effort="xhigh"' in argv


def test_antigravity_cli_preserves_max_effort():
    argv, _ = _cmd('antigravity-cli', model='gemini-4-hydrogen', effort='max')
    assert argv[argv.index('--effort') + 1] == 'max'
    slug_argv, _ = _cmd('antigravity-cli', model='gemini-4-hydrogen-max', effort='max')
    assert '--effort' not in slug_argv


def test_cli_harness_mcp_tool_timeouts(tmp_path):
    url = 'http://127.0.0.1:1/mcp/tok'
    cfg = str(tmp_path / 'cfg.json')

    # Claude Code sets MCP_TOOL_TIMEOUT in ms only when tools_url is configured.
    _, claude_env = _cmd('claude-code', tools_url=url, settings_file=cfg)
    assert claude_env['MCP_TOOL_TIMEOUT'] == str(h.TURN_TIMEOUT * 1000)
    _, claude_plain_env = _cmd('claude-code')
    assert 'MCP_TOOL_TIMEOUT' not in claude_plain_env

    # Codex sets mcp_servers.cognitrix.tool_timeout_sec in new/resumed build_command and rpc_command.
    codex_argv, _ = _cmd('codex', tools_url=url)
    assert f'mcp_servers.cognitrix.tool_timeout_sec={h.TURN_TIMEOUT}' in codex_argv
    codex_resumed, _ = _cmd('codex', tools_url=url, resume='th-1')
    assert f'mcp_servers.cognitrix.tool_timeout_sec={h.TURN_TIMEOUT}' in codex_resumed
    codex_plain, _ = _cmd('codex')
    assert not any('tool_timeout_sec' in arg for arg in codex_plain)
    codex_resumed_plain, _ = _cmd('codex', resume='th-1')
    assert not any('tool_timeout_sec' in arg for arg in codex_resumed_plain)

    codex_rpc, _, _ = h.rpc_command('codex', 'codex', model='', effort='', cwd='/w', tools_url=url, extra_dirs=())
    assert f'mcp_servers.cognitrix.tool_timeout_sec={h.TURN_TIMEOUT}' in codex_rpc
    codex_rpc_plain, _, _ = h.rpc_command(
        'codex', 'codex', model='', effort='', cwd='/w', tools_url=None, extra_dirs=(),
    )
    assert not any('tool_timeout_sec' in arg for arg in codex_rpc_plain)

    # OpenCode sets mcp.cognitrix.timeout in ms only when tools_url is configured.
    _, opencode_env = _cmd('opencode', tools_url=url)
    assert json.loads(opencode_env['OPENCODE_CONFIG_CONTENT'])['mcp']['cognitrix']['timeout'] == h.TURN_TIMEOUT * 1000
    _, opencode_plain_env = _cmd('opencode')
    assert 'mcp' not in json.loads(opencode_plain_env['OPENCODE_CONFIG_CONTENT'])
    _, opencode_rpc_env, _ = h.rpc_command(
        'opencode', 'opencode', model='', effort='', cwd='/w', tools_url=url, extra_dirs=(),
    )
    assert (
        json.loads(opencode_rpc_env['OPENCODE_CONFIG_CONTENT'])['mcp']['cognitrix']['timeout']
        == h.TURN_TIMEOUT * 1000
    )
    _, opencode_rpc_plain_env, _ = h.rpc_command(
        'opencode', 'opencode', model='', effort='', cwd='/w', tools_url=None, extra_dirs=(),
    )
    assert 'mcp' not in json.loads(opencode_rpc_plain_env['OPENCODE_CONFIG_CONTENT'])
