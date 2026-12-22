"""Deterministic templated replies that skip an extra LLM round for simple confirmations.

When a single-intent turn executes only allowlisted confirmation/lookup tools
and every call succeeds cleanly (no errors, denials, truncations, pending
approvals, or image attachments), ``maybe_template_reply`` formats a concise,
factual Markdown confirmation directly from the tool inputs and actual tool
output. Controlled by ``app_settings.get('COGNITRIX_TEMPLATED_REPLIES', 'true')``.
"""
from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Any

from cognitrix import app_settings
from cognitrix.safety.approval_gate import OPERATION_BLOCKED_PREFIX

_DISABLED_VALUES = frozenset({'false', '0', 'no', 'off'})

# Canonical allowlisted tool keys (normalized lowercase underscore form).
ALLOWLISTED_TOOLS: frozenset[str] = frozenset({
    'create_task',
    'update_task',
    'delete_task',
    'follow_up_later',
    'memory',
    'write_file',
    'edit_file',
    'app_status',
    'list_tasks',
    'get_task',
    'set_theme',
    'notify_me',
    'manage_inbox',
    'cancel_task_run',
})

# Cognitrix built-in tool names map to canonical allowlist keys.
_TOOL_ALIASES: dict[str, str] = {
    'write': 'write_file',
    'edit': 'edit_file',
}

_MEMORY_SAVE_ACTIONS = frozenset({'save', 'add', 'remember', 'create', 'store', 'new'})
_MEMORY_FORGET_ACTIONS = frozenset({'forget', 'delete', 'remove'})
_MEMORY_ALLOWED_ACTIONS = _MEMORY_SAVE_ACTIONS | _MEMORY_FORGET_ACTIONS

_INBOX_MARK_READ_ACTIONS = frozenset({'mark_read', 'read'})
_INBOX_ALERT_KINDS = frozenset({'alert', 'alerts', 'notification', 'notifications'})

# Maximum lengths for safe deterministic short-circuiting.
_MAX_USER_TEXT_CHARS = 500
_MAX_USER_NEWLINES = 2
_MAX_TOOL_OUTPUT_CHARS = 3500
_MAX_BATCH_CALLS = 6

# Quoted segments stripped before scanning user intent for multi-sentence/clause markers.
_QUOTED_RE = re.compile(r'```[\s\S]*?```|`[^`]*`|"[^"\n]*"|\'[^\'\n]*\'')
_ABBREV_RE = re.compile(
    r'\b(?:a\.m\.|p\.m\.|e\.g\.|i\.e\.|etc\.|vs\.|mr\.|mrs\.|ms\.|dr\.|st\.)',
    re.IGNORECASE,
)

# Multi-step, analytical, open-ended/broad-scope, or extra-question indicators anywhere in unquoted user_text.
_COMPLEX_INTENT_RE = re.compile(
    r'\b(?:'
    r'and\s+then|then|after\s+that|afterwards?|after|followed\s+by|'
    r'once\s+(?:done|finished|that\'?s\s+done)|when\s+(?:done|finished|that\'?s\s+done)|'
    r'before\s+(?:you|that)|before|also|plus|in\s+addition|as\s+well\s+as|finally|'
    r'throughout|everywhere|all\s+files|across|entire|whole|project|codebase|repo|repository|remaining|'
    r'explain|why|'
    r'should\s+i|what\s+do\s+you\s+think|do\s+you\s+think|'
    r'tell\s+me\s+(?:why|how|whether|if|about|which)|'
    r'walk\s+me\s+through|break\s+down|'
    r'how\s+(?:does|do|did|should|would|could|can|is|are|to)|'
    r'which\s+(?:one|ones|task|tasks|app|apps)|'
    r'most\s+(?:important|urgent)|'
    r'check\s+(?:if|whether|why)|'
    r'unless|instead|otherwise|whether|'
    r'and\s+(?:explain|tell|show|check|verify|test|run|send|email|search|find|'
    r'compare|review|analy[sz]e|summari[sz]e|debug|diagnos(?:e|is)|investigate|'
    r'recommend|suggest|advise|prioriti[sz]e|audit|open|read|list|'
    r'delete|remove|add|update|create|write|edit|notify|remind|ask|report|give|'
    r'help|fix|deploy|build|commit|push|let\s+me\s+know|'
    r'draft|restart|book|schedule|cancel|call|translate|format|post|share|publish|copy|move|install|'
    r'what|why|how|when|where|who|which|if|whether|can\s+you|could\s+you|please)'
    r')\b',
    re.IGNORECASE,
)

