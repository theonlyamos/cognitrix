"""Bridge external CLI user-question and MCP elicitation protocols to Cognitrix's
native ``Ask User`` interactive question card.

Supports three wire protocols without coupling them to the JSON-RPC / MCP bridge loops:

* **Codex** ``mcpServer/elicitation/request`` (JSON Schema form or URL confirmation).
* **ACP** ``elicitation/create`` (``mode: 'form' | 'url'``).
* **Claude Code** ``AskUserQuestion`` (arriving via ``--permission-prompt-tool``).

All three translate into :class:`cognitrix.questions.models.QuestionSpec` calls
through :func:`cognitrix.questions.broker.ask_question` (or an injected
``QuestionAsker``) and convert :class:`cognitrix.questions.models.QuestionAnswer`
back into each protocol's exact wire response.
"""
from __future__ import annotations

import logging
import math
import re
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

import regex

from cognitrix.questions.broker import (
    QuestionChannelUnavailable,
    QuestionTurnCancelled,
    ask_question,
)
from cognitrix.questions.models import (
    MAX_OPTIONS,
    MAX_QUESTIONS,
    ItemAnswer,
    QuestionAnswer,
    QuestionSpec,
    QuestionValidationError,
)

logger = logging.getLogger('cognitrix.log')

QuestionAsker = Callable[[QuestionSpec], Awaitable[QuestionAnswer]]

_MAX_ID_LEN = 80
_MAX_LABEL_LEN = 200
_MAX_DESC_LEN = 500
_MAX_PROMPT_LEN = 2000
_MAX_DETAILS_LEN = 4000
_MAX_SHORT_LEN = 40
_MAX_PATTERN_LEN = 256
_PATTERN_TIMEOUT_S = 0.05

_TRUTHY_TEXT = frozenset({'yes', 'y', 'true', '1', 'on', 'allow', 'accept', 'approve', 'ok'})
_FALSY_TEXT = frozenset({'no', 'n', 'false', '0', 'off', 'decline', 'deny', 'reject', 'cancel'})
_BOOL_TRUE_TEXT = frozenset({'yes', 'y', 'true', '1', 'on'})
_BOOL_FALSE_TEXT = frozenset({'no', 'n', 'false', '0', 'off'})
_ALLOWED_URL_SCHEMES = frozenset({'http', 'https'})
_ALLOWED_ARRAY_ITEM_TYPES = frozenset({'string', 'integer', 'number', 'boolean'})


class UnsupportedElicitationError(ValueError):
    """Raised when an elicitation request cannot be represented on an Ask User card."""


class ElicitationAnswerError(ValueError):
    """Raised when a user's answer cannot be converted to valid elicitation content."""


class ElicitationDeclinedError(ElicitationAnswerError):
    """Raised when the user explicitly declines a confirmation elicitation."""


@dataclass(frozen=True)
class FieldMeta:
    """Links one :class:`QuestionItem` back to its JSON Schema field or confirmation."""

    name: str
    question_id: str
    kind: str  # 'confirm' | 'boolean' | 'enum' | 'multi_enum' | 'array' | 'string' | 'integer' | 'number'
    required: bool = False
    option_values: tuple[tuple[str, Any], ...] = ()
    # (label, raw_value) pairs for all allowed enum choices (even when > MAX_OPTIONS).
    choice_labels: tuple[tuple[str, Any], ...] = ()
    enum_values: tuple[Any, ...] = ()
    item_type: str = 'string'
    default: Any = None
    has_default: bool = False
    minimum: int | float | None = None
    maximum: int | float | None = None
    exclusive_minimum: int | float | None = None
    exclusive_maximum: int | float | None = None
    min_length: int | None = None
    max_length: int | None = None
    min_items: int | None = None
    max_items: int | None = None
    pattern: str | None = None
    title: str = ''


__all__ = [
    'ElicitationAnswerError',
    'ElicitationDeclinedError',
    'FieldMeta',
    'QuestionAsker',
    'UnsupportedElicitationError',
    'answer_to_elicitation_content',
    'claude_ask_user_to_spec',
    'elicitation_to_question_spec',
    'format_claude_ask_user_answer',
    'handle_acp_elicitation',
    'handle_claude_ask_user',
    'handle_codex_elicitation',
]


# --- small helpers -----------------------------------------------------------

def _truncate(text: object, limit: int) -> str:
    cleaned = str(text or '').strip()
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: max(1, limit - 1)].rstrip() + '…'


def _opt_truncate(text: object, limit: int) -> str | None:
    cleaned = _truncate(text, limit)
    return cleaned or None


def _humanize_name(name: str) -> str:
    cleaned = re.sub(r'[_\-]+', ' ', str(name or '').strip()).strip()
    if not cleaned:
        return 'Value'
    return cleaned[:1].upper() + cleaned[1:]


def _make_unique_id(raw: object, prefix: str, index: int, used: set[str], max_len: int = _MAX_ID_LEN) -> str:
    candidate = str(raw if raw is not None else '').strip()
    if not candidate or len(candidate) > max_len:
        candidate = f'{prefix}{index + 1}'
    if candidate not in used:
        used.add(candidate)
        return candidate
    suffix = f'_{index + 1}'
    base = candidate[: max(1, max_len - len(suffix))]
    unique = f'{base}{suffix}'
    counter = index + 1
    while unique in used:
        counter += 1
        suffix = f'_{counter}'
        unique = f'{candidate[: max(1, max_len - len(suffix))]}{suffix}'
    used.add(unique)
    return unique


def _strict_eq(a: Any, b: Any) -> bool:
    if isinstance(a, bool) or isinstance(b, bool):
        return type(a) is type(b) and a == b
    return a == b


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _schema_type(schema: dict[str, Any]) -> str:
    raw = schema.get('type')
    if isinstance(raw, str):
        return raw.strip().lower()
    if isinstance(raw, list):
        for entry in raw:
            if isinstance(entry, str) and entry.strip().lower() != 'null':
                return entry.strip().lower()
    return ''


