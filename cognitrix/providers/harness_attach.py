"""What the person attached to a message, for coding agent CLIs (harness.py).

A chat turn's uploads reach a model provider as image parts and a note that
lists uploaded documents (sessions/base.py, media/context.py). A CLI can't
use either: the images are data: URIs (a resized preview, and none at all for
a text-only model), and the document paths are under a folder it isn't given.

So the turn's attachments are copied, from what the server granted this turn
and never from message text, into a folder the CLI may read:
- images: the turn's media refs (media.context.MediaTurnContext), the
  full-size original read through the media service's ownership check;
- documents: the turn's document grants (ToolExecutionContext
  .document_capabilities), read with the identity- and digest-checked reader
  (document_storage.read_document_sync), saved under the names the person
  gave them.
The folder is ``<data>/cli-attachments/<chat>/<turn>``. Deleting the chat
deletes it (``forget_chat``), and ``sweep`` removes copies older than a week
on its own schedule (media maintenance). Copies, so a CLI that may change
files can't change the person's uploads. Claude Code (stream-json input),
Codex's app-server and ACP CLIs that take images also get the images in the
message itself (``Attached.data``, the vision-size preview).
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import logging
import os
import re
import shutil
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

logger = logging.getLogger('cognitrix.log')

FOLDER_NAME = 'cli-attachments'
KEEP_SECONDS = 7 * 24 * 3600
IMAGE_CONTEXT_HEADING = '## Image context'
"""media/context.py's note on the turn's image refs: not part of the agent's instructions."""

# User messages that stand for an attachment rather than something the person
# wrote: the uploaded-documents note, and what images become in later turns
# (media/context.py, sessions/context.py) or for a model that can't see them.
_ATTACHMENT_TEXTS = (
    '[User uploaded files, readable with your file tools:]',  # media.documents.DOCUMENT_HISTORY_MARKER
    '[Previously supplied image:',
    '[Current image artifact:',
    '[Selected source image artifact:',
    '[An image was provided but could not be loaded.]',
    '[An image/screenshot was provided but this model cannot view images.]',
)
DOCUMENTS_MARKER = _ATTACHMENT_TEXTS[0]
_EXTENSIONS = {
    'image/png': '.png', 'image/jpeg': '.jpg', 'image/jpg': '.jpg', 'image/gif': '.gif',
    'image/webp': '.webp', 'image/bmp': '.bmp', 'image/svg+xml': '.svg', 'image/heic': '.heic',
}
# What every CLI's image input takes (Claude, Codex and Gemini all do these).
INLINE_IMAGE_TYPES = frozenset({'image/png', 'image/jpeg', 'image/gif', 'image/webp'})
MAX_NAME_BYTES = 200
_UNSAFE = re.compile(r'[^\w .()+,=@-]+', re.UNICODE)
_RESERVED = frozenset({'con', 'prn', 'aux', 'nul', *(f'com{i}' for i in range(1, 10)),
                       *(f'lpt{i}' for i in range(1, 10))})


@dataclass(frozen=True)
class Attached:
    """One attached file, saved where the CLI can read it."""
    path: str
    mime: str = ''
    name: str = ''
    """What the person called it."""
    data: str = ''
    """Base64 of the image preview, for CLIs that take images in the message."""

    @property
    def image(self) -> bool:
        return self.mime.startswith('image/')

    @property
    def inline(self) -> bool:
        return bool(self.data) and self.mime in INLINE_IMAGE_TYPES


