"""Adding, changing and removing a task's triggers.

One place for the rules, used by the Automations API (Task > Notes and
triggers) and by the agent tools (``cognitrix/tools/triggers.py``): the same
checks, the same first look for watch triggers, the same authority stored on
the trigger. Errors are ``TriggerError`` with a message for the person or the
agent.

What differs when an agent adds a trigger (``agent`` is passed):

* New mail and calendar triggers read one of the person's connected apps and
  hand what they find to the task's runs, so every agent that runs the task
  must have that app (the same grant its tools need). The pollers check this
  again before every look (``still_allowed``).
* A webhook's secret is not handed back to the agent: it waits, sealed, for
  the owner to copy it once in the app (``reveal``). Tool output is saved in
  chats and run events, where anyone who can read them would find it.
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

from cognitrix.tasks.automation import (
    FMT,
    GITHUB_KIND,
    MAIL_KIND,
    MATCH_MAX_CHARS,
    MAX_TRIGGERS_PER_TASK,
    PENDING,
    TaskTrigger,
    TriggerEvent,
    new_trigger_token,
    token_matches,
    utcnow,
    utcnow_str,
)

logger = logging.getLogger('cognitrix.log')

WEBHOOK = 'webhook'
SECRET_WAIT_HOURS = 24
APP_KINDS = (MAIL_KIND, 'calendar')
LOCAL_SOURCE_KINDS = (*APP_KINDS, 'folder', GITHUB_KIND)


class TriggerError(ValueError):
    """The trigger can't be added or changed; the message says why, in words."""


@dataclass(frozen=True)
class TriggerAuthority:
    """Who adds or turns on a trigger. Its runs use this authority."""

    owner: str | None
    """Principal key of the person (their connected apps are looked up by it)."""
    requested_by: str | None
    authority_kind: str
    authority_id: str | None


def creatable_kinds() -> tuple[str, ...]:
    from cognitrix.tasks import watch_triggers as watch

    return (WEBHOOK, MAIL_KIND, *watch.WATCH_KINDS)


def clean_kind(kind: str | None) -> str:
    kind = (kind or '').strip().lower()
    aliases = {'email': MAIL_KIND, 'mail': MAIL_KIND, 'rss': 'feed', 'youtube': 'feed', 'web_page': 'page',
               'webpage': 'page', 'url': 'page', 'directory': 'folder'}
    return aliases.get(kind, kind)


def _stamp(who: TriggerAuthority) -> dict[str, Any]:
    return {'requested_by': who.requested_by, 'authority_kind': who.authority_kind,
            'authority_id': who.authority_id}


# --- connected apps -------------------------------------------------------------

async def _app_connection(kind: str, owner: str | None, prefer: str = '') -> Any:
    """The person's connected mail (Gmail or Outlook) or calendar for this kind, or None."""
    if not owner:
        return None
    if kind == MAIL_KIND:
        from cognitrix.tasks.mail_triggers import mail_connection

        row = await mail_connection(owner, prefer=prefer)
    else:
        from cognitrix.meetings.calendar_calls import calendar_connection

        row = await calendar_connection(owner)
    return row if row is not None and (row.status or '') == 'connected' else None


async def agents_without_app(agent_ids: list[str], server_id: str, known: dict[str, Any] | None = None) -> list[str]:
    """Names of the agents (by id) that may not use the connected app ``server_id``."""
    from cognitrix.agents import Agent
    from cognitrix.mcp.registry import agent_servers

    missing: list[str] = []
    for agent_id in agent_ids:
        agent = (known or {}).get(str(agent_id)) or await Agent.get(str(agent_id))
        if agent is None:
            missing.append(str(agent_id))
            continue
        if not any(str(c.id or '') == str(server_id) for c in await agent_servers(agent)):
            missing.append(str(getattr(agent, 'name', '') or agent_id))
    return missing


def _app_label(kind: str, row: Any = None) -> str:
    if row is not None:
        from cognitrix.mcp import catalog

        app = catalog.get(getattr(row, 'catalog_id', None))
        if app is not None:
            return app.name
    return 'Gmail or Outlook' if kind == MAIL_KIND else 'Google Calendar or Outlook Calendar'


# --- create ---------------------------------------------------------------------

