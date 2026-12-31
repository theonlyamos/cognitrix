"""Comprehensive unit & security tests for Cognitrix Harness-Only Wave 1.

Covers:
- Wave 1A: ``complete_headless`` across all 5 harnesses, ``STRICT_TOOL_FREE_HARNESSES``,
  empty temp dir isolation, image staging & cleanup, ``_text(..., staging_images=True)``,
  ``HeadlessHarnessLLM`` contract & 1-shot JSON repair, ``HARNESS_FAST_MODELS`` /
  ``HARNESS_FLAGSHIP_MODELS``, ``side.background_llm`` & ``background_cli_target``.
- Wave 1B: Single-user auto-allow policy (Decision 2B), ``host_clis_allowed()``,
  guest/public-link ``DENY``, cache invalidation, ``tasks/authority.py`` local-owner
  restoration vs untrusted triggers, opt-in ``APIKey.allow_host_clis`` + SQLite
  migration, ``openai_compat`` & ``agents`` HTTP 502/503 structured failure detection,
  and ``LLMRuntimeSnapshot`` + ``main_assistant`` preservation of ``harness_mode``,
  ``reasoning_effort``, and ``fast_mode``.
"""
from __future__ import annotations

import base64
import json
import os
import sqlite3
import stat
import sys
import textwrap
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from cognitrix import app_settings
from cognitrix.common.process_security import HostProcessMode
from cognitrix.providers import harness, harness_summary, side
from cognitrix.providers.base import LLM
from cognitrix.tools import utils as tool_utils
from cognitrix.utils.llm_response import LLMResponse

posix_only = pytest.mark.skipif(os.name == 'nt', reason='uses a POSIX script as a fake CLI')

# Minimal valid 1x1 PNG bytes for multimodal staging tests.
_PNG_1X1 = base64.b64decode(
    'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII='
)
_PNG_DATA_URI = 'data:image/png;base64,' + base64.b64encode(_PNG_1X1).decode('ascii')


def _make_fake_cli(tmp_path: Path, name: str, script_body: str) -> str:
    path = tmp_path / name
    path.write_text(f'#!{sys.executable}\n{textwrap.dedent(script_body)}', encoding='utf-8')
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return str(path)


def _no_api_keys(monkeypatch) -> None:
    from cognitrix.config import settings

    monkeypatch.setattr(type(settings), 'get_api_key', lambda self, _p: '')


# =============================================================================
# Wave 1A: build_headless_command & STRICT_TOOL_FREE_HARNESSES
# =============================================================================

def test_strict_tool_free_and_headless_harness_sets():
    assert harness.STRICT_TOOL_FREE_HARNESSES == frozenset({'claude-code', 'opencode'})
    assert harness.HEADLESS_HARNESSES == frozenset({
        'claude-code', 'codex', 'copilot-cli', 'opencode', 'antigravity-cli',
    })
    assert harness.STRICT_TOOL_FREE_HARNESSES == harness_summary.STRICT_TOOL_FREE_HARNESSES


def test_build_headless_command_all_five_harnesses():
    # 1. Claude Code (text + stream-json image input)
    argv, env = harness.build_headless_command(
        'claude-code', '/bin/claude', model='claude-haiku-5-5', cwd='/tmp/e', stream_input=True,
    )
    assert argv[:2] == ['/bin/claude', '-p']
    assert argv[argv.index('--tools') + 1] == ''
    assert '--strict-mcp-config' in argv
    assert argv[argv.index('--setting-sources') + 1] == ''
    assert '--no-session-persistence' in argv
    assert '--disable-slash-commands' in argv
    assert argv[argv.index('--input-format') + 1] == 'stream-json'
    assert argv[argv.index('--model') + 1] == 'claude-haiku-5-5'
    assert env == {}

    # 2. OpenCode
    argv, env = harness.build_headless_command(
        'opencode', '/bin/opencode', model='anthropic/claude-haiku-5-5',
        cwd='/tmp/e', image_paths=['/tmp/e/a.png'],
    )
    assert argv == [
        '/bin/opencode', 'run', '--format', 'json', '--pure', '--dir', '/tmp/e',
        '-m', 'anthropic/claude-haiku-5-5', '-f', '/tmp/e/a.png',
    ]
    cfg = json.loads(env['OPENCODE_CONFIG_CONTENT'])
    assert cfg['permission']['*'] == 'deny'
    assert cfg['permission']['bash'] == 'deny'
    assert cfg['mcp'] == {}

    # 3. Codex
    argv, env = harness.build_headless_command(
        'codex', '/bin/codex', model='gpt-5.4-mini', cwd='/tmp/e', image_paths=['/tmp/e/a.png'],
    )
    assert argv[:2] == ['/bin/codex', 'exec']
    assert '--json' in argv
    assert '--ephemeral' in argv
    assert '--ignore-user-config' in argv
    assert '--ignore-rules' in argv
    assert argv[argv.index('--sandbox') + 1] == 'read-only'
    assert argv[argv.index('-C') + 1] == '/tmp/e'
    assert argv[argv.index('-m') + 1] == 'gpt-5.4-mini'
    assert argv[argv.index('-i') + 1] == '/tmp/e/a.png'
    assert argv[-1] == '-'
    assert env == {}

    # 4. Copilot CLI
    argv, env = harness.build_headless_command(
        'copilot-cli', '/bin/copilot', model='gpt-5.4-mini', cwd='/tmp/e', image_paths=['/tmp/e/a.png'],
    )
    assert argv[0] == '/bin/copilot'
    assert '--disable-builtin-mcps' in argv
    assert '--no-custom-instructions' in argv
    assert '--disallow-temp-dir' in argv
    assert '--allow-all' not in argv and '--allow-all-tools' not in argv
    assert argv[argv.index('--mode') + 1] == 'plan'
    assert argv[argv.index('-C') + 1] == '/tmp/e'
    assert argv[argv.index('--attachment') + 1] == '/tmp/e/a.png'
    assert env == {}

    # 5. Antigravity CLI
    argv, env = harness.build_headless_command(
        'antigravity-cli', '/bin/agy', model='gemini-3.8-flash-medium', cwd='/tmp/e',
    )
    assert argv[:5] == ['/bin/agy', '--input-format', 'stream-json', '--output-format', 'stream-json']
    assert argv[argv.index('--mode') + 1] == 'plan'
    assert '--disable-slash-commands' in argv
    assert '--sandbox' in argv
    assert '--add-dir' not in argv
    assert argv[argv.index('--model') + 1] == 'gemini-3.8-flash-medium'
    assert env == {}


def test_harness_text_respects_staging_images_flag():
    content = [
        {'type': 'text', 'text': 'Describe this screenshot'},
        {'type': 'image_url', 'image_url': {'url': _PNG_DATA_URI}},
    ]
    assert '[an image]' in harness._text(content)
    assert harness._text(content, staging_images=True) == 'Describe this screenshot'
    assert '[an image]' not in harness._text(content, staging_images=True)


# =============================================================================
# Wave 1A: complete_headless across all 5 harnesses + image staging + cleanup
# =============================================================================

