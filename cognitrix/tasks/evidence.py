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

Calls made from inside Run Code or by a coding agent CLI pass the same place,
so they are noted like any other.
"""
from __future__ import annotations

from contextvars import ContextVar, Token
from typing import Any

ACTED, READ, REFUSED, NONE = 'acted', 'read', 'refused', 'none'

# Tools that change what is on a screen or in a tab, and the ones that only look.
SCREEN_ACTIONS = frozenset({
    'open app', 'click element', 'set text', 'click in window', 'type in window',
    'press key in window', 'run page script',
})
SCREEN_READS = frozenset({'list windows', 'look at window', 'scroll window'})

# One tool result is kept up to this size. The reviewer's own, smaller budget is
# applied when its input is built (cognitrix/tasks/evaluation.py).
KEEP_CHARS = 12_000
MAX_CALLS = 400


def _key(tool_name: Any) -> str:
    return str(tool_name or '').replace('_', ' ').strip().lower()


def is_screen_action(tool_name: Any) -> bool:
    return _key(tool_name) in SCREEN_ACTIONS


def is_screen_tool(tool_name: Any) -> bool:
    key = _key(tool_name)
    return key in SCREEN_ACTIONS or key in SCREEN_READS


def effect_of(tool_name: Any, text: Any, said: str | None = None) -> str:
    """What a window tool call did. ``said`` is what the place that ran it reported
    (a linked browser does); without it the answer's text decides: every refusal
    and failure in this app starts with "Error"."""
    if str(text or '').lstrip().startswith('Error'):
        return REFUSED
    if said in (ACTED, READ, REFUSED, NONE):
        return said
    return ACTED if is_screen_action(tool_name) else READ


class StepEvidence:
    """The window tool calls of one attempt at a step, in order."""

    def __init__(self) -> None:
        self.calls: list[dict[str, str]] = []

    def note(self, tool_name: Any, text: Any, said: str | None = None) -> None:
        if not is_screen_tool(tool_name) or len(self.calls) >= MAX_CALLS:
            return
        returned = str(text or '')
        if len(returned) > KEEP_CHARS:
            # The end of a look at a page is the page's own text: keep both ends.
            returned = returned[:KEEP_CHARS // 3] + '\n[... cut ...]\n' + returned[-(KEEP_CHARS * 2 // 3):]
        self.calls.append({
            'tool': str(tool_name).replace('_', ' ').strip(),
            'effect': effect_of(tool_name, text, said),
            'returned': returned,
        })

    @property
    def actions(self) -> list[str]:
        """The names of the calls that changed something, in order."""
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
    if slot is not None and effect in (ACTED, READ, REFUSED, NONE):
        slot['effect'] = effect


def heard(slot: dict[str, str], token: Token) -> str | None:
    _SAID.reset(token)
    return slot.get('effect')


def note(tool_name: Any, text: Any, said: str | None = None) -> None:
    evidence = _CURRENT.get()
    if evidence is not None:
        evidence.note(tool_name, text, said)