async def create(task: Any, who: TriggerAuthority, *, kind: str = WEBHOOK, name: str = '', match: str = '',
                 target: str = '', every_minutes: int | None = None, lead_minutes: int | None = None,
                 agent: Any = None, runner_id: str | None = None,
                 send_to_hosts: list[str] | None = None,
                 show_agent: bool = False) -> tuple[TaskTrigger, str | None, str | None]:
    """Add a trigger to ``task``. Returns (trigger, webhook secret, note).

    The secret comes back only for a webhook a person made (an agent's waits
    for the owner, see the module notes). ``agent`` is the agent adding it,
    and ``runner_id`` an agent to assign when the task has none yet: that only
    happens once everything else checked out, and only if the task still has
    no agent then. The note says who runs the task when it was assigned here.
    ``send_to_hosts`` (webhooks only) saves the URL as a sign-in the agent may
    send to those hosts only (``share_url``). ``show_agent`` returns the
    secret to the agent too: only for a task that agent made (or is making).
    """
    from cognitrix.tasks import watch_triggers as watch

    kind = clean_kind(kind)
    if kind == GITHUB_KIND:
        raise TriggerError('Pull request triggers are added with Watch Pull Request')
    if kind not in creatable_kinds():
        raise TriggerError(f'Unknown kind of trigger "{kind}". Use one of: {", ".join(creatable_kinds())}')
    hosts = clean_hosts(send_to_hosts)
    if hosts and kind != WEBHOOK:
        raise TriggerError('Only a webhook has a URL to send to other services')
    if hosts and not who.owner:
        raise TriggerError('Saving the URL for other services needs a signed-in person')
    runners = [str(a) for a in task.assigned_agents or []] or ([str(runner_id)] if runner_id else [])
    if not runners:
        raise TriggerError('Assign an agent or team to the task first')
    existing = await TaskTrigger.find({'task_id': str(task.id)}) or []
    if len(existing) >= MAX_TRIGGERS_PER_TASK:
        raise TriggerError(f'A task can have at most {MAX_TRIGGERS_PER_TASK} triggers')
    name, match = str(name or '').strip(), str(match or '').strip()[:MATCH_MAX_CHARS]
    token, token_hash = new_trigger_token()
    base: dict[str, Any] = dict(task_id=str(task.id), owner_id=who.owner, **_stamp(who),
                                created_by_agent=str(agent.id) if agent is not None else None)

    connection = None
    if kind in APP_KINDS:
        # For new mail, target may say which mailbox: "gmail" or "outlook".
        connection = await _app_connection(kind, who.owner, str(target or '') if kind == MAIL_KIND else '')
        if connection is None:
            raise TriggerError(f'Connect {_app_label(kind)} in Settings › Connected apps first')
        if kind == MAIL_KIND and any(row.kind == MAIL_KIND for row in existing):
            raise TriggerError('This task already starts on new mail')
        if agent is not None:
            # What the app finds goes to the task's runs: every agent that runs it needs the app.
            missing = await agents_without_app(runners, str(connection.id), {str(agent.id): agent})
            if missing:
                raise TriggerError(
                    f'{", ".join(missing)} may not use {_app_label(kind, connection)}, and this trigger would hand '
                    f"{_app_label(kind, connection)} contents to the task's runs. Ask for the app with Request Access, "
                    'or the person can add the app to the agent, or add this trigger themselves in '
                    'Task › Notes and triggers.')

    if kind == MAIL_KIND:
        trigger = TaskTrigger(
            **base,
            name=name[:80] or f'New mail in {connection.account or _app_label(kind, connection)}',
            kind=MAIL_KIND,
            # Never usable as a URL: the receiver only serves webhook triggers.
            token_hash=token_hash,
            source_id=str(connection.id),
            match=match,
        )
        await trigger.save()
        return trigger, None, await _assign_runner(task, runner_id)

    if kind in watch.WATCH_KINDS:
        if kind == watch.FOLDER and not str(target or '').strip():
            raise TriggerError('Say which folder to watch (target)')
        try:
            target = watch.clean_target(kind, target)
        except watch.WatchError as exc:
            raise TriggerError(str(exc)) from exc
        default_name = {
            watch.PAGE: f'Changes on {target}', watch.FEED: f'New items in {target}',
            watch.FOLDER: f'Files in {target}', watch.CALENDAR: 'Event about to start',
        }[kind]
        lead = watch.clean_lead(lead_minutes)
        trigger = TaskTrigger(
            **base,
            name=(name or default_name)[:80],
            kind=kind,
            token_hash=token_hash,  # never usable as a URL: only webhook triggers are served
            source_id=target or None,
            match=match,
            every_minutes=_minutes(kind, every_minutes, lead),
            cursor=json.dumps({'lead': lead}) if kind == watch.CALENDAR else None,
            # Checked "now" from the start: the timed check must not look at
            # it while the first look below is still running, or one event
            # could start two runs.
            checked_at=utcnow_str(),
        )
        await trigger.save()
        try:
            # The first look records what is there now, and says at once if it can't be read.
            await watch.check_now(trigger)
            await TaskTrigger.update_many({'id': trigger.id}, {'checked_at': utcnow_str()})
        except watch.WatchError as exc:
            await TaskTrigger.delete_many({'id': trigger.id})
            raise TriggerError(str(exc)) from exc
        except Exception:
            logger.exception('First look failed for a new %s trigger', kind)
        return trigger, None, await _assign_runner(task, runner_id)

    trigger = TaskTrigger(**base, name=name[:80] or 'Webhook', token_hash=token_hash, token_hint=token[-4:])
    if agent is not None:
        _hold_secret(trigger, token)
    await trigger.save()
    if hosts:
        await share_url(trigger, token, hosts, who.owner, agent, task)
    shown = token if agent is None or show_agent else None
    return trigger, shown, await _assign_runner(task, runner_id)


