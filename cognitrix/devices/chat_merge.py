"""A chat saved from memory keeps messages that reached it meanwhile.

A chat turn holds the chat's messages in memory for as long as it runs and
saves them whole at each checkpoint. When this device is in a device group,
another device's message can land in the stored chat during that time; saving
the older in-memory copy over it would drop the message, and the other
devices would read the dropped message as a rewind.

So while syncing is on, a whole-chat save first reads what is stored and keeps
every stored message that the saving copy never saw (it is neither in the copy
nor among the messages the copy started from). A message the copy did see and
left out was removed on purpose (a rewind, a clear, an edit, compaction) and
stays removed.
"""
from __future__ import annotations

import hashlib
import json
from typing import Any

_on = False


def set_active(on: bool) -> None:
    global _on
    _on = bool(on)


def active() -> bool:
    return _on


def item_hash(item: Any) -> str:
    text = json.dumps(item, sort_keys=True, separators=(',', ':'), ensure_ascii=False, default=str)
    return hashlib.sha256(text.encode('utf-8')).hexdigest()[:16]


def seen_hashes(chat: Any) -> set[str]:
    return {item_hash(m) for m in chat} if isinstance(chat, list) else set()


def keep_arrived(stored: Any, mine: list, seen: set[str]) -> list | None:
    """``mine`` with the stored messages it never saw put back where they
    stand in ``stored`` (after the nearest earlier message both have, or at
    the end). None when there is nothing to put back."""
    if not isinstance(stored, list) or not stored:
        return None
    have = {item_hash(m) for m in mine}
    arrived = [i for i, m in enumerate(stored) if item_hash(m) not in have and item_hash(m) not in seen]
    if not arrived:
        return None
    out = list(mine)
    hashes = [item_hash(m) for m in out]
    for i in arrived:
        item = stored[i]
        at = len(out)
        for j in range(i - 1, -1, -1):
            prev = item_hash(stored[j])
            if prev in hashes:
                at = len(hashes) - hashes[::-1].index(prev)
                break
        out.insert(at, item)
        hashes.insert(at, item_hash(item))
    return out
