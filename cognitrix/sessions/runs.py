"""Background chat runs that outlive the browser connection that started them.

A web chat turn runs as a server-side task. Its events are recorded here, keyed
by (user, session), so the browser can leave the conversation and later
reattach: the run replays what it has produced so far, then follows live
output until the turn ends. Several sessions can run at once.

Streamed text chunks are merged into one growing event as they arrive, so a
long reply costs one log entry rather than one per token, and a reattaching
reader gets the text so far in a single event.
"""

from __future__ import annotations

import asyncio
import contextvars
import re
import time
import uuid
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

# A finished run stays readable briefly so a client that reattaches right as
# the turn ends still gets the terminal event, then the saved history takes over.
FINISHED_RETENTION_SECONDS = 120.0
# Ephemeral ui_action events (open_stage, close_stage, navigate, highlight_widget)
# are suppressed on replay once a run finishes or after this many seconds.
_EPHEMERAL_REPLAY_WINDOW_S = 10.0
# Safety valve for pathological turns: past this many entries, further
# non-terminal events are not recorded (the turn itself is unaffected).
MAX_EVENTS_PER_RUN = 200_000
MAX_RUNS_PER_USER = 32

TERMINAL_TYPES = frozenset({'turn_complete', 'turn_stopped', 'multistep_result'})
_MERGEABLE_TYPES = frozenset({'generate', 'thinking'})
_MERGEABLE_KEYS = frozenset({'type', 'content', 'action', 'complete', 'session_id'})
_SINGLETON_TYPES = frozenset({'run_steps', 'run_gist', 'run_preview'})
NON_ANSWER_STREAM_TYPES: frozenset[str] = frozenset({
    'thinking',
    'thinking_time',
    'reply_saved',
    'run_steps',
    'run_gist',
    'run_preview',
    'status',
    'tool',
    'ui_action',
    'card_delta',
    'message_delivered',
    'files_made',
})
_GENERIC_WINDOW_LABEL_RE = re.compile(r'^window\s+\d+$', re.I)


def _is_generic_window_label(label: Any) -> bool:
    if not isinstance(label, str):
        return True
    stripped = label.strip()
    return not stripped or bool(_GENERIC_WINDOW_LABEL_RE.match(stripped))

# Messages sent to a chat while its turn runs wait in the run's inbox and are
# handed to the model after the current tool round ("steering"). Bounded so a
# runaway sender can't grow it without limit.
MAX_INBOX = 20
# Steered messages that are dropped, not sent as a new turn, if the turn ends
# before reading them (common/file_turns.py: a teammate waits for a file).
ADVISORY_SOURCES = frozenset({'file_turns'})
MAX_INBOX_CHARS = 20_000

# Sentinel yielded by ChatRun.follow when nothing arrived for a while, so the
# HTTP layer can send a keep-alive ping and notice disconnects.
IDLE = object()


def _mergeable(event: dict[str, Any]) -> bool:
    return (
        event.get('type') in _MERGEABLE_TYPES
        and isinstance(event.get('content'), str)
        and set(event) <= _MERGEABLE_KEYS
    )


def _status_for(terminal: dict[str, Any]) -> str:
    kind = terminal.get('type')
    if kind == 'turn_stopped':
        return 'stopped'
    if kind == 'error':
        return 'error'
    return 'complete'


@dataclass
class InboxMessage:
    """A message sent to a chat while its turn was running."""
    content: str
    source: str = 'web'
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:16])
    sent_at: str = field(
        default_factory=lambda: datetime.now(UTC).isoformat().replace('+00:00', 'Z')
    )

    def as_dict(self) -> dict[str, Any]:
        return {'id': self.id, 'content': self.content, 'source': self.source, 'sent_at': self.sent_at}


class InboxFull(Exception):
    pass


class RunBusy(Exception):
    """Another turn already owns this session on this device."""


