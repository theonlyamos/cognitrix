"""`cognitrix-engine update` / `cognitrix update` (cognitrix/self_update.py)."""
import base64
import hashlib
import io
import os
import sys
import tarfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from cognitrix import self_update as su

# A real signature from the v0.7.25 release (Cognitrix_0.7.25_amd64.deb.sig),
# to check the format Tauri writes is read the way it is.
REAL_SIG = (
    'dW50cnVzdGVkIGNvbW1lbnQ6IHNpZ25hdHVyZSBmcm9tIHRhdXJpIHNlY3JldCBrZXkKUlVTMFVjTS9aaWVhUzNYeHZlUGRLU1c4SDZ4'
    'dTJmNEdidzM0MTNMS29VSWNIOWRyYi9pUjdxc3Z4NFR4RFp1RmtiSUpTV2pEcnpTdkdMcUpVKzdQMm90dGxxVUhwdWJzS1FzPQp0'
    'cnVzdGVkIGNvbW1lbnQ6IHRpbWVzdGFtcDoxNzk2OTc4MTI1CWZpbGU6Q29nbml0cml4XzAuNy4yNV9hbWQ2NC5kZWIJdmVyc2lv'
    'bjowLjcuMjUKcFlVZlVSOHlhc3FORE4xRWlNTk9TZmNTR1RMUFhYYkVVQXJVeVpNMjRSMDhpRVNwY0tTZTQ0QnJzUTJYM2ZIRVZm'
    'bm93N0NTcGhicnFDWThiVHNIQWc9PQo='
)


def _keypair():
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

    private = Ed25519PrivateKey.generate()
    key_id = os.urandom(8)
    public = private.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    pub_text = ('untrusted comment: minisign public key\n'
                + base64.b64encode(b'Ed' + key_id + public).decode() + '\n')
    return private, key_id, base64.b64encode(pub_text.encode()).decode()


def _sign(private, key_id, data: bytes, name: str, prehash=True) -> str:
    message = hashlib.blake2b(data, digest_size=64).digest() if prehash else data
    signature = private.sign(message)
    trusted = f'timestamp:1796978125\tfile:{name}\tversion:0.7.26'
    global_sig = private.sign(signature + trusted.encode())
    text = ('untrusted comment: signature from tauri secret key\n'
            + base64.b64encode((b'ED' if prehash else b'Ed') + key_id + signature).decode() + '\n'
            + f'trusted comment: {trusted}\n' + base64.b64encode(global_sig).decode() + '\n')
    return base64.b64encode(text.encode()).decode()


def test_signature_checks(tmp_path):
    private, key_id, pubkey = _keypair()
    path = tmp_path / 'cognitrix-engine-0.7.26-linux-x86_64.tar.gz'
    path.write_bytes(b'engine bytes' * 1000)
    sig = _sign(private, key_id, path.read_bytes(), path.name)
    su.verify_signature(path, sig, pubkey, expected_name=path.name)
    su.verify_signature(path, _sign(private, key_id, path.read_bytes(), path.name, prehash=False), pubkey)

    with pytest.raises(su.UpdateError, match='is for'):
        su.verify_signature(path, sig, pubkey, expected_name='cognitrix-engine-0.7.26-linux-aarch64.tar.gz')
    path.write_bytes(b'tampered')
    with pytest.raises(su.UpdateError, match='not valid'):
        su.verify_signature(path, sig, pubkey)
    _, _, other_key = _keypair()
    with pytest.raises(su.UpdateError, match='different key'):
        su.verify_signature(path, sig, other_key)


def test_real_tauri_signature_is_read(tmp_path):
    lines = su._minisign_lines(REAL_SIG)
    raw = base64.b64decode(lines[1])
    assert raw[:2] == b'ED' and len(raw) == 74
    assert 'file:Cognitrix_0.7.25_amd64.deb' in lines[2]
    path = tmp_path / 'Cognitrix_0.7.25_amd64.deb'
    path.write_bytes(b'x')
    _, _, pubkey = _keypair()
    with pytest.raises(su.UpdateError, match='different key'):
        su.verify_signature(path, REAL_SIG, pubkey)


