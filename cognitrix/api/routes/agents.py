
import asyncio
import importlib
import json
import logging
from contextlib import asynccontextmanager, contextmanager
from dataclasses import replace
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ValidationError
from sse_starlette.sse import EventSourceResponse
from starlette.datastructures import UploadFile
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.formparsers import MultiPartException, MultiPartParser

from cognitrix.agents import Agent
from cognitrix.agents import access as agent_access
from cognitrix.api.fast_json import json_response
from cognitrix.app_settings import get as app_setting
from cognitrix.common.security import (
    AuthContext,
    crud_scope,
    get_auth_context,
    get_current_user,
    jwt_only,
    redact_secrets,
    require,
)
from cognitrix.questions.broker import has_pending_question, resolve_question
from cognitrix.questions.models import QuestionAction
from cognitrix.safety.permissions import normalize_agent_level, normalize_tool_permissions
from cognitrix.session_ownership import (
    OwnershipConflict,
    OwnershipNotFound,
    claim_new,
    discard_fresh_claim,
    owned_session_ids,
    principal_key,
    require_active_owned,
)
from cognitrix.sessions import runs as chat_runs
from cognitrix.sessions.base import Session
from cognitrix.tasks.execution_mode import ExecutionMode, parse_execution_mode
from cognitrix.tools.base import ToolManager
from cognitrix.utils.sse import SSEManagerCapacityError, get_sse_manager

from ...media.staging import (
    MAX_UPLOAD_COUNT,
    MAX_UPLOAD_TOTAL_BYTES,
    StagedAttachmentSet,
    cleanup_staged_attachments,
    stage_chunked_uploads,
    stage_legacy_data_urls,
    stage_upload_files,
)
from ...media.staging import (
    _decode_data_url as _staging_decode_data_url,
)
from ...providers import LLM
from ...providers.base import ProviderKeyDestinationError, normalize_reasoning_effort

logger = logging.getLogger('cognitrix.log')

SERVICE_TIERS = ('standard', 'fast', 'ultrafast')
ACTION_PACING_LEVELS = ('deliberate', 'balanced', 'fast')


def normalize_service_tier(value: Any) -> str:
    """'' for unset or unknown values, else one of SERVICE_TIERS."""
    if not isinstance(value, str):
        return ''
    try:
        from ...providers import base as providers_base
        fn = getattr(providers_base, 'normalize_service_tier', None)
        if callable(fn):
            normalized = str(fn(value) or '').strip().lower()
            if normalized == '' or normalized in SERVICE_TIERS:
                return normalized
    except Exception:
        pass
    text = value.strip().lower()
    return text if text in SERVICE_TIERS else ''


def normalize_action_pacing(value: Any) -> str:
    """'' for unset or unknown values, else one of ACTION_PACING_LEVELS."""
    if not isinstance(value, str):
        return ''
    text = value.strip().lower()
    if not text:
        return ''
    try:
        computer_pacing = importlib.import_module('cognitrix.computer.pacing')
        allowed = tuple(getattr(computer_pacing, 'PACING_NAMES', ACTION_PACING_LEVELS))
        fn = getattr(computer_pacing, 'normalize_action_pacing', None)
        if callable(fn):
            normalized = str(fn(value) or '').strip().lower()
            if normalized == '' or normalized in allowed:
                return normalized
        fn = getattr(computer_pacing, 'normalize_pacing', None)
        if callable(fn) and text in allowed:
            normalized = str(fn(text) or '').strip().lower()
            if normalized in allowed:
                return normalized
    except ImportError:
        pass
    except Exception:
        pass
    return text if text in ACTION_PACING_LEVELS else ''


def _get_turn_service_tier_var():
    try:
        from ...providers import base as providers_base
        var = getattr(providers_base, 'turn_service_tier', None)
        return var if hasattr(var, 'set') and hasattr(var, 'reset') else None
    except Exception:
        return None


def _get_turn_action_pacing_var():
    try:
        computer_pacing = importlib.import_module('cognitrix.computer.pacing')
        var = getattr(computer_pacing, 'turn_action_pacing', None)
        return var if hasattr(var, 'set') and hasattr(var, 'reset') else None
    except ImportError:
        return None
    except Exception:
        return None


@contextmanager
def _turn_speed_context(
    *,
    service_tier: str | None = None,
    action_pacing: str | None = None,
    reasoning_effort: str | None = None,
    fast_mode: bool | None = None,
):
    """Bind per-turn speed and pacing ContextVars safely, falling back if a module isn't present yet."""
    tokens: list[tuple[Any, Any]] = []
    try:
        if reasoning_effort is not None:
            from ...providers.base import turn_reasoning_effort
            tokens.append((turn_reasoning_effort, turn_reasoning_effort.set(reasoning_effort or None)))
        if fast_mode is not None:
            from ...providers.base import turn_fast_mode
            tokens.append((turn_fast_mode, turn_fast_mode.set(fast_mode)))
        if service_tier is not None:
            tier_var = _get_turn_service_tier_var()
            if tier_var is not None:
                tokens.append((tier_var, tier_var.set(service_tier or None)))
        if action_pacing is not None:
            pacing_var = _get_turn_action_pacing_var()
            if pacing_var is not None:
                tokens.append((pacing_var, pacing_var.set(action_pacing or None)))
        yield
    finally:
        for var, token in reversed(tokens):
            try:
                var.reset(token)
            except Exception:
                pass


def _extract_service_tier(payload: Any) -> str | None:
    """Extract a provider-returned service_tier string from event, timing, or usage metadata."""
    if not isinstance(payload, dict):
        return None
    timing = payload.get('timing')
    usage = payload.get('usage')
    for candidate in (
        payload.get('service_tier'),
        timing.get('service_tier') if isinstance(timing, dict) else None,
        usage.get('service_tier') if isinstance(usage, dict) else None,
    ):
        if isinstance(candidate, str) and candidate.strip():
            return candidate.strip()
    return None


def _session_service_tier(session: Any, start_index: int = 0) -> str | None:
    """Return the latest provider-reported service_tier on a session or its recent history."""
    direct = getattr(session, 'last_service_tier', None)
    if isinstance(direct, str) and direct.strip():
        return direct.strip()
    timing = getattr(session, 'last_timing', None)
    tier = _extract_service_tier(timing) if isinstance(timing, dict) else None
    if tier:
        return tier
    chat = getattr(session, 'chat', None)
    if isinstance(chat, list):
        for entry in reversed(chat[start_index:]):
            tier = _extract_service_tier(entry)
            if tier:
                return tier
    return None

CHAT_TIMEOUT = float(app_setting('COGNITRIX_API_CHAT_TIMEOUT', '300'))

