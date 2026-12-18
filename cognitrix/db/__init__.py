"""Cognitrix's database layer on top of odbms."""
# isort: skip_file
# The model module goes first: it loads odbms the quick way (db/_plural.py).
from cognitrix.db.model import Model

from odbms import DBMS  # noqa: E402

__all__ = ['DBMS', 'Model']
