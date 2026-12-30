import contextvars
import json
import os
import sqlite3
import sys
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator, model_serializer

from cognitrix.common.process_security import HostProcessMode
from cognitrix.db import Model


@dataclass(frozen=True)
class DocumentCapability:
    """Exact immutable authority to read one identity-pinned managed document."""

    document_id: str
    storage_key: str
    mime_type: str
    filename: str | None
    size_bytes: int
    sha256: str
    tools_root_identity: str
    uploads_identity: str
    directory_identity: str
    file_identity: str
    max_size_bytes: int = 10 * 1024 * 1024


@dataclass(frozen=True)
class ToolExecutionContext:
    """Immutable caller authority bound to one agent turn."""

    user_id: str | None = None
    session_id: str | None = None
    agent_id: str | None = None
    api_key_id: str | None = None
    task_id: str | None = None
    run_id: str | None = None
    scopes: frozenset[str] | None = None
    allowed_agents: frozenset[str] | None = None
    allowed_teams: frozenset[str] | None = None
    document_capabilities: tuple[DocumentCapability, ...] = ()
    selected_image_artifact_id: str | None = None
    host_process_mode: HostProcessMode = HostProcessMode.DENY
    # Working folders for this turn (cognitrix.common.folders.Folder). Empty
    # means the app's working folder, read & write, as before folders existed.
    folders: tuple[Any, ...] = ()
    # Run in sandbox: the shell, file tools, Coding Agent and Run Tests work in
    # the user's sandboxed computer instead of this machine
    # (cognitrix.common.sandbox_work).
    sandbox: bool = False
    # A paired PC (cognitrix/computer/paired): the id of the person's PC this
    # turn's shell and file tools run on, instead of this machine.
    device: str | None = None
    # Set on the PC itself while it runs a call from the server: only the
    # folders its owner shared count (no apps folder, no app working folder).
    device_host: bool = False
    # A turn that may look at the PC but never change it (a helper of a
    # caller with limits of its own).
    device_read_only: bool = False
    # A turn that may only look: files stay as they are wherever it works,
    # the sandbox included.
    read_only: bool = False
    # A linked browser (cognitrix/browser/act.py): the id of the person's
    # browser this turn's window tools work in. Not handed on to helper agents:
    # a helper's own turn is offered the same browser (tools/chats._browser_of)
    # and starts a browser turn, with tabs, questions and Stop of its own.
    browser: str | None = None
    # Lead chat id when this turn is a swarm worker (started_by.via == 'swarm'):
    # grants read-only access to the lead chat's project repository checkouts
    # in the same project/owner without exposing unrelated chats' checkouts.
    lead_session_id: str | None = None

    @property
    def restricted(self) -> bool:
        return self.api_key_id is not None

    def has_scope(self, scope: str) -> bool:
        return self.scopes is None or scope in self.scopes

    def agent_allowed(self, agent_id: str) -> bool:
        return self.allowed_agents is None or agent_id in self.allowed_agents

    def team_allowed(self, team_id: str) -> bool:
        return self.allowed_teams is None or team_id in self.allowed_teams


_DEFAULT_EXECUTION_CONTEXT = ToolExecutionContext()
_execution_context: contextvars.ContextVar[ToolExecutionContext] = contextvars.ContextVar(
    'tool_execution_context', default=_DEFAULT_EXECUTION_CONTEXT
)


def current_execution_context() -> ToolExecutionContext:
    return _execution_context.get()


def set_execution_context(value: ToolExecutionContext):
    return _execution_context.set(value)


def reset_execution_context(token) -> None:
    _execution_context.reset(token)


def trusted_local_execution_context() -> ToolExecutionContext:
    """Build the host-process capability used only by direct local CLI entry points."""
    return ToolExecutionContext(host_process_mode=HostProcessMode.TRUSTED_LOCAL)


_HOST_CLI_FALSE = frozenset({'0', 'false', 'no', 'off'})
_HOST_CLI_TRUE = frozenset({'1', 'true', 'yes', 'on'})
_HOST_CLI_POLICY_CACHE_TTL = 5.0
_host_cli_cache_lock = threading.Lock()
_host_cli_cache: tuple[float, str, str, HostProcessMode] | None = None


def invalidate_host_cli_policy_cache() -> None:
    """Clear the short-lived single-user host-CLI policy cache."""
    global _host_cli_cache
    with _host_cli_cache_lock:
        _host_cli_cache = None


def _env_or_setting(name: str) -> str:
    env_val = os.environ.get(name)
    if env_val is not None:
        return env_val.strip().lower()
    try:
        from cognitrix import app_settings

        return str(app_settings.get(name, '') or '').strip().lower()
    except Exception:
        return ''


