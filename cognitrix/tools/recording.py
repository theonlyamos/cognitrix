"""Record Screen: turn recording of this chat's computer work on or off, when
the person asks (cognitrix/recordings). The chat settings switch does the same."""
from __future__ import annotations

from typing import Any

from cognitrix.tools.tool import tool
from cognitrix.tools.utils import ToolOutcome


@tool(category='system', retryable=False, max_attempts=1)
async def record_screen(on: bool = True, reason: str = '', *, parent: Any | None = None):
    """Turn video recording on or off for this chat: while on, what you do on a computer (the person's
    linked browser, their PC or the sandboxed computer) is recorded and they can watch it back. Turn it on
    when the person asks, or ask for it yourself when a video of your computer work would help them (a
    long or delicate job they may want to check). Turning it on always shows the person a card to allow
    it; if they allow it, a paired computer's whole screen is recorded too, even where its own Record the
    screen switch is off. Turning it off never asks. Task runs a person started are recorded anyway.

    on: true to start recording this chat's computer work, false to stop.
    reason: when turning it on, a few words on why, shown on the card.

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
    # Turning it on came through the person's card (approval_gate 'screen_record'):
    # that also allows a paired computer's whole screen for this chat.
    session.record = bool(on)
    session.record_whole_screen = bool(on)
    await Session.update_one({'id': session.id}, {'record': bool(on), 'record_whole_screen': bool(on)})
    session.mark_saved('record', 'record_whole_screen')
    if not on:
        # Stops this turn's screen video too, not only the stored rows.
        from cognitrix import recordings
        await recordings.turned_off(str(session.id))
    return ToolOutcome.success('Recording is on for this chat.' if on else 'Recording is off for this chat.')
