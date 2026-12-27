"""Harness startup retry (wake-from-sleep resilience) and harness-to-API backup fallback."""
from __future__ import annotations

import asyncio
import json
import os
import stat
import sys
import textwrap
from pathlib import Path
from types import SimpleNamespace

import pytest

from cognitrix import app_settings
from cognitrix.common.folders import WRITE, Folder
from cognitrix.common.process_security import HostProcessMode
from cognitrix.providers import backup
from cognitrix.providers import harness as h
from cognitrix.providers.base import LLM, LLMManager
from cognitrix.utils.llm_response import LLMResponse


@pytest.fixture
def workdir(tmp_path, monkeypatch):
    from cognitrix.config import settings

    monkeypatch.setattr(settings, 'workdir', tmp_path)
    return tmp_path


@pytest.fixture(autouse=True)
def _clean_backup(monkeypatch):
    backup.reset()
    yield
    backup.reset()
    app_settings.override('COGNITRIX_BACKUP_ON', None)
    app_settings.override('COGNITRIX_BACKUP_MODEL', None)


SCRIPTED_AGY = textwrap.dedent('''\
    import json, os, sys
    lines = [json.loads(line) for line in sys.stdin if line.strip()]
    state_path = os.environ['FAKE_STATE']
    try:
        attempt = int(open(state_path).read().strip())
    except OSError:
        attempt = 0
    attempt += 1
    with open(state_path, 'w') as fh:
        fh.write(str(attempt))

    def out(kind, **body):
        print(json.dumps({'event': kind, kind: body}), flush=True)

    mode = os.environ.get('FAKE_MODE', 'ok')
    if mode == 'auth_then_ok' and attempt == 1:
        out('result', conversation_id='', status='ERROR', response='', error='Authentication required')
        sys.exit(1)
    if mode == 'net_twice_then_ok' and attempt <= 2:
        sys.stderr.write('Error: fetch failed (ECONNRESET)\\n')
        sys.exit(1)
    if mode == 'always_auth':
        out('result', conversation_id='', status='ERROR', response='', error='Authentication required')
        sys.exit(1)
    if mode == 'output_then_reset':
        out('step_update', conversation_id='c-out', step_index=1, state='ACTIVE',
            step_type='agent_response', text_delta='Partial answer ')
        out('result', conversation_id='c-out', status='ERROR', response='', error='connection reset by peer')
        sys.exit(1)
    if mode == 'tool_then_auth':
        out('step_update', conversation_id='c-tool', step_index=1, state='DONE',
            step_type='tool', tool_info={'name': 'view_file', 'parameters': {'path': 'a.py'}, 'output': 'ok'})
        out('result', conversation_id='c-tool', status='ERROR', response='', error='Authentication required')
        sys.exit(1)
    if mode == 'quota':
        out('result', conversation_id='', status='ERROR', response='',
            error='You have reached your usage limit. Resets at 2026-12-28T00:00:00Z')
        sys.exit(1)
    if mode == 'bad_model':
        out('result', conversation_id='', status='ERROR', response='',
            error='invalid model selection (--model "bogus"): model bogus is not recognized')
        sys.exit(1)

    print(json.dumps({'event': 'init', 'conversation_id': 'conv-ok',
                      'init': {'cwd': os.getcwd(), 'tools': [], 'permission_mode': 'request-review'}}), flush=True)
    out('step_update', conversation_id='conv-ok', step_index=1, state='ACTIVE',
        step_type='agent_response', text_delta='Recovered!')
    out('result', conversation_id='conv-ok', status='SUCCESS', response='Recovered!', num_turns=1,
        usage={'input_tokens': 10, 'output_tokens': 2, 'thinking_tokens': 0, 'cache_read_tokens': 0,
               'total_tokens': 12})
''')


