"""Import from the coding agent CLIs (Settings › Memory).

Reads what Claude Code, Codex, Copilot CLI, OpenCode and
Antigravity CLI keep about the person (cognitrix/memory/harness_sources.py)
on every computer of theirs the app can reach:

- this computer, when the server is the desktop app (its home folder is the
  person's own; a hosted server's home folder never is);
- each PC they paired (cognitrix/computer/paired) that is online and has its
  files power on, and whose connector reads only what was picked.

Nothing is opened, read or sent before the person agrees:

- ``preview`` lists the files from file metadata (names and sizes; no file is
  opened), where the text would go: this Cognitrix server (when it isn't the
  person's own computer) and, for the model choice, every address on the way
  (a gateway such as Helicone, then the model's endpoint), and whether all of
  them are on this computer.
- ``run`` opens only the ticked files. With the model choice it checks the
  route is still the one shown (else it refuses) and switches the automatic
  backup model off, so the text goes nowhere the person didn't see.
  "On this device only" splits the text into lines on the server, sending it
  to no model. Either way the facts wait for the person's OK.
"""
from __future__ import annotations

import asyncio
import hashlib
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
_KNOWN_HOSTS = {
    'api.anthropic.com': 'Anthropic', 'api.openai.com': 'OpenAI', 'generativelanguage.googleapis.com': 'Google',
    'openrouter.ai': 'OpenRouter', 'api.groq.com': 'Groq', 'api.cerebras.ai': 'Cerebras',
    'gateway.helicone.ai': 'Helicone gateway',
}


def local_allowed() -> bool:
    return os.environ.get('COGNITRIX_DESKTOP') == '1'


# ---------------------------------------------------------------- the model

async def reader_llm(user_id: str) -> Any:
    """The model that would read the files: the import's own model, or via
    ``side.background_llm(..., tier='fast')`` (healthy API model or
    ``HeadlessHarnessLLM`` on CLI-only installs). None when nothing is
    available: then only line splitting."""
    from cognitrix.providers.side import background_llm

    llm = await importer._llm(user_id)
    if llm is None:
        return None
    if getattr(llm, 'is_headless_harness', False):
        return llm
    usable, _why = background_llm(llm, tier='fast')
    return usable


def _destination(url: str) -> dict[str, Any]:
    host = (urlparse(url).hostname or '').lower()
    port = urlparse(url).port
    shown = f'{host}:{port}' if port and host in _LOCAL_HOSTS else host
    name = _KNOWN_HOSTS.get(host)
    if name is None and host.endswith('.amazonaws.com'):
        name = 'Amazon Bedrock'
    if host in _LOCAL_HOSTS:
        name = 'This computer'
    return {'name': name or shown or 'unknown address', 'host': shown or 'unknown', 'on_device': host in _LOCAL_HOSTS}


def reader_view(llm: Any) -> dict[str, Any] | None:
    """Who would read the files: ``{key, provider, provider_label, model,
    route: [{name, host, on_device}], on_device}``. ``key`` binds the person's
    OK to this exact model and route (gateway included)."""
    if llm is None:
        return None
    from cognitrix.providers.backup import provider_label
    from cognitrix.providers.base import request_route
    from cognitrix.providers.harness import harness_label, is_harness

    provider = str(getattr(llm, 'provider', '') or '').lower()
    if is_harness(provider):
        if not getattr(llm, 'is_headless_harness', False):
            return None  # raw CLI harness can't run here; reader_llm wraps or swaps it
        model = str(getattr(llm, 'model', '') or '')
        label = harness_label(provider)
        route = [{'name': label, 'host': f'{provider} (headless CLI)', 'on_device': False}]
        digest = hashlib.sha256('\n'.join([provider, model, 'headless-cli']).encode('utf-8')).hexdigest()[:20]
        return {
            'key': f'{provider}/{model}#{digest}',
            'provider': provider,
            'provider_label': label,
            'model': model,
            'route': route,
            'on_device': False,
        }
    model = str(getattr(llm, 'model', '') or '')
    urls = request_route(llm)
    route = [_destination(u) for u in urls]
    digest = hashlib.sha256('\n'.join([provider, model, *urls]).encode('utf-8')).hexdigest()[:20]
    return {'key': f'{provider}/{model}#{digest}', 'provider': provider, 'provider_label': provider_label(provider),
            'model': model, 'route': route, 'on_device': all(r['on_device'] for r in route)}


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