def _extract_choices(schema: dict[str, Any]) -> list[tuple[Any, str, str | None]]:
    """Extract ``(raw_value, label, description)`` choices from ``enum``, ``oneOf``, or ``anyOf``."""
    choices: list[tuple[Any, str, str | None]] = []

    for branch_key in ('oneOf', 'anyOf'):
        branches = schema.get(branch_key)
        if not isinstance(branches, list) or not branches:
            continue
        parsed: list[tuple[Any, str, str | None]] = []
        all_const = True
        for entry in branches:
            if not isinstance(entry, dict):
                all_const = False
                break
            if entry.get('type') == 'null' and 'const' not in entry:
                continue
            if 'const' not in entry:
                all_const = False
                break
            val = entry['const']
            label = str(entry.get('title') or '').strip() or _format_scalar(val)
            desc = _opt_truncate(entry.get('description'), _MAX_DESC_LEN)
            parsed.append((val, label, desc))
        if all_const and parsed:
            return parsed

    raw_enum = schema.get('enum')
    if isinstance(raw_enum, list) and raw_enum:
        enum_names = schema.get('enumNames')
        has_names = isinstance(enum_names, list) and len(enum_names) == len(raw_enum)
        for idx, val in enumerate(raw_enum):
            label = str(enum_names[idx]).strip() if has_names and enum_names[idx] is not None else ''
            if not label:
                label = _format_scalar(val)
            choices.append((val, label, None))
    return choices


def _format_scalar(value: Any) -> str:
    if isinstance(value, bool):
        return 'true' if value else 'false'
    if value is None:
        return 'null'
    return str(value)


def _source_prefix(params: dict[str, Any], source_label: str) -> str:
    label = str(source_label or '').strip()
    server = str(params.get('serverName') or params.get('server') or '').strip()
    if label and server and server.lower() not in label.lower():
        return f'{label} ({server})'
    return label or server


def _is_url_mode(params: dict[str, Any]) -> bool:
    mode = str(params.get('mode') or '').strip().lower()
    if mode == 'url':
        return True
    if not mode and params.get('url') and not params.get('requestedSchema'):
        return True
    return False


# --- JSON Schema elicitation translator (Codex + ACP) ------------------------

def _build_url_spec(params: dict[str, Any], *, source_label: str) -> tuple[QuestionSpec, list[FieldMeta]]:
    raw_url = params.get('url')
    if not isinstance(raw_url, str) or not raw_url:
        raise UnsupportedElicitationError('URL elicitation requires a non-empty url')
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F or ch.isspace() for ch in raw_url):
        raise UnsupportedElicitationError(f'Unsupported elicitation URL: {raw_url!r}')
    try:
        parsed = urlparse(raw_url)
        host = parsed.hostname
        has_userinfo = parsed.username is not None or parsed.password is not None
        _ = parsed.port
    except ValueError as exc:
        raise UnsupportedElicitationError(f'Unsupported elicitation URL: {raw_url!r}') from exc
    scheme = (parsed.scheme or '').lower()
    if scheme not in _ALLOWED_URL_SCHEMES or not host or has_userinfo or '@' in (parsed.netloc or ''):
        raise UnsupportedElicitationError(f'Unsupported elicitation URL: {raw_url!r}')

    prefix = _source_prefix(params, source_label)
    message = str(params.get('message') or '').strip()
    base_prompt = message or f'Confirm external URL request on {host}'
    if prefix and not base_prompt.lower().startswith(prefix.lower()):
        prompt = _truncate(f'{prefix}: {base_prompt}', _MAX_PROMPT_LEN)
    else:
        prompt = _truncate(base_prompt, _MAX_PROMPT_LEN)

    details = _truncate(
        f'Host: {host}\nURL: {raw_url}\n'
        f'Cognitrix will not open this URL automatically. '
        f'Open it yourself only if you trust {host}, then choose Allow or Decline.',
        _MAX_DETAILS_LEN,
    )
    spec = QuestionSpec.from_tool_args(
        questions=[{
            'id': 'q1',
            'short': _truncate('Confirm URL', _MAX_SHORT_LEN),
            'prompt': prompt,
            'details': details,
            'options': [
                {'id': 'allow', 'label': 'Allow', 'description': _truncate(f'Confirm action for {host}', _MAX_DESC_LEN)},
                {'id': 'decline', 'label': 'Decline', 'description': 'Decline this request'},
            ],
            'allow_free_text': False,
        }],
        auto_submit_recommended=False,
    )
    meta = FieldMeta(
        name='',
        question_id='q1',
        kind='confirm',
        required=True,
        option_values=(('allow', True), ('decline', False)),
        title='Confirm URL',
    )
    return spec, [meta]


def _build_confirm_spec(params: dict[str, Any], *, source_label: str) -> tuple[QuestionSpec, list[FieldMeta]]:
    prefix = _source_prefix(params, source_label)
    message = str(params.get('message') or '').strip()
    base_prompt = message or 'Confirm this request?'
    if prefix and not base_prompt.lower().startswith(prefix.lower()):
        prompt = _truncate(f'{prefix}: {base_prompt}', _MAX_PROMPT_LEN)
    else:
        prompt = _truncate(base_prompt, _MAX_PROMPT_LEN)

    spec = QuestionSpec.from_tool_args(
        questions=[{
            'id': 'q1',
            'short': _truncate('Confirm', _MAX_SHORT_LEN),
            'prompt': prompt,
            'options': [
                {'id': 'allow', 'label': 'Allow', 'description': 'Approve and continue'},
                {'id': 'decline', 'label': 'Decline', 'description': 'Decline this request'},
            ],
            'allow_free_text': False,
        }],
        auto_submit_recommended=False,
    )
    meta = FieldMeta(
        name='',
        question_id='q1',
        kind='confirm',
        required=True,
        option_values=(('allow', True), ('decline', False)),
        title='Confirm',
    )
    return spec, [meta]


