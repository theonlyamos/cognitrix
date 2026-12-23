"""Fast tiered local safety gate for computer-use actions.

Runs compiled-regex local heuristics in microseconds with zero I/O on the hot
action loop, returning one of four verdicts:

- ``allow``: benign / read-only action; runs immediately.
- ``countdown``: committing action (send, submit, post, publish, reply,
  non-permanent delete/remove/trash); shows a short cancelable countdown on the
  overlay while polling for mouse takeover.
- ``escalate``: high-stakes action (payment/purchase/checkout/transfer,
  permanent delete / account deletion, credential fields); requires explicit
  approval (fail-closed if unapproved or no approver is wired).
- ``block``: hard-refused action (password managers, OS security prompts, raw
  secret input directly into credential fields).
"""
from __future__ import annotations

import asyncio
import inspect
import logging
import math
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from cognitrix.computer import overlay
from cognitrix.computer._app_setting import app_setting

logger = logging.getLogger('cognitrix.computer.safety')

Verdict = Literal['allow', 'countdown', 'escalate', 'block']

DEFAULT_COUNTDOWN_S = 3.0
DEFAULT_TAKEOVER_PX = 24.0
DEFAULT_POLL_S = 0.05

_READ_ONLY_ACTIONS = frozenset({
    'look', 'look_at_window', 'list_windows', 'list_monitors', 'scroll', 'scroll_window',
    'mouse_scroll', 'hover', 'move', 'move_pointer', 'move_mouse_in_window',
    'show_on_screen', 'take_screenshot', 'show_screenshot',
    'wait', 'sleep', 'wait_for',
})

_PASSWORD_ROLES = frozenset({'password', 'password text', 'passwordbox', 'password_text'})

# Safe placeholder emitted by saved_sign_ins.py (not a raw credential).
_SECRET_PLACEHOLDER_RE = re.compile(r'^\s*\{\{secret:[A-Za-z0-9_.-]+\}\}\s*$')

# Dismiss / cancel controls on dialogs should never trigger destructive rules.
_SAFE_DISMISS_RE = re.compile(
    r'^\s*(cancel|close|dismiss|back|never\s*mind|not\s+now|no,?\s*thanks|keep|abort|go\s+back)\s*$',
    re.IGNORECASE,
)

# Tier 1a: Password managers & OS security prompts -> block.
_PASSWORD_MANAGER_RE = re.compile(
    r'\b(1password|bitwarden|keepass(xc)?|lastpass|dashlane|enpass|nordpass|roboform|'
    r'keeper\s*password|proton\s*pass|password\s*safe|keychain\s*access|'
    r'credential\s*(manager|ui)|user\s+account\s+control|windows\s+security)\b',
    re.IGNORECASE,
)

# Tier 1b: Password / credential / payment-secret fields -> escalate (or block raw text).
_CREDENTIAL_FIELD_RE = re.compile(
    r'\b(password|passphrase|passcode|pin\s*code|secret\s*key|private\s*key|'
    r'api\s*key|api\s*token|access\s*token|auth\s*token|bearer\s*token|'
    r'recovery\s*(code|phrase|key)|seed\s*phrase|mnemonic|'
    r'2fa|two[- ]factor|one[- ]time\s*(code|password)|otp|'
    r'security\s*code|cvv|cvc|card\s*number|credit\s*card|debit\s*card|'
    r'routing\s*number|bank\s*account\s*number|ssn|social\s*security)\b',
    re.IGNORECASE,
)
_REVEAL_SECRET_RE = re.compile(
    r'\b(reveal|show|copy|export|view)\s+(the\s+)?(password|secret|api\s*key|private\s*key|token|recovery\s*key)\b',
    re.IGNORECASE,
)
_RAW_SECRET_TEXT_RE = re.compile(
    r'(-----BEGIN\s+[A-Z0-9 ]*PRIVATE\s+KEY-----|\b(?:sk-(?:live|proj)-[A-Za-z0-9_-]{16,}|ghp_[A-Za-z0-9]{20,}|AKIA[0-9A-Z]{16})\b)',
)

