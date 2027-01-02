"""OpenAI-compatible shim so existing OpenAI SDKs can call a cognitrix agent as
a model. Mounted at the app root (/v1) — point a client at base_url=<host>/v1
with api_key=ctx_… .

Only the two endpoints real clients need: /v1/models and
/v1/chat/completions. Chat scope + agent allowlist apply exactly as on the
native generate endpoint.
"""

import asyncio
import json
import logging
import re
import time
import uuid

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from cognitrix.agents import Agent
from cognitrix.agents import access as agent_access
from cognitrix.app_settings import get as app_setting
from cognitrix.channels.formatting import UiBlockTracker, UiStreamMarkdownFilter
from cognitrix.common.security import AuthContext, get_auth_context, require
from cognitrix.providers.base import usage_sink
from cognitrix.sessions.base import Session
from cognitrix.sessions.runs import NON_ANSWER_STREAM_TYPES
from cognitrix.ui_stream.prompt import lower_ui_blocks_to_markdown

logger = logging.getLogger('cognitrix.log')

CHAT_TIMEOUT = float(app_setting('COGNITRIX_API_CHAT_TIMEOUT', '300'))

# Own router at the app root — NOT under /api/v1. Registered before the SPA
# catch-all in api/main.py so /v1/* isn't served index.html.
openai_api = APIRouter(prefix='/v1', dependencies=[Depends(require('chat'))])


class ChatMessage(BaseModel):
    role: str
    content: str | None = None


class ChatCompletionRequest(BaseModel):
    model: str
    messages: list[ChatMessage]
    stream: bool = False


async def _resolve_agent(model: str, ctx: AuthContext) -> Agent:
    agents = await agent_access.visible_agents(agent_access.owner_key(ctx.user))
    match = next((a for a in agents if a.name.lower() == model.lower() or a.id == model), None)
    if match is None:
        raise HTTPException(status_code=404, detail=f"Model '{model}' not found")
    if not ctx.agent_allowed(match.id):
        raise HTTPException(status_code=403, detail="API key not allowed for this model")
    return match


def _seed_session(agent: Agent, messages: list[ChatMessage]) -> Session:
    """Build an ephemeral (never saved) session whose history holds ALL the
    incoming messages — the final user turn included. Session prompts are built
    exclusively from session.chat, so seeding is the only way the model sees
    the request under save_history=False (save_history=True would persist junk
    sessions). The agent's own system prompt is always prepended by the context
    manager; incoming system messages are folded in as user-visible context."""
    session = Session(agent_id=agent.id)
    for m in messages:
        content = m.content or ''
        if not content:
            continue
        role = m.role.lower()
        if role == 'assistant':
            session.chat.append({'role': 'assistant', 'type': 'text', 'content': content})
        elif role == 'system':
            session.chat.append({'role': 'User', 'type': 'text', 'content': f'[system]\n{content}'})
        else:  # user / tool / anything else → a user turn
            session.chat.append({'role': 'User', 'type': 'text', 'content': content})
    return session


@openai_api.get('/models')
async def list_models(ctx: AuthContext = Depends(get_auth_context)):
    agents = await agent_access.visible_agents(agent_access.owner_key(ctx.user))
    data = [
        {'id': a.name, 'object': 'model', 'created': 0, 'owned_by': 'cognitrix'}
        for a in agents if ctx.agent_allowed(a.id)
    ]
    return {'object': 'list', 'data': data}


_HARNESS_FAILURE_RE = re.compile(
    r'^(?:Claude Code|Codex|GitHub Copilot CLI|OpenCode|Antigravity CLI|The coding agent)\s+'
    r'(?:failed:|is out of usage|is out of credit|is not installed|runs (?:on this computer|only in)|'
    r'can still run commands|sent no reply|is no longer supported)',
    re.I,
)
_UNAVAILABLE_FAILURE_RE = re.compile(
    r'not installed|out of usage|out of credit|in cooldown|runs on this computer|'
    r'runs only in|service unavailable|overloaded|rate limit|quota|spending cap|'
    r'no longer supported|\b503\b|\b429\b|\b529\b',
    re.I,
)
_GENERIC_FAILURE_PREFIXES = (
    'Streaming error:',
    '[No answer:',
    'Error: the turn failed',
    'Response error:',
)