def _is_guest_context() -> bool:
    try:
        from cognitrix.safety.permissions import guest_run, public_tools

        return bool(guest_run.get()) or public_tools.get() is not None
    except Exception:
        return False


def _active_sqlite_db_path() -> str:
    try:
        from odbms import DBMS

        db = getattr(DBMS, 'Database', None)
        if db is None or getattr(db, 'dbms', '') != 'sqlite':
            return ''
        cfg = getattr(db, 'config', None)
        path = str(cfg.get('database') or '') if isinstance(cfg, dict) else ''
        if not path or path == ':memory:' or not os.path.isfile(path):
            return ''
        return os.path.abspath(path)
    except Exception:
        return ''


def _count_registered_users_sqlite(db_path: str) -> int | None:
    if not db_path:
        return None
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(f'file:{db_path}?mode=ro', uri=True, timeout=0.5)
        row = conn.execute('SELECT COUNT(*) FROM users').fetchone()
        if row is None:
            return None
        return int(row[0])
    except Exception:
        return None
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def signed_in_host_process_mode() -> HostProcessMode:
    """Host-process / CLI harness access for a signed-in person's own turns.

    Policy (Decision 2B):
    - Public share links and guest contexts are always ``DENY``.
    - Explicit kill-switch ``COGNITRIX_ALLOW_HOST_CLIS`` in
      ``{"0","false","no","off"}`` always returns ``DENY``.
    - Desktop (``COGNITRIX_DESKTOP=1``) or explicit opt-in
      ``COGNITRIX_ALLOW_HOST_CLIS`` in ``{"1","true","yes","on"}`` returns
      ``TRUSTED_LOCAL``.
    - Otherwise, auto-allows ``TRUSTED_LOCAL`` ONLY on single-user installs
      where public signup/registration is disabled AND registered user count
      ``<= 1`` (fail-closed to ``DENY`` on open signup, ``> 1`` users, or any
      DB/configuration error).
    """
    global _host_cli_cache

    if _is_guest_context():
        return HostProcessMode.DENY

    allow_clis = _env_or_setting('COGNITRIX_ALLOW_HOST_CLIS')
    if allow_clis in _HOST_CLI_FALSE:
        return HostProcessMode.DENY
    if os.environ.get('COGNITRIX_DESKTOP') == '1' or allow_clis in _HOST_CLI_TRUE:
        return HostProcessMode.TRUSTED_LOCAL

    signup_raw = _env_or_setting('COGNITRIX_ALLOW_SIGNUP')
    if signup_raw in _HOST_CLI_TRUE:
        return HostProcessMode.DENY

    db_path = _active_sqlite_db_path()
    if not db_path:
        return HostProcessMode.DENY

    now = time.monotonic()
    with _host_cli_cache_lock:
        if (
            _host_cli_cache is not None
            and now - _host_cli_cache[0] < _HOST_CLI_POLICY_CACHE_TTL
            and _host_cli_cache[1] == db_path
            and _host_cli_cache[2] == signup_raw
        ):
            return _host_cli_cache[3]

    user_count = _count_registered_users_sqlite(db_path)
    if user_count is None:
        return HostProcessMode.DENY

    # Cognitrix closes signup automatically once the first account exists
    # unless COGNITRIX_ALLOW_SIGNUP is truthy; an explicit false value closes
    # signup even when user_count == 0.
    registration_disabled = (signup_raw in _HOST_CLI_FALSE) or (signup_raw == '' and user_count >= 1)
    mode = (
        HostProcessMode.TRUSTED_LOCAL
        if (registration_disabled and user_count <= 1)
        else HostProcessMode.DENY
    )
    with _host_cli_cache_lock:
        _host_cli_cache = (now, db_path, signup_raw, mode)
    return mode


def caller_host_process_mode() -> HostProcessMode:
    """Effective host-process / CLI authority for the current caller.

    Enforces both the host-wide Decision 2B policy
    (``signed_in_host_process_mode()``) and any active caller-bound authority
    (``harness.turn`` or an explicitly bound ``ToolExecutionContext``).
    Detached background callers that have not bound a restricted context fall
    back to the host policy; callers bound with ``HostProcessMode.DENY`` (such
    as API keys with ``allow_host_clis=False`` or read-only helpers) are always
    denied even on desktop/single-user hosts.
    """
    host_mode = signed_in_host_process_mode()
    if host_mode == HostProcessMode.DENY:
        return HostProcessMode.DENY

    try:
        from cognitrix.providers import harness

        info = harness.turn.get()
        if info is not None and info.host_process_mode != HostProcessMode.TRUSTED_LOCAL:
            return HostProcessMode.DENY
    except Exception:
        pass

    ctx = current_execution_context()
    if ctx is not _DEFAULT_EXECUTION_CONTEXT and ctx.host_process_mode != HostProcessMode.TRUSTED_LOCAL:
        return HostProcessMode.DENY

    return host_mode


