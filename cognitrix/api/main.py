import asyncio
import os
import re
import sys
from contextlib import asynccontextmanager
from urllib.parse import urlsplit

import aiofiles
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.routing import Match

from ..app_settings import get as app_setting
from ..computer.paired.relay import relay_listener
from ..config import (
    FRONTEND_BUILD_DIR,
    FRONTEND_DEV_URL,
    build_frontend_dev_redirect_url,
    frontend_dev_url,
    initialize_database,
    settings,
)
from ..media.staging import (
    start_attachment_maintenance,
    stop_attachment_maintenance,
)
from ..tasks.recovery import recovery_loop, run_recovery_pass
from ..tasks.scheduler import scheduler_loop
from .health import task_runtime_health
from .routes import api_router
from .routes.base import API_PREFIX
from .routes.openai_compat import openai_api

_MCP_SHUTDOWN_TIMEOUT = 10.0
# Wait slightly past common/warmup.py's LIBRARIES_AFTER_SECONDS (2.5s) so startup
# page loads have uncontested GIL and warmup.py's module snapshot is not skewed.
_MEMORY_WARMUP_DELAY_SECONDS = 3.0


async def _warm_memory_runtime(*, delay: float | None = None) -> dict[str, bool]:
    """Warm the ONNX embedder and Chroma persistent client off the event loop at startup."""
    import logging
    from importlib.util import find_spec
    from pathlib import Path

    log = logging.getLogger('cognitrix.log')
    result = {'embedder': False, 'chroma': False}
    wait = _MEMORY_WARMUP_DELAY_SECONDS if delay is None else float(delay)
    if wait > 0:
        sleep = getattr(asyncio, 'sleep', None)
        if sleep is None:
            from asyncio import sleep
        await sleep(wait)
    try:
        from ..memory import semantic

        if not semantic.enabled():
            return result
        result['embedder'] = bool(await semantic.warm_embedder())
    except asyncio.CancelledError:
        raise
    except Exception:
        log.debug('Background memory embedder warm-up skipped', exc_info=True)

    if os.environ.get('DISABLE_VECTOR_STORE', '').strip().lower() == 'true':
        return result
    try:
        if find_spec('chromadb') is None:
            return result
    except (ImportError, ValueError):
        return result

    try:
        persist_dir = str(Path(settings.workdir) / 'chroma_db')

        def _init_chroma() -> bool:
            import chromadb
            from chromadb.config import Settings

            chromadb.PersistentClient(
                path=persist_dir,
                settings=Settings(anonymized_telemetry=False),
            )
            return True

        to_thread = getattr(asyncio, 'to_thread', None)
        if to_thread is None:
            from asyncio import to_thread
        result['chroma'] = bool(await to_thread(_init_chroma))
    except asyncio.CancelledError:
        raise
    except Exception:
        log.debug('Background Chroma warm-up skipped', exc_info=True)
    return result


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Idempotent — the CLI already ran it, but a bare
    # `uvicorn cognitrix.api.main:app` must work too.
    await initialize_database()
    await run_recovery_pass()
    scheduler = None
    recovery = None
    app_sleeper = None
    knowledge_refresher = None
    chat_resumer = None
    held_sender = None
    worker_rest = None
    housekeeping = None
    memory_warmup = None
    maintenance_started = False
    try:
        try:
            # Settings > Devices: a device in a group holds its automatic runs
            # until sync has caught up with the others. Only the saved group
            # file is read here, before the scheduler's first look; the sync
            # itself starts in the background (after_start below).
            from ..devices.service import service as device_sync
            device_sync().hold_scheduling()
        except Exception:
            import logging
            logging.getLogger('cognitrix.log').exception('Could not read the device group')
        scheduler = asyncio.create_task(scheduler_loop())
        recovery = asyncio.create_task(
            recovery_loop(
                interval_seconds=settings.task_recovery_interval_seconds,
            )
        )
        start_attachment_maintenance()
        maintenance_started = True
        from ..hosted_apps.store import sleeper_loop
        app_sleeper = asyncio.create_task(sleeper_loop())
        from ..knowledge import refresher_loop
        knowledge_refresher = asyncio.create_task(refresher_loop())
        try:
            from ..meetings.notes import fail_interrupted
            await fail_interrupted()
            from ..meetings.live import resume_interrupted
            await resume_interrupted()
        except Exception:
            import logging
            logging.getLogger('cognitrix.log').exception('Could not tidy up meeting notes')
        try:
            # Agents list the shared skills in their prompt from this cache;
            # only the CLI used to fill it, so server chats saw no skills.
            from ..skills.manager import get_skill_manager
            await get_skill_manager().discover_all()
        except Exception:
            import logging
            logging.getLogger('cognitrix.log').exception('Could not load skills at startup')
        try:
            # Swarms that were running when the engine stopped carry on.
            from ..swarms.service import recover as recover_swarms
            await recover_swarms()
        except Exception:
            import logging
            logging.getLogger('cognitrix.log').exception('Could not pick up running swarms')
        try:
            # Arena rounds that were being answered when the engine stopped end as stopped.
            from ..arena.service import recover as recover_arena
            await recover_arena()
        except Exception:
            import logging
            logging.getLogger('cognitrix.log').exception('Could not tidy up arena matches')
        try:
            # Paired PCs connect to this (web) process.
            from cognitrix.computer.paired.hub import hub as _paired_hub
            _paired_hub.serving = True
        except Exception:
            pass
        try:
            # Chat turns that were running when the engine stopped carry on
            # (sessions/resume.py). The first pass runs now.
            from ..sessions.resume import recovery_loop as chat_recovery_loop
            chat_resumer = asyncio.create_task(chat_recovery_loop())
        except Exception:
            import logging
            logging.getLogger('cognitrix.log').exception('Could not start picking up interrupted chats')
        try:
            # Messages held until a coding agent CLI's plan limit resets.
            from ..usage.harness_limits import waiting_loop
            held_sender = asyncio.create_task(waiting_loop())
        except Exception:
            import logging
            logging.getLogger('cognitrix.log').exception('Could not start sending held messages')

        def _log(message: str) -> None:
            import logging
            logging.getLogger('cognitrix.log').exception(message)

        async def start_device_sync() -> None:
            try:
                # Settings > Devices: this device syncs with the person's other
                # devices directly, when it is in a device group.
                from ..devices.service import service as device_sync
                await device_sync().start()
            except Exception:
                _log('Device sync did not start')

        async def tidy_apps() -> None:
            try:
                # Apps published from other folders before the apps folder existed.
                from ..hosted_apps.store import backfill_icons, move_into_apps_folder
                await move_into_apps_folder()
                await backfill_icons()  # apps made before every app had an icon
            except Exception:
                _log('Could not move apps into the apps folder')

        async def update_assistants() -> None:
            # One after another: each of these saves agents.
            try:
                from ..agents.templates import upgrade_default_assistants
                await upgrade_default_assistants()
            except Exception:
                _log('Could not update default assistant prompts')
            try:
                # Tools that came out after a person's main assistant was made (Projects tools).
                from ..agents.templates import grant_default_tools
                await grant_default_tools()
            except Exception:
                _log('Could not give main assistants their new tools')
            try:
                # Main assistants get every tool (and home on the desktop app) once.
                from ..agents.all_tools import upgrade_main_assistants
                await upgrade_main_assistants()
            except Exception:
                _log('Could not give main assistants every tool')

        async def forget_old_pc_links() -> None:
            try:
                # PCs paired before device groups (`cognitrix connect`) can't be used any more:
                # their records, tokens and sign-ins go, here and on a PC that was one.
                from cognitrix.computer.paired.connector import forget_old_link
                from cognitrix.computer.paired.store import forget_old_pcs
                await forget_old_pcs()
                await asyncio.to_thread(forget_old_link)
            except Exception:
                _log('Could not remove old PC links')

        async def start_chat_apps() -> None:
            try:
                from ..channels.service import start_channels
                await start_channels()
            except Exception:
                _log('Chat app bots did not start')

        async def start_agent_email() -> None:
            try:
                from ..agent_email.service import start_email
                await start_email()
            except Exception:
                _log('Agent email did not start')

        async def start_tailscale() -> None:
            try:
                # Settings > Tailscale: the two extra ways in, and the private
                # and public addresses pointed at them.
                from ..tailscale import service as tailscale_service
                await tailscale_service.start(app)
            except Exception:
                _log('Tailscale did not start')

        async def after_start() -> None:
            # Nothing a request needs waits for these, so they run once the
            # engine is already answering. They stand alone and run side by
            # side, so a slow sync or folder move doesn't hold up chat app
            # bots, agent email or Tailscale.
            await asyncio.gather(
                start_device_sync(), tidy_apps(), update_assistants(), forget_old_pc_links(),
                start_chat_apps(), start_agent_email(), start_tailscale(),
                return_exceptions=True,
            )

        housekeeping = asyncio.create_task(after_start())
        memory_warmup = asyncio.create_task(_warm_memory_runtime())
        try:
            # Libraries and route details that start no longer waits for are
            # loaded in the background from here (cognitrix/common/warmup.py).
            from ..common import warmup
            warmup.start(app)
        except Exception:
            import logging
            logging.getLogger('cognitrix.log').exception('Could not start the warm-up')
        try:
            # Memory the engine frees is handed back when it goes quiet, and the
            # local task worker is stopped when it has had nothing to do for a
            # while (cognitrix/common/quiet.py, cognitrix/celery_worker.py).
            from ..celery_worker import stop_worker_when_idle_loop
            from ..common import quiet
            from ..common import warmup as _warmup
            quiet.start(wait_for=_warmup.done_event())
            worker_rest = asyncio.create_task(stop_worker_when_idle_loop())
        except Exception:
            import logging
            logging.getLogger('cognitrix.log').exception('Could not start looking after memory')
        async with relay_listener(app):
            yield
    finally:
        if housekeeping is not None:
            # Before the services it may still be starting are stopped.
            housekeeping.cancel()
            try:
                await housekeeping
            except BaseException:  # noqa: BLE001 - each step reported its own problem
                pass
        try:
            from ..tailscale import service as tailscale_service
            await tailscale_service.stop()
        except Exception:
            pass
        try:
            # Turns cancelled from here on were interrupted, not stopped.
            from ..sessions.resume import shutting_down
            shutting_down()
        except Exception:
            pass
        cleanup_errors = []
        try:
            from ..devices.service import service as device_sync
            await device_sync().stop()
        except BaseException as exc:
            cleanup_errors.append(exc)
        try:
            from ..channels.service import stop_channels
            await stop_channels()
        except BaseException as exc:
            cleanup_errors.append(exc)
        try:
            from ..agent_email.service import stop_email
            await stop_email()
        except BaseException as exc:
            cleanup_errors.append(exc)
        try:
            # Check sys.modules so shutdown never triggers a lazy import of the
            # MCP SDK when MCP was unused in this process.
            mcp_client_mod = sys.modules.get('cognitrix.mcp.client')
            mcp_client = getattr(mcp_client_mod, '_dynamic_client', None) if mcp_client_mod is not None else None
            if mcp_client is not None:
                from asyncio import wait_for
                try:
                    await wait_for(mcp_client.disconnect_all(), timeout=_MCP_SHUTDOWN_TIMEOUT)
                except TimeoutError:
                    import logging
                    logging.getLogger('cognitrix.log').warning(
                        'Timed out waiting for MCP connections to close during shutdown'
                    )
        except BaseException as exc:
            cleanup_errors.append(exc)
        try:
            responses_mod = sys.modules.get('cognitrix.providers.openai_responses')
            if responses_mod is not None:
                await responses_mod.close_default_pool()
        except BaseException as exc:
            cleanup_errors.append(exc)
        try:
            hp = sys.modules.get('cognitrix.providers.harness_pool')
            if hp is not None and getattr(hp, 'pool', None) is not None:
                await hp.pool.ashutdown_all(include_active=True)
        except Exception:
            import logging
            logging.getLogger('cognitrix.log').warning(
                'Failed to shut down warm harness pool during shutdown',
                exc_info=True,
            )
        tasks = tuple(task for task in (
            scheduler, recovery, app_sleeper, knowledge_refresher, chat_resumer, held_sender, worker_rest, memory_warmup
        ) if task is not None)
        for task in tasks:
            task.cancel()
        for task in tasks:
            try:
                await task
            except asyncio.CancelledError:
                pass
            except BaseException as exc:
                cleanup_errors.append(exc)
        try:
            if maintenance_started:
                await stop_attachment_maintenance()
        except BaseException as exc:
            cleanup_errors.append(exc)
        try:
            # The warm-up and memory threads end with the app (a test or an
            # embedding app may start it again in the same process).
            from ..common import quiet, warmup
            quiet.stop()
            warmup.stop()
        except BaseException as exc:
            cleanup_errors.append(exc)
        if cleanup_errors:
            raise cleanup_errors[0]