def test_signature_must_name_the_file(tmp_path):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey  # noqa: F401

    private, key_id, pubkey = _keypair()
    path = tmp_path / 'cognitrix-engine-0.7.26-linux-x86_64.tar.gz'
    path.write_bytes(b'engine')
    message = hashlib.blake2b(path.read_bytes(), digest_size=64).digest()
    signature = private.sign(message)
    trusted = 'timestamp:1796978125'
    text = ('untrusted comment: x\n' + base64.b64encode(b'ED' + key_id + signature).decode() + '\n'
            + f'trusted comment: {trusted}\n'
            + base64.b64encode(private.sign(signature + trusted.encode())).decode() + '\n')
    su.verify_signature(path, text, pubkey)  # valid, but names no file
    with pytest.raises(su.UpdateError, match='does not name'):
        su.verify_signature(path, text, pubkey, expected_name=path.name)


def test_versions_and_assets():
    assert su.is_newer('0.7.26', '0.7.25')
    assert su.is_newer('0.8.0', '0.7.25')
    assert not su.is_newer('0.7.25', '0.7.25')
    assert not su.is_newer('v0.7.9', '0.7.25')
    assert su.same_version('v0.7.25', '0.7.25') and not su.same_version('0.7.2', '0.7.25')
    names = ['cognitrix-engine-0.7.25-linux-x86_64.tar.gz', 'cognitrix-engine-0.7.25-linux-aarch64.tar.gz',
             'cognitrix-engine-0.7.24-linux-x86_64.tar.gz',
             'Cognitrix_0.7.25_amd64.deb', 'Cognitrix_0.7.25_arm64.deb', 'Cognitrix_0.7.25_amd64.deb.sig',
             'Cognitrix-0.7.25-1.x86_64.rpm', 'Cognitrix-0.7.25-1.aarch64.rpm', 'Cognitrix_0.7.25_amd64.AppImage']

    def pick(kind, arch, version='0.7.25'):
        return [n for n in names if su.asset_name_pattern(kind, arch, version).match(n)]

    assert pick('engine', 'x86_64') == ['cognitrix-engine-0.7.25-linux-x86_64.tar.gz']
    assert pick('engine', 'x86_64', '0.7.24') == ['cognitrix-engine-0.7.24-linux-x86_64.tar.gz']
    assert pick('engine', 'aarch64') == ['cognitrix-engine-0.7.25-linux-aarch64.tar.gz']
    assert pick('deb', 'x86_64') == ['Cognitrix_0.7.25_amd64.deb']
    assert pick('deb', 'aarch64') == ['Cognitrix_0.7.25_arm64.deb']
    assert pick('rpm', 'aarch64') == ['Cognitrix-0.7.25-1.aarch64.rpm']
    assert pick('engine', 'x86_64', '0.7.2') == []


def _engine_tarball(path: Path, version: str, extra: dict | None = None) -> bytes:
    script = f'#!/bin/sh\necho {version}\n'.encode()
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode='w:gz') as tar:
        members = {'cognitrix-engine/cognitrix-engine': script, 'cognitrix-engine/_internal/lib.txt': b'lib'}
        members.update(extra or {})
        for name, data in members.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mode = 0o755 if name.endswith('cognitrix-engine') else 0o644
            tar.addfile(info, io.BytesIO(data))
        info = tarfile.TarInfo('cognitrix-engine/_internal')
        info.type = tarfile.DIRTYPE
        info.mode = 0o700
        tar.addfile(info)
    path.write_bytes(buf.getvalue())
    return buf.getvalue()


def _old_engine(root: Path, version='0.7.25') -> None:
    (root / '_internal').mkdir(parents=True)
    (root / 'cognitrix-engine').write_text(f'#!/bin/sh\necho {version}\n')
    (root / 'cognitrix-engine').chmod(0o755)


linux_only = pytest.mark.skipif(not sys.platform.startswith('linux'), reason='Linux servers')


