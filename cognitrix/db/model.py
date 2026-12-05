"""The base class of every stored Cognitrix record."""
from __future__ import annotations

from odbms import Model as _OdbmsModel


class Model(_OdbmsModel):
    """An odbms model whose id is text made on this device (a uuid).

    Paired devices each create rows and sync them, so ids can't be numbers one
    database hands out: two devices would both make row 1. References between
    rows (a chat's ``agent_id``) then mean the same thing on every device.
    """

    __id_type__ = str
