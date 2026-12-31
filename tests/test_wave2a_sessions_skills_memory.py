"""Unit & integration tests for Track 2A (Wave 2A+2B): Sessions, Skills & Memory
background/detached callers on CLI-only installs (zero API keys).

Covers every owned caller with mocked ``harness.complete_headless`` /
``side.HeadlessHarnessLLM`` and zero API keys:
1. ``cognitrix/sessions/compaction.py`` (``summarize_history``, ``maybe_compact``)
2. ``cognitrix/sessions/side_questions.py`` (``_load_llm``, ``ask``)
3. ``cognitrix/sessions/titles.py`` (``write_title``)
4. ``cognitrix/api/routes/sessions.py`` (``save_playbook``, ``ask_side_question``)
5. ``cognitrix/skills/playbooks.py``, ``cognitrix/skills/drafts.py``,
   ``cognitrix/skills/teach.py``, ``cognitrix/browser/teach.py``
6. ``cognitrix/memory/dream.py`` (``dream_llm``, ``run_dream``) &
   ``cognitrix/memory/review.py`` (``review_llm``, ``run_review``)
7. ``cognitrix/memory/cards.py`` (``refresh``)
8. ``cognitrix/memory/harness_import.py`` (``reader_llm``, ``reader_view``, ``preview``, ``run``) &
   ``cognitrix/memory/importer.py`` (``_llm``, ``extract_facts``, ``import_text``, ``convert_legacy``)
"""
from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from cognitrix.common.process_security import HostProcessMode
from cognitrix.providers import harness, side
from cognitrix.providers.base import LLM
from cognitrix.utils.llm_response import LLMResponse


def _cli_only_env(monkeypatch, installed: tuple[str, ...] = ('claude-code', 'codex', 'opencode')) -> None:
    """Configure a CLI-only trusted-local environment with zero API keys."""
    from cognitrix.config import settings
    from cognitrix.usage import harness_limits

    monkeypatch.setattr(type(settings), 'get_api_key', lambda self, _p: '')
    monkeypatch.setattr('cognitrix.providers.saved_keys.get_saved_key', lambda _p: '')
    monkeypatch.setattr(type(settings), 'has_api_key', lambda self, _name: False)
    monkeypatch.setattr('cognitrix.tools.utils.signed_in_host_process_mode', lambda: HostProcessMode.TRUSTED_LOCAL)
    monkeypatch.setattr(harness, 'find_program', lambda k: f'/fake/{k}' if k in installed else None)
    monkeypatch.setattr(harness_limits, 'snapshot', lambda local=True: {'clis': []})
    monkeypatch.setattr(harness_limits, 'blocking', lambda _k, _m: {'blocked': False, 'denied': False, 'back_at': None})
    monkeypatch.setattr(side, '_cached_live_models', lambda _p: [])

    # Guard: raw harness.stream / harness.respond MUST NEVER be called by detached callers.
    async def _forbid_raw(*_a, **_kw):
        raise AssertionError('Raw harness stream/respond must never be called outside TurnInfo')

    monkeypatch.setattr(harness, 'stream', _forbid_raw)
    monkeypatch.setattr(harness, 'respond', _forbid_raw)


def _mock_headless(monkeypatch, handler):
    """Patch ``harness.complete_headless`` and record all calls."""
    calls: list[dict] = []

    async def fake_complete(provider, model, prompt, **kw):
        calls.append({'provider': provider, 'model': model, 'prompt': prompt, **kw})
        return handler(provider, model, prompt, **kw)

    monkeypatch.setattr(harness, 'complete_headless', fake_complete)
    return calls


async def _init_full_db(tmp_path: Path):
    from odbms import DBMS

    from cognitrix.config import _ensure_schema

    await DBMS.initialize_async('sqlite', database=str(tmp_path / 'wave2a.db'))
    await _ensure_schema()


async def _make_user(email: str = 'amos@example.com'):
    from cognitrix.models import User

    u = User(name='Amos', email=email, password='x' * 20)
    await u.save()
    return await User.find_one({'email': email})


# =============================================================================
# 1. cognitrix/sessions/compaction.py
# =============================================================================

