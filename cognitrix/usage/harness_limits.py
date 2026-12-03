"""Plan limits of the coding agent CLIs (Claude Code, Codex, Antigravity...).

The CLIs run on the person's own plan (Claude Max, ChatGPT Pro, Google AI).
Those plans have windows: a 5-hour session, a week, sometimes a week for one
model (Claude Code's Fable). This module keeps, for each CLI on this
computer, how much of each window is used and when it resets, so the chat box
gauge, the Usage page and the Dashboard can show it.

Where the numbers come from, always the CLI itself (never the vendor's servers
with the CLI's sign-in, which their terms don't allow; see providers/harness.py):

* Claude Code: the ``rate_limit_event`` lines in a turn's stream-json output,
  and a ``get_usage`` control request (no model call) for a fresh reading.
* Codex: ``account/rateLimits/read`` on ``codex app-server`` (no model call),
  and ``account/rateLimits/updated`` during app-server turns.
* Antigravity CLI: ``agy usage --json``.
* Gemini CLI, Copilot CLI, OpenCode: no limit reading; only a turn that
  fails because the quota ran out (``limit_hit``) is noted.

A turn that fails because a limit ran out is remembered as ``hit`` with the
reset time, which the chat's out-of-usage card reads.

Messages the person asked to send once a limit resets are kept here too
(``waiting``), and sent by ``waiting_loop`` (started with the engine).
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import tempfile
import threading
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

logger = logging.getLogger('cognitrix.log')

PROBED = ('claude-code', 'codex', 'antigravity-cli')
"""CLIs we can ask for their limits."""
PROBE_TIMEOUT = 25
REFRESH_EVERY = 60
"""Seconds before the same CLI is asked again (a refresh asked for sooner reuses the last reading)."""
HIT_KEEP = 7 * 24 * 3600

_lock = threading.Lock()
_probing: dict[str, asyncio.Task] = {}


# --- the stored readings -----------------------------------------------------------

def _file() -> Path:
    from cognitrix.config import settings

    return Path(settings.workdir) / 'harness_limits.json'


def _load() -> dict[str, Any]:
    try:
        data = json.loads(_file().read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _save(data: dict[str, Any]) -> None:
    path = _file()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix='.harness_limits.', suffix='.tmp')
    with os.fdopen(fd, 'w', encoding='utf-8') as fh:
        json.dump(data, fh)
    os.replace(tmp, path)


def _now() -> datetime:
    return datetime.now(UTC)


def iso(when: datetime | None) -> str | None:
    return when.astimezone(UTC).isoformat().replace('+00:00', 'Z') if when else None


def parse_time(value: Any) -> datetime | None:
    """Epoch seconds (or milliseconds) or an ISO string -> aware datetime."""
    if value in (None, '', 0):
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        seconds = float(value)
        if seconds > 1e12:
            seconds /= 1000
        if seconds <= 0:
            return None
        try:
            return datetime.fromtimestamp(seconds, UTC)
        except (OverflowError, OSError, ValueError):
            return None
    text = str(value).strip()
    if re.fullmatch(r'\d+(\.\d+)?', text):
        return parse_time(float(text))
    try:
        when = datetime.fromisoformat(text.replace('Z', '+00:00'))
    except ValueError:
        return None
    return when if when.tzinfo else when.replace(tzinfo=UTC)


def _percent(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number:  # NaN
        return None
    return max(0.0, min(100.0, number))


def window(wid: str, label: str, used: Any, resets_at: Any = None, minutes: int | None = None,
           kind: str = '') -> dict[str, Any] | None:
    """One limit window as stored and sent: used is 0-100."""
    pct = _percent(used)
    if pct is None:
        return None
    reset = parse_time(resets_at)
    return {'id': wid, 'label': label, 'used': round(pct, 1), 'resets_at': iso(reset),
            'minutes': int(minutes) if minutes else None,
            'kind': kind or ('session' if minutes and minutes <= 24 * 60 else 'weekly' if minutes and minutes <= 8 * 24 * 60 else 'monthly' if minutes else '')}


def note(key: str, windows: list[dict[str, Any] | None] = (), *, plan: str | None = None,
         replace: bool = False, source: str = '', error: str | None = None,
         extra: dict[str, Any] | None = None) -> None:
    """Merge a reading for one CLI. ``replace`` drops windows not in it (a full probe)."""
    rows = [w for w in windows if w]
    with _lock:
        data = _load()
        entry = data.get(key) if isinstance(data.get(key), dict) else {}
        have = {} if replace else dict(entry.get('windows') or {})
        for w in rows:
            old = have.get(w['id']) or {}
            # A streamed event may carry only part of a window (no length): keep what we knew.
            have[w['id']] = {**old, **{k: v for k, v in w.items() if v not in (None, '')}}
        entry['windows'] = have
        if plan:
            entry['plan'] = plan
        if rows or replace:
            entry['checked_at'] = iso(_now())
            entry['source'] = source or entry.get('source') or ''
            entry.pop('error', None)
        if error is not None:
            entry['error'] = error
            entry['error_at'] = iso(_now())
        if extra:
            entry.update(extra)
        hit = entry.get('hit')
        if isinstance(hit, dict):
            # A reading after the hit that shows room again clears it.
            hw = have.get(str(hit.get('window') or ''))
            reset = parse_time(hit.get('resets_at'))
            if (hw and float(hw.get('used') or 0) < 100 and rows and any(w['id'] == hw['id'] for w in rows)) \
                    or (reset and reset < _now()):
                entry.pop('hit', None)
        data[key] = entry
        _save(data)


def note_hit(key: str, *, resets_at: Any = None, window_id: str = '', message: str = '') -> dict[str, Any]:
    """A turn on ``key`` failed because a limit ran out."""
    reset = parse_time(resets_at)
    with _lock:
        data = _load()
        entry = data.get(key) if isinstance(data.get(key), dict) else {}
        wid = window_id
        known = (entry.get('windows') or {}).get(wid) if wid else None
        if not reset and known:
            reset = parse_time(known.get('resets_at'))
        if not reset:
            # Every full window blocks until it resets: the last of them says when it's back.
            full = [w for w in (entry.get('windows') or {}).values()
                    if float(w.get('used') or 0) >= 99 and parse_time(w.get('resets_at'))]
            latest = max(full, key=lambda w: parse_time(w.get('resets_at')), default=None)
            if latest:
                reset, wid = parse_time(latest.get('resets_at')), wid or latest['id']
        if wid and wid in (entry.get('windows') or {}):
            entry['windows'][wid]['used'] = 100.0
            if reset:
                entry['windows'][wid]['resets_at'] = iso(reset)
        hit = {'window': wid, 'resets_at': iso(reset), 'at': iso(_now()), 'message': message[:300]}
        entry['hit'] = hit
        data[key] = entry
        _save(data)
    return hit


def snapshot() -> dict[str, Any]:
    """Every CLI installed here (plus any with a reading), with its windows."""
    from cognitrix.providers import harness

    data = _load()
    found = harness.installed()
    now = _now()
    out = []
    for key, spec in harness.HARNESSES.items():
        entry = data.get(key) if isinstance(data.get(key), dict) else {}
        if key not in found and not entry.get('windows'):
            continue
        windows = []
        for w in (entry.get('windows') or {}).values():
            reset = parse_time(w.get('resets_at'))
            row = dict(w)
            if reset and reset <= now:
                row['used'] = 0.0  # the window has started over since the reading
                row['stale'] = True
            windows.append(row)
        windows.sort(key=_window_order)
        hit = entry.get('hit') if isinstance(entry.get('hit'), dict) else None
        if hit:
            reset = parse_time(hit.get('resets_at'))
            at = parse_time(hit.get('at'))
            if (reset and reset <= now) or (not reset and at and (now - at).total_seconds() > 5 * 3600):
                hit = None
        out.append({
            'key': key, 'label': spec.label, 'installed': key in found,
            'reports_limits': key in PROBED,
            'plan': entry.get('plan') or '',
            'windows': windows,
            'checked_at': entry.get('checked_at'),
            'error': entry.get('error') or '',
            'hit': hit,
        })
    return {'clis': out, 'now': iso(now)}


def _window_order(w: dict[str, Any]) -> tuple[int, str]:
    rank = {'session': 0, 'weekly': 1, 'monthly': 2}.get(str(w.get('kind') or ''), 3)
    return (rank, str(w.get('label') or ''))


# --- Claude Code ------------------------------------------------------------------

CLAUDE_SESSION = 5 * 60
WEEK = 7 * 24 * 60
MONTH = 30 * 24 * 60


def _model_label(token: str) -> str:
    return ' '.join(part.capitalize() for part in re.split(r'[_\s-]+', token) if part)


def claude_scoped_id(name: str) -> str:
    return 'seven_day_' + re.sub(r'[^a-z0-9]+', '_', name.lower()).strip('_')


def claude_event(info: dict[str, Any]) -> tuple[list[dict[str, Any]], bool]:
    """A ``rate_limit_event``'s ``rate_limit_info`` -> (windows, rejected?).

    ``utilization`` is 0-1 here (the get_usage response uses 0-100). The
    allowed events often leave it out: then only a rejection says anything."""
    if not isinstance(info, dict):
        return [], False
    kind = str(info.get('rateLimitType') or '')
    rejected = str(info.get('status') or '').lower() == 'rejected'
    util = info.get('utilization')
    used = (float(util) * 100 if isinstance(util, (int, float)) else (100 if rejected else None))
    reset = info.get('resetsAt')
    out: list[dict[str, Any]] = []
    if kind == 'five_hour':
        out.append(window('five_hour', '5-hour session', used, reset, CLAUDE_SESSION))
    elif kind == 'seven_day':
        out.append(window('seven_day', 'Weekly', used, reset, WEEK))
    elif kind.startswith('seven_day_'):
        token = kind[len('seven_day_'):]
        if token == 'overage_included':
            # The model with its own weekly allowance (Fable today); its name
            # comes from the last get_usage reading.
            name = str((_load().get('claude-code') or {}).get('scoped_name') or 'Fable')
            out.append(window(claude_scoped_id(name), f'Weekly · {name}', used, reset, WEEK))
        else:
            name = _model_label(token)
            out.append(window(claude_scoped_id(name), f'Weekly · {name}', used, reset, WEEK))
    unified = info.get('unifiedWindows')
    if isinstance(unified, dict):
        for wid, label, mins in (('five_hour', '5-hour session', CLAUDE_SESSION), ('seven_day', 'Weekly', WEEK)):
            part = unified.get(wid)
            if isinstance(part, dict) and isinstance(part.get('utilization'), (int, float)):
                out.append(window(wid, label, float(part['utilization']) * 100, part.get('resetsAt'), mins))
    return [w for w in out if w], rejected


def claude_usage(response: dict[str, Any]) -> tuple[list[dict[str, Any]], str]:
    """A ``get_usage`` control response -> (windows, scoped model name)."""
    limits = response.get('rate_limits') if isinstance(response, dict) else None
    if not isinstance(limits, dict) or response.get('rate_limits_available') is False:
        return [], ''
    out: list[dict[str, Any] | None] = []
    for wid, label, mins in (('five_hour', '5-hour session', CLAUDE_SESSION), ('seven_day', 'Weekly', WEEK)):
        part = limits.get(wid)
        if isinstance(part, dict):
            out.append(window(wid, label, part.get('utilization'), part.get('resets_at'), mins))
    scoped_name = ''
    for entry in limits.get('model_scoped') or []:
        if not isinstance(entry, dict) or not entry.get('display_name'):
            continue
        name = str(entry['display_name'])
        scoped_name = scoped_name or name
        out.append(window(claude_scoped_id(name), f'Weekly · {name}', entry.get('utilization'),
                          entry.get('resets_at'), WEEK))
    extra = limits.get('extra_usage')
    if isinstance(extra, dict) and extra.get('is_enabled') and extra.get('monthly_limit'):
        try:
            pct = float(extra.get('used_credits') or 0) / float(extra['monthly_limit']) * 100
        except (TypeError, ValueError, ZeroDivisionError):
            pct = extra.get('utilization')
        out.append(window('extra_usage', 'Extra usage this month', pct, None, MONTH, 'monthly'))
    return [w for w in out if w], scoped_name


CLAUDE_PLANS = {'max': 'Max', 'pro': 'Pro', 'team': 'Team', 'enterprise': 'Enterprise', 'free': 'Free'}


def _claude_plan(init: Any) -> str:
    account = (init or {}).get('account') if isinstance(init, dict) else None
    sub = str((account or {}).get('subscriptionType') or '').strip()
    if not sub:
        return ''
    return CLAUDE_PLANS.get(sub.lower(), sub.replace('_', ' ').title())


async def _probe_claude(program: str) -> None:
    from cognitrix.providers import harness

    argv = [program, '-p', '--input-format', 'stream-json', '--output-format', 'stream-json', '--verbose']
    loop = asyncio.get_running_loop()
    queue: asyncio.Queue = asyncio.Queue()
    proc = harness._spawn(argv, None, str(Path.home()), {}, loop, queue)
    try:
        def send(rid: str, request: dict[str, Any]) -> None:
            data = json.dumps({'type': 'control_request', 'request_id': rid, 'request': request}) + '\n'
            proc.stdin.write(data.encode('utf-8'))
            proc.stdin.flush()

        async def answer(rid: str) -> dict[str, Any]:
            while True:
                line = await queue.get()
                if line is None:
                    raise RuntimeError(harness._stderr_hint(proc) or 'Claude Code ended before answering')
                for event in _json_lines(line):
                    if event.get('type') == 'rate_limit_event':
                        rows, _ = claude_event(event.get('rate_limit_info') or {})
                        note('claude-code', rows, source='stream')
                    if event.get('type') != 'control_response':
                        continue
                    body = event.get('response') or {}
                    if body.get('request_id') != rid:
                        continue
                    if body.get('subtype') == 'error':
                        raise RuntimeError(str(body.get('error') or 'Claude Code refused the request'))
                    return body.get('response') or {}

        init_id, usage_id = f'init_{uuid.uuid4().hex[:8]}', f'usage_{uuid.uuid4().hex[:8]}'
        send(init_id, {'subtype': 'initialize', 'hooks': None})
        init = await asyncio.wait_for(answer(init_id), PROBE_TIMEOUT)
        send(usage_id, {'subtype': 'get_usage'})
        result = await asyncio.wait_for(answer(usage_id), PROBE_TIMEOUT)
        rows, scoped = claude_usage(result)
        extra = {'scoped_name': scoped} if scoped else None
        if result.get('rate_limits_available') is False:
            note('claude-code', [], plan=_claude_plan(init), replace=True, source='probe',
                 extra={'no_plan': True})
            return
        note('claude-code', rows, plan=_claude_plan(init), replace=bool(rows), source='probe', extra=extra)
    finally:
        try:
            proc.stdin.close()
        except OSError:
            pass
        harness._stop(proc)


def _json_lines(line: str) -> list[dict[str, Any]]:
    """Objects on one stdout line. A CLI can write an event into the middle of
    another line; each ``{...}`` that parses counts."""
    line = line.strip()
    if not line:
        return []
    try:
        value = json.loads(line)
        return [value] if isinstance(value, dict) else []
    except ValueError:
        pass
    out = []
    decoder = json.JSONDecoder()
    i = line.find('{')
    while i != -1:
        try:
            value, end = decoder.raw_decode(line, i)
        except ValueError:
            i = line.find('{', i + 1)
            continue
        if isinstance(value, dict):
            out.append(value)
        i = line.find('{', end)
    return out


# --- Codex ------------------------------------------------------------------------

CODEX_PLANS = {'plus': 'ChatGPT Plus', 'pro': 'ChatGPT Pro', 'team': 'ChatGPT Team', 'business': 'ChatGPT Business',
               'enterprise': 'ChatGPT Enterprise', 'edu': 'ChatGPT Edu', 'free': 'ChatGPT Free', 'go': 'ChatGPT Go'}


def codex_windows(snapshot: dict[str, Any]) -> list[dict[str, Any]]:
    """A Codex rate limit snapshot (app-server camelCase, or the snake_case
    Codex writes in its session logs) -> windows. primary/secondary are
    positions: 5-hour and weekly on paid plans, monthly on Free/Go."""
    if not isinstance(snapshot, dict):
        return []
    limit_id = snapshot.get('limitId') or snapshot.get('limit_id')
    if limit_id and limit_id != 'codex':
        return []  # a model's own limit, not the plan's
    plan = str(snapshot.get('planType') or snapshot.get('plan_type') or '').lower()
    monthly = plan in ('free', 'go')
    out: list[dict[str, Any] | None] = []
    for pos, fallback in (('primary', MONTH if monthly else CLAUDE_SESSION), ('secondary', WEEK)):
        part = snapshot.get(pos)
        if not isinstance(part, dict):
            continue
        used = part.get('usedPercent', part.get('used_percent'))
        mins = part.get('windowDurationMins', part.get('window_minutes')) or fallback
        reset = part.get('resetsAt', part.get('resets_at'))
        if reset is None and part.get('resets_in_seconds') is not None:
            try:
                reset = (_now() + timedelta(seconds=float(part['resets_in_seconds']))).timestamp()
            except (TypeError, ValueError):
                reset = None
        mins = int(mins)
        label = '5-hour session' if mins <= 6 * 60 else 'Weekly' if mins <= 8 * 24 * 60 else 'Monthly'
        out.append(window(pos, label, used, reset, mins))
    return [w for w in out if w]


def codex_plan(snapshot: Any, account: Any = None) -> str:
    plan = ''
    if isinstance(account, dict):
        plan = str((account.get('account') or account).get('planType') or '')
    if not plan and isinstance(snapshot, dict):
        plan = str(snapshot.get('planType') or snapshot.get('plan_type') or '')
    return CODEX_PLANS.get(plan.lower(), plan.replace('_', ' ').title()) if plan else ''


async def _probe_codex(program: str) -> None:
    from cognitrix.providers import harness, harness_rpc

    loop = asyncio.get_running_loop()
    queue: asyncio.Queue = asyncio.Queue()
    proc = harness._spawn([program, 'app-server'], None, str(Path.home()), {}, loop, queue)
    peer = harness_rpc.Peer(proc, queue, jsonrpc=False)
    reading = loop.create_task(peer.run())
    try:
        await peer.request('initialize', {'clientInfo': {'name': 'cognitrix', 'title': 'Cognitrix', 'version': '1'}},
                           timeout=PROBE_TIMEOUT)
        peer.notify('initialized', {})
        try:
            account = await peer.request('account/read', {}, timeout=PROBE_TIMEOUT)
        except (harness_rpc.RpcError, TimeoutError):
            account = None
        result = await peer.request('account/rateLimits/read', None, timeout=PROBE_TIMEOUT)
        snap = (result or {}).get('rateLimits') if isinstance(result, dict) else None
        by_id = (result or {}).get('rateLimitsByLimitId') if isinstance(result, dict) else None
        if isinstance(by_id, dict) and isinstance(by_id.get('codex'), dict):
            snap = by_id['codex']
        rows = codex_windows(snap or {})
        note('codex', rows, plan=codex_plan(snap, account), replace=bool(rows), source='probe')
    finally:
        reading.cancel()
        try:
            proc.stdin.close()
        except OSError:
            pass
        harness._stop(proc)


# --- Antigravity -------------------------------------------------------------------

AGY_WINDOWS = {'5h': ('5-hour', 5 * 60), 'weekly': ('Weekly', WEEK), 'daily': ('Daily', 24 * 60)}


def antigravity_windows(output: str) -> list[dict[str, Any]]:
    """``agy usage --json`` -> windows. Gemini models and Claude/GPT models are
    metered apart, so each group gets its own rows."""
    try:
        data = json.loads(output.strip())
    except ValueError:
        return []
    if not isinstance(data, dict) or str(data.get('status') or '').upper() not in ('SUCCESS', ''):
        return []
    body = ((data.get('command') or {}).get('data') or data.get('data') or {})
    out: list[dict[str, Any] | None] = []
    for group in body.get('groups') or []:
        if not isinstance(group, dict):
            continue
        gname = str(group.get('name') or '').strip()
        for bucket in group.get('buckets') or []:
            if not isinstance(bucket, dict) or not isinstance(bucket.get('remaining_fraction'), (int, float)):
                continue
            label, mins = AGY_WINDOWS.get(str(bucket.get('window') or '').lower(),
                                          (str(bucket.get('name') or bucket.get('window') or 'Limit'), None))
            wid = re.sub(r'[^a-z0-9]+', '_', f"{gname}_{bucket.get('id') or label}".lower()).strip('_')
            out.append(window(wid, f'{gname} · {label}' if gname else label,
                              (1 - float(bucket['remaining_fraction'])) * 100, bucket.get('reset_time'), mins))
    return [w for w in out if w]


async def _probe_antigravity(program: str) -> None:
    from cognitrix.common.shell import child_env

    proc = await asyncio.create_subprocess_exec(
        program, 'usage', '--json', stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        env=child_env(), cwd=str(Path.home()))
    try:
        out, err = await asyncio.wait_for(proc.communicate(), PROBE_TIMEOUT)
    except TimeoutError:
        proc.kill()
        raise
    text = out.decode('utf-8', 'replace')
    rows = antigravity_windows(text)
    if not rows and proc.returncode:
        raise RuntimeError((err.decode('utf-8', 'replace').strip().splitlines() or ['agy usage failed'])[-1][:300])
    note('antigravity-cli', rows, replace=True, source='probe')


# --- refreshing ------------------------------------------------------------------

_PROBES = {'claude-code': _probe_claude, 'codex': _probe_codex, 'antigravity-cli': _probe_antigravity}


def _fresh(key: str) -> bool:
    entry = _load().get(key) or {}
    stamp = parse_time(entry.get('checked_at')) or parse_time(entry.get('error_at'))
    return bool(stamp and (_now() - stamp).total_seconds() < REFRESH_EVERY)


async def refresh(keys: list[str] | None = None, *, force: bool = False) -> None:
    """Ask each CLI that can say (and is installed here) for its limits. Never raises."""
    from cognitrix.providers import harness
    from cognitrix.tools.utils import HostProcessMode, signed_in_host_process_mode

    if signed_in_host_process_mode() == HostProcessMode.DENY:
        return  # the CLIs only run on the person's own computer
    found = harness.installed()
    tasks = []
    for key in keys or list(PROBED):
        if key not in _PROBES or key not in found or (not force and _fresh(key)):
            continue
        running = _probing.get(key)
        if running is None or running.done():
            running = asyncio.get_running_loop().create_task(_probe_one(key, found[key]))
            _probing[key] = running
        tasks.append(running)
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)


async def _probe_one(key: str, program: str) -> None:
    try:
        await asyncio.wait_for(_PROBES[key](program), PROBE_TIMEOUT * 2 + 5)
    except Exception as exc:  # noqa: BLE001 - shown as "couldn't check"
        logger.info('Could not read %s limits: %s', key, exc)
        note(key, [], error=str(exc)[:300] or type(exc).__name__)


AUTO_REFRESH = True
"""Off in tests: a turn then never starts a limit check of its own."""


def refresh_soon(key: str) -> None:
    """After a turn on ``key``: read its limits again in the background."""
    if key not in _PROBES or not AUTO_REFRESH:
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    task = loop.create_task(refresh([key]))
    _BACKGROUND.add(task)
    task.add_done_callback(_BACKGROUND.discard)


_BACKGROUND: set[asyncio.Task] = set()


# --- limit-reached errors -----------------------------------------------------------

_HIT = re.compile(
    r"usage limit|hit your (?:usage )?limit|limit reached|out of usage|rate_limit_exceeded|usage_limit"
    r"|quota (?:exceeded|exhausted)|exhausted your (?:daily )?quota|resource[_ ]exhausted"
    r"|premium request|exceeded your (?:monthly|copilot)|try again (?:at|in|after)\b|resets? (?:at|in|on)\b",
    re.I)
_PIPE_EPOCH = re.compile(r'limit reached\|(\d{9,13})', re.I)
_CLOCK = re.compile(r'\b(?:at|resets?(?: at)?|after)\s+(\d{1,2})(?::(\d{2}))?\s*([ap]\.?m\.?)?', re.I)
_IN = re.compile(r'\bin\s+(?:(\d+)\s*(?:h|hours?))?\s*(?:(\d+)\s*(?:m|min|minutes?))?', re.I)


def limit_hit(text: str) -> bool:
    return bool(_HIT.search(str(text or '')))


def reset_from_text(text: str, now: datetime | None = None) -> datetime | None:
    """A reset time mentioned in a CLI's limit message ("resets 3pm",
    "try again at 3:05 PM", "in 2h 10m", "limit reached|1764770400"). Clock
    times without a zone are read as this computer's local time."""
    text = str(text or '')
    now = now or _now()
    m = _PIPE_EPOCH.search(text)
    if m:
        return parse_time(int(m.group(1)))
    m = _IN.search(text)
    if m and (m.group(1) or m.group(2)):
        return now + timedelta(hours=int(m.group(1) or 0), minutes=int(m.group(2) or 0))
    m = _CLOCK.search(text)
    if m:
        hour, minute, half = int(m.group(1)), int(m.group(2) or 0), (m.group(3) or '').lower().replace('.', '')
        if half == 'pm' and hour < 12:
            hour += 12
        elif half == 'am' and hour == 12:
            hour = 0
        if hour > 23 or minute > 59 or (not half and not m.group(2)):
            return None
        local_now = now.astimezone()
        when = local_now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if when <= local_now:
            when += timedelta(days=1)
        return when.astimezone(UTC)
    return None


