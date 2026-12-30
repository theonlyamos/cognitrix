"""Side work on a small model, and what it saved."""
import asyncio

from cognitrix import app_settings
from cognitrix.providers import side
from cognitrix.providers.base import LLM


def test_side_llm_uses_the_providers_small_model(monkeypatch):
    monkeypatch.setenv('COG_ANTHROPIC_API_KEY', 'k')
    llm = LLM(provider='anthropic', model='claude-opus-5-5', api_key='k')
    small = side.side_llm(llm)
    assert small is not llm
    assert small.model == side.SMALL_MODELS['anthropic']
    assert small.side_for == 'anthropic/claude-opus-5-5'
    assert llm.model == 'claude-opus-5-5'
    # Already small, or already a side copy: unchanged.
    assert side.side_llm(small) is small


def test_side_llm_off_or_no_small_model():
    llm = LLM(provider='anthropic', model='claude-opus-5-5', api_key='k')
    app_settings.override('COGNITRIX_SIDE_MODELS', 'false')
    try:
        assert side.side_llm(llm) is llm
    finally:
        app_settings.override('COGNITRIX_SIDE_MODELS', None)
    other = LLM(provider='ollama', model='llama', api_key='k', base_url='http://localhost:11434/v1')
    assert side.side_llm(other) is other


def test_usage_counts_what_side_work_saved(tmp_path, monkeypatch):
    from cognitrix import usage
    from cognitrix.usage import pricing
    from tests.test_session_ownership_routes import _initialize_routes_db

    async def scenario():
        await _initialize_routes_db(tmp_path)
        from cognitrix.models.usage import UsageDay
        await UsageDay.create_table_async()
        counts = {'prompt_tokens': 1_000_000, 'completion_tokens': 0}
        await usage.add('u1', 'a1', 'anthropic', 'small', counts, 'anthropic/big')
        await usage.add('u1', 'a1', 'anthropic', 'small', counts, 'anthropic/big')
        await usage.add('u1', 'a1', 'anthropic', 'small', counts)
        return await usage.summary('u1')

    def list_cost(prices, provider, model, counts):
        return (10.0 if model == 'big' else 1.0) * counts['prompt_tokens'] / 1e6

    monkeypatch.setattr(pricing, 'list_cost', list_cost)
    data = asyncio.run(scenario())
    assert data['total']['side_calls'] == 2
    assert data['total']['side_saved'] == 18.0


def _keys(monkeypatch, *providers):
    """Only these providers have a saved key."""
    from cognitrix.config import settings

    monkeypatch.setattr(type(settings), 'get_api_key', lambda self, p: 'k' if p in providers else '')


def _cli(provider='claude-code', model='claude-sonnet-5-5'):
    return LLM(provider=provider, model=model)


def test_background_llm_swaps_a_coding_cli_for_its_api_model(monkeypatch):
    _keys(monkeypatch, 'anthropic', 'google')
    usable, why = side.background_llm(_cli())
    assert why == '' and (usable.provider, usable.model) == ('anthropic', 'claude-sonnet-5-5')
    # A CLI alias isn't an API id: the provider's default model instead.
    usable, _ = side.background_llm(_cli(model='opus'))
    assert usable.provider == 'anthropic' and usable.model.startswith('claude-')
    # Antigravity's slugs carry an effort the API doesn't know.
    usable, _ = side.background_llm(_cli('antigravity-cli', 'gemini-4-carbon-high'))
    assert usable.provider == 'google' and not usable.model.endswith('-high')
    # Codex without an OpenAI key: the first provider that has one.
    usable, _ = side.background_llm(_cli('codex', 'gpt-6.2-sol'))
    assert usable.provider == 'anthropic'
    # An API model is used as it is.
    api = LLM(provider='anthropic', model='claude-opus-5-5', api_key='k')
    assert side.background_llm(api) == (api, '')


def test_background_llm_says_why_when_there_is_no_key(monkeypatch):
    from cognitrix.common.process_security import HostProcessMode

    _keys(monkeypatch)
    monkeypatch.setattr('cognitrix.tools.utils.signed_in_host_process_mode', lambda: HostProcessMode.DENY)
    usable, why = side.background_llm(_cli())
    assert usable is None
    assert 'Claude Code' in why and 'Settings > Models and keys' in why


def test_dotted_claude_ids_become_api_ids():
    from cognitrix.providers.anthropic_native import api_model_id

    assert api_model_id('claude-haiku-5.5') == 'claude-haiku-5-5'
    assert api_model_id('claude-sonnet-5-5') == 'claude-sonnet-5-5'
    assert api_model_id('claude-opus-4.10') == 'claude-opus-4-10'
    assert api_model_id('gpt-5.4-mini') == 'gpt-5.4-mini'


