"""What syncs between a person's devices, table by table.

Every synced table has a text ``id`` made on the device that created the row
(a uuid, see cognitrix.db.Model), so two devices never hand out the
same id and references between rows (a chat's ``agent_id``) mean the same
thing on every device.

A rule says:

- ``owner``: the column naming the person a row belongs to. Only the group
  owner's rows sync. The value travels as ``@me`` and becomes the local
  person's id on the other side (each install has its own users table).
- ``local``: columns that only mean something on one device (folder paths, a
  process id, the paired PC a chat used). They never leave the device.
- ``lists``: JSON list columns that devices append to at the same time (a
  chat's messages). They merge item by item instead of last-writer-wins.
- ``singleton``: one row per person (settings). Two devices that each made
  their own end up with one: the lower id wins on both.
- ``match``: columns that mean two rows are the same thing (a chat's search
  index row). Matching rows become one when devices meet.
- ``match_key``: the same for rows recognised by a function: the starter
  agents every install makes, unchanged from the template, become one; an
  agent somebody wrote or edited never does.
- ``skip_if``: rows with a truthy value here never leave the device
  (incognito chats, a public link's visitor chats).

Sharing grants (an agent shared with everyone on a server, a memory shared
with the team) are about the people on one install, so they stay local: the
same flag would mean a different audience on another install.

Tables not listed here stay on their device. Task definitions and triggers
sync alongside the person's agents, chats, artifact pages and settings, and so
do saved sign-ins and provider keys (sealed for the group). Task run history,
applications, per-device consents/claims and raw host file refs stay on their
install.
"""
from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import cache
from typing import Any

# Never synced as columns: the id is the row itself, and ``updated_at`` is
# rewritten by odbms on every write, so it differs per device and would echo every change straight back.
SKIP_ALWAYS = frozenset({'id', 'rowid', 'updated_at'})


@dataclass(frozen=True)
class Rule:
    table: str
    owner: str = ''
    local: frozenset[str] = field(default_factory=frozenset)
    lists: frozenset[str] = field(default_factory=frozenset)
    singleton: bool = False
    match: tuple[str, ...] = ()
    # Rows with an empty owner sync too (agents made before owners existed),
    # but only on an install with one person.
    ownerless: bool = False
    match_key: Callable[[dict[str, Any]], str] | None = None
    skip_if: tuple[str, ...] = ()
    # (table, column): the row goes only with the row it belongs to (a chat's
    # pictures go only where the chat does, never an incognito chat's). A row
    # with no parent at all stays on its device unless ``allow_orphan`` is set.
    parent: tuple[str, str] | None = None
    # Ordered list of (table, column) parents: the first non-empty column in the
    # row determines which parent gates sync (so an incognito session always
    # blocks even when a task_id is also set). When none are set, syncs only if
    # ``allow_orphan`` is True.
    parents: tuple[tuple[str, str], ...] = ()
    allow_orphan: bool = False
    # Optional row-level predicate checked alongside owner/parent gating.
    sync_when: Callable[[dict[str, Any]], bool] | None = None
    # Column that holds either '' (shared across viewers of a synced parent) or
    # the group owner's id (travels as '@me'), skipping other local users.
    optional_owner: str = ''
    # The row names files this device keeps for it (a fetched copy, a
    # thumbnail): when another device deletes the row, they are removed here
    # too (devices/files.py drop_copies).
    copies: bool = False
    # (columns, resets): when another device changes one of these columns (the
    # file was made again), this device's own copy is out of date: its local
    # columns are reset and the copy removed, so it is fetched again.
    refresh: tuple[tuple[str, ...], tuple[tuple[str, Any], ...]] | None = None
    # Columns holding a value sealed with this install's secret box (a saved
    # sign-in): they travel sealed with the group key (devices/sealed.py).
    sealed: frozenset[str] = field(default_factory=frozenset)
    # Set these only when first exporting an existing local row.
    device_defaults: tuple[str, ...] = ()
    # A change to any member publishes the entire tuple with the same clock.
    atomic: tuple[frozenset[str], ...] = ()
    # Opt in to syncing ``updated_at`` (sessions track real conversation activity
    # there, so peers preserve chat ordering across device sync).
    sync_updated_at: bool = False

    def all_parents(self) -> tuple[tuple[str, str], ...]:
        if self.parents:
            return self.parents
        return (self.parent,) if self.parent else ()

    def local_columns(self, kind: str | None = None) -> frozenset[str]:
        if self.table == 'task_triggers' and kind in ('gmail', 'folder', 'calendar', 'github'):
            return self.local | {'source_id', 'cursor'}
        return self.local

    def skipped_columns(self, kind: str | None = None) -> frozenset[str]:
        skip = (SKIP_ALWAYS - {'updated_at'}) if self.sync_updated_at else SKIP_ALWAYS
        return skip | self.local_columns(kind)