@pytest.mark.asyncio
async def test_compaction_summarize_history_and_maybe_compact_cli_only(tmp_path, monkeypatch):
    from cognitrix.agents.base import Agent
    from cognitrix.sessions import compaction
    from cognitrix.sessions.base import Session

    await _init_full_db(tmp_path)
    _cli_only_env(monkeypatch, installed=('claude-code', 'codex'))

    calls = _mock_headless(
        monkeypatch,
        lambda prov, mod, prompt, **kw: LLMResponse(
            chunks=[f'headless summary via {prov}/{mod}'], finish_reason='stop',
        ),
    )

    # 1a. summarize_history with raw claude-code harness routes via HeadlessHarnessLLM(tier='fast', strict_tool_free=True).
    claude_llm = LLM(provider='claude-code', model='claude-opus-5-6', context_window=3000, max_tokens=500)
    prompt = [
        {'role': 'system', 'content': 'Compress history.'},
        {'role': 'user', 'content': 'Summarize this conversation.'},
    ]
    summary = await compaction.summarize_history(claude_llm, prompt)
    assert summary == f'headless summary via claude-code/{side.HARNESS_FAST_MODELS["claude-code"][0]}'
    assert len(calls) == 1
    assert calls[0]['strict_tool_free'] is True
    assert calls[0]['model'] == side.HARNESS_FAST_MODELS['claude-code'][0]

    # 1b. summarize_history with raw codex harness falls back to installed strict-tool-free claude-code.
    codex_llm = LLM(provider='codex', model='gpt-6.3-astra', context_window=3000, max_tokens=500)
    summary2 = await compaction.summarize_history(codex_llm, prompt)
    assert summary2.startswith('headless summary via claude-code/')
    assert calls[-1]['provider'] == 'claude-code'
    assert calls[-1]['strict_tool_free'] is True

    # 1c. maybe_compact with CLI-only agent folds history without invoking raw harness outside TurnInfo.
    agent = Agent(name='CLI', llm=claude_llm, system_prompt='sys')
    session = Session(agent_id='a1', user_id='u1')
    session.chat = []
    for i in range(10):
        session.chat.append({'role': 'user', 'type': 'text', 'content': f'q{i} ' + 'x' * 2000})
        session.chat.append({'role': 'assistant', 'type': 'text', 'content': f'a{i} ' + 'y' * 2000})
    await session.save()

    await compaction.maybe_compact(session, agent)
    assert session.chat[0]['type'] == 'summary'
    assert 'headless summary via claude-code/' in session.chat[0]['content']

    # 1d. Already-wrapped HeadlessHarnessLLM works directly without double-wrapping.
    wrapped = side.HeadlessHarnessLLM('claude-code', 'claude-haiku-5-5', tier='fast', strict_tool_free=True)
    summary3 = await compaction.summarize_history(wrapped, prompt)
    assert summary3 == 'headless summary via claude-code/claude-haiku-5-5'

    # 1e. API model path is preserved unchanged.
    api_seen = []

    async def fake_api(messages, stream=False):
        api_seen.append(messages)
        return LLMResponse(chunks=['api summary'], finish_reason='stop')

    fake_api.provider = 'anthropic'  # type: ignore[attr-defined]
    fake_api.model = 'claude-haiku-5-5'  # type: ignore[attr-defined]
    assert await compaction.summarize_history(fake_api, prompt) == 'api summary'
    assert len(api_seen) == 1

    # 1f. Under HostProcessMode.DENY with zero API keys, returns '' cleanly without crashing.
    monkeypatch.setattr('cognitrix.tools.utils.signed_in_host_process_mode', lambda: HostProcessMode.DENY)
    assert await compaction.summarize_history(claude_llm, prompt) == ''


# =============================================================================
# 2. cognitrix/sessions/side_questions.py
# =============================================================================

