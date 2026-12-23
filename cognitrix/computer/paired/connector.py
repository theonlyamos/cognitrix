"""Running a tool call on this device, within its owner's limits.

When another device of the person's group uses this one as a computer
(cognitrix/devices/computer.py), each of its calls comes here. The owner's
limits are enforced here, whatever the caller asks:

- only the folders shared on this device (links can't lead out of them),
- only the powers switched on (files, commands, apps, record),
- nothing at all while paused (a screen video may still be stopped and
  deleted then, and pausing does that by itself).

A local record of what agents did here is kept in ~/.cognitrix/paired-log.jsonl.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from pathlib import Path
from typing import Any

from cognitrix.computer.paired import (
    APPS,
    COMMANDS,
    FILES,
    HARNESS_MEMORY,
    MAX_RESULT_CHARS,
    RECORD,
    SCREEN,
    SCREEN_VIDEO,
    clean_folders,
    clean_powers,
    tool_power,
    undo,
)

logger = logging.getLogger('cognitrix.paired')


class LinkError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def config_path() -> Path:
    """Where this device keeps its paired-computer files (log, undo copies)."""
    return Path(os.environ.get('COGNITRIX_PAIRED_CONFIG') or (Path.home() / '.cognitrix' / 'paired.json'))


# The keychain entry `cognitrix connect` kept this PC's token in.
_OLD_KEYCHAIN = ('Cognitrix paired PC', 'device-token')


def forget_old_link() -> bool:
    """Remove what `cognitrix connect` left on this PC: the file that named the
    server it was paired with (and held its token), and the token in the system
    keychain when it was kept there. The log and the undo copies beside it stay.
    True when there was a link to remove. Best effort: never raises."""
    path = config_path()
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return False
    if not isinstance(data, dict):
        return False
    if data.get('token_store') == 'keychain':
        service, account = _OLD_KEYCHAIN
        try:
            import subprocess
            import sys
            if sys.platform == 'win32':
                import ctypes
                ctypes.WinDLL('advapi32').CredDeleteW(f'{service}/{account}', 1, 0)  # 1: a generic credential
            elif sys.platform == 'darwin':
                subprocess.run(['security', 'delete-generic-password', '-s', service, '-a', account],
                               capture_output=True, timeout=15, check=False)
            else:
                subprocess.run(['secret-tool', 'clear', 'service', service, 'account', account],
                               capture_output=True, timeout=15, check=False)
        except Exception:  # noqa: BLE001 - no keychain here, or it refused
            logger.debug('Could not remove the old PC token from the keychain', exc_info=True)
    try:
        path.unlink()
    except OSError:
        return False
    logger.info('Removed the old link between this PC and %s', data.get('server') or 'a Cognitrix server')
    return True


def check_folders(folders: Any) -> list[dict[str, Any]]:
    """Shared folders as absolute, existing, allowed paths."""
    from cognitrix.common.folders import is_blocked
    out, seen = [], set()
    for item in clean_folders(folders):
        path = Path(item['path']).expanduser()
        if not path.is_absolute():
            raise LinkError('bad_folder', f"{item['path']} isn't a full path.")
        try:
            real = path.resolve()
        except OSError:
            raise LinkError('bad_folder', f"{item['path']} can't be opened.") from None
        if not real.is_dir():
            raise LinkError('bad_folder', f"{item['path']} isn't a folder on this PC.")
        if is_blocked(real):
            raise LinkError('bad_folder', f"{item['path']} is a protected place (keys, sign-ins, system files or a "
                            'whole drive), so it can\'t be shared.')
        key = os.path.normcase(str(real))
        if key not in seen:
            seen.add(key)
            out.append({'path': str(real), 'writable': bool(item.get('writable', True))})
    return out


# ---------------------------------------------------------------------------
# Running a call from the server
# ---------------------------------------------------------------------------

def _folders_for(cfg: dict[str, Any], *, for_commands: bool = False):
    """The shared folders as tool folders. For commands, only read & write
    folders: a command runs as the person and can change whatever it reaches,
    so a folder shared read only never hosts one."""
    from cognitrix.common.folders import READ, WRITE, Folder
    powers = set(clean_powers(cfg.get('powers')))
    out = []
    for item in clean_folders(cfg.get("folders")):
        path = Path(item['path'])
        if not path.is_dir():
            continue
        if for_commands and not item.get('writable', True):
            continue
        writable = item.get('writable', True) and FILES in powers
        out.append(Folder(path=str(path), access=WRITE if writable else READ, name=path.name or str(path),
                          primary=not out))
    return tuple(out)


def _text(value: Any) -> str:
    content = getattr(value, 'content', value)
    if isinstance(content, str):
        return content
    try:
        return json.dumps(content, default=str)[:200_000]
    except (TypeError, ValueError):
        return str(content)


def _log(entry: dict[str, Any]) -> None:
    """A local record of what agents did here (~/.cognitrix/paired-log.jsonl)."""
    try:
        path = config_path().with_name('paired-log.jsonl')
        with open(path, 'a', encoding='utf-8') as fh:
            fh.write(json.dumps(entry, default=str) + '\n')
    except OSError:
        pass


async def run_call(cfg: dict[str, Any], message: dict[str, Any]) -> dict[str, Any]:
    """Run one call from the server here, within this PC's limits."""
    from cognitrix.common.process_security import HostProcessMode
    from cognitrix.tools.base import ToolManager
    from cognitrix.tools.utils import ToolExecutionContext, reset_execution_context, set_execution_context

    call_id = message.get('id')
    name = str(message.get('tool') or '')
    args = message.get('args') if isinstance(message.get('args'), dict) else {}
    ctx = message.get('ctx') if isinstance(message.get('ctx'), dict) else {}

    def fail(code: str, text: str) -> dict[str, Any]:
        _log({'at': time.time(), 'tool': name, 'ok': False, 'error': code})
        return {'type': 'result', 'id': call_id, 'ok': False, 'error': code, 'message': text}

    from cognitrix.file_changes.snapshots import FILE_SNAPSHOT
    from cognitrix.produced_files.sources import PC_FILE_BYTES, PC_NEW_FILES
    special = (undo.CHANGES, undo.UNDO, PC_NEW_FILES, PC_FILE_BYTES, FILE_SNAPSHOT)
    power = (APPS if name in (SCREEN, SCREEN_VIDEO)
             else FILES if name in special or name == HARNESS_MEMORY else tool_power(name))
    if power is None:
        return fail('not_allowed', f"{name} doesn't run on a paired PC.")
    if name == SCREEN_VIDEO and args.get('action') != 'start':
        # Ending a video is always allowed (paused or not): it stops the capture.
        return await _run_video_call(call_id, args, fail)
    if name == SCREEN_VIDEO and RECORD not in clean_powers(cfg.get('powers')) and not args.get('person_allowed'):
        # Its owner can switch it on here, or allow it in the chat (Record Screen asks them).
        return fail('unavailable', 'Screen recording is switched off on this PC. Turn on recording with Record '
                    'Screen: it asks the person, and allows this screen for the chat.')
    if cfg.get('paused'):
        return fail('paused', 'Agents are paused on this PC.')
    if power not in clean_powers(cfg.get('powers')):
        return fail(f'no_{power}', f'{power} is switched off on this PC.')
    if name == SCREEN_VIDEO:
        global _video_peer
        _video_peer = str(cfg.get('peer') or '')  # its link lost: the video stops here
        return await _run_video_call(call_id, args, fail)
    if power == APPS:
        return await _run_app_call(call_id, name, args, ctx, fail)
    if name == HARNESS_MEMORY:
        return await _run_harness_call(call_id, args, fail)
    if power == COMMANDS and _folders_for(cfg) and not _folders_for(cfg, for_commands=True):
        return fail('read_only', 'Every folder on this PC is shared read only, and a command could change files, so '
                    'commands are refused. Ask the person to share a folder as read & write to run commands.')
    folders = _folders_for(cfg, for_commands=power == COMMANDS)
    only = {_norm_path(p) for p in (ctx.get('only_folders') or []) if isinstance(p, str) and p.strip()}
    if only and folders:
        # A chat in a project uses only the project's folders on this PC.
        from cognitrix.common.folders import Folder
        folders = [Folder(f.path, f.access, f.name, i == 0)
                   for i, f in enumerate(f for f in folders if _norm_path(f.path) in only)]
        if not folders:
            return fail('outside_project', "This chat's project doesn't use any of the folders this call needs on "
                        'this PC. Ask the person to add the folder to the project.')
    if not folders:
        return fail('no_folders', "This PC hasn't shared any folders (or they were moved). Ask the person to add one "
                    'on the PC.')
    tool = None if name in special else ToolManager.get_by_name(name)
    if tool is None and name not in special:
        return fail('not_allowed', f'{name} is not available on this PC.')
    if name != 'Bash':
        args.pop('approved', None)
    context = ToolExecutionContext(
        user_id=f"paired:{cfg.get('device_id') or 'pc'}",
        session_id=str(ctx.get('session_id') or '') or None,
        agent_id=str(ctx.get('agent_id') or '') or None,
        task_id=str(ctx.get('task_id') or '') or None,
        host_process_mode=HostProcessMode.TRUSTED_LOCAL if power == COMMANDS else HostProcessMode.DENY,
        folders=folders,
        device_host=True,
    )
    token = set_execution_context(context)
    started = time.time()
    try:
        if name in (undo.CHANGES, undo.UNDO):
            return _run_undo_call(call_id, name, args, ctx, fail)
        if name in (PC_NEW_FILES, PC_FILE_BYTES):
            return await _run_files_call(call_id, name, args, fail)
        if name == FILE_SNAPSHOT:
            return await _run_snapshot_call(call_id, args, ctx, folders, fail)
        if name in undo.EDIT_TOOLS:
            _keep_for_undo(ctx, args)
        validated = tool.validate_parameters(dict(args)) if hasattr(tool, 'validate_parameters') else dict(args)
        text = _text(await tool.run(**validated))
    except Exception as exc:
        logger.warning('A call from the server failed here', exc_info=True)
        return fail('failed', f'{name} failed on the PC: {exc}')
    finally:
        reset_execution_context(token)
    _log({'at': started, 'tool': name, 'ok': True, 'seconds': round(time.time() - started, 1),
          'command': args.get('command'), 'path': args.get('file_path') or args.get('path')})
    return {'type': 'result', 'id': call_id, 'ok': True, 'text': text}


