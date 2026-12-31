"""Track 3 / Wave 3: First-Class CLI Citizenship tests."""
from __future__ import annotations

import json
from contextlib import contextmanager
from decimal import Decimal
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from cognitrix import app_settings
from cognitrix.providers import backup, catalog, chat_model, harness, live_models
from cognitrix.providers.base import LLM, MissingApiKey
from cognitrix.tools import utils as tool_utils
from cognitrix.usage import harness_limits, pricing

# Preserve real catalog._usable because conftest patches it to False for all tests.
_REAL_CATALOG_USABLE = catalog._usable


@pytest.fixture
def isolated_harness_env(tmp_path, monkeypatch):
    """Isolate harness_limits, saved keys, and host CLI policy per test."""
    from cognitrix.config import settings

    workdir = tmp_path / 'workdir'
    workdir.mkdir()
    monkeypatch.setattr(settings, 'workdir', workdir)
    monkeypatch.setattr(harness_limits, '_file', lambda: workdir / 'harness_limits.json')
    monkeypatch.setenv('COGNITRIX_ALLOW_HOST_CLIS', '1')
    monkeypatch.delenv('COGNITRIX_DESKTOP', raising=False)
    tool_utils.invalidate_host_cli_policy_cache()
    backup.reset()
    yield workdir
    backup.reset()
    tool_utils.invalidate_host_cli_policy_cache()


# ---------------------------------------------------------------------------
# 1. catalog.py: CLI registration, _usable, _signed_in, menu, pick
# ---------------------------------------------------------------------------

def test_catalog_registers_all_five_cli_harnesses_with_size_tiers(isolated_harness_env, monkeypatch):
    monkeypatch.setattr(catalog, '_usable', _REAL_CATALOG_USABLE)
    for cli in ('claude-code', 'codex', 'copilot-cli', 'opencode', 'antigravity-cli'):
        notes = [n for n in catalog.NOTES if n.provider == cli]
        sizes = {n.size for n in notes}
        assert sizes == {'small', 'medium', 'large'}, f'{cli} missing tiers: {sizes}'

    # Short aliases for Claude Code map to their canonical notes.
    assert catalog.note_for('claude-code', 'haiku').size == 'small'
    assert catalog.note_for('claude-code', 'sonnet').size == 'medium'
    assert catalog.note_for('claude-code', 'opus').size == 'large'


def test_catalog_usable_signed_in_menu_and_pick_for_clis(isolated_harness_env, monkeypatch):
    from cognitrix.config import settings

    monkeypatch.setattr(catalog, '_usable', _REAL_CATALOG_USABLE)
    monkeypatch.setattr(type(settings), 'has_api_key', lambda self, p: False)
    monkeypatch.setattr(harness, 'installed', lambda: {
        'claude-code': '/usr/bin/claude',
        'codex': '/usr/bin/codex',
    })
    monkeypatch.setattr(catalog, '_prices', lambda: {})

    assert catalog._signed_in('claude-code') is True
    assert catalog._signed_in('codex') is True
    assert catalog._signed_in('opencode') is False
    assert catalog._usable('claude-code', 'claude-sonnet-5-6') is True

    choices = catalog.menu(None)
    providers = {c.provider for c in choices}
    assert providers == {'claude-code', 'codex'}
    assert catalog.pick(choices, size='small', prefer='claude-code').size == 'small'
    assert catalog.pick(choices, size='medium', prefer='codex').provider == 'codex'
    assert catalog.pick(choices, size='large', avoid='claude-code').provider == 'codex'

    # Blocked by quota in harness_limits -> no longer usable.
    harness_limits.note_hit('codex', message='limit reached')
    assert catalog._usable('codex', 'gpt-6.2-sol') is False
    assert {c.provider for c in catalog.menu(None)} == {'claude-code'}

    # Disabled host CLIs -> no CLI harness is usable.
    monkeypatch.setenv('COGNITRIX_ALLOW_HOST_CLIS', '0')
    assert catalog._signed_in('claude-code') is False
    assert catalog._usable('claude-code', 'claude-sonnet-5-6') is False


# ---------------------------------------------------------------------------
# 2. backup.py: CLI-to-CLI and CLI-to-API failover with harness_limits
# ---------------------------------------------------------------------------

