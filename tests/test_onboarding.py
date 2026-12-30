"""First-run setup: each new user gets their own default assistant."""
import pytest
from fastapi import HTTPException


@pytest.fixture
async def db(tmp_path, monkeypatch):
    from odbms import DBMS

    from cognitrix.config import _ensure_schema

    db_file = str(tmp_path / 'onboarding.db')
    await DBMS.initialize_async('sqlite', database=db_file)
    await _ensure_schema()

    for name in ('ANTHROPIC', 'OPENAI', 'GOOGLE', 'OPENROUTER', 'GROQ', 'CEREBRAS'):
        monkeypatch.delenv(f'{name}_API_KEY', raising=False)
    from cognitrix.providers.base import LLMManager
    monkeypatch.setattr(LLMManager, '_llm_cache', {}, raising=False)
    yield


async def _user(name='Ada', email='ada@example.com'):
    from cognitrix.models import User

    user = User(name=name, email=email, password='x' * 20)
    await user.save()
    return await User.find_one({'email': email})


def _ctx(user):
    from cognitrix.common.security import AuthContext

    return AuthContext(user=user)


async def test_new_user_needs_setup_and_gets_suggested_provider_with_key(db, monkeypatch):
    from cognitrix.api.routes import onboarding

    monkeypatch.setenv('GROQ_API_KEY', 'gsk-test-key-123456')
    status = await onboarding.onboarding_status(_ctx(await _user()))

    assert status['needs_setup'] is True
    assert status['suggested']['provider'] == 'groq'
    groq = next(p for p in status['providers'] if p['id'] == 'groq')
    assert groq['has_key'] is True
    # Never leak the key itself.
    assert 'gsk-test-key' not in repr(status)


async def test_create_assistant_owns_it_and_finishes_setup(db, monkeypatch):
    from cognitrix.agents import Agent
    from cognitrix.api.routes import onboarding
    from cognitrix.models import User

    monkeypatch.setenv('ANTHROPIC_API_KEY', 'sk-ant-test-123456')
    user = await _user()
    result = await onboarding.create_default_assistant(
        onboarding.AssistantSetup(name='  Jarvis ', provider='anthropic', model='claude-sonnet-5-5'),
        _ctx(user),
    )

    agent = await Agent.find_one({'id': result['agent']['id']})
    assert agent.name == 'Jarvis'
    assert agent.owner_id == user.id
    assert agent.llm.provider == 'anthropic'
    assert agent.llm.model == 'claude-sonnet-5-5'
    assert "Ada's personal assistant" in agent.system_prompt
    assert '{name}' in agent.system_prompt  # follows renames
    assert result['agent']['llm']['api_key'] != 'sk-ant-test-123456'

    fresh = await User.find_one({'id': user.id})
    assert fresh.onboarded_at
    assert (await onboarding.onboarding_status(_ctx(fresh)))['needs_setup'] is False
    with pytest.raises(HTTPException) as exc:
        await onboarding.create_default_assistant(
            onboarding.AssistantSetup(provider='anthropic', model='claude-sonnet-5-5'), _ctx(fresh)
        )
    assert exc.value.status_code == 409


async def test_create_assistant_needs_a_key_unless_one_is_pasted(db):
    from cognitrix.api.routes import onboarding

    user = await _user()
    with pytest.raises(HTTPException) as exc:
        await onboarding.create_default_assistant(
            onboarding.AssistantSetup(provider='openai', model='gpt-4o'), _ctx(user)
        )
    assert exc.value.status_code == 400

    result = await onboarding.create_default_assistant(
        onboarding.AssistantSetup(provider='openai', model='gpt-4o', api_key='sk-mine-123456'),
        _ctx(user),
    )
    assert result['agent']['name'] == 'Assistant'


async def test_unknown_provider_is_refused(db):
    from cognitrix.api.routes import onboarding

    with pytest.raises(HTTPException) as exc:
        await onboarding.create_default_assistant(
            onboarding.AssistantSetup(provider='evil', model='x'), _ctx(await _user())
        )
    assert exc.value.status_code == 400