@linux_only
def test_engine_swap_and_rollback(tmp_path):
    root = tmp_path / 'opt' / 'cognitrix-engine'
    _old_engine(root)
    archive = tmp_path / 'new.tar.gz'
    _engine_tarball(archive, '0.7.26')
    old_umask = os.umask(0o077)  # a strict umask must not lock the service account out
    try:
        su.install_engine(archive, root, '0.7.26', log=lambda *_: None)
    finally:
        os.umask(old_umask)
    assert '0.7.26' in (root / 'cognitrix-engine').read_text()
    assert (root / '_internal').stat().st_mode & 0o777 == 0o755
    assert (root / '_internal' / 'lib.txt').stat().st_mode & 0o444 == 0o444
    previous = su.previous_folder(root)
    assert '0.7.25' in (previous / 'cognitrix-engine').read_text()
    assert sorted(p.name for p in root.parent.iterdir()) == ['cognitrix-engine', 'cognitrix-engine.previous']
    su.rollback_engine(root, log=lambda *_: None)
    assert '0.7.25' in (root / 'cognitrix-engine').read_text()
    assert '0.7.26' in (previous / 'cognitrix-engine').read_text()


@linux_only
def test_switch_without_exchange_never_loses_the_engine(tmp_path, monkeypatch):
    root = tmp_path / 'cognitrix-engine'
    _old_engine(root, '0.7.26')
    _old_engine(su.previous_folder(root), '0.7.25')
    monkeypatch.setattr(su, 'exchange', lambda a, b: False)
    real_rename = os.rename
    calls = []

    def flaky(src, dst):
        calls.append((Path(src).name, Path(dst).name))
        if len(calls) == 2:
            raise OSError(5, 'injected')
        return real_rename(src, dst)

    monkeypatch.setattr(su.os, 'rename', flaky)
    with pytest.raises(OSError):
        su.rollback_engine(root, log=lambda *_: None)
    assert '0.7.26' in (root / 'cognitrix-engine').read_text()  # put back
    assert not su._swap_folder(root).exists()

    # A switch cut off between its renames leaves .swap: the next run puts it back.
    monkeypatch.setattr(su.os, 'rename', real_rename)
    real_rename(root, su._swap_folder(root))
    su.rollback_engine(root, log=lambda *_: None)
    assert '0.7.25' in (root / 'cognitrix-engine').read_text()

    # Both present: it won't guess which is complete.
    (su._swap_folder(root)).mkdir()
    with pytest.raises(su.UpdateError, match='cut off'):
        su.rollback_engine(root, log=lambda *_: None)


@linux_only
def test_exchange_swaps_atomically(tmp_path):
    a, b = tmp_path / 'a', tmp_path / 'b'
    a.mkdir()
    b.mkdir()
    (a / 'x').write_text('a')
    (b / 'x').write_text('b')
    if su.exchange(a, b):
        assert (a / 'x').read_text() == 'b' and (b / 'x').read_text() == 'a'


@linux_only
def test_engine_swap_refuses_bad_downloads(tmp_path):
    root = tmp_path / 'cognitrix-engine'
    _old_engine(root)
    archive = tmp_path / 'evil.tar.gz'
    _engine_tarball(archive, '0.7.26', {'../escape.txt': b'x'})
    with pytest.raises(su.UpdateError, match='unsafe'):
        su.install_engine(archive, root, '0.7.26')
    _engine_tarball(archive, '0.7.24')  # runs, but says another version
    with pytest.raises(su.UpdateError, match='says it is 0.7.24'):
        su.install_engine(archive, root, '0.7.26')
    _engine_tarball(archive, '0.7.25')  # '0.7.2' is in '0.7.25', but it isn't 0.7.2
    with pytest.raises(su.UpdateError, match='says it is'):
        su.install_engine(archive, root, '0.7.2')
    assert '0.7.25' in (root / 'cognitrix-engine').read_text()
    assert not su.previous_folder(root).exists()


