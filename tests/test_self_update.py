"""`cognitrix-engine update` / `cognitrix update` (cognitrix/self_update.py)."""
import base64
import hashlib
import io
import os
import sys
import tarfile
from pathlib import Path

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


def test_versions_and_assets():
    assert su.is_newer('0.7.26', '0.7.25')
    assert su.is_newer('0.8.0', '0.7.25')
    assert not su.is_newer('0.7.25', '0.7.25')
    assert not su.is_newer('v0.7.9', '0.7.25')
    names = ['cognitrix-engine-0.7.25-linux-x86_64.tar.gz', 'cognitrix-engine-0.7.25-linux-aarch64.tar.gz',
             'Cognitrix_0.7.25_amd64.deb', 'Cognitrix_0.7.25_arm64.deb', 'Cognitrix_0.7.25_amd64.deb.sig',
             'Cognitrix-0.7.25-1.x86_64.rpm', 'Cognitrix-0.7.25-1.aarch64.rpm', 'Cognitrix_0.7.25_amd64.AppImage']

    def pick(kind, arch):
        return [n for n in names if su.asset_pattern(kind, arch).match(n)]

    assert pick('engine', 'x86_64') == ['cognitrix-engine-0.7.25-linux-x86_64.tar.gz']
    assert pick('engine', 'aarch64') == ['cognitrix-engine-0.7.25-linux-aarch64.tar.gz']
    assert pick('deb', 'x86_64') == ['Cognitrix_0.7.25_amd64.deb']
    assert pick('deb', 'aarch64') == ['Cognitrix_0.7.25_arm64.deb']
    assert pick('rpm', 'aarch64') == ['Cognitrix-0.7.25-1.aarch64.rpm']


def _engine_tarball(path: Path, version: str, extra: dict | None = None) -> bytes:
    script = f'#!/bin/sh\necho {version}\n'.encode()
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode='w:gz') as tar:
        members = {'cognitrix-engine/cognitrix-engine': script, 'cognitrix-engine/_internal/lib.txt': b'lib'}
        members.update(extra or {})
        for name, data in members.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mode = 0o755
            tar.addfile(info, io.BytesIO(data))
    path.write_bytes(buf.getvalue())
    return buf.getvalue()


def _old_engine(root: Path) -> None:
    (root / '_internal').mkdir(parents=True)
    (root / 'cognitrix-engine').write_text('#!/bin/sh\necho 0.7.25\n')
    (root / 'cognitrix-engine').chmod(0o755)


@pytest.mark.skipif(sys.platform == 'win32', reason='Linux servers')
def test_engine_swap_and_rollback(tmp_path):
    root = tmp_path / 'opt' / 'cognitrix-engine'
    _old_engine(root)
    archive = tmp_path / 'new.tar.gz'
    _engine_tarball(archive, '0.7.26')
    su.install_engine(archive, root, '0.7.26', log=lambda *_: None)
    assert '0.7.26' in (root / 'cognitrix-engine').read_text()
    previous = su.previous_folder(root)
    assert '0.7.25' in (previous / 'cognitrix-engine').read_text()
    assert [p.name for p in root.parent.iterdir()] and not any(p.name.startswith('.cognitrix-engine-new')
                                                              for p in root.parent.iterdir())
    su.rollback_engine(root, log=lambda *_: None)
    assert '0.7.25' in (root / 'cognitrix-engine').read_text()
    assert '0.7.26' in (previous / 'cognitrix-engine').read_text()


@pytest.mark.skipif(sys.platform == 'win32', reason='Linux servers')
def test_engine_swap_refuses_bad_downloads(tmp_path):
    root = tmp_path / 'cognitrix-engine'
    _old_engine(root)
    archive = tmp_path / 'evil.tar.gz'
    _engine_tarball(archive, '0.7.26', {'../escape.txt': b'x'})
    with pytest.raises(su.UpdateError, match='unsafe'):
        su.install_engine(archive, root, '0.7.26')
    _engine_tarball(archive, '0.7.24')  # runs, but says another version
    with pytest.raises(su.UpdateError, match='did not start'):
        su.install_engine(archive, root, '0.7.26')
    assert '0.7.25' in (root / 'cognitrix-engine').read_text()
    assert not su.previous_folder(root).exists()