async def _pc_call(device: Any, args: dict[str, Any]) -> dict[str, Any]:
    from cognitrix.computer.paired import FILES, HARNESS_MEMORY
    from cognitrix.computer.paired.hub import DeviceUnavailable, hub

    where = str(getattr(device, 'name', '') or 'Paired PC')
    base = {'id': str(device.id), 'where': where, 'pc': True}
    try:
        text = await hub.call(device.id, HARNESS_MEMORY, args, power=FILES, timeout=PC_TIMEOUT_S)
    except DeviceUnavailable as exc:
        reason = str(exc)
        return {**base, 'error': _REASONS.get(reason, reason or 'not reachable')}
    except Exception:
        logger.info('Reading coding agent files on %s failed', where, exc_info=True)
        return {**base, 'error': 'not reachable'}
    try:
        data = json.loads(text)
    except ValueError:
        data = None
    if not isinstance(data, dict) or not isinstance(data.get('harnesses'), list):
        # A connector from before this call refuses it ("... not available on this PC").
        return {**base, 'error': 'update Cognitrix on that PC to read from it'}
    harnesses = data['harnesses']
    if args.get('action') == 'read':
        # Belt and braces: never pass on a file nobody picked.
        allowed = set(args.get('only') or [])
        for harness in harnesses:
            if isinstance(harness, dict):
                harness['files'] = [f for f in harness.get('files') or []
                                    if isinstance(f, dict) and f.get('path') in allowed]
    return {**base, 'harnesses': harnesses}


async def _local(*, only: list[str] | None) -> dict[str, Any]:
    if only is None:
        data = await asyncio.to_thread(harness_sources.scan, with_text=False)
    else:
        data = await asyncio.to_thread(harness_sources.scan, with_text=True, only=only)
    return {'id': LOCAL_ID, 'where': THIS_COMPUTER, 'pc': False, 'harnesses': data['harnesses']}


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
        item: dict[str, Any] = {'id': computer.get('id', ''), 'where': computer['where'], 'pc': bool(computer.get('pc'))}
        if computer.get('error'):
            item['error'] = computer['error']
        else:
            item['found'] = [
                {'harness': h.get('harness'), 'label': h.get('label'),
                 'files': [{'path': f.get('path'), 'bytes': int(f.get('bytes') or 0),
                            **({'shared': True} if f.get('shared') else {})}
                           for f in h.get('files') or [] if isinstance(f, dict)]}
                for h in harness_sources.found({'harnesses': computer.get('harnesses') or []})
            ]
        out.append(item)
    return out


# ---------------------------------------------------------------- the two steps

async def preview(user_id: str) -> dict[str, Any]:
    """The files on each computer (metadata only) and where their text would go."""
    jobs = [_local(only=None)] if local_allowed() else []
    jobs.extend(_pc_call(d, {'action': 'list'}) for d in await _devices(user_id))
    computers = list(await asyncio.gather(*jobs)) if jobs else []
    return {'computers': _summary(computers), 'local': local_allowed(),
            # The server keeps the suggestions; when it isn't this computer it also receives the text.
            'server_on_device': local_allowed(),
            'limits': {'file': harness_sources.FILE_CHARS, 'harness': harness_sources.HARNESS_CHARS,
                       'total': harness_sources.TOTAL_CHARS},
            'reader': reader_view(await reader_llm(user_id))}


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
    must still be that model and route, so a settings change in between can't
    send the files somewhere the person didn't see. False splits lines on the
    server, sending the text to no model."""
    picked = _picked(selection)
    if not picked:
        raise importer.ImportFailed('Pick at least one file to import')
    llm = None
    if use_model:
        llm = await reader_llm(user_id)
        view = reader_view(llm)
        if view is None:
            raise importer.ImportFailed('No model can read the files now. Choose to read them on this device')
        if not reader_key or view['key'] != reader_key:
            raise importer.ImportFailed(f"Where the text would go changed (now {view['model']}, "
                                        f"{' then '.join(r['name'] for r in view['route'])}). Look over the import again")
    jobs = []
    if LOCAL_ID in picked:
        if not local_allowed():
            raise importer.ImportFailed("This server can't read files on your computer. Use the desktop app or pair your PC")
        jobs.append(_local(only=picked[LOCAL_ID]))
    devices = {str(d.id): d for d in await _devices(user_id)}
    for computer_id, paths in picked.items():
        if computer_id == LOCAL_ID:
            continue
        device = devices.get(computer_id)
        if device is None:
            raise importer.ImportFailed('One of the computers is no longer paired. Look over the import again')
        jobs.append(_pc_call(device, {'action': 'read', 'only': paths}))
    computers = list(await asyncio.gather(*jobs))
    readable = [c for c in computers if not c.get('error') and harness_sources.found(c)]
    if not readable:
        raise importer.ImportFailed('None of the picked files could be read')
    result = await importer.import_from_harnesses(user_id, readable, llm=_without_backup(llm))
    return {**result, 'computers': _summary(computers),
            'reader': reader_view(llm) if llm is not None else None}
