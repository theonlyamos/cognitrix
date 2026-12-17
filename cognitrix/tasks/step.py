"""Authoritative per-step persistence for a task run."""

import asyncio
import base64
import binascii
import contextvars
import hashlib
import json
import logging
import re
import weakref
import zlib
from collections import OrderedDict
from collections.abc import Mapping
from datetime import datetime, timedelta
from enum import Enum
from typing import Any, Self

from pydantic import BaseModel, Field, validator

from cognitrix.db import Model
from cognitrix.tasks.results import StepResult
from cognitrix.tasks.runtime import AgentRuntimeSnapshot

logger = logging.getLogger("cognitrix.log")

_TOOL_BUNDLE_REF_KEY = "_tool_bundle_ref"
_ZLIB_PREFIX = "zlib:"
_BLOB_CACHE_MAX = 128
_TOOL_BUNDLE_REF_SEARCH_RE = re.compile(r'"_tool_bundle_ref"\s*:\s*"([0-9a-f]{64})"')
DEFAULT_RUNTIME_BLOB_MIN_AGE_SECONDS = 3600.0

_ENSURED_BLOB_DBS: weakref.WeakSet[Any] = weakref.WeakSet()
_ENSURE_BLOB_LOCKS: weakref.WeakKeyDictionary[
    asyncio.AbstractEventLoop, asyncio.Lock
] = weakref.WeakKeyDictionary()
_BLOB_CACHE: OrderedDict[tuple[int, str], tuple[list[Any], list[Any]]] = OrderedDict()
# Tool-bundle digests already persisted to ``task_runtime_blobs`` during an
# active ``TaskRunStep.save()`` or ``insert_many()`` call, allowing synchronous
# ``_prepare_data`` to compact each row's own snapshot by content digest with
# zero call-order assumptions.
_PERSISTED_TOOL_BUNDLE_DIGESTS: contextvars.ContextVar[frozenset[str]] = contextvars.ContextVar(
    "cognitrix_persisted_tool_bundle_digests",
    default=frozenset(),
)


def _in_transaction(db: Any) -> bool:
    current_tx = getattr(db, "_current_tx", None)
    return bool(callable(current_tx) and current_tx() is not None)


def _cache_get(key: tuple[int, str]) -> tuple[list[Any], list[Any]] | None:
    found = _BLOB_CACHE.get(key)
    if found is not None:
        _BLOB_CACHE.move_to_end(key)
    return found


def _cache_put(key: tuple[int, str], value: tuple[list[Any], list[Any]]) -> None:
    _BLOB_CACHE[key] = value
    _BLOB_CACHE.move_to_end(key)
    while len(_BLOB_CACHE) > _BLOB_CACHE_MAX:
        _BLOB_CACHE.popitem(last=False)


class TaskRuntimeBlob(Model):
    """Content-addressed deduplicated tool schema/policy bundles for task steps."""

    __table_name__ = "task_runtime_blobs"

    payload: str


async def ensure_blob_table() -> bool:
    """Ensure ``task_runtime_blobs`` exists on the active database."""
    try:
        database = TaskRuntimeBlob._db()
    except Exception:
        return False
    if database is None:
        return False
    try:
        if database in _ENSURED_BLOB_DBS:
            return True
    except TypeError:
        pass
    loop = asyncio.get_running_loop()
    lock = _ENSURE_BLOB_LOCKS.get(loop)
    if lock is None:
        lock = asyncio.Lock()
        _ENSURE_BLOB_LOCKS[loop] = lock
    async with lock:
        try:
            database = TaskRuntimeBlob._db()
        except Exception:
            return False
        if database is None:
            return False
        try:
            if database in _ENSURED_BLOB_DBS:
                return True
        except TypeError:
            pass
        try:
            await TaskRuntimeBlob.create_table_async()
        except Exception:
            logger.debug("Could not ensure task_runtime_blobs table", exc_info=True)
            return False
        if not _in_transaction(database):
            try:
                _ENSURED_BLOB_DBS.add(database)
            except TypeError:
                pass
        return True


