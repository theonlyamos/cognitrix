"""The built-in cloud-computer-tailscale skill parses, validates and names real commands."""
from pathlib import Path

from cognitrix.skills.executor import SkillExecutor
from cognitrix.skills.manager import SkillManager
from cognitrix.skills.parser import SkillParser

SKILL = Path(__file__).resolve().parent.parent / 'cognitrix' / 'skills' / 'builtin' / 'cloud-computer-tailscale' / 'SKILL.md'


def test_skill_parses_and_validates():
    manifest = SkillParser().parse_file(SKILL)
    assert manifest.name == 'cloud-computer-tailscale'
    assert SkillManager().validate_skill(manifest) == []
    assert [a.name for a in manifest.args or []] == ['machine']


def test_connect_flags_in_skill_exist():
    """Every `cognitrix connect` flag the skill tells people to use is a real flag."""
    import argparse

    from cognitrix.computer.paired.cli import add_parser

    parser = argparse.ArgumentParser()
    add_parser(parser.add_subparsers())
    sub = parser._subparsers._group_actions[0].choices['connect']
    flags = {opt for action in sub._actions for opt in action.option_strings}
    body = SKILL.read_text(encoding='utf-8')
    for flag in ('--code', '--ask', '--find', '--folder', '--read-only', '--no-commands', '--apps',
                 '--terminal', '--pc-name', '--status', '--unpair'):
        assert flag in body
        assert flag in flags


def test_missing_machine_uses_default():
    manifest = SkillParser().parse_file(SKILL)
    body = SkillExecutor.__new__(SkillExecutor)._resolve_arg_syntax(manifest.body, {}, manifest.args)
    assert '$(arg machine)' not in body


def test_skill_installs_the_desktop_package_and_uses_its_engine():
    body = SKILL.read_text(encoding='utf-8')
    assert 'cognitrix-engine connect' in body
    assert '/usr/lib/Cognitrix/engine/cognitrix-engine' in body
    assert '_${arch}\\.deb' in body and '\\.${arch}\\.rpm' in body
    # The engine download the skill fetches is the one the desktop workflow attaches.
    assert '-linux-${arch}\\.tar\\.gz' in body and '/opt/cognitrix-engine/cognitrix-engine' in body
    workflow = (SKILL.parents[4] / '.github' / 'workflows' / 'desktop.yml').read_text(encoding='utf-8')
    assert 'cognitrix-engine-${version}-linux-${{ matrix.arch }}.tar.gz' in workflow
    assert "--transform 's,^engine,cognitrix-engine,'" in workflow
    for arch in ('x86_64', 'aarch64'):
        assert f'arch: {arch}' in workflow
    assert 'pip install cognitrix\n' not in body


def test_desktop_engine_has_connect_with_the_same_flags():
    """The frozen engine (cognitrix-engine) takes `connect` like the Python package's CLI."""
    import argparse

    from cognitrix.computer.paired.cli import add_parser
    from cognitrix.desktop import build_parser

    engine = build_parser()._subparsers._group_actions[0].choices['connect']
    cli = argparse.ArgumentParser()
    add_parser(cli.add_subparsers())
    plain = cli._subparsers._group_actions[0].choices['connect']

    def flags(p):
        return {opt for action in p._actions for opt in action.option_strings}

    assert flags(engine) == flags(plain)
    args = build_parser().parse_args(['connect', 'https://studio.tail1234.ts.net', '--code', 'ABCD-1234',
                                      '--folder', '/tmp/work'])
    assert args.command == 'connect' and callable(args.func)


def test_desktop_main_runs_connect(monkeypatch):
    from cognitrix import desktop

    seen = {}

    async def fake(args):
        seen['status'] = args.status

    real = desktop.build_parser

    def parser():
        p = real()
        p._subparsers._group_actions[0].choices['connect'].set_defaults(func=fake)
        return p

    monkeypatch.setattr(desktop, 'build_parser', parser)
    assert desktop.main(['connect', '--status']) == 0
    assert seen == {'status': True}


def test_engine_finds_the_system_ca_bundle(monkeypatch, tmp_path):
    """The Linux engine download's Python looks for CA certificates where Debian keeps
    them; elsewhere the engine points it at the system's bundle."""
    import ssl
    import sys
    from types import SimpleNamespace

    from cognitrix import desktop

    bundle = tmp_path / 'ca-bundle.crt'
    bundle.write_text('x')
    monkeypatch.setattr(sys, 'platform', 'linux')
    # setenv first so monkeypatch records the real values: delenv of a
    # variable that isn't set records nothing, and the engine sets
    # SSL_CERT_FILE itself, which then leaked into every later test (httpx
    # loaded the test's fake bundle and failed with NO_CERTIFICATE_OR_CRL_FOUND).
    for name in ('SSL_CERT_FILE', 'SSL_CERT_DIR'):
        monkeypatch.setenv(name, '')
        monkeypatch.delenv(name)
    monkeypatch.setattr(ssl, 'get_default_verify_paths',
                        lambda: SimpleNamespace(cafile=str(tmp_path / 'missing.pem'), capath=str(tmp_path / 'none')))
    monkeypatch.setattr(desktop, 'SYSTEM_CA_FILES', (str(tmp_path / 'nope.crt'), str(bundle)))
    desktop._ensure_ca_bundle()
    assert desktop.os.environ['SSL_CERT_FILE'] == str(bundle)

    # A Python that already finds its certificates is left alone.
    monkeypatch.delenv('SSL_CERT_FILE')
    monkeypatch.setattr(ssl, 'get_default_verify_paths', lambda: SimpleNamespace(cafile=str(bundle), capath=None))
    desktop._ensure_ca_bundle()
    assert 'SSL_CERT_FILE' not in desktop.os.environ


def test_skill_gives_the_machine_chrome_for_agents():
    """Chrome on a virtual screen, always running, with the Cognitrix extension from the release."""
    body = SKILL.read_text(encoding='utf-8')
    assert 'google-chrome-stable_current_$(dpkg --print-architecture).deb' in body
    assert 'google-chrome-stable_current_$(uname -m).rpm' in body
    for unit in ('cognitrix-screen', 'cognitrix-wm', 'cognitrix-chrome', 'cognitrix-vnc'):
        assert f'# {unit}.service' in body
    assert '-listen "$(tailscale ip -4)"' in body
    assert '"cognitrix-${tag#v}/browser-extension"' in body
    assert (SKILL.parents[4] / 'browser-extension' / 'manifest.json').is_file()