def _minutes(kind: str, every_minutes: Any, lead: int) -> int:
    """How often to look. A calendar trigger looks at least once per lead time,
    so it says so about ``lead`` minutes before the start, not up to a whole
    interval earlier."""
    from cognitrix.tasks import watch_triggers as watch

    minutes = watch.clean_minutes(kind, every_minutes)
    if kind == watch.CALENDAR:
        minutes = max(watch.MIN_MINUTES[kind], min(minutes, lead))
    return minutes


async def _assign_runner(task: Any, runner_id: str | None) -> str | None:
    """Make ``runner_id`` run a task that has no agent, unless another got there first."""
    from cognitrix.tasks.base import Task

    if task.assigned_agents or not runner_id:
        return None
    if await Task.update_one({'id': task.id, 'assigned_agents': []}, {'assigned_agents': [str(runner_id)]}) == 1:
        task.assigned_agents = [str(runner_id)]
        return 'The task had no agent, so you were assigned to run it.'
    fresh = await Task.get(task.id)
    task.assigned_agents = list(getattr(fresh, 'assigned_agents', None) or [])
    return (f'Another change assigned the task first; it is run by {", ".join(task.assigned_agents)}.'
            if task.assigned_agents else None)


# --- webhook secrets --------------------------------------------------------------

def _hold_secret(trigger: TaskTrigger, token: str) -> None:
    from cognitrix.common.secret_box import seal

    trigger.pending_secret = seal(token)
    trigger.pending_secret_until = (utcnow() + timedelta(hours=SECRET_WAIT_HOURS)).strftime(FMT)


async def reveal(trigger: TaskTrigger) -> str:
    """The webhook secret an agent made, once: it is gone after this."""
    from cognitrix.common.secret_box import unseal_or_empty

    if trigger.kind != WEBHOOK or not trigger.pending_secret:
        raise TriggerError('There is no URL waiting to be copied. Make a new one to get one.')
    if str(trigger.pending_secret_until or '') <= utcnow_str():
        await TaskTrigger.update_one({'id': trigger.id}, {'pending_secret': None, 'pending_secret_until': None})
        raise TriggerError('The URL waited more than a day and was not kept. Make a new one to get one.')
    # Claim it, so two clicks can't both see it.
    if await TaskTrigger.update_one({'id': trigger.id, 'pending_secret': trigger.pending_secret,
                                     'token_hash': trigger.token_hash},
                                    {'pending_secret': None, 'pending_secret_until': None}) != 1:
        raise TriggerError('The URL was already copied. Make a new one to get one.')
    token = unseal_or_empty(trigger.pending_secret)
    trigger.pending_secret = trigger.pending_secret_until = None
    if not token or not token_matches(trigger, token):
        raise TriggerError("The URL is no longer current. Make a new one to get one.")
    return token


# --- sending a webhook URL to another service ----------------------------------------