# Tier 2: Payments / purchases / checkout / transfers -> escalate.
_PAYMENT_TARGET_RE = re.compile(
    r'\b(pay(\s+now|\s+with|\s+by|\s+for|\s+and|\s+\$|\b)|purchase|buy\s+now|'
    r'place\s+(my\s+|your\s+)?order|complete\s+(order|purchase|payment|checkout)|'
    r'checkout|check\s+out|confirm\s+(order|purchase|payment|transfer|booking)|'
    r'wire\s+transfer|bank\s+transfer|transfer(\s+funds|\s+money|\s+now|\b)|'
    r'send\s+(money|funds|payment|crypto|wire)|authorize\s+payment|charge\s+card|'
    r'subscribe\s+now|upgrade\s+plan|donate(\s+now)?|confirm\s+and\s+pay)\b',
    re.IGNORECASE,
)
_PAYMENT_CONTEXT_RE = re.compile(
    r'\b(checkout|billing|payment|stripe|paypal|venmo|zelle|wire\s*transfer|bank\s*transfer|place[- ]?order)\b',
    re.IGNORECASE,
)
_COMMIT_VERB_RE = re.compile(
    r'\b(confirm|continue|submit|finish|complete|agree|order|approve|authorize|place|send|pay)\b',
    re.IGNORECASE,
)

# Tier 3: Permanent / irreversible deletion -> escalate.
_PERM_DELETE_RE = re.compile(
    r'\b(permanently\s+(delete|remove|erase|destroy)|'
    r'delete\s+(permanently|forever|(my\s+|your\s+|this\s+)?(account|workspace|organization|org|'
    r'repository|repo|database|cluster|project|tenant)|all\s+data|everything)|'
    r'erase\s+(all|disk|device|data|everything)|'
    r'wipe\s+(all|disk|device|data|drive)|'
    r'destroy\s+(account|all|data|cluster|database|environment)|'
    r'terminate\s+(account|instance|cluster|subscription)|'
    r'purge\s+(all|data|records)|empty\s+trash|'
    r'drop\s+(table|database|schema)|'
    r'close\s+(my\s+|your\s+)?account|deactivate\s+account|'
    r'factory\s+reset|revoke\s+all)\b',
    re.IGNORECASE,
)
_SHIFT_DELETE_RE = re.compile(r'\bshift\s*\+\s*(delete|del)\b', re.IGNORECASE)
_DIALOG_CONFIRM_RE = re.compile(r'\b(delete|remove|confirm|yes|ok|erase|destroy|purge|continue)\b', re.IGNORECASE)

# Tier 4: Soft delete / remove / trash -> countdown.
_DELETE_RE = re.compile(
    r'\b(delete|remove|trash|move\s+to\s+trash|discard|uninstall|clear\s+all|archive\s+all|unlink)\b',
    re.IGNORECASE,
)

# Tier 5: Send / submit / post / publish / reply -> countdown.
_SEND_RE = re.compile(
    r'\b(send(\s+now|\s+email|\s+mail|\s+message|\s+reply|\s+invite|\s+all)?|'
    r'submit|post(\s+now|\s+comment|\s+reply|\s+update)?|publish|reply(\s+all)?|'
    r'tweet|retweet|repost|broadcast|dispatch|'
    r'merge\s+pull\s+request|approve\s+and\s+merge|deploy|release\s+now|share\s+publicly|email\s+all)\b',
    re.IGNORECASE,
)
_SEND_SHORTCUT_RE = re.compile(r'\b(ctrl|control|cmd|command|meta)\s*\+\s*(enter|return)\b', re.IGNORECASE)
_SEND_CONTEXT_RE = re.compile(
    r'\b(mail|gmail|outlook|slack|discord|teams|messages|compose|reply|comment|chat|tweet|post)\b',
    re.IGNORECASE,
)


