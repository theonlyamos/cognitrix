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

# Sync reads and writes the SQLite file itself.
pytestmark = pytest.mark.sqlite_only


@pytest.fixture(scope='module')
def template(tmp_path_factory):
    """An empty Cognitrix database with the real schema."""
    import asyncio

    path = tmp_path_factory.mktemp('tpl') / 'tpl.db'

    async def build():
        from odbms import DBMS

        from cognitrix.config import _ensure_schema
        from cognitrix.models.agent import Agent
        from cognitrix.models.user import User
        from cognitrix.projects.models import Project
        from cognitrix.sessions.base import Session
        from cognitrix.teams.base import Team

        await DBMS.initialize_async('sqlite', database=str(path))
        await _ensure_schema()
        for model in (Agent, Session, Team, Project, User):
            await model.create_table_async()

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
    a.run("INSERT INTO theme_settings (id, user_id, mode) VALUES ('t-a', 'user-a', 'dark')")
    b.run("INSERT INTO theme_settings (id, user_id, mode) VALUES ('t-b', 'user-b', 'light')")
    sync(a, b)
    for d, owner in ((a, 'user-a'), (b, 'user-b')):
        rows = d.run('SELECT id, user_id, mode FROM theme_settings').fetchall()
        assert [(r['id'], r['user_id']) for r in rows] == [('t-a', owner)]
    assert a.one('SELECT mode FROM theme_settings')['mode'] == b.one('SELECT mode FROM theme_settings')['mode']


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
    a.run('INSERT INTO chat_indexes (id, session_id, user_id, incognito) VALUES (?, ?, ?, 1)',
          str(uuid.uuid4()), secret, 'user-a')
    sync(a, b)
    assert b.one('SELECT shared_with FROM agents WHERE id=?', agent_id)['shared_with'] in (None, '{}', '')
    assert not b.one("SELECT shared FROM memories WHERE id='m1'")['shared']
    assert b.one('SELECT id FROM sessions WHERE id=?', secret) is None
    assert b.one('SELECT id FROM chat_indexes WHERE session_id=?', secret) is None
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
    b.run('DELETE FROM session_messages WHERE session_id=?', chat_id)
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

    from cognitrix.devices.chats import claim_synced_chats
    from cognitrix.session_ownership import SessionOwnership, owned_session_ids

    a, b = pair
    agent_id = a.add_agent('Helper')
    chat_id = str(uuid.uuid4())
    _session(a, chat_id, [{'role': 'user', 'content': 'hi'}], agent_id=agent_id, datetime='2026-12-05 09:00')
    sync(a, b)
    await DBMS.initialize_async('sqlite', database=str(b.path))
    await SessionOwnership.create_table_async()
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
    # The client receives the refusal before the server finishes accounting
    # for the failed handshake and closes the pairing code.
    await _until(lambda: not sa._open_codes())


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


# ---------------------------------------------------------------------------
# Second review round

def test_a_running_chat_keeps_a_message_that_arrived_while_it_ran():
    from cognitrix.devices.chat_merge import keep_arrived, seen_hashes

    start = [{'role': 'user', 'content': 'q'}]
    seen = seen_hashes(start)
    stored = [*start, {'role': 'user', 'content': 'from the laptop'}]
    mine = [*start, {'role': 'assistant', 'content': 'answer'}]
    assert keep_arrived(stored, mine, seen) == [start[0], stored[1], mine[1]]
    # Something this copy saw and left out (a rewind) stays out.
    assert keep_arrived(stored, [], seen_hashes(stored)) is None


async def test_a_session_save_keeps_messages_stored_meanwhile(pair):
    from odbms import DBMS

    from cognitrix.devices import chat_merge
    from cognitrix.sessions.base import Session

    _, b = pair
    agent_id = b.add_agent('Helper')
    chat_id = str(uuid.uuid4())
    _session(b, chat_id, [{'role': 'user', 'content': 'q'}], agent_id=agent_id, datetime='2026-12-05 09:00')
    await DBMS.initialize_async('sqlite', database=str(b.path))
    chat_merge.set_active(True)
    try:
        running = await Session.get(chat_id)  # a turn holds this copy
        b.run('UPDATE sessions SET chat=? WHERE id=?',
              json.dumps([{'role': 'user', 'content': 'q'}, {'role': 'user', 'content': 'synced in'}]), chat_id)
        running.chat = [*running.chat, {'role': 'assistant', 'content': 'reply'}]
        await running.save()
        assert _chat(b, chat_id) == ['q', 'synced in', 'reply']
        running.chat = running.chat[:1]  # a rewind by the same copy
        await running.save()
        assert _chat(b, chat_id) == ['q']
    finally:
        chat_merge.set_active(False)


