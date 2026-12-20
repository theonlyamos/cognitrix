"""Tool wrapper with retry, validation, and LLM-powered recovery."""

import html
import json
import logging
import re
from dataclasses import dataclass
from typing import Any

from cognitrix.providers.base import LLM
from cognitrix.errors import ExecutionControlError
from cognitrix.tasks.accounting import current_task_accounting
from cognitrix.tools.base import Tool

logger = logging.getLogger('cognitrix.log')


@dataclass
class ToolResult:
    """Result of tool execution."""
    success: bool
    data: Any = None
    error: str | None = None
    recovery_attempted: bool = False
    attempts: int = 1


class ResilientToolManager:
    """Wraps tools with retry and intelligent error recovery."""

    def __init__(self, llm: LLM | None = None):
        self.llm = llm

    def _sanitize_for_prompt(self, text: str) -> str:
        """Sanitize text to prevent prompt injection."""
        text = html.escape(text, quote=True)
        text = ''.join(char for char in text if ord(char) >= 32 or char in '\n\r\t')
        return text[:1000]

    async def run_tool(
        self,
        tool: Tool,
        params: dict[str, Any],
        max_retries: int = 3,
        attempt_recovery: bool = True
    ) -> ToolResult:
        """
        Execute tool with retry and optional LLM recovery.
        
        Args:
            tool: Tool to execute
            params: Tool parameters
            max_retries: Maximum retry attempts
            attempt_recovery: Whether to try LLM parameter recovery
            
        Returns:
            ToolResult with execution status
        """
        last_error = None
        current_params = params.copy()
        attempt = 0

        for attempt in range(1, max_retries + 1):
            accounting = current_task_accounting()
            if accounting is not None:
                await accounting.consume_tool_attempt(first_for_call=attempt == 1)
            try:
                # Validate parameters
                validated = await self._validate_params(tool, current_params)

                # Execute tool: on the chat's paired PC when it runs there
                # (cognitrix/computer/paired), else here.
                from cognitrix.computer.paired.turn import run_remote
                from cognitrix.file_changes import record as file_record
                # Agents that edit one folder together (swarm workers, a team
                # answering @all) take a file in turns, not the whole folder.
                from cognitrix.common import file_turns
                busy = await file_turns.before_change(tool.name, validated)
                if busy:
                    return ToolResult(success=False, error=busy, attempts=attempt)
                # Write and Edit: keep the file's text from before and after,
                # for the chat's changes view (review, accept, put back).
                watch = await file_record.before(tool, validated)
                # What a window tool really did is noted for the task step's
                # reviewer (cognitrix/tasks/evidence.py), wherever the call came
                # from: the model, Run Code, or a coding agent CLI.
                from cognitrix.tasks import evidence as step_evidence
                said, said_token = step_evidence.listen()
                # The window tools follow the agent into the person's linked browser
                # when this call takes them there (cognitrix/browser/act.py, ``route``).
                browser_token, left = await _follow_into_browser(tool.name, validated)
                if left:
                    step_evidence.heard(said, said_token)
                    return ToolResult(success=False, error=left, attempts=attempt)
                try:
                    from cognitrix.browser.act import take_page
                    take_page()   # nothing left over from an earlier call
                    # A recorded run's first window call starts its screen
                    # video, in the background (cognitrix/computer/run_video.py).
                    from cognitrix.computer import run_video
                    run_video.note_window_call(tool.name, validated)
                    # Computer actions are timed here, wherever they run
                    # (cognitrix/computer/timing.py); other tools pass through.
                    from cognitrix.computer import timing as computer_timing
                    with computer_timing.action(tool.name, validated):
                        remote_text = await run_remote(tool, validated)
                        if remote_text is None:
                            operation = tool.run(**validated)
                            if accounting is not None:
                                result = await accounting.wait_within_wall(operation)
                            else:
                                result = await operation
                    if remote_text is not None:
                        await step_evidence.note(tool.name, remote_text, said.get('effect'))
                        await file_record.after(watch, file_record.succeeded(remote_text))
                        file_turns.after_call(tool.name, validated, file_record.succeeded(remote_text))
                        return ToolResult(success=True, data=file_turns.with_notes(_with_page(tool.name, remote_text)),
                                          attempts=attempt)
                    await step_evidence.note(tool.name, result, said.get('effect'))
                finally:
                    step_evidence.heard(said, said_token)
                    if browser_token is not None:
                        from cognitrix.tools.utils import reset_execution_context
                        reset_execution_context(browser_token)
                await file_record.after(watch, file_record.succeeded(file_record.tool_text(result)))
                file_turns.after_call(tool.name, validated, file_record.succeeded(file_record.tool_text(result)))

                return ToolResult(
                    success=True,
                    # Someone waits for a file this agent holds (common/file_turns.py).
                    data=file_turns.with_notes(result),
                    attempts=attempt
                )

            except ExecutionControlError:
                raise
            except Exception as e:
                last_error = str(e)
                logger.warning(f"Tool {tool.name} attempt {attempt} failed: {e}")

                # Only retry with CORRECTED parameters from LLM recovery. Never
                # blindly re-run the same call: a non-idempotent tool (file write,
                # HTTP POST, shell command) could apply its side effect twice.
                recovered = None
                if attempt < max_retries and attempt_recovery and self.llm:
                    recovered = await self._attempt_param_recovery(
                        tool, current_params, last_error
                    )

                if recovered:
                    logger.info(f"Recovered parameters for {tool.name}; retrying with corrected args")
                    current_params = recovered
                    continue

                break

        return ToolResult(
            success=False,
            error=last_error,
            recovery_attempted=attempt_recovery,
            attempts=attempt
        )

    async def _validate_params(
        self,
        tool: Tool,
        params: dict[str, Any]
    ) -> dict[str, Any]:
        """Validate and sanitize parameters before execution."""
        validator = getattr(tool, 'validate_parameters', None)
        if callable(validator):
            return validator(params)
        return params

    async def _attempt_param_recovery(
        self,
        tool: Tool,
        original_params: dict[str, Any],
        error: str
    ) -> dict[str, Any] | None:
        """Use LLM to fix parameters based on error message."""
        if not self.llm:
            return None

        # Runtime-filled values (the calling agent, the interface, approval)
        # are not the model's to fix and are not JSON: keep them out of the
        # prompt and put them back on whatever comes back.
        # Only the tool's own internal params count: an MCP tool may have a
        # public argument that happens to be called `parent`.
        internal = set(getattr(tool, 'internal_params', None) or [])
        runtime = {k: v for k, v in original_params.items() if k in internal}
        model_params = {k: v for k, v in original_params.items() if k not in internal}

        prompt = f"""The following tool call failed. Fix the parameters.

Tool: {self._sanitize_for_prompt(tool.name)}
Description: {self._sanitize_for_prompt(tool.description)}
Original parameters: {self._sanitize_for_prompt(json.dumps(model_params, indent=2, default=str))}
Error: {self._sanitize_for_prompt(error)}

Provide corrected parameters as valid JSON only. If unrecoverable, return {{"_unrecoverable": true}}.
"""

        try:
            response = await self.llm([{'role': 'user', 'content': prompt}])

            if hasattr(response, 'llm_response'):
                response_text = response.llm_response
            else:
                response_text = str(response)

            json_match = re.search(r'\{.*\}', response_text, re.DOTALL)
            if json_match:
                recovered = json.loads(json_match.group())

                if not isinstance(recovered, dict) or recovered.get('_unrecoverable'):
                    return None

                return {**{k: v for k, v in recovered.items() if k not in internal}, **runtime}

        except ExecutionControlError:
            raise
        except Exception as e:
            logger.error(f"Parameter recovery failed: {e}")

        return None