app = FastAPI(lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"]
)


# What a page served by this engine may load and run. Everything the app needs
# ships with it, so scripts come only from the engine itself, and external
# images are blocked by default (optional trusted https://host origins may be
# added via COGNITRIX_IMAGE_ALLOWLIST). Settings > Advanced > Content security
# policy: off drops the header, any other value replaces it. Desktop windows
# (COGNITRIX_DESKTOP=1) receive _DESKTOP_CSP so the privileged Tauri webview
# stays protected while allowing local engine loopback and Tauri IPC.
_DEFAULT_CSP = (
    "default-src 'self'; "
    "script-src 'self' 'wasm-unsafe-eval'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data: blob:; "
    "media-src 'self' data: blob:; "
    "font-src 'self' data:; "
    "connect-src 'self' ws: wss:; "
    "worker-src 'self' blob:; "
    "object-src 'none'; "
    "base-uri 'self'; "
    "form-action 'self'; "
    "frame-ancestors 'none'"
)

_DESKTOP_CSP = (
    "default-src 'self'; "
    "script-src 'self' 'wasm-unsafe-eval'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data: blob:; "
    "media-src 'self' data: blob:; "
    "font-src 'self' data:; "
    "connect-src 'self' http://127.0.0.1:* ws://127.0.0.1:* ws: wss: ipc: http://ipc.localhost https://ipc.localhost; "
    "worker-src 'self' blob:; "
    "object-src 'none'; "
    "base-uri 'self'; "
    "form-action 'self'; "
    "frame-ancestors 'none'"
)