def test_a_new_device_gets_the_whole_row_when_its_first_entry_is_partial(tmp_path, template):
    a = Device(tmp_path, template, 'aaaa', 'user-a')
    b = Device(tmp_path, template, 'bbbb', 'user-b')
    c = Device(tmp_path, template, 'cccc', 'user-c')
    agent_id = a.add_agent('Writer', 'Write well.')
    sync(a, b)
    a.run('DELETE FROM agents WHERE id=?', agent_id)  # offline
    a.engine.capture()
    time.sleep(0.01)
    b.run('UPDATE agents SET description=? WHERE id=?', 'Edited later', agent_id)
    sync(a, b)
    assert a.one('SELECT name FROM agents WHERE id=?', agent_id)['name'] == 'Writer'
    sync(b, c, rounds=4)
    row = c.one('SELECT name, system_prompt, description FROM agents WHERE id=?', agent_id)
    assert (row['name'], row['system_prompt'], row['description']) == ('Writer', 'Write well.', 'Edited later')


def test_a_clear_that_arrives_before_the_chat_still_wins(pair):
    a, b = pair
    chat_id = str(uuid.uuid4())
    _session(a, chat_id, [{'role': 'user', 'content': 'm0'}, {'role': 'user', 'content': 'm1'}])
    a.engine.capture()
    first = a.engine.entries_after({}, limit=100)
    time.sleep(0.01)
    a.run('UPDATE sessions SET chat=? WHERE id=?', '[]', chat_id)
    a.engine.capture()
    clear = [e for e in a.engine.entries_after({}, limit=100) if e not in first and e['t'] == 'sessions']
    b.engine.apply(clear)  # the clear first
    b.engine.apply(first)
    b.engine.apply([], upto=a.engine.vector())
    assert _chat(b, chat_id) == [] if b.one('SELECT id FROM sessions WHERE id=?', chat_id) else True
    sync(a, b)
    assert _chat(a, chat_id) == [] == _chat(b, chat_id)


def test_retired_and_sub_agent_server_keys_never_leave(pair, monkeypatch):
    from cognitrix.devices import tables
    from cognitrix.providers import saved_keys

    monkeypatch.setattr(saved_keys, '_load', lambda: ({'openai': 'sk-now'}, {'openai': {'sk-old'}}))
    monkeypatch.setattr(saved_keys, 'get_saved_key', lambda p: 'sk-now')
    assert {'sk-now', 'sk-old'} <= tables._server_keys('openai')  # noqa: SLF001
    a, b = pair
    old = a.add_agent('Old key', llm=json.dumps({'provider': 'openai', 'api_key': 'sk-old'}))
    nested = a.add_agent('Team lead', sub_agents=json.dumps([
        {'name': 'Helper', 'llm': {'provider': 'openai', 'api_key': 'sk-now'}},
        {'name': 'Mine', 'llm': {'provider': 'openai', 'api_key': 'sk-typed'}}]))
    sync(a, b)
    assert 'api_key' not in json.loads(b.one('SELECT llm FROM agents WHERE id=?', old)['llm'])
    subs = json.loads(b.one('SELECT sub_agents FROM agents WHERE id=?', nested)['sub_agents'])
    assert 'api_key' not in subs[0]['llm'] and subs[1]['llm']['api_key'] == 'sk-typed'