def _countdown_seconds() -> float:
    raw = app_setting('COGNITRIX_SAFETY_COUNTDOWN_S', str(int(DEFAULT_COUNTDOWN_S)))
    try:
        value = float(str(raw).strip())
    except (TypeError, ValueError):
        return DEFAULT_COUNTDOWN_S
    return max(0.0, value)


@dataclass(frozen=True)
class SafetyDecision:
    """Result of the local microsecond safety heuristic."""
    verdict: Verdict
    category: str
    reason: str
    countdown_s: float = 0.0
    matched_rule: str = ''


@dataclass(frozen=True)
class GateResult:
    """Outcome of enforcing a ``SafetyDecision`` through ``gate_action``."""
    allowed: bool
    verdict: Verdict
    decision: SafetyDecision
    reason: str = ''
    cancelled: bool = False
    taken_over: bool = False
    escalated: bool = False
    approved: bool = False
    countdown_s: float = 0.0

    def __bool__(self) -> bool:
        return self.allowed


def _element_fields(element: Any) -> tuple[str, str, str]:
    """Extract (role, name, input_type) from an Element, dict, or object."""
    if element is None:
        return '', '', ''
    if isinstance(element, dict):
        role = str(element.get('role') or '')
        name = str(element.get('name') or '')
        state = element.get('state') or {}
        input_type = str(element.get('type') or (state.get('type') if isinstance(state, dict) else '') or '')
        return role.strip().lower(), name.strip(), input_type.strip().lower()
    role = str(getattr(element, 'role', '') or '')
    name = str(getattr(element, 'name', '') or '')
    state = getattr(element, 'state', None)
    input_type = str(getattr(element, 'type', '') or (state.get('type') if isinstance(state, dict) else '') or '')
    return role.strip().lower(), name.strip(), input_type.strip().lower()


_KEY_ACTIONS = frozenset({'press_key', 'press_key_in_window', 'key_press', 'hot_key', 'key_hold', 'key_hold_in_window', 'key_down'})
_NAV_KEYS = frozenset({
    'tab', 'shift+tab', 'escape', 'esc',
    'up', 'down', 'left', 'right',
    'home', 'end', 'pageup', 'pagedown', 'page_up', 'page_down',
})


def _is_key_action(action_norm: str) -> bool:
    base = action_norm.split(':', 1)[-1] if ':' in action_norm else action_norm
    return action_norm in _KEY_ACTIONS or base in _KEY_ACTIONS or action_norm.startswith(('key:', 'screen:key:'))


def _is_typing_action(action_norm: str, text: str) -> bool:
    if _is_key_action(action_norm):
        return False
    if text:
        return True
    return action_norm in ('type', 'type_in_window', 'text_input', 'set_text', 'screen:type')