_WORKER_CSP = (
    "default-src 'none'; "
    "script-src 'self' 'wasm-unsafe-eval'; "
    "connect-src 'none'"
)

_WORKER_ASSET_RE = re.compile(
    r'^/assets/(?:[^/]+/)*(?:[^/]*quickjsUiWorker[^/]*|[^/]*\.worker[^/]*)\.m?js$',
    re.IGNORECASE,
)


def _is_worker_asset_path(path: str) -> bool:
    return bool(_WORKER_ASSET_RE.match(path or ''))

_IMAGE_HOST_LABEL_RE = re.compile(r'^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$', re.IGNORECASE)


def _parse_image_allowlist(raw: str) -> list[str]:
    """Validate comma-separated ``https://host[:port]`` origins for ``img-src``.

    Any entry containing whitespace, newlines, control characters, semicolons,
    wildcards, credentials, paths, queries, fragments, or a non-https scheme is
    silently rejected so user/env input can never inject CSP directives.
    """
    if not raw:
        return []
    origins: list[str] = []
    for part in raw.split(','):
        item = part.strip(' \t')
        if not item:
            continue
        if any(c.isspace() or ord(c) < 0x20 or ord(c) == 0x7F for c in item):
            continue
        if any(ch in item for ch in (';', '*', "'", '"', '\\', '@', '?', '#')):
            continue
        try:
            parsed = urlsplit(item)
            port = parsed.port
        except ValueError:
            continue
        if parsed.scheme != 'https':
            continue
        if parsed.username is not None or parsed.password is not None:
            continue
        if parsed.path or parsed.query or parsed.fragment:
            continue
        host = (parsed.hostname or '').lower()
        if not host or len(host) > 253:
            continue
        labels = host.split('.')
        if not all(_IMAGE_HOST_LABEL_RE.match(label) for label in labels):
            continue
        if port is not None and not (1 <= port <= 65535):
            continue
        expected_netloc = f'{host}:{port}' if port is not None else host
        if parsed.netloc.lower() != expected_netloc:
            continue
        origins.append(f'https://{expected_netloc}')
    return list(dict.fromkeys(origins))