MAX_SEND_HOSTS = 5


def clean_hosts(hosts: Any) -> list[str]:
    """Exact host names a webhook URL may be sent to. No wildcards: an agent
    names the service it registers the URL with, nothing broader."""
    if hosts in (None, '', []):
        return []
    if isinstance(hosts, str):
        hosts = [h for h in hosts.replace(',', ' ').split() if h]
    if not isinstance(hosts, list):
        raise TriggerError('send_to_hosts must be a list of host names, like ["api.github.com"]')
    from cognitrix.credentials import normalize_host

    out: list[str] = []
    for raw in hosts:
        try:
            host = normalize_host(str(raw))
        except ValueError as exc:
            raise TriggerError(str(exc)) from None
        if '*' in host:
            raise TriggerError(f"'{raw}' is a pattern. Name the exact host the URL goes to, like api.github.com")
        if host not in out:
            out.append(host)
    if len(out) > MAX_SEND_HOSTS:
        raise TriggerError(f'Name at most {MAX_SEND_HOSTS} hosts')
    return out


def full_hook_url(trigger_id: str, token: str) -> tuple[str, bool]:
    """The webhook's full URL, and whether services on the internet can reach it."""
    from cognitrix.common import addresses
    from cognitrix.config import API_VERSION

    path = f'/api/{API_VERSION}/hooks/{trigger_id}/{token}'
    base = (addresses.hooks_url() or '').rstrip('/')
    if base:
        return base + path, True
    people = (addresses.people_url() or '').rstrip('/')
    return (people + path) if people else path, False


def _credential_name(trigger: TaskTrigger, taken: set[str]) -> str:
    import re

    slug = re.sub(r'[^A-Z0-9]+', '_', str(trigger.name or 'WEBHOOK').upper()).strip('_')[:40] or 'HOOK'
    base = f'WEBHOOK_{slug}' if not slug.startswith('WEBHOOK') else slug
    name, n = base, 2
    while name in taken:
        name, n = f'{base}_{n}', n + 1
    return name[:64]


def _saved_hook(row: Any, trigger: TaskTrigger) -> bool:
    """A reused local vault name must never edit or delete another credential."""
    from cognitrix.credentials import open_secret

    if not row or row.kind != 'token' or not trigger.id or row.name != trigger.credential_name:
        return False
    value = open_secret(row).get('value', '')
    try:
        path = urlsplit(value).path.rsplit('/', 3)
    except ValueError:
        return False
    return len(path) == 4 and path[-3:-1] == ['hooks', str(trigger.id)] and bool(path[-1])


async def share_url(trigger: TaskTrigger, token: str, hosts: list[str], owner: str, agent: Any = None,
                    task: Any = None) -> str:
    """Save the webhook URL as one of the owner's saved sign-ins, so an agent can
    register it with another service without ever seeing it.

    The agent writes ``{{secret:NAME}}`` in an Http Request; the app fills the
    URL in only for a request to ``hosts`` (exact names), and scrubs it out of
    every tool result. ``hosts`` empty keeps the hosts already saved (a new URL
    for the same services). The calling agent may use it even when its saved
    sign-ins are limited to a list: it is a sign-in it made, for this URL only.
    """
    from cognitrix.credentials import forget_cached, hint_for, load_rows, seal_secret
    from cognitrix.models.credential import Credential

    if not owner:
        raise TriggerError('Saving the URL for other services needs a signed-in person')
    url, _reachable = full_hook_url(str(trigger.id), token)
    values = {'value': url}
    rows = await load_rows(owner)
    row = next((r for r in rows if _saved_hook(r, trigger)), None)
    what = f"task '{getattr(task, 'title', '') or trigger.task_id}'"
    description = (f'Webhook URL that starts a run of {what} (trigger "{trigger.name}"). '
                   'Put {{secret:NAME}} where a service asks for the webhook or payload URL.')
    if row is not None:
        changes: dict[str, Any] = {'secret': seal_secret(values), 'hint': hint_for(values)}
        if hosts:
            changes['allowed_hosts'] = hosts
        if await Credential.update_one({'id': row.id, 'secret': row.secret}, changes) != 1:
            raise TriggerError('The saved sign-in changed while updating the webhook URL.')
        name = row.name
    else:
        name = _credential_name(trigger, {r.name for r in rows})
        await Credential(owner_id=owner, name=name, kind='token',
                         description=description.replace('NAME', name)[:500],
                         allowed_hosts=hosts, secret=seal_secret(values), hint=hint_for(values)).save()
        await TaskTrigger.update_one({'id': trigger.id}, {'credential_name': name})
        trigger.credential_name = name
    forget_cached(owner)
    await _let_agent_use(agent, name)
    return name