def _install_scripted_agy(tmp_path: Path, monkeypatch) -> Path:
    script = tmp_path / 'scripted_agy.py'
    script.write_text(SCRIPTED_AGY)
    if os.name == 'nt':
        launcher = tmp_path / 'agy.cmd'
        launcher.write_text(f'@"{sys.executable}" "{script}" %*\n')
    else:
        launcher = tmp_path / 'agy'
        launcher.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n')
        launcher.chmod(launcher.stat().st_mode | stat.S_IEXEC)
    state = tmp_path / 'attempts.txt'
    monkeypatch.setenv('COGNITRIX_ANTIGRAVITY_CLI_PATH', str(launcher))
    monkeypatch.setenv('FAKE_STATE', str(state))
    monkeypatch.setattr(h, 'STARTUP_RETRY_DELAYS', (0.0, 0.0))
    return state


async def _run_harness(llm: LLM, messages: list[dict], folder: Folder, chat: str = 'chat-retry'):
    token = h.turn.set(h.TurnInfo(
        session_id=chat, folders=(folder,), host_process_mode=HostProcessMode.TRUSTED_LOCAL,
    ))
    try:
        chunks, last = [], None
        async for item in h.stream(llm, messages):
            chunks.append(item.current_chunk)
            last = item
        return ''.join(chunks), last
    finally:
        h.turn.reset(token)


# --- Part 2A: Bounded startup retry in harness.py ----------------------------

def test_harness_retries_transient_auth_error_at_startup_and_succeeds(workdir, tmp_path, monkeypatch):
    state = _install_scripted_agy(tmp_path, monkeypatch)
    monkeypatch.setenv('FAKE_MODE', 'auth_then_ok')
    folder = Folder(str(tmp_path), WRITE, 'work', True)
    shown, last = asyncio.run(_run_harness(LLM(provider='antigravity-cli', model=''),
                                           [{'role': 'user', 'content': 'Hi'}], folder))
    assert last.error is None
    assert last.llm_response == 'Recovered!'
    assert shown == 'Recovered!'
    assert int(state.read_text().strip()) == 2


def test_harness_retries_transient_network_errors_up_to_bound(workdir, tmp_path, monkeypatch):
    state = _install_scripted_agy(tmp_path, monkeypatch)
    monkeypatch.setenv('FAKE_MODE', 'net_twice_then_ok')
    folder = Folder(str(tmp_path), WRITE, 'work', True)
    _, last = asyncio.run(_run_harness(LLM(provider='antigravity-cli', model=''),
                                       [{'role': 'user', 'content': 'Hi'}], folder))
    assert last.error is None
    assert last.llm_response == 'Recovered!'
    assert int(state.read_text().strip()) == 3


def test_harness_stops_after_bounded_retries_on_persistent_auth_failure(workdir, tmp_path, monkeypatch):
    state = _install_scripted_agy(tmp_path, monkeypatch)
    monkeypatch.setenv('FAKE_MODE', 'always_auth')
    folder = Folder(str(tmp_path), WRITE, 'work', True)
    _, last = asyncio.run(_run_harness(LLM(provider='antigravity-cli', model=''),
                                       [{'role': 'user', 'content': 'Hi'}], folder))
    assert last.error is not None
    assert 'Authentication required' in last.error
    assert 'run `agy` once and sign in' in last.error
    assert int(state.read_text().strip()) == 3  # 1 initial + 2 retries


def test_harness_does_not_retry_after_output_started(workdir, tmp_path, monkeypatch):
    state = _install_scripted_agy(tmp_path, monkeypatch)
    monkeypatch.setenv('FAKE_MODE', 'output_then_reset')
    folder = Folder(str(tmp_path), WRITE, 'work', True)
    _, last = asyncio.run(_run_harness(LLM(provider='antigravity-cli', model=''),
                                       [{'role': 'user', 'content': 'Hi'}], folder))
    assert last.error is not None
    assert 'connection reset' in last.error
    assert int(state.read_text().strip()) == 1


def test_harness_does_not_retry_after_tool_execution(workdir, tmp_path, monkeypatch):
    state = _install_scripted_agy(tmp_path, monkeypatch)
    monkeypatch.setenv('FAKE_MODE', 'tool_then_auth')
    folder = Folder(str(tmp_path), WRITE, 'work', True)
    _, last = asyncio.run(_run_harness(LLM(provider='antigravity-cli', model=''),
                                       [{'role': 'user', 'content': 'Hi'}], folder))
    assert last.error is not None
    assert 'Authentication required' in last.error
    assert int(state.read_text().strip()) == 1