# --- what to use instead ----------------------------------------------------------

API_FOR = {'claude-code': 'anthropic', 'codex': 'openai', 'gemini-cli': 'google', 'antigravity-cli': 'google'}


def api_model_for(key: str, model: str) -> tuple[str, str]:
    """(API provider, model) for the same model on a key, or ('', '')."""
    model = str(model or '').strip()
    if key == 'opencode' and '/' in model:
        provider, _, name = model.partition('/')
        provider = {'github-copilot': ''}.get(provider, provider)
        return (provider, name) if provider in ('openai', 'anthropic', 'google') else ('', '')
    if key == 'copilot-cli':
        if model.startswith('claude'):
            return 'anthropic', model
        if model.startswith('gpt') or model.startswith('o'):
            return 'openai', model
        if model.startswith('gemini'):
            return 'google', model
        return '', ''
    provider = API_FOR.get(key, '')
    if not provider:
        return '', ''
    if key == 'claude-code':
        aliases = {'opus': 'claude-opus-5-5', 'sonnet': 'claude-sonnet-5-5', 'haiku': 'claude-haiku-5-5',
                   'fable': 'claude-fable-5-2'}
        model = aliases.get(model.lower(), model)
    if key == 'antigravity-cli':
        from cognitrix.providers.harness import _EFFORT_SUFFIX

        model = _EFFORT_SUFFIX.sub('', model)
        if not model.startswith('gemini'):
            return '', ''
    return provider, model


