"""First-run setup: give each new user their own default assistant.

After a user signs in for the first time the app asks
``GET /onboarding``. When ``needs_setup`` is true it shows a setup dialog
where the user names the assistant and picks a provider and model, then
calls ``POST /onboarding/assistant``. ``POST /onboarding/skip`` closes the
dialog for good, creating the assistant with the suggested settings when the
user has no agent at all to chat with.

The assistant is an ordinary agent owned by the user, so it can be renamed,
re-pointed at another model or deleted from the Agents page later.
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from cognitrix.agents import Agent, starter_team
from cognitrix.agents import access as agent_access
from cognitrix.agents.templates import DEFAULT_ASSISTANT_DESCRIPTION, default_assistant_prompt
from cognitrix.app_settings import get as app_setting
from cognitrix.common.security import AuthContext, get_auth_context, jwt_only, redact_secrets
from cognitrix.models import User

from ...providers.base import (
    _DEFAULT_BASE_URLS,
    LLM,
    ProviderKeyDestinationError,
    normalize_reasoning_effort,
)

logger = logging.getLogger('cognitrix.log')

onboarding_api = APIRouter(prefix='/onboarding', dependencies=[Depends(jwt_only)])

DEFAULT_ASSISTANT_NAME = 'Assistant'
MAX_NAME_LENGTH = 60

# Providers offered in the setup dialog, in the order we suggest them when
# more than one has a key. Keep in step with PROVIDERS in
# frontend/src/lib/providers.ts.
SETUP_PROVIDERS = ('anthropic', 'openai', 'chatgpt', 'google', 'vertex', 'openrouter', 'bedrock', 'groq', 'cerebras', 'ollama')
# Providers that run on a signed-in plan (Settings › Models and keys) instead of a key.
PLAN_PROVIDERS = frozenset({'chatgpt'})
# Providers that run without an API key.
KEYLESS_PROVIDERS = frozenset({'ollama'})
# Providers whose credential is only added under Settings › Models and keys
# (Vertex AI's service-account key file), never pasted into the setup dialog.
SETTINGS_KEY_PROVIDERS = frozenset({'vertex'})


class TeamChoice(BaseModel):
    """One specialist's engine, as GET /onboarding/team-plan proposes it."""
    key: str = Field(max_length=40)
    provider: str = Field(max_length=80)
    model: str = Field(max_length=200)
    # On a coding agent CLI: read_only, ask, edit or full. Empty: the
    # specialist's default (starter_team.default_harness_mode).
    harness_mode: str | None = Field(default=None, max_length=20)


class AssistantSetup(BaseModel):
    name: str = DEFAULT_ASSISTANT_NAME
    provider: str
    model: str
    api_key: str | None = None
    reasoning_effort: str | None = None
    # For a coding agent CLI: read_only, ask, edit (default) or full.
    harness_mode: str | None = None
    # Also create the specialists the assistant hands work to
    # (cognitrix/agents/starter_team.py).
    starter_team: bool = True
    # Make it the main assistant and let it check in on a starter brief
    # (cognitrix/assistant/setup.py): a morning brief and quiet check-ins.
    proactive: bool = True
    # Per-specialist engines (GET /onboarding/team-plan). A choice that can't
    # run (CLI not installed, ChatGPT not theirs, no key) falls back to the
    # assistant's model.
    team: list[TeamChoice] | None = Field(default=None, max_length=20)


def _has_server_key(provider: str) -> bool:
    from cognitrix.config import settings

    if provider in PLAN_PROVIDERS:
        from cognitrix.providers import chatgpt_plan

        return bool(chatgpt_plan.status().get('signed_in'))

    from cognitrix.providers.saved_keys import get_saved_key

    if get_saved_key(provider):
        return True
    try:
        return bool(settings.get_api_key(provider))
    except Exception:
        return False


def _default_model(provider: str) -> str:
    from cognitrix.config import settings

    return settings.get_default_model(provider)