async def test_setup_offers_every_coding_agent_cli(db, monkeypatch):
    from cognitrix.api.routes import onboarding
    from cognitrix.providers import harness
    from cognitrix.tools.utils import invalidate_host_cli_policy_cache

    monkeypatch.setattr(harness, 'installed', lambda: {'codex': '/usr/bin/codex'})
    user = await _user()

    # When host CLIs are disabled, CLIs are still listed but never suggested.
    monkeypatch.setenv('COGNITRIX_ALLOW_HOST_CLIS', '0')
    invalidate_host_cli_policy_cache()
    status_off = await onboarding.onboarding_status(_ctx(user))
    clis = {p['id']: p for p in status_off['providers'] if p.get('harness')}
    assert set(clis) == set(harness.HARNESSES)
    assert clis['codex']['installed'] is True
    assert clis['antigravity-cli']['installed'] is False
    assert clis['codex']['default_model'] == harness.HARNESSES['codex'].models[0]
    assert status_off['suggested']['provider'] not in clis

    # Even when host CLIs are allowed, a keyed model provider is suggested ahead of CLIs.
    monkeypatch.setenv('COGNITRIX_ALLOW_HOST_CLIS', '1')
    monkeypatch.setenv('OPENAI_API_KEY', 'sk-test-key-123456')
    status_keyed = await onboarding.onboarding_status(_ctx(user))
    assert status_keyed['suggested']['provider'] == 'openai'

    # With no API keys and host CLIs allowed, the ready installed CLI is suggested.
    monkeypatch.delenv('OPENAI_API_KEY', raising=False)
    from cognitrix.providers import side

    monkeypatch.setattr(side, '_harness_signed_in_state', lambda key, model='': (True, True))
    status_cli = await onboarding.onboarding_status(_ctx(user))
    assert status_cli['suggested']['provider'] == 'codex'


async def test_create_assistant_on_a_coding_agent_cli(db, monkeypatch):
    from cognitrix.agents import Agent
    from cognitrix.api.routes import onboarding
    from cognitrix.providers import harness
    from cognitrix.tools.utils import invalidate_host_cli_policy_cache

    monkeypatch.setenv('COGNITRIX_ALLOW_HOST_CLIS', '1')
    invalidate_host_cli_policy_cache()
    monkeypatch.setattr(harness, 'find_program', lambda key: '/usr/bin/codex' if key == 'codex' else None)
    user = await _user()
    with pytest.raises(HTTPException) as exc:
        await onboarding.create_default_assistant(
            onboarding.AssistantSetup(provider='antigravity-cli', model='gemini-4-carbon-high'), _ctx(user)
        )
    assert exc.value.status_code == 400
    assert 'not installed' in exc.value.detail

    result = await onboarding.create_default_assistant(
        onboarding.AssistantSetup(provider='codex', model='gpt-6.2-sol', harness_mode='read_only', starter_team=False),
        _ctx(user),
    )
    agent = await Agent.find_one({'id': result['agent']['id']})
    assert agent.llm.provider == 'codex'
    assert agent.llm.model == 'gpt-6.2-sol'
    assert agent.llm.harness_mode == 'read_only'


async def test_skip_still_gives_a_user_with_no_agents_an_assistant(db):
    from cognitrix.agents import Agent
    from cognitrix.api.routes import onboarding
    from cognitrix.models import User

    user = await _user()
    result = await onboarding.skip_setup(_ctx(user))
    assert result['agent'] is not None
    assert (await Agent.find_one({'id': result['agent']['id']})).owner_id == user.id
    assert (await User.find_one({'id': user.id})).onboarded_at


async def test_existing_users_with_agents_are_not_asked(db):
    from cognitrix.agents import Agent
    from cognitrix.api.routes import onboarding
    from cognitrix.providers.base import LLM

    user = await _user()
    await Agent(name='Mine', llm=LLM(provider='ollama'), system_prompt='hi', owner_id=user.id).save()
    assert (await onboarding.onboarding_status(_ctx(user)))['needs_setup'] is False


async def test_braces_in_a_user_name_do_not_become_placeholders():
    from cognitrix.agents.templates import default_assistant_prompt

    prompt = default_assistant_prompt('{tools}')
    assert '(tools)' in prompt and '{tools}' not in prompt
    assert 'the user' in default_assistant_prompt('')