def test_backup_cli_to_cli_and_cli_to_api_failover(isolated_harness_env, monkeypatch):
    from cognitrix.config import settings

    monkeypatch.setattr(type(settings), 'has_api_key', lambda self, p: p == 'openai')
    monkeypatch.setattr(type(settings), 'get_api_key', lambda self, p: 'sk-test' if p == 'openai' else '')
    monkeypatch.setattr(harness, 'installed', lambda: {
        'claude-code': '/usr/bin/claude',
        'codex': '/usr/bin/codex',
        'antigravity-cli': '/usr/bin/agy',
    })

    # Exhaust codex so failover skips codex and picks antigravity-cli before OpenAI API.
    harness_limits.note_hit('codex', message='quota exceeded')
    assert backup._usable('codex') is False
    assert backup._usable('antigravity-cli') is True

    primary = LLM(provider='claude-code', model='claude-sonnet-5-6', harness_mode='read_only')
    picked = backup.backup_for(primary)
    assert picked is not None
    assert picked.provider == 'antigravity-cli'
    assert picked.harness_mode == 'read_only'

    # Exhaust antigravity-cli too -> falls back to OpenAI API.
    harness_limits.note_hit('antigravity-cli', message='quota exceeded')
    api_picked = backup.backup_for(primary)
    assert api_picked is not None
    assert api_picked.provider == 'openai'

    # When host CLIs are disallowed, CLI backups are skipped even if configured.
    monkeypatch.setenv('COGNITRIX_ALLOW_HOST_CLIS', '0')
    assert backup._usable('claude-code') is False
    app_settings.override('COGNITRIX_BACKUP_MODEL', 'claude-code:claude-sonnet-5-6')
    fallback = backup.backup_for(LLM(provider='antigravity-cli', model='gemini-4-carbon-high'))
    assert fallback is not None and fallback.provider == 'openai'
    app_settings.override('COGNITRIX_BACKUP_MODEL', None)


# ---------------------------------------------------------------------------
# 3. chat_model.py: relative switches and _budget_refusal for CLIs
# ---------------------------------------------------------------------------

def test_chat_model_relative_switch_and_budget_for_clis(isolated_harness_env, monkeypatch):
    from cognitrix.config import settings
    from cognitrix.tasks import accounting
    from cognitrix.tasks.budget import UnknownModelPricing

    monkeypatch.setattr(catalog, '_usable', _REAL_CATALOG_USABLE)
    monkeypatch.setattr(type(settings), 'has_api_key', lambda self, p: False)
    monkeypatch.setattr(harness, 'installed', lambda: {'claude-code': '/usr/bin/claude'})
    monkeypatch.setattr(catalog, '_prices', lambda: {})

    agent = SimpleNamespace(
        id='a1',
        name='CLI Helper',
        llm=LLM(provider='claude-code', model='claude-sonnet-5-6'),
        tools=[],
    )
    rows = chat_model.menu(agent)
    assert {c.size for c in rows if c.provider == 'claude-code'} == {'small', 'medium', 'large'}

    stronger = chat_model.resolve('stronger', agent, ('claude-code', 'claude-sonnet-5-6'))
    assert isinstance(stronger, tuple) and stronger[0] == 'claude-code'
    assert catalog.note_for(*stronger).size == 'large'

    cheaper = chat_model.resolve('cheaper', agent, ('claude-code', 'claude-sonnet-5-6'))
    assert isinstance(cheaper, tuple) and cheaper[0] == 'claude-code'
    assert catalog.note_for(*cheaper).size == 'small'

    medium = chat_model.resolve('medium', agent, ('claude-code', 'claude-haiku-5-5'))
    assert isinstance(medium, tuple) and medium[0] == 'claude-code'
    assert catalog.note_for(*medium).size == 'medium'

    # Task cost cap must not spuriously block CLI harness switches.
    class StrictLedger:
        def price_for(self, provider, model):
            raise UnknownModelPricing(f'no price for {provider}/{model}')

    monkeypatch.setattr(accounting, 'current_task_accounting', lambda: SimpleNamespace(ledger=StrictLedger()))
    assert chat_model._budget_refusal('claude-code', 'claude-opus-5-6') == ''
    assert 'cost limit' in chat_model._budget_refusal('openai', 'gpt-unknown')


