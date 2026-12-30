import ipaddress
import logging
import math
import os
import secrets
import sys
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as _pkg_version
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

from dotenv import load_dotenv

from cognitrix.app_settings import get as app_setting
from cognitrix.db.sqlite_tuning import (
    SQLITE_BUSY_TIMEOUT_MS,
    SQLITE_PRAGMAS,
    tune_async_sqlite,
)

load_dotenv()

logger = logging.getLogger('cognitrix.log')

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


def _is_loopback_host(host: str) -> bool:
    """True only for localhost or a loopback IP literal (127.0.0.0/8, ::1)."""
    if host.lower() == 'localhost':
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def parse_frontend_dev_url(raw: str | None) -> str | None:
    """Validate and normalize ``COGNITRIX_FRONTEND_DEV_URL`` to an origin string.

    Only loopback ``http``/``https`` origins with no credentials, path, query,
    or fragment are accepted (e.g. ``http://127.0.0.1:5173``). Returns ``None``
    when unset or invalid.
    """
    if not raw or not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    if not cleaned or any(ord(ch) <= 0x20 or ord(ch) == 0x7F for ch in cleaned):
        return None
    if '\\' in cleaned:
        return None
    try:
        parsed = urlsplit(cleaned)
    except ValueError:
        return None
    scheme = parsed.scheme.lower()
    if scheme not in ('http', 'https'):
        return None
    if parsed.username is not None or parsed.password is not None or '@' in parsed.netloc:
        return None
    if parsed.query or parsed.fragment or parsed.path not in ('', '/'):
        return None
    host = parsed.hostname
    if not host or not _is_loopback_host(host):
        return None
    try:
        port = parsed.port
    except ValueError:
        return None
    if port is not None and not (1 <= port <= 65535):
        return None
    try:
        canonical_ip = str(ipaddress.ip_address(host))
        normalized_host = f'[{canonical_ip}]' if ':' in canonical_ip else canonical_ip
    except ValueError:
        normalized_host = host.lower()
    return f'{scheme}://{normalized_host}:{port}' if port is not None else f'{scheme}://{normalized_host}'


def frontend_dev_url() -> str | None:
    """Active Vite dev server origin from ``COGNITRIX_FRONTEND_DEV_URL``, or ``None``.

    Ignored in a frozen PyInstaller bundle (``sys._MEIPASS``). When set to a
    valid loopback ``http``/``https`` origin, it takes precedence over
    ``COGNITRIX_FRONTEND_DIR`` and static build folders. Invalid values log a
    warning and fall back cleanly to static assets.
    """
    if getattr(sys, '_MEIPASS', None):
        return None
    raw = os.environ.get('COGNITRIX_FRONTEND_DEV_URL', '').strip()
    if not raw:
        return None
    validated = parse_frontend_dev_url(raw)
    if validated is None:
        logger.warning(
            'COGNITRIX_FRONTEND_DEV_URL=%r is invalid (must be a loopback http/https origin '
            'without path, query, fragment, or credentials); using the built-in web UI',
            raw,
        )
        return None
    return validated