# Team/agent @mention handles (ignores email addresses like alice@example.com).
_MENTION_RE = re.compile(r'(?<!\w)@[A-Za-z0-9_][\w-]*')

# Analytical verbs when used as the primary requested action (not e.g. "set DEBUG = False"
# or "Create a task to review Q4 budget").
_ANALYTICAL_LEAD_RE = re.compile(
    r'^\s*(?:(?:please\s+)?(?:(?:can|could|would|will)\s+you\s+|help\s+me\s+|i\s+(?:need|want)\s+you\s+to\s+)?)?'
    r'(?:analy[sz]e|compar(?:e|ing)|summari[sz]e|diagnos(?:e|is)|debug|investigate|'
    r'recommend|suggest|advise|prioriti[sz]e|review|audit)\b',
    re.IGNORECASE,
)

_NUMBERED_LIST_RE = re.compile(r'(?m)^\s*\d+[.)]\s+')
_BULLET_LIST_RE = re.compile(r'(?m)^\s*[-*•]\s+')
_MULTI_SENTENCE_RE = re.compile(r'[.!?]\s+[A-Za-z]')
_SEMICOLON_CHAIN_RE = re.compile(r';\s*\S')
_SIMPLE_QUESTION_START_RE = re.compile(
    r'^(?:(?:please\s+)?(?:can|could|would|will)\s+you\b|'
    r'what(?:\'?s|\s+is|\s+are)\b|'
    r'do\s+i\s+have\b|are\s+there\b|is\s+there\b|is\s+(?:my|the)\b|'
    r'(?:please\s+)?(?:list|show|get|check)\b)',
    re.IGNORECASE,
)

# Output markers that always disqualify short-circuiting on raw output.
_RAW_DISQUALIFY_PREFIX_RE = re.compile(
    r'^\s*(?:error|failed|failure|denied|blocked|warning|exception|traceback|operation blocked)\s*[:!\-]',
    re.IGNORECASE,
)
_RAW_DISQUALIFY_CONTAINS_RE = re.compile(
    r'(?:'
    r'\[output\s+truncated|\.\.\.\s*\(truncated|…\s*\(truncated|\(truncated,|'
    r'waiting\s+for\s+(?:approval|their\s+ok|the\s+person\'?s\s+ok)|'
    r'awaiting\s+approval|needs?\s+approval|requires?\s+approval|'
    r'approval\s+required|pending\s+approval|'
    r'memory\s+proposed\s*\(|already\s+proposed\s*\(|'
    r'next,\s+without\s+waiting\s+to\s+be\s+asked|draw\s+animated\s+artwork|'
    r'if\s+one\s+of\s+these\s+is\s+about\s+the\s+same\s+thing|'
    r'you\s+also\s+remember,\s+on\s+what\s+may\s+be\s+the\s+same\s+subject|'
    r'data:image/|\[untrusted\b|untrusted\s+content'
    r')',
    re.IGNORECASE,
)

# Error/failure phrases scanned after masking user-provided argument strings.
_MASKED_FAILURE_RE = re.compile(
    r'(?:'
    r'\bnot\s+found\b|\bno\s+such\s+file\b|\bdoes\s+not\s+exist\b|'
    r'\bcould\s+not\b|\bcouldn\'?t\b|\bpermission\s+denied\b|\baccess\s+denied\b|'
    r'\bnot\s+allowed\b|\bunauthorized\b|\bforbidden\b|\brefused\b|'
    r'\bdid\s+not\s+start\b|\btraceback\b|\bexception\b|\blast\s+error\s*:|'
    r'\bnothing\s+was\s+dismissed\b|\bno\s+memory\s+with\s+id\b|'
    r'\bno\s+theme\s+called\b|\bno\s+waiting\s+follow-up\b|'
    r'\bmalformed\s+tool\b|\bnot\s+assigned\b|\bstopped\s+by\s+user\b|'
    r'\bfailed\s+to\b|\boperation\s+failed\b|\berror\s+writing\b|\berror\s+editing\b'
    r')',
    re.IGNORECASE,
)

# Stricter check for non-listing tools (list_tasks/get_task may legitimately report a task whose status is "failed").
_STRICT_FAIL_WORD_RE = re.compile(r'\b(?:failed|denied|error)\b', re.IGNORECASE)