@posix_only
@pytest.mark.asyncio
@pytest.mark.parametrize(
    'provider,model,events,expected_text',
    [
        (
            'claude-code',
            'claude-haiku-5-5',
            [
                {'type': 'system', 'subtype': 'init', 'session_id': 's1', 'model': 'claude-haiku-5-5'},
                {'type': 'result', 'subtype': 'success', 'result': 'claude headless ok', 'usage': {'input_tokens': 10, 'output_tokens': 5}},
            ],
            'claude headless ok',
        ),
        (
            'codex',
            'gpt-5.4-mini',
            [
                {'type': 'thread.started', 'thread_id': 't1'},
                {'type': 'item.completed', 'item': {'id': 'm1', 'type': 'agent_message', 'text': 'codex headless ok'}},
                {'type': 'turn.completed', 'usage': {'input_tokens': 12, 'output_tokens': 4}},
            ],
            'codex headless ok',
        ),
        (
            'copilot-cli',
            'gpt-5.4-mini',
            [
                {'type': 'session.start', 'data': {'sessionId': 'c1'}},
                {'type': 'assistant.message_delta', 'data': {'deltaContent': 'copilot '}},
                {'type': 'assistant.message_delta', 'data': {'deltaContent': 'headless ok'}},
                {'type': 'assistant.usage', 'data': {'inputTokens': 8, 'outputTokens': 3, 'model': 'gpt-5.4-mini'}},
            ],
            'copilot headless ok',
        ),
        (
            'opencode',
            'anthropic/claude-haiku-5-5',
            [
                {'type': 'text', 'sessionID': 'o1', 'part': {'text': 'opencode headless ok'}},
                {'type': 'step_finish', 'sessionID': 'o1', 'part': {'tokens': {'input': 9, 'output': 4, 'reasoning': 0, 'cache': {'read': 0, 'write': 0}}}},
            ],
            'opencode headless ok',
        ),
        (
            'antigravity-cli',
            'gemini-3.8-flash-medium',
            [
                {'event': 'step_update', 'step_update': {'step_type': 'agent_response', 'text_delta': 'agy headless ok'}},
                {'event': 'result', 'result': {'conversation_id': 'a1', 'status': 'SUCCESS', 'response': 'agy headless ok', 'usage': {'input_tokens': 11, 'output_tokens': 5}}},
            ],
            'agy headless ok',
        ),
    ],
)
async def test_complete_headless_all_five_harnesses_and_cleanup(
    tmp_path, monkeypatch, provider, model, events, expected_text,
):
    monkeypatch.setattr('cognitrix.tools.utils.signed_in_host_process_mode', lambda: HostProcessMode.TRUSTED_LOCAL)
    capture = tmp_path / f'cap-{provider}.json'
    fake_bin = _make_fake_cli(
        tmp_path,
        f'fake-{provider}',
        f"""
        import json, os, sys
        raw = sys.stdin.read()
        with open({str(capture)!r}, 'w', encoding='utf-8') as fh:
            json.dump({{
                'cwd': os.getcwd(),
                'cwd_entries': os.listdir(os.getcwd()),
                'argv': sys.argv,
                'stdin': raw,
            }}, fh)
        for ev in {events!r}:
            print(json.dumps(ev), flush=True)
        """,
    )
    monkeypatch.setattr(harness, 'find_program', lambda k: fake_bin if k == provider else None)

    resp = await harness.complete_headless(
        provider, model, 'Hello world', system='Be concise.', json_mode=True, max_chars=500,
    )
    assert resp.error is None
    assert resp.llm_response == expected_text
    assert resp.finish_reason == 'stop'

    info = json.loads(capture.read_text(encoding='utf-8'))
    # Fresh empty temp dir was used and removed in finally.
    assert info['cwd_entries'] == []
    assert not Path(info['cwd']).exists()
    assert 'Be concise.' in info['stdin']
    assert 'valid JSON' in info['stdin']
    assert 'Hello world' in info['stdin']


@posix_only
@pytest.mark.asyncio
async def test_complete_headless_strict_tool_free_blocks_non_strict_without_spawning(monkeypatch):
    monkeypatch.setattr('cognitrix.tools.utils.signed_in_host_process_mode', lambda: HostProcessMode.TRUSTED_LOCAL)
    monkeypatch.setattr(harness, 'find_program', lambda k: f'/fake/{k}')

    def fail_spawn(*_a, **_kw):
        raise AssertionError('Must not spawn non-strict harness when strict_tool_free=True')

    monkeypatch.setattr(harness, '_spawn', fail_spawn)

    for key in ('codex', 'copilot-cli', 'antigravity-cli'):
        resp = await harness.complete_headless(key, 'm', 'hi', strict_tool_free=True)
        assert resp.error and 'tool-free' in resp.error.lower()
        assert resp.llm_response == ''


@posix_only
@pytest.mark.asyncio
async def test_complete_headless_stages_images_inside_tmp_dir_and_cleans_up(tmp_path, monkeypatch):
    monkeypatch.setattr('cognitrix.tools.utils.signed_in_host_process_mode', lambda: HostProcessMode.TRUSTED_LOCAL)
    disk_img = tmp_path / 'sample.png'
    disk_img.write_bytes(_PNG_1X1)

    # 1. Codex: receives -i <staged_path_inside_tmp_dir> for path, bytes, data URI, image_url dict.
    cap_codex = tmp_path / 'cap-codex-img.json'
    fake_codex = _make_fake_cli(
        tmp_path,
        'fake-codex-img',
        f"""
        import json, os, sys
        raw = sys.stdin.read()
        with open({str(cap_codex)!r}, 'w', encoding='utf-8') as fh:
            json.dump({{
                'cwd': os.getcwd(),
                'files': sorted(os.listdir(os.getcwd())),
                'argv': sys.argv,
                'stdin': raw,
            }}, fh)
        print(json.dumps({{'type': 'item.completed', 'item': {{'id': '1', 'type': 'agent_message', 'text': 'saw 4 images'}}}}), flush=True)
        """,
    )
    monkeypatch.setattr(harness, 'find_program', lambda k: fake_codex if k == 'codex' else None)

    resp = await harness.complete_headless(
        'codex',
        'gpt-5.4-mini',
        [
            {
                'role': 'user',
                'content': [
                    {'type': 'text', 'text': 'Inspect all images'},
                    {'type': 'image_url', 'image_url': {'url': _PNG_DATA_URI}},
                ],
            }
        ],
        images=[disk_img, _PNG_1X1, _PNG_DATA_URI],
    )
    assert resp.error is None and resp.llm_response == 'saw 4 images'
    info = json.loads(cap_codex.read_text(encoding='utf-8'))
    assert '[an image]' not in info['stdin']
    assert 'Inspect all images' in info['stdin']
    assert len(info['files']) == 4
    # Every -i path lives inside the empty temp dir, and the temp dir is cleaned up after return.
    img_flags = [info['argv'][i + 1] for i, tok in enumerate(info['argv']) if tok == '-i']
    assert len(img_flags) == 4
    assert all(p.startswith(info['cwd']) for p in img_flags)
    assert not Path(info['cwd']).exists()

    # 2. Claude Code: receives inline base64 image block in stream-json stdin.
    cap_claude = tmp_path / 'cap-claude-img.json'
    fake_claude = _make_fake_cli(
        tmp_path,
        'fake-claude-img',
        f"""
        import json, os, sys
        raw = sys.stdin.read()
        with open({str(cap_claude)!r}, 'w', encoding='utf-8') as fh:
            json.dump({{'cwd': os.getcwd(), 'argv': sys.argv, 'stdin': raw}}, fh)
        print(json.dumps({{'type': 'result', 'subtype': 'success', 'result': 'claude saw image'}}), flush=True)
        """,
    )
    monkeypatch.setattr(harness, 'find_program', lambda k: fake_claude if k == 'claude-code' else None)
    resp_c = await harness.complete_headless('claude-code', 'claude-haiku-5-5', 'What is this?', images=[_PNG_1X1])
    assert resp_c.error is None and resp_c.llm_response == 'claude saw image'
    info_c = json.loads(cap_claude.read_text(encoding='utf-8'))
    assert '--input-format' in info_c['argv']
    payload = json.loads(info_c['stdin'])
    blocks = payload['message']['content']
    assert any(b.get('type') == 'image' and b['source']['media_type'] == 'image/png' for b in blocks)
    assert not Path(info_c['cwd']).exists()

    # 3. Antigravity CLI: receives staged temp-path reference inside tmp_dir in prompt text.
    cap_agy = tmp_path / 'cap-agy-img.json'
    fake_agy = _make_fake_cli(
        tmp_path,
        'fake-agy-img',
        f"""
        import json, os, sys
        raw = sys.stdin.read()
        with open({str(cap_agy)!r}, 'w', encoding='utf-8') as fh:
            json.dump({{'cwd': os.getcwd(), 'files': os.listdir(os.getcwd()), 'stdin': raw}}, fh)
        print(json.dumps({{'event': 'result', 'result': {{'status': 'SUCCESS', 'response': 'agy saw ref'}}}}), flush=True)
        """,
    )
    monkeypatch.setattr(harness, 'find_program', lambda k: fake_agy if k == 'antigravity-cli' else None)
    resp_a = await harness.complete_headless('antigravity-cli', 'gemini-3.8-flash-medium', 'Look', images=[_PNG_1X1])
    assert resp_a.error is None and resp_a.llm_response == 'agy saw ref'
    info_a = json.loads(cap_agy.read_text(encoding='utf-8'))
    assert len(info_a['files']) == 1
    assert info_a['cwd'] in info_a['stdin']
    assert not Path(info_a['cwd']).exists()


@posix_only
@pytest.mark.asyncio
async def test_complete_headless_enforces_max_chars(tmp_path, monkeypatch):
    monkeypatch.setattr('cognitrix.tools.utils.signed_in_host_process_mode', lambda: HostProcessMode.TRUSTED_LOCAL)
    fake_bin = _make_fake_cli(
        tmp_path,
        'fake-long',
        """
        import json, sys
        _ = sys.stdin.read()
        print(json.dumps({'type': 'result', 'subtype': 'success', 'result': 'A' * 500}), flush=True)
        """,
    )
    monkeypatch.setattr(harness, 'find_program', lambda k: fake_bin if k == 'claude-code' else None)
    resp = await harness.complete_headless('claude-code', 'claude-haiku-5-5', 'long', max_chars=40)
    assert resp.error is None
    assert len(resp.llm_response) == 40