# Request parsers buffer/spool parts before staging sees them. Bound the ASGI
# body as well as decoded files: multipart gets 1 MiB of framing allowance;
# legacy JSON gets base64 expansion plus 1 MiB of metadata allowance.
MAX_CHAT_PAYLOAD_BYTES = 256 * 1024
MAX_MULTIPART_BODY_BYTES = (
    MAX_UPLOAD_TOTAL_BYTES + MAX_CHAT_PAYLOAD_BYTES + 1024 * 1024
)
MAX_JSON_BODY_BYTES = ((MAX_UPLOAD_TOTAL_BYTES + 2) // 3) * 4 + 1024 * 1024
_decode_data_url = _staging_decode_data_url


class _RequestBodyTooLarge(MultiPartException):
    def __init__(self):
        super().__init__('Chat request exceeds the size limit.')


def _body_limit_error() -> HTTPException:
    return HTTPException(status_code=413, detail='Chat request exceeds the size limit.')


def _install_bounded_receive(request: Request, limit: int) -> None:
    """Enforce a body envelope even for chunked or dishonest requests."""
    headers = getattr(request, 'headers', {}) or {}
    content_length = headers.get('content-length')
    if content_length:
        try:
            parsed_length = int(content_length)
            if parsed_length < 0:
                raise HTTPException(status_code=400, detail='Invalid Content-Length')
            if parsed_length > limit:
                raise _body_limit_error()
        except ValueError as exc:
            raise HTTPException(status_code=400, detail='Invalid Content-Length') from exc

    cached = getattr(request, '_body', None)
    if cached is not None and len(cached) > limit:
        raise _body_limit_error()
    receive = getattr(request, '_receive', None)
    if receive is None or getattr(request, '_chat_body_bounded', False):
        return

    consumed = 0

    async def bounded_receive():
        nonlocal consumed
        message = await receive()
        if message.get('type') == 'http.request':
            consumed += len(message.get('body', b''))
            if consumed > limit:
                raise _RequestBodyTooLarge()
        return message

    request._receive = bounded_receive
    request._chat_body_bounded = True


def _multipart_parser_error(exc: MultiPartException) -> HTTPException:
    detail = str(exc)
    if 'Too many files' in detail or 'Too many fields' in detail:
        return _body_limit_error()
    return HTTPException(status_code=400, detail='Malformed multipart request')


def _request_timezone() -> str:
    """The browser timezone sent with this request (X-Timezone), or ''."""
    from cognitrix.common.clock import clean_timezone, client_timezone

    return clean_timezone(client_timezone.get())


async def _run_awaitable_joined(operation):
    """Let an async close finish before request cancellation propagates."""
    worker = asyncio.create_task(operation)
    try:
        return await asyncio.shield(worker)
    except asyncio.CancelledError:
        while not worker.done():
            try:
                await asyncio.shield(worker)
            except asyncio.CancelledError:
                continue
            except BaseException:
                break
        if worker.done() and not worker.cancelled():
            try:
                worker.result()
            except BaseException:
                pass
        raise


def _close_partial_parser_files(parser: MultiPartParser) -> None:
    """Synchronously close every spool even for cancellation/disconnect."""
    for file in tuple(parser._files_to_close_on_error):
        try:
            file.close()
        except BaseException:
            logger.exception('Could not close a partial multipart spool')


async def _close_form_uploads(form) -> None:
    """Close all completed UploadFiles, settling each under cancellation."""
    cancelled: asyncio.CancelledError | None = None
    first_error: BaseException | None = None
    seen: set[int] = set()
    for _key, value in form.multi_items():
        if not isinstance(value, UploadFile) or id(value) in seen:
            continue
        seen.add(id(value))
        try:
            await _run_awaitable_joined(value.close())
        except asyncio.CancelledError as exc:
            cancelled = cancelled or exc
        except BaseException as exc:
            first_error = first_error or exc
    if cancelled is not None:
        raise cancelled
    if first_error is not None:
        raise first_error


def _parse_json_payload(raw: str | bytes) -> dict:
    if isinstance(raw, str):
        if len(raw) > MAX_CHAT_PAYLOAD_BYTES:
            raise _body_limit_error()
        encoded = raw.encode('utf-8')
        if len(encoded) > MAX_CHAT_PAYLOAD_BYTES:
            raise _body_limit_error()
        source = raw
    else:
        if len(raw) > MAX_CHAT_PAYLOAD_BYTES:
            raise _body_limit_error()
        try:
            source = raw.decode('utf-8')
        except UnicodeDecodeError as exc:
            raise HTTPException(status_code=400, detail='Malformed payload JSON') from exc
    try:
        data = json.loads(source)
    except (json.JSONDecodeError, TypeError) as exc:
        raise HTTPException(status_code=400, detail='Malformed payload JSON') from exc
    if not isinstance(data, dict):
        raise HTTPException(status_code=400, detail='payload must be a JSON object')
    return data


@asynccontextmanager
async def _chat_request_parts(request: Request):
    """Yield parsed metadata and live multipart files under bounded parsing."""
    headers = getattr(request, 'headers', {}) or {}
    content_type = headers.get('content-type', '')
    multipart = content_type.lower().startswith('multipart/form-data')
    _install_bounded_receive(
        request, MAX_MULTIPART_BODY_BYTES if multipart else MAX_JSON_BODY_BYTES
    )

    if not multipart:
        try:
            data = await request.json()
        except _RequestBodyTooLarge as exc:
            raise _body_limit_error() from exc
        except (json.JSONDecodeError, UnicodeDecodeError, TypeError) as exc:
            raise HTTPException(status_code=400, detail='Malformed payload JSON') from exc
        if not isinstance(data, dict):
            raise HTTPException(status_code=400, detail='Request body must be a JSON object')
        if data.get('attachments') and data.get('upload_ids'):
            raise HTTPException(
                status_code=400,
                detail='Do not mix legacy attachments with streamed upload_ids',
            )
        yield data, []
        return

    parser = MultiPartParser(
        request.headers,
        request.stream(),
        max_files=MAX_UPLOAD_COUNT + 1,
        max_fields=10,
    )
    form = None
    try:
        try:
            form = await parser.parse()
        except BaseException:
            _close_partial_parser_files(parser)
            raise
        try:
            items = list(form.multi_items())
            if any(key not in {'payload', 'files'} for key, _value in items):
                raise HTTPException(status_code=400, detail='Unexpected multipart field')
            payload_parts = [value for key, value in items if key == 'payload']
            file_parts = [value for key, value in items if key == 'files']
            if len(payload_parts) != 1:
                raise HTTPException(status_code=400, detail='Exactly one payload part is required')
            if len(file_parts) > MAX_UPLOAD_COUNT:
                raise _body_limit_error()
            if any(not isinstance(value, UploadFile) for value in file_parts):
                raise HTTPException(status_code=400, detail='files parts must be files')

            payload = payload_parts[0]
            if isinstance(payload, UploadFile):
                mime = (payload.content_type or '').split(';', 1)[0].strip().lower()
                if mime != 'application/json':
                    raise HTTPException(
                        status_code=400,
                        detail='payload file must use application/json',
                    )
                raw_payload = await payload.read(MAX_CHAT_PAYLOAD_BYTES + 1)
            elif isinstance(payload, str):
                raw_payload = payload
            else:
                raise HTTPException(status_code=400, detail='Invalid payload part')
            data = _parse_json_payload(raw_payload)
            if file_parts and data.get('attachments'):
                raise HTTPException(
                    status_code=400,
                    detail='Do not mix multipart files with legacy attachments',
                )
            if file_parts and data.get('upload_ids'):
                raise HTTPException(
                    status_code=400,
                    detail='Do not mix multipart files with streamed upload_ids',
                )
            if data.get('attachments') and data.get('upload_ids'):
                raise HTTPException(
                    status_code=400,
                    detail='Do not mix legacy attachments with streamed upload_ids',
                )
            yield data, file_parts
        finally:
            await _close_form_uploads(form)
    except _RequestBodyTooLarge as exc:
        raise _body_limit_error() from exc
    except MultiPartException as exc:
        raise _multipart_parser_error(exc) from exc
    except StarletteHTTPException as exc:
        detail = str(exc.detail)
        if exc.status_code == 400 and (
            'Too many files' in detail
            or 'Too many fields' in detail
            or detail == 'Chat request exceeds the size limit.'
        ):
            raise _body_limit_error() from exc
        raise


agents_api = APIRouter(
    prefix='/agents',
    dependencies=[Depends(crud_scope)]
)

# Invoke routes live on their own router: generating with an agent is the
# 'chat' scope, not the 'write' crud_scope would infer from POST.
agents_invoke_api = APIRouter(
    prefix='/agents',
    dependencies=[Depends(require('chat'))]
)


async def _resolve_agent(agent_id, request: Request, user=None):
    """Resolve the agent for this request: by id if given, else the server default.

    An agent another user owns is treated as missing.
    """
    user_key = agent_access.owner_key(user) if user is not None else None
    if agent_id:
        agent = await Agent.find_one({'id': agent_id})
        if agent is not None:
            return agent if agent_access.can_view(agent, user_key) else None
    default = getattr(request.state, 'agent', None)
    if default is not None and not agent_access.can_view(default, user_key):
        return None
    return default


async def _visible_agent_or_404(agent_id: str, ctx: AuthContext) -> Agent:
    agent = await agent_access.find_visible_agent(
        agent_access.owner_key(ctx.user), agent_id=agent_id
    )
    if agent is None:
        raise HTTPException(status_code=404, detail="Agent not found")
    return agent


def _user_key(user) -> str:
    return str(getattr(user, 'id', None) or getattr(user, 'email', 'anon'))


_MCP_TOOL_NAMES = ('List Mcp Tools', 'Run Mcp Tool')


async def _check_mcp_servers(agent: Agent) -> None:
    """An agent may only name MCP servers its owner can use.

    Shared agents (no owner) may only use shared servers, so nobody reaches
    another person's server through them. Picking a server also assigns the
    two tools that list and run MCP tools, or the agent couldn't use it.
    """
    from cognitrix.mcp import registry as mcp_registry

    refs: list[str] = []
    for ref in agent.mcp_servers or []:
        ref = str(ref).strip()
        if ref and ref not in refs:
            refs.append(ref)
    for ref in refs:
        if await mcp_registry.resolve(ref, agent.owner_id or None) is None:
            raise HTTPException(
                status_code=400,
                detail=f"MCP server '{ref}' isn't available to this agent",
            )
    agent.mcp_servers = refs
    if not refs:
        return
    assigned = {str(getattr(t, 'name', '')).lower() for t in agent.tools or []}
    for name in _MCP_TOOL_NAMES:
        if name.lower() in assigned:
            continue
        tool = ToolManager.get_by_name(name)
        if tool is not None:
            agent.tools = [*(agent.tools or []), tool]


async def _runs_elsewhere(session_id: object) -> bool:
    """True when this chat's turns run on another of the person's devices."""
    if not session_id:
        return False
    try:
        from cognitrix.devices import turns as device_turns
        from cognitrix.sessions.base import Session

        session = await Session.get(str(session_id))
        return bool(session is not None and device_turns.runs_elsewhere(session))
    except Exception:  # noqa: BLE001 - checked here instead
        return False


def _check_folders(agent: Agent, data: dict, existing: Agent | None) -> None:
    """Validate an agent's default working folders.

    A save that doesn't mention folders keeps the ones the agent had, so older
    clients don't wipe them.
    """
    from cognitrix.common.folders import FolderError, folders_to_dicts, normalize_folders

    if 'folders' not in data:
        agent.folders = existing.folders if existing is not None else None
    elif agent.folders is not None:
        try:
            agent.folders = folders_to_dicts(normalize_folders(agent.folders))
        except FolderError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None
    if 'can_request_folders' not in data and existing is not None:
        agent.can_request_folders = existing.can_request_folders
    if 'can_request_access' not in data and existing is not None:
        agent.can_request_access = existing.can_request_access


_POLICY_DEFAULTS = {
    'description': '', 'avatar': {}, 'reviewer': {}, 'coding_agents': {}, 'credentials': None,
    'can_create_sub_agents': True, 'sub_agent_model': '', 'automation': {},
    'memory': {}, 'tool_mode': {}, 'all_tools': None,
}


def _clean_avatar(value: object) -> dict:
    """Keep only a short emoji and a hue from what the agent page sent."""
    if not isinstance(value, dict):
        return {}
    out: dict = {}
    emoji = str(value.get('emoji') or '').strip()
    if emoji:
        if len(emoji) > 16 or any(ch.isalnum() and ch.isascii() or ch in '<>&"\'' for ch in emoji):
            raise HTTPException(status_code=400, detail='Pick a single emoji for the thumbnail')
        out['emoji'] = emoji
    hue = value.get('hue')
    if hue is not None and hue != '':
        try:
            out['hue'] = int(hue) % 360
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail='Pick a colour for the thumbnail') from None
    return out


