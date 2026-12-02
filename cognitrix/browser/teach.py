"""Teach a task from the person's own browser.

The extension records what the person does in one tab (clicks, what they
type, Enter, pages that open) and sends the steps when they press Done. They
have the shape the sandbox recorder makes (computer/sandbox/recorder.py), so
the same drafting code (skills/teach.py) writes the skill. Passwords and card
numbers never leave the browser: the extension records ``{password}`` there.
"""
from __future__ import annotations

from typing import Any

MAX_STEPS = 400
_KINDS = ('click', 'type', 'key', 'window_opened')
_KEYS = ('Enter', 'Escape')

NOTE = ("This was shown in the person's own web browser, not on a desktop: each step's app is the site and its "
        'window is the page title. The agent repeats it in a browser tab with the same window tools (open_app with '
        'a web address opens a tab). Where the person was already signed in, the agent is too when it works in '
        'their browser.')


def _text(value: Any, limit: int) -> str:
    return ' '.join(str(value or '').split())[:limit]


def clean_steps(steps: Any) -> list[dict[str, Any]]:
    """Only the fields a step may have, as plain short text. Anything else is dropped."""
    out: list[dict[str, Any]] = []
    for raw in steps if isinstance(steps, list) else []:
        if not isinstance(raw, dict) or raw.get('kind') not in _KINDS:
            continue
        step: dict[str, Any] = {'kind': raw['kind'], 'app': _text(raw.get('app'), 120), 'window': _text(raw.get('window'), 120)}
        if raw['kind'] in ('click', 'type'):
            step['target'] = _text(raw.get('target'), 160)
        if raw['kind'] == 'type':
            step['text'] = _text(raw.get('text'), 300)
        if raw['kind'] == 'key':
            if raw.get('keys') not in _KEYS:
                continue
            step['keys'] = raw['keys']
        out.append(step)
        if len(out) >= MAX_STEPS:
            break
    return out