def test_background_candidates_enforces_provider_rules_and_preferred(monkeypatch):
    from cognitrix.providers import backup

    backup.reset()
    try:
        _keys(monkeypatch, 'google', 'anthropic', 'openai', 'openrouter', 'groq')
        rules = {'blocked': ['openai', 'openrouter', 'groq'], 'only': []}
        cands, why = side.background_candidates(_cli('antigravity-cli', 'gemini-4-carbon-high'), rules=rules)
        assert why == ''
        providers = [c.provider for c in cands]
        assert providers == ['google', 'anthropic']
        assert set(providers).isdisjoint({'openai', 'openrouter', 'groq'})

        # Defaults to active backup.worker_rules when rules is omitted.
        token = backup.worker_rules.set({'blocked': ['google', 'openai', 'openrouter', 'groq'], 'only': []})
        try:
            usable, why = side.background_llm(_cli('antigravity-cli', 'gemini-4-carbon-high'))
            assert why == '' and usable.provider == 'anthropic'
            # Even an API primary on a blocked provider is skipped in favor of allowed providers.
            blocked_api = LLM(provider='groq', model='openai/gpt-oss-120b', api_key='k')
            usable_api, why_api = side.background_llm(blocked_api)
            assert why_api == '' and usable_api.provider == 'anthropic'
        finally:
            backup.worker_rules.reset(token)

        # Preferred choice is checked first when allowed, and rejected when blocked.
        pref_cands, why = side.background_candidates(
            _cli('antigravity-cli', 'gemini-4-carbon-high'),
            rules=rules,
            preferred=('anthropic', 'claude-haiku-5-5'),
        )
        assert why == '' and (pref_cands[0].provider, pref_cands[0].model) == ('anthropic', 'claude-haiku-5-5')

        blocked_pref, _ = side.background_candidates(
            _cli('antigravity-cli', 'gemini-4-carbon-high'),
            rules=rules,
            preferred=('groq', 'openai/gpt-oss-120b'),
        )
        assert all(c.provider != 'groq' for c in blocked_pref)

        # Admin "only" restriction limits candidates strictly to the allowlist.
        only_cands, why = side.background_candidates(
            _cli('antigravity-cli', 'gemini-4-carbon-high'),
            rules={'blocked': [], 'only': ['anthropic']},
        )
        assert why == '' and [c.provider for c in only_cands] == ['anthropic']
    finally:
        backup.reset()


def test_background_cli_target_allows_only_tool_free_harnesses_and_respects_rules(monkeypatch):
    from cognitrix.providers import harness
    from cognitrix.tools.utils import HostProcessMode

    monkeypatch.setattr(harness, 'find_program', lambda k: f'/fake/{k}')
    monkeypatch.setattr('cognitrix.tools.utils.signed_in_host_process_mode', lambda: HostProcessMode.TRUSTED_LOCAL)

    for ok_cli in ('claude-code', 'opencode'):
        target, why = side.background_cli_target(_cli(ok_cli, 'm'))
        assert target is not None and target.provider == ok_cli and why == ''
        blocked, why = side.background_cli_target(_cli(ok_cli, 'm'), rules={'blocked': [ok_cli], 'only': []})
        assert blocked is None and 'blocked' in why

    for unsafe_cli in ('antigravity-cli', 'codex', 'copilot-cli'):
        target, why = side.background_cli_target(_cli(unsafe_cli, 'm'))
        assert target is None and why