def _detail_hints(
    prop_schema: dict[str, Any],
    *,
    kind: str,
    required: bool,
    header_line: str | None = None,
    extra_lines: list[str] | None = None,
) -> str | None:
    lines: list[str] = []
    if header_line:
        lines.append(header_line)
    desc = str(prop_schema.get('description') or '').strip()
    if desc:
        lines.append(desc)

    hints: list[str] = []
    if kind in ('integer', 'number'):
        hints.append(f'type: {kind}')
    elif kind == 'array':
        hints.append('comma-separated values')
    fmt = str(prop_schema.get('format') or '').strip()
    if fmt:
        hints.append(f'format: {fmt}')
    if _is_number(prop_schema.get('minimum')):
        hints.append(f'min: {prop_schema["minimum"]}')
    if _is_number(prop_schema.get('exclusiveMinimum')):
        hints.append(f'min > {prop_schema["exclusiveMinimum"]}')
    if _is_number(prop_schema.get('maximum')):
        hints.append(f'max: {prop_schema["maximum"]}')
    if _is_number(prop_schema.get('exclusiveMaximum')):
        hints.append(f'max < {prop_schema["exclusiveMaximum"]}')
    if _is_int(prop_schema.get('minLength')):
        hints.append(f'min length: {prop_schema["minLength"]}')
    if _is_int(prop_schema.get('maxLength')):
        hints.append(f'max length: {prop_schema["maxLength"]}')
    if _is_int(prop_schema.get('minItems')):
        hints.append(f'min items: {prop_schema["minItems"]}')
    if _is_int(prop_schema.get('maxItems')):
        hints.append(f'max items: {prop_schema["maxItems"]}')
    if 'default' in prop_schema and prop_schema['default'] is not None:
        default_val = prop_schema['default']
        if isinstance(default_val, list):
            default_str = ', '.join(_format_scalar(v) for v in default_val)
        else:
            default_str = _format_scalar(default_val)
        hints.append(f'default: {default_str}')
    if not required:
        hints.append('optional')

    if hints:
        lines.append('(' + ', '.join(hints) + ')')
    if extra_lines:
        lines.extend(extra_lines)
    return _opt_truncate('\n'.join(lines), _MAX_DETAILS_LEN)


def _build_option_dicts(
    choices: list[tuple[Any, str, str | None]],
) -> tuple[list[dict[str, Any]], tuple[tuple[str, Any], ...]]:
    used_ids: set[str] = set()
    options: list[dict[str, Any]] = []
    option_values: list[tuple[str, Any]] = []
    for idx, (val, label, desc) in enumerate(choices):
        raw_id = _format_scalar(val)
        oid = _make_unique_id(raw_id, 'opt_', idx, used_ids)
        opt_dict: dict[str, Any] = {
            'id': oid,
            'label': _truncate(label, _MAX_LABEL_LEN) or oid,
        }
        if desc:
            opt_dict['description'] = _truncate(desc, _MAX_DESC_LEN)
        options.append(opt_dict)
        option_values.append((oid, val))
    return options, tuple(option_values)


def _format_choices_listing(choices: list[tuple[Any, str, str | None]]) -> str:
    parts: list[str] = []
    for val, label, _desc in choices:
        raw = _format_scalar(val)
        if label and label != raw:
            parts.append(f'{raw} ({label})')
        else:
            parts.append(raw)
    return 'Allowed values: ' + ', '.join(parts)