# =============================================================================
# Wave 1A: HeadlessHarnessLLM contract, JSON fence stripping & 1-shot repair
# =============================================================================

@pytest.mark.asyncio
async def test_headless_harness_llm_contract_and_json_repair(monkeypatch):
    calls: list[dict] = []

    async def fake_complete(provider, model, prompt, **kw):
        calls.append({'provider': provider, 'model': model, 'prompt': prompt, **kw})
        idx = len(calls)
        if idx == 1:
            # Valid JSON wrapped in markdown fences -> stripped and accepted in 1 call.
            return LLMResponse(chunks=['```json\n{"ok": true, "score": 9}\n```'], finish_reason='stop')
        if idx == 2:
            # Broken JSON -> triggers 1 repair retry.
            return LLMResponse(chunks=['{"ok": true, broken'], finish_reason='stop')
        if idx == 3:
            # Repaired valid JSON!
            return LLMResponse(chunks=['```json\n{"ok": true, "repaired": 1}\n```'], finish_reason='stop')
        # Persistent broken JSON -> max 1 repair retry, then error.
        return LLMResponse(chunks=['still not json'], finish_reason='stop')

    monkeypatch.setattr(harness, 'complete_headless', fake_complete)

    llm = side.HeadlessHarnessLLM('claude-code', 'claude-haiku-5-5', tier='fast', strict_tool_free=True)
    assert llm.is_headless_harness is True
    assert llm.supports_tool_use is False
    assert llm.provider == 'claude-code'
    assert llm.model == 'claude-haiku-5-5'
    cloned = llm.model_copy(update={'model': 'claude-sonnet-5-6'})
    assert cloned.model == 'claude-sonnet-5-6' and llm.model == 'claude-haiku-5-5'

    # 1. Fence-wrapped valid JSON succeeds without retry.
    r1 = await llm(
        [
            {'role': 'system', 'content': 'Judge concisely.'},
            {'role': 'user', 'content': [
                {'type': 'text', 'text': 'Rate this'},
                {'type': 'image_url', 'image_url': {'url': _PNG_DATA_URI}},
            ]},
        ],
        stream=False,
        response_format={'type': 'json_object'},
    )
    assert r1.error is None
    assert json.loads(r1.llm_response) == {'ok': True, 'score': 9}
    assert len(calls) == 1
    assert calls[0]['images'] and len(calls[0]['images']) == 1
    assert '[an image]' not in calls[0]['prompt']
    assert calls[0]['strict_tool_free'] is True

    # 2. Invalid JSON -> 1 repair retry succeeds.
    r2 = await llm.generate_response(
        [{'role': 'user', 'content': 'Return JSON'}],
        response_format={'type': 'json_schema', 'json_schema': {'schema': {'type': 'object'}}},
    )
    assert r2.error is None
    assert json.loads(r2.llm_response) == {'ok': True, 'repaired': 1}
    assert len(calls) == 3

    # 3. Persistent invalid JSON -> at most 1 repair retry (2 calls), returns error.
    r3 = await llm([{'role': 'user', 'content': 'Return JSON'}], response_format={'type': 'json_object'})
    assert r3.error and 'Invalid JSON' in r3.error
    assert len(calls) == 5  # calls 4 and 5 only (initial + 1 repair)

    # 4. Streaming interface yields single LLMResponse with current_chunk populated.
    stream_it = await llm([{'role': 'user', 'content': 'hi'}], stream=True)
    chunks = [item async for item in stream_it]
    assert len(chunks) == 1
    assert chunks[0].current_chunk == chunks[0].llm_response


# =============================================================================
# Wave 1A: side.background_llm tier routing, resolution order & CLI fallback
# =============================================================================

def test_background_llm_resolution_order_tiers_and_strict_tool_free(monkeypatch):
    from cognitrix.usage import harness_limits

    _no_api_keys(monkeypatch)
    monkeypatch.setattr('cognitrix.tools.utils.signed_in_host_process_mode', lambda: HostProcessMode.TRUSTED_LOCAL)
    monkeypatch.setattr(harness_limits, 'snapshot', lambda local=True: {'clis': []})
    monkeypatch.setattr(harness_limits, 'blocking', lambda _k, _m: {'blocked': False, 'denied': False, 'back_at': None})
    monkeypatch.setattr(side, '_cached_live_models', lambda _p: [])

    # All 5 CLIs installed, zero API keys.
    monkeypatch.setattr(harness, 'find_program', lambda k: f'/fake/{k}')

    # Fast tier on Codex source -> HeadlessHarnessLLM on codex fast model.
    codex_src = LLM(provider='codex', model='gpt-6.3-astra')
    fast_bg, why = side.background_llm(codex_src, tier='fast')
    assert why == '' and isinstance(fast_bg, side.HeadlessHarnessLLM)
    assert fast_bg.provider == 'codex'
    assert fast_bg.model == side.HARNESS_FAST_MODELS['codex'][0]
    assert fast_bg.tier == 'fast'

    # Flagship tier on Codex source -> preserves flagship source model.
    flag_bg, why = side.background_llm(codex_src, tier='flagship')
    assert why == '' and isinstance(flag_bg, side.HeadlessHarnessLLM)
    assert flag_bg.provider == 'codex'
    assert flag_bg.model == 'gpt-6.3-astra'
    assert flag_bg.tier == 'flagship'

    # strict_tool_free=True skips codex and picks a strict tool-free harness (claude-code).
    strict_bg, why = side.background_llm(codex_src, tier='flagship', strict_tool_free=True)
    assert why == '' and isinstance(strict_bg, side.HeadlessHarnessLLM)
    assert strict_bg.provider in harness.STRICT_TOOL_FREE_HARNESSES
    assert strict_bg.strict_tool_free is True
    assert strict_bg.model == side.HARNESS_FLAGSHIP_MODELS[strict_bg.provider][0]

    # Signed-out claude-code is skipped in favor of opencode under strict_tool_free=True.
    monkeypatch.setattr(
        harness_limits,
        'snapshot',
        lambda local=True: {'clis': [{'key': 'claude-code', 'error': 'not logged in', 'error_at': '2026-12-30T00:00:00Z'}]},
    )
    strict_bg2, why2 = side.background_llm(codex_src, tier='fast', strict_tool_free=True)
    assert why2 == '' and strict_bg2.provider == 'opencode'

    # Explicit preferred CLI wins even when an API key exists!
    from cognitrix.config import settings
    monkeypatch.setattr(type(settings), 'get_api_key', lambda self, p: 'sk-test' if p == 'anthropic' else '')
    monkeypatch.setattr(harness_limits, 'snapshot', lambda local=True: {'clis': []})
    pref_cli, why_p = side.background_llm(codex_src, preferred=('opencode', 'anthropic/claude-haiku-5-5'))
    assert why_p == '' and isinstance(pref_cli, side.HeadlessHarnessLLM)
    assert (pref_cli.provider, pref_cli.model) == ('opencode', 'anthropic/claude-haiku-5-5')

    # Configured API provider wins over CLI fallback when no explicit CLI preference is given.
    api_bg, why_api = side.background_llm(codex_src, tier='fast')
    assert why_api == '' and not getattr(api_bg, 'is_headless_harness', False)
    assert api_bg.provider == 'anthropic'

    # HostProcessMode.DENY blocks CLI fallback completely with zero API keys.
    _no_api_keys(monkeypatch)
    monkeypatch.setattr('cognitrix.tools.utils.signed_in_host_process_mode', lambda: HostProcessMode.DENY)
    denied_bg, denied_why = side.background_llm(codex_src)
    assert denied_bg is None and denied_why

    # background_cli_target with strict_tool_free=False allows codex and applies tier.
    monkeypatch.setattr('cognitrix.tools.utils.signed_in_host_process_mode', lambda: HostProcessMode.TRUSTED_LOCAL)
    target_fast, why_tf = side.background_cli_target(codex_src, strict_tool_free=False, tier='fast')
    assert why_tf == '' and target_fast.provider == 'codex'
    assert target_fast.model == side.HARNESS_FAST_MODELS['codex'][0]


def test_harness_model_for_tier_flagship_upgrades_fast_source_when_live_empty(monkeypatch):
    monkeypatch.setattr(side, '_cached_live_models', lambda _p: [])

    # Fast source model must upgrade to flagship preferred[0], not stay on the fast model.
    assert side.harness_model_for_tier('claude-code', 'flagship', source_model='claude-haiku-4-5') == (
        side.HARNESS_FLAGSHIP_MODELS['claude-code'][0]
    )
    assert side.harness_model_for_tier('codex', 'flagship', source_model='gpt-5.4-mini') == (
        side.HARNESS_FLAGSHIP_MODELS['codex'][0]
    )
    # Non-fast source model is still preserved for flagship tier.
    assert side.harness_model_for_tier('claude-code', 'flagship', source_model='claude-opus-5-6') == 'claude-opus-5-6'


