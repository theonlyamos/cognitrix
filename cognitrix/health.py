"""Health check: a short real test of everything that is set up.

Settings > Health lists every service this server or person has set up
(model providers, the job runner, the sandbox computer, email, chat apps,
connected apps, voice, web search, push...) and runs a small real call
against each: a one-word model reply, a sign-in to the mail server, Twilio's
account lookup, listing a connected app's tools. Each result is passed,
failed or not set up, with what to do about a failure.

Nothing here changes anything, except the "full" checks a person starts on
purpose: a test email to themselves, one spoken sentence, starting their
sandbox computer.

Results are kept per person in ``<data folder>/health/<user>.json`` so the
page shows the last run. With "Check every night" on, the scheduler reruns
the checks once a day and posts one Inbox alert when something that passed
before now fails.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger('cognitrix.log')

PASS, FAIL, SKIP = 'pass', 'fail', 'not_set_up'
CHECK_TIMEOUT = 45.0
FULL_TIMEOUT = 180.0
NIGHTLY_HOUR = 2
FMT = '%Y-%m-%d %H:%M:%S'


@dataclass
class Result:
    status: str
    detail: str = ''
    fix: str = ''
    link: str = ''


@dataclass
class Check:
    id: str
    group: str
    label: str
    run: Callable[[], Awaitable[Result]]
    full: bool = False
    """Does something visible (sends a mail, starts a computer): only when asked."""
    what: str = ''
    extra: dict[str, Any] = field(default_factory=dict)


def ok(detail: str = '') -> Result:
    return Result(PASS, detail)


def failed(detail: str, fix: str = '', link: str = '') -> Result:
    return Result(FAIL, detail, fix, link)


def not_set_up(detail: str = '', link: str = '') -> Result:
    return Result(SKIP, detail, '', link)


# ----------------------------------------------------------------- the checks

async def _model(provider: str) -> Result:
    from cognitrix.config import settings
    from cognitrix.providers import backup
    from cognitrix.providers.base import LLM, LLMManager

    model = settings.get_default_model(provider)
    llm = LLM(provider=provider, model=model, max_tokens=16, temperature=0)
    started = time.monotonic()
    reply = await LLMManager.generate_response(llm, [{'role': 'user', 'content': 'Reply with the single word OK.'}])
    took = time.monotonic() - started
    error = getattr(reply, 'error', None)
    if not error:
        return ok(f'{model} answered in {took:.1f}s')
    reason = backup.failure_reason(error)
    fix = {
        backup.KEY: 'The key was refused. Paste a new one in Settings, Models and keys.',
        backup.PERMISSION: 'This model was refused on that key. Check model access or pick another model in Settings, Models and keys.',
        backup.CREDIT: 'The account is out of credit. Add credit with the provider.',
        backup.RATE: 'The provider is rate limiting this key. Try again in a few minutes.',
        backup.DOWN: 'The provider did not answer. Check the internet connection or its status page.',
    }.get(reason, 'Check the key and the provider address in Settings, Models and keys.')
    return failed(str(error)[:300], fix, '/settings/models')


async def _database() -> Result:
    from cognitrix.config import settings
    from cognitrix.models.user import User

    started = time.monotonic()
    await User.find_one({'id': '__health__'})
    return ok(f'{settings.db_type} answered in {(time.monotonic() - started) * 1000:.0f} ms')


async def _worker() -> Result:
    from cognitrix import celery_worker

    if celery_worker.USE_FILESYSTEM_BROKER:
        if celery_worker.local_worker_running():
            return ok('The built-in job runner is up')
        # It is started when a task is, and stopped again when it has had
        # nothing to do for a while: check that it starts.
        if await asyncio.to_thread(celery_worker.ensure_local_worker):
            return ok('The built-in job runner starts when a task does')
        return failed('The job runner did not start, so tasks will not start.',
                      f'Restart Cognitrix. Its log is at {celery_worker.WORKER_LOGFILE}.')

    def ping() -> dict | None:
        return celery_worker.celery_app.control.inspect(timeout=5).ping()

    try:
        answers = await asyncio.to_thread(ping)
    except Exception as exc:
        return failed(f"Couldn't reach the job queue: {exc}"[:300],
                      'Check the job queue address in Settings, Advanced.', '/settings/advanced')
    if not answers:
        return failed('No worker answered on the job queue, so tasks will not start.',
                      'Start a worker: cognitrix worker (or celery -A cognitrix.celery_worker worker).')
    return ok(f'{len(answers)} worker{"s" if len(answers) != 1 else ""} answered')


async def _sandbox_local() -> Result:
    from cognitrix.computer.sandbox import client

    status = await asyncio.to_thread(client.docker_status)
    if not status['installed']:
        return failed('Docker is not installed.', 'Install Docker Desktop, then open Settings, Computers.',
                      '/settings/computers')
    if not status['running']:
        return failed('Docker is installed but not running.', 'Start Docker Desktop.', '/settings/computers')
    if not status['image']:
        return failed('The sandbox image has not been downloaded yet.',
                      'Open Settings, Computers and turn the sandbox on to download it.', '/settings/computers')
    return ok('Docker is running and the sandbox image is here')


async def _sandbox_fly() -> Result:
    import httpx

    from cognitrix.computer.sandbox import fly

    info = fly.fly_settings()
    if not info['configured']:
        return failed('Missing: ' + ', '.join(info['missing']), 'Fill them in under Settings, Computers.',
                      '/settings/computers')
    try:
        async with httpx.AsyncClient(timeout=30, headers={'Authorization': f'Bearer {fly.fly_token()}'}) as http:
            response = await http.get(f'{fly.API_URL}/apps/{fly.fly_app()}/machines')
    except httpx.HTTPError as exc:
        return failed(f"Couldn't reach Fly: {exc}"[:300], 'Check the internet connection.')
    if response.status_code in (401, 403):
        return failed('Fly refused the API token.', 'Make a new token with access to the app and paste it in '
                      'Settings, Computers.', '/settings/computers')
    if response.status_code == 404:
        return failed(f'Fly has no app called {fly.fly_app()}.', 'Create the app (docs/sandbox-on-fly.md) or fix '
                      'the name in Settings, Computers.', '/settings/computers')
    if response.status_code != 200:
        return failed(f'Fly answered {response.status_code}.', 'Try again in a few minutes.')
    machines = response.json() if response.content else []
    return ok(f'Fly accepted the token; {len(machines)} computer{"s" if len(machines) != 1 else ""} in '
              f'{fly.fly_app()}')


async def _sandbox_start(user_id: str) -> Result:
    from cognitrix.computer.sandbox import client

    def start() -> str:
        manager = client.get_manager()
        box = manager.sandbox(user_id)
        return str(manager.exec_script(box, 'echo health-ok')[1])

    started = time.monotonic()
    try:
        out = await asyncio.to_thread(start)
    except Exception as exc:
        return failed(f'The sandbox computer did not start: {exc}'[:300],
                      'Open Settings, Computers for details.', '/settings/computers')
    if 'health-ok' not in out:
        return failed('The sandbox started but did not run a command.', 'Reset it in Settings, Computers.',
                      '/settings/computers')
    return ok(f'Started and ran a command in {time.monotonic() - started:.0f}s')


def _smtp_settings() -> dict[str, Any]:
    from cognitrix.app_settings import get as app_setting

    security = app_setting('COGNITRIX_SMTP_SECURITY', 'starttls').strip().lower()
    return {
        'host': app_setting('COGNITRIX_SMTP_HOST', '').strip(),
        'port': int(app_setting('COGNITRIX_SMTP_PORT', '') or (465 if security == 'ssl' else 587)),
        'security': security,
        'username': app_setting('COGNITRIX_SMTP_USER', '').strip(),
        'password': app_setting('COGNITRIX_SMTP_PASSWORD', ''),
    }


async def _smtp() -> Result:
    from cognitrix.agent_email import mail

    try:
        await asyncio.to_thread(lambda: mail.check_smtp(**_smtp_settings()))
    except Exception as exc:
        return failed(str(exc)[:300], 'Check the server, port and password under Settings, People, Email sending. '
                      'Gmail and Outlook need an app password.', '/settings/people')
    return ok('The mail server accepted the sign-in')


async def _smtp_send(to: str) -> Result:
    from cognitrix.common import email

    if not to:
        return failed('Your account has no email address to send the test to.', 'Add one in Settings, Account.')
    try:
        await email.send(to, 'Cognitrix test email',
                         'This is the test email from Settings, Health. If you are reading it, sending works.')
    except Exception as exc:
        return failed(str(exc)[:300], 'Check Settings, People, Email sending.', '/settings/people')
    return ok(f'Sent to {to}. Check that it arrived.')


async def _mailbox(account: Any) -> Result:
    from cognitrix.agent_email import mail
    from cognitrix.agent_email.service import server_settings

    creds = server_settings(account)
    try:
        await asyncio.to_thread(lambda: mail.check_imap(
            host=account.imap_host, port=account.imap_port, security=account.imap_security,
            folder=account.folder or 'INBOX', **creds))
    except Exception as exc:
        return failed(f'Reading mail failed: {exc}'[:300],
                      'Check the mailbox password in Settings, Connections. Gmail needs an app password.',
                      '/settings/apps#chat-apps')
    try:
        await asyncio.to_thread(lambda: mail.check_smtp(
            host=account.smtp_host, port=account.smtp_port, security=account.smtp_security, **creds))
    except Exception as exc:
        return failed(f'Reading mail works, sending failed: {exc}'[:300],
                      'Check the sending server and port in Settings, Connections.', '/settings/apps#chat-apps')
    return ok('Signed in for reading and for sending')


async def _channel(channel: Any) -> Result:
    from cognitrix.channels.service import make_transport

    transport = make_transport(channel)
    try:
        info = await transport.check()
    except Exception as exc:
        return failed(str(exc)[:300] or 'The chat app refused the sign-in.',
                      'Check its token in Settings, Connections.', '/settings/apps#chat-apps')
    finally:
        closer = getattr(transport, 'close', None)
        if closer is not None:
            try:
                await closer()
            except Exception:
                pass
    name = getattr(info, 'name', '') or ''
    return ok(f'Signed in{" as " + str(name) if name else ""}')


async def _connected_app(config: Any) -> Result:
    from cognitrix.mcp import apps, registry
    from cognitrix.mcp.client import get_dynamic_client

    client = await get_dynamic_client()
    problem = await registry.prepare(client, config)
    if problem:
        return failed(str(problem)[:300], 'Reconnect it in Settings, Connections.', '/settings/apps')
    try:
        tools = await apps.list_tools(client, config, strict=True)
    except Exception:
        return failed('It connected, but would not list its tools.', "Try again, or check the server's own log.",
                      '/settings/apps')
    return ok(f'Connected, {len(tools)} tool{"s" if len(tools) != 1 else ""}')


async def _speech_to_text(provider: str) -> Result:
    import io
    import math
    import struct
    import wave

    from cognitrix.providers import transcription

    # One second of a quiet tone: enough for the provider to accept and answer.
    buffer = io.BytesIO()
    with wave.open(buffer, 'wb') as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(16000)
        out.writeframes(b''.join(struct.pack('<h', int(800 * math.sin(i / 8))) for i in range(16000)))
    spec = transcription.VOICE_PROVIDERS[provider]
    try:
        await transcription.transcribe(buffer.getvalue(), mime='audio/wav', provider=provider,
                                       model=spec.default_model, api_key=transcription.server_key(provider),
                                       language=None)
    except Exception as exc:
        return failed(str(exc)[:300], 'Check the key in Settings, Models and keys.', '/settings/models')
    return ok(f'{spec.default_model} accepted a test recording')


async def _spoken(provider: str) -> Result:
    from cognitrix.providers import speech
    from cognitrix.providers.saved_keys import get_saved_key

    try:
        audio, _mime = await speech.speak('Cognitrix voice check.', provider=provider,
                                          api_key=get_saved_key(provider))
    except Exception as exc:
        return failed(str(exc)[:300], 'Check the key and the voice model in Settings, Voice.', '/settings/voice')
    return ok(f'Made {len(audio) // 1024} KB of speech')


async def _search(provider: str) -> Result:
    import httpx

    from cognitrix.config import settings

    key = settings.get_api_key(provider)
    try:
        async with httpx.AsyncClient(timeout=20) as http:
            if provider == 'tavily':
                response = await http.post('https://api.tavily.com/search',
                                           json={'api_key': key, 'query': 'cognitrix', 'max_results': 1})
            else:
                response = await http.get('https://api.search.brave.com/res/v1/web/search',
                                          params={'q': 'cognitrix', 'count': 1},
                                          headers={'X-Subscription-Token': key, 'Accept': 'application/json'})
    except httpx.HTTPError as exc:
        return failed(f"Couldn't reach the search service: {exc}"[:300], 'Check the internet connection.')
    if response.status_code in (401, 403):
        return failed('The search key was refused.', 'Paste a new key in Settings, Models and keys.',
                      '/settings/models')
    if response.status_code == 429 or response.status_code == 432:
        return failed('The search plan is used up or rate limited.', 'Check your plan with the search provider.')
    if response.status_code >= 400:
        return failed(f'The search service answered {response.status_code}.', 'Try again in a few minutes.')
    return ok('A test search came back')


async def _push() -> Result:
    from cognitrix.common import webpush

    key = webpush.public_key()
    if not key:
        return failed('Push has no signing key.', 'Turn phone alerts off and on again in Settings, Notifications.',
                      '/settings/notifications')
    return ok('Phone alerts are signed and ready')


async def _tailscale() -> Result:
    from cognitrix.tailscale import cli

    state = await asyncio.to_thread(cli.status)
    if state is None:
        return failed('Tailscale is turned on here, but no Tailscale answered on this machine.',
                      'Install or start Tailscale, then open Settings, Tailscale.', '/settings/tailscale')
    backend = str(state.get('BackendState') or '')
    if backend and backend != 'Running':
        return failed(f'Tailscale is {backend.lower()}.', 'Sign in to Tailscale on this machine.',
                      '/settings/tailscale')
    name = str((state.get('Self') or {}).get('DNSName') or '').rstrip('.')
    return ok(name or 'Connected')


async def _cli(key: str, program: str) -> Result:
    def version() -> tuple[int, str]:
        import subprocess

        from cognitrix.common.shell import child_env

        got = subprocess.run(  # noqa: S603
            [program, '--version'], capture_output=True, text=True, timeout=20, env=child_env(),
        )
        return got.returncode, (got.stdout or got.stderr or '').strip().splitlines()[0][:120] if (
            got.stdout or got.stderr) else ''

    try:
        code, line = await asyncio.to_thread(version)
    except Exception as exc:
        return failed(f'{program} did not start: {exc}'[:300], 'Reinstall it (Settings, Models and keys shows how).',
                      '/settings/models')
    if code != 0:
        return failed(f'{program} --version failed.', 'Reinstall it (Settings, Models and keys shows how).',
                      '/settings/models')
    try:
        from cognitrix.agents import engines as eng
        from cognitrix.providers import harness
        from cognitrix.usage import harness_limits

        spec = harness.get_harness(key)
        if spec is not None:
            snap = harness_limits.snapshot(local=True)
            readings = {c['key']: c for c in (snap.get('clis') or []) if isinstance(c, dict) and c.get('key')}
            info = eng.cli_engine(
                key,
                spec.label,
                spec.models,
                installed=True,
                reading=readings.get(key),
                reports_limits=key in harness_limits.PROBED,
            )
            if info.get('signed_in') is False:
                return failed(
                    f'{spec.label} is installed ({line or program}) but not signed in.',
                    f'Sign in to {spec.label}: {spec.install_hint}.',
                    '/settings/models',
                )
            plan = str(info.get('plan') or '').strip()
            if plan:
                return ok(f'{line or "Installed"} ({plan})')
    except Exception:
        logger.debug('Health: could not inspect CLI readiness for %s', key, exc_info=True)
    return ok(line or 'Installed')


# -------------------------------------------------------------- what applies

MODEL_PROVIDERS = ('openai', 'anthropic', 'google', 'vertex', 'openrouter', 'bedrock', 'groq', 'cerebras', 'together', 'cohere')
LABELS = {
    'openai': 'OpenAI', 'anthropic': 'Anthropic', 'google': 'Google Gemini', 'openrouter': 'OpenRouter',
    'vertex': 'Google Vertex AI', 'bedrock': 'Amazon Bedrock', 'groq': 'Groq', 'cerebras': 'Cerebras', 'together': 'Together', 'cohere': 'Cohere', 'deepgram': 'Deepgram',
    'fish': 'Fish Audio', 'telegram': 'Telegram', 'slack': 'Slack', 'discord': 'Discord',
    'teams': 'Microsoft Teams', 'whatsapp': 'WhatsApp', 'sms': 'Text messages (Twilio)',
}


async def checks_for(user: Any) -> list[Check]:
    """Every check that applies to this person, in page order. Never raises."""
    from cognitrix.config import settings
    from cognitrix.session_ownership import principal_key

    user_key = principal_key(user)
    found: list[Check] = []

    def add(check_id: str, group: str, label: str, run: Callable[[], Awaitable[Result]], **kw: Any) -> None:
        found.append(Check(check_id, group, label, run, **kw))

    def guarded(name: str, build: Callable[[], Any]) -> Any:
        try:
            return build()
        except Exception:
            logger.debug('Health: could not look at %s', name, exc_info=True)
            return None

    group = 'Models'
    for provider in MODEL_PROVIDERS:
        if settings.has_api_key(provider):
            add(f'model:{provider}', group, LABELS[provider], lambda p=provider: _model(p),
                what='Asks the default model for one word.')
    host_clis_ok = bool(guarded('host_clis', lambda: __import__(
        'cognitrix.tools.utils', fromlist=['x']).host_clis_allowed()))
    installed_clis = (
        guarded('clis', lambda: __import__('cognitrix.providers.harness', fromlist=['x']).installed()) or {}
        if host_clis_ok else {}
    )
    for key, program in installed_clis.items():
        label = guarded('cli label', lambda k=key: __import__(
            'cognitrix.providers.harness', fromlist=['x']).harness_label(k)) or key
        add(f'cli:{key}', group, str(label), lambda k=key, p=program: _cli(k, p),
            what='Checks version and sign-in readiness.')
    if not found:
        add('model:none', group, 'Model providers',
            lambda: _async(not_set_up('No provider key or coding agent CLI is set up yet.', '/settings/models')))

    group = 'This server'
    add('database', group, 'Database', _database, what='Reads one row.')
    add('worker', group, 'Job runner', _worker, what='Checks that tasks have something to run them.')
    if guarded('email', lambda: __import__('cognitrix.common.email', fromlist=['x']).configured()):
        add('smtp', group, 'Email sending', _smtp, what='Signs in to the mail server. Sends nothing.')
        add('smtp:send', group, 'Send me a test email',
            lambda: _smtp_send(str(getattr(user, 'email', '') or '')), full=True,
            what='Sends one email to your own address.')
    if guarded('push', lambda: __import__('cognitrix.common.webpush', fromlist=['x']).enabled()):
        add('push', group, 'Phone alerts', _push)
    if guarded('tailscale', lambda: __import__('cognitrix.tailscale', fromlist=['x']).enabled()):
        add('tailscale', group, 'Tailscale', _tailscale)

    group = 'Computers'
    mode = guarded('sandbox', lambda: __import__(
        'cognitrix.computer.sandbox.client', fromlist=['x']).sandbox_mode())
    if mode == 'fly':
        add('sandbox:fly', group, 'Cloud computers on Fly', _sandbox_fly,
            what='Asks Fly for the list of computers. Starts nothing.')
    elif mode:
        add('sandbox:local', group, 'Sandbox computer', _sandbox_local, what='Checks Docker and the image.')
    if mode:
        add('sandbox:start', group, 'Start my sandbox computer', lambda: _sandbox_start(user_key), full=True,
            what='Starts your sandbox and runs one command in it.')

    group = 'Voice and search'
    try:
        from cognitrix.providers import transcription

        for provider in transcription.VOICE_PROVIDERS:
            if transcription.server_key(provider):
                add(f'stt:{provider}', group, f'Speech to text, {LABELS.get(provider, provider.title())}',
                    lambda p=provider: _speech_to_text(p), what='Sends one second of sound.')
    except Exception:
        logger.debug('Health: could not list speech-to-text providers', exc_info=True)
    try:
        from cognitrix.providers import speech
        from cognitrix.providers.saved_keys import get_saved_key

        for provider in getattr(speech, 'SPEECH_PROVIDERS', {}) or {}:
            if get_saved_key(provider):
                add(f'tts:{provider}', group, f'Spoken replies, {LABELS.get(provider, provider.title())}',
                    lambda p=provider: _spoken(p), full=True, what='Makes one spoken sentence (costs a little).')
    except Exception:
        logger.debug('Health: could not list speech providers', exc_info=True)
    for provider, label in (('tavily', 'Web search, Tavily'), ('brave', 'Web search, Brave')):
        if settings.has_api_key(provider):
            add(f'search:{provider}', group, label, lambda p=provider: _search(p), what='Runs one search.')

    group = 'Chat apps and email'
    try:
        from cognitrix.models.chat_channel import ChatChannel

        for channel in await ChatChannel.find({'user_id': user_key}) or []:
            if not channel.enabled:
                continue
            add(f'channel:{channel.id}', group, LABELS.get(channel.kind, channel.kind.title())
                + (f' ({channel.bot_name})' if channel.bot_name else ''),
                lambda c=channel: _channel(c), what='Signs in with its token. Sends nothing.')
    except Exception:
        logger.debug('Health: could not list chat apps', exc_info=True)
    try:
        from cognitrix.agent_email.models import EmailAccount

        for account in await EmailAccount.find({'user_id': user_key}) or []:
            add(f'mailbox:{account.id}', group, f'Agent mailbox {account.address}',
                lambda a=account: _mailbox(a), what='Signs in for reading and sending. Sends nothing.')
    except Exception:
        logger.debug('Health: could not list agent mailboxes', exc_info=True)

    group = 'Connections'
    try:
        from cognitrix.mcp import registry

        for config in await registry.visible_servers(user_key):
            if not config.enabled:
                continue
            add(f'app:{config.key}', group, str(config.name or config.key), lambda c=config: _connected_app(c),
                what='Connects and lists its tools.')
    except Exception:
        logger.debug('Health: could not list connections', exc_info=True)
    return found


async def _async(value: Result) -> Result:
    return value


# -------------------------------------------------------------- run and keep

def _file(user_key: str) -> Path:
    from cognitrix.config import settings

    name = hashlib.sha256(user_key.encode('utf-8')).hexdigest()[:24]
    return Path(settings.workdir) / 'health' / f'{name}.json'


def saved(user_key: str) -> dict[str, Any]:
    try:
        data = json.loads(_file(user_key).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _save(user_key: str, data: dict[str, Any]) -> None:
    path = _file(user_key)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_suffix('.tmp')
        temp.write_text(json.dumps(data), encoding='utf-8')
        temp.replace(path)
    except OSError:
        logger.warning('Could not save health results', exc_info=True)


async def _run_one(check: Check) -> dict[str, Any]:
    started = time.monotonic()
    try:
        result = await asyncio.wait_for(check.run(), FULL_TIMEOUT if check.full else CHECK_TIMEOUT)
    except TimeoutError:
        result = failed('No answer in time.', 'Try again. If it keeps happening, the service may be down.')
    except Exception as exc:
        logger.debug('Health check %s raised', check.id, exc_info=True)
        result = failed(f'The check itself failed: {exc}'[:300])
    return {
        'status': result.status, 'detail': result.detail, 'fix': result.fix, 'link': result.link,
        'seconds': round(time.monotonic() - started, 1),
        'at': datetime.now(UTC).strftime(FMT),
    }


def view(checks: list[Check], results: dict[str, Any]) -> list[dict[str, Any]]:
    return [{
        'id': check.id, 'group': check.group, 'label': check.label, 'what': check.what, 'full': check.full,
        'result': results.get(check.id),
    } for check in checks]


async def run(user: Any, only: str | None = None, *, full: bool = False) -> dict[str, Any]:
    """Run every quick check (or the one named) and keep the results."""
    from cognitrix.session_ownership import principal_key

    user_key = principal_key(user)
    checks = await checks_for(user)
    if only:
        chosen = [c for c in checks if c.id == only]
    else:
        chosen = [c for c in checks if full or not c.full]
    gate = asyncio.Semaphore(6)

    async def one(check: Check) -> tuple[str, dict[str, Any]]:
        async with gate:
            return check.id, await _run_one(check)

    done = dict(await asyncio.gather(*(one(c) for c in chosen)))
    state = saved(user_key)
    results = {k: v for k, v in (state.get('results') or {}).items() if any(c.id == k for c in checks)}
    results.update(done)
    state['results'] = results
    if not only:
        state['ran_at'] = datetime.now(UTC).strftime(FMT)
    _save(user_key, state)
    return status(checks, state)


def status(checks: list[Check], state: dict[str, Any]) -> dict[str, Any]:
    results = state.get('results') or {}
    rows = view(checks, results)
    counted = [r['result']['status'] for r in rows if r['result']]
    return {
        'checks': rows,
        'ran_at': state.get('ran_at'),
        'nightly': bool(state.get('nightly')),
        'passed': counted.count(PASS), 'failed': counted.count(FAIL),
    }


async def get_status(user: Any) -> dict[str, Any]:
    from cognitrix.session_ownership import principal_key

    return status(await checks_for(user), saved(principal_key(user)))


def set_nightly(user: Any, on: bool) -> None:
    from cognitrix.session_ownership import principal_key

    user_key = principal_key(user)
    state = saved(user_key)
    state['nightly'] = bool(on)
    state['user_id'] = str(getattr(user, 'id', '') or '')
    _save(user_key, state)


# Not 0: a machine's clock for this starts near 0 at boot, which would skip the first run.
_last_tick = float('-inf')


async def nightly_tick(now: datetime | None = None) -> int:
    """Rerun the checks for people who asked, once a day. Returns how many ran."""
    global _last_tick
    if time.monotonic() - _last_tick < 600:
        return 0
    _last_tick = time.monotonic()
    from cognitrix.config import settings

    folder = Path(settings.workdir) / 'health'
    if not folder.is_dir():
        return 0
    now = now or datetime.now(UTC)
    ran = 0
    for path in folder.glob('*.json'):
        try:
            state = json.loads(path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            continue
        if not state.get('nightly') or not state.get('user_id'):
            continue
        last = str(state.get('nightly_at') or '')
        if last[:10] == now.strftime('%Y-%m-%d') or now.hour < NIGHTLY_HOUR:
            continue
        try:
            from cognitrix.models.user import User
            from cognitrix.session_ownership import principal_key

            user = await User.get(state['user_id'])
            if user is None:
                continue
            before = {k: v.get('status') for k, v in (state.get('results') or {}).items()}
            after = await run(user)
            fresh = saved(principal_key(user))
            fresh['nightly_at'] = now.strftime(FMT)
            _save(principal_key(user), fresh)
            ran += 1
            broke = [row['label'] for row in after['checks']
                     if row['result'] and row['result']['status'] == FAIL and before.get(row['id']) != FAIL]
            if broke:
                from cognitrix.tasks.automation import create_notification

                await create_notification(
                    principal_key(user), 'Health check found a problem',
                    'Stopped working: ' + ', '.join(broke[:6]) + ('...' if len(broke) > 6 else '')
                    + '. Open Settings, Health for what to do.', link='/settings/health')
        except Exception:
            logger.exception('Nightly health check failed for %s', path.name)
    return ran
