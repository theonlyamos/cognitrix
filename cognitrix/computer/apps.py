"""Per-app answers for background computer use: "always allow agents to work
in Notepad", "never in Outlook". No answer means the person is asked.

The answer belongs to a person, not an agent, and only covers actions that
stay in the background. An action that takes over the screen always asks.
"""
from __future__ import annotations

import logging
import re
from typing import Any

logger = logging.getLogger('cognitrix.log')

LEVELS = ('allow', 'ask', 'deny')
LOCAL_USER = 'local'  # the CLI, where nobody is signed in

# Window tools that press, type or change something in an app.
ACTION_TOOLS = frozenset({
    'click_element', 'set_text', 'click_in_window', 'type_in_window', 'press_key_in_window',
    'move_mouse_in_window', 'drag_in_window', 'mouse_button_in_window', 'key_hold_in_window',
    'manage_window',
    'run_action_plan', 'do_in_window',
})


def _tool_key(name: Any) -> str:
    return re.sub(r'[\s\-_]+', '_', str(name or '').strip()).lower()


def app_key(app: Any) -> str:
    return str(app or '').strip().lower()


def app_label(app: Any) -> str:
    """'notepad.exe' -> 'Notepad'."""
    name = re.sub(r'\.(exe|app)$', '', app_key(app))
    return name[:1].upper() + name[1:] if name else 'this app'


def _truthy_flag(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    if isinstance(value, (int, float)):
        return bool(value)
    return str(value).strip().lower() in ('true', '1', 'yes')


_NAV_WINDOW_ACTIONS = frozenset({'navigate', 'back', 'forward', 'reload'})


def uses_screen_param(params: dict | None) -> bool:
    """True when a window tool call requests real-screen input either via
    top-level ``use_screen``, a ``manage_window`` navigation action, or on any
    step dict inside ``params.get('steps')``."""
    if not isinstance(params, dict):
        return False
    if _truthy_flag(params.get('use_screen')):
        return True
    if str(params.get('action') or '').strip().lower() in _NAV_WINDOW_ACTIONS:
        return True
    steps = params.get('steps')
    if isinstance(steps, (list, tuple)):
        for step in steps:
            if isinstance(step, dict):
                if _truthy_flag(step.get('use_screen')):
                    return True
                if str(step.get('action') or '').strip().lower() == 'manage_window':
                    sub = str(
                        step.get('window_action')
                        or step.get('sub_action')
                        or step.get('name')
                        or step.get('text')
                        or ''
                    ).strip().lower()
                    if sub in _NAV_WINDOW_ACTIONS:
                        return True
            else:
                if _truthy_flag(getattr(step, 'use_screen', False)):
                    return True
                if str(getattr(step, 'action', '') or '').strip().lower() == 'manage_window':
                    sub = str(
                        getattr(step, 'window_action', None)
                        or getattr(step, 'name', None)
                        or getattr(step, 'text', None)
                        or ''
                    ).strip().lower()
                    if sub in _NAV_WINDOW_ACTIONS:
                        return True
    return False


def app_of_call(tool_name: Any, params: dict | None) -> str | None:
    """The app a background window action would act in, or None when the call
    isn't one, takes over the screen, or the window can't be found."""
    params = params if isinstance(params, dict) else {}
    if uses_screen_param(params):
        return None
    window = window_of_call(tool_name, params)
    return app_key(getattr(window, 'app', '')) or None


def window_of_call(tool_name: Any, params: dict | None) -> Any:
    """The person's-computer window a window action acts in (background or
    with the screen), or None."""
    if _tool_key(tool_name) not in ACTION_TOOLS:
        return None
    params = params if isinstance(params, dict) else {}
    from cognitrix.computer import PERSON, which_computer
    from cognitrix.computer.sandbox.client import sandbox_mode

    if sandbox_mode() and which_computer(params.get('computer')) != PERSON:
        return None  # the sandbox isn't the person's computer
    try:
        from cognitrix.computer import get_driver

        return get_driver().backend.window(int(params.get('window_id')))
    except Exception:
        return None


async def _rows(user_key: str, app: str | None = None) -> list:
    from cognitrix.models.computer_app import ComputerAppPermission

    query = {'user_id': str(user_key or LOCAL_USER)}
    if app is not None:
        query['app'] = app_key(app)
    try:
        return list(await ComputerAppPermission.find(query) or [])
    except Exception:
        logger.exception('Could not read computer-use app permissions')
        return []


async def level(user_key: str | None, app: str) -> str:
    """'allow', 'deny' or 'ask' for this person and app."""
    rows = await _rows(user_key or LOCAL_USER, app)
    value = str(getattr(rows[0], 'level', '') or '').lower() if rows else 'ask'
    return value if value in ('allow', 'deny') else 'ask'


async def set_level(user_key: str | None, app: str, value: str) -> None:
    """Save a person's answer for an app; 'ask' forgets it."""
    from cognitrix.models.computer_app import ComputerAppPermission

    value = str(value or '').lower()
    if value not in LEVELS:
        raise ValueError(f"Unknown level '{value}'. Use one of: {', '.join(LEVELS)}")
    app = app_key(app)
    if not app:
        raise ValueError('An app name is required')
    user = str(user_key or LOCAL_USER)
    await ComputerAppPermission.delete_many({'user_id': user, 'app': app})
    if value != 'ask':
        await ComputerAppPermission(user_id=user, app=app, level=value).save()


async def list_levels(user_key: str | None) -> list[dict[str, str]]:
    rows = await _rows(user_key or LOCAL_USER)
    out = [
        {'app': app_key(r.app), 'label': app_label(r.app), 'level': str(r.level).lower()}
        for r in rows if str(getattr(r, 'level', '')).lower() in ('allow', 'deny')
    ]
    return sorted(out, key=lambda r: r['label'].lower())