def test_harness_does_not_retry_quota_or_invalid_model_errors(workdir, tmp_path, monkeypatch):
    state = _install_scripted_agy(tmp_path, monkeypatch)
    folder = Folder(str(tmp_path), WRITE, 'work', True)

    monkeypatch.setenv('FAKE_MODE', 'quota')
    _, last_quota = asyncio.run(_run_harness(LLM(provider='antigravity-cli', model=''),
                                             [{'role': 'user', 'content': 'Hi'}], folder))
    assert last_quota.error is not None
    assert 'out of usage' in last_quota.error.lower()
    assert int(state.read_text().strip()) == 1

    state.unlink()
    monkeypatch.setenv('FAKE_MODE', 'bad_model')
    _, last_bad = asyncio.run(_run_harness(LLM(provider='antigravity-cli', model=''),
                                           [{'role': 'user', 'content': 'Hi'}], folder))
    assert last_bad.error is not None
    assert 'invalid model selection' in last_bad.error
    assert int(state.read_text().strip()) == 1


# --- Part 2B: Harness-to-non-harness backup fallback -------------------------

def test_backup_classifies_harness_auth_usage_and_network_errors():
    agy_auth = (
        'Antigravity CLI failed: Authentication required '
        "Sign in to Antigravity CLI on this computer first (run 'agy' once and sign in)."
    )
    assert backup.failure_reason(agy_auth) == backup.PERMISSION
    assert backup.failure_reason('Claude Code failed: Not logged in. Please run /login') == backup.PERMISSION
    assert backup.failure_reason('Antigravity CLI is out of usage until Sun 10:00.') == backup.CREDIT
    assert backup.failure_reason('Antigravity CLI failed: fetch failed (ECONNRESET)') == backup.DOWN

    # Harness auth errors get a short cooldown (not 30 min) so wake-from-sleep recovers quickly.
    harness_llm = LLM(provider='antigravity-cli', model='gemini-3.1-pro-high')
    backup.mark_down(harness_llm, backup.PERMISSION)
    reason, remaining = backup.cooldown_remaining(harness_llm)
    assert reason == backup.PERMISSION
    assert remaining <= backup.HARNESS_AUTH_COOLDOWN_SECONDS
    assert backup.provider_label('antigravity-cli') == 'Antigravity CLI'


def test_backup_for_harness_picks_non_harness_and_respects_opt_outs(monkeypatch):
    from cognitrix.config import settings

    keys = {'anthropic': 'sk-ant', 'openai': 'sk-oai'}
    monkeypatch.setattr(type(settings), 'has_api_key', lambda self, p: p in keys)
    monkeypatch.setattr(type(settings), 'get_api_key', lambda self, p: keys.get(p, ''))

    primary = LLM(provider='antigravity-cli', model='gemini-3.1-pro-high')

    # Explicit non-harness COGNITRIX_BACKUP_MODEL is chosen.
    app_settings.override('COGNITRIX_BACKUP_MODEL', 'openai:gpt-6.2-sol')
    picked = backup.backup_for(primary)
    assert picked is not None
    assert (picked.provider, picked.model) == ('openai', 'gpt-6.2-sol')

    # Another harness as COGNITRIX_BACKUP_MODEL is skipped; falls through to usable non-harness AUTO_ORDER.
    app_settings.override('COGNITRIX_BACKUP_MODEL', 'claude-code:sonnet')
    picked_auto = backup.backup_for(primary)
    assert picked_auto is not None
    assert not h.is_harness(picked_auto.provider)
    assert picked_auto.provider == 'anthropic'

    # backup_provider='none' disables fallback completely.
    opted_out = LLM(provider='antigravity-cli', model='gemini-3.1-pro-high', backup_provider='none')
    assert backup.backup_for(opted_out) is None

    # COGNITRIX_BACKUP_ON=0 disables fallback completely.
    app_settings.override('COGNITRIX_BACKUP_ON', '0')
    assert backup.backup_for(primary) is None
    app_settings.override('COGNITRIX_BACKUP_ON', None)

    # When no non-harness provider has a key, backup_for returns None.
    keys.clear()
    assert backup.backup_for(primary) is None


