"""Start a task when something it watches changes.

Four kinds of ``TaskTrigger`` that nothing calls us about, so the scheduler
looks on a timer and stores what changed as a ``TriggerEvent`` (from there it
is handled like a webhook: one run, the event as untrusted data):

* ``page``: a web page. ``source_id`` is the address, ``match`` an optional
  CSS selector (or plain text: only the lines that contain it). The event
  carries the lines that were added and removed, not the whole page.
* ``feed``: an RSS or Atom feed (a YouTube channel address is turned into
  its feed). The event lists the new items.
* ``folder``: a folder on this computer or server, inside the folders people
  may add (``common/folders.py``). ``match`` is an optional file pattern
  (``*.pdf``). The event lists new and changed files.
* ``calendar``: an event in the owner's connected Google or Outlook calendar is about
  to start. ``match`` is optional text in the event's title; ``lead`` is how
  many minutes before the start.

The first look only records what is there: nothing that already existed
starts a run. ``cursor`` holds what was seen (JSON).
"""
from __future__ import annotations

import asyncio
import difflib
import fnmatch
import hashlib
import json
import logging
import os
import re
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from cognitrix.tasks.automation import (
    EVENT_MAX_BYTES,
    FMT,
    MATCH_MAX_CHARS,
    MAX_PENDING_EVENTS,
    PENDING,
    TaskTrigger,
    TriggerEvent,
    utcnow,
)

logger = logging.getLogger('cognitrix.log')

PAGE, FEED, FOLDER, CALENDAR = 'page', 'feed', 'folder', 'calendar'
WATCH_KINDS = (PAGE, FEED, FOLDER, CALENDAR)
DEFAULT_MINUTES = {PAGE: 30, FEED: 15, FOLDER: 1, CALENDAR: 2}
MIN_MINUTES = {PAGE: 5, FEED: 5, FOLDER: 1, CALENDAR: 1}
MAX_MINUTES = 7 * 24 * 60
DEFAULT_LEAD, MAX_LEAD = 10, 24 * 60
PAGE_TEXT_MAX = 60_000
DIFF_LINES_MAX = 60
SEEN_MAX = 300
FEED_ITEMS_MAX = 2000
CALENDAR_LOOK_BACK_HOURS = 6
WRITING = 'writing'
ITEMS_MAX = 10
FILES_MAX = 5_000
FILES_LISTED = 25
LABELS = {PAGE: 'Page change', FEED: 'New feed item', FOLDER: 'Folder change', CALENDAR: 'Event about to start'}


class WatchError(Exception):
    """A check failed; the message is shown to the trigger's owner."""


# ------------------------------------------------------------------ settings

def state_of(trigger: TaskTrigger) -> dict[str, Any]:
    try:
        data = json.loads(trigger.cursor or '{}')
    except ValueError:
        data = {}
    return data if isinstance(data, dict) else {}


def minutes_of(trigger: TaskTrigger) -> int:
    kind = trigger.kind
    try:
        value = int(getattr(trigger, 'every_minutes', None) or DEFAULT_MINUTES.get(kind, 15))
    except (TypeError, ValueError):
        value = DEFAULT_MINUTES.get(kind, 15)
    return max(MIN_MINUTES.get(kind, 1), min(value, MAX_MINUTES))


def clean_minutes(kind: str, value: Any) -> int:
    try:
        number = int(value or 0)
    except (TypeError, ValueError):
        number = 0
    if number <= 0:
        return DEFAULT_MINUTES[kind]
    return max(MIN_MINUTES[kind], min(number, MAX_MINUTES))


def clean_lead(value: Any) -> int:
    try:
        number = int(value or 0)
    except (TypeError, ValueError):
        number = 0
    return max(1, min(number or DEFAULT_LEAD, MAX_LEAD))