def fallbacks(key: str, model: str) -> dict[str, Any]:
    """What a chat on ``key`` can use while its limit is out:

    * plans: another CLI here whose limits aren't out, and the ChatGPT plan
      when it's connected;
    * api: the same model on an API key the engine holds (or OpenRouter).
    """
    from cognitrix.api.routes.onboarding import _provider_options
    from cognitrix.providers import harness

    options = {o['id']: o for o in _provider_options()}
    snap = {c['key']: c for c in snapshot()['clis']}
    plans = []
    for other, spec in harness.HARNESSES.items():
        if other == key or not (options.get(other) or {}).get('installed'):
            continue
        row = snap.get(other) or {}
        if row.get('hit'):
            continue
        tightest = max((float(w.get('used') or 0) for w in row.get('windows') or []), default=None)
        if tightest is not None and tightest >= 99:
            continue
        plans.append({'provider': other, 'model': spec.models[0] if spec.models else '',
                      'label': spec.label, 'plan': row.get('plan') or '',
                      'left': None if tightest is None else round(100 - tightest)})
    if (options.get('chatgpt') or {}).get('has_key'):
        plans.append({'provider': 'chatgpt', 'model': options['chatgpt'].get('default_model') or '',
                      'label': 'ChatGPT plan', 'plan': '', 'left': None})
    api = []
    provider, same = api_model_for(key, model or (harness.HARNESSES[key].models[0] if key in harness.HARNESSES else ''))
    if provider and same and (options.get(provider) or {}).get('has_key'):
        api.append({'provider': provider, 'model': same})
    elif provider and same and (options.get('openrouter') or {}).get('has_key'):
        api.append({'provider': 'openrouter', 'model': f'{provider if provider != "google" else "google"}/{same}'})
    return {'plans': plans, 'api': api}