def test_harness_model_for_tier_flagship_upgrades_declared_fast_models(monkeypatch):
    # Empty live cache: declared codex fast models without hint substrings must upgrade.
    monkeypatch.setattr(side, '_cached_live_models', lambda _p: [])
    for fast_src in ('gpt-6.1-terra', 'gpt-5.5', 'GPT-6.1-TERRA', 'GPT-5.5'):
        assert side.harness_model_for_tier('codex', 'flagship', source_model=fast_src) == (
            side.HARNESS_FLAGSHIP_MODELS['codex'][0]
        )

    # Populated live cache containing the fast source model + preferred flagship: picks flagship.
    monkeypatch.setattr(side, '_cached_live_models', lambda _p: ['gpt-6.1-terra', 'gpt-5.5', 'gpt-6.2-sol'])
    for fast_src in ('gpt-6.1-terra', 'gpt-5.5', 'GPT-6.1-TERRA'):
        assert side.harness_model_for_tier('codex', 'flagship', source_model=fast_src) == 'gpt-6.2-sol'

    # Populated live cache with no preferred flagship entry: fallback scan skips declared fast models.
    monkeypatch.setattr(side, '_cached_live_models', lambda _p: ['gpt-6.1-terra', 'gpt-5.5', 'gpt-6.9-custom'])
    assert side.harness_model_for_tier('codex', 'flagship', source_model='gpt-6.1-terra') == 'gpt-6.9-custom'
    assert side.harness_model_for_tier('codex', 'flagship', source_model='gpt-5.5') == 'gpt-6.9-custom'

    # copilot-cli 'auto' upgrades to explicit flagship when available and falls back to 'auto' only if alone.
    monkeypatch.setattr(side, '_cached_live_models', lambda _p: [])
    assert side.harness_model_for_tier('copilot-cli', 'flagship', source_model='auto') == (
        side.HARNESS_FLAGSHIP_MODELS['copilot-cli'][0]
    )
    monkeypatch.setattr(side, '_cached_live_models', lambda _p: ['auto', 'gpt-6.2-sol'])
    assert side.harness_model_for_tier('copilot-cli', 'flagship', source_model='auto') == 'gpt-6.2-sol'
    monkeypatch.setattr(side, '_cached_live_models', lambda _p: ['auto'])
    assert side.harness_model_for_tier('copilot-cli', 'flagship', source_model='auto') == 'auto'


# =============================================================================
# Wave 1B: Authority policy (Decision 2B), cache invalidation & guest DENY
# =============================================================================

@pytest.mark.sqlite_only
@pytest.mark.asyncio
async def test_signed_in_host_process_mode_decision_2b_edge_cases(tmp_path, monkeypatch):
    from odbms import DBMS

    from cognitrix.models import User
    from cognitrix.safety.permissions import guest_run

    db_file = str(tmp_path / 'policy.db')
    await DBMS.initialize_async('sqlite', database=db_file)
    await User.create_table_async()

    monkeypatch.delenv('COGNITRIX_DESKTOP', raising=False)
    monkeypatch.delenv('COGNITRIX_ALLOW_HOST_CLIS', raising=False)
    monkeypatch.delenv('COGNITRIX_ALLOW_SIGNUP', raising=False)
    app_settings.override('COGNITRIX_ALLOW_SIGNUP', None)
    app_settings.override('COGNITRIX_ALLOW_HOST_CLIS', None)
    tool_utils.invalidate_host_cli_policy_cache()

    # 1. 0 users + signup unset (open for first account) -> DENY.
    assert tool_utils.signed_in_host_process_mode() is HostProcessMode.DENY
    assert tool_utils.host_clis_allowed() is False

    # 2. 0 users + signup explicitly disabled -> TRUSTED_LOCAL.
    app_settings.override('COGNITRIX_ALLOW_SIGNUP', 'false')
    assert tool_utils.signed_in_host_process_mode() is HostProcessMode.TRUSTED_LOCAL
    assert tool_utils.host_clis_allowed() is True
    app_settings.override('COGNITRIX_ALLOW_SIGNUP', None)

    # 3. 1 user + signup unset (auto-closed after first user) -> TRUSTED_LOCAL.
    u1 = User(name='Owner', email='owner@example.com', password='hash')
    await u1.save()
    tool_utils.invalidate_host_cli_policy_cache()
    assert tool_utils.signed_in_host_process_mode() is HostProcessMode.TRUSTED_LOCAL
    assert tool_utils.host_clis_allowed() is True

    # 4. 1 user + open signup -> DENY.
    app_settings.override('COGNITRIX_ALLOW_SIGNUP', 'true')
    assert tool_utils.signed_in_host_process_mode() is HostProcessMode.DENY
    app_settings.override('COGNITRIX_ALLOW_SIGNUP', None)

    # 5. 2 users (multi-user) + closed signup -> DENY.
    u2 = User(name='Member', email='member@example.com', password='hash')
    await u2.save()
    tool_utils.invalidate_host_cli_policy_cache()
    assert tool_utils.signed_in_host_process_mode() is HostProcessMode.DENY

    # 6. Explicit opt-in COGNITRIX_ALLOW_HOST_CLIS=1 -> TRUSTED_LOCAL even with 2 users.
    for truthy in ('1', 'true', 'yes', 'on'):
        monkeypatch.setenv('COGNITRIX_ALLOW_HOST_CLIS', truthy)
        assert tool_utils.signed_in_host_process_mode() is HostProcessMode.TRUSTED_LOCAL
    monkeypatch.delenv('COGNITRIX_ALLOW_HOST_CLIS', raising=False)

    # 7. Explicit kill-switch COGNITRIX_ALLOW_HOST_CLIS=0 overrides COGNITRIX_DESKTOP=1.
    monkeypatch.setenv('COGNITRIX_DESKTOP', '1')
    assert tool_utils.signed_in_host_process_mode() is HostProcessMode.TRUSTED_LOCAL
    for falsy in ('0', 'false', 'no', 'off'):
        monkeypatch.setenv('COGNITRIX_ALLOW_HOST_CLIS', falsy)
        assert tool_utils.signed_in_host_process_mode() is HostProcessMode.DENY
    monkeypatch.delenv('COGNITRIX_ALLOW_HOST_CLIS', raising=False)

    # 8. Guest / public link context ALWAYS stays DENY even on Desktop.
    tok = guest_run.set(True)
    try:
        assert tool_utils.signed_in_host_process_mode() is HostProcessMode.DENY
        assert tool_utils.host_clis_allowed() is False
    finally:
        guest_run.reset(tok)

    # 9. Fail-closed on DB error / missing DB.
    monkeypatch.delenv('COGNITRIX_DESKTOP', raising=False)
    monkeypatch.setattr(tool_utils, '_active_sqlite_db_path', lambda: '')
    tool_utils.invalidate_host_cli_policy_cache()
    assert tool_utils.signed_in_host_process_mode() is HostProcessMode.DENY


# =============================================================================
# Wave 1B: tasks/authority.py local-owner system/scheduler + API key scope
# =============================================================================