@cache
def _starter_patterns() -> tuple[tuple[str, re.Pattern], ...]:
    """Each starter agent's prompt as a pattern: the person's name, which
    differs per install, may be anything."""
    from cognitrix.agents.starter_team import SPECIALISTS
    from cognitrix.agents.templates import _EARLIER_DEFAULT_PROMPTS, default_assistant_prompt

    mark = '\x00NAME\x00'
    out = [('assistant', default_assistant_prompt(mark))]
    # Earlier wordings too, made the way default_assistant_prompt and
    # Specialist.render made them then: a device that hasn't upgraded an
    # untouched starter yet still merges it with the same starter elsewhere.
    out += [('assistant', tmpl.replace('{user_name}', mark)) for tmpl in _EARLIER_DEFAULT_PROMPTS]
    out += [(s.key, s.render(mark)) for s in SPECIALISTS]
    out += [(s.key, tmpl.replace('{user_name}', mark).strip() + '\n') for s in SPECIALISTS for tmpl in s.earlier]
    return tuple((key, re.compile(re.escape(text).replace(re.escape(mark), '.{1,80}?'), re.S))
                 for key, text in out)


def starter_key(row: dict[str, Any]) -> str:
    """'<starter>:<name>:<description>' for an agent whose prompt is still
    exactly as a starter template made it, else ''. Two such agents are one
    only when their name and description match too: an edited one never
    merges with an unedited one."""
    prompt, name = row.get('system_prompt'), row.get('name')
    if not isinstance(prompt, str) or not isinstance(name, str) or not name:
        return ''
    try:
        patterns = _starter_patterns()
    except Exception:  # noqa: BLE001 - templates not importable: never match
        return ''
    for key, pattern in patterns:
        if pattern.fullmatch(prompt):
            description = row.get('description')
            digest = hashlib.sha256(str(description or '').encode('utf-8')).hexdigest()[:16]
            return f'{key}:{name}:{digest}'
    return ''


# Columns, in any table on the device (synced or not), that hold an agent's
# id: a single id, or a JSON list of ids. When the starter agents of two
# devices become one, these are pointed at the kept id; free text never is.
AGENT_REF_COLUMNS = frozenset({'agent_id', 'leader_id', 'standing_agent_id'})
AGENT_REF_LISTS = frozenset({'assigned_agents', 'agents', 'allowed_agents', 'acl_agent_ids'})
AGENT_PREFIX = 'agent:'
AGENT_PREFIXED_COLUMNS = frozenset({'author_id'})


def rewrite_ref_list(value: Any, old: str, new: str) -> Any:
    """A JSON list of ids with ``old`` swapped for ``new``; the value as is
    when it isn't one or doesn't hold ``old``."""
    if not isinstance(value, str) or old not in value:
        return value
    try:
        items = json.loads(value)
    except ValueError:
        return value
    if not isinstance(items, list) or old not in items:
        return value
    out: list = []
    for item in items:
        item = new if item == old else item
        if item not in out:
            out.append(item)
    return json.dumps(out)


def strip_server_keys(table: str, column: str, value: Any) -> Any:
    """An agent's model settings as they go to another device: without a key
    this install's server holds or held (Settings › Models and keys, a saved
    key, one it has since replaced): that key belongs to whoever runs this
    install, and the other device uses its own. The same for the model
    settings of the agent's sub-agents. A key the person typed for the agent
    goes along."""
    if table != 'agents' or column not in ('llm', 'sub_agents') or not isinstance(value, str) \
            or 'api_key' not in value:
        return value
    try:
        parsed = json.loads(value)
    except ValueError:
        return value
    if column == 'llm':
        return json.dumps(parsed) if _strip_llm(parsed) else value
    changed = False
    for sub in parsed if isinstance(parsed, list) else []:
        changed = _strip_agent(sub) or changed
    return json.dumps(parsed) if changed else value


