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
# The CLIs whose limits are read for a person's sandbox (Gemini CLI by the server itself).
SANDBOX_PROBED = ('claude-code', 'codex', 'gemini-cli')
"""CLIs we can ask for their limits."""
PROBE_TIMEOUT = 25
REFRESH_EVERY = 60
"""Seconds before the same CLI is asked again (a refresh asked for sooner reuses the last reading)."""
HIT_KEEP = 7 * 24 * 3600

_lock = threading.Lock()
_probing: dict[str, asyncio.Task] = {}


class _Locked:
    """This file is read, changed and written back by every engine process on
    the computer (a desktop app and a CLI server, or two workers): a lock file
    made with O_EXCL keeps those changes from crossing, on every OS."""

    STALE = 10.0

    def __enter__(self):
        import time

        _lock.acquire()
        path = _file().with_suffix('.lock')
        path.parent.mkdir(parents=True, exist_ok=True)
        deadline = time.monotonic() + 5
        while True:
            try:
                os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
                self.path = path
                return self
            except FileExistsError:
                try:
                    if time.time() - path.stat().st_mtime > self.STALE:
                        path.unlink(missing_ok=True)  # left by a process that died
                        continue
                except OSError:
                    continue
                if time.monotonic() > deadline:
                    self.path = None  # better a rare lost reading than a stuck engine
                    return self
                time.sleep(0.02)
            except OSError:
                self.path = None
                return self

    def __exit__(self, *exc):
        try:
            if self.path is not None:
                self.path.unlink(missing_ok=True)
        finally:
            _lock.release()
        return False


def _locked() -> _Locked:
    return _Locked()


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
           kind: str = '', scope: str = '') -> dict[str, Any] | None:
    """One limit window as stored and sent: used is 0-100. ``scope`` names the
    models it meters (Claude Code's per-model week, an Antigravity model
    group); empty: the whole plan."""
    pct = _percent(used)
    if pct is None:
        return None
    reset = parse_time(resets_at)
    row = {'id': wid, 'label': label, 'used': round(pct, 1), 'resets_at': iso(reset),
           'minutes': int(minutes) if minutes else None,
           'kind': kind or ('session' if minutes and minutes <= 24 * 60 else 'weekly' if minutes and minutes <= 8 * 24 * 60 else 'monthly' if minutes else '')}
    if scope:
        row['scope'] = scope
    return row


def applies(key: str, w: dict[str, Any], model: str) -> bool:
    """Does window ``w`` of ``key`` meter turns on ``model``? Unknown model: yes."""
    scope = str(w.get('scope') or '').lower()
    model = str(model or '').lower()
    if not scope or not model:
        return True
    if key == 'antigravity-cli':
        # Gemini models and the other models (Claude, GPT) are metered apart.
        if 'gemini' in scope:
            return 'gemini' in model
        if any(name in scope for name in ('claude', 'gpt', 'other', 'third')):
            return 'gemini' not in model
        return True
    if key == 'gemini-cli':
        # Code Assist counts every model of a family (flash, flash-lite, pro)
        # against the one bucket it reports for it (gemini-3-flash also
        # meters gemini-3.5-flash and gemini-flash-latest, not flash-lite).
        family = _gemini_family(scope)
        if family:
            return family == _gemini_family(model)
    return scope.replace('_', '-') in model or scope.replace('_', ' ') in model


def _gemini_family(name: str) -> str:
    name = name.lower()
    for family in ('flash-lite', 'flash-image', 'pro-image', 'flash', 'pro'):
        if family in name or family.replace('-', '_') in name:
            return family
    return ''


def _bucket(data: dict[str, Any], owner: str = '') -> dict[str, Any]:
    """Where a CLI's readings live: the top level for the CLIs on this
    computer, ``sandbox.<person>`` for the CLIs in a person's sandbox."""
    if not owner:
        return data
    boxes = data.get('sandbox') if isinstance(data.get('sandbox'), dict) else {}
    data['sandbox'] = boxes
    mine = boxes.get(owner) if isinstance(boxes.get(owner), dict) else {}
    boxes[owner] = mine
    return mine


def _entries(owner: str = '') -> dict[str, Any]:
    data = _load()
    if not owner:
        return data
    return ((data.get('sandbox') or {}).get(owner) or {}) if isinstance(data.get('sandbox'), dict) else {}


def forget(key: str, *, owner: str) -> None:
    """Drop the readings of one CLI in a person's sandbox."""
    with _locked():
        data = _load()
        mine = (data.get('sandbox') or {}).get(owner) if isinstance(data.get('sandbox'), dict) else None
        if isinstance(mine, dict) and mine.pop(key, None) is not None:
            if not mine:
                data['sandbox'].pop(owner, None)
            _save(data)


def note(key: str, windows: list[dict[str, Any] | None] = (), *, plan: str | None = None,
         replace: bool = False, source: str = '', error: str | None = None,
         extra: dict[str, Any] | None = None, owner: str = '', guard: Any = None) -> bool:
    """Merge a reading for one CLI. ``replace`` drops windows not in it (a full probe).
    ``owner``: a person's sandbox (their sandbox key) instead of this computer.
    ``guard``: checked under the lock; a False answer drops the reading."""
    rows = [w for w in windows if w]
    with _locked():
        if guard is not None and not guard():
            return False
        data = _load()
        where = _bucket(data, owner)
        entry = where.get(key) if isinstance(where.get(key), dict) else {}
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
        where[key] = entry
        _save(data)
    return True