@pytest.mark.asyncio
async def test_task_authority_restores_trusted_local_for_local_owner_and_denies_untrusted(tmp_path, monkeypatch):
    from odbms import DBMS

    from cognitrix.models import User
    from cognitrix.models.api_key import APIKey, hash_secret
    from cognitrix.tasks.authority import reconstruct_tool_context

    db_file = str(tmp_path / 'auth.db')
    await DBMS.initialize_async('sqlite', database=db_file)
    await User.create_table_async()
    await APIKey.create_table_async()

    owner = User(name='Owner', email='owner@example.com', password='hash')
    await owner.save()
    disabled = User(name='Off', email='off@example.com', password='hash', disabled=True)
    await disabled.save()

    monkeypatch.setattr('cognitrix.tools.utils.signed_in_host_process_mode', lambda: HostProcessMode.TRUSTED_LOCAL)

    task_owned = SimpleNamespace(id='t1', owner_id=str(owner.id))
    for kind in ('system', 'scheduler'):
        local_run = SimpleNamespace(
            id='r1', task_id='t1', authority_kind=kind, authority_id=None,
            requested_by=str(owner.id), trigger_kind='schedule', trigger_event_id=None,
            acl_agent_ids=['a1'], acl_team_id=None,
        )
        ctx = await reconstruct_tool_context(local_run, task_owned)
        assert ctx.host_process_mode is HostProcessMode.TRUSTED_LOCAL
        assert ctx.scopes == frozenset()

        # Webhook / remote / event trigger MUST remain DENY.
        for bad_trigger in ('webhook', 'remote', 'external', 'public'):
            bad_run = SimpleNamespace(**{**local_run.__dict__, 'trigger_kind': bad_trigger})
            assert (await reconstruct_tool_context(bad_run, task_owned)).host_process_mode is HostProcessMode.DENY
        event_run = SimpleNamespace(**{**local_run.__dict__, 'trigger_event_id': 'evt-1'})
        assert (await reconstruct_tool_context(event_run, task_owned)).host_process_mode is HostProcessMode.DENY

        # Foreign principal MUST remain DENY.
        foreign_run = SimpleNamespace(**{**local_run.__dict__, 'requested_by': 'peer:dev1:u1'})
        assert (await reconstruct_tool_context(foreign_run, SimpleNamespace(id='t1', owner_id=None))).host_process_mode is HostProcessMode.DENY

        # Disabled owner MUST remain DENY.
        dis_task = SimpleNamespace(id='t1', owner_id=str(disabled.id))
        dis_run = SimpleNamespace(**{**local_run.__dict__, 'requested_by': str(disabled.id)})
        assert (await reconstruct_tool_context(dis_run, dis_task)).host_process_mode is HostProcessMode.DENY

        # Unowned task/run MUST remain DENY.
        unowned_run = SimpleNamespace(**{**local_run.__dict__, 'requested_by': None})
        assert (await reconstruct_tool_context(unowned_run, SimpleNamespace(id='t1', owner_id=None))).host_process_mode is HostProcessMode.DENY

    # On DENY host, even local-owner scheduler run stays DENY.
    monkeypatch.setattr('cognitrix.tools.utils.signed_in_host_process_mode', lambda: HostProcessMode.DENY)
    local_run = SimpleNamespace(
        id='r1', task_id='t1', authority_kind='scheduler', authority_id=None,
        requested_by=str(owner.id), trigger_kind='schedule', trigger_event_id=None,
        acl_agent_ids=['a1'], acl_team_id=None,
    )
    assert (await reconstruct_tool_context(local_run, task_owned)).host_process_mode is HostProcessMode.DENY

    # API key task run respects allow_host_clis + host mode.
    key_off = APIKey(
        name='k-off', user_id=str(owner.id), key_hash=hash_secret('ctx_off'),
        prefix='ctx_off', scopes=['run'], allow_host_clis=False,
    )
    await key_off.save()
    key_on = APIKey(
        name='k-on', user_id=str(owner.id), key_hash=hash_secret('ctx_on'),
        prefix='ctx_on', scopes=['run'], allow_host_clis=True,
    )
    await key_on.save()

    run_key_off = SimpleNamespace(
        id='rk1', task_id='t1', authority_kind='api_key', authority_id=str(key_off.id),
        requested_by=str(owner.id), acl_version=1, acl_agent_ids=[], acl_team_id=None,
    )
    run_key_on = SimpleNamespace(
        id='rk2', task_id='t1', authority_kind='api_key', authority_id=str(key_on.id),
        requested_by=str(owner.id), acl_version=1, acl_agent_ids=[], acl_team_id=None,
    )
    # Host DENY -> even allow_host_clis=True stays DENY.
    assert (await reconstruct_tool_context(run_key_on, task_owned)).host_process_mode is HostProcessMode.DENY
    # Host TRUSTED_LOCAL -> off stays DENY, on gets TRUSTED_LOCAL.
    monkeypatch.setattr('cognitrix.tools.utils.signed_in_host_process_mode', lambda: HostProcessMode.TRUSTED_LOCAL)
    assert (await reconstruct_tool_context(run_key_off, task_owned)).host_process_mode is HostProcessMode.DENY
    assert (await reconstruct_tool_context(run_key_on, task_owned)).host_process_mode is HostProcessMode.TRUSTED_LOCAL


# =============================================================================
# Wave 1B: API key allow_host_clis migration + AuthContext.tool_execution_context
# =============================================================================

@pytest.mark.sqlite_only
@pytest.mark.asyncio
async def test_api_key_allow_host_clis_sqlite_migration_and_auth_context(tmp_path, monkeypatch):
    from odbms import DBMS

    from cognitrix.api.routes import api_keys as api_keys_routes
    from cognitrix.common.security import AuthContext
    from cognitrix.models.api_key import APIKey, hash_secret

    db_file = str(tmp_path / 'legacy_keys.db')
    # Create a legacy api_keys table WITHOUT allow_host_clis column.
    conn = sqlite3.connect(db_file)
    conn.execute(
        """
        CREATE TABLE api_keys (
            id TEXT PRIMARY KEY,
            created_at TEXT,
            updated_at TEXT,
            name TEXT,
            user_id TEXT,
            key_hash TEXT,
            prefix TEXT,
            scopes TEXT,
            allowed_agents TEXT,
            allowed_teams TEXT,
            webhook_secret TEXT,
            rate_limit INTEGER,
            expires_at TEXT,
            last_used_at TEXT,
            revoked INTEGER
        )
        """
    )
    conn.execute(
        "INSERT INTO api_keys (id, name, user_id, key_hash, prefix, scopes, allowed_agents, allowed_teams, webhook_secret, revoked) "
        "VALUES ('legacy-1', 'old', 'u1', ?, 'ctx_old', '[\"chat\"]', '[]', '[]', 'wh', 0)",
        (hash_secret('ctx_legacy_secret'),),
    )
    conn.commit()
    conn.close()

    await DBMS.initialize_async('sqlite', database=db_file)
    await APIKey.create_table_async()

    legacy = await APIKey.get('legacy-1')
    assert legacy is not None and legacy.allow_host_clis is False

    # Create opt-in key through route handler.
    jwt_ctx = AuthContext(user=SimpleNamespace(id='u1'))
    created = await api_keys_routes.create_key(
        api_keys_routes.CreateKeyRequest(name='cli-key', scopes=['chat'], allow_host_clis=True),
        jwt_ctx,
    )
    assert created['allow_host_clis'] is True
    loaded = await APIKey.get(created['id'])
    assert loaded is not None and loaded.allow_host_clis is True

    # AuthContext.tool_execution_context() enforcement.
    ctx_legacy = AuthContext(user=SimpleNamespace(id='u1'), api_key=legacy)
    ctx_opt_in = AuthContext(user=SimpleNamespace(id='u1'), api_key=loaded)

    monkeypatch.setattr('cognitrix.tools.utils.signed_in_host_process_mode', lambda: HostProcessMode.TRUSTED_LOCAL)
    assert ctx_legacy.tool_execution_context().host_process_mode is HostProcessMode.DENY
    assert ctx_opt_in.tool_execution_context().host_process_mode is HostProcessMode.TRUSTED_LOCAL

    monkeypatch.setattr('cognitrix.tools.utils.signed_in_host_process_mode', lambda: HostProcessMode.DENY)
    assert ctx_opt_in.tool_execution_context().host_process_mode is HostProcessMode.DENY


# =============================================================================
# Wave 1B: HTTP 502/503 structured harness/provider error detection
# =============================================================================

@pytest.mark.asyncio
@pytest.mark.parametrize(
    'last_err,emitted,expected_status',
    [
        ('Claude Code failed: unexpected exit code 1', 'Claude Code failed: unexpected exit code 1', 502),
        ('Codex is out of usage until Thu 12:00.', 'Codex is out of usage until Thu 12:00.', 503),
        ('Claude Code is not installed here.', 'Claude Code is not installed here.', 503),
        ('OpenCode runs on this computer, not on a shared server.', '', 503),
        (None, 'Streaming error: upstream 500', 502),
        (None, 'Antigravity CLI failed: connection refused', 502),
        (None, '[No answer: this request failed. provider timeout]', 502),
    ],
)
async def test_openai_compat_and_agents_generate_return_502_or_503_on_harness_failure(
    monkeypatch, last_err, emitted, expected_status,
):
    from cognitrix.api.routes import agents as agents_routes
    from cognitrix.api.routes import openai_compat as shim
    from cognitrix.common.security import AuthContext

    agent = SimpleNamespace(id='a1', name='bot', owner_id='u1')
    ctx = AuthContext(user=SimpleNamespace(id='u1'), api_key=None)

    class _FailingSession:
        def __init__(self, agent_id=None, **_kw):
            self.agent_id = agent_id
            self.id = 'sess-fail'
            self.chat = []
            self.last_turn_error = None

        async def __call__(self, *_a, output=None, **_k):
            self.last_turn_error = last_err
            if emitted and output is not None:
                await output({'content': emitted})

    # 1. /v1/chat/completions
    async def _res_agent(_model, _ctx):
        return agent

    monkeypatch.setattr(shim, '_resolve_agent', _res_agent)
    monkeypatch.setattr(shim, 'Session', _FailingSession)
    body = shim.ChatCompletionRequest(model='bot', messages=[shim.ChatMessage(role='user', content='hi')])
    with pytest.raises(HTTPException) as exc_compat:
        await shim.chat_completions(body, ctx)
    assert exc_compat.value.status_code == expected_status

    # 2. /agents/{agent_id}/generate
    async def _vis_agent(_aid, _ctx):
        return agent

    async def _res_sess(_agent, _sid, _ctx):
        binding = SimpleNamespace(user_id='u1', session_id='sess-fail', agent_id='a1')
        return binding, _FailingSession(agent_id='a1')

    monkeypatch.setattr(agents_routes, '_visible_agent_or_404', _vis_agent)
    monkeypatch.setattr(agents_routes, '_resolve_generate_session', _res_sess)
    gen_body = agents_routes.GenerateRequest(message='hi')
    with pytest.raises(HTTPException) as exc_agents:
        await agents_routes.generate('a1', gen_body, ctx)
    assert exc_agents.value.status_code == expected_status