async def _run_files_call(call_id: Any, name: str, args: dict[str, Any], fail) -> dict[str, Any]:
    """Files the chat made here (for the shelf under a reply), or one piece
    of a file an agent shared (cognitrix/produced_files)."""
    from cognitrix.produced_files import sources
    try:
        if name == sources.PC_NEW_FILES:
            out = await asyncio.to_thread(sources.pc_new_files, float(args.get('since') or 0))
        else:
            out = await asyncio.to_thread(sources.pc_file_bytes, str(args.get('path') or ''),
                                          int(args.get('offset') or 0), int(args.get('length') or 0))
    except Exception as exc:
        return fail('failed', str(exc))
    return {'type': 'result', 'id': call_id, 'ok': True, 'text': json.dumps(out)}


async def _run_snapshot_call(call_id: Any, args: dict[str, Any], ctx: dict[str, Any], folders: list[Any],
                             fail) -> dict[str, Any]:
    """The chat's writable folders here compared with how they were when the
    chat started working in them (cognitrix/file_changes/snapshots.py), so the
    chat's changes view shows what commands and coding agent CLIs changed."""
    from cognitrix.file_changes import snapshots
    session_id = str(ctx.get('session_id') or '')
    if not session_id:
        return fail('bad_call', 'No chat to compare files for.')
    roots = [str(f.path) for f in folders if getattr(f, 'writable', False)]
    try:
        out = await asyncio.to_thread(snapshots.pc_call, args, roots, session_id)
    except Exception as exc:
        return fail('failed', str(exc))
    return {'type': 'result', 'id': call_id, 'ok': True, 'text': json.dumps(out)}


