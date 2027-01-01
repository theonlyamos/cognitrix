from __future__ import annotations

import asyncio
import contextvars
import fnmatch
import html
import json
import logging
import os
import re
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from cognitrix.app_settings import get as app_setting
from cognitrix.common import folders as folder_paths
from cognitrix.common.encoding import status_print
from cognitrix.common.lazy import lazy_module
from cognitrix.common.process_security import (
    HostProcessAccessError,
    require_host_process_authority,
)
from cognitrix.common.safe_exec import (
    PathEscapesRoot,
)
from cognitrix.common.shell import shell_label
from cognitrix.config import settings
from cognitrix.media import document_storage
from cognitrix.media.document_capabilities import storage_record
from cognitrix.media.types import MediaAccessError, MediaValidationError
from cognitrix.tools.tool import tool
from cognitrix.tools.utils import (
    DocumentCapability,
    ToolOutcome,
    current_execution_context,
    delegated_execution_context,
)

# The pattern library behind the search tool, loaded when a search first runs.
regex_engine = lazy_module('regex')

logging.basicConfig(
    format='%(asctime)s - %(levelname)s - [%(filename)s:%(lineno)d] - %(message)s',
    datefmt='%d-%b-%y %H:%M:%S',
    level=logging.WARNING
)
logger = logging.getLogger('cognitrix.log')

MAX_TOOL_OUTPUT_CHARS = 32_000
MAX_FILE_LINE_CHARS = 4_000
MAX_READ_FILE_BYTES = 10 * 1024 * 1024
DEFAULT_PDF_PAGES = 5
MAX_PDF_PAGES_PER_READ = 10
MAX_PAGE_RANGE_CHARS = 256
MAX_SEARCH_PATTERN_CHARS = 1_000
MAX_GLOB_PATTERN_CHARS = 1_000
MAX_SEARCH_RESULTS = 100
MAX_SEARCH_FILES = 1_000
MAX_SEARCH_FILE_BYTES = 10 * 1024 * 1024
MAX_SEARCH_TOTAL_BYTES = 50 * 1024 * 1024
MAX_SEARCH_ENTRIES = 5_000
MAX_SEARCH_DIRECTORIES = 1_000
MAX_SEARCH_SECONDS = 5.0
MAX_REGEX_MATCH_SECONDS = 0.02


def _truncate_output_line(value: str) -> str:
    text = value.rstrip('\r\n')
    if len(text) <= MAX_FILE_LINE_CHARS:
        return text
    omitted = len(text) - MAX_FILE_LINE_CHARS
    return (
        text[:MAX_FILE_LINE_CHARS]
        + f'... [line truncated; {omitted} chars omitted]'
    )


def _hard_cap_output(value: str, note: str) -> str:
    if len(value) <= MAX_TOOL_OUTPUT_CHARS:
        return value
    marker = f'\n{note}'
    keep = max(0, MAX_TOOL_OUTPUT_CHARS - len(marker))
    return value[:keep] + marker[:MAX_TOOL_OUTPUT_CHARS - keep]


@dataclass
class _SearchBudget:
    deadline: float
    entries: int = 0
    directories: int = 0
    limit_reason: str | None = None

    def within_deadline(self) -> bool:
        if time.monotonic() < self.deadline:
            return True
        self.limit_reason = self.limit_reason or 'search deadline'
        return False

    def visit_entry(self) -> bool:
        if not self.within_deadline():
            return False
        if self.entries >= MAX_SEARCH_ENTRIES:
            self.limit_reason = (
                f'{MAX_SEARCH_ENTRIES}-entry traversal limit'
            )
            return False
        self.entries += 1
        return True

    def visit_directory(self) -> bool:
        if not self.within_deadline():
            return False
        if self.directories >= MAX_SEARCH_DIRECTORIES:
            self.limit_reason = (
                f'{MAX_SEARCH_DIRECTORIES}-directory traversal limit'
            )
            return False
        self.directories += 1
        return True


@dataclass(frozen=True)
class _SearchEntry:
    path: Path
    is_directory: bool


def _bounded_search_lines(
    stream,
    byte_budget: int,
    budget: _SearchBudget | None = None,
):
    """Yield bounded decoded lines and the bytes consumed for each line."""
    remaining = max(0, byte_budget)
    line_number = 0
    while remaining:
        if budget is not None and not budget.within_deadline():
            return
        read_limit = min(MAX_FILE_LINE_CHARS + 2, remaining)
        first = stream.readline(read_limit)
        if not first:
            break

        remaining -= len(first)
        line_number += 1
        line_bytes = len(first)
        complete = (
            first.endswith(b'\n')
            or len(first) < read_limit
            or remaining == 0
        )
        content = first.rstrip(b'\r\n')
        prefix = content[:MAX_FILE_LINE_CHARS]
        truncated = len(content) > MAX_FILE_LINE_CHARS or not complete

        while not complete and remaining:
            if budget is not None and not budget.within_deadline():
                return
            discard_limit = min(64 * 1024, remaining)
            discarded = stream.readline(discard_limit)
            if not discarded:
                complete = True
                break
            remaining -= len(discarded)
            line_bytes += len(discarded)
            complete = (
                discarded.endswith(b'\n')
                or len(discarded) < discard_limit
            )

        search_text = prefix.decode('utf-8', errors='replace')
        display_text = search_text
        if truncated:
            omitted = max(1, line_bytes - len(prefix))
            display_text += (
                f'... [line truncated; at least {omitted} bytes omitted]'
            )
        yield line_number, search_text, display_text, line_bytes


class ManagedUploadAccessError(ValueError):
    pass



READ_ONLY_REFUSAL = ("Error: In this job you may only look at files. You can't change them or run commands; "
                     'say what should change in your result instead.')


def _sandbox(*, changes: bool = False):
    """This turn's sandbox (Run in sandbox), None to work on this machine, or
    an error text when the chat asks for the sandbox but it can't be used.
    ``changes``: the call would change files or run commands there, which a
    look-only turn (a swarm worker without edit) may not do."""
    from cognitrix.common import sandbox_work as sw
    if changes:
        from cognitrix.tools.utils import current_execution_context
        if getattr(current_execution_context(), 'read_only', False):
            try:
                if sw.for_turn() is not None:
                    return READ_ONLY_REFUSAL
            except sw.SandboxWorkError as e:
                return f'Error: {e.message}'
    try:
        return sw.for_turn()
    except sw.SandboxWorkError as e:
        return f'Error: {e.message}'


def _inside(path: Path, root: Path) -> bool:
    return path == root or root in path.parents


def _lexical_path(value: str, root: Path) -> Path:
    candidate = Path(value).expanduser()
    if candidate.drive and not candidate.is_absolute():
        raise PathEscapesRoot(f"Path '{value}' is not absolute")
    joined = candidate if candidate.is_absolute() else root / candidate
    return Path(os.path.abspath(os.fspath(joined)))


def _upload_relative(path: Path, uploads: Path) -> Path | None:
    try:
        return path.relative_to(uploads)
    except ValueError:
        return None


def _managed_document_capability(value: str) -> DocumentCapability | None:
    """Resolve one exact server-minted grant without trusting a client path."""
    root = Path(settings.tools_root).expanduser().resolve()
    lexical = _lexical_path(value, root)
    uploads = root / 'uploads'
    relative = _upload_relative(lexical, uploads)
    if relative is None:
        return None
    requested = relative.as_posix()
    for capability in current_execution_context().document_capabilities:
        if requested == Path(capability.storage_key).as_posix().removeprefix(
            'uploads/'
        ):
            return capability
    raise ManagedUploadAccessError('Managed document is not granted to this turn')


def _resolve_tool_path(
    value: str,
    *,
    write: bool = False,
    allow_upload_root: bool = False,
) -> Path:
    # Paths resolve inside this turn's working folders (relative ones start
    # at the primary folder); see cognitrix.common.folders.
    uploads_root = Path(settings.tools_root).expanduser().resolve() / 'uploads'
    lexical = folder_paths.lexical_path(value)
    lexical_relative = _upload_relative(lexical, uploads_root)
    resolved_uploads = uploads_root.resolve()
    if lexical_relative is None:
        try:
            real = Path(os.path.realpath(os.fspath(lexical)))
        except OSError:
            real = lexical
        touches_uploads = _upload_relative(real, resolved_uploads) is not None
    else:
        touches_uploads = True
    if not touches_uploads:
        return folder_paths.resolve_path(value, write=write)
    if write:
        raise ManagedUploadAccessError('Managed uploads are read-only')
    # Managed documents are never traversed or opened by path. Read dispatches
    # an exact capability to identity-pinned storage before reaching here.
    raise ManagedUploadAccessError('Managed uploads are not path-readable')


def _collect_search_entries(
    root: Path,
    budget: _SearchBudget,
    *,
    recursive: bool,
    exclude_directory: str | None = None,
) -> list[_SearchEntry]:
    """Enumerate an authorized tree under explicit time/entry/dir budgets."""
    collected: list[_SearchEntry] = []
    pending = [root]
    while pending:
        if not budget.visit_directory():
            break
        current = pending.pop()
        entries = []
        entry_limit_hit = False
        try:
            with os.scandir(current) as iterator:
                for entry in iterator:
                    if not budget.visit_entry():
                        entry_limit_hit = True
                        break
                    entries.append(entry)
                entries.sort(key=lambda item: item.name.casefold())

                child_directories: list[Path] = []
                for entry in entries:
                    if not budget.within_deadline():
                        break
                    candidate = Path(entry.path)
                    try:
                        is_directory = entry.is_dir(follow_symlinks=False)
                        is_file = entry.is_file(follow_symlinks=True)
                    except OSError:
                        continue
                    if not is_directory and not is_file:
                        continue
                    try:
                        authorized = _resolve_tool_path(
                            os.fspath(candidate),
                            allow_upload_root=True,
                        )
                    except (ManagedUploadAccessError, PathEscapesRoot):
                        continue
                    if is_directory:
                        if (
                            exclude_directory
                            and fnmatch.fnmatch(entry.name, exclude_directory)
                        ):
                            continue
                        collected.append(_SearchEntry(authorized, True))
                        if recursive:
                            child_directories.append(authorized)
                    else:
                        collected.append(_SearchEntry(authorized, False))
                pending.extend(reversed(child_directories))
        except OSError:
            continue
        if entry_limit_hit or budget.limit_reason:
            break
    return collected


def _pyautogui():
    """Import pyautogui lazily. It (and its tkinter/cv2 deps) added ~0.15s+ to
    every startup and can crash on import in a headless server/worker, yet is
    only used by the screen-automation tools. Cached by sys.modules after first
    import."""
    if 'mouseinfo' not in sys.modules:
        try:
            import tkinter  # noqa: F401
        except ImportError:
            # pyautogui imports mouseinfo, which calls sys.exit() when tkinter
            # is missing (common on Linux servers). mouseinfo is only for its
            # own GUI, so a stub is safe.
            import types
            sys.modules['mouseinfo'] = types.ModuleType('mouseinfo')
    import pyautogui
    return pyautogui


def _grab_screen():
    """pyautogui's screenshot, falling back to PIL.ImageGrab (Linux without
    gnome-screenshot or scrot)."""
    try:
        return _pyautogui().screenshot()
    except Exception:
        from PIL import ImageGrab
        return ImageGrab.grab()

def get_file_content(full_path: Path):
    with full_path.open('rt', encoding='utf-8', errors='replace') as file:
        lines = file.readlines()
        line_data = [(i + 1, line.rstrip()) for i, line in enumerate(lines)]
        return '\n'.join(f"{num}: {content}" for num, content in line_data)


@tool(category='system')
def open_file(path: str, filename: str | None = None):
    """Open a file or folder using the system's default application.

    Args:
        path (str|Path): The path to the file or folder. Use '~' or '~/' to reference your home directory.
        filename (str, optional): The name of the file to open

    Returns:
        str: Success or error message
    """
    try:
        try:
            context = current_execution_context()
            require_host_process_authority(context.host_process_mode)
            target = os.fspath(Path(path) / filename) if filename else path
            npath = _resolve_tool_path(target)
        except (HostProcessAccessError, ManagedUploadAccessError, PathEscapesRoot) as e:
            return f'Error: {e}'
        if filename and npath.is_file():
            _open_with_default_app(npath)
            return 'Successfully opened file'
        elif npath.exists():
            _open_with_default_app(npath)
            return 'Successfully opened file' if npath.is_file() else 'Successfully opened folder'
        return 'Unable to open file'
    except Exception as e:
        return str(e)


def _open_with_default_app(path: Path) -> None:
    """Hand a path to the OS's default app. ``os.startfile`` exists only on
    Windows; macOS uses ``open`` and Linux desktops ``xdg-open``."""
    if sys.platform == 'win32':
        os.startfile(path)  # type: ignore[attr-defined]
        return
    import subprocess

    from cognitrix.common.encoding import strip_pyinstaller_env

    opener = 'open' if sys.platform == 'darwin' else 'xdg-open'
    subprocess.Popen(
        [opener, os.fspath(path)],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=True,
        env=strip_pyinstaller_env(dict(os.environ)),
    )


def _bounded_pdf_pages(page_range: str | None, total_pages: int) -> tuple[list[int], bool]:
    if not page_range:
        pages = list(range(min(total_pages, DEFAULT_PDF_PAGES)))
        return pages, total_pages > DEFAULT_PDF_PAGES
    if len(page_range) > MAX_PAGE_RANGE_CHARS:
        raise ValueError(f'page_range exceeds {MAX_PAGE_RANGE_CHARS} characters')

    limit = MAX_PDF_PAGES_PER_READ + 1
    if '-' in page_range:
        raw_start, raw_end = page_range.split('-', 1)
        start = max(0, int(raw_start) - 1)
        end = min(total_pages, int(raw_end), start + limit)
        requested = list(range(start, end))
    elif ',' in page_range:
        requested = []
        for raw_page in page_range.split(',')[:limit]:
            raw_page = raw_page.strip()
            if raw_page.isdigit():
                page = int(raw_page) - 1
                if 0 <= page < total_pages:
                    requested.append(page)
    elif page_range.isdigit():
        page = int(page_range) - 1
        requested = [page] if 0 <= page < total_pages else []
    else:
        raise ValueError('Invalid page_range; use forms such as 1-5, 1,3,5, or 3')

    return requested[:MAX_PDF_PAGES_PER_READ], len(requested) > MAX_PDF_PAGES_PER_READ


