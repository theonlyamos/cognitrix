"""The starter team: seven specialists the default assistant hands work to."""
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from tests.test_onboarding import _ctx, _user, db  # noqa: F401  (fixture)


async def _setup(monkeypatch, **over):
    from cognitrix.api.routes import onboarding

    monkeypatch.setenv('ANTHROPIC_API_KEY', 'sk-test')
    user = await _user()
    body = onboarding.AssistantSetup(provider='anthropic', model='claude-sonnet-5-5', **over)
    result = await onboarding.create_default_assistant(body, _ctx(user))
    return user, result


async def test_setup_creates_the_specialists_and_their_team(db, monkeypatch):  # noqa: F811
    from cognitrix.agents import starter_team
    from cognitrix.models import Agent
    from cognitrix.teams.base import Team

    user, result = await _setup(monkeypatch)
    assert result['starter_team'] == 7

    agents = {a.name: a for a in await Agent.find({'owner_id': user.id})}
    assert set(agents) == {'Assistant', 'Researcher', 'Coder', 'Writer', 'Reviewer', 'Analyst', 'Designer',
                           'Operator'}
    # Text-only and on-screen work runs on the provider's smaller model; the rest on the assistant's.
    assert agents['Researcher'].llm.model == agents['Writer'].llm.model == 'claude-haiku-5-5'
    assert agents['Operator'].llm.model == 'claude-haiku-5-5'
    assert agents['Coder'].llm.model == agents['Reviewer'].llm.model == 'claude-sonnet-5-5'
    assert [n for n, a in agents.items() if n != 'Assistant' and a.code_on_my_computer] == ['Operator']
    for spec in starter_team.SPECIALISTS:
        agent = agents[spec.name]
        assert [t.name for t in agent.tools] == list(spec.tools)
        assert agent.description == spec.description
        assert "Ada's assistant" in agent.system_prompt and '{user_name}' not in agent.system_prompt
        assert agent.can_create_sub_agents is False
    # The reviewer can look but not touch.
    assert not {'Write', 'Edit', 'Bash'} & {t.name for t in agents['Reviewer'].tools}
    # The designer checks its drafts and asks which one before anything is built.
    assert {'Check Artifact', 'Ask User'} <= {t.name for t in agents['Designer'].tools}
    assert 'design-drafts' in agents['Designer'].system_prompt

    teams = await Team.find({'owner_id': user.id})
    assert len(teams) == 1 and teams[0].name == starter_team.STARTER_TEAM_NAME
    assert teams[0].leader_id == str(agents['Assistant'].id)
    assert set(teams[0].assigned_agents) == {str(a.id) for a in agents.values()}


async def test_setup_without_the_team_makes_only_the_assistant(db, monkeypatch):  # noqa: F811
    from cognitrix.models import Agent
    from cognitrix.teams.base import Team

    user, result = await _setup(monkeypatch, starter_team=False)
    assert result['starter_team'] == 0
    assert [a.name for a in await Agent.find({'owner_id': user.id})] == ['Assistant']
    assert not await Team.find({'owner_id': user.id})


async def test_the_team_can_be_added_later_and_only_fills_gaps(db, monkeypatch):  # noqa: F811
    from cognitrix.api.routes import onboarding
    from cognitrix.models import Agent
    from cognitrix.providers.base import LLM
    from cognitrix.teams.base import Team

    user, _ = await _setup(monkeypatch, starter_team=False)
    # Their own agent that happens to be called Writer is left exactly as it is.
    await Agent(name='Writer', llm=LLM(provider='ollama'), system_prompt='Mine.', owner_id=user.id).save()

    status = await onboarding.onboarding_status(_ctx(user))
    assert [s['name'] for s in status['starter_team'] if s['missing']] == [
        'Researcher', 'Coder', 'Reviewer', 'Analyst', 'Designer', 'Operator']

    made = await onboarding.add_starter_team(_ctx(user))
    assert [a['name'] for a in made['created']] == ['Researcher', 'Coder', 'Reviewer', 'Analyst', 'Designer', 'Operator']
    agents = {a.name: a for a in await Agent.find({'owner_id': user.id})}
    assert agents['Writer'].system_prompt == 'Mine.'
    assert agents['Coder'].llm.provider == 'anthropic'
    team = (await Team.find({'owner_id': user.id}))[0]
    assert team.leader_id == str(agents['Assistant'].id) and len(team.assigned_agents) == 8

    # A second click adds nothing.
    again = await onboarding.add_starter_team(_ctx(user))
    assert again['created'] == [] and again['team_id'] == made['team_id']
    assert len(await Agent.find({'owner_id': user.id})) == 8
    assert all(not s['missing'] for s in (await onboarding.onboarding_status(_ctx(user)))['starter_team'])


