"""Revalidated, secret-free authority reconstruction for durable workers."""

from cognitrix.common.process_security import HostProcessMode
from cognitrix.errors import ExecutionControlError
from cognitrix.models import User
from cognitrix.models.api_key import APIKey
from cognitrix.tools import utils as tool_utils
from cognitrix.tools.utils import ToolExecutionContext

_UNTRUSTED_TRIGGER_KINDS = frozenset({'webhook', 'remote', 'external', 'public'})


class TaskAuthorityError(ExecutionControlError):
    """The authority that queued a run is no longer valid for execution."""


def _run_allowed(key: APIKey, run) -> bool:
    if run.acl_version != 1:
        return False
    if run.acl_team_id and not key.team_allowed(str(run.acl_team_id)):
        return False
    return all(key.agent_allowed(str(agent_id)) for agent_id in run.acl_agent_ids)


async def _system_or_scheduler_host_mode(run, task) -> HostProcessMode:
    """Restore ``TRUSTED_LOCAL`` for local-owner ``system``/``scheduler`` runs
    on a ``TRUSTED_LOCAL`` host while keeping untrusted/remote triggers ``DENY``."""
    if tool_utils.signed_in_host_process_mode() != HostProcessMode.TRUSTED_LOCAL:
        return HostProcessMode.DENY

    trigger_kind = str(getattr(run, "trigger_kind", None) or "").strip().lower()
    if trigger_kind in _UNTRUSTED_TRIGGER_KINDS or getattr(run, "trigger_event_id", None):
        return HostProcessMode.DENY

    from cognitrix.devices.tables import is_foreign_principal

    task_owner = str(getattr(task, "owner_id", None) or "").strip()
    requested_by = str(getattr(run, "requested_by", None) or "").strip()
    authority_id = str(getattr(run, "authority_id", None) or "").strip()
    if any(is_foreign_principal(v) for v in (task_owner, requested_by, authority_id) if v):
        return HostProcessMode.DENY
    if task_owner and requested_by and task_owner != requested_by:
        return HostProcessMode.DENY

    owner_id = task_owner or requested_by or authority_id
    if not owner_id:
        return HostProcessMode.DENY

    user = await User.get(owner_id)
    if user is None or getattr(user, "disabled", None):
        return HostProcessMode.DENY
    return HostProcessMode.TRUSTED_LOCAL


async def reconstruct_tool_context(run, task) -> ToolExecutionContext:
    """Resolve current authority policy from a persisted non-secret reference."""
    run_task_id = getattr(run, "task_id", None)
    task_id = getattr(task, "id", None)
    if (
        run_task_id is None
        or task_id is None
        or str(run_task_id) != str(task_id)
    ):
        raise TaskAuthorityError("durable run task binding is invalid")

    kind = str(getattr(run, "authority_kind", None) or "system")
    authority_id = getattr(run, "authority_id", None)
    task_id = str(task_id)

    if kind == "api_key":
        key = await APIKey.get(authority_id) if authority_id else None
        if (
            key is None
            or key.revoked
            or key.is_expired()
            or str(key.user_id) != str(run.requested_by or "")
            or not key.has_scope("run")
            or not _run_allowed(key, run)
        ):
            raise TaskAuthorityError("durable run authority is no longer valid")
        host_mode = (
            HostProcessMode.TRUSTED_LOCAL
            if (
                bool(getattr(key, "allow_host_clis", False))
                and tool_utils.signed_in_host_process_mode() == HostProcessMode.TRUSTED_LOCAL
            )
            else HostProcessMode.DENY
        )
        return ToolExecutionContext(
            user_id=str(key.user_id),
            api_key_id=str(key.id),
            task_id=task_id,
            run_id=str(run.id),
            scopes=frozenset(key.scopes or []),
            allowed_agents=(
                frozenset(key.allowed_agents) if key.allowed_agents else None
            ),
            allowed_teams=(
                frozenset(key.allowed_teams) if key.allowed_teams else None
            ),
            host_process_mode=host_mode,
        )

    if kind == "jwt":
        user_id = str(authority_id or run.requested_by or "")
        user = await User.get(user_id) if user_id else None
        if user is None or user_id != str(run.requested_by or ""):
            raise TaskAuthorityError("durable run authority is no longer valid")
        return ToolExecutionContext(
            user_id=user_id,
            task_id=task_id,
            run_id=str(run.id),
            host_process_mode=tool_utils.signed_in_host_process_mode(),
        )

    if kind not in {"system", "scheduler"}:
        raise TaskAuthorityError("durable run authority kind is invalid")

    host_mode = await _system_or_scheduler_host_mode(run, task)

    # Internal/scheduled work is deliberately least-privilege.  It may execute
    # ordinary assigned capabilities but cannot use management tools whose
    # authorization checks require write/run scopes.
    return ToolExecutionContext(
        user_id=None,
        task_id=task_id,
        run_id=str(run.id),
        scopes=frozenset(),
        allowed_agents=frozenset(str(value) for value in run.acl_agent_ids),
        allowed_teams=(
            frozenset({str(run.acl_team_id)}) if run.acl_team_id else frozenset()
        ),
        host_process_mode=host_mode,
    )
