"""Triggers that watch a page, a feed, a folder or the calendar."""
import json
import os
import time
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from cognitrix.tasks import watch_triggers as watch
from cognitrix.tasks.automation import PENDING, TaskTrigger, TriggerEvent, automation_brief
from cognitrix.tasks.base import Task

NOW = datetime(2030, 6, 1, 12, 0, 0)


@pytest.fixture
async def db(tmp_path):
    from odbms import DBMS

    from cognitrix.config import _patch_odbms_sqlite

    db_file = str(tmp_path / 'watch.db')
    if hasattr(DBMS, 'initialize_async'):
        await DBMS.initialize_async('sqlite', database=db_file)
    else:
        DBMS.initialize('sqlite', database=db_file)
    _patch_odbms_sqlite()
    for model in (Task, TaskTrigger, TriggerEvent):
        create = getattr(model, '_create_table_async', None) or model.create_table
        await create()


async def _trigger(kind, target='', **kw):
    task = Task(title='watch', description='watch', owner_id='u1', assigned_agents=['a1'])
    await task.save()
    trigger = TaskTrigger(task_id=str(task.id), owner_id='u1', kind=kind, token_hash='x', source_id=target, **kw)
    await trigger.save()
    return trigger


async def _events(trigger):
    rows = await TriggerEvent.find({'trigger_id': str(trigger.id), 'status': PENDING}) or []
    return [json.loads(row.payload) for row in rows]


def _serve(monkeypatch, pages):
    async def fetch(url):
        kind, body = pages[url]
        return kind, body.encode()
    monkeypatch.setattr(watch, '_fetch', fetch)


PAGE = '<html><body><h1>Shop</h1><div class="price">Price: {price}</div><p>Updated {n}</p></body></html>'


@pytest.mark.asyncio
async def test_page_change_sends_only_what_changed(db, monkeypatch):
    pages = {'https://shop.test/x': ('text/html', PAGE.format(price='$10', n=1))}
    _serve(monkeypatch, pages)
    trigger = await _trigger(watch.PAGE, 'https://shop.test/x')
    assert not await watch.check_now(trigger, NOW), 'the first look only records the page'
    assert not await watch.check_now(trigger, NOW)
    pages['https://shop.test/x'] = ('text/html', PAGE.format(price='$8', n=1))
    assert await watch.check_now(trigger, NOW)
    (event,) = await _events(trigger)
    assert event['added'] == ['Price: $8'] and event['removed'] == ['Price: $10']


@pytest.mark.asyncio
async def test_page_selector_ignores_the_rest(db, monkeypatch):
    pages = {'https://shop.test/x': ('text/html', PAGE.format(price='$10', n=1))}
    _serve(monkeypatch, pages)
    trigger = await _trigger(watch.PAGE, 'https://shop.test/x', match='.price')
    await watch.check_now(trigger, NOW)
    pages['https://shop.test/x'] = ('text/html', PAGE.format(price='$10', n=2))
    assert not await watch.check_now(trigger, NOW)
    pages['https://shop.test/x'] = ('text/html', PAGE.format(price='$9', n=3))
    assert await watch.check_now(trigger, NOW)
    missing = await _trigger(watch.PAGE, 'https://shop.test/x', match='#nothing')
    with pytest.raises(watch.WatchError):
        await watch.check_now(missing, NOW)


RSS = '<rss><channel><title>Blog</title>{items}</channel></rss>'
ITEM = '<item><title>{t}</title><link>https://blog.test/{t}</link><guid>{t}</guid><description>&lt;p&gt;About {t}&lt;/p&gt;</description></item>'


@pytest.mark.asyncio
async def test_feed_lists_new_items_once(db, monkeypatch):
    pages = {'https://blog.test/feed': ('application/rss+xml', RSS.format(items=ITEM.format(t='one')))}
    _serve(monkeypatch, pages)
    trigger = await _trigger(watch.FEED, 'https://blog.test/feed')
    assert not await watch.check_now(trigger, NOW)
    pages['https://blog.test/feed'] = ('application/rss+xml', RSS.format(items=ITEM.format(t='two') + ITEM.format(t='one')))
    assert await watch.check_now(trigger, NOW)
    assert not await watch.check_now(trigger, NOW)
    (event,) = await _events(trigger)
    assert event['new_items'] == [{'title': 'two', 'link': 'https://blog.test/two', 'summary': 'About two'}]


def test_atom_and_youtube():
    atom = (b'<feed xmlns="http://www.w3.org/2005/Atom"><entry><id>yt:1</id><title>Video</title>'
            b'<link rel="alternate" href="https://youtu.be/1"/><author><name>Ama</name></author></entry></feed>')
    (item,) = watch.feed_items(atom)
    assert (item['title'], item['link'], item['author']) == ('Video', 'https://youtu.be/1', 'Ama')
    assert watch.youtube_feed('https://www.youtube.com/channel/UCabcdefghijklmnop') == \
        'https://www.youtube.com/feeds/videos.xml?channel_id=UCabcdefghijklmnop'
    assert watch.youtube_feed('https://example.com/feed') == ''
    with pytest.raises(watch.WatchError):
        watch.feed_items(b'<html><body>no</body></html>')
    with pytest.raises(watch.WatchError):
        watch.feed_items(b'<!DOCTYPE x [<!ENTITY a "b">]><rss></rss>')


