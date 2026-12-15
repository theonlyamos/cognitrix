"""Finishes, right after the engine starts answering, what start no longer waits for.

Starting used to import every library the app might use and work out all of
its API routes before the first request could be answered. Those now happen
on first use (``cognitrix.common.lazy``), and this does them in a background
thread as soon as the server is up, so by the time someone sends a message
nothing is left to load. Each step is independent and a failure only means
that step happens later, when it is first needed.
"""
from __future__ import annotations

import importlib
import json
import logging
import sys
import threading
import time
from typing import Any

logger = logging.getLogger('cognitrix.log')

# Always loaded: nearly every model call goes through the OpenAI SDK.
ALWAYS = ('openai',)

# Loaded ahead of time only on an install that used them last time (see
# ``_remember``): each takes between a few hundredths of a second and two
# seconds to import and some memory, and plenty of people never need them
# (Anthropic's SDK without an Anthropic agent, the MCP SDK without a
# connected server, Chroma without saved memories or knowledge).
OPTIONAL = (
    'anthropic',
    'chromadb',
    'mcp',
    'mcp.client.sse',
    'mcp.client.stdio',
    'mcp.client.streamable_http',
    'httpx2',
    'PIL.Image',
    'bs4',
    'pymupdf',
    'yaml',
)

# Loaded by name on first use as well, but too small to be worth doing ahead.
ALSO_BY_NAME = ('PIL.ImageOps', 'mcp.shared._httpx_utils', 'regex', 'spake2', 'spake2.spake2')

_USED_FILE = 'warmup.json'
# How often the list of libraries in use is checked for something new.
REMEMBER_EVERY_SECONDS = 120.0

# A short rest between steps, so requests arriving meanwhile are answered
# promptly: imports hold Python's interpreter lock while they run.
PAUSE_SECONDS = 0.02

# The libraries wait this long after the routes are worked out. The app's
# window opens its first page the moment the engine answers, and that page's
# requests shouldn't share the processor with imports nothing needs until
# someone sends a message.
LIBRARIES_AFTER_SECONDS = 2.5

_started = False
_done = threading.Event()


def _resolve_routes(app: Any) -> None:
    """Have FastAPI work out every route now, not during the first requests."""
    from fastapi.routing import iter_route_contexts

    for _ in iter_route_contexts(app.router.routes):
        pass


def _used_path():
    from cognitrix.config import settings

    return settings.workdir / _USED_FILE


def used_last_time() -> tuple[str, ...]:
    """The optional libraries this install had loaded when it last ran."""
    try:
        names = json.loads(_used_path().read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return ()
    if not isinstance(names, list):
        return ()
    return tuple(name for name in OPTIONAL if name in names)


def _remember() -> None:
    """Write down which optional libraries are loaded, when that changed."""
    loaded = [name for name in OPTIONAL if name in sys.modules]
    if tuple(loaded) == used_last_time():
        return
    try:
        path = _used_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(loaded), encoding='utf-8')
    except OSError:
        logger.debug('Could not save the list of libraries in use', exc_info=True)


def _run(app: Any, libraries: tuple[str, ...], remember: bool) -> None:
    try:
        if app is not None:
            try:
                _resolve_routes(app)
            except Exception:  # noqa: BLE001 - FastAPI does it on the first request instead
                logger.debug('Could not work out the routes ahead of time', exc_info=True)
        if libraries:
            time.sleep(LIBRARIES_AFTER_SECONDS)
        for name in libraries:
            time.sleep(PAUSE_SECONDS)
            try:
                importlib.import_module(name)
            except Exception:  # noqa: BLE001 - imported (and reported) when first used
                logger.debug('Could not import %s ahead of time', name, exc_info=True)
    finally:
        _done.set()
    while remember:
        time.sleep(REMEMBER_EVERY_SECONDS)
        _remember()


def start(app: Any = None, libraries: tuple[str, ...] | None = None, remember: bool = True) -> threading.Thread | None:
    """Begin warming up in a background thread. Does nothing the second time.

    ``libraries`` defaults to the ones always needed plus those this install
    used last time. With ``remember`` the thread stays to note which optional
    libraries get used, for the next start.
    """
    global _started
    if _started:
        return None
    _started = True
    if libraries is None:
        libraries = (*ALWAYS, *used_last_time())
    thread = threading.Thread(target=_run, args=(app, libraries, remember), name='warm-up', daemon=True)
    thread.start()
    return thread


def done_event() -> threading.Event:
    """Set once the routes are worked out and the libraries are loaded (or that was given up on)."""
    return _done


def missing_libraries() -> list[str]:
    """The libraries loaded by name that this build of the engine lacks.

    A packaged engine (PyInstaller) holds only the modules its build found, and
    it cannot find one that is named in text. The desktop build runs this
    (``cognitrix-engine libraries``), so a library left out fails the build
    and not somebody's first message.
    """
    missing = []
    for name in (*ALWAYS, *OPTIONAL, *ALSO_BY_NAME):
        try:
            importlib.import_module(name)
        except Exception as error:  # noqa: BLE001 - any failure means it can't be used
            missing.append(f'{name}: {type(error).__name__}: {error}')
    return missing


def finished() -> bool:
    return _done.is_set()
