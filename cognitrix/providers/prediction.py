"""Predicted Outputs support for OpenAI Chat Completions whole-file rewrites.

When regenerating an artifact or rewriting a file with mostly unchanged content,
callers can bind the prior content via ``with_predicted_output(content)``. On
supported official OpenAI Chat Completions models (``gpt-4o``, ``gpt-4o-mini``,
``gpt-4.1*``) without tools, ``base.py`` attaches ``prediction`` to the request
so matching tokens are served much faster.
"""
from __future__ import annotations

import re
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

from cognitrix.app_settings import get as app_setting

MAX_PREDICTION_CHARS = 200_000

turn_prediction_content: ContextVar[str | None] = ContextVar(
    'turn_prediction_content', default=None
)

_UNSUPPORTED_MODEL_PARTS = frozenset({'audio', 'realtime', 'transcribe', 'tts', 'search'})
_SUPPORTED_GPT4O = re.compile(r'^gpt-4o(?:-mini)?(?:-\d{4}-\d{2}-\d{2}|-latest)?$')
_SUPPORTED_GPT41 = re.compile(r'^gpt-4\.1(?:-(?:mini|nano))?(?:-\d{4}-\d{2}-\d{2}|-latest)?$')


def enabled() -> bool:
    """True unless Predicted Outputs are explicitly disabled in app settings."""
    raw = str(app_setting('COGNITRIX_PREDICTED_OUTPUTS', 'true') or '').strip().lower()
    return raw not in ('0', 'false', 'no', 'off')


@contextmanager
def with_predicted_output(content: str | None) -> Iterator[None]:
    """Bind ``content`` as the predicted output for the active turn/scope."""
    value = content if isinstance(content, str) and content else None
    token = turn_prediction_content.set(value)
    try:
        yield
    finally:
        turn_prediction_content.reset(token)


def supports_predicted_outputs(
    provider: str | None,
    model: str | None,
    *,
    has_tools: bool = False,
) -> bool:
    """True when ``provider`` + ``model`` supports OpenAI Predicted Outputs.

    Predicted Outputs is only available on OpenAI Chat Completions for
    ``gpt-4o``, ``gpt-4o-mini``, and ``gpt-4.1*`` when no tools are attached.
    """
    if has_tools:
        return False
    if str(provider or '').strip().lower() != 'openai':
        return False
    name = str(model or '').strip().lower()
    if not name or '/' in name:
        return False
    if any(part in _UNSUPPORTED_MODEL_PARTS for part in re.split(r'[-_.:]+', name)):
        return False
    return bool(_SUPPORTED_GPT4O.match(name) or _SUPPORTED_GPT41.match(name))


def build_prediction_param(content: str | None) -> dict[str, str] | None:
    """Build OpenAI's ``prediction`` request payload, or None if invalid/too large."""
    if not isinstance(content, str) or not content.strip():
        return None
    if len(content) > MAX_PREDICTION_CHARS:
        return None
    return {'type': 'content', 'content': content}


def active_prediction_param(llm: Any, *, has_tools: bool = False) -> dict[str, str] | None:
    """Return the ``prediction`` payload for the active turn if eligible, else None."""
    if not enabled():
        return None
    content = turn_prediction_content.get()
    if not content:
        return None
    if not supports_predicted_outputs(
        getattr(llm, 'provider', ''),
        getattr(llm, 'model', ''),
        has_tools=has_tools,
    ):
        return None
    return build_prediction_param(content)