# =============================================================================
# Wave 1B: LLMRuntimeSnapshot & main_assistant profile preservation
# =============================================================================

def test_runtime_snapshot_preserves_harness_mode_reasoning_effort_and_fast_mode(monkeypatch):
    from cognitrix.models import Agent
    from cognitrix.tasks.runtime import (
        AgentRuntimeSnapshot,
        build_runtime_snapshot,
        instantiate_runtime,
    )

    llm = LLM(
        provider='claude-code',
        model='claude-sonnet-5-6',
        harness_mode='read_only',
        reasoning_effort='high',
        fast_mode=True,
    )
    agent = Agent(name='Auditor', llm=llm, tools=[], system_prompt='Audit only.')
    snap = build_runtime_snapshot(agent, [])
    dumped = snap.model_dump(mode='json')
    assert dumped['llm']['harness_mode'] == 'read_only'
    assert dumped['llm']['reasoning_effort'] == 'high'
    assert dumped['llm']['fast_mode'] is True

    reloaded = AgentRuntimeSnapshot.model_validate(dumped)
    monkeypatch.setattr(
        'cognitrix.tasks.runtime.LLM.load_llm',
        staticmethod(lambda _p: LLM(provider='claude-code', model='claude-opus-5-6', harness_mode='edit', fast_mode=False)),
    )
    inst = instantiate_runtime(reloaded)
    assert inst.llm.harness_mode == 'read_only'
    assert inst.llm.reasoning_effort == 'high'
    assert inst.llm.fast_mode is True

    # Backward compatibility: legacy snapshot JSON without new fields still validates.
    legacy_payload = dict(dumped)
    legacy_llm = dict(dumped['llm'])
    for k in ('harness_mode', 'reasoning_effort', 'fast_mode'):
        legacy_llm.pop(k, None)
    legacy_payload['llm'] = legacy_llm
    legacy_snap = AgentRuntimeSnapshot.model_validate(legacy_payload)
    assert legacy_snap.llm.harness_mode == ''
    assert legacy_snap.llm.reasoning_effort == ''
    assert legacy_snap.llm.fast_mode is False


@pytest.mark.asyncio
async def test_main_assistant_profile_preserves_harness_mode_reasoning_effort_and_fast_mode(tmp_path):
    from odbms import DBMS

    from cognitrix.cli import main_assistant as cli_agent
    from cognitrix.models import Agent

    db_file = str(tmp_path / 'profile.db')
    await DBMS.initialize_async('sqlite', database=db_file)
    await Agent.create_table_async()

    llm = LLM(
        provider='claude-code',
        model='claude-sonnet-5-6',
        harness_mode='read_only',
        reasoning_effort='high',
        fast_mode=True,
    )
    agent = Agent(id='agent-ro-1', name='Main', llm=llm, system_prompt='Stay read only.', tools=[])
    prof = cli_agent.profile_of(agent)
    assert prof['llm']['harness_mode'] == 'read_only'
    assert prof['llm']['reasoning_effort'] == 'high'
    assert prof['llm']['fast_mode'] is True

    encoded = cli_agent.encode_profile(prof)
    decoded = cli_agent.decode_profile(encoded)
    assert decoded is not None

    hydrated = await cli_agent._from_profile(decoded)
    assert hydrated is not None
    assert hydrated.llm.harness_mode == 'read_only'
    assert hydrated.llm.reasoning_effort == 'high'
    assert hydrated.llm.fast_mode is True


# =============================================================================
# Audit regression tests: image decoding security (Finding 3) & public_tools (Finding 13)
# =============================================================================

def test_decode_headless_image_blocks_local_paths_by_default_and_enforces_size_cap(tmp_path, monkeypatch):
    from cognitrix.providers import harness_attach

    secret_img = tmp_path / 'secret.png'
    secret_img.write_bytes(_PNG_1X1)

    # Default allow_paths=False blocks local paths, file:// URIs, dict path/url, and Path objects.
    assert harness._decode_headless_image({'type': 'image_url', 'image_url': {'url': str(secret_img)}}, 1) is None
    assert harness._decode_headless_image({'type': 'image_url', 'image_url': {'url': f'file://{secret_img}'}}, 1) is None
    assert harness._decode_headless_image({'type': 'image_url', 'image_url': {'url': str(secret_img)}}, 1, allow_paths=True) is None
    assert harness._decode_headless_image({'url': str(secret_img)}, 1, allow_paths=True) is None
    assert harness._decode_headless_image({'path': str(secret_img)}, 1) is None
    assert harness._decode_headless_image(str(secret_img), 1) is None
    assert harness._decode_headless_image(f'file://{secret_img}', 1) is None
    assert harness._decode_headless_image(secret_img, 1) is None
    assert harness._decode_headless_image(harness_attach.Attached(path=str(secret_img), mime='image/png', name='s.png', data=''), 1) is None

    # data:image/... URIs still decode with allow_paths=False; explicit Path works with allow_paths=True.
    decoded_uri = harness._decode_headless_image({'type': 'image_url', 'image_url': {'url': _PNG_DATA_URI}}, 1)
    assert decoded_uri is not None and decoded_uri[0] == _PNG_1X1
    decoded_path = harness._decode_headless_image(secret_img, 1, allow_paths=True)
    assert decoded_path is not None and decoded_path[0] == _PNG_1X1

    # Byte-size cap enforced consistently across every branch.
    monkeypatch.setattr(harness, '_MAX_HEADLESS_IMAGE_BYTES', 32)
    big_raw = b'\x89PNG\r\n\x1a\n' + b'A' * 64
    big_b64 = base64.b64encode(big_raw).decode('ascii')
    big_file = tmp_path / 'big.png'
    big_file.write_bytes(big_raw)

    assert harness._decode_headless_image(big_raw, 1) is None
    assert harness._decode_headless_image({'bytes': big_raw, 'mime': 'image/png'}, 1) is None
    assert harness._decode_headless_image({'data': big_b64, 'mime': 'image/png'}, 1) is None
    assert harness._decode_headless_image({'type': 'image', 'source': {'type': 'base64', 'media_type': 'image/png', 'data': big_b64}}, 1) is None
    assert harness._decode_headless_image(f'data:image/png;base64,{big_b64}', 1) is None
    assert harness._decode_headless_image(harness_attach.Attached(path='', mime='image/png', name='big.png', data=big_b64), 1) is None
    assert harness._decode_headless_image(harness_attach.Attached(path=str(big_file), mime='image/png', name='big.png', data=''), 1, allow_paths=True) is None
    assert harness._decode_headless_image(big_file, 1, allow_paths=True) is None


def test_public_tools_context_forces_deny_for_host_clis(monkeypatch):
    from cognitrix.safety.permissions import public_tools

    monkeypatch.setenv('COGNITRIX_ALLOW_HOST_CLIS', '1')
    tool_utils.invalidate_host_cli_policy_cache()
    assert tool_utils.signed_in_host_process_mode() == HostProcessMode.TRUSTED_LOCAL

    for tools_val in (frozenset({'search'}), frozenset()):
        tok = public_tools.set(tools_val)
        try:
            assert tool_utils._is_guest_context() is True
            assert tool_utils.signed_in_host_process_mode() == HostProcessMode.DENY
            assert tool_utils.host_clis_allowed() is False
        finally:
            public_tools.reset(tok)


# =============================================================================
# PR #389 Codex review & audit regression tests
# =============================================================================

