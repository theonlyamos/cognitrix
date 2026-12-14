"""Record Screen: turn recording of this chat's computer work on or off, when
the person asks (cognitrix/recordings). The chat settings switch does the same."""
from __future__ import annotations

from typing import Any

from cognitrix.tools.tool import tool
from cognitrix.tools.utils import ToolOutcome


@tool(category='system', retryable=False, max_attempts=1)
async def record_screen(on: bool = True, *, parent: Any | None = None):
    """Turn video recording on or off for this chat: while on, what you do on a computer (the person's
    linked browser, their PC or the sandboxed computer) is recorded and they can watch it back. Use it
    only when the person asks you to record (or to stop). Task runs a person started are recorded anyway.

    on: true to start recording this chat's computer work, false to stop.

    Returns:
        str: Whether recording is now on.
    """
    from cognitrix.sessions.base import Session, live_session
    from cognitrix.tools.utils import current_execution_context

    session = live_session.get()
    ctx = current_execution_context()
    if session is None or not getattr(session, 'id', None):
        return ToolOutcome.failure('no_chat', 'There is no chat to record here.')
    if not ctx.user_id or str(getattr(session, 'user_id', '') or '') != str(ctx.user_id):
        return ToolOutcome.failure('not_yours', 'Only the person who owns this chat can have it recorded.')
    # The live copy (saved when the turn ends) and the stored row (read by recorders now).
    session.record = bool(on)
    await Session.update_one({'id': session.id}, {'record': bool(on)})
    session.mark_saved('record')
    if not on:
        # Stops this turn's screen video too, not only the stored rows.
        from cognitrix import recordings
        await recordings.turned_off(str(session.id))
    return ToolOutcome.success('Recording is on for this chat.' if on else 'Recording is off for this chat.')
