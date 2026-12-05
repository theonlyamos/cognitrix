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
    assert '_amd64\\.deb' in body and '\\.x86_64\\.rpm' in body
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