def youtube_feed(url: str) -> str:
    """A YouTube channel or playlist address as its feed address ('' when it is neither)."""
    parsed = urlparse(url)
    host = (parsed.hostname or '').lower().removeprefix('www.').removeprefix('m.')
    if host != 'youtube.com':
        return ''
    if parsed.path.startswith('/feeds/'):
        return url
    found = re.match(r'^/channel/(UC[\w-]{10,})', parsed.path)
    if found:
        return f'https://www.youtube.com/feeds/videos.xml?channel_id={found.group(1)}'
    playlist = parse_qs(parsed.query).get('list', [''])[0]
    if parsed.path == '/playlist' and playlist:
        return f'https://www.youtube.com/feeds/videos.xml?playlist_id={playlist}'
    return ''


def clean_target(kind: str, target: str) -> str:
    """Check what a person typed for a new trigger. Raises WatchError in words."""
    from cognitrix.knowledge.web import WebError, normalize_url

    target = str(target or '').strip()
    if kind in (PAGE, FEED):
        try:
            url = normalize_url(target)
        except WebError as exc:
            raise WatchError(str(exc)) from None
        if kind == FEED:
            return youtube_feed(url) or url
        return url
    if kind == FOLDER:
        from cognitrix.common.folders import FolderError, validate_folder

        try:
            return validate_folder(target).path
        except FolderError as exc:
            raise WatchError(str(exc)) from None
    return ''


# ---------------------------------------------------------------------- page

async def _fetch(url: str) -> tuple[str, bytes]:
    from cognitrix.knowledge import web

    try:
        async with web._client() as client:
            _final, kind, body = await web._get(client, url)
    except web.WebError as exc:
        raise WatchError(str(exc)) from None
    except Exception as exc:
        raise WatchError(f"Couldn't reach {urlparse(url).hostname or 'the site'}.") from exc
    return kind, body


def page_text(url: str, kind: str, body: bytes, match: str = '') -> str:
    """The part of the page being watched, as plain lines."""
    from cognitrix.knowledge import web

    match = (match or '').strip()
    text = ''
    is_html = 'html' in kind or body.lstrip()[:1] == b'<'
    if is_html and match:
        try:
            from bs4 import BeautifulSoup

            soup = BeautifulSoup(web._decode(body), 'html.parser')
            picked = soup.select(match)
        except Exception:
            picked = None  # not a selector: treated as plain text below
        if picked:
            text = '\n'.join(node.get_text('\n', strip=True) for node in picked)
            match = ''
        elif picked is not None and re.search(r'[.#\[>]', match):
            raise WatchError(f'Nothing on the page matches "{match}".')
    if not text:
        if is_html:
            page, _links = web.page_from(url, kind or 'text/html', body)
            text = page.text
        else:
            text = web._decode(body)
    lines = [re.sub(r'\s+', ' ', line).strip() for line in text.splitlines()]
    lines = [line for line in lines if line]
    if match:
        lines = [line for line in lines if match.lower() in line.lower()]
    return '\n'.join(lines)[:PAGE_TEXT_MAX]


def text_changes(before: str, after: str) -> dict[str, list[str]]:
    old, new = before.splitlines(), after.splitlines()
    added: list[str] = []
    removed: list[str] = []
    for line in difflib.ndiff(old, new):
        if line.startswith('+ '):
            added.append(line[2:][:400])
        elif line.startswith('- '):
            removed.append(line[2:][:400])
    return {'added': added, 'removed': removed}


async def _check_page(trigger: TaskTrigger, state: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any] | None]:
    url = str(trigger.source_id or '')
    kind, body = await _fetch(url)
    text = page_text(url, kind, body, trigger.match or '')
    digest = hashlib.sha256(text.encode('utf-8')).hexdigest()
    fresh = {'hash': digest, 'text': text}
    if 'hash' not in state or state.get('hash') == digest:
        return fresh, None
    changes = text_changes(str(state.get('text') or ''), text)
    if not changes['added'] and not changes['removed']:
        return fresh, None
    more = max(0, len(changes['added']) - DIFF_LINES_MAX) + max(0, len(changes['removed']) - DIFF_LINES_MAX)
    event: dict[str, Any] = {
        'page': url,
        'watching': trigger.match or 'the whole page',
        'added': changes['added'][:DIFF_LINES_MAX],
        'removed': changes['removed'][:DIFF_LINES_MAX],
    }
    if more:
        event['more_lines_not_listed'] = more
    return fresh, event


