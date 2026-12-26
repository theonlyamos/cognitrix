"""Calls from one device of the group to another, over the sync connection.

A device asks another to do something (run a chat turn, stop it, run a piece
of work) with ``service().call(device, op, args)``; the answer comes back on
the same connection. A call can also send events while it runs (a chat turn's
output), which the caller reads with the call's ``on_event`` callback.

Every device of a group is the same person's, holds all their data and has
proved its key when it connected, so a call runs as the group's owner. Only
ops registered here can be called.
"""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from cognitrix.devices.service import DeviceSync

# op(peer device id, args, send event) -> result (JSON)
Handler = Callable[[str, dict[str, Any], Callable[[dict[str, Any]], Awaitable[None]]], Awaitable[Any]]

OPS: dict[str, Handler] = {}
serving_device: ContextVar[DeviceSync | None] = ContextVar('serving_device', default=None)

# Each call can send this many events before its consumer must acknowledge one.
EVENT_WINDOW = 8


@dataclass
class PendingCall:
    # The reply or an interruption still fits after a full window of events.
    messages: asyncio.Queue = field(default_factory=lambda: asyncio.Queue(maxsize=EVENT_WINDOW + 1))
    delivering: asyncio.Future | None = None
    replied: bool = False
    disconnected: bool = False


@dataclass
class ServingCall:
    task: asyncio.Task
    credits: asyncio.BoundedSemaphore


class CallError(Exception):
    """A call that couldn't be made or that failed on the other device.
    ``offline`` means no request was sent; ``interrupted`` means the peer
    may already have acted on it."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


# A chat turn run here for another device: its history syncs back before the reply.
TURN_OPS = frozenset({'chat_turn', 'chat_turn_media', 'chat_turn_folders', 'chat_turn_media_folders'})


def op(name: str) -> Callable[[Handler], Handler]:
    def register(fn: Handler) -> Handler:
        OPS[name] = fn
        return fn

    return register


def load() -> None:
    """Register the ops other modules provide."""
    from cognitrix.devices import blobs, computer, files, folders, handoff, inbox, turns  # noqa: F401
