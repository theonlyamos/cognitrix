"""Durable completion projection and webhook delivery for task runs."""

from __future__ import annotations

import logging
import uuid
from types import SimpleNamespace

from cognitrix.devices import homes
from cognitrix.tasks.base import Task, TaskStatus
from cognitrix.tasks.repository import RunRepository
from cognitrix.tasks.run import TaskRunHead, TaskRunStatus, format_run_timestamp
from cognitrix.utils.webhooks import notify_completion

logger = logging.getLogger("cognitrix.log")

_TASK_STATUS = {
    TaskRunStatus.QUEUED: TaskStatus.IN_PROGRESS,
    TaskRunStatus.RUNNING: TaskStatus.IN_PROGRESS,
    TaskRunStatus.CANCELLING: TaskStatus.IN_PROGRESS,
    TaskRunStatus.COMPLETED: TaskStatus.COMPLETED,
    TaskRunStatus.FAILED: TaskStatus.FAILED,
    TaskRunStatus.CANCELLED: TaskStatus.CANCELLED,
}
_TERMINAL_RUN_STATUSES = {
    TaskRunStatus.COMPLETED,
    TaskRunStatus.FAILED,
    TaskRunStatus.CANCELLED,
}


def _synced_outcome_supersedes(task: Task | None, latest_completed_at: str | None) -> bool:
    """True when another device already synced a newer (or same-second winning) terminal outcome."""
    if task is None:
        return False
    synced_status = str(getattr(task, "last_run_status", None) or "").strip().lower()
    synced_at = format_run_timestamp(getattr(task, "last_run_at", None))
    if synced_status not in ("completed", "failed", "cancelled") or not synced_at:
        return False
    if not latest_completed_at or synced_at > latest_completed_at:
        return True
    if synced_at == latest_completed_at:
        synced_device = str(getattr(task, "last_run_device", None) or "").strip()
        if synced_device and synced_device != homes.current_device_id(getattr(task, "owner_id", None)):
            return True
    return False


async def project_task_status(
    task_id: str,
    *,
    repository: RunRepository | None = None,
) -> TaskStatus | None:
    """Project the latest authoritative run onto the legacy Task cache."""
    repository = repository or RunRepository()
    for _ in range(8):
        latest = await repository.latest_run(task_id)
        if latest is None:
            return None
        status = _TASK_STATUS[latest.status]
        updates: dict[str, object] = {"status": status.value}
        if latest.status in _TERMINAL_RUN_STATUSES:
            local_completed = format_run_timestamp(getattr(latest, "completed_at", None))
            task = await Task.get(task_id)
            if _synced_outcome_supersedes(task, local_completed):
                synced_val = str(task.last_run_status).strip().lower()
                try:
                    synced_enum = TaskStatus(synced_val)
                except ValueError:
                    synced_enum = status
                current = getattr(task.status, "value", task.status)
                if current == synced_val:
                    return synced_enum
                updates = {"status": synced_val}
                status = synced_enum
            elif local_completed:
                updates["last_run_status"] = status.value
                updates["last_run_at"] = local_completed
                updates["last_run_device"] = homes.current_device_id(
                    getattr(task, "owner_id", None) if task is not None else None
                )
        await Task.update_one(
            {"id": task_id},
            updates,
        )
        after = await repository.latest_run(task_id)
        if (
            after is not None
            and after.id == latest.id
            and after.version == latest.version
            and after.status == latest.status
        ):
            return status
    raise RuntimeError(f"Task {task_id} latest run changed too frequently")


async def reconcile_terminal_task_statuses(
    *,
    repository: RunRepository | None = None,
) -> list[str]:
    """Repair stale legacy ``Task.status`` caches from terminal run heads.

    A worker can commit the authoritative terminal ``TaskRun`` and then stop
    before projecting that state onto the legacy ``Task`` row.  Recovery scans
    the compact head table so that those already-terminal runs are repaired on
    a later pass as well as runs terminalized by the current pass.
    """
    repository = repository or RunRepository()
    repaired: list[str] = []
    for head in await TaskRunHead.all():
        if not head.latest_run_id:
            continue
        latest = await repository.latest_run(head.task_id)
        if latest is None or latest.id != head.latest_run_id:
            continue
        if latest.status not in _TERMINAL_RUN_STATUSES:
            continue
        expected = _TASK_STATUS[latest.status]
        task = await Task.get(head.task_id)
        if task is None:
            continue
        if _synced_outcome_supersedes(task, format_run_timestamp(getattr(latest, "completed_at", None))):
            synced_val = str(task.last_run_status).strip().lower()
            try:
                expected = TaskStatus(synced_val)
            except ValueError:
                continue
        current = getattr(task.status, "value", task.status)
        if current == expected.value:
            continue
        if await project_task_status(head.task_id, repository=repository):
            repaired.append(head.task_id)
    return repaired