def _raw_image_allowlist() -> str:
    configured = app_setting('COGNITRIX_IMAGE_ALLOWLIST', '')
    if configured.strip():
        return configured
    return os.environ.get('COGNITRIX_IMAGE_ALLOWLIST', '')


def _apply_image_allowlist(policy: str) -> str:
    origins = _parse_image_allowlist(_raw_image_allowlist())
    if not origins:
        return policy
    extra = ' '.join(origins)
    return policy.replace("img-src 'self' data: blob:;", f"img-src 'self' data: blob: {extra};", 1)


def _content_security_policy(through_tailscale: bool = False) -> str:
    configured = app_setting('COGNITRIX_CSP', '').strip()
    if configured.lower() in ('off', '0', 'false', 'none'):
        return ''
    if configured:
        return configured
    base = (
        _DESKTOP_CSP
        if os.environ.get('COGNITRIX_DESKTOP') == '1' and not through_tailscale
        else _DEFAULT_CSP
    )
    return _apply_image_allowlist(base)


class SecurityHeaders:
    """Plain ASGI middleware (not BaseHTTPMiddleware, which gets in the way of
    the streaming endpoints)."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope['type'] != 'http':
            return await self.app(scope, receive, send)
        path = scope.get('path', '')
        # The interactive API docs load their own scripts from a CDN.
        docs_page = path in ('/docs', '/redoc', '/docs/oauth2-redirect')
        worker_asset = _is_worker_asset_path(path)

        async def send_with_headers(message):
            if message['type'] == 'http.response.start':
                headers = list(message.get('headers') or [])
                present = {name.lower() for name, _ in headers}
                extra = [(b'x-content-type-options', b'nosniff'), (b'referrer-policy', b'same-origin')]
                content_type = next((value for name, value in headers if name.lower() == b'content-type'), b'')
                status = int(message.get('status', 200))
                if worker_asset and status < 400 and not content_type.startswith(b'text/html'):
                    extra.append((b'content-security-policy', _WORKER_CSP.encode('latin-1', 'ignore')))
                else:
                    policy = _content_security_policy(scope.get('cognitrix.door') in ('tailnet', 'public'))
                    if policy and not docs_page and content_type.startswith(b'text/html'):
                        extra.append((b'content-security-policy', policy.encode('latin-1', 'ignore')))
                headers.extend(item for item in extra if item[0] not in present)
                message = {**message, 'headers': headers}
            await send(message)

        await self.app(scope, receive, send_with_headers)


app.add_middleware(SecurityHeaders)

# Outside the headers above, inside the door check below (it tells apart a
# browser on this computer from one reaching the app from elsewhere).
from .delivery import FastDelivery  # noqa: E402

app.add_middleware(FastDelivery)


class ClientTimezone:
    """Remember the browser's timezone (X-Timezone) for this request, so the
    date agents are told is the person's date, not the server's."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope['type'] != 'http':
            return await self.app(scope, receive, send)
        from ..common.clock import clean_timezone, client_timezone

        raw = next((value for name, value in scope.get('headers') or [] if name == b'x-timezone'), b'')
        name = clean_timezone(raw.decode('latin-1', 'ignore')) if raw else ''
        if not name:
            return await self.app(scope, receive, send)
        token = client_timezone.set(name)
        try:
            await self.app(scope, receive, send)
        finally:
            client_timezone.reset(token)


