"""First `cognitrix --ui web` with no provider key (cli/core.py)."""

from argparse import Namespace

from cognitrix.cli.args import serves_web_ui


def test_serves_web_ui_only_without_a_one_shot_prompt():
    assert serves_web_ui(Namespace(ui='web', prompt='', prompt_file=''))
    assert serves_web_ui(Namespace(ui='WEB'))
    assert not serves_web_ui(Namespace(ui='web', prompt='hi', prompt_file=''))
    assert not serves_web_ui(Namespace(ui='web', prompt='', prompt_file='task.md'))
    assert not serves_web_ui(Namespace(ui='tui', prompt='', prompt_file=''))


def test_provider_key_missing(monkeypatch):
    from cognitrix.providers import base

    def missing(provider, overrides=None):
        raise base.MissingApiKey('no key')

    monkeypatch.setattr(base, '_resolve_runtime_config', missing)
    assert base.provider_key_missing('openrouter')

    def other_error(provider, overrides=None):
        raise ValueError('Missing base_url')

    monkeypatch.setattr(base, '_resolve_runtime_config', other_error)
    assert not base.provider_key_missing('nosuch')

    monkeypatch.setattr(base, '_resolve_runtime_config', lambda provider, overrides=None: {})
    assert not base.provider_key_missing('openrouter')
