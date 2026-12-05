import inspect
import logging
import math
import os
import secrets
import sys
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as _pkg_version
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

from cognitrix.app_settings import get as app_setting

load_dotenv()

logger = logging.getLogger('cognitrix.log')

SQLITE_BUSY_TIMEOUT_MS = 15_000

DEFAULT_DB_PORTS = {'postgresql': '5432', 'mysql': '3306', 'mongodb': '27017'}
DEFAULT_CORS_ORIGINS = 'http://localhost:8000,http://localhost:5173'

def _resolve_version() -> str:
    """Version, sourced only from pyproject.toml. Read the source file directly
    when running from a checkout (an edit then shows up without reinstalling),
    otherwise fall back to installed package metadata (wheel installs, where
    pyproject.toml isn't shipped)."""
    pyproject = Path(__file__).resolve().parent.parent / 'pyproject.toml'
    try:
        import tomllib
        with pyproject.open('rb') as fh:
            return tomllib.load(fh)['tool']['poetry']['version']
    except (OSError, KeyError, ModuleNotFoundError):
        pass
    try:
        return _pkg_version('cognitrix')
    except PackageNotFoundError:  # source tree with no install and no tomllib
        return '0.0.0+dev'


VERSION = _resolve_version()
API_VERSION = 'v1'

class CognitrixSettings:
    """Centralized configuration management for Cognitrix"""

    def __init__(self):
        # Core settings
        self.version = VERSION
        self.api_version = API_VERSION
        self.workdir = Path.home() / '.cognitrix'

        # Database settings (Settings > Advanced > Database and job queue, or the
        # first-start Server setup screen; read once at start).
        self.db_type = app_setting('DB_TYPE', 'sqlite') or 'sqlite'
        default_name = str(Path.home() / '.cognitrix' / 'cognitrix.db') if self.db_type == 'sqlite' else 'cognitrix'
        self.db_name = app_setting('DB_NAME', default_name)
        self.db_host = app_setting('DB_HOST', 'localhost')
        self.db_port = int(app_setting('DB_PORT', DEFAULT_DB_PORTS.get(self.db_type, '27017')))
        self.db_user = app_setting('DB_USER', '')
        self.db_password = app_setting('DB_PASSWORD', '')

        try:
            self.task_recovery_interval_seconds = float(
                app_setting('TASK_RECOVERY_INTERVAL_SECONDS', '30')
            )
        except ValueError as exc:
            raise ValueError(
                'TASK_RECOVERY_INTERVAL_SECONDS must be a positive number'
            ) from exc
        if (
            not math.isfinite(self.task_recovery_interval_seconds)
            or self.task_recovery_interval_seconds <= 0
        ):
            raise ValueError(
                'TASK_RECOVERY_INTERVAL_SECONDS must be a positive number'
            )

        # Sign-in tokens are signed with a key the server makes for itself.
        self.jwt_secret_key = self._resolve_jwt_secret()
        self.jwt_algorithm = 'HS256'
        self.jwt_access_token_expire_minutes = int(app_setting('JWT_ACCESS_TOKEN_EXPIRE_MINUTES', '30'))

        # Filesystem tool confinement: Read/Write/Edit may not escape this root.
        # Defaults to the current working directory.
        self.tools_root = Path(os.getenv('COGNITRIX_TOOLS_ROOT', Path.cwd())).expanduser().resolve()

        # CORS: other addresses allowed to call the web API (Settings > Advanced).
        _cors = app_setting('COGNITRIX_CORS_ORIGINS', DEFAULT_CORS_ORIGINS)
        self.cors_origins = [o.strip() for o in _cors.replace('\n', ',').split(',') if o.strip()]

        # MCP Configuration
        self.mcp_config_file = self.workdir / 'mcp.json'

        # Ensure directories exist
        self._ensure_directories()

    def _resolve_jwt_secret(self) -> str:
        """The key that signs sign-in tokens: made once and kept in the data
        folder (``jwt_secret``), so sessions survive restarts and nobody has
        to set one. A key an older setup set as JWT_SECRET_KEY is copied
        there once, on the first start after upgrading."""
        from cognitrix.common.secret_box import adopt_environment_keys, jwt_key_file, read_or_create_key

        adopt_environment_keys()
        try:
            return read_or_create_key(jwt_key_file())
        except OSError:
            logger.warning("Couldn't keep the sign-in key in the data folder; sign-ins end when the app stops.")
            return secrets.token_urlsafe(32)

    def _ensure_directories(self):
        """Ensure required directories exist"""
        self.workdir.mkdir(exist_ok=True)
        self.mcp_config_file.parent.mkdir(exist_ok=True)

    # Keys and provider choices come from Settings (app_settings and the
    # provider key store), read live so a change applies without a restart.
    _SAVED_KEY_PROVIDERS = frozenset({
        'openai', 'openrouter', 'anthropic', 'google', 'bedrock', 'groq', 'cerebras', 'cohere', 'together',
        'huggingface', 'clarifai', 'aimlapi', 'minds', 'deepgram', 'fish',
    })
    _SETTING_KEYS = {
        'github': 'GITHUB_TOKEN',
        'tavily': 'TAVILY_API_KEY',
        'brave': 'BRAVE_SEARCH_API_KEY',
        'helicone': 'HELICONE_API_KEY',
    }

    @property
    def ai_provider(self) -> str:
        return app_setting('AI_PROVIDER', 'openrouter')

    @property
    def helicone_base_url(self) -> str:
        return app_setting('HELICONE_BASE_URL', 'https://gateway.helicone.ai/v1')

    @property
    def openai_api_key(self) -> str:
        return self.get_api_key('openai')

    @property
    def anthropic_api_key(self) -> str:
        return self.get_api_key('anthropic')

    @property
    def google_api_key(self) -> str:
        return self.get_api_key('google')

    @property
    def github_token(self) -> str:
        return self.get_api_key('github')

    @property
    def tavily_api_key(self) -> str:
        return self.get_api_key('tavily')

    @property
    def brave_search_api_key(self) -> str:
        return self.get_api_key('brave')

    @property
    def deepgram_api_key(self) -> str:
        return self.get_api_key('deepgram')

    def get_api_key(self, provider: str) -> str:
        """The key saved in Settings for a provider or tool ('' when none)."""
        provider = (provider or '').strip().lower()
        if provider in self._SETTING_KEYS:
            return app_setting(self._SETTING_KEYS[provider], '')
        if provider in self._SAVED_KEY_PROVIDERS:
            from cognitrix.providers.saved_keys import get_saved_key

            return get_saved_key(provider)
        return ''

    def get_default_model(self, provider: str) -> str:
        """Get default model for a provider"""
        model_mapping = {
            'openai': 'gpt-6.2-sol',
            'chatgpt': 'gpt-6.2-sol',
            'openrouter': 'google/gemini-3.6-flash',
            'anthropic': 'claude-sonnet-5-5',
            'google': 'gemini-3.6-flash',
            'groq': 'openai/gpt-oss-120b',
            'cerebras': 'gpt-oss-120b',
            'bedrock': 'global.amazon.ergo-1.0',
            'ollama': 'llama3.2',
            'cohere': 'command-r-plus',
            'together': 'meta-llama/llama-3.3-70b-instruct',
            'huggingface': 'meta-llama/llama-3.3-70b-instruct',
            'clarifai': 'meta-llama/llama-3.3-70b-instruct',
            'aimlapi': 'meta-llama/llama-3.3-70b-instruct',
            'minds': 'meta-llama/llama-3.3-70b-instruct',
            'github': 'meta-llama/llama-3.3-70b-instruct',
            'tavily': 'meta-llama/llama-3.3-70b-instruct',
            'brave': 'meta-llama/llama-3.3-70b-instruct',
            'deepgram': 'meta-llama/llama-3.3-70b-instruct',
            'helicone': 'meta-llama/llama-3.3-70b-instruct',
        }
        return model_mapping.get(provider.lower(), '')

    def has_api_key(self, provider: str) -> bool:
        """Check if API key is available for a provider"""
        return bool(self.get_api_key(provider))

    def get_database_config(self) -> dict[str, Any]:
        """Get database configuration as a dictionary"""
        return {
            'type': self.db_type,
            'name': self.db_name,
            'host': self.db_host,
            'port': self.db_port,
            'user': self.db_user,
            'password': self.db_password,
        }

    def get_jwt_config(self) -> dict[str, Any]:
        """Get JWT configuration as a dictionary"""
        return {
            'secret_key': self.jwt_secret_key,
            'algorithm': self.jwt_algorithm,
            'expire_minutes': self.jwt_access_token_expire_minutes,
        }

    def list_available_providers(self) -> list[str]:
        """List providers that have API keys configured"""
        providers = ['openai', 'anthropic', 'google', 'groq', 'cohere', 'together',
                    'huggingface', 'clarifai', 'aimlapi', 'minds', 'github']
        return [p for p in providers if self.has_api_key(p)]

    def validate_required_settings(self) -> dict[str, bool]:
        """Validate that required settings are configured"""
        validations = {
            'database_configured': bool(self.db_type and self.db_name),
            'jwt_configured': bool(self.jwt_secret_key),
            'at_least_one_llm_provider': len(self.list_available_providers()) > 0,
            'workdir_exists': self.workdir.exists(),
        }
        return validations

    def get_config_summary(self) -> dict[str, Any]:
        """Get a summary of current configuration (without sensitive data)"""
        return {
            'version': self.version,
            'api_version': self.api_version,
            'workdir': str(self.workdir),
            'database_type': self.db_type,
            'available_providers': self.list_available_providers(),
            'validation_status': self.validate_required_settings(),
        }

