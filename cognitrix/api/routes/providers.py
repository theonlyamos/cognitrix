import asyncio
import logging
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from cognitrix.agents.access import is_admin
from cognitrix.app_settings import get as app_setting
from cognitrix.common.security import AuthContext, crud_scope, jwt_only, redact_secrets

from ...providers import LLM

providers_api = APIRouter(
    prefix='/providers',
    dependencies=[Depends(crud_scope)],
)

# Same list as the frontend's PROVIDERS and onboarding's SETUP_PROVIDERS, less
# 'chatgpt', which signs in instead of taking a key (the /chatgpt/plan routes).
# 'vertex' takes a service-account key file (JSON) where the others take a key.
KEY_PROVIDERS = ('openrouter', 'openai', 'anthropic', 'google', 'vertex', 'bedrock', 'groq', 'cerebras', 'ollama')
KEYLESS = frozenset({'ollama'})
TEST_TIMEOUT = 12


def _llm_to_dict(llm) -> dict:
    """Serialize LLM to dict (Pydantic v1/v2 compatible)."""
    return getattr(llm, 'model_dump', getattr(llm, 'dict', lambda: {}))()


def _known(provider: str) -> str:
    provider = provider.strip().lower()
    if provider not in KEY_PROVIDERS:
        raise HTTPException(status_code=404, detail='Unknown provider')
    return provider


def _forget_cached_llms() -> None:
    """Drop this process's resolved LLMs (and model lists) so new ones pick up the change."""
    from cognitrix.providers import live_models, vertex
    from cognitrix.providers.base import LLMManager

    LLMManager._llm_cache = {}
    live_models.forget()
    vertex.forget()


def _key_row(provider: str) -> dict[str, Any]:
    from cognitrix.providers.base import _DEFAULT_BASE_URLS, _env_key
    from cognitrix.providers.saved_keys import device_only_providers, get_saved_key

    saved = get_saved_key(provider)
    if provider in KEYLESS:
        source = 'local'
    elif saved:
        source = 'saved'
    else:
        source = 'none'
    row = {
        'id': provider,
        'source': source,
        'env_var': _env_key(provider, 'API_KEY'),
        'hint': f'…{saved[-4:]}' if source == 'saved' else None,
        'base_url': app_setting(_env_key(provider, 'BASE_URL')) or _DEFAULT_BASE_URLS.get(provider, ''),
        # Kept on this device: not shared with the person's other devices.
        'device_only': provider in device_only_providers(),
    }
    if provider == 'vertex':
        from cognitrix.providers import vertex

        # Which service account is saved (its address, never the file), and
        # where requests go.
        row['hint'] = (vertex.client_email(saved) or 'Key file saved') if source == 'saved' else None
        row['kind'] = 'service_account'
        row['project'] = vertex.project_id() if source == 'saved' else app_setting('VERTEX_PROJECT', '')
        row['location'] = vertex.location()
        try:
            row['base_url'] = vertex.current_base_url()
        except vertex.VertexError:
            row['base_url'] = ''
    return row


@providers_api.get('/keys')
async def list_provider_keys(ctx: AuthContext = Depends(jwt_only)) -> dict[str, Any]:
    """Which providers have a key, and where it comes from. Never the key itself."""
    from cognitrix.devices import provider_keys

    return {
        'providers': [_key_row(p) for p in KEY_PROVIDERS],
        'can_edit': await is_admin(ctx.user),
        # In a device group: keys are shared with the person's other devices
        # unless kept on this one.
        'shared': await provider_keys.sharing(),
    }


@providers_api.get('/chat-options')
async def chat_model_options(ctx: AuthContext = Depends(jwt_only)) -> dict[str, Any]:
    """Providers a chat can switch to: those the engine has a key or plan for,
    the coding agent CLIs installed here, and Ollama when OLLAMA_BASE_URL is
    set. Feeds the chat window's model picker."""
    from cognitrix.api.routes.onboarding import _provider_options
    from cognitrix.tools.utils import HostProcessMode, signed_in_host_process_mode

    deny_harnesses = signed_in_host_process_mode() == HostProcessMode.DENY
    options = await asyncio.to_thread(_provider_options)
    usable = []
    for o in options:
        if deny_harnesses and o.get('harness'):
            continue
        if o['has_key'] or o.get('installed') or (o['id'] == 'ollama' and app_setting('OLLAMA_BASE_URL')):
            row = {'id': o['id'], 'default_model': o['default_model']}
            if o.get('label'):
                row['label'] = o['label']
            usable.append(row)
    return {'providers': usable}