def _render_pdf(doc, display_name: str, page_range: str | None = None) -> str:
    try:
        total_pages = len(doc)
        pages, limited = _bounded_pdf_pages(page_range, total_pages)
        if not pages:
            return 'Error: page_range selected no pages'

        if page_range:
            summary = f'**Pages:** {total_pages} total, {len(pages)} extracted'
            if limited:
                summary += (
                    f'; selection limited to {MAX_PDF_PAGES_PER_READ} pages; '
                    'request another page_range'
                )
        else:
            summary = f'**Pages:** {total_pages} total; showing first {len(pages)} pages'

        lines = [f'## Document: {display_name}', summary, '']
        per_page_limit = max(
            1_000,
            (MAX_TOOL_OUTPUT_CHARS - 2_000) // max(1, len(pages)),
        )
        for page_number in pages:
            text = (
                doc[page_number]
                .get_text('text')
                .strip()
                .encode('ascii', 'ignore')
                .decode('ascii')
            )
            lines.append(f'### Page {page_number + 1}')
            if not text:
                lines.append('*(no text content; possibly a scanned/image page)*')
            elif len(text) <= per_page_limit:
                lines.append(text)
            else:
                omitted = len(text) - per_page_limit
                lines.append(
                    text[:per_page_limit]
                    + f'\n[Page text truncated; {omitted} chars omitted]'
                )
            lines.append('')

        return _hard_cap_output(
            '\n'.join(lines),
            '[Output truncated; request a narrower page_range]',
        )
    except Exception as exc:
        return f'Error reading PDF: {exc}'


def _read_pdf(path: Path, page_range: str | None = None) -> str:
    """Extract a bounded page selection and cap every returned PDF payload."""
    try:
        import fitz  # pymupdf
    except ImportError:
        return "Error: PyMuPDF is required to read PDF files.\nInstall with: pip install pymupdf"

    doc = None
    try:
        doc = fitz.open(str(path))
        return _render_pdf(doc, path.name, page_range)
    except Exception as exc:
        return f'Error reading PDF: {exc}'
    finally:
        if doc is not None:
            doc.close()


def _read_pdf_bytes(
    content: bytes,
    display_name: str,
    page_range: str | None = None,
) -> str:
    """Parse exact identity-pinned PDF bytes without reopening a client path."""
    try:
        import fitz  # pymupdf
    except ImportError:
        return "Error: PyMuPDF is required to read PDF files.\nInstall with: pip install pymupdf"

    doc = None
    try:
        doc = fitz.open(stream=content, filetype='pdf')
        return _render_pdf(doc, display_name, page_range)
    except Exception as exc:
        return f'Error reading PDF: {exc}'
    finally:
        if doc is not None:
            doc.close()


def _read_managed_document(
    capability: DocumentCapability,
    *,
    start_line: int,
    end_line: int | None,
    show_line_numbers: bool,
    page_range: str | None,
) -> str:
    try:
        content = document_storage.read_document_sync(storage_record(capability))
    except (MediaAccessError, MediaValidationError) as exc:
        return f'Error: {exc}'
    if capability.mime_type == 'application/pdf':
        return _read_pdf_bytes(
            content,
            capability.filename or capability.storage_key,
            page_range,
        )
    if start_line < 1:
        start_line = 1
    if end_line is not None and start_line > end_line:
        return f'Error: start_line ({start_line}) > end_line ({end_line})'

    text = content.decode('utf-8', errors='replace')
    lines = text.splitlines()
    total_lines = len(lines)
    if start_line > total_lines:
        return f'Error: start_line ({start_line}) is past end of file ({total_lines})'
    stop = min(total_lines, end_line or total_lines)
    selected: list[str] = []
    payload_budget = MAX_TOOL_OUTPUT_CHARS - 1_000
    selected_chars = 0
    resume_line = None
    for line_number in range(start_line, stop + 1):
        rendered = _truncate_output_line(lines[line_number - 1])
        if show_line_numbers:
            rendered = f'{line_number:6d}: {rendered}'
        projected = selected_chars + len(rendered) + (1 if selected else 0)
        if projected > payload_budget:
            resume_line = line_number
            break
        selected.append(rendered)
        selected_chars = projected
    shown_end = start_line + len(selected) - 1
    value = (
        f'File: {capability.filename or capability.storage_key}\n'
        f'Lines: {start_line}-{shown_end} of {total_lines}\n\n'
        + '\n'.join(selected)
    )
    if resume_line is not None:
        value += (
            f'\n[Output truncated at {MAX_TOOL_OUTPUT_CHARS} characters; '
            f'continue with start_line={resume_line}]'
        )
    return _hard_cap_output(
        value,
        f'[Output truncated; continue with start_line={resume_line or start_line}]',
    )


def _agents_md_note(path: Path) -> str:
    """A subfolder's AGENTS.md, the first time this chat touches a file under it."""
    try:
        from cognitrix.common.agents_md import note_for_path
        return note_for_path(path)
    except Exception:
        return ''


@tool(category='filesystem')
def Read(file_path: str, start_line: int = 1, end_line: int | None = None, show_line_numbers: bool = True, page_range: str | None = None):
    """Read the contents of a file or PDF, optionally with range selection.

    Args:
        file_path (str): Path to the file to read. Supports absolute and relative paths.
        start_line (int, optional): Starting line number for text files (1-based). Defaults to 1.
        end_line (int, optional): Ending line number for text files (1-based). If None, reads to end.
        show_line_numbers (bool, optional): Whether to show line numbers for text files. Defaults to True.
        page_range (str, optional): For PDFs only. Page range like "1-5", "1,3,5", or "3". Defaults to all pages.

    Returns:
        str: File contents with line/page numbers, or error message

    Examples:
        - Read text file: Read("path/to/file.py")
        - Read first 100 lines: Read("file.py", end_line=100)
        - Read PDF all pages: Read("document.pdf")
        - Read PDF pages 1-5: Read("document.pdf", page_range="1-5")
    """
    try:
        try:
            # Files the person attached to the chat are read from here even
            # when the chat runs in the sandbox.
            capability = _managed_document_capability(file_path)
            if capability is not None:
                return _read_managed_document(
                    capability,
                    start_line=start_line,
                    end_line=end_line,
                    show_line_numbers=show_line_numbers,
                    page_range=page_range,
                )
            if (sandbox := _sandbox()) is not None:
                if isinstance(sandbox, str):
                    return sandbox
                from cognitrix.tools import sandbox_work as _sbw
                return _sbw.sb_read(sandbox, file_path, start_line, end_line, show_line_numbers)
            path = _resolve_tool_path(file_path)
        except (ManagedUploadAccessError, PathEscapesRoot) as e:
            return f"Error: {e}"

        if not path.exists():
            return f"Error: File not found: {file_path}"

        if not path.is_file():
            return f"Error: Not a file: {file_path}"

        size_bytes = path.stat().st_size
        if size_bytes > MAX_READ_FILE_BYTES:
            return (
                f'Error: File exceeds the {MAX_READ_FILE_BYTES}-byte Read limit: '
                f'{size_bytes} bytes'
            )

        # Check if file is PDF
        if path.suffix.lower() == '.pdf':
            return _read_pdf(path, page_range)

        if start_line < 1:
            start_line = 1
        if end_line is not None and start_line > end_line:
            return f"Error: start_line ({start_line}) > end_line ({end_line})"

        selected: list[str] = []
        selected_chars = 0
        total_lines = 0
        last_selected = start_line - 1
        resume_line: int | None = None
        payload_budget = MAX_TOOL_OUTPUT_CHARS - 1_000
        with open(path, encoding='utf-8', errors='replace') as f:
            for line_number, line in enumerate(f, 1):
                total_lines = line_number
                if line_number < start_line:
                    continue
                if end_line is not None and line_number > end_line:
                    continue
                if resume_line is not None:
                    continue
                rendered = _truncate_output_line(line)
                if show_line_numbers:
                    rendered = f'{line_number:6d}: {rendered}'
                projected = selected_chars + len(rendered) + (1 if selected else 0)
                if projected > payload_budget:
                    if resume_line is None:
                        resume_line = line_number
                    continue
                selected.append(rendered)
                selected_chars = projected
                last_selected = line_number

        if start_line > total_lines:
            return f"Error: start_line ({start_line}) is past end of file ({total_lines})"

        shown_end = last_selected if selected else min(total_lines, end_line or total_lines)
        value = (
            f'File: {path}\nLines: {start_line}-{shown_end} of {total_lines}\n\n'
            + '\n'.join(selected)
        )
        if resume_line is not None:
            value += (
                f'\n[Output truncated at {MAX_TOOL_OUTPUT_CHARS} characters; '
                f'continue with start_line={resume_line}]'
            )
        return _hard_cap_output(
            value,
            f'[Output truncated; continue with start_line={resume_line or start_line}]',
        ) + _agents_md_note(path)

    except PermissionError:
        return f"Error: Permission denied reading: {file_path}"
    except Exception as e:
        return f"Error reading file: {str(e)}"


@tool(category='filesystem')
def Write(file_path: str, content: str, append: bool = False):
    """Write content to a file, creating it if it doesn't exist.

    Args:
        file_path (str): Path to the file to write. Supports absolute and relative paths.
        content (str): Content to write to the file.
        append (bool, optional): If True, append to file instead of overwriting. Defaults to False.

    Returns:
        str: Success message with file info, or error message

    Examples:
        - Write new file: Write("path/to/file.txt", "Hello world")
        - Append to file: Write("log.txt", "new entry\n", append=True)
    """
    if (sandbox := _sandbox(changes=True)) is not None:
        if isinstance(sandbox, str):
            return sandbox
        from cognitrix.tools import sandbox_work as _sbw
        return _sbw.sb_write(sandbox, file_path, content, append)
    try:
        try:
            path = _resolve_tool_path(file_path, write=True)
        except (ManagedUploadAccessError, PathEscapesRoot) as e:
            return f"Error: {e}"

        parent = path.parent
        if not parent.exists():
            parent.mkdir(parents=True, exist_ok=True)

        mode = 'a' if append else 'w'
        with open(path, mode, encoding='utf-8') as f:
            f.write(content)

        action = "Appended to" if append else "Written to"
        return f"{action} file: {path}\nSize: {path.stat().st_size} bytes" + _agents_md_note(path)

    except PermissionError:
        return f"Error: Permission denied writing to: {file_path}"
    except Exception as e:
        return f"Error writing file: {str(e)}"


@tool(category='filesystem')
def Edit(file_path: str, old_string: str, new_string: str, replace_all: bool = False, create_if_missing: bool = False):
    """Edit a file by replacing text. Supports single or all occurrences.

    Args:
        file_path (str): Path to the file to edit.
        old_string (str): The text to find and replace.
        new_string (str): The replacement text.
        replace_all (bool, optional): If True, replace all occurrences. Defaults to False (first only).
        create_if_missing (bool, optional): If True, create file with content if it doesn't exist. Defaults to False.

    Returns:
        str: Success message with changes made, or error message

    Examples:
        - Replace first occurrence: Edit("file.py", "old_text", "new_text")
        - Replace all occurrences: Edit("file.py", "old_text", "new_text", replace_all=True)
    """
    if (sandbox := _sandbox(changes=True)) is not None:
        if isinstance(sandbox, str):
            return sandbox
        from cognitrix.tools import sandbox_work as _sbw
        return _sbw.sb_edit(sandbox, file_path, old_string, new_string, replace_all, create_if_missing)
    try:
        try:
            path = _resolve_tool_path(file_path, write=True)
        except (ManagedUploadAccessError, PathEscapesRoot) as e:
            return f"Error: {e}"

        if not path.exists():
            if create_if_missing:
                with open(path, 'w', encoding='utf-8') as f:
                    f.write(new_string)
                return f"Created file with content: {path}"
            return f"Error: File not found: {file_path}"

        if not old_string:
            return "Error: old_string cannot be empty"

        with open(path, encoding='utf-8', errors='replace') as f:
            content = f.read()

        if old_string not in content:
            return f"Error: String not found in file: {old_string[:50]}..."

        if replace_all:
            new_content = content.replace(old_string, new_string)
            count = content.count(old_string)
        else:
            new_content = content.replace(old_string, new_string, 1)
            count = 1

        with open(path, 'w', encoding='utf-8') as f:
            f.write(new_content)

        return f"Replaced {count} occurrence(s) in: {path}" + _agents_md_note(path)

    except PermissionError:
        return f"Error: Permission denied editing: {file_path}"
    except Exception as e:
        return f"Error editing file: {str(e)}"


