"""Core runner, fake subprocess transport, and continuous stream invariant checker
for deterministic NDJSON wire-replay contract tests."""
from __future__ import annotations

import asyncio
import collections
import copy
import json
import re
import threading
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from cognitrix.common.folders import WRITE, Folder
from cognitrix.common.process_security import HostProcessMode
from cognitrix.providers import harness as h
from cognitrix.providers import harness_questions, harness_tools
from cognitrix.providers.base import LLM, STEER_NOTE
from cognitrix.providers.harness_bridge import SERVER_NAME
from cognitrix.utils.llm_response import LLMResponse

FIXTURES_DIR = Path(__file__).resolve().parent / 'fixtures'

_THINK_TAG = re.compile(r'</?think>')
_TOKEN_FIELDS = ('prompt_tokens', 'completion_tokens', 'cached_tokens', 'cache_write_tokens', 'total_tokens')


class InvariantViolationError(AssertionError):
    """Raised when ``StreamInvariantChecker`` detects one or more broken stream invariants."""

    def __init__(self, violations: Sequence[str]):
        self.violations = list(violations)
        summary = '\n  - '.join(self.violations)
        super().__init__(f'Stream invariant violation(s):\n  - {summary}')


@dataclass(frozen=True)
class TranscriptStep:
    """One deterministic step in a bidirectional wire-replay transcript.

    * ``direction == 'in'``: an incoming stdout NDJSON line emitted by the fake CLI.
      If ``payload`` is a dict whose ``id`` is ``"$reply:<method>"``, the id of the
      most recent outgoing JSON-RPC request for ``<method>`` is substituted.
    * ``direction == 'out'``: asserts the next outgoing JSON frame written by Cognitrix
      to stdin matches ``payload`` (subset match with ``$any``, ``$contains:...``,
      ``$startswith:...`` matchers) and/or ``match`` predicate. Optionally injects
      ``reply`` (dict, list[dict], or callable(frame)) back to stdout, or sets
      ``echo_replay=True`` to emit Claude Code's ``--replay-user-messages`` echo.
    * ``direction == 'gate'``: pauses transcript progression at named ``gate`` until
      the test calls ``proc.release_gate(gate)``.
    """

    direction: Literal['in', 'out', 'gate']
    payload: dict[str, Any] | str | None = None
    gate: str = ''
    reply: dict[str, Any] | list[dict[str, Any]] | Callable[[dict[str, Any]], Any] | None = None
    match: Callable[[dict[str, Any]], bool] | None = None
    echo_replay: bool = False
    label: str = ''

    def __post_init__(self) -> None:
        if self.direction not in ('in', 'out', 'gate'):
            raise ValueError(f'Unsupported TranscriptStep direction: {self.direction!r}')
        if self.direction == 'gate' and not self.gate:
            raise ValueError('Gate step requires a non-empty gate name')

    @classmethod
    def from_dict(cls, record: dict[str, Any]) -> TranscriptStep:
        """Build a ``TranscriptStep`` from a fixture NDJSON dict.

        Accepts either direction-tagged records (``{"direction": ..., ...}``) or
        bare wire frames (treated as ``direction='in'``).
        """
        if not isinstance(record, dict):
            raise TypeError(f'Fixture record must be a dict, got {type(record).__name__}')
        direction = record.get('direction')
        if direction in ('in', 'out', 'gate'):
            return cls(
                direction=direction,
                payload=record.get('payload'),
                gate=str(record.get('gate') or ''),
                reply=record.get('reply'),
                echo_replay=bool(record.get('echo_replay', False)),
                label=str(record.get('label') or ''),
            )
        return cls(direction='in', payload=record)


def load_fixture(name: str) -> list[dict[str, Any]]:
    """Load an NDJSON fixture from ``tests/harness_replay/fixtures/``."""
    path = Path(name)
    if not path.is_absolute():
        if not name.endswith('.ndjson'):
            name = f'{name}.ndjson'
        path = FIXTURES_DIR / name
    records: list[dict[str, Any]] = []
    for lineno, raw in enumerate(path.read_text(encoding='utf-8').splitlines(), start=1):
        line = raw.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except ValueError as exc:
            raise ValueError(f'{path.name}:{lineno}: invalid JSON: {exc}') from exc
        if not isinstance(obj, dict):
            raise ValueError(f'{path.name}:{lineno}: expected JSON object, got {type(obj).__name__}')
        records.append(obj)
    return records


def load_steps(name: str) -> list[TranscriptStep]:
    """Load an NDJSON fixture directly as a list of ``TranscriptStep`` objects."""
    return [TranscriptStep.from_dict(record) for record in load_fixture(name)]


