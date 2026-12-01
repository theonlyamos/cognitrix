"""Pictures of pages sent from a linked browser.

The extension sends a small picture of the tab with a page. It is kept on the
server for the person who sent it and shown on the page's card in their chat
(``GET /browser/shots/{id}``). The agent is not shown the picture; it reads
the page's text.
"""
from __future__ import annotations

import base64
import binascii
import logging
import re
import secrets
from pathlib import Path

logger = logging.getLogger('cognitrix.browser')

MAX_SHOT_BYTES = 400_000
KEEP_PER_PERSON = 400
_KINDS = {'jpg': 'image/jpeg', 'png': 'image/png', 'webp': 'image/webp'}
_ID = re.compile(r'^[0-9a-f]{24}$')


def _root() -> Path:
    from cognitrix.config import settings
    return Path(settings.workdir) / 'browser-shots'


def _folder(user_id: str) -> Path:
    safe = re.sub(r'[^A-Za-z0-9_-]', '_', str(user_id))[:80] or '_'
    return _root() / safe


def _kind(data: bytes) -> str:
    if data[:3] == b'\xff\xd8\xff':
        return 'jpg'
    if data[:8] == b'\x89PNG\r\n\x1a\n':
        return 'png'
    if data[:4] == b'RIFF' and data[8:12] == b'WEBP':
        return 'webp'
    return ''


def save(user_id: str, data_url: str) -> str:
    """Keep a picture sent as a data URL. Returns its id, or '' when there is
    none or it isn't a small JPEG, PNG or WebP. Never raises: a page without
    its picture is still a page."""
    text = str(data_url or '')
    if not user_id or not text.startswith('data:image/') or ';base64,' not in text[:40]:
        return ''
    try:
        data = base64.b64decode(text.split(';base64,', 1)[1], validate=True)
    except (binascii.Error, ValueError):
        return ''
    kind = _kind(data)
    if not kind or len(data) > MAX_SHOT_BYTES:
        return ''
    try:
        folder = _folder(user_id)
        folder.mkdir(parents=True, exist_ok=True)
        shot_id = secrets.token_hex(12)
        (folder / f'{shot_id}.{kind}').write_bytes(data)
        _prune(folder)
        return shot_id
    except OSError:
        logger.info('Could not keep a page picture', exc_info=True)
        return ''


def _prune(folder: Path) -> None:
    files = sorted((p for p in folder.iterdir() if p.is_file()), key=lambda p: p.stat().st_mtime)
    for old in files[:-KEEP_PER_PERSON]:
        try:
            old.unlink()
        except OSError:
            pass


def find(user_id: str, shot_id: str) -> tuple[Path, str] | None:
    """(file, media type) of one of this person's pictures, or None.

    Only this person's folder is looked in, and the file is picked from what
    is in it by name; no path is built from the id that was asked for."""
    if not user_id or not _ID.match(str(shot_id or '')):
        return None
    wanted = {f'{shot_id}.{kind}': media for kind, media in _KINDS.items()}
    try:
        for path in _folder(user_id).iterdir():
            if path.name in wanted and path.is_file():
                return path, wanted[path.name]
    except OSError:
        return None
    return None


def remove_all(user_id: str) -> int:
    """Delete every picture kept for a person (their account is being removed)."""
    if not user_id:
        return 0
    folder = _folder(user_id)
    count = 0
    try:
        for path in folder.iterdir():
            if path.is_file():
                path.unlink()
                count += 1
        folder.rmdir()
    except OSError:
        pass
    return count