def note_hit(key: str, *, resets_at: Any = None, window_id: str = '', message: str = '',
             model: str = '') -> dict[str, Any]:
    """A turn on ``key`` (with ``model``) failed because a limit ran out."""
    reset = parse_time(resets_at)
    with _locked():
        data = _load()
        entry = data.get(key) if isinstance(data.get(key), dict) else {}
        wid = window_id
        known = (entry.get('windows') or {}).get(wid) if wid else None
        if not reset and known:
            reset = parse_time(known.get('resets_at'))
        if not reset:
            # Every full window blocks until it resets: the last of them says when it's back.
            full = [w for w in (entry.get('windows') or {}).values()
                    if float(w.get('used') or 0) >= 99 and parse_time(w.get('resets_at')) and applies(key, w, model)]
            latest = max(full, key=lambda w: parse_time(w.get('resets_at')), default=None)
            if latest:
                reset, wid = parse_time(latest.get('resets_at')), wid or latest['id']
        if wid and wid in (entry.get('windows') or {}):
            entry['windows'][wid]['used'] = 100.0
            if reset:
                entry['windows'][wid]['resets_at'] = iso(reset)
        hit = {'window': wid, 'resets_at': iso(reset), 'at': iso(_now()), 'message': message[:300]}
        if model:
            hit['model'] = model
        entry['hit'] = hit
        data[key] = entry
        _save(data)
    return hit


def snapshot(*, local: bool = True, owner: str = '', sandbox_clis: tuple[str, ...] = ()) -> dict[str, Any]:
    """Every CLI installed here (plus any with a reading), with its windows.
    ``local`` False leaves out this computer's CLIs (a shared server); with
    ``owner``, the CLIs in that person's sandbox that run on their plan
    (``sandbox_clis``) follow, marked ``where: 'sandbox'``."""
    from cognitrix.providers import harness

    now = _now()
    out = []
    if local:
        out += _rows(_load(), set(harness.installed()), now, 'computer')
    if owner and sandbox_clis:
        out += _rows(_entries(owner), set(sandbox_clis), now, 'sandbox', only=set(sandbox_clis))
    return {'clis': out, 'now': iso(now)}


def _rows(data: dict[str, Any], found: set[str], now: datetime, where: str,
          only: set[str] | None = None) -> list[dict[str, Any]]:
    from cognitrix.providers import harness

    out = []
    for key, spec in harness.HARNESSES.items():
        if only is not None and key not in only:
            continue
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
        hit = _live_hit(entry, now)
        out.append({
            'key': key, 'label': spec.label, 'installed': key in found,
            'reports_limits': key in (SANDBOX_PROBED if where == 'sandbox' else PROBED),
            'plan': entry.get('plan') or '',
            'windows': windows,
            'checked_at': entry.get('checked_at'),
            'error': entry.get('error') or '',
            'hit': hit,
            'where': where,
        })
    return out


DENIED = "Codex says this account can't use its plan's included usage right now."


def _live_hit(entry: dict[str, Any], now: datetime) -> dict[str, Any] | None:
    """The CLI's limit hit while it still holds: until its reset, five hours
    when no reset is known, and for as long as the CLI says the plan is denied."""
    if entry.get('denied'):
        return {'window': '', 'resets_at': None, 'at': entry.get('checked_at'), 'message': DENIED, 'denied': True}
    hit = entry.get('hit') if isinstance(entry.get('hit'), dict) else None
    if hit:
        reset = parse_time(hit.get('resets_at'))
        at = parse_time(hit.get('at'))
        if (reset and reset <= now) or (not reset and at and (now - at).total_seconds() > 5 * 3600):
            return None
    return hit


def blocking(key: str, model: str = '', *, owner: str = '') -> dict[str, Any]:
    """Whether a turn on ``key`` with ``model`` is blocked by a limit, and when
    it can go: the last reset among the hit and every full window that meters
    that model (a Sonnet chat doesn't wait for Fable's week). ``back_at`` is
    None when no time is known."""
    entry = _entries(owner).get(key)
    entry = entry if isinstance(entry, dict) else {}
    now = _now()
    windows = {k: w for k, w in (entry.get('windows') or {}).items() if isinstance(w, dict)}
    hit = _live_hit(entry, now)
    hit_applies = bool(hit) and (not hit.get('window') or hit['window'] not in windows
                                 or applies(key, windows[hit['window']], model))
    times: list[datetime] = []
    if hit_applies and hit.get('resets_at'):
        times.append(parse_time(hit['resets_at']))
    full = [w for w in windows.values() if applies(key, w, model) and float(w.get('used') or 0) >= 99
            and (parse_time(w.get('resets_at')) or now) > now]
    times += [parse_time(w['resets_at']) for w in full if w.get('resets_at')]
    times = [t for t in times if t and t > now]
    blocked = hit_applies or bool(full)
    first = (hit or {}).get('window') if hit_applies else (full[0]['id'] if full else '')
    return {'blocked': blocked, 'back_at': max(times) if blocked and times else None,
            'window': first or '', 'denied': bool(hit and hit.get('denied') and hit_applies)}


