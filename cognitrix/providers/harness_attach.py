"""What the person attached to a message, for coding agent CLIs (harness.py).

A chat turn's uploads reach a model provider as image parts and a note that
lists uploaded documents under Cognitrix's tools folder (sessions/base.py,
media/context.py). A CLI can't take either as they are: the images are data:
URIs, and the document paths are relative to a folder it isn't given.

So each turn's attachments are saved as plain files in a folder of their own
under Cognitrix's data folder (``cli-attachments/<turn>``), the CLI is given
that folder to read, and the message tells it where they are. Copies, so a
CLI that may change files can't change the person's uploads. Claude Code
(stream-json input), Codex's app-server and ACP CLIs that take images also get
the images in the message itself (``Attached.data``).
"""

from __future__ import annotations

import base64
import binascii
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
_DATA_URI = re.compile(r'^data:(image/[\w.+-]+);base64,(.+)$', re.DOTALL)
_EXTENSIONS = {
    'image/png': '.png', 'image/jpeg': '.jpg', 'image/jpg': '.jpg', 'image/gif': '.gif',
    'image/webp': '.webp', 'image/bmp': '.bmp', 'image/svg+xml': '.svg', 'image/heic': '.heic',
}
# What every CLI's image input takes (Claude, Codex and Gemini all do these).
INLINE_IMAGE_TYPES = frozenset({'image/png', 'image/jpeg', 'image/gif', 'image/webp'})


@dataclass(frozen=True)
class Attached:
    """One attached file, saved where the CLI can read it."""
    path: str
    mime: str = ''
    data: str = ''
    """Base64 of an image, for CLIs that take images in the message."""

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


def words(msg: dict[str, Any]) -> str:
    """The person's own words in a message: its text, without image captions."""
    content = msg.get('content')
    if isinstance(content, list):
        return '\n'.join(t for t in (str(p.get('text') or '') for p in content
                                      if isinstance(p, dict) and p.get('type') == 'text')
                          if t.strip() and t.strip() not in _CAPTIONS)
    return _text_of(content)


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


def collect(messages: list[dict[str, Any]]) -> tuple[list[tuple[str, str]], list[str]]:
    """(images as (mime type, base64), document paths under the tools folder)
    attached to the newest user message."""
    rest = [m for m in messages if m.get('role') != 'system']
    last_user = max((i for i, m in enumerate(rest) if m.get('role') == 'user'), default=None)
    if last_user is None:
        return [], []
    images: list[tuple[str, str]] = []
    documents: list[str] = []
    for msg in rest[request_start(rest, last_user):last_user + 1]:
        content = msg.get('content')
        if isinstance(content, list):
            for part in content:
                if not (isinstance(part, dict) and part.get('type') == 'image_url'):
                    continue
                image = part.get('image_url')
                url = str((image or {}).get('url') if isinstance(image, dict) else image or '')
                match = _DATA_URI.match(url)
                if match:
                    images.append((match.group(1).lower(), match.group(2).strip()))
        text = _text_of(content).lstrip()
        if text.startswith(DOCUMENTS_MARKER):
            documents += [line.strip() for line in text[len(DOCUMENTS_MARKER):].splitlines() if line.strip()]
    return images, documents


def _upload_file(relative: str) -> Path | None:
    """An uploaded document's file, only if it really is one under uploads/."""
    from cognitrix.config import settings

    rel = Path(relative)
    if rel.is_absolute() or rel.drive or '..' in rel.parts or len(rel.parts) < 3 or rel.parts[0] != 'uploads':
        return None
    try:
        uploads = (Path(settings.tools_root) / 'uploads').resolve()
        path = (Path(settings.tools_root) / rel).resolve()
        path.relative_to(uploads)
    except (OSError, ValueError):
        return None
    return path if path.is_file() else None


def _prune(root: Path) -> None:
    cutoff = time.time() - KEEP_SECONDS
    try:
        entries = list(root.iterdir())
    except OSError:
        return
    for entry in entries:
        try:
            if entry.is_dir() and entry.stat().st_mtime < cutoff:
                shutil.rmtree(entry, ignore_errors=True)
        except OSError:
            pass


def save(messages: list[dict[str, Any]], data_folder: Path) -> list[Attached]:
    """Saves the newest message's attachments in a folder of their own under
    ``data_folder``/cli-attachments, readable by this user only."""
    images, documents = collect(messages)
    if not images and not documents:
        return []
    root = Path(data_folder) / FOLDER_NAME
    _prune(root)
    folder = root / uuid.uuid4().hex
    folder.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(folder, 0o700)
    except OSError:
        pass
    saved: list[Attached] = []
    for number, (mime, data) in enumerate(images, 1):
        try:
            raw = base64.b64decode(data, validate=False)
        except (binascii.Error, ValueError):
            logger.warning('An attached image could not be read for the CLI')
            continue
        path = folder / f'image-{number}{_EXTENSIONS.get(mime, ".img")}'
        try:
            path.write_bytes(raw)
        except OSError:
            logger.warning('Could not save an attached image for the CLI', exc_info=True)
            continue
        saved.append(Attached(path=str(path), mime=mime, data=data))
    for relative in documents:
        source = _upload_file(relative)
        if source is None:
            continue
        target = folder / source.name
        try:
            shutil.copyfile(source, target)
        except OSError:
            logger.warning('Could not copy an attached file for the CLI', exc_info=True)
            continue
        saved.append(Attached(path=str(target)))
    if not saved:
        shutil.rmtree(folder, ignore_errors=True)
    return saved


def folder_of(saved: list[Attached]) -> str:
    return str(Path(saved[0].path).parent) if saved else ''


def note(saved: list[Attached], *, inline_images: bool = False) -> str:
    """Tells the CLI what was attached and where it is."""
    if not saved:
        return ''
    lines = []
    for item in saved:
        if item.image and inline_images and item.inline:
            lines.append(f'- {item.path} (image, also included in this message)')
        elif item.image:
            lines.append(f'- {item.path} (image)')
        else:
            lines.append(f'- {item.path}')
    if inline_images and all(i.inline for i in saved):
        how = 'The images are in this message; the files are copies, there if you need the files themselves.'
    else:
        how = ('Open them with your own file tools to look at them (images too). They are copies, '
               'so changing them changes nothing of the person\'s.')
    return 'The person attached these files to this message:\n' + '\n'.join(lines) + '\n' + how