async def _run_harness_call(call_id: Any, args: dict[str, Any], fail) -> dict[str, Any]:
    """What the coding agent CLIs here keep about the person, for an import
    they started in Settings › Memory. Only the CLIs' own fixed files."""
    from cognitrix.memory import harness_sources
    action = args.get('action')
    only = args.get('only')
    if action not in ('list', 'read') or (action == 'read' and not isinstance(only, list)):
        return fail('bad_call', "Say 'list', or 'read' with the files the person picked.")
    try:
        if action == 'list':
            out = await asyncio.to_thread(harness_sources.scan, with_text=False)
        else:
            picked = [str(p) for p in only[:500] if isinstance(p, str)]
            out = await asyncio.to_thread(harness_sources.scan, with_text=True, only=picked)
    except Exception as exc:
        return fail('failed', str(exc))
    _log({'at': time.time(), 'tool': HARNESS_MEMORY, 'ok': True, 'action': action,
          'files': sum(len(h['files']) for h in out['harnesses'])})
    # Whole JSON under the hub's limit (it cuts longer answers): leave out the
    # biggest file until it fits. Escapes can make the JSON longer than the text.
    text = json.dumps(out, ensure_ascii=False)
    while len(text) > MAX_RESULT_CHARS - 1000:
        read = [f for h in out['harnesses'] for f in h['files'] if f.get('text')]
        if not read:
            break
        biggest = max(read, key=lambda f: len(json.dumps(f['text'], ensure_ascii=False)))
        biggest['text'], biggest['chars'] = '', 0
        text = json.dumps(out, ensure_ascii=False)
    return {'type': 'result', 'id': call_id, 'ok': True, 'text': text, 'effect': 'read'}


