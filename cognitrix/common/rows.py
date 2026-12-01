"""Storing a new row with its id already set.

The base ``save`` takes any id to mean "this row exists" and only updates, and
without one it inserts a row whose id only SQLite fills in afterwards: on
PostgreSQL and MySQL the insert is refused (the id is the primary key). New
tables use ``insert_new`` so the row carries its id on every database.
"""
from __future__ import annotations

import uuid
from typing import Any


async def insert_new(row: Any) -> Any:
    """Insert ``row`` under a fresh id and return it."""
    from odbms import DBMS

    database = DBMS.Database
    if database is None:
        raise RuntimeError('Database not initialized')
    row.id = str(uuid.uuid4())
    rowid = await database.insert_one(row.table_name(), row.normalise(row.model_dump(), 'params'))
    # SQLite's insert drops string ids; put ours on the new row.
    if getattr(database, 'dbms', '') == 'sqlite' and isinstance(rowid, int):
        await database.update_one(row.table_name(), {'rowid': rowid}, {'id': str(row.id)})
    return row