@pytest.mark.asyncio
async def test_headless_and_backup_enforce_caller_host_process_mode(monkeypatch):
    from cognitrix.providers import backup
    from cognitrix.sessions import quick_ask as qa

    # Host allows CLIs (e.g. desktop or single-user VPS), and claude-code is installed.
    monkeypatch.setattr(tool_utils, 'signed_in_host_process_mode', lambda: HostProcessMode.TRUSTED_LOCAL)
    monkeypatch.setattr(harness, 'find_program', lambda key: '/usr/bin/claude' if key == 'claude-code' else None)
    monkeypatch.setattr(harness, 'installed', lambda: {'claude-code': '/usr/bin/claude', 'codex': '/usr/bin/codex'})
    monkeypatch.setattr(side, '_harness_signed_in_state', lambda key, model='': (True, True))
    _no_api_keys(monkeypatch)

    # Detached background caller (unbound default context) is allowed on trusted host.
    ok_detached, _ = harness_summary.can_complete_headless('claude-code')
    assert ok_detached is True

    # Caller with explicit DENY ToolExecutionContext (e.g. API key with allow_host_clis=False)
    # MUST be denied across can_complete_headless, can_background_summarize, complete_headless,
    # side._resolve_headless_cli_llm, backup_for, and Quick Ask fast resolution.
    denied_ctx = tool_utils.ToolExecutionContext(
        user_id='u1',
        api_key_id='key-no-cli',
        scopes=frozenset({'chat'}),
        host_process_mode=HostProcessMode.DENY,
    )
    tok = tool_utils.set_execution_context(denied_ctx)
    try:
        assert tool_utils.caller_host_process_mode() is HostProcessMode.DENY
        ok_h, why_h = harness_summary.can_complete_headless('claude-code')
        assert ok_h is False and 'caller' in why_h.lower()
        ok_s, why_s = harness_summary.can_background_summarize('claude-code')
        assert ok_s is False and 'caller' in why_s.lower()

        spawned = False

        def _should_not_spawn(*_a, **_kw):
            nonlocal spawned
            spawned = True
            raise AssertionError('headless CLI should not spawn for denied caller')

        monkeypatch.setattr(harness, '_spawn', _should_not_spawn)
        resp = await harness.complete_headless('claude-code', 'claude-haiku-5-5', 'hi')
        assert resp.error and 'caller' in resp.error.lower()
        assert spawned is False

        resolved, why_r = side._resolve_headless_cli_llm(None, tier='fast')
        assert resolved is None and 'caller' in why_r.lower()

        cli_agent = SimpleNamespace(llm=LLM(provider='claude-code', model='claude-sonnet-5-6'))
        qa_llm, used_fast = qa.resolve_quick_ask_llm(cli_agent, mode='fast', is_main=True)
        assert used_fast is False and qa_llm is cli_agent.llm

        # backup_for refuses CLI failover for denied caller even with an active TurnInfo.
        api_llm = LLM(provider='openai', model='gpt-5.4', api_key='sk-test')
        t_tok = harness.turn.set(harness.TurnInfo(
            session_id='s1', folders=(), host_process_mode=HostProcessMode.DENY,
        ))
        try:
            assert backup.backup_for(api_llm) is None
        finally:
            harness.turn.reset(t_tok)
    finally:
        tool_utils.reset_execution_context(tok)

    # API key with allow_host_clis=True (TRUSTED_LOCAL) on a trusted host IS allowed.
    allowed_ctx = tool_utils.ToolExecutionContext(
        user_id='u1',
        api_key_id='key-cli-ok',
        scopes=frozenset({'chat'}),
        host_process_mode=HostProcessMode.TRUSTED_LOCAL,
    )
    tok2 = tool_utils.set_execution_context(allowed_ctx)
    try:
        assert tool_utils.caller_host_process_mode() is HostProcessMode.TRUSTED_LOCAL
        ok_allowed, _ = harness_summary.can_complete_headless('claude-code')
        assert ok_allowed is True
    finally:
        tool_utils.reset_execution_context(tok2)


@pytest.mark.asyncio
async def test_quick_ask_binds_denied_api_key_context_before_resolving_headless(monkeypatch):
    from cognitrix.sessions import quick_ask as qa

    monkeypatch.setattr(tool_utils, 'signed_in_host_process_mode', lambda: HostProcessMode.TRUSTED_LOCAL)
    monkeypatch.setattr(harness, 'find_program', lambda key: '/usr/bin/claude' if key == 'claude-code' else None)
    monkeypatch.setattr(harness, 'installed', lambda: {'claude-code': '/usr/bin/claude'})
    monkeypatch.setattr(side, '_harness_signed_in_state', lambda key, model='': (True, True))
    _no_api_keys(monkeypatch)

    seen_fast_calls: list[bool] = []
    full_turn_called = False

    async def _fake_full_turn(**_kw):
        nonlocal full_turn_called
        full_turn_called = True
        assert tool_utils.current_execution_context().host_process_mode is HostProcessMode.DENY
        return '', 'Claude Code runs on this computer'

    async def _should_not_run_headless(*_a, **_kw):
        seen_fast_calls.append(True)
        raise AssertionError('HeadlessHarnessLLM must not run for API key with allow_host_clis=False')

    monkeypatch.setattr(harness, 'complete_headless', _should_not_run_headless)
    monkeypatch.setattr(qa, '_run_full_session_turn', _fake_full_turn)

    cli_agent = SimpleNamespace(
        id='a-cli',
        name='Assistant',
        owner_id='u1',
        tools=[],
        llm=LLM(provider='claude-code', model='claude-sonnet-5-6'),
    )
    sess = SimpleNamespace(id='qa-sess-1', chat=[], caller_limit=None)
    denied_ctx = tool_utils.ToolExecutionContext(
        user_id='u1',
        session_id='qa-sess-1',
        agent_id='a-cli',
        api_key_id='k-denied',
        scopes=frozenset({'chat'}),
        host_process_mode=HostProcessMode.DENY,
    )
    events: list[tuple[str, dict]] = []

    async def emit(ev: str, payload: dict) -> None:
        events.append((ev, payload))

    outcome = await qa.run_quick_ask_turn(
        session=sess,
        agent=cli_agent,
        message='Hello',
        user_key='u1',
        owner_key='u1',
        tool_context=denied_ctx,
        emit=emit,
        mark_detached=lambda: None,
        mode='fast',
        is_api_key=True,
    )
    assert seen_fast_calls == []
    assert full_turn_called is True
    assert outcome.path == 'fast_fallback'
    assert any(ev == 'error' for ev, _ in events)


@pytest.mark.asyncio
async def test_stateful_generate_retry_ignores_previous_turn_error(monkeypatch):
    from cognitrix.api.routes import agents as agents_routes
    from cognitrix.api.routes import openai_compat as shim
    from cognitrix.common.security import AuthContext

    agent = SimpleNamespace(id='a1', name='bot', owner_id='u1')
    ctx = AuthContext(user=SimpleNamespace(id='u1'), api_key=None)

    class _RetryingSession:
        def __init__(self):
            self.id = 'sess-retry'
            # Previous turn failed and left a turn_error marker in history.
            self.chat = [
                {'role': 'User', 'type': 'text', 'content': 'first attempt'},
                {'role': 'assistant', 'type': 'text', 'content': 'Claude Code failed: timeout', 'turn_error': True},
            ]
            self.last_turn_error = 'Claude Code failed: timeout'

        async def __call__(self, message, *_a, output=None, **_k):
            # Successful retry clears last_turn_error and appends user + assistant messages.
            self.last_turn_error = None
            self.chat.append({'role': 'User', 'type': 'text', 'content': message})
            self.chat.append({'role': 'assistant', 'type': 'text', 'content': 'Recovered answer'})
            if output is not None:
                await output({'content': 'Recovered answer'})

        async def save(self):
            return None

    async def _vis_agent(_aid, _ctx):
        return agent

    monkeypatch.setattr(agents_routes, '_visible_agent_or_404', _vis_agent)

    # 1. Blocking /agents/{agent_id}/generate returns 200 with the recovered answer.
    blocking_sess = _RetryingSession()

    async def _res_blocking(_agent, _sid, _ctx):
        return SimpleNamespace(user_id='u1', session_id='sess-retry', agent_id='a1'), blocking_sess

    monkeypatch.setattr(agents_routes, '_resolve_generate_session', _res_blocking)
    res = await agents_routes.generate('a1', agents_routes.GenerateRequest(message='try again'), ctx)
    assert res['reply'] == 'Recovered answer'

    # Even direct detect_provider_failure without history_start stops at the new user message.
    assert shim.detect_provider_failure(blocking_sess, 'Recovered answer') is None

    # 2. Streaming /agents/{agent_id}/generate emits chunk + done (no stale error event).
    streaming_sess = _RetryingSession()

    async def _res_streaming(_agent, _sid, _ctx):
        return SimpleNamespace(user_id='u1', session_id='sess-retry', agent_id='a1'), streaming_sess

    monkeypatch.setattr(agents_routes, '_resolve_generate_session', _res_streaming)
    sse_resp = await agents_routes.generate(
        'a1', agents_routes.GenerateRequest(message='try again', stream=True), ctx,
    )
    events = [item async for item in sse_resp.body_iterator]
    assert any(e.get('event') == 'chunk' and 'Recovered answer' in e.get('data', '') for e in events)
    assert any(e.get('event') == 'done' for e in events)
    assert not any(e.get('event') == 'error' for e in events)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'mode,expected_code',
    [
        ('structured_error', '503'),
        ('chunk_failure', '503'),
        ('last_turn_error', '502'),
    ],
)
async def test_openai_compat_streaming_reports_provider_failures(monkeypatch, mode, expected_code):
    from cognitrix.api.routes import openai_compat as shim
    from cognitrix.common.security import AuthContext

    agent = SimpleNamespace(id='a1', name='bot', owner_id='u1')
    ctx = AuthContext(user=SimpleNamespace(id='u1'), api_key=None)

    class _FailingStreamSession:
        def __init__(self, agent_id=None, **_kw):
            self.agent_id = agent_id
            self.id = 'sess-stream-fail'
            self.chat = []
            self.last_turn_error = None

        async def __call__(self, *_a, output=None, **_k):
            if mode == 'structured_error':
                await output({'type': 'error', 'content': 'Codex is out of usage until Thu 12:00.'})
            elif mode == 'chunk_failure':
                await output({'content': 'Claude Code is not installed here.'})
            else:
                self.last_turn_error = 'Claude Code failed: exit code 1'

    async def _res_agent(_model, _ctx):
        return agent

    monkeypatch.setattr(shim, '_resolve_agent', _res_agent)
    monkeypatch.setattr(shim, 'Session', _FailingStreamSession)

    body = shim.ChatCompletionRequest(
        model='bot',
        messages=[shim.ChatMessage(role='user', content='hi')],
        stream=True,
    )
    resp = await shim.chat_completions(body, ctx)
    frames = [chunk async for chunk in resp.body_iterator]
    joined = ''.join(frames)
    assert 'data: [DONE]' not in joined
    assert '"finish_reason": "stop"' not in joined
    error_frames = [
        json.loads(f.removeprefix('data: ').strip())
        for f in frames
        if f.startswith('data: ') and '"error"' in f
    ]
    assert len(error_frames) == 1
    assert error_frames[0]['error']['code'] == expected_code
    assert error_frames[0]['error']['message']