def _norm_path(path: str) -> str:
    return str(path or '').replace('\\', '/').rstrip('/').lower()


def _keep_for_undo(ctx: dict[str, Any], args: dict[str, Any]) -> None:
    """Before an agent's Write or Edit: keep the file as it is, so the chat can undo."""
    from cognitrix.common.folders import resolve_path
    raw = args.get('file_path') or args.get('path')
    if not raw:
        return
    try:
        undo.remember(str(ctx.get('session_id') or ctx.get('task_id') or ''), resolve_path(str(raw), write=True))
    except Exception:
        # The tool itself will say why the path is refused; a failed copy must not block the edit.
        logger.debug('Could not keep a copy for undo', exc_info=True)


def _run_undo_call(call_id: Any, name: str, args: dict[str, Any], ctx: dict[str, Any], fail) -> dict[str, Any]:
    """The chat's changed files on this PC, or putting some of them back."""
    from cognitrix.common.folders import resolve_path
    chat = str(ctx.get('session_id') or ctx.get('task_id') or '')
    if not chat:
        return fail('failed', 'Which chat? No chat was given.')
    if name == undo.CHANGES:
        return {'type': 'result', 'id': call_id, 'ok': True, 'text': json.dumps({'changes': undo.changes(chat)})}
    paths = args.get('paths')
    paths = None if paths is None else [str(p) for p in paths if p]
    results = undo.restore(chat, paths, lambda p: resolve_path(p, write=True))
    _log({'at': time.time(), 'tool': 'Undo', 'ok': all(r['ok'] for r in results),
          'paths': [r['path'] for r in results]})
    return {'type': 'result', 'id': call_id, 'ok': True, 'text': json.dumps({'restored': results})}


def _screen_image(max_width: int = 1280) -> str:
    """This PC's whole screen as a JPEG data URI, scaled down for the web."""
    import base64
    import io

    from cognitrix.tools.misc import _grab_screen

    img = _grab_screen().convert('RGB')
    if img.width > max_width:
        img = img.resize((max_width, round(img.height * max_width / img.width)))
    buf = io.BytesIO()
    img.save(buf, format='JPEG', quality=70)
    return 'data:image/jpeg;base64,' + base64.b64encode(buf.getvalue()).decode()