@tool(category='filesystem')
def Grep(pattern: str, path: str = ".", include: str | None = None, exclude: str | None = None, context: int = 0, ignore_case: bool = True, max_results: int = 100):
    """Search for text patterns in files, similar to grep.

    Args:
        pattern (str): The text pattern to search for. Supports regex if valid.
        path (str, optional): Directory or file to search in. Defaults to current directory.
        include (str, optional): Glob pattern for files to include (e.g., "*.py", "*.txt").
        exclude (str, optional): Glob pattern for files to exclude (e.g., "*.log", "node_modules").
        context (int, optional): Number of lines to show before/after match. Defaults to 0.
        ignore_case (bool, optional): Case-insensitive search. Defaults to True.
        max_results (int, optional): Maximum number of matching lines to return. Defaults to 100.

    Returns:
        str: Matching lines with file:line:content format, or error message

    Examples:
        - Search all files: Grep("function_name")
        - Search Python files only: Grep("TODO", include="*.py")
        - Search with 3 lines context: Grep("error", context=3)
    """
    if (sandbox := _sandbox()) is not None:
        if isinstance(sandbox, str):
            return sandbox
        from cognitrix.tools import sandbox_work as _sbw
        return _sbw.sb_grep(sandbox, pattern, path, include, exclude, context, ignore_case, max_results)

    try:
        max_results = max(1, min(int(max_results), MAX_SEARCH_RESULTS))
        if len(pattern) > MAX_SEARCH_PATTERN_CHARS:
            return (
                f'Error: Pattern exceeds the {MAX_SEARCH_PATTERN_CHARS}-character limit'
            )
        try:
            search_path = _resolve_tool_path(path, allow_upload_root=True)
        except (ManagedUploadAccessError, PathEscapesRoot) as e:
            return f"Error: {e}"

        if not search_path.exists():
            return f"Error: Path not found: {path}"

        budget = _SearchBudget(time.monotonic() + MAX_SEARCH_SECONDS)
        results = []
        limits_hit: set[str] = set()
        flags = regex_engine.IGNORECASE if ignore_case else 0

        try:
            compiled_pattern = regex_engine.compile(pattern, flags)
        except regex_engine.error:
            pattern = regex_engine.escape(pattern)
            compiled_pattern = regex_engine.compile(pattern, flags)

        files_to_search = []

        if search_path.is_file():
            files_to_search = [search_path]
        else:
            enumerated_files = 0
            entries = _collect_search_entries(
                search_path,
                budget,
                recursive=True,
                exclude_directory=exclude,
            )
            for entry in entries:
                if entry.is_directory:
                    continue
                if enumerated_files >= MAX_SEARCH_FILES:
                    limits_hit.add(
                        f'{MAX_SEARCH_FILES}-file enumeration limit'
                    )
                    break
                enumerated_files += 1
                name = entry.path.name
                if include and not fnmatch.fnmatch(name, include):
                    continue
                if exclude and fnmatch.fnmatch(name, exclude):
                    continue
                files_to_search.append(entry.path)

        total_scanned_bytes = 0
        for file_path in files_to_search:
            if not budget.within_deadline():
                break
            try:
                file_size = file_path.stat().st_size
                if file_size > MAX_SEARCH_FILE_BYTES:
                    limits_hit.add(
                        f'{MAX_SEARCH_FILE_BYTES}-byte per-file limit'
                    )
                    continue
                remaining_total = MAX_SEARCH_TOTAL_BYTES - total_scanned_bytes
                if file_size > remaining_total:
                    limits_hit.add(
                        f'{MAX_SEARCH_TOTAL_BYTES}-byte total scan limit'
                    )
                    continue

                with open(file_path, 'rb') as f:
                    for (
                        line_num,
                        search_line,
                        display_line,
                        line_bytes,
                    ) in _bounded_search_lines(f, file_size, budget):
                        total_scanned_bytes += line_bytes
                        try:
                            matched = compiled_pattern.search(
                                search_line,
                                timeout=MAX_REGEX_MATCH_SECONDS,
                            )
                        except TimeoutError:
                            return (
                                'Error: regular expression timed out; '
                                'use a simpler or more specific pattern'
                            )
                        if matched:
                            results.append({
                                'file': str(file_path),
                                'line': line_num,
                                'content': display_line,
                            })
                            if len(results) >= max_results:
                                break
            except (OSError, UnicodeDecodeError):
                continue

            if len(results) >= max_results:
                break

        if budget.limit_reason:
            limits_hit.add(budget.limit_reason)
        limit_note = ''
        if limits_hit:
            limit_note = f"\n[Search limited by {', '.join(sorted(limits_hit))}]"
        if not results:
            return f"No matches found for: {pattern}{limit_note}"

        output = [f"Found {len(results)} match(es) for '{pattern}':\n"]
        for r in results:
            if context > 0:
                output.append(f"\n--- {r['file']} (line {r['line']}) ---")
            output.append(f"{r['file']}:{r['line']}: {r['content']}")

        return _hard_cap_output(
            '\n'.join(output) + limit_note,
            '[Output truncated; narrow the path/pattern or lower max_results]',
        )

    except Exception as e:
        return f"Error during search: {str(e)}"


def _glob_regex(pattern: str) -> re.Pattern[str]:
    """Compile a path glob: '**/' is any number of folders (none included),
    '*' and '?' stay within one folder, [..] is a character class."""
    pattern = pattern.replace('\\', '/')
    if pattern.startswith('./'):
        pattern = pattern[2:]
    out = []
    i = 0
    while i < len(pattern):
        if pattern.startswith('**/', i):
            out.append('(?:.*/)?')
            i += 3
        elif pattern.startswith('**', i):
            out.append('.*')
            i += 2
        elif pattern[i] == '*':
            out.append('[^/]*')
            i += 1
        elif pattern[i] == '?':
            out.append('[^/]')
            i += 1
        elif pattern[i] == '[':
            end = pattern.find(']', i + 1)
            if end == -1:
                out.append(re.escape(pattern[i]))
                i += 1
            else:
                body = pattern[i + 1:end]
                if body.startswith('!'):
                    body = '^' + body[1:]
                out.append(f'[{body}]')
                i = end + 1
        else:
            out.append(re.escape(pattern[i]))
            i += 1
    flags = re.IGNORECASE if os.name == 'nt' else 0
    return re.compile(''.join(out), flags)


@tool(category='filesystem')
def Glob(pattern: str, path: str = ".", recursive: bool = True, include_dirs: bool = False, max_results: int = 100):
    """Find files matching a glob pattern, similar to glob.

    Args:
        pattern (str): Glob pattern to match (e.g., "*.py", "**/*.js", "src/**/*.ts").
        path (str, optional): Directory to search in. Defaults to current directory.
        recursive (bool, optional): Search recursively. Defaults to True.
        include_dirs (bool, optional): Include directories in results. Defaults to False.
        max_results (int, optional): Maximum number of files to return. Defaults to 100.

    Returns:
        str: List of matching file paths, or error message

    Examples:
        - All Python files: Glob("*.py")
        - Recursive Python files: Glob("**/*.py", path="src")
        - TypeScript in src: Glob("*.ts", path="src")
    """
    if (sandbox := _sandbox()) is not None:
        if isinstance(sandbox, str):
            return sandbox
        from cognitrix.tools import sandbox_work as _sbw
        return _sbw.sb_glob(sandbox, pattern, path, include_dirs, max_results)
    try:
        max_results = max(1, min(int(max_results), MAX_SEARCH_RESULTS))
        if len(pattern) > MAX_GLOB_PATTERN_CHARS:
            return (
                'Error: Pattern exceeds the '
                f'{MAX_GLOB_PATTERN_CHARS}-character limit'
            )
        try:
            search_path = _resolve_tool_path(path, allow_upload_root=True)
        except (ManagedUploadAccessError, PathEscapesRoot) as e:
            return f"Error: {e}"

        if not search_path.exists():
            return f"Error: Directory not found: {path}"

        if not search_path.is_dir():
            return f"Error: Not a directory: {path}"

        budget = _SearchBudget(time.monotonic() + MAX_SEARCH_SECONDS)
        results = []
        limits_hit: set[str] = set()

        if '**' in pattern:
            recursive = True
        # A pattern with a '/' is matched against the path under the search
        # folder ('**/*.py', 'src/**/*.ts'); otherwise against the file name.
        path_pattern = _glob_regex(pattern) if '/' in pattern.replace('\\', '/') else None

        entries = _collect_search_entries(
            search_path,
            budget,
            recursive=recursive,
        )
        enumerated_candidates = 0
        for entry in entries:
            if entry.is_directory and not include_dirs:
                continue
            if enumerated_candidates >= MAX_SEARCH_FILES:
                limits_hit.add(
                    f'{MAX_SEARCH_FILES}-file enumeration limit'
                )
                break
            enumerated_candidates += 1
            if path_pattern is not None:
                try:
                    relative = entry.path.relative_to(search_path).as_posix()
                except ValueError:
                    relative = entry.path.name
                matched = path_pattern.fullmatch(relative) is not None
            else:
                matched = fnmatch.fnmatch(entry.path.name, pattern)
            if matched:
                results.append(str(entry.path))
            if len(results) >= max_results:
                break

        if budget.limit_reason:
            limits_hit.add(budget.limit_reason)
        limit_note = ''
        if limits_hit:
            limit_note = f"\n[Search limited by {', '.join(sorted(limits_hit))}]"

        if not results:
            return f"No files found matching: {pattern}{limit_note}"

        output = [f"Found {len(results)} file(s):\n"]
        for r in results:
            output.append(r)

        return _hard_cap_output(
            '\n'.join(output) + limit_note,
            '[Output truncated; narrow the path/pattern or lower max_results]',
        )

    except Exception as e:
        return f"Error during glob: {str(e)}"


def _clean_search_text(value: Any) -> str:
    """Convert provider snippets to plain, Unicode-preserving text."""
    return html.unescape(re.sub(r'<[^>]+>', '', str(value or ''))).strip()


_SEARCH_USER_AGENT = (
    'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 '
    '(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36'
)


def _format_search_results(query: str, results: list[dict[str, str]], max_results: int) -> str:
    if not results:
        return f'No results found for: {query}'
    output = [f"Search results for '{query}':\n"]
    for index, result in enumerate(results[:max_results], 1):
        title = _clean_search_text(result.get('title')) or 'No title'
        description = _clean_search_text(result.get('description')) or 'No description'
        url = str(result.get('url') or 'No URL').strip() or 'No URL'
        output.append(f'{index}. {title}')
        output.append(f'   {description}')
        output.append(f'   URL: {url}')
        output.append('')
    return '\n'.join(output)


_MAX_SEARCH_RESPONSE_BYTES = 2 * 1024 * 1024
_MAX_SEARCH_REDIRECTS = 5


class _SearchBodyTooLargeError(ValueError):
    """Raised when a search provider response exceeds ``_MAX_SEARCH_RESPONSE_BYTES``."""


class _SearchRedirectBlockedError(ValueError):
    """Raised when a search redirect targets a disallowed/private destination."""


def _unwrap_duckduckgo_url(raw_href: str) -> str:
    """Resolve DuckDuckGo redirect URLs (``//duckduckgo.com/l/?uddg=...``) cleanly."""
    from urllib.parse import parse_qs, unquote, urlparse

    href = html.unescape(str(raw_href or '').strip())
    if not href:
        return ''
    if href.startswith('//'):
        href = f'https:{href}'
    parsed = urlparse(href)
    host = (parsed.hostname or '').lower()
    is_ddg = host == 'duckduckgo.com' or host.endswith('.duckduckgo.com')
    if is_ddg and parsed.path.startswith('/l/'):
        uddg = parse_qs(parsed.query).get('uddg')
        if uddg and uddg[0]:
            target = unquote(uddg[0]).strip()
            if target.startswith(('http://', 'https://')):
                return target
        return ''
    if is_ddg and parsed.path.startswith('/y.js'):
        return ''
    if not href.startswith(('http://', 'https://')):
        return ''
    return href


def _safe_close_response(response: Any) -> None:
    close = getattr(response, 'close', None)
    if callable(close):
        try:
            close()
        except Exception:
            pass


def _fetch_search_response(
    url: str,
    *,
    params: dict[str, Any] | None,
    headers: dict[str, str],
    timeout: float = 15,
    check_public_redirects: bool = False,
    max_redirects: int | None = None,
):
    from urllib.parse import urljoin

    import requests

    hop_limit = _MAX_SEARCH_REDIRECTS if max_redirects is None else max_redirects
    current_url = url
    current_params = params
    for hop in range(hop_limit + 1):
        response = requests.get(
            current_url,
            params=current_params,
            headers=headers,
            timeout=timeout,
            allow_redirects=False,
            stream=True,
        )
        status_code = getattr(response, 'status_code', None)
        if status_code in (301, 302, 303, 307, 308):
            resp_headers = getattr(response, 'headers', None) or {}
            location = resp_headers.get('Location') or resp_headers.get('location') or ''
            _safe_close_response(response)
            if not location:
                return response
            if hop >= hop_limit:
                raise requests.exceptions.TooManyRedirects('Exceeded maximum search redirects.')
            next_url = urljoin(current_url, str(location).strip())
            if not next_url.startswith(('http://', 'https://')):
                raise _SearchRedirectBlockedError('redirect must be http or https')
            if check_public_redirects:
                from cognitrix.utils.webhooks import check_public_url

                reason = check_public_url(next_url, label='redirect', allow_private=False)
                if reason:
                    raise _SearchRedirectBlockedError(reason)
            current_url = next_url
            current_params = None
            continue
        return response
    raise requests.exceptions.TooManyRedirects('Exceeded maximum search redirects.')


def _read_bounded_search_body(response: Any, max_bytes: int | None = None) -> bytes | None:
    limit = _MAX_SEARCH_RESPONSE_BYTES if max_bytes is None else max_bytes
    resp_headers = getattr(response, 'headers', None) or {}
    content_length = resp_headers.get('Content-Length') or resp_headers.get('content-length')
    if content_length is not None:
        try:
            if int(str(content_length).strip()) > limit:
                _safe_close_response(response)
                raise _SearchBodyTooLargeError('Response Content-Length exceeds maximum allowed size.')
        except ValueError:
            pass
    iter_content = getattr(response, 'iter_content', None)
    if callable(iter_content):
        buf = bytearray()
        try:
            for chunk in iter_content(chunk_size=65536):
                if not chunk:
                    continue
                if isinstance(chunk, str):
                    chunk = chunk.encode('utf-8')
                buf.extend(chunk)
                if len(buf) > limit:
                    raise _SearchBodyTooLargeError('Response body exceeds maximum allowed size.')
        finally:
            _safe_close_response(response)
        return bytes(buf)
    raw_content = getattr(response, 'content', None)
    if isinstance(raw_content, (bytes, bytearray)):
        if len(raw_content) > limit:
            raise _SearchBodyTooLargeError('Response body exceeds maximum allowed size.')
        return bytes(raw_content)
    raw_text = getattr(response, 'text', None)
    if isinstance(raw_text, str):
        encoded = raw_text.encode('utf-8')
        if len(encoded) > limit:
            raise _SearchBodyTooLargeError('Response body exceeds maximum allowed size.')
        return encoded
    return None