class KeyBody(BaseModel):
    api_key: str
    # Keep it on this device only (not shared with the person's other
    # devices): saved before the key, so it never goes out first.
    device_only: bool | None = None


@providers_api.put('/keys/{provider}')
async def save_provider_key(provider: str, body: KeyBody, ctx: AuthContext = Depends(jwt_only)) -> dict[str, Any]:
    from cognitrix.providers.saved_keys import set_saved_key

    provider = _known(provider)
    if not await is_admin(ctx.user):
        raise HTTPException(status_code=403, detail='Only an admin can change the engine\'s provider keys.')
    if provider in KEYLESS:
        raise HTTPException(status_code=400, detail=f'{provider} runs locally and needs no key.')
    if not body.api_key.strip():
        raise HTTPException(status_code=400, detail='Paste a key first.')
    if body.device_only is not None:
        from cognitrix.providers.saved_keys import set_device_only

        set_device_only(provider, body.device_only)
    try:
        set_saved_key(provider, body.api_key)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    _forget_cached_llms()
    await _share()
    return _key_row(provider)


@providers_api.delete('/keys/{provider}')
async def remove_provider_key(provider: str, ctx: AuthContext = Depends(jwt_only)) -> dict[str, Any]:
    from cognitrix.providers.saved_keys import set_saved_key

    provider = _known(provider)
    if not await is_admin(ctx.user):
        raise HTTPException(status_code=403, detail='Only an admin can change the engine\'s provider keys.')
    set_saved_key(provider, '')
    _forget_cached_llms()
    await _share()
    return _key_row(provider)


async def _share() -> None:
    """Pass a key change to the person's other devices (devices/provider_keys.py)."""
    from cognitrix.devices import provider_keys

    await provider_keys.changed_here()


class DeviceOnlyBody(BaseModel):
    device_only: bool


@providers_api.put('/keys/{provider}/device-only')
async def keep_provider_key_here(provider: str, body: DeviceOnlyBody,
                                 ctx: AuthContext = Depends(jwt_only)) -> dict[str, Any]:
    """Keep this provider's key on this device only, or share it again. May be
    set before a key is saved, or before the device joins a group."""
    from cognitrix.providers.saved_keys import set_device_only, set_shared_mark

    provider = _known(provider)
    if not await is_admin(ctx.user):
        raise HTTPException(status_code=403, detail='Only an admin can change the engine\'s provider keys.')
    set_device_only(provider, body.device_only)
    if not body.device_only:
        # Shared again: the key here counts as changed here, so it goes to
        # the others rather than being replaced by theirs.
        set_shared_mark(provider, None)
        await _share()
        _forget_cached_llms()
    return _key_row(provider)


def _probe(provider: str) -> dict[str, Any]:
    """List the provider's models with the key the engine would use."""
    from openai import OpenAI

    from cognitrix.providers.base import _resolve_runtime_config

    try:
        config = _resolve_runtime_config(provider)
    except ValueError as exc:
        return {'ok': False, 'message': str(exc)}
    if provider == 'vertex':
        return _probe_vertex(config['model'])
    headers = {'x-api-key': config['api_key'], 'anthropic-version': '2023-06-01'} if provider == 'anthropic' else None
    client = OpenAI(api_key=config['api_key'], base_url=config['base_url'], timeout=TEST_TIMEOUT, max_retries=0,
                    default_headers=headers)
    try:
        models = client.models.list()
        count = len(list(getattr(models, 'data', []) or []))
    except Exception as exc:  # noqa: BLE001 - any failure is reported to the user
        status = getattr(exc, 'status_code', None)
        if provider == 'bedrock' and status not in (401, 403):
            return _probe_bedrock(client, config['model'])
        if status in (401, 403):
            return {'ok': False, 'message': 'The provider rejected this key.'}
        if provider in KEYLESS:
            return {'ok': False, 'message': f"Couldn't reach Ollama at {config['base_url']}. Is it running?"}
        return {'ok': False, 'message': f"Couldn't reach {provider}: {type(exc).__name__}."}
    return {'ok': True, 'message': f'Works. {count} models available.' if count else 'Works.'}


