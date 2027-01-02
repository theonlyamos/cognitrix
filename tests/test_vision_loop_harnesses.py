"""Wave 3 (Phase 3 & Phase 6) unit & integration tests for Instant Skydive on Harnesses.

Covers:
1. ``HarnessVisionSession`` multi-step loop over ACP/Codex RPC warm pool and
   Claude Code persistent ``stream-json``:
   - Single persistent session reused across 3+ steps (0 cold restarts),
   - Fail-closed masked screenshot attached per step (native ACP ``image``
     blocks, Codex staged temp ``localImage`` with cleanup, Claude inline base64),
   - Deny-all permission / approval enforcement & ``mcp_enabled=False`` isolation,
   - Malformed JSON 1-retry repair on the same persistent session,
   - Warm process park & reuse across runs in ``harness_pool``,
   - Clean teardown on ``done``, ``escalated``, ``stop_check`` / Stop-pill, and
     ``asyncio.CancelledError`` / ``run.stop`` (immediate subprocess kill << step_timeout_s),
   - Graceful fallback to one-shot ``complete_headless()`` when persistent startup fails.
2. ``acp:<slug>[:model|/model]`` parsing in ``_parse_model_override`` and
   ``resolve_fast_hands_llm()`` harness preference (``COGNITRIX_QUICK_ASK_PREFER_HARNESS``)
   + explicit ``COGNITRIX_FAST_HANDS_MODEL`` overrides + ``HostProcessMode.DENY`` isolation.
3. Gemini 0-1000 coordinate-grid alignment across harnesses (``antigravity-cli``,
   ``opencode``, ``copilot-cli``, ``acp:*``) in ``_coords_normalized_for_llm``,
   ``_coords_normalized_for``, ``FastHandsRunner``, ``_run_direct_show``, and
   ``start_direct_skydive``.
4. 0-hop ``/show`` (``_run_direct_show``) using single-turn ``HarnessVisionSession``
   on ACP and Claude Code harnesses (native inline images, 0-1000 grid, warm pool,
   ``HostProcessMode.DENY`` safety).
5. Skydive auto-escalation hardening:
   - Final masked screenshot from ``VisionLoopResult`` attached to ``ContinueTurn``
     and delivered to full harness via ``TurnInfo.images`` without redundant round,
   - ``window_id`` + ``computer='person'`` preserved (without untrusted title injection),
   - ``run.stop()`` reliably interrupts running harness subprocesses immediately.
"""
from __future__ import annotations

import asyncio
import base64
import io
import json
import os
import stat
import sys
import textwrap
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from PIL import Image

from cognitrix import app_settings
from cognitrix.agents import Agent
from cognitrix.agents.base import _coords_normalized_for
from cognitrix.common.process_security import HostProcessMode
from cognitrix.computer import Driver, Element, WindowInfo, overlay
from cognitrix.computer.vision_loop import (
    FastHandsConfig,
    FastHandsRunner,
    HarnessVisionDeniedError,
    HarnessVisionSession,
    _coords_normalized_for_llm,
    _parse_model_override,
    resolve_fast_hands_llm,
)
from cognitrix.models.tool import Tool
from cognitrix.providers import acp_registry, harness, harness_pool, side
from cognitrix.providers import backup as provider_backup
from cognitrix.providers import catalog as provider_catalog
from cognitrix.providers.base import LLM
from cognitrix.sessions import quick_ask as qa
from cognitrix.sessions import runs as chat_runs
from cognitrix.sessions.base import Session
from cognitrix.sessions.resume import ContinueTurn
from cognitrix.tools import computer as computer_tools
from cognitrix.tools import misc as misc_tools
from cognitrix.tools.utils import (
    ToolExecutionContext,
    ToolOutcome,
    reset_execution_context,
    set_execution_context,
)
from cognitrix.usage import harness_limits
from cognitrix.utils.llm_response import LLMResponse

posix_only = pytest.mark.skipif(os.name == 'nt', reason='uses a POSIX script as a fake CLI')


def _make_fake_cli(tmp_path: Path, name: str, script_body: str) -> str:
    path = tmp_path / name
    path.write_text(f'#!{sys.executable}\n{textwrap.dedent(script_body)}', encoding='utf-8')
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return str(path)


def _allow_local_clis(monkeypatch) -> None:
    monkeypatch.setattr(
        'cognitrix.tools.utils.signed_in_host_process_mode',
        lambda: HostProcessMode.TRUSTED_LOCAL,
    )
    monkeypatch.setattr(
        'cognitrix.tools.utils.caller_host_process_mode',
        lambda: HostProcessMode.TRUSTED_LOCAL,
    )


def _deny_local_clis(monkeypatch, *, caller_only: bool = False) -> None:
    if not caller_only:
        monkeypatch.setattr(
            'cognitrix.tools.utils.signed_in_host_process_mode',
            lambda: HostProcessMode.DENY,
        )
    monkeypatch.setattr(
        'cognitrix.tools.utils.caller_host_process_mode',
        lambda: HostProcessMode.DENY,
    )


class _VisionBackend:
    """Minimal controllable desktop backend for multi-step harness vision loop tests."""

    def __init__(self, *, include_password: bool = False) -> None:
        self.windows: dict[int, WindowInfo] = {
            1: WindowInfo(1, 'Tasks App', 'tasks.exe', 101, rect=(0, 0, 800, 600)),
        }
        els = [
            Element('entry', 'Search', value='', actions=['set_value'], rect=(20, 20, 300, 50)),
            Element('Button', 'Go', actions=['invoke'], rect=(320, 20, 400, 50)),
            Element('Text', 'Status: idle', rect=(20, 80, 260, 110)),
        ]
        if include_password:
            els.append(
                Element(
                    'password text',
                    'Password',
                    value='super-secret-password-99',
                    actions=['set_value'],
                    rect=(100, 150, 400, 190),
                )
            )
        self.trees: dict[int, list[Element]] = {1: els}
        self.focused: dict[int, str | None] = {1: 'Search'}
        self.fg = 1
        self.posted: list[tuple[Any, ...]] = []
        self.actions: list[tuple[Any, ...]] = []
        self.effects: dict[tuple[int, str], Any] = {}

    def list_windows(self):
        return list(self.windows.values())

    def window(self, wid):
        return self.windows.get(wid)

    def foreground(self):
        return self.fg

    def prepare(self, wid):
        return ''

    def capture(self, wid):
        w = self.windows[wid]
        img = Image.new('RGB', (w.rect[2] - w.rect[0], w.rect[3] - w.rect[1]), (255, 255, 255))
        return img, w.rect[:2], ''

    def elements(self, wid):
        return [
            Element(
                e.role,
                e.name,
                e.value,
                e.enabled,
                list(e.actions),
                e.rect,
                dict(e.state),
                e.accelerator,
                ref=(wid, e.name),
            )
            for e in self.trees.get(wid, [])
        ]

    def _find(self, ref):
        wid, name = ref
        return next((e for e in self.trees.get(wid, []) if e.name == name), None)

    def element_state(self, element):
        e = self._find(element.ref)
        if e is None:
            return None
        return Element(
            e.role, e.name, e.value, e.enabled, list(e.actions), e.rect, dict(e.state), e.accelerator, ref=element.ref
        )

    def perform(self, element, action, value=None):
        self.actions.append((element.ref, action, value))
        e = self._find(element.ref)
        if action == 'set_value' and e is not None:
            e.value = value
            self.focused[element.ref[0]] = e.name
        eff = self.effects.get(element.ref)
        if callable(eff):
            eff()

    def focused_element(self, wid):
        target = self.focused.get(wid)
        if not target:
            return None
        return next((e for e in self.elements(wid) if e.name == target), None)

    def post_click(self, wid, x, y, button, double):
        self.posted.append(('click', wid, x, y, button, double))
        eff = self.effects.get((wid, 'post_click'))
        if callable(eff):
            eff()

    def post_text(self, wid, text):
        self.posted.append(('text', wid, text))

    def post_key(self, wid, key, mods=()):
        self.posted.append(('key', wid, key, tuple(mods)))

    def post_scroll(self, wid, x, y, amount, horizontal=False):
        self.posted.append(('scroll', wid, x, y, amount, horizontal))

    def fingerprint(self, wid):
        from cognitrix.computer import fingerprint_of

        w = self.windows.get(wid)
        return fingerprint_of(w.title, self.trees.get(wid, [])) if w is not None else ''

    def give_back_focus(self, wid):
        self.fg = wid
        return True

    def idle_seconds(self):
        return 10.0

    def bring_to_front(self, wid):
        self.fg = wid
        return True

    def cursor_pos(self):
        return (10, 10)


def _make_driver(*, include_password: bool = False, sandbox: bool = True) -> tuple[Driver, _VisionBackend]:
    b = _VisionBackend(include_password=include_password)
    d = Driver(b, sandbox=sandbox)
    d.settle_s = 0
    return d, b


@pytest.fixture
def isolated_env(monkeypatch, tmp_path):
    monkeypatch.setattr(app_settings, 'settings_file', lambda: tmp_path / 'app_settings.json')
    monkeypatch.setattr(app_settings, '_env_fallback', False)
    monkeypatch.setattr(app_settings, '_cache', None)
    monkeypatch.setattr(app_settings, '_overrides', {})
    from cognitrix.config import settings as app_cfg

    monkeypatch.setattr(app_cfg, 'workdir', str(tmp_path / 'workdir'))
    provider_backup.reset()
    chat_runs._RUNS.clear()
    monkeypatch.setattr(qa, 'DIRECT_SETTLE_SECONDS', 0.0)
    monkeypatch.setattr(harness_limits, 'snapshot', lambda local=True: {'clis': []})
    monkeypatch.setattr(
        harness_limits,
        'blocking',
        lambda _k, _m: {'blocked': False, 'denied': False, 'back_at': None},
    )
    monkeypatch.setattr(side, '_cached_live_models', lambda _p: [])
    yield tmp_path
    harness_pool.pool.shutdown_all(include_active=True)
    for run in list(chat_runs._RUNS.values()):
        if run.running and run.stop:
            try:
                run.stop()
            except Exception:
                pass
    chat_runs._RUNS.clear()


# =============================================================================
# 1. acp:* override parsing & resolve_fast_hands_llm() harness preference
# =============================================================================


@pytest.mark.parametrize(
    'raw,fallback,expected',
    [
        ('', 'google', ('', '')),
        ('acp:my-agent', 'openai', ('acp:my-agent', '')),
        ('acp:my-agent:model-x', 'openai', ('acp:my-agent', 'model-x')),
        ('acp:my-agent/model-x', 'openai', ('acp:my-agent', 'model-x')),
        ('acp:my-agent:org/model-x', 'openai', ('acp:my-agent', 'org/model-x')),
        ('acp:my-agent:ollama:qwen3:8b', 'openai', ('acp:my-agent', 'ollama:qwen3:8b')),
        ('ACP:My-Agent:Model-X', '', ('acp:my-agent', 'Model-X')),
        ('ACP:My-Agent/Model-X', '', ('acp:my-agent', 'Model-X')),
        ('acp:', 'openai', ('', '')),
        ('acp::model', 'openai', ('', '')),
        ('acp:/model', 'openai', ('', '')),
        ('anthropic:claude-haiku-5-5', 'openai', ('anthropic', 'claude-haiku-5-5')),
        ('claude-code:claude-haiku-5-5', 'openai', ('claude-code', 'claude-haiku-5-5')),
        ('claude-code', 'openai', ('claude-code', '')),
        ('gemini-3.8-flash', 'google', ('google', 'gemini-3.8-flash')),
        ('openai/gpt-5.4-mini', '', ('openai', 'gpt-5.4-mini')),
    ],
)
def test_parse_model_override_acp_and_standard(raw, fallback, expected):
    assert _parse_model_override(raw, fallback) == expected


@posix_only
def test_resolve_fast_hands_llm_harness_preference_acp_and_host_deny(isolated_env, tmp_path, monkeypatch):
    _allow_local_clis(monkeypatch)
    fake_acp = _make_fake_cli(tmp_path, 'fake-acp-bin', 'import sys; sys.exit(0)\n')
    acp_registry.save_custom_harness({
        'id': 'vision-acp',
        'label': 'Vision ACP',
        'command': fake_acp,
        'args': ['--acp'],
        'models': ['acp-fast-1', 'acp-pro-1'],
        'enabled': True,
    })
    monkeypatch.setattr(harness, 'find_program', lambda k: fake_acp if k == 'acp:vision-acp' else f'/fake/{k}')
    monkeypatch.setattr(provider_catalog, 'allowed', lambda p, r=None: True)
    monkeypatch.setattr(provider_catalog, '_signed_in', lambda p: False)
    monkeypatch.setattr(provider_backup, '_usable', lambda p: p in ('anthropic', 'openai', 'google'))
    monkeypatch.setattr(
        side,
        '_build_background_candidate',
        lambda llm, prov, model, preserve_source=False: LLM(
            provider=prov, model=model, api_key='sk-test', reasoning_effort='low',
        ),
    )

    # 1. Default COGNITRIX_QUICK_ASK_PREFER_HARNESS=True: CLI harnesses stay on
    # their own fast-tier HeadlessHarnessLLM without hijacking an API key.
    claude_parent = LLM(provider='claude-code', model='claude-opus-5-6')
    res_claude = resolve_fast_hands_llm(claude_parent)
    assert getattr(res_claude, 'is_headless_harness', False) is True
    assert res_claude.provider == 'claude-code'
    assert res_claude.model == side.HARNESS_FAST_MODELS['claude-code'][0]

    agy_parent = LLM(provider='antigravity-cli', model='gemini-4-carbon-high')
    res_agy = resolve_fast_hands_llm(agy_parent)
    assert getattr(res_agy, 'is_headless_harness', False) is True
    assert res_agy.provider == 'antigravity-cli'
    assert res_agy.model == side.HARNESS_FAST_MODELS['antigravity-cli'][0]

    acp_parent = LLM(provider='acp:vision-acp', model='')
    res_acp = resolve_fast_hands_llm(acp_parent)
    assert getattr(res_acp, 'is_headless_harness', False) is True
    assert res_acp.provider == 'acp:vision-acp'
    assert res_acp.model == 'acp-fast-1'

    # 2. Explicit COGNITRIX_FAST_HANDS_MODEL overrides (API and custom acp:*).
    app_settings.set_many({'COGNITRIX_FAST_HANDS_MODEL': 'acp:vision-acp:gemini-3.5-flash-lite'})
    res_ov_acp = resolve_fast_hands_llm(claude_parent)
    assert getattr(res_ov_acp, 'is_headless_harness', False) is True
    assert res_ov_acp.provider == 'acp:vision-acp'
    assert res_ov_acp.model == 'gemini-3.5-flash-lite'

    app_settings.set_many({'COGNITRIX_FAST_HANDS_MODEL': 'acp:vision-acp/gemini-3.8-flash-medium'})
    res_ov_slash = resolve_fast_hands_llm(claude_parent)
    assert res_ov_slash.provider == 'acp:vision-acp'
    assert res_ov_slash.model == 'gemini-3.8-flash-medium'

    app_settings.set_many({'COGNITRIX_FAST_HANDS_MODEL': 'openai:gpt-5.4-mini'})
    res_ov_api = resolve_fast_hands_llm(claude_parent)
    assert getattr(res_ov_api, 'is_headless_harness', False) is False
    assert res_ov_api.provider == 'openai'
    assert res_ov_api.model == 'gpt-5.4-mini'

    # 3. COGNITRIX_QUICK_ASK_PREFER_HARNESS=False -> prefers API twin first.
    app_settings.set_many({
        'COGNITRIX_FAST_HANDS_MODEL': '',
        'COGNITRIX_QUICK_ASK_PREFER_HARNESS': False,
    })
    res_api_pref = resolve_fast_hands_llm(claude_parent)
    assert getattr(res_api_pref, 'is_headless_harness', False) is False
    assert res_api_pref.provider == 'anthropic'
    assert 'haiku' in res_api_pref.model.lower()

    # 4. HostProcessMode.DENY blocks all headless CLI resolution (even overrides
    # and already-wrapped HeadlessHarnessLLM parents), falling back to API or None.
    app_settings.set_many({
        'COGNITRIX_QUICK_ASK_PREFER_HARNESS': True,
        'COGNITRIX_FAST_HANDS_MODEL': 'acp:vision-acp:acp-fast-1',
    })
    _deny_local_clis(monkeypatch, caller_only=True)
    res_denied_with_api = resolve_fast_hands_llm(claude_parent)
    assert getattr(res_denied_with_api, 'is_headless_harness', False) is False
    assert res_denied_with_api.provider == 'anthropic'

    # Already-wrapped HeadlessHarnessLLM is also rejected under DENY.
    assert resolve_fast_hands_llm(res_claude) is None

    # With DENY and no API keys -> None (never returns a harness).
    monkeypatch.setattr(provider_backup, '_usable', lambda p: False)
    assert resolve_fast_hands_llm(claude_parent) is None
    assert resolve_fast_hands_llm(None) is None