app.add_middleware(ClientTimezone)


class RelayAddress:
    """Say where this (web) process listens, on its first direct request, so a task
    worker can reach it (cognitrix/computer/paired/relay.py) before any PC has connected."""

    def __init__(self, app):
        self.app = app
        self.noted: int | None = None

    async def __call__(self, scope, receive, send):
        if scope['type'] == 'http' and self.noted is None:
            try:
                from ..tailscale.doors import DIRECT, SCOPE_KEY

                server = scope.get('server') or ()
                if (scope.get(SCOPE_KEY) or DIRECT) == DIRECT and len(server) > 1 and server[1]:
                    from ..computer.paired.relay import remember_address

                    remember_address(int(server[1]))
                    self.noted = int(server[1])
            except Exception:  # noqa: BLE001 - only a convenience for workers
                pass
        return await self.app(scope, receive, send)


app.add_middleware(RelayAddress)

# Outermost: Tailscale's "who is this" headers only count on a request that
# came through the tailnet door (cognitrix/tailscale/doors.py).
from ..tailscale.doors import DoorGuard  # noqa: E402

app.add_middleware(DoorGuard)



# Before the API routes: routes are tried in order, and the first look through
# the API's is when FastAPI works them all out (see routes/base.py). The app
# asks /health to learn that the engine is up, which shouldn't wait for that.
@app.get('/health')
async def healthcheck():
    return await task_runtime_health()


app.include_router(api_router, prefix=API_PREFIX)
# Apps agents built, served at /a/<slug>/~<token>/ (before the SPA catch-all).
from .routes.hosted_apps import app_proxy  # noqa: E402

app.include_router(app_proxy)
# A public agent link's chat page and website widget, at /chat/<token>.
from .routes.public_agents import public_chat_pages  # noqa: E402