def _parse_duckduckgo_html(markup: str, max_results: int) -> list[dict[str, str]]:
    """Extract ``[{title, description, url}]`` from DuckDuckGo HTML/Lite markup."""
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(markup or '', 'html.parser')
    results: list[dict[str, str]] = []
    seen_urls: set[str] = set()

    # Standard DuckDuckGo HTML blocks (.result / .web-result / .results_links).
    blocks = soup.select('.result, .web-result, .results_links')
    for block in blocks:
        link = block.select_one('a.result__a') or block.select_one('a.result-link')
        if link is None:
            continue
        url = _unwrap_duckduckgo_url(str(link.get('href') or ''))
        if not url or url in seen_urls:
            continue
        title = _clean_search_text(link.get_text(' ', strip=True))
        if not title:
            continue
        snippet_el = block.select_one('.result__snippet') or block.select_one('.result-snippet')
        snippet = _clean_search_text(snippet_el.get_text(' ', strip=True)) if snippet_el is not None else ''
        seen_urls.add(url)
        results.append({'title': title, 'description': snippet or 'No description', 'url': url})
        if len(results) >= max_results:
            return results

    # Fallback for DuckDuckGo Lite table markup where links and snippets sit in sibling rows.
    if not results:
        links = soup.select('a.result__a, a.result-link')
        snippets = soup.select('.result__snippet, .result-snippet')
        for idx, link in enumerate(links):
            url = _unwrap_duckduckgo_url(str(link.get('href') or ''))
            if not url or url in seen_urls:
                continue
            title = _clean_search_text(link.get_text(' ', strip=True))
            if not title:
                continue
            snippet = (
                _clean_search_text(snippets[idx].get_text(' ', strip=True))
                if idx < len(snippets)
                else ''
            )
            seen_urls.add(url)
            results.append({'title': title, 'description': snippet or 'No description', 'url': url})
            if len(results) >= max_results:
                break

    return results


def _searxng_search(query: str, max_results: int, base_url: str):
    import requests

    from cognitrix.swarms import fetch_cache

    result_count = max(1, min(max_results, 20))
    cache_key = f'searxng|{result_count}|{query}'
    kept = fetch_cache.get('search', cache_key)
    if kept is not None:
        return kept + _KEPT_NOTE

    clean_base = base_url.strip().rstrip('/')
    if not clean_base.startswith(('http://', 'https://')):
        return ToolOutcome.failure(
            'searxng_invalid_url',
            'COGNITRIX_SEARXNG_URL must start with http:// or https://.',
        )
    search_url = clean_base if clean_base.endswith('/search') else f'{clean_base}/search'
    try:
        response = _fetch_search_response(
            search_url,
            params={'q': query, 'format': 'json'},
            headers={'Accept': 'application/json', 'User-Agent': _SEARCH_USER_AGENT},
            timeout=15,
            check_public_redirects=False,
        )
        response.raise_for_status()
        body = _read_bounded_search_body(response)
        payload = json.loads(body.decode('utf-8', 'replace')) if body is not None else response.json()
        raw_results = payload.get('results', []) if isinstance(payload, dict) else []
    except _SearchBodyTooLargeError:
        return ToolOutcome.failure(
            'searxng_search_response_too_large',
            'SearXNG search response exceeded the maximum allowed size.',
        )
    except _SearchRedirectBlockedError:
        return ToolOutcome.failure(
            'searxng_search_redirect_error',
            'SearXNG redirected to an unsupported URL scheme.',
        )
    except requests.exceptions.HTTPError as exc:
        status = getattr(exc.response, 'status_code', None)
        suffix = f' (HTTP {status})' if status is not None else ''
        return ToolOutcome.failure(
            'searxng_search_http_error',
            f'SearXNG search request failed{suffix}.',
        )
    except requests.exceptions.RequestException:
        return ToolOutcome.failure(
            'searxng_search_request_error',
            'SearXNG search request failed due to a network error.',
        )
    except (TypeError, ValueError, AttributeError):
        return ToolOutcome.failure(
            'searxng_search_response_error',
            'SearXNG returned an invalid response.',
        )

    normalized = [
        {
            'title': item.get('title'),
            'description': item.get('content') or item.get('snippet') or item.get('description'),
            'url': item.get('url'),
        }
        for item in (raw_results or [])
        if isinstance(item, dict)
    ]
    text = _format_search_results(query, normalized, result_count)
    if normalized:
        fetch_cache.put('search', cache_key, text, title=query)
    return text


def _duckduckgo_search(query: str, max_results: int):
    import requests

    from cognitrix.swarms import fetch_cache

    result_count = max(1, min(max_results, 20))
    cache_key = f'ddg|{result_count}|{query}'
    kept = fetch_cache.get('search', cache_key)
    if kept is not None:
        return kept + _KEPT_NOTE

    try:
        response = _fetch_search_response(
            'https://html.duckduckgo.com/html/',
            params={'q': query},
            headers={
                'User-Agent': _SEARCH_USER_AGENT,
                'Accept': 'text/html,application/xhtml+xml',
            },
            timeout=15,
            check_public_redirects=True,
        )
        if getattr(response, 'status_code', None) == 202:
            _safe_close_response(response)
            return ToolOutcome.failure(
                'duckduckgo_search_rate_limited',
                'DuckDuckGo rate-limited or challenged the search request (HTTP 202).',
                retryable=True,
            )
        response.raise_for_status()
        body = _read_bounded_search_body(response)
        encoding = getattr(response, 'encoding', None) or 'utf-8'
        markup = body.decode(encoding, 'replace') if body is not None else str(getattr(response, 'text', '') or '')
        parsed = _parse_duckduckgo_html(markup, result_count)
    except _SearchRedirectBlockedError as exc:
        return ToolOutcome.failure(
            'duckduckgo_search_redirect_blocked',
            f'DuckDuckGo redirect blocked: {exc}',
        )
    except _SearchBodyTooLargeError:
        return ToolOutcome.failure(
            'duckduckgo_search_response_too_large',
            'DuckDuckGo search response exceeded the maximum allowed size.',
        )
    except requests.exceptions.HTTPError as exc:
        status = getattr(exc.response, 'status_code', None)
        suffix = f' (HTTP {status})' if status is not None else ''
        return ToolOutcome.failure(
            'duckduckgo_search_http_error',
            f'DuckDuckGo search request failed{suffix}.',
        )
    except requests.exceptions.RequestException:
        return ToolOutcome.failure(
            'duckduckgo_search_request_error',
            'DuckDuckGo search request failed due to a network error.',
        )
    except Exception:
        return ToolOutcome.failure(
            'duckduckgo_search_response_error',
            'DuckDuckGo returned an unreadable response.',
        )

    text = _format_search_results(query, parsed, result_count)
    if parsed:
        fetch_cache.put('search', cache_key, text, title=query)
    return text


def _keyless_web_search(query: str, max_results: int):
    """Fallback web search when Brave/Tavily API keys are not configured:
    self-hosted SearXNG if ``COGNITRIX_SEARXNG_URL`` is set, else DuckDuckGo HTML."""
    searxng_url = str(app_setting('COGNITRIX_SEARXNG_URL', '') or '').strip()
    if searxng_url:
        return _searxng_search(query, max_results, searxng_url)
    return _duckduckgo_search(query, max_results)


@tool(category='web', retryable=False, max_attempts=1)
def Search(query: str, max_results: int = 10):
    """Search the web for current information using the Brave Search API (or keyless SearXNG / DuckDuckGo fallback).

    Args:
        query (str): The search query.
        max_results (int): Maximum number of results, from 1 to 20.

    Returns:
        str: Search results with titles, descriptions, and URLs.
    """
    import requests

    from cognitrix.swarms import fetch_cache

    api_key = settings.brave_search_api_key
    if not api_key:
        return _keyless_web_search(query, max_results)

    kept = fetch_cache.get('search', f'brave|{max_results}|{query}')
    if kept is not None:
        return kept + _KEPT_NOTE

    result_count = max(1, min(max_results, 20))
    try:
        response = requests.get(
            'https://api.search.brave.com/res/v1/web/search',
            params={'q': query, 'count': result_count},
            headers={
                'Accept': 'application/json',
                'X-Subscription-Token': api_key,
            },
            timeout=15,
        )
        response.raise_for_status()
        results = response.json().get('web', {}).get('results', [])
    except requests.exceptions.HTTPError as exc:
        status = getattr(exc.response, 'status_code', None)
        suffix = f' (HTTP {status})' if status is not None else ''
        return ToolOutcome.failure(
            'brave_search_http_error',
            f'Brave Search request failed{suffix}.',
        )
    except requests.exceptions.RequestException:
        return ToolOutcome.failure(
            'brave_search_request_error',
            'Brave Search request failed due to a network error.',
        )
    except (TypeError, ValueError):
        return ToolOutcome.failure(
            'brave_search_response_error',
            'Brave Search returned an invalid response.',
        )

    if not results:
        return f'No results found for: {query}'

    text = _format_search_results(query, results, result_count)
    fetch_cache.put('search', f'brave|{max_results}|{query}', text, title=query)
    return text


# Said under a page or search a teammate in the same swarm already fetched.
_KEPT_NOTE = '\n\n(Fetched earlier by another worker of this swarm; this is the saved copy.)'


@tool(category='web', retryable=False, max_attempts=1)
def Tavily_Search(query: str, max_results: int = 10):
    """Search the web for information using Tavily API (or keyless SearXNG / DuckDuckGo fallback).

    Args:
        query (str): The search query.
        max_results (int, optional): Maximum number of results. Defaults to 10.

    Returns:
        str: Search results with titles, content, and URLs, or error message
    """
    api_key = settings.tavily_api_key or None
    if not api_key:
        return _keyless_web_search(query, max_results)

    try:
        # Lazy import: tavily (and its transitive cohere dep) added ~0.7s+ to
        # every startup but is only needed when the Search tool actually runs.
        from tavily import TavilyClient

        from cognitrix.swarms import fetch_cache

        kept = fetch_cache.get('search', f'tavily|{max_results}|{query}')
        if kept is not None:
            return kept + _KEPT_NOTE
        client = TavilyClient(api_key=api_key)
        results = client.search(query=query, max_results=max_results)

        if not results or "results" not in results:
            return f"No results found for: {query}"

        search_results = results["results"]
        output = [f"Search results for '{query}':\n"]
        for i, result in enumerate(search_results, 1):
            output.append(f"{i}. {result.get('title', 'No title')}")
            output.append(f"   {result.get('content', 'No description')[:200]}...")
            output.append(f"   URL: {result.get('url', 'No URL')}")
            output.append("")

        text = '\n'.join(output)
        fetch_cache.put('search', f'tavily|{max_results}|{query}', text, title=query)
        return text

    except Exception as exc:
        status = getattr(getattr(exc, 'response', None), 'status_code', None)
        suffix = f' (HTTP {status})' if status is not None else ''
        return ToolOutcome.failure(
            'tavily_search_error',
            f'Tavily Search request failed{suffix}.',
        )


def _page_text(url: str, kept: str, max_length: int) -> str:
    """A fetched page as WebFetch returns it, cut to ``max_length``."""
    try:
        data = json.loads(kept)
        text, tail = str(data.get('text') or ''), str(data.get('tail') or '')
    except (ValueError, AttributeError):
        text, tail = kept, ''
    if len(text) > max_length:
        text = text[:max_length] + '\n... (truncated)'
    return f"URL: {url}\n\n{text}{tail}"


@tool(category='web')
def WebFetch(url: str, max_length: int = 5000, include_images: bool = False):
    """Fetch and extract content from web pages.

    Args:
        url (str): The URL to fetch content from.
        max_length (int, optional): Maximum characters to return. Defaults to 5000.
        include_images (bool, optional): Include image URLs in the output. Defaults to False.

    Returns:
        str: Extracted text content from the web page, or error message

    Examples:
        - Fetch a page: WebFetch("https://example.com")
        - Longer content: WebFetch("https://example.com", max_length=10000)
    """
    try:
        from urllib.parse import urljoin

        import requests
        from bs4 import BeautifulSoup

        from cognitrix.swarms import fetch_cache
        from cognitrix.utils.webhooks import check_public_url

        key = f'{url}|{bool(include_images)}'
        # A kept copy only for a URL that is public now (the policy and DNS of
        # this moment, not of when a teammate fetched it).
        if fetch_cache.current.get() and not check_public_url(url, label='URL'):
            kept = fetch_cache.get('page', key)
            if kept is not None:
                return _page_text(url, kept, max_length) + _KEPT_NOTE

        headers = {
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36'
        }
        # Block internal addresses (the app itself, cloud metadata, the LAN),
        # re-checking every redirect hop so a public URL can't bounce there.
        allow_private = app_setting('COGNITRIX_WEBFETCH_ALLOW_PRIVATE', '').strip().lower() in ('1', 'true', 'yes')
        current = url
        # Only a page reached through public addresses alone is shared with
        # teammates: with private fetches allowed, each hop is checked as public too.
        public = True
        for _hop in range(6):
            reason = check_public_url(
                current, label='URL', allow_private=allow_private,
                allow_env='COGNITRIX_WEBFETCH_ALLOW_PRIVATE',
            )
            if reason:
                return f"Error fetching URL: {reason}"
            if allow_private and public and fetch_cache.current.get():
                public = not check_public_url(current, label='URL')
            response = requests.get(current, timeout=15, headers=headers, allow_redirects=False)
            if response.is_redirect and response.headers.get('location'):
                current = urljoin(current, response.headers['location'])
                continue
            break
        else:
            return "Error fetching URL: too many redirects"
        response.raise_for_status()

        soup = BeautifulSoup(response.text, 'html.parser')

        # Keep where links go, so the model can follow them instead of
        # guessing URLs. Collected before nav/header are dropped.
        links: list[str] = []
        seen_links: set[str] = set()
        for a in soup.find_all('a', href=True):
            href = urljoin(current, a['href'])
            label = a.get_text(' ', strip=True) or href
            if href.startswith(('http://', 'https://')) and href not in seen_links:
                seen_links.add(href)
                links.append(f'- {label[:80]}: {href}')
            a.replace_with(f'{label} ({href})' if label != href else href)
        scripts_present = bool(soup.find('script'))

        for script in soup(['script', 'style', 'nav', 'footer', 'header']):
            script.decompose()

        title = (soup.title.get_text(' ', strip=True) if soup.title else '')[:120]
        text = soup.get_text(separator='\n', strip=True)

        lines = [line.strip() for line in text.split('\n')]
        text = '\n'.join(line for line in lines if line)

        tail = ''
        if links:
            tail += '\n\nLinks on this page:\n' + '\n'.join(links[:60])
        if scripts_present and len(text) < 200:
            tail += ('\n\nNote: this page builds its content with JavaScript, which WebFetch does not run. '
                     'Use a browser tool to read it.')

        if include_images:
            images = [img.get('src') or img.get('data-src') for img in soup.find_all('img')]
            images = [img for img in images if img]
            if images:
                tail += f'\n\nImages found: {", ".join(images[:10])}'

        # The whole page is kept for teammates (who may ask for more of it).
        # A page too long to keep whole is not kept at all: a shortened copy
        # would look complete to the next reader.
        room = fetch_cache.MAX_TEXT // 3
        if public and len(text) <= room and len(tail) <= room // 4:
            fetch_cache.put('page', key, json.dumps({'text': text, 'tail': tail}, ensure_ascii=False), title=title)
        return _page_text(url, json.dumps({'text': text, 'tail': tail}), max_length)

    except requests.exceptions.RequestException as e:
        return f"Error fetching URL: {str(e)}"
    except Exception as e:
        return f"Error processing page: {str(e)}"