# Global settings instance
settings = CognitrixSettings()

# Legacy compatibility - maintain existing constants and functions
COGNITRIX_WORKDIR = settings.workdir
BASE_DIR = Path(__file__).parent
# Where `python -m build` (python-publish.yml) puts the built web UI inside the
# package, so a pip/uv install serves it. Filled by scripts/bundle_webui.py and
# gitignored; empty in a source checkout.
PACKAGED_FRONTEND_DIR = BASE_DIR / 'webui'


def _has_ui(folder: Path) -> bool:
    return (folder / 'index.html').is_file()


def _frontend_build_dir() -> Path:
    """Find the built web UI (the folder holding index.html).

    In order: the desktop app's PyInstaller bundle; COGNITRIX_FRONTEND_DIR when
    it holds a build; frontend/dist in Cognitrix's own source checkout (an
    editable install); the copy shipped inside the pip/uv package.
    """
    # A PyInstaller build (the desktop app's engine) unpacks bundled data
    # files under sys._MEIPASS; the spec copies frontend/dist to frontend/dist.
    bundle = getattr(sys, '_MEIPASS', None)
    if bundle:
        return Path(bundle) / 'frontend' / 'dist'
    override = os.environ.get('COGNITRIX_FRONTEND_DIR', '').strip()
    if override:
        custom = Path(override).expanduser().resolve()
        if _has_ui(custom):
            return custom
        logger.warning('COGNITRIX_FRONTEND_DIR=%s has no index.html; using the built-in web UI', custom)
    # Only Cognitrix's own source checkout: in a pip install BASE_DIR's parent
    # is site-packages (or a --target folder inside another project), where
    # another project's frontend/dist may sit.
    source_root = (BASE_DIR / '..').resolve()
    checkout = source_root / 'frontend' / 'dist'
    if _is_cognitrix_checkout(source_root):
        # A checkout serves its own build or says it isn't built, never a
        # leftover copy from scripts/bundle_webui.py.
        if not _has_ui(checkout) and _has_ui(PACKAGED_FRONTEND_DIR):
            logger.warning('frontend/dist is not built; ignoring the old copy in %s. '
                           'Run `pnpm run build` in frontend/.', PACKAGED_FRONTEND_DIR)
        return checkout
    return PACKAGED_FRONTEND_DIR