# ---------------------------------------------------------------------- feed

def _local(tag: str) -> str:
    return tag.rsplit('}', 1)[-1].lower()


def feed_items(body: bytes) -> list[dict[str, str]]:
    """Items of an RSS or Atom feed, newest first as the feed lists them."""
    from xml.etree import ElementTree

    head = body[:2000].lower()
    if b'<!doctype' in head and b'<!entity' in body.lower() or b'<!entity' in head:
        raise WatchError("That feed uses a feature that isn't allowed.")
    try:
        root = ElementTree.fromstring(body)
    except ElementTree.ParseError:
        raise WatchError("That address isn't an RSS or Atom feed.") from None
    items: list[dict[str, str]] = []
    for node in root.iter():
        if _local(node.tag) not in ('item', 'entry'):
            continue
        fields: dict[str, str] = {}
        for child in node:
            name = _local(child.tag)
            value = (child.text or '').strip()
            if name == 'link':
                value = value or str(child.attrib.get('href') or '')
                if child.attrib.get('rel') not in (None, 'alternate') and fields.get('link'):
                    continue
            if name in ('title', 'link', 'guid', 'id', 'pubdate', 'published', 'updated', 'author',
                        'description', 'summary') and value and name not in fields:
                fields[name] = value
            elif name == 'author' and 'author' not in fields:
                names = [(sub.text or '').strip() for sub in child if _local(sub.tag) == 'name']
                if names and names[0]:
                    fields['author'] = names[0]
        key = fields.get('guid') or fields.get('id') or fields.get('link') or fields.get('title') or ''
        if not key:
            continue
        summary = re.sub(r'<[^>]+>', ' ', fields.get('description') or fields.get('summary') or '')
        items.append({
            'id': hashlib.sha256(key.encode('utf-8')).hexdigest()[:16],
            'title': fields.get('title', '')[:300],
            'link': fields.get('link', '')[:600],
            'date': (fields.get('pubdate') or fields.get('published') or fields.get('updated') or '')[:60],
            'author': fields.get('author', '')[:120],
            'summary': re.sub(r'\s+', ' ', summary).strip()[:300],
        })
    if not items and _local(root.tag) not in ('rss', 'feed', 'rdf'):
        raise WatchError("That address isn't an RSS or Atom feed.")
    return items


async def _check_feed(trigger: TaskTrigger, state: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any] | None]:
    url = str(trigger.source_id or '')
    _kind, body = await _fetch(url)
    # Only the first FEED_ITEMS_MAX items are looked at, and every one of them
    # is remembered: remembering fewer than are compared would make the oldest
    # items of a long, unchanged feed look new on every check.
    items = feed_items(body)[:FEED_ITEMS_MAX]
    seen = [str(x) for x in state.get('seen') or []]
    known = set(seen)
    current = [item['id'] for item in items]
    listed = set(current)
    # Plus some that dropped off the feed, in case it lists them again.
    fresh = {'seen': current + [s for s in seen if s not in listed][:SEEN_MAX]}
    if 'seen' not in state:
        return fresh, None
    match = (trigger.match or '').strip().lower()
    new = [item for item in items if item['id'] not in known]
    if match:
        new = [item for item in new if match in item['title'].lower() or match in item['summary'].lower()]
    if not new:
        return fresh, None
    event: dict[str, Any] = {'feed': url, 'new_items': [
        {k: v for k, v in item.items() if k != 'id' and v} for item in new[:ITEMS_MAX]]}
    if len(new) > ITEMS_MAX:
        event['more_not_listed'] = len(new) - ITEMS_MAX
    return fresh, event