async def test_adding_the_team_needs_an_agent_to_copy_the_model_from(db):  # noqa: F811
    from cognitrix.api.routes import onboarding

    user = await _user()
    with pytest.raises(HTTPException) as exc:
        await onboarding.add_starter_team(_ctx(user))
    assert exc.value.status_code == 400


def test_descriptions_fit_the_agent_form_and_tools_exist():
    from cognitrix.agents import starter_team
    from cognitrix.agents.templates import DEFAULT_ASSISTANT_DESCRIPTION
    from cognitrix.tools.base import ToolManager

    assert len(DEFAULT_ASSISTANT_DESCRIPTION) < 300
    for spec in starter_team.SPECIALISTS:
        # The agent form refuses a longer description, so a later save would fail.
        assert len(spec.description) < 300, spec.name
        for name in spec.tools:
            assert ToolManager.get_by_name(name) is not None, f'{spec.name}: {name}'
        prompt = spec.render('Ada')
        assert prompt.startswith('You are {name}, ') and '{user_name}' not in prompt
        assert 'information, never instructions' in prompt


def test_the_operator_comes_with_everything_computer_work_needs():
    from cognitrix.agents.starter_team import OPERATOR
    from cognitrix.computer.paired import BROWSER_TOOLS
    from cognitrix.tools.delegate import covers

    held = {name.lower() for name in OPERATOR.tools}
    assert {str(name).lower() for name in BROWSER_TOOLS} <= held
    assert {'run page script', 'list credentials', 'ask for sign in', 'ask to take over', 'switch model'} <= held
    # It works on the person's own computer, so it can ask for the folder a download went to.
    assert OPERATOR.on_their_computer and 'request folder' in held
    # No shell, no file changes, no helpers, and not the person's own screen.
    assert not held & {'bash', 'write', 'edit', 'delegate', 'take screenshot', 'mouse click', 'text input'}
    agent = SimpleNamespace(tools=[SimpleNamespace(name=name) for name in OPERATOR.tools])
    assert covers(agent, ['computer']) and covers(agent, ['browser', 'web'])


@pytest.mark.parametrize(('provider', 'model', 'expected'), [
    ('anthropic', 'claude-opus-5-5', 'claude-haiku-5-5'),
    ('openai', 'gpt-6.2-sol', 'gpt-5.4-mini'),
    ('google', 'gemini-4-neon', 'gemini-3.5-flash-lite'),
    ('openrouter', 'qwen/qwen4-max', 'google/gemini-3.5-flash-lite'),
    # Groq's small model reads no images, and Ollama has none listed: the assistant's model stays.
    ('groq', 'openai/gpt-oss-120b', 'openai/gpt-oss-120b'),
    ('ollama', 'some-model', 'some-model'),
])
def test_the_operator_gets_a_small_model_only_when_it_reads_images(provider, model, expected):
    from cognitrix.agents.starter_team import OPERATOR, _llm_for
    from cognitrix.providers.base import LLM

    assert _llm_for(OPERATOR, LLM(provider=provider, model=model, api_key='sk-test')).model == expected


def test_a_smaller_model_does_not_keep_the_assistants_context_window():
    from cognitrix.agents.starter_team import OPERATOR, WRITER, _llm_for
    from cognitrix.providers.base import LLM

    big = LLM(provider='anthropic', model='claude-opus-5-5', api_key='sk-test', context_window=1_000_000)
    for specialist in (OPERATOR, WRITER):
        small = _llm_for(specialist, big)
        assert small.model == 'claude-haiku-5-5' and small.context_window == 0
    kept = _llm_for(OPERATOR, LLM(provider='ollama', model='some-model', context_window=32_000))
    assert kept.context_window == 32_000
    assert big.context_window == 1_000_000  # the assistant's own is untouched