@dataclass
class ChatRun:
    user_key: str
    agent_id: str
    session_id: str
    prompt: str = ''
    # Saved history entries before this turn: a page that reopens the
    # conversation shows only these, then replays the turn on top.
    history_len: int = 0
    # Set when this turn folded older history into a summary before its first
    # save: {'before': the unfolded length, 'head': the summary's start}.
    history_fold: dict[str, Any] | None = None
    stop: Callable[[], bool] | None = None
    # True for a chat an agent started (see sessions/agent_chats.py).
    started_by_agent: bool = False
    # Set for a swarm worker's chat (cognitrix/swarms): these have their own
    # limits and are not counted against the Start Chat limit.
    swarm_id: str = ''
    # Set once the turn loop is reading this run's inbox. Runs started by
    # paths that don't (task mode, team chats) refuse steering instead of
    # holding messages nobody will read.
    steerable: bool = False
    # The code running this turn starts the follow-up for unread messages
    # itself (chat apps, agent-started chats), so pages must not resend them.
    follows_up: bool = False
    caller_limit: str = ''
    # The sender's mirror routes browser inbox actions to the executor. On
    # the executor, bind those actions to the peer and the exact sending run.
    remote_device: str = ''
    forwarded_from: tuple[str, str] | None = None
    # Rechecked on the executor after all peers have granted the turn.
    expected_history_revision: str | None = None
    run_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    started_at: str = field(
        default_factory=lambda: datetime.now(UTC).isoformat().replace('+00:00', 'Z')
    )
    status: str = 'running'
    error_kind: str = ''
    # Set when the turn ended normally but produced no answer (it reported
    # an error in the stream instead): nothing is pushed for it.
    failed: bool = False
    unsent: list[dict[str, Any]] = field(default_factory=list)
    events: list[dict[str, Any]] = field(default_factory=list)
    _event_recorded_at: list[float] = field(default_factory=list, repr=False)
    _event_seqs: list[int] = field(default_factory=list, repr=False)
    _next_seq: int = field(default=0, repr=False)
    _card_delta_indices: dict[str, int] = field(default_factory=dict, repr=False)
    _singleton_indices: dict[str, int] = field(default_factory=dict, repr=False)
    _ui_block_patch_indices: dict[str, int] = field(default_factory=dict, repr=False)
    _ui_hydrate_indices: dict[tuple[str, str], int] = field(default_factory=dict, repr=False)
    finished_at: float | None = None
    # Messages waiting to be read by the running turn (see steer()).
    inbox: list[InboxMessage] = field(default_factory=list)
    # Called once with the run when it ends (sessions/resume.py).
    on_finish: list[Callable[['ChatRun'], None]] = field(default_factory=list)
    # Messages the model has already read this turn, oldest first.
    read: list[InboxMessage] = field(default_factory=list)
    # Messages handed to a coding agent CLI that hasn't said yet it took them
    # (reserve/confirm/put_back): still waiting, and they count toward MAX_INBOX.
    in_flight: list[InboxMessage] = field(default_factory=list)
    # The turn's own emit (utils/sse.py): tags the chat, logs the event here and
    # sends it to the page's live stream. For events from outside the turn
    # (a screen recording starting or stopping, cognitrix/recordings).
    live_emit: Callable[[dict[str, Any]], Any] | None = None
    _changed: asyncio.Event = field(default_factory=asyncio.Event, repr=False)

    @property
    def running(self) -> bool:
        return self.status == 'running'

    def _notify(self) -> None:
        self._changed.set()
        self._changed = asyncio.Event()

    def _alloc_seq(self) -> int:
        seq = self._next_seq
        self._next_seq += 1
        return seq

    def _seq_at(self, idx: int) -> int:
        if idx < len(self._event_seqs):
            return self._event_seqs[idx]
        return idx

    def _remove_event_at(self, pos: int) -> dict[str, Any] | None:
        if not (0 <= pos < len(self.events)):
            return None
        removed = self.events.pop(pos)
        if pos < len(self._event_recorded_at):
            del self._event_recorded_at[pos]
        if pos < len(self._event_seqs):
            del self._event_seqs[pos]
        index_maps: tuple[dict[Any, int], ...] = (
            self._card_delta_indices,
            self._singleton_indices,
            self._ui_block_patch_indices,
            self._ui_hydrate_indices,
        )
        for index_map in index_maps:
            for key, idx in list(index_map.items()):
                if idx == pos:
                    del index_map[key]
                elif idx > pos:
                    index_map[key] = idx - 1
        return removed

    def _remove_card_delta(self, tool_call_id: str) -> None:
        pos = self._card_delta_indices.pop(tool_call_id, None)
        if pos is None:
            return
        self._remove_event_at(pos)

    def _remove_singleton(self, kind: str) -> dict[str, Any] | None:
        pos = self._singleton_indices.pop(kind, None)
        if pos is None:
            return None
        return self._remove_event_at(pos)

    def _remove_ui_block_patch(self, block_id: str) -> None:
        pos = self._ui_block_patch_indices.pop(block_id, None)
        if pos is None:
            return
        self._remove_event_at(pos)

    def _remove_ui_hydrate(self, key: tuple[str, str]) -> None:
        pos = self._ui_hydrate_indices.pop(key, None)
        if pos is None:
            return
        self._remove_event_at(pos)

    def record(self, event: dict[str, Any]) -> None:
        """Append one event the turn emitted (no-op once the run ended)."""
        if not self.running or not isinstance(event, dict):
            return
        kind = event.get('type')
        if kind in TERMINAL_TYPES:
            self.finish(event)
            return
        if kind in _SINGLETON_TYPES:
            prev = self._remove_singleton(kind)
            coalesced = dict(event)
            if kind == 'run_preview' and isinstance(prev, dict):
                prev_wid = prev.get('window_id')
                same_window = coalesced.get('window_id') in (None, prev_wid)
                if same_window:
                    if prev_wid is not None and coalesced.get('window_id') is None:
                        coalesced['window_id'] = prev_wid
                    prev_label = prev.get('window_label')
                    if (
                        not _is_generic_window_label(prev_label)
                        and _is_generic_window_label(coalesced.get('window_label'))
                    ):
                        coalesced['window_label'] = prev_label
                    if not coalesced.get('image') and prev.get('image'):
                        coalesced['image'] = prev['image']
                        if 'width' in prev and 'width' not in coalesced:
                            coalesced['width'] = prev['width']
                        if 'height' in prev and 'height' not in coalesced:
                            coalesced['height'] = prev['height']
                elif not coalesced.get('image'):
                    coalesced.pop('image', None)
                    coalesced.pop('width', None)
                    coalesced.pop('height', None)
            if len(self.events) < MAX_EVENTS_PER_RUN:
                self.events.append(coalesced)
                self._event_recorded_at.append(time.monotonic())
                self._event_seqs.append(self._alloc_seq())
                self._singleton_indices[kind] = len(self.events) - 1
                self._notify()
            return
        if kind == 'card_delta':
            tid = event.get('tool_call_id')
            if isinstance(tid, str) and tid:
                self._remove_card_delta(tid)
                if len(self.events) < MAX_EVENTS_PER_RUN:
                    self.events.append(dict(event))
                    self._event_recorded_at.append(time.monotonic())
                    self._event_seqs.append(self._alloc_seq())
                    self._card_delta_indices[tid] = len(self.events) - 1
                    self._notify()
                return
        if kind == 'ui_block_patch':
            bid = event.get('block_id')
            if isinstance(bid, str) and bid:
                self._remove_ui_block_patch(bid)
                if len(self.events) < MAX_EVENTS_PER_RUN:
                    self.events.append(dict(event))
                    self._event_recorded_at.append(time.monotonic())
                    self._event_seqs.append(self._alloc_seq())
                    self._ui_block_patch_indices[bid] = len(self.events) - 1
                    self._notify()
                return
        if kind == 'ui_hydrate':
            bid = event.get('block_id')
            nid = event.get('node_id')
            if isinstance(bid, str) and bid and isinstance(nid, str) and nid:
                hkey = (bid, nid)
                self._remove_ui_hydrate(hkey)
                if len(self.events) < MAX_EVENTS_PER_RUN:
                    self.events.append(dict(event))
                    self._event_recorded_at.append(time.monotonic())
                    self._event_seqs.append(self._alloc_seq())
                    self._ui_hydrate_indices[hkey] = len(self.events) - 1
                    self._notify()
                return
        if kind == 'ui_block_fallback':
            bid = event.get('block_id')
            if isinstance(bid, str) and bid:
                self._remove_ui_block_patch(bid)
        if kind == 'tool' and event.get('status') in ('completed', 'error'):
            tid = event.get('tool_call_id')
            if isinstance(tid, str) and tid:
                self._remove_card_delta(tid)
        last = self.events[-1] if self.events else None
        if (
            last is not None
            and _mergeable(last)
            and _mergeable(event)
            and all(last.get(k) == event.get(k) for k in ('type', 'action', 'complete', 'session_id'))
        ):
            last['content'] += event['content']
        elif len(self.events) < MAX_EVENTS_PER_RUN:
            self.events.append(dict(event))
            self._event_recorded_at.append(time.monotonic())
            self._event_seqs.append(self._alloc_seq())
        else:
            return
        self._notify()

    # --- steering ------------------------------------------------------------

    def can_steer_report(self, caller_limit: str | None) -> bool:
        """A restricted report waits for its own turn if the running turn has different permissions."""
        return self.running and self.steerable and (not caller_limit or caller_limit == self.caller_limit)

    def steer(self, content: str, source: str = 'web') -> InboxMessage | None:
        """Hold a message for the running turn. None once the run has ended
        (the caller then starts a normal turn instead)."""
        if not self.running:
            return None
        text = (content or '').strip()
        if not text:
            raise ValueError('Message is empty')
        if len(self.inbox) + len(self.in_flight) >= MAX_INBOX:
            raise InboxFull('Too many messages are already waiting for this chat')
        message = InboxMessage(content=text[:MAX_INBOX_CHARS], source=source)
        self.inbox.append(message)
        self.record({'type': 'message_queued', **message.as_dict()})
        return message

    def withdraw(self, message_id: str) -> InboxMessage | None:
        """Take a waiting message back. None if it was already read."""
        for i, message in enumerate(self.inbox):
            if message.id == message_id:
                del self.inbox[i]
                self.record({'type': 'message_withdrawn', 'id': message_id})
                return message
        return None

    def reorder(self, order: list[str]) -> list[dict[str, Any]]:
        """Reorder unread inbox messages according to ``order``.

        Stale or already-read ids are ignored; any unread messages not listed
        in ``order`` are preserved at the end in their existing relative order.
        Emits ``inbox_reordered`` on the run stream so other tabs stay in sync.
        """
        by_id = {message.id: message for message in self.inbox}
        reordered: list[InboxMessage] = []
        seen: set[str] = set()
        for message_id in order:
            if not isinstance(message_id, str) or message_id in seen:
                continue
            message = by_id.get(message_id)
            if message is not None:
                reordered.append(message)
                seen.add(message_id)
        for message in self.inbox:
            if message.id not in seen:
                reordered.append(message)
        self.inbox = reordered
        waiting = [m.as_dict() for m in (*self.in_flight, *self.inbox)]
        self.record({
            'type': 'inbox_reordered',
            'session_id': self.session_id,
            'messages': waiting,
        })
        return waiting

    def take_inbox(self) -> list[InboxMessage]:
        """Everything waiting, oldest first, removed from the inbox."""
        taken, self.inbox = self.inbox, []
        self.read.extend(taken)
        return taken

    def reserve(self) -> list[InboxMessage]:
        """Everything waiting, oldest first, for a coding agent CLI to take: held
        apart (not withdrawable, still counted and shown as waiting) until
        ``confirm`` (it read them) or ``put_back`` (it didn't)."""
        taken, self.inbox = self.inbox, []
        self.in_flight.extend(taken)
        return taken

    def confirm(self, messages: list[InboxMessage]) -> None:
        ids = {m.id for m in messages}
        self.in_flight = [m for m in self.in_flight if m.id not in ids]
        self.read.extend(messages)

    def put_back(self, messages: list[InboxMessage]) -> None:
        """Reserved messages the CLI didn't take: they wait again, first."""
        if not messages:
            return
        ids = {m.id for m in messages}
        self.in_flight = [m for m in self.in_flight if m.id not in ids]
        self.inbox = [*messages, *self.inbox]

    def finish(self, terminal: dict[str, Any]) -> None:
        """Record the single terminal event and mark the run ended.

        Messages still in the inbox were never read by the model: they go out
        on the terminal event as ``unsent`` so the sender can send them as the
        next turn, and stay readable via ``unsent`` until then. A run that
        ``follows_up`` itself leaves them off the event, except messages
        typed on the web when it was stopped (its follow-up won't run).
        """
        if not self.running:
            return
        terminal = dict(terminal)
        # Handed to a CLI that never said it took them: not known to be read.
        self.inbox, self.in_flight = [*self.in_flight, *self.inbox], []
        # Notes that only mattered while this turn ran (someone waits for a
        # file it holds: the end of the turn frees the file anyway) never
        # start another turn.
        self.inbox = [m for m in self.inbox if m.source not in ADVISORY_SOURCES]
        if self.inbox:
            self.unsent = [m.as_dict() for m in self.inbox]
            self.inbox = []
            shown = self.unsent
            if self.follows_up:
                stopped = terminal.get('type') == 'turn_stopped'
                shown = [m for m in self.unsent if stopped and m.get('source') == 'web']
            if shown:
                terminal['unsent'] = shown
        self.events.append(terminal)
        self._event_recorded_at.append(time.monotonic())
        self._event_seqs.append(self._alloc_seq())
        self.status = _status_for(terminal)
        self.finished_at = time.monotonic()
        self.stop = None
        self._notify()
        # A recording of this turn the recorder left open ends with it (cognitrix/recordings).
        from cognitrix import recordings
        recordings.finish_open_soon(chat_id=self.session_id)
        hooks, self.on_finish = self.on_finish, []
        for hook in hooks:
            try:
                hook(self)
            except Exception:
                import logging

                logging.getLogger('cognitrix.log').exception('A chat run end hook failed')

    def summary(self) -> dict[str, Any]:
        return {
            'run_id': self.run_id,
            'session_id': self.session_id,
            'agent_id': self.agent_id,
            'status': self.status,
            'started_at': self.started_at,
            'prompt': self.prompt,
            'history_len': self.history_len,
            **({'history_fold': self.history_fold} if self.history_fold else {}),
            'inbox': [m.as_dict() for m in (*self.in_flight, *self.inbox)],
        }

    async def follow(self, idle_timeout: float = 15.0) -> AsyncIterator[Any]:
        """Yield every event from the start, then live ones until the run ends.

        A growing text event is yielded as deltas: first everything so far,
        then only what was appended since. Yields ``IDLE`` after
        ``idle_timeout`` seconds without news.
        """
        tail_idx = 0
        last_seq = -1
        active_text_seq: int | None = None
        sent = 0  # characters of the active mergeable text event already yielded
        replay_seq_cutoff = max(self._next_seq, len(self.events))
        while True:
            progressed = False
            while True:
                if tail_idx > len(self.events):
                    tail_idx = len(self.events)
                while tail_idx > 0:
                    prev_seq = self._seq_at(tail_idx - 1)
                    if prev_seq > last_seq or (active_text_seq is not None and prev_seq == active_text_seq):
                        tail_idx -= 1
                    else:
                        break

                best_idx: int | None = None
                best_seq: int | None = None
                if tail_idx < len(self.events):
                    cand_seq = self._seq_at(tail_idx)
                    if cand_seq > last_seq or (active_text_seq is not None and cand_seq == active_text_seq):
                        best_idx = tail_idx
                        best_seq = cand_seq
                    else:
                        tail_idx += 1
                        continue
                for pos in (
                    *self._card_delta_indices.values(),
                    *self._singleton_indices.values(),
                    *self._ui_block_patch_indices.values(),
                    *self._ui_hydrate_indices.values(),
                ):
                    if 0 <= pos < tail_idx and pos < len(self.events):
                        cand_seq = self._seq_at(pos)
                        if cand_seq > last_seq and (best_seq is None or cand_seq < best_seq):
                            best_idx = pos
                            best_seq = cand_seq

                if best_idx is None or best_seq is None:
                    break

                event = self.events[best_idx]
                is_last = best_idx == len(self.events) - 1
                if _mergeable(event):
                    content = event['content']
                    if active_text_seq != best_seq:
                        active_text_seq = best_seq
                        sent = 0
                    if len(content) > sent:
                        yield {**event, 'content': content[sent:]}
                        sent = len(content)
                        progressed = True
                    if is_last and self.running:
                        break  # it may still grow
                    last_seq = best_seq
                    active_text_seq = None
                    sent = 0
                    if best_idx == tail_idx:
                        tail_idx += 1
                    continue

                last_seq = best_seq
                active_text_seq = None
                sent = 0
                if best_idx == tail_idx:
                    tail_idx += 1
                progressed = True
                rec_at = self._event_recorded_at[best_idx] if best_idx < len(self._event_recorded_at) else None
                if not _still_relevant(
                    event,
                    self.user_key,
                    running=self.running,
                    recorded_at=rec_at,
                    is_replay=(best_seq < replay_seq_cutoff),
                ):
                    continue
                yield event
            if not self.running:
                return
            if progressed:
                continue
            changed = self._changed
            try:
                await asyncio.wait_for(changed.wait(), timeout=idle_timeout)
            except TimeoutError:
                yield IDLE