def _probe_bedrock(client: Any, model: str) -> dict[str, Any]:
    """Bedrock's OpenAI-compatible endpoint may not list models: send the
    smallest request instead. Any answer other than 401/403 means AWS took
    the key (a 400 only says the request itself wasn't liked)."""
    try:
        client.chat.completions.create(
            model=model, messages=[{'role': 'user', 'content': 'Say OK.'}],
            max_completion_tokens=1024, reasoning_effort='low',
        )
    except Exception as exc:  # noqa: BLE001 - any failure is reported to the user
        status = getattr(exc, 'status_code', None)
        if status in (401, 403):
            return {'ok': False, 'message': 'Amazon Bedrock rejected this key, or the key has no access to '
                    f'{model} in this region.'}
        if status == 400:
            return {'ok': True, 'message': 'Key accepted.'}
        if status == 404:
            return {'ok': False, 'message': f'Amazon Bedrock has no {model} in this region. '
                    'Check the Amazon Bedrock address in Settings.'}
        if status == 429:
            return {'ok': True, 'message': 'Key accepted, but Bedrock is rate limiting it right now.'}
        return {'ok': False, 'message': f"Couldn't reach Amazon Bedrock: {type(exc).__name__}."}
    return {'ok': True, 'message': f'Works. {model} answered.'}


async def _async_probe_bedrock(client: Any, model: str) -> dict[str, Any]:
    """Async Bedrock probe: send the smallest request when /models is unavailable."""
    try:
        await client.chat.completions.create(
            model=model, messages=[{'role': 'user', 'content': 'Say OK.'}],
            max_completion_tokens=1024, reasoning_effort='low',
        )
    except Exception as exc:  # noqa: BLE001 - any failure is reported to the user
        status = getattr(exc, 'status_code', None)
        if status in (401, 403):
            return {'ok': False, 'message': 'Amazon Bedrock rejected this key, or the key has no access to '
                    f'{model} in this region.'}
        if status == 400:
            return {'ok': True, 'message': 'Key accepted.'}
        if status == 404:
            return {'ok': False, 'message': f'Amazon Bedrock has no {model} in this region. '
                    'Check the Amazon Bedrock address in Settings.'}
        if status == 429:
            return {'ok': True, 'message': 'Key accepted, but Bedrock is rate limiting it right now.'}
        return {'ok': False, 'message': f"Couldn't reach Amazon Bedrock: {type(exc).__name__}."}
    return {'ok': True, 'message': f'Works. {model} answered.'}


async def _async_probe_vertex(model: str) -> dict[str, Any]:
    """Async Vertex probe: get an access token and ask the default model for one word."""
    import openai

    from cognitrix.providers import vertex

    try:
        client = vertex.VertexClient()
        params = vertex.apply_param_rules({
            'model': model,
            'messages': [{'role': 'user', 'content': 'Say OK.'}],
            'max_tokens': 256,
            'reasoning_effort': 'minimal',
            'timeout': TEST_TIMEOUT,
        })
        await client.chat.completions.create(**params)
    except vertex.VertexError as exc:
        return {'ok': False, 'message': str(exc)}
    except openai.APIStatusError as exc:
        status = exc.status_code
        if status in (401, 403):
            return {'ok': False, 'message': 'Google Vertex AI refused this service account. Check that it has '
                    'the Vertex AI User role and that the Vertex AI API is on for the project.'}
        if status == 404:
            return {'ok': False, 'message': f'Google Vertex AI has no {model} in this project and location. '
                    'Check the Vertex AI project and location in Settings.'}
        if status == 429:
            return {'ok': True, 'message': 'Key file accepted, but Vertex AI is rate limiting it right now.'}
        if status == 400:
            return {'ok': True, 'message': 'Key file accepted.'}
        return {'ok': False, 'message': f"Couldn't reach Google Vertex AI ({status})."}
    except Exception as exc:  # noqa: BLE001 - any failure is reported to the user
        return {'ok': False, 'message': f"Couldn't reach Google Vertex AI: {type(exc).__name__}."}
    return {'ok': True, 'message': f'Works. {model} answered.'}


