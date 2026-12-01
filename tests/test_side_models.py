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
    from tests.test_session_ownership_routes import _initialize_routes_db

    from cognitrix import usage
    from cognitrix.usage import pricing

    async def scenario():
        await _initialize_routes_db(tmp_path)
        from cognitrix.models.usage import UsageDay
        await UsageDay._create_table_async()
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