def build_frontend_dev_redirect_url(dev_url: str, path: str, query: str = '') -> str | None:
    """Safely join a request path and query onto a validated dev server origin.

    Refuses protocol-relative paths (leading ``/``), backslashes, control
    characters, and parent-directory traversal so the redirect can never leave
    the configured dev server origin.
    """
    base = parse_frontend_dev_url(dev_url)
    if base is None:
        return None
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in path) or '\\' in path:
        return None
    if path.startswith('/'):
        return None
    if any(segment == '..' for segment in path.split('/')):
        return None
    if query and any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in query):
        return None
    target = (base + '/') + path if path else base + '/'
    if query:
        target = (target + '?') + query
    base_parts = urlsplit(base)
    target_parts = urlsplit(target)
    if (target_parts.scheme, target_parts.netloc) != (base_parts.scheme, base_parts.netloc):
        return None
    return target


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
        _dev_ui = frontend_dev_url()
        if _dev_ui and _dev_ui not in self.cors_origins:
            self.cors_origins.append(_dev_ui)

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
        'openai', 'openrouter', 'anthropic', 'google', 'vertex', 'bedrock', 'groq', 'cerebras', 'cohere', 'together',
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
            'openrouter': 'google/gemini-4-hydrogen',
            'anthropic': 'claude-sonnet-5-6',
            'google': 'gemini-4-hydrogen',
            'groq': 'openai/gpt-oss-120b',
            'cerebras': 'gpt-oss-120b',
            'vertex': 'google/gemini-4-hydrogen',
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
        model = model_mapping.get(provider.lower(), '')
        if model:
            return model
        try:
            from cognitrix.providers import harness

            spec = harness.get_harness(provider)
            if spec is not None and spec.models:
                return spec.models[0]
        except Exception:
            pass
        return ''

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
        """List providers that have API keys, signed-in plans, local servers, or usable CLI harnesses."""
        providers = [
            'openai', 'anthropic', 'google', 'vertex', 'openrouter', 'bedrock',
            'groq', 'cerebras', 'cohere', 'together', 'huggingface', 'clarifai',
            'aimlapi', 'minds', 'github',
        ]
        available = [p for p in providers if self.has_api_key(p)]
        try:
            from cognitrix.providers import chatgpt_plan

            if chatgpt_plan.status().get('signed_in') and 'chatgpt' not in available:
                available.append('chatgpt')
        except Exception:
            pass
        if app_setting('OLLAMA_BASE_URL', '').strip() and 'ollama' not in available:
            available.append('ollama')
        try:
            from cognitrix.providers import harness
            from cognitrix.tools.utils import host_clis_allowed

            if host_clis_allowed():
                for key in harness.installed():
                    if key not in available:
                        available.append(key)
        except Exception:
            pass
        return available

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


def resolve_frontend_source() -> tuple[Literal['dev_url', 'dir'], str | Path]:
    """Return the active frontend source in precedence order:

    1. Frozen PyInstaller desktop bundle (``sys._MEIPASS``)
    2. ``COGNITRIX_FRONTEND_DEV_URL`` (valid loopback ``http``/``https`` origin)
    3. ``COGNITRIX_FRONTEND_DIR`` (when it holds ``index.html``)
    4. ``frontend/dist`` in Cognitrix's source checkout
    5. Packaged ``cognitrix/webui``
    """
    dev_url = frontend_dev_url()
    if dev_url is not None:
        return ('dev_url', dev_url)
    return ('dir', _frontend_build_dir())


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


FRONTEND_DEV_URL = frontend_dev_url()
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

async def _connect_database() -> None:
    config = settings.get_database_config()
    from odbms import DBMS

    options: dict[str, Any] = {}
    if config['type'] == 'sqlite':
        # API requests, parallel task steps and device sync write at once, and
        # sync uses connections of its own: wait for a lock, and let readers
        # carry on while one of them writes.
        options = {'busy_timeout': SQLITE_BUSY_TIMEOUT_MS, 'journal_mode': 'WAL'}
    await DBMS.initialize_async(
        config['type'],
        host=config['host'],
        port=config['port'],
        username=config['user'],
        password=config['password'],
        database=config['name'],
        **options,
    )
    if config['type'] == 'sqlite':
        await _tune_sqlite(DBMS.Database)


# With the write-ahead log on (above), "normal" keeps the database file safe
# through a crash or power cut and stops making every single save wait for
# the disk to confirm it (that wait is a few thousandths of a second on a fast
# disk and far more on a slow or busy one, and a chat turn saves many times).
# What it gives up: if the computer itself loses power, the last moments of
# saves may be missing afterwards. The app closing or crashing loses nothing.
# The larger cache keeps recently read chats in memory between requests.
_SQLITE_TUNING = SQLITE_PRAGMAS


async def _tune_sqlite(database: Any) -> None:
    await tune_async_sqlite(database)


OLD_DATABASE_SUFFIX = '.pre-odbms-0.6'


def _set_old_database_aside(path: Path) -> Path | None:
    """Move a SQLite file made before odbms 0.6 out of the way; where it went."""
    if not path.is_file():
        return None
    target = path.with_name(path.name + OLD_DATABASE_SUFFIX)
    count = 1
    while target.exists():
        count += 1
        target = path.with_name(f'{path.name}{OLD_DATABASE_SUFFIX}-{count}')
    try:
        path.rename(target)
    except FileNotFoundError:
        return None  # another process (the worker, the API) moved it first
    for extra in ('-wal', '-shm'):
        Path(str(path) + extra).unlink(missing_ok=True)
    return target