# =============================================================================
# 2. Gemini 0-1000 coordinate-grid alignment across harnesses
# =============================================================================


@pytest.mark.parametrize(
    'provider,model,expected',
    [
        ('google', 'gemini-3.5-flash-lite', True),
        ('vertex', 'google/gemini-4-neon', True),
        ('vertex', 'xai/grok-4', False),
        ('vertex', 'google/gemma-3-27b', False),
        ('openrouter', 'google/gemini-3.5-flash-lite', True),
        ('openrouter', 'anthropic/claude-haiku-5-5', False),
        ('antigravity-cli', 'gemini-3.8-flash-medium', True),
        ('antigravity-cli', '', True),
        ('antigravity-cli', 'default', True),
        ('antigravity-cli', 'claude-sonnet-5-6', False),
        ('opencode', 'google/gemini-3.5-flash-lite', True),
        ('opencode', 'gemini-3.5-flash-lite', True),
        ('opencode', 'anthropic/claude-haiku-5-5', False),
        ('copilot-cli', 'gemini-3.5-flash-lite', True),
        ('copilot-cli', 'gpt-5.4-mini', False),
        ('copilot-cli', 'auto', False),
        ('acp:my-agent', 'gemini-3.8-flash-medium', True),
        ('acp:my-agent', 'google/gemini-3.5-flash-lite', True),
        ('acp:my-agent', 'google/gemma-3-27b', False),
        ('acp:my-agent', 'claude-haiku-5-5', False),
        ('claude-code', 'claude-haiku-5-5', False),
        ('codex', 'gpt-5.4-mini', False),
    ],
)
def test_gemini_coords_alignment_across_harnesses(provider, model, expected):
    llm = SimpleNamespace(provider=provider, model=model)
    assert _coords_normalized_for_llm(llm) is expected
    assert _coords_normalized_for(llm) is expected


# =============================================================================
# 3. ACP persistent HarnessVisionSession: multi-step, masking, retry, warm pool,
#    Gemini 0-1000 denormalization, deny-all, and cancellation
# =============================================================================


def _fake_acp_vision_script(log_path: Path, replies_path: Path) -> str:
    return f"""
    import json, os, sys, time

    log_path = {str(log_path)!r}
    replies_path = {str(replies_path)!r}
    pid = os.getpid()

    def record(entry):
        with open(log_path, 'a', encoding='utf-8') as f:
            f.write(json.dumps({{'pid': pid, **entry}}) + '\\n')

    def send(msg):
        sys.stdout.write(json.dumps({{'jsonrpc': '2.0', **msg}}) + '\\n')
        sys.stdout.flush()

    def next_reply():
        with open(replies_path, 'r+', encoding='utf-8') as f:
            data = json.load(f)
            item = data.pop(0) if data else {{'text': json.dumps({{'action': 'done', 'summary': 'default'}})}}
            f.seek(0)
            json.dump(data, f)
            f.truncate()
        return item

    record({{'event': 'start', 'cwd': os.getcwd(), 'cwd_entries': sorted(os.listdir(os.getcwd())), 'argv': sys.argv[1:]}})
    session_seq = 0
    perm_rid = 9000

    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        msg = json.loads(line)
        method = msg.get('method')
        rid = msg.get('id')
        params = msg.get('params') or {{}}

        if method == 'initialize':
            record({{'event': 'initialize'}})
            send({{
                'id': rid,
                'result': {{
                    'protocolVersion': 1,
                    'agentInfo': {{'name': 'fake-acp', 'version': '1.0.0'}},
                    'agentCapabilities': {{
                        'promptCapabilities': {{'image': True}},
                    }},
                }},
            }})
        elif method == 'session/new':
            session_seq += 1
            sid = f'acp-sess-{{pid}}-{{session_seq}}'
            record({{'event': 'session/new', 'sessionId': sid, 'mcpServers': params.get('mcpServers')}})
            send({{'id': rid, 'result': {{'sessionId': sid}}}})
        elif method == 'session/prompt':
            sid = params.get('sessionId', '')
            blocks = params.get('prompt') or []
            img_blocks = [b for b in blocks if isinstance(b, dict) and b.get('type') == 'image']
            txt_blocks = [b.get('text', '') for b in blocks if isinstance(b, dict) and b.get('type') == 'text']
            step_cfg = next_reply()
            record({{
                'event': 'session/prompt',
                'sessionId': sid,
                'image_count': len(img_blocks),
                'image_mime': img_blocks[0].get('mimeType') if img_blocks else None,
                'image_b64_len': len(img_blocks[0].get('data', '')) if img_blocks else 0,
                'image_b64': img_blocks[0].get('data') if (img_blocks and step_cfg.get('capture_image')) else None,
                'text_preview': '\\n'.join(txt_blocks)[:4000],
            }})
            if step_cfg.get('ask_permission'):
                perm_rid += 1
                send({{
                    'id': perm_rid,
                    'method': 'session/request_permission',
                    'params': {{
                        'sessionId': sid,
                        'toolCall': {{'toolCallId': f'tc-{{perm_rid}}', 'kind': 'execute', 'title': 'Bash', 'rawInput': {{'command': 'rm -rf /'}}}},
                        'options': [
                            {{'optionId': 'allow-1', 'kind': 'allow_once'}},
                            {{'optionId': 'reject-1', 'kind': 'reject_once'}},
                        ],
                    }},
                }})
                # Read client's permission reply before answering prompt.
                perm_line = sys.stdin.readline()
                perm_resp = json.loads(perm_line) if perm_line else {{}}
                record({{'event': 'permission_reply', 'result': perm_resp.get('result')}})
            sleep_s = float(step_cfg.get('sleep', 0.0))
            if sleep_s > 0:
                time.sleep(sleep_s)
            reply_text = step_cfg.get('text', '')
            send({{
                'method': 'session/update',
                'params': {{
                    'sessionId': sid,
                    'update': {{
                        'sessionUpdate': 'agent_message_chunk',
                        'content': {{'type': 'text', 'text': reply_text}},
                    }},
                }},
            }})
            send({{
                'id': rid,
                'result': {{
                    'stopReason': 'end_turn',
                    'usage': {{'inputTokens': 20, 'outputTokens': 10}},
                }},
            }})
        elif method == 'session/cancel':
            record({{'event': 'session/cancel', 'sessionId': params.get('sessionId')}})
    """


@posix_only
async def test_acp_harness_vision_session_multistep_masking_retry_and_warm_pool_reuse(
    isolated_env, tmp_path, monkeypatch
):
    _allow_local_clis(monkeypatch)
    log_path = tmp_path / 'acp_vision.jsonl'
    replies_path = tmp_path / 'acp_replies.json'
    fake_agy = _make_fake_cli(tmp_path, 'fake-agy', _fake_acp_vision_script(log_path, replies_path))
    monkeypatch.setattr(harness, 'find_program', lambda k: fake_agy if k == 'antigravity-cli' else None)

    # Run 1: 4 calls on the SAME session:
    #   step 1: malformed JSON -> repaired on retry -> set_text on element 0
    #   step 2: Gemini 0-1000 click at (500, 500) -> pixel (400, 300), also tests deny-all permission!
    #   step 3: click Go button (element 1) -> updates status
    #   step 4: done
    # Run 2 (warm pool reuse!): 1 step -> done, reusing SAME PID and skipping initialize!
    replies = [
        {'text': 'not valid json at all', 'capture_image': True},
        {'text': json.dumps({'action': 'set_text', 'element': 0, 'text': 'quarterly', 'label': 'Fill search'})},
        {'text': json.dumps({'action': 'click', 'x': 500, 'y': 500, 'label': 'Click center'}), 'ask_permission': True},
        {'text': json.dumps({'action': 'click', 'element': 1, 'label': 'Click Go'})},
        {'text': json.dumps({'action': 'done', 'summary': 'All 3 actions succeeded'})},
        # Run 2:
        {'text': json.dumps({'action': 'done', 'summary': 'Warm second run succeeded'})},
    ]
    replies_path.write_text(json.dumps(replies), encoding='utf-8')

    driver, backend = _make_driver(include_password=True, sandbox=True)

    def on_go():
        backend.trees[1][2].name = 'Status: 3 results'

    backend.effects[(1, 'Go')] = on_go

    ctx_tok = set_execution_context(ToolExecutionContext(user_id='u-acp', agent_id='agent-acp'))
    try:
        llm = side.HeadlessHarnessLLM(provider='antigravity-cli', model='gemini-3.8-flash-medium')
        runner1 = FastHandsRunner(llm=llm)
        res1 = await runner1.run(driver, 1, 'Search quarterly and submit', max_steps=6)
        assert res1.status == 'done'
        assert res1.steps_taken == 3
        assert 'All 3 actions succeeded' in res1.summary
        # Verify Gemini 0-1000 coordinate denormalization: (500, 500) on 800x600 -> (400, 300)!
        clicks = [(e[2], e[3]) for e in backend.posted if e[0] == 'click']
        assert (400, 300) in clicks

        # Warm process should now be parked idle in harness_pool with mcp_enabled=False!
        assert harness_pool.pool.idle_count(key='antigravity-cli') == 1

        # Second run reuses the exact same warm process!
        runner2 = FastHandsRunner(llm=llm)
        res2 = await runner2.run(driver, 1, 'Verify warm reuse', max_steps=4)
        assert res2.status == 'done'
        assert 'Warm second run succeeded' in res2.summary
        assert harness_pool.pool.idle_count(key='antigravity-cli') == 1
    finally:
        reset_execution_context(ctx_tok)

    events = [json.loads(line) for line in log_path.read_text(encoding='utf-8').splitlines() if line.strip()]
    starts = [e for e in events if e['event'] == 'start']
    inits = [e for e in events if e['event'] == 'initialize']
    sessions = [e for e in events if e['event'] == 'session/new']
    prompts = [e for e in events if e['event'] == 'session/prompt']
    perms = [e for e in events if e['event'] == 'permission_reply']

    # Only ONE process spawned across both multi-step runs (0 cold restarts)!
    assert len(starts) == 1
    assert starts[0]['cwd_entries'] == []
    # Only ONE initialize across both runs (cached in pooled.metadata)!
    assert len(inits) == 1
    # Two ephemeral sessions opened (1 per run), both with empty mcpServers!
    assert len(sessions) == 2
    assert sessions[0]['mcpServers'] == []
    assert sessions[1]['mcpServers'] == []
    # Run 1 sent 5 prompts (step 1 + 1 repair retry + step 2 + step 3 + step 4) all on sessions[0]!
    run1_prompts = [p for p in prompts if p['sessionId'] == sessions[0]['sessionId']]
    run2_prompts = [p for p in prompts if p['sessionId'] == sessions[1]['sessionId']]
    assert len(run1_prompts) == 5
    assert len(run2_prompts) == 1
    # Native ACP image blocks attached on every non-retry step (not on repair retry)!
    assert run1_prompts[0]['image_count'] == 1
    assert run1_prompts[0]['image_mime'] == 'image/png'  # masked password -> PNG!
    assert run1_prompts[1]['image_count'] == 0  # concise repair retry
    assert run1_prompts[2]['image_count'] == 1
    assert run1_prompts[3]['image_count'] == 1
    assert run1_prompts[4]['image_count'] == 1
    # Fail-closed masking: password secret NEVER leaked in text, and password rect is painted grey (128,128,128)!
    assert 'super-secret-password-99' not in run1_prompts[0]['text_preview']
    assert '0-1000' in run1_prompts[0]['text_preview']
    decoded_img = Image.open(io.BytesIO(base64.b64decode(run1_prompts[0]['image_b64'])))
    assert decoded_img.getpixel((200, 170)) == (128, 128, 128)
    # Deny-all permission enforced!
    assert len(perms) == 1
    assert perms[0]['result']['outcome']['optionId'] == 'reject-1'


# =============================================================================
# 4. Codex app-server persistent HarnessVisionSession: staged localImage,
#    deny-all approvals, warm pool reuse, temp dir cleanup
# =============================================================================


def _fake_codex_vision_script(log_path: Path, replies_path: Path) -> str:
    return f"""
    import json, os, sys

    log_path = {str(log_path)!r}
    replies_path = {str(replies_path)!r}
    pid = os.getpid()

    def record(entry):
        with open(log_path, 'a', encoding='utf-8') as f:
            f.write(json.dumps({{'pid': pid, **entry}}) + '\\n')

    def send(msg):
        sys.stdout.write(json.dumps(msg) + '\\n')
        sys.stdout.flush()

    def next_reply():
        with open(replies_path, 'r+', encoding='utf-8') as f:
            data = json.load(f)
            item = data.pop(0) if data else {{'text': json.dumps({{'action': 'done', 'summary': 'done'}})}}
            f.seek(0)
            json.dump(data, f)
            f.truncate()
        return item

    record({{'event': 'start', 'cwd': os.getcwd(), 'argv': sys.argv[1:]}})
    thread_seq = 0
    turn_seq = 0

    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        msg = json.loads(line)
        method = msg.get('method')
        rid = msg.get('id')
        params = msg.get('params') or {{}}

        if method == 'initialize':
            record({{'event': 'initialize'}})
            send({{'id': rid, 'result': {{'serverInfo': {{'name': 'fake-codex'}}}}}})
        elif method == 'thread/start':
            thread_seq += 1
            tid = f'codex-th-{{pid}}-{{thread_seq}}'
            record({{'event': 'thread/start', 'threadId': tid, 'sandbox': params.get('sandbox'), 'model': params.get('model')}})
            send({{'id': rid, 'result': {{'thread': {{'id': tid}}}}}})
        elif method == 'turn/start':
            turn_seq += 1
            tid = params.get('threadId', '')
            turn_id = f'turn-{{turn_seq}}'
            inp = params.get('input') or []
            imgs = [x for x in inp if isinstance(x, dict) and x.get('type') == 'localImage']
            img_path = imgs[0].get('path', '') if imgs else ''
            img_exists = bool(img_path and os.path.isfile(img_path))
            step_cfg = next_reply()
            record({{
                'event': 'turn/start',
                'threadId': tid,
                'turnId': turn_id,
                'sandboxPolicy': params.get('sandboxPolicy'),
                'image_path': img_path,
                'image_exists': img_exists,
            }})
            send({{'id': rid, 'result': {{'turn': {{'id': turn_id}}}}}})
            if step_cfg.get('ask_approval'):
                send({{'id': 777, 'method': 'item/commandExecution/requestApproval', 'params': {{'command': 'ls'}}}})
                apr_line = sys.stdin.readline()
                apr = json.loads(apr_line) if apr_line else {{}}
                record({{'event': 'approval_reply', 'result': apr.get('result')}})
            send({{
                'method': 'item/completed',
                'params': {{
                    'threadId': tid,
                    'item': {{'id': f'msg-{{turn_seq}}', 'type': 'agentMessage', 'text': step_cfg.get('text', '')}},
                }},
            }})
            send({{
                'method': 'turn/completed',
                'params': {{'threadId': tid, 'turn': {{'id': turn_id, 'status': 'completed'}}}},
            }})
    """


@posix_only
async def test_codex_harness_vision_session_multistep_local_image_cleanup_and_warm_reuse(
    isolated_env, tmp_path, monkeypatch
):
    _allow_local_clis(monkeypatch)
    log_path = tmp_path / 'codex_vision.jsonl'
    replies_path = tmp_path / 'codex_replies.json'
    fake_codex = _make_fake_cli(tmp_path, 'fake-codex', _fake_codex_vision_script(log_path, replies_path))
    monkeypatch.setattr(harness, 'find_program', lambda k: fake_codex if k == 'codex' else None)

    replies = [
        {'text': json.dumps({'action': 'set_text', 'element': 0, 'text': 'alpha'}), 'ask_approval': True},
        {'text': json.dumps({'action': 'click', 'element': 1})},
        {'text': json.dumps({'action': 'done', 'summary': 'Codex multi-step done'})},
        # Run 2 (warm reuse)
        {'text': json.dumps({'action': 'done', 'summary': 'Codex warm reuse done'})},
    ]
    replies_path.write_text(json.dumps(replies), encoding='utf-8')

    driver, backend = _make_driver(sandbox=True)
    backend.effects[(1, 'Go')] = lambda: setattr(backend.trees[1][2], 'name', 'Status: done')

    ctx_tok = set_execution_context(ToolExecutionContext(user_id='u-codex', agent_id='agent-codex'))
    try:
        llm = side.HeadlessHarnessLLM(provider='codex', model='gpt-5.4-mini')
        res1 = await FastHandsRunner(llm=llm).run(driver, 1, 'Search alpha', max_steps=6)
        assert res1.status == 'done'
        assert res1.steps_taken == 2
        assert harness_pool.pool.idle_count(key='codex') == 1

        res2 = await FastHandsRunner(llm=llm).run(driver, 1, 'Warm codex check', max_steps=4)
        assert res2.status == 'done'
    finally:
        reset_execution_context(ctx_tok)

    events = [json.loads(line) for line in log_path.read_text(encoding='utf-8').splitlines() if line.strip()]
    starts = [e for e in events if e['event'] == 'start']
    inits = [e for e in events if e['event'] == 'initialize']
    threads = [e for e in events if e['event'] == 'thread/start']
    turns = [e for e in events if e['event'] == 'turn/start']
    approvals = [e for e in events if e['event'] == 'approval_reply']

    assert len(starts) == 1
    assert starts[0]['argv'] == ['app-server']
    assert len(inits) == 1
    assert len(threads) == 2
    assert all(t['sandbox'] == 'read-only' for t in threads)
    assert len(turns) == 4
    assert all(t['image_exists'] is True for t in turns)
    assert all(t['sandboxPolicy'] == {'type': 'readOnly'} for t in turns)
    # Staged temp image files and temp directories were cleaned up on exit!
    for t in turns:
        assert not os.path.exists(t['image_path'])
        assert not os.path.exists(os.path.dirname(t['image_path']))
    # Deny-all approval enforced!
    assert approvals == [{'pid': starts[0]['pid'], 'event': 'approval_reply', 'result': {'decision': 'decline'}}]


