"""scripts/timing_report.py over a fixture timing.jsonl and its rotated files."""
import importlib.util
import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / 'scripts' / 'timing_report.py'


@pytest.fixture(scope='module')
def report():
    spec = importlib.util.spec_from_file_location('timing_report_for_test', SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _write(path, records, extra=''):
    path.write_text(''.join(json.dumps(r) + '\n' for r in records) + extra, encoding='utf-8')


def _call(ts, ttft, stream, prompt=None, cached=None, model='gpt-x', error=False):
    return {'ts': ts, 'kind': 'model_call', 'session': 's', 'agent': 'a', 'provider': 'openai', 'model': model,
            'open_ms': 50, 'first_event_ms': 60, 'ttft_ms': ttft, 'stream_ms': stream, 'service_tier': None,
            'error': error, 'prompt_tokens': prompt, 'cached_tokens': cached, 'cache_write_tokens': None}


def _action(ts, action_ms, gap_ms, tool='click_element', route='sandbox'):
    return {'ts': ts, 'kind': 'computer_action', 'session': 's', 'agent': 'a', 'tool': tool, 'route': route,
            'action_ms': action_ms, 'gap_ms': gap_ms, 'n': 1, 'looks': 0, 'error': None}


@pytest.fixture
def log_file(tmp_path):
    live = tmp_path / 'timing.jsonl'
    # Oldest records sit in the highest-numbered rotated file.
    _write(tmp_path / 'timing.jsonl.2', [_call('2026-12-18T10:00:00.000+00:00', 9000, 20000, 1000, 0)])
    _write(tmp_path / 'timing.jsonl.1', [
        _call('2026-12-19T10:00:00.000+00:00', 100, 1000, 1000, 500),
        _call('2026-12-19T10:00:01.000+00:00', 200, 2000, 1000, 1000),
    ])
    _write(live, [
        _call('2026-12-20T10:00:00.000+00:00', 300, 3000),
        _call('2026-12-20T10:00:01.000+00:00', None, 500, error=True),
        _call('2026-12-20T10:00:02.000+00:00', 400, 4000, 2000, 0, model='gpt-y'),
        _action('2026-12-20T10:00:03.000+00:00', 100, None, tool='look_at_window'),
        _action('2026-12-20T10:00:04.000+00:00', 200, 1000),
        _action('2026-12-20T10:00:05.000+00:00', 300, 3000, route='paired_pc'),
        {'ts': '2026-12-20T10:00:06.000+00:00', 'kind': 'turn', 'session': 's', 'agent': 'a', 'turn_s': 12.0,
         'tool_rounds': 3, 'computer': {'actions': 3, 'looks': 1, 'action_s': 0.6, 'gap_s': 4.0}},
        {'ts': '2026-12-20T10:00:07.000+00:00', 'kind': 'turn', 'session': 's', 'agent': 'a', 'turn_s': 2.0,
         'tool_rounds': 0, 'computer': None},
        {'ts': '2026-12-20T10:00:00.500+00:00', 'kind': 'prompt_lookups', 'session': 's', 'agent': 'a',
         'lookups_ms': 40.0, 'memories': True, 'awareness': True},
    ], extra='not json\n{"no": "kind"}\n')
    (tmp_path / 'timing.jsonl.bak').write_text(json.dumps(_call('2026-12-20T00:00:00+00:00', 1, 1)) + '\n')
    return live


def test_rotated_files_are_read_oldest_first(report, log_file):
    names = [p.name for p in report.log_files(log_file)]
    assert names == ['timing.jsonl.2', 'timing.jsonl.1', 'timing.jsonl']


def test_summary_over_all_files(report, log_file):
    summary = report.summarise(report.load(report.log_files(log_file)))
    gpt_x = summary['models']['openai/gpt-x']
    assert gpt_x['calls'] == 5 and gpt_x['errors'] == 1
    assert gpt_x['ttft_ms'] == {'count': 4, 'p50': 250.0, 'p90': pytest.approx(6390.0)}
    assert gpt_x['stream_ms']['count'] == 5 and gpt_x['stream_ms']['p50'] == 2000.0
    # 1500 of 3000 prompt tokens cached, over the three calls that reported tokens.
    assert gpt_x['cache_hit_rate'] == 0.5
    assert gpt_x['calls_with_tokens'] == 3 and gpt_x['calls_with_cache_hit'] == 2
    assert summary['models']['openai/gpt-y']['cache_hit_rate'] == 0.0

    computer = summary['computer']
    assert computer['turns'] == 1 and computer['actions_per_turn']['p50'] == 3.0
    assert computer['looks_per_action'] == pytest.approx(1 / 3)
    assert computer['action_ms'] == {'count': 3, 'p50': 200.0, 'p90': 280.0}
    assert computer['gap_ms'] == {'count': 2, 'p50': 2000.0, 'p90': 2800.0}
    assert set(computer['routes']) == {'sandbox', 'paired_pc'}
    assert summary['prompt_lookups_ms']['p50'] == 40.0
    assert summary['turn_s']['count'] == 2


def test_since_filters_by_time(report, log_file):
    since = report.parse_since('2026-12-20T00:00')
    summary = report.summarise(report.load(report.log_files(log_file), since))
    assert summary['models']['openai/gpt-x']['calls'] == 2
    now = datetime(2026, 12, 20, 12, tzinfo=timezone.utc)
    assert report.parse_since('2d', now) == datetime(2026, 12, 18, 12, tzinfo=timezone.utc)
    assert report.parse_since('90m', now) == datetime(2026, 12, 20, 10, 30, tzinfo=timezone.utc)


def test_main_prints_the_report(report, log_file, capsys):
    assert report.main(['--file', str(log_file), '--since', '2026-12-19T00:00:00Z']) == 0
    out = capsys.readouterr().out
    assert 'openai/gpt-x' in out and 'openai/gpt-y' in out
    assert 'gap_ms (model thinking): p50 2000' in out
    assert 'looks per action: 0.33' in out


def test_main_on_a_missing_file(report, tmp_path, capsys):
    assert report.main(['--file', str(tmp_path / 'none.jsonl'), '--json']) == 0
    assert json.loads(capsys.readouterr().out)['records'] == 0
