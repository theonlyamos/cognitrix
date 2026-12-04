"""Where the server finds the built web UI (cognitrix.config._frontend_build_dir)."""

from pathlib import Path

from cognitrix import config


def _ui(folder: Path) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / 'index.html').write_text('<!doctype html>')
    return folder


def _layout(tmp_path, monkeypatch, *, checkout: bool, packaged: bool):
    package = tmp_path / 'site' / 'cognitrix'
    package.mkdir(parents=True)
    monkeypatch.setattr(config, 'BASE_DIR', package)
    monkeypatch.setattr(config, 'PACKAGED_FRONTEND_DIR', package / 'webui')
    monkeypatch.delenv('COGNITRIX_FRONTEND_DIR', raising=False)
    monkeypatch.delattr(config.sys, '_MEIPASS', raising=False)
    if checkout:
        _ui(tmp_path / 'site' / 'frontend' / 'dist')
    if packaged:
        _ui(package / 'webui')
    return package


def test_pip_install_uses_packaged_ui(tmp_path, monkeypatch):
    package = _layout(tmp_path, monkeypatch, checkout=False, packaged=True)
    assert config._frontend_build_dir() == package / 'webui'


def test_source_checkout_build_wins(tmp_path, monkeypatch):
    _layout(tmp_path, monkeypatch, checkout=True, packaged=True)
    assert config._frontend_build_dir() == (tmp_path / 'site' / 'frontend' / 'dist').resolve()


def test_env_override_wins(tmp_path, monkeypatch):
    _layout(tmp_path, monkeypatch, checkout=True, packaged=True)
    custom = _ui(tmp_path / 'custom')
    monkeypatch.setenv('COGNITRIX_FRONTEND_DIR', str(custom))
    assert config._frontend_build_dir() == custom


def test_desktop_bundle(tmp_path, monkeypatch):
    _layout(tmp_path, monkeypatch, checkout=False, packaged=True)
    monkeypatch.setattr(config.sys, '_MEIPASS', str(tmp_path / 'meipass'), raising=False)
    assert config._frontend_build_dir() == tmp_path / 'meipass' / 'frontend' / 'dist'


def test_nothing_built_points_at_checkout(tmp_path, monkeypatch):
    _layout(tmp_path, monkeypatch, checkout=False, packaged=False)
    assert config._frontend_build_dir() == (tmp_path / 'site' / 'frontend' / 'dist').resolve()