# ---------------------------------------------------------------------------
# 4. live_models.py: _claude_code fallback without Anthropic API key
# ---------------------------------------------------------------------------

def test_live_models_claude_code_falls_back_without_anthropic_key(monkeypatch):
    def no_key(provider, *, refresh=False, llm=None):
        if provider == 'anthropic':
            raise MissingApiKey('Missing api_key for anthropic')
        raise AssertionError(f'unexpected provider {provider}')

    monkeypatch.setattr(live_models, 'get', no_key)
    found, live = live_models._claude_code(refresh=False)
    assert live is False
    assert found.provider == 'claude-code'
    assert found.models == list(harness.HARNESSES['claude-code'].models)
    assert found.complete is False


# ---------------------------------------------------------------------------
# 5. swarms/service.py & api/routes/swarms.py: cross-CLI workers & /models
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_swarms_cross_cli_parse_reachable_allowed_and_models(isolated_harness_env, monkeypatch, tmp_path):
    from odbms import DBMS

    from cognitrix.api.routes import swarms as swarms_route
    from cognitrix.common.security import AuthContext
    from cognitrix.config import _ensure_schema, settings
    from cognitrix.models.user import User
    from cognitrix.swarms import service as swarm_service

    monkeypatch.setattr(catalog, '_usable', _REAL_CATALOG_USABLE)
    monkeypatch.setattr(type(settings), 'has_api_key', lambda self, p: False)
    monkeypatch.setattr(harness, 'installed', lambda: {
        'claude-code': '/usr/bin/claude',
        'codex': '/usr/bin/codex',
    })
    monkeypatch.setattr(harness, 'find_program', lambda k: f'/usr/bin/{k}' if k in ('claude-code', 'codex') else None)
    monkeypatch.setattr(catalog, '_prices', lambda: {})

    lead_llm = LLM(provider='claude-code', model='claude-sonnet-5-6')
    lead = SimpleNamespace(id='lead-1', llm=lead_llm)
    choices = catalog.menu(lead_llm)

    assert swarm_service.parse_model('small', lead_llm, choices)['provider'] in ('claude-code', 'codex')
    assert swarm_service.parse_model('large', lead_llm, choices)['provider'] in ('claude-code', 'codex')
    parsed = swarm_service.parse_model('codex/gpt-6.2-sol', lead_llm, choices)
    assert parsed == {'provider': 'codex', 'model': 'gpt-6.2-sol'}

    # Cross-CLI reachability passes when catalog._usable is true.
    swarm_service._check_reachable(parsed, lead)

    # Blocked CLI redirects via _allowed_model to an allowed CLI.
    spec = swarm_service.WorkerSpec(brief='audit', kind='code', may_edit=True)
    codex_only = catalog.menu(None, rules={'blocked': ['claude-code']})
    picked, how = swarm_service._allowed_model(spec, lead, lead, codex_only, {'blocked': ['claude-code']})
    assert how == 'rules' and picked['provider'] == 'codex'

    # GET /swarms/models returns usable CLI harness models.
    await DBMS.initialize_async('sqlite', database=str(tmp_path / 'swarms.db'))
    await _ensure_schema()
    user = User(name='Ada', email='ada-swarms@example.com', password='x' * 20)
    await user.save()
    saved_user = await User.find_one({'email': 'ada-swarms@example.com'})

    async def empty_prices():
        return {}

    monkeypatch.setattr(pricing, 'load', empty_prices)
    res = await swarms_route.worker_models(AuthContext(user=saved_user))
    returned_providers = {m['provider'] for m in res['models']}
    assert {'claude-code', 'codex'} <= returned_providers