def _release(data: bytes, name='cognitrix-engine-0.7.26-linux-x86_64.tar.gz', digest=True, sig=None, extra=()):
    assets = [{'name': name, 'size': len(data), 'browser_download_url': 'https://example/' + name,
               'digest': ('sha256:' + hashlib.sha256(data).hexdigest()) if digest else None}]
    if sig is not None:
        assets.append({'name': name + '.sig', 'browser_download_url': 'https://example/' + name + '.sig'})
    assets += list(extra)
    return {'tag_name': 'v0.7.26', 'assets': assets}


def _fake_download(files: dict):
    def download(url, dest, timeout=60):
        data = files[url.rsplit('/', 1)[1]]
        dest.write_bytes(data)
        return hashlib.sha256(data).hexdigest()
    return download


def test_fetch_checks_checksum_and_signature(tmp_path, monkeypatch):
    name = 'cognitrix-engine-0.7.26-linux-x86_64.tar.gz'
    data = b'the engine'
    quiet = {'log': lambda *_: None}
    monkeypatch.delenv(su.PUBKEY_ENV, raising=False)
    monkeypatch.setattr(su, 'download', _fake_download({name: data}))
    got = su.fetch_verified(_release(data), 'engine', 'x86_64', '0.7.26', tmp_path, **quiet)
    assert got.read_bytes() == data

    with pytest.raises(su.UpdateError, match='no engine download'):
        su.fetch_verified(_release(data), 'engine', 'x86_64', '0.7.27', tmp_path)
    with pytest.raises(su.UpdateError, match='no checksum'):
        su.fetch_verified(_release(data, digest=False), 'engine', 'x86_64', '0.7.26', tmp_path)
    monkeypatch.setattr(su, 'download', _fake_download({name: b'something else'}))
    with pytest.raises(su.UpdateError, match='does not match'):
        su.fetch_verified(_release(data), 'engine', 'x86_64', '0.7.26', tmp_path)

    private, key_id, pubkey = _keypair()
    monkeypatch.setenv(su.PUBKEY_ENV, pubkey)
    sig = _sign(private, key_id, data, name)
    monkeypatch.setattr(su, 'download', _fake_download({name: data, name + '.sig': sig.encode()}))
    with pytest.raises(su.UpdateError, match='no signature'):
        su.fetch_verified(_release(data), 'engine', 'x86_64', '0.7.26', tmp_path)
    su.fetch_verified(_release(data, sig=True), 'engine', 'x86_64', '0.7.26', tmp_path, **quiet)
    bad = _sign(private, key_id, b'other bytes', name)
    monkeypatch.setattr(su, 'download', _fake_download({name: data, name + '.sig': bad.encode()}))
    with pytest.raises(su.UpdateError, match='not valid'):
        su.fetch_verified(_release(data, sig=True), 'engine', 'x86_64', '0.7.26', tmp_path)


def _args(**kw):
    from types import SimpleNamespace

    base = dict(check=False, to='', yes=True, no_restart=False, service=[], rollback=False, auto=None,
                at='', stamp='')
    base.update(kw)
    return SimpleNamespace(**base)


@pytest.fixture
def engine_install(tmp_path, monkeypatch):
    root = tmp_path / 'opt' / 'cognitrix-engine'
    _old_engine(root)
    install = su.Install('engine', '0.7.25', root=root, command=root / 'cognitrix-engine', owner_uid=0,
                         programs=[root / 'cognitrix-engine'])
    monkeypatch.setattr(su, 'detect_install', lambda: install)
    monkeypatch.setattr(su, 'ROOT_STATE', tmp_path / 'state')
    monkeypatch.setattr(su, 'is_root', lambda: True)
    monkeypatch.setattr(su, 'machine_arch', lambda: 'x86_64')
    monkeypatch.setattr(su, 'find_services', lambda install: [])
    return install