def test_public_link_chats_and_chat_grants_stay_on_their_device(pair):
    a, b = pair
    agent_id = a.add_agent('Front desk')
    visitor = str(uuid.uuid4())
    _session(a, visitor, [{'role': 'user', 'content': 'hello from a visitor'}], agent_id=agent_id,
             public_link_id='link-1', visitor_key='v')
    mine = str(uuid.uuid4())
    _session(a, mine, [], agent_id=agent_id, granted_access=json.dumps({'sites': ['bank.example']}))
    sync(a, b)
    assert b.one('SELECT id FROM sessions WHERE id=?', visitor) is None
    assert b.one('SELECT granted_access FROM sessions WHERE id=?', mine)['granted_access'] in (None, '', '{}', '[]')


def test_ownerless_rows_stop_syncing_once_another_person_has_an_account(pair):
    a, b = pair
    agent_id = str(uuid.uuid4())
    b.run("INSERT INTO agents (id, name, system_prompt, owner_id) VALUES (?, 'Old', 'x', '')", agent_id)
    a.run("INSERT INTO agents (id, name, system_prompt, owner_id) VALUES (?, 'Old', 'x', '')", agent_id)
    b.engine.snapshot()
    sync(a, b)
    b.run("INSERT INTO users (id, name, email) VALUES ('other', 'Kofi', 'kofi@example.com')")
    a.run("UPDATE agents SET name='Changed on A' WHERE id=?", agent_id)
    sync(a, b)
    assert b.one('SELECT name FROM agents WHERE id=?', agent_id)['name'] == 'Old'


def test_starter_agents_with_different_descriptions_stay_two(pair):
    from cognitrix.agents.starter_team import RESEARCHER

    a, b = pair
    on_a = a.add_agent('Researcher', RESEARCHER.render('Ama'), description='Finds things')
    on_b = b.add_agent('Researcher', RESEARCHER.render('Ama'), description='My own words')
    sync(a, b)
    for d in (a, b):
        ids = sorted(r['id'] for r in d.run("SELECT id FROM agents WHERE name='Researcher'").fetchall())
        assert ids == sorted([on_a, on_b])


def test_a_chat_that_arrived_before_its_merged_agent_points_at_the_kept_one(pair):
    from cognitrix.agents.starter_team import RESEARCHER

    a, b = pair
    on_a = a.add_agent('Researcher', RESEARCHER.render('Ama'))
    on_b = b.add_agent('Researcher', RESEARCHER.render('Ama'))
    keep, other = sorted([on_a, on_b])
    src, dst = (a, b) if other == on_a else (b, a)  # the device whose copy loses sends a chat first
    chat_id = str(uuid.uuid4())
    _session(src, chat_id, [{'role': 'user', 'content': 'hi'}], agent_id=other)
    for d, mine in ((a, on_a), (b, on_b)):
        d.run('CREATE TABLE localruns (id TEXT PRIMARY KEY, acl_agent_ids TEXT)')
        d.run('INSERT INTO localruns VALUES (?, ?)', 'run', json.dumps([mine]))
    src.engine.capture()
    chat_entries = [e for e in src.engine.entries_after({}, limit=100) if e['t'] == 'sessions']
    dst.engine.apply(chat_entries)
    sync(a, b)
    for d in (a, b):
        assert d.one('SELECT agent_id FROM sessions WHERE id=?', chat_id)['agent_id'] == keep
        assert json.loads(d.one("SELECT acl_agent_ids FROM localruns WHERE id='run'")['acl_agent_ids']) == [keep]


async def test_synced_chats_are_repaired_repointed_and_cleaned_up(pair):
    from odbms import DBMS

    from cognitrix.devices.chats import reconcile_chats
    from cognitrix.session_ownership import SessionOwnership, owned_session_ids

    a, b = pair
    agent_id = a.add_agent('Helper')
    chat_id = str(uuid.uuid4())
    _session(a, chat_id, [{'role': 'user', 'content': 'hi'}], agent_id=agent_id, datetime='2026-12-05 09:00')
    sync(a, b)
    await DBMS.initialize_async('sqlite', database=str(b.path))
    await SessionOwnership.create_table_async()
    # A crash after the chat arrived: the full repair at start makes its record.
    assert await reconcile_chats('user-b', None, b.engine) == 1
    assert await owned_session_ids('user-b') == [chat_id]
    # Its agent became another id here: the record follows.
    b.run('UPDATE sessions SET agent_id=? WHERE id=?', 'other-agent', chat_id)
    assert await reconcile_chats('user-b', [chat_id], b.engine) == 1
    assert (await SessionOwnership.find_one({'session_id': chat_id})).agent_id == 'other-agent'
    b.run('UPDATE sessions SET agent_id=? WHERE id=?', agent_id, chat_id)
    await reconcile_chats('user-b', [chat_id], b.engine)
    b.engine.capture()
    # Deleted on the other device: this install's record goes too.
    a.run('DELETE FROM sessions WHERE id=?', chat_id)
    sync(a, b)
    assert b.one('SELECT id FROM sessions WHERE id=?', chat_id) is None
    assert await reconcile_chats('user-b', [chat_id], b.engine) == 1
    assert await SessionOwnership.find_one({'session_id': chat_id}) is None


