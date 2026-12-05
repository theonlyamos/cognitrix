"""A provider key of Settings › Models and keys, shared with the person's
other devices (cognitrix/devices/provider_keys.py).

The keys themselves live in ``provider_keys.json`` (providers/saved_keys.py);
this row is how one travels to the device group. ``secret`` is sealed with
this install's secret box like any saved value, and with the group key on
its way to another device (devices/sealed.py).
"""
from cognitrix.db import Model


class SharedProviderKey(Model):
    owner_id: str
    provider: str
    """openai, anthropic, ...: one row per provider."""
    secret: str = ''