app.include_router(public_chat_pages)
# OpenAI-compatible shim at the app root (/v1). MUST be registered before the
# SPA catch-all below, or GET /v1/models would be served index.html with 200.
app.include_router(openai_api)
# Static mounts are optional so the API also runs without a built frontend
# (API-only deploys, tests, a fresh clone before `npm run build`). Skipped when
# COGNITRIX_FRONTEND_DEV_URL targets a live Vite dev server so stale dist
# assets never shadow dev assets.
if FRONTEND_DEV_URL is None:
    for _route, _subdir, _html in (
        ('/css', 'css', True),
        ('/assets', 'assets', True),
        ('/webfonts', 'webfonts', True),
        ('/fonts', 'fonts', False),
    ):
        if (FRONTEND_BUILD_DIR / _subdir).is_dir():
            app.mount(_route, StaticFiles(directory=FRONTEND_BUILD_DIR / _subdir, html=_html), name=_subdir)


def _top_level_build_files() -> dict[str, str]:
    """Request path -> file, for files directly in the build folder and its
    icons folder. Pages (.html) are left to the SPA fallback."""
    files: dict[str, str] = {}
    for prefix, folder in (('', FRONTEND_BUILD_DIR), ('icons/', FRONTEND_BUILD_DIR / 'icons')):
        if not folder.is_dir():
            continue
        for entry in folder.iterdir():
            if entry.is_file() and entry.suffix != '.html':
                files[prefix + entry.name] = str(entry)
    return files


def _static_file_options(path: str) -> dict:
    """Headers for a top-level build file. The web app manifest gets its own
    type (Python doesn't know .webmanifest), and the service worker and the
    manifest are always checked with the server, so an installed app picks
    up a new version on its next start instead of a day later."""
    options: dict = {}
    if path.endswith('.webmanifest'):
        options['media_type'] = 'application/manifest+json'
    if path in ('sw.js', 'manifest.webmanifest'):
        options['headers'] = {'Cache-Control': 'no-cache'}
    return options


@app.post('/share-target')
async def share_target(request: Request):
    """Share to Cognitrix when the service worker isn't running yet: the
    shared text opens in a new chat (files need the service worker, which
    handles this address itself once it is installed; see frontend/public/sw.js)."""
    from urllib.parse import quote

    from fastapi.responses import RedirectResponse

    try:
        form = await request.form()
    except Exception:
        form = {}
    parts: list[str] = []
    for name in ('title', 'text', 'url'):
        value = form.get(name)
        if isinstance(value, str) and value.strip() and value.strip() not in parts:
            parts.append(value.strip()[:4000])
    return RedirectResponse('/home?new=1&shared_text=' + quote('\n'.join(parts)[:6000]), status_code=303)


# SPA fallback — MUST be registered last so real routes (api, /health, the
# static mounts) aren't shadowed by this catch-all.
@app.get("/{path:path}")
async def index(request: Request, path: str):
    # Unknown API paths are real 404s, not the SPA's index.html with a 200.
    # Preserve 405 Method Not Allowed when a registered API route matched the
    # path for another HTTP method (e.g. POST-only endpoints shadowed by this
    # GET catch-all).
    if path == 'api' or path.startswith(('api/', 'v1/')) or path == 'v1':
        scope = dict(request.scope)
        partial_matched = False
        allowed: list[str] = []
        for route in request.app.routes:
            if getattr(route, 'endpoint', None) is index:
                continue
            match, _ = route.matches(scope)
            if match == Match.PARTIAL:
                partial_matched = True
                for method in getattr(route, 'methods', None) or ():
                    if method not in allowed:
                        allowed.append(method)
        if partial_matched:
            headers = {'Allow': ', '.join(sorted(allowed))} if allowed else None
            raise HTTPException(
                status_code=405,
                detail='Method Not Allowed',
                headers=headers,
            )
        raise HTTPException(status_code=404, detail='Not Found')
    # Live Vite dev server switch (takes precedence over static dist assets).
    dev_url = frontend_dev_url()
    if dev_url is not None:
        target = build_frontend_dev_redirect_url(dev_url, path, request.url.query)
        if target is None:
            raise HTTPException(status_code=400, detail='Invalid path')
        return RedirectResponse(target, status_code=307, headers={'Cache-Control': 'no-store'})
    # Files at the top of the build (icons, the web app manifest, theme.js).
    # Looked up among the files that are really there, so the requested path
    # never becomes part of a file path.
    static_file = _top_level_build_files().get(path)
    if static_file is not None:
        return FileResponse(static_file, **_static_file_options(path))
    index_file = FRONTEND_BUILD_DIR / 'index.html'
    if not index_file.is_file():
        raise HTTPException(status_code=404, detail='Frontend is not built (run `pnpm run build` in frontend/)')
    async with aiofiles.open(index_file, encoding='utf-8') as file:
        content = await file.read()

    return HTMLResponse(content)
