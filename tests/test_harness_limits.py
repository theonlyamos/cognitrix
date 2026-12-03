"""Plan limits of the coding agent CLIs (usage/harness_limits.py)."""
import json
from datetime import UTC, datetime, timedelta

import pytest

from cognitrix.providers import harness
from cognitrix.usage import harness_limits as hl


@pytest.fixture(autouse=True)
def _workdir(monkeypatch, tmp_path):
    from cognitrix.config import settings

    monkeypatch.setattr(settings, 'workdir', tmp_path)
    monkeypatch.setattr(harness, 'installed', lambda: {'claude-code': '/bin/claude', 'codex': '/bin/codex'})
    yield


def _by_id(rows):
    return {w['id']: w for w in rows}


def test_claude_get_usage_with_fable_weekly_limit():
    rows, scoped = hl.claude_usage({
        'rate_limits_available': True,
        'rate_limits': {
            'five_hour': {'utilization': 62, 'resets_at': '2026-12-03T15:40:00Z'},
            'seven_day': {'utilization': 41.2, 'resets_at': '2026-12-07T09:00:00Z'},
            'model_scoped': [{'display_name': 'Fable', 'utilization': 84, 'resets_at': '2026-12-07T09:00:00Z'}],
        },
    })
    got = _by_id(rows)
    assert scoped == 'Fable'
    assert got['five_hour']['used'] == 62 and got['five_hour']['kind'] == 'session'
    assert got['seven_day']['label'] == 'Weekly' and got['seven_day']['minutes'] == 7 * 24 * 60
    assert got['seven_day_fable']['label'] == 'Weekly · Fable' and got['seven_day_fable']['used'] == 84
    assert got['five_hour']['resets_at'] == '2026-12-03T15:40:00Z'


def test_claude_stream_event_is_zero_to_one_and_rejection_fills_the_window():
    rows, rejected = hl.claude_event({'rateLimitType': 'five_hour', 'utilization': 0.5, 'resetsAt': 1764776400,
                                      'status': 'allowed_warning'})
    assert not rejected and rows[0]['used'] == 50 and rows[0]['resets_at']
    rows, rejected = hl.claude_event({'rateLimitType': 'seven_day_overage_included', 'status': 'rejected',
                                      'resetsAt': 1764776400})
    assert rejected and rows[0]['id'] == 'seven_day_fable' and rows[0]['used'] == 100
    # "allowed" without a number says nothing.
    assert hl.claude_event({'rateLimitType': 'five_hour', 'status': 'allowed'}) == ([], False)


def test_parse_line_reads_rate_limit_events_even_inside_another_line():
    line = json.dumps({'type': 'rate_limit_event', 'rate_limit_info': {
        'rateLimitType': 'seven_day', 'utilization': 0.9, 'status': 'allowed_warning'}})
    events = harness.parse_line('claude-code', line)
    assert events[0].limits[0]['id'] == 'seven_day' and events[0].limits[0]['used'] == 90
    broken = '{"type":"stream_event","event":{"type":"content' + line + '_block_delta"'
    events = harness.parse_line('claude-code', broken)
    assert events and events[0].limits[0]['used'] == 90


def test_codex_windows_from_app_server_and_session_logs():
    rows = hl.codex_windows({'limitId': 'codex', 'planType': 'pro',
                             'primary': {'usedPercent': 18, 'windowDurationMins': 300, 'resetsAt': 1764774300},
                             'secondary': {'usedPercent': 83, 'windowDurationMins': 10080, 'resetsAt': 1765000000}})
    assert [(w['id'], w['label'], w['used']) for w in rows] == [('primary', '5-hour session', 18),
                                                                ('secondary', 'Weekly', 83)]
    assert hl.codex_plan({'planType': 'pro'}) == 'ChatGPT Pro'
    # Free plans count by the month; a model's own limit is left out.
    assert hl.codex_windows({'planType': 'free', 'primary': {'usedPercent': 5}})[0]['label'] == 'Monthly'
    assert hl.codex_windows({'limitId': 'gpt-6.2-sol-mini', 'primary': {'usedPercent': 5}}) == []
    snake = hl.codex_windows({'primary': {'used_percent': 10, 'window_minutes': 300, 'resets_in_seconds': 600}})
    assert snake[0]['used'] == 10 and snake[0]['resets_at']