def _probe_vertex(model: str) -> dict[str, Any]:
    """Sync wrapper kept for existing callers/tests."""
    return asyncio.run(_async_probe_vertex(model))


async def _async_probe(provider: str) -> dict[str, Any]:
    """Async probe using AsyncOpenAI (never blocks the event loop)."""
    from cognitrix.providers.base import AsyncOpenAI, _resolve_runtime_config

    try:
        config = _resolve_runtime_config(provider)
    except ValueError as exc:
        return {'ok': False, 'message': str(exc)}
    if provider == 'vertex':
        return await _async_probe_vertex(config['model'])
    headers = {'x-api-key': config['api_key'], 'anthropic-version': '2023-06-01'} if provider == 'anthropic' else None
    client = AsyncOpenAI(
        api_key=config['api_key'],
        base_url=config['base_url'],
        timeout=TEST_TIMEOUT,
        max_retries=0,
        default_headers=headers,
    )
    try:
        try:
            models = await client.models.list()
            count = len(list(getattr(models, 'data', []) or []))
        except Exception as exc:  # noqa: BLE001 - any failure is reported to the user
            status = getattr(exc, 'status_code', None)
            if provider == 'bedrock' and status not in (401, 403):
                return await _async_probe_bedrock(client, config['model'])
            if status in (401, 403):
                return {'ok': False, 'message': 'The provider rejected this key.'}
            if provider in KEYLESS:
                return {'ok': False, 'message': f"Couldn't reach Ollama at {config['base_url']}. Is it running?"}
            return {'ok': False, 'message': f"Couldn't reach {provider}: {type(exc).__name__}."}
        return {'ok': True, 'message': f'Works. {count} models available.' if count else 'Works.'}
    finally:
        closer = getattr(client, 'close', None)
        if callable(closer):
            try:
                await closer()
            except Exception:
                pass


@providers_api.post('/keys/{provider}/test')
async def test_provider_key(provider: str, _ctx: AuthContext = Depends(jwt_only)) -> dict[str, Any]:
    provider = _known(provider)
    return await _async_probe(provider)


_MODELS_TTL = 600
# The ChatGPT plan's list (the other providers' lists live in providers/live_models.py).
# 'chatgpt' -> (monotonic time, models, wall time, the plan it was listed for)
_models_cache: dict[str, tuple[float, list[str], float, str]] = {}


def _list_models(provider: str, refresh: bool = False, llm: Any = None) -> dict[str, Any]:
    from cognitrix.providers import live_models

    found, live = live_models.get(provider, refresh=refresh, llm=llm)
    return found.public(live=live, reason='' if live else f"Couldn't update the {_label(provider)} list")


def _label(provider: str) -> str:
    from cognitrix.providers import harness

    item = harness.get_harness(provider)
    return item.label if item else {'openai': 'OpenAI', 'openrouter': 'OpenRouter', 'anthropic': 'Anthropic',
                                    'google': 'Google', 'vertex': 'Google Vertex AI',
                                    'bedrock': 'Amazon Bedrock', 'groq': 'Groq',
                                    'cerebras': 'Cerebras', 'ollama': 'Ollama'}.get(provider, provider)


