"""Web pages and searches one swarm has already done, kept for its workers.

Workers on one job often fetch the same pages and run the same searches.
During a worker's turn ``current`` names its swarm's folder; WebFetch and the
search tools look there first and save what they got. Only public pages and
searches are kept (WebFetch refuses private addresses and sends no sign-in),
never Http Request, connected apps or files. The copies go with the swarm's
folder.
"""
from __future__ import annotations

import contextvars
import hashlib
import json
import logging
import time
from pathlib import Path

logger = logging.getLogger('cognitrix.log')

current: contextvars.ContextVar[str] = contextvars.ContextVar('cognitrix_swarm_fetch_cache', default='')
"""The swarm folder of the worker turn running now ('' outside a swarm)."""

MAX_TEXT = 400_000
MAX_AGE = 6 * 60 * 60


def _folder() -> Path | None:
    root = current.get()
    return Path(root) / '.fetched' if root else None


def _path(kind: str, key: str) -> Path | None:
    folder = _folder()
    if folder is None:
        return None
    digest = hashlib.sha256(f'{kind}\n{key}'.encode()).hexdigest()[:32]
    return folder / f'{kind}-{digest}.json'


def get(kind: str, key: str) -> str | None:
    """The saved text, or None (outside a swarm, not fetched yet, or too old)."""
    path = _path(kind, key)
    if path is None or not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None
    if time.time() - float(data.get('at') or 0) > MAX_AGE:
        return None
    text = data.get('text')
    return text if isinstance(text, str) else None


def put(kind: str, key: str, text: str, *, title: str = '') -> None:
    path = _path(kind, key)
    if path is None or not text or len(text) > MAX_TEXT:
        return  # never a cut copy: a page's kept JSON must stay whole
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({'at': time.time(), 'key': key, 'kind': kind, 'title': title[:120],
                                    'text': text}), encoding='utf-8')
    except OSError:
        logger.debug('Could not keep a fetched page for the swarm', exc_info=True)


def seen(folder: str, limit: int = 15) -> list[str]:
    """Pages and searches the swarm already has, newest first, one line each."""
    root = Path(folder) / '.fetched' if folder else None
    if root is None or not root.is_dir():
        return []
    rows = []
    try:
        for path in root.glob('*.json'):
            try:
                data = json.loads(path.read_text(encoding='utf-8'))
            except (OSError, ValueError):
                continue
            label = 'page' if data.get('kind') == 'page' else 'search'
            rows.append((float(data.get('at') or 0), f'- {label}: {data.get("key")}'
                         + (f' ({data["title"]})' if data.get('title') else '')))
    except OSError:
        return []
    return [line for _at, line in sorted(rows, reverse=True)[:limit]]