def _check_policy(agent: Agent, data: dict, existing: Agent | None) -> None:
    """Validate the agent page's newer settings.

    A save that leaves a setting out keeps the stored value, so older clients
    (and the create form) don't reset it.
    """
    from cognitrix.common.coding_agents import CodingAgentError, normalize_agent_limits
    from cognitrix.safety.action_reviewer import normalize_agent_settings
    from cognitrix.tasks.automation import MAX_RUNS_PER_DAY_LIMIT

    for field, default in _POLICY_DEFAULTS.items():
        if field not in data:
            setattr(agent, field, getattr(existing, field, default) if existing is not None else default)

    if agent.all_tools is not None:
        agent.all_tools = agent.all_tools is True
    if agent.all_tools:
        # Every tool, kept current: the list the page sent doesn't narrow it
        # (the page turns this off when someone picks tools by hand).
        from cognitrix.agents.all_tools import resolve_tools

        agent.tools = resolve_tools(agent.tools)
    agent.description = str(agent.description or '').strip()
    if len(agent.description) > 300:
        raise HTTPException(status_code=400, detail='Keep the description under 300 characters')
    agent.avatar = _clean_avatar(agent.avatar)
    try:
        agent.reviewer = normalize_agent_settings(agent.reviewer)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    try:
        agent.coding_agents = normalize_agent_limits(agent.coding_agents)
    except CodingAgentError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    if agent.credentials is not None:
        agent.credentials = sorted({str(n).strip().upper() for n in agent.credentials if str(n).strip()})
    from cognitrix.tools.code_mode import normalize_tool_mode

    try:
        agent.tool_mode = normalize_tool_mode(agent.tool_mode)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    agent.sub_agent_model = str(agent.sub_agent_model or '').strip()
    if len(agent.sub_agent_model) > 200:
        raise HTTPException(status_code=400, detail='sub_agent_model is too long')
    auto = dict(agent.automation or {})
    cleaned: dict = {}
    if 'self_checkins' in auto:
        cleaned['self_checkins'] = bool(auto['self_checkins'])
    cap = auto.get('max_runs_per_day')
    if cap not in (None, ''):
        if isinstance(cap, bool) or not isinstance(cap, int) or not 1 <= cap <= MAX_RUNS_PER_DAY_LIMIT:
            raise HTTPException(
                status_code=400, detail=f'max_runs_per_day must be between 1 and {MAX_RUNS_PER_DAY_LIMIT}')
        cleaned['max_runs_per_day'] = cap
    # Standing-assistant settings have their own endpoint
    # (routes/assistant.py); an agent save never changes them.
    stored = getattr(existing, 'automation', None) if existing is not None else None
    if isinstance(stored, dict) and isinstance(stored.get('standing'), dict):
        cleaned['standing'] = stored['standing']
    agent.automation = cleaned
    from cognitrix.memory.saved import memory_policy

    agent.memory = memory_policy(agent)


# What only the owner of an agent may change. Someone it was shared with to
# edit changes its instructions, model, tools and approval rules; these stay
# as stored, because they decide whose apps, files and sign-ins it reaches.
_OWNER_ONLY_FIELDS = (
    'mcp_servers', 'folders', 'can_request_folders', 'can_request_access', 'knowledge', 'credentials',
    'coding_agents', 'automation', 'memory',
)


_MAIN_ASSISTANT_UNSET = object()


def _resolve_main_assistant_id(agents: list[Agent], owner_key: str) -> str | None:
    """Resolve the user's main assistant id from already-fetched visible agents.

    Matches ``cognitrix.assistant.setup.main_assistant`` without issuing extra
    ``Agent.all()`` database queries.
    """
    owner = str(owner_key or '').strip()
    if not owner:
        return None
    try:
        from cognitrix.agents.starter_team import SPECIALISTS
        from cognitrix.tasks import standing
    except Exception:
        return None

    own_non_sub = [
        a for a in agents
        if str(getattr(a, 'owner_id', '') or '') == owner and not getattr(a, 'is_sub_agent', False)
    ]
    for agent in own_non_sub:
        if standing.settings_of(agent)['primary']:
            return str(getattr(agent, 'id', '') or '').strip() or None
    specialists = {s.name.lower() for s in SPECIALISTS}
    own = [
        a for a in own_non_sub
        if str(getattr(a, 'name', '') or '').strip().lower() not in specialists
    ]
    if not own:
        return None
    chosen = min(
        own,
        key=lambda a: (str(getattr(a, 'created_at', '') or ''), str(getattr(a, 'id', '') or '')),
    )
    return str(getattr(chosen, 'id', '') or '').strip() or None


async def _agent_view(
    agent: Agent,
    ctx: AuthContext,
    *,
    main_assistant_id: Any = _MAIN_ASSISTANT_UNSET,
) -> dict:
    """An agent as the API returns it, with what this person may do with it."""
    data = redact_secrets(agent.json())
    if not isinstance(data, dict):
        return data
    if isinstance(data.get('llm'), dict) and 'service_tier' not in data['llm']:
        llm_tier = normalize_service_tier(getattr(getattr(agent, 'llm', None), 'service_tier', ''))
        data['llm'] = {**data['llm'], 'service_tier': llm_tier}
    role = await agent_access.my_role(agent, ctx.user)
    data['my_role'] = role
    given = agent_access.shares(agent)
    data['shared'] = bool(given)
    if main_assistant_id is _MAIN_ASSISTANT_UNSET:
        try:
            from cognitrix.sessions.quick_ask import is_main_assistant_agent

            data['is_main_assistant'] = bool(
                await is_main_assistant_agent(agent, agent_access.owner_key(ctx.user))
            )
        except Exception:
            data['is_main_assistant'] = False
    else:
        agent_id = str(getattr(agent, 'id', '') or '').strip()
        data['is_main_assistant'] = bool(
            agent_id and main_assistant_id and agent_id == main_assistant_id
        )
    if role != 'owner':
        # Who else it is shared with, and what it watches for its owner,
        # are the owner's business.
        data['shared_with'] = {}
        if isinstance(data.get('automation'), dict):
            data['automation'] = {k: v for k, v in data['automation'].items() if k != 'standing'}
    return data


async def list_agents(ctx: AuthContext, light: bool = False) -> list[dict]:
    """Every agent the caller may see. ``light`` leaves out each agent's tool
    definitions and prompt, for the many places that only show who is there."""
    user_key = agent_access.owner_key(ctx.user)
    if not light:
        agents = await agent_access.visible_agents(user_key)
        main_id = _resolve_main_assistant_id(agents, user_key)
        return [await _agent_view(agent, ctx, main_assistant_id=main_id) for agent in agents]
    agents = await agent_access.visible_agents_light(user_key)
    main_id = _resolve_main_assistant_id(agents, user_key)
    views = []
    for agent in agents:
        view = await _agent_view(agent, ctx, main_assistant_id=main_id)
        if isinstance(view, dict):
            for name in agent_access.LIGHT_LEAVES_OUT:
                view.pop(name, None)
        views.append(view)
    return views


@agents_api.get('', name='list_agents')
async def list_agents_route(light: bool = False, ctx: AuthContext = Depends(get_auth_context)):
    return json_response(await list_agents(ctx, light))


def _validation_detail(exc: ValidationError, fallback: str) -> str:
    parts = [
        str(err.get('msg') or '').removeprefix('Value error, ').strip()
        for err in exc.errors()
        if err.get('msg')
    ]
    return '; '.join(dict.fromkeys(p for p in parts if p)) or fallback