def _text_of(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return '\n'.join(str(p.get('text') or '') for p in content
                         if isinstance(p, dict) and p.get('type') == 'text')
    return ''


# Captions providers.base.format_query puts beside an image: not the person's words.
_CAPTIONS = frozenset({'User-provided image', 'Screenshot from take_screenshot:',
                       'This is the result of the latest screenshot'})


# The uploaded-files note folded inside a message (group chats name the speaker
# first): its paths are under Cognitrix's tools folder, useless to a CLI.
_FOLDED_DOCUMENTS = re.compile(r'\[User uploaded files, readable with your file tools:\](?:\n[ \t]*uploads/\S+)*')


def words(msg: dict[str, Any]) -> str:
    """The person's own words in a message: its text, without image captions
    or upload paths (the CLI gets the files themselves, see stage)."""
    content = msg.get('content')
    if isinstance(content, list):
        text = '\n'.join(t for t in (str(p.get('text') or '') for p in content
                                      if isinstance(p, dict) and p.get('type') == 'text')
                          if t.strip() and t.strip() not in _CAPTIONS)
    else:
        text = _text_of(content)
    return _FOLDED_DOCUMENTS.sub('[attached files]', text)


def is_attachment(msg: dict[str, Any]) -> bool:
    """A user message that only carries an attachment, not the person's own words
    (a message with words and an image both is theirs, image and all)."""
    if msg.get('role') != 'user':
        return False
    content = msg.get('content')
    if isinstance(content, list) and any(isinstance(p, dict) and p.get('type') == 'image_url' for p in content):
        return not words(msg).strip()
    return _text_of(content).lstrip().startswith(_ATTACHMENT_TEXTS)


def is_image_context(msg: dict[str, Any]) -> bool:
    return msg.get('role') == 'system' and _text_of(msg.get('content')).startswith(IMAGE_CONTEXT_HEADING)


def request_start(rest: list[dict[str, Any]], last_user: int) -> int:
    """Where the person's newest message starts: the attachments that follow
    their words (and the words themselves) belong to the same message."""
    start = last_user
    while start > 0 and is_attachment(rest[start]) and rest[start - 1].get('role') == 'user':
        start -= 1
    return start


# --- staging -------------------------------------------------------------------

def root_folder() -> Path:
    from cognitrix.config import settings

    return Path(settings.workdir) / FOLDER_NAME


def _chat_key(session_id: str) -> str:
    return hashlib.sha256(str(session_id).encode('utf-8')).hexdigest()[:32]


def chat_folder(session_id: str) -> Path:
    return root_folder() / _chat_key(session_id)


def safe_name(name: str, fallback: str) -> str:
    """A file name that is safe on every OS, close to what the person called it."""
    base = Path(str(name or '').replace('\\', '/')).name.strip().strip('.')
    base = _UNSAFE.sub('_', base).strip(' ._')
    if not base or base.split('.')[0].casefold() in _RESERVED:
        base = fallback
    # File systems limit a name to 255 bytes, not characters: keep room for
    # " (2)" and the extension. The person's name stays in the message.
    stem, suffix = (base.rsplit('.', 1)[0], '.' + base.rsplit('.', 1)[1]) if '.' in base[1:] else (base, '')
    if len(suffix.encode('utf-8')) > 20:
        stem, suffix = base, ''
    while stem and len((stem + suffix).encode('utf-8')) > MAX_NAME_BYTES:
        stem = stem[:-1]
    return (stem.rstrip(' ._') or Path(fallback).stem) + suffix


def _unique(folder: Path, name: str) -> Path:
    path = folder / name
    stem, suffix = path.stem, path.suffix
    number = 2
    while path.exists():
        path = folder / f'{stem} ({number}){suffix}'
        number += 1
    return path


def _new_turn_folder(session_id: str) -> Path:
    folder = chat_folder(session_id) / uuid.uuid4().hex
    folder.mkdir(parents=True, exist_ok=True)
    for path in (root_folder(), folder.parent, folder):
        try:
            os.chmod(path, 0o700)
        except OSError:
            pass
    return folder


def _write(folder: Path, name: str, data: bytes) -> Path:
    path = _unique(folder, name)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_BINARY', 0), 0o600)
    with os.fdopen(fd, 'wb') as fh:
        fh.write(data)
    return path


async def stage(*, inline_images: bool = True, documents: tuple[Any, ...] | None = None,
                chat: str = '') -> list[Attached]:
    """Copies this turn's granted attachments for the CLI. ``inline_images``
    is False for a model that can't see images: they are saved, not sent.
    ``documents`` are the session's grants for the turn (harness.TurnInfo);
    None reads them from the tools' execution context."""
    from cognitrix.media.context import current_media_turn_context
    from cognitrix.tools.utils import current_execution_context

    turn = current_media_turn_context()
    images: list[Any] = []
    if turn is not None:
        seen: set[str] = set()
        for ref in [*turn.current_images, *([turn.selected_image] if turn.selected_image else [])]:
            if ref.id not in seen:
                seen.add(ref.id)
                images.append(ref)
    context = current_execution_context()
    if documents is None:
        documents = tuple(getattr(context, 'document_capabilities', ()) or ())
    documents = tuple(documents)
    if not images and not documents:
        return []
    session_id = str((turn.ownership.session_id if turn is not None else '') or chat
                     or context.session_id or 'chat')
    folder = await asyncio.to_thread(_new_turn_folder, session_id)
    saved: list[Attached] = []
    if images:
        saved += await _stage_images(images, turn, folder, inline_images)
    for capability in documents:
        item = await asyncio.to_thread(_stage_document, capability, folder)
        if item is not None:
            saved.append(item)
    if not saved:
        await asyncio.to_thread(shutil.rmtree, folder, True)
    return saved


async def _stage_images(refs: list[Any], turn: Any, folder: Path, inline: bool) -> list[Attached]:
    from cognitrix.media import media_assets

    saved: list[Attached] = []
    for number, ref in enumerate(refs, 1):
        try:
            # media_assets checks the image belongs to this person, chat and agent.
            original = await media_assets.resolve_image(ref.id, turn.ownership, 'original')
        except Exception:  # noqa: BLE001 - one unreadable image doesn't stop the turn
            logger.warning('Could not read an attached image for the CLI', exc_info=True)
            continue
        mime = original.mime_type
        fallback = f'image-{number}{_EXTENSIONS.get(mime, ".img")}'
        name = safe_name(ref.filename or '', fallback)
        if not Path(name).suffix:
            name += _EXTENSIONS.get(mime, '')
        try:
            path = await asyncio.to_thread(_write, folder, name, original.data)
        except OSError:
            logger.warning('Could not save an attached image for the CLI', exc_info=True)
            continue
        data = ''
        if inline and mime in INLINE_IMAGE_TYPES:
            try:
                preview = await media_assets.resolve_image(ref.id, turn.ownership, 'vision')
                if preview.mime_type in INLINE_IMAGE_TYPES:
                    mime_inline = preview.mime_type
                    data = base64.b64encode(preview.data).decode('ascii')
                    mime = mime_inline
            except Exception:  # noqa: BLE001 - the file is still there to open
                logger.debug('No image preview for the CLI', exc_info=True)
        saved.append(Attached(path=str(path), mime=mime, name=ref.filename or path.name, data=data))
    return saved


def _stage_document(capability: Any, folder: Path) -> Attached | None:
    from cognitrix.media import document_storage
    from cognitrix.media.document_capabilities import storage_record

    try:
        content = document_storage.read_document_sync(storage_record(capability))
    except Exception:  # noqa: BLE001 - one unreadable file doesn't stop the turn
        logger.warning('Could not read an attached file for the CLI', exc_info=True)
        return None
    leaf = Path(capability.storage_key).name
    name = safe_name(capability.filename or '', leaf)
    if not Path(name).suffix and Path(leaf).suffix:
        name += Path(leaf).suffix
    try:
        path = _write(folder, name, content)
    except OSError:
        logger.warning('Could not save an attached file for the CLI', exc_info=True)
        return None
    return Attached(path=str(path), mime=str(capability.mime_type or ''), name=capability.filename or name)


# --- lifetime --------------------------------------------------------------------

def forget_chat(session_id: str) -> None:
    """Deletes a chat's copies (the chat was deleted or closed)."""
    if session_id:
        shutil.rmtree(chat_folder(str(session_id)), ignore_errors=True)


def sweep(now: float | None = None) -> int:
    """Deletes copies older than KEEP_SECONDS. Returns how many turns went."""
    cutoff = (time.time() if now is None else now) - KEEP_SECONDS
    removed = 0
    try:
        chats = list(root_folder().iterdir())
    except OSError:
        return 0
    for chat in chats:
        try:
            turns = list(chat.iterdir()) if chat.is_dir() else []
        except OSError:
            continue
        for entry in turns:
            try:
                if entry.stat().st_mtime < cutoff:
                    shutil.rmtree(entry, ignore_errors=True)
                    removed += 1
            except OSError:
                pass
        try:
            chat.rmdir()  # only when nothing is left
        except OSError:
            pass
    return removed


def folder_of(saved: list[Attached]) -> str:
    return str(Path(saved[0].path).parent) if saved else ''


def note(saved: list[Attached], *, inline_images: bool = False) -> str:
    """Tells the CLI what was attached, by the person's names, and where it is."""
    if not saved:
        return ''
    lines = []
    for item in saved:
        label = f'"{item.name}": ' if item.name and item.name != Path(item.path).name else ''
        kind = ''
        if item.image:
            kind = ' (image, also included in this message)' if inline_images and item.inline else ' (image)'
        lines.append(f'- {label}{item.path}{kind}')
    if inline_images and all(i.inline for i in saved):
        how = 'The images are in this message; the files are full-size copies, there if you need them.'
    else:
        how = ('Open them with your own file tools to look at them (images too). They are copies, '
               'so changing them changes nothing of the person\'s.')
    return 'The person attached these files to this message:\n' + '\n'.join(lines) + '\n' + how