async def _let_agent_use(agent: Any, name: str) -> None:
    allowed = getattr(agent, 'credentials', None)
    if not isinstance(allowed, list) or name in allowed or not getattr(agent, 'id', None):
        return
    try:
        from cognitrix.agents import Agent

        stored = await Agent.get(str(agent.id))
        if stored is None or not isinstance(getattr(stored, 'credentials', None), list):
            return
        await Agent.update_one({'id': stored.id}, {'credentials': [*stored.credentials, name]})
        agent.credentials = [*allowed, name]
    except Exception:
        logger.exception('Could not let agent %s use %s', getattr(agent, 'id', ''), name)


async def _drop_saved_url(trigger: TaskTrigger) -> None:
    from cognitrix.credentials import find_row, forget_cached
    from cognitrix.models.credential import Credential

    try:
        owner = str(trigger.owner_id)
        row = await find_row(owner, trigger.credential_name)
        if _saved_hook(row, trigger):
            await Credential.delete_many({'id': row.id, 'owner_id': owner, 'secret': row.secret})
            forget_cached(owner)
    except Exception:
        logger.exception('Could not remove the saved webhook URL %s', trigger.credential_name)


async def saved_url_hosts(trigger: TaskTrigger) -> list[str]:
    if not trigger.credential_name or not trigger.owner_id:
        return []
    from cognitrix.credentials import find_row

    row = await find_row(str(trigger.owner_id), trigger.credential_name)
    return list(row.allowed_hosts or []) if _saved_hook(row, trigger) else []


# --- update ---------------------------------------------------------------------

async def update(trigger: TaskTrigger, who: TriggerAuthority, *, name: str | None = None,
                 enabled: bool | None = None, match: str | None = None, every_minutes: int | None = None,
                 lead_minutes: int | None = None, new_secret: bool = False,
                 agent: Any = None, send_to_hosts: list[str] | None = None,
                 show_agent: bool = False) -> tuple[TaskTrigger, str | None]:
    """Rename, pause or resume, change what a trigger watches, or give a webhook
    a new secret. Only what is passed changes. Everything is checked before
    anything is saved. Returns (trigger, new secret for a person's call, or
    for an agent's call when ``show_agent``: a task that agent made)."""
    from cognitrix.tasks import watch_triggers as watch

    if new_secret and trigger.kind != WEBHOOK:
        raise TriggerError('Only webhook triggers have a URL')
    hosts = clean_hosts(send_to_hosts)
    if hosts and not new_secret:
        raise TriggerError('Name the hosts together with a new URL (new_webhook_url): '
                           'the current URL is not kept anywhere it could be sent from.')
    if hosts and not who.owner:
        raise TriggerError('Saving the URL for other services needs a signed-in person')
    was_enabled = bool(trigger.enabled)
    if trigger.kind in LOCAL_SOURCE_KINDS:
        from cognitrix.devices import homes

        # The source device validates app grants and updates its private cursor.
        # Renames and pauses by the owner can travel between devices.
        source_settings = any(v is not None for v in (match, every_minutes, lead_minutes))
        arms_with_key = who.authority_kind == 'api_key' and was_enabled and enabled is not False
        if (source_settings or (enabled and not was_enabled) or arms_with_key) and not homes.is_source_device(
                trigger.source_device):
            raise TriggerError('Change this trigger on the device that owns its source.')
    if enabled and not was_enabled and trigger.kind == GITHUB_KIND:
        await _require_live_pr_watch(trigger)
    if enabled and not was_enabled and trigger.kind in APP_KINDS and trigger.created_by_agent:
        reason = await _app_reason(trigger)
        if reason:
            raise TriggerError(reason)

    updates: dict[str, Any] = {}
    if name is not None:
        updates['name'] = name.strip()[:80] or 'Webhook'
    if match is not None and (trigger.kind == MAIL_KIND or trigger.kind in watch.WATCH_KINDS):
        updates['match'] = match.strip()[:MATCH_MAX_CHARS]
        if trigger.kind in (watch.PAGE, watch.FOLDER) and updates['match'] != (trigger.match or ''):
            updates['cursor'] = None  # another part is watched now: start from what is there
    if trigger.kind in watch.WATCH_KINDS:
        state = watch.state_of(trigger)
        lead = watch.clean_lead(state.get('lead'))
        if lead_minutes is not None and trigger.kind == watch.CALENDAR:
            lead = state['lead'] = watch.clean_lead(lead_minutes)
            updates['cursor'] = json.dumps(state)
        if every_minutes is not None or (lead_minutes is not None and trigger.kind == watch.CALENDAR):
            wanted = every_minutes if every_minutes is not None else trigger.every_minutes
            updates['every_minutes'] = _minutes(trigger.kind, wanted, lead)
    if enabled is not None and enabled != was_enabled:
        updates['enabled'] = enabled
        if enabled and (trigger.kind == MAIL_KIND or trigger.kind in (watch.PAGE, watch.FEED, watch.FOLDER)):
            # Mail or changes that came while it was off don't start runs later.
            updates.update(cursor=None, error=None)
    token = None
    if new_secret:
        token, token_hash = new_trigger_token()
        updates.update(token_hash=token_hash, token_hint=token[-4:], pending_secret=None, pending_secret_until=None)
        if agent is not None:
            from cognitrix.common.secret_box import seal

            updates.update(pending_secret=seal(token),
                           pending_secret_until=(utcnow() + timedelta(hours=SECRET_WAIT_HOURS)).strftime(FMT))
    if updates and updates.get('enabled', was_enabled):
        # Whoever changes a trigger that is on (or turns it on) becomes the
        # authority its runs use, as with a task's schedule: a narrower key
        # can't change what runs under broader stored authority.
        updates.update(_stamp(who))
    if updates:
        await TaskTrigger.update_one({'id': trigger.id}, dict(updates))
        for key, value in updates.items():
            setattr(trigger, key, value)
    if token and (hosts or trigger.credential_name):
        # The saved copy follows the new URL (and an app rotation), so what an
        # agent sends out is never a dead address.
        await share_url(trigger, token, hosts, str(trigger.owner_id or who.owner or ''), agent)
    return trigger, (token if agent is None or show_agent else None)