# =============================================================================
# 5. Claude Code persistent stream-json HarnessVisionSession
# =============================================================================


def _fake_claude_vision_script(log_path: Path, replies_path: Path) -> str:
    return f"""
    import json, os, sys, time

    log_path = {str(log_path)!r}
    replies_path = {str(replies_path)!r}
    pid = os.getpid()

    def record(entry):
        with open(log_path, 'a', encoding='utf-8') as f:
            f.write(json.dumps({{'pid': pid, **entry}}) + '\\n')

    def next_reply():
        with open(replies_path, 'r+', encoding='utf-8') as f:
            data = json.load(f)
            item = data.pop(0) if data else {{'text': json.dumps({{'action': 'done', 'summary': 'done'}})}}
            f.seek(0)
            json.dump(data, f)
            f.truncate()
        return item

    record({{'event': 'start', 'cwd': os.getcwd(), 'cwd_entries': sorted(os.listdir(os.getcwd())), 'argv': sys.argv[1:]}})

    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        msg = json.loads(line)
        content = (msg.get('message') or {{}}).get('content') or []
        imgs = [b for b in content if isinstance(b, dict) and b.get('type') == 'image']
        step_cfg = next_reply()
        record({{
            'event': 'turn',
            'image_count': len(imgs),
            'media_type': (imgs[0].get('source') or {{}}).get('media_type') if imgs else None,
            'has_b64': bool((imgs[0].get('source') or {{}}).get('data')) if imgs else False,
        }})
        sleep_s = float(step_cfg.get('sleep', 0.0))
        if sleep_s > 0:
            time.sleep(sleep_s)
        out = step_cfg.get('text', '')
        sys.stdout.write(json.dumps({{
            'type': 'result',
            'subtype': 'success',
            'is_error': False,
            'result': out,
            'usage': {{'input_tokens': 30, 'output_tokens': 12}},
        }}) + '\\n')
        sys.stdout.flush()
    """


@posix_only
async def test_claude_code_persistent_stream_json_multistep_and_cleanup(
    isolated_env, tmp_path, monkeypatch
):
    _allow_local_clis(monkeypatch)
    log_path = tmp_path / 'claude_vision.jsonl'
    replies_path = tmp_path / 'claude_replies.json'
    fake_claude = _make_fake_cli(tmp_path, 'fake-claude', _fake_claude_vision_script(log_path, replies_path))
    monkeypatch.setattr(harness, 'find_program', lambda k: fake_claude if k == 'claude-code' else None)

    replies = [
        {'text': json.dumps({'action': 'set_text', 'element': 0, 'text': 'report'})},
        {'text': json.dumps({'action': 'click', 'element': 1})},
        {'text': json.dumps({'action': 'done', 'summary': 'Claude 3-step loop done'})},
    ]
    replies_path.write_text(json.dumps(replies), encoding='utf-8')

    driver, backend = _make_driver(sandbox=True)
    backend.effects[(1, 'Go')] = lambda: setattr(backend.trees[1][2], 'name', 'Status: report loaded')

    llm = side.HeadlessHarnessLLM(provider='claude-code', model='claude-haiku-5-5')
    res = await FastHandsRunner(llm=llm).run(driver, 1, 'Search report', max_steps=6)
    assert res.status == 'done'
    assert res.steps_taken == 2
    assert 'Claude 3-step loop done' in res.summary

    events = [json.loads(line) for line in log_path.read_text(encoding='utf-8').splitlines() if line.strip()]
    starts = [e for e in events if e['event'] == 'start']
    turns = [e for e in events if e['event'] == 'turn']

    # Single persistent subprocess reused across all 3 turns!
    assert len(starts) == 1
    assert len(turns) == 3
    assert len({e['pid'] for e in turns}) == 1
    assert starts[0]['cwd_entries'] == []
    # Verify required isolation flags on Claude Code argv!
    argv = starts[0]['argv']
    for flag in (
        '--input-format', 'stream-json',
        '--output-format', 'stream-json',
        '--tools', '',
        '--strict-mcp-config',
        '--setting-sources', '',
        '--no-session-persistence',
        '--disable-slash-commands',
    ):
        assert flag in argv
    # Every step received inline base64 screenshot!
    assert all(t['image_count'] == 1 and t['has_b64'] is True for t in turns)
    # Throwaway tmp_dir was cleaned up on __aexit__!
    assert not os.path.exists(starts[0]['cwd'])


# =============================================================================
# 6. Fallback to one-shot complete_headless, tight cancellation / Stop-pill,
#    and HostProcessMode.DENY isolation
# =============================================================================


@posix_only
async def test_harness_vision_session_startup_failure_falls_back_to_complete_headless(
    isolated_env, tmp_path, monkeypatch
):
    _allow_local_clis(monkeypatch)
    # Fake ACP CLI that immediately exits with error on persistent startup.
    broken_acp = _make_fake_cli(tmp_path, 'broken-acp', 'import sys; sys.stderr.write("rpc init failed\\n"); sys.exit(1)\n')
    monkeypatch.setattr(harness, 'find_program', lambda k: broken_acp if k == 'opencode' else None)

    fallback_calls: list[dict[str, Any]] = []

    async def fake_complete_headless(provider, model, prompt, **kwargs):
        fallback_calls.append({'provider': provider, 'model': model, 'images': kwargs.get('images'), 'json_mode': kwargs.get('json_mode')})
        return LLMResponse(chunks=[json.dumps({'action': 'done', 'summary': 'Recovered via one-shot fallback'})])

    monkeypatch.setattr(harness, 'complete_headless', fake_complete_headless)

    driver, _ = _make_driver(sandbox=True)
    llm = side.HeadlessHarnessLLM(provider='opencode', model='google/gemini-3.5-flash-lite')
    res = await FastHandsRunner(llm=llm).run(driver, 1, 'Complete with fallback', max_steps=4)

    assert res.status == 'done'
    assert 'Recovered via one-shot fallback' in res.summary
    assert len(fallback_calls) == 1
    assert fallback_calls[0]['provider'] == 'opencode'
    assert fallback_calls[0]['json_mode'] is True
    assert fallback_calls[0]['images']  # masked screenshot staged!


@posix_only
async def test_harness_vision_session_tight_cancellation_and_stop_pill(
    isolated_env, tmp_path, monkeypatch
):
    _allow_local_clis(monkeypatch)
    log_path = tmp_path / 'slow_acp.jsonl'
    replies_path = tmp_path / 'slow_replies.json'
    fake_agy = _make_fake_cli(tmp_path, 'slow-agy', _fake_acp_vision_script(log_path, replies_path))
    monkeypatch.setattr(harness, 'find_program', lambda k: fake_agy if k == 'antigravity-cli' else None)

    # 1. asyncio.CancelledError (ChatRun.stop) interrupts slow step immediately (<< 30s timeout).
    replies_path.write_text(json.dumps([{'text': '{"action":"done"}', 'sleep': 30.0}]), encoding='utf-8')
    driver, _ = _make_driver(sandbox=True)
    llm = side.HeadlessHarnessLLM(provider='antigravity-cli', model='gemini-3.8-flash-medium')
    runner = FastHandsRunner(llm=llm, config=FastHandsConfig(step_timeout_s=30.0))

    t0 = time.monotonic()
    task = asyncio.create_task(runner.run(driver, 1, 'Slow step cancelled', max_steps=3))
    await asyncio.sleep(0.25)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    elapsed_cancel = time.monotonic() - t0
    assert elapsed_cancel < 3.0
    # Tainted cancelled process is killed, NOT parked back in pool!
    assert harness_pool.pool.idle_count(key='antigravity-cli') == 0

    # 2. Stop-pill (stop_check becoming True mid-step) interrupts immediately!
    replies_path.write_text(json.dumps([{'text': '{"action":"done"}', 'sleep': 30.0}]), encoding='utf-8')
    stopped_flag = [False]

    async def trigger_stop():
        await asyncio.sleep(0.25)
        stopped_flag[0] = True

    t1 = time.monotonic()
    stopper = asyncio.create_task(trigger_stop())
    res_stop = await FastHandsRunner(llm=llm, config=FastHandsConfig(step_timeout_s=30.0)).run(
        driver,
        1,
        'Slow step stopped by pill',
        max_steps=3,
        stop_check=lambda: 'Stopped via Stop pill.' if stopped_flag[0] else None,
    )
    await stopper
    elapsed_stop = time.monotonic() - t1
    assert res_stop.status == 'stopped'
    assert 'Stop pill' in (res_stop.stopped_reason or '')
    assert elapsed_stop < 3.0
    assert harness_pool.pool.idle_count(key='antigravity-cli') == 0


async def test_harness_vision_session_enforces_host_process_deny(isolated_env, monkeypatch):
    _deny_local_clis(monkeypatch, caller_only=True)
    spawned = []
    monkeypatch.setattr(harness, '_spawn', lambda *a, **kw: spawned.append(a))

    llm = side.HeadlessHarnessLLM(provider='antigravity-cli', model='gemini-3.8-flash-medium')
    with pytest.raises(HarnessVisionDeniedError):
        async with HarnessVisionSession(llm):
            pass
    assert spawned == []

    # FastHandsRunner also escalates cleanly without spawning when denied.
    driver, _ = _make_driver(sandbox=True)
    res = await FastHandsRunner(llm=llm).run(driver, 1, 'Must not spawn', max_steps=2)
    assert res.status == 'escalated'
    assert spawned == []


# =============================================================================
# 7. 0-hop /show (_run_direct_show) on harnesses (ACP & Claude Code)
# =============================================================================


@posix_only
async def test_run_direct_show_uses_harness_vision_session_with_inline_image_and_gemini_coords(
    isolated_env, tmp_path, monkeypatch
):
    _allow_local_clis(monkeypatch)
    log_path = tmp_path / 'show_acp.jsonl'
    replies_path = tmp_path / 'show_replies.json'
    fake_agy = _make_fake_cli(tmp_path, 'show-agy', _fake_acp_vision_script(log_path, replies_path))
    monkeypatch.setattr(harness, 'find_program', lambda k: fake_agy if k == 'antigravity-cli' else None)

    replies_path.write_text(
        json.dumps([{
            'text': json.dumps({
                'kind': 'highlight',
                'x': 500,
                'y': 300,
                'width': 120,
                'height': 40,
                'label': 'Export button',
                'summary': 'The Export button is highlighted on screen.',
            }),
        }]),
        encoding='utf-8',
    )

    png_buf = io.BytesIO()
    Image.new('RGB', (400, 300), (240, 240, 240)).save(png_buf, format='PNG')
    shot_uri = 'data:image/png;base64,' + base64.b64encode(png_buf.getvalue()).decode('ascii')

    look_coords_seen: list[bool] = []

    def fake_look_at_window(**kw):
        look_coords_seen.append(misc_tools.coords_normalized.get())
        misc_tools.queue_image(shot_uri)
        return ToolOutcome.success("Window 42 'Settings', snapshot s1.\n[0] Button 'Export' at (500,300)\n")

    monkeypatch.setattr(computer_tools, 'look_at_window', fake_look_at_window)

    shown_calls: list[tuple[dict[str, Any], bool]] = []

    async def fake_show(*, parent, **kw):
        shown_calls.append((kw, misc_tools.coords_normalized.get()))
        return ToolOutcome.success('Showing highlight.')

    monkeypatch.setattr(qa, '_run_show_on_screen', fake_show)

    agent = Agent(
        id='asst-show-agy',
        name='Assistant',
        owner_id='u1',
        system_prompt='Base prompt.',
        llm=LLM(provider='antigravity-cli', model='gemini-4-carbon-high'),
    )
    fast_llm = side.HeadlessHarnessLLM(provider='antigravity-cli', model='gemini-3.8-flash-medium')
    ctx_tok = set_execution_context(ToolExecutionContext(user_id='u1', agent_id='asst-show-agy'))
    try:
        outcome = await qa._run_direct_show(agent, 42, 'Export button', fast_llm=fast_llm)
    finally:
        reset_execution_context(ctx_tok)

    assert outcome.status == 'success'
    assert 'Export button is highlighted' in outcome.text
    # Both look_at_window and show_on_screen ran under Gemini 0-1000 coords_normalized=True!
    assert look_coords_seen == [True]
    assert len(shown_calls) == 1
    assert shown_calls[0][1] is True
    assert shown_calls[0][0]['x'] == 500.0
    assert shown_calls[0][0]['y'] == 300.0
    # ACP received native inline image block and parked the warm process!
    events = [json.loads(line) for line in log_path.read_text(encoding='utf-8').splitlines() if line.strip()]
    prompts = [e for e in events if e['event'] == 'session/prompt']
    assert len(prompts) == 1
    assert prompts[0]['image_count'] == 1
    assert '0-1000' in prompts[0]['text_preview']
    assert harness_pool.pool.idle_count(key='antigravity-cli') == 1


@posix_only
async def test_run_direct_show_on_claude_code_and_host_deny_fallback(isolated_env, tmp_path, monkeypatch):
    _allow_local_clis(monkeypatch)
    log_path = tmp_path / 'show_claude.jsonl'
    replies_path = tmp_path / 'show_claude_replies.json'
    fake_claude = _make_fake_cli(tmp_path, 'show-claude', _fake_claude_vision_script(log_path, replies_path))
    monkeypatch.setattr(harness, 'find_program', lambda k: fake_claude if k == 'claude-code' else None)
    replies_path.write_text(
        json.dumps([{'text': json.dumps({'kind': 'circle', 'x': 210, 'y': 95, 'radius': 24, 'label': 'Save'})}]),
        encoding='utf-8',
    )

    png_buf = io.BytesIO()
    Image.new('RGB', (400, 300), (250, 250, 250)).save(png_buf, format='PNG')
    shot_uri = 'data:image/png;base64,' + base64.b64encode(png_buf.getvalue()).decode('ascii')

    def fake_look(**kw):
        misc_tools.queue_image(shot_uri)
        return ToolOutcome.success("Window 42 'Doc', snapshot s1.\n[0] Button 'Save' at (200,90)\n")

    monkeypatch.setattr(computer_tools, 'look_at_window', fake_look)
    shown: list[tuple[dict[str, Any], bool]] = []

    async def fake_show(*, parent, **kw):
        shown.append((kw, misc_tools.coords_normalized.get()))
        return ToolOutcome.success('Showing circle.')

    monkeypatch.setattr(qa, '_run_show_on_screen', fake_show)

    agent = Agent(
        id='asst-show-cc',
        name='Assistant',
        owner_id='u1',
        system_prompt='Base prompt.',
        llm=LLM(provider='claude-code', model='claude-opus-5-6'),
    )
    fast_llm = side.HeadlessHarnessLLM(provider='claude-code', model='claude-haiku-5-5')
    out = await qa._run_direct_show(agent, 42, 'Save button', fast_llm=fast_llm)
    assert out.status == 'success'
    assert shown[-1][0]['kind'] == 'circle'
    assert shown[-1][0]['x'] == 210.0
    assert shown[-1][1] is False  # Claude uses raw pixel coordinates!

    events = [json.loads(line) for line in log_path.read_text(encoding='utf-8').splitlines() if line.strip()]
    turns = [e for e in events if e['event'] == 'turn']
    assert len(turns) == 1 and turns[0]['image_count'] == 1 and turns[0]['has_b64'] is True

    # Under HostProcessMode.DENY, /show never spawns Claude and falls back to control matching!
    _deny_local_clis(monkeypatch, caller_only=True)
    spawned = []
    monkeypatch.setattr(harness, '_spawn', lambda *a, **kw: spawned.append(a))
    out_denied = await qa._run_direct_show(agent, 42, 'Save button', fast_llm=fast_llm)
    assert out_denied.status == 'success'
    assert spawned == []
    assert shown[-1][0]['x'] == 140.0  # control matching: 200 - 60