def elicitation_to_question_spec(
    params: dict[str, Any],
    *,
    source_label: str = '',
) -> tuple[QuestionSpec, list[FieldMeta]]:
    """Translate a Codex or ACP elicitation request into a Cognitrix :class:`QuestionSpec`.

    Raises :class:`UnsupportedElicitationError` if the request uses an unsupported
    mode, nested object property, or exceeds ``MAX_QUESTIONS`` (4) fields.
    """
    if not isinstance(params, dict):
        raise UnsupportedElicitationError('Elicitation params must be an object')

    mode = str(params.get('mode') or '').strip().lower()
    if mode not in ('', 'form', 'url'):
        raise UnsupportedElicitationError(f'Unsupported elicitation mode: {mode!r}')

    if _is_url_mode(params):
        return _build_url_spec(params, source_label=source_label)

    raw_schema = params.get('requestedSchema')
    if raw_schema is None or raw_schema == {}:
        return _build_confirm_spec(params, source_label=source_label)
    if not isinstance(raw_schema, dict):
        raise UnsupportedElicitationError('requestedSchema must be a JSON Schema object')
    schema_kind = _schema_type(raw_schema)
    if schema_kind and schema_kind != 'object':
        raise UnsupportedElicitationError(f'requestedSchema must have type "object", got {schema_kind!r}')

    raw_props = raw_schema.get('properties')
    if raw_props is None or raw_props == {}:
        return _build_confirm_spec(params, source_label=source_label)
    if not isinstance(raw_props, dict):
        raise UnsupportedElicitationError('requestedSchema.properties must be an object')
    if len(raw_props) > MAX_QUESTIONS:
        raise UnsupportedElicitationError(
            f'Elicitation schema has {len(raw_props)} fields; at most {MAX_QUESTIONS} are supported',
        )

    raw_required = raw_schema.get('required')
    required_set = (
        {str(name) for name in raw_required if isinstance(name, str)}
        if isinstance(raw_required, list) else set()
    )

    prefix = _source_prefix(params, source_label)
    message = str(params.get('message') or '').strip()
    if prefix and message and not message.lower().startswith(prefix.lower()):
        header_line: str | None = f'{prefix}: {message}'
    else:
        header_line = message or prefix or None

    used_qids: set[str] = set()
    questions_payload: list[dict[str, Any]] = []
    fields_meta: list[FieldMeta] = []
    single_field = len(raw_props) == 1

    for idx, (prop_name, prop_schema) in enumerate(raw_props.items()):
        if not isinstance(prop_name, str) or not prop_name.strip():
            raise UnsupportedElicitationError('Schema property names must be non-empty strings')
        if not isinstance(prop_schema, dict):
            raise UnsupportedElicitationError(f'Schema for property {prop_name!r} must be an object')

        qid = _make_unique_id(prop_name, 'q', idx, used_qids)
        required = prop_name in required_set
        field_title = str(prop_schema.get('title') or '').strip() or _humanize_name(prop_name)
        short = _opt_truncate(field_title, _MAX_SHORT_LEN)
        has_default = 'default' in prop_schema
        default_val = prop_schema.get('default') if has_default else None

        if single_field and header_line:
            if field_title.lower() in header_line.lower():
                prompt = _truncate(header_line, _MAX_PROMPT_LEN)
            else:
                prompt = _truncate(f'{header_line} — {field_title}', _MAX_PROMPT_LEN)
            item_header: str | None = None
        else:
            prompt = _truncate(field_title, _MAX_PROMPT_LEN)
            item_header = header_line

        prop_type = _schema_type(prop_schema)
        choices = _extract_choices(prop_schema)

        min_val = prop_schema.get('minimum') if _is_number(prop_schema.get('minimum')) else None
        max_val = prop_schema.get('maximum') if _is_number(prop_schema.get('maximum')) else None
        ex_min = prop_schema.get('exclusiveMinimum') if _is_number(prop_schema.get('exclusiveMinimum')) else None
        ex_max = prop_schema.get('exclusiveMaximum') if _is_number(prop_schema.get('exclusiveMaximum')) else None
        min_len = prop_schema.get('minLength') if _is_int(prop_schema.get('minLength')) else None
        max_len = prop_schema.get('maxLength') if _is_int(prop_schema.get('maxLength')) else None
        min_items = prop_schema.get('minItems') if _is_int(prop_schema.get('minItems')) else None
        max_items = prop_schema.get('maxItems') if _is_int(prop_schema.get('maxItems')) else None
        raw_pattern = prop_schema.get('pattern')
        pattern: str | None = None
        if isinstance(raw_pattern, str):
            if len(raw_pattern) > _MAX_PATTERN_LEN:
                raise UnsupportedElicitationError(
                    f'Pattern for property {prop_name!r} exceeds maximum length of {_MAX_PATTERN_LEN}',
                )
            if raw_pattern:
                try:
                    regex.compile(raw_pattern)
                except regex.error as exc:
                    raise UnsupportedElicitationError(
                        f'Invalid pattern for property {prop_name!r}: {exc}',
                    ) from exc
                pattern = raw_pattern

        if choices:
            choice_labels = tuple((label, val) for val, label, _ in choices)
            enum_values = tuple(val for val, _, _ in choices)
            if len(choices) <= MAX_OPTIONS:
                options, option_values = _build_option_dicts(choices)
                rec_id = None
                if has_default:
                    rec_id = next((oid for oid, val in option_values if _strict_eq(val, default_val)), None)
                details = _detail_hints(prop_schema, kind='enum', required=required, header_line=item_header)
                q_dict: dict[str, Any] = {
                    'id': qid,
                    'short': short,
                    'prompt': prompt,
                    'details': details,
                    'options': options,
                    'multiple': False,
                    'allow_free_text': False,
                }
                if rec_id is not None:
                    q_dict['recommended_option_id'] = rec_id
                questions_payload.append(q_dict)
                fields_meta.append(FieldMeta(
                    name=prop_name,
                    question_id=qid,
                    kind='enum',
                    required=required,
                    option_values=option_values,
                    choice_labels=choice_labels,
                    enum_values=enum_values,
                    default=default_val,
                    has_default=has_default,
                    title=field_title,
                ))
            else:
                listing = _format_choices_listing(choices)
                details = _detail_hints(
                    prop_schema, kind='enum', required=required,
                    header_line=item_header, extra_lines=[listing],
                )
                questions_payload.append({
                    'id': qid,
                    'short': short,
                    'prompt': prompt,
                    'details': details,
                    'options': [],
                    'multiple': False,
                    'allow_free_text': True,
                })
                fields_meta.append(FieldMeta(
                    name=prop_name,
                    question_id=qid,
                    kind='enum',
                    required=required,
                    choice_labels=choice_labels,
                    enum_values=enum_values,
                    default=default_val,
                    has_default=has_default,
                    title=field_title,
                ))

        elif prop_type == 'boolean':
            options = [
                {'id': 'yes', 'label': 'Yes'},
                {'id': 'no', 'label': 'No'},
            ]
            rec_id = None
            if has_default and isinstance(default_val, bool):
                rec_id = 'yes' if default_val else 'no'
            details = _detail_hints(prop_schema, kind='boolean', required=required, header_line=item_header)
            q_dict = {
                'id': qid,
                'short': short,
                'prompt': prompt,
                'details': details,
                'options': options,
                'multiple': False,
                'allow_free_text': False,
            }
            if rec_id is not None:
                q_dict['recommended_option_id'] = rec_id
            questions_payload.append(q_dict)
            fields_meta.append(FieldMeta(
                name=prop_name,
                question_id=qid,
                kind='boolean',
                required=required,
                option_values=(('yes', True), ('no', False)),
                default=default_val,
                has_default=has_default,
                title=field_title,
            ))

        elif prop_type == 'array':
            raw_items = prop_schema.get('items')
            if raw_items is not None and not isinstance(raw_items, dict):
                raise UnsupportedElicitationError(
                    f'Unsupported array items schema for property {prop_name!r}',
                )
            items_schema = raw_items if isinstance(raw_items, dict) else {}
            item_choices = _extract_choices(items_schema)
            if 'type' in items_schema:
                item_type = _schema_type(items_schema)
            elif 'properties' in items_schema:
                item_type = 'object'
            elif 'items' in items_schema:
                item_type = 'array'
            else:
                item_type = 'string'
            if item_choices and len(item_choices) <= MAX_OPTIONS:
                options, option_values = _build_option_dicts(item_choices)
                choice_labels = tuple((label, val) for val, label, _ in item_choices)
                enum_values = tuple(val for val, _, _ in item_choices)
                rec_ids: list[str] = []
                if has_default and isinstance(default_val, list):
                    for dv in default_val:
                        match = next((oid for oid, val in option_values if _strict_eq(val, dv)), None)
                        if match is not None and match not in rec_ids:
                            rec_ids.append(match)
                details = _detail_hints(prop_schema, kind='multi_enum', required=required, header_line=item_header)
                q_dict = {
                    'id': qid,
                    'short': short,
                    'prompt': prompt,
                    'details': details,
                    'options': options,
                    'multiple': True,
                    'allow_free_text': False,
                }
                if rec_ids:
                    q_dict['recommended_option_ids'] = rec_ids
                questions_payload.append(q_dict)
                fields_meta.append(FieldMeta(
                    name=prop_name,
                    question_id=qid,
                    kind='multi_enum',
                    required=required,
                    option_values=option_values,
                    choice_labels=choice_labels,
                    enum_values=enum_values,
                    item_type=item_type or 'string',
                    default=default_val,
                    has_default=has_default,
                    min_items=min_items,
                    max_items=max_items,
                    title=field_title,
                ))
            elif item_choices:
                choice_labels = tuple((label, val) for val, label, _ in item_choices)
                enum_values = tuple(val for val, _, _ in item_choices)
                extra = [_format_choices_listing(item_choices), 'Enter one or more values separated by commas.']
                details = _detail_hints(
                    prop_schema, kind='multi_enum', required=required,
                    header_line=item_header, extra_lines=extra,
                )
                questions_payload.append({
                    'id': qid,
                    'short': short,
                    'prompt': prompt,
                    'details': details,
                    'options': [],
                    'multiple': False,
                    'allow_free_text': True,
                })
                fields_meta.append(FieldMeta(
                    name=prop_name,
                    question_id=qid,
                    kind='multi_enum',
                    required=required,
                    choice_labels=choice_labels,
                    enum_values=enum_values,
                    item_type=item_type or 'string',
                    default=default_val,
                    has_default=has_default,
                    min_items=min_items,
                    max_items=max_items,
                    title=field_title,
                ))
            else:
                if item_type not in _ALLOWED_ARRAY_ITEM_TYPES:
                    raise UnsupportedElicitationError(
                        f'Unsupported array item type {item_type!r} for property {prop_name!r}',
                    )
                details = _detail_hints(prop_schema, kind='array', required=required, header_line=item_header)
                questions_payload.append({
                    'id': qid,
                    'short': short,
                    'prompt': prompt,
                    'details': details,
                    'options': [],
                    'multiple': False,
                    'allow_free_text': True,
                })
                fields_meta.append(FieldMeta(
                    name=prop_name,
                    question_id=qid,
                    kind='array',
                    required=required,
                    item_type=item_type,
                    default=default_val,
                    has_default=has_default,
                    min_items=min_items,
                    max_items=max_items,
                    title=field_title,
                ))

        elif prop_type in ('string', 'integer', 'number', ''):
            kind = prop_type or 'string'
            details = _detail_hints(prop_schema, kind=kind, required=required, header_line=item_header)
            questions_payload.append({
                'id': qid,
                'short': short,
                'prompt': prompt,
                'details': details,
                'options': [],
                'multiple': False,
                'allow_free_text': True,
            })
            fields_meta.append(FieldMeta(
                name=prop_name,
                question_id=qid,
                kind=kind,
                required=required,
                default=default_val,
                has_default=has_default,
                minimum=min_val,
                maximum=max_val,
                exclusive_minimum=ex_min,
                exclusive_maximum=ex_max,
                min_length=min_len,
                max_length=max_len,
                pattern=pattern,
                title=field_title,
            ))

        else:
            raise UnsupportedElicitationError(
                f'Unsupported JSON Schema type {prop_type!r} for property {prop_name!r}',
            )

    spec = QuestionSpec.from_tool_args(
        questions=questions_payload,
        auto_submit_recommended=False,
    )
    return spec, fields_meta


