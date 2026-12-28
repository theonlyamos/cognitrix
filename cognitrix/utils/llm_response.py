import json
import logging
import time
from typing import Any

from cognitrix.db import Model

logging.basicConfig(
    format='%(asctime)s - %(levelname)s - [%(filename)s:%(lineno)d] - %(message)s',
    datefmt='%d-%b-%y %H:%M:%S',
    level=logging.WARNING
)
logger = logging.getLogger('cognitrix.log')

# Set by the provider adapters only; a JSON answer never overwrites them.
_PROVIDER_FIELDS = frozenset({
    'thinking', 'thinking_started', 'thinking_ms', 'thinking_embedded', 'reasoning_done', 'reasoning_done_ms',
    'chunks', 'reasoning_chunks', 'current_chunk', 'current_chunk_is_reasoning', 'current_reasoning', 'current_text',
    'llm_response', 'timing',
})

# Chat history keys kept for the chat window only: never part of a model
# request, so never counted toward one either (tasks/accounting.py).
DISPLAY_ONLY_KEYS = ('reasoning', 'reasoning_ms', 'words_only', 'ui_blocks')
THINKING_ENTRY = 'thinking'
"""Chat history type of a round that only thought (no words, no tool calls)."""


class LLMResponse(Model):
    """Class to handle llm responses (now expects JSON output)"""
    __table_name__ = 'llm_responses'


    llm_response: str | None = None
    """LLM response (raw string)"""

    chunks: list[str] = []
    """List of chunks"""
    reasoning_chunks: list[str] = []
    """Reasoning/thinking chunks (streamed separately)"""
    current_chunk: str = ''
    """Current chunk (content or wrapped reasoning for display)"""
    current_chunk_is_reasoning: bool = False
    """Whether the current yielded chunk represents reasoning rather than reply text."""
    current_reasoning: str = ''
    """Current incremental reasoning delta (without <think> wrappers)."""
    current_text: str = ''
    """Current incremental reply text delta (never treated as reasoning)."""

    result: str | None = None
    error: str | None = None
    """Set when the response represents a provider/transport error, not a real answer."""
    usage: dict[str, int] | None = None
    """Real token usage from the provider: {'prompt_tokens': N, 'completion_tokens': N}."""
    timing: dict[str, Any] | None = None
    """How fast a streamed call answered, in ms (providers/base.py StreamTimer):
    open_ms, first_event_ms, ttft_ms, stream_ms and, when sent, service_tier."""
    finish_reason: str | None = None
    """Why the model stopped: stop, tool_calls, length (output cut off), ..."""
    tool_calls: list[dict[str, Any]] = []
    artifacts: dict[str, Any] | list[dict[str, Any]] | None = None
    observation: str | None = None
    thought: str | list[str] | None = None
    mindspace: str | list[str] | None = None
    reflection: str | list[str] | None = None
    type: str | None = None
    before: str | None = None
    after: str | None = None
    scratchpad: str | None = None
    todo: list[str] | None = None
    response_overview: str | None = None
    task_summary: str | None = None
    evaluation: dict[str, Any] | None = None
    overall_assessment: str | None = None
    suggestions: list[str] | None = None
    finalscore: str | float | int | None = None
    title: str | None = None
    task_title: str | None = None
    task_description: str | None = None
    steps: list[str] | None = None
    reasoning: str | None = None
    thinking: str | None = None
    """The provider's reasoning as it streamed. Kept apart from ``reasoning``,
    which a JSON answer can set (see _parse_structure)."""
    thinking_started: float | None = None
    """When the model began thinking (time.monotonic()): the start of its
    thinking block where the provider says so, else the first reasoning chunk."""
    thinking_ms: int | None = None
    """How long the model thought before its first word or tool call."""
    thinking_embedded: bool = False
    """The adapter put the reasoning into the reply text in <think> tags."""
    reasoning_done: bool = False
    """Coding agent CLIs: the reasoning in this chunk had already finished
    when it arrived (a Codex summary), so the time until it was shown isn't
    thinking. ``reasoning_done_ms`` is its own time when the CLI gave one."""
    reasoning_done_ms: int | None = None
    name: str | None = None
    description: str | None = None
    tools: list[str] | None = None
    members: list[str] | None = None

    class Config:
        arbitrary_types_allowed = True

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.parse_llm_response()

    def add_chunk(self, chunk: str):
        if chunk:
            self.end_reasoning()
        self.current_chunk = chunk
        self.current_chunk_is_reasoning = False
        self.current_text = chunk
        self.current_reasoning = ''
        self.chunks.append(chunk)
        # Append incrementally instead of re-joining the whole chunk list on
        # every streamed chunk (that was O(n^2) over a stream).
        self.llm_response = (self.llm_response or '') + chunk
        self._parse_structure()

    def add_reasoning_chunk(self, chunk: str):
        """Accumulate reasoning; caller sets current_chunk to incremental display."""
        if self.thinking_started is None:
            self.thinking_started = time.monotonic()
        self.current_chunk_is_reasoning = True
        self.current_reasoning = chunk
        self.current_text = ''
        self.reasoning_chunks.append(chunk)
        self.reasoning = (self.reasoning or '') + chunk
        self.thinking = (self.thinking or '') + chunk

    def start_reasoning(self) -> None:
        """The provider opened a thinking block. Anthropic's summarized thinking
        arrives in one burst just before the answer, long after the model began
        thinking, so the clock starts here rather than at the first chunk."""
        if self.thinking_started is None:
            self.thinking_started = time.monotonic()

    def add_whole_reasoning(self, text: str) -> None:
        """Reasoning that came in one piece with the whole reply (a call that
        did not stream): there is no telling how long it took, so it stays
        untimed instead of timing whatever runs before it is saved."""
        self.add_reasoning_chunk(text)
        self.thinking_started = None

    def end_reasoning(self) -> None:
        """Note how long the model thought, once: at its first word or the
        start of its first tool call, whichever comes first."""
        if self.thinking_started is not None and self.thinking_ms is None and self.thinking:
            self.thinking_ms = int((time.monotonic() - self.thinking_started) * 1000)

    def saved_format(self) -> dict[str, Any]:
        """Marks a saved reply whose content is only its words (reasoning, if
        any, saved apart), so a reload shows a literal <think> in them as
        text, the way the live chat did. Not for replies whose adapter put the
        reasoning inline (thinking_embedded)."""
        return {} if self.thinking_embedded else {'words_only': True}

    def saved_reasoning(self) -> dict[str, Any]:
        """The reasoning to save with this reply's chat entry, so a reloaded chat
        still shows it. Empty when the adapter already put it in the reply text
        (the non-streaming paths) or there was none. Saved apart from the
        content: what goes back to the model is only the content (see
        DISPLAY_ONLY_KEYS)."""
        text = (self.thinking or '').strip()
        if not text or self.thinking_embedded:
            return {}
        self.end_reasoning()
        out: dict[str, Any] = {'reasoning': text}
        if self.thinking_ms:
            out['reasoning_ms'] = self.thinking_ms
        return out

    def parse_llm_response(self):
        # Full rebuild from chunks (used at construction time).
        self.llm_response = ''.join(self.chunks)
        self._parse_structure()

    def _parse_structure(self):
        buf = self.llm_response
        if not buf:
            return
        # This runs on EVERY streamed chunk, so it must be O(1) in the common
        # case. Check the first/last chars directly instead of .strip()-ing the
        # whole growing buffer each time (that alone was O(n^2) over a stream).
        # Only a value that starts with {/[ AND ends with }/] can be complete
        # JSON; streamed prose fails the first test and streaming-in-progress
        # JSON fails the second, both without an expensive strip/json.loads.
        lead = buf[0]
        if lead.isspace():
            lead = buf.lstrip()[:1]  # rare: only pay lstrip if it actually leads with whitespace
        if lead not in ('{', '['):
            self.result = buf
            return
        tail = buf[-1]
        if tail.isspace():
            tail = buf.rstrip()[-1:]
        if tail not in ('}', ']'):
            self.result = buf
            return
        try:
            data = json.loads(buf.strip())
            if isinstance(data, dict):
                # Map JSON fields to attributes (tool_calls come from the native
                # provider path, not content).
                for key, value in data.items():
                    if key in ('tool_call', 'tool_calls') or key in _PROVIDER_FIELDS:
                        continue
                    setattr(self, key, value)
                self.result = data.get('result') or data.get('response') or self.result
            else:
                self.result = self.llm_response
        except json.JSONDecodeError:
            self.result = self.llm_response
        except Exception as e:
            logger.exception(e)
            self.result = self.llm_response