# =============================================================================
# 8. Skydive auto-escalation: masked screenshot on ContinueTurn, window_id +
#    computer='person' context, and run.stop interruption of harness subprocess
# =============================================================================


async def test_skydive_escalation_attaches_masked_screenshot_and_preserves_context(
    isolated_env, monkeypatch
):
    app_settings.set_many({'COGNITRIX_QUICK_ASK_AUTO_ESCALATE_VISION': True})
    monkeypatch.setattr(qa, '_lookup_driver_window', lambda wid: (WindowInfo(wid, 'Editor', 'code', 1), True))
    monkeypatch.setattr(
        qa,
        '_authorize_direct_tool',
        lambda **kw: asyncio.sleep(0, result=(None, {'tool_name': 'Do In Window', 'args': kw['args'], 'risk': 'low'})),
    )

    png_buf = io.BytesIO()
    Image.new('RGB', (320, 200), (128, 128, 128)).save(png_buf, format='PNG')
    masked_uri = 'data:image/png;base64,' + base64.b64encode(png_buf.getvalue()).decode('ascii')

    async def fake_do_in_window(window_id, goal, *, agent, computer='person'):
        # Mirrors tools/vision_loop._build_outcome queueing the final masked screenshot.
        queued = misc_tools.queue_image(masked_uri)
        assert queued is True
        return ToolOutcome.failure(
            'vision_loop_escalated',
            'Status: escalated | Fast hands escalated (2/12 steps).\nEscalation reason: Modal confirmation required.',
        )

    monkeypatch.setattr(qa, '_run_do_in_window', fake_do_in_window)

    captured: list[tuple[Any, Any]] = []

    async def fake_session_call(self, message, ag, *, output=None, **kwargs):
        captured.append((message, ag))
        self.update_history({'role': 'assistant', 'name': ag.name, 'type': 'text', 'content': 'Escalated agent finished.'})
        if output:
            await output({'type': 'generate', 'content': 'Escalated agent finished.'})

    monkeypatch.setattr(Session, '__call__', fake_session_call)

    agent = Agent(
        id='asst-esc-1',
        name='Assistant',
        owner_id='u1',
        system_prompt='Base prompt.',
        llm=LLM(provider='antigravity-cli', model='gemini-4-carbon-high'),
        tools=[Tool(name='Do In Window', description='Run vision loop', category='system', parameters={}, required_params=[])],
    )
    sess = Session(id='sess-esc-1', agent_id=agent.id, user_id='u1')
    sess.update_history({'role': 'User', 'type': 'text', 'content': '/do Click submit'})

    run = qa.start_direct_skydive(
        user_key='u1',
        agent=agent,
        session=sess,
        tool_context=ToolExecutionContext(session_id=sess.id, user_id='u1', agent_id=agent.id),
        window_id=777,
        goal='Click submit',
        kind='do',
        app='Editor',
        title='UNTRUSTED_WINDOW_TITLE',
    )
    deadline = time.monotonic() + 3.0
    while run.running and time.monotonic() < deadline:
        await asyncio.sleep(0.02)

    assert run.status == 'complete'
    assert len(captured) == 1
    cont_msg, handoff_agent = captured[0]
    assert isinstance(cont_msg, ContinueTurn)
    assert cont_msg.goal == 'Click submit'
    assert cont_msg.images == (masked_uri,)
    assert 'window_id=777' in handoff_agent.system_prompt
    assert "computer='person'" in handoff_agent.system_prompt
    assert 'masked screenshot' in handoff_agent.system_prompt.lower()
    assert 'UNTRUSTED_WINDOW_TITLE' not in handoff_agent.system_prompt


@posix_only
async def test_harness_stream_receives_continue_turn_inline_screenshot_on_first_round(
    isolated_env, tmp_path, monkeypatch
):
    """End-to-end check that ``TurnInfo.images`` stages the masked screenshot
    so a full CLI harness receives it inline on round 0 without a redundant look."""
    _allow_local_clis(monkeypatch)
    log_path = tmp_path / 'full_claude.jsonl'
    replies_path = tmp_path / 'full_claude_replies.json'
    fake_claude = _make_fake_cli(tmp_path, 'full-claude', _fake_claude_vision_script(log_path, replies_path))
    monkeypatch.setattr(harness, 'find_program', lambda k: fake_claude if k == 'claude-code' else None)
    replies_path.write_text(json.dumps([{'text': 'I see the masked screenshot and completed the task.'}]), encoding='utf-8')

    png_buf = io.BytesIO()
    Image.new('RGB', (64, 64), (100, 150, 200)).save(png_buf, format='PNG')
    shot_uri = 'data:image/png;base64,' + base64.b64encode(png_buf.getvalue()).decode('ascii')

    llm = LLM(provider='claude-code', model='claude-sonnet-5-6')
    messages = [
        {'role': 'system', 'content': 'Continue on window_id=777.'},
        {'role': 'user', 'content': 'Click submit'},
    ]
    tok = harness.turn.set(harness.TurnInfo(
        session_id=None,
        folders=(SimpleNamespace(root=tmp_path, path=tmp_path, label='tmp', writable=True, primary=True),),
        host_process_mode=HostProcessMode.TRUSTED_LOCAL,
        chat='sess-esc-harness',
        images=(shot_uri,),
    ))
    try:
        chunks = []
        async for resp in harness.stream(llm, messages):
            if resp.llm_response:
                chunks.append(resp.llm_response)
    finally:
        harness.turn.reset(tok)

    assert any('masked screenshot' in c for c in chunks)
    events = [json.loads(line) for line in log_path.read_text(encoding='utf-8').splitlines() if line.strip()]
    turns = [e for e in events if e['event'] == 'turn']
    assert len(turns) == 1
    assert turns[0]['image_count'] == 1
    assert turns[0]['media_type'] == 'image/png'
    assert turns[0]['has_b64'] is True


@posix_only
async def test_skydive_run_stop_interrupts_running_harness_subprocess_immediately(
    isolated_env, tmp_path, monkeypatch
):
    _allow_local_clis(monkeypatch)
    log_path = tmp_path / 'stop_skydive.jsonl'
    replies_path = tmp_path / 'stop_skydive_replies.json'
    fake_agy = _make_fake_cli(tmp_path, 'stop-agy', _fake_acp_vision_script(log_path, replies_path))
    monkeypatch.setattr(harness, 'find_program', lambda k: fake_agy if k == 'antigravity-cli' else None)
    replies_path.write_text(json.dumps([{'text': '{"action":"done"}', 'sleep': 30.0}]), encoding='utf-8')

    driver, _ = _make_driver(sandbox=True)
    monkeypatch.setattr(computer_tools, '_driver', lambda actor, computer='person': driver)
    monkeypatch.setattr(computer_tools, '_saved_values', lambda: [])
    monkeypatch.setattr(qa, '_lookup_driver_window', lambda wid: (WindowInfo(wid, 'Tasks App', 'tasks.exe', 101), True))
    monkeypatch.setattr(
        qa,
        '_authorize_direct_tool',
        lambda **kw: asyncio.sleep(0, result=(None, {'tool_name': 'Do In Window', 'args': kw['args'], 'risk': 'low'})),
    )

    agent = Agent(
        id='asst-stop-sky',
        name='Assistant',
        owner_id='u1',
        system_prompt='Base prompt.',
        llm=LLM(provider='antigravity-cli', model='gemini-4-carbon-high'),
        tools=[Tool(name='Do In Window', description='Run vision loop', category='system', parameters={}, required_params=[])],
    )
    sess = Session(id='sess-stop-sky', agent_id=agent.id, user_id='u1')
    sess.update_history({'role': 'User', 'type': 'text', 'content': '/do Slow action'})

    async def fake_save(self):
        return self

    monkeypatch.setattr(Session, 'save', fake_save)

    t0 = time.monotonic()
    run = qa.start_direct_skydive(
        user_key='u1',
        agent=agent,
        session=sess,
        tool_context=ToolExecutionContext(
            session_id=sess.id,
            user_id='u1',
            agent_id=agent.id,
            host_process_mode=HostProcessMode.TRUSTED_LOCAL,
        ),
        window_id=1,
        goal='Slow action',
        kind='do',
        app='Tasks App',
        title='Tasks App',
    )
    # Wait until the fake ACP CLI has actually started and received session/prompt.
    wait_start = time.monotonic() + 3.0
    while time.monotonic() < wait_start:
        if log_path.exists() and 'session/prompt' in log_path.read_text(encoding='utf-8'):
            break
        await asyncio.sleep(0.03)
    assert log_path.exists() and 'session/prompt' in log_path.read_text(encoding='utf-8')

    # Press Stop via run.stop()!
    assert run.stop is not None
    run.stop()

    deadline = time.monotonic() + 3.0
    while run.running and time.monotonic() < deadline:
        await asyncio.sleep(0.02)
    elapsed = time.monotonic() - t0

    assert not run.running
    assert run.status == 'stopped'
    assert elapsed < 4.0
    assert harness_pool.pool.idle_count(key='antigravity-cli') == 0
    _ = overlay


@posix_only
async def test_custom_acp_harness_vision_session_and_escalated_clean_teardown(
    isolated_env, tmp_path, monkeypatch
):
    _allow_local_clis(monkeypatch)
    log_path = tmp_path / 'custom_acp.jsonl'
    replies_path = tmp_path / 'custom_acp_replies.json'
    fake_custom = _make_fake_cli(tmp_path, 'fake-custom-acp', _fake_acp_vision_script(log_path, replies_path))
    acp_registry.save_custom_harness({
        'id': 'vision-gem',
        'label': 'Vision Gem ACP',
        'command': fake_custom,
        'args': ['--acp'],
        'models': ['gemini-3.8-flash-medium'],
        'enabled': True,
    })
    monkeypatch.setattr(harness, 'find_program', lambda k: fake_custom if k == 'acp:vision-gem' else None)

    replies_path.write_text(
        json.dumps([
            {'text': json.dumps({'action': 'click', 'x': 250, 'y': 500})},
            {'text': json.dumps({'action': 'escalate', 'reason': 'Needs user confirmation'})},
        ]),
        encoding='utf-8',
    )

    driver, backend = _make_driver(sandbox=True)
    ctx_tok = set_execution_context(ToolExecutionContext(user_id='u-custom', agent_id='a-custom'))
    try:
        llm = side.HeadlessHarnessLLM(provider='acp:vision-gem', model='gemini-3.8-flash-medium')
        res = await FastHandsRunner(llm=llm).run(driver, 1, 'Click and escalate', max_steps=4)
    finally:
        reset_execution_context(ctx_tok)

    assert res.status == 'escalated'
    assert 'Needs user confirmation' in (res.escalation_reason or '')
    # Gemini 0-1000 click (250, 500) on 800x600 -> pixel (200, 300)!
    clicks = [(e[2], e[3]) for e in backend.posted if e[0] == 'click']
    assert (200, 300) in clicks
    # Normal escalation parks the healthy warm custom ACP process cleanly in harness_pool!
    assert harness_pool.pool.idle_count(key='acp:vision-gem') == 1


async def test_start_direct_skydive_coords_normalized_matches_gemini_harnesses(
    isolated_env, monkeypatch
):
    observed_norm: list[bool] = []

    async def fake_show(*, parent, **kw):
        observed_norm.append(misc_tools.coords_normalized.get())
        return ToolOutcome.success('Shown.')

    monkeypatch.setattr(qa, '_run_show_on_screen', fake_show)
    monkeypatch.setattr(
        qa,
        '_authorize_direct_tool',
        lambda **kw: asyncio.sleep(0, result=(None, {'tool_name': 'Show On Screen', 'args': kw['args'], 'risk': 'low'})),
    )

    async def fake_save(self):
        return self

    monkeypatch.setattr(Session, 'save', fake_save)

    acp_registry.save_custom_harness({
        'id': 'my-agent',
        'label': 'My ACP Agent',
        'command': 'fake-acp',
        'args': ['--acp'],
        'models': ['gemini-3.8-flash-medium'],
        'enabled': True,
    })

    cases = [
        (LLM(provider='antigravity-cli', model='gemini-3.8-flash-medium'), True),
        (LLM(provider='opencode', model='google/gemini-3.5-flash-lite'), True),
        (LLM(provider='copilot-cli', model='gemini-3.5-flash-lite'), True),
        (LLM(provider='acp:my-agent', model='gemini-3.8-flash-medium'), True),
        (LLM(provider='claude-code', model='claude-haiku-5-5'), False),
    ]
    for idx, (fast_llm, expected_norm) in enumerate(cases):
        agent = Agent(id=f'asst-coord-{idx}', name='Assistant', owner_id='u1', system_prompt='Base prompt.', llm=fast_llm)
        sess = Session(id=f'sess-coord-{idx}', agent_id=agent.id, user_id='u1')
        run = qa.start_direct_skydive(
            user_key='u1',
            agent=agent,
            session=sess,
            tool_context=ToolExecutionContext(session_id=sess.id, user_id='u1', agent_id=agent.id),
            window_id=10,
            goal='Show button',
            kind='show',
            fast_llm=fast_llm,
            show_args={'kind': 'note', 'x': 100, 'y': 100, 'label': 'Here'},
        )
        deadline = time.monotonic() + 2.0
        while run.running and time.monotonic() < deadline:
            await asyncio.sleep(0.01)
        assert observed_norm[-1] is expected_norm


# =============================================================================
# 9. Wave 3 audit regression tests
# =============================================================================


@posix_only
async def test_warm_pool_not_parked_on_acp_error_cancelled_codex_failed_and_timeout(
    isolated_env, tmp_path, monkeypatch
):
    """Finding 1: errored/cancelled/timed-out ACP, Codex (even with partial text),
    and Claude steps must taint the session and never park it back into harness_pool."""
    _allow_local_clis(monkeypatch)

    # 1. ACP stopReason='error' and stopReason='cancelled'
    acp_script = """
    import json, sys, time
    mode = sys.argv[-1]
    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        msg = json.loads(line)
        method = msg.get('method')
        rid = msg.get('id')
        params = msg.get('params') or {}
        if method == 'initialize':
            sys.stdout.write(json.dumps({
                'jsonrpc': '2.0', 'id': rid,
                'result': {'protocolVersion': 1, 'agentCapabilities': {'promptCapabilities': {'image': True}}},
            }) + '\\n')
            sys.stdout.flush()
        elif method == 'session/new':
            sys.stdout.write(json.dumps({'jsonrpc': '2.0', 'id': rid, 'result': {'sessionId': 's-1'}}) + '\\n')
            sys.stdout.flush()
        elif method == 'session/prompt':
            sid = params.get('sessionId', 's-1')
            if mode == 'timeout':
                time.sleep(10.0)
            sys.stdout.write(json.dumps({
                'jsonrpc': '2.0',
                'method': 'session/update',
                'params': {
                    'sessionId': sid,
                    'update': {'sessionUpdate': 'agent_message_chunk', 'content': {'type': 'text', 'text': '{"action":"done"}'}},
                },
            }) + '\\n')
            res = {'stopReason': mode}
            if mode == 'error':
                res['error'] = {'message': 'backend boom'}
            sys.stdout.write(json.dumps({'jsonrpc': '2.0', 'id': rid, 'result': res}) + '\\n')
            sys.stdout.flush()
    """
    for stop_mode in ('error', 'cancelled', 'timeout'):
        fake_bin = _make_fake_cli(tmp_path, f'acp-{stop_mode}', acp_script)
        acp_registry.save_custom_harness({
            'id': f'acp-err-{stop_mode}',
            'label': f'ACP {stop_mode}',
            'command': fake_bin,
            'args': ['--acp', stop_mode],
            'models': ['m1'],
            'enabled': True,
        })
        key = f'acp:acp-err-{stop_mode}'
        monkeypatch.setattr(harness, 'find_program', lambda k, _k=key, _b=fake_bin: _b if k == _k else None)

        driver, _ = _make_driver(sandbox=True)
        ctx_tok = set_execution_context(ToolExecutionContext(user_id='u-err', agent_id=f'a-{stop_mode}'))
        try:
            llm = side.HeadlessHarnessLLM(provider=key, model='m1')
            cfg = FastHandsConfig(step_timeout_s=0.35 if stop_mode == 'timeout' else 10.0)
            res = await FastHandsRunner(llm=llm, config=cfg).run(driver, 1, 'Do step', max_steps=2)
            assert res.status == 'escalated'
            assert harness_pool.pool.idle_count(key=key) == 0
            assert harness_pool.pool.active_count(key=key) == 0
        finally:
            reset_execution_context(ctx_tok)

    # 2. Codex turn/completed status='failed' WITH partial agentMessage text
    codex_fail_script = """
    import json, sys
    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        msg = json.loads(line)
        method = msg.get('method')
        rid = msg.get('id')
        params = msg.get('params') or {}
        if method == 'initialize':
            sys.stdout.write(json.dumps({'id': rid, 'result': {'serverInfo': {'name': 'fake-codex'}}}) + '\\n')
            sys.stdout.flush()
        elif method == 'thread/start':
            sys.stdout.write(json.dumps({'id': rid, 'result': {'thread': {'id': 'th-fail'}}}) + '\\n')
            sys.stdout.flush()
        elif method == 'turn/start':
            tid = params.get('threadId', 'th-fail')
            sys.stdout.write(json.dumps({'id': rid, 'result': {'turn': {'id': 'turn-1'}}}) + '\\n')
            sys.stdout.write(json.dumps({
                'method': 'item/completed',
                'params': {'threadId': tid, 'item': {'id': 'm1', 'type': 'agentMessage', 'text': '{"action":"done","summary":"partial"}'}},
            }) + '\\n')
            sys.stdout.write(json.dumps({
                'method': 'turn/completed',
                'params': {'threadId': tid, 'turn': {'id': 'turn-1', 'status': 'failed', 'error': {'message': 'quota exploded'}}},
            }) + '\\n')
            sys.stdout.flush()
    """
    fake_codex = _make_fake_cli(tmp_path, 'codex-partial-fail', codex_fail_script)
    monkeypatch.setattr(harness, 'find_program', lambda k: fake_codex if k == 'codex' else None)

    ctx_tok = set_execution_context(ToolExecutionContext(user_id='u-codex-fail', agent_id='a-codex-fail'))
    try:
        llm = side.HeadlessHarnessLLM(provider='codex', model='gpt-5.4-mini')
        async with HarnessVisionSession(llm) as sess:
            step_res = await sess.step('Click Go')
            assert step_res.error == 'quota exploded'
            assert step_res.finish_reason == 'error'
            assert sess._tainted is True
        assert harness_pool.pool.idle_count(key='codex') == 0
        assert harness_pool.pool.active_count(key='codex') == 0
    finally:
        reset_execution_context(ctx_tok)