# --- Desktop control -------------------------------------------------------
# Screenshots are scaled down before the model sees them (vision models
# downsample big images anyway, and full-HD frames cost ~2-3k tokens each).
# The model then clicks in screenshot coordinates; we scale back to the screen.
_SHOT_MAX_W, _SHOT_MAX_H = 1280, 800
_screen_scale: float = 1.0
# Images from the current tool round (screenshots, MCP image blocks). The
# session opens a collection per round and adds them to its own chat after the
# tool results. A context variable keeps concurrent chats apart.
class _ImageCollection(list):
    """Images queued during a tool round, preserving per-tool-call attribution."""

    def __init__(self) -> None:
        super().__init__()
        self.by_source: dict[Any, list[str]] = {}
        self.unattributed: list[str] = []


_round_images: contextvars.ContextVar[list[str] | None] = contextvars.ContextVar(
    'round_images', default=None
)
_current_image_source: contextvars.ContextVar[Any] = contextvars.ContextVar(
    'current_image_source', default=None
)

# Gemini models give image coordinates on a 0-1000 grid whatever they are
# told, so for them we ask for that grid and convert it. Set per tool round.
coords_normalized: contextvars.ContextVar[bool] = contextvars.ContextVar(
    'coords_normalized', default=False
)
_shot_size: tuple[int, int] = (_SHOT_MAX_W, _SHOT_MAX_H)


def start_image_collection() -> tuple[contextvars.Token, list[str]]:
    """Collect images queued by this tool round. Pass the token to
    ``end_image_collection`` when the round ends."""
    images: list[str] = _ImageCollection()
    return _round_images.set(images), images


def end_image_collection(token: contextvars.Token) -> None:
    _round_images.reset(token)


def set_image_source(source: Any) -> contextvars.Token:
    """Tag images queued in the current execution context with their producing
    tool-call identity (typically the batch index in ``call_tools``)."""
    return _current_image_source.set(source)


def reset_image_source(token: contextvars.Token) -> None:
    _current_image_source.reset(token)


def queue_image(data_uri: str) -> bool:
    """Show an image to the model after this round's tool results. False when
    no session is collecting (the image can't be shown)."""
    images = _round_images.get()
    if images is None:
        return False
    images.append(data_uri)
    by_source = getattr(images, 'by_source', None)
    if isinstance(by_source, dict):
        source = _current_image_source.get()
        if source is not None:
            by_source.setdefault(source, []).append(data_uri)
        else:
            unattributed = getattr(images, 'unattributed', None)
            if isinstance(unattributed, list):
                unattributed.append(data_uri)
    return True


def _to_screen(x: int, y: int) -> tuple[int, int]:
    if coords_normalized.get():
        x = float(x) / 1000 * _shot_size[0]
        y = float(y) / 1000 * _shot_size[1]
    return int(round(float(x) * _screen_scale)), int(round(float(y) * _screen_scale))


def _screen_refusal(computer: str):
    """The full-screen tools act on this machine's own screen, which is the
    person's computer: only when they asked for it by name. All other
    computer work happens on the agent's own sandboxed computer."""
    from cognitrix.computer import PERSON, which_computer
    from cognitrix.computer.sandbox.client import sandbox_mode
    from cognitrix.tools.utils import ToolOutcome

    if which_computer(computer) != PERSON:
        return ToolOutcome.failure(
            'not_your_computer', "This tool works on the person's own screen. Do computer work on your own computer "
            'with list_windows, open_app, look_at_window and the other window tools. Only if the person explicitly '
            "asked you to use their computer, call again with computer='person'.")
    if sandbox_mode() == 'fly':
        return ToolOutcome.failure('unsupported', "This server can't reach the person's own computer. Use the "
                                   'window tools on your own computer instead.')
    return None


@tool(category='system')
def take_screenshot(computer: str = 'agent'):
    """Take a screenshot of the screen. The image is shown to you right after this
    tool's result. Give click coordinates in that image's pixels.
    Args:
        computer (str, optional): Must be 'person': these tools only reach the person's own screen, so use
            them only when the person explicitly asked you to work on their computer.
    """
    if (refused := _screen_refusal(computer)) is not None:
        return refused
    global _screen_scale, _shot_size
    import base64
    import io

    shot = _grab_screen().convert('RGB')
    w, h = shot.size
    _screen_scale = max(w / _SHOT_MAX_W, h / _SHOT_MAX_H, 1.0)
    if _screen_scale > 1.0:
        shot = shot.resize((round(w / _screen_scale), round(h / _screen_scale)))
    try:
        cx, cy = _pyautogui().position()
        cursor = f' Mouse pointer at ({round(cx / _screen_scale)}, {round(cy / _screen_scale)}).'
    except Exception:
        cursor = ''
    _shot_size = shot.size
    buf = io.BytesIO()
    shot.save(buf, format='PNG')
    if not queue_image('data:image/png;base64,' + base64.b64encode(buf.getvalue()).decode()):
        return 'Screenshot taken, but this chat cannot show images.'
    if coords_normalized.get():
        return ('Screenshot taken. It is attached as the next image. Give click x and y on a 0-1000 grid '
                '(0,0 is the top-left corner, 1000,1000 the bottom-right), like your usual image coordinates.')
    return (f'Screenshot taken: {shot.size[0]}x{shot.size[1]} pixels.{cursor} It is attached as the next image. '
            f'Give x and y as pixels in this image (x from 0 to {shot.size[0] - 1}, y from 0 to {shot.size[1] - 1}), '
            'not as 0-1000 normalized values.')


def _legacy_safety_gate(
    action: str,
    *,
    text: str = '',
    point: tuple[int, int] | None = None,
    approved: bool = False,
):
    """Route legacy full-screen tools through cognitrix.computer.safety."""
    from cognitrix.computer import safety
    from cognitrix.computer.safety import MouseTakeoverDetector
    from cognitrix.tools.tool import run_on_calling_loop
    from cognitrix.tools.utils import ToolOutcome

    window_title = ''
    try:
        from cognitrix.computer import get_driver

        drv = get_driver()
        backend = getattr(drv, 'backend', None)
        if backend is not None and callable(getattr(backend, 'foreground', None)) and callable(getattr(backend, 'window', None)):
            fg = backend.foreground()
            win = backend.window(fg) if fg else None
            if win is not None:
                window_title = str(getattr(win, 'title', '') or '')
    except Exception:
        window_title = ''

    decision = safety.evaluate_action(action, text=text, window_title=window_title)
    if decision.verdict == 'allow':
        return None

    sx = int(point[0]) if point is not None else None
    sy = int(point[1]) if point is not None else None
    timeout = max(30.0, float(decision.countdown_s) + 15.0)
    result = run_on_calling_loop(
        safety.gate_action(
            decision,
            escalate_check=lambda _d: bool(approved),
            takeover_check=MouseTakeoverDetector(cursor_pos=_pyautogui().position),
            label=action,
            x=sx,
            y=sy,
        ),
        timeout=timeout,
    )
    if result.allowed:
        return None
    if result.verdict == 'block':
        return ToolOutcome.failure('safety_blocked', result.reason or decision.reason)
    if result.cancelled or result.taken_over or result.verdict == 'countdown':
        return ToolOutcome.failure('safety_cancelled', result.reason or 'Action cancelled.')
    if result.verdict == 'escalate' or result.escalated:
        msg = result.reason or (
            f'{decision.reason} Explicit human approval is required before performing this action.'
        )
        return ToolOutcome.failure('safety_escalated', msg)
    return ToolOutcome.failure('safety_blocked', result.reason or decision.reason)


@tool(category='system')
def text_input(text: str, computer: str = 'agent', *, approved: bool = False):
    """Type text at the current keyboard focus (click the field first).
    Args:
        text (str): Text to type.
        computer (str, optional): Must be 'person': these tools only reach the person's own screen, so use
            them only when the person explicitly asked you to work on their computer.
    """
    if (refused := _screen_refusal(computer)) is not None:
        return refused
    if (blocked := _legacy_safety_gate('text_input', text=text, approved=approved)) is not None:
        return blocked
    _pyautogui().write(text, 0.02)
    return 'Text typed'


@tool(category='system')
def key_press(key: str, computer: str = 'agent', *, approved: bool = False):
    """Press one key, e.g. enter, tab, esc, backspace, up, down, pagedown, f5.
    Args:
        key (str): Name of the key.
        computer (str, optional): Must be 'person': these tools only reach the person's own screen, so use
            them only when the person explicitly asked you to work on their computer.
    """
    if (refused := _screen_refusal(computer)) is not None:
        return refused
    if (blocked := _legacy_safety_gate('key_press', text=key, approved=approved)) is not None:
        return blocked
    _pyautogui().press(key.lower())
    return f'Pressed {key}'


@tool(category='system')
def hot_key(hotkeys: list, computer: str = 'agent', *, approved: bool = False):
    """Press keys together, e.g. ["ctrl", "l"] or ["alt", "tab"].
    Args:
        hotkeys (list): Keys to press together.
        computer (str, optional): Must be 'person': these tools only reach the person's own screen, so use
            them only when the person explicitly asked you to work on their computer.
    """
    if (refused := _screen_refusal(computer)) is not None:
        return refused
    chord = '+'.join(str(k).lower() for k in hotkeys)
    if (blocked := _legacy_safety_gate('hot_key', text=chord, approved=approved)) is not None:
        return blocked
    _pyautogui().hotkey(*[str(k).lower() for k in hotkeys])
    return f"Pressed {'+'.join(str(k) for k in hotkeys)}"


@tool(category='system')
def mouse_click(x: int, y: int, computer: str = 'agent', *, approved: bool = False):
    """Left-click at (x, y) in the latest screenshot's coordinates.
    Args:
        x (int): X coordinate in the screenshot.
        y (int): Y coordinate in the screenshot.
        computer (str, optional): Must be 'person': these tools only reach the person's own screen, so use
            them only when the person explicitly asked you to work on their computer.
    """
    if (refused := _screen_refusal(computer)) is not None:
        return refused
    sx, sy = _to_screen(x, y)
    if (blocked := _legacy_safety_gate('mouse_click', point=(sx, sy), approved=approved)) is not None:
        return blocked
    _pyautogui().click(sx, sy)
    return f'Clicked at ({x}, {y})'


@tool(category='system')
def mouse_double_click(x: int, y: int, computer: str = 'agent', *, approved: bool = False):
    """Double-click at (x, y) in the latest screenshot's coordinates.
    Args:
        x (int): X coordinate in the screenshot.
        y (int): Y coordinate in the screenshot.
        computer (str, optional): Must be 'person': these tools only reach the person's own screen, so use
            them only when the person explicitly asked you to work on their computer.
    """
    if (refused := _screen_refusal(computer)) is not None:
        return refused
    sx, sy = _to_screen(x, y)
    if (blocked := _legacy_safety_gate('mouse_double_click', point=(sx, sy), approved=approved)) is not None:
        return blocked
    _pyautogui().doubleClick(sx, sy)
    return f'Double-clicked at ({x}, {y})'


@tool(category='system')
def mouse_right_click(x: int, y: int, computer: str = 'agent', *, approved: bool = False):
    """Right-click at (x, y) in the latest screenshot's coordinates.
    Args:
        x (int): X coordinate in the screenshot.
        y (int): Y coordinate in the screenshot.
        computer (str, optional): Must be 'person': these tools only reach the person's own screen, so use
            them only when the person explicitly asked you to work on their computer.
    """
    if (refused := _screen_refusal(computer)) is not None:
        return refused
    sx, sy = _to_screen(x, y)
    if (blocked := _legacy_safety_gate('mouse_right_click', point=(sx, sy), approved=approved)) is not None:
        return blocked
    _pyautogui().rightClick(sx, sy)
    return f'Right-clicked at ({x}, {y})'


@tool(category='system')
def mouse_middle_click(x: int, y: int, computer: str = 'agent', *, approved: bool = False):
    """Middle-click at (x, y) in the latest screenshot's coordinates.
    Args:
        x (int): X coordinate in the screenshot.
        y (int): Y coordinate in the screenshot.
        computer (str, optional): Must be 'person': these tools only reach the person's own screen, so use
            them only when the person explicitly asked you to work on their computer.
    """
    if (refused := _screen_refusal(computer)) is not None:
        return refused
    sx, sy = _to_screen(x, y)
    if (blocked := _legacy_safety_gate('mouse_middle_click', point=(sx, sy), approved=approved)) is not None:
        return blocked
    _pyautogui().middleClick(sx, sy)
    return f'Middle-clicked at ({x}, {y})'


@tool(category='system')
def mouse_move(x: int, y: int, computer: str = 'agent'):
    """Move the mouse pointer to (x, y) in the latest screenshot's coordinates.
    Args:
        x (int): X coordinate in the screenshot.
        y (int): Y coordinate in the screenshot.
        computer (str, optional): Must be 'person': these tools only reach the person's own screen, so use
            them only when the person explicitly asked you to work on their computer.
    """
    if (refused := _screen_refusal(computer)) is not None:
        return refused
    sx, sy = _to_screen(x, y)
    if (blocked := _legacy_safety_gate('mouse_move', point=(sx, sy))) is not None:
        return blocked
    _pyautogui().moveTo(sx, sy)
    return f'Moved mouse to ({x}, {y})'


