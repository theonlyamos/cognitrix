"""After another device's changes land here: let the open app know."""
from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger('cognitrix.devices')

_listeners: list = []


def listen(callback) -> None:
    """``callback(tables: set[str], entries: list)``, sync or async."""
    _listeners.append(callback)


async def changed(tables: set[str], entries: list[dict[str, Any]]) -> None:
    import inspect

    for callback in list(_listeners):
        try:
            result = callback(tables, entries)
            if inspect.isawaitable(result):
                await result
        except Exception:  # noqa: BLE001
            logger.exception('A synced-changes listener failed')