def test_check_and_up_to_date(engine_install, monkeypatch, capsys):
    data = b'x'
    monkeypatch.setattr(su, 'release_info', lambda version='': _release(data))
    assert su.run(_args(check=True)) == su.UPDATE_AVAILABLE
    assert '0.7.26 is available' in capsys.readouterr().out
    # Out, but its download for this machine isn't there yet: no exit 100.
    monkeypatch.setattr(su, 'release_info', lambda version='': {'tag_name': 'v0.7.26', 'assets': []})
    assert su.run(_args(check=True)) == 0
    assert "can not be installed here yet" in capsys.readouterr().out
    engine_install.version = '0.7.26'
    assert su.run(_args(check=True)) == 0
    assert 'up to date' in capsys.readouterr().out


def test_modes_do_not_mix():
    from cognitrix import desktop

    parser = desktop.build_parser()
    for argv in (['update', '--check', '--rollback'], ['update', '--check', '--auto', 'off'],
                 ['update', '--rollback', '--auto', 'on']):
        with pytest.raises(SystemExit):
            parser.parse_args(argv)
    with pytest.raises(su.UpdateError):
        su.validate(_args(rollback=True, to='0.7.24'))
    with pytest.raises(su.UpdateError):
        su.validate(_args(at='03:00'))
    with pytest.raises(su.UpdateError):
        su.validate(_args(check=True, no_restart=True))


def test_desktop_and_source_installs_refuse(monkeypatch):
    for kind, text in (('desktop', 'updates itself'), ('source', 'git pull')):
        monkeypatch.setattr(su, 'detect_install', lambda kind=kind: su.Install(kind, '0.7.25'))
        with pytest.raises(su.UpdateError, match=text):
            su.run(_args())


def test_root_does_not_run_a_users_install(monkeypatch):
    install = su.Install('uv', '0.7.25', root=Path('/home/a/.local/share/uv/tools/cognitrix'),
                         command=Path('/home/a/.local/bin/cognitrix'), owner_uid=os.getuid() + 4242)
    monkeypatch.setattr(su, 'is_root', lambda: True)
    assert 'not as root' in su._explain_unsupported(install, read_only=False)
    assert su._explain_unsupported(install, read_only=True) == ''
    install.owner_uid = None
    assert 'more than one account' in su._explain_unsupported(install, read_only=False)
    install.owner_uid = 0
    monkeypatch.setattr(su, 'is_root', lambda: False)
    assert 'sudo' in su._explain_unsupported(install, read_only=False)


@linux_only
def test_owner_of(tmp_path):
    folder = tmp_path / 'engine'
    folder.mkdir()
    (folder / 'cognitrix-engine').write_text('x')
    for p in (tmp_path, folder):
        p.chmod(0o755)
    expected = os.getuid() if os.getuid() != 0 else 0
    if os.getuid() == 0:
        assert su.owner_of([folder / 'cognitrix-engine']) in (0, None)
        os.chown(folder, 4242, 4242)
        os.chown(folder / 'cognitrix-engine', 4242, 4242)
        assert su.owner_of([folder / 'cognitrix-engine']) in (4242, None)
        (folder).chmod(0o777)
        assert su.owner_of([folder / 'cognitrix-engine']) is None
    else:
        assert su.owner_of([folder / 'cognitrix-engine']) in (expected, None)


def test_no_answer_without_yes(engine_install, monkeypatch):
    monkeypatch.setattr(su, 'release_info', lambda version='': _release(b'x'))
    monkeypatch.setattr(sys, 'stdin', io.StringIO(''))
    assert su.run(_args(yes=False)) == 1


@linux_only
def test_update_restart_failure_is_reported_and_retried(engine_install, tmp_path, monkeypatch, capsys):
    name = 'cognitrix-engine-0.7.26-linux-x86_64.tar.gz'
    data = _engine_tarball(tmp_path / name, '0.7.26')
    monkeypatch.delenv(su.PUBKEY_ENV, raising=False)
    monkeypatch.setattr(su, 'release_info', lambda version='': _release(data, name=name))
    monkeypatch.setattr(su, 'download', _fake_download({name: data}))
    service = su.Service('cognitrix.service')
    monkeypatch.setattr(su, 'find_services', lambda install: [service])
    results = iter([False, True])
    monkeypatch.setattr(su, 'restart_services', lambda services, log=print: next(results))
    assert su.run(_args()) == 1  # installed, but the service still runs the old version
    assert '0.7.26' in (engine_install.root / 'cognitrix-engine').read_text()
    assert su.restarts_owed(engine_install) == [service]
    engine_install.version = '0.7.26'
    monkeypatch.setattr(su, 'find_services', lambda install: [])
    assert su.run(_args()) == 0  # nothing new, but the owed restart happens
    assert su.restarts_owed(engine_install) == []


