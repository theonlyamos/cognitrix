"""Import from the coding agent CLIs (Settings › Memory).

Reads what Claude Code, Codex, Gemini CLI, Copilot CLI, OpenCode and
Antigravity CLI keep about the person (cognitrix/memory/harness_sources.py)
on every computer of theirs the app can reach:

- this computer, when the server is the desktop app (its home folder is the
  person's own; a hosted server's home folder never is);
- each PC they paired (cognitrix/computer/paired) that is online and has its
  files power on.

Nothing is read or sent before the person agrees. ``preview`` lists the files
(paths and sizes, no text) and the model that would read them, with its
provider and whether it runs on this computer. ``run`` then reads only the
files the person kept ticked, and only sends them to that model when the
person chose it; the other choice reads them line by line on the server,
sending nothing anywhere. Either way the facts wait for the person's OK.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
from typing import Any
from urllib.parse import urlparse

from cognitrix.memory import harness_sources, importer

logger = logging.getLogger('cognitrix.log')

PC_TIMEOUT_S = 30.0
LOCAL_ID = 'local'
THIS_COMPUTER = 'This computer'
MAX_PICKED = 500

_REASONS = {
    'offline': 'offline',
    'paused': 'agents are paused there',
    'no_files': 'its files switch is off',
}
_LOCAL_HOSTS = ('localhost', '127.0.0.1', '::1', '0.0.0.0', 'host.docker.internal')


def local_allowed() -> bool:
    return os.environ.get('COGNITRIX_DESKTOP') == '1'


# ---------------------------------------------------------------- the model

def reader_view(llm: Any) -> dict[str, Any] | None:
    """Who would read the files: ``{key, provider, provider_label, model, on_device}``."""
    if llm is None:
        return None
    from cognitrix.providers.backup import provider_label
    from cognitrix.providers.harness import HARNESSES

    provider = str(getattr(llm, 'provider', '') or '').lower()
    model = str(getattr(llm, 'model', '') or '')
    harness = HARNESSES.get(provider)
    label = harness.label if harness is not None else provider_label(provider)
    base_url = str(getattr(llm, 'base_url', '') or '').strip().rstrip('/')
    host = (urlparse(base_url).hostname or '').lower()
    on_device = provider == 'ollama' and (not host or host in _LOCAL_HOSTS) or (
        bool(host) and host in _LOCAL_HOSTS)
    # The endpoint is part of what the person agreed to: the same model name on
    # another server is another destination.
    return {'key': f'{provider}/{model}@{base_url}', 'provider': provider, 'provider_label': label, 'model': model,
            'on_device': bool(on_device)}


def _without_backup(llm: Any) -> Any:
    """The reviewed model with the automatic backup model switched off: when it
    fails, the import fails, instead of sending the files to a provider the
    person never saw (cognitrix/providers/base.py _with_backup)."""
    if llm is None:
        return None
    try:
        copy = llm.model_copy(deep=True)
    except Exception:
        copy = llm
    try:
        copy.backup_provider = 'none'
    except Exception:
        logger.warning('Could not switch off the backup model for a coding agent import')
        raise importer.ImportFailed("The model can't be limited to the one you reviewed. Read on this device instead") from None
    return copy


# ---------------------------------------------------------------- the computers

async def _pc_scan(device: Any, *, preview: bool, only: list[str] | None = None) -> dict[str, Any]:
    from cognitrix.computer.paired import FILES, HARNESS_MEMORY
    from cognitrix.computer.paired.hub import DeviceUnavailable, hub

    where = str(getattr(device, 'name', '') or 'Paired PC')
    base = {'id': str(device.id), 'where': where}
    args: dict[str, Any] = {'preview': preview}
    if only is not None:
        args['only'] = only
    try:
        text = await hub.call(device.id, HARNESS_MEMORY, args, power=FILES, timeout=PC_TIMEOUT_S)
    except DeviceUnavailable as exc:
        reason = str(exc)
        return {**base, 'error': _REASONS.get(reason, reason or 'not reachable')}
    except Exception:
        logger.info('Reading coding agent memory on %s failed', where, exc_info=True)
        return {**base, 'error': 'not reachable'}
    try:
        data = json.loads(text)
    except ValueError:
        data = None
    if not isinstance(data, dict) or not isinstance(data.get('harnesses'), list):
        # An older connector answers "Error: ... not available on this PC."
        return {**base, 'error': 'update Cognitrix on that PC to read from it'}
    harnesses = data['harnesses']
    if only is not None:
        # An older connector ignores `only`: never pass on a file nobody picked.
        allowed = set(only)
        for harness in harnesses:
            if isinstance(harness, dict):
                harness['files'] = [f for f in harness.get('files') or []
                                    if isinstance(f, dict) and f.get('path') in allowed]
    return {**base, 'harnesses': harnesses}


async def _local_scan(*, preview: bool, only: list[str] | None = None) -> dict[str, Any]:
    data = await asyncio.to_thread(harness_sources.scan, with_text=not preview, only=only)
    return {'id': LOCAL_ID, 'where': THIS_COMPUTER, 'harnesses': data['harnesses']}


async def _devices(user_id: str) -> list[Any]:
    from cognitrix.computer.paired import is_browser
    from cognitrix.computer.paired.store import devices_of

    try:
        return [d for d in await devices_of(user_id) if not is_browser(d)]
    except Exception:
        logger.info('Could not list paired PCs for the memory import', exc_info=True)
        return []


def _summary(computers: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """What the page shows: which CLIs and files were found where (no file text)."""
    out = []
    for computer in computers:
        item: dict[str, Any] = {'id': computer.get('id', ''), 'where': computer['where']}
        if computer.get('error'):
            item['error'] = computer['error']
        else:
            item['found'] = [
                {'harness': h.get('harness'), 'label': h.get('label'),
                 'files': [{'path': f.get('path'), 'chars': int(f.get('chars') or 0),
                            **({'shared': True} if f.get('shared') else {})}
                           for f in h.get('files') or [] if isinstance(f, dict)]}
                for h in harness_sources.found({'harnesses': computer.get('harnesses') or []})
            ]
        out.append(item)
    return out


# ---------------------------------------------------------------- the two steps

async def preview(user_id: str) -> dict[str, Any]:
    """The files on each computer and the model that would read them. Reads no file text."""
    jobs = [_local_scan(preview=True)] if local_allowed() else []
    jobs.extend(_pc_scan(d, preview=True) for d in await _devices(user_id))
    computers = list(await asyncio.gather(*jobs)) if jobs else []
    return {'computers': _summary(computers), 'local': local_allowed(),
            'reader': reader_view(await importer._llm(user_id))}


def _picked(selection: Any) -> dict[str, list[str]]:
    """{computer id: [paths]} from the page's ``[{computer, paths}]``."""
    out: dict[str, list[str]] = {}
    for item in selection if isinstance(selection, list) else []:
        if not isinstance(item, dict):
            continue
        paths = [str(p) for p in item.get('paths') or [] if isinstance(p, str) and p.strip()][:MAX_PICKED]
        if paths:
            out.setdefault(str(item.get('computer') or ''), []).extend(paths)
    return out


