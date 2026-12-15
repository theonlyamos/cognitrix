"""The base class of every stored Cognitrix record."""
from __future__ import annotations

from cognitrix.db import _plural

_plural.load()  # before odbms: see _plural.py

from odbms import Model as _OdbmsModel  # noqa: E402


def stored_true(value) -> bool:
    """A yes/no column as a database holds it (1, true, 'true', ...), for ``find_columns`` rows."""
    if isinstance(value, str):
        return value.strip().lower() in ('1', 'true', 't', 'yes')
    return bool(value)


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

    @classmethod
    async def find_columns(cls, conditions=None, columns=('id',), skip=0, limit=None, sort=None) -> list[dict]:
        """Only the named columns of the matching rows, as plain dicts.

        For lists and counts over rows that carry something big (a chat row
        holds its whole conversation): ``find`` reads and parses every column
        of every row, which for a few hundred chats is megabytes of text to
        answer "how many, and when did one last change". Values come back as
        stored (times as text, JSON columns undecoded), with ``id`` always
        present under that name. ``sort=()`` asks for no order at all, for
        counts and checks where the database need not sort.
        """
        database = cls._db()
        mongo = getattr(database, 'dbms', '') == 'mongodb'
        wanted = list(dict.fromkeys(['id', *columns]))
        if sort is None and getattr(database, 'dbms', '') in ('postgresql', 'mysql'):
            sort = 'created_at'
        # MongoDB keeps the id as _id. An empty projection would read whole
        # documents (a chat's entire conversation), so _id is always named.
        projection = ['_id' if c == 'id' else c for c in wanted] if mongo else wanted
        rows = await database.find(
            cls.table_name(), cls.normalise(conditions or {}, 'params'), skip=skip, limit=limit,
            sort=cls._sort(sort) if sort != () else None, projection=projection,
        )
        out = []
        for row in rows:
            row = dict(row)
            if '_id' in row:
                row['id'] = str(row.pop('_id'))
            out.append({name: row.get(name) for name in wanted})
        return out