async def _agent_llm(agent_id: str, ctx: AuthContext, provider: str) -> Any:
    """The agent's own LLM when it's on ``provider``: a chat on it keeps the
    agent's key and address (base.build_turn_llm). Only an agent the person
    may see; the key stays here."""
    from types import SimpleNamespace

    from cognitrix.agents import Agent
    from cognitrix.agents.access import can_view, owner_key

    agent = await Agent.find_one({'id': agent_id})
    if agent is None or not can_view(agent, owner_key(ctx.user)):
        return None
    llm = getattr(agent, 'llm', None)
    if isinstance(llm, dict):
        llm = SimpleNamespace(**{k: llm.get(k) for k in ('provider', 'base_url', 'api_key')})
    if llm is None or str(getattr(llm, 'provider', '') or '').lower() != provider:
        return None
    return llm


@providers_api.get('/{provider}/models')
async def provider_models(provider: str, refresh: bool = False, agent_id: str = '',
                          _ctx: AuthContext = Depends(jwt_only)) -> dict[str, Any]:
    """Models the provider lists for the key a chat would use, for the pickers.

    ``models`` is newest first with retiring models left out; ``retired`` maps
    retired or retiring models to their stop date ('' when unknown), so the
    pickers hide them from their built-in lists too; ``complete`` says
    ``models`` is everything the key can use. ``agent_id``: list with that
    agent's own key and address when it is on this provider. ``live`` False
    with ``fetched_at`` is the last good list; with no models and a reason,
    the picker shows its built-in list.
    """
    provider = provider.strip().lower()
    if provider == 'chatgpt':
        return await _plan_models(refresh)
    from cognitrix.providers import harness

    if harness.is_harness(provider):
        from cognitrix.tools.utils import HostProcessMode, signed_in_host_process_mode

        # A shared server never runs its own CLIs for signed-in people (as
        # chats and usage), so their lists, cached or not, aren't theirs.
        if signed_in_host_process_mode() == HostProcessMode.DENY:
            return {'models': [], 'live': False, 'reason': f'{_label(provider)} runs on your own computer'}
    else:
        provider = _known(provider)
    llm = await _agent_llm(agent_id, _ctx, provider) if agent_id and _ctx is not None else None
    try:
        return await asyncio.to_thread(_list_models, provider, refresh, llm)
    except Exception:  # noqa: BLE001 - the picker falls back to its own list
        # Keep error details (which can include keys or URLs) in the log only.
        logging.getLogger(__name__).info('Listing %s models failed', provider, exc_info=True)
        return {'models': [], 'live': False, 'reason': f"Couldn't list {_label(provider)} models"}


# --- ChatGPT plan (Sign in with ChatGPT) ---------------------------------------
# A ChatGPT Plus/Pro plan in place of an API key; see providers/chatgpt_plan.py.

def _plan_error(exc: Exception) -> HTTPException:
    return HTTPException(status_code=400, detail=str(exc))


async def _plan_admin(ctx: AuthContext) -> None:
    if not await is_admin(ctx.user):
        raise HTTPException(status_code=403, detail='Only an admin can connect a ChatGPT plan to this engine.')


async def _plan_models(refresh: bool) -> dict[str, Any]:
    import time
    from datetime import UTC, datetime

    from cognitrix.providers import chatgpt_plan

    plan = await asyncio.to_thread(chatgpt_plan.session_key)
    cached = _models_cache.get('chatgpt')
    # Only the connected plan's own list, never one from before a sign-out,
    # an expired session or another account.
    if cached and cached[3] != plan:
        _models_cache.pop('chatgpt', None)
        cached = None
    if cached and not refresh and time.monotonic() - cached[0] < _MODELS_TTL:
        return {'models': cached[1], 'live': True}
    try:
        models = [m['slug'] for m in await chatgpt_plan.list_models()]
    except Exception:  # noqa: BLE001 - the picker falls back to its own list
        logging.getLogger(__name__).info('Listing ChatGPT plan models failed', exc_info=True)
        out: dict[str, Any] = {'models': [], 'live': False, 'reason': "Couldn't list your ChatGPT plan's models"}
        if cached and plan:
            # The same plan, just not reachable now: its last list, dated.
            out['models'] = cached[1]
            out['fetched_at'] = datetime.fromtimestamp(cached[2], UTC).isoformat()
        return out
    if await asyncio.to_thread(chatgpt_plan.session_key) == plan:
        _models_cache['chatgpt'] = (time.monotonic(), models, time.time(), plan)
    return {'models': models, 'live': True}