@pytest.mark.asyncio
async def test_side_questions_cli_only_uses_fast_headless_harness(monkeypatch):
    from cognitrix.sessions import side_questions as sq

    _cli_only_env(monkeypatch, installed=('codex',))
    calls = _mock_headless(
        monkeypatch,
        lambda prov, mod, prompt, **kw: LLMResponse(
            chunks=[f'Answered via {prov}/{mod}'], finish_reason='stop',
        ),
    )

    async def no_earlier(*_a, **_kw):
        return []

    monkeypatch.setattr(sq, 'list_for', no_earlier)

    # CLI harness agent resolves to fast HeadlessHarnessLLM instead of openrouter.
    agent = SimpleNamespace(llm=LLM(provider='codex', model='gpt-6.3-astra'))
    loaded = sq._load_llm(agent)
    assert isinstance(loaded, side.HeadlessHarnessLLM)
    assert loaded.provider == 'codex'
    assert loaded.model == side.HARNESS_FAST_MODELS['codex'][0]
    assert loaded.tier == 'fast'

    session = SimpleNamespace(
        id='s-cli-1',
        chat=[
            {'role': 'user', 'type': 'text', 'content': 'Fix auth.py'},
            {'role': 'assistant', 'type': 'text', 'content': 'Updated auth.py line 12.'},
        ],
    )
    row = await sq.ask(session=session, agent=agent, user_id='u1', question='Which line changed?', run_events=None, save=False)
    assert row.error == ''
    assert row.answer == f'Answered via codex/{side.HARNESS_FAST_MODELS["codex"][0]}'
    assert row.model == f'codex/{side.HARNESS_FAST_MODELS["codex"][0]}'
    assert len(calls) == 1

    # API agent with NO API key configured falls back to HeadlessHarnessLLM too.
    unconfigured_api = SimpleNamespace(
        llm=LLM.model_construct(provider='openrouter', model='openai/gpt-5.4', api_key=''),
    )
    fb = sq._load_llm(unconfigured_api)
    assert isinstance(fb, side.HeadlessHarnessLLM) and fb.provider == 'codex'

    # Under DENY with zero API keys, returns graceful error without invoking raw harness.
    monkeypatch.setattr('cognitrix.tools.utils.signed_in_host_process_mode', lambda: HostProcessMode.DENY)
    denied = await sq.ask(session=session, agent=agent, user_id='u1', question='Any updates?', run_events=None, save=False)
    assert denied.answer == ''
    assert 'No model' in denied.error


# =============================================================================
# 3. cognitrix/sessions/titles.py
# =============================================================================

@pytest.mark.asyncio
async def test_titles_write_title_cli_only(tmp_path, monkeypatch):
    from cognitrix.sessions import titles
    from cognitrix.sessions.base import Session

    await _init_full_db(tmp_path)
    _cli_only_env(monkeypatch, installed=('claude-code',))
    calls = _mock_headless(
        monkeypatch,
        lambda prov, mod, prompt, **kw: LLMResponse(chunks=['"Auth bug fix"'], finish_reason='stop'),
    )

    session = Session(
        agent_id='a1',
        user_id='u1',
        chat=[
            {'role': 'user', 'type': 'text', 'content': 'Please fix the login redirect bug in auth.py'},
            {'role': 'assistant', 'type': 'text', 'content': 'Fixed the redirect loop in auth.py.'},
        ],
    )
    await session.save()

    agent = SimpleNamespace(llm=LLM(provider='claude-code', model='claude-opus-5-6'))
    title = await titles.write_title(session, agent)
    assert title == 'Auth bug fix'
    assert session.auto_title == 'Auth bug fix'
    assert len(calls) == 1
    assert calls[0]['model'] == side.HARNESS_FAST_MODELS['claude-code'][0]


# =============================================================================
# 4. cognitrix/api/routes/sessions.py (save_playbook & ask_side_question)
# =============================================================================

