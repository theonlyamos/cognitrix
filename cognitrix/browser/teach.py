"""Teach a task from the person's own browser.

The extension records what the person does in one tab (clicks, what they
type, Enter, pages that open) and sends the steps when they press Done. They
have the shape the sandbox recorder makes (computer/sandbox/recorder.py), so
the same drafting code (skills/teach.py) writes the skill. Passwords and card
numbers never leave the browser: the extension records ``{password}`` there.
"""
from __future__ import annotations

import re
from typing import Any

MAX_STEPS = 400
_KINDS = ('click', 'type', 'key', 'window_opened')
_KEYS = ('Enter', 'Escape')

NOTE = ("This was shown in the person's own web browser, not on a desktop: each step's app is the site and its "
        'window is the page title. The agent repeats it in a browser tab with the same window tools (open_app with '
        'a web address opens a tab). Where the person was already signed in, the agent is too when it works in '
        'their browser.')


SECRET = '{password}'
# A card or account number: the extension leaves these out, and so does the
# server, whatever sent the steps.
_LONG_NUMBER = re.compile(r'(?<!\d)(?:\d[ -]?){12,18}\d(?!\d)')


def _text(value: Any, limit: int) -> str:
    return ' '.join(str(value or '').split())[:limit]


def _typed(value: Any) -> str:
    text = _text(value, 300)
    return SECRET if _LONG_NUMBER.search(text) else text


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
            step['text'] = _typed(raw.get('text'))
        if raw['kind'] == 'key':
            if raw.get('keys') not in _KEYS:
                continue
            step['keys'] = raw['keys']
        out.append(step)
        if len(out) >= MAX_STEPS:
            break
    return out


def fallback_skill(steps: list[dict], title: str = '', note: str = '') -> tuple[str, str, str]:
    """A skill written straight from steps shown in a browser, without a model.
    It always fits: a long demonstration keeps as many steps as there is room for."""
    from cognitrix.skills.drafts import BODY_MAX, clean, slug
    from cognitrix.skills.teach import steps_as_text

    name = slug(title) or 'taught-task'
    if len(name.split('-')) < 2:
        name = slug(f'{name}-task')
    description = (f'Repeat the task the person showed in their browser: {title.strip()}' if title.strip()
                   else 'Repeat a task the person showed in their browser.')[:200]
    head = ['## When to use', description, '']
    if note.strip():
        head += ['## Notes from the person', note.strip()[:2000], '']
    head += [
        '## Steps',
        "Do these in a tab of the person's browser. Open the page with open_app and its web address. Before each "
        'step, use look_at_window and pick the control by its name.',
        '',
    ]
    tail = [
        '',
        '## Ask first',
        'The person is signed in on the sites they use in their own browser, so do not type sign-in details. '
        'Where a password was typed, or the site asks to sign in, stop and tell the person so they can do it. '
        'A step that pays, orders or deletes asks them by itself.',
    ]
    room = BODY_MAX - len('\n'.join(head + tail)) - 80
    listed = steps_as_text(steps)
    if len(listed) > room:
        listed = listed[:room].rsplit('\n', 1)[0] + '\n(more steps were shown than fit here: finish the task the same way)'
    return clean(name, description, '\n'.join(head + [listed] + tail))