# --- Answer -> Elicitation content conversion --------------------------------

@dataclass(frozen=True)
class _RawResponse:
    option_ids: tuple[str, ...] = ()
    text: str = ''
    skipped: bool = False


def _strip_batch_numbering(lines: list[str]) -> list[str]:
    if all(re.match(rf'^{i + 1}[.)]\s+', line) for i, line in enumerate(lines)):
        return [re.sub(rf'^{i + 1}[.)]\s+', '', line, count=1).strip() for i, line in enumerate(lines)]
    return lines


def _extract_field_responses(
    answer: QuestionAnswer,
    fields: Sequence[FieldMeta],
) -> dict[str, _RawResponse]:
    out: dict[str, _RawResponse] = {}
    if answer.answers:
        by_id: dict[str, ItemAnswer] = {a.item.id: a for a in answer.answers}
        expected_ids = {meta.question_id for meta in fields}
        has_matching_id = any(aid in expected_ids for aid in by_id)
        for idx, meta in enumerate(fields):
            item_ans = by_id.get(meta.question_id)
            if item_ans is None and not has_matching_id and idx < len(answer.answers):
                item_ans = answer.answers[idx]
            if item_ans is not None:
                out[meta.question_id] = _RawResponse(
                    option_ids=tuple(item_ans.option_ids),
                    text=(item_ans.text or '').strip(),
                    skipped=bool(item_ans.skipped),
                )
        return out

    if len(fields) == 1:
        meta = fields[0]
        if answer.option_id:
            out[meta.question_id] = _RawResponse(option_ids=(answer.option_id,), text='')
        elif (answer.text or '').strip():
            out[meta.question_id] = _RawResponse(text=(answer.text or '').strip())
        else:
            out[meta.question_id] = _RawResponse(skipped=True)
        return out

    raw_text = (answer.text or '').strip()
    if raw_text:
        lines = [line.strip() for line in raw_text.splitlines() if line.strip()]
        if len(lines) == len(fields):
            lines = _strip_batch_numbering(lines)
            for meta, line in zip(fields, lines):
                out[meta.question_id] = _RawResponse(text=line)
            return out
        raise ElicitationAnswerError(
            f'Expected {len(fields)} answers (one per line), got {len(lines)}',
        )
    return out


def _match_enum_token(token: str, meta: FieldMeta) -> Any:
    cleaned = token.strip()
    option_map = dict(meta.option_values)
    if cleaned in option_map:
        return option_map[cleaned]

    # Exact match against stringified raw values.
    for val in meta.enum_values:
        if _format_scalar(val) == cleaned:
            return val

    # Exact match against choice labels.
    for label, val in meta.choice_labels:
        if label == cleaned:
            return val

    # Case-insensitive unique match against raw values or labels.
    low = cleaned.lower()
    ci_matches: list[Any] = []
    for val in meta.enum_values:
        if _format_scalar(val).lower() == low and not any(_strict_eq(m, val) for m in ci_matches):
            ci_matches.append(val)
    for label, val in meta.choice_labels:
        if label.lower() == low and not any(_strict_eq(m, val) for m in ci_matches):
            ci_matches.append(val)
    if len(ci_matches) == 1:
        return ci_matches[0]

    raise ElicitationAnswerError(f'Value {cleaned!r} is not an allowed option for {meta.name!r}')


def _parse_bool_text(text: str, field_name: str) -> bool:
    low = text.strip().lower()
    if low in _BOOL_TRUE_TEXT:
        return True
    if low in _BOOL_FALSE_TEXT:
        return False
    raise ElicitationAnswerError(f'Expected a boolean (yes/no) for {field_name!r}, got {text!r}')