@pytest.mark.asyncio
async def test_session_routes_save_playbook_and_ask_side_question_cli_only(tmp_path, monkeypatch):
    from cognitrix.agents.base import Agent
    from cognitrix.api.routes import sessions as session_routes
    from cognitrix.common.security import AuthContext
    from cognitrix.session_ownership import claim_new
    from cognitrix.sessions.base import Session
    from cognitrix.skills import personal

    await _init_full_db(tmp_path)
    await personal.PersonalSkill.create_table_async()
    _cli_only_env(monkeypatch, installed=('claude-code',))

    playbook_json = json.dumps({
        'name': 'weekly-release-check',
        'description': 'Run release checks before tagging a version.',
        'body': (
            '## When to use\nBefore tagging a release.\n'
            '## Inputs\nTarget branch.\n'
            '## Steps\n1. Run the test suite.\n2. Verify changelog.\n'
            '## Output\nPass/fail summary.\n'
            '## Ask first\nBefore pushing tags.'
        ),
    })

    def _responder(prov, mod, prompt, **kw):
        if kw.get('json_mode'):
            return LLMResponse(chunks=[f'```json\n{playbook_json}\n```'], finish_reason='stop')
        return LLMResponse(chunks=['It checked the test suite and changelog.'], finish_reason='stop')

    calls = _mock_headless(monkeypatch, _responder)

    user = await _make_user()
    cli_llm = LLM(provider='claude-code', model='claude-opus-5-6')
    agent = Agent(name='Coder', llm=cli_llm, system_prompt='sys', owner_id=str(user.id))
    await agent.save()

    chat = [
        {'role': 'user', 'type': 'text', 'content': 'Please run the weekly release check on main and verify the changelog. ' * 4},
        {'role': 'assistant', 'type': 'text', 'content': 'I ran the full test suite and verified the changelog entries for main. ' * 4},
    ]
    session = Session(agent_id=str(agent.id), user_id=str(user.id), chat=chat)
    await session.save()
    await claim_new(str(session.id), str(user.id), str(agent.id))

    ctx = AuthContext(user=user)

    # 4a. POST /sessions/{id}/playbook succeeds on CLI-only agent (flagship tier, no HTTP 422 / DENY).
    saved_pb = await session_routes.save_playbook(str(session.id), session_routes.SessionPlaybook(), ctx)
    assert saved_pb['name'] == 'weekly-release-check'
    assert calls[0]['provider'] == 'claude-code'
    assert calls[0]['model'] == 'claude-opus-5-6'
    assert calls[0]['json_mode'] is True

    # 4b. POST /sessions/{id}/side-questions succeeds on CLI-only agent (fast tier, no HTTP 422 / DENY).
    side_ans = await session_routes.ask_side_question(
        str(session.id),
        session_routes.SideQuestionBody(question='What did the agent check?'),
        ctx,
    )
    assert side_ans['error'] == ''
    assert 'test suite' in side_ans['answer']
    assert calls[1]['provider'] == 'claude-code'
    assert calls[1]['model'] == side.HARNESS_FAST_MODELS['claude-code'][0]


# =============================================================================
# 5. skills/playbooks.py, skills/drafts.py, skills/teach.py, browser/teach.py
# =============================================================================

@pytest.mark.asyncio
async def test_skills_playbooks_drafts_and_teach_cli_only(tmp_path, monkeypatch):
    from cognitrix.browser import teach as browser_teach
    from cognitrix.skills import drafts, personal, playbooks
    from cognitrix.skills import teach as desktop_teach

    await _init_full_db(tmp_path)
    await personal.PersonalSkill.create_table_async()
    _cli_only_env(monkeypatch, installed=('codex',))

    skill_payload = json.dumps({
        'name': 'export-monthly-report',
        'description': 'Export the monthly report from the dashboard.',
        'body': (
            '## When to use\nAt the end of each month.\n'
            '## Steps\n1. Open Reports.\n2. Click Export CSV and save the file.\n'
            '## Output\nDownloaded CSV report.'
        ),
    })
    calls = _mock_headless(
        monkeypatch,
        lambda prov, mod, prompt, **kw: LLMResponse(chunks=[f'```json\n{skill_payload}\n```'], finish_reason='stop'),
    )

    raw_codex = LLM(provider='codex', model='gpt-6.3-astra')
    long_chat = [
        {'role': 'user', 'type': 'text', 'content': 'Export the monthly report from the dashboard and verify totals. ' * 5},
        {'role': 'assistant', 'type': 'text', 'content': 'Opened Reports, clicked Export CSV, and verified all monthly totals. ' * 5},
    ]

    # 5a. playbooks.from_chat with raw CLI harness routes through flagship HeadlessHarnessLLM.
    pb = await playbooks.from_chat('u1', SimpleNamespace(chat=long_chat), raw_codex, author='Coder')
    assert pb.name == 'export-monthly-report'
    assert calls[-1]['provider'] == 'codex' and calls[-1]['model'] == 'gpt-6.3-astra'
    assert calls[-1]['json_mode'] is True

    # 5b. drafts.draft_from_chat with raw CLI harness routes through flagship HeadlessHarnessLLM.
    d_name, d_desc, d_body = await drafts.draft_from_chat(raw_codex, long_chat)
    assert d_name == 'export-monthly-report' and 'Export CSV' in d_body
    assert calls[-1]['provider'] == 'codex' and calls[-1]['model'] == 'gpt-6.3-astra'

    # 5c. skills.teach.draft_from_steps with raw CLI harness routes through flagship HeadlessHarnessLLM.
    steps = [
        {'kind': 'click', 'app': 'chromium', 'window': 'Portal', 'target': "button 'Export CSV'"},
        {'kind': 'key', 'keys': 'enter', 'app': 'chromium'},
    ]
    t_name, _t_desc, t_body = await desktop_teach.draft_from_steps(raw_codex, steps, title='Export report')
    assert t_name == 'export-monthly-report' and 'Export CSV' in t_body
    assert calls[-1]['model'] == 'gpt-6.3-astra'

    # 5d. browser.teach.draft_from_steps with raw CLI harness uses browser prompt & flagship HeadlessHarnessLLM.
    b_steps = [
        {'kind': 'window_opened', 'app': 'portal.example', 'window': 'Reports'},
        {'kind': 'click', 'app': 'portal.example', 'window': 'Reports', 'target': 'button "Export CSV"'},
    ]
    b_name, _b_desc, b_body = await browser_teach.draft_from_steps(raw_codex, b_steps, title='Export report')
    assert b_name == 'export-monthly-report' and 'Export CSV' in b_body
    assert "a tab of the person's browser" in calls[-1]['system']

    # 5e. Under HostProcessMode.DENY, teach gracefully falls back to plain skill instead of failing on raw harness.
    monkeypatch.setattr('cognitrix.tools.utils.signed_in_host_process_mode', lambda: HostProcessMode.DENY)
    fb_name, _fb_desc, fb_body = await browser_teach.draft_from_steps(raw_codex, b_steps, title='Export report')
    assert fb_name == 'export-report' and 'open_app' in fb_body