# -------------------------------------------------------------------- folder

def scan_folder(root: str, pattern: str = '') -> dict[str, list[float]]:
    """{relative path: [modified, size]} for the files under ``root``."""
    from cognitrix.common.folders import is_blocked

    base = Path(root)
    if not base.is_dir():
        raise WatchError(f"The folder {root} isn't there any more.")
    patterns = [p.strip().lower() for p in re.split(r'[,;]', pattern or '') if p.strip()]
    found: dict[str, list[float]] = {}
    for folder, dirs, files in os.walk(base):
        dirs[:] = [d for d in dirs if not d.startswith('.') and d not in ('node_modules', '__pycache__')
                   and not is_blocked(Path(folder) / d)]
        for name in files:
            if name.startswith('.') or name.endswith(('.tmp', '.part', '.crdownload')):
                continue
            if patterns and not any(fnmatch.fnmatch(name.lower(), p) for p in patterns):
                continue
            path = Path(folder) / name
            try:
                info = path.stat()
            except OSError:
                continue
            found[path.relative_to(base).as_posix()] = [round(info.st_mtime, 2), info.st_size]
            if len(found) >= FILES_MAX:
                return found
    return found


async def _check_folder(trigger: TaskTrigger, state: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any] | None]:
    from cognitrix.common.folders import FolderError, validate_folder

    root = str(trigger.source_id or '')
    try:
        validate_folder(root)
    except FolderError as exc:
        raise WatchError(str(exc)) from None
    files = await asyncio.to_thread(scan_folder, root, trigger.match or '')
    before = state.get('files')
    if not isinstance(before, dict):
        return {'files': files, 'pending': {}}, None
    # A file is reported once it has stayed the same for one look, so a
    # download or a save in progress doesn't start a run on half a file.
    pending = state.get('pending') if isinstance(state.get('pending'), dict) else {}
    baseline = {path: info for path, info in before.items() if path in files}
    still: dict[str, list[float]] = {}
    new: list[str] = []
    changed: list[str] = []
    for path, info in files.items():
        if before.get(path) == info:
            continue
        if pending.get(path) == info:
            (changed if path in before else new).append(path)
            baseline[path] = info
        else:
            still[path] = info
    fresh = {'files': baseline, 'pending': still}
    if not new and not changed:
        return fresh, None
    event: dict[str, Any] = {
        'folder': root,
        'new_files': sorted(new)[:FILES_LISTED],
        'changed_files': sorted(changed)[:FILES_LISTED],
    }
    more = len(new) + len(changed) - len(event['new_files']) - len(event['changed_files'])
    if more > 0:
        event['more_not_listed'] = more
    return fresh, event


# ------------------------------------------------------------------ calendar