def _release(data: bytes, name='cognitrix-engine-0.7.26-linux-x86_64.tar.gz', digest=True, sig=None):
    assets = [{'name': name, 'size': len(data), 'browser_download_url': 'https://example/' + name,
               'digest': ('sha256:' + hashlib.sha256(data).hexdigest()) if digest else None}]
    if sig is not None:
        assets.append({'name': name + '.sig', 'browser_download_url': 'https://example/' + name + '.sig'})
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
    monkeypatch.delenv(su.PUBKEY_ENV, raising=False)
    monkeypatch.setattr(su, 'download', _fake_download({name: data}))
    assert su.fetch_verified(_release(data), 'engine', 'x86_64', tmp_path, log=lambda *_: None).read_bytes() == data

    with pytest.raises(su.UpdateError, match='no checksum'):
        su.fetch_verified(_release(data, digest=False), 'engine', 'x86_64', tmp_path)
    monkeypatch.setattr(su, 'download', _fake_download({name: b'something else'}))
    with pytest.raises(su.UpdateError, match='does not match'):
        su.fetch_verified(_release(data), 'engine', 'x86_64', tmp_path)

    private, key_id, pubkey = _keypair()
    monkeypatch.setenv(su.PUBKEY_ENV, pubkey)
    sig = _sign(private, key_id, data, name)
    monkeypatch.setattr(su, 'download', _fake_download({name: data, name + '.sig': sig.encode()}))
    with pytest.raises(su.UpdateError, match='no signature'):
        su.fetch_verified(_release(data), 'engine', 'x86_64', tmp_path)
    su.fetch_verified(_release(data, sig=True), 'engine', 'x86_64', tmp_path, log=lambda *_: None)
    bad = _sign(private, key_id, b'other bytes', name)
    monkeypatch.setattr(su, 'download', _fake_download({name: data, name + '.sig': bad.encode()}))
    with pytest.raises(su.UpdateError, match='not valid'):
        su.fetch_verified(_release(data, sig=True), 'engine', 'x86_64', tmp_path)


def _args(**kw):
    from types import SimpleNamespace

    base = dict(check=False, to='', yes=True, no_restart=False, service=[], rollback=False, auto=None,
                at='04:00', stamp='')
    base.update(kw)
    return SimpleNamespace(**base)


def test_check_and_up_to_date(monkeypatch, capsys):
    install = su.Install('engine', '0.7.25', root=Path('/opt/cognitrix-engine'))
    monkeypatch.setattr(su, 'detect_install', lambda: install)
    monkeypatch.setattr(su, 'release_info', lambda version='': {'tag_name': 'v0.7.26', 'assets': []})
    assert su.run(_args(check=True)) == su.UPDATE_AVAILABLE
    assert '0.7.26 is available' in capsys.readouterr().out
    install.version = '0.7.26'
    assert su.run(_args(check=True)) == 0
    assert 'up to date' in capsys.readouterr().out


def test_desktop_and_source_installs_refuse(monkeypatch):
    for kind, text in (('desktop', 'updates itself'), ('source', 'git pull')):
        monkeypatch.setattr(su, 'detect_install', lambda kind=kind: su.Install(kind, '0.7.25'))
        with pytest.raises(su.UpdateError, match=text):
            su.run(_args())


def test_no_answer_without_yes(monkeypatch):
    install = su.Install('engine', '0.7.25', root=Path('/opt/cognitrix-engine'))
    monkeypatch.setattr(su, 'detect_install', lambda: install)
    monkeypatch.setattr(su, 'release_info', lambda version='': {'tag_name': 'v0.7.26', 'assets': []})
    monkeypatch.setattr(su, 'find_services', lambda install: [])
    monkeypatch.setattr(sys, 'stdin', io.StringIO(''))
    assert su.run(_args(yes=False)) == 1


def test_auto_update_units_for_root_installs():
    install = su.Install('engine', '0.7.25', root=Path('/opt/cognitrix-engine'),
                         command=Path('/opt/cognitrix-engine/cognitrix-engine'))
    files = su.unit_files(install, ['cognitrix.service'], '04:30')
    service = files['cognitrix-update.service']
    assert ('ExecStart=/opt/cognitrix-engine/cognitrix-engine update --yes --service cognitrix.service'
            in service)
    assert 'User=' not in service
    assert 'OnCalendar=*-*-* 04:30:00' in files['cognitrix-update.timer']
    assert 'cognitrix-update-restart.path' not in files


@pytest.mark.skipif(sys.platform == 'win32', reason='Linux servers')
def test_auto_update_units_for_a_users_python_install(monkeypatch):
    import pwd

    entry = pwd.getpwuid(os.getuid())
    install = su.Install('uv', '0.7.25', root=Path('/home/a/.local/share/uv/tools/cognitrix'),
                         command=Path('/home/a/.local/share/uv/tools/cognitrix/bin/cognitrix'),
                         owner_uid=1000)
    monkeypatch.setattr(pwd, 'getpwuid', lambda uid: entry)
    files = su.unit_files(install, ['cognitrix.service'], '04:00')
    service = files['cognitrix-update.service']
    # The user's own code runs as that user; root only restarts the service.
    assert f'User={entry.pw_name}' in service
    assert '--no-restart --stamp /var/lib/cognitrix-update/updated' in service
    assert 'PathChanged=/var/lib/cognitrix-update/updated' in files['cognitrix-update-restart.path']
    assert 'systemctl restart cognitrix.service' in files['cognitrix-update-restart.service']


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
