"""Saved sign-ins and provider keys travel sealed with the group key
(cognitrix/devices/sealed.py, cognitrix/devices/provider_keys.py)."""
from __future__ import annotations

import json
import uuid
from types import SimpleNamespace

import pytest
from test_device_sync import _pair, _until, pair, sync, template, two  # noqa: F401 - fixtures

from cognitrix.common.secret_box import seal, unseal_or_empty
from cognitrix.devices import sealed

pytestmark = pytest.mark.sqlite_only


@pytest.fixture(autouse=True)
def _own_keys(tmp_path, monkeypatch):
    monkeypatch.setenv('COGNITRIX_DEVICES_DIR', str(tmp_path / 'devices'))


def test_the_newest_key_seals_and_every_key_opens():
    sealed.ensure()
    first = sealed.seal('sk-one')
    assert first.startswith(sealed.PREFIX) and 'sk-one' not in first
    sealed.new_key()
    second = sealed.seal('sk-two')
    assert first.split(':')[2] != second.split(':')[2]
    assert sealed.open_(first) == 'sk-one' and sealed.open_(second) == 'sk-two'
    # Kept sealed with this install's own secret box at rest.
    raw = (sealed._folder() / sealed.FILE).read_text()  # noqa: SLF001
    assert all(k['key'] not in raw for k in sealed.keys())


def test_keys_another_device_told_are_learnt_and_unknown_ones_dont_open():
    sealed.ensure()
    other = {'id': 'abc123', 'at': 1.0, 'key': 'x' * 43 + '='}
    from cryptography.fernet import Fernet

    other['key'] = Fernet.generate_key().decode()
    token = f'{sealed.PREFIX}abc123:' + Fernet(other['key'].encode()).encrypt(b'hello').decode()
    with pytest.raises(sealed.Unreadable):
        sealed.open_(token)
    assert sealed.learn([other, {'id': 'bad', 'key': 'short'}])
    assert not sealed.learn([other])  # nothing new the second time
    assert sealed.open_(token) == 'hello'
    sealed.forget()
    assert sealed.keys() == []


def _sign_in(d, name: str, value: str, **extra) -> str:
    row_id = str(uuid.uuid4())
    cols = {'id': row_id, 'owner_id': d.owner, 'name': name, 'kind': 'token', 'allowed_hosts': '["api.github.com"]',
            'secret': seal(json.dumps({'value': value})), 'hint': value[-4:], **extra}
    d.run(f'INSERT INTO credentials ({", ".join(cols)}) VALUES ({", ".join("?" for _ in cols)})', *cols.values())
    return row_id


def test_a_saved_sign_in_reaches_the_other_device_sealed_for_the_group_only(pair):  # noqa: F811
    a, b = pair
    row_id = _sign_in(a, 'GITHUB_TOKEN', 'ghp_supersecret1234', last_used_at='2026-12-05 10:00:00')
    sync(a, b)
    row = b.one('SELECT * FROM credentials WHERE id=?', row_id)
    assert row['owner_id'] == 'user-b' and row['name'] == 'GITHUB_TOKEN'
    assert json.loads(unseal_or_empty(row['secret'])) == {'value': 'ghp_supersecret1234'}
    assert row['last_used_at'] is None  # when it was used last is each device's own
    # The log, which keeps entries for devices that are away, never holds it
    # as it is, nor sealed with this install's own key.
    bodies = ' '.join(r[0] for r in a.db.execute("SELECT body FROM synclog WHERE tbl='credentials'"))
    assert 'ghp_supersecret' not in bodies and 'enc:v1:' not in bodies and sealed.PREFIX in bodies
    # Sealed afresh each time, but nothing changed: nothing goes out again.
    assert not [e for e in a.engine.capture() + b.engine.capture() if e['t'] == 'credentials']
    # A new value does go, and wins there.
    a.run('UPDATE credentials SET secret=? WHERE id=?', seal(json.dumps({'value': 'ghp_rotated5678'})), row_id)
    sync(a, b)
    row = b.one('SELECT secret FROM credentials WHERE id=?', row_id)
    assert json.loads(unseal_or_empty(row['secret'])) == {'value': 'ghp_rotated5678'}


def test_a_sign_in_kept_on_this_device_stays_and_wins_its_name_here(pair):  # noqa: F811
    a, b = pair
    kept = _sign_in(a, 'OPENAI_KEY', 'sk-laptop-only-1234', device_only=1)
    shared = _sign_in(b, 'OPENAI_KEY', 'sk-from-the-vps-9999')
    sync(a, b)
    assert b.one('SELECT COUNT(*) FROM credentials WHERE id=?', kept)[0] == 0
    # The VPS's arrives alongside; the one kept here is the one used here.
    assert a.one('SELECT COUNT(*) FROM credentials WHERE id=?', shared)[0] == 1


