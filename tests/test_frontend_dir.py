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