def test_an_unsigned_refusal_never_reads_as_removed():
    import asyncio

    import aiohttp

    from cognitrix.devices import wire

    class FakeWS:
        async def receive(self):
            return aiohttp.WSMessage(aiohttp.WSMsgType.TEXT, json.dumps({'t': 'refused', 'code': 'removed'}), None)

    with pytest.raises(wire.WireError) as caught:
        asyncio.run(wire._recv_json(FakeWS()))  # noqa: SLF001
    assert caught.value.code == 'refused'


async def test_a_removal_older_than_this_devices_admission_is_ignored(two):
    _, _, sa, sb = two
    await _pair(sa, sb)
    mine = next(d for d in await __import__('asyncio').to_thread(sb.engine.devices)
                if d['id'] == sb.home.identity().id)
    assert not await sb._removal_stands('2000-01-01T00:00:00')  # noqa: SLF001
    assert await sb._removal_stands(mine['added_at'] + 'z')  # noqa: SLF001


async def test_a_removed_device_cant_register_a_handshake_it_started_before(two):
    _, _, sa, sb = two
    await _pair(sa, sb)
    await _until(lambda: len(sa.channels) == 1)
    b_id = sb.home.identity().id
    await sa.remove('user-a', b_id)
    sa.next_try.clear()
    sb.next_try.clear()
    await sb.dial_all(force=True)
    await __import__('asyncio').sleep(1)
    assert b_id not in sa.channels


async def test_canceling_after_approval_finishes_the_join(two):
    a, b, sa, sb = two
    kept = b.add_agent('On the VPS')
    made = await sa.make_code('user-a')
    await sb.start_join('user-b', f'127.0.0.1:{sa.port}', made['code'], fresh=True)
    request = await _until(lambda: sa.pending_requests())
    sb.join['state'] = 'finalizing'  # as it is between approval and the group being saved
    from cognitrix.devices.service import DeviceError

    with pytest.raises(DeviceError):
        sb.cancel_join('user-b')
    sb.join['state'] = 'waiting'
    sa.decide(request[0]['id'], True)
    await _until(lambda: sb.join_status().get('state') == 'joined')
    assert sb.home.group() and not sb.home.group().get('fresh_pending')
    assert b.one('SELECT id FROM agents WHERE id=?', kept) is None


async def test_an_interrupted_start_fresh_finishes_at_the_next_start(tmp_path, template):
    from cognitrix.devices.identity import Home
    from cognitrix.devices.service import DeviceSync

    b = Device(tmp_path, template, 'vps', 'user-b')
    kept = b.add_agent('Mine')
    home = Home(tmp_path / 'home-b')
    home.save_group({'id': 'g1', 'owner': 'user-b', 'joined_at': 1, 'fresh_pending': True})
    sb = DeviceSync(str(b.path), host='127.0.0.1', port=0, home=home)
    await sb.start()
    try:
        assert b.one('SELECT id FROM agents WHERE id=?', kept) is None
        assert not home.group().get('fresh_pending')
    finally:
        await sb.stop()


async def test_another_person_sees_nothing_of_a_removed_devices_old_group(two):
    _, _, sa, sb = two
    await _pair(sa, sb)
    await sa.remove('user-a', sb.home.identity().id)
    await _until(lambda: sb.home.group().get('removed'))
    other = await sb.status('someone-else')
    assert not other['mine'] and other['devices'] == []
    assert (await sb.status('user-b'))['devices']


