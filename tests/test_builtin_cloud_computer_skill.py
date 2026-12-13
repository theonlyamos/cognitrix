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


def test_pair_flags_in_skill_exist():
    """Every `cognitrix pair` flag the skill tells people to use is a real flag, and the old connector is gone."""
    import argparse

    from cognitrix.devices.cli import add_parser

    parser = argparse.ArgumentParser()
    add_parser(parser.add_subparsers())
    sub = parser._subparsers._group_actions[0].choices['pair']
    flags = {opt for action in sub._actions for opt in action.option_strings}
    body = SKILL.read_text(encoding='utf-8')
    for flag in ('--fresh', '--status'):
        assert flag in body
        assert flag in flags
    assert 'cognitrix connect' not in body


def test_missing_machine_uses_default():
    manifest = SkillParser().parse_file(SKILL)
    body = SkillExecutor.__new__(SkillExecutor)._resolve_arg_syntax(manifest.body, {}, manifest.args)
    assert '$(arg machine)' not in body


def test_skill_installs_the_desktop_package_and_uses_its_engine():
    body = SKILL.read_text(encoding='utf-8')
    assert 'cognitrix-engine pair' in body and 'cognitrix-engine engine --host "$ip" --port 8000' in body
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


def test_desktop_engine_has_pair_with_the_same_flags():
    """The frozen engine (cognitrix-engine) takes `pair` like the Python package's CLI, and no `connect`."""
    import argparse

    from cognitrix.desktop import build_parser
    from cognitrix.devices.cli import add_parser

    choices = build_parser()._subparsers._group_actions[0].choices
    assert 'connect' not in choices
    cli = argparse.ArgumentParser()
    add_parser(cli.add_subparsers())
    plain = cli._subparsers._group_actions[0].choices['pair']

    def flags(p):
        return {opt for action in p._actions for opt in action.option_strings}

    assert flags(choices['pair']) == flags(plain)
    args = build_parser().parse_args(['pair', 'studio.tail1234.ts.net:48215', 'ABCD-1234', '--fresh'])
    assert args.command == 'pair' and args.fresh and callable(args.func)


def test_desktop_main_runs_pair(monkeypatch):
    from cognitrix import desktop

    seen = {}

    async def fake(args):
        seen['status'] = args.status

    real = desktop.build_parser

    def parser():
        p = real()
        p._subparsers._group_actions[0].choices['pair'].set_defaults(func=fake)
        return p

    monkeypatch.setattr(desktop, 'build_parser', parser)
    assert desktop.main(['pair', '--status']) == 0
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
    # Empty counts as unset, and setenv (unlike a delenv after the code set it)
    # makes teardown put back what was there before, never the test's bundle.
    monkeypatch.setenv('SSL_CERT_FILE', '')
    monkeypatch.setenv('SSL_CERT_DIR', '')
    monkeypatch.setattr(ssl, 'get_default_verify_paths',
                        lambda: SimpleNamespace(cafile=str(tmp_path / 'missing.pem'), capath=str(tmp_path / 'none')))
    monkeypatch.setattr(desktop, 'SYSTEM_CA_FILES', (str(tmp_path / 'nope.crt'), str(bundle)))
    desktop._ensure_ca_bundle()
    assert desktop.os.environ['SSL_CERT_FILE'] == str(bundle)

    # A Python that already finds its certificates is left alone.
    monkeypatch.setenv('SSL_CERT_FILE', '')
    monkeypatch.setattr(ssl, 'get_default_verify_paths', lambda: SimpleNamespace(cafile=str(bundle), capath=None))
    desktop._ensure_ca_bundle()
    assert desktop.os.environ['SSL_CERT_FILE'] == ''


def test_skill_gives_the_machine_chrome_for_agents():
    """Chrome on a virtual screen, always running, with the Cognitrix extension from the release."""
    body = SKILL.read_text(encoding='utf-8')
    assert 'google-chrome-stable_current_$(dpkg --print-architecture).deb' in body
    assert 'google-chrome-stable_current_$(uname -m).rpm' in body
    for unit in ('cognitrix-screen', 'cognitrix-wm', 'cognitrix-chrome', 'cognitrix-vnc', 'cognitrix-novnc',
                 'cognitrix-audio'):
        assert f'# {unit}.service' in body
    assert '-listen "$ip"' in body
    assert '"cognitrix-${tag#v}/browser-extension"' in body
    assert (SKILL.parents[4] / 'browser-extension' / 'manifest.json').is_file()


def test_skill_installs_the_sandbox_tools():
    """The machine gets the tools agents have on their sandbox computer, not as an optional step."""
    body = SKILL.read_text(encoding='utf-8')
    dockerfile = (SKILL.parents[4] / 'sandbox' / 'desktop' / 'Dockerfile').read_text(encoding='utf-8')
    for tool in ('setup_22.x', 'python3-venv', 'python3-pip', 'python3-dev', 'build-essential', 'pkg-config',
                 'git', 'sqlite3', 'ffmpeg', 'ripgrep', 'jq', 'openssh-client', 'xterm', 'corepack enable',
                 '@anthropic-ai/claude-code', '@openai/codex', 'astral.sh/uv/install.sh',
                 'antigravity.google/cli/install.sh', 'firefox-esr', 'novnc', 'websockify', 'pulseaudio',
                 'pulseaudio-utils', 'https://cli.github.com/packages stable main',
                 'githubcli-archive-keyring.gpg'):
        assert tool in dockerfile, tool
        assert tool in body, tool
    assert 'Not optional' in body