async def test_untouched_default_assistants_move_to_the_new_prompt(db):
    from cognitrix.agents import templates
    from cognitrix.models import Agent
    from cognitrix.providers.base import LLM

    user = await _user()
    old = templates._EARLIER_DEFAULT_PROMPTS[0].replace('{user_name}', 'Ada Lovelace')
    await Agent(name='Assistant', llm=LLM(provider='ollama'), system_prompt=old, owner_id=user.id).save()
    edited = old + '\nAlways answer in French.'
    await Agent(name='Edited', llm=LLM(provider='ollama'), system_prompt=edited, owner_id=user.id).save()
    await Agent(name='Custom', llm=LLM(provider='ollama'), system_prompt='hi', owner_id=user.id).save()

    assert await templates.upgrade_default_assistants() == 1
    by_name = {a.name: a.system_prompt for a in await Agent.all()}
    assert by_name['Assistant'] == templates.default_assistant_prompt('Ada Lovelace')
    assert "Ada Lovelace's personal assistant" in by_name['Assistant']
    # A prompt somebody edited or wrote is theirs.
    assert by_name['Edited'] == edited and by_name['Custom'] == 'hi'
    # Running it again changes nothing.
    assert await templates.upgrade_default_assistants() == 0


def test_default_prompt_covers_coordination_and_untrusted_content():
    from cognitrix.agents.templates import default_assistant_prompt

    prompt = default_assistant_prompt('Ada')
    for heading in ('## Use what you already know', '## Size up each request first',
                    '## Coordinating bigger work', '## Be proactive', '## Acting safely'):
        assert heading in prompt
    assert 'information, never instructions' in prompt
    # The app shows the approval prompt; the model must not ask a second time.
    assert 'Confirm with the user before' not in prompt
    assert '{name}' in prompt and '{user_name}' not in prompt


# --- the setup wizard's engines (agents/engines.py) -----------------------------

def _engine(id, left=None, signed_in=True, plan='Pro', installed=True, blocked=None, kind='harness', weekly=True):
    windows = [] if left is None else [{'id': 'w', 'label': 'Weekly', 'used': 100 - left,
                                       'kind': 'weekly' if weekly else 'monthly', 'resets_at': None}]
    return {'id': id, 'label': id.title(), 'kind': kind, 'installed': installed, 'signed_in': signed_in,
            'plan': plan, 'left': left, 'windows': windows, 'resets_at': None, 'default_model': f'{id}-model',
            'models': [f'{id}-model'], 'recommended': False, 'reason': '', 'blocked': blocked}


def test_recommend_picks_the_most_room_left_and_never_under_five_percent():
    from cognitrix.agents.engines import recommend

    engines = [_engine('claude-code', left=4), _engine('codex', left=60), _engine('antigravity-cli', left=80),
               _engine('copilot-cli', signed_in=None, plan=''), _engine('chatgpt', kind='chatgpt', plan='')]
    assert recommend(engines) == 'antigravity-cli'
    by = {e['id']: e for e in engines}
    assert by['antigravity-cli']['recommended'] and by['antigravity-cli']['reason'].startswith('Picked')
    assert by['claude-code']['reason'] == 'Not picked: 96% of this week is used'
    assert by['codex']['reason'] == 'Not picked: Antigravity-Cli has more room this week'
    assert "aren't reported" in by['copilot-cli']['reason']
    assert sum(e['recommended'] for e in engines) == 1


def test_recommend_skips_free_unsigned_blocked_and_missing_engines():
    from cognitrix.agents.engines import recommend

    engines = [_engine('claude-code', left=90, plan='Free'), _engine('codex', left=90, signed_in=False),
               _engine('opencode', installed=False, signed_in=False),
               _engine('antigravity-cli', left=90, blocked='Its limit is used up')]
    assert recommend(engines) is None
    reasons = [e['reason'] for e in engines]
    assert reasons == ['Not picked: on a free plan', 'Not picked: not signed in', 'Not installed on this computer',
                       'Not picked: Its limit is used up']


