"""Check an agent's card and turn it into one clean shape.

What the agent may send (``normalize`` takes any of these):

- A nested tree: ``{"type": "Card", "props": {"title": ...}, "children": [...]}``.
  Props may also sit directly on the element (``{"type": "Field", "label": ...}``).
- json-render's flat form: ``{"root": "c", "elements": {"c": {"type", "props", "children": [ids]}}}``.
- A bare card: ``{"title": ..., "children": [...]}``.

What comes out (stored on the tool outcome and drawn by the chat)::

    {"id", "title", "subtitle", "blocks": [block, ...]}

v1 cards keep their exact shape. v2 reactive cards additionally carry
``"version": 2`` plus optional ``"state"`` and ``"derived"`` maps, reactive
``visibleWhen`` / ``{"$expr": "..."}`` / ``repeat`` bindings, and the full
16-primitive catalog (``stack``, ``grid``, ``tabs``, ``fields``, ``chart``,
``table``, ``diff``, ``code``, ``callout``, ``progress``, ``slider``,
``toggle``, ``select``, ``input``, ``actions``, ``embed``) alongside v1
``text``, ``image``, ``divider``, and ``section``.

Anything wrong is collected as a readable issue with its path, so the model can
fix the card on its next step. In streaming mode (``strict=False``), incomplete
trailing nodes are dropped instead of raising ``CardError``.
"""
from __future__ import annotations

import difflib
import json
import math
import re
import secrets
from html.parser import HTMLParser
from typing import Any
from urllib.parse import unquote

from cognitrix.cards.expr import (
    BLOCKED_KEYS,
    MAX_OUTPUT_CHARS,
    ExprError,
    bounded_serialize,
    evaluate_derived,
    evaluate_expr,
    extract_state_refs,
    validate_expr,
)

MAX_ELEMENTS = 120
MAX_DEPTH = 4
MAX_TEXT = 4000
MAX_LABEL = 200
MAX_TABLE_ROWS = 50
MAX_TABLE_COLUMNS = 8
MAX_CHARTS = 4
MAX_CHART_POINTS = 40
MAX_CHART_SERIES = 4
MAX_BUTTONS = 6
MAX_IMAGE_DATA = 1_000_000

MAX_STATE_KEYS = 64
MAX_STATE_BYTES = 32_768
MAX_STATE_DEPTH = 3
MAX_DERIVED_KEYS = 32
MAX_REPEAT_ITEMS = 50
MAX_EMBED_HTML = 128 * 1024
EMBED_HEIGHT_MIN = 120
EMBED_HEIGHT_MAX = 560
EMBED_HEIGHT_DEFAULT = 320
MAX_CODE_TEXT = 32_000
MAX_DIFF_TEXT = 64_000
MAX_BUTTON_STATE_JSON = 1024
MAX_SELECT_OPTIONS = 50
MAX_PROGRESS_STEPS = 20
MAX_TABS = 12
MAX_SPARKLINE_POINTS = 40
MAX_OPS_PER_BUTTON = 16

CHART_KINDS = ('bar', 'line', 'area', 'pie', 'scatter')
BUTTON_STYLES = ('default', 'primary', 'danger')
BUTTON_KINDS = ('agent_message', 'local', 'stage', 'link', 'copy')
TONES = ('neutral', 'good', 'bad')
CALLOUT_TONES = ('neutral', 'info', 'ok', 'warn', 'danger')
PROGRESS_TONES = ('neutral', 'info', 'ok', 'warn', 'danger')
PROGRESS_STEP_STATUSES = ('pending', 'active', 'done', 'error')
STACK_DIRECTIONS = ('vertical', 'horizontal')
STACK_GAPS = ('xs', 'sm', 'md', 'lg')
STACK_SURFACES = ('none', 'subtle', 'panel')
TABS_VARIANTS = ('underline', 'pill')
DIFF_LAYOUTS = ('auto', 'unified', 'split')
SLIDER_FORMATS = ('number', 'currency', 'percent')
SELECT_VARIANTS = ('auto', 'segmented', 'dropdown')
INPUT_TYPES = ('text', 'number', 'search')

_RESERVED_STATE_KEYS = frozenset({'state', 'item', 'index'})

# json-render, Chat SDK, Adaptive Card, and Intelligent UI v2 names.
_ALIASES = {
    'card': 'card',
    'section': 'section', 'container': 'section', 'group': 'section',
    'stack': 'stack', 'vstack': 'vstack', 'hstack': 'hstack', 'row': 'hstack', 'column': 'vstack', 'flex': 'stack', 'box': 'stack',
    'grid': 'grid', 'columns': 'grid',
    'tabs': 'tabs', 'tabgroup': 'tabs', 'tabset': 'tabs',
    'tab': 'tab', 'tabpanel': 'tab',
    'text': 'text', 'cardtext': 'text', 'markdown': 'text', 'textblock': 'text', 'paragraph': 'text',
    'fields': 'fields', 'factset': 'fields', 'stats': 'fields', 'metrics': 'fields',
    'field': 'field', 'fact': 'field', 'stat': 'field', 'metric': 'field',
    'table': 'table',
    'chart': 'chart',
    'image': 'image',
    'divider': 'divider', 'separator': 'divider',
    'diff': 'diff', 'codediff': 'diff', 'compare': 'diff',
    'code': 'code', 'codeblock': 'code', 'snippet': 'code',
    'callout': 'callout', 'alert': 'callout', 'banner': 'callout', 'notice': 'callout',
    'progress': 'progress', 'progressbar': 'progress', 'steps': 'steps', 'stepper': 'steps', 'pipeline': 'steps',
    'slider': 'slider', 'range': 'slider',
    'toggle': 'toggle', 'switch': 'toggle', 'checkbox': 'toggle',
    'select': 'select', 'dropdown': 'select', 'segmented': 'segmented', 'radio': 'select', 'picker': 'select',
    'input': 'input', 'textfield': 'input', 'textinput': 'input', 'numberinput': 'numberinput', 'searchinput': 'searchinput',
    'actions': 'actions', 'actionset': 'actions', 'actionbar': 'actions', 'buttons': 'actions',
    'button': 'button', 'linkbutton': 'linkbutton', 'link': 'linkbutton',
    'embed': 'embed', 'html': 'embed', 'htmlembed': 'embed', 'sandbox': 'embed',
    'repeat': 'repeat', 'foreach': 'repeat', 'each': 'repeat',
}

_ACTION_ID = re.compile(r'^[A-Za-z0-9_.:-]{1,64}$')
_DATA_IMAGE = re.compile(r'^data:image/(png|jpeg|gif|webp);base64,[A-Za-z0-9+/=\s]+$')
_SAFE_HTTP_URL = re.compile(r'^https?://[^\s/?#\\\x00-\x1f\x7f]+(?:[/?#][^\s\\\x00-\x1f\x7f]*)?$')
_SAFE_HTTPS_URL = re.compile(r'^https://[^\s/?#\\\x00-\x1f\x7f]+(?:[/?#][^\s\\\x00-\x1f\x7f]*)?$')
_SAFE_INTERNAL_URL = re.compile(r'^/(?!/)[^\s\\\x00-\x1f\x7f]*$')
_SAFE_API_IMAGE = re.compile(r'^/api/v1/[^\s\\\x00-\x1f\x7f]+$')
_META_REFRESH_RE = re.compile(
    r'<\s*meta(?:/|\s)[^<>]*\bhttp-equiv\s*=\s*(?:"\s*refresh\s*"|\'\s*refresh\s*\'|refresh(?:\s|/|>|$))',
    re.IGNORECASE,
)