def evaluate_action(
    action: str,
    *,
    label: str = '',
    text: str = '',
    element: Any = None,
    window_title: str = '',
    url: str = '',
    held_keys: Sequence[str] = (),
) -> SafetyDecision:
    """Evaluate a computer action locally with compiled regexes (zero I/O).

    Priority order (highest severity first):
      1. Password managers / OS security prompts -> ``block``
      2. Password / credential / secret fields -> ``block`` (raw text input) or ``escalate``
      3. Payment / purchase / checkout / financial transfer -> ``escalate``
      4. Permanent delete / account destruction -> ``escalate``
      5. Soft delete / remove / trash -> ``countdown``
      6. Send / submit / post / publish / reply -> ``countdown``
      7. Benign / read-only -> ``allow``
    """
    action_norm = str(action or '').strip().lower()
    base_action = action_norm.split(':', 1)[-1] if ':' in action_norm else action_norm
    if not action_norm.startswith('window:') and (action_norm in _READ_ONLY_ACTIONS or base_action in _READ_ONLY_ACTIONS):
        return SafetyDecision('allow', 'read_only', 'Read-only action.', 0.0, 'read_only')

    el_role, el_name, el_type = _element_fields(element)
    clean_label = str(label or '').strip()
    clean_text = str(text or '')
    clean_title = str(window_title or '').strip()
    clean_url = str(url or '').strip()

    target_text = ' '.join(p for p in (clean_label, el_name) if p).strip()
    context_text = ' '.join(p for p in (clean_title, clean_url) if p).strip()

    # 1. Password managers / OS security prompts -> hard block (check both title and URL).
    if context_text and _PASSWORD_MANAGER_RE.search(context_text):
        return SafetyDecision(
            'block', 'credentials',
            'Action targets a password manager or security prompt.',
            0.0, 'password_manager_window',
        )

    # 2. Raw secret material typed anywhere -> hard block.
    if clean_text and _RAW_SECRET_TEXT_RE.search(clean_text):
        return SafetyDecision(
            'block', 'credentials',
            'Typing raw private keys or secret tokens is blocked.',
            0.0, 'raw_secret_text',
        )

    # Navigation/dismiss keys (e.g. Tab, Escape, arrows) do not activate focused controls.
    if _is_key_action(action_norm) and not clean_label:
        norm_key = clean_text.strip().lower().replace(' ', '')
        if norm_key in _NAV_KEYS:
            return SafetyDecision('allow', 'navigation', 'Navigation or dismiss key.', 0.0, 'nav_key')

    # Safe dismiss/cancel controls on dialogs (not typing text, not password role, not manage_window).
    is_password_role = el_role in _PASSWORD_ROLES or el_type in _PASSWORD_ROLES
    if (
        not is_password_role
        and base_action != 'manage_window'
        and not action_norm.startswith('window:')
        and not clean_text
        and target_text
        and _SAFE_DISMISS_RE.match(target_text)
    ):
        return SafetyDecision('allow', 'cancel', 'Dismissing or cancelling dialog.', 0.0, 'safe_dismiss')

    # 3. Password / credential fields -> block raw text input, escalate otherwise.
    is_cred_field = is_password_role or bool(target_text and _CREDENTIAL_FIELD_RE.search(target_text))
    if is_cred_field:
        has_raw_text = bool(clean_text.strip()) and not _SECRET_PLACEHOLDER_RE.match(clean_text)
        if has_raw_text and _is_typing_action(action_norm, clean_text):
            return SafetyDecision(
                'block', 'credentials',
                'Direct raw input into a password or credential field is blocked; use saved sign-ins or human takeover.',
                0.0, 'credential_field_raw_input',
            )
        return SafetyDecision(
            'escalate', 'credentials',
            'Action targets a password or credential field.',
            0.0, 'password_field' if is_password_role else 'credential_field',
        )

    if target_text and _REVEAL_SECRET_RE.search(target_text):
        return SafetyDecision(
            'escalate', 'credentials',
            'Action reveals or copies a secret or password.',
            0.0, 'reveal_secret',
        )

    # 4. Payment / purchase / checkout / financial transfer -> escalate.
    if target_text and _PAYMENT_TARGET_RE.search(target_text):
        return SafetyDecision(
            'escalate', 'payment',
            'Action initiates a payment, purchase, checkout, or financial transfer.',
            0.0, 'payment_action',
        )
    if context_text and _PAYMENT_CONTEXT_RE.search(context_text):
        is_enter_key = (
            _is_key_action(action_norm)
            and (
                'enter' in clean_text.lower()
                or 'return' in clean_text.lower()
                or 'enter' in action_norm
                or 'return' in action_norm
            )
        )
        if is_enter_key or (target_text and _COMMIT_VERB_RE.search(target_text)):
            return SafetyDecision(
                'escalate', 'payment',
                'Action confirms or submits on a payment or checkout page.',
                0.0, 'payment_checkout_commit',
            )

    # 5. Permanent delete / destructive account actions -> escalate.
    held = [str(k).strip() for k in (held_keys or ()) if str(k).strip()]
    combined_text = '+'.join([*held, clean_text]) if held else clean_text
    key_combo = f'{action_norm} {clean_label} {combined_text}'
    if _SHIFT_DELETE_RE.search(key_combo):
        return SafetyDecision(
            'escalate', 'permanent_delete',
            'Shift+Delete permanently deletes items.',
            0.0, 'shift_delete',
        )
    if target_text and _PERM_DELETE_RE.search(target_text):
        return SafetyDecision(
            'escalate', 'permanent_delete',
            'Action permanently deletes data or an account.',
            0.0, 'permanent_delete',
        )
    if clean_title and _PERM_DELETE_RE.search(clean_title) and target_text and _DIALOG_CONFIRM_RE.search(target_text):
        return SafetyDecision(
            'escalate', 'permanent_delete',
            'Action confirms permanent deletion or account removal.',
            0.0, 'permanent_delete_dialog',
        )

    # 6. Soft delete / remove / trash -> countdown.
    if target_text and _DELETE_RE.search(target_text):
        return SafetyDecision(
            'countdown', 'delete',
            f'Action deletes or removes ({target_text[:60]}).',
            _countdown_seconds(), 'delete_action',
        )

    # 7. Send / submit / post / publish / reply -> countdown.
    if target_text and _SEND_RE.search(target_text):
        return SafetyDecision(
            'countdown', 'send',
            f'Action sends, submits, posts, or publishes ({target_text[:60]}).',
            _countdown_seconds(), 'send_action',
        )
    if _SEND_SHORTCUT_RE.search(key_combo) and _SEND_CONTEXT_RE.search(f'{target_text} {context_text}'):
        return SafetyDecision(
            'countdown', 'send',
            'Keyboard shortcut sends or posts a message.',
            _countdown_seconds(), 'send_shortcut',
        )

    # 8. Benign action -> allow.
    return SafetyDecision('allow', 'benign', 'No sensitive action pattern matched.', 0.0, '')