async def save_agent(request: Request, agent: Any = None,
                     ctx: AuthContext = Depends(get_auth_context)):
    if isinstance(agent, dict):
        raw: Any = agent
    elif agent is None or isinstance(agent, Agent):
        try:
            raw = await request.json()
        except (ValueError, TypeError) as exc:
            raise HTTPException(status_code=400, detail='Request body must be a JSON object') from exc
    else:
        raw = agent
    if not isinstance(raw, dict):
        raise HTTPException(status_code=400, detail='Request body must be a JSON object')
    data = dict(raw)
    user_key = agent_access.owner_key(ctx.user)

    agent_id = agent.id if isinstance(agent, Agent) else data.get('id')
    if agent_id is not None and not isinstance(agent_id, str):
        raise HTTPException(status_code=400, detail='Invalid agent id')
    if isinstance(agent_id, str):
        agent_id = agent_id.strip() or None
    if not isinstance(agent, Agent):
        if agent_id is None:
            data.pop('id', None)
        else:
            data['id'] = agent_id
    existing = await Agent.find_one({'id': agent_id}) if agent_id else None
    if existing is not None:
        if not agent_access.can_view(existing, user_key):
            raise HTTPException(status_code=404, detail="Agent not found")
        if not await agent_access.can_edit(existing, ctx.user):
            raise HTTPException(
                status_code=403,
                detail="You can chat with this agent but not change it" if existing.owner_id
                else "Only an admin can change a shared agent")
        can_manage = await agent_access.can_manage(existing, ctx.user)
    else:
        can_manage = True

    llm_raw = data.get('llm')
    if llm_raw is not None and not isinstance(llm_raw, dict):
        raise HTTPException(status_code=400, detail='llm must be a JSON object')
    llm_data = dict(llm_raw) if isinstance(llm_raw, dict) else {}
    provider = llm_data.get('provider')
    if provider is not None and not isinstance(provider, str):
        raise HTTPException(status_code=400, detail='llm.provider must be a string')
    if not provider or not provider.strip():
        raise HTTPException(status_code=400, detail="llm.provider is required")
    llm_data['provider'] = provider.strip()
    for field_name in ('model', 'base_url', 'api_key'):
        value = llm_data.get(field_name)
        if value is not None and not isinstance(value, str):
            raise HTTPException(status_code=400, detail=f'llm.{field_name} must be a string')
    # GET /agents redacts api_key to '***'. Saving that back means "keep the
    # key I already have", but only while the endpoint stays the same.
    if llm_data.get('api_key') == '***':
        llm_data.pop('api_key')
        if (
            existing is not None
            and existing.llm is not None
            and existing.llm.api_key
            and (existing.llm.base_url or '') == (llm_data.get('base_url') or existing.llm.base_url or '')
        ):
            llm_data['api_key'] = existing.llm.api_key
    try:
        if 'reasoning_effort' in llm_data:
            llm_data['reasoning_effort'] = normalize_reasoning_effort(llm_data['reasoning_effort'])
        if 'fast_mode' in llm_data:
            llm_data['fast_mode'] = llm_data['fast_mode'] is True
        if 'service_tier' in llm_data:
            llm_data['service_tier'] = normalize_service_tier(llm_data['service_tier'])
        elif (
            existing is not None
            and existing.llm is not None
            and (existing.llm.provider or '').strip().lower() == llm_data['provider'].strip().lower()
        ):
            existing_tier = normalize_service_tier(getattr(existing.llm, 'service_tier', ''))
            if existing_tier:
                llm_data['service_tier'] = existing_tier
        for field_name in ('backup_provider', 'backup_model'):
            if field_name in llm_data:
                llm_data[field_name] = str(llm_data[field_name] or '').strip()[:200]
            elif existing is not None and existing.llm is not None:
                # Forms that don't know the backup model must not clear it.
                llm_data[field_name] = getattr(existing.llm, field_name, '') or ''
        if llm_data.get('harness_mode') is not None:
            from ...providers.harness import normalize_mode
            llm_data['harness_mode'] = normalize_mode(llm_data['harness_mode'])
        llm_data.pop('self', None)
        llm = LLM(**llm_data)
    except ProviderKeyDestinationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except ValidationError as exc:
        raise HTTPException(
            status_code=400,
            detail=_validation_detail(exc, 'Invalid LLM configuration'),
        ) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    llm.provider = llm_data['provider']

    if not isinstance(agent, Agent):
        agent_data = dict(data)
        agent_data['llm'] = llm
        if existing is not None and not can_manage:
            for field in (*_OWNER_ONLY_FIELDS, 'owner_id', 'shared_with'):
                agent_data.pop(field, None)
        try:
            agent = Agent.model_validate(agent_data)
        except ValidationError as exc:
            raise HTTPException(
                status_code=400,
                detail=_validation_detail(exc, 'Invalid agent data'),
            ) from exc

    if existing is not None:
        # Ownership and sharing never move through this endpoint.
        agent.owner_id = existing.owner_id
        agent.shared_with = dict(existing.shared_with or {})
        if not can_manage:
            for field in _OWNER_ONLY_FIELDS:
                data.pop(field, None)
                setattr(agent, field, getattr(existing, field))
    else:
        agent.owner_id = user_key
        agent.shared_with = {}

    await _check_mcp_servers(agent)
    if agent.knowledge:
        # Only the owner's own document collections can be given to an agent.
        from cognitrix import knowledge as knowledge_base

        owned = {str(row.id) for row in await knowledge_base.collections(str(agent.owner_id or user_key))}
        agent.knowledge = [c for c in dict.fromkeys(agent.knowledge) if c in owned]
    _check_folders(agent, data, existing)
    _check_policy(agent, data, existing)
    try:
        agent.permission_level = normalize_agent_level(agent.permission_level)
        agent.tool_permissions = normalize_tool_permissions(agent.tool_permissions)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    agent.llm = llm
    await agent.save()

    default_agent = getattr(request.state, 'agent', None)
    if default_agent is not None and default_agent.id == agent.id:
        request.state.agent = agent

    # Return the dict directly so FastAPI's encoder handles datetime/UUID;
    # wrapping in JSONResponse uses stdlib json and raises on datetime.
    return await _agent_view(agent, ctx)


@agents_api.post('', name='save_agent')
async def save_agent_route(request: Request, ctx: AuthContext = Depends(get_auth_context)):
    return await save_agent(request, None, ctx)

# Browser-session plumbing: these two run full tool-enabled agent turns via
# the SSE action queue, so API keys (which must pass 'chat' scope + agent
# allowlists on the invoke endpoints) are rejected here.
@agents_api.get("/sse", dependencies=[Depends(jwt_only)])
async def sse_endpoint(request: Request, agent_id: str | None = None,
                       stream_id: str | None = None, user=Depends(get_current_user)):
    # Per-browser manager: isolates users and prevents another tab or stale
    # reconnect for the same agent from consuming this stream's chat action.
    agent = await _resolve_agent(agent_id, request, user)
    if agent is None:
        raise HTTPException(status_code=404, detail="Agent not found")
    if stream_id is not None and (not stream_id.strip() or len(stream_id) > 128):
        raise HTTPException(status_code=400, detail="Invalid stream_id")
    try:
        manager = get_sse_manager(
            _user_key(user), agent.id, agent, stream_id=stream_id
        )
    except SSEManagerCapacityError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    assert manager is not None
    return await manager.sse_endpoint(request)

@agents_api.get("/runs", dependencies=[Depends(jwt_only)])
async def list_chat_runs(agent_id: str | None = None, user=Depends(get_current_user)):
    """Chat turns still running for this user, so the UI can mark them."""
    return {'runs': [
        run.summary() for run in chat_runs.active_runs(_user_key(user), agent_id)
    ]}


@agents_api.get("/runs/{session_id}/events", dependencies=[Depends(jwt_only)])
async def follow_chat_run(request: Request, session_id: str,
                          user=Depends(get_current_user)):
    """Replay a conversation's current turn from its start, then follow it live.

    Lets the browser come back to a conversation whose turn kept running
    after the user left it. 404 when nothing is running (or recently ended)
    for that conversation: the saved history is then complete.
    """
    run = chat_runs.get_run(_user_key(user), session_id)
    if run is None:
        raise HTTPException(status_code=404, detail="No run for this conversation")

    async def events():
        yield {'event': 'message', 'data': json.dumps({
            'type': 'run_attached', **run.summary(),
        })}
        last_tier: str | None = None
        async for item in run.follow():
            if await request.is_disconnected():
                return
            if item is chat_runs.IDLE:
                yield {'event': 'ping', 'data': ''}
                continue
            if isinstance(item, dict):
                tier = _extract_service_tier(item)
                if tier:
                    last_tier = tier
                if tier and not item.get('service_tier'):
                    item = {**item, 'service_tier': tier}
                elif item.get('type') in ('turn_complete', 'reply_saved') and last_tier and not item.get('service_tier'):
                    item = {**item, 'service_tier': last_tier}
            yield {'event': 'message', 'data': json.dumps(item)}

    return EventSourceResponse(events())