@pytest.mark.asyncio
async def test_harness_primary_falls_back_to_api_backup_with_tools_and_clears_turn(monkeypatch):
    from cognitrix.config import settings

    keys = {'anthropic': 'sk-ant'}
    monkeypatch.setattr(type(settings), 'has_api_key', lambda self, p: p in keys)
    monkeypatch.setattr(type(settings), 'get_api_key', lambda self, p: keys.get(p, ''))
    app_settings.override('COGNITRIX_BACKUP_MODEL', 'anthropic:claude-sonnet-5-6')

    seen_calls: list[dict] = []
    agy_err = (
        'Antigravity CLI failed: Authentication required '
        "Sign in to Antigravity CLI on this computer first (run 'agy' once and sign in)."
    )

    async def fake_generate(llm, prompt, stream=False, tools=None, **kwds):
        seen_calls.append({
            'provider': llm.provider,
            'model': llm.model,
            'tools': tools,
            'turn_info': h.turn.get(),
        })
        if llm.provider == 'antigravity-cli':
            reply = LLMResponse(llm_response=agy_err, error=agy_err)
            reply.current_chunk = agy_err
        else:
            reply = LLMResponse(llm_response='Backup answer')
            reply.current_chunk = 'Backup answer'
        if not stream:
            return reply

        async def gen():
            yield reply

        return gen()

    monkeypatch.setattr(LLMManager, 'generate_response', staticmethod(fake_generate))

    sample_tools = [{'type': 'function', 'function': {'name': 'Memory', 'parameters': {'type': 'object'}}}]
    primary = LLM(provider='antigravity-cli', model='gemini-3.1-pro-high')
    backup.show_notice.set(True)
    fallback_seen: list[str] = []
    fb_token = backup.watch_fallback(fallback_seen)
    turn_token = h.turn.set(h.TurnInfo(session_id='s1', folders=(), host_process_mode=HostProcessMode.TRUSTED_LOCAL))
    try:
        chunks = [
            r.current_chunk
            async for r in await primary([{'role': 'user', 'content': 'hello'}], stream=True, tools=sample_tools)
        ]
    finally:
        h.turn.reset(turn_token)
        backup.unwatch_fallback(fb_token)

    assert [c['provider'] for c in seen_calls] == ['antigravity-cli', 'anthropic']
    assert seen_calls[0]['turn_info'] is not None
    # Non-harness API backup receives full API tool definitions and a cleared harness.turn.
    assert seen_calls[1]['tools'] == sample_tools
    assert seen_calls[1]['turn_info'] is None
    assert fallback_seen and fallback_seen[-1] == 'anthropic'
    assert 'Antigravity CLI needs sign-in' in chunks[0]
    assert chunks[-1] == 'Backup answer'