@tool(category='system')
def mouse_drag(from_x: int, from_y: int, to_x: int, to_y: int, button: str = 'left',
               duration_ms: int = 300, computer: str = 'agent', *, approved: bool = False):
    """Drag the mouse pointer from (from_x, from_y) to (to_x, to_y) in the latest screenshot's coordinates.
    Args:
        from_x (int): Starting X coordinate in the screenshot.
        from_y (int): Starting Y coordinate in the screenshot.
        to_x (int): Ending X coordinate in the screenshot.
        to_y (int): Ending Y coordinate in the screenshot.
        button (str, optional): Mouse button: left, right or middle. Default left.
        duration_ms (int, optional): Drag duration in milliseconds (default 300).
        computer (str, optional): Must be 'person': these tools only reach the person's own screen, so use
            them only when the person explicitly asked you to work on their computer.
    """
    if (refused := _screen_refusal(computer)) is not None:
        return refused
    btn = (button or 'left').strip().lower()
    if btn not in ('left', 'right', 'middle'):
        from cognitrix.tools.utils import ToolOutcome
        return ToolOutcome.failure('invalid_arguments', "button must be 'left', 'right', or 'middle'.")
    fx, fy = _to_screen(from_x, from_y)
    tx, ty = _to_screen(to_x, to_y)
    if (blocked := _legacy_safety_gate('mouse_drag', point=(fx, fy), approved=approved)) is not None:
        return blocked
    pg = _pyautogui()
    pg.moveTo(fx, fy)
    clamped_ms = max(0, min(10_000, int(duration_ms)))
    pg.dragTo(tx, ty, duration=clamped_ms / 1000.0, button=btn)
    return f'Dragged {btn} from ({from_x}, {from_y}) to ({to_x}, {to_y})'


@tool(category='system')
def mouse_scroll(x: int, y: int, amount: int, direction: str = 'vertical', computer: str = 'agent'):
    """Scroll with the mouse wheel over (x, y). Positive amount scrolls up/right, negative down/left.
    Args:
        x (int): X coordinate in the screenshot.
        y (int): Y coordinate in the screenshot.
        amount (int): Wheel clicks; about 3 per screenful of text.
        direction (str, optional): 'vertical' (default), 'horizontal', 'up', 'down', 'left', or 'right'.
        computer (str, optional): Must be 'person': these tools only reach the person's own screen, so use
            them only when the person explicitly asked you to work on their computer.
    """
    if (refused := _screen_refusal(computer)) is not None:
        return refused
    sx, sy = _to_screen(x, y)
    if (blocked := _legacy_safety_gate('mouse_scroll', point=(sx, sy))) is not None:
        return blocked
    dir_norm = (direction or 'vertical').strip().lower()
    amt = int(amount)
    pg = _pyautogui()
    if dir_norm in ('horizontal', 'left', 'right'):
        if dir_norm == 'left':
            amt = -abs(amt)
        elif dir_norm == 'right':
            amt = abs(amt)
        pg.hscroll(amt, x=sx, y=sy)
    else:
        if dir_norm == 'down':
            amt = -abs(amt)
        elif dir_norm == 'up':
            amt = abs(amt)
        pg.scroll(amt, x=sx, y=sy)
    return f'Scrolled {amount} {dir_norm} at ({x}, {y})'


@tool(category='system')
async def list_agents(*, parent: Any | None = None):
    """List the saved agents available to delegate tasks to (e.g. with call_agent).

    Returns:
        str: Each agent's name, provider/model, and a short description.
    """
    from cognitrix.agents import Agent  # noqa: WPS433
    from cognitrix.agents.access import can_view  # noqa: WPS433

    authority = current_execution_context()
    candidates = list(await Agent.list_agents())  # type: ignore[attr-defined]
    # Sub-agents made with create_agent are saved under the calling agent, so
    # include them too: otherwise an agent can't see what it just created.
    if parent is not None and getattr(parent, 'id', None):
        seen = {str(getattr(a, 'id', '')) for a in candidates}
        candidates.extend(
            a for a in await Agent.list_agents(parent_id=parent.id)  # type: ignore[attr-defined]
            if str(getattr(a, 'id', '')) not in seen
        )
    agents = [
        agent
        for agent in candidates
        if authority.agent_allowed(str(getattr(agent, 'id', '')))
        and can_view(agent, authority.user_id)
    ]
    if not agents:
        return "No agents found."

    lines = [f"{len(agents)} agent(s):"]
    for a in agents:
        llm = getattr(a, 'llm', None)
        provider = getattr(llm, 'provider', '') or '?'
        model = getattr(llm, 'model', '') or '?'
        desc = ' '.join((getattr(a, 'description', '') or a.system_prompt or '').split())
        # A description is at most 300 characters (the agent form's limit);
        # a prompt standing in for one is cut much shorter.
        limit = 300 if getattr(a, 'description', '') else 160
        if len(desc) > limit:
            desc = desc[:limit] + '…'
        line = f"- {a.name} [{provider}/{model}]"
        if desc:
            line += f" — {desc}"
        lines.append(line)
    return '\n'.join(lines)

# Delegation depth for call_agent: bounds agent->agent recursion (A calls B
# calls A ...). Context-local so concurrent turns don't share a counter.
_CALL_AGENT_DEPTH = contextvars.ContextVar('call_agent_depth', default=0)
MAX_AGENT_CALL_DEPTH = 3


async def _helper_chat(authority, agent, parent, folders: tuple[Any, ...] = ()):
    """A new saved chat for a Call Agent helper, owned by the person the
    calling turn works for, so they can find it in their chat list (Recent
    and By agent) and read what the helper did.

    None (the helper runs unsaved) for API-key callers, turns with no
    signed-in person, and calls from an incognito chat. Every call gets its
    own fresh chat, so nothing is shared across people or conversations.
    ``folders`` are the caller's working folders, which the helper works in
    too: the chat shows them. The chat also joins the caller's project and
    keeps its computer (the sandbox switch or a paired PC), so the project's
    instructions, knowledge and shared sandbox apply to the helper as well.
    """
    if authority.restricted or not authority.user_id:
        return None
    from cognitrix.sessions import agent_chats  # noqa: WPS433
    from cognitrix.sessions.base import Session  # noqa: WPS433
    from cognitrix.tools.chats import (  # noqa: WPS433
        _browser_of,
        _computer_of,
        _project_of,
        _sandbox_switch,
        _shared_folders,
        _work_as,
    )

    current = await Session.get(authority.session_id) if authority.session_id else None
    if current is not None and getattr(current, 'incognito', False):
        return None
    started_by = {
        'agent_id': str(getattr(parent, 'id', '') or authority.agent_id or ''),
        'agent_name': str(getattr(parent, 'name', '') or 'An agent'),
        'session_id': str(current.id) if current is not None else None,
        'depth': agent_chats.depth_of(current) + 1 if current is not None else 1,
        'report_back': False,
        'via': 'call_agent',
        **_work_as(authority, current, agent),
        **_browser_of(authority),
    }
    return await agent_chats.create_chat(
        str(authority.user_id), agent, started_by,
        folders=_shared_folders(current, authority) if folders else None,
        computer=_computer_of(current, authority), project_id=_project_of(current),
        extra=_sandbox_switch(current, authority, parent, agent))


# How long Call Agent waits by default, and at most, before it gives up on
# an answer. Longer work belongs in hand-off mode.
CALL_AGENT_WAIT_MINUTES = 10
CALL_AGENT_MAX_WAIT_MINUTES = 30
# The whole-turn cap of a handed-off helper (background chat turns default to
# the much shorter API chat timeout).
HANDOFF_TURN_SECONDS = 3600.0
_CALL_AGENT_MODES = ('wait', 'handoff')
_MINUTE = 60.0


def _wait_seconds(wait_minutes: float) -> float:
    """How long wait mode waits: a little under the app's limit on any one
    tool call, if there is one, so Call Agent stops the helper itself and
    can pass on what it wrote so far."""
    seconds = wait_minutes * _MINUTE
    try:
        from cognitrix.agents.base import tool_timeout_seconds  # noqa: WPS433

        limit = tool_timeout_seconds()
    except Exception:
        limit = None
    if limit:
        seconds = min(seconds, max(limit - 15.0, limit * 0.9))
    return seconds


async def _handoff_chat(authority):
    """The caller's saved chat that a handed-off answer can come back to,
    and '' — or None and why hand-off isn't possible from this turn."""
    from cognitrix.sessions import agent_chats  # noqa: WPS433
    from cognitrix.sessions.base import Session  # noqa: WPS433

    if authority.restricted or not authority.user_id:
        return None, 'only a signed-in person\'s chat can receive the answer later'
    if getattr(authority, 'read_only', False) or getattr(authority, 'device_read_only', False):
        return None, 'this turn may only look, so it cannot hand off background chats'
    if authority.task_id or not authority.session_id:
        return None, 'this turn has no chat for the answer to come back to'
    current = await Session.get(authority.session_id)
    if current is None:
        return None, 'this turn has no chat for the answer to come back to'
    if getattr(current, 'incognito', False):
        return None, 'this is an incognito chat'
    if getattr(current, 'group_chat', False):
        return None, 'group chats cannot receive handed-off answers'
    if agent_chats.running_agent_chats(str(authority.user_id)) >= agent_chats.max_running():
        return None, f'{agent_chats.max_running()} agent chats are already working'
    return current, ''


def _handoff_report(name: str, chat_id: str, status: str, reply: str) -> str:
    from cognitrix.sessions.agent_chats import MESSAGE_MAX_CHARS, REPORT_PREFIX  # noqa: WPS433

    if status == 'complete':
        body = reply[:MESSAGE_MAX_CHARS] or '(no answer)'
        return (f'{REPORT_PREFIX}{name} (agent) finished the job you handed off with Call Agent '
                f'(chat id {chat_id}):\n\n{body}\n\n'
                'Carry on with what you were doing, using this result.')
    what = 'was stopped' if status == 'stopped' else 'failed'
    return (f'{REPORT_PREFIX}The job you handed off to {name} with Call Agent (chat id {chat_id}) {what} '
            'before it finished. Its chat shows how far it got. Tell the person if it matters.')


async def _deliver_handoff_report(
    user_key: str,
    caller_agent_id: str,
    caller_id: str,
    agent_name: str,
    sid: str,
    status: str,
    reply: str,
    caller_limit: str = '',
    *,
    recoverable: bool = True,
) -> None:
    from cognitrix.sessions import agent_chats  # noqa: WPS433
    from cognitrix.sessions import resume as chat_resume
    from cognitrix.teams.group_chat import _strip_think  # noqa: WPS433

    if recoverable and status != 'complete' and chat_resume.is_shutting_down():
        return  # interrupted by the engine stopping: its lease is picked up after restart
    text = _handoff_report(agent_name, sid, status, _strip_think(reply or '').strip())
    try:
        outcome = await agent_chats.deliver_report(
            user_key, caller_agent_id, caller_id, text, sender=agent_name, caller_limit=caller_limit)
    except Exception:
        logger.exception('Could not hand the answer of chat %s back to chat %s', sid, caller_id)
        outcome = 'dropped'
    if outcome == 'dropped':
        await agent_chats._alert_once(
            user_key, caller_id, f'{agent_name} finished a handed-off job',
            'The chat that asked for it was busy. Open it and ask for the result.')


def _can_recover_handoff(child_context) -> bool:
    """True when ``child_context`` carries no unpersisted restrictions that
    restart recovery would drop."""
    if child_context is None:
        return True
    if (
        getattr(child_context, 'restricted', False)
        or getattr(child_context, 'read_only', False)
        or getattr(child_context, 'device_read_only', False)
        or getattr(child_context, 'device_host', False)
        or getattr(child_context, 'scopes', None) is not None
        or getattr(child_context, 'allowed_agents', None) is not None
        or getattr(child_context, 'allowed_teams', None) is not None
        # Folder limits the chat does not save (should a context carry any).
        or any(getattr(child_context, name, None) for name in ('extra_dirs', 'workdirs'))
    ):
        return False
    return True


def _start_handoff(authority, agent, saved, current, task: str, child_context, depth: int) -> None:
    """Run the helper's chat in the background; its answer comes back to
    the caller's chat as a new message (steered into a running turn, or a
    new turn once that chat is free)."""
    from cognitrix.sessions import agent_chats  # noqa: WPS433

    user_key = str(authority.user_id)
    caller_id, caller_agent_id = str(current.id), str(current.agent_id or authority.agent_id or '')
    sid = str(saved.id)

    def setup():
        # The background turn has a fresh context: keep the delegation depth
        # counting, so a handed-off helper can't hand off without end.
        _CALL_AGENT_DEPTH.set(depth + 1)
        return HANDOFF_TURN_SECONDS

    recovery_kind = 'agent' if _can_recover_handoff(child_context) else ''

    async def done(status: str, reply: str) -> None:
        await _deliver_handoff_report(
            user_key, caller_agent_id, caller_id, agent.name, sid, status, reply,
            caller_limit=saved.caller_limit or '', recoverable=bool(recovery_kind))

    agent_chats.run_in_background(
        user_key, agent, saved, task, on_done=done, setup=setup, tool_context=child_context,
        recovery_kind=recovery_kind)