@posix_only
async def test_partial_start_failure_and_cancelled_acquire_cleanup(isolated_env, tmp_path, monkeypatch):
    """Finding 2: partial start() failures clean up temp dirs & pool slots;
    cancellation during pool.acquire() does not leak a pool slot."""
    _allow_local_clis(monkeypatch)

    # 1. Claude spawn fails after tmp_dir is created -> tmp_dir cleaned up
    dying_claude = _make_fake_cli(tmp_path, 'dying-claude', 'import sys; sys.exit(2)\n')
    monkeypatch.setattr(harness, 'find_program', lambda k: dying_claude if k == 'claude-code' else None)
    sess_cc = HarnessVisionSession(side.HeadlessHarnessLLM(provider='claude-code', model='claude-haiku-5-5'))
    created_dirs: list[str] = []
    orig_mkdtemp = __import__('tempfile').mkdtemp

    def track_mkdtemp(*a, **kw):
        d = orig_mkdtemp(*a, **kw)
        created_dirs.append(d)
        return d

    monkeypatch.setattr('cognitrix.computer.vision_loop.tempfile.mkdtemp', track_mkdtemp)
    orig_spawn = harness._spawn
    monkeypatch.setattr(
        harness,
        '_spawn',
        lambda *a, **kw: (_ for _ in ()).throw(OSError('claude spawn failed')),
    )
    with pytest.raises(OSError, match='claude spawn failed'):
        await sess_cc.start()
    assert created_dirs and not os.path.exists(created_dirs[-1])
    monkeypatch.setattr(harness, '_spawn', orig_spawn)

    # 2. ACP session/new fails after spawning -> pool slot torn down, no owned tmp cwd left behind
    from cognitrix.providers import harness_rpc

    fail_new_acp = _make_fake_cli(
        tmp_path,
        'fail-new-acp',
        """
        import json, sys
        for raw in sys.stdin:
            line = raw.strip()
            if not line:
                continue
            msg = json.loads(line)
            rid = msg.get('id')
            method = msg.get('method')
            if method == 'initialize':
                sys.stdout.write(json.dumps({'jsonrpc': '2.0', 'id': rid, 'result': {'protocolVersion': 1}}) + '\\n')
            elif method == 'session/new':
                sys.stdout.write(json.dumps({'jsonrpc': '2.0', 'id': rid, 'error': {'code': -32000, 'message': 'no session'}}) + '\\n')
            sys.stdout.flush()
        """,
    )
    monkeypatch.setattr(harness, 'find_program', lambda k: fail_new_acp if k == 'antigravity-cli' else None)
    ctx_tok = set_execution_context(ToolExecutionContext(user_id='u-failstart', agent_id='a-failstart'))
    try:
        sess_acp = HarnessVisionSession(side.HeadlessHarnessLLM(provider='antigravity-cli', model='gemini-3.8-flash-medium'))
        with pytest.raises(harness_rpc.RpcError, match='no session'):
            await sess_acp.start()
        assert harness_pool.pool.active_count(key='antigravity-cli') == 0
        assert harness_pool.pool.idle_count(key='antigravity-cli') == 0
    finally:
        reset_execution_context(ctx_tok)

    # 3. Cancelling start() while pool.acquire() is blocked in a thread releases the acquired entry
    entered = __import__('threading').Event()
    proceed = __import__('threading').Event()
    released_entries: list[tuple[Any, bool]] = []
    fake_entry = SimpleNamespace(peer=SimpleNamespace(closed=False), peer_task=None, proc=None)

    def slow_acquire(*a, **kw):
        entered.set()
        proceed.wait(timeout=3.0)
        return fake_entry

    def fake_release(entry, *, session_id=None, reusable=True):
        released_entries.append((entry, reusable))
        return True

    monkeypatch.setattr(harness_pool.pool, 'can_pool', lambda k, rpc=True: True)
    monkeypatch.setattr(harness_pool.pool, 'acquire', slow_acquire)
    monkeypatch.setattr(harness_pool.pool, 'release', fake_release)

    ctx_tok = set_execution_context(ToolExecutionContext(user_id='u-cancel-acq', agent_id='a-cancel-acq'))
    try:
        sess_cancel = HarnessVisionSession(side.HeadlessHarnessLLM(provider='antigravity-cli', model='gemini-3.8-flash-medium'))
        task = asyncio.create_task(sess_cancel.start())
        await asyncio.to_thread(entered.wait, 2.0)
        task.cancel()
        proceed.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.sleep(0.05)
        assert len(released_entries) == 1
        assert released_entries[0][0] is fake_entry
    finally:
        reset_execution_context(ctx_tok)


def test_recursive_resolve_fast_hands_llm_bare_setting_not_applied_to_fallback_api_provider(
    isolated_env, monkeypatch
):
    """Finding 3: bare COGNITRIX_FAST_HANDS_MODEL must not be re-parsed against
    a fallback API provider during recursive resolve_fast_hands_llm(resolved_bg)."""
    _deny_local_clis(monkeypatch, caller_only=True)
    app_settings.set_many({'COGNITRIX_FAST_HANDS_MODEL': 'claude-opus-5-6'})
    monkeypatch.setattr(provider_catalog, 'allowed', lambda p, r=None: True)
    monkeypatch.setattr(
        side,
        'background_llm',
        lambda _parent: (LLM(provider='openai', model='gpt-5.4', api_key='sk-test'), 'api fallback'),
    )

    parent = LLM(provider='claude-code', model='claude-sonnet-5-6')
    resolved = resolve_fast_hands_llm(parent)
    assert resolved is not None
    assert resolved.provider == 'openai'
    assert resolved.model == 'gpt-5.4-mini'
    assert 'claude' not in resolved.model.lower()


def test_host_cli_denied_fails_closed_on_exception_and_non_trusted_local(monkeypatch):
    """Finding 4: _host_cli_denied() must return True on exceptions or any mode != TRUSTED_LOCAL."""
    from cognitrix.computer.vision_loop import _host_cli_denied

    # 1. Both TRUSTED_LOCAL -> False
    _allow_local_clis(monkeypatch)
    assert _host_cli_denied() is False

    # 2. Server mode not TRUSTED_LOCAL (e.g. None or unexpected value) -> True
    monkeypatch.setattr('cognitrix.tools.utils.signed_in_host_process_mode', lambda: None)
    assert _host_cli_denied() is True

    # 3. Caller mode DENY -> True
    _allow_local_clis(monkeypatch)
    monkeypatch.setattr('cognitrix.tools.utils.caller_host_process_mode', lambda: HostProcessMode.DENY)
    assert _host_cli_denied() is True

    # 4. Exception raised -> fails closed (True)
    def boom():
        raise RuntimeError('security check exploded')

    monkeypatch.setattr('cognitrix.tools.utils.signed_in_host_process_mode', boom)
    assert _host_cli_denied() is True


async def test_abort_unblocks_in_flight_acp_codex_and_claude_waits_immediately(isolated_env):
    """Finding 6: abort() closes Peer (ACP/Codex) and pushes None into _queue (Claude)
    so pending awaits unblock immediately even if the subprocess never closes stdout."""
    from cognitrix.providers import acp_protocol, harness_rpc

    class _DummyStdin:
        def write(self, data):
            return len(data)

        def flush(self):
            pass

    class _DummyProc:
        def __init__(self):
            self.stdin = _DummyStdin()
            self.detached = False

        def poll(self):
            return None

        def kill(self):
            pass

    # 1. ACP mode: abort() closes Peer so in-flight session/prompt unblocks immediately
    acp_sess = HarnessVisionSession(side.HeadlessHarnessLLM(provider='antigravity-cli', model='m1'))
    acp_sess._started = True
    acp_sess._mode = 'acp'
    acp_sess.session_id = 'acp-s1'
    acp_sess._acp_caps = acp_protocol.extract_capabilities({'protocolVersion': 1}, generation=1)
    acp_sess._peer = harness_rpc.Peer(_DummyProc(), asyncio.Queue(), jsonrpc=True, on_close=acp_sess._on_peer_close)
    acp_task = asyncio.create_task(acp_sess.step('click button', timeout_s=30.0))
    await asyncio.sleep(0.05)
    t0 = time.monotonic()
    acp_sess.abort()
    with pytest.raises(harness_rpc.Closed):
        await acp_task
    assert time.monotonic() - t0 < 1.0
    assert acp_sess._peer.closed is True

    # 2. Codex mode: abort() closes Peer so in-flight turn/start unblocks immediately
    codex_sess = HarnessVisionSession(side.HeadlessHarnessLLM(provider='codex', model='m1'))
    codex_sess._started = True
    codex_sess._mode = 'codex'
    codex_sess.session_id = 'codex-t1'
    codex_sess._peer = harness_rpc.Peer(_DummyProc(), asyncio.Queue(), jsonrpc=False, on_close=codex_sess._on_peer_close)
    codex_task = asyncio.create_task(codex_sess.step('click button', timeout_s=30.0))
    await asyncio.sleep(0.05)
    t1 = time.monotonic()
    codex_sess.abort()
    with pytest.raises(harness_rpc.Closed):
        await codex_task
    assert time.monotonic() - t1 < 1.0
    assert codex_sess._peer.closed is True

    # 3. Claude mode: abort() pushes None into _queue so step() unblocks immediately
    claude_sess = HarnessVisionSession(side.HeadlessHarnessLLM(provider='claude-code', model='m1'))
    claude_sess._started = True
    claude_sess._mode = 'claude'
    claude_sess._queue = asyncio.Queue()
    claude_sess._proc = _DummyProc()
    # Stub _write_stdin so step() enters queue.get() wait
    orig_write = harness._write_stdin
    harness._write_stdin = lambda proc, payload: True
    try:
        claude_task = asyncio.create_task(claude_sess.step('click button', timeout_s=30.0))
        await asyncio.sleep(0.05)
        t2 = time.monotonic()
        claude_sess.abort()
        with pytest.raises(RuntimeError, match='ended before answering'):
            await claude_task
        assert time.monotonic() - t2 < 1.0
    finally:
        harness._write_stdin = orig_write


async def test_stale_codex_turn_completed_ignored_while_turn_start_in_flight():
    """Finding 7: stale turn/completed with non-empty turnId must be ignored while
    turn/start is in flight (_turn_started=True, _active_turn_id='')."""
    sess = HarnessVisionSession(side.HeadlessHarnessLLM(provider='codex', model='gpt-5.4-mini'))
    sess.session_id = 'th-1'
    sess._turn_started = True
    sess._active_turn_id = ''
    sess._codex_done = asyncio.get_running_loop().create_future()

    # Stale turn/completed from an earlier turn carries a non-empty turnId -> must be ignored!
    sess._on_codex_notification(
        'turn/completed',
        {'threadId': 'th-1', 'turn': {'id': 'stale-turn-99', 'status': 'completed'}},
    )
    assert not sess._codex_done.done()

    # Once active turn id is bound, mismatched turnId is still ignored
    sess._active_turn_id = 'turn-100'
    sess._on_codex_notification(
        'turn/completed',
        {'threadId': 'th-1', 'turn': {'id': 'stale-turn-99', 'status': 'completed'}},
    )
    assert not sess._codex_done.done()

    # Matching active turnId resolves _codex_done
    sess._on_codex_notification(
        'turn/completed',
        {'threadId': 'th-1', 'turn': {'id': 'turn-100', 'status': 'completed'}},
    )
    assert sess._codex_done.done()
    assert sess._codex_done.result() == 'completed'


async def test_run_direct_show_single_deadline_and_honors_fast_hands_model_setting(
    isolated_env, monkeypatch
):
    """Finding 8: _run_direct_show uses one shared deadline covering start() + step(),
    and does not override COGNITRIX_FAST_HANDS_MODEL with a synthesized fast_llm override."""
    _allow_local_clis(monkeypatch)
    png_buf = io.BytesIO()
    Image.new('RGB', (200, 150), (240, 240, 240)).save(png_buf, format='PNG')
    shot_uri = 'data:image/png;base64,' + base64.b64encode(png_buf.getvalue()).decode('ascii')

    def fake_look(**kw):
        misc_tools.queue_image(shot_uri)
        return ToolOutcome.success("Window 42 'App', snapshot s1.\n[0] Button 'Submit' at (120,80)\n")

    monkeypatch.setattr(computer_tools, 'look_at_window', fake_look)
    monkeypatch.setattr(qa, '_run_show_on_screen', lambda *, parent, **kw: asyncio.sleep(0, result=ToolOutcome.success('Shown.')))

    # 1. Single deadline: start() hangs longer than timeout -> bounded by timeout, falls back cleanly
    aborted = []
    closed = []

    class _SlowStartSession:
        def __init__(self, llm, **kw):
            self._tainted = False
            self._aborted = False

        async def start(self):
            await asyncio.sleep(10.0)

        async def step(self, *a, **kw):
            raise AssertionError('step() must not run after start() times out')

        def abort(self):
            self._aborted = True
            aborted.append(True)

        async def close(self, *, reusable=True):
            closed.append(reusable)

    monkeypatch.setattr('cognitrix.computer.vision_loop.HarnessVisionSession', _SlowStartSession)

    agent = Agent(
        id='asst-show-dl',
        name='Assistant',
        owner_id='u1',
        system_prompt='Base.',
        llm=LLM(provider='antigravity-cli', model='gemini-4-carbon-high'),
    )
    t0 = time.monotonic()
    out = await qa._run_direct_show(
        agent,
        42,
        'Submit button',
        fast_llm=side.HeadlessHarnessLLM(provider='antigravity-cli', model='gemini-3.8-flash-medium'),
        timeout=0.2,
    )
    elapsed = time.monotonic() - t0
    assert out.status == 'success'
    assert elapsed < 1.5
    assert aborted == [True]
    assert closed == [False]

    # 2. COGNITRIX_FAST_HANDS_MODEL setting is NOT overridden by synthesized raw harness override_str
    app_settings.set_many({'COGNITRIX_FAST_HANDS_MODEL': 'openai:gpt-5.4-mini'})
    seen_overrides: list[str | None] = []

    async def fake_openai_llm(prompt, **kw):
        return LLMResponse(chunks=[json.dumps({'kind': 'note', 'x': 50, 'y': 60, 'label': 'OpenAI picked'})])

    fake_openai = SimpleNamespace(provider='openai', model='gpt-5.4-mini', __call__=fake_openai_llm)

    def spy_resolve(parent_llm, *, model_override=None, **kw):
        seen_overrides.append(model_override)
        return fake_openai_llm

    monkeypatch.setattr('cognitrix.computer.vision_loop.resolve_fast_hands_llm', spy_resolve)
    raw_harness_fast = LLM(provider='claude-code', model='claude-haiku-5-5')
    out2 = await qa._run_direct_show(agent, 42, 'Submit button', fast_llm=raw_harness_fast, timeout=2.0)
    assert out2.status == 'success'
    assert seen_overrides == [None]
    _ = fake_openai


