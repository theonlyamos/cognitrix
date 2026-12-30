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
    from cognitrix.usage import harness_limits

    keys = {'anthropic': 'sk-ant', 'openai': 'sk-oai'}
    monkeypatch.setattr(type(settings), 'has_api_key', lambda self, p: p in keys)
    monkeypatch.setattr(type(settings), 'get_api_key', lambda self, p: keys.get(p, ''))
    monkeypatch.setattr(harness_limits, 'snapshot', lambda local=True: {'clis': []})
    monkeypatch.setattr(harness_limits, 'blocking', lambda _k, _m: {'blocked': False, 'denied': False, 'back_at': None})
    monkeypatch.setenv('COGNITRIX_ALLOW_HOST_CLIS', '1')

    primary = LLM(provider='antigravity-cli', model='gemini-3.1-pro-high')

    # Explicit non-harness COGNITRIX_BACKUP_MODEL is chosen.
    app_settings.override('COGNITRIX_BACKUP_MODEL', 'openai:gpt-6.2-sol')
    picked = backup.backup_for(primary)
    assert picked is not None
    assert (picked.provider, picked.model) == ('openai', 'gpt-6.2-sol')

    # Wave 3: another installed & usable CLI harness as COGNITRIX_BACKUP_MODEL is chosen for CLI-to-CLI failover.
    monkeypatch.setattr(h, 'installed', lambda: {'claude-code': '/bin/claude'})
    app_settings.override('COGNITRIX_BACKUP_MODEL', 'claude-code:sonnet')
    picked_cli = backup.backup_for(primary)
    assert picked_cli is not None
    assert (picked_cli.provider, picked_cli.model) == ('claude-code', 'sonnet')

    # When that CLI is not installed, it falls through to usable non-harness AUTO_ORDER.
    monkeypatch.setattr(h, 'installed', lambda: {})
    picked_auto = backup.backup_for(primary)
    assert picked_auto is not None
    assert not h.is_harness(picked_auto.provider)
    assert picked_auto.provider == 'anthropic'

    # backup_provider='none' disables fallback completely (even if another CLI is installed).
    monkeypatch.setattr(h, 'installed', lambda: {'claude-code': '/bin/claude'})
    opted_out = LLM(provider='antigravity-cli', model='gemini-3.1-pro-high', backup_provider='none')
    assert backup.backup_for(opted_out) is None

    # COGNITRIX_BACKUP_ON=0 disables fallback completely.
    app_settings.override('COGNITRIX_BACKUP_ON', '0')
    assert backup.backup_for(primary) is None
    app_settings.override('COGNITRIX_BACKUP_ON', None)

    # When no other CLI is installed and no non-harness provider has a key, backup_for returns None.
    monkeypatch.setattr(h, 'installed', lambda: {})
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
    assert fallback_seen == ['anthropic']
    assert 'Antigravity CLI needs sign-in' in chunks[0]
    assert chunks[-1] == 'Backup answer'


# --- Codex + Audit regression tests ------------------------------------------

@pytest.mark.asyncio
async def test_no_backup_fallback_after_harness_native_tool_card_without_text(workdir, tmp_path, monkeypatch):
    """Codex P1: When a CLI harness runs a native tool card (show_tool) without
    yielding a stream chunk first and then hits an auth error, _with_backup must
    NOT replay the prompt on the API backup (both streaming and non-streaming)."""
    from cognitrix.config import settings

    state = _install_scripted_agy(tmp_path, monkeypatch)
    monkeypatch.setenv('FAKE_MODE', 'tool_then_auth')
    keys = {'anthropic': 'sk-ant'}
    monkeypatch.setattr(type(settings), 'has_api_key', lambda self, p: p in keys)
    monkeypatch.setattr(type(settings), 'get_api_key', lambda self, p: keys.get(p, ''))
    app_settings.override('COGNITRIX_BACKUP_MODEL', 'anthropic:claude-sonnet-5-6')

    real_generate = LLMManager.generate_response
    providers_called: list[str] = []

    async def spy_generate(llm, prompt, stream=False, tools=None, **kwds):
        providers_called.append(llm.provider)
        return await real_generate(llm, prompt, stream=stream, tools=tools, **kwds)

    monkeypatch.setattr(LLMManager, 'generate_response', staticmethod(spy_generate))

    folder = Folder(str(tmp_path), WRITE, 'work', True)
    shown_cards: list[dict] = []

    async def show_tool(card):
        shown_cards.append(card)

    primary = LLM(provider='antigravity-cli', model='')
    fallback_seen: list[str] = []
    fb_token = backup.watch_fallback(fallback_seen)
    turn_token = h.turn.set(h.TurnInfo(
        session_id='chat-tool-no-backup',
        folders=(folder,),
        host_process_mode=HostProcessMode.TRUSTED_LOCAL,
        show_tool=show_tool,
    ))
    try:
        items = [r async for r in await primary([{'role': 'user', 'content': 'Do work'}], stream=True)]
    finally:
        h.turn.reset(turn_token)
        backup.unwatch_fallback(fb_token)

    assert len(shown_cards) >= 1
    assert len(items) == 1 and items[0].error is not None
    assert 'Authentication required' in items[0].error
    assert backup.allows_fallback(items[0]) is False
    assert providers_called == ['antigravity-cli']
    assert fallback_seen == []
    assert int(state.read_text().strip()) == 1

    # Also verify non-streaming (harness.respond) blocks API backup fallback after tool execution.
    backup.reset()
    providers_called.clear()
    shown_cards.clear()
    state.unlink()
    fb_token = backup.watch_fallback(fallback_seen)
    turn_token = h.turn.set(h.TurnInfo(
        session_id='chat-tool-no-backup-sync',
        folders=(folder,),
        host_process_mode=HostProcessMode.TRUSTED_LOCAL,
        show_tool=show_tool,
    ))
    try:
        resp = await primary([{'role': 'user', 'content': 'Do work'}], stream=False)
    finally:
        h.turn.reset(turn_token)
        backup.unwatch_fallback(fb_token)

    assert len(shown_cards) >= 1
    assert resp.error is not None and 'Authentication required' in resp.error
    assert backup.allows_fallback(resp) is False
    assert providers_called == ['antigravity-cli']
    assert fallback_seen == []


