"""Action pacing profiles for background computer use.

Controls change-detection settle timing, batch plan step limits, and
post-action observation screenshot size. Sandbox-safe: reads configuration only
through ``cognitrix.computer._app_setting.app_setting``.
"""
from __future__ import annotations

import contextvars
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

from cognitrix.computer._app_setting import app_setting

PACING_SETTING = 'COGNITRIX_ACTION_PACING'
DEFAULT_PACING = 'balanced'


@dataclass(frozen=True)
class PacingProfile:
    """Timing and batching parameters for one computer-use pacing tier."""

    name: str
    settle_poll_ms: int
    settle_stable_ms: int
    settle_timeout_ms: int
    max_batch_steps: int
    observe_max_dim: int = 800

    @property
    def settle_poll_s(self) -> float:
        return self.settle_poll_ms / 1000.0

    @property
    def settle_stable_s(self) -> float:
        return self.settle_stable_ms / 1000.0

    @property
    def settle_timeout_s(self) -> float:
        return self.settle_timeout_ms / 1000.0


DELIBERATE = PacingProfile(
    name='deliberate',
    settle_poll_ms=100,
    settle_stable_ms=450,
    settle_timeout_ms=2500,
    max_batch_steps=4,
    observe_max_dim=960,
)
BALANCED = PacingProfile(
    name='balanced',
    settle_poll_ms=60,
    settle_stable_ms=220,
    settle_timeout_ms=1500,
    max_batch_steps=8,
    observe_max_dim=800,
)
FAST = PacingProfile(
    name='fast',
    settle_poll_ms=35,
    settle_stable_ms=100,
    settle_timeout_ms=800,
    max_batch_steps=12,
    observe_max_dim=640,
)

PROFILES: dict[str, PacingProfile] = {
    'deliberate': DELIBERATE,
    'balanced': BALANCED,
    'fast': FAST,
}
PACING_NAMES: tuple[str, ...] = tuple(PROFILES.keys())

turn_action_pacing: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    'turn_action_pacing', default=None
)


def normalize_pacing(val: Any) -> str:
    """Normalize a pacing name or profile into one of deliberate/balanced/fast."""
    if isinstance(val, PacingProfile):
        name = val.name.strip().lower()
        return name if name in PROFILES else DEFAULT_PACING
    if val is None:
        return DEFAULT_PACING
    text = str(val).strip().lower()
    return text if text in PROFILES else DEFAULT_PACING


def current_pacing(override: str | PacingProfile | None = None) -> PacingProfile:
    """Resolve the active pacing profile.

    Precedence: explicit ``override`` -> ``turn_action_pacing`` ContextVar ->
    ``app_setting('COGNITRIX_ACTION_PACING', 'balanced')``.
    """
    if isinstance(override, PacingProfile):
        return override
    if override is not None and str(override).strip():
        return PROFILES[normalize_pacing(override)]
    turn_val = turn_action_pacing.get()
    if turn_val is not None and str(turn_val).strip():
        return PROFILES[normalize_pacing(turn_val)]
    configured = app_setting(PACING_SETTING, DEFAULT_PACING)
    return PROFILES[normalize_pacing(configured)]


@contextmanager
def use_pacing(pacing: str | PacingProfile | None) -> Iterator[PacingProfile]:
    """Temporarily bind ``turn_action_pacing`` for the current context."""
    name = None if pacing is None else normalize_pacing(pacing)
    token = turn_action_pacing.set(name)
    try:
        yield current_pacing(pacing if isinstance(pacing, PacingProfile) else None)
    finally:
        turn_action_pacing.reset(token)


__all__ = [
    'BALANCED',
    'DEFAULT_PACING',
    'DELIBERATE',
    'FAST',
    'PACING_NAMES',
    'PACING_SETTING',
    'PROFILES',
    'PacingProfile',
    'current_pacing',
    'normalize_pacing',
    'turn_action_pacing',
    'use_pacing',
]