async def _require_live_pr_watch(trigger: TaskTrigger) -> None:
    state = await pr_watch_state(trigger)
    if state is not None and state != 'watching':
        raise TriggerError('The pull request watch behind this trigger has stopped '
                           f'({state}). Start a new one with Watch Pull Request.')


async def pr_watch_state(trigger: TaskTrigger) -> str | None:
    """For a pull request trigger: "watching", or why it stopped. None for other kinds."""
    if trigger.kind != GITHUB_KIND:
        return None
    from cognitrix.devices import homes

    if not homes.is_source_device(trigger.source_device):
        return None  # the watch and its status are on its source device
    if not trigger.source_id:
        return 'not watching'
    from cognitrix.tasks import pr_watch

    watch = await pr_watch.PullRequestWatch.get(trigger.source_id)
    if watch is None:
        return 'not watching'
    return 'watching' if watch.status == pr_watch.WATCHING else str(watch.status or 'stopped')


# --- delete ---------------------------------------------------------------------

async def delete(trigger: TaskTrigger) -> None:
    """Remove a trigger, stop the pull request watch behind it, and drop its waiting events."""
    if trigger.kind == GITHUB_KIND and trigger.source_id:
        from cognitrix.tasks import pr_watch

        watch = await pr_watch.PullRequestWatch.get(trigger.source_id)
        if watch is not None:
            if watch.status == pr_watch.WATCHING:
                await pr_watch.stop(watch, 'Its trigger was deleted from the task.')
            await pr_watch.PullRequestWatch.delete_many({'id': watch.id})
    if trigger.credential_name and trigger.owner_id:
        await _drop_saved_url(trigger)
    await TaskTrigger.delete_many({'id': trigger.id})
    for event in await TriggerEvent.find({'trigger_id': trigger.id, 'status': PENDING}) or []:
        await TriggerEvent.update_one({'id': event.id, 'status': PENDING},
                                      {'status': 'dropped', 'error': 'trigger deleted'})


