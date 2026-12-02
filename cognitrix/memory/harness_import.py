"""One-click import from the coding agent CLIs (Settings › Memory).

Reads what Claude Code, Codex, Gemini CLI, Copilot CLI, OpenCode and
Antigravity CLI keep about the person (cognitrix/memory/harness_sources.py)
on every computer of theirs the app can reach:

- this computer, when the server is the desktop app (its home folder is the
  person's own; a hosted server's home folder never is);
- each PC they paired (cognitrix/computer/paired) that is online and has its
  files power on.

The facts go through the usual import and wait for the person's OK.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
from typing import Any

from cognitrix.memory import harness_sources, importer

logger = logging.getLogger('cognitrix.log')

PC_TIMEOUT_S = 30.0
THIS_COMPUTER = 'This computer'

_REASONS = {
    'offline': 'offline',
    'paused': 'agents are paused there',
    'no_files': 'its files switch is off',
}


def local_allowed() -> bool:
    return os.environ.get('COGNITRIX_DESKTOP') == '1'


async def _pc_scan(device: Any, *, preview: bool) -> dict[str, Any]:
    from cognitrix.computer.paired import FILES, HARNESS_MEMORY
    from cognitrix.computer.paired.hub import DeviceUnavailable, hub

    where = str(getattr(device, 'name', '') or 'Paired PC')
    try:
        text = await hub.call(device.id, HARNESS_MEMORY, {'preview': preview}, power=FILES, timeout=PC_TIMEOUT_S)
    except DeviceUnavailable as exc:
        reason = str(exc)
        return {'where': where, 'error': _REASONS.get(reason, reason or 'not reachable')}
    except Exception:
        logger.info('Reading coding agent memory on %s failed', where, exc_info=True)
        return {'where': where, 'error': 'not reachable'}
    try:
        data = json.loads(text)
    except ValueError:
        data = None
    if not isinstance(data, dict) or not isinstance(data.get('harnesses'), list):
        # An older connector answers "Error: ... not available on this PC."
        return {'where': where, 'error': 'update Cognitrix on that PC to read from it'}
    return {'where': where, 'harnesses': data['harnesses']}


async def scan_all(user_id: str, *, preview: bool) -> list[dict[str, Any]]:
    """``[{'where', 'harnesses'?, 'error'?}]`` for every computer of the person's."""
    from cognitrix.computer.paired import is_browser
    from cognitrix.computer.paired.store import devices_of

    jobs = []
    if local_allowed():
        async def local() -> dict[str, Any]:
            data = await asyncio.to_thread(harness_sources.scan, with_text=not preview)
            return {'where': THIS_COMPUTER, 'harnesses': data['harnesses']}
        jobs.append(local())
    try:
        devices = [d for d in await devices_of(user_id) if not is_browser(d)]
    except Exception:
        logger.info('Could not list paired PCs for the memory import', exc_info=True)
        devices = []
    jobs.extend(_pc_scan(d, preview=preview) for d in devices)
    return list(await asyncio.gather(*jobs)) if jobs else []


def _summary(computers: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """What the page shows: which CLIs were found where (no file text)."""
    out = []
    for computer in computers:
        item: dict[str, Any] = {'where': computer['where']}
        if computer.get('error'):
            item['error'] = computer['error']
        else:
            item['found'] = [
                {'harness': h.get('harness'), 'label': h.get('label'),
                 'files': [f.get('path') for f in h.get('files') or [] if isinstance(f, dict)]}
                for h in harness_sources.found({'harnesses': computer.get('harnesses') or []})
            ]
        out.append(item)
    return out


async def preview(user_id: str) -> dict[str, Any]:
    computers = await scan_all(user_id, preview=True)
    return {'computers': _summary(computers), 'local': local_allowed()}


async def run(user_id: str) -> dict[str, Any]:
    computers = await scan_all(user_id, preview=False)
    readable = [c for c in computers if not c.get('error') and harness_sources.found(c)]
    if not readable:
        if not computers:
            raise importer.ImportFailed('Pair your PC (Settings › Computers) or use the desktop app, so the app can '
                                        "read your coding agents' memory there")
        raise importer.ImportFailed('No coding agent memory or instruction files were found')
    result = await importer.import_from_harnesses(user_id, readable)
    return {**result, 'computers': _summary(computers)}
