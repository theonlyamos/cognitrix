"""Device sync (cognitrix/devices): every install is a full Cognitrix and a
person's paired devices keep each other's copies in sync, with no server in
the middle.

- Changes are noticed by database triggers and go out as change entries.
- Two devices that edit different columns both keep their edit; the same
  column goes to the later edit.
- Messages added to one chat on two devices while apart are both kept, in the
  same order on both.
- Changes pass through a third device.
- Rows of other people, and columns tied to one device (folders), never leave.
- Settings rows and the starter agents every install makes become one.
"""
from __future__ import annotations

import json
import shutil
import sqlite3
import time
import uuid

import pytest

from cognitrix.devices.engine import Engine


@pytest.fixture(scope='module')
def template(tmp_path_factory):
    """An empty Cognitrix database with the real schema."""
    import asyncio

    path = tmp_path_factory.mktemp('tpl') / 'tpl.db'

    async def build():
        from odbms import DBMS

        from cognitrix.config import _ensure_schema, _patch_odbms_sqlite
        from cognitrix.models.agent import Agent
        from cognitrix.models.user import User
        from cognitrix.projects.models import Project
        from cognitrix.sessions.base import Session
        from cognitrix.teams.base import Team

        await DBMS.initialize_async('sqlite', database=str(path))
        _patch_odbms_sqlite()
        await _ensure_schema()
        for model in (Agent, Session, Team, Project, User):
            await model.create_table()

    asyncio.run(build())
    return path


