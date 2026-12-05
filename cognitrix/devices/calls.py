"""Calls from one device of the group to another, over the sync connection.

A device asks another to do something (run a chat turn, stop it, run a piece
of work) with ``service().call(device, op, args)``; the answer comes back on
the same connection. A call can also send events while it runs (a chat turn's
output), which the caller reads with ``service().stream(...)``.

Every device of a group is the same person's, holds all their data and has
proved its key when it connected, so a call runs as the group's owner. Only
ops registered here can be called.
"""
from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

# op(peer device id, args, send event) -> result (JSON)
Handler = Callable[[str, dict[str, Any], Callable[[dict[str, Any]], Awaitable[None]]], Awaitable[Any]]

OPS: dict[str, Handler] = {}


class CallError(Exception):
    """A call that couldn't be made or that failed on the other device.
    ``code``: offline, timeout, unknown, refused, failed."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def op(name: str) -> Callable[[Handler], Handler]:
    def register(fn: Handler) -> Handler:
        OPS[name] = fn
        return fn

    return register


def load() -> None:
    """Register the ops other modules provide."""
    from cognitrix.devices import files, turns  # noqa: F401