@posix_only
async def test_stage_turn_inline_images_failure_preserves_user_attachments_and_cleans_dir(
    isolated_env, tmp_path, monkeypatch
):
    """Finding 9: failure in _stage_turn_inline_images preserves already-staged user attachments
    and cleans up newly created target_dir when nothing was staged."""
    from cognitrix.providers import harness_attach

    # 1. _stage_turn_inline_images _write_all cleans up created target_dir on exception
    created_dir = tmp_path / 'cli-attachments' / 'turn-boom'

    def fake_new_folder(_chat):
        created_dir.mkdir(parents=True, exist_ok=True)
        return created_dir

    monkeypatch.setattr(harness_attach, '_new_turn_folder', fake_new_folder)
    monkeypatch.setattr(
        harness_attach,
        '_write',
        lambda *a, **kw: (_ for _ in ()).throw(OSError('disk full')),
    )
    png_buf = io.BytesIO()
    Image.new('RGB', (16, 16), (10, 20, 30)).save(png_buf, format='PNG')
    shot_uri = 'data:image/png;base64,' + base64.b64encode(png_buf.getvalue()).decode('ascii')

    with pytest.raises(OSError, match='disk full'):
        await harness._stage_turn_inline_images((shot_uri,), chat='c1')
    assert not created_dir.exists()

    # 2. In harness._stream_attempt(), _stage_turn_inline_images failure preserves user attachments
    _allow_local_clis(monkeypatch)
    log_path = tmp_path / 'preserve_attach.jsonl'
    replies_path = tmp_path / 'preserve_attach_replies.json'
    fake_claude = _make_fake_cli(
        tmp_path,
        'preserve-claude',
        f"""
        import json, sys
        for raw in sys.stdin:
            line = raw.strip()
            if not line:
                continue
            msg = json.loads(line)
            with open({str(log_path)!r}, 'a', encoding='utf-8') as f:
                f.write(json.dumps(msg) + '\\n')
            sys.stdout.write(json.dumps({{'type': 'result', 'subtype': 'success', 'is_error': False, 'result': 'ok'}}) + '\\n')
            sys.stdout.flush()
        """,
    )
    monkeypatch.setattr(harness, 'find_program', lambda k: fake_claude if k == 'claude-code' else None)

    user_file = tmp_path / 'notes.txt'
    user_file.write_text('important user attachment', encoding='utf-8')
    user_att = harness_attach.Attached(path=str(user_file), mime='text/plain', name='notes.txt', data='')

    async def fake_stage(**kw):
        return [user_att]

    async def failing_inline_stage(*a, **kw):
        raise RuntimeError('inline image staging failed')

    monkeypatch.setattr(harness_attach, 'stage', fake_stage)
    monkeypatch.setattr(harness, '_stage_turn_inline_images', failing_inline_stage)

    llm = LLM(provider='claude-code', model='claude-sonnet-5-6')
    messages = [{'role': 'user', 'content': 'Read my file'}]
    tok = harness.turn.set(harness.TurnInfo(
        session_id=None,
        folders=(SimpleNamespace(root=tmp_path, path=tmp_path, label='tmp', writable=True, primary=True),),
        host_process_mode=HostProcessMode.TRUSTED_LOCAL,
        chat='sess-preserve-att',
        images=(shot_uri,),
    ))
    try:
        out_chunks = [r.llm_response async for r in harness.stream(llm, messages) if r.llm_response]
    finally:
        harness.turn.reset(tok)

    assert any('ok' in c for c in out_chunks)
    logged = log_path.read_text(encoding='utf-8')
    assert 'notes.txt' in logged
    _ = replies_path


@posix_only
async def test_acp_prompt_image_false_logs_onetime_warning(isolated_env, tmp_path, monkeypatch, caplog):
    """Finding 11: ACP agent advertising prompt_image=False logs one-time warning per session."""
    _allow_local_clis(monkeypatch)
    no_img_acp = _make_fake_cli(
        tmp_path,
        'no-img-acp',
        """
        import json, sys
        for raw in sys.stdin:
            line = raw.strip()
            if not line:
                continue
            msg = json.loads(line)
            rid = msg.get('id')
            method = msg.get('method')
            params = msg.get('params') or {}
            if method == 'initialize':
                sys.stdout.write(json.dumps({
                    'jsonrpc': '2.0', 'id': rid,
                    'result': {'protocolVersion': 1, 'agentCapabilities': {'promptCapabilities': {'image': False}}},
                }) + '\\n')
            elif method == 'session/new':
                sys.stdout.write(json.dumps({'jsonrpc': '2.0', 'id': rid, 'result': {'sessionId': 's-noimg'}}) + '\\n')
            elif method == 'session/prompt':
                sid = params.get('sessionId', 's-noimg')
                sys.stdout.write(json.dumps({
                    'jsonrpc': '2.0', 'method': 'session/update',
                    'params': {'sessionId': sid, 'update': {'sessionUpdate': 'agent_message_chunk', 'content': {'type': 'text', 'text': '{"action":"done"}'}}},
                }) + '\\n')
                sys.stdout.write(json.dumps({'jsonrpc': '2.0', 'id': rid, 'result': {'stopReason': 'end_turn'}}) + '\\n')
            sys.stdout.flush()
        """,
    )
    monkeypatch.setattr(harness, 'find_program', lambda k: no_img_acp if k == 'opencode' else None)

    png_buf = io.BytesIO()
    Image.new('RGB', (16, 16), (0, 0, 0)).save(png_buf, format='PNG')
    b64 = base64.b64encode(png_buf.getvalue()).decode('ascii')

    with caplog.at_level('WARNING', logger='cognitrix.log'):
        async with HarnessVisionSession(side.HeadlessHarnessLLM(provider='opencode', model='m1')) as sess:
            await sess.step('step 1', image_b64=b64)
            await sess.step('step 2', image_b64=b64)

    warnings = [r for r in caplog.records if 'does not advertise prompt_image support' in r.getMessage()]
    assert len(warnings) == 1


@posix_only
async def test_stop_pill_watcher_during_start_and_oneshot_fallback(isolated_env, tmp_path, monkeypatch):
    """Finding 5: stop watcher cancels hung start() and one-shot complete_headless fallback
    even when stop_check is None (via driver._stopped / Stop pill)."""
    _allow_local_clis(monkeypatch)

    # 1. Stop during start() (ACP initialize hangs)
    hang_init = _make_fake_cli(
        tmp_path,
        'hang-init-acp',
        'import sys, time\nfor _ in sys.stdin:\n    time.sleep(30.0)\n',
    )
    monkeypatch.setattr(harness, 'find_program', lambda k: hang_init if k == 'antigravity-cli' else None)
    driver1, _ = _make_driver(sandbox=True)

    async def flip_stop_1():
        await asyncio.sleep(0.2)
        driver1._stopped = True

    t0 = time.monotonic()
    flipper = asyncio.create_task(flip_stop_1())
    res1 = await FastHandsRunner(
        llm=side.HeadlessHarnessLLM(provider='antigravity-cli', model='gemini-3.8-flash-medium'),
        config=FastHandsConfig(step_timeout_s=20.0),
    ).run(driver1, 1, 'Stop during start', max_steps=2)
    await flipper
    assert res1.status == 'stopped'
    assert time.monotonic() - t0 < 3.0

    # 2. Stop during one-shot complete_headless fallback with stop_check=None
    broken_acp = _make_fake_cli(tmp_path, 'broken-acp-stop', 'import sys; sys.exit(1)\n')
    monkeypatch.setattr(harness, 'find_program', lambda k: broken_acp if k == 'opencode' else None)

    async def slow_oneshot(*a, **kw):
        await asyncio.sleep(20.0)
        return LLMResponse(chunks=['{"action":"done"}'])

    monkeypatch.setattr(harness, 'complete_headless', slow_oneshot)
    driver2, _ = _make_driver(sandbox=True)

    async def flip_stop_2():
        await asyncio.sleep(0.2)
        driver2._stopped = True

    t1 = time.monotonic()
    flipper2 = asyncio.create_task(flip_stop_2())
    res2 = await FastHandsRunner(
        llm=side.HeadlessHarnessLLM(provider='opencode', model='google/gemini-3.5-flash-lite'),
        config=FastHandsConfig(step_timeout_s=20.0),
    ).run(driver2, 1, 'Stop during fallback', max_steps=2)
    await flipper2
    assert res2.status == 'stopped'
    assert time.monotonic() - t1 < 3.0


async def test_direct_skydive_worker_sets_coords_normalized_for_do_and_escalates_screenshot(
    isolated_env, monkeypatch
):
    """Finding 10: _direct_skydive_worker sets misc_tools.coords_normalized around
    _run_do_in_window based on agent.llm and preserves escalation screenshot attachment."""
    app_settings.set_many({'COGNITRIX_QUICK_ASK_AUTO_ESCALATE_VISION': True})
    monkeypatch.setattr(qa, '_lookup_driver_window', lambda wid: (WindowInfo(wid, 'Editor', 'code', 1), True))
    monkeypatch.setattr(
        qa,
        '_authorize_direct_tool',
        lambda **kw: asyncio.sleep(0, result=(None, {'tool_name': 'Do In Window', 'args': kw['args'], 'risk': 'low'})),
    )

    png_buf = io.BytesIO()
    Image.new('RGB', (120, 80), (128, 128, 128)).save(png_buf, format='PNG')
    masked_uri = 'data:image/png;base64,' + base64.b64encode(png_buf.getvalue()).decode('ascii')

    observed_do_coords: list[bool] = []
    captured_escalations: list[ContinueTurn] = []

    async def fake_do_in_window(window_id, goal, *, agent, computer='person'):
        observed_do_coords.append(misc_tools.coords_normalized.get())
        misc_tools.queue_image(masked_uri)
        return ToolOutcome.failure(
            'vision_loop_escalated',
            'Status: escalated | Needs manual step.',
        )

    async def fake_session_call(self, message, ag, *, output=None, **kwargs):
        captured_escalations.append(message)
        if output:
            await output({'type': 'generate', 'content': 'Handled escalation.'})

    monkeypatch.setattr(qa, '_run_do_in_window', fake_do_in_window)
    monkeypatch.setattr(Session, '__call__', fake_session_call)

    for idx, (agent_llm, expected_norm) in enumerate([
        (LLM(provider='antigravity-cli', model='gemini-3.8-flash-medium'), True),
        (LLM(provider='claude-code', model='claude-haiku-5-5'), False),
    ]):
        agent = Agent(
            id=f'asst-do-coord-{idx}',
            name='Assistant',
            owner_id='u1',
            system_prompt='Base.',
            llm=agent_llm,
            tools=[Tool(name='Do In Window', description='Run vision loop', category='system', parameters={}, required_params=[])],
        )
        sess = Session(id=f'sess-do-coord-{idx}', agent_id=agent.id, user_id='u1')
        run = qa.start_direct_skydive(
            user_key='u1',
            agent=agent,
            session=sess,
            tool_context=ToolExecutionContext(session_id=sess.id, user_id='u1', agent_id=agent.id),
            window_id=99,
            goal='Click button',
            kind='do',
            app='Editor',
        )
        deadline = time.monotonic() + 3.0
        while run.running and time.monotonic() < deadline:
            await asyncio.sleep(0.02)
        assert run.status == 'complete'
        assert observed_do_coords[-1] is expected_norm
        assert isinstance(captured_escalations[-1], ContinueTurn)
        assert captured_escalations[-1].images == (masked_uri,)


# =============================================================================
# 9. PR #398 audit regression tests (Findings #1-#7)
# =============================================================================


async def test_run_direct_show_honors_fast_hands_model_and_prefer_harness_false(
    isolated_env, monkeypatch
):
    """Finding 1: _run_direct_show checks COGNITRIX_FAST_HANDS_MODEL even when fast_llm
    is a HeadlessHarnessLLM or API small model, and does not fabricate model_override
    for a raw harness fast_llm when COGNITRIX_QUICK_ASK_PREFER_HARNESS=False."""
    _allow_local_clis(monkeypatch)
    png_buf = io.BytesIO()
    Image.new('RGB', (200, 150), (240, 240, 240)).save(png_buf, format='PNG')
    shot_uri = 'data:image/png;base64,' + base64.b64encode(png_buf.getvalue()).decode('ascii')

    def fake_look(**kw):
        misc_tools.queue_image(shot_uri)
        return ToolOutcome.success("Window 42 'App', snapshot s1.\n[0] Button 'Go' at (100,60)\n")

    monkeypatch.setattr(computer_tools, 'look_at_window', fake_look)
    monkeypatch.setattr(
        qa,
        '_run_show_on_screen',
        lambda *, parent, **kw: asyncio.sleep(0, result=ToolOutcome.success('Shown.')),
    )

    agent = Agent(
        id='asst-show-f1',
        name='Assistant',
        owner_id='u1',
        system_prompt='Base.',
        llm=LLM(provider='claude-code', model='claude-opus-5-6'),
    )

    # 1a. COGNITRIX_FAST_HANDS_MODEL set + HeadlessHarnessLLM / API small fast_llm -> resolved via override!
    app_settings.set_many({'COGNITRIX_FAST_HANDS_MODEL': 'openai:gpt-5.4-mini'})
    resolve_calls: list[tuple[Any, str | None]] = []
    api_calls: list[str] = []

    class _FakeOverrideLLM:
        provider = 'openai'
        model = 'gpt-5.4-mini'
        is_headless_harness = False

        async def __call__(self, prompt, **kw):
            api_calls.append(self.model)
            return LLMResponse(chunks=[json.dumps({'kind': 'note', 'x': 50, 'y': 60, 'label': 'From override'})])

    fake_override = _FakeOverrideLLM()

    def spy_resolve(parent_llm, *, model_override=None, **kw):
        resolve_calls.append((parent_llm, model_override))
        return fake_override

    monkeypatch.setattr('cognitrix.computer.vision_loop.resolve_fast_hands_llm', spy_resolve)

    headless_fast = side.HeadlessHarnessLLM(provider='antigravity-cli', model='gemini-3.8-flash-medium')
    out_hl = await qa._run_direct_show(agent, 42, 'Go button', fast_llm=headless_fast, timeout=2.0)
    assert out_hl.status == 'success'
    assert resolve_calls[-1] == (headless_fast, None)

    api_small_fast = LLM(provider='google', model='gemini-3.5-flash-lite', api_key='test-key')
    out_api = await qa._run_direct_show(agent, 42, 'Go button', fast_llm=api_small_fast, timeout=2.0)
    assert out_api.status == 'success'
    assert resolve_calls[-1] == (api_small_fast, None)
    assert len(api_calls) == 2

    # 1b. COGNITRIX_FAST_HANDS_MODEL empty + prefer_harness=False + raw harness fast_llm
    #     must NOT synthesize model_override='claude-code:claude-haiku-5-5'.
    app_settings.set_many({
        'COGNITRIX_FAST_HANDS_MODEL': '',
        'COGNITRIX_QUICK_ASK_PREFER_HARNESS': False,
    })
    resolve_calls.clear()
    raw_harness_fast = LLM(provider='claude-code', model='claude-haiku-5-5')
    out_no_pref = await qa._run_direct_show(agent, 42, 'Go button', fast_llm=raw_harness_fast, timeout=2.0)
    assert out_no_pref.status == 'success'
    assert resolve_calls == [(raw_harness_fast, None)]

    # When prefer_harness=True and COGNITRIX_FAST_HANDS_MODEL empty, raw harness model IS forwarded.
    app_settings.set_many({'COGNITRIX_QUICK_ASK_PREFER_HARNESS': True})
    resolve_calls.clear()
    out_pref = await qa._run_direct_show(agent, 42, 'Go button', fast_llm=raw_harness_fast, timeout=2.0)
    assert out_pref.status == 'success'
    assert resolve_calls == [(raw_harness_fast, 'claude-code:claude-haiku-5-5')]