# Add other endpoints to handle user input and trigger SSE events
@agents_api.post('/chat', dependencies=[Depends(jwt_only)])
async def chat_endpoint(request: Request, user=Depends(get_current_user)):
    async with _chat_request_parts(request) as (data, upload_files):
        try:
            execution_mode = parse_execution_mode(data.get('execution_mode'))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        has_task_incompatible_input = bool(
            upload_files
            or data.get('attachments')
            or data.get('upload_ids')
            or data.get('document_ids')
            or data.get('edit_source_artifact_id') is not None
            or data.get('edit_source_image_index') is not None
        )
        target = data.get('runs_on')
        if target is not None and (not isinstance(target, str) or len(target) > 64):
            raise HTTPException(status_code=400, detail='Invalid device selection')
        if target and data.get('incognito') and not data.get('session_id'):
            raise HTTPException(status_code=400, detail='Incognito chats run on the device where they are opened.')
        if execution_mode is ExecutionMode.TASK and has_task_incompatible_input:
            raise HTTPException(
                status_code=400,
                detail='Task execution mode does not support attachments or document capabilities',
            )

        agent = await _resolve_agent(data.get('agent_id'), request, user)
        if agent is None:
            raise HTTPException(status_code=404, detail='Agent not found')
        stream_id = data.get('stream_id')
        if stream_id is not None and (
            not isinstance(stream_id, str)
            or not stream_id.strip()
            or len(stream_id) > 128
        ):
            raise HTTPException(status_code=400, detail='Invalid stream_id')
        manager = get_sse_manager(
            _user_key(user), agent.id, agent, stream_id=stream_id, create=False
        )
        if manager is None:
            raise HTTPException(
                status_code=409,
                detail='Connect to the event stream before sending a message',
            )
        requested_session = data.get('session_id')
        if isinstance(requested_session, str) and requested_session:
            running = chat_runs.get_run(_user_key(user), requested_session)
            if running is not None and running.running:
                # Steering: a plain text message goes into the running turn,
                # read after its current tool round. Anything else still waits.
                expected = data.get('expected_run_id')
                steerable = (
                    (running.steerable or running.remote_device)
                    and execution_mode is ExecutionMode.CHAT
                    and not has_task_incompatible_input
                    and (not expected or expected == running.run_id)
                )
                if steerable:
                    from cognitrix.devices import inbox
                    from cognitrix.devices.calls import CallError

                    try:
                        queued = await inbox.edit(running, text=str(data.get('message') or ''))
                    except CallError as exc:
                        status = {'inbox_full': 429, 'invalid': 400}.get(exc.code, 409)
                        raise HTTPException(status_code=status, detail=exc.message) from None
                    except chat_runs.InboxFull as exc:
                        raise HTTPException(status_code=429, detail=str(exc)) from None
                    except ValueError as exc:
                        raise HTTPException(status_code=400, detail=str(exc)) from None
                    if queued is not None:
                        return {
                            'status': 'queued',
                            'message': queued,
                            'run_id': running.run_id,
                        }
                raise HTTPException(
                    status_code=409,
                    detail='This conversation is still working on its last message',
                )
        if not manager.begin_turn():
            raise HTTPException(
                status_code=409,
                detail='A turn is already running for this browser stream',
            )

        chat_model = None
        if 'model' in data and data.get('model') is None and data.get('session_id'):
            # The chat box is on the agent's own model: the chat goes back to it
            # (after the agent itself switched it, say).
            chat_model = {}
        elif data.get('model'):
            # {provider, model} picked in the chat window for this message.
            picked = data.get('model')
            if not isinstance(picked, dict):
                manager.finish_turn()
                raise HTTPException(status_code=400, detail='model must be {provider, model}')
            from ...providers.base import build_turn_llm, check_pick
            try:
                if await _runs_elsewhere(data.get('session_id')):
                    # The device that runs this chat checks the pick with its
                    # own keys and CLIs (devices/turns.py): this one may lack them.
                    check_pick(picked.get('provider'), picked.get('model'))
                else:
                    build_turn_llm(agent.llm, picked.get('provider'), picked.get('model'))
            except ValueError as exc:
                manager.finish_turn()
                raise HTTPException(status_code=400, detail=str(exc)) from None
            chat_model = {'provider': str(picked['provider']).strip().lower(), 'model': str(picked['model']).strip()}

        folders = None
        if data.get('folders') is not None and not data.get('session_id'):
            from cognitrix.common.folders import FolderError, folders_to_dicts, normalize_folders
            try:
                folders = folders_to_dicts(normalize_folders(data.get('folders') or []))
            except FolderError as exc:
                manager.finish_turn()
                raise HTTPException(status_code=400, detail=str(exc)) from None

        # Folders picked on the device a new chat runs on: checked there (devices/folders.py).
        device_folders = None
        if data.get('device_folders') is not None and not data.get('session_id') and data.get('runs_on'):
            from cognitrix.devices.calls import CallError
            from cognitrix.devices.folders import clean_list
            try:
                device_folders = clean_list(data.get('device_folders'))
            except CallError as exc:
                manager.finish_turn()
                raise HTTPException(status_code=400, detail=exc.message) from None

        staged: StagedAttachmentSet | None = None
        try:
            if upload_files:
                staged = await stage_upload_files(
                    upload_files,
                    user_key=_user_key(user),
                    stream_id=stream_id or 'default',
                )
            elif data.get('upload_ids'):
                staged = await stage_chunked_uploads(
                    data['upload_ids'],
                    user_key=_user_key(user),
                    owner_key=agent_access.owner_key(user),
                    stream_id=stream_id or 'default',
                )
            elif data.get('attachments'):
                staged = await stage_legacy_data_urls(
                    data['attachments'],
                    user_key=_user_key(user),
                    stream_id=stream_id or 'default',
                )
            service_tier = normalize_service_tier(data.get('service_tier'))
            action_pacing = normalize_action_pacing(data.get('action_pacing'))
            from cognitrix.app_control.active_view import sanitize_active_view

            active_view = sanitize_active_view(data.get('active_view'))
            await manager.action_queue.put({
                'type': 'chat_message',
                'content': data.get('message', ''),
                'session_id': data.get('session_id'),
                'staged_attachments': staged,
                'edit_source_artifact_id': data.get('edit_source_artifact_id'),
                'edit_source_image_index': data.get('edit_source_image_index'),
                'document_ids': data.get('document_ids') or (),
                'bypass_permissions': bool(data.get('bypass_permissions')),
                # True: the person turned Swarm on; 'default': on by a project's default.
                **({'swarm': True if data.get('swarm') is True else 'default'} if data.get('swarm') else {}),
                'reasoning_effort': normalize_reasoning_effort(data.get('reasoning_effort')),
                **({'fast_mode': data['fast_mode']} if isinstance(data.get('fast_mode'), bool) else {}),
                **({'service_tier': service_tier} if service_tier else {}),
                **({'action_pacing': action_pacing} if action_pacing else {}),
                **({'chat_model': chat_model} if chat_model is not None else {}),
                'execution_mode': execution_mode.value,
                'timezone': _request_timezone(),
                **({'active_view': active_view} if active_view is not None else {}),
                **({'folders': folders} if folders is not None else {}),
                **({'device_folders': device_folders} if device_folders is not None else {}),
                **({'incognito': True} if data.get('incognito') and not data.get('session_id') else {}),
                **({'run_in_sandbox': bool(data.get('run_in_sandbox'))}
                   if data.get('run_in_sandbox') is not None and not data.get('session_id') else {}),
                # A PC picked for a new chat, or null: the person picked the usual computer,
                # which wins over a project's computer (one choice in the computer chip).
                **({'computer': str(data['computer'])[:64] if data.get('computer') else None}
                   if 'computer' in data and not data.get('session_id') else {}),
                **({'project_id': str(data.get('project_id'))[:64]}
                   if data.get('project_id') and not data.get('session_id') else {}),
                **({'project_team': data['project_team']}
                   if isinstance(data.get('project_team'), bool) else {}),
                # Runs on: a device id of the person's group, or '' for this one.
                **({'runs_on': target} if 'runs_on' in data else {}),
            })
        except BaseException:
            try:
                manager.finish_turn()
            finally:
                if staged is not None:
                    await cleanup_staged_attachments(staged)
            raise
    return {'status': 'Message sent'}


@agents_api.delete("/runs/{session_id}/inbox/{message_id}", dependencies=[Depends(jwt_only)])
async def withdraw_chat_message(session_id: str, message_id: str, user=Depends(get_current_user)):
    """Take back a message sent while the turn was running, if it hasn't
    been read yet. 409 once the agent has it."""
    run = chat_runs.get_run(_user_key(user), session_id)
    from cognitrix.devices import inbox
    from cognitrix.devices.calls import CallError

    try:
        message = await inbox.edit(run, withdraw=message_id) if run is not None else None
    except CallError as exc:
        raise HTTPException(status_code=409, detail=exc.message) from None
    if message is None:
        raise HTTPException(status_code=409, detail='The agent has already read this message')
    return {'status': 'withdrawn', 'message': message}


class InboxOrderRequest(BaseModel):
    order: list[str]


@agents_api.patch("/runs/{session_id}/inbox/order", dependencies=[Depends(jwt_only)])
async def reorder_chat_messages(session_id: str, body: InboxOrderRequest, user=Depends(get_current_user)):
    """Reorder messages waiting in the active turn's inbox. 409 when no turn is running."""
    if len(body.order) > chat_runs.MAX_INBOX * 2:
        raise HTTPException(status_code=400, detail='Too many message ids')
    run = chat_runs.get_run(_user_key(user), session_id)
    from cognitrix.devices import inbox
    from cognitrix.devices.calls import CallError

    try:
        messages = await inbox.edit(run, reorder=body.order) if run is not None and run.running else None
    except CallError as exc:
        status = 400 if exc.code == 'invalid' else 409
        raise HTTPException(status_code=status, detail=exc.message) from None
    if messages is None:
        raise HTTPException(status_code=409, detail='No active run for this conversation')
    return {'status': 'reordered', 'messages': messages}


@agents_api.post("/stop", dependencies=[Depends(jwt_only)])
async def stop_endpoint(request: Request, user=Depends(get_current_user)):
    """Cancel the pending or active turn for this exact browser stream."""
    data = await request.json()
    session_id = data.get("session_id")
    if isinstance(session_id, str) and session_id:
        # A conversation's turn may be running on a stream this page no
        # longer holds (the user left and came back): stop it by session.
        if chat_runs.stop_run(_user_key(user), session_id):
            return {"status": "stopping"}
    agent = await _resolve_agent(data.get("agent_id"), request, user)
    if agent is None:
        raise HTTPException(status_code=404, detail="Agent not found")
    stream_id = data.get("stream_id")
    if stream_id is not None and (
        not isinstance(stream_id, str) or not stream_id.strip() or len(stream_id) > 128
    ):
        raise HTTPException(status_code=400, detail="Invalid stream_id")
    manager = get_sse_manager(
        _user_key(user), agent.id, agent, stream_id=stream_id, create=False
    )
    if manager is None:
        raise HTTPException(
            status_code=409,
            detail="No turn is running for this browser stream",
        )
    if not manager.stop_current_turn():
        raise HTTPException(status_code=409, detail="No turn is running for this browser stream")
    return {"status": "stopping"}


@agents_api.post("/approval", dependencies=[Depends(jwt_only)])
async def approval_endpoint(request: Request, user=Depends(get_current_user), ctx: AuthContext = Depends(jwt_only)):
    """Resolve a pending browser approval for a risky tool call (Approve/Deny).

    Runs on its own request — never through the SSE action queue, which is busy
    draining the awaiting turn. Scoped to the requesting user so one user can't
    answer another's prompt.
    """
    data = await request.json()
    request_id = data.get("request_id")
    if not isinstance(request_id, str) or not request_id:
        raise HTTPException(status_code=400, detail="request_id is required")
    from cognitrix.safety.approval_alerts import needs_device
    from cognitrix.safety.approval_gate import resolve_web_approval
    user_key = _user_key(user)
    sid = str(getattr(ctx, 'sid', '') or '')
    if data.get("approved") and not sid and needs_device(request_id, user_key):
        # Only a yes from a signed-in device counts here; this sign-in doesn't say which one it is.
        raise HTTPException(status_code=409, detail="Sign out and in again on this device, then approve it, "
                                                    "or approve it in Settings, Computers.")
    ok = resolve_web_approval(
        request_id,
        approved=bool(data.get("approved")),
        user_key=user_key,
        remember=bool(data.get("remember")),
        remember_shell=bool(data.get("remember_shell")),
        remember_app=data.get("remember_app") if data.get("remember_app") in ("chat", "always") else None,
        always=bool(data.get("always")),
        grant=data.get("grant") if data.get("grant") in ("chat", "agent", "once") else None,
        sid=sid,
    )
    if not ok:
        # Asked by a turn another of the person's devices runs for this chat.
        ok = await _answer_remote(user_key, 'approval', request_id, {
            k: data.get(k) for k in ('approved', 'remember', 'remember_shell', 'remember_app', 'always', 'grant')})
    if not ok:
        raise HTTPException(status_code=404, detail="Approval request not found or already resolved.")
    return {"status": "resolved"}