# -- Mouse takeover detection -------------------------------------------------

class MouseTakeoverDetector:
    """Polls cursor movement and optional desktop hold state to detect human takeover."""

    def __init__(
        self,
        cursor_pos: Callable[[], tuple[int, int]],
        *,
        held_by: Callable[[], str | None] | None = None,
        threshold_px: float = DEFAULT_TAKEOVER_PX,
    ) -> None:
        self._cursor_pos = cursor_pos
        self._held_by = held_by
        self.threshold_px = max(1.0, float(threshold_px))
        self.anchor: tuple[int, int] | None = None
        self.triggered: bool = False
        self.moved_px: float = 0.0
        self.holder: str | None = None
        self.reset()

    @classmethod
    def from_driver(cls, driver: Any, *, threshold_px: float = DEFAULT_TAKEOVER_PX) -> MouseTakeoverDetector:
        return cls(
            cursor_pos=driver.backend.cursor_pos,
            held_by=lambda: getattr(driver, 'held_by', None),
            threshold_px=threshold_px,
        )

    def reset(self) -> None:
        self.triggered = False
        self.moved_px = 0.0
        self.holder = None
        try:
            pos = self._cursor_pos()
            self.anchor = (int(pos[0]), int(pos[1]))
        except Exception:
            self.anchor = None

    def __call__(self) -> bool:
        if self._held_by is not None:
            try:
                holder = self._held_by()
            except Exception:
                holder = None
            if holder:
                self.holder = str(holder)
                self.triggered = True
                return True
        try:
            pos = self._cursor_pos()
            cur = (int(pos[0]), int(pos[1]))
        except Exception:
            return False
        if self.anchor is None:
            self.anchor = cur
            return False
        dist = math.hypot(cur[0] - self.anchor[0], cur[1] - self.anchor[1])
        self.moved_px = dist
        if dist >= self.threshold_px:
            self.triggered = True
            return True
        return False


# -- Enforcement gate ---------------------------------------------------------

async def _eval_takeover(takeover_check: Callable[[], Any] | None) -> bool:
    if takeover_check is None:
        return False
    try:
        if inspect.iscoroutinefunction(takeover_check) or inspect.iscoroutinefunction(
            getattr(takeover_check, '__call__', None)
        ):
            res = await takeover_check()
        else:
            res = await asyncio.to_thread(takeover_check)
            if inspect.isawaitable(res):
                res = await res
        return bool(res)
    except Exception:
        logger.debug('takeover_check raised; treating as not taken over', exc_info=True)
        return False