@pytest.mark.asyncio
async def test_session_turn_falls_back_from_harness_to_api_backup_with_tool_calling(monkeypatch, tmp_path):
    """Verify sessions/base.py handles a harness primary falling back mid-turn to an
    API backup that issues native tool calls and then produces a final answer."""
    from cognitrix.config import settings
    from cognitrix.sessions.base import Session

    keys = {'anthropic': 'sk-ant'}
    monkeypatch.setattr(type(settings), 'has_api_key', lambda self, p: p in keys)
    monkeypatch.setattr(type(settings), 'get_api_key', lambda self, p: keys.get(p, ''))
    app_settings.override('COGNITRIX_BACKUP_MODEL', 'anthropic:claude-sonnet-5-6')

    call_log: list[dict] = []
    api_round = 0
    agy_err = (
        'Antigravity CLI failed: Authentication required '
        "Sign in to Antigravity CLI on this computer first (run 'agy' once and sign in)."
    )

    async def fake_generate(llm, prompt, stream=False, tools=None, **kwds):
        nonlocal api_round
        if not stream:
            return LLMResponse(llm_response='Ping test')
        call_log.append({
            'provider': llm.provider,
            'tool_names': [((t.get('function') or {}).get('name') or '') for t in (tools or [])],
            'turn_set': h.turn.get() is not None,
        })
        if llm.provider == 'antigravity-cli':
            err = LLMResponse(llm_response=agy_err, error=agy_err)
            err.current_chunk = agy_err

            async def fail_gen():
                yield err

            return fail_gen()

        api_round += 1
        if api_round == 1:
            tc_resp = LLMResponse(
                llm_response='',
                tool_calls=[{'name': 'echo_tool', 'arguments': {'text': 'ping'}, 'tool_call_id': 'tc-1'}],
            )
            tc_resp.current_chunk = ''

            async def round1_gen():
                yield tc_resp

            return round1_gen()

        final = LLMResponse()
        final.add_chunk('Tool said pong')
        final.current_chunk = 'Tool said pong'

        async def round2_gen():
            yield final

        return round2_gen()

    monkeypatch.setattr(LLMManager, 'generate_response', staticmethod(fake_generate))

    class _FakeTool:
        name = 'echo_tool'
        supported_interfaces = None

        def to_dict_format(self):
            return {
                'type': 'function',
                'function': {
                    'name': 'echo_tool',
                    'description': 'Echo text',
                    'parameters': {'type': 'object', 'properties': {'text': {'type': 'string'}}},
                },
            }

    class _CtxMgr:
        async def build_prompt(self, agent, session):
            msgs = [{'role': 'system', 'content': 'You are helpful.'}]
            for entry in session.chat:
                msgs.append(entry)
            return msgs

    class _FakeAgent:
        id = 'agent-1'
        name = 'Assistant'
        owner_id = 'user-1'
        tools = [_FakeTool()]
        knowledge = []
        sub_agents = []
        automation = {}
        llm = LLM(provider='antigravity-cli', model='gemini-3.1-pro-high')

        def get_context_manager(self):
            return _CtxMgr()

        def process_prompt(self, payload):
            if isinstance(payload, dict) and payload.get('type') == 'tool_calls_result':
                return [
                    {'role': 'tool', 'type': 'text', 'tool_call_id': r['tool_call_id'], 'content': r['data']}
                    for r in payload['result']
                ]
            return {'role': 'user', 'type': 'text', 'content': str(payload)}

        async def call_tools(self, tool_calls, interface='web'):
            return {
                'type': 'tool_calls_result',
                'result': [{
                    'tool_call_id': tc['tool_call_id'],
                    'data': 'pong',
                    'success': True,
                    'outcome': {'status': 'success', 'text': 'pong'},
                } for tc in tool_calls],
            }

    session = Session(agent_id='agent-1', user_id='user-1')
    session.chat = []
    emitted: list[dict] = []

    async def collect_output(item):
        emitted.append(item)

    async def noop_save(*_a, **_kw):
        return None

    async def no_files(*_a, **_kw):
        return []

    monkeypatch.setattr(Session, 'save', noop_save)
    monkeypatch.setattr(Session, '_checkpoint', noop_save)
    monkeypatch.setattr(Session, '_maybe_compact_turn', noop_save)
    monkeypatch.setattr(Session, '_files_made', no_files)

    await session(
        {'message': 'Check ping'},
        _FakeAgent(),
        interface='web',
        stream=True,
        output=collect_output,
        wsquery={'type': 'chat', 'action': 'reply'},
        record_history=True,
        persist_history=False,
    )

    # Round 0 tried antigravity-cli -> fell back to anthropic with tools;
    # Round 1 went directly to anthropic (harness in short cooldown) with no harness.turn set.
    assert [c['provider'] for c in call_log] == ['antigravity-cli', 'anthropic', 'anthropic']
    assert 'echo_tool' in call_log[1]['tool_names'] and call_log[1]['turn_set'] is False
    assert 'echo_tool' in call_log[2]['tool_names'] and call_log[2]['turn_set'] is False
    # Native tool call executed and final answer saved cleanly as an API reply.
    assert any(e.get('type') == 'tool' and e.get('status') == 'completed' for e in emitted)
    reply_saved = [e for e in emitted if e.get('type') == 'reply_saved']
    assert len(reply_saved) == 2
    assert reply_saved[-1]['words'] == 'Tool said pong'
    assert any(m.get('role') == 'assistant' and m.get('content') == 'Tool said pong' for m in session.chat)