def host_clis_allowed() -> bool:
    """True when host CLI harnesses are allowed on this engine for signed-in users."""
    return signed_in_host_process_mode() == HostProcessMode.TRUSTED_LOCAL


def delegated_execution_context(
    parent: ToolExecutionContext | None = None,
    *,
    look_only: bool = False,
) -> ToolExecutionContext:
    """The authority of an agent another agent hands work to.

    A helper works where its caller works, with the same access: the same
    folders, the same right to run commands, the same sandbox or paired PC.
    It never gets more than the caller has. Turn-scoped capabilities (the
    files attached to the caller's message, its linked browser) are dropped:
    constructing a fresh context is intentional, so a future capability
    field defaults to its non-authorizing value instead of being handed on.

    A caller with limits of its own (an API key) keeps the old rule: its
    helpers only look. So does a skill that runs on another agent
    (``look_only``, skills/executor.py): a skill's text is not the person's
    agent handing over its own work.
    """
    source = parent or current_execution_context()
    limited = look_only or source.restricted
    return ToolExecutionContext(
        user_id=source.user_id,
        api_key_id=source.api_key_id,
        scopes=source.scopes,
        allowed_agents=source.allowed_agents,
        allowed_teams=source.allowed_teams,
        host_process_mode=HostProcessMode.DENY if limited else source.host_process_mode,
        folders=_read_only_folders(source.folders) if limited else tuple(source.folders or ()),
        # A helper of a chat that works in the sandbox works there too...
        sandbox=source.sandbox,
        # ...and a helper of a chat on a paired PC works on that PC.
        device=source.device,
        device_read_only=bool(source.device) if limited else source.device_read_only,
        # A limited helper is look-only everywhere, the sandbox included, and
        # may not start chats or workers of its own (they would have the
        # person's full access).
        read_only=source.read_only or limited,
    )


def _read_only_folders(folders) -> tuple[Any, ...]:
    if not folders:
        return ()
    from cognitrix.common.folders import read_only
    return read_only(folders)


@contextmanager
def trusted_local_execution():
    """Bind trusted-local authority around a direct CLI-only operation."""
    token = set_execution_context(trusted_local_execution_context())
    try:
        yield
    finally:
        reset_execution_context(token)


class ToolResultType(Enum):
    """Enum for different types of tool results"""
    TEXT = "text"
    IMAGE = "image"
    FILE = "file"
    ERROR = "error"
    SUCCESS = "success"


class ArtifactRef(BaseModel):
    """A safe, client-facing reference to a stored tool artifact."""

    id: str
    mime_type: str
    filename: str | None = None
    width: int | None = None
    height: int | None = None
    origin: Literal['uploaded', 'generated'] | None = None


class EntityRef(BaseModel):
    """A concise reference to a domain object created or changed by a tool."""

    type: str
    id: str
    name: str


class ToolError(BaseModel):
    code: str
    message: str
    retryable: bool = False


class ToolOutcome(BaseModel):
    """Stable tool result contract for models, sessions, and UI clients."""

    status: str
    text: str
    artifacts: list[ArtifactRef] = Field(default_factory=list)
    entities: list[EntityRef] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    error: ToolError | None = None
    card: dict[str, Any] | None = None
    """A checked card (cognitrix/cards) the chat draws under the tool call."""
    files: list[dict[str, Any]] = Field(default_factory=list)
    """Files the agent shared (cognitrix/produced_files), drawn as preview cards."""
    page: dict[str, str] | None = None
    """A tab the agent looked at in the person's browser (url, title, shot), drawn as a page card."""
    undo: dict[str, Any] | None = None
    """Structured undo notice for a single Tier 1 change (ChangeNoticePayload)."""
    notices: list[dict[str, Any]] = Field(default_factory=list)
    """Structured change notices rendered under the tool call (ChangeNoticePayload[])."""
    widget: dict[str, Any] | None = None
    """A single inline native widget payload (InlineWidgetPayload)."""
    widgets: list[dict[str, Any]] = Field(default_factory=list)
    """Inline native widgets rendered under the tool call (InlineWidgetPayload[])."""
    ui_action: dict[str, Any] | None = None
    """Optional structured UI action metadata returned by an app-control tool."""

    @field_validator('undo', 'widget', 'ui_action', mode='before')
    @classmethod
    def _coerce_optional_dict(cls, value: Any) -> dict[str, Any] | None:
        if isinstance(value, BaseModel):
            return value.model_dump()
        return value

    @field_validator('notices', 'widgets', mode='before')
    @classmethod
    def _coerce_dict_list(cls, value: Any) -> list[dict[str, Any]]:
        if not value:
            return []
        if isinstance(value, list):
            return [item.model_dump() if isinstance(item, BaseModel) else item for item in value]
        return value

    @model_serializer(mode='wrap')
    def _skip_missing_card(self, handler):
        # Most tools have no card, files, or app-control payloads; keep their stored outcome as it was.
        data = handler(self)
        if isinstance(data, dict):
            for key in ('card', 'page', 'undo', 'widget', 'ui_action'):
                if data.get(key) is None:
                    data.pop(key, None)
            for key in ('files', 'notices', 'widgets'):
                if not data.get(key):
                    data.pop(key, None)
        return data

    @classmethod
    def success(cls, text: str, **kwargs: Any) -> 'ToolOutcome':
        return cls(status="success", text=text, **kwargs)

    @classmethod
    def failure(
        cls, code: str, message: str, *, denied: bool = False, retryable: bool = False
    ) -> 'ToolOutcome':
        return cls(
            status="denied" if denied else "error",
            text=message,
            error=ToolError(code=code, message=message, retryable=retryable),
        )

    def model_content(self) -> str:
        """Compact, safe summary sent back to the model after a tool call."""
        lines = [self.text]
        lines.extend(
            f'Artifact: {artifact.id} {artifact.mime_type} {artifact.filename or ""}'.rstrip()
            for artifact in self.artifacts
        )
        lines.extend(
            f'Entity: {entity.type} {entity.id} {entity.name}'
            for entity in self.entities
        )
        lines.extend(
            f"Shared file: {item.get('name', '')} ({item.get('id', '')})"
            for item in self.files if isinstance(item, dict)
        )
        lines.extend(f'Warning: {warning[:500]}' for warning in self.warnings[:3])
        return '\n'.join(line for line in lines if line)

