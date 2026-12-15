"""Modules that are imported when they are first used, not at start.

A few libraries take a long time to import (the OpenAI and MCP SDKs load
hundreds of modules each) and nothing needs them until the first model call
or the first connection to a server. ``lazy_module`` stands in for one: the
name reads and behaves like the module, and the real import happens on first
attribute access. ``cognitrix.common.warmup`` imports them in the background
right after the engine starts, so the first chat doesn't wait for them either.
"""
from __future__ import annotations

import importlib
from typing import Any

# Names of the stand-ins that have been used in this process: something read
# or set an attribute through them. The warm-up imports these modules ahead of
# time, so being in ``sys.modules`` doesn't say anything was used; this does,
# and ``cognitrix.common.warmup`` keeps only those for the next start.
_used: set[str] = set()


def used_names() -> frozenset[str]:
    """The modules used through a ``lazy_module`` stand-in so far."""
    return frozenset(_used)


class LazyModule:
    """Stands in for a module until something reads or sets an attribute on it."""

    __slots__ = ('_lazy_name', '_lazy_module')

    def __init__(self, name: str):
        object.__setattr__(self, '_lazy_name', name)
        object.__setattr__(self, '_lazy_module', None)

    def _load(self):
        module = object.__getattribute__(self, '_lazy_module')
        if module is None:
            name = object.__getattribute__(self, '_lazy_name')
            module = importlib.import_module(name)
            object.__setattr__(self, '_lazy_module', module)
            _used.add(name)
        return module

    def __getattr__(self, item: str) -> Any:
        return getattr(self._load(), item)

    def __setattr__(self, item: str, value: Any) -> None:
        setattr(self._load(), item, value)

    def __delattr__(self, item: str) -> None:
        delattr(self._load(), item)

    def __dir__(self):
        return dir(self._load())

    def __repr__(self) -> str:
        name = object.__getattribute__(self, '_lazy_name')
        loaded = object.__getattribute__(self, '_lazy_module') is not None
        return f'<lazy module {name!r}{"" if loaded else " (not loaded yet)"}>'


def lazy_module(name: str) -> Any:
    """A stand-in for ``import name`` that imports on first use."""
    return LazyModule(name)
