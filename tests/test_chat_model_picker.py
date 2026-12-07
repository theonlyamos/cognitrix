"""Model picked in the chat window for one message (providers.base.turn_llm_override)."""
import pytest

from cognitrix.providers import base


def _llm(**kw):
    data = dict(provider='openai', model='gpt-6.1-sol', api_key='sk-test', base_url='https://api.openai.com/v1')
    data.update(kw)
    return base.LLM(**data)


def test_same_provider_keeps_key_and_endpoint():
    agent_llm = _llm(reasoning_effort='low', context_window=400_000)
    picked = base.build_turn_llm(agent_llm, 'OpenAI', 'gpt-5.5')
    assert picked.model == 'gpt-5.5'
    assert picked.api_key == 'sk-test'
    assert picked.base_url == 'https://api.openai.com/v1'
    assert picked.reasoning_effort == 'low'
    assert picked.context_window == 0
    assert picked.id != agent_llm.id
    assert agent_llm.model == 'gpt-6.1-sol'


def test_other_provider_uses_engine_key(monkeypatch):
    monkeypatch.setenv('ANTHROPIC_API_KEY', 'sk-ant-test-key')
    picked = base.build_turn_llm(_llm(), 'anthropic', 'claude-sonnet-5-5')
    assert picked.provider == 'anthropic'
    assert picked.model == 'claude-sonnet-5-5'
    assert picked.api_key == 'sk-ant-test-key'


@pytest.mark.parametrize('provider,model', [('nope', 'x'), ('openai', ''), ('openai', 'x' * 201)])
def test_rejects_bad_choices(provider, model):
    with pytest.raises(ValueError):
        base.build_turn_llm(_llm(), provider, model)


@pytest.mark.parametrize('provider,model', [('claude-code', 'sonnet'), ('codex', 'gpt-6.2-sol'),
                                            ('antigravity-cli', 'gemini-4-carbon-high')])
def test_a_chat_can_switch_to_a_coding_agent_cli(provider, model):
    picked = base.build_turn_llm(_llm(), provider, model)
    assert picked.provider == provider
    assert picked.model == model
    # Signed in on this computer: no key from the agent's provider goes along.
    assert picked.api_key != 'sk-test'


def test_harness_agent_can_switch_when_its_plan_runs_out(monkeypatch):
    monkeypatch.setenv('ANTHROPIC_API_KEY', 'sk-ant-test-key')
    # The out-of-usage card moves a CLI agent's chat to another plan or a key.
    agent_llm = base.LLM(provider='claude-code', model='sonnet', harness_mode='full')
    picked = base.build_turn_llm(agent_llm, 'anthropic', 'claude-fable-5-2')
    assert (picked.provider, picked.model, picked.harness_mode) == ('anthropic', 'claude-fable-5-2', '')
    other_cli = base.build_turn_llm(agent_llm, 'codex', 'gpt-6.2-sol')
    assert (other_cli.provider, other_cli.harness_mode) == ('codex', 'full')


@pytest.mark.asyncio
async def test_only_the_agents_llm_is_redirected(monkeypatch):
    calls = []

    async def fake_generate(llm, prompt, stream, tools, **kw):
        calls.append(llm.model)
        return 'ok'

    async def passthrough(llm, prompt, call, stream=False):
        return await call(llm)

    monkeypatch.setattr(base.LLMManager, 'generate_response', staticmethod(fake_generate))
    import cognitrix.tasks.accounting as accounting
    monkeypatch.setattr(accounting, 'wrap_llm_result', passthrough)

    agent_llm = _llm()
    other = _llm(model='gpt-5.4-mini')
    token = base.turn_llm_override.set((agent_llm.id, base.build_turn_llm(agent_llm, 'openai', 'gpt-5.5')))
    try:
        await agent_llm([{'role': 'user', 'content': 'hi'}])
        await other([{'role': 'user', 'content': 'hi'}])
    finally:
        base.turn_llm_override.reset(token)
    await agent_llm([{'role': 'user', 'content': 'hi'}])
    assert calls == ['gpt-5.5', 'gpt-5.4-mini', 'gpt-6.1-sol']


def test_harness_agent_picks_another_model_of_its_cli():
    # The chat box model picker on a CLI agent: same CLI, other model.
    agent_llm = base.LLM(provider='claude-code', model='claude-sonnet-5-5', harness_mode='edit')
    picked = base.build_turn_llm(agent_llm, 'claude-code', 'claude-opus-5-5')
    assert (picked.provider, picked.model, picked.harness_mode) == ('claude-code', 'claude-opus-5-5', 'edit')
    assert agent_llm.model == 'claude-sonnet-5-5'


def test_harness_model_switch_starts_a_new_cli_session(tmp_path, monkeypatch):
    # The CLI session is kept per model: another model can't resume it, so
    # the next turn starts fresh with the chat so far.
    from cognitrix.config import settings
    from cognitrix.providers import harness

    monkeypatch.setattr(settings, 'workdir', str(tmp_path))
    harness.remember('chat:agent', 'claude-code', 'claude-sonnet-5-5', '/w', 'sess-1', 1)
    assert harness.remembered('chat:agent', 'claude-code', 'claude-sonnet-5-5', '/w')['session'] == 'sess-1'
    assert harness.remembered('chat:agent', 'claude-code', 'claude-opus-5-5', '/w') is None


def test_cli_command_carries_the_picked_model():
    from cognitrix.providers import harness

    argv, _ = harness.build_command('claude-code', 'claude', mode='edit', model='claude-opus-5-5', effort='',
                                    resume=None, new_session=None, cwd='/w')
    assert argv[argv.index('--model') + 1] == 'claude-opus-5-5'
