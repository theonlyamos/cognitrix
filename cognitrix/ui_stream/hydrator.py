"""Bounded async read-only hydrator for Phase 2 streaming ``cognitrix-ui`` nodes.

Resolves ``ArtifactImage``, ``FilePreview``, and ``Chart source="tool_call_id"``
with a strict concurrency cap (``asyncio.Semaphore(4)``), enforcing owner,
session, and workspace-scope authorization with zero path traversal and zero
mutating side effects.
"""
from __future__ import annotations

import asyncio
import json
import logging
import mimetypes
import os
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from cognitrix.ui_stream.validator import HydrationRef

logger = logging.getLogger('cognitrix.log')

MAX_CONCURRENT_HYDRATIONS = 4
MAX_HYDRATIONS_PER_TURN = 32
MAX_FILE_PREVIEW_BYTES = 2048
MAX_TOOL_DATA_BYTES = 32 * 1024

EmitFn = Callable[[dict[str, Any]], Any]
OnHydratedFn = Callable[[str, str, dict[str, Any]], Any]
ArtifactResolverFn = Callable[[str, str, str, str], Awaitable[dict[str, Any] | None]]
FileResolverFn = Callable[[str, str, str, str, tuple[Path, ...]], Awaitable[dict[str, Any] | None]]
ToolResolverFn = Callable[[str], Awaitable[dict[str, Any] | None]]


def _has_path_traversal(raw: str) -> bool:
    """Reject NUL bytes, ``..`` segments, home expansion, and drive/UNC tricks."""
    if not raw or '\x00' in raw:
        return True
    normalized = raw.replace('\\', '/')
    if normalized.startswith('~') or normalized.startswith('//'):
        return True
    for part in normalized.split('/'):
        if part == '..':
            return True
    return False


def _resolve_workspace_file(ref_id: str, workspace_roots: tuple[Path, ...]) -> dict[str, Any] | None:
    """Strictly read-only metadata + bounded preview for a file inside ``workspace_roots``."""
    if not workspace_roots or _has_path_traversal(ref_id):
        return None
    raw_path = Path(ref_id)
    candidates: list[tuple[Path, Path]] = []
    for root in workspace_roots:
        try:
            resolved_root = root.resolve(strict=True)
        except OSError:
            continue
        if not resolved_root.is_dir():
            continue
        if raw_path.is_absolute():
            candidate = raw_path
        else:
            candidate = resolved_root / raw_path
        candidates.append((resolved_root, candidate))

    for resolved_root, candidate in candidates:
        try:
            resolved_target = candidate.resolve(strict=True)
        except OSError:
            continue
        try:
            if not resolved_target.is_relative_to(resolved_root):
                continue
        except ValueError:
            continue
        if not resolved_target.is_file():
            continue
        try:
            st = resolved_target.stat()
        except OSError:
            continue
        mime, _ = mimetypes.guess_type(str(resolved_target))
        mime_type = mime or 'application/octet-stream'
        preview = ''
        if mime_type.startswith('text/') or mime_type in (
            'application/json',
            'application/xml',
            'application/javascript',
            'application/x-yaml',
        ) or resolved_target.suffix.lower() in (
            '.md', '.txt', '.py', '.ts', '.tsx', '.js', '.jsx', '.json', '.csv', '.yaml', '.yml', '.toml', '.sql',
        ):
            try:
                with resolved_target.open('rb') as fh:
                    raw_bytes = fh.read(MAX_FILE_PREVIEW_BYTES)
                if b'\x00' not in raw_bytes:
                    preview = raw_bytes.decode('utf-8', errors='replace')
            except OSError:
                preview = ''
        rel_display = resolved_target.relative_to(resolved_root).as_posix()
        return {
            'id': ref_id,
            'kind': 'workspace_file',
            'filename': resolved_target.name,
            'relative_path': rel_display,
            'mime_type': mime_type,
            'size_bytes': int(st.st_size),
            'preview': preview,
        }
    return None


async def _default_artifact_resolver(
    ref_id: str,
    owner_user_id: str,
    session_id: str,
    agent_id: str,
) -> dict[str, Any] | None:
    if not ref_id or not owner_user_id:
        return None
    from cognitrix.artifacts import Artifact

    artifact = await Artifact.get(ref_id)
    if artifact is None:
        return None
    # Never expose TaskRun artifacts through chat UI hydration.
    if getattr(artifact, 'run_id', None) is not None:
        return None
    if str(getattr(artifact, 'user_id', '') or '') != str(owner_user_id):
        return None
    if session_id and str(getattr(artifact, 'session_id', '') or '') != str(session_id):
        return None
    art_agent = str(getattr(artifact, 'agent_id', '') or '')
    if agent_id and art_agent and art_agent != str(agent_id):
        return None
    aid = str(artifact.id)
    return {
        'id': aid,
        'url': f'/api/v1/artifacts/{aid}',
        'thumbnail_url': f'/api/v1/artifacts/{aid}?variant=thumbnail',
        'mime_type': str(getattr(artifact, 'mime_type', 'image/png') or 'image/png'),
        'filename': getattr(artifact, 'filename', None),
        'width': getattr(artifact, 'width', None),
        'height': getattr(artifact, 'height', None),
        'size_bytes': int(getattr(artifact, 'size_bytes', 0) or 0),
    }


