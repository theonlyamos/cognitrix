"""What syncs between a person's devices, table by table.

Every synced table has a text ``id`` made on the device that created the row
(a uuid, see config._patch_odbms_sqlite), so two devices never hand out the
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
  (incognito chats).

Sharing grants (an agent shared with everyone on a server, a memory shared
with the team) are about the people on one install, so they stay local: the
same flag would mean a different audience on another install.

Tables not listed here stay on their device. Phase 1 covers agents, teams,
projects, personal skills, chats, memory and the settings below; tasks,
apps, artifacts, files and keys come in later phases.
"""
from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import cache
from typing import Any

# Never synced as columns: the id is the row itself, and ``updated_at`` is
# rewritten by a database trigger on every write (odbms makes one per table),
# so it differs per device and would echo every change straight back.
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


@cache
def _starter_patterns() -> tuple[tuple[str, re.Pattern], ...]:
    """Each starter agent's prompt as a pattern: the person's name, which
    differs per install, may be anything."""
    from cognitrix.agents.starter_team import SPECIALISTS
    from cognitrix.agents.templates import default_assistant_prompt

    mark = '\x00NAME\x00'
    out = [('assistant', default_assistant_prompt(mark))]
    out += [(s.key, s.render(mark)) for s in SPECIALISTS]
    return tuple((key, re.compile(re.escape(text).replace(re.escape(mark), '.{1,80}?'), re.S))
                 for key, text in out)


def starter_key(row: dict[str, Any]) -> str:
    """'<starter>:<name>' for an agent still exactly as a starter template
    made it, else ''."""
    prompt, name = row.get('system_prompt'), row.get('name')
    if not isinstance(prompt, str) or not isinstance(name, str) or not name:
        return ''
    try:
        patterns = _starter_patterns()
    except Exception:  # noqa: BLE001 - templates not importable: never match
        return ''
    for key, pattern in patterns:
        if pattern.fullmatch(prompt):
            return f'{key}:{name}'
    return ''


# Columns, in any table on the device (synced or not), that hold an agent's
# id: a single id, or a JSON list of ids. When the starter agents of two
# devices become one, these are pointed at the kept id; free text never is.
AGENT_REF_COLUMNS = frozenset({'agent_id', 'leader_id', 'standing_agent_id'})
AGENT_REF_LISTS = frozenset({'assigned_agents', 'agents', 'allowed_agents'})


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
    this install's server holds (Settings › Models and keys, a saved key): that
    key belongs to whoever runs this install, and the other device uses its
    own. A key the person typed for the agent goes along."""
    if table != 'agents' or column != 'llm' or not isinstance(value, str) or 'api_key' not in value:
        return value
    try:
        llm = json.loads(value)
    except ValueError:
        return value
    if not isinstance(llm, dict) or not llm.get('api_key'):
        return value
    key = str(llm['api_key'])
    if key in _server_keys(str(llm.get('provider') or '')):
        llm.pop('api_key')
        return json.dumps(llm)
    return value


def _server_keys(provider: str) -> set[str]:
    keys: set[str] = set()
    try:
        from cognitrix.config import settings

        keys.add(settings.get_api_key(provider))
    except Exception:  # noqa: BLE001
        pass
    try:
        from cognitrix.providers.saved_keys import get_saved_key

        keys.add(get_saved_key(provider))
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

RULES: dict[str, Rule] = {r.table: r for r in (
    # The group's devices themselves: who may connect, and how to reach them.
    Rule(DEVICES_TABLE),
    Rule('agents', owner='owner_id', ownerless=True,
         local=frozenset({'folders', 'websocket', 'inbox', 'notification_callbacks', 'response_list',
                          'shared_with'}),
         match_key=starter_key),
    Rule('teams', owner='owner_id', ownerless=True),
    Rule('projects', owner='user_id', local=frozenset({'folders', 'pc_folders', 'computer'})),
    Rule('personalskills', owner='user_id'),
    Rule('sessions', owner='user_id', local=frozenset({'folders', 'pid', 'computer'}),
         lists=frozenset({'chat'}), skip_if=('incognito',)),
    Rule('chatindexes', owner='user_id', match=('session_id',), skip_if=('incognito',)),
    Rule('memories', owner='user_id', local=frozenset({'shared'})),
    Rule('memorycards', owner='user_id'),
    Rule('memorychanges', owner='user_id'),
    Rule('memoryprofiles', owner='user_id', singleton=True),
    Rule('memorysetting', owner='user_id', singleton=True),
    Rule('themesetting', owner='user_id', singleton=True),
)}


def rule(table: str) -> Rule | None:
    return RULES.get(table)