def test_antigravity_groups_are_metered_apart():
    out = json.dumps({'status': 'SUCCESS', 'command': {'name': 'usage', 'data': {'groups': [
        {'name': 'Gemini models', 'buckets': [{'id': 'g5', 'window': '5h', 'remaining_fraction': 0.7,
                                               'reset_time': '2026-12-03T16:10:00Z'}]},
        {'name': 'Claude and GPT', 'buckets': [{'id': 'c5', 'window': '5h', 'remaining_fraction': 0.04}]},
    ]}}})
    rows = hl.antigravity_windows(out)
    assert [(w['label'], round(w['used'])) for w in rows] == [('Gemini models · 5-hour', 30),
                                                              ('Claude and GPT · 5-hour', 96)]


def test_snapshot_merges_readings_and_a_hit_until_reset():
    later = datetime.now(UTC) + timedelta(hours=2)
    hl.note('claude-code', [hl.window('five_hour', '5-hour session', 40, later, 300)], plan='Max', source='probe')
    hl.note('claude-code', [hl.window('seven_day', 'Weekly', 10, later + timedelta(days=3), 10080)])
    snap = {c['key']: c for c in hl.snapshot()['clis']}
    claude = snap['claude-code']
    assert claude['plan'] == 'Max' and claude['reports_limits']
    assert [w['id'] for w in claude['windows']] == ['five_hour', 'seven_day']
    assert snap['codex']['windows'] == [] and snap['codex']['installed']

    hit = hl.note_hit('claude-code', window_id='five_hour', message="You've hit your limit")
    assert hit['resets_at'] == hl.iso(later.replace(microsecond=later.microsecond))
    claude = {c['key']: c for c in hl.snapshot()['clis']}['claude-code']
    assert claude['hit']['window'] == 'five_hour'
    assert claude['windows'][0]['used'] == 100
    # A reading with room again clears it.
    hl.note('claude-code', [hl.window('five_hour', '5-hour session', 3, later, 300)])
    assert {c['key']: c for c in hl.snapshot()['clis']}['claude-code']['hit'] is None


def test_windows_past_their_reset_show_as_fresh():
    past = datetime.now(UTC) - timedelta(minutes=1)
    hl.note('codex', [hl.window('primary', '5-hour session', 95, past, 300)])
    row = {c['key']: c for c in hl.snapshot()['clis']}['codex']['windows'][0]
    assert row['used'] == 0 and row['stale']


@pytest.mark.parametrize('text,expect', [
    ('Claude AI usage limit reached|1764776400', datetime.fromtimestamp(1764776400, UTC)),
    ("You've hit your usage limit. Try again in 2h 10m.", 'in'),
])
def test_reset_time_from_limit_messages(text, expect):
    now = datetime(2026, 12, 3, 13, 0, tzinfo=UTC)
    got = hl.reset_from_text(text, now)
    assert hl.limit_hit(text)
    if expect == 'in':
        assert got == now + timedelta(hours=2, minutes=10)
    else:
        assert got == expect


def test_clock_reset_is_the_next_one():
    now = datetime.now(UTC)
    got = hl.reset_from_text("You've hit your limit · resets 3pm")
    assert got is not None and now < got <= now + timedelta(days=1)
    assert not hl.limit_hit('the build failed: missing import')


def test_api_model_for_each_cli():
    assert hl.api_model_for('claude-code', 'fable') == ('anthropic', 'claude-fable-5-2')
    assert hl.api_model_for('codex', 'gpt-6.2-sol') == ('openai', 'gpt-6.2-sol')
    assert hl.api_model_for('antigravity-cli', 'gemini-4-carbon-high') == ('google', 'gemini-4-carbon')
    assert hl.api_model_for('opencode', 'anthropic/claude-sonnet-5-5') == ('anthropic', 'claude-sonnet-5-5')
    assert hl.api_model_for('opencode', 'github-copilot/gpt-5.5') == ('', '')