def _parse_int_text(text: str, meta: FieldMeta) -> int:
    cleaned = text.strip()
    if not re.fullmatch(r'[+-]?\d+', cleaned):
        raise ElicitationAnswerError(f'Expected an integer for {meta.name!r}, got {text!r}')
    val = int(cleaned)
    _check_numeric_bounds(val, meta)
    return val


def _parse_number_text(text: str, meta: FieldMeta) -> float:
    cleaned = text.strip()
    try:
        val = float(cleaned)
    except ValueError as exc:
        raise ElicitationAnswerError(f'Expected a number for {meta.name!r}, got {text!r}') from exc
    if not math.isfinite(val):
        raise ElicitationAnswerError(f'Expected a finite number for {meta.name!r}, got {text!r}')
    _check_numeric_bounds(val, meta)
    return val


def _check_numeric_bounds(val: int | float, meta: FieldMeta) -> None:
    if meta.minimum is not None and val < meta.minimum:
        raise ElicitationAnswerError(f'Value {val} for {meta.name!r} is below minimum {meta.minimum}')
    if meta.maximum is not None and val > meta.maximum:
        raise ElicitationAnswerError(f'Value {val} for {meta.name!r} exceeds maximum {meta.maximum}')
    if meta.exclusive_minimum is not None and val <= meta.exclusive_minimum:
        raise ElicitationAnswerError(
            f'Value {val} for {meta.name!r} must be greater than {meta.exclusive_minimum}',
        )
    if meta.exclusive_maximum is not None and val >= meta.exclusive_maximum:
        raise ElicitationAnswerError(
            f'Value {val} for {meta.name!r} must be less than {meta.exclusive_maximum}',
        )


def _check_string_constraints(val: str, meta: FieldMeta) -> None:
    if meta.min_length is not None and len(val) < meta.min_length:
        raise ElicitationAnswerError(
            f'Value for {meta.name!r} must be at least {meta.min_length} characters',
        )
    if meta.max_length is not None and len(val) > meta.max_length:
        raise ElicitationAnswerError(
            f'Value for {meta.name!r} must be at most {meta.max_length} characters',
        )
    if meta.pattern:
        if len(meta.pattern) > _MAX_PATTERN_LEN:
            raise ElicitationAnswerError(
                f'Pattern for {meta.name!r} exceeds maximum length of {_MAX_PATTERN_LEN}',
            )
        try:
            matched = regex.search(meta.pattern, val, timeout=_PATTERN_TIMEOUT_S) is not None
        except TimeoutError as exc:
            raise ElicitationAnswerError(
                f'Pattern check for {meta.name!r} timed out',
            ) from exc
        except regex.error as exc:
            raise ElicitationAnswerError(
                f'Invalid pattern for {meta.name!r}: {exc}',
            ) from exc
        if not matched:
            raise ElicitationAnswerError(
                f'Value for {meta.name!r} does not match pattern {meta.pattern!r}',
            )


def _check_array_bounds(values: list[Any], meta: FieldMeta) -> None:
    if meta.min_items is not None and len(values) < meta.min_items:
        raise ElicitationAnswerError(
            f'Field {meta.name!r} requires at least {meta.min_items} item(s)',
        )
    if meta.max_items is not None and len(values) > meta.max_items:
        raise ElicitationAnswerError(
            f'Field {meta.name!r} allows at most {meta.max_items} item(s)',
        )


def answer_to_elicitation_content(
    answer: QuestionAnswer,
    fields: list[FieldMeta],
) -> dict[str, Any]:
    """Convert a Cognitrix :class:`QuestionAnswer` into a typed JSON object matching
    the elicitation schema.

    Raises :class:`ElicitationDeclinedError` if the user declined a confirmation card,
    or :class:`ElicitationAnswerError` if required fields or type constraints fail.
    """
    if not fields:
        return {}

    responses = _extract_field_responses(answer, fields)

    if len(fields) == 1 and fields[0].kind == 'confirm':
        resp = responses.get(fields[0].question_id)
        if resp is None or resp.skipped:
            raise ElicitationDeclinedError('User skipped confirmation')
        option_map = dict(fields[0].option_values)
        if resp.option_ids:
            chosen = option_map.get(resp.option_ids[0])
            if chosen is True:
                return {}
            raise ElicitationDeclinedError('User declined confirmation')
        low = resp.text.strip().lower()
        if low in _TRUTHY_TEXT:
            return {}
        if low in _FALSY_TEXT:
            raise ElicitationDeclinedError('User declined confirmation')
        raise ElicitationAnswerError(f'Ambiguous confirmation response: {resp.text!r}')

    content: dict[str, Any] = {}
    for meta in fields:
        resp = responses.get(meta.question_id)
        empty = resp is None or resp.skipped or (not resp.option_ids and not resp.text)
        if empty:
            if meta.required:
                raise ElicitationAnswerError(f'Missing required field: {meta.name}')
            continue

        assert resp is not None
        option_map = dict(meta.option_values)

        if meta.kind == 'boolean':
            if resp.option_ids:
                oid = resp.option_ids[0]
                if oid not in option_map:
                    raise ElicitationAnswerError(f'Unknown boolean option {oid!r} for {meta.name!r}')
                content[meta.name] = bool(option_map[oid])
            else:
                content[meta.name] = _parse_bool_text(resp.text, meta.name)

        elif meta.kind == 'enum':
            if resp.option_ids:
                oid = resp.option_ids[0]
                if oid not in option_map:
                    raise ElicitationAnswerError(f'Unknown option {oid!r} for {meta.name!r}')
                content[meta.name] = option_map[oid]
            else:
                content[meta.name] = _match_enum_token(resp.text, meta)

        elif meta.kind == 'multi_enum':
            picked: list[Any] = []
            for oid in resp.option_ids:
                if oid not in option_map:
                    raise ElicitationAnswerError(f'Unknown option {oid!r} for {meta.name!r}')
                val = option_map[oid]
                if not any(_strict_eq(existing, val) for existing in picked):
                    picked.append(val)
            if resp.text:
                for token in resp.text.split(','):
                    token = token.strip()
                    if not token:
                        continue
                    val = _match_enum_token(token, meta)
                    if not any(_strict_eq(existing, val) for existing in picked):
                        picked.append(val)
            if not picked and meta.required:
                raise ElicitationAnswerError(f'Missing required field: {meta.name}')
            _check_array_bounds(picked, meta)
            content[meta.name] = picked

        elif meta.kind == 'array':
            tokens = [t.strip() for t in resp.text.split(',') if t.strip()]
            coerced: list[Any] = []
            for token in tokens:
                if meta.item_type == 'integer':
                    if not re.fullmatch(r'[+-]?\d+', token):
                        raise ElicitationAnswerError(f'Expected integer item for {meta.name!r}, got {token!r}')
                    coerced.append(int(token))
                elif meta.item_type == 'number':
                    try:
                        num = float(token)
                    except ValueError as exc:
                        raise ElicitationAnswerError(
                            f'Expected numeric item for {meta.name!r}, got {token!r}',
                        ) from exc
                    if not math.isfinite(num):
                        raise ElicitationAnswerError(f'Expected finite number for {meta.name!r}, got {token!r}')
                    coerced.append(num)
                elif meta.item_type == 'boolean':
                    coerced.append(_parse_bool_text(token, meta.name))
                elif meta.item_type == 'string':
                    coerced.append(token)
                else:
                    raise ElicitationAnswerError(
                        f'Unsupported array item type {meta.item_type!r} for {meta.name!r}',
                    )
            if not coerced and meta.required:
                raise ElicitationAnswerError(f'Missing required field: {meta.name}')
            _check_array_bounds(coerced, meta)
            content[meta.name] = coerced

        elif meta.kind == 'integer':
            content[meta.name] = _parse_int_text(resp.text, meta)

        elif meta.kind == 'number':
            content[meta.name] = _parse_number_text(resp.text, meta)

        elif meta.kind == 'string':
            val = resp.text
            _check_string_constraints(val, meta)
            content[meta.name] = val

        else:
            raise ElicitationAnswerError(f'Unsupported field kind {meta.kind!r} for {meta.name!r}')

    return content