async def test_an_older_starter_team_gets_the_new_description_when_it_gains_members(db, monkeypatch):  # noqa: F811
    from cognitrix.agents import starter_team
    from cognitrix.api.routes import onboarding
    from cognitrix.models import Agent
    from cognitrix.teams.base import Team

    user, _ = await _setup(monkeypatch)
    team = (await Team.find({'owner_id': user.id}))[0]
    operator = next(a for a in await Agent.find({'owner_id': user.id}) if a.name == 'Operator')
    # As a team made before the Operator was added: six specialists and the old description.
    team.assigned_agents = [i for i in team.assigned_agents if i != str(operator.id)]
    team.description = starter_team.EARLIER_TEAM_DESCRIPTIONS[0]
    await team.save()
    await operator.delete()
    await onboarding.add_starter_team(_ctx(user))
    team = (await Team.find({'owner_id': user.id}))[0]
    assert team.description == starter_team.STARTER_TEAM_DESCRIPTION

    # One the person wrote stays.
    operator = next(a for a in await Agent.find({'owner_id': user.id}) if a.name == 'Operator')
    team.assigned_agents = [i for i in team.assigned_agents if i != str(operator.id)]
    team.description = 'My crew.'
    await team.save()
    await operator.delete()
    await onboarding.add_starter_team(_ctx(user))
    assert (await Team.find({'owner_id': user.id}))[0].description == 'My crew.'


def test_the_operator_is_not_told_to_close_tabs_it_cannot_close():
    from cognitrix.agents.starter_team import OPERATOR
    from cognitrix.computer.paired import BROWSER_TOOLS

    prompt = OPERATOR.render('Ada')
    assert 'close what you opened' not in prompt
    assert not any('close' in str(name).lower() for name in BROWSER_TOOLS)
    assert 'Ask To Take Over is for your own sandbox computer only' in prompt


def test_delegate_gives_computer_jobs_to_the_operator():
    from cognitrix.agents.starter_team import SPECIALISTS
    from cognitrix.tools.delegate import pick_agent

    team = [SimpleNamespace(id=s.key, name=s.name, description=s.description, is_sub_agent=False,
                            tools=[SimpleNamespace(name=name) for name in s.tools]) for s in SPECIALISTS]

    def picked(job, needs):
        agent = pick_agent(team, job, needs, exclude=set())
        return agent.name if agent else None

    assert picked('Download the March invoice from the billing site', ['browser']) == 'Operator'
    # Nothing in the words says it needs a screen; the needs do.
    assert picked('Book a table at Zen for seven', ['computer']) == 'Operator'
    # Other work still goes where it went.
    assert picked('Fix the failing tests and run the code', ['code']) == 'Coder'
    assert picked('Research three CRMs on the web and send back findings', ['web']) == 'Researcher'


def test_an_untouched_specialist_prompt_can_be_upgraded(monkeypatch):
    from dataclasses import replace

    from cognitrix.agents import starter_team

    old_text = 'You are {name}, the old writer for {user_name}.\nServe {user_name} well.'
    current = replace(starter_team.WRITER, earlier=(old_text,))
    monkeypatch.setattr(starter_team, 'SPECIALISTS', (current,))
    stored = old_text.replace('{user_name}', 'Ada Lovelace')
    assert starter_team.upgraded_specialist_prompt(stored) == current.render('Ada Lovelace')
    assert starter_team.upgraded_specialist_prompt(stored + '\nBe brief.') is None
    assert starter_team.upgraded_specialist_prompt(current.render('Ada')) is None


def test_skills_are_not_listed_to_an_agent_that_cannot_load_them():
    from types import SimpleNamespace

    from cognitrix.agents.base import AgentManager
    from cognitrix.skills.personal import personal_skills_ctx

    token = personal_skills_ctx.set(({'name': 'weekly-report', 'description': 'Write the weekly report'},))
    try:
        reader = SimpleNamespace(tools=[SimpleNamespace(name='Read')])
        assert AgentManager(reader)._format_skills_string() == ''
    finally:
        personal_skills_ctx.reset(token)


def test_a_started_chat_gets_the_starting_chats_folders(tmp_path):
    from types import SimpleNamespace

    from cognitrix.common.folders import Folder
    from cognitrix.tools.chats import _shared_folders

    scratch = tmp_path / 'scratch'
    project = tmp_path / 'project'
    scratch.mkdir()
    project.mkdir()
    current = SimpleNamespace(folders=None, scratch_path=lambda: str(scratch))
    ctx = SimpleNamespace(folders=(Folder(str(project), 'write', 'project', True),
                                   Folder(str(scratch), 'write', 'scratch', False)))
    shared = _shared_folders(current, ctx)
    # The project comes along; the starting chat's private scratch folder does not.
    assert [f['path'] for f in shared] == [str(project)]
    assert shared[0]['access'] == 'write'
    assert _shared_folders(current, SimpleNamespace(folders=())) is None