async def test_a_code_on_an_unsupported_database_makes_no_group(tmp_path):
    from cognitrix.devices.identity import Home
    from cognitrix.devices.service import DeviceError, DeviceSync

    s = DeviceSync(None, host='127.0.0.1', port=0, home=Home(tmp_path / 'home-x'))

    def unsupported():
        raise DeviceError('Device sync needs the built-in SQLite database for now.', 409)

    s.db_path = unsupported
    with pytest.raises(DeviceError):
        await s.make_code('user-x')
    assert not s.home.group()
    assert await s.leave('user-x') == []


async def test_leave_survives_a_cancelled_request_and_joins_overlapping_calls(two, monkeypatch):
    import asyncio

    from cognitrix.devices.service import DeviceError

    a, _, sa, sb = two
    await _pair(sa, sb)
    await _until(lambda: len(sa.channels) == 1 and len(sb.channels) == 1)
    delivering, resume = asyncio.Event(), asyncio.Event()
    deliver = sb._tell_leaving
    attempts = []

    async def pause_delivery(peer, channel, exchange, departure):
        attempts.append(departure['s'])
        delivering.set()
        await resume.wait()
        await deliver(peer, channel, exchange, departure)

    monkeypatch.setattr(sb, '_tell_leaving', pause_delivery)
    first = asyncio.create_task(sb.leave('user-b'))
    try:
        await asyncio.wait_for(delivering.wait(), 5)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        with pytest.raises(DeviceError) as denied:
            await sb.leave('another-user')
        assert denied.value.status == 403
        other = asyncio.create_task(sb.leave('user-b'))
        retry = asyncio.create_task(sb.leave('user-b'))
        stopping = asyncio.create_task(sb.stop())
        await asyncio.sleep(0)
        assert not stopping.done()
    finally:
        resume.set()
    assert await asyncio.wait_for(asyncio.gather(other, retry), 5) == [[], []]
    await asyncio.wait_for(stopping, 5)
    assert len(attempts) == 1
    assert _removed_on(a, sa, sb.home.identity().id)
    assert not sb.home.group()


async def test_leaving_counts_a_device_that_acknowledged_as_told(two):
    _, _, sa, sb = two
    await _pair(sa, sb)
    await _until(lambda: len(sa.channels) == 1 and len(sb.channels) == 1)
    assert await sb.leave('user-b') == []
    await _until(lambda: any(d.get('removed_at') for d in sa.engine.devices() if d['id'] != sa.home.identity().id))


def _removed_on(device, sync_service, leaver_id: str) -> bool:
    return any(d['id'] == leaver_id and d.get('removed_at') for d in sync_service.engine.devices())


@pytest.mark.parametrize('skipped_rows', [0, 500], ids=['owned-only', 'skipped-first-page'])
async def test_leaving_behind_a_backlog_is_told_only_once_the_departure_landed(two, skipped_rows):
    a, b, sa, sb = two
    await _pair(sa, sb)
    await _until(lambda: len(sa.channels) == 1 and len(sb.channels) == 1)
    me = sb.home.identity().id
    await _until(lambda: sb.engine.dirty_count() == 0)
    async with sb.lock:
        sb._tasks[0].cancel()  # the capture loop: everything below stays waiting, ahead of the departure
    # Other people's rows dirty the database too, but produce no journal entries.
    b.db.executemany('INSERT INTO agents (id, owner_id, name) VALUES (?, ?, ?)',
                     [(f'!other-{i}', 'another-owner', 'Private agent') for i in range(skipped_rows)])
    for i in range(510):  # more than one capture takes
        b.add_agent(f'Imported {i}')
    real = sb._handle

    async def skip_incoming_changes(peer, channel, msg):
        # Only leave() itself may journal the departure (applying incoming
        # changes would collect it too, and hide a miss).
        if msg.get('t') not in ('entries', 'caught_up'):
            await real(peer, channel, msg)

    sb._handle = skip_incoming_changes
    untold = await sb.leave('user-b')
    assert untold == []
    # Told means the departure is recorded there already.
    assert _removed_on(a, sa, me)
    assert a.one("SELECT COUNT(*) FROM agents WHERE name LIKE 'Imported %'")[0] == 510
    assert a.one("SELECT COUNT(*) FROM agents WHERE name = 'Private agent'")[0] == 0