class ToolCallResult(Model):
    """Class to standardize tool execution results"""

    tool_name: str
    content: Any
    type: ToolResultType = ToolResultType.TEXT
    message: str | None = None
    metadata: dict[str, Any] | None = None
    outcome: ToolOutcome | None = None

    class Config:
        arbitrary_types_allowed = True

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.determine_content_type()

    def determine_content_type(self):
        """Automatically detect type and create appropriate result"""

        # Without Pillow loaded nothing can be one of its images, so it isn't
        # imported for this. Looked up in sys.modules, not through a lazy
        # stand-in: a check is not a use (cognitrix.common.warmup), and a
        # module blocked with sys.modules[name] = None counts as not loaded.
        pil_image = sys.modules.get('PIL.Image')
        if pil_image is not None and isinstance(self.content, pil_image.Image):
            self.type = ToolResultType.IMAGE
        elif isinstance(self.content, Path):
            self.type = ToolResultType.FILE
        elif isinstance(self.content, list | dict):
            self.content = json.dumps(self.content)

    def __str__(self) -> str:
        """String representation of the result"""
        return self.outcome.text if self.outcome else str(self.content)


def save_tool_as_json(name: str, description: str, category: str, function_code: str):
    """Save the tool information as a JSON file."""
    tool_info = {
        "name": name,
        "description": description,
        "category": category,
        "function_code": function_code
    }

    tools_dir = Path("custom_tools")
    tools_dir.mkdir(exist_ok=True)

    file_path = tools_dir / f"{name.lower().replace(' ', '_')}.json"
    with file_path.open('w', encoding='utf-8') as f:
        json.dump(tool_info, f, indent=2)

def save_tool_as_python_file(name: str, description: str, category: str, function_code: str):
    """Save the tool as a Python file."""
    tools_dir = Path("custom_tools")
    tools_dir.mkdir(exist_ok=True)

    file_path = tools_dir / f"{name.lower().replace(' ', '_')}.py"
    with file_path.open('w', encoding='utf-8') as f:
        f.write("from cognitrix.tools.tool import tool\n\n")
        f.write(f"@tool(category='{category}')\n")
        f.write(f"def {name.lower().replace(' ', '_')}(*args, **kwargs):\n")
        f.write(f"    \"\"\"{description}\"\"\"\n")
        f.write(f"    {function_code.strip()}\n")

# Function to load saved tools
# def load_saved_tools():
#     """Load all saved tools from the custom_tools directory."""
#     tools_dir = Path("custom_tools")
#     if not tools_dir.exists():
#         return

#     for file_path in tools_dir.glob("*.json"):
#         with file_path.open('r') as f:
#             tool_info = json.load(f)

#         create_tool(**tool_info)

#     for file_path in tools_dir.glob("*.py"):
#         module_name = file_path.stem
#         spec = importlib.util.spec_from_file_location(module_name, file_path)
#         module = importlib.util.module_from_spec(spec)
#         spec.loader.exec_module(module)

#         # Add the loaded tool to the global namespace
#         for name, obj in module.__dict__.items():
#             if callable(obj) and hasattr(obj, '_is_tool'):
#                 globals()[name] = obj

