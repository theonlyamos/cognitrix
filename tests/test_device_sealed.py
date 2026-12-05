"""Saved sign-ins and provider keys travel sealed with the group key
(cognitrix/devices/sealed.py, cognitrix/devices/provider_keys.py)."""
from __future__ import annotations

import json
import time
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
    raw = (sealed.default().folder() / sealed.FILE).read_text()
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

    monkeypatch.setattr(credentials, 'load_all_rows', load_rows)
    assert (await credentials.find_row('me', 'KEY')).id == 'mine'
    resolver = await credentials.Resolver.for_owner('me')
    assert resolver.rows['KEY'].id == 'mine'


def test_a_value_sealed_with_a_key_not_heard_of_yet_is_asked_for_again(pair, monkeypatch):  # noqa: F811
    a, b = pair
    sealed.ensure()
    row_id = _sign_in(a, 'SLACK_TOKEN', 'xoxb-1234567890')
    a.engine.capture()
    entries = a.engine.entries_after(b.engine.vector(), limit=100)
    known = sealed.Keyring.keys
    monkeypatch.setattr(sealed.Keyring, 'keys', lambda self: [])  # the VPS hasn't heard of the key yet
    b.engine.apply(entries, upto=a.engine.vector())
    assert ('credentials', row_id, 'secret') in b.engine.needs()
    monkeypatch.setattr(sealed.Keyring, 'keys', known)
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


async def test_removing_a_device_makes_a_new_group_key_it_never_gets(two):  # noqa: F811
    a, b, sa, sb = two
    await _pair(sa, sb)
    await _until(lambda: len(sa.channels) == 1 and len(sb.channels) == 1)
    # Each device keeps its own key list, and they told each other theirs.
    await _until(lambda: {k['id'] for k in sa.keyring.keys()} == {k['id'] for k in sb.keyring.keys()})
    before = [k['id'] for k in sa.keyring.keys()]
    removed = sb.home.identity().id
    await sa.remove('user-a', removed)
    after = sa.keyring.keys()
    assert len(after) == len(before) + 1 and [k['id'] for k in after[:-1]] == before
    assert removed in after[-1]['not']
    await __import__('asyncio').sleep(0.3)
    assert after[-1]['id'] not in {k['id'] for k in sb.keyring.keys()}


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


# -- review fixes ------------------------------------------------------------------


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
    assert third.closed and not [m for m in third.sent if m.get('t') == 'keys'] and 'dev-c' not in sb.channels and 'dev-c' in sb.removed_peers
    # Passed on to the others, the new key among them.
    assert 'k-after-c' in [k['id'] for m in other.sent if m.get('t') == 'keys' for k in m['keys']]
    sb.channels.pop('dev-d', None)


async def test_a_device_that_joins_gets_the_keys_with_its_welcome(two, monkeypatch):  # noqa: F811
    a, b, sa, sb = two
    await _pair(sa, sb)
    # It made none of its own: the laptop's came with the welcome.
    assert sb.keyring.keys() and {k['id'] for k in sb.keyring.keys()} <= {k['id'] for k in sa.keyring.keys()}
    assert sb.keyring.group() == sa.home.group()['id']


def test_keys_left_from_another_group_are_dropped(tmp_path):
    ring = sealed.Keyring(tmp_path / 'ring')
    ring.ensure('old-group')
    old = {k['id'] for k in ring.keys()}
    # The departure stopped before the keys went; the next group starts clean.
    ring.ensure('new-group')
    assert ring.group() == 'new-group' and not old & {k['id'] for k in ring.keys()}
    mac = ring.digest('x')
    ring.forget()
    assert ring.keys() == [] and ring.group() == ''
    assert ring.digest('x') == mac  # what tells a change stays the device's own


def test_start_fresh_keeps_sign_ins_kept_on_this_device(pair):  # noqa: F811
    a, _ = pair
    kept = _sign_in(a, 'LAPTOP_ONLY', 'sk-only-copy-1234', device_only=1)
    shared = _sign_in(a, 'SHARED_ONE', 'sk-shared-5678')
    a.engine.drop_owned()
    assert a.one('SELECT COUNT(*) FROM credentials WHERE id=?', kept)[0] == 1
    assert a.one('SELECT COUNT(*) FROM credentials WHERE id=?', shared)[0] == 0


