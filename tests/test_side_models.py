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
    _keys(monkeypatch)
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