def test_background_candidates_reuses_same_provider_same_model_source_credentials(tmp_path, monkeypatch):
    from cognitrix.config import settings
    from cognitrix.providers import backup, saved_keys

    monkeypatch.setattr(settings, 'workdir', tmp_path)
    monkeypatch.setattr(saved_keys, '_cache', None)
    backup.reset()
    try:
        global_keys = {'openai': 'sk-global-openai', 'anthropic': 'sk-global-anthropic', 'google': 'sk-global-google'}
        monkeypatch.setattr(type(settings), 'get_api_key', lambda self, p: global_keys.get(p, ''))

        source = LLM(
            provider='openai',
            model='gpt-6.2-astra',
            api_key='sk-agent-openai',
            base_url='https://agent-endpoint.example/v1',
        )

        # Global OpenAI key is depleted, while the source LLM has its own healthy key and endpoint.
        global_openai = LLM(provider='openai', model='gpt-6.2-astra', api_key='sk-global-openai')
        backup.mark_down(global_openai, backup.CREDIT)

        cands, why = side.background_candidates(source, preferred=('openai', 'gpt-6.2-astra'))
        assert why == ''
        assert cands[0] is source
        assert cands[0].api_key == 'sk-agent-openai'
        assert cands[0].base_url == 'https://agent-endpoint.example/v1'
        assert sum(1 for c in cands if c is source) == 1

        # Even when the global key is healthy, same provider/model reuses source directly (no endpoint swap).
        backup.reset()
        cands_healthy, why_healthy = side.background_candidates(source, preferred=('openai', 'gpt-6.2-astra'))
        assert why_healthy == ''
        assert cands_healthy[0] is source
        assert sum(1 for c in cands_healthy if (c.provider, c.model) == ('openai', 'gpt-6.2-astra')) == 1

        # Bare provider preference on the source's own provider also reuses source directly.
        cands_bare, why_bare = side.background_candidates(source, preferred=('openai', ''))
        assert why_bare == ''
        assert cands_bare[0] is source

        # Retired Google model names normalize to match the source LLM's current model.
        goog_source = LLM(
            provider='google',
            model='gemini-2.5-flash',
            api_key='sk-agent-google',
            base_url='https://agent-google.example/v1',
        )
        cands_goog, why_goog = side.background_candidates(goog_source, preferred=('google', 'gemini-2.5-flash'))
        assert why_goog == ''
        assert cands_goog[0] is goog_source

        # Works with zero global keys configured.
        _keys(monkeypatch)
        cands_no_global, why_no_global = side.background_candidates(source, preferred=('openai', 'gpt-6.2-astra'))
        assert why_no_global == ''
        assert cands_no_global == [source]

        # When the reused source itself is known_down, step 2 does not re-add it and notes the failure.
        backup.mark_down(source, backup.CREDIT)
        cands_down, why_down = side.background_candidates(source, preferred=('openai', 'gpt-6.2-astra'))
        assert cands_down == []
        assert 'OpenAI is out of credit' in why_down
    finally:
        backup.reset()