async def _default_file_resolver(
    ref_id: str,
    owner_user_id: str,
    session_id: str,
    agent_id: str,
    workspace_roots: tuple[Path, ...],
) -> dict[str, Any] | None:
    if not ref_id or _has_path_traversal(ref_id):
        return None
    # 1. Try managed DocumentArtifact lookup when owner is known.
    if owner_user_id:
        try:
            from cognitrix.artifacts import DocumentArtifact

            doc = await DocumentArtifact.get(ref_id)
        except Exception:
            doc = None
        if doc is not None:
            if str(getattr(doc, 'user_id', '') or '') != str(owner_user_id):
                return None
            if session_id and str(getattr(doc, 'session_id', '') or '') != str(session_id):
                return None
            doc_agent = str(getattr(doc, 'agent_id', '') or '')
            if agent_id and doc_agent and doc_agent != str(agent_id):
                return None
            if str(getattr(doc, 'status', '') or '') not in ('ready', 'adopted'):
                return None
            return {
                'id': str(doc.id),
                'kind': 'document',
                'filename': getattr(doc, 'filename', None) or str(doc.id),
                'mime_type': str(getattr(doc, 'mime_type', 'application/octet-stream') or 'application/octet-stream'),
                'size_bytes': int(getattr(doc, 'size_bytes', 0) or 0),
                'sha256': str(getattr(doc, 'sha256', '') or ''),
            }
    # 2. Fall back to strictly scoped workspace file metadata.
    if workspace_roots:
        return await asyncio.to_thread(_resolve_workspace_file, ref_id, workspace_roots)
    return None


def _extract_tool_data_payload(tool_call_id: str, entry: dict[str, Any]) -> dict[str, Any]:
    """Extract a bounded, read-only JSON-safe chart/data payload from a tool history entry."""
    outcome = entry.get('outcome')
    raw_content = entry.get('content')
    parsed: Any = None
    summary = ''

    if isinstance(outcome, dict):
        card = outcome.get('card')
        if isinstance(card, dict):
            parsed = card
        elif 'data' in outcome:
            parsed = outcome.get('data')
        summary = str(outcome.get('text') or '')[:500]

    if parsed is None and isinstance(raw_content, str) and raw_content.strip():
        stripped = raw_content.strip()
        if stripped[0] in ('{', '['):
            try:
                parsed = json.loads(stripped)
            except (ValueError, TypeError):
                parsed = None
        if not summary:
            summary = stripped[:500]
    elif parsed is None and isinstance(raw_content, (dict, list)):
        parsed = raw_content

    payload: dict[str, Any] = {
        'tool_call_id': tool_call_id,
        'summary': summary,
    }
    if parsed is not None:
        try:
            encoded = json.dumps(parsed, ensure_ascii=False, default=str).encode('utf-8')
            if len(encoded) <= MAX_TOOL_DATA_BYTES:
                payload['data'] = parsed
            else:
                payload['truncated'] = True
        except (TypeError, ValueError):
            pass
    return payload


