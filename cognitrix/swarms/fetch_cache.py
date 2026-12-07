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


INDEX = 'index.jsonl'
# Only the end of the index is read: enough lines for the newest entries.
INDEX_TAIL_BYTES = 64_000


def put(kind: str, key: str, text: str, *, title: str = '') -> None:
    path = _path(kind, key)
    if path is None or not text or len(text) > MAX_TEXT:
        return  # never a cut copy: a page's kept JSON must stay whole
    now = time.time()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({'at': now, 'key': key, 'kind': kind, 'title': title[:120],
                                    'text': text}), encoding='utf-8')
        # A one-line note of what was kept, so ``seen`` never opens the pages.
        with open(path.parent / INDEX, 'a', encoding='utf-8') as index:
            index.write(json.dumps({'at': now, 'key': key[:300], 'kind': kind, 'title': title[:120]}) + '\n')
    except OSError:
        logger.debug('Could not keep a fetched page for the swarm', exc_info=True)


def seen(folder: str, limit: int = 15) -> list[str]:
    """Pages and searches the swarm already has and still serves, newest
    first, one line each. Reads only the end of a small index file (blocking:
    call it off the event loop)."""
    index = Path(folder) / '.fetched' / INDEX if folder else None
    if index is None or not index.is_file():
        return []
    try:
        with open(index, 'rb') as handle:
            handle.seek(0, 2)
            size = handle.tell()
            handle.seek(max(0, size - INDEX_TAIL_BYTES))
            raw = handle.read().decode('utf-8', errors='replace')
    except OSError:
        return []
    lines = raw.splitlines()
    if size > INDEX_TAIL_BYTES and lines:
        lines = lines[1:]  # the first line may be cut
    now = time.time()
    rows: list[str] = []
    done: set[tuple[str, str]] = set()
    for line in reversed(lines):
        try:
            data = json.loads(line)
        except ValueError:
            continue
        what = (str(data.get('kind')), str(data.get('key')))
        if what in done or now - float(data.get('at') or 0) > MAX_AGE:
            continue
        done.add(what)
        label = 'page' if data.get('kind') == 'page' else 'search'
        rows.append(f'- {label}: {data.get("key")}' + (f' ({data["title"]})' if data.get('title') else ''))
        if len(rows) >= limit:
            break
    return rows
