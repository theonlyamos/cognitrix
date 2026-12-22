"""Summarise the latency records in ~/.cognitrix/logs/timing.jsonl (cognitrix/common/timing_log.py).

    python scripts/timing_report.py                  # everything, rotated files included
    python scripts/timing_report.py --since 2d       # last two days (also 12h, 30m)
    python scripts/timing_report.py --since 2026-12-20T00:00 --file path/to/timing.jsonl

Model calls: p50/p90/p95/count of ttft_ms, stream_ms and output tok/s per
provider/model, and the prompt-cache hit rate where token counts exist.
Note: buffered/whole-message calls and tiny (< 50 ms) decode spans use full
``stream_ms`` for ``output_tok_s`` instead of ``stream_ms - ttft_ms``, and
coding-agent CLI outer turns (``cli: true``) include the CLI's own tool
execution wall time inside ``stream_ms`` and ``ttft_ms``.
Computer use: actions per turn, looks per action, p50/p90/p95 of action_ms and
gap_ms (the model's thinking time between actions).
Quick Ask: request count, escalation rate, and p50/p90/p95 of ttft_ms,
elapsed_ms and launch_ms overall and per path (when quick_ask records exist).
"""
from __future__ import annotations

import argparse
import json
import math
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable

DEFAULT_FILE = Path.home() / '.cognitrix' / 'logs' / 'timing.jsonl'
# Minimum (stream_ms - ttft_ms) span in ms treated as a genuine multi-chunk
# decode window; smaller spans (single-chunk responses or teardown jitter)
# fall back to full stream_ms so output_tok_s does not spike.
MIN_DECODE_SPAN_MS = 50.0
_CLI_PROVIDERS = frozenset({'claude-code', 'codex', 'copilot-cli', 'opencode', 'antigravity-cli'})


def parse_since(text: str, now: datetime | None = None) -> datetime:
    now = now or datetime.now(timezone.utc)
    match = re.fullmatch(r'\s*(\d+(?:\.\d+)?)\s*([mhdw])\s*', text or '')
    if match:
        unit = {'m': 'minutes', 'h': 'hours', 'd': 'days', 'w': 'weeks'}[match.group(2)]
        return now - timedelta(**{unit: float(match.group(1))})
    when = datetime.fromisoformat(text.strip().replace('Z', '+00:00'))
    return when if when.tzinfo else when.replace(tzinfo=timezone.utc)


def log_files(path: Path) -> list[Path]:
    """The rotated files (timing.jsonl.5 .. .1) oldest first, then the live one."""
    rotated = []
    for candidate in path.parent.glob(path.name + '.*'):
        suffix = candidate.name[len(path.name) + 1:]
        if suffix.isdigit():
            rotated.append((int(suffix), candidate))
    files = [p for _, p in sorted(rotated, reverse=True)]
    if path.exists():
        files.append(path)
    return files


def _parse_ts(raw: Any) -> datetime | None:
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    try:
        when = datetime.fromisoformat(text.replace('Z', '+00:00'))
    except (ValueError, TypeError):
        return None
    return when if when.tzinfo is not None else when.replace(tzinfo=timezone.utc)


def load(paths: Iterable[Path], since: datetime | None = None) -> list[dict[str, Any]]:
    if since is not None and since.tzinfo is None:
        since = since.replace(tzinfo=timezone.utc)
    records = []
    for path in paths:
        try:
            with path.open('r', encoding='utf-8', errors='replace') as fh:
                for line in fh:
                    try:
                        record = json.loads(line)
                    except ValueError:
                        continue
                    if not isinstance(record, dict) or not record.get('kind'):
                        continue
                    if since is not None:
                        ts = _parse_ts(record.get('ts'))
                        if ts is None:
                            continue
                        try:
                            if ts < since:
                                continue
                        except TypeError:
                            continue
                    records.append(record)
        except OSError:
            continue
    return records


def percentile(values: list[float], q: float) -> float | None:
    """Linear interpolation between closest ranks (numpy's default)."""
    if not values:
        return None
    ordered = sorted(values)
    pos = (len(ordered) - 1) * q
    low = int(pos)
    high = min(low + 1, len(ordered) - 1)
    return ordered[low] + (ordered[high] - ordered[low]) * (pos - low)


def _nums(records: Iterable[dict[str, Any]], key: str, *, non_negative: bool = True) -> list[float]:
    values: list[float] = []
    for r in records:
        raw = r.get(key)
        if isinstance(raw, (int, float)) and not isinstance(raw, bool):
            val = float(raw)
            if math.isfinite(val) and (not non_negative or val >= 0.0):
                values.append(val)
    return values


def _stats(values: list[float]) -> dict[str, Any]:
    return {
        'count': len(values),
        'p50': percentile(values, 0.5),
        'p90': percentile(values, 0.9),
        'p95': percentile(values, 0.95),
    }


