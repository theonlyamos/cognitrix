"""Per-user voice input settings: which speech-to-text provider and model to
use, plus API keys the user pasted for providers the server has no key for.

Kept out of the ``User`` row on purpose: login returns ``user.json()``, and the
keys must never go back to the browser.

Persistence rule: instance ``save()`` once at creation, ``update_one`` after.
"""
from cognitrix.db import Model


class VoiceSettings(Model):
    __table_name__ = 'voice_settings'
    user_id: str
    provider: str = ''
    model: str = ''
    api_keys: str = ''
    """JSON object of provider id -> API key the user pasted, encrypted
    (``cognitrix.common.secret_box``)."""


class FishVoice(Model):
    """A Fish Audio voice someone made in Cognitrix (Settings, Voice, Your own
    voice). On a key the whole server shares, the voices are private to the
    person who made them: only they see, use and delete them."""
    user_id: str
    voice_id: str
    account: str = ''
    """The Fish account it was made on (the model's author), when Fish says."""
    shared: bool = False
    """Made with the key the whole server shares (an admin can then manage it)."""
    title: str = ''
    state: str = ''
    created_at: str = ''
