---
name: cloud-computer-tailscale
description: >
  Set up a cloud machine (a KVM VPS, a Fly Sprite, any Linux VM) as a computer for agents over Tailscale:
  join it to the tailnet, install Cognitrix, add it to the person's device group with `cognitrix pair`,
  keep it running as a service and lend it as a computer, and optionally also add it as a tailnet device
  for approved admin commands. Use when the person wants their agents to work on a cloud computer or VPS.
args:
  - name: machine
    description: The machine to set up (provider, plan, OS), in the person's words
    required: false
    default: not named yet (ask which provider and Linux distribution)
tags: [tailscale, tailnet, vps, cloud, vm, pair, computer, devices, ssh]
category: setup
version: "2.0.0"
author: cognitrix
safety:
  risk-level: low
---

# A cloud computer for agents, over Tailscale

The machine: $(arg machine).

The main path is the **device group**: the machine runs its own Cognitrix and joins the person's group
with `cognitrix pair`, over the tailnet. It then syncs with their other devices and, once the person
lends it (Settings › Devices › Use this device as a computer, on the machine), agents on their other
devices pick it in the chat box's computer chip and work in the folders shared there. Nothing is lent
until the person allows it on the machine. Neither side needs a public address: devices reach each other
over the tailnet on port 48215.

The optional extra is **adding it as a tailnet device** (Settings › Tailscale › Devices agents may use):
agents run single shell commands on it over SSH, and the person approves every one. That suits rare
admin jobs, not everyday work. Both can be set up on the same machine.

This has not been tried on a real tailnet or a real cloud VM yet. Say so, and check each step's result
instead of assuming it worked.

## How to help

- Most steps run on the person's machine or in Tailscale's admin page, which you can't reach. Give them
  one step at a time with the exact command, ask what it printed, and fix problems from the output.
- If the machine is already a tailnet device you may use (List Tailnet Devices shows it), you can run
  the non-interactive setup commands yourself with Run On Tailnet Device. Each one asks the person
  first. Pairing is always the person's to do: they type the code, and both devices show a check number
  they compare. Never ask for passwords, Tailscale keys or pairing codes in the chat: the person types
  them on the machine.
- **Manage Paired Computers** shows the computers agents can use (`list`, a lent device has a `dev:` id
  and shows only while it is online) and the person's device group; `pair_steps` sums up these steps.
- Ask only what changes the steps: which Linux distribution, and whether agents should use apps on its
  screen.

## 1. The machine

1. **Make the machine.** A Linux VM that stays running, with Python 3.11 to 3.13, git and the tools the
   agents will need. Tailscale must be able to make its network device: check that `/dev/net/tun`
   exists. If Tailscale can only run in userspace networking mode (common inside containers), devices
   can't reach each other through it.
2. **Make a user for the agents**, for example `sudo adduser --disabled-password cognitrix`. Agents'
   commands run as the user Cognitrix runs as and can reach whatever that user can, so don't run it as
   root and don't give this user sudo.
3. **Install Tailscale and join the tailnet:**
   ```
   curl -fsSL https://tailscale.com/install.sh | sh
   sudo tailscale up
   ```
   Two ways to sign it in to the person's tailnet:
   - **Login link** (easiest for one machine): `tailscale up` prints a link. The person opens it in any
     browser where they are signed in to Tailscale and approves the machine.
   - **Auth key** (for scripts or machines that get rebuilt): the person makes a one-time key in
     Tailscale's admin page (Settings › Keys) and runs `sudo tailscale up --auth-key=tskey-...` on the
     machine. They should type it there, not paste it in the chat.

   A machine signed in as a person has a key that expires (180 days by default): for a server, turn
   off key expiry for it in Tailscale's admin page, or join it with a tag. If the tailnet policy is not
   "allow all", it must let the person's devices and this machine reach each other on port 48215.
4. **Install Cognitrix** as the agents' user: `pip install --user cognitrix` or
   `uv tool install cognitrix`.
5. **Make its account.** Run `cognitrix --ui web` once as that user, open `http://<machine>:8000` from a
   device on the tailnet, and sign up (the first account is the owner). Then stop it with Ctrl+C.

## 2. Join the device group

Pairing needs Cognitrix stopped on the machine (it uses the sync port itself while it runs).

1. On a device already in the person's group, they open **Settings › Devices › Show a pairing code**
   (it lasts 10 minutes and works once), or run `cognitrix pair` in a terminal there while Cognitrix
   isn't running. It shows the code and the addresses to use; pick the tailnet one
   (`<device>.<tailnet>.ts.net:48215` or its `100.x` address).