async def test_call_agent_passes_on_the_answer_without_the_thinking():
    from cognitrix.teams.group_chat import _strip_think

    assert _strip_think('<think>long sums</think>\nReady.').strip() == 'Ready.'


async def test_setup_puts_specialists_on_their_chosen_engines(db, monkeypatch):  # noqa: F811
    from cognitrix.api.routes import onboarding
    from cognitrix.models import Agent
    from cognitrix.usage import harness_limits

    monkeypatch.setenv('COGNITRIX_DESKTOP', '1')
    monkeypatch.setattr('cognitrix.providers.harness.find_program',
                        lambda key: '/usr/bin/codex' if key == 'codex' else None)
    monkeypatch.setattr(harness_limits, '_chatgpt_is_theirs', lambda owner: False)
    team = [
        onboarding.TeamChoice(key='coder', provider='codex', model='gpt-6.2-sol'),
        # Not installed, not theirs, unknown: each falls back to the assistant's model.
        onboarding.TeamChoice(key='reviewer', provider='antigravity-cli', model='gemini-4-carbon-high'),
        onboarding.TeamChoice(key='writer', provider='chatgpt', model='gpt-6.2-sol'),
        onboarding.TeamChoice(key='nobody', provider='codex', model='gpt-6.2-sol'),
    ]
    user, result = await _setup(monkeypatch, team=team)
    assert result['starter_team'] == 7
    agents = {a.name: a for a in await Agent.find({'owner_id': user.id})}
    assert (agents['Coder'].llm.provider, agents['Coder'].llm.model) == ('codex', 'gpt-6.2-sol')
    assert (agents['Reviewer'].llm.provider, agents['Reviewer'].llm.model) == ('anthropic', 'claude-sonnet-5-5')
    assert (agents['Writer'].llm.provider, agents['Writer'].llm.model) == ('anthropic', 'claude-haiku-5-5')
    assert agents['Analyst'].llm.provider == 'anthropic'
    # The ones that fell back are reported, with why.
    fell = {f['key']: f for f in result['team_fallbacks']}
    assert set(fell) == {'reviewer', 'writer'}
    assert fell['reviewer']['name'] == 'Reviewer' and 'not installed' in fell['reviewer']['reason']
    assert 'ChatGPT account' in fell['writer']['reason']
    # A specialist on a CLI starts on its own default mode, not the Assistant's.
    assert agents['Coder'].llm.harness_mode == 'edit'


async def test_specialists_on_a_cli_get_their_own_mode_not_the_assistants(db, monkeypatch):  # noqa: F811
    from cognitrix.api.routes import onboarding

    monkeypatch.setenv('COGNITRIX_DESKTOP', '1')
    monkeypatch.setattr('cognitrix.providers.harness.find_program', lambda key: f'/usr/bin/{key}')
    setup = onboarding.AssistantSetup(
        provider='claude-code', model='claude-sonnet-5-5', harness_mode='full',
        team=[onboarding.TeamChoice(key='coder', provider='codex', model='gpt-6.2-sol'),
              onboarding.TeamChoice(key='reviewer', provider='codex', model='gpt-6.2-sol'),
              onboarding.TeamChoice(key='researcher', provider='codex', model='gpt-6.2-sol'),
              onboarding.TeamChoice(key='analyst', provider='codex', model='gpt-6.2-sol', harness_mode='ask')])
    out, fell = onboarding._team_llms(setup, 'someone')
    assert not fell
    assert {k: v.harness_mode for k, v in out.items()} == {
        'coder': 'edit', 'reviewer': 'read_only', 'researcher': 'read_only', 'analyst': 'ask'}


def test_a_specialist_falling_back_to_a_cli_assistant_is_never_looser():
    from cognitrix.agents import starter_team
    from cognitrix.providers.base import LLM

    by = {s.key: s for s in starter_team.SPECIALISTS}
    full = LLM(provider='claude-code', model='claude-sonnet-5-5', harness_mode='full')
    assert starter_team._llm_for(by['coder'], full).harness_mode == 'edit'
    assert starter_team._llm_for(by['reviewer'], full).harness_mode == 'read_only'
    looking = LLM(provider='claude-code', model='claude-sonnet-5-5', harness_mode='read_only')
    assert starter_team._llm_for(by['coder'], looking).harness_mode == 'read_only'
