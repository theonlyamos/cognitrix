"""The base class of every stored Cognitrix record."""
from __future__ import annotations

from cognitrix.db import _plural

_plural.load()  # before odbms: see _plural.py

from odbms import Model as _OdbmsModel  # noqa: E402


class Model(_OdbmsModel):
    """An odbms model whose id is text made on this device (a uuid).

    Paired devices each create rows and sync them, so ids can't be numbers one
    database hands out: two devices would both make row 1. References between
    rows (a chat's ``agent_id``) then mean the same thing on every device.
    """

    __id_type__ = str

    @classmethod
    async def find_many(cls, conditions=None, eager_load=None, skip=0, limit=None, sort=None):
        """Rows in the order they were created unless a sort is given.

        SQLite returns unsorted rows oldest first, and code written against it
        came to expect that. MySQL returns them by id (a uuid, so shuffled)
        and PostgreSQL moves a row when it is updated.
        """
        if sort is None and getattr(cls._db(), 'dbms', '') in ('postgresql', 'mysql'):
            sort = 'created_at'
        return await super().find_many(conditions, eager_load=eager_load, skip=skip, limit=limit, sort=sort)