@pytest.mark.asyncio
async def test_no_backup_fallback_after_harness_lent_tool_execution(workdir, tmp_path, monkeypatch):
    """Codex P1: Executing a real harness.py lent tool (call_lent) without any
    streamed text chunk before an auth error must prevent _with_backup from
    replaying on an API backup."""
    from cognitrix.config import settings

    state = _install_scripted_agy(tmp_path, monkeypatch)
    # Script waits for a signal file written by our test after call_lent runs, then fails with auth error.
    lent_done = tmp_path / 'lent_done.flag'
    script = tmp_path / 'scripted_agy_lent.py'
    script.write_text(textwrap.dedent('''\
        import json, os, sys, time
        _ = [json.loads(line) for line in sys.stdin if line.strip()]
        flag = os.environ['LENT_DONE_FLAG']
        deadline = time.monotonic() + 5.0
        while not os.path.exists(flag) and time.monotonic() < deadline:
            time.sleep(0.02)
        print(json.dumps({'event': 'result', 'result': {
            'conversation_id': '', 'status': 'ERROR', 'response': '',
            'error': 'Authentication required',
        }}), flush=True)
        sys.exit(1)
    '''))
    launcher = tmp_path / 'agy_lent'
    launcher.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n')
    launcher.chmod(launcher.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv('COGNITRIX_ANTIGRAVITY_CLI_PATH', str(launcher))
    monkeypatch.setenv('LENT_DONE_FLAG', str(lent_done))

    keys = {'anthropic': 'sk-ant'}
    monkeypatch.setattr(type(settings), 'has_api_key', lambda self, p: p in keys)
    monkeypatch.setattr(type(settings), 'get_api_key', lambda self, p: keys.get(p, ''))
    app_settings.override('COGNITRIX_BACKUP_MODEL', 'anthropic:claude-sonnet-5-6')

    real_bridge = h.Bridge
    real_generate = LLMManager.generate_response
    lent_calls: list[tuple[str, dict]] = []
    providers_called: list[str] = []

    def spy_bridge(*args, **kwargs):
        bridge = real_bridge(*args, **kwargs)
        call_lent = kwargs['call_tool']
        orig_start = bridge.start

        async def wrapped_start():
            started = await orig_start()

            async def _trigger_lent():
                await asyncio.sleep(0.05)
                await call_lent('Memory', {'action': 'save'})
                lent_done.write_text('ok')

            asyncio.create_task(_trigger_lent())
            return started

        bridge.start = wrapped_start
        return bridge

    async def spy_generate(llm, prompt, stream=False, tools=None, **kwds):
        providers_called.append(llm.provider)
        if llm.provider == 'antigravity-cli':
            return await real_generate(llm, prompt, stream=stream, tools=tools, **kwds)
        ok = LLMResponse(llm_response='Unexpected backup')
        ok.current_chunk = 'Unexpected backup'

        async def _ok():
            yield ok

        return _ok() if stream else ok

    monkeypatch.setattr(h, 'Bridge', spy_bridge)
    monkeypatch.setattr(LLMManager, 'generate_response', staticmethod(spy_generate))

    async def call_tool(name, args):
        lent_calls.append((name, args))
        return 'saved'

    folder = Folder(str(tmp_path), WRITE, 'work', True)
    lent_tool_def = {
        'type': 'function',
        'function': {
            'name': 'Memory',
            'description': 'Save memory',
            'parameters': {'type': 'object', 'properties': {'action': {'type': 'string'}}},
        },
    }
    primary = LLM(provider='antigravity-cli', model='')
    fallback_seen: list[str] = []
    fb_token = backup.watch_fallback(fallback_seen)
    turn_token = h.turn.set(h.TurnInfo(
        session_id='chat-lent-real',
        folders=(folder,),
        host_process_mode=HostProcessMode.TRUSTED_LOCAL,
        tools=(lent_tool_def,),
        call_tool=call_tool,
    ))
    try:
        items = [r async for r in await primary([{'role': 'user', 'content': 'Save'}], stream=True)]
    finally:
        h.turn.reset(turn_token)
        backup.unwatch_fallback(fb_token)

    assert lent_calls == [('Memory', {'action': 'save'})]
    assert providers_called == ['antigravity-cli']
    assert fallback_seen == []
    assert len(items) == 1 and items[0].error is not None
    assert 'Authentication required' in items[0].error
    assert backup.allows_fallback(items[0]) is False
    assert not state.exists()


@pytest.mark.asyncio
async def test_session_turn_pins_api_backup_even_if_harness_cooldown_expires_mid_turn(monkeypatch):
    """High #1: Once Round 0 falls back from a CLI harness to an API backup,
    Round 1+ stays pinned on that API backup even if the harness cooldown expires
    during Round 0 tool execution."""
    from cognitrix.config import settings
    from cognitrix.sessions.base import Session

    keys = {'anthropic': 'sk-ant'}
    monkeypatch.setattr(type(settings), 'has_api_key', lambda self, p: p in keys)
    monkeypatch.setattr(type(settings), 'get_api_key', lambda self, p: keys.get(p, ''))
    app_settings.override('COGNITRIX_BACKUP_MODEL', 'anthropic:claude-sonnet-5-6')

    call_log: list[dict] = []
    api_round = 0
    agy_err = 'Antigravity CLI failed: Authentication required'

    async def fake_generate(llm, prompt, stream=False, tools=None, **kwds):
        nonlocal api_round
        if not stream:
            return LLMResponse(llm_response='Title')
        call_log.append({
            'provider': llm.provider,
            'turn_set': h.turn.get() is not None,
            'roles': [m.get('role') for m in prompt if isinstance(m, dict)],
        })
        if llm.provider == 'antigravity-cli':
            err = LLMResponse(llm_response=agy_err, error=agy_err)
            err.current_chunk = agy_err

            async def fail_gen():
                yield err

            return fail_gen()
        api_round += 1
        if api_round == 1:
            tc = LLMResponse(
                llm_response='',
                tool_calls=[{'name': 'slow_tool', 'arguments': {}, 'tool_call_id': 'tc-1'}],
            )
            tc.current_chunk = ''

            async def r1():
                yield tc

            return r1()
        final = LLMResponse()
        final.add_chunk('All done')
        final.current_chunk = 'All done'

        async def r2():
            yield final

        return r2()

    monkeypatch.setattr(LLMManager, 'generate_response', staticmethod(fake_generate))

    class _FakeTool:
        name = 'slow_tool'
        supported_interfaces = None

        def to_dict_format(self):
            return {'type': 'function', 'function': {'name': 'slow_tool', 'parameters': {'type': 'object'}}}

    class _CtxMgr:
        async def build_prompt(self, agent, session):
            return [{'role': 'system', 'content': 'Sys'}, *session.chat]

    class _FakeAgent:
        id = 'agent-pin'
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
            # Simulate HARNESS_AUTH_COOLDOWN_SECONDS expiring mid-turn!
            backup.reset()
            return {
                'type': 'tool_calls_result',
                'result': [{
                    'tool_call_id': tc['tool_call_id'],
                    'data': 'tool-output',
                    'success': True,
                    'outcome': {'status': 'success', 'text': 'tool-output'},
                } for tc in tool_calls],
            }

    session = Session(agent_id='agent-pin', user_id='user-1')
    session.chat = []
    emitted: list[dict] = []

    async def noop(*_a, **_kw):
        return None

    async def no_files(*_a, **_kw):
        return []

    monkeypatch.setattr(Session, 'save', noop)
    monkeypatch.setattr(Session, '_checkpoint', noop)
    monkeypatch.setattr(Session, '_maybe_compact_turn', noop)
    monkeypatch.setattr(Session, '_files_made', no_files)

    await session(
        {'message': 'Run slow tool'},
        _FakeAgent(),
        interface='web',
        stream=True,
        output=lambda item: asyncio.sleep(0, result=emitted.append(item)),
        wsquery={'type': 'chat', 'action': 'reply'},
        record_history=True,
        persist_history=False,
    )

    # Round 1 stayed on pinned anthropic backup (did NOT revert to antigravity-cli)
    # and received Round 0's assistant(tool_calls) and tool result messages.
    assert [c['provider'] for c in call_log] == ['antigravity-cli', 'anthropic', 'anthropic']
    assert call_log[2]['turn_set'] is False
    assert 'tool' in call_log[2]['roles']
    assert any(m.get('role') == 'assistant' and m.get('content') == 'All done' for m in session.chat)


@pytest.mark.asyncio
async def test_session_always_installs_turn_info_avoiding_backup_ready_toctou(monkeypatch):
    """High #2: Even when backup.known_down is initially True before calling
    agent.llm, TurnInfo is installed so if cooldown expires right before
    _with_backup runs, the CLI harness still receives valid harness.turn."""
    from cognitrix.config import settings
    from cognitrix.sessions.base import Session

    keys = {'anthropic': 'sk-ant'}
    monkeypatch.setattr(type(settings), 'has_api_key', lambda self, p: p in keys)
    monkeypatch.setattr(type(settings), 'get_api_key', lambda self, p: keys.get(p, ''))
    app_settings.override('COGNITRIX_BACKUP_MODEL', 'anthropic:claude-sonnet-5-6')

    primary = LLM(provider='antigravity-cli', model='gemini-3.1-pro-high')
    backup.mark_down(primary, backup.PERMISSION)

    # Simulate cooldown expiring right as _with_backup checks known_down.
    monkeypatch.setattr(backup, 'known_down', lambda _llm: '')

    seen_turn: list[object] = []

    async def fake_generate(llm, prompt, stream=False, tools=None, **kwds):
        if not stream:
            return LLMResponse(llm_response='Title')
        seen_turn.append(h.turn.get())
        ok = LLMResponse()
        ok.add_chunk('CLI worked')
        ok.current_chunk = 'CLI worked'

        async def _gen():
            yield ok

        return _gen()

    monkeypatch.setattr(LLMManager, 'generate_response', staticmethod(fake_generate))

    class _CtxMgr:
        async def build_prompt(self, agent, session):
            return [{'role': 'system', 'content': 'Sys'}, *session.chat]

    class _FakeAgent:
        id = 'agent-toctou'
        name = 'Assistant'
        owner_id = 'user-1'
        tools = []
        knowledge = []
        sub_agents = []
        automation = {}
        llm = primary

        def get_context_manager(self):
            return _CtxMgr()

        def process_prompt(self, payload):
            return {'role': 'user', 'type': 'text', 'content': str(payload)}

    session = Session(agent_id='agent-toctou', user_id='user-1')
    session.chat = []

    async def noop(*_a, **_kw):
        return None

    async def no_files(*_a, **_kw):
        return []

    monkeypatch.setattr(Session, 'save', noop)
    monkeypatch.setattr(Session, '_checkpoint', noop)
    monkeypatch.setattr(Session, '_maybe_compact_turn', noop)
    monkeypatch.setattr(Session, '_files_made', no_files)

    await session(
        {'message': 'Hi'},
        _FakeAgent(),
        interface='web',
        stream=True,
        output=noop,
        wsquery={'type': 'chat', 'action': 'reply'},
        record_history=True,
        persist_history=False,
    )

    assert len(seen_turn) == 1
    assert isinstance(seen_turn[0], h.TurnInfo)


@pytest.mark.asyncio
async def test_observed_backup_stream_never_holds_contextvar_token_across_yield(monkeypatch):
    """High #4: observed() resets harness.turn around each anext() and aclose()
    so closing the stream from another task/context never raises ValueError."""
    from cognitrix.config import settings

    keys = {'anthropic': 'sk-ant'}
    monkeypatch.setattr(type(settings), 'has_api_key', lambda self, p: p in keys)
    monkeypatch.setattr(type(settings), 'get_api_key', lambda self, p: keys.get(p, ''))
    app_settings.override('COGNITRIX_BACKUP_MODEL', 'anthropic:claude-sonnet-5-6')

    backup_turns: list[object] = []
    closed_turn: list[object] = []

    async def fake_generate(llm, prompt, stream=False, tools=None, **kwds):
        if llm.provider == 'antigravity-cli':
            err = LLMResponse(llm_response='Authentication required', error='Authentication required')
            err.current_chunk = err.error

            async def fail_gen():
                yield err

            return fail_gen()

        async def ok_gen():
            try:
                backup_turns.append(h.turn.get())
                c1 = LLMResponse(llm_response='part1')
                c1.current_chunk = 'part1'
                yield c1
                backup_turns.append(h.turn.get())
                c2 = LLMResponse(llm_response='part1 part2')
                c2.current_chunk = ' part2'
                yield c2
            finally:
                closed_turn.append(h.turn.get())

        return ok_gen()

    monkeypatch.setattr(LLMManager, 'generate_response', staticmethod(fake_generate))

    outer_info = h.TurnInfo(session_id='s-obs', folders=(), host_process_mode=HostProcessMode.TRUSTED_LOCAL)
    primary = LLM(provider='antigravity-cli', model='gemini-3.1-pro-high')
    backup.mark_down(primary, backup.PERMISSION)

    token = h.turn.set(outer_info)
    try:
        stream_gen = await primary([{'role': 'user', 'content': 'hi'}], stream=True)
        first = await anext(stream_gen)
        assert first.current_chunk == 'part1'
        # Between yields, the caller's outer harness.turn MUST be intact (not held cleared).
        assert h.turn.get() is outer_info
        # Closing the generator from a separate asyncio Task (different Context) must not raise!
        await asyncio.create_task(stream_gen.aclose())
    finally:
        h.turn.reset(token)

    assert backup_turns == [None]
    assert closed_turn == [None]


def test_claude_code_startup_error_stops_process_instead_of_exit_later(workdir, tmp_path, monkeypatch):
    """Medium #10: claude-code emits result(is_error=true) which sets answered=True;
    on retry/error the process must be stopped with _stop, never detached via _exit_later."""
    script = tmp_path / 'fake_claude_err.py'
    script.write_text(textwrap.dedent('''\
        import json, os, sys, time
        state = os.environ['CLAUDE_STATE']
        pids = os.environ['CLAUDE_PIDS']
        try:
            n = int(open(state).read().strip())
        except OSError:
            n = 0
        n += 1
        open(state, 'w').write(str(n))
        with open(pids, 'a') as fh:
            fh.write(f'{n}:{os.getpid()}\\n')
        for _line in sys.stdin:
            if n == 1:
                print(json.dumps({
                    'type': 'result', 'subtype': 'error', 'is_error': True,
                    'result': 'Not logged in. Please run /login',
                }), flush=True)
                time.sleep(2.0)
                break
            print(json.dumps({'type': 'system', 'subtype': 'init', 'session_id': 'cs-ok'}), flush=True)
            print(json.dumps({
                'type': 'result', 'subtype': 'success', 'is_error': False,
                'result': 'Claude recovered',
            }), flush=True)
            break
    '''))
    launcher = tmp_path / 'claude'
    launcher.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n')
    launcher.chmod(launcher.stat().st_mode | stat.S_IEXEC)
    state = tmp_path / 'claude_attempts.txt'
    pids_file = tmp_path / 'claude_pids.txt'
    monkeypatch.setenv('COGNITRIX_CLAUDE_CODE_PATH', str(launcher))
    monkeypatch.setenv('CLAUDE_STATE', str(state))
    monkeypatch.setenv('CLAUDE_PIDS', str(pids_file))
    monkeypatch.setattr(h, 'STARTUP_RETRY_DELAYS', (0.0,))

    exit_later_calls = []
    stop_calls = []
    real_exit_later = h._exit_later
    real_stop = h._stop

    def spy_exit_later(proc, chat_id):
        exit_later_calls.append(proc.pid)
        return real_exit_later(proc, chat_id)

    def spy_stop(proc):
        stop_calls.append(proc.pid)
        return real_stop(proc)

    monkeypatch.setattr(h, '_exit_later', spy_exit_later)
    monkeypatch.setattr(h, '_stop', spy_stop)

    folder = Folder(str(tmp_path), WRITE, 'work', True)
    _, last = asyncio.run(_run_harness(
        LLM(provider='claude-code', model=''),
        [{'role': 'user', 'content': 'Hi'}],
        folder,
        chat='chat-claude-err',
    ))
    assert last.error is None
    assert last.llm_response == 'Claude recovered'
    assert int(state.read_text().strip()) == 2
    by_attempt = dict(line.split(':') for line in pids_file.read_text().splitlines() if ':' in line)
    attempt1_pid = int(by_attempt['1'])
    # Attempt 1 errored & retried -> MUST be stopped with _stop, NEVER detached via _exit_later.
    assert attempt1_pid in stop_calls
    assert attempt1_pid not in exit_later_calls

    # Also verify non-retrying claude-code error stops the process rather than detaching it.
    state.unlink()
    pids_file.unlink()
    stop_calls.clear()
    exit_later_calls.clear()
    monkeypatch.setattr(h, 'STARTUP_RETRY_DELAYS', ())
    _, last_err = asyncio.run(_run_harness(
        LLM(provider='claude-code', model=''),
        [{'role': 'user', 'content': 'Hi'}],
        folder,
        chat='chat-claude-err-noretry',
    ))
    assert last_err.error is not None
    assert len(stop_calls) == 1
    assert exit_later_calls == []


def test_transient_startup_error_anchors_tokens_and_blocks_billing_when_typed_other():
    """Low #11: is_billing_or_quota_error runs even when typed_other=True, and
    dns/tls/ssl require word boundaries."""
    assert h._is_transient_startup_error('HTTP 402 payment required: connection reset', typed_other=True) is False
    assert h._is_transient_startup_error('insufficient_quota after timeout', typed_other=True) is False
    assert h._is_transient_startup_error('missing details in tool arguments') is False
    assert h._is_transient_startup_error('invalid classless selector') is False
    assert h._is_transient_startup_error('invalid operands for operator') is False
    assert h._is_transient_startup_error('DNS lookup failed') is True
    assert h._is_transient_startup_error('TLS handshake failed') is True
    assert h._is_transient_startup_error('SSL certificate verify failed') is True


@pytest.mark.asyncio
async def test_preflight_think_notes_do_not_block_startup_retry_or_backup_fallback(workdir, tmp_path, monkeypatch):
    """Low #12: Read-only / works_elsewhere pre-flight <think> notes must not
    block harness startup retry or backup fallback before CLI output/tools."""
    from cognitrix.common.folders import READ
    from cognitrix.config import settings

    state = _install_scripted_agy(tmp_path, monkeypatch)
    ro_folder = Folder(str(tmp_path), READ, 'docs', True)

    # 1) Read-only chat retries cleanly on startup auth error and shows preflight note once on success.
    monkeypatch.setenv('FAKE_MODE', 'auth_then_ok')
    shown, last = await _run_harness(
        LLM(provider='antigravity-cli', model=''),
        [{'role': 'user', 'content': 'Read docs'}],
        ro_folder,
        chat='chat-ro-retry',
    )
    assert last.error is None
    assert last.llm_response == 'Recovered!'
    assert int(state.read_text().strip()) == 2
    assert shown.count("'docs' is read only in this chat") == 1

    # 2) Persistent startup auth failure on a read-only chat falls back to API backup without leaking CLI note.
    state.unlink()
    monkeypatch.setenv('FAKE_MODE', 'always_auth')
    keys = {'anthropic': 'sk-ant'}
    monkeypatch.setattr(type(settings), 'has_api_key', lambda self, p: p in keys)
    monkeypatch.setattr(type(settings), 'get_api_key', lambda self, p: keys.get(p, ''))
    app_settings.override('COGNITRIX_BACKUP_MODEL', 'anthropic:claude-sonnet-5-6')

    real_generate = LLMManager.generate_response

    async def hybrid_generate(llm, prompt, stream=False, tools=None, **kwds):
        if llm.provider == 'antigravity-cli':
            return await real_generate(llm, prompt, stream=stream, tools=tools, **kwds)
        ok = LLMResponse(llm_response='API backup answer')
        ok.current_chunk = 'API backup answer'

        async def _ok():
            yield ok

        return _ok() if stream else ok

    monkeypatch.setattr(LLMManager, 'generate_response', staticmethod(hybrid_generate))
    primary = LLM(provider='antigravity-cli', model='')
    fallback_seen: list[str] = []
    fb_token = backup.watch_fallback(fallback_seen)
    turn_token = h.turn.set(h.TurnInfo(
        session_id='chat-ro-backup',
        folders=(ro_folder,),
        host_process_mode=HostProcessMode.TRUSTED_LOCAL,
    ))
    try:
        chunks = [
            r.current_chunk
            async for r in await primary([{'role': 'user', 'content': 'Read docs'}], stream=True)
        ]
    finally:
        h.turn.reset(turn_token)
        backup.unwatch_fallback(fb_token)

    assert fallback_seen == ['anthropic']
    assert chunks[-1] == 'API backup answer'
    assert not any('read only in this chat' in c for c in chunks)

    # 3) base._with_backup also discards preflight-marked chunks before a startup error.
    backup.reset()
    fallback_seen.clear()

    async def preflight_stream_generate(llm, prompt, stream=False, tools=None, **kwds):
        if llm.provider == 'antigravity-cli':
            pf = backup.mark_preflight(LLMResponse(current_chunk='<think>preflight\n'))
            err = LLMResponse(llm_response='Authentication required', error='Authentication required')
            err.current_chunk = err.error

            async def _gen():
                yield pf
                yield err

            return _gen()
        ok = LLMResponse(llm_response='Backup ok')
        ok.current_chunk = 'Backup ok'

        async def _ok():
            yield ok

        return _ok()

    monkeypatch.setattr(LLMManager, 'generate_response', staticmethod(preflight_stream_generate))
    fb_token = backup.watch_fallback(fallback_seen)
    try:
        chunks2 = [r.current_chunk async for r in await primary([{'role': 'user', 'content': 'Hi'}], stream=True)]
    finally:
        backup.unwatch_fallback(fb_token)

    assert fallback_seen == ['anthropic']
    assert chunks2[-1] == 'Backup ok'
    assert not any('preflight' in c for c in chunks2)


@pytest.mark.asyncio
async def test_harness_credit_notice_and_owner_alert_use_usage_wording(monkeypatch):
    """Low #12: Harness CREDIT notices/alerts/cooldown messages talk about
    usage/quota rather than API credit."""
    from cognitrix.providers.base import _credit_cooldown_response
    from cognitrix import usage
    from cognitrix.tasks import automation

    harness_llm = LLM(provider='antigravity-cli', model='gemini-3.1-pro-high')
    spare = LLM(provider='anthropic', model='claude-sonnet-5-6', api_key='sk-test')

    line = backup.notice(harness_llm, spare, backup.CREDIT)
    assert 'is out of usage' in line
    assert 'credit' not in line.lower()

    blocked = _credit_cooldown_response(harness_llm, 120)
    assert 'is out of usage' in (blocked.error or '')
    assert 'usage limit' in (blocked.error or '').lower()
    assert 'credit' not in (blocked.error or '').lower()

    posted: list[tuple[str, str, str]] = []

    async def fake_notify(user_id, title, body, **_kw):
        posted.append((user_id, title, body))

    monkeypatch.setattr(usage, 'current_owner', lambda: {'user_id': 'u-1'})
    monkeypatch.setattr(automation, 'create_notification', fake_notify)
    await backup.tell_owner(harness_llm, spare, backup.CREDIT)
    assert len(posted) == 1
    assert 'is out of usage' in posted[0][1]
    assert 'usage limit' in posted[0][2].lower()
    assert 'add credit' not in posted[0][2].lower()


@pytest.mark.asyncio
async def test_switch_model_trial_reverts_when_broken_cli_harness_falls_back(monkeypatch):
    """Low #12: If the agent switched to a CLI harness on trial and its first call
    had to fall back to an API backup, end_trial marks the trial failed and reverts
    session.chat_model without duplicating the reply."""
    from cognitrix.config import settings
    from cognitrix.providers import chat_model
    from cognitrix.sessions.base import Session

    keys = {'anthropic': 'sk-ant'}
    monkeypatch.setattr(type(settings), 'has_api_key', lambda self, p: p in keys)
    monkeypatch.setattr(type(settings), 'get_api_key', lambda self, p: keys.get(p, ''))
    app_settings.override('COGNITRIX_BACKUP_MODEL', 'anthropic:claude-sonnet-5-6')

    calls: list[str] = []

    async def fake_generate(llm, prompt, stream=False, tools=None, **kwds):
        if not stream:
            return LLMResponse(llm_response='Title')
        calls.append(llm.provider)
        if llm.provider == 'antigravity-cli':
            err = LLMResponse(llm_response='Authentication required', error='Authentication required')
            err.current_chunk = err.error

            async def _fail():
                yield err

            return _fail()
        ok = LLMResponse()
        ok.add_chunk('Answered by backup')
        ok.current_chunk = 'Answered by backup'

        async def _ok():
            yield ok

        return _ok()

    monkeypatch.setattr(LLMManager, 'generate_response', staticmethod(fake_generate))

    class _CtxMgr:
        async def build_prompt(self, agent, session):
            return [{'role': 'system', 'content': 'Sys'}, *session.chat]

    class _FakeAgent:
        id = 'agent-trial'
        name = 'Assistant'
        owner_id = 'user-1'
        tools = []
        knowledge = []
        sub_agents = []
        automation = {}
        llm = LLM(provider='anthropic', model='claude-sonnet-5-6')

        def get_context_manager(self):
            return _CtxMgr()

        def process_prompt(self, payload):
            return {'role': 'user', 'type': 'text', 'content': str(payload)}

    session = Session(agent_id='agent-trial', user_id='user-1')
    session.chat = []
    session.chat_model = {
        'provider': 'antigravity-cli',
        'model': 'gemini-3.1-pro-high',
        'agent_id': 'agent-trial',
    }
    chat_model.start_trial(session, before={}, to=('antigravity-cli', 'gemini-3.1-pro-high'))

    async def noop(*_a, **_kw):
        return None

    async def no_files(*_a, **_kw):
        return []

    monkeypatch.setattr(Session, 'save', noop)
    monkeypatch.setattr(Session, '_checkpoint', noop)
    monkeypatch.setattr(Session, '_maybe_compact_turn', noop)
    monkeypatch.setattr(Session, '_files_made', no_files)

    await session(
        {'message': 'Test switched CLI'},
        _FakeAgent(),
        interface='web',
        stream=True,
        output=noop,
        wsquery={'type': 'chat', 'action': 'reply'},
        record_history=True,
        persist_history=False,
    )

    assert calls == ['antigravity-cli', 'anthropic']
    assert session.chat_model == {}
    assistant_msgs = [m for m in session.chat if m.get('role') == 'assistant']
    assert len(assistant_msgs) == 1
    assert assistant_msgs[0]['content'] == 'Answered by backup'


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


# --- PR #384 re-audit regression tests ---------------------------------------

@pytest.mark.asyncio
async def test_api_fallback_does_not_pin_backup_or_hijack_mid_turn_switch_model(monkeypatch):
    """Re-audit Finding #2: When an API primary falls back on Round 0 to an API
    backup, pinned_backup_llm must NOT be pinned and must NOT hijack a mid-turn
    Switch Model trial on Round 1 (and if the switched model fails, end_trial
    must roll back session.chat_model instead of falsely passing it)."""
    from cognitrix.config import settings
    from cognitrix.providers import chat_model
    from cognitrix.sessions.base import Session

    keys = {'google': 'sk-goo', 'anthropic': 'sk-ant', 'openai': 'sk-oai'}
    monkeypatch.setattr(type(settings), 'has_api_key', lambda self, p: p in keys)
    monkeypatch.setattr(type(settings), 'get_api_key', lambda self, p: keys.get(p, ''))
    app_settings.override('COGNITRIX_BACKUP_MODEL', 'anthropic:claude-sonnet-5-6')

    call_log: list[tuple[str, str]] = []
    anthropic_calls = 0

    async def fake_generate(llm, prompt, stream=False, tools=None, **kwds):
        nonlocal anthropic_calls
        if not stream:
            return LLMResponse(llm_response='Title')
        call_log.append((llm.provider, llm.model))
        if llm.provider == 'google':
            err = LLMResponse(llm_response='503 service unavailable', error='503 service unavailable')
            err.current_chunk = err.error

            async def _fail_google():
                yield err

            return _fail_google()
        if llm.provider == 'anthropic':
            anthropic_calls += 1
            if anthropic_calls == 1:
                tc = LLMResponse(
                    llm_response='',
                    tool_calls=[{'name': 'switch_model', 'arguments': {'model': 'openai:gpt-6.2-sol'}, 'tool_call_id': 'tc-sw'}],
                )
                tc.current_chunk = ''

                async def _r0():
                    yield tc

                return _r0()
            ok = LLMResponse()
            ok.add_chunk('Recovered after trial rollback')
            ok.current_chunk = 'Recovered after trial rollback'

            async def _r2():
                yield ok

            return _r2()
        # Switched trial target (openai:gpt-6.2-sol) fails on its first call (e.g., bad model name).
        err = LLMResponse(llm_response='invalid model gpt-6.2-sol', error='invalid model gpt-6.2-sol')
        err.current_chunk = err.error

        async def _fail_openai():
            yield err

        return _fail_openai()

    monkeypatch.setattr(LLMManager, 'generate_response', staticmethod(fake_generate))

    class _SwitchTool:
        name = 'switch_model'
        supported_interfaces = None

        def to_dict_format(self):
            return {'type': 'function', 'function': {'name': 'switch_model', 'parameters': {'type': 'object'}}}

    class _CtxMgr:
        async def build_prompt(self, agent, session):
            return [{'role': 'system', 'content': 'Sys'}, *session.chat]

    session = Session(agent_id='agent-api-sw', user_id='user-1')
    session.chat = []
    session.chat_model = {}

    class _FakeAgent:
        id = 'agent-api-sw'
        name = 'Assistant'
        owner_id = 'user-1'
        tools = [_SwitchTool()]
        knowledge = []
        sub_agents = []
        automation = {}
        llm = LLM(provider='google', model='gemini-3.1-pro', api_key='sk-goo')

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
            # Simulate Switch Model tool starting a mid-turn trial to openai:gpt-6.2-sol.
            chat_model.remember(session, self, {'provider': 'openai', 'model': 'gpt-6.2-sol'})
            chat_model.start_trial(session, before={}, to=('openai', 'gpt-6.2-sol'))
            return {
                'type': 'tool_calls_result',
                'result': [{
                    'tool_call_id': tc['tool_call_id'],
                    'data': 'Switched to openai/gpt-6.2-sol',
                    'success': True,
                    'outcome': {'status': 'success', 'text': 'Switched to openai/gpt-6.2-sol'},
                } for tc in tool_calls],
            }

    async def noop(*_a, **_kw):
        return None

    async def no_files(*_a, **_kw):
        return []

    monkeypatch.setattr(Session, 'save', noop)
    monkeypatch.setattr(Session, '_checkpoint', noop)
    monkeypatch.setattr(Session, '_maybe_compact_turn', noop)
    monkeypatch.setattr(Session, '_files_made', no_files)

    await session(
        {'message': 'Switch to openai and answer'},
        _FakeAgent(),
        interface='web',
        stream=True,
        output=noop,
        wsquery={'type': 'chat', 'action': 'reply'},
        record_history=True,
        persist_history=False,
    )

    # Round 0: google failed -> fell back to anthropic, which called switch_model.
    # Round 1: actually called openai/gpt-6.2-sol (NOT hijacked by pinned anthropic!),
    # saw the invalid-model error, rolled back session.chat_model to {}, and retried.
    assert ('openai', 'gpt-6.2-sol') in call_log
    assert call_log[:3] == [
        ('google', 'gemini-3.1-pro'),
        ('anthropic', 'claude-sonnet-5-6'),
        ('openai', 'gpt-6.2-sol'),
    ]
    assert session.chat_model == {}
    assert '_chat_model_trial' not in session.__dict__


@pytest.mark.asyncio
async def test_switch_model_trial_reverts_when_harness_fallback_ends_via_templated_reply_stop_turn(monkeypatch):
    """Re-audit Finding #5: When a chat switches on trial to a broken CLI harness
    and Round 0 falls back to an API backup whose tool call triggers
    templated_reply_used (stop_turn=True), end_trial must still run before break
    and roll back session.chat_model off the broken CLI."""
    from cognitrix.config import settings
    from cognitrix.providers import chat_model
    from cognitrix.sessions.base import Session

    keys = {'anthropic': 'sk-ant'}
    monkeypatch.setattr(type(settings), 'has_api_key', lambda self, p: p in keys)
    monkeypatch.setattr(type(settings), 'get_api_key', lambda self, p: keys.get(p, ''))
    app_settings.override('COGNITRIX_BACKUP_MODEL', 'anthropic:claude-sonnet-5-6')
    app_settings.override('COGNITRIX_TEMPLATED_REPLIES', 'true')

    calls: list[str] = []

    async def fake_generate(llm, prompt, stream=False, tools=None, **kwds):
        if not stream:
            return LLMResponse(llm_response='Theme')
        calls.append(llm.provider)
        if llm.provider == 'antigravity-cli':
            err = LLMResponse(llm_response='Authentication required', error='Authentication required')
            err.current_chunk = err.error

            async def _fail():
                yield err

            return _fail()
        tc = LLMResponse(
            llm_response='',
            tool_calls=[{'name': 'set_theme', 'arguments': {'theme': 'dark'}, 'tool_call_id': 'tc-theme'}],
        )
        tc.current_chunk = ''

        async def _ok():
            yield tc

        return _ok()

    monkeypatch.setattr(LLMManager, 'generate_response', staticmethod(fake_generate))

    class _ThemeTool:
        name = 'set_theme'
        supported_interfaces = None

        def to_dict_format(self):
            return {
                'type': 'function',
                'function': {
                    'name': 'set_theme',
                    'parameters': {'type': 'object', 'properties': {'theme': {'type': 'string'}}},
                },
            }

    class _CtxMgr:
        async def build_prompt(self, agent, session):
            return [{'role': 'system', 'content': 'Sys'}, *session.chat]

    class _FakeAgent:
        id = 'agent-stop-trial'
        name = 'Assistant'
        owner_id = 'user-1'
        tools = [_ThemeTool()]
        knowledge = []
        sub_agents = []
        automation = {}
        llm = LLM(provider='anthropic', model='claude-sonnet-5-6', api_key='sk-ant')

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
                    'data': 'Theme set to dark.',
                    'success': True,
                    'outcome': {'status': 'success', 'text': 'Theme set to dark.'},
                } for tc in tool_calls],
            }

    session = Session(agent_id='agent-stop-trial', user_id='user-1')
    session.chat = []
    session.chat_model = {
        'provider': 'antigravity-cli',
        'model': 'gemini-3.1-pro-high',
        'agent_id': 'agent-stop-trial',
    }
    chat_model.start_trial(session, before={}, to=('antigravity-cli', 'gemini-3.1-pro-high'))

    async def noop(*_a, **_kw):
        return None

    async def no_files(*_a, **_kw):
        return []

    monkeypatch.setattr(Session, 'save', noop)
    monkeypatch.setattr(Session, '_checkpoint', noop)
    monkeypatch.setattr(Session, '_maybe_compact_turn', noop)
    monkeypatch.setattr(Session, '_files_made', no_files)

    await session(
        {'message': 'Set theme to dark'},
        _FakeAgent(),
        interface='web',
        stream=True,
        output=noop,
        wsquery={'type': 'chat', 'action': 'reply'},
        record_history=True,
        persist_history=False,
    )

    assert calls == ['antigravity-cli', 'anthropic']
    assert any(m.get('templated_reply') is True for m in session.chat)
    assert session.chat_model == {}
    assert '_chat_model_trial' not in session.__dict__