def test_skill_installs_the_github_cli():
    """gh comes from GitHub's apt repo on Ubuntu/Debian and dnf on Fedora, and signs in on the machine."""
    body = SKILL.read_text(encoding='utf-8')
    assert 'https://cli.github.com/packages stable main' in body
    assert 'githubcli-archive-keyring.gpg' in body
    assert 'sudo apt-get install -y gh' in body
    assert 'liberation-fonts gh' in body
    assert 'gh-cli.repo' in body
    assert '`gh --version`' in body
    assert 'gh auth login' in body and 'gh auth setup-git' in body
    # Signing in is optional, scoped and revocable; never in the chat.
    assert 'Signing gh in is optional' in body and 'fine-grained personal access' in body
    assert 'gh auth logout' in body and '~/.config/gh/hosts.yml' in body
    # The key replaces the live one only after it downloaded and reads as a key.
    assert 'gpg --show-keys "$key"' in body and '| sudo tee /etc/apt/keyrings/githubcli' not in body
    assert "dnf-command(config-manager)" in body and 'dnf5-plugins' in body


def test_skill_covers_a_person_without_a_tailnet():
    """Making the tailnet and putting the person's other devices on it come before the machine joins."""
    body = SKILL.read_text(encoding='utf-8')
    step = body.index('3. **Install Tailscale and join the tailnet.**')
    assert step < body.index('No tailnet yet') < body.index('sudo tailscale up')
    assert 'https://login.tailscale.com/start' in body
    assert 'https://tailscale.com/download' in body
    assert 'tailscale ping <device>' in body


def test_skill_sets_up_tailscale_ssh():
    """Tailscale SSH: a non-root admin login, `tailscale set --ssh`, policy rules, and a check."""
    body = SKILL.read_text(encoding='utf-8')
    section = body[body.index('### Tailscale SSH'):]
    assert 'sudo tailscale set --ssh' in section
    assert '"action": "check"' in section and '"action": "accept"' in section
    assert '"users": ["cognitrix-admin"]' in section
    assert 'ssh cognitrix-admin@<machine>' in section
    assert 'never root' in section
    assert '**List Tailnet Devices**' in section and '**Run On Tailnet Device**' in section
    # Rules name only this machine's tag and only the admin login; never every member or login.
    assert '"dst": ["tag:cloud-computer:22"]' in section          # network access to TCP 22
    assert '"autogroup:nonroot"]' not in section
    assert '"src": ["autogroup:member"]' not in section
    assert '"users": ["autogroup' not in section
    # The person's own rule keeps its check; the check link is retried, not removed.
    assert '"action": "check", "src": ["you@example.com"]' in section
    assert 'Keep the `check`' in section and 'change it' not in section
    # Policy tests deny other members and the agents' own login.
    assert '"sshTests"' in section and '"deny": ["cognitrix-admin", "cognitrix", "root"]' in section
    assert 'SSH` beside' not in section
    assert 'sudo useradd -m cognitrix-admin' in section


def test_vnc_and_novnc_listen_on_the_tailnet_address_only():
    """VNC (5900) and noVNC (6080) bind the tailnet address, and refuse to start without one,
    since an empty address would mean every interface."""
    body = SKILL.read_text(encoding='utf-8')
    guard = 'ip=$(tailscale ip -4 | head -n1); [ -n "$ip" ] || exit 1;'
    vnc = next(line for line in body.splitlines() if 'exec x11vnc' in line)
    novnc = next(line for line in body.splitlines() if 'exec websockify' in line)
    assert guard in vnc and '-listen "$ip"' in vnc
    assert guard in novnc and '"$ip:6080" "$ip:5900"' in novnc
    for line in (vnc, novnc):
        assert '0.0.0.0' not in line and ' 6080 ' not in line and '-localhost' not in line


def test_the_engine_listens_on_the_tailnet_address_only():
    """The engine's web page (8000) and sync port (48215) bind the tailnet address, and the engine
    doesn't start without one: on a cloud machine every address includes its public one, where the
    first visitor to sign up would own an engine that runs commands on the host."""
    body = SKILL.read_text(encoding='utf-8')
    starts = [line for line in body.splitlines() if 'cognitrix-engine engine' in line and '--port 8000' in line]
    assert len(starts) == 2  # making the account, and the service
    for line in starts:
        assert 'ip=$(tailscale ip -4 | head -n1); [ -n "$ip" ] ' in line and '--host "$ip"' in line
        assert '0.0.0.0' not in line
    service = next(line for line in starts if line.startswith('ExecStart='))
    assert '|| exit 1; exec env COGNITRIX_DEVICES_HOST="$ip" ' in service
    # Nothing tells anyone to listen on every address, here or in the agents' pairing steps.
    assert all('0.0.0.0' not in line or 'Never' in line for line in body.splitlines())
    from cognitrix.tools.paired import pair_steps
    assert '--host 0.0.0.0' not in pair_steps() and 'never 0.0.0.0' in pair_steps()
    # Chrome on the machine links to the address the page listens on, not localhost.
    assert 'http://localhost:8000' not in body and 'http://<its tailnet address>:8000' in body


def test_the_join_command_takes_the_address_as_shown():
    """The addresses a device shows with its code already carry the port: adding it again
    would make an address that can't be dialled."""
    from cognitrix.devices import routes

    body = SKILL.read_text(encoding='utf-8')
    assert 'cognitrix-engine pair <address> XXXX-XXXX' in body and '<address>:48215' not in body
    assert routes.clean('studio.tail1234.ts.net:48215') == 'studio.tail1234.ts.net:48215'
    assert routes.clean('studio.tail1234.ts.net:48215:48215') != 'studio.tail1234.ts.net:48215'