def test_background_candidates_preserves_source_credentials_for_same_provider_different_model(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from cognitrix.config import settings
    from cognitrix.providers import backup, saved_keys

    monkeypatch.setattr(settings, 'workdir', tmp_path)
    monkeypatch.setattr(saved_keys, '_cache', None)
    backup.reset()
    try:
        # Zero global keys: same-provider different model still builds from source's credentials & endpoint.
        _keys(monkeypatch)
        source = LLM(
            provider='openai',
            model='gpt-6.2-astra',
            api_key='sk-agent-openai',
            base_url='https://agent-endpoint.example/v1',
            temperature=0.2,
            max_tokens=4096,
            context_window=200_000,
            reasoning_effort='high',
            extra_headers={'X-Org': 'team-a'},
            extra_body={'nested': {'k': 1}},
        )

        cands, why = side.background_candidates(source, preferred=('openai', 'gpt-5.4-mini'))
        assert why == ''
        assert len(cands) == 2
        pref, orig = cands[0], cands[1]
        assert pref is not source
        assert orig is source
        assert pref.id != source.id
        assert pref.provider == 'openai'
        assert pref.model == 'gpt-5.4-mini'
        assert pref.api_key == 'sk-agent-openai'
        assert pref.base_url == 'https://agent-endpoint.example/v1'
        assert pref.temperature == 0.2
        assert pref.max_tokens == 4096
        assert pref.context_window == 0
        assert pref.reasoning_effort == 'low'
        assert pref.text_verbosity == 'low'
        assert source.reasoning_effort == 'high'
        assert pref.extra_headers == {'X-Org': 'team-a'}
        assert pref.extra_body == {'nested': {'k': 1}}
        # Copying must not share mutable dicts or mutate source.
        pref.extra_headers['X-Org'] = 'mutated'
        pref.extra_body['nested']['k'] = 99
        assert source.extra_headers == {'X-Org': 'team-a'}
        assert source.extra_body == {'nested': {'k': 1}}
        assert source.model == 'gpt-6.2-astra'
        assert source.context_window == 200_000

        # When a different global OpenAI key is configured and marked down, source's healthy key is still used.
        monkeypatch.setattr(type(settings), 'get_api_key', lambda self, p: 'sk-global-down' if p == 'openai' else '')
        backup.mark_down(LLM(provider='openai', model='gpt-5.4-mini', api_key='sk-global-down'), backup.CREDIT)
        cands_with_down_global, why_down_global = side.background_candidates(source, preferred=('openai', 'gpt-5.4-mini'))
        assert why_down_global == ''
        assert cands_with_down_global[0].model == 'gpt-5.4-mini'
        assert cands_with_down_global[0].api_key == 'sk-agent-openai'
        assert cands_with_down_global[0].base_url == 'https://agent-endpoint.example/v1'
        assert cands_with_down_global[1] is source

        # Duck-typed SimpleNamespace source (without model_copy) also preserves credentials and endpoint cleanly.
        backup.reset()
        _keys(monkeypatch)
        duck = SimpleNamespace(
            provider='openai',
            model='gpt-6.2-astra',
            api_key='sk-duck-agent',
            base_url='https://duck-endpoint.example/v1',
            temperature=0.3,
            max_tokens=2048,
            extra_headers={'X-Duck': 'yes'},
            extra_body={'seed': 7},
        )
        duck_cands, duck_why = side.background_candidates(duck, preferred=('openai', 'gpt-5.4-mini'))
        assert duck_why == ''
        assert len(duck_cands) == 2
        duck_pref = duck_cands[0]
        assert duck_pref is not duck
        assert duck_pref.provider == 'openai'
        assert duck_pref.model == 'gpt-5.4-mini'
        assert duck_pref.api_key == 'sk-duck-agent'
        assert duck_pref.base_url == 'https://duck-endpoint.example/v1'
        assert duck_pref.temperature == 0.3
        assert duck_pref.max_tokens == 2048
        assert duck_pref.context_window == 0
        assert duck_pref.extra_headers == {'X-Duck': 'yes'}
        assert duck_pref.extra_body == {'seed': 7}
        assert duck.model == 'gpt-6.2-astra'
        assert duck_cands[1] is duck
    finally:
        backup.reset()


def test_background_candidates_cross_provider_does_not_leak_source_credentials(tmp_path, monkeypatch):
    from cognitrix.config import settings
    from cognitrix.providers import backup, saved_keys

    monkeypatch.setattr(settings, 'workdir', tmp_path)
    monkeypatch.setattr(saved_keys, '_cache', None)
    backup.reset()
    try:
        global_keys = {
            'openai': 'sk-global-openai',
            'anthropic': 'sk-global-anthropic',
            'google': 'sk-global-google',
        }
        monkeypatch.setattr(type(settings), 'get_api_key', lambda self, p: global_keys.get(p, ''))

        source = LLM(
            provider='openai',
            model='gpt-6.2-astra',
            api_key='sk-agent-secret',
            base_url='https://agent-endpoint.example/v1',
            extra_headers={'X-Agent-Secret': 'do-not-leak'},
            extra_body={'agent_only': True},
        )

        cands, why = side.background_candidates(source, preferred=('anthropic', 'claude-haiku-5-5'))
        assert why == ''
        assert cands[0].provider == 'anthropic'
        assert cands[0].model == 'claude-haiku-5-5'
        assert cands[0].api_key == 'sk-global-anthropic'
        assert cands[0].base_url != 'https://agent-endpoint.example/v1'
        assert cands[0].extra_headers == {}
        assert cands[0].extra_body == {}
        assert cands[1] is source

        # No fallback candidate for another provider may inherit the source LLM's credentials or endpoint.
        for cand in cands:
            if cand is source:
                continue
            assert cand.api_key != 'sk-agent-secret'
            assert cand.base_url != 'https://agent-endpoint.example/v1'
            assert 'X-Agent-Secret' not in getattr(cand, 'extra_headers', {})
            assert 'agent_only' not in getattr(cand, 'extra_body', {})

        # When source's agent-specific key is marked CREDIT-down, same-provider preferred uses
        # source's depleted key (so it is skipped) and fallback still reaches other healthy keys.
        backup.mark_down(source, backup.CREDIT)
        fallback_cands, fallback_why = side.background_candidates(source, preferred=('openai', 'gpt-5.4-mini'))
        assert fallback_why == ''
        assert fallback_cands
        assert all(c is not source for c in fallback_cands)
        assert all((c.provider, c.model) != ('openai', 'gpt-5.4-mini') for c in fallback_cands)
        assert all(c.api_key != 'sk-agent-secret' for c in fallback_cands)
        assert fallback_cands[0].provider == 'anthropic'
        assert fallback_cands[0].api_key == 'sk-global-anthropic'
    finally:
        backup.reset()


def test_background_candidates_includes_source_backup_ollama_and_enforces_rules(tmp_path, monkeypatch):
    from cognitrix.config import settings
    from cognitrix.providers import backup, catalog, saved_keys

    monkeypatch.setattr(settings, 'workdir', tmp_path)
    monkeypatch.setattr(saved_keys, '_cache', None)
    backup.reset()
    try:
        _keys(monkeypatch)  # zero global API keys
        source = LLM(
            provider='openai',
            model='gpt-6.2-astra',
            api_key='sk-agent-openai',
            base_url='https://agent-endpoint.example/v1',
            backup_provider='ollama',
            backup_model='llama3.2',
        )

        cands, why = side.background_candidates(source)
        assert why == ''
        assert [(c.provider, c.model) for c in cands] == [('openai', 'gpt-6.2-astra'), ('ollama', 'llama3.2')]
        assert cands[0] is source
        assert cands[1].api_key != 'sk-agent-openai'
        assert cands[1].base_url != 'https://agent-endpoint.example/v1'

        # When OpenAI is depleted, the source's configured Ollama backup is still offered.
        backup.mark_down(source, backup.CREDIT)
        down_cands, down_why = side.background_candidates(source)
        assert down_why == ''
        assert [(c.provider, c.model) for c in down_cands] == [('ollama', 'llama3.2')]

        # Provider rules ('blocked' and 'only') still disallow Ollama when configured.
        blocked_cands, blocked_why = side.background_candidates(source, rules={'blocked': ['ollama'], 'only': []})
        assert blocked_cands == []
        assert 'OpenAI is out of credit' in blocked_why
        assert 'Ollama' in blocked_why and 'blocked by provider rules' in blocked_why

        only_cands, only_why = side.background_candidates(source, rules={'blocked': [], 'only': ['openai']})
        assert only_cands == []
        assert 'OpenAI is out of credit' in only_why
        assert 'Ollama' in only_why and 'blocked by provider rules' in only_why

        # A signed-in ChatGPT plan configured as backup_provider is also accepted via api_usable().
        monkeypatch.setattr(catalog, '_signed_in', lambda p: p == 'chatgpt')
        chatgpt_source = LLM(
            provider='openai',
            model='gpt-6.2-astra',
            api_key='sk-agent-openai',
            backup_provider='chatgpt',
            backup_model='gpt-6.2-sol',
        )
        backup.mark_down(chatgpt_source, backup.CREDIT)
        cg_cands, cg_why = side.background_candidates(chatgpt_source)
        assert cg_why == ''
        assert [(c.provider, c.model) for c in cg_cands] == [('chatgpt', 'gpt-6.2-sol')]
    finally:
        backup.reset()


def test_background_candidates_prioritizes_source_backup_over_global_and_auto_order(tmp_path, monkeypatch):
    from cognitrix.config import settings
    from cognitrix.providers import backup, saved_keys

    monkeypatch.setattr(settings, 'workdir', tmp_path)
    monkeypatch.setattr(saved_keys, '_cache', None)
    backup.reset()
    app_settings.override('COGNITRIX_BACKUP_MODEL', 'google:gemini-3.6-flash')
    try:
        _keys(monkeypatch, 'openai', 'anthropic', 'google', 'groq')
        source = LLM(
            provider='openai',
            model='gpt-6.2-astra',
            api_key='sk-openai',
            backup_provider='groq',
            backup_model='openai/gpt-oss-20b',
        )

        cands, why = side.background_candidates(source)
        assert why == ''
        pairs = [(c.provider, c.model) for c in cands]
        assert pairs[:4] == [
            ('openai', 'gpt-6.2-astra'),
            ('groq', 'openai/gpt-oss-20b'),
            ('google', 'gemini-3.6-flash'),
            ('anthropic', settings.get_default_model('anthropic')),
        ]
        # AUTO_ORDER must not invent another OpenAI model when none was explicitly picked.
        assert [m for p, m in pairs if p == 'openai'] == ['gpt-6.2-astra']

        # For a CLI source, own_backup runs right after _api_guess and before COGNITRIX_BACKUP_MODEL / AUTO_ORDER.
        cli_source = LLM(
            provider='antigravity-cli',
            model='gemini-4-carbon-high',
            backup_provider='groq',
            backup_model='openai/gpt-oss-20b',
        )
        app_settings.override('COGNITRIX_BACKUP_MODEL', 'anthropic:claude-haiku-5-5')
        cli_cands, cli_why = side.background_candidates(cli_source)
        assert cli_why == ''
        cli_pairs = [(c.provider, c.model) for c in cli_cands]
        assert cli_pairs[:3] == [
            ('google', settings.get_default_model('google')),
            ('groq', 'openai/gpt-oss-20b'),
            ('anthropic', 'claude-haiku-5-5'),
        ]
    finally:
        app_settings.override('COGNITRIX_BACKUP_MODEL', None)
        backup.reset()


def test_background_candidates_same_provider_backup_preserves_source_credentials(tmp_path, monkeypatch):
    from cognitrix.config import settings
    from cognitrix.providers import backup, saved_keys

    monkeypatch.setattr(settings, 'workdir', tmp_path)
    monkeypatch.setattr(saved_keys, '_cache', None)
    backup.reset()
    try:
        _keys(monkeypatch)  # zero global API keys
        source = LLM(
            provider='openai',
            model='gpt-6.2-astra',
            api_key='sk-agent-openai',
            base_url='https://agent-endpoint.example/v1',
            temperature=0.2,
            max_tokens=4096,
            context_window=200_000,
            reasoning_effort='high',
            extra_headers={'X-Org': 'team-a'},
            extra_body={'nested': {'k': 1}},
            backup_provider='openai',
            backup_model='gpt-5.4-mini',
        )

        cands, why = side.background_candidates(source)
        assert why == ''
        assert len(cands) == 2
        assert cands[0] is source
        bkp = cands[1]
        assert bkp is not source
        assert bkp.id != source.id
        assert (bkp.provider, bkp.model) == ('openai', 'gpt-5.4-mini')
        assert bkp.api_key == 'sk-agent-openai'
        assert bkp.base_url == 'https://agent-endpoint.example/v1'
        assert bkp.temperature == 0.2
        assert bkp.max_tokens == 4096
        assert bkp.context_window == 0
        assert bkp.reasoning_effort == 'low'
        assert bkp.text_verbosity == 'low'
        assert source.reasoning_effort == 'high'
        assert bkp.extra_headers == {'X-Org': 'team-a'}
        assert bkp.extra_body == {'nested': {'k': 1}}

        # When primary is rate-limited (model-scoped cooldown), the same-provider backup stays healthy.
        backup.mark_down(source, backup.RATE)
        rate_cands, rate_why = side.background_candidates(source)
        assert rate_why == ''
        assert len(rate_cands) == 1
        assert (rate_cands[0].provider, rate_cands[0].model) == ('openai', 'gpt-5.4-mini')
        assert rate_cands[0].api_key == 'sk-agent-openai'
        assert rate_cands[0].base_url == 'https://agent-endpoint.example/v1'

        # A bare same-provider backup (no model picked) and AUTO_ORDER do not invent another model on the same provider.
        backup.reset()
        _keys(monkeypatch, 'openai')
        bare = LLM(
            provider='openai',
            model='gpt-6.2-astra',
            api_key='sk-agent-openai',
            backup_provider='openai',
            backup_model='',
        )
        bare_cands, bare_why = side.background_candidates(bare)
        assert bare_why == ''
        assert bare_cands == [bare]
    finally:
        backup.reset()


def test_background_candidates_backup_provider_none_suppresses_automatic_fallbacks(tmp_path, monkeypatch):
    from cognitrix.config import settings
    from cognitrix.providers import backup, saved_keys

    monkeypatch.setattr(settings, 'workdir', tmp_path)
    monkeypatch.setattr(saved_keys, '_cache', None)
    backup.reset()
    app_settings.override('COGNITRIX_BACKUP_MODEL', 'anthropic:claude-haiku-5-5')
    try:
        _keys(monkeypatch, 'openai', 'anthropic', 'google')
        source = LLM(
            provider='openai',
            model='gpt-6.2-astra',
            api_key='sk-openai',
            backup_provider='none',
        )

        # When healthy, only the source itself is returned (no global backup or AUTO_ORDER).
        cands, why = side.background_candidates(source)
        assert why == ''
        assert cands == [source]

        # Explicit preferred still works alongside source, while step-3 fallbacks stay suppressed.
        pref_cands, pref_why = side.background_candidates(source, preferred=('google', 'gemini-3.6-flash'))
        assert pref_why == ''
        assert [(c.provider, c.model) for c in pref_cands] == [
            ('google', 'gemini-3.6-flash'),
            ('openai', 'gpt-6.2-astra'),
        ]

        # When source is down and no preferred is set, step-3 fallbacks are NOT used.
        backup.mark_down(source, backup.CREDIT)
        down_cands, down_why = side.background_candidates(source)
        assert down_cands == []
        assert 'OpenAI is out of credit' in down_why

        # When source is down and explicit preferred is set, only preferred is returned.
        down_pref_cands, down_pref_why = side.background_candidates(source, preferred=('google', 'gemini-3.6-flash'))
        assert down_pref_why == ''
        assert [(c.provider, c.model) for c in down_pref_cands] == [('google', 'gemini-3.6-flash')]
    finally:
        app_settings.override('COGNITRIX_BACKUP_MODEL', None)
        backup.reset()


def test_background_candidates_respects_global_backup_toggle(tmp_path, monkeypatch):
    from cognitrix.config import settings
    from cognitrix.providers import backup, saved_keys

    monkeypatch.setattr(settings, 'workdir', tmp_path)
    monkeypatch.setattr(saved_keys, '_cache', None)
    backup.reset()
    app_settings.override('COGNITRIX_BACKUP_ON', '0')
    app_settings.override('COGNITRIX_BACKUP_MODEL', 'anthropic:claude-haiku-5-5')
    try:
        _keys(monkeypatch, 'openai', 'anthropic', 'google', 'groq')
        source = LLM(
            provider='openai',
            model='gpt-6.2-astra',
            api_key='sk-openai',
            backup_provider='groq',
            backup_model='openai/gpt-oss-20b',
        )

        # With COGNITRIX_BACKUP_ON=0, an API source does not add own_backup, COGNITRIX_BACKUP_MODEL, or AUTO_ORDER.
        cands, why = side.background_candidates(source)
        assert why == ''
        assert cands == [source]

        # Explicit preferred is still honored alongside the source LLM.
        pref_cands, pref_why = side.background_candidates(source, preferred=('google', 'gemini-3.6-flash'))
        assert pref_why == ''
        assert [(c.provider, c.model) for c in pref_cands] == [
            ('google', 'gemini-3.6-flash'),
            ('openai', 'gpt-6.2-astra'),
        ]

        # When the API source is down, no automatic backups are offered (including local Ollama).
        ollama_source = LLM(
            provider='openai',
            model='gpt-6.2-astra',
            api_key='sk-openai',
            backup_provider='ollama',
            backup_model='llama3.2',
        )
        backup.mark_down(source, backup.CREDIT)
        down_cands, down_why = side.background_candidates(source)
        assert down_cands == []
        assert 'OpenAI is out of credit' in down_why

        down_ollama_cands, down_ollama_why = side.background_candidates(ollama_source)
        assert down_ollama_cands == []
        assert 'OpenAI is out of credit' in down_ollama_why

        # Explicit preferred still works when the API source is down and COGNITRIX_BACKUP_ON=0.
        down_pref_cands, down_pref_why = side.background_candidates(source, preferred=('google', 'gemini-3.6-flash'))
        assert down_pref_why == ''
        assert [(c.provider, c.model) for c in down_pref_cands] == [('google', 'gemini-3.6-flash')]

        # CLI sources still resolve an API background model even when COGNITRIX_BACKUP_ON=0.
        cli_source = _cli('antigravity-cli', 'gemini-4-carbon-high')
        cli_cands, cli_why = side.background_candidates(cli_source)
        assert cli_why == ''
        assert cli_cands and cli_cands[0].provider == 'google'
    finally:
        app_settings.override('COGNITRIX_BACKUP_ON', None)
        app_settings.override('COGNITRIX_BACKUP_MODEL', None)
        backup.reset()


def test_background_cli_target_respects_backup_toggle_and_backup_none(monkeypatch):
    from cognitrix.providers import harness
    from cognitrix.tools.utils import HostProcessMode

    monkeypatch.setattr(harness, 'find_program', lambda k: f'/fake/{k}')
    monkeypatch.setattr('cognitrix.tools.utils.signed_in_host_process_mode', lambda: HostProcessMode.TRUSTED_LOCAL)

    api_source = LLM(provider='openai', model='gpt-6.2-astra', api_key='sk-openai')
    api_none = LLM(provider='openai', model='gpt-6.2-astra', api_key='sk-openai', backup_provider='none')
    cli_lead = _cli('claude-code', 'claude-sonnet-5-5')
    cli_reviewer = _cli('antigravity-cli', 'gemini-4-carbon-high')

    # Baseline (backups on): API source without backup_provider='none' can fall back to CLI lead.
    app_settings.override('COGNITRIX_BACKUP_ON', '1')
    try:
        target, why = side.background_cli_target(api_source, fallback_llm=cli_lead)
        assert target is cli_lead and why == ''

        # backup_provider='none' on an API source blocks automatic fallback to CLI lead,
        # while still honoring an explicit preferred CLI.
        none_target, none_why = side.background_cli_target(api_none, fallback_llm=cli_lead)
        assert none_target is None and none_why == ''
        pref_none, pref_none_why = side.background_cli_target(
            api_none, preferred=('opencode', ''), fallback_llm=cli_lead,
        )
        assert pref_none is not None and pref_none.provider == 'opencode' and pref_none_why == ''

        # COGNITRIX_BACKUP_ON=0 also blocks automatic fallback to CLI lead for an API source,
        # while still honoring explicit preferred CLI and CLI-source -> CLI-lead fallback.
        app_settings.override('COGNITRIX_BACKUP_ON', '0')
        off_target, off_why = side.background_cli_target(api_source, fallback_llm=cli_lead)
        assert off_target is None and off_why == ''

        pref_off, pref_off_why = side.background_cli_target(
            api_source, preferred=('opencode', ''), fallback_llm=cli_lead,
        )
        assert pref_off is not None and pref_off.provider == 'opencode' and pref_off_why == ''

        cli_target, cli_why = side.background_cli_target(cli_reviewer, fallback_llm=cli_lead)
        assert cli_target is cli_lead and cli_why == ''
    finally:
        app_settings.override('COGNITRIX_BACKUP_ON', None)


def test_side_llm_clamps_high_effort_and_sets_low_verbosity(monkeypatch):
    _keys(monkeypatch, 'anthropic', 'openai', 'google', 'groq', 'openrouter')

    for provider, model, high_effort, expected_effort in (
        ('anthropic', 'claude-opus-5-6', 'max', 'low'),
        ('openai', 'gpt-6.2-astra', 'xhigh', 'low'),
        ('google', 'gemini-4-neon', 'high', 'minimal'),
        ('groq', 'openai/gpt-oss-120b', 'high', 'low'),
    ):
        src = LLM(provider=provider, model=model, api_key='k', reasoning_effort=high_effort, text_verbosity='high')
        small = side.side_llm(src)
        assert small is not src
        assert small.model == side.SMALL_MODELS[provider]
        assert small.reasoning_effort == expected_effort
        assert small.text_verbosity == 'low'
        # Source LLM is never mutated.
        assert src.reasoning_effort == high_effort
        assert src.text_verbosity == 'high'

    # Even when source is already on the provider's small model, high effort is clamped low.
    already_small = LLM(provider='openai', model='gpt-5.4-mini', api_key='k', reasoning_effort='xhigh')
    clamped = side.side_llm(already_small)
    assert clamped is not already_small
    assert clamped.model == 'gpt-5.4-mini'
    assert clamped.reasoning_effort == 'low'
    assert clamped.text_verbosity == 'low'
    assert clamped.side_for == ''
    # Calling side_llm again once already tuned returns the same object.
    assert side.side_llm(clamped) is clamped

    # Explicit COGNITRIX_SIDE_MODEL also clamps effort and sets text_verbosity='low'.
    app_settings.override('COGNITRIX_SIDE_MODEL', 'openai:gpt-5.4-mini')
    try:
        src = LLM(provider='anthropic', model='claude-opus-5-6', api_key='k', reasoning_effort='max')
        named = side.side_llm(src)
        assert (named.provider, named.model) == ('openai', 'gpt-5.4-mini')
        assert named.reasoning_effort == 'low'
        assert named.text_verbosity == 'low'
    finally:
        app_settings.override('COGNITRIX_SIDE_MODEL', None)


def test_low_effort_for_respects_model_support():
    assert side.low_effort_for('bedrock', 'amazon.ergo-1.0', 'none') == 'low'
    assert side.low_effort_for('bedrock', 'amazon.ergo-1.0', 'high') == 'low'
    assert side.low_effort_for('anthropic', 'claude-haiku-5-5', 'max') == 'low'
    assert side.low_effort_for('anthropic', 'claude-haiku-4-5', 'high') == ''
    assert side.low_effort_for('openai', 'gpt-5.4-mini', 'xhigh') == 'low'
    assert side.low_effort_for('openai', 'gpt-5.4-mini', 'none') == 'none'
    assert side.low_effort_for('openai', 'gpt-6.1-sol', 'none') == 'low'
    assert side.low_effort_for('openai', 'gpt-4o', 'high') == ''
    assert side.low_effort_for('google', 'gemini-3.5-flash-lite', 'high') == 'minimal'
    assert side.low_effort_for('vertex', 'google/gemini-4-hydrogen', 'high') == 'low'
    assert side.low_effort_for('vertex', 'xai/grok-4.7', 'high') == ''
    assert side.low_effort_for('ollama', 'llama3.2', 'high') == ''