# --- Protocol handlers: Codex & ACP ------------------------------------------

async def handle_codex_elicitation(
    params: dict[str, Any],
    *,
    ask: QuestionAsker | None = None,
    label: str = 'Codex',
) -> dict[str, Any]:
    """Handle Codex ``mcpServer/elicitation/request`` via Cognitrix's Ask User card.

    Always returns a valid Codex elicitation response dict and never raises
    uncaught exceptions into the JSON-RPC loop.
    """
    ask_fn = ask or ask_question
    url_mode = isinstance(params, dict) and _is_url_mode(params)
    try:
        spec, fields = elicitation_to_question_spec(params, source_label=label)
        answer = await ask_fn(spec)
        content = answer_to_elicitation_content(answer, fields)
    except QuestionTurnCancelled:
        return {'action': 'cancel', 'content': None}
    except (QuestionChannelUnavailable, UnsupportedElicitationError, QuestionValidationError, ElicitationAnswerError) as exc:
        logger.debug('%s elicitation declined: %s', label, exc)
        return {'action': 'decline', 'content': None}
    except Exception as exc:  # noqa: BLE001 - never crash the JSON-RPC loop
        logger.warning('%s elicitation failed unexpectedly: %s', label, exc)
        return {'action': 'decline', 'content': None}
    return {'action': 'accept', 'content': None if url_mode else content}


async def handle_acp_elicitation(
    params: dict[str, Any],
    *,
    ask: QuestionAsker | None = None,
    label: str = 'ACP',
) -> dict[str, Any]:
    """Handle ACP ``elicitation/create`` (``form`` and ``url`` modes) via Cognitrix's
    Ask User card.

    For URL mode, displays a confirmation card naming the host and URL without
    ever opening the URL automatically, returning ``{'action': 'accept'}``,
    ``{'action': 'decline'}``, or ``{'action': 'cancel'}``.
    """
    ask_fn = ask or ask_question
    url_mode = isinstance(params, dict) and _is_url_mode(params)
    try:
        spec, fields = elicitation_to_question_spec(params, source_label=label)
        answer = await ask_fn(spec)
        content = answer_to_elicitation_content(answer, fields)
    except QuestionTurnCancelled:
        return {'action': 'cancel'}
    except (QuestionChannelUnavailable, UnsupportedElicitationError, QuestionValidationError, ElicitationAnswerError) as exc:
        logger.debug('%s elicitation declined: %s', label, exc)
        return {'action': 'decline'}
    except Exception as exc:  # noqa: BLE001 - never crash the JSON-RPC loop
        logger.warning('%s elicitation failed unexpectedly: %s', label, exc)
        return {'action': 'decline'}
    if url_mode:
        return {'action': 'accept'}
    return {'action': 'accept', 'content': content}


# --- Claude Code AskUserQuestion bridge --------------------------------------

def _normalize_claude_questions(
    questions: Sequence[dict[str, Any] | str],
) -> list[tuple[str, str | None, list[tuple[str, str | None]], bool]]:
    """Normalize up to ``MAX_QUESTIONS`` Claude Code ``AskUserQuestion`` entries into
    ``(question_key, header, [(label, description), ...], multi_select)``.
    """
    normalized: list[tuple[str, str | None, list[tuple[str, str | None]], bool]] = []
    for raw in questions:
        if len(normalized) >= MAX_QUESTIONS:
            break
        if isinstance(raw, str):
            text = raw.strip()
            if text:
                normalized.append((text, None, [], False))
            continue
        if not isinstance(raw, dict):
            continue
        header_raw = str(raw.get('header') or '').strip()
        q_text = str(raw.get('question') or raw.get('prompt') or header_raw).strip()
        if not q_text:
            continue
        header = header_raw or None
        multi = bool(raw.get('multiSelect', False))
        opts: list[tuple[str, str | None]] = []
        raw_opts = raw.get('options')
        if isinstance(raw_opts, list):
            for opt in raw_opts:
                if isinstance(opt, dict):
                    label = str(opt.get('label') or '').strip()
                    if not label:
                        continue
                    desc = str(opt.get('description') or '').strip() or None
                    opts.append((label, desc))
                elif isinstance(opt, str) and opt.strip():
                    opts.append((opt.strip(), None))
        normalized.append((q_text, header, opts, multi))
    return normalized