@linux_only
def test_no_restart_stages_the_engine(engine_install, tmp_path, monkeypatch):
    name = 'cognitrix-engine-0.7.26-linux-x86_64.tar.gz'
    data = _engine_tarball(tmp_path / name, '0.7.26')
    monkeypatch.delenv(su.PUBKEY_ENV, raising=False)
    monkeypatch.setattr(su, 'release_info', lambda version='': _release(data, name=name))
    monkeypatch.setattr(su, 'download', _fake_download({name: data}))
    assert su.run(_args(no_restart=True)) == 0
    root = engine_install.root
    assert '0.7.25' in (root / 'cognitrix-engine').read_text()  # the running engine's files stay
    assert '0.7.26' in (su.pending_folder(root) / 'cognitrix-engine').read_text()
    monkeypatch.setattr(su, 'download', lambda *a, **k: pytest.fail('downloaded again'))
    assert su.run(_args()) == 0
    assert '0.7.26' in (root / 'cognitrix-engine').read_text()
    assert not su.pending_folder(root).exists()


@linux_only
def test_one_update_at_a_time(engine_install):
    with su.install_lock(engine_install):
        with pytest.raises(su.UpdateError, match='Another update'):
            with su.install_lock(engine_install):
                pass
    lock = su.state_dir(engine_install) / 'lock'
    assert lock.exists()  # stays, so two runs never lock different files
    with su.install_lock(engine_install):
        pass


def test_process_matching_is_the_install_not_its_folder(monkeypatch):
    install = su.Install('pip', '0.7.25', root=Path('/usr'), programs=[Path('/usr/local/bin/cognitrix')],
                         interpreter=Path('/usr/bin/python3'))
    procs = {
        1: ('/usr/sbin/sshd', ['/usr/sbin/sshd', '-D']),
        2: ('/usr/bin/python3.12', ['/usr/bin/python3', '/usr/bin/some-other-tool']),
        3: ('/usr/bin/python3.12', ['/usr/bin/python3', '/usr/local/bin/cognitrix', '--ui', 'web']),
        4: ('/usr/bin/python3.12', ['/usr/bin/python3', '-m', 'cognitrix.desktop', 'engine']),
        5: ('/usr/bin/python3.12', ['/opt/venv/bin/python3', '-m', 'cognitrix']),
    }
    monkeypatch.setattr(su.os, 'readlink', lambda path: procs[int(path.split('/')[2])][0])
    monkeypatch.setattr(su, '_cmdline', lambda pid: procs[pid][1])
    monkeypatch.setattr(su, '_real', lambda p: Path(str(p)))
    assert [pid for pid in procs if su.process_is_install(pid, install)] == [3, 4]

    engine = su.Install('engine', '0.7.25', root=Path('/opt/cognitrix-engine'),
                        programs=[Path('/opt/cognitrix-engine/cognitrix-engine'),
                                  Path('/opt/cognitrix-engine.previous/cognitrix-engine')])
    procs[6] = ('/opt/cognitrix-engine.previous/cognitrix-engine', ['/usr/local/bin/cognitrix-engine', 'engine'])
    procs[7] = ('/opt/other/cognitrix-engine', ['/opt/other/cognitrix-engine', 'engine'])
    assert [pid for pid in procs if su.process_is_install(pid, engine)] == [6]


