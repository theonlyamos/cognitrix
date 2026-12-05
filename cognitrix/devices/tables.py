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
- ``match``: columns that mean two rows are the same thing (the starter
  agents every install makes). Matching rows become one when devices meet.

Tables not listed here stay on their device. Phase 1 covers agents, teams,
projects, personal skills, chats, memory and the settings below; tasks,
apps, artifacts, files and keys come in later phases.
"""
from __future__ import annotations

from dataclasses import dataclass, field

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


DEVICES_TABLE = 'syncdevices'

RULES: dict[str, Rule] = {r.table: r for r in (
    # The group's devices themselves: who may connect, and how to reach them.
    Rule(DEVICES_TABLE),
    Rule('agents', owner='owner_id', ownerless=True,
         local=frozenset({'folders', 'websocket', 'inbox', 'notification_callbacks', 'response_list'}),
         match=('name', 'system_prompt')),
    Rule('teams', owner='owner_id', ownerless=True),
    Rule('projects', owner='user_id', local=frozenset({'folders', 'pc_folders', 'computer'})),
    Rule('personalskills', owner='user_id'),
    Rule('sessions', owner='user_id', local=frozenset({'folders', 'pid', 'computer'}),
         lists=frozenset({'chat'})),
    Rule('chatindexes', owner='user_id', match=('session_id',)),
    Rule('memories', owner='user_id'),
    Rule('memorycards', owner='user_id'),
    Rule('memorychanges', owner='user_id'),
    Rule('memoryprofiles', owner='user_id', singleton=True),
    Rule('memorysetting', owner='user_id', singleton=True),
    Rule('themesetting', owner='user_id', singleton=True),
)}


def rule(table: str) -> Rule | None:
    return RULES.get(table)