def claude_ask_user_to_spec(tool_input: dict[str, Any]) -> tuple[QuestionSpec, list[str]]:
    """Translate Claude Code's ``AskUserQuestion`` tool input into a Cognitrix
    :class:`QuestionSpec` and the ordered list of question keys.
    """
    if not isinstance(tool_input, dict):
        raise QuestionValidationError('AskUserQuestion input must be an object')
    raw_questions = tool_input.get('questions')
    if not isinstance(raw_questions, list) or not raw_questions:
        raise QuestionValidationError('AskUserQuestion requires a non-empty questions list')

    normalized = _normalize_claude_questions(raw_questions)
    if not normalized:
        raise QuestionValidationError('AskUserQuestion contained no valid questions')

    questions_payload: list[dict[str, Any]] = []
    question_keys: list[str] = []

    for idx, (q_text, header, opts, multi) in enumerate(normalized):
        question_keys.append(q_text)
        shown_opts = opts[:MAX_OPTIONS]
        overflow_opts = opts[MAX_OPTIONS:]

        option_dicts: list[dict[str, Any]] = []
        for opt_idx, (label, desc) in enumerate(shown_opts):
            entry: dict[str, Any] = {
                'id': f'opt_{opt_idx + 1}',
                'label': _truncate(label, _MAX_LABEL_LEN),
            }
            if desc:
                entry['description'] = _truncate(desc, _MAX_DESC_LEN)
            option_dicts.append(entry)

        details: str | None = None
        if overflow_opts:
            extra_parts = [
                f'{label} ({desc})' if desc else label
                for label, desc in overflow_opts
            ]
            details = _truncate(
                'Additional options (type your choice): ' + ', '.join(extra_parts),
                _MAX_DETAILS_LEN,
            )

        questions_payload.append({
            'id': f'q{idx + 1}',
            'short': _opt_truncate(header, _MAX_SHORT_LEN),
            'prompt': _truncate(q_text, _MAX_PROMPT_LEN),
            'details': details,
            'options': option_dicts,
            'multiple': multi and bool(option_dicts),
            'allow_free_text': True,
        })

    spec = QuestionSpec.from_tool_args(
        questions=questions_payload,
        auto_submit_recommended=False,
    )
    return spec, question_keys


def format_claude_ask_user_answer(
    answer: QuestionAnswer,
    questions: Sequence[dict[str, Any] | str],
) -> dict[str, Any]:
    """Format a Cognitrix :class:`QuestionAnswer` into Claude Code's ``AskUserQuestion``
    ``{'answers': {question_text: answer_text}, 'summary': str}`` structure.
    """
    normalized = _normalize_claude_questions(questions)
    answers_map: dict[str, str] = {}

    def _resolve_option_label(
        oid: str,
        opts: list[tuple[str, str | None]],
        item_ans: ItemAnswer | None = None,
    ) -> str:
        match = re.fullmatch(r'opt_(\d+)', oid)
        if match:
            pos = int(match.group(1)) - 1
            if 0 <= pos < len(opts):
                return opts[pos][0]
        if item_ans is not None:
            opt = item_ans.item.option(oid)
            if opt is not None:
                return opt.label
        return oid

    if answer.answers:
        by_id: dict[str, ItemAnswer] = {a.item.id: a for a in answer.answers}
        expected_ids = {f'q{idx + 1}' for idx in range(len(normalized))}
        has_matching_id = any(aid in expected_ids for aid in by_id)
        for idx, (q_text, _header, opts, _multi) in enumerate(normalized):
            item_ans = by_id.get(f'q{idx + 1}')
            if item_ans is None and not has_matching_id and idx < len(answer.answers):
                item_ans = answer.answers[idx]
            if item_ans is None or item_ans.skipped:
                continue
            parts = [_resolve_option_label(oid, opts, item_ans) for oid in item_ans.option_ids]
            free = (item_ans.text or '').strip()
            if free:
                parts.append(free)
            if parts:
                answers_map[q_text] = ', '.join(parts)
    elif len(normalized) == 1:
        q_text, _header, opts, _multi = normalized[0]
        if answer.option_id:
            label = _resolve_option_label(answer.option_id, opts)
            # If answer.option_id wasn't an opt_N id, prefer answer.text when present.
            if label == answer.option_id and (answer.text or '').strip():
                label = answer.text.strip()
            answers_map[q_text] = label
        elif (answer.text or '').strip():
            answers_map[q_text] = answer.text.strip()
    elif normalized:
        if answer.option_id:
            q_text, _header, opts, _multi = normalized[0]
            label = _resolve_option_label(answer.option_id, opts)
            if label == answer.option_id and (answer.text or '').strip():
                label = answer.text.strip()
            answers_map[q_text] = label
        elif (answer.text or '').strip():
            raw_text = answer.text.strip()
            lines = [line.strip() for line in raw_text.splitlines() if line.strip()]
            if len(lines) == len(normalized):
                lines = _strip_batch_numbering(lines)
                for (q_text, _header, _opts, _multi), line in zip(normalized, lines):
                    answers_map[q_text] = line
            else:
                answers_map[normalized[0][0]] = raw_text

    if answers_map:
        summary = '\n'.join(f'{q}: {a}' for q, a in answers_map.items())
    else:
        summary = (answer.text or '').strip() or 'No answer provided.'

    return {
        'answers': answers_map,
        'summary': summary,
    }


async def handle_claude_ask_user(
    tool_input: dict[str, Any],
    *,
    ask: QuestionAsker | None = None,
) -> tuple[bool, dict[str, Any] | str]:
    """Run Claude Code's ``AskUserQuestion`` tool through Cognitrix's Ask User card.

    Returns ``(True, {'updatedInput': {**tool_input, 'answers': {...}}})`` on
    success, or ``(False, reason)`` when cancelled, unavailable, or invalid.
    """
    ask_fn = ask or ask_question
    try:
        spec, _question_keys = claude_ask_user_to_spec(tool_input)
        answer = await ask_fn(spec)
        formatted = format_claude_ask_user_answer(answer, tool_input.get('questions') or [])
    except QuestionTurnCancelled:
        return False, 'The user cancelled the question.'
    except QuestionChannelUnavailable:
        return False, 'Ask User requires an active interactive chat channel.'
    except (QuestionValidationError, UnsupportedElicitationError) as exc:
        return False, f'Invalid AskUserQuestion input: {exc}'
    except Exception as exc:  # noqa: BLE001 - report cleanly instead of crashing bridge
        logger.warning('Claude AskUserQuestion failed unexpectedly: %s', exc)
        return False, f'Could not ask the user: {exc}'

    return True, {'updatedInput': {**tool_input, 'answers': formatted['answers']}}