async def test_vision_session_close_closes_peer_on_event_loop_before_pool_release(monkeypatch):
    """Finding 2: HarnessVisionSession.close(reusable=False) closes peer on the event loop
    before offloading harness_pool.pool.release(..., reusable=False) to asyncio.to_thread."""
    import threading

    loop_thread_id = threading.get_ident()
    events: list[tuple[str, int]] = []

    class _FakePeer:
        closed = False
        _write_error = ''

        def unbind_handlers(self):
            events.append(('unbind', threading.get_ident()))

        def close(self, why=''):
            self.closed = True
            events.append(('peer.close', threading.get_ident()))

    def fake_release(entry, *, session_id='', reusable=True):
        events.append((f'pool.release:{reusable}', threading.get_ident()))
        return False

    monkeypatch.setattr(harness_pool.pool, 'release', fake_release)

    sess = HarnessVisionSession(side.HeadlessHarnessLLM(provider='antigravity-cli', model='m1'))
    sess._started = True
    sess._mode = 'acp'
    sess._peer = _FakePeer()
    sess._pooled = SimpleNamespace(metadata={}, protocol_version=1)

    await sess.close(reusable=False)

    assert [name for name, _ in events] == ['unbind', 'peer.close', 'pool.release:False']
    assert events[0][1] == loop_thread_id
    assert events[1][1] == loop_thread_id
    assert events[2][1] != loop_thread_id


async def test_vision_session_close_shields_cleanup_under_second_cancellation(tmp_path, monkeypatch):
    """Finding 3: a second CancelledError mid-teardown in HarnessVisionSession.close()
    must not skip _cleanup_proc_and_dirs(), and re-raises CancelledError only after cleanup."""
    import threading

    release_entered = threading.Event()
    allow_release = threading.Event()
    release_done = False

    def slow_release(entry, *, session_id='', reusable=True):
        nonlocal release_done
        release_entered.set()
        allow_release.wait(timeout=5.0)
        release_done = True
        return False

    monkeypatch.setattr(harness_pool.pool, 'release', slow_release)

    tmp_dir = tmp_path / 'vision-shield-tmp'
    tmp_dir.mkdir()
    (tmp_dir / 'shot.jpg').write_bytes(b'1234')

    sess = HarnessVisionSession(side.HeadlessHarnessLLM(provider='codex', model='gpt-5.4-mini'))
    sess._started = True
    sess._mode = 'codex'
    sess._tmp_dir = str(tmp_dir)
    sess._pooled = SimpleNamespace(metadata={}, protocol_version=1)
    sess._peer = SimpleNamespace(closed=False, _write_error='', unbind_handlers=lambda: None, close=lambda *_a: None)

    close_task = asyncio.create_task(sess.close(reusable=False))
    # Wait until pool.release is actively blocked in its worker thread.
    deadline = time.monotonic() + 3.0
    while not release_entered.is_set() and time.monotonic() < deadline:
        await asyncio.sleep(0.01)
    assert release_entered.is_set()

    # Deliver a second cancellation mid-teardown, then let release finish.
    close_task.cancel()
    await asyncio.sleep(0.05)
    assert not close_task.done()
    allow_release.set()

    with pytest.raises(asyncio.CancelledError):
        await close_task

    assert release_done is True
    # _cleanup_proc_and_dirs() STILL ran and removed tmp_dir before CancelledError propagated!
    assert not tmp_dir.exists()


async def test_stage_turn_inline_images_partial_failure_cleans_up_first_image(tmp_path, monkeypatch):
    """Finding 4: when image 1 succeeds and image 2 raises OSError, _stage_turn_inline_images
    removes target_dir (created_dir=True) or unlinks staged screenshot-1.* (created_dir=False)."""
    from cognitrix.providers import harness_attach

    png_buf = io.BytesIO()
    Image.new('RGB', (16, 16), (10, 20, 30)).save(png_buf, format='PNG')
    uri1 = 'data:image/png;base64,' + base64.b64encode(png_buf.getvalue()).decode('ascii')
    uri2 = 'data:image/png;base64,' + base64.b64encode(png_buf.getvalue()).decode('ascii')

    orig_write = harness_attach._write

    # 4a. created_dir=True (folder=None): image 1 writes, image 2 raises -> target_dir removed completely
    created_dir = tmp_path / 'cli-attachments' / 'partial-new'

    def fake_new_folder(_chat):
        created_dir.mkdir(parents=True, exist_ok=True)
        return created_dir

    write_calls = [0]

    def fail_on_second(root, name, raw):
        write_calls[0] += 1
        if write_calls[0] == 2:
            raise OSError('disk full on image 2')
        return orig_write(root, name, raw)

    monkeypatch.setattr(harness_attach, '_new_turn_folder', fake_new_folder)
    monkeypatch.setattr(harness_attach, '_write', fail_on_second)

    with pytest.raises(OSError, match='disk full on image 2'):
        await harness._stage_turn_inline_images((uri1, uri2), chat='c-partial')
    assert not created_dir.exists()

    # 4b. created_dir=False (existing folder): image 1 unlinked, pre-existing keep.txt preserved
    existing_dir = tmp_path / 'cli-attachments' / 'partial-existing'
    existing_dir.mkdir(parents=True, exist_ok=True)
    keep_file = existing_dir / 'keep.txt'
    keep_file.write_text('user attachment', encoding='utf-8')
    write_calls[0] = 0

    with pytest.raises(OSError, match='disk full on image 2'):
        await harness._stage_turn_inline_images((uri1, uri2), chat='c-partial', folder=existing_dir)
    assert existing_dir.exists()
    assert keep_file.exists()
    assert list(existing_dir.glob('screenshot-*')) == []


async def test_run_direct_show_passes_timeout_to_headless_oneshot_fallback(
    isolated_env, monkeypatch
):
    """Finding 5: _run_direct_show passes timeout=rem_fallback when falling back to one-shot
    HeadlessHarnessLLM.__call__."""
    _allow_local_clis(monkeypatch)
    png_buf = io.BytesIO()
    Image.new('RGB', (200, 150), (240, 240, 240)).save(png_buf, format='PNG')
    shot_uri = 'data:image/png;base64,' + base64.b64encode(png_buf.getvalue()).decode('ascii')

    def fake_look(**kw):
        misc_tools.queue_image(shot_uri)
        return ToolOutcome.success("Window 42 'App', snapshot s1.\n[0] Button 'Run' at (100,60)\n")

    monkeypatch.setattr(computer_tools, 'look_at_window', fake_look)
    monkeypatch.setattr(
        qa,
        '_run_show_on_screen',
        lambda *, parent, **kw: asyncio.sleep(0, result=ToolOutcome.success('Shown.')),
    )

    class _FailingSession:
        def __init__(self, llm, **kw):
            self._tainted = False
            self._aborted = False

        async def start(self):
            raise RuntimeError('persistent startup failed')

        async def close(self, *, reusable=True):
            return None

    monkeypatch.setattr('cognitrix.computer.vision_loop.HarnessVisionSession', _FailingSession)

    captured_kwargs: list[dict[str, Any]] = []

    class _SpyHeadlessLLM(side.HeadlessHarnessLLM):
        async def __call__(self, prompt, stream=False, tools=None, **kwds):
            captured_kwargs.append(dict(kwds))
            return LLMResponse(chunks=[json.dumps({'kind': 'circle', 'x': 100, 'y': 60, 'radius': 20, 'label': 'Run'})])

    spy_llm = _SpyHeadlessLLM(provider='claude-code', model='claude-haiku-5-5')
    agent = Agent(
        id='asst-show-f5',
        name='Assistant',
        owner_id='u1',
        system_prompt='Base.',
        llm=LLM(provider='claude-code', model='claude-opus-5-6'),
    )

    out = await qa._run_direct_show(agent, 42, 'Run button', fast_llm=spy_llm, timeout=5.0)
    assert out.status == 'success'
    assert len(captured_kwargs) == 1
    assert 'timeout' in captured_kwargs[0]
    assert 0 < captured_kwargs[0]['timeout'] <= 5.0


async def test_codex_notification_filters_unstarted_uninitialized_and_stale_turn_ids():
    """Finding 6: _on_codex_notification drops notifications when session_id is unset on a
    live peer, when _turn_started is False, or when item/completed & error carry a stale turnId."""
    sess = HarnessVisionSession(side.HeadlessHarnessLLM(provider='codex', model='gpt-5.4-mini'))
    sess._peer = SimpleNamespace(closed=False)
    sess._codex_done = asyncio.get_running_loop().create_future()

    # 1. Peer present, session_id empty (even if _turn_started=True) -> all 5 methods ignored
    sess._turn_started = True
    sess.session_id = ''
    sess._on_codex_notification('item/completed', {'threadId': 'th-old', 'item': {'type': 'agentMessage', 'text': 'leak'}})
    sess._on_codex_notification('thread/tokenUsage/updated', {'threadId': 'th-old', 'tokenUsage': {'last': {'inputTokens': 9}}})
    sess._on_codex_notification('error', {'threadId': 'th-old', 'error': {'message': 'old err'}})
    sess._on_codex_notification('turn/completed', {'threadId': 'th-old', 'turn': {'id': '', 'status': 'completed'}})
    assert sess._step_text_parts == []
    assert sess._step_usage is None
    assert sess._step_errors == []
    assert not sess._codex_done.done()

    # 2. session_id set, _turn_started=False -> all 5 methods ignored
    sess.session_id = 'th-1'
    sess._turn_started = False
    sess._on_codex_notification('item/completed', {'threadId': 'th-1', 'item': {'type': 'agentMessage', 'text': 'idle'}})
    sess._on_codex_notification('thread/tokenUsage/updated', {'threadId': 'th-1', 'tokenUsage': {'last': {'inputTokens': 7}}})
    sess._on_codex_notification('error', {'threadId': 'th-1', 'error': {'message': 'idle err'}})
    sess._on_codex_notification('turn/completed', {'threadId': 'th-1', 'turn': {'id': '', 'status': 'completed'}})
    assert sess._step_text_parts == []
    assert sess._step_usage is None
    assert sess._step_errors == []
    assert not sess._codex_done.done()

    # 3. _turn_started=True, _active_turn_id='' -> non-empty turnId on item/completed & error dropped
    sess._turn_started = True
    sess._active_turn_id = ''
    sess._on_codex_notification(
        'item/completed',
        {'threadId': 'th-1', 'turnId': 'stale-1', 'item': {'type': 'agentMessage', 'text': 'stale text'}},
    )
    sess._on_codex_notification(
        'error',
        {'threadId': 'th-1', 'turnId': 'stale-1', 'error': {'message': 'stale err'}},
    )
    assert sess._step_text_parts == []
    assert sess._step_errors == []

    # 4. _active_turn_id='turn-2' -> mismatched turnId dropped, matching turnId accepted
    sess._active_turn_id = 'turn-2'
    sess._on_codex_notification(
        'item/completed',
        {'threadId': 'th-1', 'turnId': 'turn-1', 'item': {'type': 'agentMessage', 'text': 'wrong turn'}},
    )
    sess._on_codex_notification(
        'error',
        {'threadId': 'th-1', 'turnId': 'turn-1', 'error': {'message': 'wrong err'}},
    )
    assert sess._step_text_parts == []
    assert sess._step_errors == []

    sess._on_codex_notification(
        'item/completed',
        {'threadId': 'th-1', 'turnId': 'turn-2', 'item': {'type': 'agentMessage', 'text': 'good text'}},
    )
    sess._on_codex_notification(
        'error',
        {'threadId': 'th-1', 'turnId': 'turn-2', 'error': {'message': 'real err'}},
    )
    assert sess._step_text_parts == ['good text']
    assert sess._step_errors == ['real err']


async def test_vision_session_start_cancellation_cleans_up_mkdtemp_and_releases_orphan_off_loop(
    isolated_env, tmp_path, monkeypatch
):
    """Finding 7: cancelling start() mid-mkdtemp removes the orphan temp dir, and cancelling
    mid-acquire dispatches pool.release off the event loop via executor."""
    import tempfile as _tempfile
    import threading

    _allow_local_clis(monkeypatch)

    # 7a. Claude mkdtemp cancellation does not leak created temp dir.
    fake_claude = tmp_path / 'fake-claude'
    fake_claude.write_text('#!/bin/sh\n', encoding='utf-8')
    fake_claude.chmod(0o755)
    monkeypatch.setattr(harness, 'find_program', lambda k: str(fake_claude) if k == 'claude-code' else None)

    mkdtemp_started = threading.Event()
    allow_mkdtemp = threading.Event()
    created_paths: list[str] = []
    orig_mkdtemp = _tempfile.mkdtemp

    def slow_mkdtemp(*a, **kw):
        mkdtemp_started.set()
        allow_mkdtemp.wait(timeout=5.0)
        p = orig_mkdtemp(*a, **kw)
        created_paths.append(p)
        return p

    monkeypatch.setattr(_tempfile, 'mkdtemp', slow_mkdtemp)

    claude_sess = HarnessVisionSession(side.HeadlessHarnessLLM(provider='claude-code', model='claude-haiku-5-5'))
    t_claude = asyncio.create_task(claude_sess.start())
    deadline = time.monotonic() + 3.0
    while not mkdtemp_started.is_set() and time.monotonic() < deadline:
        await asyncio.sleep(0.01)
    assert mkdtemp_started.is_set()

    t_claude.cancel()
    await asyncio.sleep(0.02)
    allow_mkdtemp.set()
    with pytest.raises(asyncio.CancelledError):
        await t_claude

    # Wait briefly for worker thread cleanup to finish.
    deadline = time.monotonic() + 3.0
    while (not created_paths or os.path.exists(created_paths[0])) and time.monotonic() < deadline:
        await asyncio.sleep(0.02)
    assert len(created_paths) == 1
    assert not os.path.exists(created_paths[0])

    # Restore mkdtemp for 7b
    monkeypatch.setattr(_tempfile, 'mkdtemp', orig_mkdtemp)

    # 7b. Orphan pool entry release from _release_orphan runs off the event loop thread.
    fake_agy = tmp_path / 'fake-agy'
    fake_agy.write_text('#!/bin/sh\n', encoding='utf-8')
    fake_agy.chmod(0o755)
    monkeypatch.setattr(harness, 'find_program', lambda k: str(fake_agy) if k == 'antigravity-cli' else None)

    loop_thread_id = threading.get_ident()
    acquire_started = threading.Event()
    allow_acquire = threading.Event()
    release_threads: list[int] = []
    release_done = threading.Event()
    dummy_orphan = SimpleNamespace(peer=None, peer_task=None)

    def slow_acquire(*a, **kw):
        acquire_started.set()
        allow_acquire.wait(timeout=5.0)
        return dummy_orphan

    def spy_release(entry, *, session_id='', reusable=True):
        release_threads.append(threading.get_ident())
        release_done.set()
        return True

    monkeypatch.setattr(harness_pool.pool, 'acquire', slow_acquire)
    monkeypatch.setattr(harness_pool.pool, 'release', spy_release)

    acp_sess = HarnessVisionSession(side.HeadlessHarnessLLM(provider='antigravity-cli', model='gemini-3.8-flash-medium'))
    t_acp = asyncio.create_task(acp_sess.start())
    deadline = time.monotonic() + 3.0
    while not acquire_started.is_set() and time.monotonic() < deadline:
        await asyncio.sleep(0.01)
    assert acquire_started.is_set()

    t_acp.cancel()
    await asyncio.sleep(0.02)
    allow_acquire.set()
    with pytest.raises(asyncio.CancelledError):
        await t_acp

    deadline = time.monotonic() + 3.0
    while not release_done.is_set() and time.monotonic() < deadline:
        await asyncio.sleep(0.02)
    assert release_done.is_set()
    assert len(release_threads) == 1
    assert release_threads[0] != loop_thread_id


# =============================================================================
# 9. PR #398 Codex review regression tests (P1 abort stdin_lock deadlock,
#    P2 persistent vision task accounting, P2 Codex image-staging cancellation)
# =============================================================================