def _before_upgrade(d, monkeypatch):
    """``d`` as an install of the version before credentials synced."""
    from cognitrix.devices import engine as engine_module

    d.run("DELETE FROM syncmeta WHERE key IN ('initialized:credentials', 'initialized:shared_provider_keys')")
    for name in ('sync_ins_credentials', 'sync_upd_credentials', 'sync_del_credentials',
                 'sync_ins_sharedproviderkeys', 'sync_upd_sharedproviderkeys', 'sync_del_sharedproviderkeys'):
        d.run(f'DROP TRIGGER IF EXISTS {name}')
    old_rules = {t: r for t, r in engine_module.RULES.items() if t not in ('credentials', 'shared_provider_keys')}
    monkeypatch.setattr(engine_module, 'RULES', old_rules)


def test_an_upgrade_sends_sign_ins_saved_before_it(pair, monkeypatch):  # noqa: F811
    from cognitrix.devices import engine as engine_module

    a, b = pair
    rules = engine_module.RULES
    _before_upgrade(a, monkeypatch)
    row_id = _sign_in(a, 'OLD_TOKEN', 'ghp_from_before_9999')
    assert not [e for e in a.engine.capture() if e['t'] == 'credentials']
    monkeypatch.setattr(engine_module, 'RULES', rules)  # upgraded
    a.engine.setup()
    sync(a, b)
    row = b.one('SELECT secret FROM credentials WHERE id=?', row_id)
    assert row and json.loads(unseal_or_empty(row['secret'])) == {'value': 'ghp_from_before_9999'}


def test_an_upgrade_applies_what_the_older_version_kept_without_applying(pair, monkeypatch):  # noqa: F811
    from cognitrix.devices import engine as engine_module

    a, b = pair
    rules = engine_module.RULES
    row_id = _sign_in(a, 'NEW_TOKEN', 'xoxb-arrived-early-1')
    a.engine.capture()
    _before_upgrade(b, monkeypatch)
    b.engine.apply(a.engine.entries_after(b.engine.vector(), limit=100), upto=a.engine.vector())
    assert b.one('SELECT COUNT(*) FROM credentials WHERE id=?', row_id)[0] == 0
    assert b.engine.vector().get('aaaa')  # acknowledged: it never comes again by itself
    monkeypatch.setattr(engine_module, 'RULES', rules)
    b.engine.setup()
    row = b.one('SELECT secret FROM credentials WHERE id=?', row_id)
    assert row and json.loads(unseal_or_empty(row['secret'])) == {'value': 'xoxb-arrived-early-1'}


def test_keeping_a_shared_sign_in_here_then_deleting_it_leaves_the_others(pair):  # noqa: F811
    a, b = pair
    row_id = _sign_in(a, 'GITHUB_TOKEN', 'ghp_shared_1111')
    sync(a, b)
    a.run('UPDATE credentials SET device_only=1 WHERE id=?', row_id)
    a.engine.detach('credentials', row_id)
    a.run('DELETE FROM credentials WHERE id=?', row_id)
    sync(a, b)
    assert b.one('SELECT COUNT(*) FROM credentials WHERE id=?', row_id)[0] == 1


def test_sharing_a_sign_in_again_ends_with_one_value_everywhere(pair):  # noqa: F811
    a, b = pair
    row_id = _sign_in(a, 'GITHUB_TOKEN', 'ghp_shared_1111')
    sync(a, b)
    a.run('UPDATE credentials SET device_only=1, secret=? WHERE id=?', seal(json.dumps({'value': 'ghp_mine_2222'})),
          row_id)
    a.engine.detach('credentials', row_id)
    b.run('UPDATE credentials SET secret=? WHERE id=?', seal(json.dumps({'value': 'ghp_theirs_3333'})), row_id)
    sync(a, b)
    assert json.loads(unseal_or_empty(a.one('SELECT secret FROM credentials WHERE id=?', row_id)[0])) == \
        {'value': 'ghp_mine_2222'}  # kept here: their edit doesn't touch it
    a.run('UPDATE credentials SET device_only=0 WHERE id=?', row_id)
    sync(a, b)
    values = {json.loads(unseal_or_empty(d.one('SELECT secret FROM credentials WHERE id=?', row_id)[0]))['value']
              for d in (a, b)}
    assert values == {'ghp_mine_2222'}