def back_at(key: str, model: str = '') -> datetime | None:
    """When ``key`` can take a turn on ``model`` again (None: not blocked, or no time known)."""
    return blocking(key, model)['back_at']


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
    return 'seven_day_' + _scope(name)


def _scope(name: str) -> str:
    return re.sub(r'[^a-z0-9]+', '_', str(name).lower()).strip('_')


def claude_event(info: dict[str, Any], owner: str = '') -> tuple[list[dict[str, Any]], bool]:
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
            name = str((_entries(owner).get('claude-code') or {}).get('scoped_name') or 'Fable')
            out.append(window(claude_scoped_id(name), f'Weekly · {name}', used, reset, WEEK, scope=_scope(name)))
        else:
            name = _model_label(token)
            out.append(window(claude_scoped_id(name), f'Weekly · {name}', used, reset, WEEK, scope=token))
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
                          entry.get('resets_at'), WEEK, scope=_scope(name)))
    # Older and other per-model weeks (seven_day_opus, seven_day_sonnet,
    # seven_day_oauth_apps): each one meters only what its name says.
    seen = {w['id'] for w in out if w}
    for wid, part in limits.items():
        if not (isinstance(wid, str) and wid.startswith('seven_day_') and isinstance(part, dict)) or wid in seen:
            continue
        if part.get('utilization') is None:
            continue
        token = wid[len('seven_day_'):]
        name = 'Other apps' if token == 'oauth_apps' else _model_label(token)
        out.append(window(wid, f'Weekly · {name}', part.get('utilization'), part.get('resets_at'), WEEK, scope=token))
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
        # skip_behaviors: a quota meter doesn't need the week of local transcripts scanned.
        send(usage_id, {'subtype': 'get_usage', 'skip_behaviors': True})
        result = await asyncio.wait_for(answer(usage_id), PROBE_TIMEOUT)
        rows, scoped = claude_usage(result)
        extra = {'scoped_name': scoped} if scoped else None
        if result.get('rate_limits_available') is False:
            note('claude-code', [], plan=_claude_plan(init), replace=True, source='probe',
                 extra={'no_plan': True})
            return
        # Merged, not replaced: a window streamed during a turn that this reading
        # doesn't list stays until it resets.
        note('claude-code', rows, plan=_claude_plan(init), source='probe', extra=extra)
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
        allowed = result.get('ordinaryUsageAllowed') if isinstance(result, dict) else None
        # Codex's own word on whether the plan can be used now; percentages and
        # reset times don't say that (None: it didn't say).
        extra = {'denied': allowed is False} if isinstance(allowed, bool) else None
        note('codex', rows, plan=codex_plan(snap, account), replace=bool(rows), source='probe', extra=extra)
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
                              (1 - float(bucket['remaining_fraction'])) * 100, bucket.get('reset_time'), mins,
                              scope=gname))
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


def _fresh(key: str, owner: str = '') -> bool:
    entry = _entries(owner).get(key) or {}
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


# --- the CLIs in a person's sandbox ------------------------------------------------
#
# A person who saved a plan sign-in for the sandbox (common/sandbox_plans.py)
# gets that CLI's limits read inside their own sandbox, the same way as here:
# Claude Code's get_usage control request, no model call. A `claude
# setup-token` sign-in may lack the profile scope that request needs (it then
# fails, or answers rate_limits_available: false); one tiny Haiku turn brings
# the same numbers back as rate limit events instead, at most once per
# PING_EVERY (a "Check now" at most once per PING_MIN_GAP). A reading runs only
# on a computer that is already running, never wakes or starts one, and
# doesn't count as activity, so it never keeps a computer from going idle.
SANDBOX_REFRESH_EVERY = 10 * 60
PING_EVERY = 15 * 60
PING_MIN_GAP = 60

