"""Limits that come from who started a turn, kept for the chats it starts.

A turn from a chat app, email, a shared chat or a public link (its
``web_turn_ctx`` origin), or one made with an API key, may not do what only
the person themselves may do, such as managing their paired computers
(cognitrix/tools/paired.py). An agent in such a turn can start another chat,
which runs later in a fresh context as the owner. The limit goes with it:
``Session.caller_limit`` is saved on the chat a limited turn ran in and on
every chat it starts (``agent_chats.create_chat``), and the background runner
puts it back in the turn (``web_turn_ctx['caller_limit']``) for its first
turn, follow-ups, reports and resumptions.

A turn the person runs themselves in the app carries no limit, even in such a
chat: then it is the person asking.
"""
from __future__ import annotations

from typing import Any

# web_turn_ctx origins of turns that didn't come from the person in their own app.
OUTSIDE_ORIGINS = ('channel:', 'email:', 'shared-chat:', 'public:')
API_KEY = 'api_key:'


def of_turn(tool_context: Any = None) -> str:
    """The running turn's limit: '' for the person themselves, else where it came from."""
    try:
        from cognitrix.safety.approval_gate import web_turn_ctx
        ctx = web_turn_ctx.get(None) or {}
    except Exception:
        ctx = {}
    inherited = str(ctx.get('caller_limit') or '')
    if inherited:
        return inherited
    origin = str(ctx.get('origin') or '')
    if origin.startswith(OUTSIDE_ORIGINS):
        return origin
    if tool_context is None:
        from cognitrix.tools.utils import current_execution_context
        tool_context = current_execution_context()
    key = getattr(tool_context, 'api_key_id', None)
    return f'{API_KEY}{key}' if key else ''
