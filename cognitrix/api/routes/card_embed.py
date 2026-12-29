"""Sandboxed frame host route for interactive card embeds.

Served as an independent HTML response with its own restrictive
Content-Security-Policy (``sandbox allow-scripts``, ``script-src 'unsafe-inline'``,
``connect-src 'none'``) so embeds do not inherit the SPA's ``script-src 'self'``.
"""
from __future__ import annotations

from fastapi import APIRouter
from fastapi.responses import HTMLResponse

from cognitrix.cards import embed_frame

card_embed_frame_api = APIRouter()


@card_embed_frame_api.get('/card-embed-frame', include_in_schema=False)
async def card_embed_frame() -> HTMLResponse:
    return HTMLResponse(
        embed_frame.render_shell(),
        headers={
            'Content-Security-Policy': embed_frame.card_embed_csp(),
            'Cache-Control': 'private, max-age=300',
            'X-Content-Type-Options': 'nosniff',
            'Referrer-Policy': 'no-referrer',
        },
    )