def _is_cognitrix_checkout(root: Path) -> bool:
    """root holds Cognitrix's own pyproject.toml and frontend/package.json."""
    if not (root / 'frontend' / 'package.json').is_file():
        return False
    try:
        import tomllib

        meta = tomllib.loads((root / 'pyproject.toml').read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return False
    names = {
        str(meta.get('project', {}).get('name', '')),
        str(meta.get('tool', {}).get('poetry', {}).get('name', '')),
    }
    return 'cognitrix' in {n.strip().lower() for n in names}


FRONTEND_BUILD_DIR = _frontend_build_dir()
FRONTEND_STATIC_DIR = FRONTEND_BUILD_DIR.joinpath('assets')
COGNITRIX_HOME = settings.workdir
MCP_CONFIG_FILE = settings.mcp_config_file

# Skills configuration
SKILLS_BUILTIN_DIR = BASE_DIR / 'skills' / 'builtin'
SKILLS_GLOBAL_DIR = Path.home() / '.agents' / 'skills'
SKILLS_CACHE_DIR = SKILLS_GLOBAL_DIR / '.cache'
SKILLS_REGISTRY_URL = 'https://github.com/theonlyamos/cognitrix-skills'


def get_skills_project_dir() -> Path:
    """Get project-scoped skills directory (.agents/skills/ relative to cwd)."""
    return Path.cwd() / '.agents' / 'skills'


def ensure_skills_dirs():
    """Ensure skills directories exist."""
    SKILLS_GLOBAL_DIR.mkdir(parents=True, exist_ok=True)
    SKILLS_CACHE_DIR.mkdir(parents=True, exist_ok=True)

def ensure_cognitrix_home():
    """Ensure the .cognitrix directory exists"""
    settings.workdir.mkdir(exist_ok=True)
    return settings.workdir

async def initialize_database():
    """Initialize database with current settings"""
    config = settings.get_database_config()
    from odbms import DBMS
    kwargs = dict(
        host=config['host'],
        port=config['port'],
        username=config['user'],
        password=config['password'],
        database=config['name'],
    )
    # Older odbms releases only ship the sync initialize().
    if hasattr(DBMS, 'initialize_async'):
        await DBMS.initialize_async(config['type'], **kwargs)  # type: ignore
    else:
        DBMS.initialize(config['type'], **kwargs)
    _patch_odbms_sqlite()
    await _ensure_schema()
    from cognitrix.tasks.repository import RunRepository
    repository = RunRepository()
    # TaskRun predates TaskRunHead.  Repair legacy projections before any API,
    # scheduler, or worker can admit another run for the same task.
    if getattr(DBMS.Database, 'dbms', '') in ('sqlite', 'postgresql', 'mysql'):
        await repository.reconcile_heads()
    await repository.recover_outboxes()


_TASKRUN_MIGRATION_COLUMNS = (
    ('result_data', 'TEXT'), ('requested_by', 'TEXT'),
    ('actor_key', 'TEXT'), ('authority_kind', 'TEXT'),
    ('authority_id', 'TEXT'), ('callback_url', 'TEXT'),
    ('acl_version', 'INTEGER'), ('acl_team_id', 'TEXT'),
    ('acl_agent_ids', 'TEXT'),
    ('callback_key_id', 'TEXT'),
    ('completion_notification_state', 'TEXT'),
    ('completion_notification_owner', 'TEXT'),
    ('completion_notification_expires_at', 'TEXT'),
    ('completion_notification_next_at', 'TEXT'),
    ('completion_notification_attempts', 'INTEGER'),
    ('completion_notified_at', 'TEXT'),
    ('resume_from_run_id', 'TEXT'),
    ('trigger_kind', 'TEXT'), ('trigger_note', 'TEXT'),
    ('trigger_event_id', 'TEXT'), ('auto_approve', 'BOOLEAN'), ('computer', 'TEXT'),
    ('queue_job_id', 'TEXT'), ('queued_at', 'TEXT'),
    ('lease_owner', 'TEXT'), ('lease_generation', 'INTEGER'),
    ('heartbeat_at', 'TEXT'), ('lease_expires_at', 'TEXT'),
    ('cancel_requested_at', 'TEXT'), ('version', 'INTEGER'),
    ('next_event_sequence', 'INTEGER'), ('event_outbox', 'TEXT'),
    ('budget', 'TEXT'), ('usage', 'TEXT'), ('error_code', 'TEXT'),
    ('done_when_check', 'TEXT'),
)

_TASKRUN_HEAD_MIGRATION_COLUMNS = (
    ('deleted_at', 'TEXT'),
)

_TASK_MIGRATION_COLUMNS = (
    ('callback_url', 'TEXT'), ('callback_key_id', 'TEXT'),
    ('schedule_at', 'TEXT'), ('schedule_interval', 'INTEGER'),
    ('schedule_cron', 'TEXT'), ('next_run_at', 'TEXT'),
    ('schedule_enabled', 'BOOLEAN'), ('schedule_requested_by', 'TEXT'),
    ('schedule_authority_kind', 'TEXT'), ('schedule_authority_id', 'TEXT'),
    ('deleted_at', 'TEXT'), ('owner_id', 'TEXT'),
    ('notes', 'TEXT'), ('wake_pending', 'BOOLEAN'), ('wake_at', 'TEXT'),
    ('wake_reason', 'TEXT'), ('wake_requested_by', 'TEXT'),
    ('wake_authority_kind', 'TEXT'), ('wake_authority_id', 'TEXT'),
    ('max_runs_per_day', 'INTEGER'), ('standing_agent_id', 'TEXT'),
    ('swarm', 'BOOLEAN'), ('read_memory', 'BOOLEAN'),
    ('created_by', 'TEXT'), ('report_to', 'TEXT'), ('report_only_on', 'TEXT'),
    ('project_id', 'TEXT'),
    ('computer', 'TEXT'),
    ('schedule_tz', 'TEXT'),
    ('result_artifact', 'TEXT'),
    ('done_when', 'TEXT'),
)

_USER_MIGRATION_COLUMNS = (
    ('tokens_valid_after', 'INTEGER'),
    ('onboarded_at', 'INTEGER'),
    ('role', 'TEXT'), ('disabled', 'BOOLEAN'),
    ('reset_token_hash', 'TEXT'), ('reset_expires', 'INTEGER'),
    ('whats_new_seen', 'TEXT'),
    ('auto_approve_all', 'BOOLEAN'),
)

_MCP_SERVER_MIGRATION_COLUMNS = (
    ('auth_type', 'TEXT'), ('catalog_id', 'TEXT'), ('oauth', 'TEXT'),
    ('status', 'TEXT'), ('account', 'TEXT'), ('options', 'TEXT'),
    ('cwd', 'TEXT'), ('tool_timeout', 'INTEGER'), ('restart', 'BOOLEAN'), ('access', 'TEXT'),
)

_NOTIFICATION_MIGRATION_COLUMNS = (
    ('link', 'TEXT'),
    ('quiet', 'BOOLEAN'),
)

_TRIGGER_MIGRATION_COLUMNS = (
    ('source_id', 'TEXT'), ('cursor', 'TEXT'), ('checked_at', 'TEXT'),
    ('match', 'TEXT'), ('error', 'TEXT'), ('every_minutes', 'INTEGER'),
    ('created_by_agent', 'TEXT'), ('pending_secret', 'TEXT'), ('pending_secret_until', 'TEXT'),
    ('credential_name', 'TEXT'),
)

_USAGE_MIGRATION_COLUMNS = (
    ('side_for', 'TEXT'),
)

_TEAM_MIGRATION_COLUMNS = (
    ('owner_id', 'TEXT'),
    ('share_lessons', 'INTEGER'),
)

_ARTIFACT_MIGRATION_COLUMNS = (
    ('user_id', 'TEXT'), ('run_id', 'TEXT'),
    ('origin', 'TEXT'), ('vision_storage_key', 'TEXT'),
    ('thumbnail_storage_key', 'TEXT'), ('created_at', 'TEXT'),
)

_CHANNEL_MIGRATION_COLUMNS = (
    ('service_url', 'TEXT'), ('answer_others', 'BOOLEAN'),
)

# Theme artwork choices and saved drawings (cognitrix/themes.py ThemeSettings).
_KNOWLEDGE_DOCUMENT_MIGRATION_COLUMNS = (
    ('source_url', 'TEXT'), ('max_pages', 'INTEGER'), ('pages_read', 'INTEGER'),
    ('refresh_days', 'INTEGER'), ('refreshed', 'TEXT'),
)

_MEMORY_MIGRATION_COLUMNS = (
    ('pending', 'BOOLEAN'), ('replaces', 'TEXT'),
    ('kind', 'TEXT'), ('valid_until', 'TEXT'), ('last_used', 'TEXT'), ('use_count', 'INTEGER'),
    ('project_id', 'TEXT'), ('shared', 'BOOLEAN'),
)

_MEMORY_SETTINGS_MIGRATION_COLUMNS = (
    ('dream_enabled', 'BOOLEAN'), ('review_enabled', 'BOOLEAN'),
)

_OFFER_MIGRATION_COLUMNS = (
    ('quiet', 'BOOLEAN'),
)

_THEME_MIGRATION_COLUMNS = (
    ('artwork', "TEXT DEFAULT '{}'"),
    ('drawings', "TEXT DEFAULT '[]'"),
)

# Meeting settings added after the table was first made (NULL reads as each
# setting's default: slides on, page records off).
_MEETING_SETTINGS_MIGRATION_COLUMNS = (
    ('slides', 'BOOLEAN'),
    ('page_records', 'BOOLEAN'),
    ('voice_engine', 'TEXT'), ('speech_provider', 'TEXT'), ('speech_voice', 'TEXT'), ('mic', 'TEXT'),
    ('stop_on_talk', 'BOOLEAN'), ('follow_ups', 'BOOLEAN'), ('realtime_provider', 'TEXT'),
    ('realtime_voice', 'TEXT'), ('realtime_model', 'TEXT'),
)

# Live calls (cognitrix/meetings/live.py) on the meeting notes table.
_MEETING_MIGRATION_COLUMNS = (
    ('kind', "TEXT DEFAULT 'recording'"),
    ('url', "TEXT DEFAULT ''"),
    ('platform', "TEXT DEFAULT ''"),
    ('bot_name', "TEXT DEFAULT ''"),
    ('reply_mode', "TEXT DEFAULT 'chat'"),
    ('announce', 'BOOLEAN DEFAULT 1'),
    ('answers', 'INTEGER DEFAULT 0'),
    ('share', "TEXT DEFAULT 'call'"),
    ('paused', 'BOOLEAN DEFAULT 0'),
    ('rejoins', 'INTEGER DEFAULT 0'),
    ('test', 'BOOLEAN DEFAULT 0'),
    ('runner', "TEXT DEFAULT ''"),
    ('call_state', "TEXT DEFAULT '{}'"),
    ('lease_at', "TEXT DEFAULT ''"),
    ('stop_asked', "TEXT DEFAULT ''"),
    ('voice_engine', "TEXT DEFAULT ''"),
    ('call_settings', "TEXT DEFAULT '{}'"),
)

# PostgreSQL / MySQL: every meeting field added after the table was first
# made. Plain types and no defaults (MySQL can't default TEXT, PostgreSQL
# won't take 1/0 for BOOLEAN); the model's validators read NULL as empty.
_MEETING_RELATIONAL_COLUMNS = (
    ('kind', 'TEXT'), ('url', 'TEXT'), ('platform', 'TEXT'), ('bot_name', 'TEXT'), ('reply_mode', 'TEXT'),
    ('announce', 'BOOLEAN'), ('answers', 'INTEGER'),
    ('session_id', 'TEXT'), ('chat_agent_id', 'TEXT'), ('series_id', 'TEXT'), ('context', 'TEXT'),
    ('share', 'TEXT'), ('watch_words', 'TEXT'), ('guidance', 'TEXT'), ('paused', 'BOOLEAN'),
    ('owner_question', 'TEXT'), ('owner_answer', 'TEXT'), ('live_notes', 'TEXT'), ('rejoins', 'INTEGER'),
    ('runner', 'TEXT'), ('seen', 'TEXT'), ('test', 'BOOLEAN'), ('speaker_transcript', 'TEXT'),
    ('action_items', 'TEXT'), ('call_state', 'TEXT'), ('lease_at', 'TEXT'), ('stop_asked', 'TEXT'),
    ('voice_engine', 'TEXT'), ('call_settings', 'TEXT'),
)

_AGENT_MIGRATION_COLUMNS = (
    ('owner_id', 'TEXT'),
    ('folders', 'TEXT'), ('can_request_folders', 'BOOLEAN'), ('can_request_access', 'BOOLEAN'),
    ('permission_level', 'TEXT'),
    ('tool_permissions', 'TEXT'),
    ('description', 'TEXT'), ('avatar', 'TEXT'), ('reviewer', 'TEXT'), ('coding_agents', 'TEXT'),
    ('credentials', 'TEXT'), ('can_create_sub_agents', 'BOOLEAN'),
    ('sub_agent_model', 'TEXT'), ('automation', 'TEXT'),
    ('memory', 'TEXT'), ('knowledge', 'TEXT'), ('shared_with', 'TEXT'),
    ('tool_mode', 'TEXT'),
)

# Saved sign-ins: sites agents may type one into (PR #215). Rows from before
# read back NULL, which the model reads as none.
_CREDENTIAL_MIGRATION_COLUMNS = (
    ('browser_hosts', 'TEXT'),
)

_PAIRED_DEVICE_MIGRATION_COLUMNS = (
    ('sites_json', 'TEXT'),
    ('any_site', 'BOOLEAN'),
    ('sent_tasks', 'TEXT'),
    ('sign_in_sid', 'TEXT'),
    ('tailnet_node', 'TEXT'),
    ('client', 'TEXT'),
)

_SESSION_MIGRATION_COLUMNS = (
    ('user_id', 'TEXT'), ('run_id', 'TEXT'),
    ('computer', 'TEXT'),
    ('step_index', 'INTEGER'), ('step_title', 'TEXT'),
    ('folders', 'TEXT'),
    ('group_chat', 'BOOLEAN'),
    ('started_by', 'TEXT'),
    ('incognito', 'BOOLEAN'),
    ('title', 'TEXT'), ('pinned', 'BOOLEAN'), ('archived', 'BOOLEAN'),
    ('imported_from', 'TEXT'), ('imported_key', 'TEXT'),
    ('pending_messages', 'TEXT'),
    ('public_link_id', 'TEXT'), ('visitor_key', 'TEXT'),
    ('loaded_tools', 'TEXT'),
    ('granted_access', 'TEXT'),
    ('project_id', 'TEXT'),
    ('auto_title', 'TEXT'),
    ('project_team', 'BOOLEAN'),
    ('caller_limit', 'TEXT'),
)

_SWARM_RUN_MIGRATION_COLUMNS = (
    ('project_id', 'TEXT'),
    ('target', 'TEXT'),
    ('caller_limit', 'TEXT'),
)

_CHAT_INDEX_MIGRATION_COLUMNS = (
    ('project_id', 'TEXT'),
)

_TASKRUN_INDEXES = (
    ('ux_task_run_steps_run_step', 'taskrunsteps', 'run_id, step_index', True),
    ('ux_task_run_events_run_sequence', 'taskrunevents', 'run_id, sequence', True),
    ('ix_task_runs_task_created', 'taskruns', 'task_id, created_at', False),
    ('ix_task_runs_status_lease', 'taskruns', 'status, lease_expires_at', False),
    ('ix_task_runs_notification_due', 'taskruns',
     'completion_notification_state, completion_notification_next_at', False),
    ('ix_task_run_steps_run_status', 'taskrunsteps', 'run_id, status', False),
    ('ix_task_run_metrics_run_phase', 'taskrunphasemetrics', 'run_id, phase', False),
)


_BOARD_INDEXES = (
    ('ix_boardposts_user_board', 'boardposts', 'user_id, board', False),
    ('ix_boardposts_status', 'boardposts', 'status', False),
)


_TASK_EVENT_PAYLOAD_PARTITION = (
    'run_id, sequence, session_id, step_index, kind, agent_name, data'
)
_TASK_EVENT_MYSQL_PAYLOAD_PARTITION = (
    'BINARY run_id, sequence, BINARY session_id, step_index, '
    'BINARY kind, BINARY agent_name, BINARY data'
)


async def _cursor_rows(cursor) -> list:
    if cursor is None:
        return []
    rows = cursor.fetchall() if hasattr(cursor, 'fetchall') else cursor
    if inspect.isawaitable(rows):
        rows = await rows
    return list(rows or [])


async def _query_rows(database, statement: str, params: dict) -> list:
    """Fetch rows before an ODBMS pooled cursor leaves its connection lease."""
    pool = getattr(database, '_pool', None)
    if pool is None:
        return await _cursor_rows(await database.query(statement, params))

    async with pool.acquire() as connection:
        async with connection.cursor() as cursor:
            await cursor.execute(statement, params)
            return await _cursor_rows(cursor)


async def _reconcile_task_event_sequences(database, dbms: str) -> None:
    """Make legacy ``(run_id, sequence)`` collisions safe before indexing.

    A byte-equivalent replay is one whose public event payload columns match;
    only those rows are collapsed. Distinct payloads that reused a process-
    local sequence are retained and deterministically moved above that run's
    existing maximum. Any unsupported/failed reconciliation raises so startup
    never creates an index after silently discarding conflicting events.
    """
    payload = _TASK_EVENT_PAYLOAD_PARTITION
    if dbms == 'sqlite':
        await database.query(
            'DELETE FROM taskrunevents WHERE rowid IN ('
            'SELECT event_rowid FROM ('
            'SELECT rowid AS event_rowid, ROW_NUMBER() OVER ('
            f'PARTITION BY {payload} ORDER BY rowid'
            ') AS duplicate_rank FROM taskrunevents'
            ') exact_duplicates WHERE duplicate_rank > 1)'
        )
        await database.query(
            'WITH ranked AS ('
            'SELECT rowid AS event_rowid, run_id, sequence, '
            'ROW_NUMBER() OVER (PARTITION BY run_id, sequence ORDER BY rowid) '
            'AS collision_rank, '
            'MAX(sequence) OVER (PARTITION BY run_id) AS max_sequence '
            'FROM taskrunevents'
            '), conflicts AS ('
            'SELECT event_rowid, max_sequence + ROW_NUMBER() OVER ('
            'PARTITION BY run_id ORDER BY sequence, event_rowid'
            ') AS new_sequence FROM ranked WHERE collision_rank > 1'
            ') UPDATE taskrunevents SET sequence = ('
            'SELECT new_sequence FROM conflicts '
            'WHERE conflicts.event_rowid = taskrunevents.rowid'
            ') WHERE rowid IN (SELECT event_rowid FROM conflicts)'
        )
        return

    if dbms == 'postgresql':
        await database.query(
            'WITH ranked AS ('
            'SELECT ctid AS event_rowid, ROW_NUMBER() OVER ('
            f'PARTITION BY {payload} ORDER BY id NULLS LAST, ctid'
            ') AS duplicate_rank FROM taskrunevents'
            ') DELETE FROM taskrunevents event USING ranked duplicate '
            'WHERE event.ctid = duplicate.event_rowid '
            'AND duplicate.duplicate_rank > 1'
        )
        await database.query(
            'WITH ranked AS ('
            'SELECT ctid AS event_rowid, ctid::text AS locator_order, id, '
            'run_id, sequence, ROW_NUMBER() OVER ('
            'PARTITION BY run_id, sequence ORDER BY id NULLS LAST, ctid'
            ') AS collision_rank, MAX(sequence) OVER ('
            'PARTITION BY run_id) AS max_sequence FROM taskrunevents'
            '), conflicts AS ('
            'SELECT event_rowid, max_sequence + ROW_NUMBER() OVER ('
            'PARTITION BY run_id ORDER BY sequence, id NULLS LAST, locator_order'
            ') AS new_sequence FROM ranked WHERE collision_rank > 1'
            ') UPDATE taskrunevents event SET sequence = conflict.new_sequence '
            'FROM conflicts conflict WHERE event.ctid = conflict.event_rowid'
        )
        return

    if dbms == 'mysql':
        binary_payload = _TASK_EVENT_MYSQL_PAYLOAD_PARTITION
        await database.query(
            'DELETE event FROM taskrunevents event JOIN ('
            'SELECT id FROM ('
            'SELECT id, ROW_NUMBER() OVER ('
            f'PARTITION BY {binary_payload} ORDER BY id'
            ') AS duplicate_rank FROM taskrunevents'
            ') ranked_exact WHERE duplicate_rank > 1'
            ') duplicate ON duplicate.id = event.id'
        )
        # The extra derived-table layer forces materialization, avoiding
        # MySQL's target-table restriction without relying on a temporary
        # table (odbms may use a different pooled connection per query).
        await database.query(
            'UPDATE taskrunevents event JOIN ('
            'SELECT * FROM ('
            'SELECT id, max_sequence + ROW_NUMBER() OVER ('
            'PARTITION BY run_id ORDER BY sequence, id'
            ') AS new_sequence FROM ('
            'SELECT id, run_id, sequence, ROW_NUMBER() OVER ('
            'PARTITION BY run_id, sequence ORDER BY id'
            ') AS collision_rank, MAX(sequence) OVER ('
            'PARTITION BY run_id) AS max_sequence FROM taskrunevents'
            ') ranked_collisions WHERE collision_rank > 1'
            ') planned_conflicts'
            ') conflict ON conflict.id = event.id '
            'SET event.sequence = conflict.new_sequence'
        )
        return

    raise RuntimeError(f'Unsupported relational event reconciliation for {dbms}')


async def _backfill_taskrun_counters(database, dbms: str) -> None:
    greatest = 'MAX' if dbms == 'sqlite' else 'GREATEST'
    await database.query(
        'UPDATE taskruns SET '
        'lease_generation = COALESCE(lease_generation, 0), '
        'version = COALESCE(version, 0), '
        'completion_notification_attempts = '
        'COALESCE(completion_notification_attempts, 0), '
        f'next_event_sequence = {greatest}('
        'COALESCE(next_event_sequence, 0), COALESCE(('
        'SELECT MAX(sequence) FROM taskrunevents '
        'WHERE taskrunevents.run_id = taskruns.id), 0))'
    )


def _index_columns(value) -> list[str]:
    if isinstance(value, str):
        value = value.strip('{}')
        return [column.strip().lower() for column in value.split(',') if column.strip()]
    return [str(column).lower() for column in (value or [])]


async def _verify_relational_event_index(database, dbms: str) -> None:
    name = 'ux_task_run_events_run_sequence'
    if dbms == 'postgresql':
        rows = await _query_rows(
            database,
            'SELECT index_meta.indisunique, ARRAY_AGG(attribute.attname '
            'ORDER BY key_column.ordinality) FROM pg_class table_meta '
            'JOIN pg_index index_meta ON index_meta.indrelid = table_meta.oid '
            'JOIN pg_class index_name ON index_name.oid = index_meta.indexrelid '
            'JOIN LATERAL UNNEST(index_meta.indkey) WITH ORDINALITY '
            'AS key_column(attnum, ordinality) ON TRUE '
            'JOIN pg_attribute attribute ON attribute.attrelid = table_meta.oid '
            'AND attribute.attnum = key_column.attnum '
            'WHERE table_meta.oid = TO_REGCLASS(%(table_name)s) '
            'AND index_name.relname = %(index_name)s '
            'AND index_meta.indpred IS NULL AND index_meta.indisvalid '
            'AND index_meta.indnkeyatts = 2 AND index_meta.indnatts = 2 '
            'GROUP BY index_meta.indisunique',
            {'table_name': 'taskrunevents', 'index_name': name},
        )
        valid = (
            len(rows) == 1
            and bool(rows[0][0])
            and _index_columns(rows[0][1]) == ['run_id', 'sequence']
        )
    elif dbms == 'mysql':
        rows = await _query_rows(
            database,
            'SELECT non_unique, seq_in_index, column_name '
            'FROM information_schema.statistics '
            'WHERE table_schema = DATABASE() AND table_name = %(table_name)s '
            'AND index_name = %(index_name)s AND sub_part IS NULL '
            'ORDER BY seq_in_index',
            {'table_name': 'taskrunevents', 'index_name': name},
        )
        valid = (
            len(rows) == 2
            and all(int(row[0]) == 0 for row in rows)
            and [str(row[2]).lower() for row in rows] == ['run_id', 'sequence']
            and [int(row[1]) for row in rows] == [1, 2]
        )
    else:
        raise RuntimeError(f'Cannot verify relational indexes for {dbms}')

    if not valid:
        raise RuntimeError(
            f'{dbms} requires an exact unique index on taskrunevents(run_id, sequence)'
        )


async def _migrate_relational_task_schema(database) -> None:
    """Upgrade durable-task tables on PostgreSQL/MySQL or fail startup.

    ODBMS only creates missing tables; it does not safely add fields to an
    existing relational table. Each statement is idempotent for PostgreSQL.
    MySQL lacks portable ``IF NOT EXISTS`` support across maintained versions,
    so duplicate-column/index errors are the only ignored failures.
    """
    dbms = getattr(database, 'dbms', '')
    if dbms not in ('postgresql', 'mysql'):
        return

    for table, columns in (
        ('taskruns', _TASKRUN_MIGRATION_COLUMNS),
        ('taskrunheads', _TASKRUN_HEAD_MIGRATION_COLUMNS),
        ('tasks', _TASK_MIGRATION_COLUMNS),
        ('artifacts', _ARTIFACT_MIGRATION_COLUMNS),
        ('sessions', _SESSION_MIGRATION_COLUMNS),
        ('agents', _AGENT_MIGRATION_COLUMNS),
        ('teams', _TEAM_MIGRATION_COLUMNS),
        ('usagedays', _USAGE_MIGRATION_COLUMNS),
        ('users', _USER_MIGRATION_COLUMNS),
        ('mcpservers', _MCP_SERVER_MIGRATION_COLUMNS),
        ('agentnotifications', _NOTIFICATION_MIGRATION_COLUMNS),
        ('tasktriggers', _TRIGGER_MIGRATION_COLUMNS),
        ('chatchannels', _CHANNEL_MIGRATION_COLUMNS),
        ('knowledgedocuments', _KNOWLEDGE_DOCUMENT_MIGRATION_COLUMNS),
        ('memories', _MEMORY_MIGRATION_COLUMNS),
        ('memorysetting', _MEMORY_SETTINGS_MIGRATION_COLUMNS),
        ('agentoffers', _OFFER_MIGRATION_COLUMNS),
        ('paireddevices', _PAIRED_DEVICE_MIGRATION_COLUMNS),
        ('credentials', _CREDENTIAL_MIGRATION_COLUMNS),
        ('chatindexes', _CHAT_INDEX_MIGRATION_COLUMNS),
        ('swarmruns', _SWARM_RUN_MIGRATION_COLUMNS),
        ('meetingnotes', _MEETING_RELATIONAL_COLUMNS),
        ('meetingsetting', _MEETING_SETTINGS_MIGRATION_COLUMNS),
    ):
        for column, ctype in columns:
            clause = (
                'ADD COLUMN IF NOT EXISTS'
                if dbms == 'postgresql'
                else 'ADD COLUMN'
            )
            try:
                await database.query(
                    f'ALTER TABLE {table} {clause} {column} {ctype}'
                )
            except Exception as exc:
                duplicate = dbms == 'mysql' and any(
                    marker in str(exc).lower()
                    for marker in ('duplicate column', 'already exists')
                )
                if not duplicate:
                    raise RuntimeError(
                        f'Could not migrate {table}.{column} on {dbms}'
                    ) from exc

    # A live call's claim after a restart compares ``runner`` with what was
    # read (an empty string for NULL), so a NULL never matches: backfill it.
    for column in ('runner', 'lease_at', 'stop_asked'):
        await database.query(
            f"UPDATE meetingnotes SET {column} = '' WHERE {column} IS NULL"
        )

    await _backfill_paired_devices()

    await database.query(
        "UPDATE taskruns SET authority_kind = 'system' "
        "WHERE authority_kind IS NULL OR authority_kind = ''"
    )

    await _reconcile_task_event_sequences(database, dbms)
    await _backfill_taskrun_counters(database, dbms)

    for name, table, columns, unique in _TASKRUN_INDEXES:
        prefix = 'CREATE UNIQUE INDEX' if unique else 'CREATE INDEX'
        if dbms == 'postgresql':
            prefix += ' IF NOT EXISTS'
        try:
            await database.query(f'{prefix} {name} ON {table} ({columns})')
        except Exception as exc:
            duplicate = dbms == 'mysql' and any(
                marker in str(exc).lower()
                for marker in ('duplicate key name', 'already exists')
            )
            if not duplicate:
                raise RuntimeError(f'Could not create {name} on {dbms}') from exc

    await _verify_relational_event_index(database, dbms)


async def _seal_legacy_secrets(log) -> None:
    """Encrypt MCP header/env tokens and voice keys saved as plain text.

    Rows written before encryption hold plain JSON. Idempotent: sealed values
    are skipped, so this is cheap on every start.
    """
    from cognitrix.common.secret_box import SecretBoxError, is_sealed, seal
    from cognitrix.models.mcp_server import MCPServer
    from cognitrix.models.voice_settings import VoiceSettings

    jobs = ((MCPServer, ('headers', 'env')), (VoiceSettings, ('api_keys',)))
    try:
        for model, fields in jobs:
            for row in await model.all() or []:
                changes = {
                    name: seal(getattr(row, name))
                    for name in fields
                    if getattr(row, name, '') and not is_sealed(getattr(row, name))
                }
                if changes:
                    await model.update_one({'id': row.id}, changes)
    except SecretBoxError:
        log.exception("Could not encrypt saved secrets; check COGNITRIX_SECRETS_KEY")
    except Exception:
        log.exception("Could not encrypt older saved secrets")


def _with_model_columns(typed):
    """The hand-typed sqlite columns plus every model field, by table.

    A field added to a model without a hand-typed entry here left existing
    databases without its column, so every save to that table failed (0.5.8:
    sessions.token_usage broke all chats). odbms stores fields as TEXT on
    sqlite, so a missing field is added as TEXT.
    """
    from odbms import Model

    merged = {table: list(columns) for table, columns in typed}
    stack = list(Model.__subclasses__())
    while stack:
        cls = stack.pop()
        stack.extend(cls.__subclasses__())
        try:
            table = cls.table_name()
        except Exception:
            continue
        columns = merged.setdefault(table, [])
        known = {column for column, _ in columns}
        columns.extend(
            (field, 'TEXT')
            for field in getattr(cls, 'model_fields', {})
            if field not in known and field != 'id'
        )
    return merged.items()


async def _ensure_schema():
    """Additive schema upkeep odbms can't do itself on sqlite.

    - Creates the taskruns table (new model; odbms only creates tables via an
      explicit create_table call).
    - Adds new nullable Session columns to an EXISTING sessions table — odbms
      alter-table is a no-op stub on sqlite, so raw ALTER is the only way. A
      fresh database (no sessions table yet) is skipped: the regular
      create_table pass builds the full schema from model_fields.
    - Switches sqlite to WAL + a generous busy timeout: parallel task steps,
      API polling and the cancel endpoint are genuinely concurrent writers,
      each on its own connection (odbms opens one per operation).

    Idempotent — safe on every init (API, celery worker, CLI).
    """
    import logging as _logging

    from odbms import DBMS

    log = _logging.getLogger('cognitrix.log')

    from cognitrix.artifacts import Artifact, DocumentArtifact
    from cognitrix.audit import AuditEvent
    from cognitrix.knowledge.models import KnowledgeCollection, KnowledgeDocument
    from cognitrix.models.api_key import APIKey
    from cognitrix.models.chat_channel import ChannelDelivery, ChannelThread, ChatChannel
    from cognitrix.models.computer_app import ComputerAppPermission
    from cognitrix.models.credential import Credential
    from cognitrix.models.invite import Invite
    from cognitrix.models.mcp_server import MCPServer
    from cognitrix.models.memory import Memory, MemorySettings
    from cognitrix.models.push_subscription import PushSubscription
    from cognitrix.models.usage import UsageDay
    from cognitrix.models.voice_settings import FishVoice, VoiceSettings
    from cognitrix.session_ownership import SessionOwnership
    from cognitrix.sessions.index import ChatIndex
    from cognitrix.tasks.events import TaskRunEvent
    from cognitrix.tasks.metrics import TaskRunPhaseMetric
    from cognitrix.tasks.run import TaskRun, TaskRunHead
    from cognitrix.tasks.step import TaskRunStep
    from cognitrix.themes import ThemeSettings
    from cognitrix.usage.caps import SpendingCap

    if getattr(DBMS.Database, 'dbms', '') != 'mongodb':
        # Core tables. Without these a fresh database started with plain
        # `uvicorn cognitrix.api.main:app` (no CLI run first) had no users
        # table, so signup failed with a 500. create_table is a no-op for a
        # table that already exists.
        from cognitrix.agents import Agent
        from cognitrix.models.tool import Tool
        from cognitrix.models.user import User
        from cognitrix.sessions.base import Session
        from cognitrix.tasks.base import Task
        from cognitrix.teams.base import Team

        for model in (User, Agent, Session, Task, Team, Tool):
            create = getattr(model, '_create_table_async', None) or getattr(model, 'create_table', None)
            if create is None:
                raise RuntimeError(f'{model.__name__} schema hook is unavailable')
            result = create()
            if hasattr(result, '__await__'):
                await result

    from cognitrix.agent_email.models import MODELS as EMAIL_MODELS
    from cognitrix.agents.bench import MODELS as BENCH_MODELS
    from cognitrix.artifact_pages.models import MODELS as ARTIFACT_PAGE_MODELS
    from cognitrix.assistant.models import MODELS as ASSISTANT_MODELS
    from cognitrix.board.models import MODELS as BOARD_MODELS
    from cognitrix.file_changes.models import MODELS as FILE_CHANGE_MODELS
    from cognitrix.hosted_apps.models import MODELS as HOSTED_APP_MODELS
    from cognitrix.mcp.app_views import MODELS as APP_VIEW_MODELS
    from cognitrix.meetings.calendar_calls import MODELS as CALENDAR_CALL_MODELS
    from cognitrix.meetings.extras import MODELS as MEETING_SETTINGS_MODELS
    from cognitrix.meetings.notes import MeetingNote
    from cognitrix.memory.cards import MODELS as CARD_MODELS
    from cognitrix.models.paired_device import MODELS as PAIRED_DEVICE_MODELS
    from cognitrix.models.sign_in import MODELS as SIGN_IN_MODELS
    from cognitrix.models.tailnet_device import MODELS as TAILNET_DEVICE_MODELS
    from cognitrix.payments.models import MODELS as PAYMENT_MODELS
    from cognitrix.produced_files.models import MODELS as PRODUCED_FILE_MODELS
    from cognitrix.projects.models import MODELS as PROJECT_MODELS
    from cognitrix.public_agents.models import MODELS as PUBLIC_AGENT_MODELS
    from cognitrix.safety.command_rules import MODELS as COMMAND_RULE_MODELS
    from cognitrix.sessions.resume import MODELS as CHAT_RESUME_MODELS
    from cognitrix.sessions.sharing import MODELS as CHAT_SHARE_MODELS
    from cognitrix.sessions.side_questions import SideQuestion
    from cognitrix.skills.drafts import SkillDraft
    from cognitrix.skills.personal import PersonalSkill
    from cognitrix.swarms.models import MODELS as SWARM_MODELS
    from cognitrix.tasks.approvals import TaskApproval
    from cognitrix.tasks.automation import AgentNotification, TaskTrigger, TriggerEvent
    from cognitrix.tasks.pr_watch import MODELS as PR_WATCH_MODELS
    from cognitrix.tasks.reports import TaskReport, TaskReportClaim
    from cognitrix.tasks.standing import AgentOffer

    for model in (
        *BENCH_MODELS,
        *CARD_MODELS,
        *ARTIFACT_PAGE_MODELS,
        *HOSTED_APP_MODELS,
        *APP_VIEW_MODELS,
        *SWARM_MODELS,
        *BOARD_MODELS,
        *PUBLIC_AGENT_MODELS,
        *CHAT_SHARE_MODELS,
        *CHAT_RESUME_MODELS,
        *EMAIL_MODELS,
        *PAYMENT_MODELS,
        *CALENDAR_CALL_MODELS,
        *MEETING_SETTINGS_MODELS,
        *ASSISTANT_MODELS,
        *PR_WATCH_MODELS,
        *PAIRED_DEVICE_MODELS,
        *SIGN_IN_MODELS,
        *TAILNET_DEVICE_MODELS,
        *PROJECT_MODELS,
        *COMMAND_RULE_MODELS,
        *FILE_CHANGE_MODELS,
        *PRODUCED_FILE_MODELS,
        AgentOffer,
        SideQuestion,
        MeetingNote,
        PersonalSkill,
        SkillDraft,
        TaskRun,
        TaskRunHead,
        TaskRunStep,
        TaskRunEvent,
        TaskRunPhaseMetric,
        APIKey,
        Artifact,
        TaskApproval,
        VoiceSettings,
        FishVoice,
        TaskTrigger,
        TriggerEvent,
        TaskReport,
        TaskReportClaim,
        AgentNotification,
        MCPServer,
        ChatChannel,
        ChannelThread,
        ChannelDelivery,
        Credential,
        Memory,
        MemorySettings,
        ThemeSettings,
        UsageDay,
        SpendingCap,
        AuditEvent,
        ChatIndex,
        KnowledgeCollection,
        KnowledgeDocument,
        Invite, PushSubscription, ComputerAppPermission,
    ):
        try:
            create = getattr(model, '_create_table_async', None) or getattr(model, 'create_table', None)
            if create is not None:
                result = create()
                if hasattr(result, '__await__'):
                    await result
        except Exception:
            log.exception("Could not create %s table", model.__name__)
            if model is TaskRunHead:
                raise RuntimeError(
                    'TaskRunHead is required for cross-process run uniqueness'
                )

    dbms = getattr(DBMS.Database, 'dbms', '')
    # These tables are authorization and cleanup journals. Starting without
    # either would turn fail-closed ownership/recovery into silent data loss.
    for model in (SessionOwnership, DocumentArtifact):
        create = (
            getattr(model, '_create_table_async', None)
            or getattr(model, 'create_table', None)
        )
        if create is None:
            raise RuntimeError(f'{model.__name__} schema hook is unavailable')
        result = create()
        if hasattr(result, '__await__'):
            await result

    await _seal_legacy_secrets(log)

    try:
        from cognitrix.tasks.reports import ensure_schema as ensure_report_schema

        await ensure_report_schema()
    except Exception:
        log.exception('Could not create the task report claim index')

    try:
        from cognitrix.artifact_pages.guidance import ensure_schema as ensure_artifact_result_schema

        await ensure_artifact_result_schema()
    except Exception:
        log.exception('Could not create the artifact result claim index')

    if dbms in ('postgresql', 'mysql'):
        await _migrate_relational_task_schema(DBMS.Database)
        return
    if dbms != 'sqlite':
        return

    try:
        await DBMS.Database.query('PRAGMA journal_mode=WAL')
        await DBMS.Database.query(
            f'PRAGMA busy_timeout={SQLITE_BUSY_TIMEOUT_MS}'
        )
    except Exception:
        log.exception("Could not set sqlite pragmas")

    for table, columns in _with_model_columns((
        ('sessions', _SESSION_MIGRATION_COLUMNS),
        ('agents', _AGENT_MIGRATION_COLUMNS),
        ('artifacts', _ARTIFACT_MIGRATION_COLUMNS),
        ('tasks', _TASK_MIGRATION_COLUMNS),
        ('taskruns', _TASKRUN_MIGRATION_COLUMNS),
        ('taskrunheads', _TASKRUN_HEAD_MIGRATION_COLUMNS),
        ('teams', _TEAM_MIGRATION_COLUMNS),
        ('usagedays', _USAGE_MIGRATION_COLUMNS),
        ('users', _USER_MIGRATION_COLUMNS),
        ('mcpservers', _MCP_SERVER_MIGRATION_COLUMNS),
        ('agentnotifications', _NOTIFICATION_MIGRATION_COLUMNS),
        ('tasktriggers', _TRIGGER_MIGRATION_COLUMNS),
        ('chatchannels', _CHANNEL_MIGRATION_COLUMNS),
        ('themesetting', _THEME_MIGRATION_COLUMNS),
        ('knowledgedocuments', _KNOWLEDGE_DOCUMENT_MIGRATION_COLUMNS),
        ('memories', _MEMORY_MIGRATION_COLUMNS),
        ('memorysetting', _MEMORY_SETTINGS_MIGRATION_COLUMNS),
        ('agentoffers', _OFFER_MIGRATION_COLUMNS),
        ('meetingnotes', _MEETING_MIGRATION_COLUMNS),
        ('meetingsetting', _MEETING_SETTINGS_MIGRATION_COLUMNS),
        ('paireddevices', _PAIRED_DEVICE_MIGRATION_COLUMNS),
        ('credentials', _CREDENTIAL_MIGRATION_COLUMNS),
        ('chatindexes', _CHAT_INDEX_MIGRATION_COLUMNS),
    )):
        try:
            cursor = await DBMS.Database.query(f'PRAGMA table_info({table})')
            rows = cursor.fetchall() if hasattr(cursor, 'fetchall') else (cursor or [])
            existing = {r[1] for r in rows}
            if not existing:
                continue  # fresh DB — create_table builds the full schema later
            for column, ctype in columns:
                if column not in existing:
                    await DBMS.Database.query(f'ALTER TABLE {table} ADD COLUMN {column} {ctype}')
        except Exception:
            log.exception("Could not migrate %s schema", table)
    await _backfill_paired_devices()

    for name, table, columns, unique in _BOARD_INDEXES:
        try:
            prefix = 'CREATE UNIQUE INDEX' if unique else 'CREATE INDEX'
            await DBMS.Database.query(f'{prefix} IF NOT EXISTS {name} ON {table} ({columns})')
        except Exception:
            log.exception('Could not create index %s', name)

    try:
        await DBMS.Database.query(
            "UPDATE taskruns SET created_at = CURRENT_TIMESTAMP WHERE created_at IS NULL"
        )
        await DBMS.Database.query(
            "UPDATE taskruns SET updated_at = CURRENT_TIMESTAMP WHERE updated_at IS NULL"
        )
        await DBMS.Database.query(
            "UPDATE taskruns SET authority_kind = 'system' "
            "WHERE authority_kind IS NULL OR authority_kind = ''"
        )
        await _reconcile_task_event_sequences(DBMS.Database, 'sqlite')
        await _backfill_taskrun_counters(DBMS.Database, 'sqlite')
        for name, table, columns, unique in _TASKRUN_INDEXES:
            prefix = 'CREATE UNIQUE INDEX' if unique else 'CREATE INDEX'
            await DBMS.Database.query(
                f'{prefix} IF NOT EXISTS {name} ON {table} ({columns})'
            )

        for name, table, _columns, _unique in _TASKRUN_INDEXES:
            cursor = await DBMS.Database.query(f'PRAGMA index_list({table})')
            rows = cursor.fetchall() if hasattr(cursor, 'fetchall') else (cursor or [])
            if name not in {row[1] for row in rows}:
                raise RuntimeError(f'durable schema invariant missing index {name}')
        event_indexes = await _cursor_rows(
            await DBMS.Database.query('PRAGMA index_list(taskrunevents)')
        )
        event_index = next(
            (row for row in event_indexes if row[1] == 'ux_task_run_events_run_sequence'),
            None,
        )
        event_columns = await _cursor_rows(
            await DBMS.Database.query(
                'PRAGMA index_info(ux_task_run_events_run_sequence)'
            )
        )
        if (
            event_index is None
            or not bool(event_index[2])
            or [row[2] for row in event_columns] != ['run_id', 'sequence']
        ):
            raise RuntimeError(
                'sqlite requires an exact unique index on '
                'taskrunevents(run_id, sequence)'
            )
    except Exception:
        log.exception("Could not establish durable task-run invariants")
        raise


def _patch_odbms_sqlite():
    """Compat shims for odbms<=0.5.2 on sqlite. ponytail: remove once odbms
    fixes both upstream.

    1. insert_one drops string ids, leaving the id column NULL, so a later
       update_one({'id': ...}) matches nothing and every re-save of the record
       is silently lost (agents/sessions never persist across runs). Newer
       Pydantic also exposes odbms' inherited ``id`` alias as a dynamic field,
       so ``self.id`` stays None even after SQLite returns a rowid.
       Shim: recover that rowid, stamp a uuid into the row and real model field,
       and route loaded SQL ids through the alias while retaining public ``id``.
    2. normalise serializes lists as '::'.join(str(v)) — irreversible for any
       list of dicts/models (Agent.tools, Session.chat).
       Shim: store lists as JSON; decode JSON list columns on read.
    3. Every operation opens a fresh SQLite connection, so a one-off PRAGMA at
       startup does not propagate. Shim the connection factory to apply the
       configured busy timeout to each connection before it is used.
    """
    import inspect
    import json
    import types
    import uuid
    from typing import Union, get_args, get_origin

    from odbms import DBMS, Model
    from pydantic import BaseModel

    database = DBMS.Database
    if getattr(database, 'dbms', '') == 'sqlite':
        database_type = type(database)
        if not getattr(
            database_type,
            '_cognitrix_busy_timeout_patch',
            False,
        ):
            original_get_connection = database_type._get_connection

            def _get_connection(self):
                connection = original_get_connection(self)
                try:
                    connection.execute(
                        f'PRAGMA busy_timeout={SQLITE_BUSY_TIMEOUT_MS}'
                    )
                except Exception:
                    connection.close()
                    raise
                return connection

            database_type._get_connection = _get_connection
            database_type._cognitrix_busy_timeout_patch = True

        existing_connection = getattr(database, '_connection', None)
        if existing_connection is not None:
            existing_connection.execute(
                f'PRAGMA busy_timeout={SQLITE_BUSY_TIMEOUT_MS}'
            )

    if getattr(database, 'dbms', '') == 'postgresql':
        # odbms writes ``UPDATE ... LIMIT 1``, which PostgreSQL refuses, so no
        # update_one worked there. Update the one matching row by its ctid.
        database_type = type(database)
        if not getattr(database_type, '_cognitrix_update_one_patch', False):
            from odbms.orms.postgresqldb import SQLIdentifier

            async def _update_one(cls, table: str, filter: dict, data: dict) -> int:
                if cls._pool is None:
                    raise RuntimeError('Database not connected')
                quote = lambda name: SQLIdentifier.quote_identifier(name, 'postgresql')  # noqa: E731
                sets = ', '.join(f'{quote(k)} = %s' for k in data)
                where = ' AND '.join(f'{quote(k)} = %s' for k in (filter or {}))
                pick = f'SELECT ctid FROM {quote(table)}' + (f' WHERE {where}' if where else '') + ' LIMIT 1'
                query = f'UPDATE {quote(table)} SET {sets} WHERE ctid = ({pick})'
                async with cls._pool.acquire() as conn:
                    async with conn.cursor() as cur:
                        await cur.execute(query, tuple(list(data.values()) + list((filter or {}).values())))
                        return cur.rowcount

            database_type.update_one = classmethod(_update_one)
            database_type._cognitrix_update_one_patch = True

    # odbms 0.5.2 changed Model.create_table() from an awaitable operation to
    # a synchronous wrapper that merely schedules _create_table_async().  The
    # rest of Cognitrix intentionally awaits schema creation before using a
    # table, so restore that ordering contract instead of allowing startup and
    # tests to race a background CREATE TABLE task.
    base_create_table = Model.create_table.__func__
    if not inspect.iscoroutinefunction(base_create_table):
        base_create_table_async = getattr(Model, '_create_table_async', None)
        if base_create_table_async is None:
            raise RuntimeError('ODBMS does not expose an awaitable schema hook')

        async def _create_table(cls):
            await base_create_table_async.__func__(cls)

        Model.create_table = classmethod(_create_table)

    if getattr(Model, '_cognitrix_sqlite_patch', False):
        return
    Model._cognitrix_sqlite_patch = True

    def _is_sqlite():
        return getattr(DBMS.Database, 'dbms', '') == 'sqlite'

    def _is_relational():
        return getattr(DBMS.Database, 'dbms', '') in ('sqlite', 'postgresql', 'mysql')

    def _is_json_field(cls, key):
        field = getattr(cls, 'model_fields', {}).get(key)
        if field is None:
            return False
        ftype = field.annotation
        origin = get_origin(ftype)
        if origin in (Union, types.UnionType):
            args = [a for a in get_args(ftype) if a is not type(None)]
            if not args:
                return False
            ftype = args[0]
            origin = get_origin(ftype)
        if origin in (list, tuple, dict) or ftype in (list, tuple, dict):
            return True
        try:
            return isinstance(ftype, type) and issubclass(ftype, BaseModel)
        except TypeError:
            return False

    def _uses_inherited_id_alias(cls):
        field = getattr(cls, 'model_fields', {}).get('id')
        return getattr(field, 'alias', None) == '_id'

    _orig_init = Model.__init__
    _orig_setattr = Model.__setattr__

    def _init(self, **data):
        # odbms declares ``id`` on the base model with the ``_id`` alias, but
        # its custom initializer only checks the concrete class annotations.
        # Consequently public ``id=`` input is treated as a dynamic field and
        # the real Pydantic field remains None. Route it through the alias.
        prepared = dict(data)
        if 'id' in prepared and _uses_inherited_id_alias(type(self)):
            prepared.setdefault('_id', prepared.pop('id'))
        _orig_init(self, **prepared)
        dynamic = getattr(self, '_dynamic_fields', {})
        if _uses_inherited_id_alias(type(self)):
            dynamic.pop('_id', None)
            if getattr(self, 'id', None) is not None:
                dynamic['id'] = self.id

    def _setattr(self, name, value):
        # The same inherited-annotation check misroutes later ``self.id =``
        # assignments. Keep the real field and public dynamic representation
        # in sync; delegate every other attribute to odbms unchanged.
        if name == 'id' and _uses_inherited_id_alias(type(self)):
            object.__setattr__(self, name, value)
            dynamic = self.__dict__.get('_dynamic_fields')
            if isinstance(dynamic, dict):
                dynamic['id'] = value
            return
        _orig_setattr(self, name, value)

    Model.__init__ = _init
    Model.__setattr__ = _setattr

    _orig_save = Model.save

    async def _save(self):
        is_new = not getattr(self, 'id', None)
        await _orig_save(self)
        dynamic = getattr(self, '_dynamic_fields', {})
        inserted_rowid = getattr(self, 'id', None) or dynamic.get('id')
        if is_new and _is_sqlite() and (
            isinstance(inserted_rowid, int)
            or (isinstance(inserted_rowid, str) and inserted_rowid.isdigit())
        ):
            new_id = str(uuid.uuid4())
            await DBMS.Database.update_one(
                self.table_name(), {'rowid': int(inserted_rowid)}, {'id': new_id}
            )
            self.id = new_id
        return self

    Model.save = _save

    _orig_normalise = Model.normalise.__func__

    def _normalise(cls, content=None, optype='dbresult'):
        if content is None or not _is_relational():
            return _orig_normalise(cls, content, optype)
        if optype == 'params':
            out = _orig_normalise(cls, content, optype)
            out.pop('_id', None)
            if content.get('id') is not None:
                # odbms maps inherited string ids to Mongo's ``_id`` and then
                # drops them for SQL. Preserve an explicitly supplied primary
                # key so repository reservation/insert operations are atomic.
                out['id'] = content['id']
            for key, value in content.items():
                if _is_json_field(cls, key) and isinstance(
                    value, (list, tuple, dict, BaseModel)
                ):
                    if isinstance(value, BaseModel):
                        value = value.model_dump(mode='json')
                    out[key] = json.dumps(value, default=str)
            return out
        # dbresult: decode JSON list columns before the original '::'-split
        # logic can mangle them. Only fields the model declares as lists — a
        # text column whose value happens to look like JSON stays a string.
        content = dict(content)
        if content.get('id') is not None and _uses_inherited_id_alias(cls):
            # Populate Pydantic's actual inherited id field via its alias while
            # retaining the established public ``id`` key as a dynamic field.
            content['_id'] = content['id']
        for key, value in content.items():
            if (
                isinstance(value, str)
                and value[:1] in ('[', '{')
                and _is_json_field(cls, key)
            ):
                try:
                    decoded = json.loads(value)
                    if isinstance(decoded, (list, dict)):
                        content[key] = decoded
                except json.JSONDecodeError:
                    pass
        return _orig_normalise(cls, content, optype)

    Model.normalise = classmethod(_normalise)

async def _backfill_paired_devices() -> None:
    """A PC paired before a column was added has NULL in it; the model wants ''."""
    from odbms import DBMS
    for column, ctype in _PAIRED_DEVICE_MIGRATION_COLUMNS:
        if ctype != 'TEXT':
            continue
        try:
            await DBMS.Database.query(f"UPDATE paireddevices SET {column} = '' WHERE {column} IS NULL")
        except Exception:
            # No such table yet (a fresh database), or a database the model's own reading covers.
            logger.debug('Could not backfill paireddevices.%s', column, exc_info=True)


def get_settings() -> CognitrixSettings:
    """Get the global settings instance"""
    return settings
