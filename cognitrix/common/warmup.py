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

# Loaded ahead of time only on an install that used them recently (see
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
ALSO_BY_NAME = (
    'PIL.ImageOps',
    'mcp.client.subscriptions',
    'mcp.shared._httpx_utils',
    'mcp.shared.exceptions',
    'regex',
    'spake2',
    'spake2.spake2',
)

_USED_FILE = 'warmup.json'
# How often the list of libraries in use is checked for something new.
REMEMBER_EVERY_SECONDS = 120.0
# A library loaded ahead of time stays on the list this long after it was last
# seen in use. Use is seen when a ``lazy_module`` stand-in for it is first
# used, or when it is imported without having been loaded ahead of time; code
# that imports one directly (``import anthropic``) can't be seen using it once
# it is loaded, so such a library is dropped after this long and comes back
# the next time it is used.
KEEP_UNUSED_SECONDS = 14 * 24 * 3600.0
# A library still in use has its time on the list written again at most this often.
REFRESH_SECONDS = 24 * 3600.0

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
_stop = threading.Event()
_thread: threading.Thread | None = None
_lock = threading.Lock()
# Whether this run notes the libraries in use (start's ``remember``).
_remembering = False
# The optional libraries this run imported ahead of time. Being in
# ``sys.modules`` says nothing about their use; see ``_in_use``.
_preloaded: set[str] = set()


def _resolve_routes(app: Any) -> None:
    """Have FastAPI work out every route now, not during the first requests."""
    from fastapi.routing import iter_route_contexts

    for _ in iter_route_contexts(app.router.routes):
        pass


def _used_path():
    from cognitrix.config import settings

    return settings.workdir / _USED_FILE


def _saved() -> dict[str, float]:
    """Optional library -> when it was last seen in use, as saved."""
    try:
        saved = json.loads(_used_path().read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}
    if isinstance(saved, list):
        # The first form of the file: a plain list, written while they were in use.
        try:
            written = _used_path().stat().st_mtime
        except OSError:
            written = time.time()
        return {name: written for name in OPTIONAL if name in saved}
    if not isinstance(saved, dict):
        return {}
    return {name: float(saved[name]) for name in OPTIONAL
            if isinstance(saved.get(name), int | float) and not isinstance(saved.get(name), bool)}


def used_last_time(now: float | None = None) -> tuple[str, ...]:
    """The optional libraries this install has used recently (see ``KEEP_UNUSED_SECONDS``)."""
    now = time.time() if now is None else now
    saved = _saved()
    return tuple(name for name in OPTIONAL if name in saved and now - saved[name] < KEEP_UNUSED_SECONDS)


def _in_use() -> set[str]:
    """The optional libraries seen in use in this run."""
    from cognitrix.common.lazy import used_names

    used = set(used_names())
    # Imported, and not by the warm-up: something needed it.
    used.update(name for name in OPTIONAL if sys.modules.get(name) is not None and name not in _preloaded)
    return {name for name in OPTIONAL if name in used}


def _remember(now: float | None = None) -> None:
    """Write down which optional libraries were used, and drop those not used for a while."""
    now = time.time() if now is None else now
    saved = _saved()
    kept = {name: when for name, when in saved.items() if now - when < KEEP_UNUSED_SECONDS}
    used = _in_use()
    for name in used:
        if now - kept.get(name, float('-inf')) >= REFRESH_SECONDS:
            kept[name] = now
    if kept == saved:
        return
    try:
        path = _used_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({name: kept[name] for name in OPTIONAL if name in kept}), encoding='utf-8')
    except OSError:
        logger.debug('Could not save the list of libraries in use', exc_info=True)


def _run(app: Any, libraries: tuple[str, ...], remember: bool, stop: threading.Event | None = None) -> None:
    stop = _stop if stop is None else stop
    try:
        if app is not None:
            # FastAPI (0.162) works out an included router's routes under a
            # lock of its own, so this thread and a request doing it at the
            # same time get the same routes.
            try:
                _resolve_routes(app)
            except Exception:  # noqa: BLE001 - FastAPI does it on the first request instead
                logger.debug('Could not work out the routes ahead of time', exc_info=True)
        if libraries and stop.wait(LIBRARIES_AFTER_SECONDS):
            return
        # Already imported by something else: that was a use, not ours. What
        # appears while these load (one pulls in another) is ours.
        before = {name for name in OPTIONAL if sys.modules.get(name) is not None}
        try:
            for name in libraries:
                if stop.wait(PAUSE_SECONDS):
                    return
                try:
                    importlib.import_module(name)
                except Exception:  # noqa: BLE001 - imported (and reported) when first used
                    logger.debug('Could not import %s ahead of time', name, exc_info=True)
        finally:
            _preloaded.update(name for name in OPTIONAL
                              if sys.modules.get(name) is not None and name not in before)
    finally:
        _done.set()
    while remember and not stop.wait(REMEMBER_EVERY_SECONDS):
        _remember()


def start(app: Any = None, libraries: tuple[str, ...] | None = None, remember: bool = True) -> threading.Thread | None:
    """Begin warming up in a background thread. Does nothing the second time.

    ``libraries`` defaults to the ones always needed plus those this install
    used last time. With ``remember`` the thread stays to note which optional
    libraries get used, for the next start.
    """
    global _started, _stop, _thread, _remembering
    with _lock:
        if _started:
            return None
        _started = True
        _remembering = remember
        if libraries is None:
            libraries = (*ALWAYS, *used_last_time())
        # A new event for each start: a thread from an earlier start that is
        # still winding down can't be woken back up by this one.
        _stop = threading.Event()
        _done.clear()
        thread = threading.Thread(target=_run, args=(app, libraries, remember, _stop), name='warm-up', daemon=True)
        _thread = thread
    thread.start()
    return thread


def stop(timeout: float = 5.0) -> None:
    """Stop the warm-up (when the app shuts down) and note the libraries used.

    The libraries are noted here too, so a run shorter than
    ``REMEMBER_EVERY_SECONDS`` is remembered. A later start() begins afresh.
    """
    global _started, _thread, _remembering
    with _lock:
        thread, _thread = _thread, None
        remember, _remembering = _remembering, False
        was_started, _started = _started, False
        _stop.set()
    if thread is not None and thread is not threading.current_thread():
        thread.join(timeout)
    if was_started and remember:
        _remember()
    # Waiters (quiet.py) aren't held up by a warm-up that is no longer running.
    _done.set()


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
