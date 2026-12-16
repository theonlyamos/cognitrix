"""What the changes view keeps between turns.

``FileChange``: a file an agent wrote, edited or deleted on this machine or on
a paired PC, with its text from before the chat first touched it and after its
latest change. Write and Edit record their own changes (record.py); the
chat's folders are also compared with their baseline after every turn
(snapshots.py), which finds what shell commands and coding agent CLIs
changed. (Changes in the sandbox are read from the sandbox's own copy, so
they have no rows here.)

``FileReview``: the hunks the person accepted, for any kind of change.
"""
from typing import Any

from cognitrix.db import Model

LOCAL = 'local'
PC = 'pc'
SANDBOX = 'sandbox'
MAX_STORED_TEXT = 400_000


def _sanitize_bodies(
    before: Any,
    after: Any,
    binary: bool,
    too_big: bool,
) -> tuple[str, str, bool, bool]:
    before_s = before if isinstance(before, str) else ''
    after_s = after if isinstance(after, str) else ''
    is_binary = bool(binary) or ('\x00' in before_s[:8192]) or ('\x00' in after_s[:8192])
    is_too_big = bool(too_big) or (len(before_s) > MAX_STORED_TEXT) or (len(after_s) > MAX_STORED_TEXT)
    if is_binary or is_too_big:
        return '', '', is_binary, is_too_big
    return before_s, after_s, False, False


class FileChange(Model):
    session_id: str
    user_id: str = ''
    agent_id: str = ''
    task_id: str = ''
    location: str = LOCAL
    """'local' (the machine Cognitrix runs on) or 'pc' (a paired PC)."""
    device_id: str = ''
    path: str
    """The file's full path where it lives."""
    before: str = ''
    existed: bool = True
    """False when the chat created the file."""
    after: str = ''
    deleted: bool = False
    """The file is gone (``after`` is empty)."""
    binary: bool = False
    too_big: bool = False
    """Changed, but the texts are too big (or weren't kept) to show line by line."""
    updated: str = ''

    async def save(self):
        self.before, self.after, self.binary, self.too_big = _sanitize_bodies(
            self.before, self.after, self.binary, self.too_big
        )
        return await super().save()

    @classmethod
    async def update_one(cls, conditions: dict[str, Any], data: dict[str, Any]) -> int:
        patch = dict(data)
        has_before = 'before' in patch
        has_after = 'after' in patch
        before_val = patch.get('before', '') if has_before else ''
        after_val = patch.get('after', '') if has_after else ''
        before_s = before_val if isinstance(before_val, str) else ''
        after_s = after_val if isinstance(after_val, str) else ''
        is_binary = bool(patch.get('binary', False)) or ('\x00' in before_s[:8192]) or ('\x00' in after_s[:8192])
        is_too_big = (
            bool(patch.get('too_big', False))
            or (len(before_s) > MAX_STORED_TEXT)
            or (len(after_s) > MAX_STORED_TEXT)
        )
        if is_binary or is_too_big:
            # Never wipe an existing `before` body on update unless the caller
            # is explicitly writing `before` (which itself must stay sanitized).
            if has_before:
                patch['before'] = ''
            patch['after'] = ''
            if is_binary:
                patch['binary'] = True
            if is_too_big:
                patch['too_big'] = True
        else:
            if has_before:
                patch['before'] = before_s
            if has_after:
                patch['after'] = after_s
        return await super().update_one(conditions, patch)


class FileReview(Model):
    session_id: str
    key: str
    """'<source key>|<path>'."""
    accepted: str = ''
    """Comma separated hunk ids."""


MODELS = (FileChange, FileReview)