def test_auto_update_units_for_root_installs(monkeypatch):
    install = su.Install('engine', '0.7.25', root=Path('/opt/cognitrix-engine'),
                         command=Path('/opt/cognitrix-engine/cognitrix-engine'), owner_uid=0)
    files = su.unit_files(install, [su.Service('cognitrix.service')], '04:30', pubkey='KEY')
    unit = install.unit
    assert unit.startswith('cognitrix-update-') and len(unit) == len('cognitrix-update-') + 8
    service = files[f'{unit}.service']
    assert ('ExecStart=/opt/cognitrix-engine/cognitrix-engine update --yes --service cognitrix.service'
            in service)
    assert 'User=' not in service
    assert 'Environment=COGNITRIX_UPDATE_PUBKEY=KEY' in service
    assert 'OnCalendar=*-*-* 04:30:00' in files[f'{unit}.timer']
    assert f'{unit}-restart.path' not in files
    other = su.Install('engine', '0.7.25', root=Path('/srv/cognitrix-engine'),
                       command=Path('/srv/cognitrix-engine/cognitrix-engine'), owner_uid=0)
    assert other.unit != unit  # two installs, two timers
    quiet = su.unit_files(install, [su.Service('cognitrix.service')], '04:30', no_restart=True)
    assert '--no-restart' in quiet[f'{unit}.service'] and '--service' not in quiet[f'{unit}.service']
    with pytest.raises(su.UpdateError):
        su.unit_files(su.Install('engine', '0.7.25', root=Path('/x'), command=Path('/x/e'), owner_uid=None),
                      [], '04:00')


@linux_only
def test_auto_update_units_for_a_users_install(monkeypatch):
    import pwd

    entry = pwd.getpwuid(os.getuid())
    install = su.Install('uv', '0.7.25', root=Path('/home/a/.local/share/uv/tools/cognitrix'),
                         command=Path('/home/a/.local/bin/cognitrix'), owner_uid=1000,
                         manager=Path('/home/a/.local/bin/uv'),
                         manager_env={'UV_TOOL_DIR': '/home/a/.local/share/uv/tools'})
    monkeypatch.setattr(pwd, 'getpwuid', lambda uid: entry)
    services = [su.Service('cognitrix.service'), su.Service('mine.service', user=True)]
    files = su.unit_files(install, services, '04:00')
    unit = install.unit
    service = files[f'{unit}.service']
    # The user's own code runs as that user; root only restarts the system service.
    assert f'User={entry.pw_name}' in service
    assert f'--service user:mine.service --stamp /var/lib/{unit}/updated' in service
    assert 'Environment=PATH=/home/a/.local/bin:' in service
    assert 'Environment=UV_TOOL_DIR=/home/a/.local/share/uv/tools' in service
    assert f'PathChanged=/var/lib/{unit}/updated' in files[f'{unit}-restart.path']
    assert 'systemctl restart cognitrix.service' in files[f'{unit}-restart.service']
    assert 'mine.service' not in files[f'{unit}-restart.service']


def test_uv_and_pipx_commands_keep_their_setup():
    uv = su.Install('uv', '0.7.25', manager=Path('/u/uv'), receipt={'tool': {
        'requirements': [{'name': 'cognitrix', 'extras': ['voice'], 'specifier': '==0.7.24'},
                         {'name': 'rich'}], 'python': '3.12'}})
    cmd = su.python_upgrade_commands(uv, '0.7.26', pinned=False)[0]
    # A requirement that replaces an earlier pin, so later updates aren't stuck on it.
    assert cmd[:5] == ['/u/uv', 'tool', 'install', '--force', 'cognitrix[voice]>=0.7.26']
    assert ['--with', 'rich'] == cmd[5:7] and cmd[-2:] == ['--python', '3.12']
    assert su.python_upgrade_commands(uv, '0.7.24', pinned=True)[0][4] == 'cognitrix[voice]==0.7.24'
    pipx = su.Install('pipx', '0.7.25', manager=Path('/u/pipx'), receipt={
        'main_package': {'package_or_url': 'cognitrix[voice]==0.7.24'},
        'injected_packages': {'rich': {'package_or_url': 'rich'}}})
    cmds = su.python_upgrade_commands(pipx, '0.7.26', pinned=False)
    assert cmds == [['/u/pipx', 'install', '--force', 'cognitrix[voice]>=0.7.26'],
                    ['/u/pipx', 'inject', 'cognitrix', 'rich']]
    with pytest.raises(su.UpdateError, match="can't be found"):
        su.python_upgrade_commands(su.Install('uv', '0.7.25'), '0.7.26', pinned=False)