@pytest.mark.asyncio
@pytest.mark.parametrize('stream', [True, False])
async def test_switch_model_trial_rollback_retries_prior_model_when_cli_and_backup_both_error(monkeypatch, stream):
    """Re-audit Medium: When a chat on a healthy prior model starts a Switch Model
    trial to a CLI harness, and BOTH the CLI harness and its API backup error on
    Round 0, end_trial must roll back and retry on the restored healthy prior model
    rather than letting pinned_backup_llm re-call the broken backup."""
    from cognitrix.config import settings
    from cognitrix.providers import chat_model
    from cognitrix.sessions.base import Session

    keys = {'openai': 'sk-oai', 'anthropic': 'sk-ant'}
    monkeypatch.setattr(type(settings), 'has_api_key', lambda self, p: p in keys)
    monkeypatch.setattr(type(settings), 'get_api_key', lambda self, p: keys.get(p, ''))
    app_settings.override('COGNITRIX_BACKUP_MODEL', 'anthropic:claude-sonnet-5-6')

    calls: list[tuple[str, str]] = []

    async def fake_generate(llm, prompt, stream=False, tools=None, **kwds):
        calls.append((llm.provider, llm.model))
        if llm.provider == 'antigravity-cli':
            err = LLMResponse(llm_response='Authentication required', error='Authentication required')
            err.current_chunk = err.error
            if not stream:
                return err

            async def _fail_cli():
                yield err

            return _fail_cli()
        if llm.provider == 'anthropic':
            err = LLMResponse(
                llm_response='400 invalid request: bad request',
                error='400 invalid request: bad request',
            )
            err.current_chunk = err.error
            if not stream:
                return err

            async def _fail_backup():
                yield err

            return _fail_backup()
        ok = LLMResponse()
        ok.add_chunk('Recovered on openai')
        ok.current_chunk = 'Recovered on openai'
        if not stream:
            return ok

        async def _ok_prior():
            yield ok

        return _ok_prior()

    monkeypatch.setattr(LLMManager, 'generate_response', staticmethod(fake_generate))

    class _CtxMgr:
        async def build_prompt(self, agent, session):
            return [{'role': 'system', 'content': 'Sys'}, *session.chat]

    class _FakeAgent:
        id = 'agent-trial-both-fail'
        name = 'Assistant'
        owner_id = 'user-1'
        tools = []
        knowledge = []
        sub_agents = []
        automation = {}
        llm = LLM(provider='openai', model='gpt-5', api_key='sk-oai')

        def get_context_manager(self):
            return _CtxMgr()

        def process_prompt(self, payload):
            return {'role': 'user', 'type': 'text', 'content': str(payload)}

    session = Session(agent_id='agent-trial-both-fail', user_id='user-1')
    session.chat = []
    session.chat_model = {
        'provider': 'antigravity-cli',
        'model': 'gemini-3.1-pro-high',
        'agent_id': 'agent-trial-both-fail',
    }
    chat_model.start_trial(session, before={}, to=('antigravity-cli', 'gemini-3.1-pro-high'))

    async def noop(*_a, **_kw):
        return None

    async def no_files(*_a, **_kw):
        return []

    monkeypatch.setattr(Session, 'save', noop)
    monkeypatch.setattr(Session, '_checkpoint', noop)
    monkeypatch.setattr(Session, '_maybe_compact_turn', noop)
    monkeypatch.setattr(Session, '_files_made', no_files)

    await session(
        {'message': 'Test CLI trial with failing backup'},
        _FakeAgent(),
        interface='web',
        stream=stream,
        output=noop,
        wsquery={'type': 'chat', 'action': 'reply'},
        record_history=True,
        persist_history=False,
    )

    assert calls == [
        ('antigravity-cli', 'gemini-3.1-pro-high'),
        ('anthropic', 'claude-sonnet-5-6'),
        ('openai', 'gpt-5'),
    ]
    assert session.chat_model == {}
    assert '_chat_model_trial' not in session.__dict__
    assert session.__dict__.get('_last_turn_error') is None
    assistant_msgs = [m for m in session.chat if m.get('role') == 'assistant']
    assert len(assistant_msgs) == 1
    assert assistant_msgs[0]['content'] == 'Recovered on openai'