SANDBOX_CLAUDE_PROBE = r"""
import json, queue, subprocess, sys, threading, uuid
ping = 'ping' in sys.argv[1:]
p = subprocess.Popen(['claude', '-p', '--input-format', 'stream-json', '--output-format', 'stream-json',
                      '--verbose', '--model', 'haiku', '--max-turns', '1'], stdin=subprocess.PIPE,
                     stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, bufsize=1)
lines = queue.Queue()
threading.Thread(target=lambda: ([lines.put(l) for l in p.stdout], lines.put(None)), daemon=True).start()
events = []
def write(obj):
    p.stdin.write(json.dumps(obj) + '\n')
    p.stdin.flush()
def read_until(done):
    while True:
        line = lines.get(timeout=%(timeout)d)
        if line is None:
            raise RuntimeError('Claude Code ended before answering: ' + p.stderr.read()[-300:])
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if ev.get('type') == 'rate_limit_event':
            events.append(ev.get('rate_limit_info') or {})
        got = done(ev)
        if got is not None:
            return got
def ask(sub, **extra):
    rid = sub + '_' + uuid.uuid4().hex[:8]
    write({'type': 'control_request', 'request_id': rid, 'request': {'subtype': sub, **extra}})
    def done(ev):
        body = (ev.get('response') or {}) if ev.get('type') == 'control_response' else {}
        if body.get('request_id') != rid:
            return None
        if body.get('subtype') == 'error':
            raise RuntimeError(str(body.get('error') or 'Claude Code refused the request'))
        return body.get('response') or {}
    return read_until(done)
# Only what the reader needs: the initialize answer also lists every command
# and skill, which can be far longer than a command's output may be.
out = {'events': events}
try:
    init = ask('initialize', hooks=None)
    account = init.get('account') if isinstance(init.get('account'), dict) else {}
    out['init'] = {'account': {'subscriptionType': account.get('subscriptionType')}}
    try:
        usage = ask('get_usage', skip_behaviors=True)
        out['usage'] = {'rate_limits_available': usage.get('rate_limits_available'),
                        'rate_limits': usage.get('rate_limits')}
        if usage.get('rate_limits_available') is False or not isinstance(usage.get('rate_limits'), dict):
            out['usage_error'] = 'Claude Code gave no plan limits for this sign-in.'
    except RuntimeError as exc:
        out['usage_error'] = str(exc)[:300]
    if out.get('usage_error') and ping:
        # One tiny turn: its rate limit events carry the same numbers.
        out['pinged'] = True
        write({'type': 'user', 'message': {'role': 'user', 'content': 'Reply with just: ok'}})
        read_until(lambda ev: True if ev.get('type') == 'result' else None)
    print('COGNITRIX_LIMITS ' + json.dumps(out))
except Exception as exc:
    print('COGNITRIX_LIMITS ' + json.dumps({**out, 'error': str(exc)[:300]}))
finally:
    try:
        p.stdin.close()
    except OSError:
        pass
    p.kill()
""" % {'timeout': PROBE_TIMEOUT}

_sandbox_probing: dict[tuple[str, str], asyncio.Task] = {}


def sandbox_plan_clis(user_id: Any) -> tuple[str, ...]:
    """Harness keys of the CLIs that run on the person's plan in their sandbox."""
    if user_id is None:
        return ()
    try:
        from cognitrix.common import sandbox_plans
        return tuple(sandbox_plans.HARNESS_OF[c] for c in sandbox_plans.PLAN_SIGNINS if sandbox_plans.has(user_id, c))
    except Exception:
        logger.debug("Couldn't read the sandbox plan sign-ins", exc_info=True)
        return ()


def sandbox_owner(user_id: Any) -> str:
    from cognitrix.common.sandbox_plans import person_key
    return person_key(user_id)


def parse_sandbox_claude(output: str) -> dict[str, Any] | None:
    for line in reversed((output or '').splitlines()):
        if line.startswith('COGNITRIX_LIMITS '):
            try:
                value = json.loads(line[len('COGNITRIX_LIMITS '):])
            except ValueError:
                return None
            return value if isinstance(value, dict) else None
    return None


def note_sandbox_claude(owner: str, reading: dict[str, Any], *, still: Any = None) -> bool:
    """Store what the probe in the sandbox printed. ``still``: a check that
    the sign-in the probe ran with is still the saved one (a reading of a
    replaced account is dropped). A reading without numbers keeps the last
    good ones. Returns whether it was stored."""
    plan = _claude_plan(reading.get('init') or {})
    extra: dict[str, Any] = {}
    if reading.get('pinged'):
        extra['pinged_at'] = iso(_now())
    rows: list[dict[str, Any]] = []
    for info in reading.get('events') or []:
        if isinstance(info, dict):
            got, _ = claude_event(info, owner)
            rows += got
    usage = reading.get('usage') if isinstance(reading.get('usage'), dict) else None
    if usage and not reading.get('usage_error') and not reading.get('error'):
        got, scoped = claude_usage(usage)
        if scoped:
            extra['scoped_name'] = scoped
        rows += got
    if rows:
        return note('claude-code', rows, plan=plan or None, source='probe', owner=owner, extra=extra or None,
                    guard=still)
    # No numbers this time: keep the last reading, say why there's no new one.
    return note('claude-code', [], plan=plan or None, owner=owner, extra=extra or None, guard=still,
                error=str(reading.get('error') or reading.get('usage_error') or 'No reading')[:300])


def _ping_due(entry: dict[str, Any], force: bool) -> bool:
    """Whether a probe may spend one tiny turn when usage can't be read."""
    last = parse_time(entry.get('pinged_at'))
    since = (_now() - last).total_seconds() if last else None
    if force:
        return since is None or since > PING_MIN_GAP
    return since is None or since > PING_EVERY


def _probe_sandbox_claude(user_id: Any, force: bool = False) -> None:
    """Runs in a worker thread: the sandbox calls are blocking HTTP/exec."""
    from cognitrix.common import sandbox_plans
    from cognitrix.common import sandbox_work as sw
    from cognitrix.computer.sandbox.client import get_manager

    owner = sandbox_owner(user_id)
    version = sandbox_plans.version(user_id, 'claude')
    env = sandbox_plans.env(user_id, 'claude')  # UnreadableSignIn: shown as the reading's error
    if not env:
        return
    box = get_manager().existing(user_id)
    if box is None:
        return  # not running: don't start a computer just to read a meter
    ping = _ping_due(_entries(owner).get('claude-code') or {}, force)
    # Bound to the computer found running (never woken), and quiet: the
    # reading isn't activity, so the computer still goes idle on time.
    ws = sw.SandboxWork(user_id, None, box=box, quiet=True)
    out = ws.run('python3 - ping' if ping else 'python3 -', None, PROBE_TIMEOUT * 3, env=env,
                 stdin=SANDBOX_CLAUDE_PROBE, label='Plan limits check')
    reading = parse_sandbox_claude(out.get('output') or '')
    if reading is None:
        tail = (out.get('output') or '').strip().splitlines()
        raise RuntimeError((tail[-1][:300] if tail else '') or f"exit code {out.get('exit_code')}")
    note_sandbox_claude(owner, reading, still=lambda: sandbox_plans.version(user_id, 'claude') == version)