def test_fallbacks_offer_other_plans_and_the_api(monkeypatch):
    from cognitrix.api.routes import onboarding

    monkeypatch.setattr(onboarding, '_provider_options', lambda: [
        {'id': 'anthropic', 'has_key': True, 'default_model': 'claude-sonnet-5-5'},
        {'id': 'chatgpt', 'has_key': True, 'default_model': 'gpt-6.2-sol'},
        {'id': 'claude-code', 'installed': True, 'harness': True},
        {'id': 'codex', 'installed': True, 'harness': True},
        {'id': 'gemini-cli', 'installed': False, 'harness': True},
    ])
    hl.note('codex', [hl.window('secondary', 'Weekly', 83, datetime.now(UTC) + timedelta(days=2), 10080)],
            plan='ChatGPT Pro')
    got = hl.fallbacks('claude-code', 'claude-fable-5-2')
    assert [(p['provider'], p['left']) for p in got['plans']] == [('codex', 17), ('chatgpt', None)]
    assert got['plans'][0]['plan'] == 'ChatGPT Pro'
    assert got['api'] == [{'provider': 'anthropic', 'model': 'claude-fable-5-2'}]
    # A plan that's out too is not offered.
    hl.note_hit('codex', message='usage limit')
    assert [p['provider'] for p in hl.fallbacks('claude-code', '')['plans']] == ['chatgpt']


def test_waiting_messages_come_due():
    now = datetime.now(UTC)
    hl.add_waiting(user_key='u1', session_id='s1', agent_id='a1', text='go', at=now - timedelta(seconds=1))
    hl.add_waiting(user_key='u1', session_id='s2', agent_id='a1', text='later', at=now + timedelta(hours=1))
    assert [w['session_id'] for w in hl.waiting_for('u1')] == ['s1', 's2']
    assert 'user_key' not in hl.waiting_for('u1')[0]
    due = hl._due(now)
    assert [w['text'] for w in due] == ['go']
    later = hl.waiting_for('u1')[0]
    assert not hl.cancel_waiting('someone-else', later['id'])
    assert hl.cancel_waiting('u1', later['id']) and hl.waiting_for('u1') == []


def test_out_of_usage_message_names_the_reset(monkeypatch):
    later = datetime.now(UTC) + timedelta(hours=1)
    event = harness.Event(limits=[hl.window('five_hour', '5-hour session', 100, later, 300)], limit_out=True)
    msg = harness._out_of_usage('claude-code', 'Claude Code', "You've hit your limit", event)
    assert msg.startswith('Claude Code is out of usage until ')
    claude = {c['key']: c for c in hl.snapshot()['clis']}['claude-code']
    assert claude['hit']['window'] == 'five_hour'


# --- the API ---------------------------------------------------------------------

@pytest.fixture
async def db(tmp_path, monkeypatch):
    from odbms import DBMS

    from cognitrix.config import _ensure_schema, _patch_odbms_sqlite

    db_file = str(tmp_path / 'limits.db')
    if hasattr(DBMS, 'initialize_async'):
        await DBMS.initialize_async('sqlite', database=db_file)
    else:
        DBMS.initialize('sqlite', database=db_file)
    _patch_odbms_sqlite()
    await _ensure_schema()
    yield tmp_path


async def _owner_and_chat(provider='claude-code', email='a@example.com'):
    from cognitrix.agents import Agent
    from cognitrix.common.security import AuthContext
    from cognitrix.models import User
    from cognitrix.providers import LLM
    from cognitrix.session_ownership import claim_new
    from cognitrix.sessions.base import Session

    await User(name='A', email=email, password='x' * 20).save()
    user = await User.find_one({'email': email})
    agent = Agent(name='Builder', system_prompt='Build.', owner_id=str(user.id),
                  llm=LLM(provider=provider, model='claude-fable-5-2'))
    await agent.save()
    session = Session(agent_id=agent.id, user_id=str(user.id), chat=[])
    await session.save()
    await claim_new(str(session.id), str(user.id), str(agent.id))
    return AuthContext(user=user), agent, session


async def test_hold_a_message_until_the_reset(db):
    from fastapi import HTTPException

    from cognitrix.api.routes import usage as routes

    ctx, agent, session = await _owner_and_chat()
    # No reset known yet: the person has to pick a time.
    with pytest.raises(HTTPException):
        await routes.hold_message(routes.HoldBody(session_id=str(session.id), text='go on'), ctx)
    reset = datetime.now(UTC) + timedelta(hours=2)
    hl.note('claude-code', [hl.window('five_hour', '5-hour session', 100, reset, 300)])
    hl.note_hit('claude-code', window_id='five_hour')
    item = await routes.hold_message(routes.HoldBody(session_id=str(session.id), text='go on'), ctx)
    assert hl.parse_time(item['at']) == (reset + timedelta(minutes=1)).replace(microsecond=reset.microsecond)
    listed = await routes.list_held(str(session.id), ctx)
    assert [w['text'] for w in listed['waiting']] == ['go on']
    assert (await routes.cancel_held(item['id'], ctx)) == {'ok': True}