# ---------------------------------------------------------------------------
# 6. budget.py, caps.py, pricing.py: CLI estimated pricing
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_pricing_budget_and_caps_handle_cli_harnesses(tmp_path, monkeypatch):
    from odbms import DBMS

    from cognitrix import usage
    from cognitrix.config import _ensure_schema
    from cognitrix.tasks.budget import BudgetLedger, TaskBudget, UnknownModelPricing
    from cognitrix.usage import caps

    sample_prices = pricing.parse({'data': [
        {'id': 'anthropic/claude-sonnet-5.6', 'pricing': {'prompt': '0.000003', 'completion': '0.000015'}},
        {'id': 'google/gemini-4-carbon', 'pricing': {'prompt': '0.000004', 'completion': '0.00002'}},
    ]})
    monkeypatch.setitem(pricing._cache, 'prices', sample_prices)

    # Effort-suffixed Antigravity model resolves against Google pricing.
    counts = {'prompt_tokens': 1_000_000, 'completion_tokens': 100_000}
    assert pricing.estimated_cost(sample_prices, 'antigravity-cli', 'gemini-4-carbon-high', counts) == pytest.approx(6.0)
    # Unknown CLI model falls back cleanly to 0.0 instead of None.
    assert pricing.estimated_cost({}, 'copilot-cli', 'auto', counts) == 0.0
    # Known CLI model without live price cache uses built-in estimated rate.
    assert pricing.estimated_cost({}, 'claude-code', 'claude-sonnet-5-6', counts) > 0

    # BudgetLedger with max_cost_usd never raises UnknownModelPricing for CLIs.
    ledger = BudgetLedger(TaskBudget(max_cost_usd=Decimal('5')), pricing={})
    res, _ = await ledger.begin_bounded_llm_call(1000, 500, provider='claude-code', model='claude-sonnet-5-6')
    await res.reconcile(1500, prompt_tokens=1000, completion_tokens=500)
    assert Decimal(ledger.snapshot()['cost_usd']) > Decimal('0')

    # Plan-included unknown CLI slug falls back to $0 without raising.
    res2, _ = await ledger.begin_bounded_llm_call(100, 100, provider='copilot-cli', model='auto')
    await res2.reconcile(200, prompt_tokens=100, completion_tokens=100)

    # Non-harness unknown model still raises UnknownModelPricing.
    with pytest.raises(UnknownModelPricing):
        await ledger.begin_bounded_llm_call(10, 10, provider='openai', model='totally-unknown')

    # Spending caps month_used tracks CLI estimated cost cleanly.
    await DBMS.initialize_async('sqlite', database=str(tmp_path / 'caps.db'))
    await _ensure_schema()

    async def fake_load():
        return sample_prices

    monkeypatch.setattr(pricing, 'load', fake_load)
    await usage.add('u-cli', 'agent-1', 'claude-code', 'claude-sonnet-5-6', counts)
    used = await caps.month_used('u-cli')
    assert used['cost'] == pytest.approx(4.5)
    assert used['unpriced_tokens'] == 0


# ---------------------------------------------------------------------------
# 7. onboarding.py: _harness_options, _suggested_provider, skip_setup, _build_llm
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_onboarding_prefers_usable_cli_and_checks_cannot_run_here(isolated_harness_env, tmp_path, monkeypatch):
    from odbms import DBMS

    from cognitrix.api.routes import onboarding
    from cognitrix.common.security import AuthContext
    from cognitrix.config import _ensure_schema, settings
    from cognitrix.models.user import User

    await DBMS.initialize_async('sqlite', database=str(tmp_path / 'onboard.db'))
    await _ensure_schema()
    monkeypatch.setattr(type(settings), 'has_api_key', lambda self, p: False)
    monkeypatch.setattr(type(settings), 'get_api_key', lambda self, p: '')
    monkeypatch.setattr(harness, 'installed', lambda: {'claude-code': '/usr/bin/claude'})
    monkeypatch.setattr(harness, 'find_program', lambda k: '/usr/bin/claude' if k == 'claude-code' else None)

    options = onboarding._provider_options()
    cc = next(o for o in options if o['id'] == 'claude-code')
    assert cc['installed'] is True
    assert cc['ready'] is True
    assert cc['has_key'] is True
    assert onboarding._suggested_provider(options) == 'claude-code'

    # skip_setup falls back to usable CLI before ollama.
    user = User(name='Ada', email='ada-cli@example.com', password='x' * 20)
    await user.save()
    saved_user = await User.find_one({'email': 'ada-cli@example.com'})
    skipped = await onboarding.skip_setup(AuthContext(user=saved_user))
    assert skipped['agent']['llm']['provider'] == 'claude-code'

    # _build_llm checks harness.cannot_run_here().
    monkeypatch.setenv('COGNITRIX_ALLOW_HOST_CLIS', '0')
    with pytest.raises(HTTPException) as exc:
        onboarding._build_llm(onboarding.AssistantSetup(provider='claude-code', model='claude-sonnet-5-6'))
    assert exc.value.status_code == 400
    assert 'desktop app' in exc.value.detail


