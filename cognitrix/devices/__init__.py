"""Your devices: every install is a full Cognitrix, and paired devices sync.

There is no central server. Each install (the desktop app, ``pip``/``uv`` on a
VM, a home server) runs its own agents, keys and model calls. Paired devices
form one person's device group and keep each other's copies of that person's
agents, chats, projects, memory and settings in sync whenever they can reach
each other, directly: same network, Tailscale or an address typed in.

- ``identity.py``: this device's key pair and the group it belongs to.
- ``tables.py``: what syncs, table by table, and what stays on one device.
- ``engine.py``: the change log, merging, and applying other devices' changes.
- ``wire.py``: the encrypted, signed connection between two devices.
- ``pairing.py``: adding a device to the group with a short code.
- ``peers.py``: keeping connections to the other devices and syncing over them.
- ``listener.py``: the small port other devices reach this one on.
- ``service.py``: start/stop and what Settings › Devices shows.
"""