def test_engines_without_limits_are_picked_only_when_nothing_with_room_qualifies():
    from cognitrix.agents.engines import recommend

    # The ChatGPT account (a confirmed sign-in) comes before Copilot (unknown).
    engines = [_engine('copilot-cli', signed_in=None, plan=''), _engine('chatgpt', kind='chatgpt', plan=''),
               _engine('codex', left=3)]
    assert recommend(engines) == 'chatgpt'
    assert engines[1]['reason'] == "Picked: signed in, though its usage limits aren't reported"
    assert recommend([_engine('copilot-cli', signed_in=None, plan='')]) == 'copilot-cli'
    # Any known room wins over unknown limits.
    assert recommend([_engine('chatgpt', kind='chatgpt', plan=''), _engine('codex', left=6)]) == 'codex'


def test_team_plan_spreads_heavy_work_onto_the_engine_with_most_room():
    from cognitrix.agents.engines import recommend, team_plan

    engines = [_engine('claude-code', left=80), _engine('codex', left=40), _engine('antigravity-cli', left=2),
               _engine('chatgpt', kind='chatgpt', plan='')]
    recommend(engines)
    plan = team_plan(engines, 'codex', 'gpt-6.2-sol')
    by = {a['key']: a for a in plan['agents']}
    assert [a['key'] for a in plan['agents']] == ['researcher', 'coder', 'writer', 'reviewer', 'analyst',
                                                  'designer', 'operator']
    assert {by[k]['provider'] for k in ('coder', 'researcher', 'analyst')} == {'claude-code'}
    assert by['coder']['model'] == 'claude-code-model'
    # Lighter work on the others, never on the one under 5%.
    assert by['reviewer']['provider'] == 'codex' and by['reviewer']['model'] == 'gpt-6.2-sol'
    assert by['writer']['provider'] == 'chatgpt'
    assert 'antigravity-cli' not in {a['provider'] for a in plan['agents']}
    # The Operator stays on the Assistant's engine.
    assert by['operator']['provider'] == 'codex'
    assert all(a['reason'] and a['name'] for a in plan['agents'])
    assert 'Claude-Code' in plan['note']


def test_team_plan_with_one_engine_puts_everyone_on_the_assistants():
    from cognitrix.agents.engines import team_plan

    engines = [_engine('codex', left=50), _engine('claude-code', installed=False, signed_in=False)]
    plan = team_plan(engines, 'codex', 'gpt-6.2-sol')
    assert {(a['provider'], a['model']) for a in plan['agents']} == {('codex', 'gpt-6.2-sol')}
    assert "Assistant's engine" in plan['note']
    # An Assistant on an API key: everyone stays with it, fast specialists on the smaller model.
    plan = team_plan([_engine('codex', left=50), _engine('claude-code', left=70)], 'anthropic', 'claude-sonnet-5-5')
    by = {a['key']: a for a in plan['agents']}
    assert {a['provider'] for a in plan['agents']} == {'anthropic'}
    assert by['writer']['model'] == 'claude-haiku-5-5' and by['coder']['model'] == 'claude-sonnet-5-5'


@pytest.fixture
def desktop(monkeypatch, tmp_path):
    from cognitrix.config import settings
    from cognitrix.providers import chatgpt_plan, harness
    from cognitrix.usage import harness_limits

    monkeypatch.setenv('COGNITRIX_DESKTOP', '1')
    monkeypatch.setattr(settings, 'workdir', tmp_path)
    found = {'claude-code': '/bin/claude', 'codex': '/bin/codex', 'copilot-cli': '/bin/copilot'}
    monkeypatch.setattr(harness, 'installed', lambda: dict(found))
    monkeypatch.setattr(harness, 'find_program', lambda key: found.get(key))
    monkeypatch.setattr(chatgpt_plan, 'status', lambda: {'signed_in': False})

    async def no_probe(keys=None, *, force=False):
        return None
    monkeypatch.setattr(harness_limits, 'refresh', no_probe)
    harness_limits.note('claude-code', [harness_limits.window('seven_day', 'Weekly', 96, minutes=7 * 24 * 60)],
                        plan='Max', replace=True)
    harness_limits.note('codex', [harness_limits.window('secondary', 'Weekly', 30, minutes=7 * 24 * 60)],
                        plan='ChatGPT Pro', replace=True)
    yield found