# ---------------------------------------------------------------------------
# 8. config.py: list_available_providers, validate_required_settings, summary
# ---------------------------------------------------------------------------

def test_config_includes_usable_clis_and_all_providers(isolated_harness_env, monkeypatch):
    from cognitrix.config import settings
    from cognitrix.providers import chatgpt_plan

    monkeypatch.setattr(type(settings), 'has_api_key', lambda self, p: p in ('openrouter', 'vertex', 'bedrock', 'cerebras'))
    monkeypatch.setattr(chatgpt_plan, 'status', lambda: {'signed_in': True})
    monkeypatch.setenv('OLLAMA_BASE_URL', 'http://localhost:11434/v1')
    monkeypatch.setattr(harness, 'installed', lambda: {'claude-code': '/usr/bin/claude'})

    avail = settings.list_available_providers()
    for expected in ('openrouter', 'vertex', 'bedrock', 'cerebras', 'chatgpt', 'ollama', 'claude-code'):
        assert expected in avail
    assert settings.validate_required_settings()['at_least_one_llm_provider'] is True
    summary = settings.get_config_summary()
    assert 'claude-code' in summary['available_providers']


# ---------------------------------------------------------------------------
# 9. health.py: CLI readiness in Models group, no spurious model:none
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_health_reflects_usable_clis_in_models_without_model_none(isolated_harness_env, monkeypatch):
    from cognitrix import health
    from cognitrix.config import settings

    user = SimpleNamespace(id='u1', email='u1@example.com')
    monkeypatch.setattr(type(settings), 'has_api_key', lambda self, p: False)
    monkeypatch.setattr(harness, 'installed', lambda: {'claude-code': '/usr/bin/claude'})

    checks = await health.checks_for(user)
    by_id = {c.id: c for c in checks}
    assert 'model:none' not in by_id
    assert 'cli:claude-code' in by_id
    assert by_id['cli:claude-code'].group == 'Models'

    # No API keys and no usable CLIs -> model:none is emitted.
    monkeypatch.setattr(harness, 'installed', lambda: {})
    checks_empty = await health.checks_for(user)
    assert any(c.id == 'model:none' for c in checks_empty)


# ---------------------------------------------------------------------------
# 10. CLI defaults: main_assistant._default_provider & handlers_skills._skill_provider
# ---------------------------------------------------------------------------

def test_cli_defaults_probe_installed_usable_cli(isolated_harness_env, monkeypatch):
    from cognitrix.cli import handlers_skills, main_assistant
    from cognitrix.config import settings
    from cognitrix.providers import saved_keys

    monkeypatch.setattr(type(settings), 'has_api_key', lambda self, p: False)
    monkeypatch.setattr(type(settings), 'get_api_key', lambda self, p: '')
    monkeypatch.setattr(saved_keys, 'saved_providers', lambda: set())
    monkeypatch.setattr(harness, 'installed', lambda: {'antigravity-cli': '/usr/bin/agy'})

    assert main_assistant._default_provider() == 'antigravity-cli'
    assert handlers_skills._skill_provider() == 'antigravity-cli'