def _provider_options() -> list[dict[str, Any]]:
    options = []
    for provider in SETUP_PROVIDERS:
        needs_key = provider not in KEYLESS_PROVIDERS
        options.append({
            'id': provider,
            'needs_key': needs_key,
            'has_key': needs_key and _has_server_key(provider),
            'default_model': _default_model(provider),
            # Connected by signing in, not by pasting a key.
            'sign_in': provider in PLAN_PROVIDERS,
            # Its key file is added in Settings, not in the setup dialog.
            'settings_key': provider in SETTINGS_KEY_PROVIDERS,
        })
    options.extend(_harness_options())
    return options


def _harness_options() -> list[dict[str, Any]]:
    """The coding agent CLIs (Claude Code, Codex, Copilot CLI, ...), which run
    on this computer signed in with the person's own plan."""
    from cognitrix.providers import acp_registry, harness, side
    from cognitrix.tools.utils import host_clis_allowed

    allowed = host_clis_allowed()
    found = harness.installed()

    def _is_ready(key: str) -> bool:
        if not allowed or key not in found:
            return False
        try:
            eligible, _ = side._harness_signed_in_state(key)
            return eligible
        except Exception:
            return True

    options = []
    for key, spec in harness.HARNESSES.items():
        is_ready = _is_ready(key)
        options.append({
            'id': key,
            'needs_key': False,
            'has_key': is_ready,
            'ready': is_ready,
            'default_model': spec.models[0] if spec.models else '',
            'sign_in': False,
            'harness': True,
            'installed': key in found,
        })
    for custom in acp_registry.list_custom_harnesses():
        if not custom.enabled:
            continue
        is_ready = _is_ready(custom.provider_key)
        options.append({
            'id': custom.provider_key,
            'label': custom.label,
            'needs_key': False,
            'has_key': is_ready,
            'ready': is_ready,
            'default_model': custom.models[0] if custom.models else '',
            'sign_in': False,
            'harness': True,
            'installed': custom.provider_key in found,
        })
    return options


def _suggested_provider(options: list[dict[str, Any]]) -> str:
    from cognitrix.config import settings

    with_key = [o['id'] for o in options if o.get('has_key') and not o.get('harness')]
    preferred = str(getattr(settings, 'ai_provider', '') or '').lower()
    if preferred in with_key:
        return preferred
    if with_key:
        return with_key[0]
    ready_clis = [o['id'] for o in options if o.get('harness') and (o.get('ready') or o.get('has_key'))]
    if preferred in ready_clis:
        return preferred
    if ready_clis:
        return ready_clis[0]
    return preferred if preferred in SETUP_PROVIDERS else SETUP_PROVIDERS[0]


async def _owned_agents(user_key: str) -> list[Agent]:
    agents = await Agent.find({'owner_id': user_key}) or []
    return [a for a in agents if not getattr(a, 'is_sub_agent', False)]


async def _needs_setup(user: User) -> bool:
    if getattr(user, 'onboarded_at', None):
        return False
    # Someone who already made agents before this existed doesn't need a
    # setup dialog.
    return not await _owned_agents(agent_access.owner_key(user))


async def _mark_onboarded(user: User) -> None:
    now = int(time.time())
    await User.update_one({'id': user.id}, {'onboarded_at': now})
    try:
        user.onboarded_at = now
    except Exception:
        pass


def _clean_name(raw: str | None) -> str:
    name = ' '.join(str(raw or '').split())
    if not name:
        return DEFAULT_ASSISTANT_NAME
    if len(name) > MAX_NAME_LENGTH:
        raise HTTPException(status_code=400, detail=f'Keep the name under {MAX_NAME_LENGTH} characters.')
    return name


