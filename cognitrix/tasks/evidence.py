"""What a task step really did on a screen or in a browser tab.

The step reviewer and a retry both need to know which actions happened, and
what the page looked like afterwards. The agent's own account is not evidence,
and neither is "the tool call completed": a click that was refused, or one that
only answered with advice, completes too. So every window tool call is noted
here where all tool calls pass (the tool wrapper), with what it did:

- ``acted``: it changed something (clicked, typed, opened a page, ran a script)
- ``read``: it only looked
- ``refused``: it did not run (not allowed, needs the person's OK, failed)
- ``none``: it ran and changed nothing (it answered with what to do instead)
- ``unknown``: it may have changed something, and nothing says whether it did
  (an older browser companion does not say what its calls did)

What a call answered is kept for the reviewer, which is another model: the
owner's saved credential values are taken out of it first, exactly as they are
taken out of what the acting agent sees (agents/base.py ``_hide_saved_secrets``).

Calls made from inside Run Code or by a coding agent CLI pass the same place,
so they are noted like any other.
"""
from __future__ import annotations

import logging
from collections import deque
from contextvars import ContextVar, Token
from typing import Any

logger = logging.getLogger('cognitrix.log')

ACTED, READ, REFUSED, NONE, UNKNOWN = 'acted', 'read', 'refused', 'none', 'unknown'
EFFECTS = (ACTED, READ, REFUSED, NONE, UNKNOWN)
# Stands in the list of calls for the ones of a very long step that are not kept one by one.
SKIPPED = 'skipped'
WITHHELD = '[not kept: the saved credentials could not be checked against this text]'

# Tools that change what is on a screen or in a tab, and the ones that only look.
SCREEN_ACTIONS = frozenset({
    'open app', 'click element', 'set text', 'click in window', 'type in window',
    'press key in window', 'drag in window', 'mouse button in window', 'key hold in window',
    'manage window', 'clipboard write', 'upload file',
    'run page script', 'run action plan', 'do in window',
})
SCREEN_READS = frozenset({
    'list windows', 'look at window', 'scroll window',
    'move mouse in window', 'clipboard read', 'list monitors', 'wait in window',
})

# One tool result is kept up to this size. The reviewer's own, smaller budget is
# applied when its input is built (cognitrix/tasks/evaluation.py).
KEEP_CHARS = 12_000
# A very long step keeps its first calls and its most recent ones one by one. The ones
# in between are counted, so the end of the step (the Save, the confirmation) is never
# what falls off.
HEAD_CALLS = 40
RECENT_CALLS = 360


def _key(tool_name: Any) -> str:
    return str(tool_name or '').replace('_', ' ').strip().lower()


def is_screen_action(tool_name: Any) -> bool:
    return _key(tool_name) in SCREEN_ACTIONS


def is_screen_tool(tool_name: Any) -> bool:
    key = _key(tool_name)
    return key in SCREEN_ACTIONS or key in SCREEN_READS


def result_of(value: Any) -> tuple[str, bool]:
    """A tool's result as (text, failed). Tools on a computer answer with a structured
    outcome when they fail (the sandbox is off, the window is gone): that status
    decides, not how the text happens to start."""
    outcome = value if hasattr(value, 'status') and hasattr(value, 'error') else getattr(value, 'outcome', None)
    if outcome is not None and hasattr(outcome, 'status'):
        error = getattr(outcome, 'error', None)
        failed = error is not None or str(getattr(outcome, 'status', '')) != 'success'
        text = str(getattr(outcome, 'text', '') or '') or str(getattr(error, 'message', '') or '')
        return text, failed
    content = getattr(value, 'content', value)
    return (content if isinstance(content, str) else str(content if content is not None else '')), False


def effect_of(tool_name: Any, text: Any, said: str | None = None, failed: bool = False) -> str:
    """What a window tool call did. ``failed`` is the tool's own structured status.
    ``said`` is what the place that ran it reported (a linked browser does). Without
    either, the answer's text decides: every refusal in this app starts with "Error"."""
    if failed or str(text or '').lstrip().startswith('Error'):
        return REFUSED
    if said in EFFECTS:
        return said
    return ACTED if is_screen_action(tool_name) else READ