async def test_the_one_kept_here_is_used_for_its_name(monkeypatch):
    from cognitrix import credentials

    rows = [SimpleNamespace(name='KEY', device_only=False, id='shared'),
            SimpleNamespace(name='KEY', device_only=True, id='mine')]

    async def load_rows(owner):
        return rows

    monkeypatch.setattr(credentials, 'load_rows', load_rows)
    assert (await credentials.find_row('me', 'KEY')).id == 'mine'
    resolver = await credentials.Resolver.for_owner('me')
    assert resolver.rows['KEY'].id == 'mine'


def test_a_value_sealed_with_a_key_not_heard_of_yet_is_asked_for_again(pair, monkeypatch):  # noqa: F811
    a, b = pair
    sealed.ensure()
    row_id = _sign_in(a, 'SLACK_TOKEN', 'xoxb-1234567890')
    a.engine.capture()
    entries = a.engine.entries_after(b.engine.vector(), limit=100)
    known = sealed.keys
    monkeypatch.setattr(sealed, 'keys', lambda: [])  # the VPS hasn't heard of the key yet
    b.engine.apply(entries, upto=a.engine.vector())
    assert ('credentials', row_id, 'secret') in b.engine.needs()
    monkeypatch.setattr(sealed, 'keys', known)
    for need in b.engine.needs():
        full = a.engine.full_entry(*need)
        if full:
            b.engine.apply([full])
    row = b.one('SELECT secret FROM credentials WHERE id=?', row_id)
    assert json.loads(unseal_or_empty(row['secret'])) == {'value': 'xoxb-1234567890'}
    assert ('credentials', row_id, 'secret') not in b.engine.needs()


# -- provider keys -----------------------------------------------------------------


class _Rows:
    """SharedProviderKey, as rows in a list (one device group's database)."""

    def __init__(self):
        self.rows: list[SimpleNamespace] = []

    def __call__(self, **values):
        rows = self

        class _New(SimpleNamespace):
            async def save(self):
                rows.rows.append(SimpleNamespace(id=str(uuid.uuid4()), **values))
        return _New(**values)

    async def find(self, query):
        return [r for r in self.rows if r.owner_id == query['owner_id']]

    async def update_one(self, query, values):
        for r in self.rows:
            if r.id == query['id']:
                vars(r).update(values)

    async def delete_many(self, query):
        self.rows = [r for r in self.rows if r.id != query['id']]


@pytest.fixture
def keys_here(tmp_path, monkeypatch):
    from cognitrix.devices import provider_keys
    from cognitrix.models import shared_provider_key
    from cognitrix.providers import saved_keys

    table = _Rows()
    monkeypatch.setattr(shared_provider_key, 'SharedProviderKey', table)

    def on(device: str):
        monkeypatch.setattr(saved_keys, 'keys_file', lambda: tmp_path / f'{device}-keys.json')
        monkeypatch.setattr(saved_keys, '_cache', None)

    async def reconcile():
        return await provider_keys._reconcile('me', await provider_keys._rows('me'))  # noqa: SLF001

    return SimpleNamespace(on=on, reconcile=reconcile, table=table, keys=saved_keys)


async def test_provider_keys_go_to_the_others_and_follow_them(keys_here, monkeypatch):
    k = keys_here
    k.on('laptop')
    k.keys.set_saved_key('anthropic', 'sk-ant-laptop')
    assert not await k.reconcile()  # nothing changed here; it went out
    assert len(k.table.rows) == 1 and unseal_or_empty(k.table.rows[0].secret) == 'sk-ant-laptop'
    # The VPS had none: it takes the laptop's.
    k.on('vps')
    assert await k.reconcile()
    assert k.keys.saved_providers() == {'anthropic': 'sk-ant-laptop'}
    # Replaced on the VPS: it goes back out, and the laptop follows.
    k.keys.set_saved_key('anthropic', 'sk-ant-new')
    await k.reconcile()
    k.on('laptop')
    assert await k.reconcile()
    assert k.keys.saved_providers() == {'anthropic': 'sk-ant-new'}
    # Removed on the laptop: removed on the VPS too.
    k.keys.set_saved_key('anthropic', '')
    await k.reconcile()
    assert k.table.rows == []
    k.on('vps')
    assert await k.reconcile()
    assert k.keys.saved_providers() == {}


async def test_a_provider_key_kept_on_this_device_neither_goes_nor_is_replaced(keys_here, monkeypatch):
    k = keys_here
    k.on('vps')
    k.keys.set_saved_key('openai', 'sk-vps-only')
    k.keys.set_device_only('openai', True)
    await k.reconcile()
    assert k.table.rows == []
    k.on('laptop')
    k.keys.set_saved_key('openai', 'sk-laptop')
    await k.reconcile()
    k.on('vps')
    assert not await k.reconcile()
    assert k.keys.saved_providers() == {'openai': 'sk-vps-only'}