@providers_api.get('/chatgpt/plan')
async def chatgpt_plan_status(ctx: AuthContext = Depends(jwt_only)) -> dict[str, Any]:
    from cognitrix.agents.access import owner_key
    from cognitrix.providers import chatgpt_plan

    info = await asyncio.to_thread(chatgpt_plan.status)
    owner = info.pop('owner_id', None)
    info['yours'] = bool(owner) and owner == owner_key(ctx.user)
    info['can_edit'] = await is_admin(ctx.user)
    return info


class PlanSignIn(BaseModel):
    new_account: bool = False


@providers_api.post('/chatgpt/plan/sign-in')
async def chatgpt_plan_sign_in(body: PlanSignIn, ctx: AuthContext = Depends(jwt_only)) -> dict[str, Any]:
    from cognitrix.agents.access import owner_key
    from cognitrix.providers import chatgpt_plan

    await _plan_admin(ctx)
    try:
        return await chatgpt_plan.start_sign_in(owner_key(ctx.user), new_account=body.new_account)
    except chatgpt_plan.ChatGPTPlanError as exc:
        raise _plan_error(exc) from exc


@providers_api.get('/chatgpt/plan/flows/{flow_id}')
async def chatgpt_plan_flow(flow_id: str, ctx: AuthContext = Depends(jwt_only)) -> dict[str, Any]:
    from cognitrix.agents.access import owner_key
    from cognitrix.providers import chatgpt_plan

    found = chatgpt_plan.flow_status(flow_id, owner_key(ctx.user))
    if found is None:
        raise HTTPException(status_code=404, detail='That sign-in has ended. Start again.')
    return found


class PastedAddress(BaseModel):
    url: str


@providers_api.post('/chatgpt/plan/flows/{flow_id}/address')
async def chatgpt_plan_pasted(flow_id: str, body: PastedAddress, ctx: AuthContext = Depends(jwt_only)) -> dict[str, Any]:
    """Finish a sign-in from the address the browser ended up on.

    Used when the engine runs on another computer, so the browser's
    127.0.0.1 page can't reach it.
    """
    from cognitrix.agents.access import owner_key
    from cognitrix.providers import chatgpt_plan

    try:
        found = await chatgpt_plan.finish_from_pasted_url(flow_id, owner_key(ctx.user), body.url)
    except chatgpt_plan.ChatGPTPlanError as exc:
        raise _plan_error(exc) from exc
    if found is None:
        raise HTTPException(status_code=404, detail='That sign-in has ended. Start again.')
    return found


@providers_api.delete('/chatgpt/plan')
async def chatgpt_plan_sign_out(ctx: AuthContext = Depends(jwt_only)) -> dict[str, Any]:
    from cognitrix.providers import chatgpt_plan

    await _plan_admin(ctx)
    warning = None
    try:
        await chatgpt_plan.sign_out()
    except chatgpt_plan.ChatGPTPlanError as exc:
        warning = str(exc)
    _models_cache.pop('chatgpt', None)
    return {'ok': True, 'warning': warning}


@providers_api.post('/chatgpt/plan/test')
async def chatgpt_plan_test(_ctx: AuthContext = Depends(jwt_only)) -> dict[str, Any]:
    from cognitrix.providers import chatgpt_plan

    try:
        models = await chatgpt_plan.list_models()
    except chatgpt_plan.ChatGPTPlanError as exc:
        return {'ok': False, 'message': str(exc)}
    except Exception as exc:  # noqa: BLE001 - reported to the person
        return {'ok': False, 'message': f"Couldn't reach ChatGPT: {type(exc).__name__}."}
    count = len(models)
    return {'ok': True, 'message': f'Works. {count} models on your plan.' if count else 'Works.'}


@providers_api.get('/{provider_name}')
async def load_provider(provider_name: str):
    provider = LLM.load_llm(provider_name)
    response: dict = _llm_to_dict(provider) if provider else {}
    # Never return the provider api_key to the client.
    return JSONResponse(redact_secrets(response))