@pytest.mark.asyncio
async def test_side_llm_and_dream_llm_adapt_named_cli_side_model_to_headless(monkeypatch):
    from cognitrix.assistant import setup as assistant_setup
    from cognitrix.config import settings
    from cognitrix.memory import dream
    from cognitrix.usage import harness_limits

    monkeypatch.setattr(tool_utils, 'signed_in_host_process_mode', lambda: HostProcessMode.TRUSTED_LOCAL)
    monkeypatch.setattr(type(settings), 'has_api_key', lambda self, p: p == 'openai')
    monkeypatch.setattr(type(settings), 'get_api_key', lambda self, p: 'sk-openai' if p == 'openai' else '')
    monkeypatch.setattr(
        harness,
        'find_program',
        lambda key: f'/usr/bin/{key}' if key in ('claude-code', 'codex') else None,
    )
    monkeypatch.setattr(
        harness,
        'installed',
        lambda: {'claude-code': '/usr/bin/claude-code', 'codex': '/usr/bin/codex'},
    )
    monkeypatch.setattr(harness_limits, 'snapshot', lambda local=True: {'clis': []})
    monkeypatch.setattr(harness_limits, 'blocking', lambda _k, _m: {'blocked': False, 'denied': False, 'back_at': None})
    monkeypatch.setattr(side, '_cached_live_models', lambda _p: [])

    async def _forbid_raw(*_a, **_kw):
        raise AssertionError('Raw harness runner must not be called for detached side/dream work')

    monkeypatch.setattr(harness, 'stream', _forbid_raw)
    monkeypatch.setattr(harness, 'respond', _forbid_raw)

    headless_calls: list[dict] = []

    async def _fake_headless(provider, model, prompt, **kw):
        headless_calls.append({'provider': provider, 'model': model, 'prompt': prompt, **kw})
        return LLMResponse(chunks=['{"ok": true}'], finish_reason='stop')

    monkeypatch.setattr(harness, 'complete_headless', _fake_headless)

    api_llm = LLM(provider='openai', model='gpt-5.4', api_key='sk-openai', reasoning_effort='high')
    api_agent = SimpleNamespace(id='agent-api', llm=api_llm)

    async def _main(_uid):
        return api_agent

    monkeypatch.setattr(assistant_setup, 'main_assistant', _main)

    # 1. Named CLI COGNITRIX_SIDE_MODEL adapts to HeadlessHarnessLLM in side_llm() and dream_llm().
    app_settings.override('COGNITRIX_SIDE_MODEL', 'claude-code:claude-haiku-5-5')
    try:
        small = side.side_llm(api_llm)
        assert isinstance(small, side.HeadlessHarnessLLM)
        assert small.is_headless_harness is True
        assert small.supports_tool_use is False
        assert (small.provider, small.model) == ('claude-code', 'claude-haiku-5-5')
        assert small.side_for == 'openai/gpt-5.4'
        assert small.text_verbosity == 'low'
        r1 = await small([{'role': 'user', 'content': 'ping'}], stream=False)
        assert r1.error is None and r1.llm_response == '{"ok": true}'

        d_llm, d_aid = await dream.dream_llm('u1')
        assert d_aid == 'agent-api'
        assert isinstance(d_llm, side.HeadlessHarnessLLM)
        assert (d_llm.provider, d_llm.model) == ('claude-code', 'claude-haiku-5-5')
        r2 = await d_llm([{'role': 'user', 'content': 'tidy'}], stream=False)
        assert r2.error is None and len(headless_calls) == 2

        # 2. Explicit DENY caller context fails closed to the API provider's small model.
        denied_ctx = tool_utils.ToolExecutionContext(
            user_id='u1',
            api_key_id='key-deny',
            scopes=frozenset({'chat'}),
            host_process_mode=HostProcessMode.DENY,
        )
        tok = tool_utils.set_execution_context(denied_ctx)
        try:
            denied_side = side.side_llm(api_llm)
            assert not isinstance(denied_side, side.HeadlessHarnessLLM)
            assert not harness.is_harness(denied_side.provider)
            assert (denied_side.provider, denied_side.model) == ('openai', side.SMALL_MODELS['openai'])

            denied_dream, _ = await dream.dream_llm('u1')
            assert not isinstance(denied_dream, side.HeadlessHarnessLLM)
            assert not harness.is_harness(denied_dream.provider)
            assert (denied_dream.provider, denied_dream.model) == ('openai', side.SMALL_MODELS['openai'])
        finally:
            tool_utils.reset_execution_context(tok)

        # TurnInfo DENY also fails closed to the API small model.
        turn_tok = harness.turn.set(harness.TurnInfo(
            session_id='s1', folders=(), host_process_mode=HostProcessMode.DENY,
        ))
        try:
            denied_turn = side.side_llm(api_llm)
            assert not harness.is_harness(denied_turn.provider)
            assert (denied_turn.provider, denied_turn.model) == ('openai', side.SMALL_MODELS['openai'])
        finally:
            harness.turn.reset(turn_tok)

        # 3. strict_tool_free=True succeeds for strict CLI (claude-code).
        strict_ok = side.side_llm(api_llm, strict_tool_free=True)
        assert isinstance(strict_ok, side.HeadlessHarnessLLM)
        assert strict_ok.provider == 'claude-code' and strict_ok.strict_tool_free is True

        # 4. Bare CLI provider (no :model) resolves fast-tier HeadlessHarnessLLM.
        app_settings.override('COGNITRIX_SIDE_MODEL', 'claude-code')
        bare = side.side_llm(api_llm)
        assert isinstance(bare, side.HeadlessHarnessLLM)
        assert bare.provider == 'claude-code'
        assert bare.model == side.HARNESS_FAST_MODELS['claude-code'][0]

        # 5. strict_tool_free=True with non-strict CLI (codex) fails closed to API small model
        #    without silently swapping to another CLI or returning a raw CLI LLM.
        app_settings.override('COGNITRIX_SIDE_MODEL', 'codex:gpt-5.4-mini')
        non_strict_ok = side.side_llm(api_llm, strict_tool_free=False)
        assert isinstance(non_strict_ok, side.HeadlessHarnessLLM)
        assert (non_strict_ok.provider, non_strict_ok.model) == ('codex', 'gpt-5.4-mini')

        strict_denied = side.side_llm(api_llm, strict_tool_free=True)
        assert not isinstance(strict_denied, side.HeadlessHarnessLLM)
        assert not harness.is_harness(strict_denied.provider)
        assert (strict_denied.provider, strict_denied.model) == ('openai', side.SMALL_MODELS['openai'])
    finally:
        app_settings.override('COGNITRIX_SIDE_MODEL', None)
