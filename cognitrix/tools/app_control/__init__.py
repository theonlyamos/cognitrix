"""App self-control tools for the main assistant.

All six tools share ``category='app_control'``, ``retryable=False``, and
``max_attempts=1``, are granted to the main assistant via
``cognitrix.agents.templates._grants()``, and are excluded from swarm workers
and delegated/external turns by ``cognitrix.app_control.guard``.
"""
from __future__ import annotations

from cognitrix.tools.app_control.connections_tool import (
    manage_connections,
    register_restorers as register_connections_restorers,
)
from cognitrix.tools.app_control.settings_tool import (
    manage_settings,
    register_restorers as register_settings_restorers,
)
from cognitrix.tools.app_control.skills_tool import (
    manage_skills,
    register_restorers as register_skills_restorers,
)
from cognitrix.tools.app_control.system_tool import (
    manage_system,
    register_restorers as register_system_restorers,
)
from cognitrix.tools.app_control.ui_tool import (
    manage_app_ui,
    register_restorers as register_ui_restorers,
)
from cognitrix.tools.app_control.usage_tool import (
    manage_usage,
    register_restorers as register_usage_restorers,
)

TOOL_NAMES: tuple[str, ...] = (
    'manage_settings',
    'manage_usage',
    'manage_connections',
    'manage_skills',
    'manage_app_ui',
    'manage_system',
)


def register_restorers() -> None:
    """Register all app-control domain undo restorers and live state readers."""
    register_settings_restorers()
    register_usage_restorers()
    register_connections_restorers()
    register_skills_restorers()
    register_system_restorers()
    register_ui_restorers()


__all__ = [
    'TOOL_NAMES',
    'manage_settings',
    'manage_usage',
    'manage_connections',
    'manage_skills',
    'manage_app_ui',
    'manage_system',
    'register_restorers',
]