def _with_page(tool_name: str, text: Any) -> Any:
    """A look at a tab in the person's browser comes back with the page it showed
    (title, address, picture), so the chat draws a page card under the call."""
    from cognitrix.browser.act import take_page
    page = take_page()
    if not page or not isinstance(text, str) or text.startswith('Error'):
        return text
    from cognitrix.tools.utils import ToolCallResult, ToolOutcome
    return ToolCallResult(tool_name=tool_name, content=text, outcome=ToolOutcome.success(text, page=page))


async def _follow_into_browser(tool_name: str, params: dict[str, Any]) -> Any:
    """Bind the person's linked browser to this call when the window tools are in it
    now. Returns a token for ``reset_execution_context`` (or None), and what to answer
    instead of running the call ('' to run it): it was checked as work in a browser
    tab, and the window tools have left the browser since."""
    from cognitrix.browser import act
    try:
        if act.current_offer() is None:
            return None, ''
        from cognitrix.tools.utils import current_execution_context, set_execution_context
        ctx = current_execution_context()
        if getattr(ctx, 'browser', None) or getattr(ctx, 'device', None):
            return None, ''
        device = await act.route(tool_name, params)
        if not device:
            return None, ''
        import dataclasses
        return set_execution_context(dataclasses.replace(ctx, browser=device)), ''
    except act.LeftBrowser as left:
        return None, str(left)
    except Exception:
        logger.debug('Could not route the call to the linked browser', exc_info=True)
        return None, ''