class Device:
    def __init__(self, tmp_path, template, name: str, owner: str):
        self.path = tmp_path / f'{name}.db'
        shutil.copy(template, self.path)
        self.owner = owner
        self.db = sqlite3.connect(self.path, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute('INSERT INTO users (id, name, email) VALUES (?, ?, ?)', (owner, 'Ama', f'{name}@example.com'))
        self.engine = Engine(str(self.path), name, owner)
        self.engine.setup()

    def run(self, sql: str, *args):
        return self.db.execute(sql, args)

    def one(self, sql: str, *args):
        return self.db.execute(sql, args).fetchone()

    def add_agent(self, name: str, prompt: str = 'You help.', **extra) -> str:
        agent_id = str(uuid.uuid4())
        cols = {'id': agent_id, 'name': name, 'system_prompt': prompt, 'owner_id': self.owner, **extra}
        self.run(f'INSERT INTO agents ({", ".join(cols)}) VALUES ({", ".join("?" for _ in cols)})', *cols.values())
        return agent_id


def sync(*devices: Device, rounds: int = 3) -> None:
    """Every device swaps entries with the next one in the list, a few times."""
    for _ in range(rounds):
        for d in devices:
            d.engine.capture()
        for a, b in zip(devices, devices[1:], strict=False):
            for src, dst in ((a, b), (b, a)):
                upto = src.engine.vector()
                entries = src.engine.entries_after(dst.engine.vector(), limit=10_000)
                dst.engine.apply(entries, upto=upto)
                for table, row_id, column in dst.engine.needs():
                    full = src.engine.full_entry(table, row_id, column)
                    if full:
                        dst.engine.apply([full])


@pytest.fixture
def pair(tmp_path, template):
    return Device(tmp_path, template, 'aaaa', 'user-a'), Device(tmp_path, template, 'bbbb', 'user-b')


def test_a_new_agent_reaches_the_other_device_with_its_own_owner(pair):
    a, b = pair
    agent_id = a.add_agent('Researcher', folders='["/home/ama/code"]')
    sync(a, b)
    row = b.one('SELECT * FROM agents WHERE id=?', agent_id)
    assert row['name'] == 'Researcher'
    assert row['owner_id'] == 'user-b'  # the person on that device
    assert row['folders'] is None  # folder paths stay on the device they belong to


def test_different_columns_both_win_and_the_same_column_goes_to_the_later_edit(pair):
    a, b = pair
    agent_id = a.add_agent('Writer')
    sync(a, b)
    a.run('UPDATE agents SET description=? WHERE id=?', 'Writes posts', agent_id)
    b.run('UPDATE agents SET avatar=? WHERE id=?', 'pen', agent_id)
    sync(a, b)
    for d in (a, b):
        row = d.one('SELECT description, avatar FROM agents WHERE id=?', agent_id)
        assert (row['description'], row['avatar']) == ('Writes posts', 'pen')
    a.run('UPDATE agents SET name=? WHERE id=?', 'Writer A', agent_id)
    a.engine.capture()
    time.sleep(0.01)
    b.run('UPDATE agents SET name=? WHERE id=?', 'Writer B', agent_id)  # later
    sync(a, b)
    assert a.one('SELECT name FROM agents WHERE id=?', agent_id)['name'] == 'Writer B'
    assert b.one('SELECT name FROM agents WHERE id=?', agent_id)['name'] == 'Writer B'


def test_applying_a_change_does_not_echo_back(pair):
    a, b = pair
    a.add_agent('Coder')
    sync(a, b)
    assert b.engine.capture() == []
    assert a.engine.capture() == []
    seq_b = b.engine.stats()['seq']
    sync(a, b)
    assert b.engine.stats()['seq'] == seq_b


def _chat(d: Device, chat_id: str) -> list[str]:
    raw = d.one('SELECT chat FROM sessions WHERE id=?', chat_id)['chat']
    return [m['content'] for m in json.loads(raw)]


def test_messages_added_on_both_devices_while_apart_are_all_kept_in_one_order(pair):
    a, b = pair
    chat_id = str(uuid.uuid4())
    first = [{'role': 'user', 'content': 'hi'}, {'role': 'assistant', 'content': 'hello'}]
    a.run('INSERT INTO sessions (id, user_id, chat, title) VALUES (?, ?, ?, ?)',
          chat_id, 'user-a', json.dumps(first), 'Plans')
    sync(a, b)
    assert _chat(b, chat_id) == ['hi', 'hello']
    a.run('UPDATE sessions SET chat=? WHERE id=?',
          json.dumps(first + [{'role': 'user', 'content': 'from laptop'}]), chat_id)
    b.run('UPDATE sessions SET chat=? WHERE id=?',
          json.dumps(first + [{'role': 'user', 'content': 'from vps'}]), chat_id)
    sync(a, b)
    assert _chat(a, chat_id) == _chat(b, chat_id)
    assert sorted(_chat(a, chat_id)[2:]) == ['from laptop', 'from vps']


def test_a_long_chat_sends_only_the_new_messages(pair):
    a, b = pair
    chat_id = str(uuid.uuid4())
    msgs = [{'role': 'user', 'content': f'm{i}' * 50} for i in range(200)]
    a.run('INSERT INTO sessions (id, user_id, chat) VALUES (?, ?, ?)', chat_id, 'user-a', json.dumps(msgs))
    sync(a, b)
    a.run('UPDATE sessions SET chat=? WHERE id=?', json.dumps(msgs + [{'role': 'user', 'content': 'new'}]), chat_id)
    entries = a.engine.capture()
    body = entries[0]['b']['chat']
    assert body['a'] == [{'role': 'user', 'content': 'new'}] and body['n'] == 200
    b.engine.apply(entries)
    assert _chat(b, chat_id)[-1] == 'new' and len(_chat(b, chat_id)) == 201


def test_a_device_missing_the_start_of_an_append_asks_for_the_whole_list(pair):
    a, b = pair
    chat_id = str(uuid.uuid4())
    a.run('INSERT INTO sessions (id, user_id, chat) VALUES (?, ?, ?)', chat_id, 'user-a', json.dumps([{'c': 1}]))
    sync(a, b)
    b.run('UPDATE sessions SET chat=? WHERE id=?', json.dumps([{'c': 'other'}]), chat_id)  # rewritten here
    b.engine.capture()
    time.sleep(0.01)
    a.run('UPDATE sessions SET chat=? WHERE id=?', json.dumps([{'c': 1}, {'c': 2}]), chat_id)
    entries = a.engine.capture()
    _, needs = b.engine.apply(entries)
    assert needs == [('sessions', chat_id, 'chat')]
    sync(a, b)
    assert json.loads(a.one('SELECT chat FROM sessions WHERE id=?', chat_id)['chat']) == \
        json.loads(b.one('SELECT chat FROM sessions WHERE id=?', chat_id)['chat'])


def test_deletes_reach_the_other_device_but_not_over_a_newer_edit(pair):
    a, b = pair
    gone = a.add_agent('Old')
    kept = a.add_agent('Kept')
    sync(a, b)
    a.run('DELETE FROM agents WHERE id=?', gone)
    sync(a, b)
    assert b.one('SELECT id FROM agents WHERE id=?', gone) is None
    a.run('DELETE FROM agents WHERE id=?', kept)
    a.engine.capture()
    time.sleep(0.01)
    b.run('UPDATE agents SET description=? WHERE id=?', 'still needed', kept)
    sync(a, b)
    assert b.one('SELECT description FROM agents WHERE id=?', kept)['description'] == 'still needed'


def test_a_newer_edit_brings_a_deleted_row_back_whole_on_the_deleting_device(pair):
    a, b = pair
    kept = a.add_agent('Kept', 'Plan the week.', description='old')
    sync(a, b)
    a.run('DELETE FROM agents WHERE id=?', kept)
    a.engine.capture()
    time.sleep(0.01)
    b.run('UPDATE agents SET description=? WHERE id=?', 'still needed', kept)
    sync(a, b)
    row = a.one('SELECT name, system_prompt, description, owner_id FROM agents WHERE id=?', kept)
    assert row is not None and row[:] == ('Kept', 'Plan the week.', 'still needed', 'user-a')
    assert a.engine.needs() == []


def test_chats_added_to_on_three_devices_end_in_the_same_order_everywhere(tmp_path, template):
    devices = [Device(tmp_path, template, n, f'u{n}') for n in ('aaaa', 'bbbb', 'cccc')]
    a = devices[0]
    chat_id = str(uuid.uuid4())
    base = [{'role': 'user', 'content': 'base'}]
    a.run('INSERT INTO sessions (id, user_id, chat) VALUES (?, ?, ?)', chat_id, 'uaaaa', json.dumps(base))
    for d in devices:
        if d is not a:
            sync(a, d)
    captured = []
    for d in devices:
        d.run('UPDATE sessions SET chat=? WHERE id=?',
              json.dumps(base + [{'role': 'user', 'content': d.engine.me}]), chat_id)
        captured.append(d.engine.capture())
        time.sleep(0.01)
    # Every device gets every other device's change, each in its own order.
    for d in devices:
        for i in (2, 0, 1) if d is a else (0, 1, 2):
            if devices[i] is not d:
                d.engine.apply(captured[i])
    orders = {tuple(_chat(d, chat_id)) for d in devices}
    assert orders == {('base', 'aaaa', 'bbbb', 'cccc')}


def test_a_device_never_hands_out_or_takes_in_another_persons_rows(tmp_path, template):
    a = Device(tmp_path, template, 'aaaa', 'ua')
    b = Device(tmp_path, template, 'bbbb', 'ub')
    a.run("INSERT INTO users (id, name, email) VALUES ('someone', 'Kojo', 'k@example.com')")
    a.run("INSERT INTO agents (id, name, owner_id, llm) VALUES ('theirs', 'Theirs', 'someone', '{\"api_key\": \"x\"}')")
    assert a.engine.full_entry('agents', 'theirs', 'llm') is None
    assert a.engine.full_entry('agents', 'theirs', 'name') is None
    b.add_agent('Mine')
    entry = b.engine.capture()[0]
    forged = {**entry, 'r': 'theirs', 'h': entry['h'], 'b': {'name': {'v': 'Taken'}}}
    a.engine.apply([forged])
    assert a.one("SELECT name, owner_id FROM agents WHERE id='theirs'")[:] == ('Theirs', 'someone')


def test_changes_pass_through_a_third_device(tmp_path, template):
    a = Device(tmp_path, template, 'aaaa', 'ua')
    v = Device(tmp_path, template, 'vvvv', 'uv')
    h = Device(tmp_path, template, 'hhhh', 'uh')
    agent_id = a.add_agent('Planner')
    sync(a, v, h)  # a only meets v, v meets h
    assert h.one('SELECT name, owner_id FROM agents WHERE id=?', agent_id)[:] == ('Planner', 'uh')


def test_other_peoples_rows_stay_put(tmp_path, template):
    a = Device(tmp_path, template, 'aaaa', 'ua')
    b = Device(tmp_path, template, 'bbbb', 'ub')
    a.run("INSERT INTO users (id, name, email) VALUES ('someone', 'Kojo', 'k@example.com')")
    a.run("INSERT INTO agents (id, name, owner_id) VALUES ('theirs', 'Theirs', 'someone')")
    a.run("INSERT INTO agents (id, name, owner_id) VALUES ('nobody', 'Nobody', '')")
    sync(a, b)
    assert b.one("SELECT id FROM agents WHERE id='theirs'") is None
    # Two people on that install: a row with no owner isn't the group owner's.
    assert b.one("SELECT id FROM agents WHERE id='nobody'") is None


def test_the_starter_agents_both_devices_made_become_one(pair):
    from cognitrix.agents.starter_team import RESEARCHER

    a, b = pair
    on_a = a.add_agent('Researcher', RESEARCHER.render('Ama'))
    on_b = b.add_agent('Researcher', RESEARCHER.render('Ama Mensah'))  # another name on that install
    chat_id = str(uuid.uuid4())
    b.run('INSERT INTO sessions (id, user_id, agent_id) VALUES (?, ?, ?)', chat_id, 'user-b', on_b)
    # A table that never syncs, with a list of agent ids and some free text.
    for d, mine in ((a, on_a), (b, on_b)):
        d.run('CREATE TABLE localtasks (id TEXT PRIMARY KEY, assigned_agents TEXT, notes TEXT)')
        d.run('INSERT INTO localtasks VALUES (?, ?, ?)', 'task', json.dumps([mine]), f'made by {mine}')
    a.engine.snapshot()
    b.engine.snapshot()
    sync(a, b)
    keep = min(on_a, on_b)
    for d, mine in ((a, on_a), (b, on_b)):
        rows = d.run("SELECT id FROM agents WHERE name='Researcher'").fetchall()
        assert [r['id'] for r in rows] == [keep]
        task = d.one("SELECT assigned_agents, notes FROM localtasks WHERE id='task'")
        assert json.loads(task['assigned_agents']) == [keep]
        assert task['notes'] == f'made by {mine}'  # free text is never rewritten
    assert b.one('SELECT agent_id FROM sessions WHERE id=?', chat_id)['agent_id'] == keep


def test_agents_someone_wrote_stay_two_even_with_the_same_name_and_prompt(pair):
    a, b = pair
    on_a = a.add_agent('Helper', 'Answer briefly.')
    on_b = b.add_agent('Helper', 'Answer briefly.')
    sync(a, b)
    for d in (a, b):
        ids = sorted(r['id'] for r in d.run("SELECT id FROM agents WHERE name='Helper'").fetchall())
        assert ids == sorted([on_a, on_b])


def test_settings_rows_become_one_per_person(pair):
    a, b = pair
    a.run("INSERT INTO themesetting (id, user_id, mode) VALUES ('t-a', 'user-a', 'dark')")
    b.run("INSERT INTO themesetting (id, user_id, mode) VALUES ('t-b', 'user-b', 'light')")
    sync(a, b)
    for d, owner in ((a, 'user-a'), (b, 'user-b')):
        rows = d.run('SELECT id, user_id, mode FROM themesetting').fetchall()
        assert [(r['id'], r['user_id']) for r in rows] == [('t-a', owner)]
    assert a.one('SELECT mode FROM themesetting')['mode'] == b.one('SELECT mode FROM themesetting')['mode']


def test_starting_fresh_removes_only_this_persons_things(pair):
    a, _ = pair
    a.add_agent('Mine')
    a.run("INSERT INTO users (id, name, email) VALUES ('other', 'Kojo', 'k@example.com')")
    a.run("INSERT INTO agents (id, name, owner_id) VALUES ('theirs', 'Theirs', 'other')")
    a.engine.drop_owned()
    assert [r['id'] for r in a.run('SELECT id FROM agents').fetchall()] == ['theirs']


# ---------------------------------------------------------------------------
# Review fixes: accounts, keys, sharing, incognito, replication, chats


def _two_people(d: Device):
    d.run("INSERT INTO users (id, name, email) VALUES ('someone', 'Kojo', 'k@example.com')")


def test_a_device_can_never_delete_or_take_another_persons_rows(tmp_path, template):
    a = Device(tmp_path, template, 'aaaa', 'ua')
    b = Device(tmp_path, template, 'bbbb', 'ub')
    _two_people(a)
    a.run("INSERT INTO agents (id, name, owner_id) VALUES ('theirs', 'Theirs', 'someone')")
    b.add_agent('Mine')
    entry = b.engine.capture()[0]
    a.engine.apply([{**entry, 's': 50, 'r': 'theirs', 'b': {'del': True}}])
    assert a.one("SELECT id FROM agents WHERE id='theirs'") is not None
    # An owner that isn't "@me" is never stored: not on a new row, not on one of ours.
    mine = a.add_agent('Ours')
    a.engine.capture()
    a.engine.apply([{**entry, 's': 51, 'h': entry['h'][:-4] + 'zzzz', 'r': 'new-row',
                     'b': {'name': {'v': 'New'}, 'owner_id': {'v': 'someone'}}},
                    {**entry, 's': 52, 'h': entry['h'][:-4] + 'zzzz', 'r': mine,
                     'b': {'owner_id': {'v': 'someone'}}}])
    assert a.one("SELECT owner_id FROM agents WHERE id='new-row'")['owner_id'] == 'ua'
    assert a.one('SELECT owner_id FROM agents WHERE id=?', mine)['owner_id'] == 'ua'


def test_a_key_the_server_holds_stays_but_one_the_person_typed_goes(pair, monkeypatch):
    from cognitrix.devices import tables

    monkeypatch.setattr(tables, '_server_keys', lambda provider: {'server-key'})
    a, b = pair
    server = a.add_agent('On the server key', llm=json.dumps({'provider': 'openai', 'api_key': 'server-key'}))
    own = a.add_agent('On my own key', llm=json.dumps({'provider': 'openai', 'api_key': 'sk-mine'}))
    sync(a, b)
    assert 'api_key' not in json.loads(b.one('SELECT llm FROM agents WHERE id=?', server)['llm'])
    assert json.loads(b.one('SELECT llm FROM agents WHERE id=?', own)['llm'])['api_key'] == 'sk-mine'


def test_sharing_grants_and_incognito_chats_stay_on_their_device(pair):
    a, b = pair
    agent_id = a.add_agent('Shared', shared_with=json.dumps({'*': 'edit'}))
    a.run("INSERT INTO memories (id, user_id, content, shared, scope) VALUES ('m1', 'user-a', 'x', 1, 'global')")
    secret = str(uuid.uuid4())
    a.run('INSERT INTO sessions (id, user_id, agent_id, incognito, chat) VALUES (?, ?, ?, 1, ?)',
          secret, 'user-a', agent_id, json.dumps([{'role': 'user', 'content': 'private'}]))
    a.run('INSERT INTO chatindexes (id, session_id, user_id, incognito) VALUES (?, ?, ?, 1)',
          str(uuid.uuid4()), secret, 'user-a')
    sync(a, b)
    assert b.one('SELECT shared_with FROM agents WHERE id=?', agent_id)['shared_with'] in (None, '{}', '')
    assert not b.one("SELECT shared FROM memories WHERE id='m1'")['shared']
    assert b.one('SELECT id FROM sessions WHERE id=?', secret) is None
    assert b.one('SELECT id FROM chatindexes WHERE session_id=?', secret) is None
    assert a.engine.full_entry('sessions', secret, 'chat') is None


def test_a_change_that_arrives_early_never_hides_the_ones_before_it(pair):
    a, b = pair
    first = a.add_agent('First')
    a.engine.capture()
    second = a.add_agent('Second')
    later = a.engine.capture()
    b.engine.apply(later)  # a live change overtakes the catch-up
    assert b.engine.vector().get('aaaa', 0) == 0
    sync(a, b)
    assert b.one('SELECT id FROM agents WHERE id=?', first) and b.one('SELECT id FROM agents WHERE id=?', second)


def test_leaving_and_rejoining_never_reuses_sequence_numbers(pair):
    a, b = pair
    a.add_agent('One')
    sync(a, b)
    before = a.engine.vector()['aaaa']
    a.engine.teardown()
    a.engine.setup()
    a.engine.snapshot()
    late = a.add_agent('After rejoining')
    sync(a, b)
    assert min(e['s'] for e in a.engine.entries_after({}, limit=10_000)) > before
    assert b.one('SELECT id FROM agents WHERE id=?', late)


def _session(d: Device, chat_id: str, msgs: list, **extra):
    cols = {'id': chat_id, 'user_id': d.owner, 'chat': json.dumps(msgs), **extra}
    d.run(f'INSERT INTO sessions ({", ".join(cols)}) VALUES ({", ".join("?" for _ in cols)})', *cols.values())


def test_clearing_or_rewinding_a_chat_reaches_the_other_device(pair):
    a, b = pair
    chat_id = str(uuid.uuid4())
    msgs = [{'role': 'user', 'content': f'm{i}'} for i in range(4)]
    _session(a, chat_id, msgs)
    sync(a, b)
    a.run('UPDATE sessions SET chat=? WHERE id=?', json.dumps(msgs[:2]), chat_id)  # rewind
    sync(a, b)
    assert _chat(b, chat_id) == ['m0', 'm1']
    time.sleep(0.01)
    b.run('UPDATE sessions SET chat=? WHERE id=?', json.dumps([]), chat_id)  # clear
    sync(a, b)
    assert _chat(a, chat_id) == [] == _chat(b, chat_id)


def test_messages_added_after_a_rewind_elsewhere_are_kept(pair):
    a, b = pair
    chat_id = str(uuid.uuid4())
    msgs = [{'role': 'user', 'content': f'm{i}'} for i in range(3)]
    _session(a, chat_id, msgs)
    sync(a, b)
    a.run('UPDATE sessions SET chat=? WHERE id=?', json.dumps(msgs[:1]), chat_id)
    a.engine.capture()
    time.sleep(0.01)
    b.run('UPDATE sessions SET chat=? WHERE id=?', json.dumps(msgs + [{'role': 'user', 'content': 'new'}]), chat_id)
    sync(a, b)
    assert _chat(a, chat_id) == ['m0', 'new'] == _chat(b, chat_id)


def test_an_edit_in_the_middle_of_a_chat_is_not_sent_as_an_append(pair):
    a, b = pair
    chat_id = str(uuid.uuid4())
    msgs = [{'role': 'user', 'content': f'm{i}'} for i in range(3)]
    _session(a, chat_id, msgs)
    sync(a, b)
    edited = [msgs[0], {'role': 'user', 'content': 'changed'}, msgs[2]]
    a.run('UPDATE sessions SET chat=? WHERE id=?', json.dumps(edited), chat_id)
    sync(a, b)
    assert _chat(b, chat_id) == ['m0', 'changed', 'm2']


def test_a_reply_after_a_delete_brings_the_chat_back_with_its_owner_and_title(pair):
    a, b = pair
    agent_id = a.add_agent('Helper')
    chat_id = str(uuid.uuid4())
    _session(a, chat_id, [{'role': 'user', 'content': 'hi'}], agent_id=agent_id, title='Plans')
    sync(a, b)
    b.run('DELETE FROM sessions WHERE id=?', chat_id)
    b.engine.capture()
    time.sleep(0.01)
    a.run('UPDATE sessions SET chat=? WHERE id=?',
          json.dumps([{'role': 'user', 'content': 'hi'}, {'role': 'assistant', 'content': 'hello'}]), chat_id)
    sync(a, b)
    row = b.one('SELECT user_id, agent_id, title FROM sessions WHERE id=?', chat_id)
    assert row is not None and row[:] == ('user-b', agent_id, 'Plans')
    assert _chat(b, chat_id) == ['hi', 'hello']
    assert b.engine.needs() == []


def test_long_offline_chats_still_merge_in_one_order(pair):
    a, b = pair
    chat_id = str(uuid.uuid4())
    base = [{'role': 'user', 'content': 'base'}]
    _session(a, chat_id, base)
    sync(a, b)
    a.run('UPDATE sessions SET chat=? WHERE id=?', json.dumps(base + [{'role': 'user', 'content': 'a'}]), chat_id)
    a.engine.capture()
    time.sleep(0.01)
    many = [{'role': 'user', 'content': f'b{i}'} for i in range(501)]
    b.run('UPDATE sessions SET chat=? WHERE id=?', json.dumps(base + many), chat_id)
    sync(a, b)
    assert _chat(a, chat_id) == _chat(b, chat_id)
    assert _chat(a, chat_id)[:3] == ['base', 'a', 'b0']


async def test_a_synced_chat_is_listed_and_opened_by_its_owner_here(pair):
    from odbms import DBMS

    from cognitrix.config import _patch_odbms_sqlite
    from cognitrix.devices.chats import claim_synced_chats
    from cognitrix.session_ownership import SessionOwnership, owned_session_ids

    a, b = pair
    agent_id = a.add_agent('Helper')
    chat_id = str(uuid.uuid4())
    _session(a, chat_id, [{'role': 'user', 'content': 'hi'}], agent_id=agent_id, datetime='2026-12-05 09:00')
    sync(a, b)
    await DBMS.initialize_async('sqlite', database=str(b.path))
    _patch_odbms_sqlite()
    await SessionOwnership.create_table()
    assert await claim_synced_chats('user-b', [chat_id]) == 1
    assert await owned_session_ids('user-b') == [chat_id]
    assert await claim_synced_chats('user-b', [chat_id]) == 0  # once


# ---------------------------------------------------------------------------
# Two real devices: pairing by code and syncing over sockets

async def _until(check, seconds: float = 15.0):
    import asyncio

    for _ in range(int(seconds / 0.05)):
        result = check()
        if result:
            return result
        await asyncio.sleep(0.05)
    raise AssertionError('timed out')


@pytest.fixture
async def two(tmp_path, template):
    from cognitrix.devices.identity import Home
    from cognitrix.devices.service import DeviceSync

    a = Device(tmp_path, template, 'laptop', 'user-a')
    b = Device(tmp_path, template, 'vps', 'user-b')
    sa = DeviceSync(str(a.path), host='127.0.0.1', port=0, home=Home(tmp_path / 'home-a'))
    sb = DeviceSync(str(b.path), host='127.0.0.1', port=0, home=Home(tmp_path / 'home-b'))
    sa.home.rename('Laptop')
    sb.home.rename('VPS')
    await sa.start()
    await sb.start()
    yield a, b, sa, sb
    await sa.stop()
    await sb.stop()


async def _pair(sa, sb, fresh: bool = False):
    made = await sa.make_code('user-a')
    assert len(made['code']) == 9 and made['port'] == sa.port
    await sb.start_join('user-b', f'127.0.0.1:{sa.port}', made['code'].lower().replace('-', ''), fresh=fresh)
    request = await _until(lambda: sa.pending_requests())
    await _until(lambda: sb.join_status().get('state') == 'waiting')
    # Both screens show the same check number.
    assert request[0]['check'] == sb.join_status()['check'] and len(request[0]['check']) == 4
    assert request[0]['name'] == 'VPS' and sb.join_status()['name'] == 'Laptop'
    sa.decide(request[0]['id'], True)
    await _until(lambda: sb.join_status().get('state') == 'joined')


async def test_two_devices_pair_with_a_code_and_sync_both_ways(two):
    a, b, sa, sb = two
    before = b.add_agent('Already on the VPS')
    await _pair(sa, sb)
    agent_id = a.add_agent('Researcher')
    await _until(lambda: b.one('SELECT name FROM agents WHERE id=?', agent_id))
    # The VPS's own things went to the laptop too (merge).
    await _until(lambda: a.one('SELECT name FROM agents WHERE id=?', before))
    b.run('UPDATE agents SET description=? WHERE id=?', 'Reads papers', agent_id)
    await _until(lambda: (a.one('SELECT description FROM agents WHERE id=?', agent_id) or [None])[0]
                 == 'Reads papers')
    status = await sa.status('user-a')
    names = [d['name'] for d in status['devices']]
    assert names == ['Laptop', 'VPS']
    assert status['devices'][1]['online'] is True
    assert (await sb.status('user-b'))['grouped'] is True


async def test_a_wrong_code_is_refused_and_too_many_close_the_code(two):
    _, _, sa, sb = two
    await sa.make_code('user-a')
    await sb.start_join('user-b', f'127.0.0.1:{sa.port}', 'ZZZZ-ZZZZ')
    await _until(lambda: sb.join_status().get('state') == 'failed')
    assert 'code' in sb.join_status()['message']
    assert sa.pending_requests() == []
    sa.bad_tries = [__import__('time').time()] * 9
    await sb.start_join('user-b', f'127.0.0.1:{sa.port}', 'ZZZZ-ZZZY')
    await _until(lambda: sb.join_status().get('state') == 'failed')
    assert sa._open_codes() == []


async def test_saying_no_keeps_the_device_out(two):
    _, _, sa, sb = two
    made = await sa.make_code('user-a')
    await sb.start_join('user-b', f'127.0.0.1:{sa.port}', made['code'])
    request = await _until(lambda: sa.pending_requests())
    sa.decide(request[0]['id'], False)
    await _until(lambda: sb.join_status().get('state') == 'denied')
    assert (await sb.status('user-b'))['grouped'] is False


async def test_a_removed_device_stops_syncing(two):
    a, b, sa, sb = two
    await _pair(sa, sb)
    await _until(lambda: len(sa.channels) == 1 and len(sb.channels) == 1)
    me_b = sb.home.identity().id
    await sa.remove('user-a', me_b)
    await _until(lambda: sb.home.group().get('removed'))
    agent_id = a.add_agent('After removal')
    await __import__('asyncio').sleep(1.5)
    assert b.one('SELECT id FROM agents WHERE id=?', agent_id) is None
    assert (await sb.status('user-b'))['removed'] is True


async def test_a_removed_device_joins_a_new_group_without_the_old_ones_history(two, tmp_path, template):
    from cognitrix.devices.identity import Home
    from cognitrix.devices.service import DeviceSync

    a, b, sa, sb = two
    old = a.add_agent('From the old group')
    await _pair(sa, sb)
    await _until(lambda: b.one('SELECT id FROM agents WHERE id=?', old))
    await sa.remove('user-a', sb.home.identity().id)
    await _until(lambda: sb.home.group().get('removed'))

    c = Device(tmp_path, template, 'desk', 'user-c')
    sc = DeviceSync(str(c.path), host='127.0.0.1', port=0, home=Home(tmp_path / 'home-c'))
    await sc.start()
    try:
        made = await sc.make_code('user-c')
        await sb.start_join('user-b', f'127.0.0.1:{sc.port}', made['code'], fresh=True)
        request = await _until(lambda: sc.pending_requests())
        sc.decide(request[0]['id'], True)
        await _until(lambda: sb.join_status().get('state') == 'joined')
        await _until(lambda: len(sc.channels) == 1)
        fresh = b.add_agent('Made after joining')
        await _until(lambda: c.one('SELECT id FROM agents WHERE id=?', fresh))
        assert c.one('SELECT id FROM agents WHERE id=?', old) is None
        members = {d['id'] for d in await __import__('asyncio').to_thread(sc.engine.devices)}
        assert sa.home.identity().id not in members
    finally:
        await sc.stop()


async def test_another_person_on_the_device_cant_manage_its_group(two):
    from cognitrix.devices.service import DeviceError

    _, _, sa, _ = two
    await sa.make_code('user-a')
    with pytest.raises(DeviceError):
        await sa.make_code('someone-else')


async def _fake_server(handler):
    from aiohttp import web

    app = web.Application()
    app.router.add_get('/pair', handler)
    app.router.add_get('/sync', handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, '127.0.0.1', 0)
    await site.start()
    return runner, site._server.sockets[0].getsockname()[1]  # noqa: SLF001


async def test_a_device_that_doesnt_know_the_code_cant_pull_this_one_in(two, tmp_path):
    import json as _json

    from aiohttp import web

    from cognitrix.devices import wire
    from cognitrix.devices.identity import Home

    _, b, _, sb = two
    kept = b.add_agent('Kept on the VPS')
    fake = Home(tmp_path / 'home-fake').identity()

    async def impostor(request):
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        from spake2 import SPAKE2_B

        # Runs SPAKE2 with a guessed code, as an impostor would.
        pake, pake_msg = wire._pake(SPAKE2_B, 'WXYZ-0000')  # noqa: SLF001
        hello, _ = wire._hello(fake, {'mode': 'pair', 'pake': pake_msg})  # noqa: SLF001
        await ws.send_str(_json.dumps(hello))
        theirs = _json.loads((await ws.receive()).data)
        theirs.pop('proof'), theirs.pop('sig')
        transcript = wire._canon(['pair', hello, theirs])  # noqa: SLF001
        key = wire._pake_key(pake, theirs.get('pake'))  # noqa: SLF001
        # Signs with its own key, but its proof is for the wrong code.
        await ws.send_str(_json.dumps({'t': 'ok', 'sig': fake.sign(b'a' + transcript),
                                       'proof': wire._proof(key, b'a', transcript)}))  # noqa: SLF001
        await ws.receive()
        return ws

    runner, port = await _fake_server(impostor)
    try:
        await sb.start_join('user-b', f'127.0.0.1:{port}', 'ABCD-2345', fresh=True)
        await _until(lambda: sb.join_status().get('state') == 'failed')
        assert "doesn't know this code" in sb.join_status()['message']
        assert not sb.home.group()
        assert b.one('SELECT id FROM agents WHERE id=?', kept)  # nothing deleted
    finally:
        await runner.cleanup()


async def test_an_unsigned_removal_notice_changes_nothing(two):
    import json as _json

    from aiohttp import web

    from cognitrix.devices import wire

    _, _, sa, sb = two
    await _pair(sa, sb)
    a_row = next(d for d in await __import__('asyncio').to_thread(sb.engine.devices) if d['id'] == sa.home.identity().id)

    async def liar(request):
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        # Claims to be the laptop (its public key is public) but can't sign.
        hello = {'t': 'hello', 'proto': wire.PROTO, 'device': a_row['id'], 'pub': a_row['public_key'],
                 'eph': wire._eph()[1], 'nonce': 'x', 'name': 'Laptop', 'group': sb.home.group()['id'],  # noqa: SLF001
                 'mode': 'sync'}
        await ws.send_str(_json.dumps(hello))
        await ws.receive()
        await ws.send_str(_json.dumps({'t': 'refused', 'code': 'removed', 'message': 'gone'}))
        await ws.close()
        return ws

    runner, port = await _fake_server(liar)
    try:
        with pytest.raises(wire.WireError) as caught:
            from aiohttp import ClientSession

            async with ClientSession() as http:
                ws = await http.ws_connect(f'ws://127.0.0.1:{port}/sync')
                await wire.dial_sync(ws, sb.home.identity(), sb.home.group()['id'], a_row)
        assert caught.value.code == 'refused'
        assert not sb.home.group().get('removed')
    finally:
        await runner.cleanup()


async def test_a_join_belongs_to_the_person_who_started_it(two):
    from cognitrix.devices.service import DeviceError

    _, _, sa, sb = two
    made = await sa.make_code('user-a')
    await sb.start_join('user-b', f'127.0.0.1:{sa.port}', made['code'], fresh=True)
    await _until(lambda: sb.join_status('user-b').get('state') == 'waiting')
    assert sb.join_status('user-b')['fresh'] is True  # shown, and kept as asked
    assert sb.join_status('someone-else') == {}
    with pytest.raises(DeviceError):
        sb.cancel_join('someone-else')
    with pytest.raises(DeviceError):
        await sb.make_code('user-b')  # can't start a group while joining one
    sb.cancel_join('user-b')


async def test_a_canceled_code_lets_this_device_join_another(two):
    _, _, sa, sb = two
    await sb.make_code('user-b')
    assert sb.home.group()
    await sb.cancel_codes()
    assert not sb.home.group()
    await _pair(sa, sb)
    assert sb.home.group()['id'] == sa.home.group()['id']


async def test_a_code_brings_one_request_only(two, tmp_path, template):
    from cognitrix.devices.identity import Home
    from cognitrix.devices.service import DeviceSync

    _, _, sa, sb = two
    c = Device(tmp_path, template, 'desk', 'user-c')
    sc = DeviceSync(str(c.path), host='127.0.0.1', port=0, home=Home(tmp_path / 'home-c'))
    await sc.start()
    try:
        made = await sa.make_code('user-a')
        await sb.start_join('user-b', f'127.0.0.1:{sa.port}', made['code'])
        await _until(lambda: sa.pending_requests())
        await sc.start_join('user-c', f'127.0.0.1:{sa.port}', made['code'])
        await _until(lambda: sc.join_status().get('state') in ('failed', 'denied'))
        assert len(sa.pending_requests()) == 1
    finally:
        sb.cancel_join()
        await sc.stop()


def test_pairing_code_exchange_is_spake2():
    from spake2 import SPAKE2_A, SPAKE2_B

    from cognitrix.devices import wire

    def run(joiner_code, shower_code):
        a, a_msg = wire._pake(SPAKE2_A, joiner_code)  # noqa: SLF001
        b, b_msg = wire._pake(SPAKE2_B, shower_code)  # noqa: SLF001
        return wire._pake_key(a, b_msg), wire._pake_key(b, a_msg)  # noqa: SLF001

    same = run('ABCD-1234', 'ABCD-1234')
    assert same[0] == same[1]
    wrong = run('ABCD-1235', 'ABCD-1234')
    assert wrong[0] != wrong[1]
    with pytest.raises(wire.WireError):
        wire._pake_key(wire._pake(SPAKE2_A, 'x')[0], 'not hex')  # noqa: SLF001