def _parse_emitted_epoch(value: Any) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return None
        try:
            normalized = f'{raw[:-1]}+00:00' if raw.endswith(('Z', 'z')) else raw
            parsed = datetime.fromisoformat(normalized)
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=UTC)
            return parsed.timestamp()
        except ValueError:
            return None
    return None


def _still_relevant(
    event: dict[str, Any],
    user_key: str,
    *,
    running: bool = True,
    recorded_at: float | None = None,
    now: float | None = None,
    is_replay: bool = True,
) -> bool:
    """Skip answered prompts and stale ephemeral UI actions when replaying history."""
    if event.get('type') == 'ui_action':
        if not event.get('ephemeral'):
            return True
        if not is_replay:
            return True
        if not running:
            return False
        if recorded_at is not None:
            current_mono = time.monotonic() if now is None else float(now)
            if current_mono - recorded_at > _EPHEMERAL_REPLAY_WINDOW_S:
                return False
            return True
        emitted_ts = _parse_emitted_epoch(event.get('emitted_at'))
        if emitted_ts is not None:
            current_wall = time.time() if now is None else float(now)
            if current_wall - emitted_ts > _EPHEMERAL_REPLAY_WINDOW_S:
                return False
        return True

    request_id = event.get('request_id')
    if not request_id:
        return True
    if event.get('type') in ('question_request', 'approval_request'):
        from cognitrix.devices.turns import pending_remote

        if pending_remote(user_key, event['type'].removesuffix('_request'), str(request_id)):
            return True  # asked by a turn running on another device
    if event.get('type') == 'question_request':
        from cognitrix.questions import broker

        return request_id in broker._PENDING
    if event.get('type') == 'approval_request':
        from cognitrix.safety import approval_gate

        return request_id in approval_gate._WEB_PENDING
    return True