# =============================================================================
# 6. memory/dream.py & memory/review.py
# =============================================================================

@pytest.mark.asyncio
async def test_memory_dream_and_review_cli_only_flagship(tmp_path, monkeypatch):
    from cognitrix.assistant import setup
    from cognitrix.memory import dream, review, saved
    from cognitrix.sessions.base import Session
    from cognitrix.skills import personal

    await _init_full_db(tmp_path)
    _cli_only_env(monkeypatch, installed=('claude-code',))

    user = await _make_user()
    uid = str(user.id)
    agent = SimpleNamespace(id='a-cli', llm=LLM(provider='claude-code', model='claude-opus-5-6'))

    async def main(_owner):
        return agent

    monkeypatch.setattr(setup, 'main_assistant', main)

    # 6a. dream_llm & review_llm both return flagship HeadlessHarnessLLM (no NoModel failure).
    d_llm, d_aid = await dream.dream_llm(uid)
    assert isinstance(d_llm, side.HeadlessHarnessLLM)
    assert d_llm.tier == 'flagship' and d_llm.model == 'claude-opus-5-6' and d_aid == 'a-cli'

    r_llm, r_aid = await review.review_llm(uid)
    assert isinstance(r_llm, side.HeadlessHarnessLLM)
    assert r_llm.tier == 'flagship' and r_llm.model == 'claude-opus-5-6' and r_aid == 'a-cli'

    # 6b. dream.run_dream end-to-end with fenced JSON from mocked complete_headless.
    row, _ = await saved.add(uid, 'Prefers concise status updates.')
    dream_reply = json.dumps({
        'operations': [{'op': 'tag', 'id': str(row.id), 'kind': 'preference'}],
        'profile': 'Amos prefers concise status updates.',
    })
    cards_reply = json.dumps({'cards': []})

    def _dream_handler(prov, mod, prompt, **kw):
        if 'gather a person' in (kw.get('system') or ''):
            return LLMResponse(chunks=[cards_reply], finish_reason='stop')
        return LLMResponse(chunks=[f'```json\n{dream_reply}\n```'], finish_reason='stop')

    dream_calls = _mock_headless(monkeypatch, _dream_handler)
    monkeypatch.setattr('cognitrix.memory.notion_backup.after_tidy', lambda _u: _noop_async())

    d_run = await dream.run_dream(uid, 'manual')
    assert d_run.status == dream.DONE, d_run.error
    assert (await saved.get_memory(uid, str(row.id))).kind == 'preference'
    assert (await saved.get_profile(uid)).text == 'Amos prefers concise status updates.'
    assert dream_calls[0]['model'] == 'claude-opus-5-6'
    assert dream_calls[0]['json_mode'] is True

    # 6c. review.run_review end-to-end with JSON from mocked complete_headless.
    long_job = [
        {'role': 'user', 'content': 'Pull last month invoices from billing portal and total by client.'},
        {'role': 'assistant', 'content': 'Opening billing portal export.', 'tool_calls': [{'function': {'name': 'browser_open'}}]},
        {'role': 'tool', 'content': 'CSV with 42 rows: client, amount, date ' * 10},
        {'role': 'assistant', 'content': 'Totals by client: Acme 4,200; Globex 1,900. ' * 5},
        {'role': 'user', 'content': 'Always round totals to whole cedis.'},
        {'role': 'assistant', 'content': 'Done, rounded to whole cedis. ' * 5},
    ]
    sess = Session(user_id=uid, agent_id='a-cli', chat=long_job)
    await sess.save()

    review_reply = json.dumps({
        'summary': 'Totalled invoices by client.',
        'completed': True,
        'facts': [{'content': 'Rounds invoice totals to whole cedis.', 'kind': 'preference', 'evidence': 'round totals'}],
        'lessons': [],
        'skill': {
            'update': '',
            'name': 'invoice-client-totals',
            'description': 'Total monthly invoices by client.',
            'body': '## When to use\nMonthly.\n## Steps\n1. Export billing CSV.\n2. Sum by client and round.',
        },
        'knowledge': None,
    })
    review_calls = _mock_headless(
        monkeypatch,
        lambda prov, mod, prompt, **kw: LLMResponse(chunks=[review_reply], finish_reason='stop'),
    )
    monkeypatch.setattr('cognitrix.skills.notion_backup.after_change', lambda *_a: _noop_async())

    r_run = await review.run_review(uid, 'manual', now=datetime.now(UTC) + timedelta(hours=5))
    assert r_run.status == review.DONE, r_run.error
    assert [s.name for s in await personal.skills_of(uid)] == ['invoice-client-totals']
    assert review_calls[0]['model'] == 'claude-opus-5-6'
    assert review_calls[0]['json_mode'] is True