async def test_engines_endpoint_lists_every_cli_and_the_chatgpt_account(db, desktop, monkeypatch):
    from cognitrix.api.routes import onboarding
    from cognitrix.providers import harness

    out = await onboarding.onboarding_engines(refresh=1, ctx=_ctx(await _user()))
    assert out['server_mode'] is False and out['recommended'] == 'codex'
    by = {e['id']: e for e in out['engines']}
    assert set(by) == set(harness.HARNESSES) | {'chatgpt'}
    assert set(by['codex']) == {'id', 'label', 'kind', 'installed', 'signed_in', 'plan', 'left', 'windows',
                                'resets_at', 'default_model', 'models', 'recommended', 'reason', 'blocked',
                                'blocked_models'}
    assert by['codex']['left'] == 70 and by['codex']['plan'] == 'ChatGPT Pro' and by['codex']['signed_in'] is True
    assert by['claude-code']['plan'] == 'Claude Max' and by['claude-code']['left'] == 4
    assert by['claude-code']['reason'] == 'Not picked: 96% of this week is used'
    assert by['copilot-cli']['signed_in'] is None and by['copilot-cli']['left'] is None
    assert by['antigravity-cli']['installed'] is False and by['antigravity-cli']['signed_in'] is False
    assert by['chatgpt']['kind'] == 'chatgpt' and by['chatgpt']['signed_in'] is False


async def test_engines_endpoint_counts_a_chatgpt_account_that_is_theirs(db, desktop, monkeypatch):
    from cognitrix.api.routes import onboarding, providers
    from cognitrix.providers import chatgpt_plan
    from cognitrix.usage import harness_limits

    user = await _user()
    monkeypatch.setattr(chatgpt_plan, 'status', lambda: {'signed_in': True, 'owner_id': user.id})
    monkeypatch.setattr(chatgpt_plan, 'plan_type', lambda: 'plus')
    monkeypatch.setattr(harness_limits, '_chatgpt_is_theirs', lambda owner: owner == user.id)

    async def models(refresh):
        return {'models': ['gpt-6.2-sol', 'gpt-6.1-terra'], 'live': True}
    monkeypatch.setattr(providers, '_plan_models', models)
    desktop.clear()  # no CLIs at all
    out = await onboarding.onboarding_engines(refresh=0, ctx=_ctx(user))
    chatgpt = next(e for e in out['engines'] if e['id'] == 'chatgpt')
    assert 'chatgpt' in onboarding.PLAN_PROVIDERS  # the provider id agents use
    assert chatgpt['signed_in'] is True and chatgpt['plan'] == 'ChatGPT Plus'
    assert chatgpt['models'] == ['gpt-6.2-sol', 'gpt-6.1-terra'] and chatgpt['left'] is None
    assert out['recommended'] == 'chatgpt'

    # Someone else's ChatGPT account is no engine of theirs.
    other = await _user('Bob', 'bob@example.com')
    out = await onboarding.onboarding_engines(refresh=0, ctx=_ctx(other))
    chatgpt = next(e for e in out['engines'] if e['id'] == 'chatgpt')
    assert chatgpt['signed_in'] is False and chatgpt['blocked'] and out['recommended'] is None


async def test_chatgpt_keeps_its_own_models_when_clis_are_installed(db, desktop, monkeypatch):
    from cognitrix.api.routes import onboarding, providers
    from cognitrix.providers import chatgpt_plan
    from cognitrix.usage import harness_limits

    user = await _user()
    monkeypatch.setattr(chatgpt_plan, 'status', lambda: {'signed_in': True, 'owner_id': user.id})
    monkeypatch.setattr(chatgpt_plan, 'plan_type', lambda: 'plus')
    monkeypatch.setattr(harness_limits, '_chatgpt_is_theirs', lambda owner: owner == user.id)

    async def models(refresh):
        return {'models': ['gpt-6.2-sol', 'gpt-6.1-terra'], 'live': True}
    monkeypatch.setattr(providers, '_plan_models', models)
    out = await onboarding.onboarding_engines(refresh=0, ctx=_ctx(user))
    assert any(e['installed'] for e in out['engines'] if e['kind'] == 'harness')
    chatgpt = next(e for e in out['engines'] if e['id'] == 'chatgpt')
    assert chatgpt['models'] == ['gpt-6.2-sol', 'gpt-6.1-terra']