class StepEvidence:
    """The window tool calls of one attempt at a step, in order."""

    def __init__(self) -> None:
        self._head: list[dict[str, Any]] = []
        self._recent: deque[dict[str, Any]] = deque()
        self._skipped = 0
        self._skipped_by_effect: dict[str, dict[str, int]] = {}
        self.total = 0

    def note(self, tool_name: Any, text: Any, said: str | None = None, failed: bool = False) -> None:
        if not is_screen_tool(tool_name):
            return
        returned = str(text or '')
        if len(returned) > KEEP_CHARS:
            # The end of a look at a page is the page's own text: keep both ends.
            returned = returned[:KEEP_CHARS // 3] + '\n[... cut ...]\n' + returned[-(KEEP_CHARS * 2 // 3):]
        entry = {
            'tool': str(tool_name).replace('_', ' ').strip(),
            'effect': effect_of(tool_name, text, said, failed),
            'returned': returned,
        }
        self.total += 1
        if len(self._head) < HEAD_CALLS:
            self._head.append(entry)
            return
        if len(self._recent) >= RECENT_CALLS:
            old = self._recent.popleft()
            self._skipped += 1
            by_tool = self._skipped_by_effect.setdefault(old['effect'], {})
            by_tool[old['tool']] = by_tool.get(old['tool'], 0) + 1
        self._recent.append(entry)

    @property
    def calls(self) -> list[dict[str, Any]]:
        """The calls in order. In a very long step the middle is one entry that counts
        what is not listed (``effect`` 'skipped', ``counts`` by effect and tool)."""
        out = list(self._head)
        if self._skipped:
            out.append({'tool': '', 'effect': SKIPPED, 'returned': '', 'skipped': self._skipped,
                        'counts': {effect: dict(by_tool) for effect, by_tool in self._skipped_by_effect.items()}})
        out.extend(self._recent)
        return out

    @property
    def actions(self) -> list[str]:
        """The names of the listed calls that changed something, in order."""
        return [call['tool'] for call in self.calls if call['effect'] == ACTED]


_CURRENT: ContextVar[StepEvidence | None] = ContextVar('cognitrix_step_evidence', default=None)
# What the place that ran the current tool call said it did (see ``report``).
_SAID: ContextVar[dict[str, str] | None] = ContextVar('cognitrix_step_evidence_said', default=None)


def current() -> StepEvidence | None:
    return _CURRENT.get()


def enter(evidence: StepEvidence | None) -> Token:
    return _CURRENT.set(evidence)


def leave(token: Token) -> None:
    _CURRENT.reset(token)


def listen() -> tuple[dict[str, str], Token]:
    """Before running a tool: a place for whoever runs it to say what it did."""
    slot: dict[str, str] = {}
    return slot, _SAID.set(slot)


def report(effect: str) -> None:
    """Called by whoever ran the tool (a linked browser's answer says what happened)."""
    slot = _SAID.get()
    if slot is not None and effect in EFFECTS:
        slot['effect'] = effect


def heard(slot: dict[str, str], token: Token) -> str | None:
    _SAID.reset(token)
    return slot.get('effect')


async def scrub(text: str) -> str:
    """``text`` without the owner's saved credential values. When they cannot be
    looked up, nothing of the text is kept: the reviewer does without it."""
    from cognitrix.credentials import redact, redaction_map_for
    from cognitrix.tools.utils import current_execution_context

    owner = current_execution_context().user_id
    if not owner or not text:
        return text
    try:
        secrets_map = await redaction_map_for(str(owner))
    except Exception:
        logger.exception('Could not load saved credentials to scrub step evidence')
        return WITHHELD
    return redact(text, secrets_map) if secrets_map else text


async def note(tool_name: Any, result: Any, said: str | None = None) -> None:
    """Note a window tool call of the step that is running, if one is. ``result`` is
    what the tool returned (text, or a structured outcome)."""
    evidence = _CURRENT.get()
    if evidence is None or not is_screen_tool(tool_name):
        return
    text, failed = result_of(result)
    evidence.note(tool_name, await scrub(text), said, failed)