def _output_tokens(record: dict[str, Any]) -> float | None:
    """Output token count from a model_call record, or None when absent/non-positive."""
    val = record.get('completion_tokens')
    if val is None:
        val = record.get('output_tokens')
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        fval = float(val)
        if math.isfinite(fval) and fval > 0:
            return fval
    return None


def _is_whole_message(record: dict[str, Any]) -> bool:
    return bool(record.get('whole_message') or record.get('buffered'))


def _is_cli_call(record: dict[str, Any]) -> bool:
    return bool(record.get('cli')) or str(record.get('provider') or '').strip().lower() in _CLI_PROVIDERS


def _gen_duration_s(record: dict[str, Any]) -> float | None:
    """Generation duration in seconds for ``output_tok_s``.

    Uses ``(stream_ms - ttft_ms) / 1000`` for streamed calls when the decode
    span is at least ``MIN_DECODE_SPAN_MS`` (50 ms). For whole-message/buffered
    calls (where ``ttft_ms`` marks arrival of the complete reply right before
    exit) and tiny/single-chunk spans (< 50 ms), falls back to full
    ``stream_ms / 1000`` so teardown time never inflates ``output_tok_s``.
    CLI outer-turn records (``cli: true``) include internal tool wall time in
    ``stream_ms``.
    """
    stream = record.get('stream_ms')
    if not isinstance(stream, (int, float)) or isinstance(stream, bool):
        return None
    stream_f = float(stream)
    if not math.isfinite(stream_f) or stream_f <= 0:
        return None
    if _is_whole_message(record):
        return stream_f / 1000.0
    ttft = record.get('ttft_ms')
    if isinstance(ttft, (int, float)) and not isinstance(ttft, bool):
        ttft_f = float(ttft)
        if math.isfinite(ttft_f) and 0 <= ttft_f < stream_f:
            span = stream_f - ttft_f
            if span >= MIN_DECODE_SPAN_MS:
                return span / 1000.0
    return stream_f / 1000.0


def _output_tok_s(calls: Iterable[dict[str, Any]]) -> list[float]:
    rates: list[float] = []
    for call in calls:
        tokens = _output_tokens(call)
        if tokens is None:
            continue
        duration_s = _gen_duration_s(call)
        if duration_s is not None and duration_s > 0:
            rates.append(tokens / duration_s)
    return rates


def _qa_path(record: dict[str, Any]) -> str:
    raw = record.get('path')
    if raw is None or str(raw).strip() == '':
        raw = record.get('mode')
    text = str(raw or '').strip()
    return text or '-'


_FALSY_STRINGS = frozenset({'', 'false', '0', 'no', 'off', 'none', 'null'})


def _qa_escalated(record: dict[str, Any]) -> bool:
    escalated = record.get('escalated')
    if escalated is not None:
        if isinstance(escalated, bool):
            return escalated
        if isinstance(escalated, str):
            return escalated.strip().lower() not in _FALSY_STRINGS
        return bool(escalated)
    mode = str(record.get('escalation_mode') or '').strip()
    if mode and mode.lower() not in _FALSY_STRINGS:
        return True
    return bool(str(record.get('escalation_reason') or '').strip())


