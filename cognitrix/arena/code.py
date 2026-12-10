"""Code matches: each contender's own git copy, what it changed, its tests."""
from __future__ import annotations

import asyncio
import logging
import re
import subprocess
from pathlib import Path
from typing import Any

from cognitrix.swarms import worktrees

logger = logging.getLogger('cognitrix.log')

TEST_TIMEOUT = 15 * 60.0
TEST_OUTPUT_CHARS = 4000
DIFF_CHARS = 12_000


def copy_for(repo: str, match_id: str, label: str) -> dict[str, Any]:
    """A worktree of ``repo`` for one contender, checked as a folder its chat
    may write to: next to the project, else inside it (ignored by git) when
    this server only allows folders under the project. Raises on failure."""
    from cognitrix.common.folders import FolderError, validate_folder

    last: Exception | None = None
    for inside in (False, True):
        made: dict[str, Any] = {}
        try:
            made = worktrees.create(repo, f'arena-{match_id}', f'contender-{label.lower()}', inside=inside)
            validate_folder(made['path'], 'write')
            return made
        except Exception as exc:
            last = exc
            if made:
                worktrees.remove(made)
            if not isinstance(exc, FolderError):
                break
    raise ValueError(f'Could not make a copy of the project for contender {label}: {last}')


def _git(path: str, *args: str) -> str:
    done = subprocess.run(['git', '-C', path, *args], capture_output=True, text=True, encoding='utf-8',
                          errors='replace', timeout=60)
    return done.stdout if done.returncode == 0 else ''


def stats(tree: dict[str, Any]) -> dict[str, Any]:
    """Files and lines a contender changed since its copy began (committed first)."""
    path = str(tree.get('path') or '')
    if not path or not Path(path).is_dir():
        return {'files': 0, 'added': 0, 'removed': 0, 'changed': []}
    try:
        tree.update(worktrees.commit(tree, 'Arena contender changes'))
    except Exception as exc:
        logger.info('Could not commit arena copy %s: %s', path, exc)
    base = str(tree.get('base') or 'HEAD')
    added = removed = 0
    names: list[str] = []
    for line in _git(path, 'diff', '--numstat', base, 'HEAD').splitlines():
        parts = line.split('\t')
        if len(parts) != 3:
            continue
        a, r, name = parts
        added += int(a) if a.isdigit() else 0
        removed += int(r) if r.isdigit() else 0
        names.append(name)
    return {'files': len(names), 'added': added, 'removed': removed, 'changed': names[:200]}


def diff(tree: dict[str, Any], limit: int = DIFF_CHARS) -> str:
    path = str(tree.get('path') or '')
    if not path or not Path(path).is_dir():
        return ''
    text = _git(path, 'diff', str(tree.get('base') or 'HEAD'), 'HEAD')
    return text if len(text) <= limit else text[:limit] + '\n… (diff cut short)'


_COUNTS = (
    ('passed', re.compile(r'(\d+)\s+(?:passed|passing)\b', re.I)),
    ('failed', re.compile(r'(\d+)\s+(?:failed|failing)\b', re.I)),
    ('errors', re.compile(r'(\d+)\s+errors?\b', re.I)),
)


def parse_counts(output: str) -> dict[str, int]:
    """Passed and failed counts from a test runner's summary (pytest, jest,
    vitest, mocha, cargo, go): the last numbers it printed win."""
    found: dict[str, int] = {}
    for name, pattern in _COUNTS:
        hits = pattern.findall(output or '')
        if hits:
            found[name] = int(hits[-1])
    go_ok = len(re.findall(r'^ok\s', output or '', re.M))
    go_fail = len(re.findall(r'^FAIL\s', output or '', re.M))
    if not found and (go_ok or go_fail):
        found = {'passed': go_ok, 'failed': go_fail}
    errors = found.pop('errors', 0)
    if errors:
        found['failed'] = found.get('failed', 0) + errors
    if found:
        found['total'] = found.get('passed', 0) + found.get('failed', 0)
    return found


def commands_allowed() -> bool:
    from cognitrix.common.process_security import HostProcessMode
    from cognitrix.tools.utils import signed_in_host_process_mode

    return signed_in_host_process_mode() != HostProcessMode.DENY


async def run_tests(tree: dict[str, Any], command: str, timeout: float = TEST_TIMEOUT) -> dict[str, Any]:
    """Run the person's test command in a contender's copy."""
    path = str(tree.get('path') or '')
    command = (command or '').strip()
    if not command:
        return {}
    if not commands_allowed():
        return {'skipped': 'Commands can only run in the desktop app, so the tests were not run here.'}
    if not path or not Path(path).is_dir():
        return {'skipped': 'Its copy of the project is gone.'}
    from cognitrix.common.shell import child_env

    try:
        proc = await asyncio.create_subprocess_shell(
            command, cwd=path, env=child_env(), stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    except OSError as exc:
        return {'ok': False, 'error': f'Could not start the tests: {exc}'}
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except TimeoutError:
        proc.kill()
        await proc.wait()
        return {'ok': False, 'error': f'The tests took longer than {int(timeout // 60)} minutes and were stopped.'}
    text = out.decode('utf-8', errors='replace')
    return {'ok': proc.returncode == 0, 'exit': proc.returncode, **parse_counts(text),
            'output': text[-TEST_OUTPUT_CHARS:]}