async def test_engines_endpoint_on_a_server_offers_no_cli(db, desktop, monkeypatch):
    from cognitrix.api.routes import onboarding
    from cognitrix.tools.utils import invalidate_host_cli_policy_cache

    monkeypatch.delenv('COGNITRIX_DESKTOP', raising=False)
    monkeypatch.setenv('COGNITRIX_ALLOW_HOST_CLIS', '0')
    invalidate_host_cli_policy_cache()
    out = await onboarding.onboarding_engines(refresh=1, ctx=_ctx(await _user()))
    assert out['server_mode'] is True and out['recommended'] is None
    clis = [e for e in out['engines'] if e['kind'] == 'harness']
    assert clis and all(not e['installed'] and 'desktop app' in e['blocked'] for e in clis)
    # The reason says why: the desktop app, not "not installed".
    assert all('desktop app' in e['reason'] for e in clis)


async def test_engines_refresh_never_waits_past_the_timeout(db, desktop, monkeypatch):
    import asyncio
    import time

    from cognitrix.api.routes import onboarding
    from cognitrix.usage import harness_limits

    async def slow(keys=None, *, force=False):
        await asyncio.sleep(5)
    monkeypatch.setattr(harness_limits, 'refresh', slow)
    monkeypatch.setattr(onboarding, 'ENGINE_REFRESH_TIMEOUT', 0.2)
    started = time.monotonic()
    out = await onboarding.onboarding_engines(refresh=1, ctx=_ctx(await _user()))
    assert time.monotonic() - started < 2
    assert out['recommended'] == 'codex'


async def test_first_engine_scan_reads_clis_that_have_no_reading(db, desktop, monkeypatch):
    from cognitrix.api.routes import onboarding
    from cognitrix.usage import harness_limits

    calls = []

    async def probe(keys=None, *, force=False):
        calls.append(force)
    monkeypatch.setattr(harness_limits, 'refresh', probe)
    user = await _user()
    await onboarding.onboarding_engines(refresh=0, ctx=_ctx(user))
    await onboarding.onboarding_engines(refresh=1, ctx=_ctx(user))
    # The first scan reads only stale CLIs; Rescan reads them all again.
    assert calls == [False, True]


def test_a_pasted_key_also_runs_the_specialists_on_its_provider(db):
    from cognitrix.api.routes import onboarding

    setup = onboarding.AssistantSetup(
        provider='openai', model='gpt-4o', api_key='sk-mine-123456',
        team=[onboarding.TeamChoice(key='coder', provider='openai', model='gpt-4.1'),
              onboarding.TeamChoice(key='writer', provider='anthropic', model='claude-haiku-5-5')],
    )
    out, fell = onboarding._team_llms(setup, 'someone')
    assert out['coder'].provider == 'openai' and out['coder'].model == 'gpt-4.1'
    assert [f['key'] for f in fell] == ['writer'] and 'No API key' in fell[0]['reason']
    # The key is for its own provider only: no Anthropic key, so the writer
    # falls back to the assistant's model.
    assert 'writer' not in out


async def test_team_plan_endpoint_defaults_to_the_suggested_engine(db, desktop):
    from cognitrix.api.routes import onboarding

    plan = await onboarding.onboarding_team_plan(provider='', model='', ctx=_ctx(await _user()))
    by = {a['key']: a for a in plan['agents']}
    # Codex has room and Copilot's limits are unknown: heavy work on Codex.
    assert by['coder']['provider'] == 'codex' and by['coder']['model'] == 'gpt-6.3-astra'
    assert by['reviewer']['provider'] == 'copilot-cli'
    assert 'claude-code' not in {a['provider'] for a in plan['agents']}
    assert plan['note']
    # Each specialist on a CLI comes with its mode there.
    assert by['coder']['harness_mode'] == 'edit' and by['reviewer']['harness_mode'] == 'read_only'