# Waits for another agent's whole reply, whose own tool calls need slots:
# holding one here could leave both waiting on each other.
@tool(category='system', occupies_execution_slot=False)
async def call_agent(name: str, task: str, mode: str = 'wait', wait_minutes: int = CALL_AGENT_WAIT_MINUTES,
                     share_folders: list[str] | None = None, *, interface: str = 'task', parent=None):
    """Give a job to another agent. It works where you work, with the same access you have: the same working folders (it can change files and run commands there like you), the same project, and the same sandbox, computer or linked browser. Its risky actions still ask the person. Pick the mode by how long the job takes. mode 'wait' (default): the answer is this tool's result; use it for quick asks you need before you can go on, like a lookup, a short question, a second opinion or a quick review. mode 'handoff': returns at once while the agent works in the background, and its answer arrives in this chat as a new message when it is done; use it for anything that takes more than a few minutes (research, a long document, a big review) or to run several jobs at the same time. After a hand-off, carry on with other work, or tell the person what is running and end your turn; don't wait or poll for it.

    Args:
        name (str): Name of the agent to call
        task (str): The job, with everything the agent needs to know: it sees only this
        mode (str): 'wait' (default) or 'handoff'
        wait_minutes (int): In wait mode, how long to wait for the answer before the job is stopped (default 10, at most 30)
        share_folders (list[str]): No longer needed: the agent always gets your working folders

    Returns:
        str: The agent's answer (wait), or a note that the job was handed off (handoff)

    Raises:
        Exception: If the agent is not found or the task fails
    """
    authority = current_execution_context()
    # Durable execution is already planned from immutable agent/tool
    # snapshots. Delegating to a live saved agent here would escape that
    # snapshot and make resume behavior depend on mutable configuration.
    if authority.run_id is not None:
        return 'Error calling agent: delegation is unavailable inside durable task runs'

    mode = str(mode or 'wait').strip().lower().replace('-', '').replace('_', '')
    if mode == 'handover':
        mode = 'handoff'
    if mode not in _CALL_AGENT_MODES:
        return f"Error calling agent: mode must be 'wait' or 'handoff', not {mode!r}"
    try:
        wait_minutes = float(wait_minutes)
    except (TypeError, ValueError):
        wait_minutes = CALL_AGENT_WAIT_MINUTES
    wait_minutes = min(max(wait_minutes, 1), CALL_AGENT_MAX_WAIT_MINUTES)

    depth = _CALL_AGENT_DEPTH.get()
    if depth >= MAX_AGENT_CALL_DEPTH:
        return f"Error calling agent: delegation depth limit ({MAX_AGENT_CALL_DEPTH}) reached"
    token = _CALL_AGENT_DEPTH.set(depth + 1)
    note = ''
    try:
        from cognitrix.agents.access import find_visible_agent  # noqa: WPS433
        from cognitrix.sessions.base import Session  # noqa: WPS433

        # Only agents the calling user may see: another user's agent (and
        # whatever key it carries) is not reachable by name.
        agent = await find_visible_agent(authority.user_id, name=name)
        if not agent:
            return f"Error calling agent: {name} not found"
        if not authority.agent_allowed(str(agent.id)):
            # Keep target existence opaque to restricted credentials.
            return f"Error calling agent: {name} was not found or is not allowed"
        # The helper works where the caller works, with the caller's access
        # and never more (tools/utils.py delegated_execution_context).
        child_context = delegated_execution_context(authority)
        # Preserve identity when there is no turn-scoped authority to drop.
        if child_context == authority:
            child_context = authority

        current = None
        if mode == 'handoff':
            current, why = await _handoff_chat(authority)
            if current is None:
                mode = 'wait'
                note += f"(Hand-off isn't possible here: {why}. Waited for the answer instead.)\n\n"

        from cognitrix.sessions.runs import NON_ANSWER_STREAM_TYPES  # noqa: WPS433

        chunks: list[str] = []

        async def capture(payload=None, *args, **kwargs):
            if isinstance(payload, dict):
                if payload.get('type') in NON_ANSWER_STREAM_TYPES:
                    return
                content = payload.get('content', '')
            else:
                content = str(payload) if payload else ''
            if content:
                chunks.append(str(content))

        # Delegation is stateless: a shared saved session would leak prompts
        # across users, API keys, and parent conversations. Authenticated
        # callers always inherit web safety policy even if the model supplies
        # a weaker ``interface`` tool argument. Internal CLI callers retain
        # the compatibility task interface.
        if authority.user_id is not None or authority.api_key_id is not None:
            session_interface = 'web'
        else:
            session_interface = (
                interface
                if interface in ('web', 'ws', 'compat')
                else 'task'
            )
        try:
            saved = await _helper_chat(authority, agent, parent, tuple(child_context.folders or ()))
        except Exception:
            logger.exception('Could not save a chat for Call Agent; running it unsaved')
            saved = None

        if saved is not None and not authority.restricted:
            # The helper's turn is a turn of its own chat, like any chat an
            # agent starts (sessions/agent_chats.py). Set before a hand-off starts
            # its background turn, so both modes get it.
            import dataclasses  # noqa: WPS433

            child_context = dataclasses.replace(child_context, session_id=str(saved.id), agent_id=str(agent.id))

        if mode == 'handoff':
            from cognitrix.sessions import agent_chats  # noqa: WPS433

            prev_started_by = None
            if saved is not None and (agent_chats.running_agent_chats(str(authority.user_id))
                                      < agent_chats.max_running()):
                prev_started_by = dict(getattr(saved, 'started_by', None) or {})
                caller_agent_id = str(current.agent_id or authority.agent_id or '')
                started_by = {
                    **prev_started_by,
                    'report_back': True,
                    'handoff': True,
                    'caller_agent_id': caller_agent_id,
                    'call_depth': depth + 1,
                    'host_process_mode': child_context.host_process_mode.value,
                }
                await Session.update_one({'id': str(saved.id)}, {'started_by': started_by})
                saved.started_by = started_by

            # Checked again with no await before the run is registered, so
            # hand-offs started at the same time can't pass the cap together.
            if saved is not None and (agent_chats.running_agent_chats(str(authority.user_id))
                                      >= agent_chats.max_running()):
                if prev_started_by is not None:
                    await Session.update_one({'id': str(saved.id)}, {'started_by': prev_started_by})
                    saved.started_by = prev_started_by
                note += (f"(Hand-off isn't possible here: {agent_chats.max_running()} agent chats are "
                        'already working. Waited for the answer instead.)\n\n')
            elif saved is not None:
                _start_handoff(authority, agent, saved, current, task, child_context, depth)
                return (f"{note}Handed off to {name} (chat id {saved.id}). It is working in the background, and its "
                        'answer will arrive in this chat as a new message when it is done. Carry on with other '
                        "work, or tell the person what is running and end your turn. Don't wait or poll for it.")
            else:
                note += ("(Hand-off isn't possible here: the job's chat could not be saved. "
                        'Waited for the answer instead.)\n\n')

        async def run_helper():
            if saved is None:
                from cognitrix.tools.chats import _browser_of, _sandbox_chosen, _work_as  # noqa: WPS433

                try:
                    calling = await Session.get(authority.session_id) if authority.session_id else None
                except Exception:
                    calling = None
                shared_work = {**_work_as(authority, calling, agent), **_browser_of(authority)}
                # An "on my computer" agent goes to the sandbox only when the caller chose it.
                switch = ({'run_in_sandbox': True} if getattr(agent, 'code_on_my_computer', False)
                          and authority.sandbox and _sandbox_chosen(calling, authority) else {})
                session = Session(agent_id=str(agent.id), user_id=authority.user_id,
                                  **switch, **({'started_by': shared_work} if shared_work else {}))
                await session(
                    task,
                    agent,
                    session_interface,
                    True,
                    capture,
                    {},
                    save_history=False,
                    tool_context=child_context,
                    record_history=True,
                    persist_history=False,
                    compact_history=False,
                )
                return
            # A fresh chat of the person's own: save it like any chat, and
            # mark it running so the chat list shows it working and the chat
            # can be opened and followed live.
            from cognitrix.sessions import runs as chat_runs  # noqa: WPS433

            sid = str(saved.id)
            run = chat_runs.start_run(str(authority.user_id), str(agent.id), sid, prompt=task)
            run.started_by_agent = True

            async def capture_and_record(payload=None, *args, **kwargs):
                if isinstance(payload, dict):
                    run.record({**payload, 'session_id': sid})
                await capture(payload, *args, **kwargs)

            terminal = {'type': 'turn_complete', 'content': '', 'session_id': sid}
            try:
                await saved(
                    task,
                    agent,
                    session_interface,
                    True,
                    capture_and_record,
                    {},
                    tool_context=child_context,
                )
            except asyncio.CancelledError:
                terminal = {'type': 'turn_stopped', 'content': '', 'session_id': sid}
                raise
            except Exception as exc:
                terminal = {'type': 'error', 'content': str(exc), 'session_id': sid}
                raise
            finally:
                run.finish(terminal)

        # The helper's thinking is not part of its answer: passing it on only
        # fills the caller's context (a reviewer can think for pages).
        from cognitrix.teams.group_chat import _strip_think  # noqa: WPS433

        wait_seconds = _wait_seconds(wait_minutes)
        try:
            await asyncio.wait_for(run_helper(), timeout=wait_seconds)
        except TimeoutError:
            so_far = _strip_think(''.join(chunks)).strip()
            where = f' Its chat (chat id {saved.id}) shows how far it got.' if saved is not None else ''
            partial = f'\n\nWhat it had written so far:\n{so_far[-4000:]}' if so_far else ''
            return (f"{note}Agent '{name}' did not finish within {round(wait_seconds / _MINUTE, 1):g} minutes, so it was stopped.{where} "
                    "For long work, call it again with mode='handoff': its answer then comes back to this "
                    f'chat as a new message when it is done.{partial}')

        answer = _strip_think(''.join(chunks)).strip() or f"Agent '{name}' returned no output."
        return note + answer
    except Exception as e:
        return f"Error calling agent: {str(e)}"
    finally:
        _CALL_AGENT_DEPTH.reset(token)

@tool(category='system')
async def create_new_team(name: str, description: str, agent_names: list[str], leader_name: str | None = None):
    """Use this tool to create new teams with existing agents.

    Args:
        name (str): The name of the team
        description (str): A description of the team's purpose and goals
        agent_names (List[str]): List of existing agent names to be added to the team
        leader_name (Optional[str]): Name of an existing agent to be set as the team leader (optional)

    Returns:
        str: A message indicating whether the team was created successfully or not.
    """

    try:
        from cognitrix.teams.base import TeamManager  # noqa: WPS433

        team_manager = TeamManager()
        new_team = team_manager.create_team(name, description)
        new_team.description = description

        from cognitrix.agents import Agent  # noqa: WPS433

        for agent_name in agent_names:
            agent = await Agent.load_agent(agent_name)  # type: ignore[attr-defined]
            if agent:
                await new_team.add_agent(agent)
            else:
                status_print(f"Warning: Agent '{agent_name}' not found and couldn't be added to the team.")

        if leader_name:
            leader = await Agent.load_agent(leader_name)  # type: ignore[attr-defined]
            if leader and leader.id in new_team.assigned_agents:
                new_team.leader = leader
            else:
                status_print(f"Warning: Leader '{leader_name}' not found or not in the team. No leader set.")

        await new_team.save()

        return ['team', new_team, f"Team '{name}' created successfully with {len(new_team.assigned_agents)} agents."]
    except Exception as e:
        return f"Error creating team: {str(e)}"

# REMOVED - Replaced by skills:
# - internet_search -> internet-search skill
# - web_scraper -> web-scraper skill
# - wikipedia -> wikipedia skill


# create_tool removed: it ran attacker-supplied source via exec() with no sandbox
# (unauthenticated RCE). Follows the ede84af precedent that removed python_repl/calculator.


_BASH_DOC = """Run a shell command on this computer and return its output.

The shell here is {shell}. The working folder is the starting directory, and
the directory persists between calls: `cd sub` in one call means the next
call starts in `sub` (pass working_dir to run a single command elsewhere).

Simple commands run straight away when every part is on the allowlist
(ls, cat, head, tail, grep, rg, find, wc, sort, sed, git, python, node, npm,
pnpm, pip, uv, mkdir, mv, cp, touch, ...), joined with |, &&, || or ;.
Read-only ones run without asking. Everything else (redirection with > or <,
$VARIABLES, globs like *.py, installs, curl, rm, docker, PowerShell cmdlets,
scripts) runs in the full shell and waits for the user's approval first, so
prefer allowlisted forms when they do the job.

Tips:
- Prefer the Read, Grep, Glob, Edit and Write tools for reading, searching and
  editing files; use this tool for builds, tests, git, package managers and
  other programs.
- Quote paths that contain spaces.
- Commands can't read input (stdin is closed); pass flags such as `-y` or
  `--yes` instead of waiting for a prompt.
- Long-running commands (dev servers, watchers, long builds) should use
  run_in_background=true. You get a shell id back; read its output with the
  Bash Output tool and stop it with the Kill Shell tool.
- Output over {max_chars:,} characters keeps the start and the end; narrow it
  with grep, head or tail.

Args:
    command (str): The command line to run.
    timeout (int, optional): Seconds before the command is stopped
        (default {default_timeout}, max {max_timeout}). Partial output is returned.
    working_dir (str, optional): Run this command in another folder inside the
        working folder (relative paths start at the working folder). Does not
        change the folder for later calls; use `cd` for that.
    run_in_background (bool, optional): Start the command and return at once
        with a shell id instead of waiting for it to finish.
    credentials (list[str], optional): Only when the chat runs in the sandbox:
        names of saved sign-ins (List Credentials) this command gets as
        environment variables (a token as NAME, a username and password as
        NAME_USERNAME and NAME_PASSWORD). The person approves it; the values
        are hidden in the output.

Returns:
    str: The command's output (stdout and stderr), its exit code when it
    failed, and notes such as a timeout.
"""


def _shell_owner(context) -> str:
    return str(context.user_id or 'local')


def _shell_session_key(context) -> str:
    return '|'.join(str(part or '') for part in (
        context.user_id, context.session_id, context.task_id, context.run_id, context.agent_id,
    ))


def _bash_start_dir(session_key: str):
    """Where a Bash call without working_dir starts: where this chat last cd'd to, else the primary folder."""
    from cognitrix.common import shell as sh

    remembered = sh.remembered_cwd(session_key)
    if remembered is not None and folder_paths.folder_for(remembered) is not None:
        return remembered
    return folder_paths.primary_folder()


def _bash_root(work_dir):
    """The folder a Bash call's cd and paths stay inside: the one holding its start directory."""
    containing = folder_paths.folder_for(work_dir)
    return containing.root if containing is not None else folder_paths.primary_folder()


def bash_root_for(params: dict | None):
    """The root the Bash tool will check this call against, worked out the same
    way the tool does, so the approval check plans the command like the tool.
    None when it can't be told (the tool then refuses the call itself)."""
    params = params if isinstance(params, dict) else {}
    try:
        working_dir = params.get('working_dir')
        if working_dir:
            work_dir = folder_paths.resolve_path(str(working_dir))
        else:
            work_dir = _bash_start_dir(_shell_session_key(current_execution_context()))
        return _bash_root(work_dir)
    except Exception:
        return None


