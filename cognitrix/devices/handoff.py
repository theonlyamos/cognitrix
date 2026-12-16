"""Peer-to-peer coding thread handoff ("Continue on another machine").

Orchestrates transferring a chat's git working state (branch commits, binary-safe
staged and unstaged tracked changes, and non-ignored untracked files) from this
device to another paired device in the same device group over ``devices/calls.py``
and ``devices/files.py``.

Device ops registered here (loaded via ``cognitrix.devices.calls.load``):
- ``git_handoff_inspect``: inspect target checkout(s) on the receiving device.
- ``git_handoff_bundle``: stream an offered transfer bundle from sender to receiver
  in chunks (scoped to a single target device + random one-time token).
- ``git_handoff_apply``: pull, SHA-256 verify, stage-validate, and atomically apply
  a transfer bundle on the receiving device.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
import secrets
import tempfile
import time
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from cognitrix.devices import files, git_handoff, turns
from cognitrix.devices.calls import CallError, op

logger = logging.getLogger('cognitrix.devices')

MAX_PATH = 4096
APPLY_TIMEOUT_S = 300.0
BUNDLE_OFFER_TTL_S = APPLY_TIMEOUT_S
INSPECT_TIMEOUT_S = 30.0
_MAX_DISCOVERED_DIRS = 64
_MAX_TRANSFERS = 100

# token -> (target_device_id, bundle_path, limit_bytes, created_monotonic)
_OFFERED_BUNDLES: dict[str, tuple[str, Path, int, float]] = {}

# handoff_id -> transfer status record (owner-scoped on read)
_TRANSFERS: dict[str, dict[str, Any]] = {}


def _now_iso() -> str:
    return datetime.now(UTC).strftime('%Y-%m-%dT%H:%M:%SZ')


def _require_group_peer(peer: str) -> tuple[Any, str]:
    """Verify this device is in a group and ``peer`` is an active group member."""
    svc = turns.sync()
    if svc is None:
        raise CallError('refused', 'This device is no longer in your device group.')
    members = turns.members()
    me = svc.home.identity().id
    if not peer or peer == me or peer not in members:
        raise CallError('refused', 'Only another active device in your device group may run this request.')
    return svc, str(svc.engine.owner)


def _text_arg(args: dict[str, Any], key: str, *, limit: int = MAX_PATH) -> str:
    value = args.get(key)
    if value is None:
        return ''
    if not isinstance(value, str) or len(value) > limit:
        raise CallError('invalid', f"Invalid value for '{key}'.")
    return value.strip()


def _store_transfer(record: dict[str, Any]) -> None:
    _TRANSFERS[record['id']] = record
    if len(_TRANSFERS) > _MAX_TRANSFERS:
        # Evict oldest finished transfers first.
        ordered = sorted(
            _TRANSFERS.values(),
            key=lambda r: (r.get('status') not in ('completed', 'failed'), r.get('created_at') or ''),
        )
        for victim in ordered[:len(_TRANSFERS) - _MAX_TRANSFERS]:
            _TRANSFERS.pop(victim['id'], None)


def get_transfer(handoff_id: str, owner_id: str) -> dict[str, Any] | None:
    """Return a copy of a transfer status record if owned by ``owner_id``."""
    record = _TRANSFERS.get(str(handoff_id or ''))
    if record is None or str(record.get('owner_id') or '') != str(owner_id):
        return None
    return _public_transfer(record)


def list_transfers(owner_id: str, session_id: str | None = None) -> list[dict[str, Any]]:
    out = [
        _public_transfer(r)
        for r in _TRANSFERS.values()
        if str(r.get('owner_id') or '') == str(owner_id)
        and (session_id is None or str(r.get('session_id') or '') == str(session_id))
    ]
    out.sort(key=lambda r: r.get('created_at') or '', reverse=True)
    return out


def _public_transfer(record: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in record.items() if k != 'owner_id'}


@contextlib.contextmanager
def offer_bundle(device_id: str, bundle_path: Path, limit: int) -> Iterator[str]:
    """Expose a built bundle strictly to ``device_id`` under a single-transfer random token."""
    token = secrets.token_hex(16)
    _OFFERED_BUNDLES[token] = (device_id, bundle_path, limit, time.monotonic())
    try:
        yield token
    finally:
        _OFFERED_BUNDLES.pop(token, None)


# ---------------------------------------------------------------------------
# Folder authorization & git checkout discovery
# ---------------------------------------------------------------------------


async def _session_project_worktrees(session: Any, owner: str) -> list[Path]:
    """Return existing project repository worktrees owned by ``session`` on this device."""
    if session is None or not getattr(session, 'project_id', None):
        return []
    try:
        from cognitrix.projects.context import for_session
        from cognitrix.projects.repos import folder_names, host_folders, work_key

        project = await for_session(session, owner)
        if project is None or not project.repos or str(project.user_id) != str(owner):
            return []
        key = work_key(getattr(session, 'id', None), getattr(session, 'run_id', None))
        if not key:
            return []
        return [p.resolve() for p in host_folders(project.id, key, folder_names(project.repos).values())]
    except Exception:  # noqa: BLE001 - optional project lookup
        logger.debug('Could not resolve project worktrees for session', exc_info=True)
        return []


def _same_path(a: Path, b: Path) -> bool:
    return os.path.normcase(os.path.realpath(os.fspath(a))) == os.path.normcase(os.path.realpath(os.fspath(b)))


def _expand_home(raw: str) -> str:
    """Expand a leading ``~`` for the current user only (never ``~otheruser``)."""
    if raw == '~':
        return str(Path.home())
    if raw.startswith(('~/', '~\\')):
        return os.path.join(str(Path.home()), raw[2:].lstrip('/\\'))
    return raw


async def _validate_repo_folder(
    raw_path: str,
    session: Any,
    owner: str,
    *,
    require_git: bool = True,
) -> tuple[Path, bool]:
    """Authorize ``raw_path`` against this device's folder rules or ``session``'s project worktrees.

    Returns ``(resolved_path_or_repo_root, is_project_worktree)``.
    """
    from cognitrix.common.folders import FolderError, validate_folder

    text = str(raw_path or '').strip()
    if not text:
        raise git_handoff.HandoffError('invalid_path', 'Folder path is empty.', status=400)
    expanded = _expand_home(text)
    if not os.path.isabs(expanded):
        raise git_handoff.HandoffError('invalid_path', f"'{text}' is not a full folder path.", status=400)

    worktrees = await _session_project_worktrees(session, owner)
    try:
        resolved_str = os.path.realpath(expanded)
    except OSError as exc:
        raise git_handoff.HandoffError('invalid_path', f"Can't open '{text}': {exc}", status=400) from None

    for wt in worktrees:
        wt_real = os.path.realpath(os.fspath(wt))
        wt_prefix = wt_real if wt_real.endswith(os.sep) else wt_real + os.sep
        if resolved_str == wt_real:
            matched = Path(wt_real)
        elif resolved_str.startswith(wt_prefix):
            matched = Path(resolved_str)
        else:
            continue
        if require_git:
            repo_root = await asyncio.to_thread(git_handoff._resolve_repo_root, matched)  # noqa: SLF001
            if not _same_path(repo_root, wt):
                raise git_handoff.HandoffError(
                    'invalid_path',
                    f"'{text}' resolves outside the chat's project checkout.",
                    status=403,
                )
            return repo_root, True
        return matched, True

    scratch = session.scratch_path() if session is not None and hasattr(session, 'scratch_path') else None
    try:
        validated = validate_folder(expanded, 'write', scratch=scratch)
    except FolderError as exc:
        raise git_handoff.HandoffError('invalid_path', str(exc), status=400) from None

    folder_path = Path(validated.path)
    if not require_git:
        return folder_path, False

    repo_root = await asyncio.to_thread(git_handoff._resolve_repo_root, folder_path)  # noqa: SLF001
    # Never let git rev-parse --show-toplevel escape this install's allowed roots.
    try:
        validate_folder(str(repo_root), 'write', scratch=scratch)
    except FolderError as exc:
        raise git_handoff.HandoffError(
            'invalid_path',
            f"Git repository root '{repo_root}' is outside this device's allowed folders: {exc}",
            status=403,
        ) from None
    return repo_root, False


async def _session_base_folders(session: Any, owner: str) -> list[str]:
    """Raw folder paths configured on this device for ``session`` (own, else defaults)."""
    if session is None:
        return []
    own = getattr(session, 'folders', None)
    items: list[Any]
    if own is not None:
        items = list(own)
    else:
        from cognitrix.devices.folders import _defaults  # noqa: SLF001

        items = await _defaults(owner, str(getattr(session, 'agent_id', '') or ''),
                                getattr(session, 'project_id', None))
    out: list[str] = []
    for item in items:
        path = item.get('path') if isinstance(item, dict) else getattr(item, 'path', '')
        if isinstance(path, str) and path.strip():
            out.append(path.strip())
    return out


async def _discover_sender_repos(session: Any, owner: str) -> list[Path]:
    """Git repositories attached to ``session`` on this device (primary folder first)."""
    candidates: list[str] = []
    candidates.extend(await _session_base_folders(session, owner))
    for wt in await _session_project_worktrees(session, owner):
        candidates.append(str(wt))
    seen: set[str] = set()
    repos: list[Path] = []
    for raw in candidates:
        try:
            root, _ = await _validate_repo_folder(raw, session, owner, require_git=True)
        except git_handoff.HandoffError:
            continue
        key = os.path.normcase(os.path.realpath(os.fspath(root)))
        if key not in seen:
            seen.add(key)
            repos.append(root)
    return repos


def _scan_allowed_root_repos(repo_name: str = '') -> list[Path]:
    """Fast, bounded scan of allowed_roots() and their immediate subdirectories for git checkouts."""
    from cognitrix.common.folders import allowed_roots, is_blocked

    roots = allowed_roots()
    if not roots:
        # Desktop mode allows any non-blocked path; avoid scanning all of $HOME blindly,
        # but check common workspace roots if present or rely on session/agent folders.
        return []
    found: list[Path] = []
    checked = 0
    for root in roots:
        if not root.is_dir() or is_blocked(root):
            continue
        if (root / '.git').exists():
            found.append(root)
        try:
            children = sorted(root.iterdir(), key=lambda p: (p.name.lower() != repo_name.lower(), p.name.lower()))
        except OSError:
            continue
        for child in children:
            if checked >= _MAX_DISCOVERED_DIRS:
                break
            if child.name.startswith('.'):
                continue
            checked += 1
            try:
                if not child.is_dir() or child.is_symlink():
                    continue
                if (child / '.git').exists() and not is_blocked(child.resolve()):
                    found.append(child.resolve())
            except OSError:
                continue
    return found


async def _discover_receiver_candidates(
    session: Any,
    owner: str,
    *,
    expected_branch: str | None,
    expected_origin_canonical: str,
    expected_root_commits: list[str],
    repo_name: str,
) -> list[dict[str, Any]]:
    prioritized: list[tuple[int, str]] = []
    if session is not None and getattr(session, 'folders', None) is not None:
        for item in session.folders:
            path = item.get('path') if isinstance(item, dict) else getattr(item, 'path', '')
            if isinstance(path, str) and path.strip():
                prioritized.append((0, path.strip()))
    for wt in await _session_project_worktrees(session, owner):
        prioritized.append((1, str(wt)))
    if session is not None and getattr(session, 'folders', None) is None:
        for raw in await _session_base_folders(session, owner):
            prioritized.append((2, raw))
    for scanned in await asyncio.to_thread(_scan_allowed_root_repos, repo_name):
        prioritized.append((3, str(scanned)))

    seen: set[str] = set()
    inspected: list[tuple[int, dict[str, Any]]] = []
    for priority, raw in prioritized:
        try:
            root, _ = await _validate_repo_folder(raw, session, owner, require_git=True)
        except git_handoff.HandoffError:
            continue
        key = os.path.normcase(os.path.realpath(os.fspath(root)))
        if key in seen:
            continue
        seen.add(key)
        info = await asyncio.to_thread(
            git_handoff.inspect_target_repo,
            root,
            expected_branch=expected_branch,
            expected_origin_canonical=expected_origin_canonical,
            expected_root_commits=expected_root_commits,
        )
        if info.get('repo_matches'):
            inspected.append((priority, info))
    # Prefer the chat's own folder / project checkout over scanned roots, and ready/clean checkouts first.
    inspected.sort(key=lambda pair: (pair[0], not pair[1].get('ready'), not pair[1].get('clean'), pair[1].get('path') or ''))
    return [info for _, info in inspected]


# ---------------------------------------------------------------------------
# P2P Device Ops (Receiver + Sender Bundle Stream)
# ---------------------------------------------------------------------------


@op('git_handoff_bundle')
async def _op_git_handoff_bundle(peer: str, args: dict[str, Any], send) -> dict[str, Any]:
    """Stream an offered transfer bundle to the authorized target peer (strictly single-use)."""
    _require_group_peer(peer)
    token = _text_arg(args, 'token', limit=128)
    offered = _OFFERED_BUNDLES.get(token)
    if offered is None or offered[0] != peer:
        raise CallError('missing', 'That transfer bundle is no longer offered.')
    _, path, limit, created = offered
    if time.monotonic() - created > BUNDLE_OFFER_TTL_S:
        _OFFERED_BUNDLES.pop(token, None)
        raise CallError('missing', 'That transfer bundle offer has expired.')
    consumed = _OFFERED_BUNDLES.pop(token, None)
    if consumed is None or consumed[0] != peer:
        raise CallError('missing', 'That transfer bundle is no longer offered.')
    _, path, limit, _ = consumed
    return await files.send_file(path, send, limit)


@op('git_handoff_inspect')
async def _op_git_handoff_inspect(peer: str, args: dict[str, Any], send) -> dict[str, Any]:
    """Inspect candidate or explicit target git checkout(s) on this device."""
    from cognitrix.sessions.base import Session

    svc, owner = _require_group_peer(peer)
    sid = _text_arg(args, 'session_id', limit=64)
    session = await Session.get(sid) if sid else None
    if session is not None and not turns.can_run_on_device(session):
        raise CallError('refused', 'This chat cannot be transferred on this device.')

    target_path_raw = _text_arg(args, 'target_path')
    expected_branch = _text_arg(args, 'branch', limit=200) or None
    expected_origin = _text_arg(args, 'origin_canonical', limit=500)
    raw_roots = args.get('root_commits')
    expected_roots = [str(r) for r in raw_roots if git_handoff.sha_valid(r)] if isinstance(raw_roots, list) else []
    repo_name = _text_arg(args, 'repo_name', limit=200)

    target_info: dict[str, Any] | None = None
    candidates: list[dict[str, Any]] = []

    if target_path_raw:
        try:
            validated_path, _ = await _validate_repo_folder(target_path_raw, session, owner, require_git=False)
            target_info = await asyncio.to_thread(
                git_handoff.inspect_target_repo,
                validated_path,
                expected_branch=expected_branch,
                expected_origin_canonical=expected_origin,
                expected_root_commits=expected_roots,
            )
            if target_info.get('is_git_repo'):
                # Re-validate git toplevel stays inside allowed roots.
                await _validate_repo_folder(target_info['path'], session, owner, require_git=True)
        except git_handoff.HandoffError as exc:
            target_info = {
                'path': target_path_raw,
                'exists': False,
                'is_git_repo': False,
                'clean': False,
                'repo_matches': False,
                'ready': False,
                'blockers': [{'code': exc.code, 'message': exc.message}],
            }
    else:
        candidates = await _discover_receiver_candidates(
            session,
            owner,
            expected_branch=expected_branch,
            expected_origin_canonical=expected_origin,
            expected_root_commits=expected_roots,
            repo_name=repo_name,
        )
        if len(candidates) == 1:
            target_info = candidates[0]
        elif candidates and candidates[0].get('ready'):
            target_info = candidates[0]

    return {
        'device_id': svc.home.identity().id,
        'device_name': svc.home.identity().name,
        'target': target_info,
        'candidates': candidates,
    }


@op('git_handoff_apply')
async def _op_git_handoff_apply(peer: str, args: dict[str, Any], send) -> dict[str, Any]:
    """Pull, verify, stage-validate, and atomically apply a transfer bundle on this device."""
    from cognitrix.sessions.base import Session

    svc, owner = _require_group_peer(peer)
    handoff_id = _text_arg(args, 'handoff_id', limit=64)
    token = _text_arg(args, 'token', limit=128)
    target_path_raw = _text_arg(args, 'target_path')
    bundle_sha256 = _text_arg(args, 'bundle_sha256', limit=64).lower()
    bundle_size = args.get('bundle_size')
    include_secrets = args.get('include_secrets') is True
    switch_thread = args.get('switch_thread') is True
    sid = _text_arg(args, 'session_id', limit=64)

    if not handoff_id or not token or not target_path_raw or not re.fullmatch(r'[0-9a-f]{64}', bundle_sha256):
        raise CallError('invalid', 'Missing required transfer parameters.')
    if not isinstance(bundle_size, int) or isinstance(bundle_size, bool) or bundle_size <= 0:
        raise CallError('invalid', 'Invalid bundle size.')
    if bundle_size > git_handoff.DEFAULT_MAX_BUNDLE_BYTES:
        return {
            'ok': False,
            'error_code': 'bundle_too_large',
            'error': f'Transfer bundle ({bundle_size} bytes) exceeds this device\'s cap '
                     f'({git_handoff.DEFAULT_MAX_BUNDLE_BYTES} bytes).',
            'details': {'size': bundle_size, 'limit': git_handoff.DEFAULT_MAX_BUNDLE_BYTES},
        }

    session = await Session.get(sid) if sid else None
    if session is not None and not turns.can_run_on_device(session):
        raise CallError('refused', 'This chat cannot be transferred on this device.')

    try:
        target_root, is_project_worktree = await _validate_repo_folder(
            target_path_raw, session, owner, require_git=True,
        )
    except git_handoff.HandoffError as exc:
        return {'ok': False, 'error_code': exc.code, 'error': exc.message, 'details': exc.details}

    with tempfile.TemporaryDirectory(prefix='cognitrix-handoff-recv-') as tmp_str:
        bundle_dest = Path(tmp_str) / 'handoff.tar'
        await send({'stage': 'downloading'})
        try:
            got = await files.receive_file(
                peer,
                'git_handoff_bundle',
                {'token': token},
                bundle_dest,
                git_handoff.DEFAULT_MAX_BUNDLE_BYTES,
            )
        except CallError as exc:
            return {'ok': False, 'error_code': 'transfer_failed', 'error': exc.message, 'details': {'call_code': exc.code}}

        if got != bundle_size:
            return {
                'ok': False,
                'error_code': 'checksum_mismatch',
                'error': f'Received bundle size ({got}) does not match expected size ({bundle_size}).',
                'details': {'expected': bundle_size, 'actual': got},
            }

        await send({'stage': 'applying'})
        try:
            applied = await asyncio.to_thread(
                git_handoff.apply_bundle,
                bundle_dest,
                target_root,
                expected_sha256=bundle_sha256,
                allow_secrets=include_secrets,
            )
        except git_handoff.HandoffError as exc:
            return {
                'ok': False,
                'error_code': exc.code,
                'error': exc.message,
                'details': exc.details,
            }

    folders_updated = False
    if switch_thread and session is not None and not getattr(session, 'run_id', None) and not is_project_worktree:
        try:
            from cognitrix.common.folders import Folder, folders_to_dicts, normalize_folders

            scratch = session.scratch_path()
            existing = normalize_folders(session.folders, validate=False, scratch=scratch) if session.folders else []
            target_folder = Folder(path=str(target_root), access='write', name=target_root.name, primary=True)
            merged = [target_folder, *(
                Folder(f.path, f.access, f.name, primary=False)
                for f in existing
                if not _same_path(f.root, target_root)
            )]
            checked = normalize_folders(merged, validate=True, scratch=scratch)
            await session.set_folders(folders_to_dicts(checked))
            folders_updated = True
        except Exception:  # noqa: BLE001 - git apply already succeeded; don't roll it back
            logger.debug('Could not update target session folders after handoff', exc_info=True)

    return {
        **applied,
        'device_id': svc.home.identity().id,
        'device_name': svc.home.identity().name,
        'folders_updated': folders_updated,
    }


# ---------------------------------------------------------------------------
# Sender orchestration (called by authenticated API routes)
# ---------------------------------------------------------------------------


def _paired_other_devices(svc: Any) -> list[dict[str, Any]]:
    me = svc.home.identity().id
    out: list[dict[str, Any]] = []
    for row in svc.engine.devices():
        if row.get('removed_at') or row['id'] == me:
            continue
        channel = svc.channels.get(row['id'])
        out.append({
            'id': row['id'],
            'name': str(row.get('name') or row['id']),
            'platform': str(row.get('platform') or ''),
            'online': channel is not None,
            'supports_calls': bool(getattr(channel, 'supports_calls', False)) if channel is not None else None,
        })
    return out


async def inspect_handoff(
    owner_id: str,
    session: Any,
    *,
    source_path: str | None = None,
    target_device: str | None = None,
    target_path: str | None = None,
    include_secrets: bool = False,
) -> dict[str, Any]:
    """Inspect transferable git state on sender and optionally preflight a target paired device."""
    svc = turns.sync()
    if svc is None:
        raise git_handoff.HandoffError('not_grouped', 'Pair another device first in Settings › Devices.', status=400)
    if not turns.can_run_on_device(session):
        raise git_handoff.HandoffError('refused', 'Only a personal, synced chat can be handed off.', status=403)

    discovered = await _discover_sender_repos(session, owner_id)
    source_candidates = [str(p) for p in discovered]

    selected_source: Path | None = None
    source_info: dict[str, Any] | None = None
    if source_path:
        selected_source, _ = await _validate_repo_folder(source_path, session, owner_id, require_git=True)
        if str(selected_source) not in source_candidates:
            source_candidates.insert(0, str(selected_source))
    elif discovered:
        selected_source = discovered[0]

    if selected_source is not None:
        source_info = await asyncio.to_thread(
            git_handoff.inspect_repo,
            selected_source,
            include_secrets=include_secrets,
        )

    devices = _paired_other_devices(svc)
    target_result: dict[str, Any] | None = None

    if target_device:
        if target_device not in turns.members() or target_device == turns.this_device():
            raise git_handoff.HandoffError('unknown_device', 'That device is not another device of your group.', status=404)
        inspect_args: dict[str, Any] = {'session_id': str(session.id)}
        if target_path:
            inspect_args['target_path'] = target_path
        if source_info is not None:
            inspect_args['branch'] = source_info.get('branch') or ''
            inspect_args['repo_name'] = (source_info.get('repo') or {}).get('name') or ''
            inspect_args['origin_canonical'] = (source_info.get('repo') or {}).get('origin_canonical') or ''
            inspect_args['root_commits'] = (source_info.get('repo') or {}).get('root_commits') or []
        try:
            target_result = await svc.call(target_device, 'git_handoff_inspect', inspect_args,
                                           timeout=INSPECT_TIMEOUT_S)
        except CallError as exc:
            name = turns.name_of(target_device)
            if exc.code == 'unknown':
                raise git_handoff.HandoffError(
                    'update_required',
                    f'{name} needs an update before it can receive handoffs.',
                    status=409,
                ) from None
            status = {'offline': 503, 'interrupted': 503, 'refused': 403, 'missing': 404}.get(exc.code, 400)
            raise git_handoff.HandoffError(exc.code, exc.message, status=status) from None

        # Re-compute exact commit count & divergence against target's known commits when available.
        target_repo = target_result.get('target') if isinstance(target_result, dict) else None
        if selected_source is not None and isinstance(target_repo, dict) and target_repo.get('is_git_repo'):
            source_info = await asyncio.to_thread(
                git_handoff.inspect_repo,
                selected_source,
                include_secrets=include_secrets,
                known_target_commits=target_repo.get('known_commits') or None,
                target_branch_sha=target_repo.get('branch_sha') or None,
            )

    return {
        'session_id': str(session.id),
        'this_device': {'id': svc.home.identity().id, 'name': svc.home.identity().name},
        'devices': devices,
        'source_candidates': source_candidates,
        'source': source_info,
        'target_device': target_device,
        'target': target_result,
    }


def _http_status_for_code(code: str) -> int:
    return {
        'not_a_git_repo': 400,
        'invalid_path': 400,
        'invalid_bundle': 400,
        'checksum_mismatch': 400,
        'unsafe_path': 400,
        'refused': 403,
        'unknown_device': 404,
        'invalid_repo_state': 409,
        'target_dirty': 409,
        'branch_diverged': 409,
        'branch_in_other_worktree': 409,
        'missing_base_commit': 409,
        'repo_mismatch': 409,
        'untracked_conflict': 409,
        'target_required': 409,
        'repo_busy': 409,
        'turn_busy': 409,
        'update_required': 409,
        'file_too_large': 413,
        'bundle_too_large': 413,
        'offline': 503,
        'interrupted': 503,
        'sync': 503,
        'no_git': 503,
    }.get(code, 500)


async def execute_handoff(
    owner_id: str,
    session: Any,
    *,
    target_device: str,
    source_path: str | None = None,
    target_path: str | None = None,
    include_secrets: bool = False,
    stash_on_sender: bool = False,
    switch_thread: bool = True,
) -> dict[str, Any]:
    """Package, transmit, verify, and apply a chat's working state on ``target_device``.

    Sender working tree remains untouched until the target confirms apply succeeded.
    """
    svc = turns.sync()
    if svc is None:
        raise git_handoff.HandoffError('not_grouped', 'This device is not in a device group.', status=400)
    if not turns.can_run_on_device(session):
        raise git_handoff.HandoffError('refused', 'Only a personal, synced chat can be handed off.', status=403)
    if target_device not in turns.members() or target_device == turns.this_device():
        raise git_handoff.HandoffError('unknown_device', 'That device is not another device of your group.', status=404)

    sid = str(session.id)
    holder = turns.held_elsewhere(session)
    if holder or sid in svc.local_turns:
        raise git_handoff.HandoffError(
            'turn_busy',
            'Wait for the current turn to finish before handing off this chat.',
            status=409,
        )

    if source_path:
        src_root, _ = await _validate_repo_folder(source_path, session, owner_id, require_git=True)
    else:
        discovered = await _discover_sender_repos(session, owner_id)
        if not discovered:
            raise git_handoff.HandoffError(
                'not_a_git_repo',
                'This chat has no git repository in its working folders on this device.',
                status=400,
            )
        src_root = discovered[0]

    handoff_id = uuid.uuid4().hex
    target_name = turns.name_of(target_device)
    record: dict[str, Any] = {
        'id': handoff_id,
        'owner_id': str(owner_id),
        'session_id': sid,
        'source_device': svc.home.identity().id,
        'source_device_name': svc.home.identity().name,
        'target_device': target_device,
        'target_device_name': target_name,
        'source_path': str(src_root),
        'target_path': str(target_path or ''),
        'status': 'preparing',
        'stage': 'inspecting',
        'created_at': _now_iso(),
        'completed_at': None,
        'include_secrets': bool(include_secrets),
        'stash_on_sender': bool(stash_on_sender),
        'switch_thread': bool(switch_thread),
        'excluded_secrets': [],
        'applied': None,
        'stashed': False,
        'stash_ref': '',
        'stash_note': '',
        'thread_switched': False,
        'error_code': '',
        'error': '',
        'error_details': {},
    }
    _store_transfer(record)

    def _fail(code: str, message: str, *, status: int | None = None, details: dict[str, Any] | None = None) -> None:
        record['status'] = 'failed'
        record['stage'] = 'failed'
        record['completed_at'] = _now_iso()
        record['error_code'] = code
        record['error'] = message
        record['error_details'] = dict(details or {})
        raise git_handoff.HandoffError(code, message, status=status or _http_status_for_code(code),
                                       details={**(details or {}), 'handoff_id': handoff_id})

    # 1. Inspect source minimally for repo identity & branch so target can preflight.
    try:
        src_preview = await asyncio.to_thread(
            git_handoff.inspect_repo, src_root, include_secrets=include_secrets,
        )
    except git_handoff.HandoffError as exc:
        _fail(exc.code, exc.message, status=exc.status, details=exc.details)

    if not src_preview.get('ready'):
        first = (src_preview.get('blockers') or [{}])[0]
        _fail(str(first.get('code') or 'invalid_repo_state'),
              str(first.get('message') or 'Source repository cannot be transferred.'))

    # 2. Preflight target device (sync_first=True ensures chat exists there too).
    inspect_args: dict[str, Any] = {
        'session_id': sid,
        'branch': src_preview['branch'],
        'repo_name': src_preview['repo']['name'],
        'origin_canonical': src_preview['repo']['origin_canonical'],
        'root_commits': src_preview['repo']['root_commits'],
    }
    if target_path:
        inspect_args['target_path'] = target_path

    try:
        target_inspect = await svc.call(
            target_device,
            'git_handoff_inspect',
            inspect_args,
            timeout=INSPECT_TIMEOUT_S,
            sync_first=True,
        )
    except CallError as exc:
        if exc.code == 'unknown':
            _fail('update_required', f'{target_name} needs an update before it can receive handoffs.', status=409)
        _fail(exc.code, exc.message)

    target_repo = target_inspect.get('target') if isinstance(target_inspect, dict) else None
    if not isinstance(target_repo, dict) or not target_repo.get('path'):
        _fail(
            'target_required',
            f'No matching git checkout was found automatically on {target_name}. Choose the target folder and retry.',
            status=409,
        )
    resolved_target_path = str(target_repo['path'])
    record['target_path'] = resolved_target_path

    if not target_repo.get('ready'):
        first = (target_repo.get('blockers') or [{}])[0]
        _fail(
            str(first.get('code') or 'invalid_repo_state'),
            str(first.get('message') or f'{target_name} is not ready to receive this transfer.'),
            details={'dirty_files': target_repo.get('dirty_files') or []},
        )

    # 3. Build self-contained bundle in a temp dir (sender working tree stays completely untouched).
    record['stage'] = 'bundling'
    with tempfile.TemporaryDirectory(prefix='cognitrix-handoff-send-') as tmp_str:
        bundle_path = Path(tmp_str) / f'handoff-{handoff_id}.tar'
        try:
            built = await asyncio.to_thread(
                git_handoff.build_bundle,
                src_root,
                bundle_path,
                known_target_commits=target_repo.get('known_commits') or None,
                target_branch_sha=target_repo.get('branch_sha') or None,
                include_secrets=include_secrets,
                handoff_id=handoff_id,
            )
        except git_handoff.HandoffError as exc:
            _fail(exc.code, exc.message, status=exc.status, details=exc.details)

        record['excluded_secrets'] = list(built.manifest.get('excluded_secrets') or [])

        # 4. Offer bundle to target_device only and invoke git_handoff_apply.
        record['status'] = 'transferring'
        record['stage'] = 'transferring'

        async def on_event(event: Any) -> None:
            if isinstance(event, dict) and isinstance(event.get('stage'), str):
                stage = event['stage']
                record['stage'] = stage
                if stage == 'applying':
                    record['status'] = 'applying'

        try:
            with offer_bundle(target_device, built.path, git_handoff.DEFAULT_MAX_BUNDLE_BYTES) as token:
                reply = await svc.call(
                    target_device,
                    'git_handoff_apply',
                    {
                        'handoff_id': handoff_id,
                        'token': token,
                        'bundle_size': built.archive_size,
                        'bundle_sha256': built.archive_sha256,
                        'target_path': resolved_target_path,
                        'session_id': sid,
                        'switch_thread': bool(switch_thread),
                        'include_secrets': bool(include_secrets),
                    },
                    on_event=on_event,
                    timeout=APPLY_TIMEOUT_S,
                )
        except CallError as exc:
            if exc.code == 'unknown':
                _fail('update_required', f'{target_name} needs an update before it can receive handoffs.', status=409)
            _fail(exc.code, exc.message)

    # 5. Require explicit receiver confirmation before touching anything on sender.
    if not isinstance(reply, dict) or reply.get('ok') is not True:
        code = str((reply or {}).get('error_code') or 'apply_failed') if isinstance(reply, dict) else 'apply_failed'
        msg = str((reply or {}).get('error') or 'Target device failed to apply transfer.') if isinstance(reply, dict) else 'Target device failed to apply transfer.'
        details = (reply or {}).get('details') if isinstance(reply, dict) and isinstance((reply or {}).get('details'), dict) else {}
        _fail(code, msg, details=details)

    record['applied'] = reply

    # 6. Optional opt-in stash on sender — ONLY after receiver confirmed apply succeeded!
    if stash_on_sender:
        try:
            stash_res = await asyncio.to_thread(
                git_handoff.stash_sender_changes,
                src_root,
                handoff_id=handoff_id,
                target_device_name=target_name,
                transferred_paths=built.transferred_paths,
                excluded_secrets=record['excluded_secrets'],
            )
            record['stashed'] = bool(stash_res.get('stashed'))
            record['stash_ref'] = str(stash_res.get('stash_ref') or '')
            record['stash_note'] = str(stash_res.get('reason') or '')
        except git_handoff.HandoffError as exc:
            # Receiver already succeeded; surface stash error as a non-fatal warning rather than losing status.
            record['stashed'] = False
            record['stash_note'] = f'Could not stash sender changes: {exc.message}'

    # 7. Optionally switch chat runs_on to target_device.
    if switch_thread and not getattr(session, 'run_id', None):
        try:
            if getattr(session, 'computer', None):
                from cognitrix.browser.act import without_sites
                from cognitrix.sessions.base import Session

                granted = without_sites(getattr(session, 'granted_access', None))
                await Session.update_one({'id': sid}, {'computer': None, 'granted_access': granted})
                session.computer = None
                session.granted_access = granted
            turns.validate_pick(session, target_device)
            await session.set_runs_on(target_device)
            record['thread_switched'] = True
        except Exception:  # noqa: BLE001 - git transfer succeeded
            logger.debug('Could not switch session %s runs_on to %s after handoff', sid, target_device, exc_info=True)
            record['thread_switched'] = False

    record['status'] = 'completed'
    record['stage'] = 'completed'
    record['completed_at'] = _now_iso()
    return _public_transfer(record)