class UiHydrator:
    """Bounded async read-only hydrator for ``cognitrix-ui`` hydration refs.

    Enforces at most ``max_concurrency`` (default 4) concurrent resolution
    tasks per turn and caps total hydrations per turn. Supports :meth:`drain`
    and :meth:`cancel` for deterministic cleanup in turn ``finally`` blocks.
    """

    def __init__(
        self,
        *,
        session_id: str = '',
        owner_user_id: str = '',
        agent_id: str = '',
        workspace_roots: tuple[str | os.PathLike[str], ...] = (),
        tool_results: dict[str, dict[str, Any]] | None = None,
        emit: EmitFn | None = None,
        on_hydrated: OnHydratedFn | None = None,
        max_concurrency: int = MAX_CONCURRENT_HYDRATIONS,
        max_hydrations: int = MAX_HYDRATIONS_PER_TURN,
        artifact_resolver: ArtifactResolverFn | None = None,
        file_resolver: FileResolverFn | None = None,
        tool_result_resolver: ToolResolverFn | None = None,
    ) -> None:
        self.session_id = str(session_id or '')
        self.owner_user_id = str(owner_user_id or '')
        self.agent_id = str(agent_id or '')
        parsed_roots: list[Path] = []
        for r in workspace_roots:
            if isinstance(r, (str, os.PathLike)):
                if str(r):
                    parsed_roots.append(Path(r))
            elif isinstance(r, dict) and r.get('path'):
                parsed_roots.append(Path(str(r['path'])))
            elif getattr(r, 'path', None):
                parsed_roots.append(Path(str(r.path)))
        self.workspace_roots: tuple[Path, ...] = tuple(parsed_roots)
        self._tool_results: dict[str, dict[str, Any]] = dict(tool_results or {})
        self._emit = emit
        self._on_hydrated = on_hydrated
        self._semaphore = asyncio.Semaphore(max(1, int(max_concurrency)))
        self._max_hydrations = max(1, int(max_hydrations))
        self._artifact_resolver = artifact_resolver or _default_artifact_resolver
        self._file_resolver = file_resolver or _default_file_resolver
        self._tool_result_resolver = tool_result_resolver

        self._tasks: set[asyncio.Task[Any]] = set()
        self._scheduled_keys: set[tuple[str, str]] = set()
        self._cancelled = False
        self.results: dict[tuple[str, str], dict[str, Any]] = {}

    def register_tool_result(self, tool_call_id: str, entry: dict[str, Any]) -> None:
        """Record a read-only tool result from this turn/session for ``Chart source`` hydration."""
        if tool_call_id and isinstance(entry, dict):
            self._tool_results[str(tool_call_id)] = entry

    async def _emit_event(self, event: dict[str, Any]) -> None:
        if self._emit is None:
            return
        res = self._emit(event)
        if asyncio.iscoroutine(res) or isinstance(res, Awaitable):
            await res

    async def _resolve_ref(self, ref: HydrationRef) -> tuple[str, dict[str, Any]]:
        try:
            if ref.kind == 'artifact_image':
                data = await self._artifact_resolver(
                    ref.ref_id,
                    self.owner_user_id,
                    self.session_id,
                    self.agent_id,
                )
                if data is None:
                    return 'error', {'error': 'Artifact not found or access denied'}
                return 'ready', data

            if ref.kind == 'file_preview':
                if _has_path_traversal(ref.ref_id):
                    return 'error', {'error': 'Invalid file reference'}
                data = await self._file_resolver(
                    ref.ref_id,
                    self.owner_user_id,
                    self.session_id,
                    self.agent_id,
                    self.workspace_roots,
                )
                if data is None:
                    return 'error', {'error': 'File not found or access denied'}
                return 'ready', data

            if ref.kind == 'tool_data':
                if self._tool_result_resolver is not None:
                    data = await self._tool_result_resolver(ref.ref_id)
                    if data is None:
                        return 'error', {'error': 'Tool result not found in this session'}
                    return 'ready', data
                entry = self._tool_results.get(ref.ref_id)
                if entry is None:
                    return 'error', {'error': 'Tool result not found in this session'}
                return 'ready', _extract_tool_data_payload(ref.ref_id, entry)

            return 'error', {'error': f'Unsupported hydration kind: {ref.kind}'}
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.debug('UI hydration failed for %s:%s', ref.kind, ref.ref_id, exc_info=True)
            return 'error', {'error': 'Hydration unavailable'}

    async def _run_one(self, block_id: str, ref: HydrationRef) -> dict[str, Any]:
        async with self._semaphore:
            if self._cancelled:
                raise asyncio.CancelledError()
            status, data = await self._resolve_ref(ref)
            event: dict[str, Any] = {
                'type': 'ui_hydrate',
                'block_id': block_id,
                'node_id': ref.node_id,
                'kind': ref.kind,
                'status': status,
                'data': data,
                'session_id': self.session_id,
            }
            self.results[(block_id, ref.node_id)] = event
            if self._on_hydrated is not None:
                try:
                    self._on_hydrated(block_id, ref.node_id, event)
                except Exception:
                    logger.debug('on_hydrated callback failed', exc_info=True)
            await self._emit_event(event)
            return event

    def schedule(self, block_id: str, ref: HydrationRef) -> asyncio.Task[Any] | None:
        """Spawn a bounded read-only hydration task for ``(block_id, ref)``."""
        if self._cancelled:
            return None
        key = (block_id, ref.node_id)
        if key in self._scheduled_keys:
            return None
        if len(self._scheduled_keys) >= self._max_hydrations:
            return None
        self._scheduled_keys.add(key)
        task = asyncio.create_task(self._run_one(block_id, ref))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def drain(self, timeout: float = 5.0) -> None:
        """Await all currently scheduled hydration tasks (up to ``timeout`` seconds)."""
        if not self._tasks:
            return
        pending = list(self._tasks)
        try:
            await asyncio.wait_for(
                asyncio.gather(*pending, return_exceptions=True),
                timeout=timeout,
            )
        except TimeoutError:
            for task in pending:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)

    async def cancel(self) -> None:
        """Cancel all in-flight hydration tasks and reject future scheduling."""
        self._cancelled = True
        if not self._tasks:
            return
        pending = list(self._tasks)
        for task in pending:
            if not task.done():
                task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        self._tasks.clear()


__all__ = [
    'MAX_CONCURRENT_HYDRATIONS',
    'MAX_HYDRATIONS_PER_TURN',
    'UiHydrator',
]