def _strip_llm(llm: Any) -> bool:
    if not isinstance(llm, dict) or not llm.get('api_key'):
        return False
    if str(llm['api_key']) in _server_keys(str(llm.get('provider') or '')):
        llm.pop('api_key')
        return True
    return False


def _strip_agent(agent: Any, depth: int = 0) -> bool:
    if not isinstance(agent, dict) or depth > 8:
        return False
    changed = _strip_llm(agent.get('llm'))
    for sub in agent.get('sub_agents') or []:
        changed = _strip_agent(sub, depth + 1) or changed
    return changed


def _server_keys(provider: str) -> set[str]:
    """Every key this install's server holds or held, for any provider (a
    key pasted under the wrong provider is still the server's)."""
    keys: set[str] = set()
    try:
        from cognitrix.config import settings

        keys.add(settings.get_api_key(provider))
    except Exception:  # noqa: BLE001
        pass
    try:
        from cognitrix.providers import saved_keys

        saved, retired = saved_keys._load()  # noqa: SLF001
        keys.update(saved.values())
        for old in retired.values():
            keys.update(old)
        keys.add(saved_keys.get_saved_key(provider))
    except Exception:  # noqa: BLE001
        pass
    try:
        from cognitrix.providers import harness

        keys.add(harness.PLACEHOLDER_KEY)
    except Exception:  # noqa: BLE001
        pass
    keys.discard('')
    keys.discard(None)
    return keys


DEVICES_TABLE = 'syncdevices'

# Schedules and their authority are one decision. An offline cron edit must
# replace an interval, and can never borrow the authority of another edit.
SCHEDULE = frozenset({'schedule_at', 'schedule_interval', 'schedule_cron', 'schedule_tz',
                      'next_run_at', 'schedule_enabled', 'schedule_requested_by',
                      'schedule_authority_kind', 'schedule_authority_id',
                      'pre_check_command', 'pre_check_timeout'})
WAKE = frozenset({'wake_at', 'wake_reason', 'wake_pending', 'wake_requested_by',
                  'wake_authority_kind', 'wake_authority_id'})
# Last finished run outcome across devices moves together so peers never see
# one device's status paired with another device's completion timestamp.
LAST_RUN = frozenset({'last_run_status', 'last_run_at', 'last_run_device'})
TRIGGER_AUTHORITY = frozenset({'authority_kind', 'authority_id', 'requested_by'})
# Snooze and settle are one mutually exclusive lifecycle decision: settling
# clears snoozed_until and sets settled_at, reopening clears settled_at, and
# snoozing clears settled/settled_at. Syncing them atomically prevents an
# offline conflict from leaving settled=True with a stale snoozed_until or
# settled=False with a stale settled_at. ``pinned`` syncs independently so a
# concurrent pin on another device is preserved.
THREAD_STATE = frozenset({'snoozed_until', 'settled', 'settled_at'})
# An artifact page's head metadata must move together so offline concurrent
# publishes never leave a torn head (e.g. one peer's head_version_id with
# another peer's version number, format, or size_bytes). ``title`` syncs
# independently via LWW so standalone offline renames (PATCH /artifact-pages)
# do not revert a newer head_version_id/version/format/size_bytes.
PAGE_HEAD = frozenset({'head_version_id', 'version', 'format', 'size_bytes', 'updated', 'task_id'})

# An install-local principal stays distinguishable from a local UUID while
# visiting another device. A round trip restores the original reference.
_PRINCIPAL_PREFIX = '@device:'
ME = '@me'
UNKNOWN_DEVICE = '@unknown'


def is_foreign_principal(value: Any) -> bool:
    return isinstance(value, str) and value.startswith(_PRINCIPAL_PREFIX)


def _principal(value: Any, owner: str, device: str, *, outgoing: bool, portable: bool,
               origin: str) -> Any:
    if not isinstance(value, str) or not value:
        return value
    if outgoing:
        if portable and value == owner:
            return ME
        return value if is_foreign_principal(value) else f'{_PRINCIPAL_PREFIX}{device}:{value}'
    if value == ME:
        return owner
    if not is_foreign_principal(value):
        # Legacy entries have no trustworthy binding to a user on this install.
        return f'{_PRINCIPAL_PREFIX}{origin}:{value}'
    prefix = f'{_PRINCIPAL_PREFIX}{device}:'
    return value[len(prefix):] if value.startswith(prefix) else value