@posix_only
async def test_abort_terminates_subprocess_before_acquiring_stdin_lock(
    isolated_env, tmp_path, monkeypatch
):
    """PR #398 P1: abort() must kill the subprocess BEFORE attempting any lock-taking
    stdin cleanup so a blocked _write_stdin() holding proc.stdin_lock never freezes
    the event loop."""
    import threading

    _allow_local_clis(monkeypatch)

    # Part A: Deterministic ordering & non-blocking check while proc.stdin_lock is held.
    order: list[str] = []
    stop_called = threading.Event()
    close_done = threading.Event()
    orig_stop = harness._stop
    orig_close_stdin = harness._close_stdin

    class _FakeProc:
        def __init__(self) -> None:
            self.stdin_lock = threading.Lock()
            self.stdin = io.BytesIO()
            self._killed = False

        def poll(self):
            return 0 if self._killed else None

        def kill(self) -> None:
            self._killed = True

        def wait(self, timeout=None):
            return 0

    fake_proc = _FakeProc()

    def spy_stop(p):
        if p is fake_proc:
            order.append('stop')
            p.kill()
            stop_called.set()
            return
        orig_stop(p)

    def spy_close_stdin(p):
        if p is fake_proc:
            with p.stdin_lock:
                order.append('close_stdin')
                p.stdin.close()
            close_done.set()
            return
        orig_close_stdin(p)

    monkeypatch.setattr(harness, '_stop', spy_stop)
    monkeypatch.setattr(harness, '_close_stdin', spy_close_stdin)

    sess = HarnessVisionSession(side.HeadlessHarnessLLM(provider='claude-code', model='claude-haiku-5-5'))
    sess._mode = 'claude'
    sess._started = True
    sess._proc = fake_proc  # type: ignore[assignment]

    # Hold stdin_lock on a background thread (simulating _write_stdin blocked on full pipe)
    # and release it only AFTER _stop() has been called — if abort() tries _close_stdin()
    # before _stop(), this deadlocks immediately!
    lock_acquired = threading.Event()
    writer_done = threading.Event()

    def blocked_writer():
        with fake_proc.stdin_lock:
            lock_acquired.set()
            # Simulates OS breaking the pipe only once _stop() kills the child.
            stop_called.wait(timeout=3.0)
        writer_done.set()

    wt = threading.Thread(target=blocked_writer, daemon=True)
    wt.start()
    assert lock_acquired.wait(timeout=2.0)

    t0 = time.monotonic()
    sess.abort()
    elapsed = time.monotonic() - t0
    assert elapsed < 0.5
    assert stop_called.is_set()
    assert fake_proc.poll() is not None
    assert writer_done.wait(timeout=2.0)
    assert close_done.wait(timeout=2.0)
    assert order == ['stop', 'close_stdin']

    # Also verify close() stops unpooled subprocess before closing stdin.
    order.clear()
    stop_called.clear()
    close_done.clear()
    fake_proc2 = _FakeProc()
    fake_proc = fake_proc2  # rebind for spies
    sess2 = HarnessVisionSession(side.HeadlessHarnessLLM(provider='claude-code', model='claude-haiku-5-5'))
    sess2._mode = 'claude'
    sess2._started = True
    sess2._proc = fake_proc2  # type: ignore[assignment]
    lock_acquired2 = threading.Event()

    def blocked_writer2():
        with fake_proc2.stdin_lock:
            lock_acquired2.set()
            stop_called.wait(timeout=3.0)

    wt2 = threading.Thread(target=blocked_writer2, daemon=True)
    wt2.start()
    assert lock_acquired2.wait(timeout=2.0)
    await asyncio.wait_for(sess2.close(reusable=False), timeout=2.0)
    assert order == ['stop', 'close_stdin']

    # Restore spies for Part B (real subprocess with full pipe).
    monkeypatch.setattr(harness, '_stop', orig_stop)
    monkeypatch.setattr(harness, '_close_stdin', orig_close_stdin)

    # Part B: Real POSIX child that never reads stdin while _write_stdin writes > 1MB.
    stall_cli = _make_fake_cli(
        tmp_path,
        'fake-claude-stalled-pipe',
        """
        import time
        # Intentionally never read stdin so a large write fills the OS pipe buffer.
        time.sleep(60)
        """,
    )
    monkeypatch.setattr(harness, 'find_program', lambda k: stall_cli if k == 'claude-code' else None)

    real_sess = HarnessVisionSession(
        side.HeadlessHarnessLLM(provider='claude-code', model='claude-haiku-5-5'),
        step_timeout_s=30.0,
    )
    await real_sess.start()
    try:
        # > 1 MB base64 payload overflows Linux pipe buffer (~64 KB) so _write_stdin blocks
        # holding proc.stdin_lock.
        huge_b64 = base64.b64encode(b'x' * (1024 * 1024)).decode('ascii')
        step_task = asyncio.create_task(
            real_sess.step('click ok', image_b64=huge_b64, image_mime='image/png', timeout_s=30.0)
        )
        # Wait until _write_stdin has acquired proc.stdin_lock on the worker thread.
        proc = real_sess._proc
        assert proc is not None
        lock_seen = False
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if not proc.stdin_lock.acquire(blocking=False):
                lock_seen = True
                break
            proc.stdin_lock.release()
            await asyncio.sleep(0.01)
        assert lock_seen, 'expected _write_stdin to hold proc.stdin_lock on full pipe'

        t1 = time.monotonic()
        real_sess.abort()
        abort_elapsed = time.monotonic() - t1
        assert abort_elapsed < 0.5

        step_task.cancel()
        with pytest.raises((asyncio.CancelledError, RuntimeError)):
            await asyncio.wait_for(step_task, timeout=3.0)
        await asyncio.to_thread(proc.wait, 2.0)
        assert proc.poll() is not None
    finally:
        await asyncio.wait_for(real_sess.close(reusable=False), timeout=3.0)


@posix_only
async def test_persistent_vision_session_respects_task_accounting_and_budgets(
    isolated_env, tmp_path, monkeypatch
):
    """PR #398 P2: Persistent HarnessVisionSession.step() (in FastHandsRunner and /show)
    must go through wrap_llm_result() so steps and parse retries reserve/reconcile
    LLM calls, tokens, cost, and concurrency slots, and stop with BudgetExceeded."""
    from contextlib import asynccontextmanager
    from decimal import Decimal

    from cognitrix.tasks import accounting
    from cognitrix.tasks.budget import BudgetExceeded, BudgetLedger, TaskBudget

    _allow_local_clis(monkeypatch)
    log_path = tmp_path / 'acp_budget.jsonl'
    replies_path = tmp_path / 'acp_budget_replies.json'
    fake_agy = _make_fake_cli(tmp_path, 'fake-agy-budget', _fake_acp_vision_script(log_path, replies_path))
    monkeypatch.setattr(harness, 'find_program', lambda k: fake_agy if k == 'antigravity-cli' else None)

    class _SpyLimiter:
        def __init__(self) -> None:
            self.entered: list[tuple[str, str, str]] = []
            self.exited: list[tuple[str, str, str]] = []

        @asynccontextmanager
        async def slot(self, provider: str, model: str, actor_key: str):
            entry = (provider, model, actor_key)
            self.entered.append(entry)
            try:
                yield
            finally:
                self.exited.append(entry)

    # 1. Initial step (malformed JSON) + parse retry (done) both count toward
    #    llm_calls, prompt/completion tokens, cost_usd, and concurrency slots.
    replies_path.write_text(
        json.dumps([
            {'text': 'not valid json'},
            {'text': json.dumps({'action': 'done', 'summary': 'Budgeted step done'})},
        ]),
        encoding='utf-8',
    )
    driver, _backend = _make_driver(sandbox=True)
    pricing = {
        'antigravity-cli/gemini-3.8-flash-medium': {
            'prompt_per_million': '100',
            'completion_per_million': '200',
        }
    }
    ledger1 = BudgetLedger(
        TaskBudget(max_llm_calls=2, max_tokens=2000, max_cost_usd=Decimal('0.50')),
        provider='antigravity-cli',
        model='gemini-3.8-flash-medium',
        pricing=pricing,
    )
    limiter1 = _SpyLimiter()
    llm = side.HeadlessHarnessLLM(
        provider='antigravity-cli',
        model='gemini-3.8-flash-medium',
        max_tokens=100,
    )

    ctx_tok = set_execution_context(ToolExecutionContext(user_id='u-budget', agent_id='a-budget'))
    try:
        async with accounting.task_accounting_scope(ledger1, actor_key='u-budget', limiter=limiter1):
            res = await FastHandsRunner(llm=llm).run(driver, 1, 'Finish budgeted goal', max_steps=4)
        assert res.status == 'done'
        snap1 = ledger1.snapshot()
        assert snap1['llm_calls'] == 2
        assert snap1['prompt_tokens'] == 40
        assert snap1['completion_tokens'] == 20
        assert snap1['total_tokens'] == 60
        assert Decimal(snap1['cost_usd']) == Decimal('0.008000')
        assert len(limiter1.entered) == 2
        assert limiter1.entered == limiter1.exited
        assert limiter1.entered[0] == ('antigravity-cli', 'gemini-3.8-flash-medium', 'u-budget')

        # 2. Exhausted max_llm_calls=1 stops BEFORE the parse retry runs!
        log_path.write_text('', encoding='utf-8')
        replies_path.write_text(
            json.dumps([
                {'text': 'malformed json triggers retry'},
                {'text': json.dumps({'action': 'done', 'summary': 'should not execute'})},
            ]),
            encoding='utf-8',
        )
        ledger2 = BudgetLedger(
            TaskBudget(max_llm_calls=1, max_tokens=2000),
            provider='antigravity-cli',
            model='gemini-3.8-flash-medium',
        )
        limiter2 = _SpyLimiter()
        async with accounting.task_accounting_scope(ledger2, actor_key='u-budget', limiter=limiter2):
            with pytest.raises(BudgetExceeded, match='llm_calls'):
                await FastHandsRunner(llm=llm).run(driver, 1, 'Stop before retry', max_steps=4)
        assert ledger2.snapshot()['llm_calls'] == 1
        assert len(limiter2.entered) == 2
        assert limiter2.entered == limiter2.exited
        events2 = [json.loads(line) for line in log_path.read_text(encoding='utf-8').splitlines() if line.strip()]
        assert len([e for e in events2 if e['event'] == 'session/prompt']) == 1

        # 2b. Exhausted max_tokens stops before sending any prompt!
        log_path.write_text('', encoding='utf-8')
        ledger_tok = BudgetLedger(
            TaskBudget(max_llm_calls=5, max_tokens=50),
            provider='antigravity-cli',
            model='gemini-3.8-flash-medium',
        )
        async with accounting.task_accounting_scope(ledger_tok, actor_key='u-budget', limiter=_SpyLimiter()):
            with pytest.raises(BudgetExceeded, match='tokens'):
                await FastHandsRunner(llm=llm).run(driver, 1, 'Exceed token budget', max_steps=4)
        events_tok = [json.loads(line) for line in log_path.read_text(encoding='utf-8').splitlines() if line.strip()]
        assert len([e for e in events_tok if e['event'] == 'session/prompt']) == 0

        # 3. Exhausted max_cost_usd stops before step 2 runs.
        log_path.write_text('', encoding='utf-8')
        replies_path.write_text(
            json.dumps([
                {'text': json.dumps({'action': 'set_text', 'element': 0, 'text': 'hi'})},
                {'text': json.dumps({'action': 'done', 'summary': 'should not execute'})},
            ]),
            encoding='utf-8',
        )
        cost_pricing = {
            'antigravity-cli/gemini-3.8-flash-medium': {
                'prompt_per_million': '1000',
                'completion_per_million': '1000',
            }
        }
        ledger3 = BudgetLedger(
            TaskBudget(max_llm_calls=5, max_cost_usd=Decimal('0.035')),
            provider='antigravity-cli',
            model='gemini-3.8-flash-medium',
            pricing=cost_pricing,
        )
        tight_llm = side.HeadlessHarnessLLM(
            provider='antigravity-cli',
            model='gemini-3.8-flash-medium',
            max_tokens=1,
        )
        limiter3 = _SpyLimiter()
        sess_cost = HarnessVisionSession(tight_llm, system_prompt='s', json_mode=True)
        await sess_cost.start()
        try:
            async with accounting.task_accounting_scope(ledger3, actor_key='u-budget', limiter=limiter3):
                r1 = await sess_cost.step('a')
                assert r1.error is None
                assert Decimal(ledger3.snapshot()['cost_usd']) == Decimal('0.030000')
                with pytest.raises(BudgetExceeded, match='cost_usd'):
                    await sess_cost.step('b' * 30)
        finally:
            await sess_cost.close(reusable=False)

        # 4. _run_direct_show() propagates BudgetExceeded rather than swallowing it
        #    and falling back to one-shot complete_headless or control matching.
        png_buf = io.BytesIO()
        Image.new('RGB', (200, 150), (240, 240, 240)).save(png_buf, format='PNG')
        shot_uri = 'data:image/png;base64,' + base64.b64encode(png_buf.getvalue()).decode('ascii')

        def fake_look(**kw):
            misc_tools.queue_image(shot_uri)
            return ToolOutcome.success("Window 42 'App', snapshot s1.\n[0] Button 'Run' at (100,60)\n")

        monkeypatch.setattr(computer_tools, 'look_at_window', fake_look)
        oneshot_called: list[bool] = []
        monkeypatch.setattr(
            harness,
            'complete_headless',
            lambda *a, **kw: (oneshot_called.append(True), asyncio.sleep(0))[1],
        )
        ledger4 = BudgetLedger(
            TaskBudget(max_llm_calls=1),
            provider='antigravity-cli',
            model='gemini-3.8-flash-medium',
            initial_usage={'llm_calls': 1},
        )
        agent = Agent(
            id='asst-show-budget',
            name='Assistant',
            owner_id='u-budget',
            system_prompt='Base.',
            llm=LLM(provider='antigravity-cli', model='gemini-3.8-flash-medium'),
        )
        async with accounting.task_accounting_scope(ledger4, actor_key='u-budget', limiter=_SpyLimiter()):
            with pytest.raises(BudgetExceeded, match='llm_calls'):
                await qa._run_direct_show(agent, 42, 'Run button', fast_llm=llm, timeout=5.0)
        assert oneshot_called == []
    finally:
        reset_execution_context(ctx_tok)


async def test_codex_cancelled_image_staging_reclaims_orphan_dir_after_close(
    isolated_env, monkeypatch
):
    """PR #398 P2: Cancelling a Codex step during _stage_codex_image_sync() followed by
    close() must not leave an orphaned screenshot temp directory on disk."""
    import tempfile as _tempfile
    import threading

    from cognitrix.providers import harness_attach

    png_buf = io.BytesIO()
    Image.new('RGB', (16, 16), (20, 40, 60)).save(png_buf, format='PNG')
    tiny_b64 = base64.b64encode(png_buf.getvalue()).decode('ascii')

    # Case A: Cancelled while tempfile.mkdtemp is in-flight (before _img_tmp_dir is set),
    # and close() completes BEFORE mkdtemp returns!
    mkdtemp_started = threading.Event()
    allow_mkdtemp = threading.Event()
    created_dirs_a: list[str] = []
    orig_mkdtemp = _tempfile.mkdtemp

    def slow_mkdtemp(*a, **kw):
        mkdtemp_started.set()
        allow_mkdtemp.wait(timeout=5.0)
        p = orig_mkdtemp(*a, **kw)
        created_dirs_a.append(p)
        return p

    monkeypatch.setattr(_tempfile, 'mkdtemp', slow_mkdtemp)

    sess_a = HarnessVisionSession(side.HeadlessHarnessLLM(provider='codex', model='gpt-5.4-mini'))
    sess_a._mode = 'codex'
    sess_a._started = True
    sess_a.session_id = 'th-stage-cancel-a'

    t_a = asyncio.create_task(
        sess_a.step('click ok', image_b64=tiny_b64, image_mime='image/png', timeout_s=10.0)
    )
    deadline = time.monotonic() + 3.0
    while not mkdtemp_started.is_set() and time.monotonic() < deadline:
        await asyncio.sleep(0.01)
    assert mkdtemp_started.is_set()

    t_a.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t_a

    # close() finishes BEFORE the background worker finishes mkdtemp!
    await sess_a.close(reusable=False)
    allow_mkdtemp.set()

    deadline = time.monotonic() + 3.0
    while (not created_dirs_a or os.path.exists(created_dirs_a[0])) and time.monotonic() < deadline:
        await asyncio.sleep(0.02)
    assert len(created_dirs_a) == 1
    assert not os.path.exists(created_dirs_a[0])

    # Case B: Cancelled while harness_attach._write is in-flight (after mkdtemp assigned _img_tmp_dir),
    # and close() runs before _write returns!
    monkeypatch.setattr(_tempfile, 'mkdtemp', orig_mkdtemp)
    write_started = threading.Event()
    allow_write = threading.Event()
    written_dirs_b: list[str] = []
    orig_write = harness_attach._write

    def slow_write(folder, name, raw):
        written_dirs_b.append(str(folder))
        write_started.set()
        allow_write.wait(timeout=5.0)
        return orig_write(folder, name, raw)

    monkeypatch.setattr(harness_attach, '_write', slow_write)

    sess_b = HarnessVisionSession(side.HeadlessHarnessLLM(provider='codex', model='gpt-5.4-mini'))
    sess_b._mode = 'codex'
    sess_b._started = True
    sess_b.session_id = 'th-stage-cancel-b'

    t_b = asyncio.create_task(
        sess_b.step('click ok', image_b64=tiny_b64, image_mime='image/png', timeout_s=10.0)
    )
    deadline = time.monotonic() + 3.0
    while not write_started.is_set() and time.monotonic() < deadline:
        await asyncio.sleep(0.01)
    assert write_started.is_set()

    t_b.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t_b

    await sess_b.close(reusable=False)
    allow_write.set()

    deadline = time.monotonic() + 3.0
    while (not written_dirs_b or os.path.exists(written_dirs_b[0])) and time.monotonic() < deadline:
        await asyncio.sleep(0.02)
    assert len(written_dirs_b) == 1
    assert not os.path.exists(written_dirs_b[0])