async def _run_app_call(call_id: Any, name: str, args: dict[str, Any], ctx: dict[str, Any], fail) -> dict[str, Any]:
    """The window tools, always on this PC's own screen (computer='person'),
    or the web's view of the screen. Screenshots go back with the answer."""
    from cognitrix.computer.pacing import normalize_pacing, turn_action_pacing
    from cognitrix.tasks import evidence
    from cognitrix.tools.base import ToolManager
    from cognitrix.tools.misc import coords_normalized, end_image_collection, start_image_collection
    from cognitrix.tools.utils import ToolExecutionContext, reset_execution_context, set_execution_context

    started = time.time()
    if name == SCREEN:
        try:
            image = await asyncio.to_thread(_screen_image)
        except Exception as exc:
            return fail('failed', f"Couldn't capture the screen: {exc}")
        return {'type': 'result', 'id': call_id, 'ok': True, 'text': '', 'images': [image], 'effect': evidence.READ}
    tool = ToolManager.get_by_name(name)
    if tool is None:
        return fail('not_allowed', f'{name} is not available on this PC.')
    args = {**args, 'computer': 'person'}
    context = ToolExecutionContext(
        user_id='paired', session_id=str(ctx.get('session_id') or '') or None,
        agent_id=str(ctx.get('agent_id') or '') or None, device_host=True)
    token = None
    img_token = None
    norm_token = None
    pacing_token = None
    try:
        token = set_execution_context(context)
        img_token, images = start_image_collection()
        norm_token = coords_normalized.set(bool(ctx.get('coords_normalized')))
        raw_pacing = ctx.get('pacing')
        if raw_pacing is not None and str(raw_pacing).strip():
            pacing_token = turn_action_pacing.set(normalize_pacing(raw_pacing))
        validated = tool.validate_parameters(dict(args)) if hasattr(tool, 'validate_parameters') else dict(args)
        if 'parent' in set(getattr(tool, 'internal_params', None) or []):
            # Who is acting, so one agent can't act on another agent's look at a window.
            from types import SimpleNamespace
            who = str(ctx.get('agent_id') or ctx.get('session_id') or '') or None
            validated['parent'] = SimpleNamespace(id=who, name=None) if who else None
        raw = await tool.run(**validated)
        res_text, failed = evidence.result_of(raw)
        text = _text(raw)
        if not text and res_text:
            text = res_text
        effect = evidence.effect_of(name, text or res_text, failed=failed)
    except Exception as exc:
        logger.warning('A window call from the server failed here', exc_info=True)
        return fail('failed', f'{name} failed on the PC: {exc}')
    finally:
        if pacing_token is not None:
            turn_action_pacing.reset(pacing_token)
        if norm_token is not None:
            coords_normalized.reset(norm_token)
        if img_token is not None:
            end_image_collection(img_token)
        if token is not None:
            reset_execution_context(token)
    _log({'at': started, 'tool': name, 'ok': not failed, 'seconds': round(time.time() - started, 1),
          'target': args.get('target'), 'window': args.get('window_id')})
    return {'type': 'result', 'id': call_id, 'ok': True, 'text': text, 'images': images[:4], 'effect': effect}


_video: Any = None  # this PC's screen video (cognitrix/computer/screen_video.py)
_video_peer = ''  # the device that started the last one


def _screen_video() -> Any:
    global _video
    if _video is None:
        from cognitrix.computer.screen_video import ScreenVideo
        _video = ScreenVideo()
    return _video


def screen_recording() -> bool:
    """Is an agent's screen video being made on this PC right now?"""
    return _video is not None and _video.running


def link_lost(peer: str) -> None:
    """The device that started this PC's screen video went away: stop it here."""
    if peer and peer == _video_peer and screen_recording():
        stop_screen_video()


def stop_screen_video() -> None:
    """Stop and delete every screen video here, now (pause, a power switched
    off, the person's Stop, the link to the server lost). Never raises."""
    if _video is None:
        return
    try:
        _video.discard(None)
        _log({'at': time.time(), 'tool': 'Screen video', 'ok': True, 'action': 'stopped here'})
    except Exception:
        logger.warning('Could not stop the screen video here', exc_info=True)


async def _run_video_call(call_id: Any, args: dict[str, Any], fail) -> dict[str, Any]:
    """A video of this PC's screen while an agent works on it: 'start',
    'stop', 'read' (a piece, base64) or 'discard', each for the recording
    named by ``token``. 'unavailable' when this PC can't record (no ffmpeg,
    or recording is switched off here), so the server stops asking."""
    import base64

    from cognitrix.computer.screen_video import VideoUnavailable

    video = _screen_video()
    action = args.get('action')
    token = str(args.get('token') or '') or None
    try:
        if action == 'start':
            # A pause while ffmpeg starts waits for it (one lock) and then ends it.
            out = await asyncio.to_thread(video.start, float(args.get('max_seconds') or 0), token or '')
        elif action == 'stop':
            out = await asyncio.to_thread(video.stop, token)
        elif action == 'read':
            data = await asyncio.to_thread(video.read, int(args.get('offset') or 0),
                                           int(args.get('length') or (1 << 20)), token)
            out = {'data': base64.b64encode(data).decode(), 'size': len(data)}
        elif action == 'discard':
            await asyncio.to_thread(video.discard, token)
            out = {}
        else:
            return fail('bad_call', "Say 'start', 'stop', 'read' or 'discard'.")
    except VideoUnavailable as exc:
        return fail('unavailable', str(exc))
    except Exception as exc:
        logger.warning('The screen video failed here', exc_info=True)
        return fail('failed', str(exc))
    if action in ('start', 'stop'):
        _log({'at': time.time(), 'tool': 'Screen video', 'ok': True, 'action': action})
    return {'type': 'result', 'id': call_id, 'ok': True, 'text': json.dumps(out)}