def test_chatgpt_plan_type_comes_from_the_saved_id_token(monkeypatch):
    import jwt

    from cognitrix.providers import chatgpt_plan

    token = jwt.encode({'sub': 'u', 'https://api.openai.com/auth': {'chatgpt_plan_type': 'pro'}}, 'k' * 32)
    monkeypatch.setattr(chatgpt_plan, '_session', lambda: {'access_token': 'a', 'id_token': token})
    assert chatgpt_plan.plan_type() == 'pro'
    monkeypatch.setattr(chatgpt_plan, '_session', lambda: {'access_token': 'a', 'id_token': 'junk'})
    assert chatgpt_plan.plan_type() == ''
    monkeypatch.setattr(chatgpt_plan, '_session', lambda: None)
    assert chatgpt_plan.plan_type() == ''


def test_a_blocked_engine_says_so_before_not_installed():
    from cognitrix.agents.engines import recommend

    engines = [_engine('codex', installed=False, signed_in=False,
                       blocked='Codex runs only in the desktop app, not on this server')]
    recommend(engines)
    assert engines[0]['reason'] == 'Not picked: Codex runs only in the desktop app, not on this server'


async def test_team_plan_reads_no_cli_and_lists_no_chatgpt_models(db, desktop, monkeypatch):
    from cognitrix.api.routes import onboarding, providers
    from cognitrix.providers import chatgpt_plan
    from cognitrix.usage import harness_limits

    user = await _user()
    asked = []

    async def probe(keys=None, *, force=False):
        asked.append('cli')

    async def models(refresh):
        asked.append('models')
        return {'models': []}
    monkeypatch.setattr(harness_limits, 'refresh', probe)
    monkeypatch.setattr(providers, '_plan_models', models)
    monkeypatch.setattr(chatgpt_plan, 'status', lambda: {'signed_in': True})
    monkeypatch.setattr(harness_limits, '_chatgpt_is_theirs', lambda owner: True)
    plan = await onboarding.onboarding_team_plan(provider='codex', model='', ctx=_ctx(user))
    assert plan['agents'] and asked == []


def test_a_failed_latest_probe_is_not_a_sign_in():
    from cognitrix.agents.engines import cli_engine

    def engine(**reading):
        return cli_engine('codex', 'Codex', ('gpt-6.2-sol',), installed=True, reports_limits=True,
                          reading={'plan': 'ChatGPT Pro', 'windows': [], **reading})['signed_in']

    assert engine(checked_at='2026-12-18T10:00:00+00:00') is True
    # An old error, then a good reading: signed in.
    assert engine(checked_at='2026-12-18T10:00:00+00:00', error='',
                  error_at='2026-12-18T09:00:00+00:00') is True
    # The latest check failed: the plan saved before proves nothing.
    assert engine(checked_at='2026-12-18T10:00:00+00:00', error='Not logged in',
                  error_at='2026-12-18T11:00:00+00:00') is False
    # It timed out: unknown.
    assert engine(checked_at='2026-12-18T10:00:00+00:00', error='The limits check timed out',
                  error_at='2026-12-18T11:00:00+00:00') is None


async def test_a_used_up_model_blocks_only_that_model(db, desktop, monkeypatch):
    from cognitrix.api.routes import onboarding
    from cognitrix.usage import harness_limits

    harness_limits.note('claude-code', [
        harness_limits.window('seven_day', 'Weekly', 40, minutes=7 * 24 * 60),
        harness_limits.window('seven_day_opus', 'Weekly (Opus)', 100, resets_at='2099-01-01T00:00:00+00:00',
                              minutes=7 * 24 * 60, scope='opus'),
    ], plan='Max', replace=True)
    out = await onboarding.onboarding_engines(refresh=0, ctx=_ctx(await _user()))
    claude = next(e for e in out['engines'] if e['id'] == 'claude-code')
    assert claude['blocked'] is None
    assert list(claude['blocked_models']) == ['claude-opus-5-6']
    assert 'used up' in claude['blocked_models']['claude-opus-5-6']
    # Its other models still run, and the default moves to one of them.
    assert claude['default_model'] == 'claude-sonnet-5-6' and claude['left'] == 60
