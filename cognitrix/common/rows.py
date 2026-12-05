"""Storing a new row under an id made here."""
from __future__ import annotations

import uuid
from typing import Any


async def insert_new(row: Any) -> Any:
    """Insert ``row`` under a fresh id and return it.

    Unlike ``save`` this never updates a row that is already there, and it
    runs no save hooks.
    """
    row.id = str(uuid.uuid4())
    await type(row).insert(row.model_dump())
    return row