2. On the machine, as the agents' user (`sudo -iu cognitrix`), the person runs:
   ```
   cognitrix pair <address>:48215 XXXX-XXXX
   ```
   Add `--fresh` to replace what is on the machine with the group's (a new machine has nothing to keep,
   so either works).
3. Both devices show a four-digit check number. If they match, the person presses **Allow** on the
   first device (or answers `y` where `cognitrix pair` shows the code).

`cognitrix pair --status` on the machine shows the device and its group.

## 3. Keep it running

Once paired, start Cognitrix as usual and it keeps syncing. Run it as a service so it survives reboots.
With systemd, as root, write `/etc/systemd/system/cognitrix.service` (use the path `which cognitrix`
prints for that user):

```
[Unit]
Description=Cognitrix
After=network-online.target tailscaled.service
Wants=network-online.target

[Service]
User=cognitrix
ExecStart=/home/cognitrix/.local/bin/cognitrix --ui web
Restart=always
RestartSec=15

[Install]
WantedBy=multi-user.target
```

Then `sudo systemctl daemon-reload && sudo systemctl enable --now cognitrix` and check with
`journalctl -u cognitrix -f`. Tailscale's installer already runs `tailscaled` as a service. Without
systemd, run it in tmux. Set `COGNITRIX_LISTEN_LOCAL=1` in the service if its web page should only be
reachable from the machine itself.

## 4. Lend it

On the machine's own Cognitrix (`http://<machine>:8000`), the person opens **Settings › Devices › Use
this device as a computer**:

- share one or more folders (each one can change, or read only); make them first as the agents' user,
  for example `mkdir -p ~/work`;
- switch on **Files**, **Commands** (each command still asks the person in the chat) and, if wanted,
  **Apps on this screen**. A terminal is never lent.

## 5. Use it

The person picks the machine with the computer chip in the chat box on any of their devices; the sandbox
stays the default. Agents can use it by themselves too: Start Chat with `computer` set to the machine's
name starts a chat that works there and reports back, and Manage Paired Computers `use` switches the
current chat to it from the next turn. The machine's own folders and switches still apply.

To check it works, start a chat on it that runs something harmless, like `uname -a` and `df -h` in a
shared folder.

- **Offline:** the machine is a computer only while it is online and connected to the device the chat
  runs on. A machine that sleeps when idle (a Fly Sprite and similar) disappears from the chip while it
  sleeps, and nothing from Cognitrix wakes it.
- **Headless is fine** for files and commands. Apps need an X11 desktop session with `DISPLAY` set;
  Wayland doesn't work. On a VM without a screen, run a virtual one, for example Xvfb with a small window
  manager, and start Cognitrix with `DISPLAY=:99` in the service. Apps on a virtual screen are untested.
- Write and Edit by agents can be undone from the chat's side panel; changes made by commands can't.

## Optional: also a tailnet device

For occasional admin jobs (updates, restarts, looking at logs), the same machine can be added under
**Settings › Tailscale › Devices agents may use**. An admin picks whose agents may use devices, presses
**Allow** on the machine and types the login names agents may use, then adds List Tailnet Devices and
Run On Tailnet Device to the agents that need them. Every command is approved by a person, whatever the
agent's settings; **Always allow** only remembers the start of a command for that login on that machine.

- Sign-in is either **Tailscale SSH** (`sudo tailscale set --ssh` on the machine, plus an `ssh` rule in
  the tailnet policy letting the server in as that login; a tagged server can only reach tagged
  machines this way) or **this server's SSH key** (copy the key from Settings into that login's
  `~/.ssh/authorized_keys`).
- When both are set up, give SSH its own login, not Cognitrix's user, with only the rights those admin
  jobs need, and limit it in the tailnet policy to this server as source and this machine as
  destination. Never let it log in as root.
- Agents get no folder limits, file tools, screen or undo this way, only single commands.

## When it doesn't work

- `cognitrix pair` says the port is in use: Cognitrix is running on the machine. Stop it (or the
  service) and pair again, or pair in its Settings › Devices.
- `Connection refused` / timeouts: `tailscale status` on both sides, `tailscale ping <device>`, the
  tailnet policy (port 48215), and that Cognitrix runs on the device showing the code.
- The code is refused: it expired or was used. Show a new one.
- The machine isn't in the computer chip: it lends nothing until a folder is shared and a switch is on
  there, and it shows only while it is online and syncing with the device the chat runs on.