async def _answer_remote(user_key: str, kind: str, request_id: str, args: dict) -> bool:
    from cognitrix.devices import turns
    from cognitrix.devices.calls import CallError

    prompt = turns.pending_remote(user_key, kind, request_id)
    if prompt and prompt.requires_runner(kind, args):
        raise HTTPException(status_code=409, detail=f'Open this chat on {prompt.answer_on_device} to answer.')
    try:
        return await turns.answer(user_key, kind, request_id, args)
    except CallError as exc:
        if exc.code == 'conflict':
            raise HTTPException(
                status_code=409,
                detail=exc.message or 'Auto-submit rejected because the question is still pending.',
            ) from None
        return False


@agents_api.get("/approval/rules", dependencies=[Depends(jwt_only)])
async def approval_rules(user=Depends(get_current_user)):
    """Commands the person chose "Always allow" for, per computer."""
    from cognitrix.safety import command_rules
    return {"rules": [command_rules.view(r) for r in await command_rules.rules_of(_user_key(user))]}


@agents_api.delete("/approval/rules/{rule_id}", dependencies=[Depends(jwt_only)])
async def delete_approval_rule(rule_id: str, user=Depends(get_current_user)):
    from cognitrix.safety import command_rules
    if not await command_rules.remove(_user_key(user), rule_id):
        raise HTTPException(status_code=404, detail="Rule not found")
    return {"deleted": True}


@agents_api.post("/approval/seen", dependencies=[Depends(jwt_only)])
async def approval_seen_endpoint(request: Request, user=Depends(get_current_user)):
    """The open chat page is showing this approval card to the person, so it
    isn't also sent to their phone or chat apps."""
    data = await request.json()
    request_id = data.get("request_id") if isinstance(data, dict) else None
    if not isinstance(request_id, str) or not request_id:
        raise HTTPException(status_code=400, detail="request_id is required")
    from cognitrix.safety.approval_alerts import mark_seen
    user_key = _user_key(user)
    if not mark_seen(request_id, user_key):
        from cognitrix.devices.turns import mark_approval_seen
        if not await mark_approval_seen(user_key, request_id):
            raise HTTPException(status_code=404, detail="Approval request not found or already resolved.")
    return {"status": "seen"}


@agents_api.post('/question', dependencies=[Depends(jwt_only)])
async def question_endpoint(request: Request, user=Depends(get_current_user)):
    """Resolve one pending interactive question for the authenticated owner."""
    data = await request.json()
    if not isinstance(data, dict):
        raise HTTPException(status_code=400, detail='Invalid question action')
    allowed = {'request_id', 'action', 'option_id', 'text', 'answers', 'auto_submitted'}
    if set(data) - allowed:
        raise HTTPException(status_code=400, detail='Invalid question action fields')

    request_id = data.get('request_id')
    if (
        not isinstance(request_id, str)
        or not request_id.strip()
        or len(request_id) > 128
    ):
        raise HTTPException(status_code=400, detail='request_id is required')
    try:
        action = QuestionAction(data.get('action'))
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail='Invalid question action') from None

    option_id = data.get('option_id')
    text = data.get('text')
    if option_id is not None and not isinstance(option_id, str):
        raise HTTPException(status_code=400, detail='Invalid option_id')
    if text is not None and not isinstance(text, str):
        raise HTTPException(status_code=400, detail='Invalid answer text')
    answers = data.get('answers')
    if answers is not None and (not isinstance(answers, list) or len(answers) > 4):
        raise HTTPException(status_code=400, detail='Invalid answers')
    auto_submitted = data.get('auto_submitted')
    if auto_submitted is not None and not isinstance(auto_submitted, bool):
        raise HTTPException(status_code=400, detail='Invalid auto_submitted')
    if action is QuestionAction.ANSWER:
        if sum(v is not None for v in (option_id, text, answers)) != 1:
            raise HTTPException(
                status_code=400,
                detail='Answer requires exactly one of option_id, text or answers',
            )
        if text is not None:
            stripped = text.strip()
            if not stripped or len(stripped) > 4000:
                raise HTTPException(
                    status_code=400,
                    detail='Answer text must be between 1 and 4000 characters',
                )
        if answers is not None:
            for item in answers:
                if not isinstance(item, dict):
                    raise HTTPException(status_code=400, detail='Invalid answers')
                if item.get('skipped') is True:
                    continue
                item_text = item.get('text')
                if item_text is not None:
                    if not isinstance(item_text, str):
                        raise HTTPException(status_code=400, detail='Invalid answer text')
                    stripped_item_text = item_text.strip()
                    if len(stripped_item_text) > 4000:
                        raise HTTPException(
                            status_code=400,
                            detail='Answer text must be at most 4000 characters',
                        )
                    raw_ids = item.get('option_ids')
                    has_options = isinstance(raw_ids, list) and len(raw_ids) > 0
                    if not stripped_item_text and not has_options:
                        raise HTTPException(
                            status_code=400,
                            detail='Answer text must not be blank',
                        )
    elif option_id is not None or text is not None or answers is not None or auto_submitted is not None:
        raise HTTPException(
            status_code=400,
            detail=f'{action.value} does not accept an answer',
        )

    user_key = _user_key(user)
    auto_submitted_flag = bool(auto_submitted)
    resolved = await resolve_question(
        request_id,
        user_key,
        action,
        option_id=option_id,
        text=text,
        answers=answers,
        auto_submitted=auto_submitted_flag,
    )
    if not resolved and not has_pending_question(request_id, user_key):
        remote_args: dict[str, Any] = {
            'action': action.value,
            'option_id': option_id,
            'text': text,
            'answers': answers,
        }
        if auto_submitted is not None:
            remote_args['auto_submitted'] = auto_submitted_flag
        resolved = await _answer_remote(user_key, 'question', request_id, remote_args)
    if not resolved:
        if (
            action is QuestionAction.ANSWER
            and auto_submitted_flag
            and has_pending_question(request_id, user_key)
        ):
            raise HTTPException(
                status_code=409,
                detail='Auto-submit rejected because the question is still pending.',
            )
        raise HTTPException(
            status_code=404,
            detail='Question request not found, invalid, or already resolved.',
        )
    return {'status': 'resolved'}


class GenerateRequest(BaseModel):
    message: str
    session_id: str | None = None
    stream: bool = False
    reasoning_effort: str | None = None
    fast_mode: bool | None = None
    service_tier: str | None = None
    action_pacing: str | None = None


def _raise_session_ownership_error(error: Exception) -> None:
    if isinstance(error, OwnershipNotFound):
        raise HTTPException(status_code=404, detail='Session not found') from None
    if isinstance(error, OwnershipConflict):
        raise HTTPException(status_code=409, detail=str(error)) from None
    raise error


async def _create_owned_agent_session(agent: Agent, ctx: AuthContext):
    user_id = principal_key(ctx.user)
    session = Session(agent_id=agent.id, user_id=user_id)
    session_id: str | None = None
    try:
        await _run_awaitable_joined(session.save())
        session_id = str(session.id)
        binding = await claim_new(session_id, user_id, str(agent.id))
    except BaseException as error:
        session_id = session_id or (
            str(session.id) if session.id is not None else None
        )
        if session_id is not None:
            async def compensate() -> None:
                # Remove the execution row before its fresh authorization
                # binding, so a partial cleanup always fails closed.
                await Session.delete_many({'id': session_id})
                await discard_fresh_claim(session_id, user_id, str(agent.id))

            await _run_awaitable_joined(compensate())
        if isinstance(error, (OwnershipNotFound, OwnershipConflict)):
            _raise_session_ownership_error(error)
        raise
    return binding, session


async def _resolve_generate_session(
    agent: Agent,
    session_id: str | None,
    ctx: AuthContext,
):
    if session_id:
        user_id = principal_key(ctx.user)
        try:
            # Authorization intentionally precedes Session.get: a foreign or
            # legacy unbound id must not become a Session-row oracle.
            binding = await require_active_owned(
                str(session_id), user_id, str(agent.id),
            )
        except (OwnershipNotFound, OwnershipConflict) as error:
            _raise_session_ownership_error(error)
        session = await Session.get(session_id)
        if session is None or str(session.agent_id or '') != binding.agent_id:
            raise HTTPException(status_code=404, detail='Session not found')
        return binding, session
    return await _create_owned_agent_session(agent, ctx)