def _push_completion(task, run) -> None:
    try:
        from cognitrix.common import webpush

        user_id = getattr(task, 'owner_id', None) or getattr(run, 'requested_by', None)
        status = str(getattr(run.status, 'value', run.status))
        if not user_id or status not in ('completed', 'failed'):
            return
        title = getattr(task, 'title', '') or 'A task'
        webpush.send_soon(
            str(user_id),
            'Task finished' if status == 'completed' else 'Task failed',
            title, url=f'/tasks/{run.task_id}', tag=f'task-{run.task_id}-{status}',
            event='task_finished' if status == 'completed' else 'task_failed',
            extra={'renotify': True})
    except Exception:
        import logging

        logging.getLogger('cognitrix.log').exception('Could not push a task result')


async def _save_result_artifact(run_id: str) -> None:
    """Keep a finished run's result as an artifact (artifact_pages/guidance.py).
    Idempotent per run: a run with an artifact version already is skipped."""
    try:
        from cognitrix.artifact_pages.guidance import save_task_result
        from cognitrix.tasks.reports import _result_text
        from cognitrix.tasks.run import TaskRun

        run = await TaskRun.get(run_id)
        if run is None or run.status != TaskRunStatus.COMPLETED:
            return
        task = await Task.get(run.task_id)
        if task is None or getattr(task, 'standing_agent_id', None):
            return  # a standing assistant's check-ins are not documents
        await save_task_result(task, run, _result_text(run))
    except Exception:
        logger.exception('Could not save the result of run %s as an artifact', run_id)


async def _post_result_to_board(run_id: str) -> None:
    """A finished run of a task whose thread is in use on its project's
    channel posts its result there (board/service.py post_task_result)."""
    try:
        from cognitrix.board.service import post_task_result

        await post_task_result(run_id)
    except Exception:
        logger.exception('Could not post the result of run %s to the board', run_id)


async def _queue_creator_report(run_id: str) -> bool:
    """Owe the agent that created the task a report on this run, when it
    asked for one (tasks/reports.py). Runs for every finished run, webhook
    or not; idempotent per run. True when the person's push is skipped."""
    try:
        from cognitrix.tasks.reports import queue_report
        from cognitrix.tasks.run import TaskRun

        run = await TaskRun.get(run_id)
        if run is None or run.status not in (TaskRunStatus.COMPLETED, TaskRunStatus.FAILED,
                                              TaskRunStatus.CANCELLED):
            return False
        task = await Task.get(run.task_id)
        if task is None or not getattr(task, 'created_by', None):
            return False
        return await queue_report(task, run)
    except Exception:
        logger.exception('Could not queue the report of run %s for its creator', run_id)
        return False


async def deliver_completion_notification(
    run_id: str,
    *,
    repository: RunRepository | None = None,
    owner: str | None = None,
) -> bool:
    """Claim and deliver one terminal notification; safe under concurrency."""
    repository = repository or RunRepository()
    await _save_result_artifact(run_id)
    await _post_result_to_board(run_id)
    agent_only = await _queue_creator_report(run_id)
    owner = owner or f"completion:{uuid.uuid4()}"
    claimed = await repository.claim_completion_notification(
        run_id,
        owner=owner,
    )
    if claimed is None:
        return False

    task = await Task.get(claimed.task_id)
    if task is None:
        task = SimpleNamespace(id=claimed.task_id)
    # Tell the person's browsers once, on the first attempt only: the webhook
    # below may be retried, a push must not be. A task that reports to the
    # agent that created it leaves telling the person to that agent.
    if int(getattr(claimed, 'completion_notification_attempts', 0) or 0) <= 1 and not agent_only:
        _push_completion(task, claimed)
    if claimed.callback_binding:
        from cognitrix.devices.callbacks import queue_receipt
        delivered = await queue_receipt(task, claimed)
    else:
        delivered = await notify_completion(task, claimed)
    await repository.finish_completion_notification(
        run_id,
        owner=owner,
        delivered=delivered,
    )
    return delivered


async def recover_completion_notifications(
    *,
    repository: RunRepository | None = None,
) -> list[str]:
    """Retry all pending/expired notification claims once."""
    repository = repository or RunRepository()
    delivered: list[str] = []
    for run in await repository.completion_notification_candidates():
        try:
            if await deliver_completion_notification(
                run.id,
                repository=repository,
            ):
                delivered.append(run.id)
        except Exception:
            logger.exception(
                "Completion notification recovery failed for run %s",
                run.id,
            )
    from cognitrix.devices.callbacks import deliver_receipts
    try:
        await deliver_receipts()
    except Exception:
        logger.exception("Could not recover device callback receipts")
    return delivered