def _subset_match(
    expected: Any,
    actual: Any,
    path: str = '$',
    *,
    variables: dict[str, Any] | None = None,
    captures: dict[str, Any] | None = None,
) -> tuple[bool, str]:
    """Check whether ``actual`` satisfies ``expected`` (partial dict match + matchers).

    Supported string matchers:
    * ``"$any"``: any non-None value.
    * ``"$contains:<needle>"``: string containing ``<needle>``.
    * ``"$startswith:<prefix>"``: string starting with ``<prefix>``.
    * ``"$regex:<pattern>"``: string fully matching regex ``<pattern>``.
    * ``"$capture:<var>"`` / ``"$capture:<var>:<pattern>"``: captures ``actual``
      under ``<var>`` (optionally enforcing ``re.fullmatch(pattern, actual)``).
    * ``"$ref:<var>"``: equals previously captured variable ``<var>``.
    """
    if expected == '$any':
        return (actual is not None, f'{path}: expected non-None value, got None')
    if isinstance(expected, str):
        if expected.startswith('$contains:'):
            needle = expected[len('$contains:'):]
            ok = isinstance(actual, str) and needle in actual
            return (ok, f'{path}: expected string containing {needle!r}, got {actual!r}')
        if expected.startswith('$startswith:'):
            prefix = expected[len('$startswith:'):]
            ok = isinstance(actual, str) and actual.startswith(prefix)
            return (ok, f'{path}: expected string starting with {prefix!r}, got {actual!r}')
        if expected.startswith('$regex:'):
            pattern = expected[len('$regex:'):]
            ok = isinstance(actual, str) and re.fullmatch(pattern, actual) is not None
            return (ok, f'{path}: expected string matching /{pattern}/, got {actual!r}')
        if expected.startswith('$capture:'):
            rest = expected[len('$capture:'):]
            if ':' in rest:
                var_name, pattern = rest.split(':', 1)
            else:
                var_name, pattern = rest, None
            if not var_name:
                return (False, f'{path}: empty capture variable name in {expected!r}')
            if pattern is not None:
                if not isinstance(actual, str) or re.fullmatch(pattern, actual) is None:
                    return (
                        False,
                        f'{path}: expected string matching /{pattern}/ for capture {var_name!r}, got {actual!r}',
                    )
            elif actual is None:
                return (False, f'{path}: expected non-None value for capture {var_name!r}, got None')
            if captures is not None:
                captures[var_name] = actual
            return (True, '')
        if expected.startswith('$ref:'):
            var_name = expected[len('$ref:'):]
            if variables is None or var_name not in variables:
                return (False, f'{path}: unresolved variable reference {expected!r}')
            target = variables[var_name]
            return (actual == target, f'{path}: expected {target!r} (from {expected}), got {actual!r}')
        return (actual == expected, f'{path}: expected {expected!r}, got {actual!r}')
    if isinstance(expected, dict):
        if not isinstance(actual, dict):
            return (False, f'{path}: expected dict, got {type(actual).__name__} ({actual!r})')
        for key, exp_val in expected.items():
            if key not in actual:
                return (False, f'{path}: missing key {key!r} in {actual!r}')
            ok, reason = _subset_match(
                exp_val, actual[key], f'{path}.{key}', variables=variables, captures=captures,
            )
            if not ok:
                return (False, reason)
        return (True, '')
    if isinstance(expected, list):
        if not isinstance(actual, list) or len(actual) != len(expected):
            return (False, f'{path}: expected list of len {len(expected)}, got {actual!r}')
        for idx, (exp_item, act_item) in enumerate(zip(expected, actual)):
            ok, reason = _subset_match(
                exp_item, act_item, f'{path}[{idx}]', variables=variables, captures=captures,
            )
            if not ok:
                return (False, reason)
        return (True, '')
    return (actual == expected, f'{path}: expected {expected!r}, got {actual!r}')


class _ReplayStdin:
    """Thread-safe fake binary stdin pipe attached to ``ReplayProcess``."""

    def __init__(self, proc: ReplayProcess):
        self._proc = proc
        self._buf = bytearray()
        self.closed = False

    def write(self, data: bytes | bytearray | str) -> int:
        if self.closed:
            raise ValueError('write to closed replay stdin')
        raw = data.encode('utf-8') if isinstance(data, str) else bytes(data)
        self._buf.extend(raw)
        lines: list[str] = []
        while True:
            nl = self._buf.find(b'\n')
            if nl == -1:
                break
            chunk = bytes(self._buf[:nl])
            del self._buf[:nl + 1]
            lines.append(chunk.decode('utf-8', 'replace'))
        for line in lines:
            self._proc._on_stdin_line(line)
        return len(raw)

    def flush(self) -> None:
        return None

    def close(self) -> None:
        if self.closed:
            return
        leftover = bytes(self._buf).decode('utf-8', 'replace').strip()
        self._buf.clear()
        self.closed = True
        if leftover:
            self._proc._on_stdin_line(leftover)
        self._proc._on_stdin_closed()