# Benign informational warnings produced by tools that do not represent failure.
_BENIGN_WARNING_RE = re.compile(
    r'^(?:when\s+it\s+ends,\s+its\s+result\s+comes\s+back\s+to\s+you|'
    r'a\s+run\s+is\s+in\s+progress;\s+the\s+changes\s+apply\s+to\s+future\s+runs\.|'
    r'assignment\s+affects\s+future\s+runs\s+only\.)$',
    re.IGNORECASE,
)


def is_enabled() -> bool:
    """Return True when templated deterministic replies are enabled in app settings."""
    raw = app_settings.get('COGNITRIX_TEMPLATED_REPLIES', 'true')
    return str(raw if raw is not None else 'true').strip().lower() not in _DISABLED_VALUES


def normalize_tool_name(name: Any) -> str:
    """Normalize a tool name ('Create Task', 'Create_Task', 'Write') to a canonical key."""
    key = re.sub(r'[\s\-]+', '_', str(name or '').strip().lower()).strip('_')
    return _TOOL_ALIASES.get(key, key)


def _normalize_subaction(value: Any) -> str:
    return re.sub(r'[\s\-]+', '_', str(value or '').strip().lower()).strip('_')


def is_simple_single_intent(user_text: str) -> bool:
    """Return True only for a short, simple, single-intent user request."""
    if not isinstance(user_text, str):
        return False
    text = user_text.strip()
    if not text or len(text) > _MAX_USER_TEXT_CHARS:
        return False
    if text.count('\n') > _MAX_USER_NEWLINES:
        return False
    if _NUMBERED_LIST_RE.search(text):
        return False
    if len(_BULLET_LIST_RE.findall(text)) >= 2:
        return False

    # Strip quoted literals and common abbreviations so filenames/quoted text
    # do not trigger false multi-sentence or clause rejections.
    unquoted = _QUOTED_RE.sub(' ', text)
    cleaned = _ABBREV_RE.sub(' ', unquoted)

    if _MENTION_RE.search(cleaned):
        return False
    if _COMPLEX_INTENT_RE.search(cleaned):
        return False
    if _ANALYTICAL_LEAD_RE.search(cleaned):
        return False
    if _SEMICOLON_CHAIN_RE.search(cleaned):
        return False
    if _MULTI_SENTENCE_RE.search(cleaned):
        return False

    q_count = cleaned.count('?')
    if q_count >= 2:
        return False
    if q_count == 1 and not _SIMPLE_QUESTION_START_RE.match(cleaned.strip()):
        return False

    return True


def _is_call_allowlisted(tool_call: dict[str, Any]) -> tuple[str | None, dict[str, Any]]:
    """Return (canonical_name, args) if this tool call is strictly allowlisted, else (None, {})."""
    if not isinstance(tool_call, dict):
        return None, {}
    if tool_call.get('arguments_error'):
        return None, {}
    canonical = normalize_tool_name(tool_call.get('name'))
    if canonical not in ALLOWLISTED_TOOLS:
        return None, {}
    raw_args = tool_call.get('arguments')
    args = dict(raw_args) if isinstance(raw_args, dict) else {}

    if canonical == 'memory':
        action = _normalize_subaction(args.get('action'))
        if action not in _MEMORY_ALLOWED_ACTIONS:
            return None, {}
    elif canonical == 'app_status':
        if str(args.get('app_id') or '').strip():
            return None, {}
    elif canonical == 'manage_inbox':
        action = _normalize_subaction(args.get('action'))
        if action in _INBOX_MARK_READ_ACTIONS:
            pass
        elif action == 'dismiss':
            pass
        elif action == 'dismiss_all':
            kind = _normalize_subaction(args.get('kind'))
            if kind not in _INBOX_ALERT_KINDS:
                return None, {}
        else:
            return None, {}

    return canonical, args