# --- send when it resets -------------------------------------------------------------

def back_at(key: str) -> datetime | None:
    """When ``key`` can take a turn again: its hit's reset, or later if another
    window that is still full resets after it."""
    entry = _load().get(key)
    if not isinstance(entry, dict) or not isinstance(entry.get('hit'), dict):
        return None
    now = _now()
    times = [parse_time(entry['hit'].get('resets_at'))]
    times += [parse_time(w.get('resets_at')) for w in (entry.get('windows') or {}).values()
              if isinstance(w, dict) and float(w.get('used') or 0) >= 99]
    times = [t for t in times if t and t > now]
    return max(times, default=None)


def add_waiting(*, user_key: str, session_id: str, agent_id: str, text: str, at: datetime,
                provider: str = '', model: str = '') -> dict[str, Any]:
    item = {'id': uuid.uuid4().hex[:12], 'user_key': user_key, 'session_id': session_id, 'agent_id': agent_id,
            'text': text, 'at': iso(at), 'made': iso(_now())}
    if provider and model:
        item.update(provider=provider, model=model)  # the model picked for the chat
    with _lock:
        data = _load()
        rows = [w for w in data.get('waiting') or [] if isinstance(w, dict)
                and not (w.get('session_id') == session_id and w.get('user_key') == user_key)]
        rows.append(item)
        data['waiting'] = rows[-200:]
        _save(data)
    return item