def summarise(records: list[dict[str, Any]]) -> dict[str, Any]:
    by_kind: dict[str, list[dict[str, Any]]] = {}
    for record in records:
        by_kind.setdefault(str(record['kind']), []).append(record)

    models: dict[str, dict[str, Any]] = {}
    calls_by_model: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for call in by_kind.get('model_call', []):
        calls_by_model.setdefault((str(call.get('provider') or '-'), str(call.get('model') or '-')), []).append(call)
    for (provider, model), calls in sorted(calls_by_model.items()):
        with_tokens = [c for c in calls if isinstance(c.get('prompt_tokens'), int) and c['prompt_tokens'] > 0]
        prompt = sum(c['prompt_tokens'] for c in with_tokens)
        cached = sum(int(c.get('cached_tokens') or 0) for c in with_tokens)
        models[f'{provider}/{model}'] = {
            'calls': len(calls),
            'errors': sum(1 for c in calls if c.get('error')),
            'ttft_ms': _stats(_nums(calls, 'ttft_ms')),
            'stream_ms': _stats(_nums(calls, 'stream_ms')),
            'output_tok_s': _stats(_output_tok_s(calls)),
            # Share of prompt tokens read from the cache, over calls that reported tokens.
            'cache_hit_rate': (cached / prompt) if prompt else None,
            'calls_with_cache_hit': sum(1 for c in with_tokens if int(c.get('cached_tokens') or 0) > 0),
            'calls_with_tokens': len(with_tokens),
            'cli_calls': sum(1 for c in calls if _is_cli_call(c)),
            'whole_message_calls': sum(1 for c in calls if _is_whole_message(c)),
        }

    actions = by_kind.get('computer_action', [])
    computer_turns = [t['computer'] for t in by_kind.get('turn', []) if isinstance(t.get('computer'), dict)]
    turn_actions = [float(c.get('actions') or 0) for c in computer_turns]
    total_actions = sum(turn_actions)
    total_looks = sum(float(c.get('looks') or 0) for c in computer_turns)
    routes: dict[str, dict[str, Any]] = {}
    for route in sorted({str(a.get('route') or '-') for a in actions}):
        chosen = [a for a in actions if str(a.get('route') or '-') == route]
        routes[route] = {'action_ms': _stats(_nums(chosen, 'action_ms')), 'gap_ms': _stats(_nums(chosen, 'gap_ms'))}
    computer = {
        'turns': len(computer_turns),
        'actions_per_turn': _stats(turn_actions),
        'looks_per_action': (total_looks / total_actions) if total_actions else None,
        'action_ms': _stats(_nums(actions, 'action_ms')),
        'gap_ms': _stats(_nums(actions, 'gap_ms')),
        'routes': routes,
    }

    summary: dict[str, Any] = {
        'records': len(records),
        'models': models,
        'computer': computer,
        'prompt_lookups_ms': _stats(_nums(by_kind.get('prompt_lookups', []), 'lookups_ms')),
        'turn_s': _stats(_nums(by_kind.get('turn', []), 'turn_s')),
    }

    quick_ask_records = by_kind.get('quick_ask', [])
    if quick_ask_records:
        escalated_count = sum(1 for r in quick_ask_records if _qa_escalated(r))
        by_path_groups: dict[str, list[dict[str, Any]]] = {}
        for r in quick_ask_records:
            by_path_groups.setdefault(_qa_path(r), []).append(r)
        by_path: dict[str, dict[str, Any]] = {}
        for path_name, group in sorted(by_path_groups.items()):
            by_path[path_name] = {
                'count': len(group),
                'ttft_ms': _stats(_nums(group, 'ttft_ms')),
                'elapsed_ms': _stats(_nums(group, 'elapsed_ms')),
                'launch_ms': _stats(_nums(group, 'launch_ms')),
            }
        summary['quick_ask'] = {
            'count': len(quick_ask_records),
            'ttft_ms': _stats(_nums(quick_ask_records, 'ttft_ms')),
            'elapsed_ms': _stats(_nums(quick_ask_records, 'elapsed_ms')),
            'launch_ms': _stats(_nums(quick_ask_records, 'launch_ms')),
            'escalated_count': escalated_count,
            'escalation_rate': escalated_count / len(quick_ask_records),
            'by_path': by_path,
        }

    return summary


def _fmt(value: Any, digits: int = 0) -> str:
    if value is None:
        return '-'
    return f'{value:.{digits}f}'


def _pct(value: float | None) -> str:
    return '-' if value is None else f'{value * 100:.1f}%'