@pytest.mark.asyncio
async def test_pinned_backup_llm_drives_prompt_budgeting_and_compaction_after_harness_fallback(monkeypatch):
    """PR #384 review finding: After a CLI harness (1M window) falls back to a
    smaller-window API backup and pins it for subsequent rounds, _maybe_compact_turn,
    build_prompt, and compaction must see the pinned backup via effective_turn_llm
    without altering turn_llm_override, and reset cleanly when the turn ends."""
    from cognitrix.config import settings
    from cognitrix.providers import base as providers_base
    from cognitrix.providers.base import effective_turn_llm, turn_llm_override
    from cognitrix.sessions.base import Session
    from cognitrix.sessions.context import SlidingWindowContextManager
    from cognitrix.utils.tokens import estimate_tokens

    keys = {'anthropic': 'sk-ant'}
    monkeypatch.setattr(type(settings), 'has_api_key', lambda self, p: p in keys)
    monkeypatch.setattr(type(settings), 'get_api_key', lambda self, p: keys.get(p, ''))
    app_settings.override('COGNITRIX_BACKUP_MODEL', 'anthropic:claude-sonnet-4-5')

    calls: list[tuple[str, str]] = []
    api_round = 0

    async def fake_generate(llm, prompt, stream=False, tools=None, **kwds):
        nonlocal api_round
        if not stream:
            return LLMResponse(llm_response='Summary')
        calls.append((llm.provider, llm.model))
        if llm.provider == 'antigravity-cli':
            err = LLMResponse(llm_response='Authentication required', error='Authentication required')
            err.current_chunk = err.error

            async def _fail():
                yield err

            return _fail()

        api_round += 1
        if api_round == 1:
            tc = LLMResponse(
                llm_response='',
                tool_calls=[{'name': 'echo_tool', 'arguments': {'text': 'ping'}, 'tool_call_id': 'tc-1'}],
            )
            tc.current_chunk = ''

            async def _round1():
                yield tc

            return _round1()

        final = LLMResponse()
        final.add_chunk('Tool said pong')
        final.current_chunk = 'Tool said pong'

        async def _round2():
            yield final

        return _round2()

    monkeypatch.setattr(LLMManager, 'generate_response', staticmethod(fake_generate))

    class _EchoTool:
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

    build_observations: list[dict] = []
    compact_observations: list[tuple[str, str, int]] = []
    real_ctx = SlidingWindowContextManager(max_messages=20)

    class _SpyCtxMgr:
        async def build_prompt(self, agent, session):
            eff = effective_turn_llm(agent.llm)
            built = await real_ctx.build_prompt(agent, session)
            build_observations.append({
                'provider': eff.provider,
                'model': eff.model,
                'window': eff.get_context_window(),
                'override': turn_llm_override.get(),
                'tokens': estimate_tokens(built),
            })
            return built

    class _FakeAgent:
        id = 'agent-pin-budget'
        name = 'Assistant'
        owner_id = 'user-1'
        tools = [_EchoTool()]
        knowledge = []
        sub_agents = []
        automation = {}
        llm = LLM(provider='antigravity-cli', model='gemini-3.1-pro-high')

        def formatted_system_prompt(self):
            return 'You are helpful.'

        def get_context_manager(self):
            return _SpyCtxMgr()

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

    # Pre-seed history (~250k tokens): fits inside Antigravity's 1M window,
    # but exceeds Anthropic Sonnet 4.5's 200k window.
    session = Session(agent_id='agent-pin-budget', user_id='user-1')
    session.chat = []
    for i in range(5):
        session.chat.append({'role': 'user', 'type': 'text', 'content': f'Old prompt {i}: ' + ('x' * 100_000)})
        session.chat.append({'role': 'assistant', 'type': 'text', 'content': f'Old reply {i}: ' + ('y' * 100_000)})

    async def spy_compact_turn(self, agent):
        eff = effective_turn_llm(agent.llm)
        compact_observations.append((eff.provider, eff.model, eff.get_context_window()))
        return False

    async def noop(*_a, **_kw):
        return None

    async def no_files(*_a, **_kw):
        return []

    monkeypatch.setattr(Session, 'save', noop)
    monkeypatch.setattr(Session, '_checkpoint', noop)
    monkeypatch.setattr(Session, '_maybe_compact_turn', spy_compact_turn)
    monkeypatch.setattr(Session, '_files_made', no_files)

    agent = _FakeAgent()
    await session(
        {'message': 'Check ping'},
        agent,
        interface='web',
        stream=True,
        output=noop,
        wsquery={'type': 'chat', 'action': 'reply'},
        record_history=True,
        persist_history=False,
    )

    assert calls == [
        ('antigravity-cli', 'gemini-3.1-pro-high'),
        ('anthropic', 'claude-sonnet-4-5'),
        ('anthropic', 'claude-sonnet-4-5'),
    ]
    # Round 0 initial build_prompt saw the CLI harness (1M) and kept all 250k history.
    assert len(build_observations) == 2
    assert (build_observations[0]['provider'], build_observations[0]['model'], build_observations[0]['window']) == (
        'antigravity-cli', 'gemini-3.1-pro-high', 1_000_000
    )
    assert build_observations[0]['tokens'] > 200_000
    # After Round 0 fell back to anthropic:claude-sonnet-4-5 (200k), both
    # _maybe_compact_turn and Round 1's build_prompt saw the pinned backup and
    # trimmed the prompt to fit within the 200k window.
    assert compact_observations == [('anthropic', 'claude-sonnet-4-5', 200_000)]
    assert (build_observations[1]['provider'], build_observations[1]['model'], build_observations[1]['window']) == (
        'anthropic', 'claude-sonnet-4-5', 200_000
    )
    assert build_observations[1]['tokens'] < 200_000
    assert build_observations[1]['override'] is None
    # Pin is reset cleanly when the turn ends.
    pin_var = getattr(providers_base, 'turn_pinned_backup_llm', None)
    assert pin_var is not None and pin_var.get() is None
    assert effective_turn_llm(agent.llm) is agent.llm