def _sandbox_fresh(owner: str, key: str) -> bool:
    entry = _entries(owner).get(key) or {}
    stamp = max([t for t in (parse_time(entry.get('checked_at')), parse_time(entry.get('error_at'))) if t],
                default=None)
    return bool(stamp and (_now() - stamp).total_seconds() < SANDBOX_REFRESH_EVERY)


async def refresh_sandbox(user_id: Any, *, force: bool = False) -> None:
    """Read the limits of the CLIs on the person's plan in their sandbox. Never raises."""
    from starlette.concurrency import run_in_threadpool

    from cognitrix.common import sandbox_plans

    owner = sandbox_owner(user_id)
    tasks = []
    for key in sandbox_plan_clis(user_id):
        probe = _SANDBOX_PROBES.get(key)
        if probe is None or (not force and _sandbox_fresh(owner, key)):
            continue
        running = _sandbox_probing.get((owner, key))
        if running is None or running.done():
            cli = sandbox_plans.SANDBOX_OF[key]
            version = sandbox_plans.version(user_id, cli)

            async def go(k: str = key, c: str = cli, v: str = version, fn: Any = probe) -> None:
                try:
                    await asyncio.wait_for(run_in_threadpool(fn, user_id, force), PROBE_TIMEOUT * 6)
                except Exception as exc:  # noqa: BLE001 - shown as "couldn't check"
                    logger.info('Could not read sandbox %s limits: %s', k, exc)
                    msg = getattr(exc, 'message', '') or str(exc)
                    note(k, [], error=msg[:300] or type(exc).__name__, owner=owner,
                         guard=lambda: sandbox_plans.version(user_id, c) == v)
            running = asyncio.get_running_loop().create_task(go())
            _sandbox_probing[(owner, key)] = running
        tasks.append(running)
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)


def _probe_sandbox_codex(user_id: Any, force: bool = False) -> None:
    """Codex's own rate-limit request, run in the person's sandbox (only when
    it's already running, quietly). A sign-in that's due is renewed on the way."""
    from cognitrix.common import sandbox_plan_logins as logins
    from cognitrix.common import sandbox_plans
    from cognitrix.computer.sandbox.client import get_manager

    owner = sandbox_owner(user_id)
    if not sandbox_plans.has(user_id, 'codex'):
        return
    _, version = sandbox_plans.read(user_id, 'codex')  # UnreadableSignIn: shown as the reading's error
    box = get_manager().existing(user_id)
    if box is None:
        return  # not running: don't start a computer just to read a meter
    done = logins.codex_check(user_id, box=box, quiet=True)
    if done is None:
        return
    still = lambda: sandbox_plans.version(user_id, 'codex') == version  # noqa: E731
    account = done.get('account') if isinstance(done.get('account'), dict) else {}
    limits = done.get('limits') if isinstance(done.get('limits'), dict) else {}
    snap = limits.get('rateLimits') if isinstance(limits.get('rateLimits'), dict) else {}
    rows = codex_windows(snap)
    allowed = limits.get('ordinaryUsageAllowed')
    extra = {'denied': allowed is False} if isinstance(allowed, bool) else None
    plan = codex_plan(snap, {'account': account}) or None
    if rows:
        note('codex', rows, plan=plan, replace=True, source='probe', owner=owner, extra=extra, guard=still)
        return
    why = done.get('error') or account.get('limits_error') or account.get('error') or 'Codex gave no plan limits.'
    note('codex', [], plan=plan, owner=owner, extra=extra, error=str(why)[:300], guard=still)