def test_rpm_downgrade_uses_downgrade(monkeypatch):
    monkeypatch.setattr(su.shutil, 'which', lambda name, path=None: '/usr/bin/yum' if name == 'yum' else None)
    cmd, _ = su.package_command(Path('/tmp/C.rpm'), 'rpm', downgrade=True)
    assert cmd == ['/usr/bin/yum', 'downgrade', '-y', '/tmp/C.rpm']
    cmd, _ = su.package_command(Path('/tmp/C.rpm'), 'rpm', downgrade=False)
    assert cmd[1] == 'install'


def test_host_env_drops_the_bundles_library_path(monkeypatch):
    monkeypatch.setattr(sys, 'frozen', True, raising=False)
    monkeypatch.setenv('LD_LIBRARY_PATH', '/opt/cognitrix-engine/_internal')
    monkeypatch.setenv('LD_LIBRARY_PATH_ORIG', '/usr/lib/custom')
    monkeypatch.setenv('_PYI_LINUX_PROCESS_NAME', 'cognitrix-engine')
    monkeypatch.setenv('SSL_CERT_FILE', '/opt/cognitrix-engine/_internal/certifi/cacert.pem')
    env = su.host_env()
    assert env['LD_LIBRARY_PATH'] == '/usr/lib/custom'
    assert '_PYI_LINUX_PROCESS_NAME' not in env
    assert 'SSL_CERT_FILE' not in env
    monkeypatch.delenv('LD_LIBRARY_PATH_ORIG')
    assert 'LD_LIBRARY_PATH' not in su.host_env()


def test_at_time_is_checked():
    assert su._valid_time('4:05') == '04:05'
    with pytest.raises(su.UpdateError):
        su._valid_time('25:00')
    with pytest.raises(su.UpdateError):
        su._valid_time('04:00; rm -rf /')


def test_systemctl_show_parsing():
    text = 'Id=cognitrix.service\nMainPID=42\n\nId=ssh.service\nMainPID=7\n'
    assert su.parse_show(text) == [{'Id': 'cognitrix.service', 'MainPID': '42'},
                                   {'Id': 'ssh.service', 'MainPID': '7'}]


def test_status_reads_whether_the_timer_runs(monkeypatch, tmp_path):
    install = su.Install('engine', '0.7.25', root=Path('/opt/cognitrix-engine'), owner_uid=0)
    monkeypatch.setattr(su, 'UNIT_DIR', tmp_path)
    (tmp_path / f'{install.unit}.timer').write_text('')
    shown = 'ActiveState=inactive\nUnitFileState=enabled\nNextElapseUSecRealtime=\nLastTriggerUSec=n/a\n'
    monkeypatch.setattr(su, '_run_quiet', lambda cmd, **k: SimpleNamespace(returncode=0, stdout=shown))
    lines = []
    su.auto_status(install, log=lines.append)
    assert 'not running' in lines[0]


def test_both_clis_have_update():
    from cognitrix import desktop

    args = desktop.build_parser().parse_args(['update', '--check'])
    assert args.command == 'update' and args.check
    args = desktop.build_parser().parse_args(['update', '--auto', 'on', '--at', '03:15'])
    assert (args.auto, args.at) == ('on', '03:15')


def test_engine_release_signs_downloads():
    workflow = (Path(__file__).resolve().parents[1] / '.github' / 'workflows' / 'desktop.yml').read_text()
    assert 'npx tauri signer sign "$f"' in workflow
    assert 'cognitrix-engine update --help' in workflow
