"""Where the coding agent CLIs that Cognitrix runs as agents keep what they
know about the person: their home-folder instruction files and their own
memory folders.

Only fixed, documented places under the person's home folder are read, never
a project's own AGENTS.md or CLAUDE.md (those are instructions for one
codebase, which the app already follows in chats; see cognitrix/agents_md).
The text goes through the usual import (cognitrix/memory/importer.py), so
every fact it brings in waits for the person's OK.

This module is pure standard library: a paired PC runs ``scan`` too, for the
web account it is paired with (cognitrix/computer/paired/connector.py).

Where each CLI keeps them (Dec 2026):

- Claude Code (``$CLAUDE_CONFIG_DIR`` or ``~/.claude``): ``CLAUDE.md``,
  ``rules/*.md``, and auto memory in ``projects/<project>/memory/*.md``
  (``MEMORY.md`` is the index).
- Codex (``$CODEX_HOME`` or ``~/.codex``): ``AGENTS.md``,
  ``AGENTS.override.md``, and memories in ``memories/`` (older homes) or
  ``memories_v2/``.
- Gemini CLI (``~/.gemini``): ``GEMINI.md`` (its save_memory tool writes
  there), or the file named by ``context.fileName`` in ``settings.json``.
- GitHub Copilot CLI (``$COPILOT_HOME`` or ``~/.copilot``):
  ``copilot-instructions.md`` and ``instructions/*.instructions.md``.
- OpenCode (``$XDG_CONFIG_HOME/opencode`` or ``~/.config/opencode``): ``AGENTS.md``.
- Antigravity CLI (``~/.gemini``, shared with Gemini CLI): ``GEMINI.md``,
  ``AGENTS.md``, ``config/AGENTS.md``, ``config/GEMINI.md``,
  ``config/rules/*.md`` and ``antigravity-cli/rules/*.md``.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

# The same keys and names as cognitrix/providers/harness.py HARNESSES.
LABELS = {
    'claude-code': 'Claude Code',
    'codex': 'Codex',
    'gemini-cli': 'Gemini CLI',
    'copilot-cli': 'GitHub Copilot CLI',
    'opencode': 'OpenCode',
    'antigravity-cli': 'Antigravity CLI',
}

FILE_CHARS = 12_000
"""At most this much of one file (its start)."""
HARNESS_CHARS = 20_000
"""At most this much from one CLI."""
TOTAL_CHARS = 60_000
"""At most this much from one computer (the paste import's limit too)."""
MAX_FILES = 40
"""Files read from one CLI's folder, newest first after the main ones."""
MAX_BYTES = 2_000_000
"""A bigger file is not a memory file: left out."""


def _env_dir(env: dict[str, str], name: str) -> Path | None:
    value = str(env.get(name) or '').strip()
    return Path(value).expanduser() if value else None


def _md(folder: Path, pattern: str = '*.md') -> list[Path]:
    try:
        return sorted((p for p in folder.glob(pattern) if p.is_file()), key=_newest_first)
    except OSError:
        return []


def _newest_first(path: Path) -> float:
    try:
        return -path.stat().st_mtime
    except OSError:
        return 0.0


def _gemini_context_names(gemini: Path) -> list[str]:
    """Gemini CLI's memory file name(s): GEMINI.md unless settings.json says otherwise."""
    names = ['GEMINI.md']
    try:
        data = json.loads((gemini / 'settings.json').read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return names
    context = data.get('context') if isinstance(data, dict) else None
    value = context.get('fileName') if isinstance(context, dict) else None
    if value is None and isinstance(data, dict):
        value = data.get('contextFileName')  # older settings layout
    picked = [value] if isinstance(value, str) else value if isinstance(value, list) else []
    clean = [Path(str(n)).name for n in picked if isinstance(n, str) and n.strip()]
    return clean or names


def _claude_memory(claude: Path) -> list[Path]:
    """Claude Code's auto memory: every project's memory folder, index first."""
    out: list[Path] = []
    projects = claude / 'projects'
    try:
        folders = sorted((p / 'memory' for p in projects.iterdir() if (p / 'memory').is_dir()), key=_newest_first)
    except OSError:
        return out
    for folder in folders:
        files = _md(folder)
        files.sort(key=lambda p: p.name != 'MEMORY.md')
        out.extend(files)
    return out


def places(home: Path | None = None, env: dict[str, str] | None = None) -> list[tuple[str, Path, list[Path]]]:
    """(harness, its folder, candidate files) for every CLI, found or not."""
    env = dict(os.environ if env is None else env)
    home = Path(home) if home is not None else Path.home()
    claude = _env_dir(env, 'CLAUDE_CONFIG_DIR') or home / '.claude'
    codex = _env_dir(env, 'CODEX_HOME') or home / '.codex'
    gemini = home / '.gemini'
    copilot = _env_dir(env, 'COPILOT_HOME') or home / '.copilot'
    xdg = _env_dir(env, 'XDG_CONFIG_HOME') or home / '.config'
    opencode = xdg / 'opencode'
    return [
        ('claude-code', claude, [claude / 'CLAUDE.md', *_md(claude / 'rules'), *_claude_memory(claude)]),
        ('codex', codex, [codex / 'AGENTS.override.md', codex / 'AGENTS.md',
                          *_md(codex / 'memories'), *_md(codex / 'memories', '*/*.md'),
                          *_md(codex / 'memories_v2'), *_md(codex / 'memories_v2', '*/*.md')]),
        ('gemini-cli', gemini, [gemini / name for name in _gemini_context_names(gemini)]),
        ('copilot-cli', copilot, [copilot / 'copilot-instructions.md', *_md(copilot / 'instructions', '*.instructions.md')]),
        ('opencode', opencode, [opencode / 'AGENTS.md']),
        ('antigravity-cli', gemini, [gemini / 'GEMINI.md', gemini / 'AGENTS.md', gemini / 'config' / 'AGENTS.md',
                                     gemini / 'config' / 'GEMINI.md', *_md(gemini / 'config' / 'rules'),
                                     *_md(gemini / 'antigravity-cli' / 'rules')]),
    ]


def _read(path: Path) -> str:
    try:
        if not path.is_file() or path.stat().st_size > MAX_BYTES:
            return ''
        text = path.read_text(encoding='utf-8', errors='replace').strip()
    except OSError:
        return ''
    if len(text) > FILE_CHARS:
        text = text[:FILE_CHARS] + '\n[... rest of the file left out ...]'
    return text


def _shown(path: Path, home: Path) -> str:
    """The path as the person knows it (~/... when under their home)."""
    try:
        return '~/' + path.relative_to(home).as_posix()
    except ValueError:
        return str(path)


def _size(path: Path) -> int:
    """The file's size from its metadata (0 when it can't be used). Opens nothing."""
    try:
        if not path.is_file():
            return 0
        size = path.stat().st_size
    except OSError:
        return 0
    return size if 0 < size <= MAX_BYTES else 0


def scan(home: Path | None = None, env: dict[str, str] | None = None, *, with_text: bool = True,
         only: Any = None) -> dict[str, Any]:
    """What each CLI keeps on this computer.

    ``with_text=False`` is the inventory the person picks from: every file
    (up to MAX_FILES per CLI) with its size, from file metadata only; no file
    is opened. ``{'harnesses': [{'harness', 'label', 'installed', 'files':
    [{'path', 'bytes', 'shared'?}]}], 'limits': {...}}``.

    ``with_text=True`` reads the files in ``only`` (the paths as listed,
    ``~/...``), and only those, within the limits: FILE_CHARS per file,
    HARNESS_CHARS per CLI, TOTAL_CHARS in all, in the listed order. Each file
    gets ``chars`` and ``text``. ``only=None`` reads every file (tests, CLI).

    A file two CLIs share (Gemini CLI and Antigravity CLI both read
    ~/.gemini/GEMINI.md) is listed and read once, under the first; the second
    lists it with ``'shared': True``.
    """
    home = Path(home) if home is not None else Path.home()
    picked = None if only is None else {str(p) for p in only if isinstance(p, str)}
    seen: dict[str, str] = {}
    total = 0
    out = []
    for key, folder, candidates in places(home, env):
        files: list[dict[str, Any]] = []
        used = 0
        for path in candidates[:MAX_FILES * 2]:
            if len(files) >= MAX_FILES:
                break
            shown = _shown(path, home)
            if with_text and picked is not None and shown not in picked:
                continue
            size = _size(path)
            if not size:
                continue
            try:
                ident = os.path.normcase(str(path.resolve()))
            except OSError:
                continue
            if ident in seen:
                files.append({'path': shown, 'bytes': size, 'shared': True})
                continue
            seen[ident] = shown
            if not with_text:
                files.append({'path': shown, 'bytes': size})
                continue
            room = min(HARNESS_CHARS - used, TOTAL_CHARS - total)
            if room <= 200:
                break
            text = _read(path)
            if not text:
                continue
            if len(text) > room:
                text = text[:room] + '\n[... left out: too much to read at once ...]'
            used += len(text)
            total += len(text)
            files.append({'path': shown, 'bytes': size, 'chars': len(text), 'text': text})
        out.append({'harness': key, 'label': LABELS[key], 'installed': folder.is_dir(), 'files': files})
    result: dict[str, Any] = {'harnesses': out,
                              'limits': {'file': FILE_CHARS, 'harness': HARNESS_CHARS, 'total': TOTAL_CHARS}}
    if with_text:
        result['chars'] = total
    return result


def found(result: dict[str, Any]) -> list[dict[str, Any]]:
    """The CLIs in a scan that had something to read."""
    return [h for h in (result.get('harnesses') or []) if isinstance(h, dict) and h.get('files')]