def _extract_result_parts(
    tool_result: Any,
) -> tuple[bool, str, dict[str, Any] | None]:
    """Extract (clean_status, text, outcome_dict) from a tool result item."""
    if isinstance(tool_result, str):
        return True, tool_result, None
    if not isinstance(tool_result, dict):
        return False, '', None

    # Explicit legacy boolean flag.
    if 'success' in tool_result and tool_result['success'] is not True:
        return False, '', None

    # Reject image/file attachments carried directly on the result dict.
    for media_key in ('images', 'image', 'attachments', 'files'):
        if tool_result.get(media_key):
            return False, '', None

    outcome = tool_result.get('outcome')
    if isinstance(outcome, dict):
        if outcome.get('status') != 'success':
            return False, '', outcome
        if outcome.get('error'):
            return False, '', outcome
        if outcome.get('artifacts') or outcome.get('files') or outcome.get('page') or outcome.get('card'):
            return False, '', outcome
        warnings = outcome.get('warnings') or []
        if isinstance(warnings, list):
            for w in warnings:
                w_text = str(w or '').strip()
                if w_text and not _BENIGN_WARNING_RE.match(w_text):
                    return False, '', outcome
        text = outcome.get('text')
        if not isinstance(text, str):
            text = str(tool_result.get('data') or tool_result.get('content') or '')
        return True, text, outcome

    text_val = tool_result.get('data') if 'data' in tool_result else tool_result.get('content')
    if not isinstance(text_val, str):
        return False, '', None
    return True, text_val, None


def _mask_argument_values(text: str, args: dict[str, Any]) -> str:
    """Replace user-supplied argument text in ``text`` before scanning for failure words."""
    masked = text
    values: list[str] = []
    for val in args.values():
        if isinstance(val, str) and len(val.strip()) >= 3:
            cleaned = val.strip()
            values.append(cleaned)
            if '/' in cleaned or '\\' in cleaned:
                base = cleaned.replace('\\', '/').rsplit('/', 1)[-1]
                if len(base) >= 4:
                    values.append(base)
    # Mask longest values first so partial substrings do not prevent longer matches.
    for val in sorted(set(values), key=len, reverse=True):
        masked = masked.replace(val, ' ')
    return masked


def _output_is_clean(
    canonical: str,
    args: dict[str, Any],
    text: str,
    outcome: dict[str, Any] | None,
) -> bool:
    """Verify tool output has no errors, denials, truncations, approvals, or follow-up directives."""
    stripped = text.strip()
    if not stripped or len(stripped) > _MAX_TOOL_OUTPUT_CHARS:
        return False
    if OPERATION_BLOCKED_PREFIX.lower() in stripped.lower():
        return False
    if _RAW_DISQUALIFY_PREFIX_RE.match(stripped):
        return False
    if _RAW_DISQUALIFY_CONTAINS_RE.search(stripped):
        return False

    # manage_inbox(action='dismiss') must only short-circuit alert mark-read, never offer dismissals.
    if canonical == 'manage_inbox':
        action = _normalize_subaction(args.get('action'))
        if action == 'dismiss' and re.search(r'\boffer\s+"', stripped, re.IGNORECASE):
            return False
        if isinstance(outcome, dict) and outcome.get('warnings'):
            return False

    # AGENTS.md nested instructions returned on Write/Edit require the LLM to read them.
    if canonical in ('write_file', 'edit_file') and 'AGENTS.md' in stripped:
        return False

    masked = _mask_argument_values(stripped, args)
    if _MASKED_FAILURE_RE.search(masked):
        return False

    # For list_tasks / get_task, a task's status may legitimately be "failed";
    # for all other confirmation tools (and app_status), fail words disqualify.
    if canonical not in ('list_tasks', 'get_task') and _STRICT_FAIL_WORD_RE.search(masked):
        return False

    return True


def _strip_model_meta_lines(text: str) -> str:
    """Remove internal Entity:/Artifact:/Warning: trailer lines from model_content text."""
    lines = [
        line for line in text.splitlines()
        if not line.startswith(('Entity: ', 'Artifact: ', 'Shared file: '))
    ]
    return '\n'.join(lines).strip()


def _first_entity_id(outcome: dict[str, Any] | None, entity_type: str) -> str:
    if not isinstance(outcome, dict):
        return ''
    for ent in outcome.get('entities') or ():
        if isinstance(ent, dict) and ent.get('type') == entity_type and ent.get('id'):
            return str(ent['id'])
    return ''


