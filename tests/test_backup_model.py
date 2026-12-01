"""A provider that fails hands the request to a backup model."""
import pytest

from cognitrix import app_settings
from cognitrix.providers import backup
from cognitrix.providers.base import LLM, LLMManager
from cognitrix.utils.llm_response import LLMResponse


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    backup.reset()
    from cognitrix.config import settings

    keys = {'openai': 'sk-a', 'anthropic': 'sk-b'}
    monkeypatch.setattr(type(settings), 'has_api_key', lambda self, p: p in keys)
    monkeypatch.setattr(type(settings), 'get_api_key', lambda self, p: keys.get(p, ''))
    yield
    backup.reset()
    app_settings.override('COGNITRIX_BACKUP_ON', None)
    app_settings.override('COGNITRIX_BACKUP_MODEL', None)


def test_reasons():
    assert backup.failure_reason('Error code: 429 - insufficient_quota') == backup.CREDIT
    assert backup.failure_reason('Error code: 401 - Incorrect API key provided') == backup.KEY
    assert backup.failure_reason('Rate limit reached for model') == backup.RATE
    assert backup.failure_reason('Streaming error: Connection error.') == backup.DOWN
    assert backup.failure_reason("Error code: 400 - 'messages' must be non-empty") == ''
    assert backup.failure_reason(None) == ''


def _fake(monkeypatch, failing: str, error: str):
    calls: list[str] = []

    async def generate(llm, prompt, stream=False, tools=None, **kwds):
        calls.append(llm.provider)
        bad = llm.provider == failing
        reply = LLMResponse(error=error if bad else None)
        reply.add_chunk(error if bad else 'hello')
        if not stream:
            return reply

        async def gen():
            yield reply
        return gen()

    monkeypatch.setattr(LLMManager, 'generate_response', staticmethod(generate))
    return calls


@pytest.mark.asyncio
async def test_out_of_credit_switches_and_remembers(monkeypatch):
    calls = _fake(monkeypatch, 'openai', 'Error code: 429 - insufficient_quota')
    llm = LLM(provider='openai', model='gpt-6.2-sol', api_key='sk-a')
    got = await llm([{'role': 'user', 'content': 'hi'}])
    assert got.llm_response == 'hello' and calls == ['openai', 'anthropic']
    # The next step of the turn does not try the failed provider again.
    await llm([{'role': 'user', 'content': 'hi'}])
    assert calls == ['openai', 'anthropic', 'anthropic']


@pytest.mark.asyncio
async def test_stream_switches_before_anything_is_shown(monkeypatch):
    calls = _fake(monkeypatch, 'openai', 'Streaming error: Connection error.')
    backup.show_notice.set(True)
    llm = LLM(provider='openai', model='gpt-6.2-sol', api_key='sk-a')
    pieces = [r.current_chunk async for r in await llm([{'role': 'user', 'content': 'hi'}], stream=True)]
    assert calls == ['openai', 'anthropic']
    assert 'OpenAI is not answering' in pieces[0] and pieces[-1] == 'hello'


@pytest.mark.asyncio
async def test_other_errors_and_switched_off_stay(monkeypatch):
    calls = _fake(monkeypatch, 'openai', "Error code: 400 - bad request")
    llm = LLM(provider='openai', model='gpt-6.2-sol', api_key='sk-a')
    assert (await llm([{'role': 'user', 'content': 'hi'}])).error
    assert calls == ['openai']

    calls = _fake(monkeypatch, 'openai', 'Error code: 401 - Incorrect API key')
    app_settings.override('COGNITRIX_BACKUP_ON', '0')
    assert (await llm([{'role': 'user', 'content': 'hi'}])).error
    app_settings.override('COGNITRIX_BACKUP_ON', None)
    never = LLM(provider='openai', model='gpt-6.2-sol', api_key='sk-a', backup_provider='none')
    assert (await never([{'role': 'user', 'content': 'hi'}])).error
    assert calls == ['openai', 'openai']


@pytest.mark.asyncio
async def test_agent_and_app_choice(monkeypatch):
    calls = _fake(monkeypatch, 'anthropic', 'Error code: 529 - overloaded')
    llm = LLM(provider='anthropic', model='claude-sonnet-5-5', api_key='sk-b',
              backup_provider='openai', backup_model='gpt-6.2-sol')
    picked = backup.backup_for(llm)
    assert (picked.provider, picked.model) == ('openai', 'gpt-6.2-sol')
    app_settings.override('COGNITRIX_BACKUP_MODEL', 'anthropic:claude-haiku-5-5')
    same = backup.backup_for(LLM(provider='anthropic', model='claude-sonnet-5-5', api_key='sk-b'))
    assert (same.provider, same.model) == ('anthropic', 'claude-haiku-5-5')
    assert (await llm([{'role': 'user', 'content': 'hi'}])).llm_response == 'hello'
    assert calls == ['anthropic', 'openai']


@pytest.mark.asyncio
async def test_a_failing_backup_is_not_backed_up_again(monkeypatch):
    calls: list[str] = []

    async def generate(llm, prompt, stream=False, tools=None, **kwds):
        calls.append(llm.provider)
        return LLMResponse(llm_response='x', error='Error code: 401 - Incorrect API key')

    monkeypatch.setattr(LLMManager, 'generate_response', staticmethod(generate))
    llm = LLM(provider='openai', model='gpt-6.2-sol', api_key='sk-a')
    assert (await llm([{'role': 'user', 'content': 'hi'}])).error
    assert calls == ['openai', 'anthropic']