class ReplayProcess:
    """Fake ``subprocess.Popen``-compatible transport driving ``TranscriptStep``s
    deterministically against ``harness._spawn``'s stdout ``asyncio.Queue``.

    * Zero wall-clock ``sleep()`` waits: progression is strictly event-driven from
      stdin writes, gate releases, and stdin close.
    * Thread-safe: ``Peer._write_all`` and ``asyncio.to_thread(_write_stdin)`` write
      from worker threads while ``harness.stream()`` consumes ``stdout_queue`` on
      the event loop.
    * Sets ``pid = None`` so ``harness._stop`` never touches an OS process group.
    """

    def __init__(
        self,
        steps: Sequence[TranscriptStep],
        *,
        loop: asyncio.AbstractEventLoop,
        stdout_queue: asyncio.Queue,
        argv: Sequence[str] = (),
        cwd: str = '',
        env_extra: dict[str, str] | None = None,
        keep_open: bool = False,
        require_jsonrpc: bool | None = None,
        exit_code: int = 0,
        stderr_lines: Sequence[str] = (),
    ):
        self.argv = list(argv)
        self.cwd = cwd
        self.env_extra = dict(env_extra or {})
        self.pid = None  # Never match a real OS process group in kill_tree().
        self.returncode: int | None = None
        self.detached = False
        self.stdin_lock = threading.Lock()
        self.exited = threading.Event()
        self.stderr_lines = list(stderr_lines)
        self.stdin = _ReplayStdin(self)

        self._steps = list(steps)
        self._index = 0
        self._loop = loop
        self._queue = stdout_queue
        self._keep_open = keep_open
        self._require_jsonrpc = require_jsonrpc
        self._exit_code = exit_code

        self._lock = threading.Lock()
        self._incoming_stdin: collections.deque[dict[str, Any]] = collections.deque()
        self._recorded_out: list[dict[str, Any]] = []
        self._last_request_id: dict[str, Any] = {}
        self._vars: dict[str, Any] = {}
        self._reached_gates: set[str] = set()
        self._released_gates: set[str] = set()
        self._gate_waiters: dict[str, asyncio.Event] = {}
        self._errors: list[str] = []
        self._eof_sent = False
        self._closed = False

    def start(self, stdin_text: str | None = None) -> ReplayProcess:
        """Begin replaying the transcript, feeding initial ``stdin_text`` if given."""
        if stdin_text is not None:
            with self.stdin_lock:
                self.stdin.write(stdin_text.encode('utf-8'))
                if self._keep_open:
                    self.stdin.flush()
                else:
                    self.stdin.close()
        with self._lock:
            self._advance_locked()
        return self

    # --- Popen compatibility -------------------------------------------------

    def poll(self) -> int | None:
        return self.returncode

    def wait(self, timeout: float | None = None) -> int:
        if self.returncode is None:
            self.exited.wait(timeout)
        return 0 if self.returncode is None else self.returncode

    def kill(self) -> None:
        with self._lock:
            self._finish_locked(returncode=-9 if self.returncode is None else self.returncode)

    def terminate(self) -> None:
        self.kill()

    # --- Inspection & deterministic gates ------------------------------------

    @property
    def recorded_out(self) -> list[dict[str, Any]]:
        with self._lock:
            return copy.deepcopy(self._recorded_out)

    @property
    def errors(self) -> list[str]:
        with self._lock:
            return list(self._errors)

    @property
    def captured_vars(self) -> dict[str, Any]:
        with self._lock:
            return copy.deepcopy(self._vars)

    def _gate_event_locked(self, name: str) -> asyncio.Event:
        ev = self._gate_waiters.get(name)
        if ev is None:
            ev = asyncio.Event()
            if name in self._reached_gates:
                ev.set()
            self._gate_waiters[name] = ev
        return ev

    async def wait_gate(self, name: str, timeout: float = 5.0) -> None:
        """Await until the transcript reaches named gate ``name`` and all prior
        stdout lines have been drained from the stdout queue."""
        with self._lock:
            ev = self._gate_event_locked(name)
        await asyncio.wait_for(ev.wait(), timeout=timeout)
        # Let Peer.run() / pump() drain lines emitted before the gate without wall-clock sleeps.
        for _ in range(200):
            if self._queue.empty():
                break
            await asyncio.sleep(0)
        await asyncio.sleep(0)

    def release_gate(self, name: str) -> None:
        """Unblock named gate ``name`` and resume transcript progression."""
        with self._lock:
            self._released_gates.add(name)
            self._advance_locked()

    def assert_complete(self) -> None:
        """Assert zero wire-contract mismatches, every transcript step consumed,
        and no unexpected trailing outgoing frames remaining on stdin."""
        with self._lock:
            errors = list(self._errors)
            remaining = self._steps[self._index:]
            extra = list(self._incoming_stdin)
        if errors:
            joined = '\n  - '.join(errors)
            raise AssertionError(f'Wire-replay contract mismatch(es):\n  - {joined}')
        if remaining:
            summary = ', '.join(
                f'{s.direction}:{s.gate or s.label or (s.payload.get("method") if isinstance(s.payload, dict) else "?")}'
                for s in remaining
            )
            raise AssertionError(f'{len(remaining)} transcript step(s) were never reached: {summary}')
        if extra:
            summary = ', '.join(
                str(f.get('method') or f.get('id') or f) for f in extra
            )
            raise AssertionError(
                f'{len(extra)} unexpected trailing outgoing frame(s) remained on stdin: {summary}'
            )

    # --- Internal event-driven state machine ---------------------------------

    def _post_line(self, item: str | None) -> None:
        if self.detached or self._loop.is_closed():
            return
        try:
            self._loop.call_soon_threadsafe(self._queue.put_nowait, item)
        except RuntimeError:
            self.detached = True

    def _on_stdin_line(self, line: str) -> None:
        text = line.strip()
        if not text:
            return
        try:
            frame = json.loads(text)
        except ValueError as exc:
            with self._lock:
                self._errors.append(f'Invalid JSON written to stdin: {text!r} ({exc})')
            return
        if not isinstance(frame, dict):
            with self._lock:
                self._errors.append(f'Expected JSON object on stdin, got {type(frame).__name__}: {frame!r}')
            return
        with self._lock:
            self._recorded_out.append(frame)
            if self._require_jsonrpc is True and frame.get('jsonrpc') != '2.0':
                self._errors.append(f'Outgoing frame missing "jsonrpc": "2.0": {frame!r}')
            elif self._require_jsonrpc is False and 'jsonrpc' in frame:
                self._errors.append(f'Outgoing frame unexpectedly included "jsonrpc": {frame!r}')
            if 'method' in frame and 'id' in frame:
                self._last_request_id[str(frame['method'])] = frame['id']
            self._incoming_stdin.append(frame)
            self._advance_locked()

    def _on_stdin_closed(self) -> None:
        with self._lock:
            self._advance_locked()
            if not self._closed and self._index >= len(self._steps):
                self._finish_locked(returncode=self._exit_code)

    def _advance_locked(self) -> None:
        while not self._closed and self._index < len(self._steps):
            step = self._steps[self._index]
            if step.direction == 'in':
                self._emit_in_locked(step)
                self._index += 1
                continue
            if step.direction == 'gate':
                self._reached_gates.add(step.gate)
                ev = self._gate_waiters.get(step.gate)
                if ev is not None and not self._loop.is_closed():
                    try:
                        self._loop.call_soon_threadsafe(ev.set)
                    except RuntimeError:
                        pass
                if step.gate not in self._released_gates:
                    return
                self._index += 1
                continue
            if step.direction == 'out':
                if not self._incoming_stdin:
                    return
                frame = self._incoming_stdin.popleft()
                self._match_out_locked(step, frame)
                self._index += 1
                continue
        if not self._closed and self._index >= len(self._steps):
            if not self._keep_open or self.stdin.closed:
                self._finish_locked(returncode=self._exit_code)

    def _resolve_value_locked(self, value: Any) -> Any:
        if isinstance(value, str) and value.startswith('$ref:'):
            var_name = value[len('$ref:'):]
            if var_name in self._vars:
                return copy.deepcopy(self._vars[var_name])
            self._errors.append(
                f'Step {self._index}: cannot resolve {value!r}; variable {var_name!r} has not been captured'
            )
            return value
        if isinstance(value, dict):
            return {k: self._resolve_value_locked(v) for k, v in value.items()}
        if isinstance(value, list):
            return [self._resolve_value_locked(item) for item in value]
        return copy.deepcopy(value)

    def _resolve_in_payload_locked(self, payload: dict[str, Any]) -> dict[str, Any]:
        resolved = self._resolve_value_locked(payload)
        rid = resolved.get('id')
        if isinstance(rid, str) and rid.startswith('$reply:'):
            method = rid[len('$reply:'):]
            if method in self._last_request_id:
                resolved['id'] = self._last_request_id[method]
            else:
                self._errors.append(
                    f'Step {self._index}: cannot resolve {rid!r}; no outgoing request seen for {method!r}'
                )
        return resolved

    def _emit_in_locked(self, step: TranscriptStep) -> None:
        if isinstance(step.payload, str):
            line = step.payload if step.payload.endswith('\n') else step.payload + '\n'
            self._post_line(line)
            return
        if isinstance(step.payload, dict):
            obj = self._resolve_in_payload_locked(step.payload)
            self._post_line(json.dumps(obj, ensure_ascii=False) + '\n')
            return
        raise ValueError(f'Step {self._index}: "in" step requires dict or str payload')

    def _match_out_locked(self, step: TranscriptStep, frame: dict[str, Any]) -> None:
        tag = f'step {self._index}' + (f' ({step.label})' if step.label else '')
        if isinstance(step.payload, dict):
            captured: dict[str, Any] = {}
            ok, reason = _subset_match(
                step.payload, frame, variables=self._vars, captures=captured,
            )
            if not ok:
                self._errors.append(f'{tag}: {reason}')
            elif captured:
                self._vars.update(captured)
        if step.match is not None and not step.match(frame):
            self._errors.append(f'{tag}: custom match predicate rejected frame {frame!r}')
        if step.echo_replay and isinstance(frame.get('message'), dict):
            replay = {'type': 'user', 'message': frame['message'], 'isReplay': True}
            self._post_line(json.dumps(replay, ensure_ascii=False) + '\n')
        if step.reply is not None:
            replies = step.reply(frame) if callable(step.reply) else step.reply
            if isinstance(replies, dict):
                replies = [replies]
            for item in replies or ():
                out_obj = self._resolve_value_locked(item)
                if 'method' not in out_obj and 'id' in frame and ('id' not in out_obj or out_obj['id'] == '$req_id'):
                    out_obj['id'] = frame['id']
                if 'jsonrpc' in frame and 'jsonrpc' not in out_obj:
                    out_obj['jsonrpc'] = frame['jsonrpc']
                self._post_line(json.dumps(out_obj, ensure_ascii=False) + '\n')

    def _finish_locked(self, *, returncode: int) -> None:
        if self._closed:
            return
        self._closed = True
        if self.returncode is None:
            self.returncode = returncode
        self.exited.set()
        if not self._eof_sent:
            self._eof_sent = True
            self._post_line(None)