async def _noop_async():
    return None


# =============================================================================
# 7. memory/cards.py
# =============================================================================

@pytest.mark.asyncio
async def test_memory_cards_refresh_cli_only_uses_fast_tier(tmp_path, monkeypatch):
    from cognitrix.assistant import setup
    from cognitrix.memory import cards, saved

    await _init_full_db(tmp_path)
    _cli_only_env(monkeypatch, installed=('opencode',))

    user = await _make_user()
    uid = str(user.id)
    agent = SimpleNamespace(id='a-oc', llm=LLM(provider='opencode', model='anthropic/claude-opus-5-6'))

    async def main(_owner):
        return agent

    monkeypatch.setattr(setup, 'main_assistant', main)

    await saved.add(uid, 'Kofi Mensah runs finance at Acme.', source='user', kind='person')
    await saved.add(uid, 'Kofi prefers calls after 2 PM.', source='user', kind='person')

    reply = json.dumps({
        'cards': [{
            'kind': 'person',
            'name': 'Kofi Mensah',
            'aliases': ['Kofi'],
            'ids': ['m1', 'm2'],
            'summary': 'Runs finance at Acme. Prefers calls after 2 PM.',
        }],
    })
    calls = _mock_headless(
        monkeypatch,
        lambda prov, mod, prompt, **kw: LLMResponse(chunks=[reply], finish_reason='stop'),
    )

    result = await cards.refresh(uid)
    assert result == {'cards': 1}
    stored = await cards.cards_for(uid)
    assert len(stored) == 1 and stored[0].name == 'Kofi Mensah'
    assert len(calls) == 1
    assert calls[0]['provider'] == 'opencode'
    assert calls[0]['model'] == side.HARNESS_FAST_MODELS['opencode'][0]
    assert calls[0]['json_mode'] is True


# =============================================================================
# 8. memory/harness_import.py & memory/importer.py
# =============================================================================