# ---------------------------------------------------------------------------
# 11. app_control/usage_tool.py: _provider_health & _summon_provider_key_widget
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_usage_tool_provider_health_and_sandbox_plan_widget(isolated_harness_env, tmp_path, monkeypatch):
    from odbms import DBMS

    from cognitrix.app_control.models import InlineWidgetPayload
    from cognitrix.config import _ensure_schema
    from cognitrix.models.user import User
    from cognitrix.safety import approval_gate
    from cognitrix.tools.app_control import manage_usage
    from cognitrix.tools.utils import ToolExecutionContext, reset_execution_context, set_execution_context

    await DBMS.initialize_async('sqlite', database=str(tmp_path / 'usage_tool.db'))
    await _ensure_schema()
    await User(name='Admin', email='admin-w3@example.com', password='x' * 24, role='admin').save()
    admin = await User.find_one({'email': 'admin-w3@example.com'})

    monkeypatch.setattr(harness, 'installed', lambda: {'claude-code': '/usr/bin/claude', 'codex': '/usr/bin/codex'})

    @contextmanager
    def _as_admin():
        async def noop(_ev):
            return None

        ec = set_execution_context(ToolExecutionContext(user_id=str(admin.id), session_id='s-w3'))
        wt = approval_gate.web_turn_ctx.set({'emit': noop, 'session_id': 's-w3', 'user_key': str(admin.id), 'origin': 'web'})
        try:
            yield
        finally:
            approval_gate.web_turn_ctx.reset(wt)
            reset_execution_context(ec)

    with _as_admin():
        # Unfiltered provider_health includes all 5 CLI harnesses.
        all_h = await manage_usage.run(action='provider_health')
        assert all_h.outcome.status == 'success'
        all_data = json.loads(all_h.outcome.text)
        assert {h['id'] for h in all_data['harnesses']} == set(harness.HARNESSES.keys())

        # Filtered provider_health accepts each of the 5 CLI harnesses.
        for cli in harness.HARNESSES:
            one = await manage_usage.run(action='provider_health', provider=cli)
            assert one.outcome.status == 'success', f'{cli}: {one.outcome.text}'
            one_data = json.loads(one.outcome.text)
            assert len(one_data['harnesses']) == 1 and one_data['harnesses'][0]['id'] == cli

        # Summon sandbox CLI plan sign-in widgets.
        w_claude = await manage_usage.run(action='summon_provider_key_widget', provider='claude-code')
        assert w_claude.outcome.status == 'success'
        assert w_claude.outcome.widget['data']['endpoint'] == '/api/v1/computer/sandbox/plan-signins/claude'
        assert w_claude.outcome.widget['data']['method'] == 'PUT'
        InlineWidgetPayload.model_validate(w_claude.outcome.widget)

        w_codex = await manage_usage.run(action='summon_provider_key_widget', kind='sandbox_plan_signin', provider='codex')
        assert w_codex.outcome.status == 'success'
        assert w_codex.outcome.widget['data']['endpoint'] == '/api/v1/computer/sandbox/plan-signins/codex/login'
        assert w_codex.outcome.widget['data']['method'] == 'POST'
        InlineWidgetPayload.model_validate(w_codex.outcome.widget)


# ---------------------------------------------------------------------------
# Audit Finding 1: CLI failover without TurnInfo & pinned CLI backup TurnInfo
# ---------------------------------------------------------------------------

def test_backup_for_never_fails_over_detached_api_caller_to_raw_cli(isolated_harness_env, monkeypatch):
    from cognitrix.common.process_security import HostProcessMode
    from cognitrix.config import settings

    monkeypatch.setattr(type(settings), 'has_api_key', lambda self, p: False)
    monkeypatch.setattr(type(settings), 'get_api_key', lambda self, p: '')
    monkeypatch.setattr(harness, 'installed', lambda: {'claude-code': '/usr/bin/claude', 'codex': '/usr/bin/codex'})

    api_llm = LLM(provider='openai', model='gpt-5.4', api_key='sk-test')
    # Detached API caller (harness.turn.get() is None): must NOT fail over to a raw host CLI.
    tok = harness.turn.set(None)
    try:
        assert backup.backup_for(api_llm) is None
        app_settings.override('COGNITRIX_BACKUP_MODEL', 'claude-code:claude-sonnet-5-6')
        assert backup.backup_for(api_llm) is None
    finally:
        app_settings.override('COGNITRIX_BACKUP_MODEL', None)
        harness.turn.reset(tok)

    # With an active TurnInfo, API->CLI failover is permitted on trusted hosts.
    tok2 = harness.turn.set(harness.TurnInfo(
        session_id='chat-1:agent-1', folders=(), host_process_mode=HostProcessMode.TRUSTED_LOCAL,
    ))
    try:
        picked = backup.backup_for(api_llm)
        assert picked is not None and harness.is_harness(picked.provider)
    finally:
        harness.turn.reset(tok2)


