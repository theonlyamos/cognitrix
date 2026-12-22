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


def _call(ts, ttft, stream, prompt=None, cached=None, completion=None, model='gpt-x', error=False):
    rec = {'ts': ts, 'kind': 'model_call', 'session': 's', 'agent': 'a', 'provider': 'openai', 'model': model,
           'open_ms': 50, 'first_event_ms': 60, 'ttft_ms': ttft, 'stream_ms': stream, 'service_tier': None,
           'error': error, 'prompt_tokens': prompt, 'cached_tokens': cached, 'cache_write_tokens': None}
    if completion is not None:
        rec['completion_tokens'] = completion
    return rec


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
    assert gpt_x['ttft_ms'] == {
        'count': 4, 'p50': 250.0, 'p90': pytest.approx(6390.0), 'p95': pytest.approx(7695.0),
    }
    assert gpt_x['stream_ms'] == {
        'count': 5, 'p50': 2000.0, 'p90': pytest.approx(13200.0), 'p95': pytest.approx(16600.0),
    }
    # Backward-compatible when records lack completion_tokens.
    assert gpt_x['output_tok_s'] == {'count': 0, 'p50': None, 'p90': None, 'p95': None}
    # 1500 of 3000 prompt tokens cached, over the three calls that reported tokens.
    assert gpt_x['cache_hit_rate'] == 0.5
    assert gpt_x['calls_with_tokens'] == 3 and gpt_x['calls_with_cache_hit'] == 2
    assert summary['models']['openai/gpt-y']['cache_hit_rate'] == 0.0

    computer = summary['computer']
    assert computer['turns'] == 1 and computer['actions_per_turn']['p50'] == 3.0
    assert computer['actions_per_turn']['p95'] == 3.0
    assert computer['looks_per_action'] == pytest.approx(1 / 3)
    assert computer['action_ms'] == {'count': 3, 'p50': 200.0, 'p90': 280.0, 'p95': pytest.approx(290.0)}
    assert computer['gap_ms'] == {'count': 2, 'p50': 2000.0, 'p90': 2800.0, 'p95': pytest.approx(2900.0)}
    assert set(computer['routes']) == {'sandbox', 'paired_pc'}
    assert computer['routes']['sandbox']['action_ms']['p95'] == pytest.approx(195.0)
    assert summary['prompt_lookups_ms'] == {'count': 1, 'p50': 40.0, 'p90': 40.0, 'p95': 40.0}
    assert summary['turn_s'] == {'count': 2, 'p50': 7.0, 'p90': pytest.approx(11.0), 'p95': pytest.approx(11.5)}


def test_output_tok_s_with_and_without_tokens(report):
    records = [
        # (stream - ttft)/1000 = 2.0s -> 50 tok/s
        _call('2026-12-20T10:00:00+00:00', 200, 2200, prompt=100, completion=100, model='m1'),
        # (stream - ttft)/1000 = 1.0s -> 100 tok/s
        _call('2026-12-20T10:00:01+00:00', 500, 1500, prompt=100, completion=100, model='m1'),
        # ttft is None -> stream/1000 = 2.0s -> 25 tok/s
        _call('2026-12-20T10:00:02+00:00', None, 2000, prompt=100, completion=50, model='m1'),
        # ttft == stream -> fallback stream/1000 = 1.0s -> 40 tok/s (using output_tokens alias)
        {**_call('2026-12-20T10:00:03+00:00', 1000, 1000, prompt=100, model='m1'), 'output_tokens': 40},
        # Missing completion_tokens, zero completion_tokens, zero stream_ms -> ignored cleanly
        _call('2026-12-20T10:00:04+00:00', 100, 1000, prompt=100, model='m1'),
        _call('2026-12-20T10:00:05+00:00', 100, 1000, prompt=100, completion=0, model='m1'),
        _call('2026-12-20T10:00:06+00:00', None, 0, prompt=100, completion=50, model='m1'),
        # Model with only legacy records (no completion_tokens)
        _call('2026-12-20T10:00:07+00:00', 100, 1000, prompt=100, model='legacy'),
    ]
    summary = report.summarise(records)
    # Sorted rates for m1: [25.0, 40.0, 50.0, 100.0]
    m1_tok = summary['models']['openai/m1']['output_tok_s']
    assert m1_tok == {
        'count': 4,
        'p50': pytest.approx(45.0),
        'p90': pytest.approx(85.0),
        'p95': pytest.approx(92.5),
    }
    assert summary['models']['openai/legacy']['output_tok_s'] == {
        'count': 0, 'p50': None, 'p90': None, 'p95': None,
    }
    rendered = report.render(summary)
    assert 'tok/s p50' in rendered
    assert '45.0' in rendered and '85.0' in rendered and '92.5' in rendered
    legacy_line = next(line for line in rendered.splitlines() if 'openai/legacy' in line)
    assert ' - ' in legacy_line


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
    assert 'p95' in out and 'tok/s p50' in out
    assert 'gap_ms (model thinking): p50 2000  p90 2800  p95 2900' in out
    assert 'action_ms: p50 200  p90 280  p95 290' in out
    assert 'Prompt context lookups: p50 40 ms  p90 40 ms  p95 40 ms' in out
    assert 'Turns: p50 7.0 s  p90 11.0 s  p95 11.5 s' in out
    assert 'looks per action: 0.33' in out