class StreamInvariantChecker:
    """Continuously verifies core Cognitrix harness stream invariants across every
    yielded ``LLMResponse`` and ``show_tool`` card.

    Checked invariants:
    1. ``<think>`` / ``</think>`` reasoning tags are strictly balanced across all
       emitted ``current_chunk`` values (no nesting, no stray ``</think>``, no
       unclosed ``<think>`` at turn end).
    2. Every started tool card reaches a terminal state (``done`` or ``error``) by
       turn completion (no leaked ``running`` / ``started`` cards).
    3. No lent Cognitrix tool duplicates as a raw CLI tool card.
    4. Final response has ``finish_reason == 'stop'`` on success or a non-empty
       ``error`` on failure, and all reported token usage counts are non-negative
       and monotonically non-decreasing.
    5. Session ID is persisted to ``harness_sessions.json`` on clean completion
       (when ``chat_id`` and ``store_path`` are supplied).
    """

    def __init__(self, *, lent_tools: Iterable[str] = ()):
        self._lent_tools = frozenset(lent_tools)
        self.responses: list[LLMResponse] = []
        self.chunks: list[str] = []
        self.cards: list[dict[str, Any]] = []
        self.reasoning_done_events: list[dict[str, Any]] = []
        self._violations: list[str] = []
        self._think_depth = 0
        self._open_cards: dict[str, dict[str, Any]] = {}
        self._terminal_cards: dict[str, dict[str, Any]] = {}
        self._max_usage: dict[str, int] = {}

    @property
    def violations(self) -> list[str]:
        return list(self._violations)

    def as_show_tool(self) -> Callable[[dict[str, Any]], Awaitable[None]]:
        """Return an async ``show_tool`` callback bound to ``on_tool_card``."""
        async def _show(card: dict[str, Any]) -> None:
            self.on_tool_card(card)
        return _show

    def on_response(self, response: LLMResponse) -> None:
        snapshot = response.model_copy(deep=True) if hasattr(response, 'model_copy') else copy.deepcopy(response)
        self.responses.append(snapshot)
        chunk = snapshot.current_chunk or ''
        self.chunks.append(chunk)
        if snapshot.reasoning_done:
            self.reasoning_done_events.append({
                'chunk': chunk,
                'reasoning_done_ms': snapshot.reasoning_done_ms,
            })
        for match in _THINK_TAG.finditer(chunk):
            tag = match.group(0)
            if tag == '<think>':
                if self._think_depth > 0:
                    self._violations.append(
                        f'Nested <think> tag opened while already inside reasoning (chunk #{len(self.chunks) - 1})'
                    )
                self._think_depth += 1
            else:
                if self._think_depth == 0:
                    self._violations.append(
                        f'Stray </think> closing tag with no matching <think> (chunk #{len(self.chunks) - 1})'
                    )
                else:
                    self._think_depth -= 1
        if isinstance(response.usage, dict):
            self._check_usage(response.usage)

    def _check_usage(self, usage: dict[str, Any]) -> None:
        for key, value in usage.items():
            if key not in _TOKEN_FIELDS and not str(key).endswith('_tokens'):
                continue
            if isinstance(value, bool) or not isinstance(value, int):
                self._violations.append(f'Usage field {key!r} must be int, got {type(value).__name__} ({value!r})')
                continue
            if value < 0:
                self._violations.append(f'Usage field {key!r} is negative ({value})')
                continue
            prev = self._max_usage.get(key)
            if prev is not None and value < prev:
                self._violations.append(f'Usage field {key!r} regressed monotonically: {prev} -> {value}')
            self._max_usage[key] = value

    def on_tool_card(self, card: dict[str, Any]) -> None:
        snapshot = copy.deepcopy(card)
        self.cards.append(snapshot)
        cid = str(snapshot.get('id') or '')
        status = str(snapshot.get('status') or '')
        raw_name = str(snapshot.get('raw_name') or '')
        server = str(snapshot.get('server') or '')
        params = snapshot.get('params') if isinstance(snapshot.get('params'), dict) else {}

        if status not in ('started', 'done', 'error'):
            self._violations.append(f'Tool card {cid!r} emitted invalid status {status!r}')

        if self._is_lent_duplicate(raw_name, server, params):
            self._violations.append(
                f'Lent Cognitrix tool duplicated as raw CLI tool card: '
                f'id={cid!r} name={snapshot.get("name")!r} raw_name={raw_name!r} server={server!r}'
            )

        if status == 'started':
            if cid in self._terminal_cards:
                self._violations.append(f'Tool card {cid!r} restarted after reaching terminal state')
            self._open_cards[cid] = snapshot
        elif status in ('done', 'error'):
            self._open_cards.pop(cid, None)
            self._terminal_cards[cid] = snapshot

    def _is_lent_duplicate(self, raw_name: str, server: str, params: dict[str, Any]) -> bool:
        if not self._lent_tools:
            return False
        if harness_tools.is_lent(raw_name, server, self._lent_tools):
            return True
        if raw_name == 'call_mcp_tool' and params.get('ServerName') == SERVER_NAME:
            if str(params.get('ToolName') or '') in self._lent_tools:
                return True
        return False

    def finalize(
        self,
        *,
        expect_success: bool | None = True,
        chat_id: str | None = None,
        rpc: bool | None = None,
        store_path: Path | None = None,
        expected_session: str | None = None,
        expected_harness: str | None = None,
        raise_on_error: bool = True,
    ) -> list[str]:
        """Run end-of-turn invariant checks and raise ``InvariantViolationError`` if any failed."""
        if self._think_depth != 0:
            self._violations.append(f'Unclosed <think> tag at turn completion (depth={self._think_depth})')

        if self._open_cards:
            orphans = ', '.join(
                f'{cid}({card.get("name")!r}:{card.get("status")})'
                for cid, card in self._open_cards.items()
            )
            self._violations.append(f'Orphaned non-terminal tool card(s) at turn completion: {orphans}')

        if not self.responses:
            self._violations.append('Stream yielded no LLMResponse objects')
        else:
            final = self.responses[-1]
            has_error = bool(final.error)
            if expect_success is True:
                if has_error:
                    self._violations.append(f'Expected clean completion but got error: {final.error!r}')
                if final.finish_reason != 'stop':
                    self._violations.append(
                        f'Expected final finish_reason=="stop" on success, got {final.finish_reason!r}'
                    )
            elif expect_success is False:
                if not has_error:
                    self._violations.append('Expected failed turn with non-empty error, but error was empty')
            else:
                if not has_error and final.finish_reason != 'stop':
                    self._violations.append(
                        f'Final response has neither error nor finish_reason=="stop" (got {final.finish_reason!r})'
                    )

            clean_completion = not has_error and final.finish_reason == 'stop'
            if clean_completion and chat_id and store_path is not None:
                self._check_session_persisted(
                    store_path=store_path,
                    chat_id=chat_id,
                    rpc=rpc,
                    expected_session=expected_session,
                    expected_harness=expected_harness,
                )

        if self._violations and raise_on_error:
            raise InvariantViolationError(self._violations)
        return list(self._violations)

    def _check_session_persisted(
        self,
        *,
        store_path: Path,
        chat_id: str,
        rpc: bool | None,
        expected_session: str | None,
        expected_harness: str | None,
    ) -> None:
        if not store_path.exists():
            self._violations.append(f'Session store file not persisted at {store_path}')
            return
        try:
            data = json.loads(store_path.read_text(encoding='utf-8'))
        except (OSError, ValueError) as exc:
            self._violations.append(f'Could not parse session store {store_path}: {exc}')
            return
        if not isinstance(data, dict):
            self._violations.append(f'Session store {store_path} is not a JSON object')
            return
        candidate_keys = (
            [f'{chat_id}|rpc'] if rpc is True
            else [chat_id] if rpc is False
            else [f'{chat_id}|rpc', chat_id]
        )
        entry = next((data[k] for k in candidate_keys if isinstance(data.get(k), dict)), None)
        if entry is None:
            self._violations.append(
                f'Session entry for {candidate_keys!r} not found in {store_path.name} (keys={list(data)})'
            )
            return
        persisted = str(entry.get('session') or '')
        if not persisted:
            self._violations.append(f'Persisted session entry for {chat_id!r} has empty session id')
        if expected_session is not None and persisted != expected_session:
            self._violations.append(
                f'Persisted session id mismatch: expected {expected_session!r}, got {persisted!r}'
            )
        if expected_harness is not None and entry.get('harness') != expected_harness:
            self._violations.append(
                f'Persisted harness mismatch: expected {expected_harness!r}, got {entry.get("harness")!r}'
            )