def task_principal(table: str, column: str, value: Any, owner: str, device: str,
                   *, outgoing: bool, origin: str = '', kind: str = '') -> Any:
    """Translate only the group owner's identity. Keys remain device-bound."""
    if table not in ('tasks', 'task_triggers') or value is None:
        return value
    if column == 'created_by' and table == 'tasks' and isinstance(value, str):
        try:
            creator = json.loads(value)
        except ValueError:
            return value
        if isinstance(creator, dict):
            for field in ('user_id', 'requested_by', 'authority_id'):
                if field in creator:
                    creator[field] = _principal(creator[field], owner, device, outgoing=outgoing,
                                                portable=field != 'authority_id' or creator.get('authority_kind') == 'jwt',
                                                origin=origin)
            return json.dumps(creator, sort_keys=True)
    if column in ('schedule_requested_by', 'wake_requested_by', 'requested_by',
                  'schedule_authority_id', 'wake_authority_id', 'authority_id'):
        return _principal(value, owner, device, outgoing=outgoing, origin=origin,
                          portable=not column.endswith('authority_id') or kind == 'jwt')
    return value


def comment_author(table: str, column: str, value: Any, owner: str, device: str,
                   *, outgoing: bool, origin: str = '') -> Any:
    """Translate human comment authors (``@me`` for the group owner,
    ``@device:<origin>:<id>`` for other local users) while leaving
    ``agent:<id>`` untouched for agent-reference rewriting."""
    if table != 'artifact_comments' or column != 'author_id' or not isinstance(value, str) or not value:
        return value
    if value.startswith(AGENT_PREFIX):
        return value
    return _principal(value, owner, device, outgoing=outgoing, portable=True, origin=origin)


