"""Loads the library odbms names tables with, without its slow start.

odbms turns a model's class name into its table name with ``inflect``.
Importing ``inflect`` wraps 23 of its methods in typeguard's ``@typechecked``,
and each wrap re-reads and re-compiles the whole 4,000-line module: about a
second of every start (engine, task worker, CLI) spent on checks that only
confirm a class name is text. Importing it here first, with that decorator
standing aside, takes a few hundredths of a second and gives odbms the very
same module and the very same names.
"""
from __future__ import annotations

import sys


def load() -> None:
    """Import ``inflect`` without the checks. Does nothing if it is already loaded."""
    if 'inflect' in sys.modules:
        return
    try:
        import typeguard
    except Exception:  # noqa: BLE001 - odbms imports it the usual way
        return
    checked = typeguard.typechecked

    def unchecked(target=None, **_options):
        if target is None:
            return lambda inner: inner
        return target

    typeguard.typechecked = unchecked
    try:
        import inflect  # noqa: F401
    except Exception:  # noqa: BLE001 - odbms imports it the usual way and reports the problem
        sys.modules.pop('inflect', None)
    finally:
        typeguard.typechecked = checked