def waiting_for(user_key: str, session_id: str | None = None) -> list[dict[str, Any]]:
    rows = [w for w in _load().get('waiting') or [] if isinstance(w, dict) and w.get('user_key') == user_key]
    if session_id:
        rows = [w for w in rows if w.get('session_id') == session_id]
    return [{k: v for k, v in w.items() if k != 'user_key'} for w in rows]


def cancel_waiting(user_key: str, item_id: str) -> bool:
    with _lock:
        data = _load()
        rows = data.get('waiting') or []
        kept = [w for w in rows if not (isinstance(w, dict) and w.get('id') == item_id and w.get('user_key') == user_key)]
        if len(kept) == len(rows):
            return False
        data['waiting'] = kept
        _save(data)
    return True


def _due(now: datetime) -> list[dict[str, Any]]:
    with _lock:
        data = _load()
        rows = [w for w in data.get('waiting') or [] if isinstance(w, dict)]
        due = [w for w in rows if (parse_time(w.get('at')) or now) <= now]
        if due:
            data['waiting'] = [w for w in rows if w not in due]
            _save(data)
    return due


async def _send(item: dict[str, Any]) -> None:
    from cognitrix.agents.access import find_visible_agent
    from cognitrix.sessions import agent_chats
    from cognitrix.sessions.base import Session

    user_key, sid = str(item.get('user_key') or ''), str(item.get('session_id') or '')
    agent = await find_visible_agent(user_key, agent_id=str(item.get('agent_id') or ''))
    session = await Session.get(sid) if sid else None
    if agent is None or session is None or str(getattr(session, 'user_id', '') or '') not in ('', user_key):
        return
    if agent_chats.is_running(user_key, sid):
        # Busy right now: try again in a minute.
        add_waiting(user_key=user_key, session_id=sid, agent_id=str(agent.id), text=str(item.get('text') or ''),
                    at=_now() + timedelta(minutes=1), provider=str(item.get('provider') or ''),
                    model=str(item.get('model') or ''))
        return
    provider, model = str(item.get('provider') or ''), str(item.get('model') or '')
    setup = None
    if provider and model and getattr(agent, 'llm', None) is not None:
        from cognitrix.providers.base import build_turn_llm, turn_llm_override

        picked = build_turn_llm(agent.llm, provider, model)

        def setup() -> None:
            # The model the chat was on when the message was held, not the agent's own.
            turn_llm_override.set((agent.llm.id, picked))
    agent_chats.run_in_background(user_key, agent, session, str(item.get('text') or ''), setup=setup)
    try:
        from cognitrix.tasks.automation import create_notification

        await create_notification(user_key, f'Sent your message to {agent.name}',
                                  'The usage limit reset, so the message you held went out.', session_id=sid)
    except Exception:  # noqa: BLE001 - the message still went
        logger.debug('No alert for a held message', exc_info=True)


async def waiting_loop(every: float = 30) -> None:
    """Send held messages once their time comes. Runs with the engine."""
    while True:
        try:
            for item in _due(_now()):
                try:
                    await _send(item)
                except Exception:  # noqa: BLE001 - one bad item must not stop the rest
                    logger.exception('Could not send a held message')
        except Exception:  # noqa: BLE001
            logger.exception('Held message check failed')
        await asyncio.sleep(every)