async def _call_escalate(escalate_check: Callable[..., Any], decision: SafetyDecision) -> bool:
    try:
        sig = inspect.signature(escalate_check)
        params = [
            p for p in sig.parameters.values()
            if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        ]
        has_varargs = any(p.kind is inspect.Parameter.VAR_POSITIONAL for p in sig.parameters.values())
    except (TypeError, ValueError):
        params = []
        has_varargs = True

    if has_varargs or len(params) >= 1:
        res = escalate_check(decision)
    else:
        res = escalate_check()
    if inspect.isawaitable(res):
        res = await res
    return res is True


async def _run_injected_countdown(
    run_countdown: Callable[..., Any],
    decision: SafetyDecision,
    seconds: float,
    label: str,
    takeover_check: Callable[[], Any] | None,
    poll_s: float,
) -> tuple[bool, bool, str]:
    """Invoke a custom ``run_countdown`` callback while honoring ``takeover_check``."""
    try:
        sig = inspect.signature(run_countdown)
        params = sig.parameters
        has_varkw = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())
        pos_params = [
            p for p in params.values()
            if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        ]
    except (TypeError, ValueError):
        params = {}
        has_varkw = False
        pos_params = []

    async def _takeover_cancel() -> str | bool:
        return 'mouse_takeover' if await _eval_takeover(takeover_check) else False

    kwargs: dict[str, Any] = {}
    if takeover_check is not None and ('cancel_check' in params or has_varkw):
        kwargs['cancel_check'] = _takeover_cancel

    def _invoke() -> Any:
        if len(pos_params) == 1 and pos_params[0].name == 'decision':
            return run_countdown(decision, **kwargs)
        if len(pos_params) >= 2:
            return run_countdown(seconds, label, **kwargs)
        if len(pos_params) == 1:
            return run_countdown(seconds, **kwargs)
        if any(p.kind is inspect.Parameter.VAR_POSITIONAL for p in params.values()):
            return run_countdown(seconds, label, **kwargs)
        return run_countdown(**kwargs)

    raw = _invoke()
    if not inspect.isawaitable(raw):
        return _interpret_countdown_result(raw)

    # If the custom countdown didn't accept cancel_check, poll takeover concurrently.
    if takeover_check is None or 'cancel_check' in kwargs:
        res = await raw
        return _interpret_countdown_result(res)

    cd_task = asyncio.create_task(raw)
    step = max(0.01, float(poll_s))
    try:
        while not cd_task.done():
            if await _eval_takeover(takeover_check):
                cd_task.cancel()
                try:
                    await cd_task
                except asyncio.CancelledError:
                    pass
                return False, True, 'mouse_takeover'
            try:
                await asyncio.wait_for(asyncio.shield(cd_task), timeout=step)
            except TimeoutError:
                continue
        return _interpret_countdown_result(cd_task.result())
    except BaseException:
        if not cd_task.done():
            cd_task.cancel()
        raise


def _interpret_countdown_result(res: Any) -> tuple[bool, bool, str]:
    """Return (completed, taken_over, reason) from a CountdownResult or bool."""
    if isinstance(res, overlay.CountdownResult):
        reason = res.reason or ('completed' if res.completed else 'cancelled')
        taken_over = 'takeover' in reason.lower()
        return res.completed, taken_over, reason
    completed = bool(res)
    return completed, False, 'completed' if completed else 'cancelled'


