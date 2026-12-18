"""A quicker way to send a big answer that is already plain data.

When a route returns a list or dict, FastAPI first walks every value of it in
Python to make sure it can be written as JSON, then writes it. For the agents
list (most of a megabyte once a few agents have every tool) or a long chat
list, that walk took as long as everything else the route did. ``json_response``
writes the JSON straight away and only asks FastAPI about values the JSON
writer doesn't know (a datetime, an enum, a model), so the answer is the same.
"""
from __future__ import annotations

import json
from typing import Any

from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse, Response


def json_response(data: Any, status_code: int = 200) -> Response:
    try:
        body = json.dumps(
            data, ensure_ascii=False, allow_nan=False, separators=(',', ':'), default=jsonable_encoder,
        ).encode('utf-8')
    except (TypeError, ValueError):
        # Something only the slower walk handles (a key that isn't text, say).
        return JSONResponse(jsonable_encoder(data), status_code=status_code)
    return Response(content=body, status_code=status_code, media_type='application/json')
