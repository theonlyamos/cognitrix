"""A person's own PC paired as a computer their agents can work on
(cognitrix/computer/paired).

Only the sha256 of the PC's token is stored. Folders and powers are what the
PC last reported: shown on the web, but enforced by the PC itself.

Persistence rule: ``save()`` once at pairing; later writes are partial
``update_one`` calls so a heartbeat can't undo a rename.
"""
from odbms import Model


class PairedDevice(Model):
    user_id: str
    name: str
    platform: str = ''
    """'windows' | 'macos' | 'linux' and a version, as the PC reports it."""
    token_hash: str
    folders_json: str = '[]'
    """JSON list of {path, writable}: the folders the PC shares."""
    powers: str = ''
    """Comma separated: 'files', 'commands', 'apps', 'tasks'."""
    paused: bool = False
    version: str = ''
    """The connector's Cognitrix version."""
    paired_at: str = ''
    last_seen_at: str = ''
    """Naive UTC 'YYYY-MM-DD HH:MM:SS'."""
    sign_in_sid: str = ''
    """The Sign-ins row (cognitrix/signins.py) this PC's link shows as; signing it out unpairs the PC."""
    tailnet_node: str = ''
    """The machine's name on the tailnet, when it paired through the Tailscale private address."""
    client: str = ''
    """'' for a PC; 'browser' for a browser linked with the Cognitrix extension (cognitrix/browser)."""
    sent_tasks: str = ''
    """Comma separated ids of tasks this PC handed to the web account (newest last, at most 50)."""


MODELS = (PairedDevice,)