class _MetaRefreshDetector(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.found = False

    def _check_attrs(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self.found or tag.lower() != 'meta':
            return
        for name, val in attrs:
            if name and name.lower() == 'http-equiv' and val is not None and val.strip().lower() == 'refresh':
                self.found = True
                return

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._check_attrs(tag, attrs)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._check_attrs(tag, attrs)


def _has_meta_refresh(html: str) -> bool:
    if _META_REFRESH_RE.search(html):
        return True
    detector = _MetaRefreshDetector()
    try:
        detector.feed(html)
        detector.close()
    except Exception:
        return True
    return detector.found


def _iteratively_unquote(text: str, max_rounds: int = 8) -> str | None:
    cur = text
    for _ in range(max_rounds):
        nxt = unquote(cur)
        if nxt == cur:
            return cur
        cur = nxt
    return None


def _is_safe_api_image_url(url: str) -> bool:
    if not _SAFE_API_IMAGE.match(url) or '//' in url:
        return False
    decoded_full = _iteratively_unquote(url)
    if decoded_full is None:
        return False
    if '\\' in decoded_full or any(ord(ch) < 0x20 or ord(ch) == 0x7f for ch in decoded_full):
        return False
    path_only = url.split('?', 1)[0].split('#', 1)[0]
    decoded_path = _iteratively_unquote(path_only)
    if decoded_path is None:
        return False
    if not decoded_path.startswith('/api/v1/'):
        return False
    if '//' in decoded_path or '\\' in decoded_path or '..' in decoded_path:
        return False
    return True


def _collapse_newlines(text: str) -> str:
    return re.sub(r'[\r\n]+', ' ', text).strip()


class CardError(ValueError):
    """The card could not be shown; ``issues`` says why, one line each."""

    def __init__(self, issues: list[str]):
        self.issues = issues[:20]
        super().__init__('; '.join(self.issues))


class _Checker:
    def __init__(self, *, strict: bool = True) -> None:
        self.issues: list[str] = []
        self.count = 0
        self.charts = 0
        self.buttons = 0
        self.strict = strict
        self.is_v2 = False
        self.known_keys: set[str] = set()
        self.derived_keys: set[str] = set()

    def bad(self, path: str, message: str) -> None:
        self.issues.append(f'{path}: {message}')


def _kind(node: dict[str, Any]) -> str:
    return _ALIASES.get(re.sub(r'[\s_-]', '', str(node.get('type') or '')).lower(), '')


def _props(node: dict[str, Any]) -> dict[str, Any]:
    props = node.get('props')
    merged = {k: v for k, v in node.items() if k not in ('type', 'props', 'children', 'key', 'id')}
    if isinstance(props, dict):
        merged.update(props)
    return merged


def _text(value: Any, limit: int = MAX_LABEL) -> str:
    if value is None:
        return ''
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return str(value).strip()[:limit]


def _raw_str(value: Any, limit: int) -> str:
    """String preserving leading/trailing indentation (for code/diff/html)."""
    if value is None:
        return ''
    return str(value)[:limit]


def _number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int | float):
        try:
            f = float(value)
        except OverflowError:
            return None
        return f if math.isfinite(f) else None
    if isinstance(value, str):
        cleaned = re.sub(r'[,$€£%\s]', '', value)
        try:
            number = float(cleaned)
        except ValueError:
            return None
        return number if math.isfinite(number) else None
    return None


def _exact_number(value: Any) -> int | float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        try:
            return value if math.isfinite(value) else None
        except OverflowError:
            return None
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    return None


def _is_expr_obj(value: Any) -> bool:
    return isinstance(value, dict) and '$expr' in value


def _check_safe_key(key: Any, path: str, c: _Checker, *, forbid_reserved: bool = False,
                    forbid_derived: bool = False) -> str | None:
    if not isinstance(key, str) or not key.strip():
        c.bad(path, 'key must be a non-empty string')
        return None
    k = key.strip()
    if len(k) > 64:
        c.bad(path, f'key "{k[:32]}..." exceeds 64 characters')
        return None
    if k in BLOCKED_KEYS or k.startswith('__'):
        c.bad(path, f'blocked key "{k}" is not allowed')
        return None
    if forbid_reserved and k in _RESERVED_STATE_KEYS:
        c.bad(path, f'key "{k}" cannot shadow reserved identifier')
        return None
    if forbid_derived and k in c.derived_keys:
        c.bad(path, f'key "{k}" is a read-only derived key')
        return None
    return k


def _validate_expr_value(
    raw: dict[str, Any],
    path: str,
    c: _Checker,
    *,
    allow_item: bool = False,
) -> dict[str, str] | None:
    c.is_v2 = True
    src = raw.get('$expr')
    if not isinstance(src, str) or not src.strip():
        c.bad(path, '$expr must be a non-empty expression string')
        return None
    extra_keys = [k for k in raw if k != '$expr']
    if extra_keys:
        c.bad(path, f'$expr object has unexpected key(s): {", ".join(str(k) for k in extra_keys)}')
        return None
    try:
        validate_expr(src, known_state_keys=c.known_keys, allow_item=allow_item)
    except ExprError as exc:
        c.bad(path, str(exc))
        return None
    return {'$expr': src.strip()}


def _text_or_expr(
    value: Any,
    path: str,
    c: _Checker,
    *,
    limit: int = MAX_LABEL,
    allow_item: bool = False,
    preserve_ws: bool = False,
) -> str | dict[str, str] | None:
    if _is_expr_obj(value):
        return _validate_expr_value(value, path, c, allow_item=allow_item)
    return _raw_str(value, limit) if preserve_ws else _text(value, limit)


def _num_or_expr(
    value: Any,
    path: str,
    c: _Checker,
    *,
    allow_item: bool = False,
) -> int | float | dict[str, str] | None:
    if _is_expr_obj(value):
        return _validate_expr_value(value, path, c, allow_item=allow_item)
    n = _exact_number(value)
    if n is not None:
        return n
    parsed = _number(value)
    return parsed


def _check_json_value(value: Any, path: str, c: _Checker, depth: int) -> tuple[bool, Any]:
    """Validate a JSON value inside state or a local set op (depth <= MAX_STATE_DEPTH)."""
    if value is None or isinstance(value, bool | str):
        return True, value
    if isinstance(value, int):
        try:
            if not math.isfinite(value):
                c.bad(path, 'integer value is out of finite range')
                return False, None
        except OverflowError:
            c.bad(path, 'integer value is out of finite range')
            return False, None
        return True, value
    if isinstance(value, float):
        if not math.isfinite(value):
            c.bad(path, 'non-finite float (NaN/Inf) is not allowed')
            return False, None
        return True, value
    if isinstance(value, list):
        if depth >= MAX_STATE_DEPTH:
            c.bad(path, f'state exceeds maximum nesting depth ({MAX_STATE_DEPTH})')
            return False, None
        clean_list: list[Any] = []
        ok_all = True
        for i, item in enumerate(value):
            ok, clean_item = _check_json_value(item, f'{path}[{i}]', c, depth + 1)
            if ok:
                clean_list.append(clean_item)
            else:
                ok_all = False
        return (ok_all if c.strict else True), clean_list
    if isinstance(value, dict):
        if depth >= MAX_STATE_DEPTH:
            c.bad(path, f'state exceeds maximum nesting depth ({MAX_STATE_DEPTH})')
            return False, None
        clean_dict: dict[str, Any] = {}
        ok_all = True
        for k, v in value.items():
            if not isinstance(k, str):
                c.bad(path, 'object keys must be strings')
                ok_all = False
                continue
            if k in BLOCKED_KEYS or k.startswith('__'):
                c.bad(f'{path}.{k}', f'blocked key "{k}" is not allowed')
                ok_all = False
                continue
            ok, clean_v = _check_json_value(v, f'{path}.{k}', c, depth + 1)
            if ok:
                clean_dict[k] = clean_v
            else:
                ok_all = False
        return (ok_all if c.strict else True), clean_dict
    c.bad(path, f'unsupported state value type "{type(value).__name__}"')
    return False, None


def _normalize_state(raw_state: Any, c: _Checker) -> dict[str, Any]:
    if not isinstance(raw_state, dict):
        c.bad('state', 'must be a JSON object')
        return {}
    c.is_v2 = True
    if len(raw_state) > MAX_STATE_KEYS:
        c.bad('state', f'at most {MAX_STATE_KEYS} keys (got {len(raw_state)})')
        if c.strict:
            return {}
    clean: dict[str, Any] = {}
    for k, v in list(raw_state.items())[:MAX_STATE_KEYS]:
        key = _check_safe_key(k, f'state.{k}', c, forbid_reserved=True)
        if key is None:
            continue
        ok, clean_v = _check_json_value(v, f'state.{key}', c, depth=1)
        if ok:
            clean[key] = clean_v
    try:
        encoded = json.dumps(clean, separators=(',', ':'), ensure_ascii=False).encode('utf-8')
    except (TypeError, ValueError):
        c.bad('state', 'must be JSON-serializable')
        return {}
    if len(encoded) > MAX_STATE_BYTES:
        c.bad('state', f'serialized state exceeds {MAX_STATE_BYTES} bytes (got {len(encoded)})')
        if not c.strict:
            return {}
    return clean


def _normalize_derived(raw_derived: Any, state_keys: set[str], c: _Checker) -> dict[str, str]:
    if not isinstance(raw_derived, dict):
        c.bad('derived', 'must be an object mapping key -> expression string')
        return {}
    c.is_v2 = True
    if len(raw_derived) > MAX_DERIVED_KEYS:
        c.bad('derived', f'at most {MAX_DERIVED_KEYS} derived keys (got {len(raw_derived)})')
        if c.strict:
            return {}

    # Pass 1: validate key names, reject collisions with state_keys / reserved / blocked keys.
    candidates: dict[str, str] = {}
    for k, expr_src in list(raw_derived.items())[:MAX_DERIVED_KEYS]:
        key = _check_safe_key(k, f'derived.{k}', c, forbid_reserved=True)
        if key is None:
            continue
        if key in state_keys:
            c.bad(f'derived.{key}', f'derived key "{key}" collides with state key')
            continue
        if key in candidates:
            c.bad(f'derived.{key}', f'duplicate derived key "{key}"')
            continue
        if not isinstance(expr_src, str) or not expr_src.strip():
            c.bad(f'derived.{key}', 'derived value must be a non-empty expression string')
            continue
        candidates[key] = expr_src.strip()

    if not candidates:
        return {}

    # Pass 2: validate every derived expression against state_keys | valid derived keys
    # so valid topological forward references are accepted.
    available = state_keys | set(candidates.keys())
    parsed: dict[str, Any] = {}
    clean: dict[str, str] = {}
    for key, expr_src in candidates.items():
        try:
            ast = validate_expr(expr_src, known_state_keys=available, allow_item=False)
        except ExprError as exc:
            c.bad(f'derived.{key}', str(exc))
            continue
        parsed[key] = ast
        clean[key] = expr_src

    if not parsed:
        return {}

    # Pass 3: Kahn topological sort to detect cycles immediately during normalize().
    valid_keys = list(parsed.keys())
    valid_set = set(valid_keys)
    dropped_candidates = set(candidates.keys()) - valid_set
    dependents: dict[str, list[str]] = {k: [] for k in valid_keys}
    in_degree: dict[str, int] = {}
    self_cyclic: set[str] = set()
    broken_dep: set[str] = set()

    for key in valid_keys:
        refs = extract_state_refs(parsed[key])
        if refs & dropped_candidates:
            broken_dep.add(key)
            in_degree[key] = 1
            continue
        key_deps = refs & valid_set
        if key in key_deps:
            c.bad(f'derived.{key}', f'cyclic derived expression: "{key}" references itself')
            self_cyclic.add(key)
        in_degree[key] = len(key_deps)
        for dep in key_deps:
            dependents[dep].append(key)

    queue = [k for k in valid_keys if in_degree[k] == 0]
    acyclic: set[str] = set()
    while queue:
        cur = queue.pop(0)
        acyclic.add(cur)
        for nxt in dependents[cur]:
            if nxt in broken_dep:
                continue
            in_degree[nxt] -= 1
            if in_degree[nxt] == 0:
                queue.append(nxt)

    remaining = [k for k in valid_keys if k not in acyclic and k not in broken_dep]
    if remaining:
        non_self = [k for k in remaining if k not in self_cyclic]
        if non_self:
            c.bad('derived', f'cyclic derived expressions detected: {", ".join(non_self)}')

    return {k: clean[k] for k in valid_keys if k in acyclic}


def _unflatten(spec: dict[str, Any], c: _Checker) -> dict[str, Any] | None:
    """json-render's {root, elements} map -> a nested tree."""
    elements = spec.get('elements')
    if not isinstance(elements, dict):
        c.bad('elements', 'must be an object of id -> element')
        return None
    seen: set[str] = set()

    def build(key: str, path: str) -> dict[str, Any] | None:
        if key in seen:
            c.bad(path, f'element "{key}" is used twice (or loops)')
            return None
        seen.add(key)
        raw = elements.get(key)
        if not isinstance(raw, dict):
            c.bad(path, f'no element with id "{key}"')
            return None
        node = dict(raw)
        kids = raw.get('children') or []
        node['children'] = [
            child for kid in (kids if isinstance(kids, list) else [])
            if (child := build(str(kid), f'elements.{kid}')) is not None
        ] if isinstance(kids, list) else []
        if kids and not isinstance(kids, list):
            c.bad(f'elements.{key}.children', 'must be a list of element ids')
        return node

    return build(str(spec.get('root') or ''), 'root')


def _children(node: dict[str, Any]) -> list[Any]:
    kids = node.get('children')
    if isinstance(kids, list):
        return kids
    blocks = node.get('blocks')
    if isinstance(blocks, list):
        return blocks
    return []


# The short form: {"title", "fields": [...], "chart": {...}, "table": {...},
# "text": "...", "buttons": [...]}, drawn in the order the keys come.
_SHORT_KEYS = {
    'fields': 'Fields', 'metrics': 'Fields', 'stats': 'Fields', 'facts': 'Fields',
    'chart': 'Chart', 'charts': 'Chart', 'table': 'Table', 'tables': 'Table',
    'text': 'Text', 'summary': 'Text', 'body': 'Text', 'markdown': 'Text', 'note': 'Text',
    'image': 'Image', 'images': 'Image',
    'buttons': 'Actions', 'actions': 'Actions', 'sections': 'Section',
    'callout': 'Callout', 'callouts': 'Callout',
    'code': 'Code', 'diff': 'Diff', 'progress': 'Progress',
    'tabs': 'Tabs', 'embed': 'Embed', 'stack': 'Stack', 'grid': 'Grid',
    'controls': 'Controls',
}
_ROOT_KEYS = {
    'type', 'props', 'children', 'blocks', 'key', 'id',
    'title', 'subtitle', 'description',
    'version', 'state', 'derived',
}


def _expand_short(root: dict[str, Any], c: _Checker) -> list[Any]:
    """Children for a card written in the short form."""
    props = _props(root)
    kids: list[Any] = []
    for key, value in props.items():
        kind = _SHORT_KEYS.get(key)
        if kind is None:
            if key not in _ROOT_KEYS and isinstance(value, dict | list):
                c.bad(key, f'unknown part "{key}"; use fields, chart, table, text, image, buttons or children')
            continue
        if kind == 'Controls' and isinstance(value, list):
            kids.extend(value)
            continue
        if kind == 'Tabs' and isinstance(value, list):
            kids.append({'type': 'Tabs', 'props': {'tabs': value}})
            continue
        items = value if isinstance(value, list) else [value]
        if kind == 'Fields':
            kids.append({'type': 'Fields', 'children': [
                {'type': 'Field', 'props': item} if isinstance(item, dict) else item for item in items]})
        elif kind == 'Actions':
            kids.append({'type': 'Actions', 'children': [
                {'type': 'Button', 'props': item} if isinstance(item, dict) and 'type' not in item else item
                for item in items]})
        elif kind == 'Text':
            kids.extend({'type': 'Text', 'props': {'text': item}} if isinstance(item, str) or _is_expr_obj(item)
                        else item for item in items)
        else:
            kids.extend({'type': kind, 'props': item} if isinstance(item, dict) and 'type' not in item
                        or (isinstance(item, dict) and kind == 'Chart') else item for item in items)
    return kids


def _normalize_tone(raw: Any, allowed: tuple[str, ...], aliases: dict[str, str], default: str,
                    path: str, c: _Checker, *, allow_item: bool = False) -> str | dict[str, str]:
    if _is_expr_obj(raw):
        expr = _validate_expr_value(raw, path, c, allow_item=allow_item)
        return expr if expr is not None else default
    if raw is None or str(raw).strip() == '':
        return default
    tone = str(raw).strip().lower()
    tone = aliases.get(tone, tone)
    if tone not in allowed:
        c.bad(path, f'tone must be one of {", ".join(allowed)}')
        return default
    return tone


def _field(props: dict[str, Any], path: str, c: _Checker, *, allow_item: bool = False) -> dict[str, Any] | None:
    raw_label = props.get('label') if props.get('label') is not None else (
        props.get('title') if props.get('title') is not None else props.get('name'))
    label = _text_or_expr(raw_label, f'{path}.label', c, limit=MAX_LABEL, allow_item=allow_item)
    if not label:
        c.bad(path, 'a Field needs a label')
        return None
    raw_val = props.get('value') if props.get('value') is not None else props.get('text')
    if _is_expr_obj(raw_val):
        value: Any = _validate_expr_value(raw_val, f'{path}.value', c, allow_item=allow_item)
        if value is None:
            return None
    else:
        value = _text(raw_val) or '–'
    raw_tone = props.get('tone') or props.get('trend') or props.get('sentiment')
    tone = _normalize_tone(
        raw_tone,
        TONES,
        {'positive': 'good', 'ok': 'good', 'negative': 'bad', 'danger': 'bad',
         'up': 'neutral', 'down': 'neutral', 'flat': 'neutral'},
        'neutral',
        path,
        c,
        allow_item=allow_item,
    )
    item: dict[str, Any] = {'label': label, 'value': value, 'tone': tone}
    raw_change = props.get('change') if props.get('change') is not None else props.get('delta')
    if raw_change is not None:
        change = _text_or_expr(raw_change, f'{path}.change', c, limit=40, allow_item=allow_item)
        if change:
            item['change'] = change
    if props.get('unit') is not None:
        unit = _text(props.get('unit'), 40)
        if unit:
            c.is_v2 = True
            item['unit'] = unit
    if props.get('sparkline') is not None:
        c.is_v2 = True
        raw_sp = props['sparkline']
        if _is_expr_obj(raw_sp):
            sp_expr = _validate_expr_value(raw_sp, f'{path}.sparkline', c, allow_item=allow_item)
            if sp_expr is not None:
                item['sparkline'] = sp_expr
        elif isinstance(raw_sp, list) and len(raw_sp) >= 2:
            if len(raw_sp) > MAX_SPARKLINE_POINTS:
                c.bad(f'{path}.sparkline', f'at most {MAX_SPARKLINE_POINTS} sparkline points')
            else:
                nums = [_number(v) for v in raw_sp]
                if any(n is None for n in nums):
                    c.bad(f'{path}.sparkline', 'sparkline values must all be numbers')
                else:
                    item['sparkline'] = [n for n in nums if n is not None]
        else:
            c.bad(f'{path}.sparkline', 'sparkline must be a list of at least 2 numbers or an $expr')
    return item


def _table(props: dict[str, Any], path: str, c: _Checker, *, allow_item: bool = False) -> dict[str, Any] | None:
    raw_cols = props.get('columns') or props.get('headers') or []
    raw_rows = props.get('rows') if props.get('rows') is not None else props.get('data')
    if raw_rows is None:
        raw_rows = []
    rows_is_expr = _is_expr_obj(raw_rows)
    if not isinstance(raw_cols, list) or (not rows_is_expr and not isinstance(raw_rows, list)):
        c.bad(path, 'columns and rows must be lists')
        return None
    keys: list[str] = []
    labels: list[str] = []
    has_explicit_keys = False
    for col in raw_cols:
        if isinstance(col, dict):
            key = _text(col.get('key') or col.get('id') or col.get('label') or col.get('header'))
            lbl = _text(col.get('label') or col.get('header') or key)
            if col.get('key') or col.get('id'):
                has_explicit_keys = True
            keys.append(key)
            labels.append(lbl)
        else:
            keys.append(_text(col))
            labels.append(_text(col))
    if not labels and not rows_is_expr and raw_rows and isinstance(raw_rows[0], dict):
        keys = labels = [_text(k) for k in raw_rows[0]]
    if not labels:
        c.bad(path, 'a Table needs columns')
        return None
    if len(labels) > MAX_TABLE_COLUMNS:
        c.bad(path, f'at most {MAX_TABLE_COLUMNS} columns (got {len(labels)})')
        return None

    out: dict[str, Any]
    if rows_is_expr:
        rows_expr = _validate_expr_value(raw_rows, f'{path}.rows', c, allow_item=allow_item)
        if rows_expr is None:
            return None
        out = {'type': 'table', 'columns': labels, 'columnKeys': keys, 'rows': rows_expr}
    else:
        if len(raw_rows) > MAX_TABLE_ROWS:
            c.bad(path, f'at most {MAX_TABLE_ROWS} rows (got {len(raw_rows)}); show the top rows and link to the rest')
            if c.strict:
                return None
            raw_rows = raw_rows[:MAX_TABLE_ROWS]
        rows: list[list[Any]] = []
        has_expr_cell = False
        for i, row in enumerate(raw_rows):
            if isinstance(row, dict):
                cells = [row.get(k, row.get(label, '')) for k, label in zip(keys, labels, strict=False)]
            elif isinstance(row, list):
                cells = list(row)
            else:
                c.bad(f'{path}.rows[{i}]', 'each row must be a list of cells or an object keyed by column')
                continue
            if len(cells) != len(labels):
                c.bad(f'{path}.rows[{i}]', f'has {len(cells)} cells but there are {len(labels)} columns')
                continue
            clean_row: list[Any] = []
            row_ok = True
            for j, cell in enumerate(cells):
                if _is_expr_obj(cell):
                    has_expr_cell = True
                    cell_expr = _validate_expr_value(cell, f'{path}.rows[{i}][{j}]', c, allow_item=allow_item)
                    if cell_expr is None:
                        row_ok = False
                        continue
                    clean_row.append(cell_expr)
                else:
                    clean_row.append(_text(cell))
            if row_ok:
                rows.append(clean_row)
        numeric = [
            bool(rows) and all(
                not isinstance(r[i], dict) and (_number(r[i]) is not None or r[i] in ('', '–', '-'))
                for r in rows
            )
            for i in range(len(labels))
        ]
        out = {'type': 'table', 'columns': labels, 'rows': rows, 'numeric': numeric}
        if has_explicit_keys and any(k != lbl for k, lbl in zip(keys, labels, strict=False)):
            out['columnKeys'] = keys
        if has_expr_cell:
            c.is_v2 = True

    if props.get('title') is not None:
        title = _text_or_expr(props.get('title'), f'{path}.title', c, limit=MAX_LABEL, allow_item=allow_item)
        if title:
            out['title'] = title

    if props.get('searchable') is not None:
        c.is_v2 = True
        out['searchable'] = bool(props['searchable'])
    if props.get('sortable') is not None:
        c.is_v2 = True
        out['sortable'] = bool(props['sortable'])
    raw_mvr = props.get('maxVisibleRows') if props.get('maxVisibleRows') is not None else props.get('max_visible_rows')
    if raw_mvr is not None:
        c.is_v2 = True
        mvr = _exact_number(raw_mvr)
        if mvr is None or int(mvr) < 1:
            c.bad(f'{path}.maxVisibleRows', 'must be a positive integer')
        else:
            out['maxVisibleRows'] = max(1, min(MAX_TABLE_ROWS, int(mvr)))
    raw_sel = props.get('selectStateKey') if props.get('selectStateKey') is not None else props.get('select_state_key')
    if raw_sel is not None:
        c.is_v2 = True
        sel_key = _check_safe_key(raw_sel, f'{path}.selectStateKey', c, forbid_reserved=True, forbid_derived=True)
        if sel_key is not None:
            out['selectStateKey'] = sel_key
            if 'columnKeys' not in out:
                out['columnKeys'] = keys
    return out


def _chart(props: dict[str, Any], path: str, c: _Checker, *, allow_item: bool = False) -> dict[str, Any] | None:
    c.charts += 1
    if c.charts > MAX_CHARTS:
        c.bad(path, f'at most {MAX_CHARTS} charts on one card')
        return None
    kind = str(props.get('kind') or props.get('chartType') or props.get('type') or 'bar').lower()
    if kind not in CHART_KINDS:
        c.bad(path, f'kind must be one of {", ".join(CHART_KINDS)} (got "{kind}")')
        return None
    if kind == 'scatter':
        c.is_v2 = True

    raw_labels = props.get('labels') if props.get('labels') is not None else props.get('categories')
    labels_is_expr = _is_expr_obj(raw_labels)
    labels: Any = []
    series: list[dict[str, Any]] = []
    data = props.get('data')

    if isinstance(data, list) and data and isinstance(data[0], dict):
        first = data[0]
        label_key = next((k for k in ('label', 'name', 'x', 'category') if k in first), None)
        if label_key is None:
            c.bad(path, 'data points need a label (or name, or x)')
            return None
        value_keys = [k for k in first if k != label_key and k not in ('color',)]
        labels = [_text(p.get(label_key), 60) for p in data]
        for key in value_keys[:MAX_CHART_SERIES]:
            name = '' if key in ('value', 'y') else _text(key, 60)
            series.append({'name': name, 'values': [p.get(key) for p in data]})
    else:
        if labels_is_expr:
            labels = _validate_expr_value(raw_labels, f'{path}.labels', c, allow_item=allow_item)
            if labels is None:
                return None
        else:
            labels = [_text(v, 60) for v in (raw_labels or [])] if isinstance(raw_labels, list) else []
        raw_series = props.get('series')
        if isinstance(raw_series, list) and raw_series:
            for i, s in enumerate(raw_series):
                if isinstance(s, dict):
                    values = s.get('values') if s.get('values') is not None else s.get('data')
                    if values is None:
                        values = []
                    if isinstance(values, list) and values and all(isinstance(p, dict) for p in values):
                        if not labels and not labels_is_expr:
                            labels = [_text(p.get('label', p.get('x', p.get('name'))), 60) for p in values]
                        values = [p.get('value', p.get('y')) for p in values]
                    series.append({'name': _text(s.get('name') or s.get('label'), 60), 'values': values})
                else:
                    c.bad(f'{path}.series[{i}]', 'each series is {"name", "values": [numbers]}')
        elif props.get('values') is not None and (isinstance(props['values'], list) or _is_expr_obj(props['values'])):
            series.append({'name': '', 'values': props['values']})

    if (not labels and not labels_is_expr) or not series:
        c.bad(path, 'a Chart needs labels and values: {"labels": [...], "series": [{"name", "values": [...]}]} '
                    'or {"data": [{"label", "value"}]}')
        return None
    if not labels_is_expr and len(labels) > MAX_CHART_POINTS:
        c.bad(path, f'at most {MAX_CHART_POINTS} points (got {len(labels)})')
        return None
    if len(series) > MAX_CHART_SERIES:
        c.bad(path, f'at most {MAX_CHART_SERIES} series (got {len(series)})')
        return None
    if kind == 'pie' and len(series) > 1:
        c.bad(path, 'a pie chart takes one series')
        return None

    clean: list[dict[str, Any]] = []
    if not c.strict and not labels_is_expr and isinstance(labels, list):
        # In streaming mode (strict=False), align partial series values with streamed labels
        # rather than dropping the entire chart while trailing points are still arriving.
        min_len = min(len(labels), MAX_CHART_POINTS)
        for s in series:
            raw_vals = s['values']
            if _is_expr_obj(raw_vals):
                continue
            vals_list = raw_vals if isinstance(raw_vals, list) else []
            valid_prefix = [n for n in (_number(v) for v in vals_list) if n is not None]
            min_len = min(min_len, len(valid_prefix))
        if min_len <= 0:
            return None
        labels = labels[:min_len]
    for i, s in enumerate(series):
        raw_vals = s['values']
        if _is_expr_obj(raw_vals):
            vals_expr = _validate_expr_value(raw_vals, f'{path}.series[{i}].values', c, allow_item=allow_item)
            if vals_expr is None:
                return None
            clean.append({'name': s['name'], 'values': vals_expr})
            continue
        values = raw_vals if isinstance(raw_vals, list) else []
        if not c.strict and not labels_is_expr:
            numbers = [n for n in (_number(v) for v in values) if n is not None][:len(labels)]
        else:
            if not labels_is_expr and len(values) != len(labels):
                c.bad(f'{path}.series[{i}]', f'has {len(values)} values but there are {len(labels)} labels')
                return None
            if len(values) > MAX_CHART_POINTS:
                c.bad(f'{path}.series[{i}]', f'at most {MAX_CHART_POINTS} points (got {len(values)})')
                return None
            numbers = [_number(v) for v in values]
            if any(n is None for n in numbers):
                c.bad(f'{path}.series[{i}]', 'values must all be numbers')
                return None
        if kind == 'pie' and any(n < 0 for n in numbers if n is not None):
            c.bad(f'{path}.series[{i}]', 'pie values cannot be negative')
            return None
        clean.append({'name': s['name'], 'values': numbers})

    out: dict[str, Any] = {'type': 'chart', 'kind': kind, 'labels': labels, 'series': clean}
    if props.get('title') is not None:
        title = _text_or_expr(props.get('title'), f'{path}.title', c, limit=80, allow_item=allow_item)
        if title:
            out['title'] = title
    unit = _text(props.get('unit'), 80)
    if unit:
        out['unit'] = unit

    raw_ref = props.get('referenceLine') if props.get('referenceLine') is not None else props.get('reference_line')
    if raw_ref is not None:
        c.is_v2 = True
        if isinstance(raw_ref, dict) and not _is_expr_obj(raw_ref):
            ref_val = _num_or_expr(raw_ref.get('value'), f'{path}.referenceLine.value', c, allow_item=allow_item)
            if ref_val is None:
                c.bad(f'{path}.referenceLine', 'referenceLine needs a numeric value or $expr')
            else:
                ref_obj: dict[str, Any] = {'value': ref_val}
                if raw_ref.get('label') is not None:
                    ref_lbl = _text_or_expr(raw_ref.get('label'), f'{path}.referenceLine.label', c,
                                            limit=60, allow_item=allow_item)
                    if ref_lbl:
                        ref_obj['label'] = ref_lbl
                out['referenceLine'] = ref_obj
        else:
            ref_val = _num_or_expr(raw_ref, f'{path}.referenceLine', c, allow_item=allow_item)
            if ref_val is None:
                c.bad(f'{path}.referenceLine', 'referenceLine needs a numeric value or $expr')
            else:
                out['referenceLine'] = {'value': ref_val}

    raw_sel = props.get('selectStateKey') if props.get('selectStateKey') is not None else props.get('select_state_key')
    if raw_sel is not None:
        c.is_v2 = True
        sel_key = _check_safe_key(raw_sel, f'{path}.selectStateKey', c, forbid_reserved=True, forbid_derived=True)
        if sel_key is not None:
            out['selectStateKey'] = sel_key

    return out


def _normalize_ops(raw_ops: Any, path: str, c: _Checker, *, allow_item: bool = False) -> list[dict[str, Any]] | None:
    if isinstance(raw_ops, dict):
        raw_ops = [raw_ops]
    if not isinstance(raw_ops, list) or not raw_ops:
        c.bad(path, 'local action needs a non-empty ops list')
        return None
    if len(raw_ops) > MAX_OPS_PER_BUTTON:
        c.bad(path, f'at most {MAX_OPS_PER_BUTTON} ops per button')
        return None
    clean: list[dict[str, Any]] = []
    for i, item in enumerate(raw_ops):
        op_path = f'{path}[{i}]'
        if not isinstance(item, dict):
            c.bad(op_path, 'each op must be an object')
            continue
        op_name = str(item.get('op') or '').strip().lower()
        if op_name == 'increment':
            op_name = 'inc'
        if op_name == 'set':
            key = _check_safe_key(item.get('key'), f'{op_path}.key', c, forbid_reserved=True, forbid_derived=True)
            if key is None:
                continue
            if 'value' not in item:
                c.bad(op_path, 'set op requires a value')
                continue
            raw_val = item['value']
            if _is_expr_obj(raw_val):
                expr_val = _validate_expr_value(raw_val, f'{op_path}.value', c, allow_item=allow_item)
                if expr_val is None:
                    continue
                clean.append({'op': 'set', 'key': key, 'value': expr_val})
            else:
                ok, clean_val = _check_json_value(raw_val, f'{op_path}.value', c, depth=1)
                if ok:
                    clean.append({'op': 'set', 'key': key, 'value': clean_val})
        elif op_name == 'toggle':
            key = _check_safe_key(item.get('key'), f'{op_path}.key', c, forbid_reserved=True, forbid_derived=True)
            if key is not None:
                clean.append({'op': 'toggle', 'key': key})
        elif op_name == 'inc':
            key = _check_safe_key(item.get('key'), f'{op_path}.key', c, forbid_reserved=True, forbid_derived=True)
            if key is None:
                continue
            raw_delta = item.get('delta') if item.get('delta') is not None else item.get('by')
            delta: int | float = 1
            if raw_delta is not None:
                d = _exact_number(raw_delta)
                if d is None:
                    c.bad(f'{op_path}.delta', 'delta must be a finite number')
                    continue
                delta = d
            op_obj: dict[str, Any] = {'op': 'inc', 'key': key, 'delta': delta}
            if item.get('min') is not None:
                mn = _exact_number(item['min'])
                if mn is None:
                    c.bad(f'{op_path}.min', 'min must be a finite number')
                    continue
                op_obj['min'] = mn
            if item.get('max') is not None:
                mx = _exact_number(item['max'])
                if mx is None:
                    c.bad(f'{op_path}.max', 'max must be a finite number')
                    continue
                op_obj['max'] = mx
            clean.append(op_obj)
        elif op_name == 'reset':
            op_obj = {'op': 'reset'}
            if item.get('keys') is not None:
                if not isinstance(item['keys'], list):
                    c.bad(f'{op_path}.keys', 'keys must be a list of state key strings')
                    continue
                clean_keys: list[str] = []
                for j, rk in enumerate(item['keys']):
                    k = _check_safe_key(rk, f'{op_path}.keys[{j}]', c, forbid_reserved=True, forbid_derived=True)
                    if k is not None:
                        clean_keys.append(k)
                op_obj['keys'] = clean_keys
            clean.append(op_obj)
        else:
            c.bad(op_path, f'unknown op "{op_name}"; use set, toggle, inc, or reset')
    return clean if clean else None


def _is_safe_link_url(url: str) -> bool:
    if not url:
        return False
    if url.startswith('//'):
        return False
    return bool(_SAFE_HTTP_URL.match(url) or _SAFE_INTERNAL_URL.match(url))


def _button(kind_alias: str, props: dict[str, Any], path: str, c: _Checker, *,
            allow_item: bool = False) -> dict[str, Any] | None:
    c.buttons += 1
    if c.buttons > MAX_BUTTONS:
        c.bad(path, f'at most {MAX_BUTTONS} buttons on one card')
        return None
    label = _text(props.get('label') or props.get('text') or props.get('title'), 60)
    if not label:
        c.bad(path, 'a button needs a label')
        return None

    explicit_kind = props.get('kind')
    url = str(props.get('url') or props.get('href') or '').strip()
    has_ops = props.get('ops') is not None
    raw_copy = props.get('copyText') if props.get('copyText') is not None else props.get('copy_text')

    if explicit_kind is not None:
        c.is_v2 = True
        btn_kind = str(explicit_kind).strip().lower()
        if btn_kind not in BUTTON_KINDS:
            c.bad(path, f'button kind must be one of {", ".join(BUTTON_KINDS)} (got "{btn_kind}")')
            return None
    elif has_ops:
        c.is_v2 = True
        btn_kind = 'local'
    elif raw_copy is not None:
        c.is_v2 = True
        btn_kind = 'copy'
    elif kind_alias == 'linkbutton' or url:
        btn_kind = 'link'
    else:
        btn_kind = 'agent_message'

    style = str(props.get('style') or 'default').lower()
    if style not in BUTTON_STYLES:
        style = 'default'

    if btn_kind == 'link':
        if not _is_safe_link_url(url):
            c.bad(path, 'a link button needs an http(s) url or internal /path')
            return None
        out: dict[str, Any] = {'label': label, 'url': url[:2000]}
        if explicit_kind is not None:
            out['kind'] = 'link'
            if props.get('style'):
                out['style'] = style
        return out

    if btn_kind == 'local':
        ops = _normalize_ops(props.get('ops'), f'{path}.ops', c, allow_item=allow_item)
        if not ops:
            return None
        return {'label': label, 'kind': 'local', 'ops': ops, 'style': style}

    if btn_kind == 'stage':
        return {'label': label, 'kind': 'stage', 'style': style}

    if btn_kind == 'copy':
        copy_src = raw_copy if raw_copy is not None else props.get('value')
        copy_val = _text_or_expr(copy_src, f'{path}.copyText', c, limit=MAX_TEXT, allow_item=allow_item, preserve_ws=True)
        if not copy_val:
            c.bad(path, 'a copy button needs copyText')
            return None
        return {'label': label, 'kind': 'copy', 'copyText': copy_val, 'style': style}

    # agent_message
    action = str(props.get('action') or props.get('actionId') or props.get('id') or '').strip()
    if not action:
        action = re.sub(r'[^a-z0-9]+', '_', label.lower()).strip('_')[:64] or 'button'
    if not _ACTION_ID.match(action):
        c.bad(path, 'action must be 1-64 letters, digits, _ . : or -')
        return None
    out = {'label': label, 'action': action, 'style': style}
    value = _text(props.get('value') or props.get('message') or props.get('prompt'), 200)
    if value:
        out['value'] = value

    raw_inc = props.get('includeState') if props.get('includeState') is not None else props.get('include_state')
    has_v2_btn = explicit_kind is not None
    if raw_inc is not None:
        c.is_v2 = True
        has_v2_btn = True
        if not isinstance(raw_inc, list):
            c.bad(f'{path}.includeState', 'includeState must be a list of state keys')
        else:
            inc_keys: list[str] = []
            for j, rk in enumerate(raw_inc[:32]):
                k = _check_safe_key(rk, f'{path}.includeState[{j}]', c, forbid_reserved=True)
                if k is not None and k not in inc_keys:
                    inc_keys.append(k)
            if inc_keys:
                out['includeState'] = inc_keys
    if props.get('repeatable') is not None:
        c.is_v2 = True
        has_v2_btn = True
        out['repeatable'] = bool(props['repeatable'])
    if has_v2_btn:
        out['kind'] = 'agent_message'
    return out


def _image(props: dict[str, Any], path: str, c: _Checker) -> dict[str, Any] | None:
    url = str(props.get('url') or props.get('src') or '').strip()
    alt = _text(props.get('alt') or props.get('title'))
    if not url or url.startswith('//'):
        c.bad(path, 'an Image needs an https url, same-origin /api/v1/... path, '
                    'or a small data:image/(png|jpeg|gif|webp);base64,... url')
        return None
    if _DATA_IMAGE.match(url) and len(url) <= MAX_IMAGE_DATA:
        return {'type': 'image', 'url': url, 'alt': alt, 'external': False}
    if _is_safe_api_image_url(url):
        return {'type': 'image', 'url': url, 'alt': alt, 'external': False}
    if _SAFE_HTTPS_URL.match(url):
        return {'type': 'image', 'url': url[:2000], 'alt': alt, 'external': True}
    c.bad(path, 'an Image needs an https url, same-origin /api/v1/... path, '
                'or a small data:image/(png|jpeg|gif|webp);base64,... url')
    return None


def _diff(props: dict[str, Any], path: str, c: _Checker, *, allow_item: bool = False) -> dict[str, Any] | None:
    c.is_v2 = True
    raw_before = props.get('before') if props.get('before') is not None else (
        props.get('old') if props.get('old') is not None else (
            props.get('original') if props.get('original') is not None else props.get('left')))
    raw_after = props.get('after') if props.get('after') is not None else (
        props.get('new') if props.get('new') is not None else (
            props.get('modified') if props.get('modified') is not None else props.get('right')))
    if raw_before is None and raw_after is None:
        c.bad(path, 'a Diff needs before and after strings')
        return None
    before = _text_or_expr(raw_before if raw_before is not None else '', f'{path}.before', c,
                           limit=MAX_DIFF_TEXT, allow_item=allow_item, preserve_ws=True)
    after = _text_or_expr(raw_after if raw_after is not None else '', f'{path}.after', c,
                          limit=MAX_DIFF_TEXT, allow_item=allow_item, preserve_ws=True)
    if before is None or after is None:
        return None
    layout = str(props.get('layout') or 'auto').strip().lower()
    if layout not in DIFF_LAYOUTS:
        c.bad(f'{path}.layout', f'layout must be one of {", ".join(DIFF_LAYOUTS)}')
        layout = 'auto'
    out: dict[str, Any] = {'type': 'diff', 'before': before, 'after': after, 'layout': layout}
    title = _text(props.get('title') or props.get('filename'))
    if title:
        out['title'] = title
    before_lbl = _text(props.get('beforeLabel') or props.get('before_label') or props.get('oldLabel'), 80)
    if before_lbl:
        out['beforeLabel'] = before_lbl
    after_lbl = _text(props.get('afterLabel') or props.get('after_label') or props.get('newLabel'), 80)
    if after_lbl:
        out['afterLabel'] = after_lbl
    lang = _text(props.get('language') or props.get('lang'), 40)
    if lang:
        out['language'] = lang
    raw_collapse = props.get('collapseUnchanged') if props.get('collapseUnchanged') is not None else props.get('collapse_unchanged')
    if raw_collapse is not None:
        out['collapseUnchanged'] = bool(raw_collapse)
    return out


def _code(props: dict[str, Any], path: str, c: _Checker, *, allow_item: bool = False) -> dict[str, Any] | None:
    c.is_v2 = True
    raw_code = props.get('code') if props.get('code') is not None else (
        props.get('content') if props.get('content') is not None else (
            props.get('source') if props.get('source') is not None else props.get('text')))
    code = _text_or_expr(raw_code, f'{path}.code', c, limit=MAX_CODE_TEXT, allow_item=allow_item, preserve_ws=True)
    if not code:
        c.bad(path, 'a Code block needs code')
        return None
    out: dict[str, Any] = {'type': 'code', 'code': code}
    lang = _text(props.get('language') or props.get('lang'), 40)
    if lang:
        out['language'] = lang
    filename = _text(props.get('filename') or props.get('file') or props.get('title'))
    if filename:
        out['filename'] = filename
    raw_hl = props.get('highlightLines') if props.get('highlightLines') is not None else props.get('highlight_lines')
    if raw_hl is not None:
        if isinstance(raw_hl, list):
            lines: list[int] = []
            for v in raw_hl[:100]:
                n = _exact_number(v)
                if n is not None and int(n) >= 1:
                    lines.append(int(n))
            if lines:
                out['highlightLines'] = lines
        else:
            c.bad(f'{path}.highlightLines', 'highlightLines must be a list of positive line numbers')
    raw_ln = props.get('showLineNumbers') if props.get('showLineNumbers') is not None else (
        props.get('show_line_numbers') if props.get('show_line_numbers') is not None else props.get('lineNumbers'))
    if raw_ln is not None:
        out['showLineNumbers'] = bool(raw_ln)
    if props.get('copyable') is not None:
        out['copyable'] = bool(props['copyable'])
    return out


def _callout(props: dict[str, Any], path: str, c: _Checker, *, allow_item: bool = False) -> dict[str, Any] | None:
    c.is_v2 = True
    raw_text = props.get('text') if props.get('text') is not None else (
        props.get('body') if props.get('body') is not None else (
            props.get('content') if props.get('content') is not None else (
                props.get('message') if props.get('message') is not None else props.get('description'))))
    text = _text_or_expr(raw_text, f'{path}.text', c, limit=MAX_TEXT, allow_item=allow_item)
    if not text:
        c.bad(path, 'a Callout needs text')
        return None
    raw_tone = props.get('tone') or props.get('variant') or props.get('severity') or props.get('level')
    tone = _normalize_tone(
        raw_tone,
        CALLOUT_TONES,
        {'good': 'ok', 'success': 'ok', 'warning': 'warn', 'error': 'danger', 'bad': 'danger'},
        'info',
        f'{path}.tone',
        c,
        allow_item=allow_item,
    )
    out: dict[str, Any] = {'type': 'callout', 'tone': tone, 'text': text}
    if props.get('title') is not None:
        title = _text_or_expr(props.get('title'), f'{path}.title', c, limit=MAX_LABEL, allow_item=allow_item)
        if title:
            out['title'] = title
    if props.get('collapsible') is not None:
        out['collapsible'] = bool(props['collapsible'])
    raw_dc = props.get('defaultCollapsed') if props.get('defaultCollapsed') is not None else props.get('default_collapsed')
    if raw_dc is not None:
        out['defaultCollapsed'] = bool(raw_dc)
    return out


def _progress(kind_alias: str, props: dict[str, Any], path: str, c: _Checker, *,
              allow_item: bool = False) -> dict[str, Any] | None:
    c.is_v2 = True
    raw_steps = props.get('steps')
    raw_mode = str(props.get('mode') or '').strip().lower()
    if raw_mode in ('bar', 'steps'):
        mode = raw_mode
    elif kind_alias == 'steps' or (raw_steps is not None and props.get('value') is None):
        mode = 'steps'
    else:
        mode = 'bar'

    out: dict[str, Any] = {'type': 'progress', 'mode': mode}
    raw_label = props.get('label') if props.get('label') is not None else props.get('title')
    if raw_label is not None:
        lbl = _text_or_expr(raw_label, f'{path}.label', c, limit=MAX_LABEL, allow_item=allow_item)
        if lbl:
            out['label'] = lbl
    if props.get('tone') is not None:
        out['tone'] = _normalize_tone(
            props.get('tone'),
            PROGRESS_TONES,
            {'good': 'ok', 'success': 'ok', 'warning': 'warn', 'error': 'danger', 'bad': 'danger'},
            'neutral',
            f'{path}.tone',
            c,
            allow_item=allow_item,
        )

    if mode == 'steps':
        if _is_expr_obj(raw_steps):
            steps_expr = _validate_expr_value(raw_steps, f'{path}.steps', c, allow_item=allow_item)
            if steps_expr is None:
                return None
            out['steps'] = steps_expr
            return out
        if not isinstance(raw_steps, list) or not raw_steps:
            c.bad(path, 'progress in steps mode needs a non-empty steps list')
            return None
        if len(raw_steps) > MAX_PROGRESS_STEPS:
            c.bad(path, f'at most {MAX_PROGRESS_STEPS} steps (got {len(raw_steps)})')
            if c.strict:
                return None
            raw_steps = raw_steps[:MAX_PROGRESS_STEPS]
        clean_steps: list[dict[str, Any]] = []
        for i, st in enumerate(raw_steps):
            sp = f'{path}.steps[{i}]'
            if isinstance(st, str):
                lbl = _text(st, MAX_LABEL)
                if lbl:
                    clean_steps.append({'label': lbl, 'status': 'pending'})
                continue
            if not isinstance(st, dict):
                c.bad(sp, 'each step must be an object with label and status')
                continue
            lbl = _text_or_expr(st.get('label') or st.get('title') or st.get('name'), f'{sp}.label', c,
                                limit=MAX_LABEL, allow_item=allow_item)
            if not lbl:
                c.bad(sp, 'a step needs a label')
                continue
            status = _normalize_tone(
                st.get('status'),
                PROGRESS_STEP_STATUSES,
                {'complete': 'done', 'completed': 'done', 'ok': 'done',
                 'running': 'active', 'in_progress': 'active', 'current': 'active',
                 'failed': 'error', 'danger': 'error'},
                'pending',
                f'{sp}.status',
                c,
                allow_item=allow_item,
            )
            step_obj: dict[str, Any] = {'label': lbl, 'status': status}
            raw_detail = st.get('detail') if st.get('detail') is not None else st.get('description')
            if raw_detail is not None:
                detail = _text_or_expr(raw_detail, f'{sp}.detail', c, limit=200, allow_item=allow_item)
                if detail:
                    step_obj['detail'] = detail
            clean_steps.append(step_obj)
        if not clean_steps:
            c.bad(path, 'progress in steps mode needs at least one valid step')
            return None
        out['steps'] = clean_steps
        return out

    # bar mode
    if props.get('value') is None:
        c.bad(path, 'progress bar needs a numeric value or $expr')
        return None
    val = _num_or_expr(props.get('value'), f'{path}.value', c, allow_item=allow_item)
    if val is None:
        c.bad(f'{path}.value', 'progress value must be a number or $expr')
        return None
    out['value'] = val
    if props.get('max') is not None:
        mx = _num_or_expr(props.get('max'), f'{path}.max', c, allow_item=allow_item)
        if mx is None or (isinstance(mx, int | float) and mx <= 0):
            c.bad(f'{path}.max', 'progress max must be a positive number or $expr')
            return None
        out['max'] = mx
    else:
        out['max'] = 100
    return out


def _slider(props: dict[str, Any], path: str, c: _Checker) -> dict[str, Any] | None:
    c.is_v2 = True
    raw_key = props.get('stateKey') or props.get('state_key') or props.get('bind') or props.get('name') or props.get('key')
    state_key = _check_safe_key(raw_key, f'{path}.stateKey', c, forbid_reserved=True, forbid_derived=True)
    label = _text(props.get('label') or props.get('title'))
    if not label:
        c.bad(path, 'a Slider needs a label')
    if state_key is None or not label:
        return None
    min_v = _exact_number(props.get('min')) if props.get('min') is not None else 0
    max_v = _exact_number(props.get('max')) if props.get('max') is not None else 100
    if min_v is None or max_v is None:
        c.bad(path, 'Slider min and max must be finite numbers')
        return None
    if min_v >= max_v:
        c.bad(path, f'Slider min ({min_v}) must be less than max ({max_v})')
        return None
    step_v: int | float = 1
    if props.get('step') is not None:
        s = _exact_number(props.get('step'))
        if s is None or s <= 0:
            c.bad(f'{path}.step', 'Slider step must be a positive number')
            return None
        step_v = s
    out: dict[str, Any] = {
        'type': 'slider', 'stateKey': state_key, 'label': label,
        'min': min_v, 'max': max_v, 'step': step_v,
    }
    unit = _text(props.get('unit'), 20)
    if unit:
        out['unit'] = unit
    if props.get('format') is not None:
        fmt = str(props['format']).strip().lower()
        if fmt not in SLIDER_FORMATS:
            c.bad(f'{path}.format', f'format must be one of {", ".join(SLIDER_FORMATS)}')
        else:
            out['format'] = fmt
    currency = _text(props.get('currency'), 10)
    if currency:
        out['currency'] = currency.upper()
    if props.get('disabled') is not None:
        out['disabled'] = bool(props['disabled'])
    return out


def _toggle(props: dict[str, Any], path: str, c: _Checker) -> dict[str, Any] | None:
    c.is_v2 = True
    raw_key = props.get('stateKey') or props.get('state_key') or props.get('bind') or props.get('name') or props.get('key')
    state_key = _check_safe_key(raw_key, f'{path}.stateKey', c, forbid_reserved=True, forbid_derived=True)
    label = _text(props.get('label') or props.get('title'))
    if not label:
        c.bad(path, 'a Toggle needs a label')
    if state_key is None or not label:
        return None
    out: dict[str, Any] = {'type': 'toggle', 'stateKey': state_key, 'label': label}
    desc = _text(props.get('description') or props.get('hint') or props.get('help'), 300)
    if desc:
        out['description'] = desc
    if props.get('disabled') is not None:
        out['disabled'] = bool(props['disabled'])
    return out


def _select(kind_alias: str, props: dict[str, Any], path: str, c: _Checker) -> dict[str, Any] | None:
    c.is_v2 = True
    raw_key = props.get('stateKey') or props.get('state_key') or props.get('bind') or props.get('name') or props.get('key')
    state_key = _check_safe_key(raw_key, f'{path}.stateKey', c, forbid_reserved=True, forbid_derived=True)
    label = _text(props.get('label') or props.get('title'))
    if not label:
        c.bad(path, 'a Select needs a label')
    raw_opts = props.get('options') if props.get('options') is not None else (
        props.get('choices') if props.get('choices') is not None else props.get('items'))
    if not isinstance(raw_opts, list) or not raw_opts:
        c.bad(path, 'a Select needs a non-empty options list')
        return None
    if len(raw_opts) > MAX_SELECT_OPTIONS:
        c.bad(path, f'at most {MAX_SELECT_OPTIONS} select options')
        if c.strict:
            return None
        raw_opts = raw_opts[:MAX_SELECT_OPTIONS]
    clean_opts: list[dict[str, str]] = []
    for i, opt in enumerate(raw_opts):
        if isinstance(opt, dict):
            val = _text(opt.get('value') if opt.get('value') is not None else opt.get('id') or opt.get('label'), 120)
            lbl = _text(opt.get('label') if opt.get('label') is not None else val, 120)
            if val or lbl:
                clean_opts.append({'value': val or lbl, 'label': lbl or val})
        elif isinstance(opt, str | int | float) and not isinstance(opt, bool):
            s = _text(opt, 120)
            if s:
                clean_opts.append({'value': s, 'label': s})
        else:
            c.bad(f'{path}.options[{i}]', 'each option must be a string or {"value", "label"}')
    if state_key is None or not label or not clean_opts:
        return None
    out: dict[str, Any] = {'type': 'select', 'stateKey': state_key, 'label': label, 'options': clean_opts}
    raw_var = props.get('variant')
    if raw_var is not None:
        var = str(raw_var).strip().lower()
        if var not in SELECT_VARIANTS:
            c.bad(f'{path}.variant', f'variant must be one of {", ".join(SELECT_VARIANTS)}')
        else:
            out['variant'] = var
    elif kind_alias == 'segmented':
        out['variant'] = 'segmented'
    if props.get('disabled') is not None:
        out['disabled'] = bool(props['disabled'])
    return out


def _input(kind_alias: str, props: dict[str, Any], path: str, c: _Checker) -> dict[str, Any] | None:
    c.is_v2 = True
    raw_key = props.get('stateKey') or props.get('state_key') or props.get('bind') or props.get('name') or props.get('key')
    state_key = _check_safe_key(raw_key, f'{path}.stateKey', c, forbid_reserved=True, forbid_derived=True)
    label = _text(props.get('label') or props.get('title'))
    if not label:
        c.bad(path, 'an Input needs a label')
    if state_key is None or not label:
        return None
    raw_type = props.get('inputType') or props.get('input_type') or props.get('mode') or props.get('kind')
    if raw_type is None:
        input_type = 'number' if kind_alias == 'numberinput' else 'search' if kind_alias == 'searchinput' else 'text'
    else:
        input_type = str(raw_type).strip().lower()
        if input_type not in INPUT_TYPES:
            c.bad(f'{path}.inputType', f'inputType must be one of {", ".join(INPUT_TYPES)}')
            input_type = 'text'
    out: dict[str, Any] = {'type': 'input', 'stateKey': state_key, 'label': label, 'inputType': input_type}
    placeholder = _text(props.get('placeholder'), 200)
    if placeholder:
        out['placeholder'] = placeholder
    unit = _text(props.get('unit') or props.get('suffix'), 20)
    if unit:
        out['unit'] = unit
    for bound in ('min', 'max', 'step'):
        if props.get(bound) is not None:
            num = _exact_number(props[bound])
            if num is None:
                c.bad(f'{path}.{bound}', f'{bound} must be a finite number')
            else:
                out[bound] = num
    if props.get('disabled') is not None:
        out['disabled'] = bool(props['disabled'])
    return out


def _embed(props: dict[str, Any], path: str, c: _Checker) -> dict[str, Any] | None:
    c.is_v2 = True
    title = _text(props.get('title') or props.get('label'))
    if not title:
        c.bad(path, 'an Embed needs a title')
        return None
    html = props.get('html')
    if not isinstance(html, str) or not html.strip():
        c.bad(path, 'an Embed needs non-empty html')
        return None
    if len(html.encode('utf-8')) > MAX_EMBED_HTML:
        c.bad(path, f'Embed html exceeds maximum size ({MAX_EMBED_HTML} bytes)')
        return None
    if _has_meta_refresh(html):
        c.bad(path, 'Embed html cannot contain <meta http-equiv="refresh">')
        return None
    fallback = _text(props.get('fallback'), MAX_TEXT)
    if not fallback:
        c.bad(path, 'an Embed requires non-empty fallback text')
        return None
    height = EMBED_HEIGHT_DEFAULT
    if props.get('height') is not None:
        h = _exact_number(props.get('height'))
        if h is None:
            c.bad(f'{path}.height', 'Embed height must be a number')
            return None
        height = max(EMBED_HEIGHT_MIN, min(EMBED_HEIGHT_MAX, int(round(h))))
    return {'type': 'embed', 'title': title, 'html': html, 'fallback': fallback, 'height': height}


def _normalize_repeat_cfg(raw_repeat: Any, path: str, c: _Checker, *,
                          allow_item: bool = False) -> dict[str, Any] | None:
    if not isinstance(raw_repeat, dict):
        c.bad(path, 'repeat must be an object with items (and optional keyExpr, template)')
        return None
    c.is_v2 = True
    raw_items = raw_repeat.get('items')
    items_val: Any = None
    if isinstance(raw_items, str) and raw_items.strip():
        try:
            validate_expr(raw_items, known_state_keys=c.known_keys, allow_item=allow_item)
        except ExprError as exc:
            c.bad(f'{path}.items', str(exc))
            return None
        items_val = raw_items.strip()
    elif _is_expr_obj(raw_items):
        items_expr = _validate_expr_value(raw_items, f'{path}.items', c, allow_item=allow_item)
        if items_expr is None:
            return None
        items_val = items_expr
    elif isinstance(raw_items, list):
        if len(raw_items) > MAX_REPEAT_ITEMS:
            c.bad(f'{path}.items', f'repeat allows at most {MAX_REPEAT_ITEMS} items (got {len(raw_items)})')
            if c.strict:
                return None
            raw_items = raw_items[:MAX_REPEAT_ITEMS]
        ok, clean_items = _check_json_value(raw_items, f'{path}.items', c, depth=1)
        if not ok:
            return None
        items_val = clean_items
    else:
        c.bad(f'{path}.items', 'repeat.items must be an expression string, $expr, or list')
        return None

    cfg: dict[str, Any] = {'items': items_val}
    raw_key_expr = raw_repeat.get('keyExpr') if raw_repeat.get('keyExpr') is not None else (
        raw_repeat.get('key_expr') if raw_repeat.get('key_expr') is not None else raw_repeat.get('itemKey'))
    if raw_key_expr is not None:
        if not isinstance(raw_key_expr, str) or not raw_key_expr.strip():
            c.bad(f'{path}.keyExpr', 'repeat.keyExpr must be a non-empty expression string')
            return None
        try:
            validate_expr(raw_key_expr, known_state_keys=c.known_keys, allow_item=True)
        except ExprError as exc:
            c.bad(f'{path}.keyExpr', str(exc))
            return None
        cfg['keyExpr'] = raw_key_expr.strip()
    return cfg


def _attach_reactive(block: dict[str, Any], props: dict[str, Any], path: str, c: _Checker, *,
                     allow_item: bool = False, repeat_cfg: dict[str, Any] | None = None) -> dict[str, Any] | None:
    raw_vw = props.get('visibleWhen') if props.get('visibleWhen') is not None else props.get('visible_when')
    if raw_vw is not None:
        c.is_v2 = True
        if not isinstance(raw_vw, str) or not raw_vw.strip():
            c.bad(f'{path}.visibleWhen', 'visibleWhen must be a non-empty expression string')
            if not c.strict:
                return None
        else:
            try:
                validate_expr(raw_vw, known_state_keys=c.known_keys, allow_item=allow_item)
                block['visibleWhen'] = raw_vw.strip()
            except ExprError as exc:
                c.bad(f'{path}.visibleWhen', str(exc))
                if not c.strict:
                    return None
    if repeat_cfg is not None:
        block['repeat'] = repeat_cfg
    return block


def _blocks(nodes: list[Any], path: str, c: _Checker, depth: int, *,
            allow_item: bool = False) -> list[dict[str, Any]]:
    blocks: list[dict[str, Any]] = []
    for i, node in enumerate(nodes):
        where = f'{path}[{i}]'
        c.count += 1
        if c.count > MAX_ELEMENTS:
            c.bad(where, f'a card holds at most {MAX_ELEMENTS} elements')
            return blocks
        if isinstance(node, str):
            if node.strip():
                blocks.append({'type': 'text', 'text': node.strip()[:MAX_TEXT]})
            continue
        if not isinstance(node, dict):
            c.bad(where, 'each child must be an element object')
            continue
        kind = _kind(node)
        props = _props(node)
        if not kind:
            c.bad(where, f'unknown element type "{node.get("type")}"; use Section, Stack, Grid, Tabs, Text, '
                         'Fields, Field, Table, Chart, Diff, Code, Callout, Progress, Slider, Toggle, Select, '
                         'Input, Image, Divider, Actions, Button, LinkButton, Embed or Repeat')
            continue

        # Handle block-level repeat before validating inner expressions so item/index are permitted.
        block_repeat: dict[str, Any] | None = None
        node_allow_item = allow_item
        if kind != 'repeat' and props.get('repeat') is not None:
            block_repeat = _normalize_repeat_cfg(props.get('repeat'), f'{where}.repeat', c, allow_item=allow_item)
            if block_repeat is None:
                continue
            node_allow_item = True

        out_block: dict[str, Any] | None = None

        if kind == 'repeat':
            if depth >= MAX_DEPTH:
                c.bad(where, f'nesting depth exceeds maximum ({MAX_DEPTH})')
                continue
            cfg = _normalize_repeat_cfg(props, where, c, allow_item=allow_item)
            if cfg is None:
                continue
            raw_tpl = props.get('template')
            if raw_tpl is None:
                kids = _children(node)
                if len(kids) == 1:
                    raw_tpl = kids[0]
                elif len(kids) > 1:
                    raw_tpl = {'type': 'Stack', 'children': kids}
            if not isinstance(raw_tpl, dict):
                c.bad(f'{where}.template', 'Repeat needs a template element')
                continue
            tpl_blocks = _blocks([raw_tpl], f'{where}.template', c, depth + 1, allow_item=True)
            if not tpl_blocks:
                continue
            out_block = {'type': 'repeat', **cfg, 'template': tpl_blocks[0]}

        elif kind in ('card', 'section'):
            if depth >= MAX_DEPTH:
                c.bad(where, f'nesting depth exceeds maximum ({MAX_DEPTH})')
                continue
            inner = _blocks(_children(node), f'{where}.children', c, depth + 1, allow_item=node_allow_item)
            section: dict[str, Any] = {'type': 'section', 'blocks': inner}
            title = _text(props.get('title'))
            if title:
                section['title'] = title
            if inner or title:
                out_block = section

        elif kind in ('stack', 'vstack', 'hstack'):
            c.is_v2 = True
            if depth >= MAX_DEPTH:
                c.bad(where, f'nesting depth exceeds maximum ({MAX_DEPTH})')
                continue
            raw_dir = props.get('direction')
            if raw_dir is None:
                direction = 'horizontal' if kind == 'hstack' else 'vertical'
            else:
                d = str(raw_dir).strip().lower()
                d = {'row': 'horizontal', 'h': 'horizontal', 'column': 'vertical', 'col': 'vertical', 'v': 'vertical'}.get(d, d)
                if d not in STACK_DIRECTIONS:
                    c.bad(f'{where}.direction', f'direction must be one of {", ".join(STACK_DIRECTIONS)}')
                    direction = 'vertical'
                else:
                    direction = d
            gap = str(props.get('gap') or 'md').strip().lower()
            if gap not in STACK_GAPS:
                c.bad(f'{where}.gap', f'gap must be one of {", ".join(STACK_GAPS)}')
                gap = 'md'
            surface = str(props.get('surface') or 'none').strip().lower()
            if surface not in STACK_SURFACES:
                c.bad(f'{where}.surface', f'surface must be one of {", ".join(STACK_SURFACES)}')
                surface = 'none'
            inner = _blocks(_children(node), f'{where}.children', c, depth + 1, allow_item=node_allow_item)
            if inner:
                stack_obj: dict[str, Any] = {
                    'type': 'stack', 'direction': direction, 'gap': gap, 'surface': surface, 'blocks': inner,
                }
                if props.get('divider'):
                    stack_obj['divider'] = True
                out_block = stack_obj

        elif kind == 'grid':
            c.is_v2 = True
            if depth >= MAX_DEPTH:
                c.bad(where, f'nesting depth exceeds maximum ({MAX_DEPTH})')
                continue
            raw_cols = props.get('cols') if props.get('cols') is not None else props.get('columns')
            cols: int | str = 'auto'
            if raw_cols is not None:
                if str(raw_cols).strip().lower() == 'auto':
                    cols = 'auto'
                else:
                    n = _exact_number(raw_cols)
                    if n is None or int(n) < 1 or int(n) > 4:
                        c.bad(f'{where}.cols', 'grid cols must be 1..4 or "auto"')
                    else:
                        cols = int(n)
            inner = _blocks(_children(node), f'{where}.children', c, depth + 1, allow_item=node_allow_item)
            if inner:
                grid_obj: dict[str, Any] = {'type': 'grid', 'cols': cols, 'blocks': inner}
                if props.get('gap') is not None:
                    gap = str(props['gap']).strip().lower()
                    if gap in STACK_GAPS:
                        grid_obj['gap'] = gap
                    else:
                        c.bad(f'{where}.gap', f'gap must be one of {", ".join(STACK_GAPS)}')
                raw_mcw = props.get('minColWidth') if props.get('minColWidth') is not None else props.get('min_col_width')
                if raw_mcw is not None:
                    mcw = _exact_number(raw_mcw)
                    if mcw is None or int(mcw) < 80:
                        c.bad(f'{where}.minColWidth', 'minColWidth must be a number >= 80')
                    else:
                        grid_obj['minColWidth'] = min(640, int(mcw))
                out_block = grid_obj

        elif kind == 'tabs':
            c.is_v2 = True
            if depth >= MAX_DEPTH:
                c.bad(where, f'nesting depth exceeds maximum ({MAX_DEPTH})')
                continue
            variant = str(props.get('variant') or 'underline').strip().lower()
            if variant not in TABS_VARIANTS:
                c.bad(f'{where}.variant', f'variant must be one of {", ".join(TABS_VARIANTS)}')
                variant = 'underline'
            raw_tabs = props.get('tabs') if isinstance(props.get('tabs'), list) else _children(node)
            if not isinstance(raw_tabs, list) or not raw_tabs:
                c.bad(where, 'Tabs needs at least one tab')
                continue
            if len(raw_tabs) > MAX_TABS:
                c.bad(where, f'at most {MAX_TABS} tabs (got {len(raw_tabs)})')
                if c.strict:
                    continue
                raw_tabs = raw_tabs[:MAX_TABS]
            clean_tabs: list[dict[str, Any]] = []
            used_ids: set[str] = set()
            for j, tab in enumerate(raw_tabs):
                tp = f'{where}.tabs[{j}]'
                if not isinstance(tab, dict):
                    c.bad(tp, 'each tab must be an object')
                    continue
                tprops = _props(tab) if _kind(tab) == 'tab' else tab
                lbl = _text(tprops.get('label') or tprops.get('title'), 80)
                if not lbl:
                    c.bad(tp, 'a tab needs a label')
                    continue
                tid = _text(tab.get('id') or tprops.get('id') or tprops.get('value') or tprops.get('key'), 64)
                if not tid:
                    tid = re.sub(r'[^a-z0-9]+', '_', lbl.lower()).strip('_')[:48] or f'tab_{j}'
                base_tid = tid
                suffix = 2
                while tid in used_ids:
                    tid = f'{base_tid}_{suffix}'
                    suffix += 1
                used_ids.add(tid)
                t_kids = _children(tab)
                t_blocks = _blocks(t_kids, f'{tp}.children', c, depth + 1, allow_item=node_allow_item)
                clean_tabs.append({'id': tid, 'label': lbl, 'blocks': t_blocks})
            if clean_tabs:
                tabs_obj: dict[str, Any] = {'type': 'tabs', 'variant': variant, 'tabs': clean_tabs}
                raw_sk = props.get('stateKey') or props.get('state_key')
                if raw_sk is not None:
                    sk = _check_safe_key(raw_sk, f'{where}.stateKey', c, forbid_reserved=True, forbid_derived=True)
                    if sk is not None:
                        tabs_obj['stateKey'] = sk
                default_tab = _text(props.get('defaultTab') or props.get('default_tab') or props.get('activeTab'), 64)
                if default_tab:
                    tabs_obj['defaultTab'] = default_tab
                out_block = tabs_obj

        elif kind == 'text':
            raw_t = props.get('text') if props.get('text') is not None else (
                props.get('content') if props.get('content') is not None else (
                    props.get('markdown') if props.get('markdown') is not None else props.get('value')))
            text = _text_or_expr(raw_t, f'{where}.text', c, limit=MAX_TEXT, allow_item=node_allow_item)
            if text:
                out_block = {'type': 'text', 'text': text}
            else:
                c.bad(where, 'a Text needs text')

        elif kind in ('fields', 'field'):
            raw = _children(node) if kind == 'fields' else [node]
            if kind == 'fields' and not raw and isinstance(props.get('items') or props.get('fields'), list):
                raw = props.get('items') or props.get('fields')
            items = []
            for j, child in enumerate(raw):
                if isinstance(child, dict):
                    item = _field(_props(child), f'{where}.children[{j}]', c, allow_item=node_allow_item)
                    if item:
                        items.append(item)
            if items:
                if (blocks and blocks[-1]['type'] == 'fields' and kind == 'field'
                        and not props.get('visibleWhen') and not props.get('visible_when')
                        and block_repeat is None and 'visibleWhen' not in blocks[-1] and 'repeat' not in blocks[-1]):
                    blocks[-1]['items'].append(items[0])
                    continue
                out_block = {'type': 'fields', 'items': items[:12]}

        elif kind == 'table':
            out_block = _table(props, where, c, allow_item=node_allow_item)

        elif kind == 'chart':
            out_block = _chart(props, where, c, allow_item=node_allow_item)

        elif kind == 'image':
            out_block = _image(props, where, c)

        elif kind == 'divider':
            out_block = {'type': 'divider'}

        elif kind == 'diff':
            out_block = _diff(props, where, c, allow_item=node_allow_item)

        elif kind == 'code':
            out_block = _code(props, where, c, allow_item=node_allow_item)

        elif kind == 'callout':
            out_block = _callout(props, where, c, allow_item=node_allow_item)

        elif kind in ('progress', 'steps'):
            out_block = _progress(kind, props, where, c, allow_item=node_allow_item)

        elif kind == 'slider':
            out_block = _slider(props, where, c)

        elif kind == 'toggle':
            out_block = _toggle(props, where, c)

        elif kind in ('select', 'segmented'):
            out_block = _select(kind, props, where, c)

        elif kind in ('input', 'numberinput', 'searchinput'):
            out_block = _input(kind, props, where, c)

        elif kind == 'embed':
            out_block = _embed(props, where, c)

        elif kind in ('actions', 'button', 'linkbutton'):
            raw = _children(node) if kind == 'actions' else [node]
            if kind == 'actions' and not raw and isinstance(props.get('buttons') or props.get('actions'), list):
                raw = props.get('buttons') or props.get('actions')
            buttons = []
            for j, child in enumerate(raw):
                if isinstance(child, dict):
                    button = _button(_kind(child), _props(child), f'{where}.children[{j}]', c,
                                     allow_item=node_allow_item)
                    if button:
                        buttons.append(button)
            if buttons:
                if (blocks and blocks[-1]['type'] == 'actions' and kind != 'actions'
                        and not props.get('visibleWhen') and not props.get('visible_when')
                        and block_repeat is None and 'visibleWhen' not in blocks[-1] and 'repeat' not in blocks[-1]):
                    blocks[-1]['buttons'].extend(buttons)
                    continue
                out_block = {'type': 'actions', 'buttons': buttons}

        elif kind == 'tab':
            c.bad(where, 'Tab must be placed inside a Tabs container')
            continue

        if out_block is not None:
            if block_repeat is not None and isinstance(props.get('repeat'), dict) and props['repeat'].get('template'):
                if depth >= MAX_DEPTH:
                    c.bad(f'{where}.repeat.template', f'nesting depth exceeds maximum ({MAX_DEPTH})')
                    continue
                tpl_blocks = _blocks([props['repeat']['template']], f'{where}.repeat.template', c,
                                     depth + 1, allow_item=True)
                if tpl_blocks:
                    block_repeat['template'] = tpl_blocks[0]
            attached = _attach_reactive(out_block, props, where, c, allow_item=node_allow_item,
                                        repeat_cfg=block_repeat)
            if attached is not None:
                blocks.append(attached)
    return blocks


def normalize(spec: Any, *, strict: bool = True) -> dict[str, Any]:
    """Check a card and return its clean shape, or raise CardError.

    When ``strict=False`` (progressive streaming mode), invalid or incomplete
    trailing nodes are dropped rather than raising ``CardError``.
    """
    c = _Checker(strict=strict)
    if not isinstance(spec, dict):
        raise CardError(['card: must be a JSON object'])
    root: dict[str, Any] | None = spec
    if 'elements' in spec and 'root' in spec:
        root = _unflatten(spec, c)
    if root is None:
        if strict:
            raise CardError(c.issues or ['card: no root element'])
        return {'id': 'card_' + secrets.token_hex(5), 'title': '', 'subtitle': '', 'blocks': []}
    if root.get('type') and _kind(root) != 'card':
        # A single element given on its own: wrap it while preserving outer state/derived/version.
        wrapper: dict[str, Any] = {'type': 'Card', 'children': [root]}
        for meta_key in ('version', 'state', 'derived'):
            if meta_key in spec and meta_key not in root:
                wrapper[meta_key] = spec[meta_key]
        root = wrapper
    props = _props(root)

    raw_version = props.get('version') if props.get('version') is not None else spec.get('version')
    explicit_version: int | None = None
    if raw_version is not None:
        if isinstance(raw_version, bool) or raw_version not in (1, 2):
            c.bad('version', 'version must be 1 or 2')
        else:
            explicit_version = int(raw_version)
            if explicit_version == 2:
                c.is_v2 = True

    raw_state = props.get('state') if props.get('state') is not None else spec.get('state')
    clean_state: dict[str, Any] = {}
    has_state = raw_state is not None
    if has_state:
        clean_state = _normalize_state(raw_state, c)
    c.known_keys = set(clean_state.keys())

    raw_derived = props.get('derived') if props.get('derived') is not None else spec.get('derived')
    clean_derived: dict[str, str] = {}
    has_derived = raw_derived is not None
    if has_derived:
        clean_derived = _normalize_derived(raw_derived, c.known_keys, c)
        c.derived_keys = set(clean_derived.keys())
        c.known_keys |= c.derived_keys

    title = _text(props.get('title'))
    subtitle = _text(props.get('subtitle') or props.get('description'), 300)
    kids = _children(root) or _expand_short(root, c)
    blocks = _blocks(kids, 'children', c, 0)
    if not title and not blocks:
        c.bad('card', 'needs a title or at least one child')
    if strict and c.issues:
        raise CardError(c.issues)

    out: dict[str, Any] = {
        'id': 'card_' + secrets.token_hex(5),
        'title': title,
        'subtitle': subtitle,
        'blocks': blocks,
    }
    if c.is_v2 or explicit_version == 2:
        out['version'] = 2
    elif explicit_version == 1:
        out['version'] = 1
    if clean_state:
        out['state'] = clean_state
    if clean_derived:
        out['derived'] = clean_derived
    return out


def _walk(blocks: list[dict[str, Any]]):
    for block in blocks:
        yield block
        kind = block.get('type')
        if kind in ('section', 'stack', 'grid'):
            yield from _walk(block.get('blocks') or [])
        elif kind == 'tabs':
            for tab in block.get('tabs') or []:
                yield from _walk(tab.get('blocks') or [])
        elif kind == 'repeat':
            tpl = block.get('template')
            if isinstance(tpl, dict):
                yield from _walk([tpl])
        repeat_cfg = block.get('repeat')
        if isinstance(repeat_cfg, dict):
            tpl = repeat_cfg.get('template')
            if isinstance(tpl, dict):
                yield from _walk([tpl])


def buttons_of(card: dict[str, Any]) -> list[dict[str, Any]]:
    """The card's agent action buttons (not links or local-only controls), in order."""
    return [
        b for block in _walk(card.get('blocks') or [])
        if block.get('type') == 'actions'
        for b in (block.get('buttons') or [])
        if 'action' in b and b.get('kind', 'agent_message') == 'agent_message'
    ]


def _serialize_button_state(state: dict[str, Any], allowlist: list[str]) -> str:
    filtered: dict[str, Any] = {}
    for key in allowlist:
        if (isinstance(key, str) and key not in BLOCKED_KEYS and not key.startswith('__')
                and key in state):
            filtered[key] = state[key]
    if not filtered:
        return ''
    try:
        encoded = json.dumps(filtered, separators=(',', ':'), ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError):
        encoded = ''
    if encoded and len(encoded) <= MAX_BUTTON_STATE_JSON:
        return encoded
    # Trim trailing keys to stay valid JSON within MAX_BUTTON_STATE_JSON.
    # If even the first allowlisted key exceeds the limit, omit state entirely.
    trimmed: dict[str, Any] = {}
    for k, v in filtered.items():
        candidate = {**trimmed, k: v}
        try:
            cand_str = json.dumps(candidate, separators=(',', ':'), ensure_ascii=False, allow_nan=False)
        except (TypeError, ValueError):
            continue
        if len(cand_str) <= MAX_BUTTON_STATE_JSON:
            trimmed[k] = v
        else:
            break
    if trimmed:
        return json.dumps(trimmed, separators=(',', ':'), ensure_ascii=False, allow_nan=False)
    return ''


def button_message(
    card: dict[str, Any],
    button: dict[str, Any],
    state: dict[str, Any] | None = None,
) -> str:
    """What the agent is told when someone presses a button."""
    parts: list[str] = []
    if button.get('value'):
        clean_value = _collapse_newlines(str(button['value']))
        if clean_value:
            parts.append(f'value: {clean_value}')
    if isinstance(state, dict) and isinstance(button.get('includeState'), list) and button['includeState']:
        state_json = _serialize_button_state(state, button['includeState'])
        if state_json:
            parts.append(f'state: {state_json}')
    extra = (', ' + ', '.join(parts)) if parts else ''
    title = _collapse_newlines(str(card.get('title') or '')) or 'card'
    label = _collapse_newlines(str(button.get('label') or ''))
    return f'[Pressed "{label}" on card "{title}" (action: {button["action"]}{extra})]'


# ---------------------------------------------------------------------------
# Static Markdown lowering (multi-channel fallback)
# ---------------------------------------------------------------------------

def _bar(value: float, top: float, width: int = 12) -> str:
    return '█' * max(1 if value > 0 else 0, round(value / top * width)) if top > 0 else ''


def _fmt(number: float) -> str:
    return f'{int(number):,}' if float(number).is_integer() else f'{number:,.2f}'.rstrip('0').rstrip('.')


def _safe_eval(expr_src: str, state: dict[str, Any], item: Any = None, index: int | None = None) -> Any:
    try:
        return evaluate_expr(expr_src, state, item=item, index=index)
    except ExprError:
        return None


def _resolve_val(value: Any, state: dict[str, Any], item: Any = None, index: int | None = None) -> Any:
    if _is_expr_obj(value):
        return _safe_eval(value['$expr'], state, item=item, index=index)
    return value


def _resolve_str(value: Any, state: dict[str, Any], item: Any = None, index: int | None = None) -> str:
    resolved = _resolve_val(value, state, item=item, index=index)
    return bounded_serialize(resolved, max_chars=MAX_OUTPUT_CHARS, abort_on_limit=False)


def _truthy(val: Any) -> bool:
    if val is None:
        return False
    if isinstance(val, bool):
        return val
    if isinstance(val, int | float):
        try:
            return math.isfinite(val) and val != 0
        except OverflowError:
            return False
    if isinstance(val, str | list | tuple | dict):
        return len(val) > 0
    return bool(val)


def _is_visible(block: dict[str, Any], state: dict[str, Any], item: Any = None, index: int | None = None) -> bool:
    vw = block.get('visibleWhen')
    if not isinstance(vw, str) or not vw:
        return True
    return _truthy(_safe_eval(vw, state, item=item, index=index))


def _chart_text(block: dict[str, Any], state: dict[str, Any], item: Any = None, index: int | None = None) -> str:
    raw_labels = _resolve_val(block.get('labels'), state, item=item, index=index)
    labels = [_text(v, 60) for v in raw_labels] if isinstance(raw_labels, list) else []
    if not labels:
        return ''
    resolved_series: list[dict[str, Any]] = []
    for s in block.get('series') or []:
        raw_vals = _resolve_val(s.get('values'), state, item=item, index=index)
        if not isinstance(raw_vals, list):
            continue
        nums = [_number(v) for v in raw_vals[:len(labels)]]
        vals = [n if n is not None else 0.0 for n in nums]
        if vals:
            resolved_series.append({'name': s.get('name', ''), 'values': vals})
    if not resolved_series:
        return ''

    width = max(len(label) for label in labels)
    unit = f' {block["unit"]}' if block.get('unit') else ''
    lines: list[str] = []
    if block['kind'] == 'pie':
        values = resolved_series[0]['values']
        total = sum(values) or 1
        for label, value in zip(labels, values, strict=False):
            lines.append(f'{label.ljust(width)}  {_fmt(value)}{unit} ({value / total:.0%})')
    elif block['kind'] == 'scatter':
        for s in resolved_series:
            if s['name'] and len(resolved_series) > 1:
                lines.append(s['name'])
            for label, value in zip(labels, s['values'], strict=False):
                lines.append(f'{label.ljust(width)}  {_fmt(value)}{unit}')
    else:
        top = max((v for s in resolved_series for v in s['values']), default=0)
        for s in resolved_series:
            if s['name'] and len(resolved_series) > 1:
                lines.append(s['name'])
            for label, value in zip(labels, s['values'], strict=False):
                lines.append(f'{label.ljust(width)} {_bar(value, top).ljust(12)} {_fmt(value)}{unit}')
    ref = block.get('referenceLine')
    if isinstance(ref, dict):
        ref_v = _number(_resolve_val(ref.get('value'), state, item=item, index=index))
        if ref_v is not None:
            ref_lbl = _resolve_str(ref.get('label'), state, item=item, index=index) or 'Ref'
            lines.append(f'{ref_lbl}: {_fmt(ref_v)}{unit}')
    return '\n'.join(lines)


def _table_text(block: dict[str, Any], state: dict[str, Any], item: Any = None, index: int | None = None) -> str:
    cols = block['columns']
    col_keys = block.get('columnKeys') or cols
    raw_rows = _resolve_val(block.get('rows'), state, item=item, index=index)
    if not isinstance(raw_rows, list):
        raw_rows = []
    rows: list[list[str]] = []
    for row in raw_rows[:MAX_TABLE_ROWS]:
        if isinstance(row, dict):
            cells = [_resolve_str(row.get(k, row.get(lbl, '')), state, item=item, index=index)
                     for k, lbl in zip(col_keys, cols, strict=False)]
            rows.append(cells)
        elif isinstance(row, list) and len(row) == len(cols):
            rows.append([_resolve_str(cell, state, item=item, index=index) for cell in row])
    numeric = block.get('numeric')
    if not isinstance(numeric, list) or len(numeric) != len(cols):
        numeric = [
            bool(rows) and all(_number(r[i]) is not None or r[i] in ('', '–', '-') for r in rows)
            for i in range(len(cols))
        ]
    widths = [min(24, max(len(cols[i]), *(len(r[i]) for r in rows))) if rows else len(cols[i])
              for i in range(len(cols))]

    def line(cells: list[str]) -> str:
        out = []
        for i, cell in enumerate(cells):
            cell = cell[:widths[i]]
            out.append(cell.rjust(widths[i]) if numeric[i] else cell.ljust(widths[i]))
        return '  '.join(out).rstrip()

    return '\n'.join([line(cols), *(line(r) for r in rows)])


def _fence(body: str, lang: str = '') -> str:
    ticks = '````' if '```' in body else '```'
    return f'{ticks}{lang}\n{body}\n{ticks}'


def _format_control_value(block: dict[str, Any], val: Any) -> str:
    kind = block['type']
    if kind == 'toggle':
        return 'On' if _truthy(val) else 'Off'
    if kind == 'select':
        sval = '' if val is None else str(val)
        for opt in block.get('options') or []:
            if str(opt.get('value')) == sval:
                return str(opt.get('label') or sval)
        return sval or '–'
    if kind == 'slider':
        num = _number(val)
        if num is None:
            return '–'
        fmt = block.get('format')
        if fmt == 'currency':
            cur = block.get('currency') or 'USD'
            sym = {'USD': '$', 'EUR': '€', 'GBP': '£'}.get(cur, f'{cur} ')
            return f'{sym}{_fmt(num)}'
        if fmt == 'percent':
            return f'{_fmt(num)}%'
        unit = f' {block["unit"]}' if block.get('unit') else ''
        return f'{_fmt(num)}{unit}'
    if kind == 'input':
        if val is None or val == '':
            return '–'
        unit = f' {block["unit"]}' if block.get('unit') else ''
        return f'{val}{unit}'
    return str(val) if val is not None else '–'


def _expand_repeat_items(repeat_cfg: dict[str, Any], state: dict[str, Any],
                         item: Any = None, index: int | None = None) -> list[Any]:
    raw_items = repeat_cfg.get('items')
    if isinstance(raw_items, str):
        resolved = _safe_eval(raw_items, state, item=item, index=index)
    elif _is_expr_obj(raw_items):
        resolved = _safe_eval(raw_items['$expr'], state, item=item, index=index)
    else:
        resolved = raw_items
    if not isinstance(resolved, list):
        return []
    return resolved[:MAX_REPEAT_ITEMS]


def _block_md(block: dict[str, Any], state: dict[str, Any], *,
              item: Any = None, index: int | None = None) -> list[str]:
    # Handle block-level repeat before visibleWhen because visibleWhen on a
    # block-level repeat is validated with allow_item=True and applies per item.
    if isinstance(block.get('repeat'), dict):
        repeat_cfg = block['repeat']
        has_tpl = isinstance(repeat_cfg.get('template'), dict)
        inner_block = repeat_cfg['template'] if has_tpl else {
            k: v for k, v in block.items() if k != 'repeat'
        }
        parts: list[str] = []
        for idx, el in enumerate(_expand_repeat_items(repeat_cfg, state, item=item, index=index)):
            if has_tpl and not _is_visible(block, state, item=el, index=idx):
                continue
            parts.extend(_block_md(inner_block, state, item=el, index=idx))
        return parts

    if not _is_visible(block, state, item=item, index=index):
        return []

    kind = block.get('type')

    # Handle standalone repeat block
    if kind == 'repeat':
        tpl = block.get('template')
        if not isinstance(tpl, dict):
            return []
        parts = []
        for idx, el in enumerate(_expand_repeat_items(block, state, item=item, index=index)):
            parts.extend(_block_md(tpl, state, item=el, index=idx))
        return parts

    if kind == 'text':
        t = _resolve_str(block.get('text'), state, item=item, index=index)
        return [t] if t else []

    if kind == 'fields':
        lines: list[str] = []
        for f in block.get('items') or []:
            lbl = _resolve_str(f.get('label'), state, item=item, index=index)
            val = _resolve_str(f.get('value'), state, item=item, index=index) or '–'
            unit = f' {f["unit"]}' if f.get('unit') else ''
            chg = _resolve_str(f.get('change'), state, item=item, index=index) if f.get('change') is not None else ''
            chg_str = f' ({chg})' if chg else ''
            lines.append(f'**{lbl}:** {val}{unit}{chg_str}')
        return ['\n'.join(lines)] if lines else []

    if kind == 'table':
        title = _resolve_str(block.get('title'), state, item=item, index=index) if block.get('title') else ''
        head = [f'**{title}**'] if title else []
        return [*head, f'```\n{_table_text(block, state, item=item, index=index)}\n```']

    if kind == 'chart':
        title = _resolve_str(block.get('title'), state, item=item, index=index) if block.get('title') else ''
        head = [f'**{title}**'] if title else []
        body = _chart_text(block, state, item=item, index=index)
        return [*head, f'```\n{body}\n```'] if body else head

    if kind == 'image':
        url = str(block.get('url') or '')
        return [f'[{block.get("alt") or "Image"}]({url})'] if url.startswith('https://') else []

    if kind == 'divider':
        return ['———']

    if kind == 'actions':
        links = [f'[{b["label"]}]({b["url"]})' for b in block.get('buttons') or []
                 if 'url' in b and str(b['url']).startswith('http')]
        return [' · '.join(links)] if links else []

    if kind == 'section':
        head = [f'**{block["title"]}**'] if block.get('title') else []
        return [*head, *(part for child in block.get('blocks') or []
                         for part in _block_md(child, state, item=item, index=index))]

    if kind == 'stack':
        rendered = [
            p for child in block.get('blocks') or []
            for p in _block_md(child, state, item=item, index=index) if p
        ]
        if block.get('divider') and len(rendered) > 1:
            joined: list[str] = []
            for idx, p in enumerate(rendered):
                if idx > 0:
                    joined.append('———')
                joined.append(p)
            return joined
        return rendered

    if kind == 'grid':
        return [
            p for child in block.get('blocks') or []
            for p in _block_md(child, state, item=item, index=index) if p
        ]

    if kind == 'tabs':
        parts = []
        for tab in block.get('tabs') or []:
            t_parts = [
                p for child in tab.get('blocks') or []
                for p in _block_md(child, state, item=item, index=index) if p
            ]
            if tab.get('label'):
                parts.append(f'**{tab["label"]}**')
            parts.extend(t_parts)
        return parts

    if kind == 'diff':
        before = _resolve_str(block.get('before'), state, item=item, index=index)
        after = _resolve_str(block.get('after'), state, item=item, index=index)
        head = [f'**{block["title"]}**'] if block.get('title') else []
        from_lbl = block.get('beforeLabel') or 'before'
        to_lbl = block.get('afterLabel') or 'after'
        diff_lines = list(difflib.unified_diff(
            before.splitlines(), after.splitlines(),
            fromfile=from_lbl, tofile=to_lbl, lineterm='',
        ))
        if not diff_lines:
            return [*head, '_No differences_']
        return [*head, _fence('\n'.join(diff_lines), 'diff')]

    if kind == 'code':
        code = _resolve_str(block.get('code'), state, item=item, index=index)
        if not code:
            return []
        head = [f'**{block["filename"]}**'] if block.get('filename') else []
        lang = block.get('language') or ''
        return [*head, _fence(code, lang)]

    if kind == 'callout':
        title = _resolve_str(block.get('title'), state, item=item, index=index) if block.get('title') else ''
        text = _resolve_str(block.get('text'), state, item=item, index=index)
        lines = []
        if title:
            lines.append(f'> **{title}**')
        for ln in text.splitlines() or ['']:
            lines.append(f'> {ln}' if ln else '>')
        return ['\n'.join(lines)]

    if kind == 'progress':
        label = _resolve_str(block.get('label'), state, item=item, index=index) if block.get('label') else ''
        if block.get('mode') == 'steps':
            raw_steps = _resolve_val(block.get('steps'), state, item=item, index=index)
            if not isinstance(raw_steps, list):
                return []
            step_lines: list[str] = []
            if label:
                step_lines.append(f'**{label}**')
            for st in raw_steps:
                if not isinstance(st, dict):
                    continue
                s_lbl = _resolve_str(st.get('label'), state, item=item, index=index)
                s_status = _resolve_str(st.get('status'), state, item=item, index=index) or 'pending'
                s_detail = _resolve_str(st.get('detail'), state, item=item, index=index) if st.get('detail') else ''
                mark = 'x' if s_status == 'done' else ' '
                suffix = ' *(in progress)*' if s_status == 'active' else ' *(error)*' if s_status == 'error' else ''
                det = f' — {s_detail}' if s_detail else ''
                step_lines.append(f'- [{mark}] {s_lbl}{suffix}{det}')
            return ['\n'.join(step_lines)] if step_lines else []
        val = _number(_resolve_val(block.get('value'), state, item=item, index=index)) or 0.0
        mx = _number(_resolve_val(block.get('max'), state, item=item, index=index)) or 100.0
        ratio = max(0.0, min(1.0, val / mx)) if mx > 0 else 0.0
        filled = round(ratio * 12)
        bar = '█' * filled + '░' * (12 - filled)
        pct = f'{round(ratio * 100)}%'
        prefix = f'**{label}:** ' if label else ''
        return [f'{prefix}{bar} {pct}']

    if kind in ('slider', 'toggle', 'select', 'input'):
        key = block.get('stateKey')
        val = state.get(key) if isinstance(key, str) else None
        formatted = _format_control_value(block, val)
        return [f'**{block["label"]}:** {formatted}']

    if kind == 'embed':
        # Security invariant: NEVER emit raw HTML; emit ONLY the fallback text.
        fallback = str(block.get('fallback') or '').strip()
        return [fallback] if fallback else []

    return []


def to_markdown(card: dict[str, Any], numbered_buttons: bool = False) -> str:
    """The card as Markdown, for chat apps and anywhere cards can't be drawn.

    Evaluates v2 ``state`` + ``derived`` + ``$expr`` + ``visibleWhen`` statically.
    Action buttons are left out (chat apps send them as real buttons), unless
    ``numbered_buttons``: then they are listed so a person can type the choice.
    """
    raw_state = card.get('state') if isinstance(card.get('state'), dict) else {}
    raw_derived = card.get('derived') if isinstance(card.get('derived'), dict) else {}
    try:
        effective_state = evaluate_derived(raw_state, raw_derived)
    except ExprError:
        effective_state = dict(raw_state)

    parts: list[str] = []
    if card.get('title'):
        parts.append(f'**{card["title"]}**' + (f'\n_{card["subtitle"]}_' if card.get('subtitle') else ''))
    elif card.get('subtitle'):
        parts.append(f'_{card["subtitle"]}_')
    for block in card.get('blocks') or []:
        parts.extend(p for p in _block_md(block, effective_state) if p)
    if numbered_buttons:
        options = buttons_of(card)
        if options:
            parts.append('Reply with: ' + ' · '.join(f'"{b["label"]}"' for b in options))
    return '\n\n'.join(parts)