async def test_the_departure_has_its_own_sequence_number(two):
    from cognitrix.devices.tables import DEVICES_TABLE

    a, b, sa, sb = two
    await _pair(sa, sb)
    me = sb.home.identity().id
    for i in range(510):
        b.add_agent(f'Waiting {i}')
    seen = []
    real = sb.engine.capture_row

    def spy(table, row_id):
        entry = real(table, row_id)
        seen.append(entry)
        # A write right after the departure gets a later number; the wait
        # below is for the departure's, not for this one's.
        conn = sqlite3.connect(str(b.path))
        conn.execute("UPDATE agents SET description='later' WHERE name='Waiting 0'")
        conn.commit()
        conn.close()
        return entry

    sb.engine.capture_row = spy
    assert await sb.leave('user-b') == []
    entry = seen[0]
    assert entry['t'] == DEVICES_TABLE and entry['r'] == me and entry['b']['removed_at']['v']
    assert _removed_on(a, sa, me)


def _use_legacy_wire(receiver, peer_id, monkeypatch):
    """The previous protocol ignored unknown messages and used a vector-only ACK for entries."""
    from cognitrix.devices.wire import Channel

    fields = {'entries': ('items',), 'need': ('items',), 'have': ('v', 'needs'), 'caught_up': ('v',), 'ack': ('v',)}
    handle = receiver._handle
    send = Channel.send

    def legacy_message(msg):
        return {k: v for k, v in msg.items() if k == 't' or k in fields[msg['t']]}

    async def receive(peer, channel, msg):
        if msg['t'] in fields:
            await handle(peer, channel, legacy_message(msg))

    async def reply(channel, msg):
        if channel.peer.get('device') != peer_id:
            await send(channel, msg)
        elif msg['t'] in fields:
            await send(channel, legacy_message(msg))

    monkeypatch.setattr(receiver, '_handle', receive)
    monkeypatch.setattr(Channel, 'send', reply)


@pytest.mark.parametrize('legacy_peer', [False, True], ids=['current', 'vector-only'])
async def test_a_device_that_applied_the_departure_past_a_gap_counts_as_told(two, legacy_peer, monkeypatch):
    import asyncio

    a, b, sa, sb = two
    await _pair(sa, sb)
    await _until(lambda: len(sa.channels) == 1 and len(sb.channels) == 1)
    agent_id = b.add_agent('Edited twice')
    await _until(lambda: a.one('SELECT id FROM agents WHERE id=?', agent_id))
    await _until(lambda: sb.peer_vectors.get(sa.home.identity().id, {}).get(sb.home.identity().id, 0)
                 >= sb.engine.vector()[sb.home.identity().id])
    me = sb.home.identity().id
    if legacy_peer:
        _use_legacy_wire(sa, me, monkeypatch)

    async def hold(entries):  # the laptop misses both edits
        return None

    sb._push = hold
    for text in ('first', 'second'):
        b.run('UPDATE agents SET description=? WHERE id=?', text, agent_id)
        await _until(lambda: sb.engine.dirty_count() == 0)
        await asyncio.sleep(0.01)
    known = sb.peer_vectors[sa.home.identity().id].get(me, 0)
    left = sb.engine.entries_after({me: known}, limit=100)
    mine = [e for e in left if e['o'] == me]
    # The first edit was replaced by the second: the log has a gap there.
    assert len(mine) == 1 and mine[0]['s'] > known + 1
    del sb._push
    assert await sb.leave('user-b') == []
    assert _removed_on(a, sa, me)
    assert a.one('SELECT description FROM agents WHERE id=?', agent_id)[0] == 'second'