def test_main_on_a_missing_file(report, tmp_path, capsys):
    assert report.main(['--file', str(tmp_path / 'none.jsonl'), '--json']) == 0
    assert json.loads(capsys.readouterr().out)['records'] == 0


def test_whole_message_and_tiny_decode_spans_fall_back_to_stream_ms(report):
    records = [
        # Whole-message CLI call: even with 200 ms teardown (>= 50 ms), must use full stream_ms (5.0 s -> 100 tok/s).
        {**_call('2026-12-20T10:00:00+00:00', 4800, 5000, prompt=100, completion=500, model='gpt-6.2-sol'),
         'provider': 'codex', 'cli': True, 'whole_message': True},
        # Legacy/alternate buffered flag: 5 ms teardown -> full stream_ms (2.0 s -> 50 tok/s).
        {**_call('2026-12-20T10:00:01+00:00', 1995, 2000, prompt=100, completion=100, model='gpt-6.2-sol'),
         'provider': 'codex', 'buffered': True},
        # Single-chunk API response (1 ms decode span < 50 ms, no whole_message flag): full stream_ms (2.0 s -> 100 tok/s).
        _call('2026-12-20T10:00:02+00:00', 1999, 2000, prompt=100, completion=200, model='single-chunk'),
        # 49 ms span (< 50 ms): still falls back to full stream_ms (1.0 s -> 80 tok/s).
        _call('2026-12-20T10:00:03+00:00', 951, 1000, prompt=100, completion=80, model='single-chunk'),
        # Exact 50 ms boundary (not whole_message): uses decode span 0.05 s -> 1000 tok/s.
        _call('2026-12-20T10:00:04+00:00', 1950, 2000, prompt=100, completion=50, model='boundary'),
    ]
    summary = report.summarise(records)

    codex = summary['models']['codex/gpt-6.2-sol']
    assert codex['output_tok_s']['count'] == 2
    assert codex['output_tok_s']['p50'] == pytest.approx(75.0)
    assert codex['output_tok_s']['p95'] == pytest.approx(97.5)
    assert codex['cli_calls'] == 2
    assert codex['whole_message_calls'] == 2

    single = summary['models']['openai/single-chunk']
    assert single['output_tok_s']['count'] == 2
    assert single['output_tok_s']['p50'] == pytest.approx(90.0)
    assert single['output_tok_s']['p95'] == pytest.approx(99.0)
    assert single['cli_calls'] == 0
    assert single['whole_message_calls'] == 0

    boundary = summary['models']['openai/boundary']
    assert boundary['output_tok_s']['p50'] == pytest.approx(1000.0)

    rendered = report.render(summary)
    assert 'coding-agent CLI turns include tool wall time' in rendered


def test_render_notes_whole_message_without_cli_and_omits_note_for_plain_api(report):
    plain = report.summarise([
        _call('2026-12-20T10:00:00+00:00', 200, 1200, prompt=100, completion=50, model='m1'),
    ])
    assert 'Note:' not in report.render(plain)

    buffered_api = report.summarise([
        {**_call('2026-12-20T10:00:00+00:00', 1100, 1200, prompt=100, completion=60, model='m1'),
         'whole_message': True},
    ])
    assert 'whole-message/buffered calls' in report.render(buffered_api)