async def _check_calendar(trigger: TaskTrigger, state: dict[str, Any], now: datetime
                          ) -> tuple[dict[str, Any], dict[str, Any] | None]:
    import httpx

    from cognitrix.mcp import oauth
    from cognitrix.meetings import calendar_calls as cal

    row = await cal.calendar_connection(str(trigger.owner_id or ''))
    if row is None:
        raise WatchError('No calendar is connected. Connect Google Calendar or Outlook Calendar in Settings › '
                         'Connected apps.')
    label = cal.calendar_label(row)
    try:
        token = await oauth.access_token(row)
    except oauth.ReconnectNeeded:
        raise WatchError(f'{label} needs reconnecting in Settings › Connected apps.') from None
    except httpx.HTTPError:
        raise WatchError(f"Couldn't reach {label} to renew its sign-in.") from None
    lead = clean_lead(state.get('lead'))
    # Look at least one check ahead: with a lead shorter than the time between
    # checks, an event could start in the gap and never be seen in time.
    ahead = max(lead, minutes_of(trigger))
    # And back to the last look, for anything that look had no room to send.
    since = now
    try:
        last = datetime.strptime(str(state.get('at') or ''), FMT)
        if now - timedelta(hours=CALENDAR_LOOK_BACK_HOURS) <= last < now:
            since = last
    except ValueError:
        pass
    try:
        events = await cal.upcoming_events(token, since, hours=max(1, (ahead + 59) // 60 + 1), app=getattr(row, 'catalog_id', None))
    except cal.CalendarError as exc:
        raise WatchError(str(exc)) from None
    told = [str(x) for x in state.get('told') or []]
    match = (trigger.match or '').strip().lower()
    due: list[tuple[datetime, str, dict[str, Any]]] = []
    for event in events:
        if event.get('status') == 'cancelled':
            continue
        start = cal._utc(event.get('start'))
        if start is None:
            continue  # all-day events have no start time
        start = start.replace(tzinfo=None) if start.tzinfo else start
        if not since <= start <= now + timedelta(minutes=ahead):
            continue
        title = str(event.get('summary') or '')
        if match and match not in title.lower():
            continue
        key = f"{event.get('id')}@{start.strftime(FMT)}"
        if key in told:
            continue
        due.append((start, key, {
            'title': title[:300], 'starts_utc': start.strftime(FMT),
            'minutes_until_start': max(0, int((start - now).total_seconds() // 60)),
            'location': str(event.get('location') or '')[:300],
            'call_link': cal.call_link(event),
            'description': str(event.get('description') or '')[:1500],
        }))
    due.sort(key=lambda row: row[0])
    account = str(getattr(row, 'account', '') or '')

    def packed(rows: list[tuple[datetime, str, dict[str, Any]]]) -> dict[str, Any]:
        return {'calendar': account, 'starting_soon': [item for _start, _key, item in rows]}

    # Only what is sent counts as told: the rest goes out on the next look.
    sent = due[:ITEMS_MAX]
    while len(sent) > 1 and len(json.dumps(packed(sent), ensure_ascii=False).encode('utf-8')) > EVENT_MAX_BYTES - 200:
        sent.pop()
    fresh = {'lead': lead, 'at': now.strftime(FMT), 'told': (told + [key for _start, key, _item in sent])[-SEEN_MAX:]}
    if not sent:
        return fresh, None
    return fresh, packed(sent)


# ----------------------------------------------------------------- the check

def _payload(event: dict[str, Any]) -> str:
    text = json.dumps(event, ensure_ascii=False)
    lists = [key for key, value in event.items() if isinstance(value, list)]
    while len(text.encode('utf-8')) > EVENT_MAX_BYTES and any(event[key] for key in lists):
        longest = max(lists, key=lambda key: len(event[key]))
        event[longest] = event[longest][:-1]
        event['more_not_listed'] = int(event.get('more_not_listed') or 0) + 1
        text = json.dumps(event, ensure_ascii=False)
    return text


async def check_now(trigger: TaskTrigger, now: datetime | None = None) -> bool:
    """Look once. True when an event was queued."""
    now = now or utcnow()
    state = state_of(trigger)
    # A look that stored its event but not what it had seen (see below) left a
    # note: carry on from what that event already reported, so the same change
    # is not sent twice. Without the event, the note is dropped.
    writing = state.pop(WRITING, None)
    if isinstance(writing, dict) and writing.get('mark') and isinstance(writing.get('next'), dict):
        if await _event_stored(trigger, str(writing['mark'])):
            state = writing['next']
    if trigger.kind == PAGE:
        fresh, event = await _check_page(trigger, state)
    elif trigger.kind == FEED:
        fresh, event = await _check_feed(trigger, state)
    elif trigger.kind == FOLDER:
        fresh, event = await _check_folder(trigger, state)
    elif trigger.kind == CALENDAR:
        fresh, event = await _check_calendar(trigger, state, now)
    else:
        return False
    if event is not None:
        waiting = await TriggerEvent.find({'task_id': trigger.task_id, 'status': PENDING}) or []
        if len(waiting) >= MAX_PENDING_EVENTS:
            # The old state stays, so the change is seen again next time.
            raise WatchError('Too many events are waiting for this task; changes will be picked up once they have run.')
        # Two writes can't happen as one, so the first is a note of what is
        # about to be stored: if the last write fails, the next look finds the
        # event by its mark and does not queue the change again.
        mark = uuid.uuid4().hex
        event['watch_ref'] = mark
        await TaskTrigger.update_many({'id': trigger.id}, {'cursor': json.dumps(
            {**state, WRITING: {'mark': mark, 'next': fresh}}, ensure_ascii=False)})
        await TriggerEvent(
            trigger_id=str(trigger.id), task_id=str(trigger.task_id), payload=_payload(event),
            content_type='application/json', received_at=now.strftime(FMT),
        ).save()
    cursor = json.dumps(fresh, ensure_ascii=False)
    await TaskTrigger.update_many({'id': trigger.id}, {'cursor': cursor, 'error': None})
    trigger.cursor = cursor
    return event is not None


async def _event_stored(trigger: TaskTrigger, mark: str) -> bool:
    try:
        rows = await TriggerEvent.find({'trigger_id': str(trigger.id)}) or []
    except Exception:
        return False
    return any(mark in str(row.payload or '') for row in rows)


async def poll_watch_triggers(now: datetime | None = None) -> int:
    """Check every page, feed, folder and calendar trigger that is due."""
    now = now or utcnow()
    if now.tzinfo:
        now = now.astimezone(UTC).replace(tzinfo=None)
    stamp = now.strftime(FMT)
    queued = 0
    from cognitrix.devices import homes
    from cognitrix.tasks.base import Task
    from cognitrix.tasks.trigger_service import poll_due_at, poll_here, still_allowed

    for kind in WATCH_KINDS:
        try:
            triggers = await TaskTrigger.find({'kind': kind}) or []
        except Exception as exc:
            if 'no such table' in str(exc).lower():
                return 0
            raise
        for trigger in triggers:
            interval = timedelta(minutes=minutes_of(trigger))
            if not trigger.enabled or not homes.ready(owner=trigger.owner_id or ''):
                continue
            due = poll_due_at(trigger, interval)
            if trigger.checked_at and due > now:
                continue
            task = await Task.get(trigger.task_id)
            if task is None and homes.owns_group(trigger.owner_id):
                continue  # its task may not have reached this device yet
            if task is None or task.deleted_at:
                await TaskTrigger.update_many({'id': trigger.id}, {'enabled': False})
                continue
            if not poll_here(trigger, task, due, now):
                continue
            if not await still_allowed(trigger, task):
                continue  # paused: whoever set it up may not look any more
            claim: dict[str, Any] = {'id': trigger.id}
            if trigger.checked_at is not None:
                claim['checked_at'] = trigger.checked_at
            if await TaskTrigger.update_many(claim, {'checked_at': stamp}) != 1:
                continue
            try:
                queued += 1 if await check_now(trigger, now) else 0
            except WatchError as exc:
                if str(exc) != (trigger.error or ''):
                    await TaskTrigger.update_many({'id': trigger.id}, {'error': str(exc)[:300]})
            except Exception:
                logger.exception('Watch check failed for trigger %s', trigger.id)
    return queued


def describe(trigger: TaskTrigger) -> dict[str, Any]:
    """Extra fields for the API view of a watch trigger."""
    if trigger.kind not in WATCH_KINDS:
        return {}
    out: dict[str, Any] = {'target': trigger.source_id or '', 'every_minutes': minutes_of(trigger)}
    if trigger.kind == CALENDAR:
        out['lead_minutes'] = clean_lead(state_of(trigger).get('lead'))
    return out


__all__ = ['WATCH_KINDS', 'WatchError', 'check_now', 'clean_lead', 'clean_minutes', 'clean_target',
           'describe', 'poll_watch_triggers', 'MATCH_MAX_CHARS']