@pytest.mark.asyncio
async def test_folder_reports_a_file_once_it_stops_changing(db, tmp_path, monkeypatch):
    from cognitrix.common import folders

    inbox = tmp_path / 'inbox'
    inbox.mkdir()
    (inbox / 'old.pdf').write_text('old')
    monkeypatch.setattr(folders, 'allowed_roots', lambda: None)
    trigger = await _trigger(watch.FOLDER, str(inbox), match='*.pdf')
    assert not await watch.check_now(trigger, NOW)
    (inbox / 'new.pdf').write_text('half')
    (inbox / 'notes.txt').write_text('not a pdf')
    assert not await watch.check_now(trigger, NOW), 'seen for the first time: might still be downloading'
    (inbox / 'new.pdf').write_text('whole file')
    os.utime(inbox / 'new.pdf', (time.time() + 5, time.time() + 5))
    assert not await watch.check_now(trigger, NOW), 'it changed again'
    assert await watch.check_now(trigger, NOW)
    assert not await watch.check_now(trigger, NOW)
    (event,) = await _events(trigger)
    assert event['new_files'] == ['new.pdf'] and event['changed_files'] == []


@pytest.mark.asyncio
async def test_calendar_event_about_to_start(db, monkeypatch):
    from cognitrix.mcp import oauth
    from cognitrix.meetings import calendar_calls as cal

    def at(minutes):
        return {'dateTime': (NOW + timedelta(minutes=minutes)).strftime('%Y-%m-%dT%H:%M:%SZ')}

    events = [
        {'id': 'e1', 'summary': 'Standup', 'start': at(8)},
        {'id': 'e2', 'summary': 'Lunch', 'start': at(50)},
        {'id': 'e3', 'summary': 'Holiday', 'start': {'date': '2030-06-01'}},
    ]

    async def connection(user_id):
        return SimpleNamespace(account='me@example.com', status='connected')

    async def token(row):
        return 't'

    async def upcoming(tok, now, hours=1, app=None):
        return events

    monkeypatch.setattr(cal, 'calendar_connection', connection)
    monkeypatch.setattr(oauth, 'access_token', token)
    monkeypatch.setattr(cal, 'upcoming_events', upcoming)
    trigger = await _trigger(watch.CALENDAR, cursor=json.dumps({'lead': 10}))
    assert await watch.check_now(trigger, NOW)
    assert not await watch.check_now(trigger, NOW), 'told once per event'
    (event,) = await _events(trigger)
    assert [e['title'] for e in event['starting_soon']] == ['Standup']
    assert event['starting_soon'][0]['minutes_until_start'] == 8


@pytest.mark.asyncio
async def test_poll_respects_the_interval_and_keeps_errors(db, monkeypatch):
    pages = {'https://shop.test/x': ('text/html', PAGE.format(price='$10', n=1))}
    _serve(monkeypatch, pages)
    trigger = await _trigger(watch.PAGE, 'https://shop.test/x', every_minutes=30)
    assert await watch.poll_watch_triggers(NOW) == 0
    pages['https://shop.test/x'] = ('text/html', PAGE.format(price='$7', n=1))
    assert await watch.poll_watch_triggers(NOW + timedelta(minutes=10)) == 0, 'not due yet'
    assert await watch.poll_watch_triggers(NOW + timedelta(minutes=31)) == 1

    async def broken(url):
        raise watch.WatchError('The site answered with an error (500)')
    monkeypatch.setattr(watch, '_fetch', broken)
    await watch.poll_watch_triggers(NOW + timedelta(minutes=62))
    assert (await TaskTrigger.get(trigger.id)).error == 'The site answered with an error (500)'


@pytest.mark.asyncio
async def test_run_brief_says_what_changed(db, monkeypatch):
    pages = {'https://shop.test/x': ('text/html', PAGE.format(price='$10', n=1))}
    _serve(monkeypatch, pages)
    trigger = await _trigger(watch.PAGE, 'https://shop.test/x')
    await watch.check_now(trigger, NOW)
    pages['https://shop.test/x'] = ('text/html', PAGE.format(price='$8', n=1))
    await watch.check_now(trigger, NOW)
    (row,) = await TriggerEvent.find({'trigger_id': str(trigger.id)})
    task = await Task.get(trigger.task_id)
    run = SimpleNamespace(trigger_kind='watch', trigger_note='Price', trigger_event_id=row.id)
    brief = await automation_brief(task, run)
    assert 'a web page this task watches changed' in brief and 'Price: $8' in brief


