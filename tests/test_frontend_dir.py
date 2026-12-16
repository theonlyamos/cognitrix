"""Where the server finds the built web UI (cognitrix.config._frontend_build_dir)."""

from pathlib import Path

from cognitrix import config


def _ui(folder: Path) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / 'index.html').write_text('<!doctype html>')
    return folder


def _layout(tmp_path, monkeypatch, *, checkout: bool = False, stray_dist: bool = False, packaged: bool = False,
            project: str = 'cognitrix'):
    """BASE_DIR in a source checkout (checkout=True) or in site-packages."""
    root = tmp_path / 'root'
    package = root / 'cognitrix'
    package.mkdir(parents=True)
    monkeypatch.setattr(config, 'BASE_DIR', package)
    monkeypatch.setattr(config, 'PACKAGED_FRONTEND_DIR', package / 'webui')
    monkeypatch.delenv('COGNITRIX_FRONTEND_DIR', raising=False)
    monkeypatch.delenv('COGNITRIX_FRONTEND_DEV_URL', raising=False)
    monkeypatch.delattr(config.sys, '_MEIPASS', raising=False)
    if checkout:
        (root / 'pyproject.toml').write_text(f'[tool.poetry]\nname = "{project}"\n')
        (root / 'frontend').mkdir()
        (root / 'frontend' / 'package.json').write_text('{}')
    if checkout or stray_dist:
        _ui(root / 'frontend' / 'dist')
    if packaged:
        _ui(package / 'webui')
    return root.resolve(), package


def test_pip_install_uses_packaged_ui(tmp_path, monkeypatch):
    _, package = _layout(tmp_path, monkeypatch, packaged=True)
    assert config._frontend_build_dir() == package / 'webui'


def test_another_packages_frontend_in_site_packages_is_ignored(tmp_path, monkeypatch):
    _, package = _layout(tmp_path, monkeypatch, stray_dist=True, packaged=True)
    assert config._frontend_build_dir() == package / 'webui'


def test_source_checkout_build_wins(tmp_path, monkeypatch):
    root, _ = _layout(tmp_path, monkeypatch, checkout=True, packaged=True)
    assert config._frontend_build_dir() == root / 'frontend' / 'dist'


def test_env_override_wins(tmp_path, monkeypatch):
    _layout(tmp_path, monkeypatch, checkout=True, packaged=True)
    custom = _ui(tmp_path / 'custom')
    monkeypatch.setenv('COGNITRIX_FRONTEND_DIR', str(custom))
    assert config._frontend_build_dir() == custom.resolve()


def test_relative_env_override_is_made_absolute(tmp_path, monkeypatch):
    _layout(tmp_path, monkeypatch, packaged=True)
    _ui(tmp_path / 'custom')
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv('COGNITRIX_FRONTEND_DIR', 'custom')
    found = config._frontend_build_dir()
    assert found.is_absolute() and found == (tmp_path / 'custom').resolve()


def test_env_override_without_a_build_falls_back(tmp_path, monkeypatch):
    _, package = _layout(tmp_path, monkeypatch, packaged=True)
    monkeypatch.setenv('COGNITRIX_FRONTEND_DIR', str(tmp_path / 'typo'))
    assert config._frontend_build_dir() == package / 'webui'


def test_desktop_bundle_comes_first(tmp_path, monkeypatch):
    _layout(tmp_path, monkeypatch, packaged=True)
    monkeypatch.setenv('COGNITRIX_FRONTEND_DIR', str(_ui(tmp_path / 'custom')))
    monkeypatch.setattr(config.sys, '_MEIPASS', str(tmp_path / 'meipass'), raising=False)
    assert config._frontend_build_dir() == tmp_path / 'meipass' / 'frontend' / 'dist'


def test_another_projects_checkout_is_ignored(tmp_path, monkeypatch):
    # `pip install --target` into another app that has its own pyproject and built frontend.
    _, package = _layout(tmp_path, monkeypatch, checkout=True, packaged=True, project='dashboard')
    assert config._frontend_build_dir() == package / 'webui'


def test_unbuilt_checkout_ignores_a_leftover_packaged_copy(tmp_path, monkeypatch):
    root, _ = _layout(tmp_path, monkeypatch, checkout=True, packaged=True)
    (root / 'frontend' / 'dist' / 'index.html').unlink()
    assert config._frontend_build_dir() == root / 'frontend' / 'dist'


def test_unbuilt_checkout_points_at_frontend_dist(tmp_path, monkeypatch):
    root, _ = _layout(tmp_path, monkeypatch, checkout=True)
    (root / 'frontend' / 'dist' / 'index.html').unlink()
    assert config._frontend_build_dir() == root / 'frontend' / 'dist'


# ---------------------------------------------------------------------------
# COGNITRIX_FRONTEND_DEV_URL validation, precedence, and SPA route redirects
# ---------------------------------------------------------------------------


import pytest  # noqa: E402


@pytest.mark.parametrize(
    ('raw', 'expected'),
    [
        ('http://127.0.0.1:5173', 'http://127.0.0.1:5173'),
        ('  http://127.0.0.1:5173/  ', 'http://127.0.0.1:5173'),
        ('HTTP://LOCALHOST:5173', 'http://localhost:5173'),
        ('https://localhost:5173/', 'https://localhost:5173'),
        ('http://localhost', 'http://localhost'),
        ('http://[::1]:5173', 'http://[::1]:5173'),
        ('http://127.0.0.2:3000', 'http://127.0.0.2:3000'),
    ],
)
def test_parse_frontend_dev_url_accepts_valid_loopback_origins(raw, expected):
    assert config.parse_frontend_dev_url(raw) == expected