def detect_provider_failure(
    session: object,
    answer: str,
    *,
    payload_error: str = '',
    history_start: int | None = None,
) -> tuple[int, str] | None:
    """Detect structured harness/provider failures from ``session`` or ``answer``.

    Returns ``(http_status, detail)`` where ``http_status`` is ``503`` for
    unavailable/quota/cooldown/uninstalled/denied-host conditions and ``502``
    for upstream provider/CLI execution errors, or ``None`` when the turn
    succeeded.
    """
    raw_error = str(payload_error or '').strip()
    if not raw_error:
        raw_error = str(getattr(session, 'last_turn_error', None) or '').strip()
    if not raw_error:
        chat = getattr(session, 'chat', None)
        if isinstance(chat, list):
            if history_start is not None:
                recent = chat[max(0, history_start):]
            else:
                recent = chat[-3:]
            for entry in reversed(recent):
                if not isinstance(entry, dict):
                    continue
                if entry.get('turn_error'):
                    raw_error = str(entry.get('content') or 'Provider error during generation').strip()
                    break
                role = str(entry.get('role') or '').strip().lower()
                if history_start is None and role == 'user':
                    break

    text = str(answer or '').strip()
    if not raw_error and text:
        if 'Streaming error:' in text:
            raw_error = text
        elif text.startswith(_GENERIC_FAILURE_PREFIXES) or _HARNESS_FAILURE_RE.match(text):
            raw_error = text
        elif re.search(r'\bis out of (?:usage|credit)\b.*\bcooldown\b', text, re.I):
            raw_error = text

    if not raw_error:
        return None

    status_code = 503 if _UNAVAILABLE_FAILURE_RE.search(raw_error) else 502
    detail = raw_error[:300] or 'Provider error during generation'
    return status_code, detail


_UI_STREAM_EVENT_TYPES = frozenset({'ui_block_patch', 'ui_block_fallback', 'ui_hydrate'})


@openai_api.post('/chat/completions')
async def chat_completions(body: ChatCompletionRequest, ctx: AuthContext = Depends(get_auth_context)):
    if not body.messages:
        raise HTTPException(status_code=400, detail="messages is required")
    agent = await _resolve_agent(body.model, ctx)
    session = _seed_session(agent, body.messages)
    # The seeded session is never saved, so it has no id of its own.
    completion_id = f"chatcmpl-{uuid.uuid4().hex}"
    created = int(time.time())

    if body.stream:
        return _stream_completion(
            session, agent, completion_id, created, body.model, ctx.tool_execution_context()
        )

    captured = ''
    payload_error = ''
    history_start = len(getattr(session, 'chat', None) or [])
    usage: dict = {'prompt_tokens': 0, 'completion_tokens': 0}
    sink_token = usage_sink.set(usage)
    ui_tracker = UiBlockTracker()

    async def capture(payload=None, *args, **kwargs):
        nonlocal captured, payload_error
        if isinstance(payload, dict):
            ui_tracker.record_event(payload)
            if payload.get('error'):
                payload_error = str(payload.get('error') or '').strip()
            elif payload.get('type') == 'error' and payload.get('content'):
                payload_error = str(payload.get('content') or '').strip()
            elif payload.get('type') in NON_ANSWER_STREAM_TYPES or payload.get('type') in _UI_STREAM_EVENT_TYPES:
                return
            content = payload.get('content', '')
        else:
            content = str(payload) if payload else ''
        if content:
            captured += content

    try:
        # Inert message: save_history=False means it never enters the prompt;
        # the seeded session.chat is the actual input.
        await asyncio.wait_for(
            session('', agent, interface='compat', stream=True, output=capture, wsquery={},
                    save_history=False, tool_context=ctx.tool_execution_context()),
            timeout=CHAT_TIMEOUT,
        )
    except TimeoutError:
        raise HTTPException(status_code=504, detail="Generation timed out")
    finally:
        usage_sink.reset(sink_token)

    answer = captured.strip()
    failure = detect_provider_failure(
        session, answer, payload_error=payload_error, history_start=history_start,
    )
    if failure is not None:
        status_code, detail = failure
        raise HTTPException(status_code=status_code, detail=detail)

    blocks = ui_tracker.take(session=session, history_start=history_start)
    answer = lower_ui_blocks_to_markdown(answer, ui_blocks=blocks or None)

    return {
        'id': completion_id,
        'object': 'chat.completion',
        'created': created,
        'model': body.model,
        'choices': [{
            'index': 0,
            'message': {'role': 'assistant', 'content': answer},
            'finish_reason': 'stop',
        }],
        'usage': {**usage, 'total_tokens': usage['prompt_tokens'] + usage['completion_tokens']},
    }