def render(summary: dict[str, Any]) -> str:
    out = [f"{summary['records']} records", '', 'Model calls']
    if not summary['models']:
        out.append('  (none)')
    else:
        out.append(
            f"  {'provider/model':<44} {'calls':>5} {'err':>4}"
            f"  {'ttft p50':>8} {'p90':>7} {'p95':>7} {'n':>4}"
            f"  {'stream p50':>10} {'p90':>7} {'p95':>7}"
            f"  {'tok/s p50':>9} {'p90':>7} {'p95':>7}"
            f"  {'cache hit':>9}"
        )
        for name, row in summary['models'].items():
            ttft, stream = row['ttft_ms'], row['stream_ms']
            tok_s = row.get('output_tok_s') or {'p50': None, 'p90': None, 'p95': None}
            out.append(
                f"  {name:<44} {row['calls']:>5} {row['errors']:>4}"
                f"  {_fmt(ttft['p50']):>8} {_fmt(ttft['p90']):>7} {_fmt(ttft['p95']):>7} {ttft['count']:>4}"
                f"  {_fmt(stream['p50']):>10} {_fmt(stream['p90']):>7} {_fmt(stream['p95']):>7}"
                f"  {_fmt(tok_s['p50'], 1):>9} {_fmt(tok_s['p90'], 1):>7} {_fmt(tok_s['p95'], 1):>7}"
                f"  {_pct(row['cache_hit_rate']):>9}"
            )
        has_cli = any(
            row.get('cli_calls') or name.split('/', 1)[0].lower() in _CLI_PROVIDERS
            for name, row in summary['models'].items()
        )
        has_whole = any(row.get('whole_message_calls') for row in summary['models'].values())
        if has_cli:
            out.append(
                '  Note: coding-agent CLI turns include tool wall time in stream_ms/ttft_ms; '
                'whole-message and <50 ms spans use full stream_ms for tok/s.'
            )
        elif has_whole:
            out.append('  Note: whole-message/buffered calls and <50 ms spans use full stream_ms for tok/s.')
    computer = summary['computer']
    apt, action, gap = computer['actions_per_turn'], computer['action_ms'], computer['gap_ms']
    out += [
        '', 'Computer use',
        f"  turns with actions: {computer['turns']}",
        f"  actions per turn: p50 {_fmt(apt['p50'], 1)}  p90 {_fmt(apt['p90'], 1)}  p95 {_fmt(apt['p95'], 1)}",
        f"  looks per action: {_fmt(computer['looks_per_action'], 2)}",
        f"  action_ms: p50 {_fmt(action['p50'])}  p90 {_fmt(action['p90'])}  p95 {_fmt(action['p95'])}  n {action['count']}",
        f"  gap_ms (model thinking): p50 {_fmt(gap['p50'])}  p90 {_fmt(gap['p90'])}  p95 {_fmt(gap['p95'])}  n {gap['count']}",
    ]
    for route, row in computer['routes'].items():
        out.append(
            f"    {route:<10}"
            f" action_ms p50 {_fmt(row['action_ms']['p50'])} p90 {_fmt(row['action_ms']['p90'])} p95 {_fmt(row['action_ms']['p95'])}"
            f"  gap_ms p50 {_fmt(row['gap_ms']['p50'])} p90 {_fmt(row['gap_ms']['p90'])} p95 {_fmt(row['gap_ms']['p95'])}"
            f"  n {row['action_ms']['count']}"
        )
    lookups, turns = summary['prompt_lookups_ms'], summary['turn_s']
    out += [
        '',
        f"Prompt context lookups: p50 {_fmt(lookups['p50'])} ms  p90 {_fmt(lookups['p90'])} ms"
        f"  p95 {_fmt(lookups['p95'])} ms  n {lookups['count']}",
        f"Turns: p50 {_fmt(turns['p50'], 1)} s  p90 {_fmt(turns['p90'], 1)} s"
        f"  p95 {_fmt(turns['p95'], 1)} s  n {turns['count']}",
    ]
    quick_ask = summary.get('quick_ask')
    if quick_ask and quick_ask.get('count'):
        qa_ttft = quick_ask['ttft_ms']
        qa_elapsed = quick_ask['elapsed_ms']
        qa_launch = quick_ask['launch_ms']
        out += [
            '', 'Quick Ask',
            f"  requests: {quick_ask['count']}  escalated: {quick_ask['escalated_count']} ({_pct(quick_ask['escalation_rate'])})",
            f"  ttft_ms: p50 {_fmt(qa_ttft['p50'])}  p90 {_fmt(qa_ttft['p90'])}  p95 {_fmt(qa_ttft['p95'])}  n {qa_ttft['count']}",
            f"  elapsed_ms: p50 {_fmt(qa_elapsed['p50'])}  p90 {_fmt(qa_elapsed['p90'])}  p95 {_fmt(qa_elapsed['p95'])}  n {qa_elapsed['count']}",
            f"  launch_ms: p50 {_fmt(qa_launch['p50'])}  p90 {_fmt(qa_launch['p90'])}  p95 {_fmt(qa_launch['p95'])}  n {qa_launch['count']}",
        ]
        for path_name, row in (quick_ask.get('by_path') or {}).items():
            line = (
                f"    {path_name:<22}"
                f" n {row['count']:<4}"
                f" ttft_ms p50 {_fmt(row['ttft_ms']['p50'])} p90 {_fmt(row['ttft_ms']['p90'])} p95 {_fmt(row['ttft_ms']['p95'])}"
                f"  elapsed_ms p50 {_fmt(row['elapsed_ms']['p50'])} p90 {_fmt(row['elapsed_ms']['p90'])} p95 {_fmt(row['elapsed_ms']['p95'])}"
            )
            if row['launch_ms']['count']:
                line += (
                    f"  launch_ms p50 {_fmt(row['launch_ms']['p50'])}"
                    f" p90 {_fmt(row['launch_ms']['p90'])} p95 {_fmt(row['launch_ms']['p95'])}"
                )
            out.append(line)
    return '\n'.join(out)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--file', type=Path, default=DEFAULT_FILE, help='the live timing.jsonl (rotated files next to it are read too)')
    parser.add_argument('--since', help='ISO time (UTC if no offset) or a span back from now: 30m, 12h, 2d, 1w')
    parser.add_argument('--json', action='store_true', help='print the summary as JSON')
    args = parser.parse_args(argv)
    since = parse_since(args.since) if args.since else None
    summary = summarise(load(log_files(args.file), since))
    print(json.dumps(summary, indent=2) if args.json else render(summary))
    return 0


if __name__ == '__main__':
    sys.exit(main())