class StubSteer:
    """Minimal deterministic stand-in for ``sessions/base.py:_CliSteering``."""

    def __init__(self, *messages: str):
        self.messages: list[str] = list(messages)
        self.out: list[list[str]] = []
        self.read: list[str] = []
        self.refused: list[str] = []

    def push(self, message: str) -> None:
        """Enqueue a mid-turn steering message (e.g. while paused at a replay gate)."""
        self.messages.append(message)

    def waiting(self) -> bool:
        return bool(self.messages)

    def take(self) -> tuple[list[str], str] | None:
        if not self.messages:
            return None
        taken = self.messages[:]
        self.messages = []
        self.out.append(taken)
        return taken, STEER_NOTE + '\n\n'.join(taken)

    def refuse(self, messages: list[str]) -> None:
        if messages in self.out:
            self.out.remove(messages)
        self.refused.extend(messages)
        self.messages = [*messages, *self.messages]

    async def confirm(self, messages: list[str]) -> None:
        if messages in self.out:
            self.out.remove(messages)
        self.read.extend(messages)


@dataclass
class ReplayResult:
    """Captured output of a completed ``ContractHarness.run_turn`` execution."""

    final: LLMResponse
    responses: list[LLMResponse]
    checker: StreamInvariantChecker
    process: ReplayProcess
    asked: list[tuple[str, dict[str, Any]]]
    statuses: list[str]
    steer: StubSteer | None = None
    called_tools: list[tuple[str, dict[str, Any]]] | None = None
    questions: list[Any] | None = None