def _stream_completion(session: Session, agent: Agent, completion_id: str,
                       created: int, model: str, tool_context) -> StreamingResponse:
    queue: asyncio.Queue = asyncio.Queue(maxsize=512)
    error: dict[str, object] = {}
    history_start = len(getattr(session, 'chat', None) or [])
    ui_filter = UiStreamMarkdownFilter()

    def _record_error(status_code: int, detail: str) -> None:
        error.setdefault('status', status_code)
        error.setdefault('detail', (detail or 'Provider error during generation')[:300])

    async def push(payload=None, *args, **kwargs):
        if isinstance(payload, dict):
            ui_filter.record_event(payload)
            if payload.get('error'):
                msg = str(payload.get('error') or '').strip()
                failure = detect_provider_failure(None, '', payload_error=msg)
                _record_error(*(failure or (502, msg)))
                return
            if payload.get('type') == 'error':
                msg = str(payload.get('content') or 'Provider error during generation').strip()
                failure = detect_provider_failure(None, '', payload_error=msg)
                _record_error(*(failure or (502, msg)))
                return
            if payload.get('type') in NON_ANSWER_STREAM_TYPES or payload.get('type') in _UI_STREAM_EVENT_TYPES:
                return
            content = payload.get('content', '')
        else:
            content = str(payload) if payload else ''
        if content:
            await queue.put(str(content))

    async def producer():
        try:
            await asyncio.wait_for(
                session('', agent, interface='compat', stream=True, output=push, wsquery={},
                        save_history=False, tool_context=tool_context),
                timeout=CHAT_TIMEOUT,
            )
            failure = detect_provider_failure(session, '', history_start=history_start)
            if failure is not None:
                _record_error(*failure)
        except TimeoutError:
            _record_error(504, 'Generation timed out')
        except Exception:
            logger.exception("OpenAI-shim stream failed for agent %s", agent.id)
            _record_error(502, 'Provider error during generation')
        finally:
            await queue.put(None)

    def _chunk(delta: dict, finish_reason=None) -> str:
        payload = {
            'id': completion_id,
            'object': 'chat.completion.chunk',
            'created': created,
            'model': model,
            'choices': [{'index': 0, 'delta': delta, 'finish_reason': finish_reason}],
        }
        return f"data: {json.dumps(payload)}\n\n"

    def _error_event(status_code: int, detail: str) -> str:
        err_type = 'service_unavailable' if status_code == 503 else (
            'timeout_error' if status_code == 504 else 'server_error'
        )
        payload = {
            'error': {
                'message': detail,
                'type': err_type,
                'code': str(status_code),
            },
        }
        return f"data: {json.dumps(payload)}\n\n"

    async def event_stream():
        producer_task = asyncio.create_task(producer())
        try:
            yield _chunk({'role': 'assistant'})
            while True:
                chunk = await queue.get()
                if chunk is None:
                    break
                chunk_failure = detect_provider_failure(None, chunk)
                if chunk_failure is not None:
                    _record_error(*chunk_failure)
                    continue
                safe_chunk = ui_filter.feed(chunk)
                if safe_chunk:
                    yield _chunk({'content': safe_chunk})
            if error:
                yield _error_event(int(error['status']), str(error['detail']))
                return
            tail = ui_filter.flush()
            if tail:
                yield _chunk({'content': tail})
            yield _chunk({}, finish_reason='stop')
            yield "data: [DONE]\n\n"
        finally:
            producer_task.cancel()

    return StreamingResponse(event_stream(), media_type='text/event-stream')
