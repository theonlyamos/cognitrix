"""Predicted Outputs support for OpenAI Chat Completions whole-file rewrites.

When regenerating an artifact or rewriting a file with mostly unchanged content,
callers can bind the prior content via ``with_predicted_output(content)``. On
supported official OpenAI Chat Completions models (``gpt-4o``, ``gpt-4o-mini``,
``gpt-4.1*``) without tools, ``base.py`` attaches ``prediction`` to the request
so matching tokens are served much faster.
"""
from __future__ import annotations

import re
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

from cognitrix.app_settings import get as app_setting

MAX_PREDICTION_CHARS = 200_000
MIN_PREDICTION_CHARS = 120

turn_prediction_content: ContextVar[str | None] = ContextVar(
    'turn_prediction_content', default=None
)

_UNSUPPORTED_MODEL_PARTS = frozenset({'audio', 'realtime', 'transcribe', 'tts', 'search'})
_SUPPORTED_GPT4O = re.compile(r'^gpt-4o(?:-mini)?(?:-\d{4}-\d{2}-\d{2}|-latest)?$')
_SUPPORTED_GPT41 = re.compile(r'^gpt-4\.1(?:-(?:mini|nano))?(?:-\d{4}-\d{2}-\d{2}|-latest)?$')
_THINK_BLOCK = re.compile(r'<think>.*?(?:</think>|$)\s*', re.DOTALL)
_REWRITE_INTENT_RE = re.compile(
    r'\b(?:'
    r're-?write|edit|refactor|fix|revise|polish|proofread|rephrase|reword|'
    r'reformat|clean\s+up|improve|simplify|shorten|condense|tighten|convert|'
    r'migrate|modify|adjust|tweak|'
    r'update(?!\s+(?:me|us|him|her|them|everyone|the\s+team)\b)'
    r')\b',
    re.I,
)
_NO_REWRITE_RE = re.compile(
    r"\b(?:don't|do\s+not|never|without)\s+"
    r"(?:re-?write|edit|update|refactor|output|reprint|return\s+the\s+whole)\b",
    re.I,
)
_FENCED_BLOCK_RE = re.compile(
    r'(?P<fence>`{3,}|~{3,})[^\n]*\r?\n(?P<body>.*?)\r?\n(?P=fence)[ \t]*(?=\r?\n|$)',
    re.DOTALL,
)
_TAGGED_BLOCK_RE = re.compile(
    r'<(?P<tag>document|doc|file|code|draft|text|article|email|message|content)\b[^>]*>'
    r'\s*\r?\n?(?P<body>.*?)\r?\n?\s*</(?P=tag)>',
    re.DOTALL | re.I,
)
_HR_SPLIT_RE = re.compile(r'\r?\n[ \t]*(?:---+|\*\*\*+|===+)[ \t]*\r?\n')
_COLON_DOC_RE = re.compile(r'^([^\n]{1,300}:)[ \t]*\r?\n\s*(.+)$', re.DOTALL)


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


def _valid_prior_reply(prior_reply: str | None) -> str | None:
    if not isinstance(prior_reply, str):
        return None
    cleaned = _THINK_BLOCK.sub('', prior_reply) if '<think>' in prior_reply else prior_reply
    if not cleaned.strip() or len(cleaned) > MAX_PREDICTION_CHARS:
        return None
    return cleaned


def _message_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for part in content:
            if isinstance(part, str):
                parts.append(part)
            elif isinstance(part, dict) and part.get('type') in ('text', 'input_text'):
                text = part.get('text')
                if isinstance(text, str) and text:
                    parts.append(text)
        return '\n'.join(parts)
    return ''


def _has_rewrite_intent(instruction: str) -> bool:
    if not instruction or _NO_REWRITE_RE.search(instruction):
        return False
    return bool(_REWRITE_INTENT_RE.search(instruction))


def _is_substantial_candidate(body: str) -> bool:
    return (
        isinstance(body, str)
        and len(body.strip()) >= MIN_PREDICTION_CHARS
        and len(body) <= MAX_PREDICTION_CHARS
    )


def extract_rewrite_source(
    messages: Sequence[dict[str, Any]] | str | None,
    *,
    prior_reply: str | None = None,
) -> str | None:
    """Extract likely predicted-output source text for a rewrite/regeneration turn.

    Returns ``prior_reply`` when valid (non-empty after stripping thinking blocks
    and within ``MAX_PREDICTION_CHARS``). Otherwise inspects ``messages`` (either
    a plain user prompt string or a message sequence whose latest non-system
    message is a user message): if it asks to rewrite/edit/update/refactor/fix a
    single substantial (>= ``MIN_PREDICTION_CHARS``) document or code block,
    returns that block's text; otherwise returns ``None``.
    """
    prior = _valid_prior_reply(prior_reply)
    if prior is not None:
        return prior

    if not messages:
        return None

    latest_user_text = ''
    if isinstance(messages, str):
        latest_user_text = messages
    else:
        for msg in reversed(messages):
            if not isinstance(msg, dict):
                continue
            role = str(msg.get('role') or '').strip().lower()
            if role == 'system':
                continue
            if role != 'user':
                return None
            latest_user_text = _message_text(msg.get('content'))
            break

    if not latest_user_text.strip():
        return None

    # 1. Single fenced code/markdown block (``` or ~~~)
    fenced = list(_FENCED_BLOCK_RE.finditer(latest_user_text))
    if fenced:
        if len(fenced) != 1:
            return None
        match = fenced[0]
        instruction = (latest_user_text[:match.start()] + '\n' + latest_user_text[match.end():]).strip()
        body = match.group('body')
        if _has_rewrite_intent(instruction) and _is_substantial_candidate(body):
            return body
        return None

    # 2. Single tagged document/code block (<document>...</document>, <file>...</file>, etc.)
    tagged = list(_TAGGED_BLOCK_RE.finditer(latest_user_text))
    if tagged:
        if len(tagged) != 1:
            return None
        match = tagged[0]
        instruction = (latest_user_text[:match.start()] + '\n' + latest_user_text[match.end():]).strip()
        body = match.group('body')
        if _has_rewrite_intent(instruction) and _is_substantial_candidate(body):
            return body
        return None

    # 3. Horizontal-rule separated instruction and document body
    hr_parts = _HR_SPLIT_RE.split(latest_user_text)
    if len(hr_parts) == 2 or (len(hr_parts) == 3 and not hr_parts[2].strip()):
        instruction = hr_parts[0].strip()
        body = hr_parts[1].strip()
        if len(instruction) <= 300 and _has_rewrite_intent(instruction) and _is_substantial_candidate(body):
            return body
        return None

    # 4. Short colon-terminated rewrite header followed by document body
    colon_match = _COLON_DOC_RE.match(latest_user_text.strip())
    if colon_match:
        instruction = colon_match.group(1).strip()
        body = colon_match.group(2).strip()
        if _has_rewrite_intent(instruction) and _is_substantial_candidate(body):
            return body

    return None