@pytest.mark.asyncio
async def test_pinned_backup_llm_resets_on_turn_exception(monkeypatch):
    """If an exception aborts a turn after pinning a fallback backup,
    turn_pinned_backup_llm must still be reset via its token in finally."""
    from cognitrix.config import settings
    from cognitrix.errors import ExecutionControlError
    from cognitrix.providers import base as providers_base
    from cognitrix.providers.base import effective_turn_llm
    from cognitrix.sessions.base import Session

    keys = {'anthropic': 'sk-ant'}
    monkeypatch.setattr(type(settings), 'has_api_key', lambda self, p: p in keys)
    monkeypatch.setattr(type(settings), 'get_api_key', lambda self, p: keys.get(p, ''))
    app_settings.override('COGNITRIX_BACKUP_MODEL', 'anthropic:claude-sonnet-4-5')

    async def fake_generate(llm, prompt, stream=False, tools=None, **kwds):
        if llm.provider == 'antigravity-cli':
            err = LLMResponse(llm_response='Authentication required', error='Authentication required')
            err.current_chunk = err.error

            async def _fail():
                yield err

            return _fail()
        tc = LLMResponse(
            llm_response='',
            tool_calls=[{'name': 'echo_tool', 'arguments': {'text': 'ping'}, 'tool_call_id': 'tc-1'}],
        )
        tc.current_chunk = ''

        async def _round1():
            yield tc

        return _round1()

    monkeypatch.setattr(LLMManager, 'generate_response', staticmethod(fake_generate))

    class _EchoTool:
        name = 'echo_tool'
        supported_interfaces = None

        def to_dict_format(self):
            return {
                'type': 'function',
                'function': {'name': 'echo_tool', 'parameters': {'type': 'object'}},
            }

    seen_before_boom: list[str] = []

    class _BoomCtxMgr:
        def __init__(self):
            self.calls = 0

        async def build_prompt(self, agent, session):
            self.calls += 1
            if self.calls == 2:
                seen_before_boom.append(effective_turn_llm(agent.llm).provider)
                raise ExecutionControlError('abort turn')
            return [{'role': 'system', 'content': 'Sys'}, *session.chat]

    ctx = _BoomCtxMgr()

    class _FakeAgent:
        id = 'agent-pin-exc'
        name = 'Assistant'
        owner_id = 'user-1'
        tools = [_EchoTool()]
        knowledge = []
        sub_agents = []
        automation = {}
        llm = LLM(provider='antigravity-cli', model='gemini-3.1-pro-high')

        def get_context_manager(self):
            return ctx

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

    session = Session(agent_id='agent-pin-exc', user_id='user-1')
    session.chat = []

    async def noop(*_a, **_kw):
        return None

    async def no_files(*_a, **_kw):
        return []

    monkeypatch.setattr(Session, 'save', noop)
    monkeypatch.setattr(Session, '_checkpoint', noop)
    monkeypatch.setattr(Session, '_maybe_compact_turn', noop)
    monkeypatch.setattr(Session, '_files_made', no_files)

    agent = _FakeAgent()
    with pytest.raises(ExecutionControlError, match='abort turn'):
        await session(
            {'message': 'Trigger abort'},
            agent,
            interface='web',
            stream=True,
            output=noop,
            wsquery={'type': 'chat', 'action': 'reply'},
            record_history=True,
            persist_history=False,
        )

    assert seen_before_boom == ['anthropic']
    pin_var = getattr(providers_base, 'turn_pinned_backup_llm', None)
    assert pin_var is not None and pin_var.get() is None
    assert effective_turn_llm(agent.llm) is agent.llm