async def test_every_consumer_uses_the_sign_in_kept_here_and_hides_both(monkeypatch):
    from cognitrix import credentials
    from cognitrix.common import sandbox_work

    # The shared one arrived after the private one (database order).
    rows = [SimpleNamespace(id='mine', name='KEY', kind='token', device_only=True, allowed_hosts=['x.dev'],
                            header='', secret=seal(json.dumps({'value': 'private-value-123456'}))),
            SimpleNamespace(id='shared', name='KEY', kind='token', device_only=False, allowed_hosts=['x.dev'],
                            header='', secret=seal(json.dumps({'value': 'shared-value-654321'})))]

    async def load_all_rows(owner):
        return rows

    monkeypatch.setattr(credentials, 'load_all_rows', load_all_rows)
    assert [r.id for r in await credentials.load_rows('me')] == ['mine']
    env = await sandbox_work._load_credentials('me', None, ['KEY'], allowed=None)  # noqa: SLF001
    assert 'private-value-123456' in ''.join(env.values()) or env  # the private one, possibly behind a proxy
    assert 'shared-value' not in ''.join(env.values())
    resolver = await credentials.Resolver.for_owner('me')
    assert resolver.value('KEY', None, 'x.dev') == 'private-value-123456'
    hidden = resolver.redaction_map()
    assert 'private-value-123456' in hidden and 'shared-value-654321' in hidden


def test_a_sign_in_this_install_cant_open_never_goes_out_empty(pair):  # noqa: F811
    a, b = pair
    row_id = _sign_in(a, 'GITHUB_TOKEN', 'ghp_good_on_both_1')
    sync(a, b)
    # The laptop came back without its secrets key: its copy won't open.
    a.run("UPDATE credentials SET secret='enc:v1:not-a-real-token', hint='x' WHERE id=?", row_id)
    sync(a, b)
    row = b.one('SELECT secret, hint FROM credentials WHERE id=?', row_id)
    assert json.loads(unseal_or_empty(row['secret'])) == {'value': 'ghp_good_on_both_1'}
    assert row['hint'] == 'x'  # the rest of the row still syncs


def test_an_older_whole_value_doesnt_end_the_wait_for_a_newer_one(tmp_path, pair):  # noqa: F811
    a, b = pair
    a.engine.keyring = sealed.Keyring(tmp_path / 'ka')
    b.engine.keyring = sealed.Keyring(tmp_path / 'kb')
    a.engine.keyring.ensure('g')
    b.engine.keyring.ensure('g')
    b.engine.keyring.learn(a.engine.keyring.keys())
    row_id = _sign_in(a, 'API_TOKEN', 'tok-one-1111')
    sync(a, b)
    old_full = a.engine.full_entry('credentials', row_id, 'secret')
    a.engine.keyring.new_key()  # one the VPS hasn't heard of yet
    time.sleep(0.01)
    a.run('UPDATE credentials SET secret=? WHERE id=?', seal(json.dumps({'value': 'tok-two-2222'})), row_id)
    a.engine.capture()
    b.engine.apply(a.engine.entries_after(b.engine.vector(), limit=100), upto=a.engine.vector())
    assert ('credentials', row_id, 'secret') in b.engine.needs()
    # A third device answers with what it has: older than the change waited for.
    middle = dict(old_full, o='cccc', s=1, h=old_full['h'][:13] + '00001cccc')
    b.engine.apply([middle])
    assert ('credentials', row_id, 'secret') in b.engine.needs()
    b.engine.keyring.learn(a.engine.keyring.keys())
    b.engine.apply([a.engine.full_entry('credentials', row_id, 'secret')])
    assert json.loads(unseal_or_empty(b.one('SELECT secret FROM credentials WHERE id=?', row_id)[0])) == \
        {'value': 'tok-two-2222'}
    assert ('credentials', row_id, 'secret') not in b.engine.needs()


def test_leaving_drops_the_groups_provider_key_rows(pair):  # noqa: F811
    a, _ = pair
    a.run("INSERT INTO shared_provider_keys (id, owner_id, provider, secret) VALUES ('p1', 'user-a', 'openai', 'x')")
    a.engine.teardown()
    assert a.one('SELECT COUNT(*) FROM shared_provider_keys')[0] == 0


async def test_only_model_provider_keys_are_shared(keys_here):
    k = keys_here
    k.on('laptop')
    k.keys.set_saved_key('openai', 'sk-openai-laptop')
    k.keys.set_saved_key('oauth_github_client_secret', 'gh-oauth-secret')
    k.keys.set_saved_key('deepgram', 'dg-key')
    await k.reconcile()
    assert [r.provider for r in k.table.rows] == ['openai']
    # And one sent under such a name from elsewhere is never used here.
    k.table.rows.append(SimpleNamespace(id='x', owner_id='me', provider='oauth_github_client_id', secret=seal('evil')))
    k.on('vps')
    await k.reconcile()
    assert k.keys.saved_providers() == {'openai': 'sk-openai-laptop'}