def _user_names_file(user_text: str, file_path: Any) -> bool:
    """Return True when ``user_text`` explicitly names ``file_path`` (or a trailing path/basename suffix)."""
    raw = str(file_path or '').strip()
    if not raw or not isinstance(user_text, str) or not user_text.strip():
        return False
    norm = raw.replace('\\', '/')
    stripped = re.sub(r'^(?:\./)+', '', norm)
    parts = [p for p in stripped.split('/') if p]
    if not parts:
        return False
    candidates: list[str] = []
    seen: set[str] = set()
    for cand in (raw, norm, stripped, *('/'.join(parts[i:]) for i in range(len(parts)))):
        if cand and cand not in seen:
            seen.add(cand)
            candidates.append(cand)
    # Check longest path forms first so suffix matching stays exact.
    candidates.sort(key=len, reverse=True)
    for cand in candidates:
        pattern = rf'(?<![A-Za-z0-9_./\\-]){re.escape(cand)}(?![A-Za-z0-9_-]|\.[A-Za-z0-9_-])'
        if re.search(pattern, user_text, re.IGNORECASE):
            return True
    return False


def _split_sandbox_path(raw_path: str) -> tuple[str, str]:
    """Separate an optional trailing `` (sandbox)`` marker so it renders outside backticks."""
    path = raw_path.strip()
    if path.endswith(' (sandbox)'):
        return path[:-len(' (sandbox)')].rstrip(), ' (sandbox)'
    return path, ''


def _append_benign_warnings(rendered: str, outcome: dict[str, Any] | None) -> str:
    """Append any benign ``outcome['warnings']`` notes not already present in ``rendered``."""
    if not isinstance(outcome, dict):
        return rendered
    warnings = [
        str(w or '').strip()
        for w in (outcome.get('warnings') or ())
        if str(w or '').strip()
    ]
    extra = [w for w in warnings if w not in rendered]
    if not extra:
        return rendered
    return rendered + '\n' + '\n'.join(extra)