@agents_invoke_api.post('/{agent_id}/generate')
async def generate(agent_id: str, body: GenerateRequest,
                   ctx: AuthContext = Depends(get_auth_context)):
    """Programmatic chat: one agent turn (tools run server-side), stateful via
    session_id. Blocking JSON by default; stream=true for SSE chunks."""
    agent = await _visible_agent_or_404(agent_id, ctx)
    if not ctx.agent_allowed(agent.id):
        raise HTTPException(status_code=403, detail="API key not allowed for this agent")
    if not body.message.strip():
        raise HTTPException(status_code=400, detail="message is required")

    binding, session = await _resolve_generate_session(agent, body.session_id, ctx)
    tool_context = replace(
        ctx.tool_execution_context(),
        user_id=binding.user_id,
        session_id=binding.session_id,
        agent_id=binding.agent_id,
    )

    effort = normalize_reasoning_effort(body.reasoning_effort) if body.reasoning_effort is not None else None
    fast_mode = body.fast_mode if isinstance(body.fast_mode, bool) else None
    service_tier = normalize_service_tier(body.service_tier) if body.service_tier is not None else None
    action_pacing = normalize_action_pacing(body.action_pacing) if body.action_pacing is not None else None

    if body.stream:
        return _stream_generate(
            session,
            agent,
            body.message,
            tool_context,
            reasoning_effort=effort,
            fast_mode=fast_mode,
            service_tier=service_tier,
            action_pacing=action_pacing,
        )

    captured = ''
    payload_error = ''
    served_tier: str | None = None
    history_start = len(getattr(session, 'chat', None) or [])

    async def capture(payload=None, *args, **kwargs):
        nonlocal captured, payload_error, served_tier
        tier = _extract_service_tier(payload)
        if tier:
            served_tier = tier
        if isinstance(payload, dict):
            if payload.get('error'):
                payload_error = str(payload.get('error') or '').strip()
            elif payload.get('type') == 'error' and payload.get('content'):
                payload_error = str(payload.get('content') or '').strip()
            elif payload.get('type') in ('thinking', 'thinking_time', 'reply_saved', 'run_steps', 'run_gist', 'run_preview', 'status'):
                return
            content = payload.get('content', '')
        else:
            content = str(payload) if payload else ''
        if content:
            captured += content

    try:
        with _turn_speed_context(
            reasoning_effort=effort,
            fast_mode=fast_mode,
            service_tier=service_tier,
            action_pacing=action_pacing,
        ):
            await asyncio.wait_for(
                session(body.message, agent, interface='web', stream=True, output=capture,
                        wsquery={}, tool_context=tool_context),
                timeout=CHAT_TIMEOUT,
            )
    except asyncio.TimeoutError:
        # The turn unwinds without persisting — save what we have so the
        # session survives (user message + any partial history).
        try:
            await session.save()
        except Exception:
            logger.exception("Could not save session %s after generate timeout", session.id)
        raise HTTPException(status_code=504, detail="Generation timed out")

    if not served_tier:
        served_tier = _session_service_tier(session, history_start)
    answer = captured.strip()
    from cognitrix.api.routes.openai_compat import detect_provider_failure

    failure = detect_provider_failure(
        session, answer, payload_error=payload_error, history_start=history_start,
    )
    if failure is not None:
        status_code, detail = failure
        raise HTTPException(status_code=status_code, detail=detail)
    response_body: dict[str, Any] = {'reply': answer, 'session_id': session.id}
    if served_tier:
        response_body['service_tier'] = served_tier
    return response_body


def _stream_generate(
    session: Session,
    agent: Agent,
    message: str,
    tool_context,
    *,
    reasoning_effort: str | None = None,
    fast_mode: bool | None = None,
    service_tier: str | None = None,
    action_pacing: str | None = None,
) -> EventSourceResponse:
    """SSE bridge: a producer task runs the turn pushing chunks into a bounded
    queue; the generator drains it. Session.__call__ has no end-of-stream
    signal — the sentinel goes in after the awaited turn returns."""
    from cognitrix.api.routes.openai_compat import detect_provider_failure

    queue: asyncio.Queue = asyncio.Queue(maxsize=512)
    error: dict = {}
    meta: dict[str, str] = {}
    history_start = len(getattr(session, 'chat', None) or [])

    async def push(payload=None, *args, **kwargs):
        tier = _extract_service_tier(payload)
        if tier:
            meta['service_tier'] = tier
        if isinstance(payload, dict):
            if payload.get('error'):
                error.setdefault('detail', str(payload.get('error') or '').strip()[:300])
                return
            if payload.get('type') == 'error' and payload.get('content'):
                error.setdefault('detail', str(payload.get('content') or '').strip()[:300])
                return
            if payload.get('type') in ('thinking', 'thinking_time', 'reply_saved', 'run_steps', 'run_gist', 'run_preview', 'status'):
                return
            content = payload.get('content', '')
        else:
            content = str(payload) if payload else ''
        if content:
            await queue.put(str(content))

    async def producer():
        try:
            with _turn_speed_context(
                reasoning_effort=reasoning_effort,
                fast_mode=fast_mode,
                service_tier=service_tier,
                action_pacing=action_pacing,
            ):
                await asyncio.wait_for(
                    session(message, agent, interface='web', stream=True, output=push,
                            wsquery={}, tool_context=tool_context),
                    timeout=CHAT_TIMEOUT,
                )
            if 'service_tier' not in meta:
                tier = _session_service_tier(session, history_start)
                if tier:
                    meta['service_tier'] = tier
            failure = detect_provider_failure(session, '', history_start=history_start)
            if failure is not None:
                error.setdefault('detail', failure[1])
        except asyncio.TimeoutError:
            error['detail'] = 'Generation timed out'
        except Exception:
            logger.exception("Streaming generate failed for agent %s", agent.id)
            error['detail'] = 'Generation failed'
        finally:
            await queue.put(None)  # sentinel: turn finished

    producer_task = asyncio.create_task(producer())

    async def event_stream():
        try:
            while True:
                chunk = await queue.get()
                if chunk is None:
                    break
                chunk_failure = detect_provider_failure(None, chunk)
                if chunk_failure is not None:
                    error.setdefault('detail', chunk_failure[1])
                    continue
                yield {'event': 'chunk', 'data': json.dumps({'content': chunk})}
            if error:
                yield {'event': 'error', 'data': json.dumps(error)}
            else:
                done_payload: dict[str, Any] = {'session_id': session.id}
                if meta.get('service_tier'):
                    done_payload['service_tier'] = meta['service_tier']
                yield {'event': 'done', 'data': json.dumps(done_payload)}
        finally:
            # Client disconnect (or timeout) — stop the turn and persist what
            # exists; a cancelled turn never reaches its own save.
            producer_task.cancel()
            try:
                await session.save()
            except Exception:
                logger.exception("Could not save session %s after stream end", session.id)

    return EventSourceResponse(event_stream())


def _when(value) -> str:
    """A stored timestamp as 'YYYY-MM-DD HH:MM:SS' (UTC), for sorting and cut-offs."""
    if value is None:
        return ''
    if hasattr(value, 'strftime'):
        return value.strftime('%Y-%m-%d %H:%M:%S')
    return str(value).replace('T', ' ')[:19]


@agents_api.get('/options', dependencies=[Depends(jwt_only)])
async def agent_options(_ctx: AuthContext = Depends(get_auth_context)):
    """App-wide settings the agent page shows next to each agent's own."""
    from cognitrix.common import coding_agents as ca
    from cognitrix.common import shell as sh
    from cognitrix.safety import action_reviewer
    from cognitrix.tasks.automation import default_max_runs_per_day

    token = action_reviewer.agent_settings.set(None)
    try:
        reviewer = action_reviewer.reviewer_config()
    finally:
        action_reviewer.agent_settings.reset(token)
    try:
        found = await asyncio.to_thread(ca.installed, sh.child_env().get('PATH'))
    except Exception:
        found = {}
    return {
        'reviewer': {k: reviewer[k] for k in ('mode', 'provider', 'model', 'max_allow')},
        'coding_clis': [
            {'key': cli.key, 'label': cli.label, 'command': cli.program, 'installed': cli.key in found}
            for cli in ca.CLIS.values()
        ],
        'default_max_runs_per_day': default_max_runs_per_day(),
    }


