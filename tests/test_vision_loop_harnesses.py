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
