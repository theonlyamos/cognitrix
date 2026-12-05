"""Raw SQL through odbms, for statements its query builder can't express.

Statements name their parameters (``:name`` on SQLite, ``%(name)s`` on
PostgreSQL and MySQL; :func:`marker` picks the right one) and pass a dict.
PostgreSQL's driver only takes numbered parameters, so the names are numbered
here. Lists, dicts and enums are stored the way odbms stores them, and a
statement inside ``database.transaction()`` runs in that transaction.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from typing import Any

SQL_BACKENDS = ('sqlite', 'postgresql', 'mysql')

_NAMED = re.compile(r'%\((\w+)\)s')


def backend(database=None) -> str:
    """The configured backend's name ('' when there is none)."""
    return getattr(_database(database), 'dbms', '') or ''


def marker(dbms: str) -> Callable[[str], str]:
    """A function that writes the named placeholder for ``dbms``."""
    if dbms == 'sqlite':
        return lambda name: f':{name}'
    return lambda name: f'%({name})s'


def column(dbms: str, name: str) -> str:
    """A column name as ``dbms`` wants it written. MySQL reserves words that
    are ordinary column names here (``usage``), so its names are quoted."""
    return f'`{name}`' if dbms == 'mysql' else name


def _database(database=None):
    if database is not None:
        return database
    from odbms import DBMS

    return DBMS.Database


def _bind(database, statement: str, params: Mapping[str, Any] | None):
    if not params:
        return statement, None
    adapt = getattr(database, 'adapt', None) or (lambda value: value)
    values = {name: adapt(value) for name, value in params.items()}
    if getattr(database, 'dbms', '') != 'postgresql':
        return statement, values
    order: list[str] = []

    def number(match: re.Match) -> str:
        name = match.group(1)
        if name not in order:
            order.append(name)
        return f'${order.index(name) + 1}'

    statement = _NAMED.sub(number, statement)
    return statement, [values[name] for name in order]


async def fetch(statement: str, params: Mapping[str, Any] | None = None, *, database=None) -> list[dict[str, Any]]:
    """Run a statement that returns rows; each row is a dict by column name."""
    database = _database(database)
    statement, values = _bind(database, statement, params)
    rows = await database.query(statement, values)
    return [dict(row) for row in rows] if isinstance(rows, list) else []


async def run(statement: str, params: Mapping[str, Any] | None = None, *, database=None) -> int:
    """Run a statement that changes rows or the schema; returns the rows changed."""
    database = _database(database)
    statement, values = _bind(database, statement, params)
    result = await database.query(statement, values)
    return 0 if isinstance(result, list) else int(result or 0)