@agents_api.get('/{agent_id}/overview', dependencies=[Depends(jwt_only)])
async def agent_overview(agent_id: str, ctx: AuthContext = Depends(get_auth_context)):
    """Activity for the agent page: chats, task runs, approvals, teams."""
    from datetime import UTC, datetime, timedelta

    from cognitrix.agents.access import can_view
    from cognitrix.agents.access import is_admin as _is_admin
    from cognitrix.api.routes.sessions import _session_summary, _visible_remote_sessions, is_arena_chat
    from cognitrix.api.routes.tasks import _allow_synced_run_outcome, _run_visible, _synced_run_outcome
    from cognitrix.session_ownership import principal_key
    from cognitrix.tasks import approvals
    from cognitrix.tasks.base import Task
    from cognitrix.tasks.run import TaskRun, run_acl_allowed, run_utc_timestamp
    from cognitrix.teams.base import Team

    agent = await _visible_agent_or_404(agent_id, ctx)
    agent_id = str(agent.id)
    user_key = agent_access.owner_key(ctx.user)
    week_ago = (datetime.now(UTC) - timedelta(days=7)).strftime('%Y-%m-%d %H:%M:%S')

    chats: list[dict] = []
    try:
        sessions = await _visible_remote_sessions(list(await Session.find({'agent_id': agent_id})), ctx)
        chats = [_session_summary(s) for s in sessions
                 if not s.task_id and not getattr(s, 'group_chat', False) and not getattr(s, 'incognito', False)
                 and not is_arena_chat(s)]
    except Exception:
        logger.exception('Could not list chats for agent %s', agent_id)
    for chat in chats:
        chat['last_active'] = _when(chat.get('updated_at') or chat.get('datetime'))
    chats.sort(key=lambda c: c['last_active'], reverse=True)
    running = {run.session_id for run in chat_runs.active_runs(_user_key(ctx.user), agent_id)}

    tasks_out: list[dict] = []
    runs_week = failed_week = 0
    task_titles: dict[str, str] = {}
    try:
        tasks = [
            t for t in await Task.all() or []
            if not t.deleted_at and agent_id in (t.assigned_agents or []) and can_view(t, user_key)
        ]
    except Exception:
        logger.exception('Could not list tasks for agent %s', agent_id)
        tasks = []
    admin = await _is_admin(getattr(ctx, 'user', None))
    for task in tasks:
        task_titles[str(task.id)] = task.title
        # Same run visibility as the task's own run list: on a shared task,
        # people only see the runs they started.
        all_runs = list(await TaskRun.find({'task_id': task.id}) or [])
        runs = [
            r for r in all_runs
            if run_acl_allowed(r, ctx) and await _run_visible(task, r, ctx, admin=admin)
        ]
        stamped = sorted(
            ((run_utc_timestamp(r) or '', r) for r in runs),
            key=lambda pair: pair[0], reverse=True,
        )
        for when, run in stamped:
            if when and when >= week_ago:
                runs_week += 1
                if str(getattr(run.status, 'value', run.status)) == 'failed':
                    failed_week += 1
        last = stamped[0] if stamped else None
        last_run_at = last[0] if last else None
        last_run_status = str(getattr(last[1].status, 'value', last[1].status)) if last else None
        task_status = str(getattr(task.status, 'value', task.status) or 'pending')
        hidden_local = len(runs) < len(all_runs)
        allow_synced = await _allow_synced_run_outcome(
            task, ctx, hidden_local=hidden_local, admin=admin,
        )
        synced = _synced_run_outcome(
            task, last[1] if last else None, allow_synced=allow_synced,
        )
        if synced is not None:
            synced_status, synced_at = synced
            last_run_at = synced_at
            last_run_status = synced_status
            task_status = synced_status
        tasks_out.append({
            'id': task.id,
            'title': task.title,
            'status': task_status,
            'schedule_enabled': bool(task.schedule_enabled),
            'schedule_at': task.schedule_at,
            'schedule_interval': task.schedule_interval,
            'schedule_cron': task.schedule_cron,
            'next_run_at': task.next_run_at if task.schedule_enabled else None,
            'wake_at': task.wake_at if task.wake_pending else None,
            'wake_reason': task.wake_reason if task.wake_pending else None,
            'max_runs_per_day': task.max_runs_per_day,
            'last_run_at': last_run_at,
            'last_run_status': last_run_status,
        })

    pending: list[dict] = []
    try:
        for row in await approvals.TaskApproval.find({'user_id': principal_key(ctx.user)}) or []:
            if row.status != approvals.PENDING or str(row.task_id) not in task_titles:
                continue
            item = approvals.approval_payload(row)
            item['task_title'] = task_titles[str(row.task_id)]
            pending.append(item)
    except Exception:
        logger.exception('Could not list approvals for agent %s', agent_id)

    teams: list[dict] = []
    try:
        all_agents = {str(a.id): a.name for a in await agent_access.visible_agents(user_key)}
        for team in await Team.all() or []:
            members = [str(m) for m in (team.assigned_agents or [])]
            if agent_id not in members or not can_view(team, user_key):
                continue
            teams.append({
                'id': team.id,
                'name': team.name,
                'description': team.description,
                'leader_id': team.leader_id,
                'members': [{'id': m, 'name': all_agents.get(m, 'Unknown agent')} for m in members],
            })
    except Exception:
        logger.exception('Could not list teams for agent %s', agent_id)

    return {
        'stats': {
            'chats_week': sum(1 for c in chats if c['last_active'] >= week_ago),
            'running_chats': sum(1 for c in chats if c['id'] in running),
            'task_runs_week': runs_week,
            'failed_runs_week': failed_week,
            'pending_approvals': len(pending),
        },
        'recent_chats': [
            {'id': c['id'], 'title': c['title'], 'last_active': c['last_active'], 'running': c['id'] in running}
            for c in chats[:6]
        ],
        'tasks': tasks_out,
        'approvals': pending[:10],
        'teams': teams,
    }


@agents_api.get('/{agent_id}')
async def load_agent(agent_id: str, ctx: AuthContext = Depends(get_auth_context)):
    agent = await _visible_agent_or_404(agent_id, ctx)
    data = await _agent_view(agent, ctx)
    if isinstance(data, dict):
        from cognitrix.memory.saved import agent_saves_global

        # What "save to global memory" is when the agent page never set it.
        data['memory_saves_global'] = await agent_saves_global(agent)
    return data

class ShareEntry(BaseModel):
    user_id: str
    role: str


class SharingUpdate(BaseModel):
    people: list[ShareEntry] = []
    everyone: str | None = None
    """'use' or 'edit' to share with everyone on the server; None for nobody."""


MAX_SHARES = 200


async def _people() -> list:
    from cognitrix.models import User

    try:
        users = list(await User.all() or [])
    except Exception:
        users = []
    return [u for u in users if not getattr(u, 'disabled', None)]


def _person(user) -> dict:
    return {
        'id': agent_access.owner_key(user),
        'name': str(getattr(user, 'name', '') or '') or str(getattr(user, 'email', '') or ''),
        'email': str(getattr(user, 'email', '') or ''),
    }


async def _sharing_view(agent: Agent, ctx: AuthContext) -> dict:
    me = agent_access.owner_key(ctx.user)
    role = await agent_access.my_role(agent, ctx.user)
    people = {p['id']: p for p in (_person(u) for u in await _people())}
    owner = people.get(str(agent.owner_id or ''))
    out: dict = {
        'role': role,
        'owner': owner if agent.owner_id else None,
        'can_manage': role == 'owner' and bool(agent.owner_id),
    }
    if not out['can_manage']:
        return out
    given = agent_access.shares(agent)
    out['everyone'] = given.get(agent_access.EVERYONE)
    out['people'] = [
        {**people.get(key, {'id': key, 'name': 'Someone who left', 'email': ''}), 'role': value}
        for key, value in given.items() if key != agent_access.EVERYONE
    ]
    out['directory'] = sorted((p for key, p in people.items() if key != me), key=lambda p: p['name'].lower())
    return out


@agents_api.get('/{agent_id}/sharing', dependencies=[Depends(jwt_only)])
async def get_sharing(agent_id: str, ctx: AuthContext = Depends(get_auth_context)):
    """Who an agent is shared with (its owner), or my own role on it (anyone else)."""
    return await _sharing_view(await _visible_agent_or_404(agent_id, ctx), ctx)


@agents_api.put('/{agent_id}/sharing', dependencies=[Depends(jwt_only)])
async def set_sharing(agent_id: str, body: SharingUpdate, ctx: AuthContext = Depends(get_auth_context)):
    agent = await _visible_agent_or_404(agent_id, ctx)
    if not agent.owner_id:
        raise HTTPException(status_code=400, detail='This agent already belongs to everyone on the server')
    if not await agent_access.can_manage(agent, ctx.user):
        raise HTTPException(status_code=403, detail='Only its owner can share this agent')
    known = {agent_access.owner_key(u) for u in await _people()}
    shares: dict[str, str] = {}
    for entry in body.people[:MAX_SHARES]:
        key = str(entry.user_id or '').strip()
        if entry.role not in agent_access.SHARE_ROLES:
            raise HTTPException(status_code=400, detail="A role is 'use' or 'edit'")
        if key == str(agent.owner_id):
            continue
        if key not in known:
            raise HTTPException(status_code=400, detail='That person has no account on this server')
        shares[key] = entry.role
    if body.everyone is not None:
        if body.everyone not in agent_access.SHARE_ROLES:
            raise HTTPException(status_code=400, detail="A role is 'use' or 'edit'")
        shares[agent_access.EVERYONE] = body.everyone
    await Agent.update_one({'id': agent.id}, {'shared_with': shares})
    agent.shared_with = shares
    return await _sharing_view(agent, ctx)


@agents_api.delete('/{agent_id}')
async def delete_agent(agent_id: str, ctx: AuthContext = Depends(get_auth_context)):
    agent = await _visible_agent_or_404(agent_id, ctx)
    if not await agent_access.can_manage(agent, ctx.user):
        raise HTTPException(
            status_code=403,
            detail="Only its owner can delete this agent" if agent.owner_id
            else "Only an admin can delete a shared agent")

    # delete_many avoids the odbms sqlite `delete_one` bug (emits DELETE … LIMIT,
    # which SQLite rejects); an id filter still deletes exactly one row.
    # A standing assistant's check-ins end with the agent.
    from cognitrix.api.routes.tasks import TaskHomeRequired, soft_delete_task
    from cognitrix.tasks.repository import ActiveRunExists

    try:
        from cognitrix.tasks import standing

        home = await standing.home_task(agent)
        if home is not None:
            await soft_delete_task(home)
    except TaskHomeRequired as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ActiveRunExists as exc:
        raise HTTPException(status_code=409, detail="Stop the assistant's active task run first.") from exc
    except Exception:
        logger.exception('Could not remove the check-ins of agent %s', agent_id)
    # Its public link and visitors' chats go with it.
    from cognitrix.public_agents import service as public_links
    from cognitrix.public_agents.models import PublicAgentLink

    link = await public_links.link_for_agent(agent_id)
    if link is not None:
        await public_links.delete_link_chats(str(link.id))
        await PublicAgentLink.delete_many({'id': link.id})
    await Agent.delete_many({'id': agent_id})
    return {"message": "Agent deleted successfully"}

@agents_api.get('/{agent_id}/session')
async def load_session(
    agent_id: str,
    ctx: AuthContext = Depends(get_auth_context),
):
    agent = await _visible_agent_or_404(agent_id, ctx)
    if not ctx.agent_allowed(str(agent.id)):
        raise HTTPException(
            status_code=403,
            detail='API key not allowed for this agent',
        )

    user_id = principal_key(ctx.user)
    for session_id in await owned_session_ids(user_id, agent_id=str(agent.id)):
        try:
            binding = await require_active_owned(
                session_id, user_id, str(agent.id),
            )
        except (OwnershipNotFound, OwnershipConflict):
            continue
        session = await Session.get(session_id)
        if session is not None and str(session.agent_id or '') == binding.agent_id:
            return JSONResponse({'session_id': session.id})

    _binding, session = await _create_owned_agent_session(agent, ctx)
    return JSONResponse({'session_id': session.id})