async def test_leave_finishes_a_requested_chat_repair_before_the_peer_disconnects(two):
    import asyncio

    a, b, sa, sb = two
    await _pair(sa, sb)
    chat_id = str(uuid.uuid4())
    initial = [{'role': 'user', 'content': 'original'}]
    _session(b, chat_id, initial)
    await _until(lambda: a.one('SELECT id FROM sessions WHERE id=?', chat_id))
    peer, me = sa.home.identity().id, sb.home.identity().id
    await _until(lambda: sb.peer_vectors.get(peer, {}).get(me, 0) >= sb.engine.vector()[me])

    # Journal divergent changes before sending either one. The recipient has
    # rewritten the base of the append and must request the whole chat at Leave.
    async with sa.lock, sb.lock:
        a.run('UPDATE sessions SET chat=? WHERE id=?', json.dumps([{'role': 'user', 'content': 'rewrite'}]), chat_id)
        sa.engine.capture()
        # Give the append a strictly later timestamp than the replacement.
        await asyncio.sleep(0.01)
        final = {'role': 'user', 'content': 'last message'}
        b.run('UPDATE sessions SET chat=? WHERE id=?', json.dumps([*initial, final]), chat_id)
        entries = sb.engine.capture()
        assert any(e['r'] == chat_id and e['b']['chat'].get('a') == [final] for e in entries)

    assert await sb.leave('user-b') == []
    assert _removed_on(a, sa, me)
    assert sa.engine.needs() == []
    assert _chat(a, chat_id) == ['rewrite', 'last message']


class _StalledChannel:
    def __init__(self, departing_device):
        import asyncio

        self.peer = {'device': 'stalled', 'pub': 'x'}
        self.departing_device = departing_device
        self.incoming = asyncio.Queue()
        self.greeted = asyncio.Event()
        self.blocked = asyncio.Event()
        self.closed = asyncio.Event()

    async def send(self, msg):
        if msg['t'] == 'have':
            self.incoming.put_nowait({'t': 'have', 'v': msg['v']})
        elif msg['t'] == 'caught_up':
            self.greeted.set()
        elif msg['t'] == 'entries':
            if any(e['r'] == self.departing_device and e['b'].get('removed_at', {}).get('v') for e in msg['items']):
                self.blocked.set()
                await self.closed.wait()
            else:
                self.incoming.put_nowait({'t': 'ack', 'v': {}})

    async def recv(self):
        return await self.incoming.get()

    async def close(self):
        self.closed.set()
        self.incoming.put_nowait(None)


async def test_one_stalled_device_doesnt_hold_up_telling_the_others(two, monkeypatch):
    import asyncio

    from cognitrix.devices import service

    monkeypatch.setattr(service, 'LEAVE_ACK_WAIT_S', 5)
    a, b, sa, sb = two
    await _pair(sa, sb)
    await _until(lambda: len(sa.channels) == 1 and len(sb.channels) == 1)
    sb.engine.put_device('stalled', name='Stalled', public_key='x', added_at='2026-01-01 00:00:00')
    stalled = _StalledChannel(sb.home.identity().id)
    session = asyncio.create_task(sb._session(stalled, False, sb.home.group()['id'], sb.generation))
    try:
        await asyncio.wait_for(stalled.greeted.wait(), 5)
        for i in range(410):
            b.add_agent(f'Pending {i}')
        # Exercise the worst order for a serial sender: the blocked peer first.
        healthy_id = sa.home.identity().id
        sb.channels[healthy_id] = sb.channels.pop(healthy_id)
        async with asyncio.timeout(6), asyncio.TaskGroup() as tasks:
            leave = tasks.create_task(sb.leave('user-b'))
            await stalled.blocked.wait()
            await _until(lambda: _removed_on(a, sa, sb.home.identity().id))
            assert not stalled.closed.is_set()
        assert leave.result() == ['Stalled']
    finally:
        await stalled.close()
        await session


def test_an_http_tailnet_address_goes_through_the_tailscale_helper(monkeypatch):
    from cognitrix.devices import routes
    from cognitrix.tailscale import outbound

    monkeypatch.setattr(outbound, 'reach', lambda host, port: ('127.0.0.1', 40001))
    assert routes.via('laptop.tail1.ts.net:48215') == '127.0.0.1:40001'
    assert routes.url('http://laptop.tail1.ts.net:48215', '/sync') == 'ws://127.0.0.1:40001/sync'
    assert routes.url('https://laptop.tail1.ts.net', '/sync') == 'wss://127.0.0.1:40001/sync'
    assert routes.dial_options('https://laptop.tail1.ts.net')['server_hostname'] == 'laptop.tail1.ts.net'
    assert routes.dial_options('http://192.168.1.4:48215') == {}