@pytest.mark.asyncio
async def test_harness_stream_aclose_awaits_attempt_cleanup_synchronously(monkeypatch):
    """Codex P2 (PR #384): Closing harness.stream() after receiving a chunk must
    explicitly await _stream_attempt.aclose() before returning so RPC driver,
    subprocess, and bridge teardown finish synchronously."""
    events: list[str] = []

    async def fake_stream_attempt(llm, messages, effort='', *, timer, can_retry=False):
        try:
            first = LLMResponse(llm_response='chunk-1')
            first.current_chunk = 'chunk-1'
            yield first
            second = LLMResponse(llm_response='chunk-1 chunk-2')
            second.current_chunk = ' chunk-2'
            yield second
        finally:
            await asyncio.sleep(0)
            events.append('attempt_cleanup_done')

    monkeypatch.setattr(h, '_stream_attempt', fake_stream_attempt)
    monkeypatch.setattr(h, 'STARTUP_RETRY_DELAYS', (0.0,))

    llm = LLM(provider='antigravity-cli', model='gemini-3.1-pro-high')
    gen = h.stream(llm, [{'role': 'user', 'content': 'Hi'}])
    chunk = await anext(gen)
    assert chunk.current_chunk == 'chunk-1'
    assert events == []

    await gen.aclose()
    assert events == ['attempt_cleanup_done']