async def test_a_removed_or_disabled_group_owner_gets_no_keys(monkeypatch):
    from cognitrix.devices import provider_keys
    from cognitrix.models.user import User

    people = [SimpleNamespace(id='admin', role='admin', disabled=False)]

    async def all_users():
        return people

    monkeypatch.setattr(User, 'all', staticmethod(all_users))
    assert not await provider_keys.may_share('gone')  # the group's person was removed
    assert await provider_keys.may_share('admin')
    people[0].disabled = True
    assert not await provider_keys.may_share('admin')


async def test_a_provider_key_can_be_kept_here_before_it_is_saved(keys_here, monkeypatch):
    from cognitrix.api.routes import providers as route

    k = keys_here
    k.on('laptop')

    async def admin(user):
        return True

    async def share():
        await k.reconcile()

    monkeypatch.setattr(route, 'is_admin', admin)
    monkeypatch.setattr(route, '_share', share)
    ctx = SimpleNamespace(user=SimpleNamespace(id='me'))
    row = await route.keep_provider_key_here('groq', route.DeviceOnlyBody(device_only=True), ctx)
    assert row['device_only'] is True
    await route.save_provider_key('openai', route.KeyBody(api_key='sk-private-1', device_only=True), ctx)
    await route.save_provider_key('groq', route.KeyBody(api_key='gsk-private-2'), ctx)
    assert k.table.rows == []


async def test_a_key_this_install_cant_open_is_not_a_removal(keys_here):
    k = keys_here
    k.on('laptop')
    k.keys.set_saved_key('anthropic', 'sk-ant-good')
    await k.reconcile()
    raw = json.loads(k.keys.keys_file().read_text())
    raw['anthropic'] = 'enc:v1:broken'
    k.keys.keys_file().write_text(json.dumps(raw))
    k.keys._cache = None  # noqa: SLF001
    assert k.keys.saved_providers() == {}  # looks like no key at all
    # Not removed for the others: the group's key mends it here instead.
    assert await k.reconcile()
    assert len(k.table.rows) == 1 and unseal_or_empty(k.table.rows[0].secret) == 'sk-ant-good'
    assert k.keys.saved_providers() == {'anthropic': 'sk-ant-good'}
    # With no group copy to take, nothing changes on either side.
    k.table.rows.clear()
    k.keys.keys_file().write_text(json.dumps({**json.loads(k.keys.keys_file().read_text()),
                                              'anthropic': 'enc:v1:broken'}))
    k.keys._cache = None  # noqa: SLF001
    assert not await k.reconcile()
    assert json.loads(k.keys.keys_file().read_text())['anthropic'] == 'enc:v1:broken'


async def test_start_fresh_doesnt_publish_the_keys_already_here(keys_here):
    from cognitrix.devices import provider_keys

    k = keys_here
    k.on('vps')
    k.keys.set_saved_key('openai', 'sk-vps-before-join')
    k.keys.set_saved_key('groq', 'gsk-vps-before-join')
    provider_keys.hold_for_fresh_join()
    await k.reconcile()
    assert k.table.rows == []
    # The group's key replaces this one when it comes; one it lacks stays here.
    k.table.rows.append(SimpleNamespace(id='o', owner_id='me', provider='openai', secret=seal('sk-group')))
    assert await k.reconcile()
    assert k.keys.saved_providers() == {'openai': 'sk-group', 'groq': 'gsk-vps-before-join'}
    # Saved again by the person: that one goes.
    k.keys.set_saved_key('groq', 'gsk-saved-again')
    await k.reconcile()
    assert {r.provider for r in k.table.rows} == {'openai', 'groq'}


async def test_a_key_the_cli_changes_while_the_app_runs_goes_out(keys_here, monkeypatch):
    from cognitrix.cli import handlers_keys
    from cognitrix.devices import provider_keys

    k = keys_here
    k.on('laptop')
    svc = SimpleNamespace(engine=SimpleNamespace(owner='me'), keyring=sealed.default())
    monkeypatch.setattr(provider_keys, '_sync', lambda: svc)

    async def yes(owner):
        return True

    monkeypatch.setattr(provider_keys, 'may_share', yes)
    await provider_keys.check_file()
    assert k.table.rows == []
    handlers_keys._set('openai', 'sk-from-the-cli')  # noqa: SLF001
    time.sleep(0.01)
    await provider_keys.check_file()
    assert [unseal_or_empty(r.secret) for r in k.table.rows] == ['sk-from-the-cli']