def gemini_windows(buckets: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Code Assist quota buckets -> one daily window per model (the fuller
    one when a model has several)."""
    rows: dict[str, dict[str, Any]] = {}
    for b in buckets or []:
        model = str(b.get('modelId') or '') if isinstance(b, dict) else ''
        try:
            left = float(b.get('remainingFraction'))
        except (TypeError, ValueError):
            continue
        if not model:
            continue
        w = window('daily_' + _scope(model), f'Daily · {model}', (1 - left) * 100, b.get('resetTime'), 24 * 60,
                   scope=model)
        if w and (w['id'] not in rows or w['used'] > rows[w['id']]['used']):
            rows[w['id']] = w
    return list(rows.values())


def _probe_sandbox_gemini(user_id: Any, force: bool = False) -> None:
    """Gemini CLI's quota, read by the server from Code Assist with the saved
    sign-in: the computer isn't needed (nor woken)."""
    from cognitrix.common import sandbox_plan_logins as logins
    from cognitrix.common import sandbox_plans

    owner = sandbox_owner(user_id)
    _, version = sandbox_plans.read(user_id, 'gemini')
    still = lambda: sandbox_plans.version(user_id, 'gemini') == version  # noqa: E731
    got = logins.gemini_quota(user_id)
    rows = gemini_windows(got.get('buckets') or [])
    if rows:
        note('gemini-cli', rows, plan=got.get('plan') or None, replace=True, source='probe', owner=owner,
             guard=still)
    else:
        note('gemini-cli', [], plan=got.get('plan') or None, owner=owner, guard=still,
             error=str(got.get('error') or 'Gemini CLI gave no limits for this sign-in.')[:300])


_SANDBOX_PROBES = {'claude-code': _probe_sandbox_claude, 'codex': _probe_sandbox_codex,
                   'gemini-cli': _probe_sandbox_gemini}


# --- limit-reached errors -----------------------------------------------------------

_HIT = re.compile(
    r"usage limit|hit your (?:\w+ )?limit|limit reached|out of usage|usage_limit"
    r"|quota (?:exceeded|exhausted)|exhausted your (?:daily )?quota|resource[_ ]exhausted"
    r"|premium request|exceeded your (?:monthly|copilot)",
    re.I)
# A throttle of seconds or a per-minute rate ("Rate limit reached for gpt-5.1
# ... tokens per min (TPM) ... try again in 11.054s") is not the plan running out.
_THROTTLE = re.compile(
    r"per min(?:ute)?\b|\b[TR]PM\b|try again in \d+(?:\.\d+)?\s*s(?:ec(?:ond)?s?)?\b|rate_limit_exceeded", re.I)
_PLAN_WORDS = re.compile(r"usage limit|hit your (?:\w+ )?limit|out of usage|quota|premium request", re.I)
_PIPE_EPOCH = re.compile(r'limit reached\|(\d{9,13})', re.I)
_CLOCK = re.compile(r'\b(?:at|resets?(?: at)?|after)\s+(\d{1,2})(?::(\d{2}))?\s*([ap]\.?m\.?)?', re.I)
_IN = re.compile(r'\bin\s+(?:(\d+)\s*(?:h|hours?))?\s*(?:(\d+)\s*(?:m|min|minutes?))?', re.I)


def limit_hit(text: str) -> bool:
    text = str(text or '')
    if not _HIT.search(text):
        return False
    return not (_THROTTLE.search(text) and not _PLAN_WORDS.search(text))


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


def fallbacks(key: str, model: str, owner_id: str = '') -> dict[str, Any]:
    """What a chat on ``key`` can use while its limit is out:

    * plans: another CLI here whose limits aren't out, and the ChatGPT plan
      when it's connected by this person;
    * api: the same model on an API key the engine holds (or OpenRouter).

    Also whether ``model`` is blocked at all and when it's back (``blocking``),
    so the card shows and promises the same time the queue will use.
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
        first = spec.models[0] if spec.models else ''
        if blocking(other, first)['blocked']:
            continue
        tightest = max((float(w.get('used') or 0) for w in row.get('windows') or []
                        if applies(other, w, first)), default=None)
        plans.append({'provider': other, 'model': first,
                      'label': spec.label, 'plan': row.get('plan') or '',
                      'left': None if tightest is None else round(100 - tightest)})
    if (options.get('chatgpt') or {}).get('has_key') and _chatgpt_is_theirs(owner_id):
        plans.append({'provider': 'chatgpt', 'model': options['chatgpt'].get('default_model') or '',
                      'label': 'ChatGPT plan', 'plan': '', 'left': None})
    api = []
    provider, same = api_model_for(key, model or (harness.HARNESSES[key].models[0] if key in harness.HARNESSES else ''))
    if provider and same and (options.get(provider) or {}).get('has_key'):
        api.append({'provider': provider, 'model': same})
    elif provider and same and (options.get('openrouter') or {}).get('has_key'):
        api.append({'provider': 'openrouter', 'model': f'{provider if provider != "google" else "google"}/{same}'})
    state = blocking(key, model)
    return {'plans': plans, 'api': api, 'blocked': state['blocked'], 'back_at': iso(state['back_at']),
            'window': state['window']}


def _chatgpt_is_theirs(owner_id: str) -> bool:
    """Only the person who connected the ChatGPT plan may spend it (the provider refuses others)."""
    try:
        from cognitrix.providers import chatgpt_plan

        chatgpt_plan.check_owner(owner_id or None)
        return True
    except Exception:  # noqa: BLE001 - someone else's plan, or none
        return False


# --- send when it resets -------------------------------------------------------------
#
# A held message is the chat's failed turn, sent again once the limit resets.
# It is identified by the chat, its ownership generation (a clear or delete
# rotates it) and the turn's place and text, so it goes out only while that
# turn is still unanswered: a fallback that answered it first, a cleared
# chat or an edit all retire it. Items are claimed one at a time under the
# file lock, and removed only once the turn has started.

MAX_WAITING_PER_PERSON = 20
MAX_WAITING = 500
CLAIM_STALE = 10 * 60
MAX_ATTEMPTS = 8


class WaitingFull(Exception):
    """No room to hold another message."""


def add_waiting(*, user_key: str, session_id: str, agent_id: str, text: str, at: datetime,
                provider: str = '', model: str = '', turn: int = -1, generation: int = 0) -> dict[str, Any]:
    item = {'id': uuid.uuid4().hex[:12], 'user_key': user_key, 'session_id': session_id, 'agent_id': agent_id,
            'text': text, 'at': iso(at), 'made': iso(_now()), 'turn': int(turn), 'generation': int(generation),
            'attempts': 0}
    if provider:
        item.update(provider=provider, model=model)  # what the chat was on when held, pinned
    with _locked():
        data = _load()
        rows = [w for w in data.get('waiting') or [] if isinstance(w, dict)
                and not (w.get('session_id') == session_id and w.get('user_key') == user_key
                         and not w.get('claimed'))]
        if sum(1 for w in rows if w.get('user_key') == user_key) >= MAX_WAITING_PER_PERSON:
            raise WaitingFull(f'You already have {MAX_WAITING_PER_PERSON} messages waiting. Cancel one first.')
        if len(rows) >= MAX_WAITING:
            raise WaitingFull('Too many messages are waiting on this server right now. Try again later.')
        rows.append(item)
        data['waiting'] = rows
        _save(data)
    return item


def _public(w: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in w.items() if k in ('id', 'session_id', 'agent_id', 'text', 'at', 'made', 'provider', 'model')}


def waiting_for(user_key: str, session_id: str | None = None) -> list[dict[str, Any]]:
    rows = [w for w in _load().get('waiting') or [] if isinstance(w, dict) and w.get('user_key') == user_key]
    if session_id:
        rows = [w for w in rows if w.get('session_id') == session_id]
    return [_public(w) for w in rows]


def _remove(match) -> int:
    with _locked():
        data = _load()
        rows = [w for w in data.get('waiting') or [] if isinstance(w, dict)]
        kept = [w for w in rows if not match(w)]
        if len(kept) != len(rows):
            data['waiting'] = kept
            _save(data)
        return len(rows) - len(kept)


def cancel_waiting(user_key: str, item_id: str) -> bool:
    """Cancel a held message; False once it has gone out (or was never there)."""
    return bool(_remove(lambda w: w.get('id') == item_id and w.get('user_key') == user_key))


def drop_waiting(session_id: str) -> int:
    """A chat was cleared or deleted: its held messages go with it."""
    return _remove(lambda w: w.get('session_id') == session_id)


def _claim_due(now: datetime) -> list[dict[str, Any]]:
    """Mark due items as claimed by this process and return them. Others skip a
    claimed item unless its claim is old (the process that took it died)."""
    claimed = []
    with _locked():
        data = _load()
        rows = [w for w in data.get('waiting') or [] if isinstance(w, dict)]
        for w in rows:
            if (parse_time(w.get('at')) or now) > now:
                continue
            since = parse_time(w.get('claimed'))
            if since and (now - since).total_seconds() < CLAIM_STALE:
                continue
            w['claimed'] = iso(now)
            claimed.append(dict(w))
        if claimed:
            data['waiting'] = rows
            _save(data)
    return claimed


def _settle(item: dict[str, Any], outcome: str, later: datetime | None = None) -> None:
    """``sent``/``gone``: remove it. ``later``: back in the queue for ``later``."""
    with _locked():
        data = _load()
        rows = [w for w in data.get('waiting') or [] if isinstance(w, dict)]
        for i, w in enumerate(rows):
            if w.get('id') != item.get('id'):
                continue
            if outcome == 'later' and later is not None:
                w.pop('claimed', None)
                w['at'] = iso(later)
            else:
                rows.pop(i)
            break
        data['waiting'] = rows
        _save(data)


def _turn_index(chat: list[dict[str, Any]], turn: int) -> int:
    """The chat index of the person's ``turn``-th message (the rewind count), or -1."""
    seen = -1
    for index, m in enumerate(chat):
        if isinstance(m, dict) and _turn_index_hit(m):
            seen += 1
            if seen == turn:
                return index
    return -1


def _is_upload_note(m: dict[str, Any]) -> bool:
    from cognitrix.media.documents import DOCUMENT_HISTORY_MARKER

    return (str(m.get('role', '')).lower() == 'user'
            and (m.get('type') != 'text' or str(m.get('content') or '').startswith(DOCUMENT_HISTORY_MARKER)))


def failed_turn(chat: list[dict[str, Any]]) -> tuple[int, str] | None:
    """(turn number, text) of the chat's last message when it got no answer
    (nothing after it, or only a failed turn's note), else None."""
    chat = [m for m in chat or [] if isinstance(m, dict)]
    count = -1
    last = None
    for index, m in enumerate(chat):
        if _turn_index_hit(m):
            count += 1
            last = (count, index)
    if last is None:
        return None
    turn, index = last
    for m in chat[index + 1:]:
        role = str(m.get('role', '')).lower()
        if _is_upload_note(m) or role == 'system':
            continue
        if role == 'assistant' and m.get('turn_error'):
            continue
        if role in ('assistant', 'tool'):
            return None  # answered (or it acted: a retry could repeat that)
    return turn, str(chat[index].get('content') or '')


def _turn_index_hit(m: dict[str, Any]) -> bool:
    return (str(m.get('role', '')).lower() == 'user' and m.get('type') == 'text'
            and bool(str(m.get('content') or '').strip()) and not _is_upload_note(m))


async def _send(item: dict[str, Any]) -> tuple[str, datetime | None]:
    """Send one held message. Returns (outcome, when): ``sent``, ``gone`` (no
    longer wanted or allowed), or ``later`` with the time to try again."""
    from cognitrix.agents.access import find_visible_agent
    from cognitrix.session_ownership import OwnershipConflict, OwnershipNotFound, require_active_owned
    from cognitrix.sessions import agent_chats
    from cognitrix.sessions.base import Session

    user_key, sid = str(item.get('user_key') or ''), str(item.get('session_id') or '')
    agent_id = str(item.get('agent_id') or '')
    if not (user_key and sid and agent_id):
        return 'gone', None
    # The same check as a message typed now: an active chat this person owns,
    # on this agent, in the generation it was held in (a clear or delete moved on).
    try:
        binding = await require_active_owned(sid, user_key, agent_id)
    except (OwnershipNotFound, OwnershipConflict):
        return 'gone', None
    if int(getattr(binding, 'generation', 0) or 0) != int(item.get('generation') or 0):
        return 'gone', None
    session = await Session.get(sid)
    agent = await find_visible_agent(user_key, agent_id=agent_id)
    if session is None or agent is None or str(session.agent_id or '') != binding.agent_id \
            or session.task_id or session.run_id:
        return 'gone', None
    if agent_chats.is_running(user_key, sid):
        return 'later', _now() + timedelta(minutes=1)
    provider = str(item.get('provider') or '')
    model = str(item.get('model') or '')
    # A later limit learned since it was held: wait for that one too.
    if provider:
        state = blocking(provider, model)
        if state['blocked'] and state['back_at'] and state['back_at'] > _now():
            return 'later', state['back_at'] + timedelta(minutes=1)
    # Still the same unanswered turn? A fallback may have answered it already.
    chat = list(session.chat or [])
    pending = failed_turn(chat)
    turn = int(item.get('turn', -1))
    if pending is None or pending[0] != turn or pending[1].strip() != str(item.get('text') or '').strip():
        return 'gone', None
    index = _turn_index(chat, turn)
    if index < 0:
        return 'gone', None
    setup = None
    if provider and getattr(agent, 'llm', None) is not None:
        from cognitrix.providers.base import build_turn_llm, turn_llm_override

        own = (str(agent.llm.provider or '').lower(), str(agent.llm.model or ''))
        if (provider.lower(), model) != own:
            picked = build_turn_llm(agent.llm, provider, model)

            def setup() -> None:
                # The model the chat was on when the message was held, not the agent's own now.
                turn_llm_override.set((agent.llm.id, picked))
        else:
            def setup() -> None:
                turn_llm_override.set(None)
    # The failed turn is sent again as itself: its reply note goes, the message
    # (with its uploads) stays and is answered, no second copy is added.
    end = index + 1
    while end < len(chat) and _is_upload_note(chat[end]):
        end += 1
    session.chat = [*chat[:index], {**chat[index], 'resume': True}, *chat[index + 1:end]]
    await session.save()
    agent_chats.run_in_background(user_key, agent, session, str(chat[index].get('content') or ''), setup=setup)
    try:
        from cognitrix.tasks.automation import create_notification

        await create_notification(user_key, f'Sent your message to {agent.name}',
                                  'The usage limit reset, so the message you held went out.', session_id=sid)
    except Exception:  # noqa: BLE001 - the message still went
        logger.debug('No alert for a held message', exc_info=True)
    return 'sent', None


async def deliver_due(now: datetime | None = None) -> None:
    for item in _claim_due(now or _now()):
        try:
            outcome, when = await _send(item)
        except Exception:  # noqa: BLE001 - a passing failure (database...): try again
            attempts = int(item.get('attempts') or 0) + 1
            logger.exception('Could not send a held message (try %s)', attempts)
            if attempts >= MAX_ATTEMPTS:
                _settle(item, 'gone')
                await _tell_failed(item)
                continue
            _bump_attempts(item, attempts)
            outcome, when = 'later', _now() + timedelta(minutes=min(30, 2 ** attempts))
        _settle(item, outcome, when)


def _bump_attempts(item: dict[str, Any], attempts: int) -> None:
    with _locked():
        data = _load()
        for w in data.get('waiting') or []:
            if isinstance(w, dict) and w.get('id') == item.get('id'):
                w['attempts'] = attempts
        _save(data)


async def _tell_failed(item: dict[str, Any]) -> None:
    try:
        from cognitrix.tasks.automation import create_notification

        await create_notification(str(item.get('user_key') or ''), "A held message couldn't be sent",
                                  'It was tried several times after the usage limit reset. Send it again from the chat.',
                                  session_id=str(item.get('session_id') or '') or None)
    except Exception:  # noqa: BLE001
        logger.debug('No alert for a failed held message', exc_info=True)


async def waiting_loop(every: float = 30) -> None:
    """Send held messages once their time comes. Runs with the engine."""
    while True:
        try:
            await deliver_due()
        except Exception:  # noqa: BLE001
            logger.exception('Held message check failed')
        await asyncio.sleep(every)