def _truthy_flag(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() not in ('', '0', 'false', 'no')
    return bool(value)


def _produced_file_syncs(row: dict[str, Any]) -> bool:
    """Chat files sync with their chat; task files sync only when explicitly
    delivered (``shared`` or ``shown``), keeping unshared task shelf clutter local."""
    if row.get('session_id'):
        return True
    if row.get('task_id'):
        return _truthy_flag(row.get('shared')) or _truthy_flag(row.get('shown'))
    return False


RULES: dict[str, Rule] = {r.table: r for r in (
    # The group's devices themselves: who may connect, and how to reach them.
    Rule(DEVICES_TABLE),
    Rule('automation_budget_handoffs', owner='owner_id'),
    Rule('agents', owner='owner_id', ownerless=True,
         local=frozenset({'folders', 'websocket', 'inbox', 'notification_callbacks', 'response_list',
                          'shared_with'}),
         match_key=starter_key),
    Rule('teams', owner='owner_id', ownerless=True),
    Rule('projects', owner='user_id', local=frozenset({'folders', 'pc_folders', 'computer'})),
    Rule('personal_skills', owner='user_id'),
    # A chat's grants (sites allowed in its linked browser, tools allowed for
    # it) are about this install's computers and approvals: they stay. A
    # public link's visitor chats belong to the link on this install.
    # Append-only ``session_messages`` stays local: ``sessions.chat`` remains
    # the wire format for HLC-keyed list merges (with ``devices/engine.py``
    # reading from/mirroring to ``session_messages`` transparently).
    Rule('sessions', owner='user_id', local=frozenset({'folders', 'pid', 'computer', 'granted_access'}),
         lists=frozenset({'chat'}), skip_if=('incognito', 'public_link_id', 'visitor_key'),
         atomic=(THREAD_STATE,), sync_updated_at=True),
    Rule('chat_indexes', owner='user_id', match=('session_id',), skip_if=('incognito',),
         atomic=(THREAD_STATE,)),
    Rule('memories', owner='user_id', local=frozenset({'shared'})),
    Rule('memory_cards', owner='user_id'),
    Rule('memory_changes', owner='user_id'),
    Rule('memory_profiles', owner='user_id', singleton=True),
    Rule('memory_settings', owner='user_id', singleton=True),
    Rule('theme_settings', owner='user_id', singleton=True),
    # A chat's pictures and the files its agents made: what they are goes
    # everywhere the chat does; the files themselves are fetched from a device
    # that has them when they are opened (devices/files.py). A thumbnail is
    # made by each device for itself. A task run's pictures stay with the run.
    Rule('artifacts', owner='user_id', local=frozenset({'thumbnail_storage_key'}), skip_if=('run_id',),
         parent=('sessions', 'session_id'), copies=True),
    # Artifact pages, versions, comments, and page KV data: sharing/public flags
    # stay local to each install (audience differs per server), consents and
    # run-result claims stay per-device, and raw workspace ArtifactFile refs stay
    # local. Pages sync when their chat syncs, when a task owns them (without a
    # chat), or when standalone.
    Rule('artifact_pages', owner='owner_id',
         local=frozenset({'shared_with', 'public', 'public_token', 'share_version', 'share_version_id'}),
         parents=(('sessions', 'session_id'), ('tasks', 'task_id')), allow_orphan=True,
         copies=True, atomic=(PAGE_HEAD,)),
    Rule('artifact_versions', parent=('artifact_pages', 'page_id'),
         local=frozenset({'run_id'}), device_defaults=('made_on',),
         copies=True, refresh=(('sha256',), ())),
    Rule('artifact_comments', parent=('artifact_pages', 'page_id'),
         local=frozenset({'sent_to_agent'})),
    Rule('artifact_data', parent=('artifact_pages', 'page_id'),
         optional_owner='user_id', match=('page_id', 'user_id', 'key')),
    # Each device keeps its own copy (stored, storage_key, thumb_key); a
    # paired PC's id is this install's. ``path`` is where the file is on the
    # device that made it (``made_on``), meaningless anywhere else: another
    # device only ever fetches it from there. Task deliverables sync only when
    # shared or shown; unshared task shelf clutter stays local.
    Rule('produced_files', owner='owner_id',
         local=frozenset({'stored', 'storage_key', 'thumb_key', 'device_id', 'info_json', 'path'}),
         device_defaults=('made_on',),
         parents=(('sessions', 'session_id'), ('tasks', 'task_id')),
         sync_when=_produced_file_syncs, copies=True,
         refresh=(('mtime', 'size_bytes', 'made_on', 'sha256'),
                  (('stored', 0), ('storage_key', ''), ('thumb_key', ''), ('info_json', '')))),
    # Tasks and their triggers: every device lists them; the task's home
    # device runs it (devices/homes.py). Its paired PC and its process are
    # this install's; an API key it reports with is too.
    Rule('tasks', owner='owner_id', local=frozenset({'pid', 'computer', 'status', 'results', 'callback_url', 'callback_key_id',
                                                     'pre_check_last_skipped_at', 'pre_check_last_status'}),
         device_defaults=('home_device', 'automation_budget_device'), atomic=(SCHEDULE, WAKE, LAST_RUN)),
    Rule('task_triggers', owner='owner_id', local=frozenset({'pending_secret', 'pending_secret_until', 'credential_name'}),
         device_defaults=('source_device',), atomic=(TRIGGER_AUTHORITY,)),
    Rule('task_callback_receipts', owner='owner_id', local=frozenset({'lease_token', 'retry_at', 'attempts'})),
    Rule('proactivity_settings', owner='user_id', singleton=True, local=frozenset({'mail_cursor'})),
    Rule('proactivity_days', owner='user_id', device_defaults=('device_id',)),
    Rule('reviewed_sources', owner='user_id', match=('source_kind', 'source_id'),
         local=frozenset({'title', 'outcome', 'run_id'})),
    # Saved sign-ins, sealed for the group on the way (devices/sealed.py). One
    # kept on this device only never leaves it; when it was used last is the
    # device's own. Two devices that saved one by the same name end with one.
    Rule('credentials', owner='owner_id', sealed=frozenset({'secret'}), local=frozenset({'last_used_at'}),
         match=('name',), skip_if=('device_only',)),
    # Provider keys of Settings › Models and keys (devices/provider_keys.py).
    Rule('shared_provider_keys', owner='owner_id', sealed=frozenset({'secret'}), match=('provider',)),
)}


def rule(table: str) -> Rule | None:
    return RULES.get(table)


# Tables that only carry things to the current group (provider keys, whose
# real home is provider_keys.json): emptied when the device leaves it, so
# nothing of one group's reaches the next.
GROUP_ONLY_TABLES = ('shared_provider_keys',)
