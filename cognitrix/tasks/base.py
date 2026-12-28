import logging
from enum import Enum
from typing import Any, TypeAlias

from pydantic import Field, validator

from cognitrix.agents.base import Agent
from cognitrix.db import Model
from cognitrix.sessions.base import Session

logger = logging.getLogger('cognitrix.log')

TaskList: TypeAlias = list['Task']

class TaskStatus(str, Enum):
    PENDING = "pending"
    IN_PROGRESS = "in_progress"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"

class Task(Model):
    """
    Initializes the Task object by assigning values to its attributes.

    Args:
        description (str): The task to perform or query to answer.
        args (tuple): The positional arguments to be passed to the function.
        kwargs (dict): The keyword arguments to be passed to the function.

    Returns:
        None
    """

    title: str
    """The title of the task"""

    description: str
    """The task|query to perform|answer"""

    step_instructions: dict[str, dict[str, Any]] = {}
    """Line by line instructions for completing the task, keyed by step index ("0", "1", ...)"""

    done: bool = False
    """Checks/Sets whether the task has been completed"""

    autostart: bool = False
    """Automatically start the task when it is ready"""

    record: bool = True
    """Record video of what its runs do on a computer (cognitrix/recordings)"""

    status: TaskStatus = Field(default=TaskStatus.PENDING)
    """Status of the task"""

    last_run_status: str | None = None
    """Synced terminal outcome of the latest finished run across devices
    ('completed', 'failed', 'cancelled'). Server-owned."""

    last_run_at: str | None = None
    """Synced naive-UTC timestamp ('YYYY-MM-DD HH:MM:SS') when the latest
    finished run completed across devices. Server-owned."""

    last_run_device: str | None = None
    """Device id that produced last_run_status/last_run_at (or None when not grouped)."""

    deleted_at: str | None = None
    """Server-owned soft-delete timestamp. Durable run history keeps the row."""

    assigned_agents: list[str] = Field(default_factory=list)
    """List of ids of agents assigned to this task"""

    results: list[str] = Field(default_factory=list)
    """List of results from the task"""

    pid: str | None = None
    """Worker Id of task"""

    team_id: str | None = None
    """ID of the team assigned to this task"""

    owner_id: str | None = None
    """User who created the task through the web API. None means shared."""

    callback_url: str | None = None
    """Webhook POSTed on run completion (API-started tasks only). Stripped
    from API projections — callback URLs routinely embed capability tokens."""

    callback_binding: str | None = None
    """Opaque reference to the immutable callback registration on its originating device."""

    callback_key_id: str | None = None
    """APIKey that registered the callback; its webhook_secret signs the
    payload. Revoked/expired keys stop deliveries."""

    schedule_at: str | None = None
    """One-shot schedule: naive-UTC 'YYYY-MM-DD HH:MM:SS'. At most one of
    schedule_at/schedule_interval/schedule_cron may be set."""

    schedule_interval: int | None = None
    """Recurring schedule: run every N seconds (minimum 60)."""

    schedule_cron: str | None = None
    schedule_tz: str | None = None
    """IANA time zone the cron line is read in ("Europe/Paris"): the zone of
    whoever set the schedule. None: the server's own zone, as before."""
    """Recurring schedule: 5-field cron expression, evaluated in server-local time."""

    next_run_at: str | None = None
    """When the scheduler fires next (naive UTC). Single dispatch column for
    all schedule types; the scheduler claims a fire by compare-and-set on it."""

    schedule_enabled: bool = False
    """Pause/resume toggle for the schedule."""

    schedule_requested_by: str | None = None
    """Owner principal used when the scheduler starts a run."""

    schedule_authority_kind: str | None = None
    """JWT/API-key authority class for scheduled execution."""

    schedule_authority_id: str | None = None
    """Non-secret user/API-key reference revalidated at scheduled pickup."""

    pre_check_command: str | None = None
    """Optional command run before a scheduled occurrence spends any LLM tokens.
    Exit code 0 proceeds to enqueue the run; non-zero skips this occurrence."""

    pre_check_timeout: int | None = None
    """Timeout in seconds for pre_check_command (1..120, default 30)."""

    pre_check_last_skipped_at: str | None = None
    """Server-owned naive-UTC timestamp when pre_check_command last skipped a scheduled fire."""

    pre_check_last_status: str | None = None
    """Server-owned outcome of the most recent pre_check_command run
    ('passed', 'skipped', 'timeout', 'error', 'denied')."""

    notes: str | None = None
    """Working notes that persist between runs. Every run sees them; agents
    edit them with the Update Notes tool and owners on the task page."""

    wake_pending: bool = False
    """True while an agent-requested wake-up (Schedule Next Check) is armed."""

    wake_at: str | None = None
    """When the armed wake-up fires (naive UTC). Independent of the schedule."""

    wake_reason: str | None = None
    """Why the agent asked to wake up; shown to the run it starts."""

    wake_requested_by: str | None = None
    wake_authority_kind: str | None = None
    wake_authority_id: str | None = None
    """Authority snapshot of the run that armed the wake-up."""

    max_runs_per_day: int | None = None
    """Cap on agent wake-ups and webhook runs in a rolling 24 hours. None uses
    COGNITRIX_AUTOMATION_MAX_RUNS_PER_DAY. User-defined schedules don't count
    against it."""

    created_by: dict[str, Any] | None = None
    """Set when an agent created the task (Create Task): the agent, the person,
    the chat or task run it was working in, and how deep agent-made tasks
    nest. Server-owned; see tasks/reports.py."""

    report_to: str | None = None
    """Who hears about a finished run: person, creator or both. None picks
    the default (creator for an agent's one-off task, else person)."""

    report_only_on: str | None = None
    """When the creator is told: always (None), failure, or changed (a
    result that differs from the last one reported)."""

    project_id: str | None = None
    """The project the task belongs to (cognitrix/projects). Its runs get the
    project's instructions, knowledge, memories and computer."""

    computer: str | None = None
    """One of the owner's paired PCs the run works on (its shell, files and
    apps), or None for the agent's usual computer. See computer/paired."""

    home_device: str | None = None
    """The device of the person's device group that runs this task: the one
    it was made on (cognitrix/devices/homes.py). Another device takes a due
    run over when this one has been offline for 10 minutes."""

    automation_budget_device: str | None = None
    """Device that serializes automation admissions, independent of where this task runs."""

    standing_agent_id: str | None = None
    """Set on the home task of a standing assistant (tasks/standing.py): the
    agent whose brief this task checks in on. Its runs are read-only."""

    swarm: bool = False
    """Swarm task: each step's agent may split its work across parallel
    workers with Spawn Workers (cognitrix/swarms). The run stays one durable
    task run, so it survives restarts and can be scheduled like any task."""

    read_memory: bool = False
    """Runs see the owner's global saved memories (read-only; runs never save
    memories). Off by default: task runs are memory-free unless asked."""

    done_when: str | None = None
    """What a finished result must have ("Done when"), in the person's words.
    Every run's final result is checked against it by a separate reviewer;
    a result that falls short goes back to the lead agent with the
    reviewer's notes, at most DONE_WHEN_FIXES times. See tasks/done_when.py."""

    result_artifact: str | None = None
    """Keep each finished run's result as an artifact (one page per task, a
    version per run): auto (None: when the result is long or structured and
    the run didn't publish a page itself), always, or off.
    See artifact_pages/guidance.py."""

    async def team(self):
        agents: list[Agent] = []
        for agent_id in self.assigned_agents:
            agent = await Agent.get(agent_id)
            if agent:
                agents.append(agent)
        return agents

    async def sessions(self):
        return await Session.get_by_task_id(self.id)

    async def start(self, resume: bool = False, run=None):
        """Execute this task via the orchestrator (plan → assign → execute →
        gate → synthesize). Returns the TaskRun, or None if the task was
        cancelled before pickup."""
        from cognitrix.tasks.orchestrator import run as run_orchestration
        return await run_orchestration(
            self,
            resume=resume,
            interface='web',
            run_record=run,
        )

    @classmethod
    async def list_tasks(cls) -> TaskList:
        return [task for task in await cls.all() if task.deleted_at is None]

    @classmethod
    async def delete(cls, task_id: str):
        """Delete task by id"""
        return cls.remove({'id': task_id})

    @classmethod
    async def assign_to_team(cls, task_id: str, team_id: str):
        """Assign a task to a team"""
        task = cls.get(task_id)
        if task:
            task.team_id = team_id
            task.save()
            return task
        return None

    @validator("status", pre=True)
    def parse_status(cls, value):
        if isinstance(value, TaskStatus):
            return value
        return TaskStatus(value)

    # A DB row may store these collections as NULL; coerce back to the empty
    # default so loading the model doesn't fail validation.
    @validator("step_instructions", pre=True)
    def _coerce_null_steps(cls, value):
        return {} if value is None else value

    @validator("assigned_agents", "results", pre=True)
    def _coerce_null_lists(cls, value):
        return [] if value is None else value

    @validator("schedule_enabled", "wake_pending", pre=True)
    def _coerce_null_bool(cls, value):
        return False if value is None else value

    class Config:
        json_encoders = {
            TaskStatus: lambda v: v.value
        }
