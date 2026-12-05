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