async def rotate(trigger: TaskTrigger, who: TriggerAuthority) -> str:
    """A new webhook secret (for the app); the old URL stops working at once."""
    _trigger, token = await update(trigger, who, new_secret=True)
    return token or ''


async def for_task(task: Any) -> list[TaskTrigger]:
    rows = await TaskTrigger.find({'task_id': str(task.id)}) or []
    rows.sort(key=lambda row: str(row.json().get('created_at') or ''))
    return rows


# --- before each look -------------------------------------------------------------

def authority_here(trigger: TaskTrigger) -> bool:
    """Device-local authorities can only be revalidated where they were issued."""
    from cognitrix.devices.tables import is_foreign_principal

    return not (is_foreign_principal(trigger.authority_id) or is_foreign_principal(trigger.requested_by))


def poll_due_at(trigger: TaskTrigger, interval: timedelta) -> datetime:
    """UTC time the next poll is due. A missing or malformed last check starts from creation."""
    due = trigger.created_at
    if trigger.checked_at:
        try:
            due = datetime.fromisoformat(trigger.checked_at) + interval
        except (ValueError, OverflowError):
            pass
    return due.astimezone(UTC).replace(tzinfo=None) if due.tzinfo else due


def poll_here(trigger: TaskTrigger, task: Any, due: datetime, now: datetime) -> bool:
    """Only one device polls portable sources; local resources stay on their device."""
    from cognitrix.devices import homes

    if not authority_here(trigger):
        return False
    if trigger.kind in LOCAL_SOURCE_KINDS:
        return homes.is_source_device(trigger.source_device)
    return homes.runs_here(task, due, now.replace(tzinfo=UTC).timestamp(),
                           authority_kind=trigger.authority_kind, authority_id=trigger.authority_id,
                           requested_by=trigger.requested_by)


async def _authority_reason(trigger: TaskTrigger) -> str | None:
    kind = str(trigger.authority_kind or 'system')
    if kind == 'api_key':
        from cognitrix.models.api_key import APIKey

        key = await APIKey.get(trigger.authority_id) if trigger.authority_id else None
        if (key is None or key.revoked or key.is_expired() or str(key.user_id) != str(trigger.requested_by or '')
                or not key.has_scope('run')):
            return 'Paused: the API key that set it up was revoked, expired or lost its run access.'
    elif kind == 'jwt':
        from cognitrix.models.user import User

        user_id = str(trigger.authority_id or trigger.requested_by or '')
        user = await User.get(user_id) if user_id else None
        if user is None or user_id != str(trigger.requested_by or ''):
            return 'Paused: the account that set it up no longer exists.'
    return None


async def _app_reason(trigger: TaskTrigger, task: Any = None) -> str | None:
    """Why an agent-made Gmail or Calendar trigger may not read the app any more."""
    from cognitrix.tasks.base import Task

    task = task or await Task.get(trigger.task_id)
    owner = str(trigger.owner_id or '') or None
    if trigger.kind == MAIL_KIND and trigger.source_id:
        from cognitrix.tasks.mail_triggers import mail_connection

        found = await mail_connection(owner, trigger.source_id)
        connection = found if found is not None and (found.status or '') == 'connected' else None
    else:
        connection = await _app_connection(trigger.kind, owner)
    if task is None or connection is None:
        return None  # the look itself says the app is not connected
    missing = await agents_without_app([str(a) for a in task.assigned_agents or []], str(connection.id))
    if missing or not task.assigned_agents:
        who = ', '.join(missing) or 'no agent'
        return (f'Paused: {who} may not use {_app_label(trigger.kind, connection)} any more, so its contents '
                "can't go to the task's runs. Add the app to the agent, then turn the trigger back on.")
    return None


async def still_allowed(trigger: TaskTrigger, task: Any = None) -> bool:
    """Check before a poller reads anything for ``trigger``. A trigger whose
    authority is gone (or whose agents lost the app) is paused, with the
    reason as its error, and False comes back."""
    if not authority_here(trigger):
        return False
    reason = await _authority_reason(trigger)
    if reason is None and trigger.created_by_agent and trigger.kind in APP_KINDS:
        reason = await _app_reason(trigger, task)
    if reason is None:
        return True
    await TaskTrigger.update_many({'id': trigger.id}, {'enabled': False, 'error': reason[:300]})
    trigger.enabled, trigger.error = False, reason[:300]
    return False