async def test_only_the_persons_own_keys_are_shared(monkeypatch):
    from cognitrix.devices import provider_keys
    from cognitrix.models.user import User

    people = [SimpleNamespace(id='me', role='member'), SimpleNamespace(id='admin', role='admin')]

    async def all_users():
        return people

    monkeypatch.setattr(User, 'all', staticmethod(all_users))
    assert not await provider_keys.may_share('me')  # a team server's keys are whoever runs it
    assert await provider_keys.may_share('admin')
    people.pop()
    assert await provider_keys.may_share('me')  # an install of one's own


async def test_removing_a_device_makes_a_new_group_key(two):  # noqa: F811
    a, b, sa, sb = two
    await _pair(sa, sb)
    await _until(lambda: len(sa.channels) == 1 and len(sb.channels) == 1)
    before = [k['id'] for k in sealed.keys()]
    assert before
    await sa.remove('user-a', sb.home.identity().id)
    after = [k['id'] for k in sealed.keys()]
    assert len(after) == len(before) + 1 and after[:-1] == before


def test_a_key_made_when_a_device_is_taken_out_never_goes_to_it():
    sealed.ensure()
    devices = [{'id': 'b', 'added_at': '2026-12-01 10:00:00'},
               {'id': 'c', 'added_at': '2026-12-01 10:00:00', 'removed_at': '2026-12-05 10:00:00'}]
    made = sealed.new_key(devices)
    assert made['not'] == {'c': '2026-12-05 10:00:00'}
    assert made['id'] in [k['id'] for k in sealed.keys_for('b', '2026-12-01 10:00:00')]
    assert made['id'] not in [k['id'] for k in sealed.keys_for('c', '2026-12-01 10:00:00')]
    assert sealed.barred('c', '2026-12-01 10:00:00') and not sealed.barred('b', '2026-12-01 10:00:00')
    # Added back after that: keys may go to it again.
    assert not sealed.barred('c', '2026-12-06 09:00:00')
    # A device that hears of the key before the removal: a key it makes next
    # still bars the removed device.
    later = sealed.new_key([{'id': 'c', 'added_at': '2026-12-01 10:00:00'}])
    assert later['not'] == {'c': '2026-12-05 10:00:00'}
    # The list travels with the key and is kept.
    sealed.forget()
    assert sealed.learn([made, later])
    assert {k['id']: k['not'] for k in sealed.keys()} == {made['id']: made['not'], later['id']: later['not']}


class _Channel:
    def __init__(self):
        self.sent, self.closed = [], False

    async def send(self, msg):
        self.sent.append(msg)

    async def close(self):
        self.closed = True


async def test_a_new_key_heard_before_the_removal_is_never_passed_to_the_removed_device(two):  # noqa: F811
    import asyncio

    from cryptography.fernet import Fernet

    a, b, sa, sb = two
    await _pair(sa, sb)
    await _until(lambda: len(sa.channels) == 1 and len(sb.channels) == 1)
    laptop = sa.home.identity().id
    # A third device the VPS still syncs with: taken out on the laptop, and
    # the VPS hasn't heard yet.
    await asyncio.to_thread(sb.engine.put_device, 'dev-c', name='Old PC', public_key='pk-c',
                            added_at='2026-12-01 10:00:00')
    third = _Channel()
    sb.channels['dev-c'] = third
    other = _Channel()
    sb.channels['dev-d'] = other
    await asyncio.to_thread(sb.engine.put_device, 'dev-d', name='Phone', public_key='pk-d',
                            added_at='2026-12-01 10:00:00')
    key = {'id': 'k-after-c', 'at': 9e9, 'key': Fernet.generate_key().decode(),
           'not': {'dev-c': '2026-12-05 10:00:00'}}
    await sb._handle(laptop, sb.channels[laptop], {'t': 'keys', 'keys': [key]})  # noqa: SLF001
    assert third.closed and not third.sent and 'dev-c' not in sb.channels and 'dev-c' in sb.removed_peers
    # Passed on to the others, the new key among them.
    assert other.sent and 'k-after-c' in [k['id'] for k in other.sent[-1]['keys']]
    sb.channels.pop('dev-d', None)


async def test_a_device_that_joins_gets_the_keys_with_its_welcome(two, monkeypatch):  # noqa: F811
    a, b, sa, sb = two
    learnt = []
    real = sealed.learn
    monkeypatch.setattr(sealed, 'learn', lambda entries: learnt.append(entries) or real(entries))
    await _pair(sa, sb)
    assert learnt and learnt[0] and {k['id'] for k in learnt[0]} <= {k['id'] for k in sealed.keys()}
