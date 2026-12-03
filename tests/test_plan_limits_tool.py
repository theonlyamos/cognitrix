"""Check Plan Limits agent tool (tools/plan_limits.py)."""
from datetime import UTC, datetime, timedelta

import pytest

from cognitrix.providers import harness
from cognitrix.tools.plan_limits import check_plan_limits, describe
from cognitrix.usage import harness_limits as hl


@pytest.fixture(autouse=True)
def _workdir(monkeypatch, tmp_path):
    from cognitrix.config import settings

    monkeypatch.setattr(settings, 'workdir', tmp_path)
    monkeypatch.setattr(harness, 'installed', lambda: {'claude-code': '/bin/claude', 'codex': '/bin/codex'})
    monkeypatch.setenv('COGNITRIX_DESKTOP', '1')


async def _run(**kw):
    tool = check_plan_limits
    fn = getattr(tool, 'run', None) or getattr(tool, 'func', None) or tool
    return await fn(**kw)


def _text(out):
    return str(getattr(out, 'text', None) or getattr(out, 'content', None) or out)


def test_describes_each_window_and_a_model_week():
    week = datetime.now(UTC) + timedelta(days=3)
    hl.note('claude-code', [hl.window('five_hour', '5-hour session', 62, None, 300),
                            hl.window('seven_day_fable', 'Weekly · Fable', 100, week, 10080, scope='fable')],
            plan='Max')
    hl.note_hit('claude-code', window_id='seven_day_fable', model='claude-fable-5-2')
    text = describe(hl.snapshot())
    assert 'Claude Code (Max)' in text and '5-hour session: 38% left' in text
    assert 'Weekly · Fable: 0% left' in text and 'OUT OF USAGE' in text
    assert 'Codex' in text
    fable = describe(hl.snapshot(), 'claude-code', 'claude-fable-5-2')
    assert 'A turn on claude-fable-5-2 is blocked until' in fable and 'Codex' not in fable
    assert 'A turn on sonnet can run now.' in describe(hl.snapshot(), 'claude-code', 'sonnet')
    # No model named: no claim about which model is blocked.
    assert 'A turn on' not in describe(hl.snapshot(), 'claude-code')


async def test_the_tool_reads_and_refuses_on_a_shared_server(monkeypatch):
    hl.note('codex', [hl.window('primary', '5-hour session', 23, None, 300)], plan='ChatGPT Pro')
    out = await _run(cli='codex')
    assert '5-hour session: 77% left' in _text(out)
    bad = await _run(cli='nope')
    assert 'Unknown CLI' in _text(bad)
    monkeypatch.delenv('COGNITRIX_DESKTOP')
    assert "don't run on this server" in _text(await _run())


def test_it_is_a_read_only_tool():
    from cognitrix.safety.permissions import READ_ONLY_TOOLS

    assert 'check_plan_limits' in READ_ONLY_TOOLS