def bash(
    command: str,
    timeout: int | None = None,
    working_dir: str | None = None,
    run_in_background: bool = False,
    credentials: list[str] | None = None,
    *,
    approved: bool = False,
    parent: Any | None = None,
) -> str:
    from cognitrix.common import shell as sh

    # Run in sandbox: the command runs in the agent's sandboxed computer,
    # which can't reach this machine, so it needs no approval or allowlist.
    if (sandbox := _sandbox(changes=True)) is not None:
        if isinstance(sandbox, str):
            return sandbox
        from cognitrix.tools import sandbox_work as _sbw
        return _sbw.sb_bash(sandbox, command, timeout, working_dir, sh.is_truthy(run_in_background), credentials,
                            agent=parent)

    if credentials:
        return ("Error: Saved sign-ins can only be passed to commands in the sandbox. Use Http Request "
                "with credential=... for an API, or ask the person to turn on Run in sandbox.")

    context = current_execution_context()
    try:
        require_host_process_authority(context.host_process_mode)
    except HostProcessAccessError as e:
        return f'Error: {e}'

    # Commands start in the primary working folder (or where this chat last
    # cd'd to) and only run inside this chat's folders. The folder holding the
    # start directory is the root that cd and paths in the command stay inside.
    session_key = _shell_session_key(context)
    if working_dir:
        try:
            work_dir = folder_paths.resolve_path(working_dir)
        except PathEscapesRoot as e:
            return f"Error: Command refused - {e}"
        except Exception as e:
            return f"Error: Working directory validation failed - {str(e)}"
        if not work_dir.exists() or not work_dir.is_dir():
            return f"Error: Invalid working directory - {working_dir}"
    else:
        work_dir = _bash_start_dir(session_key)
    root = _bash_root(work_dir)

    # The model may pass the timeout as a string.
    try:
        timeout_s = int(timeout) if timeout not in (None, '') else sh.DEFAULT_TIMEOUT
    except (ValueError, TypeError):
        return f"Error: Invalid timeout value '{timeout}'. Must be an integer."
    timeout_s = max(1, min(timeout_s, sh.MAX_TIMEOUT))

    run_in_background = sh.is_truthy(run_in_background)
    plan = sh.plan_call(command, root, run_in_background)
    if plan.kind == 'shell':
        # The full shell needs this exact call approved by a person, or a
        # throwaway sandbox (COGNITRIX_SANDBOX_SHELL). Auto-approval, bypass
        # mode and approval_mode='never' never unlock it.
        if sh.sandbox_shell_enabled():
            pass
        elif sh.shell_mode() == 'allowlist':
            return (
                f"Error: Command refused - {plan.reason}. Only allowlisted commands joined "
                "with |, &&, || or ; can run here (the full shell is turned off by "
                "COGNITRIX_SHELL_MODE=allowlist)."
            )
        elif not approved:
            return (
                f"Error: Needs approval - {plan.reason}, so it has to run in the full shell, "
                "which only runs once a person approves this exact call, and nobody was "
                "asked here (for example an unattended run or COGNITRIX_AUTO_APPROVE). "
                "Rewrite it with allowlisted commands, or ask the user to run it."
            )

    try:
        if run_in_background:
            return _bash_background(sh, plan, command, context, work_dir, root)
        if plan.kind == 'allowlisted':
            result = sh.run_allowlisted(plan, work_dir, root, timeout_s)
        else:
            result = sh.run_full_shell(command, work_dir, root, timeout_s)
    except Exception as e:
        logger.exception("bash tool failed")
        return f"Error executing command: {e}"

    if not working_dir and result.cwd is not None:
        sh.set_session_cwd(session_key, result.cwd)
    return sh.format_result(result, timeout_s)


bash.__doc__ = _BASH_DOC.format(
    shell=shell_label(),
    max_chars=30_000, default_timeout=120, max_timeout=600,
)
bash = tool(category='system')(bash)


def _bash_background(sh, plan, command: str, context, work_dir: Path, root: Path) -> str:
    if plan.kind == 'allowlisted':
        # plan_call already sent anything longer than one program to the shell.
        try:
            argv = sh._resolve_program(plan.steps[0].pipeline[0], work_dir, sh.child_env())
        except FileNotFoundError as e:
            return f"Error: {e.args[0]}: command not found"
    else:
        argv = sh.build_shell_argv(command)
    try:
        shell = sh.start_background(argv, owner=_shell_owner(context), command=command, cwd=work_dir,
                                    session_id=context.session_id, agent_id=context.agent_id)
    except RuntimeError as e:
        return f"Error: {e}"
    time.sleep(0.5)  # let fast failures (bad flags, missing files) show up
    return (
        f"Started in the background as {shell.id} (in {work_dir}).\n"
        f"Read its output with Bash Output (shell_id='{shell.id}') and stop it with "
        f"Kill Shell.\n\n{sh.read_background(shell)}"
    )


@tool(category='system')
def bash_output(shell_id: str, filter: str | None = None) -> str:
    """Read new output from a command started with Bash(run_in_background=true)
    or a job started with the Coding Agent tool.

    Returns only what was printed since the last read, plus whether the command
    is still running or its exit code. Call it again later to see more.

    Args:
        shell_id (str): The id Bash returned, e.g. 'shell_3'. Pass 'list' to
            see your background commands.
        filter (str, optional): A regular expression; only matching lines are
            returned (the rest are still marked as read).

    Returns:
        str: The new output and the command's status.
    """
    if (sandbox := _sandbox()) is not None:
        if isinstance(sandbox, str):
            return sandbox
        from cognitrix.tools import sandbox_work as _sbw
        return _sbw.sb_bash_output(sandbox, shell_id, filter)
    from cognitrix.common import shell as sh

    context = current_execution_context()
    try:
        require_host_process_authority(context.host_process_mode)
    except HostProcessAccessError as e:
        return f'Error: {e}'
    owner = _shell_owner(context)
    if (shell_id or '').strip().lower() == 'list':
        shells = sh.list_background(owner)
        if not shells:
            return 'No background commands.'
        return '\n'.join(f'{s.id}: {s.status()} - {s.command}' for s in shells)
    shell = sh.get_background(shell_id, owner)
    if shell is None:
        return f"Error: No background command '{shell_id}'. Pass shell_id='list' to see them."
    if filter:
        try:
            re.compile(filter)
        except re.error as e:
            return f"Error: Invalid filter regex: {e}"
    return sh.read_background(shell, filter)


@tool(category='system')
def kill_shell(shell_id: str) -> str:
    """Stop a command started with Bash(run_in_background=true) or a Coding
    Agent job, along with everything it started.

    Args:
        shell_id (str): The id Bash returned, e.g. 'shell_3'.

    Returns:
        str: Whether it was stopped.
    """
    if (sandbox := _sandbox()) is not None:
        if isinstance(sandbox, str):
            return sandbox
        from cognitrix.tools import sandbox_work as _sbw
        return _sbw.sb_kill(sandbox, shell_id)
    from cognitrix.common import shell as sh

    context = current_execution_context()
    try:
        require_host_process_authority(context.host_process_mode)
    except HostProcessAccessError as e:
        return f'Error: {e}'
    shell = sh.get_background(shell_id, _shell_owner(context))
    if shell is None:
        return f"Error: No background command '{shell_id}'."
    return sh.stop_background(shell)


@tool(category='system')
def coding_agent(
    task: str,
    agent: str = 'auto',
    mode: str = 'edit',
    working_dir: str | None = None,
    model: str | None = None,
    wait_seconds: int = 0,
    *,
    approved: bool = False,
    parent: Any | None = None,
) -> str:
    """Hand a coding job to a coding agent installed on this computer (Claude
    Code, Codex, GitHub Copilot CLI, OpenCode or Antigravity CLI). It works on
    its own in a folder, in the background, and you read its result later.

    Use it for larger coding work you'd rather delegate than do step by step:
    implementing a feature, fixing failing tests, refactoring, reviewing a
    change. Write the task like a brief for a colleague: the goal, the files
    or area involved, how to check the work (tests to run), and what to report
    back. It doesn't see this conversation.

    Every run waits for the user's approval first. You get a shell id back;
    read the agent's output with Bash Output (it shows the files it changed
    when it finishes) and stop it with Kill Shell. Pass agent='list' to see
    which coding agents are installed (that doesn't ask).

    Args:
        task (str): What the coding agent should do, in full.
        agent (str, optional): 'claude' (Claude Code), 'codex',
            'copilot' (GitHub Copilot CLI), 'opencode' (OpenCode),
            'antigravity' (Antigravity CLI, agy), or 'auto' (the first one
            installed, in that order). 'list' shows
            what's installed.
        mode (str, optional): 'read_only' (reads and answers, no changes),
            'edit' (default: may edit files in the folder) or 'full' (may also
            run any command without asking; only when the task needs it).
        working_dir (str, optional): Folder to work in, inside the working
            folder. Defaults to the current Bash directory.
        model (str, optional): Model for the coding agent, e.g. 'sonnet' or
            'gpt-5.5'. Leave empty for its default.
        wait_seconds (int, optional): Wait up to this many seconds (max 600)
            for it to finish and return the result straight away. 0 (default)
            returns at once.

    Returns:
        str: The shell id and any output so far, or the result if it finished
        within wait_seconds.
    """
    from cognitrix.common import coding_agents as ca
    from cognitrix.common import shell as sh

    context = current_execution_context()
    in_sandbox = bool(getattr(context, 'sandbox', False))
    if not in_sandbox:
        try:
            require_host_process_authority(context.host_process_mode)
        except HostProcessAccessError as e:
            return f'Error: {e}'

    try:
        which = ca.normalise_agent(agent)
        if which == 'list':
            if in_sandbox:
                from cognitrix.common import sandbox_work as sw
                return '\n'.join(
                    f"- {k} ({ca.CLIS[k].label}): in the sandbox, "
                    + ('ready (on the person\'s plan)' if sw.plan_in_use(k, context.user_id)
                       else 'ready' if sw.cli_env(k, context.user_id)
                       else f'needs {sw.PROVIDER_LABELS[sw.CLI_KEYS[k][0][0]]} API key '
                       '(Settings, Models and keys)')
                    for k in sw.SANDBOX_CLIS)
            return ca.describe_installed(sh.child_env().get('PATH'))
        run_mode = ca.normalise_mode(mode)
        model_name = ca.validate_model(model)
        which = ca.apply_agent_limits(which, run_mode, getattr(parent, 'coding_agents', None))
    except ca.CodingAgentError as e:
        return f'Error: {e}'

    task_text = (task or '').strip()
    if not task_text:
        return 'Error: Describe the task for the coding agent.'
    if len(task_text) > ca.MAX_TASK_CHARS:
        return f'Error: The task is too long ({len(task_text):,} characters, max {ca.MAX_TASK_CHARS:,}).'

    # Run in sandbox: the CLI runs in the agent's sandboxed computer with the
    # person's API key for it, so like Bash there it doesn't ask.
    if (sandbox := _sandbox(changes=True)) is not None:
        if isinstance(sandbox, str):
            return sandbox
        from cognitrix.tools import sandbox_work as _sbw
        return _sbw.sb_coding_agent(sandbox, which, run_mode, model_name, task_text, working_dir, wait_seconds)

    # A coding agent edits files and (in some modes) runs commands on its own,
    # so like the full shell it needs a person to approve this exact call.
    if not approved and not sh.sandbox_shell_enabled():
        return (
            'Error: Coding agent refused - handing work to a coding agent only runs after '
            'the user approves this call (remembered and automatic approvals don\'t count). '
            'Ask the user, or do the work with the other tools.'
        )

    # It works in this chat's folders: the primary one unless told otherwise.
    # Anything beyond read only needs a read & write folder.
    if working_dir:
        try:
            work_dir = folder_paths.resolve_path(working_dir, write=run_mode != 'read_only')
        except PathEscapesRoot as e:
            return f'Error: Coding agent refused - {e}'
        except Exception as e:
            return f'Error: Working directory validation failed - {e}'
        if not work_dir.is_dir():
            return f'Error: Invalid working directory - {working_dir}'
    else:
        remembered = sh.remembered_cwd(_shell_session_key(context))
        if remembered is not None and folder_paths.folder_for(remembered) is not None:
            work_dir = remembered
        else:
            work_dir = folder_paths.primary_folder()
        containing = folder_paths.folder_for(work_dir)
        if run_mode != 'read_only' and containing is not None and not containing.writable:
            return (
                f"Error: Coding agent refused - '{containing.label}' is read only in this chat. "
                "Use mode='read_only', or ask the user to make the folder Read & write."
            )

    env = sh.child_env()
    try:
        key, program = ca.pick(which, env.get('PATH'))
    except ca.CodingAgentError as e:
        return f'Error: {e}'
    argv = ca.build_argv(program, key, run_mode, model_name)
    env_extra = ca.cli_env(key, run_mode, model_name)
    if env_extra:
        env = {**env, **env_extra}
    cli = ca.CLIS[key]
    label = f'{cli.label} ({run_mode}): {task_text.splitlines()[0][:80]}'

    def report(shell) -> str:
        elapsed = int(time.time() - shell.started)
        summary = ca.changed_files(shell.cwd or work_dir)
        head = f'[{cli.label} finished after {elapsed}s]'
        return f'{head}\n{summary}' if summary else head

    try:
        shell = sh.start_background(
            argv, owner=_shell_owner(context), command=label, cwd=work_dir,
            stdin_data=task_text.encode('utf-8'), max_seconds=ca.time_limit(),
            env=env, on_finish=report, session_id=context.session_id, agent_id=context.agent_id,
        )
    except RuntimeError as e:
        return f'Error: {e}'
    except OSError as e:
        return f'Error: Could not start {cli.label}: {e}'

    try:
        wait = max(0, min(int(wait_seconds or 0), ca.MAX_WAIT))
    except (TypeError, ValueError):
        wait = 0
    finished = sh.wait_background(shell, wait if wait else 1.0)
    intro = (
        f'{cli.label} is working in {work_dir} as {shell.id} (mode: {run_mode}, '
        f'{cli.mode_notes[run_mode]}; stopped after {ca.time_limit() // 60} min).'
    )
    if finished:
        return f'{intro}\n\n{sh.read_background(shell)}'
    return (
        f"{intro}\nRead its progress and result with Bash Output (shell_id='{shell.id}') "
        f"and stop it with Kill Shell.\n\n{sh.read_background(shell)}"
    )