_RUNS: dict[tuple[str, str], ChatRun] = {}

# The run whose turn this task is executing, so the turn loop can read its
# inbox (sessions/base.py). Set by whoever starts the turn.
current_run: contextvars.ContextVar[ChatRun | None] = contextvars.ContextVar(
    'cognitrix_current_chat_run', default=None,
)


def _prune() -> None:
    now = time.monotonic()
    for key, run in list(_RUNS.items()):
        if (
            run.finished_at is not None
            and now - run.finished_at >= FINISHED_RETENTION_SECONDS
        ):
            _RUNS.pop(key, None)


def start_run(
    user_key: str,
    agent_id: str,
    session_id: str,
    *,
    prompt: str = '',
    history_len: int = 0,
    stop: Callable[[], bool] | None = None,
) -> ChatRun:
    """Register the run for one turn, replacing a finished one for the session."""
    _prune()
    key = (str(user_key), str(session_id))
    existing = _RUNS.get(key)
    if existing is not None and existing.running:
        raise RunBusy('This chat is already running on this device.')
    run = ChatRun(
        user_key=str(user_key),
        agent_id=str(agent_id),
        session_id=str(session_id),
        prompt=prompt if isinstance(prompt, str) else '',
        history_len=max(0, int(history_len or 0)),
        stop=stop,
    )
    _RUNS[key] = run
    user_runs = [k for k in _RUNS if k[0] == run.user_key]
    if len(user_runs) > MAX_RUNS_PER_USER:
        finished = [k for k in user_runs if not _RUNS[k].running]
        for k in finished[: len(user_runs) - MAX_RUNS_PER_USER]:
            _RUNS.pop(k, None)
    return run


def get_run(user_key: str, session_id: str) -> ChatRun | None:
    _prune()
    return _RUNS.get((str(user_key), str(session_id)))


def active_runs(user_key: str, agent_id: str | None = None) -> list[ChatRun]:
    _prune()
    return [
        run for (owner, _), run in _RUNS.items()
        if owner == str(user_key)
        and run.running
        and (agent_id is None or run.agent_id == str(agent_id))
    ]


def stop_run(user_key: str, session_id: str) -> bool:
    run = get_run(user_key, session_id)
    if run is None or not run.running or run.stop is None:
        return False
    return bool(run.stop())


def steer(user_key: str, session_id: str, content: str, source: str = 'web') -> InboxMessage | None:
    """Send a message into a chat's running turn. None when nothing that can
    read it is running (the caller then starts a normal turn)."""
    run = get_run(user_key, session_id)
    if run is None or not run.running or not run.steerable:
        return None
    return run.steer(content, source)