def _canonical_tool_bundle(
    tool_schemas: list[Any],
    tool_policies: list[Any],
) -> bytes:
    normalized_policies = [
        p.model_dump(mode="json") if isinstance(p, BaseModel) else p
        for p in tool_policies
    ]
    return json.dumps(
        {"tool_schemas": tool_schemas, "tool_policies": normalized_policies},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")


def _tool_bundle_digest(
    tool_schemas: list[Any],
    tool_policies: list[Any],
) -> str:
    return hashlib.sha256(_canonical_tool_bundle(tool_schemas, tool_policies)).hexdigest()


def _encode_tool_bundle(
    tool_schemas: list[Any],
    tool_policies: list[Any],
) -> tuple[str, str]:
    canonical = _canonical_tool_bundle(tool_schemas, tool_policies)
    digest = hashlib.sha256(canonical).hexdigest()
    compressed = zlib.compress(canonical, level=6)
    encoded = _ZLIB_PREFIX + base64.b64encode(compressed).decode("ascii")
    return digest, encoded


def _compact_snapshot_if_persisted(
    raw_snapshot: Any,
    persisted: frozenset[str],
) -> Any:
    """Replace ``tool_schemas``/``tool_policies`` with ``_tool_bundle_ref`` for
    this specific snapshot payload if its bundle digest was already persisted."""
    if isinstance(raw_snapshot, AgentRuntimeSnapshot):
        snap_dict = raw_snapshot.model_dump(mode="json")
    elif isinstance(raw_snapshot, Mapping):
        snap_dict = dict(raw_snapshot)
    else:
        return raw_snapshot

    if _TOOL_BUNDLE_REF_KEY in snap_dict:
        return raw_snapshot

    schemas = list(snap_dict.get("tool_schemas") or [])
    policies = list(snap_dict.get("tool_policies") or [])
    if not schemas and not policies:
        return raw_snapshot

    digest = _tool_bundle_digest(schemas, policies)
    if digest not in persisted:
        return raw_snapshot

    return {
        **snap_dict,
        "tool_schemas": [],
        "tool_policies": [],
        _TOOL_BUNDLE_REF_KEY: digest,
    }


def _decode_tool_bundle(payload: str) -> tuple[list[Any], list[Any]]:
    raw_text = payload
    if isinstance(payload, str) and payload.startswith(_ZLIB_PREFIX):
        compressed = base64.b64decode(payload[len(_ZLIB_PREFIX):].encode("ascii"))
        raw_text = zlib.decompress(compressed).decode("utf-8")
    parsed = json.loads(raw_text)
    if not isinstance(parsed, dict):
        raise ValueError("TaskRuntimeBlob payload must be a JSON object")
    schemas = parsed.get("tool_schemas")
    policies = parsed.get("tool_policies")
    return (
        list(schemas) if isinstance(schemas, list) else [],
        list(policies) if isinstance(policies, list) else [],
    )


async def compact_runtime_snapshot_for_storage(
    snapshot: AgentRuntimeSnapshot | Mapping[str, Any] | None,
) -> dict[str, Any] | None:
    """Deduplicate ``tool_schemas`` and ``tool_policies`` into ``task_runtime_blobs``."""
    if snapshot is None:
        return None
    if isinstance(snapshot, AgentRuntimeSnapshot):
        data = snapshot.model_dump(mode="json")
    elif isinstance(snapshot, Mapping):
        data = dict(snapshot)
    else:
        return snapshot  # type: ignore[return-value]

    if _TOOL_BUNDLE_REF_KEY in data:
        return data

    schemas = list(data.get("tool_schemas") or [])
    policies = list(data.get("tool_policies") or [])
    if not schemas and not policies:
        return data

    if not await ensure_blob_table():
        return data

    db = TaskRuntimeBlob._db()
    digest, encoded = _encode_tool_bundle(schemas, policies)
    cache_key = (id(db), digest)
    in_tx = _in_transaction(db)

    if in_tx or _cache_get(cache_key) is None:
        existing = await TaskRuntimeBlob.get(digest)
        if existing is None:
            try:
                await TaskRuntimeBlob(id=digest, payload=encoded).save()
            except Exception:
                if await TaskRuntimeBlob.get(digest) is None:
                    raise
        if not in_tx:
            _cache_put(cache_key, (schemas, policies))

    return {
        **data,
        "tool_schemas": [],
        "tool_policies": [],
        _TOOL_BUNDLE_REF_KEY: digest,
    }


async def hydrate_runtime_snapshot_dict(raw: Any) -> Any:
    """Resolve ``_tool_bundle_ref`` inside a stored ``runtime_snapshot`` payload.

    Logs a warning and returns ``None`` when the referenced blob is missing or
    corrupt so read paths (``get`` / ``find_many`` / run-detail) never crash and
    execution fails closed instead of running with stripped tools.
    """
    if raw is None:
        return None
    data = raw
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except ValueError:
            return raw
    if not isinstance(data, dict) or _TOOL_BUNDLE_REF_KEY not in data:
        return raw

    digest = str(data.get(_TOOL_BUNDLE_REF_KEY) or "").strip()
    rest = {k: v for k, v in data.items() if k != _TOOL_BUNDLE_REF_KEY}
    if not digest:
        logger.warning("Empty _tool_bundle_ref in task_run_steps.runtime_snapshot; falling back to None")
        return None

    db = TaskRuntimeBlob._db()
    cache_key = (id(db), digest)
    cached = _cache_get(cache_key)
    if cached is None:
        if not await ensure_blob_table():
            logger.warning(
                "task_runtime_blobs table unavailable for _tool_bundle_ref=%s; falling back to None",
                digest[:16],
            )
            return None
        blob = await TaskRuntimeBlob.get(digest)
        if blob is None or not blob.payload:
            logger.warning(
                "Missing task_runtime_blobs row for _tool_bundle_ref=%s; falling back to None",
                digest[:16],
            )
            return None
        try:
            cached = _decode_tool_bundle(blob.payload)
        except (ValueError, TypeError, binascii.Error, zlib.error, UnicodeDecodeError) as exc:
            logger.warning(
                "Corrupt task_runtime_blobs payload for _tool_bundle_ref=%s (%s); falling back to None",
                digest[:16],
                exc,
            )
            return None
        _cache_put(cache_key, cached)
    schemas, policies = cached
    rest["tool_schemas"] = schemas
    rest["tool_policies"] = policies
    return rest


async def prune_unreferenced_runtime_blobs(
    *,
    max_delete: int = 200,
    min_age_seconds: float = DEFAULT_RUNTIME_BLOB_MIN_AGE_SECONDS,
) -> int:
    """Bounded cleanup of unreferenced ``task_runtime_blobs`` rows.

    Enforces ``min_age_seconds`` so blobs written just before their referencing
    ``task_run_steps`` row commits are never pruned.
    """
    if not await ensure_blob_table():
        return 0
    db = TaskRuntimeBlob._db()
    limit = max(1, int(max_delete))
    min_age = max(0.0, float(min_age_seconds))

    referenced: set[str] = set()
    dbms = getattr(db, "dbms", "")
    step_table = TaskRunStep.table_name()
    try:
        if dbms == "sqlite":
            tables = {
                str(r.get("name") or "")
                for r in (await db.query("SELECT name FROM sqlite_master WHERE type='table'") or [])
                if isinstance(r, dict)
            }
            if step_table in tables:
                rows = await db.query(
                    f"SELECT runtime_snapshot FROM {db.q(step_table)} "
                    "WHERE runtime_snapshot LIKE '%_tool_bundle_ref%'"
                ) or []
                for row in rows:
                    val = row.get("runtime_snapshot") if isinstance(row, dict) else None
                    if isinstance(val, str):
                        referenced.update(_TOOL_BUNDLE_REF_SEARCH_RE.findall(val))
        else:
            rows = await db.find(step_table, {}, projection=["runtime_snapshot"]) or []
            for row in rows:
                val = row.get("runtime_snapshot") if isinstance(row, dict) else None
                if isinstance(val, dict):
                    ref = str(val.get(_TOOL_BUNDLE_REF_KEY) or "").strip()
                    if ref:
                        referenced.add(ref)
                elif isinstance(val, str):
                    referenced.update(_TOOL_BUNDLE_REF_SEARCH_RE.findall(val))
    except Exception:
        logger.debug("Could not scan referenced task_runtime_blobs", exc_info=True)
        return 0

    cutoff = datetime.now() - timedelta(seconds=min_age)
    try:
        blob_rows = await db.find(
            TaskRuntimeBlob.table_name(),
            {},
            projection=["id", "created_at"],
        ) or []
    except Exception:
        logger.debug("Could not list task_runtime_blobs for pruning", exc_info=True)
        return 0

    to_delete: list[str] = []
    for row in blob_rows:
        if len(to_delete) >= limit:
            break
        if not isinstance(row, dict):
            continue
        digest = str(row.get("id") or row.get("_id") or "").strip()
        if not digest or digest in referenced:
            continue
        if min_age > 0:
            created = TaskRuntimeBlob._parse_datetime(row.get("created_at"))
            if created is None or created.replace(tzinfo=None) > cutoff:
                continue
        to_delete.append(digest)

    if not to_delete:
        return 0

    deleted = await TaskRuntimeBlob.delete_many({"id": {"$in": to_delete}})
    db_id = id(db)
    for digest in to_delete:
        _BLOB_CACHE.pop((db_id, digest), None)
    return int(deleted or 0)


async def _hydrate_raw_row(row: Mapping[str, Any] | None) -> dict[str, Any] | None:
    if row is None:
        return None
    out = dict(row)
    if out.get("runtime_snapshot") is not None:
        out["runtime_snapshot"] = await hydrate_runtime_snapshot_dict(out["runtime_snapshot"])
    return out


async def hydrate_step_rows(rows: list[Mapping[str, Any]]) -> list["TaskRunStep"]:
    """Construct ``TaskRunStep`` instances from raw DB rows, resolving blob refs."""
    out: list[TaskRunStep] = []
    for row in rows:
        hydrated = await _hydrate_raw_row(row)
        if hydrated is not None:
            out.append(TaskRunStep(**TaskRunStep.normalise(hydrated)))
    return out


class TaskRunStepStatus(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"
    SKIPPED = "skipped"
    CANCELLED = "cancelled"


class TaskRunStep(Model):
    run_id: str
    task_id: str | None = None
    step_index: int
    title: str
    description: str = ""
    expected_output: str = ""
    verification_criteria: str = ""
    agent_name: str = ""
    dependencies: list[int] = Field(default_factory=list)
    required_tools: list[str] | None = None
    runtime_snapshot: AgentRuntimeSnapshot | None = None
    status: TaskRunStepStatus = TaskRunStepStatus.PENDING
    attempts: int = 0
    result: StepResult | None = None
    gate: str | None = None
    error: str | None = None
    started_at: str | None = None
    completed_at: str | None = None

    @validator("status", pre=True)
    def _parse_status(cls, value):
        if isinstance(value, TaskRunStepStatus):
            return value
        return TaskRunStepStatus(str(value).lower())

    @validator("dependencies", pre=True)
    def _coerce_dependencies(cls, value):
        return [] if value is None else value

    @validator("attempts", pre=True)
    def _coerce_attempts(cls, value):
        return 0 if value is None else value

    @validator("result", pre=True)
    def _parse_result(cls, value):
        if value is None or isinstance(value, StepResult):
            return value
        return StepResult.from_stored(value)

    @classmethod
    def _prepare_data(cls, data: dict[str, Any]) -> dict[str, Any]:
        persisted = _PERSISTED_TOOL_BUNDLE_DIGESTS.get()
        raw_snapshot = data.get("runtime_snapshot")
        if persisted and raw_snapshot is not None:
            compacted = _compact_snapshot_if_persisted(raw_snapshot, persisted)
            if compacted is not raw_snapshot:
                data = {**data, "runtime_snapshot": compacted}
        return super()._prepare_data(data)

    async def save(self) -> Self:
        compacted = (
            await compact_runtime_snapshot_for_storage(self.runtime_snapshot)
            if self.runtime_snapshot is not None
            else None
        )
        digest = (
            compacted.get(_TOOL_BUNDLE_REF_KEY)
            if isinstance(compacted, Mapping)
            else None
        )
        if not isinstance(digest, str) or not digest:
            return await super().save()
        prev = _PERSISTED_TOOL_BUNDLE_DIGESTS.get()
        token = _PERSISTED_TOOL_BUNDLE_DIGESTS.set(prev | {digest})
        try:
            return await super().save()
        finally:
            _PERSISTED_TOOL_BUNDLE_DIGESTS.reset(token)

    @classmethod
    async def insert_many(cls, data: list[Any]) -> list[Self]:
        instances = [item if isinstance(item, cls) else cls(**item) for item in data]
        digests: set[str] = set()
        for inst in instances:
            if inst.runtime_snapshot is not None:
                compacted = await compact_runtime_snapshot_for_storage(inst.runtime_snapshot)
                ref = compacted.get(_TOOL_BUNDLE_REF_KEY) if isinstance(compacted, Mapping) else None
                if isinstance(ref, str) and ref:
                    digests.add(ref)
        if not digests:
            return await super().insert_many(instances)
        prev = _PERSISTED_TOOL_BUNDLE_DIGESTS.get()
        token = _PERSISTED_TOOL_BUNDLE_DIGESTS.set(prev | frozenset(digests))
        try:
            return await super().insert_many(instances)
        finally:
            _PERSISTED_TOOL_BUNDLE_DIGESTS.reset(token)

    @classmethod
    async def update_one(cls, conditions: dict[str, Any], data: dict[str, Any], upsert: bool = False) -> int:
        patch = dict(data)
        if patch.get("runtime_snapshot") is not None:
            patch["runtime_snapshot"] = await compact_runtime_snapshot_for_storage(
                patch["runtime_snapshot"]
            )
        return await super().update_one(conditions, patch, upsert=upsert)

    @classmethod
    async def update_many(cls, conditions: dict[str, Any], data: dict[str, Any], upsert: bool = False) -> int:
        patch = dict(data)
        if patch.get("runtime_snapshot") is not None:
            patch["runtime_snapshot"] = await compact_runtime_snapshot_for_storage(
                patch["runtime_snapshot"]
            )
        return await super().update_many(conditions, patch, upsert=upsert)

    # odbms.Model._from_db / find_many construct models synchronously, while
    # resolving _tool_bundle_ref requires async DB I/O and AgentRuntimeSnapshot
    # forbids extra keys, so query entrypoints stay minimal async wrappers.
    @classmethod
    async def get(cls, id: Any) -> Self | None:
        row = await cls._db().find_one(cls.table_name(), cls.normalise({"id": id}, "params"))
        return cls._from_db(await _hydrate_raw_row(row))

    @classmethod
    async def find_one(cls, conditions: dict[str, Any] | None = None, sort: Any = None) -> Self | None:
        row = await cls._db().find_one(
            cls.table_name(),
            cls.normalise(conditions or {}, "params"),
            sort=cls._sort(sort),
        )
        return cls._from_db(await _hydrate_raw_row(row))

    @classmethod
    async def find_many(
        cls,
        conditions=None,
        eager_load=None,
        skip=0,
        limit=None,
        sort=None,
    ) -> list[Self]:
        rows = await cls._db().find(
            cls.table_name(),
            cls.normalise(conditions or {}, "params"),
            skip=skip,
            limit=limit,
            sort=cls._sort(sort),
        )
        instances = await hydrate_step_rows(rows)
        if eager_load:
            await cls._eager_load_relationships(instances, eager_load)
        return instances

    def to_plan_entry(self) -> dict[str, Any]:
        """Compatibility projection consumed by existing API/UI clients."""
        return {
            "index": self.step_index,
            "title": self.title,
            "description": self.description,
            "expected_output": self.expected_output,
            "verification_criteria": self.verification_criteria,
            "agent_name": self.agent_name,
            "dependencies": list(self.dependencies),
            "status": self.status.value,
            "attempts": self.attempts,
            "result": self.result.text if self.result is not None else None,
            "gate": self.gate,
        }