@pytest.mark.parametrize(
    'raw',
    [
        None,
        '',
        '   ',
        'javascript:alert(1)',
        'file:///etc/passwd',
        'ftp://127.0.0.1:5173',
        'ws://127.0.0.1:5173',
        'https://evil.example',
        'http://169.254.169.254',
        'http://10.0.0.5:5173',
        'http://user:pass@127.0.0.1:5173',
        'http://127.0.0.1:5173/app',
        'http://127.0.0.1:5173?next=evil',
        'http://127.0.0.1:5173#frag',
        'http://127.0.0.1:99999',
        'http://127.0.0.1:abc',
        'http://127.0.0.1:5173\r\nX-Injected: 1',
        'http://127.0.0.1:5173\\evil',
    ],
)
def test_parse_frontend_dev_url_rejects_invalid_and_non_loopback_urls(raw):
    assert config.parse_frontend_dev_url(raw) is None


def test_dev_url_precedence_vs_frontend_dir_and_bundle(tmp_path, monkeypatch, caplog):
    _layout(tmp_path, monkeypatch, checkout=True, packaged=True)
    custom = _ui(tmp_path / 'custom')
    monkeypatch.setenv('COGNITRIX_FRONTEND_DIR', str(custom))

    # Valid dev URL wins over COGNITRIX_FRONTEND_DIR and checkout dist.
    monkeypatch.setenv('COGNITRIX_FRONTEND_DEV_URL', 'http://127.0.0.1:5173/')
    assert config.resolve_frontend_source() == ('dev_url', 'http://127.0.0.1:5173')

    # Invalid dev URL warns and falls back cleanly to COGNITRIX_FRONTEND_DIR.
    monkeypatch.setenv('COGNITRIX_FRONTEND_DEV_URL', 'https://evil.example')
    with caplog.at_level('WARNING', logger='cognitrix.log'):
        source = config.resolve_frontend_source()
    assert source == ('dir', custom.resolve())
    assert 'COGNITRIX_FRONTEND_DEV_URL' in caplog.text

    # Frozen desktop bundle always wins over COGNITRIX_FRONTEND_DEV_URL.
    monkeypatch.setenv('COGNITRIX_FRONTEND_DEV_URL', 'http://127.0.0.1:5173')
    monkeypatch.setattr(config.sys, '_MEIPASS', str(tmp_path / 'meipass'), raising=False)
    assert config.frontend_dev_url() is None
    assert config.resolve_frontend_source() == ('dir', tmp_path / 'meipass' / 'frontend' / 'dist')


def test_build_frontend_dev_redirect_url_blocks_open_redirect_and_traversal():
    dev = 'http://127.0.0.1:5173'
    assert config.build_frontend_dev_redirect_url(dev, '') == 'http://127.0.0.1:5173/'
    assert config.build_frontend_dev_redirect_url(dev, 'home', 'chat=c1&popout=1') == (
        'http://127.0.0.1:5173/home?chat=c1&popout=1'
    )
    for bad_path, bad_query in (
        ('/evil.com', ''),
        ('//evil.com', ''),
        ('foo\\bar', ''),
        ('../etc/passwd', ''),
        ('home/../../secret', ''),
        ('home\r\nLocation: https://evil.com', ''),
        ('home', 'a=1\r\nX-Evil: 1'),
    ):
        assert config.build_frontend_dev_redirect_url(dev, bad_path, bad_query) is None


def test_spa_route_redirects_to_dev_url_and_preserves_api_404s(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from cognitrix.api import main

    build = _ui(tmp_path / 'dist')
    monkeypatch.setattr(main, 'FRONTEND_BUILD_DIR', build)
    monkeypatch.delattr(config.sys, '_MEIPASS', raising=False)
    client = TestClient(main.app)

    monkeypatch.setenv('COGNITRIX_FRONTEND_DEV_URL', 'http://127.0.0.1:5173')
    root_res = client.get('/', follow_redirects=False)
    assert root_res.status_code == 307
    assert root_res.headers['location'] == 'http://127.0.0.1:5173/'
    assert root_res.headers['cache-control'] == 'no-store'

    chat_res = client.get('/home?chat=c1&popout=1', follow_redirects=False)
    assert chat_res.status_code == 307
    assert chat_res.headers['location'] == 'http://127.0.0.1:5173/home?chat=c1&popout=1'

    # Unknown API routes stay 404 even when dev URL is active.
    assert client.get('/api/v1/does-not-exist', follow_redirects=False).status_code == 404
    assert client.get('/v1/does-not-exist', follow_redirects=False).status_code == 404

    # Protocol-relative, backslash, and traversal paths must never redirect off-origin.
    for bad_url in (
        'http://testserver//evil.example/phish',
        'http://testserver/%5Cevil.example',
        'http://testserver/home/..%2Fsecret',
    ):
        evil = client.get(bad_url, follow_redirects=False)
        assert evil.status_code == 400, bad_url
        assert 'location' not in evil.headers

    # Invalid dev URL falls back cleanly to static index.html.
    monkeypatch.setenv('COGNITRIX_FRONTEND_DEV_URL', 'https://evil.example')
    fallback = client.get('/home', follow_redirects=False)
    assert fallback.status_code == 200
    assert '<!doctype html>' in fallback.text


def test_settings_cors_includes_valid_frontend_dev_url(monkeypatch):
    monkeypatch.delattr(config.sys, '_MEIPASS', raising=False)
    monkeypatch.setenv('COGNITRIX_FRONTEND_DEV_URL', 'http://127.0.0.1:5179')
    fresh = config.CognitrixSettings()
    assert 'http://127.0.0.1:5179' in fresh.cors_origins