def _build_llm(setup: AssistantSetup) -> LLM:
    from cognitrix.providers import harness

    provider = setup.provider.strip().lower()
    if provider not in SETUP_PROVIDERS and not harness.is_harness(provider):
        raise HTTPException(status_code=400, detail=f"Unknown provider '{setup.provider}'.")
    model = setup.model.strip()
    if not model:
        raise HTTPException(status_code=400, detail='Choose a model.')
    if harness.is_harness(provider):
        spec = harness.get_harness(provider)
        assert spec is not None
        why = harness.cannot_run_here(provider)
        if why:
            detail = (
                f'{spec.label} is not installed on this computer. Install it with: {spec.install_hint}.'
                if not harness.find_program(provider)
                else why
            )
            raise HTTPException(status_code=400, detail=detail)
        try:
            llm = LLM(
                provider=provider, model=model,
                harness_mode=harness.normalize_mode(setup.harness_mode),
                **({'reasoning_effort': normalize_reasoning_effort(setup.reasoning_effort)}
                   if setup.reasoning_effort else {}),
            )
        except (ProviderKeyDestinationError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        llm.provider = provider
        return llm

    llm_data: dict[str, Any] = {
        'provider': provider,
        'model': model,
        'base_url': app_setting(f'{provider.upper()}_BASE_URL') or _DEFAULT_BASE_URLS.get(provider, ''),
    }
    api_key = (setup.api_key or '').strip()
    if provider in PLAN_PROVIDERS:
        if not _has_server_key(provider):
            raise HTTPException(
                status_code=400,
                detail='Connect your ChatGPT account first (Continue with ChatGPT), or pick another provider.',
            )
    elif provider in SETTINGS_KEY_PROVIDERS:
        # The service-account key file lives in Settings only: an agent never
        # carries it (or a token) itself.
        if not _has_server_key(provider):
            raise HTTPException(
                status_code=400,
                detail='Add the Google Vertex AI service-account key file under Settings, Models and keys first, '
                       'or pick another provider.',
            )
    elif api_key:
        llm_data['api_key'] = api_key
    elif provider not in KEYLESS_PROVIDERS and not _has_server_key(provider):
        raise HTTPException(
            status_code=400,
            detail=f'No API key for {provider}. Paste one, or pick a provider that has a key.',
        )
    try:
        if setup.reasoning_effort:
            llm_data['reasoning_effort'] = normalize_reasoning_effort(setup.reasoning_effort)
        llm = LLM(**llm_data)
    except (ProviderKeyDestinationError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    llm.provider = provider
    return llm


def _team_llms(setup: AssistantSetup, owner: str) -> tuple[dict[str, LLM], list[dict[str, str]]]:
    """The specialists' own engines from ``setup.team``, checked as
    ``_build_llm`` checks the assistant's, and the specialists that fell
    back. One that can't run here (a CLI that isn't installed or can't run
    on this server, a ChatGPT account that isn't theirs, no key) is left
    out, so it gets the assistant's model; it is listed with the reason.
    A specialist on a CLI gets the mode chosen for it, else its default
    (read_only for review and research, edit for the others)."""
    from cognitrix.agents import starter_team
    from cognitrix.providers import harness
    from cognitrix.usage.harness_limits import _chatgpt_is_theirs

    names = {s.key: s.name for s in starter_team.SPECIALISTS}
    # A key pasted for the assistant also runs its provider's specialists.
    own_provider = setup.provider.strip().lower()
    out: dict[str, LLM] = {}
    fell_back: list[dict[str, str]] = []
    for choice in setup.team or []:
        key = choice.key.strip().lower()
        provider = choice.provider.strip().lower()
        if key not in names:
            logger.info('Setup: no starter specialist called %r; ignored', key)
            continue
        why = harness.cannot_run_here(provider) if harness.is_harness(provider) else ''
        if not why and provider in PLAN_PROVIDERS and not _chatgpt_is_theirs(owner):
            why = 'the ChatGPT account is not theirs'
        if not why:
            try:
                out[key] = _build_llm(AssistantSetup(
                    provider=provider, model=choice.model,
                    api_key=setup.api_key if provider == own_provider else None,
                    harness_mode=(choice.harness_mode or starter_team.default_harness_mode(key))
                    if harness.is_harness(provider) else None))
                continue
            except HTTPException as exc:
                why = str(exc.detail)
        logger.info("Setup: %s can't run on %s (%s); it uses the assistant's model", key, provider, why)
        fell_back.append({'key': key, 'name': names[key], 'provider': provider, 'model': choice.model.strip(),
                          'reason': why})
    return out, fell_back


# --- the setup wizard's engines (agents/engines.py) ------------------------------

ENGINE_REFRESH_TIMEOUT = 12
"""Seconds GET /onboarding/engines waits for the CLIs' limit readings;
slower ones finish in the background for the next look."""
_background: set[asyncio.Future] = set()


async def _wait(job: asyncio.Future, timeout: float, *, keep: bool) -> Any:
    """``job``'s result, or None after ``timeout`` seconds or an error. With
    ``keep`` a slow job runs on (a CLI probe killed halfway leaves nothing)."""
    done, _ = await asyncio.wait({job}, timeout=timeout)
    if not done:
        if keep:
            _background.add(job)
            job.add_done_callback(_background.discard)
        else:
            job.cancel()
        return None
    try:
        return job.result()
    except Exception:  # noqa: BLE001 - a reading we couldn't get is shown as unknown
        logger.info('Setup: an engine check failed', exc_info=True)
        return None


def _limit_reason(state: dict[str, Any]) -> str:
    from cognitrix.usage import harness_limits

    back = harness_limits.iso(state['back_at'])
    return (harness_limits.DENIED if state['denied']
            else f'Its limit is used up until {back}' if back else 'Its limit is used up')


async def _engines(user: User, refresh: bool = False, *, probe: bool = True) -> tuple[list[dict[str, Any]], bool]:
    """Every coding agent CLI and the ChatGPT account as engines, and whether
    this is a shared server (where the CLIs don't run for signed-in people).
    ``probe`` False reads only what is already known (the saved limit
    readings): no CLI is asked and the ChatGPT models aren't listed."""
    from cognitrix.agents import engines as eng
    from cognitrix.providers import chatgpt_plan, harness
    from cognitrix.tools.utils import HostProcessMode, signed_in_host_process_mode
    from cognitrix.usage import harness_limits

    server_mode = signed_in_host_process_mode() == HostProcessMode.DENY
    owner = agent_access.owner_key(user)
    # The first scan reads every CLI that has no recent reading (a fresh
    # install has none), so an unsigned-in or used-up CLI isn't suggested;
    # ``refresh`` reads them all again.
    reading = None if server_mode or not probe else asyncio.ensure_future(harness_limits.refresh(force=refresh))
    plan = await asyncio.to_thread(chatgpt_plan.status)
    theirs = bool(plan.get('signed_in')) and harness_limits._chatgpt_is_theirs(owner)
    listing = None
    if theirs and probe:
        from cognitrix.api.routes.providers import _plan_models

        listing = asyncio.ensure_future(_plan_models(refresh))
    if reading is not None:
        await _wait(reading, ENGINE_REFRESH_TIMEOUT, keep=True)
    models = ((await _wait(listing, 5, keep=False)) or {}).get('models') if listing is not None else None

    readings = {c['key']: c for c in harness_limits.snapshot(local=not server_mode)['clis']}
    found = {} if server_mode else harness.installed()
    out = []
    for key, spec in harness.all_harnesses().items():
        blocked = None
        held: dict[str, str] = {}
        if server_mode:
            blocked = f'{spec.label} runs only in the desktop app, not on this server'
        elif key in found:
            # A used-up limit of one model (Opus's week) blocks only that
            # model; the CLI is blocked when none of its models can run.
            # Not ``models``: that is the ChatGPT account's list, used below.
            cli_models = list(spec.models) or ['']
            for m in cli_models:
                state = harness_limits.blocking(key, m)
                if state['blocked']:
                    held[m] = _limit_reason(state)
            if len(held) == len(cli_models):
                blocked, held = held[cli_models[0]], {}
        out.append(eng.cli_engine(key, spec.label, spec.models, installed=key in found,
                                  reading=readings.get(key), reports_limits=key in harness_limits.PROBED,
                                  blocked=blocked, blocked_models=held))
    kind = chatgpt_plan.plan_type() if theirs else ''
    default = _default_model('chatgpt')
    out.append(eng.chatgpt_engine(
        signed_in=bool(plan.get('signed_in')), theirs=theirs,
        plan=harness_limits.CODEX_PLANS.get(kind, kind.replace('_', ' ').title()) if kind else '',
        default_model=default, models=list(models or []) or None))
    eng.recommend(out)
    return out, server_mode


async def _create_assistant(user: User, name: str, llm: LLM) -> Agent:
    agent = Agent(
        name=name,
        llm=llm,
        system_prompt=default_assistant_prompt(getattr(user, 'name', None)),
        description=DEFAULT_ASSISTANT_DESCRIPTION,
        # Every tool in the app, kept current as the app gains tools
        # (agents/all_tools.py), plus home on the desktop app below.
        all_tools=True,
        owner_id=agent_access.owner_key(user),
        memory={'save_global': True},
        # Run Code and tools on demand are on by default (tools/code_mode.py):
        # with every tool, the model gets only the core ones up front and
        # looks up the rest when a job needs them.
    )
    from cognitrix.agents.all_tools import home_folders

    home = home_folders()
    if home:
        agent.folders = home
        agent.code_on_my_computer = True
    await agent.save()
    logger.info('Created default assistant %s for user %s', agent.id, agent.owner_id)
    return agent


@onboarding_api.get('')
async def onboarding_status(ctx: AuthContext = Depends(get_auth_context)) -> dict[str, Any]:
    options = _provider_options()
    provider = _suggested_provider(options)
    model = next((o['default_model'] for o in options if o['id'] == provider), '')
    missing = {s.key for s in await starter_team.missing_specialists(agent_access.owner_key(ctx.user))}
    return {
        'needs_setup': await _needs_setup(ctx.user),
        'has_agents': bool(await agent_access.visible_agents(agent_access.owner_key(ctx.user))),
        'suggested': {'name': DEFAULT_ASSISTANT_NAME, 'provider': provider, 'model': model},
        'providers': options,
        # The specialists on offer, and which of them this person lacks.
        'starter_team': [{**item, 'missing': item['key'] in missing} for item in starter_team.catalog()],
    }


@onboarding_api.get('/engines')
async def onboarding_engines(refresh: int = Query(0, ge=0, le=1),
                             ctx: AuthContext = Depends(get_auth_context)) -> dict[str, Any]:
    """The coding agent CLIs and the ChatGPT account this person could run
    their team on, how much of each one's week is left, and the one to
    suggest. CLIs without a recent reading are read first; ``refresh=1``
    reads them all again (either waits at most ENGINE_REFRESH_TIMEOUT seconds)."""
    engines, server_mode = await _engines(ctx.user, bool(refresh))
    recommended = next((e['id'] for e in engines if e['recommended']), None)
    return {'engines': engines, 'recommended': recommended, 'server_mode': server_mode}


@onboarding_api.get('/team-plan')
async def onboarding_team_plan(provider: str = Query('', max_length=80), model: str = Query('', max_length=200),
                               ctx: AuthContext = Depends(get_auth_context)) -> dict[str, Any]:
    """Which engine and model each starter specialist would get, for an
    Assistant on ``provider``/``model`` (default: the suggested engine)."""
    from cognitrix.agents import engines as eng

    # The wizard scanned a moment ago: build from the saved readings, without
    # asking every CLI (and the ChatGPT model list) again.
    engines, _server = await _engines(ctx.user, probe=False)
    provider = provider.strip().lower() or next((e['id'] for e in engines if e['recommended']), '') \
        or _suggested_provider(_provider_options())
    if not model.strip():
        row = next((e for e in engines if e['id'] == provider), None)
        model = row['default_model'] if row else _default_model(provider)
    return eng.team_plan(engines, provider, model.strip())


@onboarding_api.post('/assistant')
async def create_default_assistant(
    setup: AssistantSetup, ctx: AuthContext = Depends(get_auth_context)
) -> dict[str, Any]:
    if getattr(ctx.user, 'onboarded_at', None):
        raise HTTPException(
            status_code=409,
            detail='Setup is already done. Make more agents from the Agents page.',
        )
    name = _clean_name(setup.name)
    llm = _build_llm(setup)
    agent = await _create_assistant(ctx.user, name, llm)
    proactive = False
    if setup.proactive:
        try:
            from cognitrix.api.routes.tasks import _run_authority, _run_identity
            from cognitrix.assistant.setup import enable_defaults

            requested_by, _actor = _run_identity(ctx)
            authority_kind, authority_id = _run_authority(ctx)
            proactive = await enable_defaults(agent, agent_access.owner_key(ctx.user), requested_by=requested_by,
                                              authority_kind=authority_kind, authority_id=authority_id)
        except Exception:
            logger.exception('Could not turn on check-ins for assistant %s', agent.id)
    # The assistant made here is the person's main assistant from the start,
    # with check-ins on or not, and a new setup starts on Eager.
    try:
        from cognitrix.assistant import proactivity
        from cognitrix.assistant.setup import mark_main

        owner = agent_access.owner_key(ctx.user)
        if not proactive:
            await mark_main(agent, owner)
        await proactivity.start_new_setup(owner)
    except Exception:
        logger.exception('Could not finish setting up assistant %s as the main one', agent.id)
    team_size = 0
    fell_back: list[dict[str, str]] = []
    if setup.starter_team:
        try:
            overrides = None
            if setup.team:
                overrides, fell_back = _team_llms(setup, agent_access.owner_key(ctx.user))
            made = await starter_team.create_starter_team(ctx.user, llm, leader=agent, overrides=overrides)
            team_size = len(made['agents'])
            new = {str(a.name) for a in made['agents']}
            fell_back = [f for f in fell_back if f['name'] in new]
        except Exception:
            # The assistant is what setup is for; the team can be added later
            # from the Agents page.
            fell_back = []
            logger.exception('Could not create the starter team for user %s', agent.owner_id)
    await _mark_onboarded(ctx.user)
    return {'agent': redact_secrets(agent.json()), 'starter_team': team_size, 'proactive': proactive,
            # Specialists whose chosen engine couldn't run: they use the assistant's model.
            'team_fallbacks': fell_back}


@onboarding_api.post('/starter-team')
async def add_starter_team(ctx: AuthContext = Depends(get_auth_context)) -> dict[str, Any]:
    """Add the specialists this person doesn't have yet, on their assistant's model."""
    user_key = agent_access.owner_key(ctx.user)
    owned = await _owned_agents(user_key)
    known = {s.name.lower() for s in starter_team.SPECIALISTS}
    # Their assistant: the first agent of theirs that isn't itself a specialist.
    leader = next((a for a in owned if str(a.name).strip().lower() not in known), None)
    if leader is None:
        raise HTTPException(
            status_code=400,
            detail='Create an agent first: the specialists run on the same provider as your assistant.',
        )
    made = await starter_team.create_starter_team(ctx.user, leader.llm, leader=leader)
    return {
        'created': [{'id': str(a.id), 'name': a.name} for a in made['agents']],
        'team_id': str(made['team'].id),
    }


@onboarding_api.post('/skip')
async def skip_setup(ctx: AuthContext = Depends(get_auth_context)) -> dict[str, Any]:
    """Close the setup dialog. A user with no agent to chat with still gets
    the assistant, using the suggested provider and model."""
    user = ctx.user
    if getattr(user, 'onboarded_at', None):
        return {'agent': None}
    agent = None
    if not await agent_access.visible_agents(agent_access.owner_key(user)):
        options = _provider_options()
        provider = _suggested_provider(options)
        model = next((o['default_model'] for o in options if o['id'] == provider), '')
        try:
            llm = _build_llm(AssistantSetup(provider=provider, model=model))
        except HTTPException:
            # Prefer an installed usable CLI before falling back to local Ollama.
            llm = None
            for cli_opt in options:
                if cli_opt.get('harness') and (cli_opt.get('ready') or cli_opt.get('installed')):
                    try:
                        llm = _build_llm(AssistantSetup(provider=cli_opt['id'], model=cli_opt['default_model']))
                        break
                    except HTTPException:
                        continue
            if llm is None:
                llm = _build_llm(AssistantSetup(provider='ollama', model=_default_model('ollama')))
        agent = await _create_assistant(user, DEFAULT_ASSISTANT_NAME, llm)
    await _mark_onboarded(user)
    return {'agent': redact_secrets(agent.json()) if agent is not None else None}