@pytest.mark.asyncio
async def test_harness_import_and_importer_cli_only_and_line_fallback(tmp_path, monkeypatch):
    from cognitrix.agents import access as agent_access
    from cognitrix.memory import harness_import, importer, saved

    await _init_full_db(tmp_path)
    _cli_only_env(monkeypatch, installed=('claude-code',))

    user = await _make_user()
    uid = str(user.id)
    cli_agent = SimpleNamespace(id='a1', name='Assistant', llm=LLM(provider='claude-code', model='claude-opus-5-6'))

    async def fake_visible(_u):
        return [cli_agent]

    monkeypatch.setattr(agent_access, 'visible_agents', fake_visible)

    # 8a. importer._llm resolves CLI harness via fast HeadlessHarnessLLM.
    imp_llm = await importer._llm(uid)
    assert isinstance(imp_llm, side.HeadlessHarnessLLM)
    assert imp_llm.provider == 'claude-code'
    assert imp_llm.model == side.HARNESS_FAST_MODELS['claude-code'][0]
    assert imp_llm.tier == 'fast'

    # 8b. harness_import.reader_llm & reader_view work with HeadlessHarnessLLM (and reject raw harness).
    r_llm = await harness_import.reader_llm(uid)
    assert isinstance(r_llm, side.HeadlessHarnessLLM)
    view = harness_import.reader_view(r_llm)
    assert view is not None
    assert view['provider'] == 'claude-code'
    assert view['provider_label'] == 'Claude Code'
    assert view['model'] == side.HARNESS_FAST_MODELS['claude-code'][0]
    assert view['on_device'] is False
    assert harness_import.reader_view(LLM(provider='claude-code', model='claude-opus-5-6')) is None

    # 8c. harness_import.preview & run end-to-end on CLI-only desktop install.
    home = tmp_path / 'fake_home'
    (home / '.claude').mkdir(parents=True)
    (home / '.claude' / 'CLAUDE.md').write_text('- Runs pytest before every commit.\n', encoding='utf-8')
    monkeypatch.setattr(Path, 'home', classmethod(lambda cls: home))
    for var in ('CLAUDE_CONFIG_DIR', 'CODEX_HOME', 'COPILOT_HOME', 'XDG_CONFIG_HOME'):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv('COGNITRIX_DESKTOP', '1')

    calls = _mock_headless(
        monkeypatch,
        lambda prov, mod, prompt, **kw: LLMResponse(
            chunks=[json.dumps(['Runs pytest before every commit.'])], finish_reason='stop',
        ),
    )

    prev = await harness_import.preview(uid)
    assert prev['reader'] is not None and prev['reader']['provider'] == 'claude-code'
    run_res = await harness_import.run(
        uid,
        [{'computer': 'local', 'paths': ['~/.claude/CLAUDE.md']}],
        use_model=True,
        reader_key=prev['reader']['key'],
    )
    assert run_res['read_by'] == 'model' and run_res['proposed'] == 1
    assert calls[-1]['provider'] == 'claude-code' and calls[-1]['json_mode'] is True

    # 8d. importer.extract_facts routes raw CLI harness via HeadlessHarnessLLM.
    extracted = await importer.extract_facts(LLM(provider='claude-code', model='claude-opus-5-6'), 'I run pytest.')
    assert extracted == ['Runs pytest before every commit.']

    # 8e. importer.import_text succeeds via model on CLI-only install.
    calls_text = _mock_headless(
        monkeypatch,
        lambda prov, mod, prompt, **kw: LLMResponse(
            chunks=[json.dumps(['Prefers dark mode in editors.'])], finish_reason='stop',
        ),
    )
    res_ok = await importer.import_text(uid, 'I prefer dark mode in all my editors.')
    assert res_ok['read_by'] == 'model' and res_ok['proposed'] == 1
    assert len(calls_text) == 1

    # 8f. importer.import_text falls back to split_lines() instead of raising ImportFailed when model fails.
    _mock_headless(
        monkeypatch,
        lambda prov, mod, prompt, **kw: LLMResponse(chunks=[], error='CLI failed: quota exceeded', finish_reason='error'),
    )
    res_fb = await importer.import_text(uid, '- Lives in Accra\n- Uses Linux laptops')
    assert res_fb['read_by'] == 'lines' and res_fb['proposed'] == 2

    # 8g. importer.convert_legacy works on CLI-only install via HeadlessHarnessLLM.
    monkeypatch.setattr(importer, 'legacy_messages', lambda _u: ['I moved to Kumasi recently.'])
    _mock_headless(
        monkeypatch,
        lambda prov, mod, prompt, **kw: LLMResponse(
            chunks=[json.dumps(['Lives in Kumasi.'])], finish_reason='stop',
        ),
    )
    conv = await importer.convert_legacy(uid)
    assert conv['proposed'] == 1 and conv['messages_read'] == 1
    pending = {r.content for r in await saved.pending_memories(uid)}
    assert 'Lives in Kumasi.' in pending