@pytest.mark.asyncio
async def test_session_sets_turn_info_when_pinned_backup_is_cli(isolated_harness_env, tmp_path, monkeypatch):
    from cognitrix.common.folders import WRITE, Folder
    from cognitrix.common.process_security import HostProcessMode
    from cognitrix.providers.base import LLMManager
    from cognitrix.sessions.base import Session
    from cognitrix.sessions.context import SlidingWindowContextManager
    from cognitrix.tools.utils import ToolExecutionContext
    from cognitrix.utils.llm_response import LLMResponse

    monkeypatch.setattr(harness, 'installed', lambda: {
        'claude-code': '/usr/bin/claude',
        'codex': '/usr/bin/codex',
    })
    app_settings.override('COGNITRIX_BACKUP_MODEL', 'codex:gpt-6.2-sol')

    seen_calls: list[tuple[str, bool, str]] = []
    seen_approver_labels: list[str] = []
    codex_round = 0

    async def fake_generate(llm, prompt, stream=False, tools=None, **kwds):
        nonlocal codex_round
        t = harness.turn.get()
        seen_calls.append((llm.provider, t is not None, t.host_process_mode.value if t else ''))
        if llm.provider == 'claude-code':
            err = LLMResponse(llm_response='Authentication required', error='Authentication required')
            err.current_chunk = err.error

            async def _fail():
                yield err

            return _fail()

        codex_round += 1
        if codex_round == 1:
            tc = LLMResponse(
                llm_response='',
                tool_calls=[{'name': 'echo_tool', 'arguments': {'text': 'ping'}, 'tool_call_id': 'tc-cli-1'}],
            )
            tc.current_chunk = ''

            async def _round1():
                yield tc

            return _round1()

        final = LLMResponse()
        final.add_chunk('Pinned CLI reply')
        final.current_chunk = 'Pinned CLI reply'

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

    class _FakeAgent:
        id = 'agent-cli-pin'
        name = 'Coder'
        owner_id = 'u1'
        tools = [_EchoTool()]
        knowledge = []
        sub_agents = []
        automation = {}
        llm = LLM(provider='claude-code', model='claude-sonnet-5-6')

        def formatted_system_prompt(self):
            return 'You are helpful.'

        def get_context_manager(self):
            return SlidingWindowContextManager(max_messages=20)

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

    sess = Session(agent_id='agent-cli-pin', user_id='u1')
    sess.chat = []
    orig_approver = sess._cli_approver

    def _spy_approver(ag, label, *args, **kwargs):
        seen_approver_labels.append(label)
        return orig_approver(ag, label, *args, **kwargs)

    async def noop(*_a, **_kw):
        return None

    async def no_files(*_a, **_kw):
        return []

    monkeypatch.setattr(sess, '_cli_approver', _spy_approver)
    monkeypatch.setattr(Session, 'save', noop)
    monkeypatch.setattr(Session, '_checkpoint', noop)
    monkeypatch.setattr(Session, '_maybe_compact_turn', noop)
    monkeypatch.setattr(Session, '_files_made', no_files)

    ctx = ToolExecutionContext(
        user_id='u1',
        session_id=str(sess.id),
        host_process_mode=HostProcessMode.TRUSTED_LOCAL,
    )
    try:
        await sess(
            {'message': 'Check ping'},
            _FakeAgent(),
            interface='web',
            stream=True,
            output=noop,
            wsquery={'type': 'chat', 'action': 'reply'},
            record_history=True,
            persist_history=False,
            tool_context=ctx,
        )
    finally:
        app_settings.override('COGNITRIX_BACKUP_MODEL', None)

    # Round 0: claude-code fails -> codex backup runs with TurnInfo -> codex pinned.
    # Round 1: pinned codex runs directly with TurnInfo active and Codex approver label.
    assert seen_calls == [
        ('claude-code', True, HostProcessMode.TRUSTED_LOCAL.value),
        ('codex', True, HostProcessMode.TRUSTED_LOCAL.value),
        ('codex', True, HostProcessMode.TRUSTED_LOCAL.value),
    ]
    assert seen_approver_labels == [
        harness.harness_label('claude-code'),
        harness.harness_label('codex'),
    ]