async def run(user_id: str, selection: Any, *, use_model: bool, reader_key: str = '') -> dict[str, Any]:
    """Read the picked files and propose memories from them.

    ``use_model``: send the text to the model the preview named; ``reader_key``
    must still be that model, so a settings change in between can't send the
    files somewhere the person didn't see. False reads line by line here."""
    picked = _picked(selection)
    if not picked:
        raise importer.ImportFailed('Pick at least one file to import')
    llm = None
    if use_model:
        llm = await importer._llm(user_id)
        view = reader_view(llm)
        if view is None:
            raise importer.ImportFailed('No model is set up to read the files. Choose to read them on this device')
        if not reader_key or view['key'] != reader_key:
            raise importer.ImportFailed(f"The model changed to {view['model']} ({view['provider_label']}). "
                                        'Look over the import again')
    jobs = []
    if LOCAL_ID in picked:
        if not local_allowed():
            raise importer.ImportFailed("This server can't read files on your computer. Use the desktop app or pair your PC")
        jobs.append(_local_scan(preview=False, only=picked[LOCAL_ID]))
    devices = {str(d.id): d for d in await _devices(user_id)}
    for computer_id, paths in picked.items():
        if computer_id == LOCAL_ID:
            continue
        device = devices.get(computer_id)
        if device is None:
            raise importer.ImportFailed('One of the computers is no longer paired. Look over the import again')
        jobs.append(_pc_scan(device, preview=False, only=paths))
    computers = list(await asyncio.gather(*jobs))
    readable = [c for c in computers if not c.get('error') and harness_sources.found(c)]
    if not readable:
        raise importer.ImportFailed('None of the picked files could be read')
    result = await importer.import_from_harnesses(user_id, readable, llm=_without_backup(llm))
    return {**result, 'computers': _summary(computers),
            'reader': reader_view(llm) if llm is not None else None}