def _format_single_confirmation(
    canonical: str,
    args: dict[str, Any],
    text: str,
    outcome: dict[str, Any] | None,
) -> str:
    """Format one allowlisted tool result into concise, factual Markdown."""
    clean_text = _strip_model_meta_lines(text)
    lines = [line.strip() for line in clean_text.splitlines() if line.strip()]
    first_line = lines[0] if lines else clean_text

    def _finish(rendered: str) -> str:
        return _append_benign_warnings(rendered, outcome)

    if canonical == 'create_task':
        task_id = _first_entity_id(outcome, 'task')
        m = re.fullmatch(r"Task '(.+)' created\.", first_line)
        if m:
            id_part = f' (`{task_id}`)' if task_id else ''
            extra = lines[1:]
            head = f'Created task **{m.group(1)}**{id_part}.'
            return _finish(head if not extra else head + '\n' + '\n'.join(f'- {line}' for line in extra))
        return _finish(clean_text)

    if canonical == 'update_task':
        task_id = _first_entity_id(outcome, 'task')
        m = re.fullmatch(r"Task '(.+)' updated\.", first_line)
        if m:
            id_part = f' (`{task_id}`)' if task_id else ''
            return _finish(f'Updated task **{m.group(1)}**{id_part}.')
        return _finish(clean_text)

    if canonical == 'delete_task':
        task_id = _first_entity_id(outcome, 'task')
        m = re.fullmatch(r"Task '(.+)' deleted\.", first_line)
        if m:
            id_part = f' (`{task_id}`)' if task_id else ''
            return _finish(f'Deleted task **{m.group(1)}**{id_part}.')
        return _finish(clean_text)

    if canonical == 'cancel_task_run':
        return _finish(clean_text)

    if canonical == 'follow_up_later':
        cleaned = re.sub(
            r'\s*Tell the person briefly that you will follow up\.?\s*$',
            '',
            clean_text,
            flags=re.IGNORECASE,
        ).strip()
        return _finish(cleaned or clean_text)

    if canonical == 'memory':
        m_saved = re.fullmatch(r'Memory saved \(id ([^,]+),\s*([^)]+)\):\s*(.+)', first_line)
        if m_saved:
            return _finish(f'Saved to memory (`{m_saved.group(1)}`, {m_saved.group(2)}): {m_saved.group(3)}')
        m_updated = re.fullmatch(r'Memory updated \(id ([^,]+),\s*([^)]+)\):\s*(.+)', first_line)
        if m_updated:
            return _finish(f'Updated memory (`{m_updated.group(1)}`, {m_updated.group(2)}): {m_updated.group(3)}')
        m_already = re.match(r'Already remembered \(id ([^)]+)\):\s*(.+?)(?:\.\s*Use action "update".*)?$', first_line)
        if m_already:
            return _finish(f'Already in memory (`{m_already.group(1)}`): {m_already.group(2).rstrip(".")}')
        m_forgot = re.fullmatch(r'Memory forgotten \(id ([^)]+)\):\s*(.+)', first_line)
        if m_forgot:
            return _finish(f'Forgotten from memory (`{m_forgot.group(1)}`): {m_forgot.group(2)}')
        return _finish(clean_text)

    if canonical == 'write_file':
        m_written = re.match(
            r'^(Written to|Appended to)\s+file:\s*(.+?)(?:\nSize:\s*(.+))?$',
            clean_text,
            re.DOTALL,
        )
        if m_written:
            verb = 'Appended to' if m_written.group(1).lower().startswith('append') else 'Saved'
            path, sandbox_suffix = _split_sandbox_path(m_written.group(2))
            size = (m_written.group(3) or '').strip()
            rendered = f'{verb} `{path}`{sandbox_suffix} ({size}).' if size else f'{verb} `{path}`{sandbox_suffix}.'
            return _finish(rendered)
        return _finish(clean_text)

    if canonical == 'edit_file':
        m_rep = re.fullmatch(r'Replaced (\d+) occurrence\(s\) in:\s*(.+)', first_line)
        if m_rep:
            count = int(m_rep.group(1))
            noun = 'occurrence' if count == 1 else 'occurrences'
            path, sandbox_suffix = _split_sandbox_path(m_rep.group(2))
            return _finish(f'Updated `{path}`{sandbox_suffix} (replaced {count} {noun}).')
        m_created = re.fullmatch(r'Created file with content:\s*(.+)', first_line)
        if m_created:
            path, sandbox_suffix = _split_sandbox_path(m_created.group(1))
            return _finish(f'Created `{path}`{sandbox_suffix}.')
        return _finish(clean_text)

    if canonical == 'set_theme':
        # Strip internal JSON undo payload (" Previous: {...}") meant for ThemeNotice.
        cleaned = re.sub(r'\s*Previous:\s*\{[\s\S]*$', '', clean_text).strip()
        m_theme = re.fullmatch(r'Theme changed:\s*(.+?)\s*\((.+)\)\.?$', cleaned)
        if m_theme:
            return _finish(f'Updated theme to **{m_theme.group(1)}** ({m_theme.group(2)}).')
        return _finish(cleaned or clean_text)

    if canonical == 'notify_me':
        title = str(args.get('title') or '').strip()
        msg = str(args.get('message') or '').strip()
        if title and msg:
            return _finish(f'Notification sent: **{title}** — {msg}')
        if title:
            return _finish(f'Notification sent: **{title}**.')
        return _finish(clean_text)

    if canonical == 'manage_inbox':
        return _finish(clean_text)

    if canonical in ('list_tasks', 'get_task', 'app_status'):
        return _finish(clean_text)

    return _finish(clean_text)


def maybe_template_reply(
    user_text: str,
    tool_calls: Sequence[dict[str, Any]],
    tool_results: Sequence[Any],
    *,
    round_index: int = 0,
) -> str | None:
    """Return a concise Markdown confirmation if the turn can safely short-circuit.

    Returns ``None`` whenever templated replies are disabled, this is not the
    first tool round, the user request is multi-step/analytical, any tool call
    is outside the strict allowlist, or any tool result did not succeed cleanly.
    """
    if not is_enabled():
        return None
    if round_index != 0:
        return None
    if not tool_calls or not tool_results or len(tool_calls) != len(tool_results):
        return None
    if len(tool_calls) > _MAX_BATCH_CALLS:
        return None
    if not is_simple_single_intent(user_text):
        return None

    formatted: list[str] = []
    for call, res in zip(tool_calls, tool_results, strict=True):
        canonical, args = _is_call_allowlisted(call)
        if canonical is None:
            return None
        if canonical in ('edit_file', 'write_file'):
            target_path = args.get('file_path') or args.get('path')
            if len(tool_calls) != 1 or not _user_names_file(user_text, target_path):
                return None
        ok, text, outcome = _extract_result_parts(res)
        if not ok or not _output_is_clean(canonical, args, text, outcome):
            return None
        rendered = _format_single_confirmation(canonical, args, text, outcome).strip()
        if not rendered:
            return None
        formatted.append(rendered)

    if len(formatted) == 1:
        return formatted[0]
    return '\n'.join(f'- {item}' for item in formatted)