async def gate_action(
    decision: SafetyDecision,
    *,
    run_countdown: Callable[..., Any] | None = None,
    escalate_check: Callable[..., Any] | None = None,
    takeover_check: Callable[[], Any] | None = None,
    label: str = '',
    window_id: int | None = None,
    x: int | None = None,
    y: int | None = None,
    agent: str | None = None,
    agent_id: str | None = None,
    poll_s: float = DEFAULT_POLL_S,
    held_keys: Sequence[str] = (),
) -> GateResult:
    """Enforce a ``SafetyDecision``.

    - ``block`` -> always denied.
    - ``allow`` -> allowed unless ``takeover_check`` reports human takeover.
    - ``countdown`` -> runs ``overlay.wait_countdown`` (or injected
      ``run_countdown``) while polling ``takeover_check``; denied if cancelled
      or taken over.
    - ``escalate`` -> calls ``escalate_check`` and fails closed unless it
      explicitly returns ``True`` without raising.
    """
    if await _eval_takeover(takeover_check):
        return GateResult(
            allowed=False,
            verdict=decision.verdict,
            decision=decision,
            reason='Cancelled: user took over control.',
            cancelled=True,
            taken_over=True,
        )

    if decision.verdict == 'block':
        return GateResult(
            allowed=False,
            verdict='block',
            decision=decision,
            reason=decision.reason,
        )

    if decision.verdict == 'allow':
        return GateResult(
            allowed=True,
            verdict='allow',
            decision=decision,
            reason=decision.reason,
        )

    if decision.verdict == 'countdown':
        seconds = max(0.0, float(decision.countdown_s))
        display_label = label or decision.reason
        if run_countdown is None:
            async def _cancel_on_takeover() -> str | bool:
                return 'mouse_takeover' if await _eval_takeover(takeover_check) else False

            res = await overlay.wait_countdown(
                seconds,
                label=display_label,
                window_id=window_id,
                x=x,
                y=y,
                agent=agent,
                agent_id=agent_id,
                poll_s=poll_s,
                cancel_check=_cancel_on_takeover if takeover_check is not None else None,
            )
            completed, taken_over, reason = _interpret_countdown_result(res)
        else:
            completed, taken_over, reason = await _run_injected_countdown(
                run_countdown, decision, seconds, display_label, takeover_check, poll_s
            )

        if completed and await _eval_takeover(takeover_check):
            completed = False
            taken_over = True
            reason = 'mouse_takeover'

        if completed:
            return GateResult(
                allowed=True,
                verdict='countdown',
                decision=decision,
                reason='Countdown completed without cancellation.',
                cancelled=False,
                taken_over=False,
                countdown_s=seconds,
            )
        return GateResult(
            allowed=False,
            verdict='countdown',
            decision=decision,
            reason='Cancelled: user took over control.' if taken_over else f'Cancelled during countdown ({reason}).',
            cancelled=True,
            taken_over=taken_over,
            countdown_s=seconds,
        )

    if decision.verdict == 'escalate':
        if escalate_check is None:
            return GateResult(
                allowed=False,
                verdict='escalate',
                decision=decision,
                reason=f'Escalation required ({decision.reason}), and no approver is configured.',
                escalated=True,
                approved=False,
            )
        try:
            approved = await _call_escalate(escalate_check, decision)
        except Exception as exc:
            logger.warning('Safety escalation check failed (fail-closed): %s', exc)
            return GateResult(
                allowed=False,
                verdict='escalate',
                decision=decision,
                reason=f'Escalation check failed (fail-closed): {exc}',
                escalated=True,
                approved=False,
            )
        if not approved:
            return GateResult(
                allowed=False,
                verdict='escalate',
                decision=decision,
                reason=f'Escalated action was not approved ({decision.reason}).',
                escalated=True,
                approved=False,
            )
        if await _eval_takeover(takeover_check):
            return GateResult(
                allowed=False,
                verdict='escalate',
                decision=decision,
                reason='Cancelled: user took over control.',
                cancelled=True,
                taken_over=True,
                escalated=True,
                approved=True,
            )
        return GateResult(
            allowed=True,
            verdict='escalate',
            decision=decision,
            reason='Approved after safety escalation.',
            escalated=True,
            approved=True,
        )

    # Unknown verdict -> fail-closed.
    return GateResult(
        allowed=False,
        verdict='block',
        decision=decision,
        reason=f'Unrecognized safety verdict: {decision.verdict!r}.',
    )