async def initialize_database():
    """Initialize database with current settings"""
    from odbms import DBMS, LegacySchemaError

    await _connect_database()
    try:
        await _ensure_schema()
    except LegacySchemaError as exc:
        # This version stores data differently and does not read a database
        # an earlier one made: it starts with a new one.
        config = settings.get_database_config()
        if config['type'] != 'sqlite':
            raise RuntimeError(
                f"The {config['type']} database {config['name']!r} was made by an earlier "
                'Cognitrix, and this version starts with a new database. Point Cognitrix '
                'at an empty database (keep the old one for your records), then start it again.'
            ) from exc
        await DBMS.disconnect_async()
        moved = _set_old_database_aside(Path(str(config['name'])))
        if moved is not None:
            logger.warning(
                'This Cognitrix version starts with a new database. The old one was kept at %s',
                moved,
            )
        await _connect_database()
        await _ensure_schema()
    from cognitrix.tasks.repository import RunRepository
    repository = RunRepository()
    if getattr(DBMS.Database, 'dbms', '') in ('sqlite', 'postgresql', 'mysql'):
        await repository.reconcile_heads()
    await repository.recover_outboxes()


# (index name, model import path, columns, unique)
_INDEXES = (
    ('ux_task_run_steps_run_step', 'cognitrix.tasks.step:TaskRunStep', ('run_id', 'step_index'), True),
    ('ux_task_run_events_run_sequence', 'cognitrix.tasks.events:TaskRunEvent', ('run_id', 'sequence'), True),
    ('ix_task_runs_task_created', 'cognitrix.tasks.run:TaskRun', ('task_id', 'created_at'), False),
    ('ix_task_runs_status_lease', 'cognitrix.tasks.run:TaskRun', ('status', 'lease_expires_at'), False),
    ('ix_task_runs_notification_due', 'cognitrix.tasks.run:TaskRun',
     ('completion_notification_state', 'completion_notification_next_at'), False),
    ('ix_task_run_steps_run_status', 'cognitrix.tasks.step:TaskRunStep', ('run_id', 'status'), False),
    ('ix_task_run_metrics_run_phase', 'cognitrix.tasks.metrics:TaskRunPhaseMetric', ('run_id', 'phase'), False),
    ('ix_board_posts_user_board', 'cognitrix.board.models:BoardPost', ('user_id', 'board'), False),
    ('ix_board_posts_status', 'cognitrix.board.models:BoardPost', ('status',), False),
    # The Helpers page (swarms.service.overview): a person's active swarms,
    # their newest others, and the workers of the swarms it shows.
    ('ix_swarm_runs_user_started', 'cognitrix.swarms.models:SwarmRun', ('user_id', 'started_at'), False),
    ('ix_swarm_runs_user_status', 'cognitrix.swarms.models:SwarmRun', ('user_id', 'status'), False),
    ('ix_swarm_workers_user_swarm', 'cognitrix.swarms.models:SwarmWorker', ('user_id', 'swarm_id'), False),
    # A chat row carries its whole conversation, so finding chats by anything
    # but their id meant reading every conversation in the table. These let
    # the usual look-ups (a person's chats, an agent's, a team's, a task's, a
    # project's) go straight to the rows.
    ('ix_sessions_user_updated', 'cognitrix.sessions.base:Session', ('user_id', 'updated_at'), False),
    ('ix_sessions_agent', 'cognitrix.sessions.base:Session', ('agent_id',), False),
    ('ix_sessions_team', 'cognitrix.sessions.base:Session', ('team_id',), False),
    ('ix_sessions_task', 'cognitrix.sessions.base:Session', ('task_id',), False),
    ('ix_sessions_run', 'cognitrix.sessions.base:Session', ('run_id',), False),
    ('ix_sessions_project', 'cognitrix.sessions.base:Session', ('project_id',), False),
    ('ix_sessions_public_link', 'cognitrix.sessions.base:Session', ('public_link_id',), False),
    ('ux_session_messages_session_seq', 'cognitrix.sessions.messages:SessionMessage', ('session_id', 'seq'), True),
    ('ux_card_states_session_card', 'cognitrix.sessions.base:CardState', ('session_id', 'card_id'), True),
    ('ix_chat_indexes_user', 'cognitrix.sessions.index:ChatIndex', ('user_id',), False),
    ('ix_chat_indexes_session', 'cognitrix.sessions.index:ChatIndex', ('session_id',), False),
    ('ix_ready_compactions_session', 'cognitrix.sessions.compaction:ReadyCompaction', ('session_id',), False),
    ('ix_usage_days_user_day', 'cognitrix.models.usage:UsageDay', ('user_id', 'day'), False),
    ('ix_app_control_undos_user_status', 'cognitrix.app_control.undo:AppControlUndo', ('user_id', 'status'), False),
    ('ix_app_control_undos_user_session', 'cognitrix.app_control.undo:AppControlUndo', ('user_id', 'session_id'), False),
)