@pytest.mark.asyncio
async def test_a_long_unchanged_feed_never_looks_new(db, monkeypatch):
    items = ''.join(ITEM.format(t=f'post{n}') for n in range(watch.SEEN_MAX + 40))
    pages = {'https://blog.test/feed': ('application/rss+xml', RSS.format(items=items))}
    _serve(monkeypatch, pages)
    trigger = await _trigger(watch.FEED, 'https://blog.test/feed')
    for _ in range(3):
        assert not await watch.check_now(trigger, NOW)
    pages['https://blog.test/feed'] = ('application/rss+xml', RSS.format(items=ITEM.format(t='fresh') + items))
    assert await watch.check_now(trigger, NOW)
    (event,) = await _events(trigger)
    assert [i['title'] for i in event['new_items']] == ['fresh']


def _calendar(monkeypatch, events):
    from cognitrix.mcp import oauth
    from cognitrix.meetings import calendar_calls as cal

    async def connection(user_id):
        return SimpleNamespace(account='me@example.com', status='connected')

    async def token(row):
        return 't'

    async def upcoming(tok, now, hours=1, app=None):
        return events

    monkeypatch.setattr(cal, 'calendar_connection', connection)
    monkeypatch.setattr(oauth, 'access_token', token)
    monkeypatch.setattr(cal, 'upcoming_events', upcoming)


def _at(minutes=0, seconds=0):
    return {'dateTime': (NOW + timedelta(minutes=minutes, seconds=seconds)).strftime('%Y-%m-%dT%H:%M:%SZ')}


@pytest.mark.asyncio
async def test_calendar_event_between_two_looks_is_not_missed(db, monkeypatch):
    events = []
    _calendar(monkeypatch, events)
    trigger = await _trigger(watch.CALENDAR, cursor=json.dumps({'lead': 1}), every_minutes=2)
    assert not await watch.check_now(trigger, NOW)
    # Added after that look, starting before the next one: found when the next look reaches back.
    events.append({'id': 'e1', 'summary': 'Quick sync', 'start': _at(seconds=90)})
    assert await watch.check_now(trigger, NOW + timedelta(minutes=2))
    # Known before a look, 90 seconds off with a one minute lead: told on that look, not after it started.
    events.append({'id': 'e2', 'summary': 'Review', 'start': _at(minutes=3, seconds=30)})
    assert await watch.check_now(trigger, NOW + timedelta(minutes=2, seconds=10))
    assert [e['starting_soon'][0]['title'] for e in await _events(trigger)] == ['Quick sync', 'Review']


@pytest.mark.asyncio
async def test_calendar_events_that_did_not_fit_go_out_next(db, monkeypatch):
    _calendar(monkeypatch, [{'id': f'e{n}', 'summary': f'Call {n}', 'start': _at(5)} for n in range(11)])
    trigger = await _trigger(watch.CALENDAR, cursor=json.dumps({'lead': 10}))
    assert await watch.check_now(trigger, NOW)
    assert await watch.check_now(trigger, NOW + timedelta(minutes=1))
    assert not await watch.check_now(trigger, NOW + timedelta(minutes=2))
    first, second = await _events(trigger)
    titles = [e['title'] for e in first['starting_soon']] + [e['title'] for e in second['starting_soon']]
    assert len(first['starting_soon']) == 10 and sorted(titles) == sorted(f'Call {n}' for n in range(11))


@pytest.mark.asyncio
async def test_a_failed_last_write_does_not_queue_the_change_twice(db, monkeypatch):
    pages = {'https://blog.test/feed': ('application/rss+xml', RSS.format(items=ITEM.format(t='one')))}
    _serve(monkeypatch, pages)
    trigger = await _trigger(watch.FEED, 'https://blog.test/feed')
    await watch.check_now(trigger, NOW)
    pages['https://blog.test/feed'] = ('application/rss+xml', RSS.format(items=ITEM.format(t='two') + ITEM.format(t='one')))
    real = TaskTrigger.update_many
    calls = []

    async def flaky(where, fields):
        calls.append(fields)
        if 'error' in fields and len(calls) == 2:
            raise RuntimeError('database went away')
        return await real(where, fields)

    monkeypatch.setattr(TaskTrigger, 'update_many', flaky)
    with pytest.raises(RuntimeError):
        await watch.check_now(trigger, NOW)
    again = await TaskTrigger.get(trigger.id)
    assert not await watch.check_now(again, NOW), 'the event was already stored'
    assert len(await _events(trigger)) == 1
    pages['https://blog.test/feed'] = ('application/rss+xml', RSS.format(
        items=ITEM.format(t='three') + ITEM.format(t='two') + ITEM.format(t='one')))
    assert await watch.check_now(await TaskTrigger.get(trigger.id), NOW)
    assert [i['title'] for i in (await _events(trigger))[-1]['new_items']] == ['three']