class ContractHarness:
    """Shared contract test driver (modeled on t3code's ``AdapterContractDriver``)
    that wires ``harness.stream()`` to a ``ReplayProcess`` and ``StreamInvariantChecker``
    with zero live binaries or network calls."""

    def __init__(
        self,
        monkeypatch: Any,
        *,
        workdir: Path,
        provider: str,
        steps: Sequence[TranscriptStep],
        model: str = '',
        mode: str = 'ask',
        session_id: str = 'replay-chat-1',
        lent_tools: Sequence[str] = ('Lookup',),
        tool_results: dict[str, str | tuple[str, bool]] | None = None,
        approve_answers: dict[str, bool | tuple[bool, str]] | None = None,
        ask_question: Callable[[Any], Awaitable[Any]] | None = None,
        steer: StubSteer | None = None,
        require_jsonrpc: bool | None = None,
        exit_code: int = 0,
        stderr_lines: Sequence[str] = (),
        on_spawn: Callable[[ReplayProcess], None] | None = None,
    ):
        self.monkeypatch = monkeypatch
        self.workdir = workdir
        self.provider = provider
        self.steps = list(steps)
        self.model = model
        self.mode = mode
        self.session_id = session_id
        self.lent_tools = tuple(lent_tools)
        self.tool_results = dict(tool_results or {})
        self.approve_answers = dict(approve_answers or {})
        self.ask_question = ask_question
        self.steer = steer
        self.require_jsonrpc = require_jsonrpc
        self.exit_code = exit_code
        self.stderr_lines = list(stderr_lines)
        self.on_spawn = on_spawn

        self.spawned: list[ReplayProcess] = []
        self.asked: list[tuple[str, dict[str, Any]]] = []
        self.called_tools: list[tuple[str, dict[str, Any]]] = []
        self.questions: list[Any] = []
        self.statuses: list[str] = []
        self.checker = StreamInvariantChecker(lent_tools=self.lent_tools)

    def _install_patches(self) -> None:
        from cognitrix.config import settings
        from cognitrix.usage import harness_limits

        self.monkeypatch.setattr(settings, 'workdir', self.workdir)
        self.monkeypatch.setattr(h, 'STEER_POLL', 0.01)
        self.monkeypatch.setattr(harness_limits, 'refresh_soon', lambda *a, **kw: None)

        def _fake_find_program(key: str) -> str | None:
            if key in h.HARNESSES:
                return f'/fake/bin/{h.HARNESSES[key].program}'
            if key.startswith('acp:'):
                spec = h.get_harness(key)
                if spec is not None:
                    return f'/fake/bin/{spec.program}'
                slug = key[len('acp:'):].strip()
                return f'/fake/bin/{slug}' if slug else None
            return None

        self.monkeypatch.setattr(h, 'find_program', _fake_find_program)

        if self.ask_question is not None:
            asker = self.ask_question

            async def _fake_ask(spec: Any) -> Any:
                self.questions.append(spec)
                return await asker(spec)

            self.monkeypatch.setattr(harness_questions, 'ask_question', _fake_ask)

        def fake_spawn(
            argv: list[str],
            stdin_text: str | None,
            cwd: str,
            env_extra: dict[str, str],
            loop: asyncio.AbstractEventLoop,
            queue: asyncio.Queue,
            *,
            keep_open: bool = False,
        ) -> ReplayProcess:
            proc = ReplayProcess(
                self.steps,
                loop=loop,
                stdout_queue=queue,
                argv=argv,
                cwd=cwd,
                env_extra=env_extra,
                keep_open=keep_open,
                require_jsonrpc=self.require_jsonrpc,
                exit_code=self.exit_code,
                stderr_lines=self.stderr_lines,
            )
            self.spawned.append(proc)
            if self.on_spawn is not None:
                self.on_spawn(proc)
            return proc.start(stdin_text)

        self.monkeypatch.setattr(h, '_spawn', fake_spawn)

    async def run_turn(
        self,
        messages: Sequence[dict[str, Any]] | None = None,
        *,
        on_gates: Callable[[ReplayProcess], Awaitable[None]] | None = None,
        expect_success: bool | None = True,
        expected_session: str | None = None,
        rpc: bool | None = None,
        assert_wire_complete: bool = True,
        check_invariants: bool = True,
    ) -> ReplayResult:
        """Run one ``harness.stream()`` turn end-to-end with invariant checking."""
        self._install_patches()

        async def approve(name: str, params: dict[str, Any]) -> tuple[bool, str]:
            self.asked.append((name, params))
            ans = self.approve_answers.get(name, True)
            if isinstance(ans, tuple):
                return bool(ans[0]), str(ans[1])
            return bool(ans), ('' if ans else f'Denied {name} by contract policy')

        async def call_tool(name: str, args: dict[str, Any]) -> tuple[str, bool]:
            self.called_tools.append((name, dict(args)))
            configured = self.tool_results.get(name)
            if isinstance(configured, tuple):
                return str(configured[0]), bool(configured[1])
            if configured is not None:
                return str(configured), True
            return f'lent:{name}:ok', True

        async def show_status(text: str) -> None:
            self.statuses.append(text)

        tool_defs = tuple(
            {
                'type': 'function',
                'function': {
                    'name': tname,
                    'description': f'Lent tool {tname}',
                    'parameters': {'type': 'object', 'properties': {}},
                },
            }
            for tname in self.lent_tools
        )
        folder = Folder(str(self.workdir), WRITE, 'work', True)
        turn_info = h.TurnInfo(
            session_id=self.session_id,
            folders=(folder,),
            host_process_mode=HostProcessMode.TRUSTED_LOCAL,
            tools=tool_defs,
            call_tool=call_tool,
            approve=approve,
            show_tool=self.checker.as_show_tool(),
            show_status=show_status,
            steer=self.steer,
        )

        llm = LLM(provider=self.provider, model=self.model, harness_mode=self.mode)
        sent = list(messages) if messages is not None else [{'role': 'user', 'content': 'Run contract check.'}]

        gate_task: asyncio.Task | None = None
        spawned_ready = asyncio.Event()

        orig_on_spawn = self.on_spawn

        def _notify_spawn(proc: ReplayProcess) -> None:
            spawned_ready.set()
            if orig_on_spawn is not None:
                orig_on_spawn(proc)

        self.on_spawn = _notify_spawn

        async def _drive_gates() -> None:
            await spawned_ready.wait()
            assert self.spawned, 'Expected ReplayProcess to be spawned'
            assert on_gates is not None
            await on_gates(self.spawned[-1])

        token = h.turn.set(turn_info)
        try:
            if on_gates is not None:
                gate_task = asyncio.create_task(_drive_gates())
            last: LLMResponse | None = None
            async for item in h.stream(llm, sent):
                self.checker.on_response(item)
                last = item
            if gate_task is not None:
                await gate_task
            await h._wait_exited(self.session_id)
        finally:
            self.on_spawn = orig_on_spawn
            if gate_task is not None and not gate_task.done():
                gate_task.cancel()
                try:
                    await gate_task
                except asyncio.CancelledError:
                    pass
            h.turn.reset(token)

        assert self.spawned, 'harness.stream() did not spawn a ReplayProcess'
        proc = self.spawned[-1]
        if assert_wire_complete:
            proc.assert_complete()
        if check_invariants:
            self.checker.finalize(
                expect_success=expect_success,
                chat_id=self.session_id,
                rpc=rpc,
                store_path=self.workdir / 'harness_sessions.json',
                expected_session=expected_session,
                expected_harness=self.provider,
            )
        assert last is not None
        return ReplayResult(
            final=last,
            responses=list(self.checker.responses),
            checker=self.checker,
            process=proc,
            asked=list(self.asked),
            statuses=list(self.statuses),
            steer=self.steer,
            called_tools=list(self.called_tools),
            questions=list(self.questions),
        )