async def test_someone_elses_chat_cannot_be_held(db):
    from fastapi import HTTPException

    from cognitrix.api.routes import usage as routes

    _ctx, _agent, session = await _owner_and_chat()
    other, _a, _s = await _owner_and_chat(email='b@example.com')
    with pytest.raises(HTTPException):
        await routes.hold_message(routes.HoldBody(session_id=str(session.id), text='x',
                                                  at=hl.iso(datetime.now(UTC) + timedelta(hours=1))), other)


async def test_limits_route_lists_the_clis(db):
    from cognitrix.api.routes import usage as routes

    ctx, _agent, _session = await _owner_and_chat()
    hl.note('claude-code', [hl.window('five_hour', '5-hour session', 30, None, 300)], plan='Max')
    got = await routes.get_harness_limits(False, False, ctx)
    assert {c['key'] for c in got['clis']} == {'claude-code', 'codex'}


async def test_a_held_message_goes_out_as_a_chat_turn(db, monkeypatch):
    from cognitrix.sessions import agent_chats

    ctx, agent, session = await _owner_and_chat()
    sent = []
    monkeypatch.setattr(agent_chats, 'run_in_background', lambda user, a, s, text, **kw: sent.append((a.id, s.id, text)))
    await hl._send({'user_key': str(ctx.user.id), 'session_id': str(session.id), 'agent_id': str(agent.id),
                    'text': 'carry on'})
    assert sent == [(agent.id, session.id, 'carry on')]
    # Not the owner: nothing goes out.
    sent.clear()
    await hl._send({'user_key': 'someone-else', 'session_id': str(session.id), 'agent_id': str(agent.id), 'text': 'x'})
    assert sent == []


def test_a_hit_waits_for_every_full_window():
    soon = datetime.now(UTC) + timedelta(hours=1)
    later = datetime.now(UTC) + timedelta(hours=20)
    hl.note('claude-code', [hl.window('five_hour', '5-hour session', 100, soon, 300),
                            hl.window('seven_day', 'Weekly', 100, later, 10080)])
    hit = hl.note_hit('claude-code')
    assert hl.parse_time(hit['resets_at']) == later.replace(microsecond=later.microsecond)
    # A hit on the session window alone still waits for the full weekly one.
    hl.note_hit('claude-code', window_id='five_hour')
    assert hl.back_at('claude-code') == hl.parse_time(hl.iso(later))


async def test_a_held_message_keeps_the_chats_picked_model(db, monkeypatch):
    from cognitrix.api.routes import usage as routes
    from cognitrix.providers import base
    from cognitrix.sessions import agent_chats

    ctx, agent, session = await _owner_and_chat()
    reset = datetime.now(UTC) + timedelta(hours=3)
    hl.note('codex', [hl.window('primary', '5-hour session', 100, reset, 300)])
    hl.note_hit('codex', window_id='primary')
    # The chat moved to Codex; Claude Code has no hit, so its reset can't be used.
    item = await routes.hold_message(routes.HoldBody(session_id=str(session.id), text='go on',
                                                     provider='codex', model='gpt-6.2-sol'), ctx)
    assert hl.parse_time(item['at']) == hl.parse_time(hl.iso(reset + timedelta(minutes=1)))
    stored = hl._load()['waiting'][-1]
    assert (stored['provider'], stored['model']) == ('codex', 'gpt-6.2-sol')

    seen = []

    def fake_run(user, a, s, text, setup=None, **kw):
        setup()
        override = base.turn_llm_override.get()
        seen.append((override[0] == a.llm.id, override[1].provider, override[1].model))
        base.turn_llm_override.set(None)

    monkeypatch.setattr(agent_chats, 'run_in_background', fake_run)
    await hl._send(stored)
    assert seen == [(True, 'codex', 'gpt-6.2-sol')]