async def _create_mysql_index(database, model, name: str, columns, unique: bool) -> None:
    """MySQL indexes a TEXT column only by a prefix; 191 characters covers
    every id, status and time these indexes hold."""
    parts = []
    for column in columns:
        info = model.model_fields[column]
        text = model.get_column_type(info.annotation, 'mysql', model._fields.get(column)) == 'TEXT'
        parts.append(f'`{column}`(191)' if text else f'`{column}`')
    try:
        await database.query(
            f"CREATE {'UNIQUE ' if unique else ''}INDEX `{name}` ON `{model.table_name()}` ({', '.join(parts)})"
        )
    except Exception as exc:
        if 'duplicate key name' not in str(exc).lower():
            raise


async def _ensure_schema():
    """Create every table, add the column of any field a model gained since,
    and create the indexes task runs rely on.

    odbms does the first two per model; a database made before odbms 0.6 makes
    it raise ``LegacySchemaError`` (see :func:`initialize_database`).
    Idempotent: safe on every init (API, celery worker, CLI).
    """
    import importlib

    from odbms import DBMS, LegacySchemaError

    from cognitrix.agent_email.models import MODELS as EMAIL_MODELS
    from cognitrix.agents import Agent
    from cognitrix.agents.bench import MODELS as BENCH_MODELS
    from cognitrix.app_control.undo import AppControlUndo
    from cognitrix.arena.models import MODELS as ARENA_MODELS
    from cognitrix.artifact_pages.models import MODELS as ARTIFACT_PAGE_MODELS
    from cognitrix.artifacts import Artifact, DocumentArtifact
    from cognitrix.assistant.models import MODELS as ASSISTANT_MODELS
    from cognitrix.audit import AuditEvent
    from cognitrix.board.models import MODELS as BOARD_MODELS
    from cognitrix.devices.callbacks import TaskCallbackReceipt
    from cognitrix.file_changes.models import MODELS as FILE_CHANGE_MODELS
    from cognitrix.hosted_apps.models import MODELS as HOSTED_APP_MODELS
    from cognitrix.knowledge.models import KnowledgeCollection, KnowledgeDocument
    from cognitrix.mcp.app_views import MODELS as APP_VIEW_MODELS
    from cognitrix.meetings.calendar_calls import MODELS as CALENDAR_CALL_MODELS
    from cognitrix.meetings.extras import MODELS as MEETING_SETTINGS_MODELS
    from cognitrix.meetings.notes import MeetingNote
    from cognitrix.memory.cards import MODELS as CARD_MODELS
    from cognitrix.models.api_key import APIKey
    from cognitrix.models.chat_channel import ChannelDelivery, ChannelThread, ChatChannel
    from cognitrix.models.computer_app import ComputerAppPermission
    from cognitrix.models.credential import Credential
    from cognitrix.models.invite import Invite
    from cognitrix.models.mcp_server import MCPServer
    from cognitrix.models.memory import Memory, MemorySettings
    from cognitrix.models.paired_device import MODELS as PAIRED_DEVICE_MODELS
    from cognitrix.models.push_subscription import PushSubscription
    from cognitrix.models.shared_provider_key import SharedProviderKey
    from cognitrix.models.sign_in import MODELS as SIGN_IN_MODELS
    from cognitrix.models.tailnet_device import MODELS as TAILNET_DEVICE_MODELS
    from cognitrix.models.tool import Tool
    from cognitrix.models.usage import UsageDay
    from cognitrix.models.user import User
    from cognitrix.models.voice_settings import FishVoice, VoiceSettings
    from cognitrix.payments.models import MODELS as PAYMENT_MODELS
    from cognitrix.produced_files.models import MODELS as PRODUCED_FILE_MODELS
    from cognitrix.projects.models import MODELS as PROJECT_MODELS
    from cognitrix.public_agents.models import MODELS as PUBLIC_AGENT_MODELS
    from cognitrix.recordings import MODELS as RECORDING_MODELS
    from cognitrix.safety.command_rules import MODELS as COMMAND_RULE_MODELS
    from cognitrix.session_ownership import SessionOwnership
    from cognitrix.sessions.base import CardState, Session
    from cognitrix.sessions.compaction import ReadyCompaction
    from cognitrix.sessions.index import ChatIndex
    from cognitrix.sessions.messages import SessionMessage
    from cognitrix.sessions.resume import MODELS as CHAT_RESUME_MODELS
    from cognitrix.sessions.sharing import MODELS as CHAT_SHARE_MODELS
    from cognitrix.sessions.side_questions import SideQuestion
    from cognitrix.skills.drafts import SkillDraft
    from cognitrix.skills.personal import PersonalSkill
    from cognitrix.swarms.models import MODELS as SWARM_MODELS
    from cognitrix.tasks.approvals import TaskApproval
    from cognitrix.tasks.automation import AgentNotification, TaskTrigger, TriggerEvent
    from cognitrix.tasks.base import Task
    from cognitrix.tasks.events import TaskRunEvent
    from cognitrix.tasks.metrics import TaskRunPhaseMetric
    from cognitrix.tasks.pr_watch import MODELS as PR_WATCH_MODELS
    from cognitrix.tasks.reports import TaskReport, TaskReportClaim
    from cognitrix.tasks.run import TaskRun, TaskRunHead
    from cognitrix.tasks.standing import AgentOffer
    from cognitrix.tasks.step import TaskRunStep, TaskRuntimeBlob
    from cognitrix.teams.base import Team
    from cognitrix.themes import ThemeSettings
    from cognitrix.usage.caps import SpendingCap

    # Without these nothing works (sign-up, task runs that must stay unique
    # across processes, who owns a chat, document cleanup): fail the start.
    required = (
        User, Agent, Session, SessionMessage, Task, Team, Tool,
        TaskRun, TaskRunHead, TaskRunStep, TaskRuntimeBlob, TaskRunEvent, TaskRunPhaseMetric,
        SessionOwnership, DocumentArtifact,
    )
    for model in required:
        await model.create_table_async()

    for model in (
        *BENCH_MODELS,
        *CARD_MODELS,
        *ARTIFACT_PAGE_MODELS,
        *HOSTED_APP_MODELS,
        *APP_VIEW_MODELS,
        *SWARM_MODELS,
        *ARENA_MODELS,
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
        *RECORDING_MODELS,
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
        APIKey,
        Artifact,
        TaskApproval,
        VoiceSettings,
        FishVoice,
        TaskTrigger,
        TriggerEvent,
        TaskReport,
        TaskReportClaim,
        TaskCallbackReceipt,
        AgentNotification,
        MCPServer,
        ChatChannel,
        ChannelThread,
        ChannelDelivery,
        Credential,
        SharedProviderKey,
        Memory,
        MemorySettings,
        ThemeSettings,
        AppControlUndo,
        UsageDay,
        SpendingCap,
        AuditEvent,
        ChatIndex,
        ReadyCompaction,
        CardState,
        KnowledgeCollection,
        KnowledgeDocument,
        Invite, PushSubscription, ComputerAppPermission,
    ):
        try:
            await model.create_table_async()
        except LegacySchemaError:
            raise
        except Exception:
            logger.exception("Could not create %s table", model.__name__)

    try:
        from cognitrix.tasks.reports import ensure_schema as ensure_report_schema

        await ensure_report_schema()
    except Exception:
        logger.exception('Could not create the task report claim index')

    try:
        from cognitrix.artifact_pages.guidance import ensure_schema as ensure_artifact_result_schema

        await ensure_artifact_result_schema()
    except Exception:
        logger.exception('Could not create the artifact result claim index')

    database = DBMS.Database
    if getattr(database, 'dbms', '') not in ('sqlite', 'postgresql', 'mysql'):
        return
    for name, path, columns, unique in _INDEXES:
        module, _, attr = path.partition(':')
        model = getattr(importlib.import_module(module), attr)
        table = model.table_name()
        try:
            if database.dbms == 'mysql':
                await _create_mysql_index(database, model, name, columns, unique)
            else:
                await database.create_index(table, list(columns), unique=unique, name=name)
        except Exception as exc:
            if unique or table == TaskRun.table_name():
                raise RuntimeError(f'Could not create index {name}') from exc
            logger.exception('Could not create index %s', name)


def get_settings() -> CognitrixSettings:
    """Get the global settings instance"""
    return settings
