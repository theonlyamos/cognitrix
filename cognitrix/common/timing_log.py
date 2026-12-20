"""Latency records, one JSON object per line, in ~/.cognitrix/logs/timing.jsonl.

Kinds: ``model_call`` (providers/base.py StreamTimer), ``computer_action``
(computer/timing.py), ``prompt_lookups`` (memory/hybrid_context.py) and
``turn`` (sessions/base.py). scripts/timing_report.py summarises them.

The engine's root logger stops at WARNING, so this logger has its own file
handler and does not propagate. Only timings, ids and token counts go in,
never prompt or message text. Nothing here may raise into a model or tool call.
"""
from __future__ import annotations

import json
import contextlib
import logging
import os
import sys
import threading
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

LOGGER_NAME = 'cognitrix.timing'
FILE_NAME = 'timing.jsonl'
MAX_BYTES = 10 * 1024 * 1024
BACKUP_COUNT = 5

_lock = threading.Lock()
_logger: logging.Logger | None = None


def folder() -> Path:
    return Path.home() / '.cognitrix' / 'logs'


@contextlib.contextmanager
def _cross_process_lock(path: str):
    try:
        import fcntl
    except ImportError:  # Windows: no flock; one writer there in practice
        yield
        return
    with open(path, 'a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def _identity(stat: os.stat_result) -> tuple[int, int]:
    return stat.st_dev, stat.st_ino


class _QuietHandler(RotatingFileHandler):
    """Rotation shared by every process writing the file (engine, task worker).

    A plain RotatingFileHandler keeps writing through its open descriptor after
    another process renames the file, into a backup that a later rotation
    deletes. So each write first follows the path to the current file, and a
    rotation happens under a file lock and only if no other process already
    rotated the file this handler had open.
    """

    def _follow_path(self) -> None:
        if self.stream is None:
            return
        try:
            moved = _identity(os.stat(self.baseFilename)) != _identity(os.fstat(self.stream.fileno()))
        except OSError:
            moved = True
        if moved:
            self.stream.close()
            self.stream = None

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self._follow_path()
        except Exception:
            pass
        super().emit(record)

    def doRollover(self) -> None:
        mine = None
        if self.stream is not None:
            with contextlib.suppress(OSError):
                mine = _identity(os.fstat(self.stream.fileno()))
            self.stream.close()
            self.stream = None
        with _cross_process_lock(self.baseFilename + '.lock'):
            try:
                current = _identity(os.stat(self.baseFilename))
            except OSError:
                return
            if mine is None or current == mine:
                super().doRollover()

    # The default prints a traceback to stderr on every failed write (full
    # disk, removed folder), which would flood the journal.
    def handleError(self, record: logging.LogRecord) -> None:
        pass


def _setup() -> logging.Logger:
    global _logger
    with _lock:
        if _logger is not None:
            return _logger
        log = logging.getLogger(LOGGER_NAME)
        log.setLevel(logging.INFO)
        log.propagate = False
        try:
            target = folder()
            target.mkdir(parents=True, exist_ok=True)
            handler = _QuietHandler(
                target / FILE_NAME, maxBytes=MAX_BYTES, backupCount=BACKUP_COUNT, encoding='utf-8', delay=True)
            handler.setFormatter(logging.Formatter('%(message)s'))
            log.handlers = [handler]
        except Exception:
            log.handlers = [logging.NullHandler()]
        _logger = log
        return log


def reset() -> None:
    """Close the file and set up again on the next record (tests, a moved folder)."""
    global _logger
    with _lock:
        log, _logger = _logger, None
        if log is not None:
            for handler in log.handlers:
                try:
                    handler.close()
                except Exception:
                    pass
            log.handlers = []


def _ids() -> tuple[str | None, str | None]:
    session = agent = None
    try:
        from cognitrix.tools.utils import current_execution_context

        ctx = current_execution_context()
        session, agent = ctx.session_id, ctx.agent_id
    except Exception:
        pass
    if not (session and agent):
        # Model calls run outside any tool's context; the turn's live session
        # knows the chat. Only read when sessions is loaded, so this never imports it.
        mod = sys.modules.get('cognitrix.sessions.base')
        live = getattr(mod, 'live_session', None)
        current = live.get() if live is not None else None
        if current is not None:
            session = session or getattr(current, 'id', None)
            agent = agent or getattr(current, 'agent_id', None)
    return (str(session) if session else None), (str(agent) if agent else None)


def emit(kind: str, *, session: Any = None, agent: Any = None, **fields: Any) -> None:
    try:
        log = _logger or _setup()
        if session is None or agent is None:
            found_session, found_agent = _ids()
            session = session if session is not None else found_session
            agent = agent if agent is not None else found_agent
        record = {
            'ts': datetime.now(timezone.utc).isoformat(timespec='milliseconds'),
            'kind': kind,
            'session': str(session) if session is not None else None,
            'agent': str(agent) if agent is not None else None,
            **fields,
        }
        log.info(json.dumps(record, default=str, separators=(',', ':')))
    except Exception:
        pass
