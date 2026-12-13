---
name: cloud-computer-tailscale
description: >
  Set up a cloud machine (a KVM VPS, a Fly Sprite, any Linux VM) as a computer for agents over Tailscale:
  join it to the tailnet, install Cognitrix's engine (the Linux engine download or the desktop app's
  package), add it to the person's device group with `cognitrix-engine pair`, keep it running as a service
  and lend it as a computer, give it Chrome on a virtual screen for agents to browse with, and optionally
  also add it as a tailnet device for approved admin commands. Use when the person wants their agents to
  work on a cloud computer or VPS.
args:
  - name: machine
    description: The machine to set up (provider, plan, OS), in the person's words
    required: false
    default: not named yet (ask which provider and Linux distribution)
tags: [tailscale, tailnet, vps, cloud, vm, pair, computer, devices, ssh]
category: setup
version: "3.7.0"
author: cognitrix
safety:
  risk-level: low
---

# A cloud computer for agents, over Tailscale

The machine: $(arg machine).

The main path is the **device group**: the machine runs its own Cognitrix (the engine, which needs no
screen or Python) and joins the person's group with `cognitrix-engine pair`, over the tailnet. It then
syncs with their other devices and, once the person lends it (Settings › Devices › Use this device as a
computer, on the machine), agents on their other devices pick it in the chat box's computer chip and work
in the folders shared there. Nothing is lent until the person allows it on the machine. Neither side needs
a public address: devices reach each other over the tailnet on port 48215.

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
- Ask only what changes the steps: which Linux distribution, and whether agents should browse there
  (section 6: set it up unless the person says they won't).

## 1. The machine

1. **Make the machine.** A 64-bit Linux VM (x86_64 or arm64) that stays running, with git and the tools
   the agents will need. The engine download runs on glibc 2.28 or newer: Ubuntu 20.04+, Debian 10+,
   RHEL/Rocky/Alma 8+, Fedora, Amazon Linux 2023. Tailscale must be able to make its network device:
   check that `/dev/net/tun` exists. If Tailscale can only run in userspace networking mode (common
   inside containers), devices can't reach each other through it.
2. **Make a user for the agents**, for example `sudo adduser --disabled-password cognitrix`. Agents'
   commands run as the user Cognitrix runs as and can reach whatever that user can, so don't run it as
   root and don't give this user sudo.
3. **Install Tailscale and join the tailnet.** First check the person has a tailnet with their other
   devices on it (the ones this machine will pair with, at least the one that shows the pairing code in
   section 2). If they don't:
   - **No tailnet yet:** they sign up at https://login.tailscale.com/start with a Google, Microsoft,
     GitHub or Apple account (the free plan is enough). The first device they sign in makes the tailnet.
   - **A device not on it yet:** they install Tailscale there (https://tailscale.com/download: Windows,
     macOS, Linux, iOS, Android) and sign in with the same account. On Linux that is the same two lines
     as below.
   - Check on that device with `tailscale status` (or the Tailscale app): it lists the devices in the
     tailnet. The machine shows up there once it joins.

   Then on the machine:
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

   Check with `tailscale status` on the machine (the person's devices are listed) and
   `tailscale ping <device>` to one of them; `tailscale ip -4` prints the machine's `100.x` address.

   A machine signed in as a person has a key that expires (180 days by default): for a server, turn
   off key expiry for it in Tailscale's admin page, or join it with a tag. If the tailnet policy is not
   "allow all", it must let the person's devices and this machine reach each other on port 48215, and
   reach the machine's web page (port 8000 below). Tailscale SSH (optional, at the end) also needs port
   22 from the devices that log in.
4. **Install Cognitrix's engine** from the latest release on GitHub
   (https://github.com/theonlyamos/cognitrix/releases/latest). Two ways; both give the same
   `cognitrix-engine`, which needs no screen and no Python.
   - **The engine on its own** (best for a server, any distribution above):
     ```
     arch=$(uname -m)   # x86_64 or aarch64
     cd /tmp && curl -fsSL https://api.github.com/repos/theonlyamos/cognitrix/releases/latest \
       | grep -o "https://[^\"]*-linux-${arch}\.tar\.gz" | head -n1 | xargs curl -fLO
     sudo rm -rf /opt/cognitrix-engine && sudo tar -C /opt -xzf cognitrix-engine-*-linux-${arch}.tar.gz
     sudo ln -sf /opt/cognitrix-engine/cognitrix-engine /usr/local/bin/cognitrix-engine
     ```
   - **The desktop app's package**, only if the person also wants the app's own window on this machine
     ("The app window" in section 6). It pulls in GTK and WebKitGTK 4.1 (a few hundred MB), so it needs
     Ubuntu 22.04+, Debian 12 or Fedora.
     Ubuntu or Debian:
     ```
     arch=$(dpkg --print-architecture)   # amd64 or arm64
     cd /tmp && curl -fsSL https://api.github.com/repos/theonlyamos/cognitrix/releases/latest \
       | grep -o "https://[^\"]*_${arch}\.deb" | head -n1 | xargs curl -fLO
     sudo apt install -y ./Cognitrix_*_${arch}.deb
     ```
     Fedora: the same with `arch=$(uname -m)`, the pattern `"https://[^\"]*\.${arch}\.rpm"` and
     `sudo dnf install -y ./Cognitrix-*.${arch}.rpm`. The engine is then at
     `/usr/lib/Cognitrix/engine/cognitrix-engine`; give it the same short name:
     `sudo ln -sf /usr/lib/Cognitrix/engine/cognitrix-engine /usr/local/bin/cognitrix-engine`.

   Then delete the download and anything unpacked from it (`rm -rf /tmp/cognitrix-engine-*.tar.gz
   /tmp/Cognitrix_*.deb /tmp/Cognitrix-*.rpm`, plus any folder you extracted a package into). On many
   distributions `/tmp` is kept in RAM (`df -h /tmp` shows `tmpfs`), so leftovers there take memory
   away from the engine. On a 2 GB machine, a forgotten .deb and its unpacked copy (~900 MB) were enough
   to get the engine killed over and over.

   With the GitHub CLI signed in, `gh release download -R theonlyamos/cognitrix -p '<pattern>'` fetches
   the same files. Check it with `cognitrix-engine pair --help`. If the release has no engine download
   for this machine, or it says `invalid choice: 'pair'`, that release is too old: install the Python
   package instead, as the agents' user (`uv tool install cognitrix`, Python 3.11 to 3.13), and use
   `cognitrix pair` and `cognitrix --ui web` wherever this says `cognitrix-engine pair` and
   `cognitrix-engine engine`.

   Updating: `sudo cognitrix-engine update` installs the newest release (it checks the download, swaps the
   folder or installs the package, and restarts the service from section 3); `--check` only looks. For
   daily updates, the person can opt in with `sudo cognitrix-engine update --auto on` (a systemd timer;
   `--auto off` stops it). Engines before 0.7.26 lack the command: run the same install again once and
   restart the service. With the Python package it is `cognitrix update`, as the agents' user. See
   docs/updating.md. The desktop app's own updater isn't used here.
5. **Install the agents' tools.** Not optional: the machine gets the same tools agents have on their
   sandbox computer (sandbox/desktop/Dockerfile), so the same work runs the same way here. As root:
   - Ubuntu or Debian:
     ```
     sudo apt-get update && sudo apt-get install -y ca-certificates curl gnupg
     curl -fsSL https://deb.nodesource.com/setup_22.x | sudo bash -
     sudo apt-get install -y nodejs python3 python3-venv python3-pip python3-dev build-essential pkg-config \
       git sqlite3 ffmpeg ripgrep jq less zip unzip file openssh-client procps xterm xdg-utils \
       fonts-dejavu-core fonts-liberation
     # GitHub CLI (gh), from GitHub's own apt repo. The key goes to a temporary file first and
     # replaces the live one only if it downloaded and reads as a key.
     key=$(mktemp)
     curl -fsSL -o "$key" https://cli.github.com/packages/githubcli-archive-keyring.gpg \
       && gpg --show-keys "$key" \
       && sudo install -D -m 644 "$key" /etc/apt/keyrings/githubcli-archive-keyring.gpg
     rm -f "$key"
     echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/githubcli-archive-keyring.gpg] https://cli.github.com/packages stable main" \
       | sudo tee /etc/apt/sources.list.d/github-cli.list >/dev/null
     sudo apt-get update && sudo apt-get install -y gh
     ```
   - Fedora (RHEL-like: EPEL first, and ffmpeg from RPM Fusion):
     ```
     curl -fsSL https://rpm.nodesource.com/setup_22.x | sudo bash -
     sudo dnf install -y nodejs python3 python3-pip python3-devel gcc gcc-c++ make pkgconf-pkg-config \
       git sqlite ffmpeg-free ripgrep jq less zip unzip file openssh-clients procps-ng xterm xdg-utils \
       dejavu-sans-fonts liberation-fonts gh
     ```
     Fedora ships `gh` itself. On RHEL-like systems without it, drop `gh` from that line, run it, then
     add GitHub's repo (the config-manager command comes from a plugin package that minimal images
     lack) and install it:
     ```
     # dnf 4 (RHEL/Rocky/Alma 8-9, Amazon Linux 2023):
     sudo dnf install -y 'dnf-command(config-manager)'
     sudo dnf config-manager --add-repo https://cli.github.com/packages/rpm/gh-cli.repo
     # dnf 5 (Fedora 41+): sudo dnf install -y dnf5-plugins
     #   sudo dnf config-manager addrepo --from-repofile=https://cli.github.com/packages/rpm/gh-cli.repo
     sudo dnf install -y gh --repo gh-cli
     ```
   Then, on both, pnpm and yarn, uv, and the coding agent CLIs the Coding Agent tool runs (Claude Code,
   Codex and Antigravity CLI):
   ```
   sudo corepack enable
   sudo npm install -g --no-fund --no-audit @anthropic-ai/claude-code @openai/codex
   curl -LsSf https://astral.sh/uv/install.sh | sudo env UV_INSTALL_DIR=/usr/local/bin UV_NO_MODIFY_PATH=1 sh
   curl -fsSL https://antigravity.google/cli/install.sh | sudo bash -s -- --dir /usr/local/bin
   ```
   Check with `node --version` (22 or newer), `uv --version`, `claude --version`, `codex --version`,
   `agy --version` and `gh --version`. The CLIs sign in with the person's own keys or plans, typed on
   the machine as the agents' user, never in the chat.

   **Signing gh in is optional**, and a separate choice from installing it. Explain before it happens:
   a sign-in on this machine belongs to the agents' user, so every agent's command there can use it,
   for every repository that GitHub account can reach, until it is revoked. On a server with no
   keyring, gh keeps the token in plain text in `~/.config/gh/hosts.yml` (`gh auth status` says where
   it went). So suggest a dedicated identity with the least access: a fine-grained personal access
   token limited to the repositories the agents need (or a separate machine account), not the
   person's own full login. If they go ahead, as the agents' user (`sudo -iu cognitrix`) they run
   `gh auth login` and paste that token at its prompt on the machine, then `gh auth setup-git` so
   git pushes use it too. Never ask for the token, or `gh auth token`'s output, in the chat. To
   revoke: `gh auth logout` on the machine and delete the token on GitHub (Settings › Developer
   settings › Personal access tokens). To
   update them later, run the `npm install -g`, uv and Antigravity lines again (gh updates with the
   system's packages). Other toolchains (Go, Rust, Java) install into the agents' home folder
   without root, as on the sandbox. A browser comes in section 6 (Chrome).
6. **Make its account.** As the agents' user (`sudo -iu cognitrix`), start the engine once on the
   machine's tailnet address:
   ```
   ip=$(tailscale ip -4 | head -n1); [ -n "$ip" ] && cognitrix-engine engine --host "$ip" --port 8000
   ```
   Serve it over HTTPS first (section 3, "HTTPS for the web page"), then open
   `https://<machine>.<tailnet>.ts.net` from a device on the tailnet and sign up (the first account is the
   owner). Then stop it with Ctrl+C. Never start it with `--host 0.0.0.0` on a cloud machine: its web
   page would be open to the internet on the machine's public address, the first person to sign up there
   owns it, and its agents run commands on the machine.

## 2. Join the device group

Pairing works whether Cognitrix runs on the machine or not: a running engine (the service in step 3)
does the pairing itself when `cognitrix-engine pair` runs as the same user. Older engines can't be
asked: stop the service first there.

1. On a device already in the person's group, they open **Settings › Devices › Show a pairing code**
   (it lasts 10 minutes and works once), or run `cognitrix pair` in a terminal there. It shows the code and the addresses to use; pick the tailnet one
   (`<device>.<tailnet>.ts.net:48215` or its `100.x` address).
2. On the machine, as the agents' user, the person runs:
   ```
   cognitrix-engine pair <address> XXXX-XXXX
   ```
   with the address exactly as the first device shows it (it already ends in `:48215`).
   Add `--fresh` to replace what is on the machine with the group's (a new machine has nothing to keep,
   so either works).
3. Both devices show a four-digit check number. If they match, the person presses **Allow** on the
   first device (or answers `y` where `cognitrix pair` shows the code).

`cognitrix-engine pair --status` on the machine shows the device and its group.
`cognitrix-engine pair --leave` takes it out of the group again (a stale group, or to join another).

## 3. Keep it running

Once paired, start Cognitrix and it keeps syncing. Run it as a service so it survives reboots. With
systemd, as root, write `/etc/systemd/system/cognitrix.service`:

```
[Unit]
Description=Cognitrix
After=network-online.target tailscaled.service
Wants=network-online.target

[Service]
User=cognitrix
ExecStart=/bin/sh -c 'ip=$(tailscale ip -4 | head -n1); [ -n "$ip" ] || exit 1; exec env COGNITRIX_DEVICES_HOST="$ip" /usr/local/bin/cognitrix-engine engine --host "$ip" --port 8000'
Restart=always
RestartSec=15

[Install]
WantedBy=multi-user.target
```

Then `sudo systemctl daemon-reload && sudo systemctl enable --now cognitrix` and check with
`journalctl -u cognitrix -f`. Tailscale's installer already runs `tailscaled` as a service. Without
systemd, run it in tmux with the command from step 1.6.

The web page (8000) and the sync port (48215, `COGNITRIX_DEVICES_HOST`) listen on the machine's tailnet
address only, so neither is on its public address. The service stops (and retries) while the machine has
no tailnet address, rather than fall back to every address. Use `--host 127.0.0.1` if the web page should
only be reachable from the machine itself; syncing doesn't need the web page.

**HTTPS for the web page.** Over plain `http://<machine>:8000` or `http://100.x.y.z:8000`, the browser
doesn't treat the page as a secure context. Browser features the app needs, such as
`crypto.randomUUID` and the clipboard, are missing there, so the app crashes after loading and shows a
blank dark page. Let Tailscale serve the page over HTTPS. The person needs MagicDNS and **HTTPS
Certificates** turned on in Tailscale's admin page (DNS). Then, as root on the machine:

```
sudo tailscale serve --bg "http://$(tailscale ip -4 | head -n1):8000"
tailscale serve status
```

Point the proxy at the tailnet address, not `--bg 8000`. The shortcut proxies to `127.0.0.1:8000`,
where the engine doesn't listen, so the page returns a 502. If the engine runs with `--host 127.0.0.1`,
use `http://127.0.0.1:8000` instead. The setting survives reboots. The page is then at
`https://<machine>.<tailnet>.ts.net`, on the tailnet only (not Funnel). To turn it off, run
`sudo tailscale serve --https=443 off`.

**Memory.** On a machine with 2 GB of RAM or less, add swap so a spike doesn't get the engine killed:

```
sudo fallocate -l 2G /swapfile && sudo chmod 600 /swapfile && sudo mkswap /swapfile && sudo swapon /swapfile
echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab
```

The swap works right away, with no reboot or restart needed.

(With the Python package, the command is the path `which cognitrix` prints for that user, plus
` --ui web`. That one listens on every address, so first make sure the provider's firewall, or the
machine's, lets port 8000 in from the tailnet only, the `tailscale0` interface.)

## 4. Lend it

On the machine's own Cognitrix (`http://<machine>:8000`), the person opens **Settings › Devices › Use
this device as a computer**:

- share one or more folders (each one can change, or read only); make them first as the agents' user,
  for example `mkdir -p ~/work`;
- switch on **Files**, **Commands** (each command still asks the person in the chat) and, if wanted,
  **Apps on this screen**. A terminal is never lent.

## 5. Use it

The person picks the machine with the computer chip in the chat box on any of their devices; the sandbox
stays the default. Picking it runs the chat on the machine itself: its tools work in the machine's
sandbox while the chat box's Sandbox switch is on, and on the machine (the agent's folders there) when
it's off. The folders and switches shared above are for chats that keep running on another device:
agents use them with Start Chat (`computer` set to the machine's name, a chat that works there and
reports back) and Manage Paired Computers `use` (the current chat, from the next turn).

To check lending works, have an agent start a chat on it that runs something harmless, like `uname -a` and `df -h` in a
shared folder.

- **Offline:** the machine is a computer only while it is online and connected to the device the chat
  runs on. A machine that sleeps when idle (a Fly Sprite and similar) disappears from the chip while it
  sleeps, and nothing from Cognitrix wakes it.
- **Headless is fine** for files and commands. Apps need an X11 screen with `DISPLAY` set; Wayland
  doesn't work. On a VM, use the virtual screen from section 6 and add `Environment=DISPLAY=:99` to the
  service. Apps on a virtual screen are untested.
- Write and Edit by agents can be undone from the chat's side panel; changes made by commands can't.

## 6. Chrome for agents

Agents browse on this machine in Google Chrome, through the Cognitrix browser extension linked to the
machine's own Cognitrix (docs/browser-extension.md, "Let an agent work in a tab"). A linked browser
belongs to the install it is linked to: chats that run on this machine (the machine picked in the chat's computer
chip, or a task whose home device it is) can use it; chats running on the person's other devices can't.
A VM has no screen, so Chrome runs on a virtual one (Xvfb), always on, and the person sees it over VNC
through the tailnet when they want to watch or step in.

1. **Install Chrome, Firefox, the virtual screen, a small window manager, VNC with its web viewer
   (noVNC) and sound** (as on the sandbox; the sound server lets an agent sit in a call in the browser).
   Chrome's package also adds Google's repository, so it updates with the system:
   - Ubuntu or Debian:
     ```
     cd /tmp && curl -fLO https://dl.google.com/linux/direct/google-chrome-stable_current_$(dpkg --print-architecture).deb
     sudo apt install -y ./google-chrome-stable_current_*.deb xvfb openbox x11vnc novnc websockify \
       pulseaudio pulseaudio-utils at-spi2-core dbus-x11
     ```
     Firefox on Debian: `sudo apt install -y firefox-esr`. On Ubuntu `firefox` is only a snap, so use
     Mozilla's own repository instead:
     ```
     sudo install -d -m 0755 /etc/apt/keyrings
     curl -fsSL https://packages.mozilla.org/apt/repo-signing-key.gpg | sudo tee /etc/apt/keyrings/packages.mozilla.org.asc >/dev/null
     echo "deb [signed-by=/etc/apt/keyrings/packages.mozilla.org.asc] https://packages.mozilla.org/apt mozilla main" \
       | sudo tee /etc/apt/sources.list.d/mozilla.list
     printf 'Package: *\nPin: origin packages.mozilla.org\nPin-Priority: 1000\n' | sudo tee /etc/apt/preferences.d/mozilla
     sudo apt update && sudo apt install -y firefox
     ```
   - Fedora, RHEL-like (RHEL, Rocky and Alma need EPEL first for openbox, x11vnc and novnc):
     ```
     sudo dnf install -y --allowerasing https://dl.google.com/linux/direct/google-chrome-stable_current_$(uname -m).rpm \
       firefox xorg-x11-server-Xvfb openbox x11vnc novnc python3-websockify pulseaudio pulseaudio-utils \
       at-spi2-core dbus-x11
     ```
     (`--allowerasing` lets PulseAudio replace PipeWire's stand-in where an image has it.)
   Chrome works on x86_64 and arm64; if a Firefox package isn't there for this machine, skip Firefox.
2. **The VNC password**, typed by the person as the agents' user: `x11vnc -storepasswd`.
3. **Run them as services**, as root, writing these six files to `/etc/systemd/system/`:
   ```
   # cognitrix-screen.service
   [Unit]
   Description=Virtual screen for Cognitrix agents
   [Service]
   User=cognitrix
   ExecStart=/usr/bin/Xvfb :99 -screen 0 1600x1000x24 -nolisten tcp
   Restart=always
   [Install]
   WantedBy=multi-user.target

   # cognitrix-wm.service
   [Unit]
   Requires=cognitrix-screen.service
   After=cognitrix-screen.service
   [Service]
   User=cognitrix
   Environment=DISPLAY=:99
   ExecStart=/usr/bin/openbox
   Restart=always
   [Install]
   WantedBy=multi-user.target

   # cognitrix-chrome.service
   [Unit]
   Requires=cognitrix-screen.service
   After=cognitrix-wm.service
   [Service]
   User=cognitrix
   Environment=DISPLAY=:99
   Environment=PULSE_SERVER=unix:/run/cognitrix-pulse/native
   ExecStart=/usr/bin/google-chrome --no-first-run --no-default-browser-check --password-store=basic --force-renderer-accessibility --disable-dev-shm-usage
   Restart=always
   RestartSec=5
   [Install]
   WantedBy=multi-user.target

   # cognitrix-vnc.service
   [Unit]
   Requires=cognitrix-screen.service
   After=cognitrix-screen.service tailscaled.service
   [Service]
   User=cognitrix
   ExecStart=/bin/sh -c 'ip=$(tailscale ip -4 | head -n1); [ -n "$ip" ] || exit 1; exec x11vnc -display :99 -rfbauth "$HOME/.vnc/passwd" -listen "$ip" -forever -shared'
   Restart=always
   RestartSec=10
   [Install]
   WantedBy=multi-user.target

   # cognitrix-novnc.service
   [Unit]
   Requires=cognitrix-vnc.service
   After=cognitrix-vnc.service
   [Service]
   User=cognitrix
   ExecStart=/bin/sh -c 'ip=$(tailscale ip -4 | head -n1); [ -n "$ip" ] || exit 1; exec websockify --web /usr/share/novnc "$ip:6080" "$ip:5900"'
   Restart=always
   RestartSec=10
   [Install]
   WantedBy=multi-user.target

   # cognitrix-audio.service
   [Unit]
   Description=Sound for Cognitrix agents (calls in the browser)
   [Service]
   User=cognitrix
   RuntimeDirectory=cognitrix-pulse
   ExecStartPre=/bin/rm -f /run/cognitrix-pulse/native
   ExecStart=/usr/bin/pulseaudio --daemonize=no --use-pid-file=no --exit-idle-time=-1 --disallow-exit -n --load="module-native-protocol-unix socket=/run/cognitrix-pulse/native" --load=module-always-sink
   Restart=always
   RestartSec=5
   [Install]
   WantedBy=multi-user.target
   ```
   Then `sudo systemctl daemon-reload && sudo systemctl enable --now cognitrix-audio cognitrix-screen
   cognitrix-wm cognitrix-chrome cognitrix-vnc cognitrix-novnc`. `-listen` and the tailnet address in
   websockify keep VNC (5900) and the web viewer (6080) on the tailnet only: never open either port to the
   internet. Both stop (and retry) while the machine has no tailnet address, rather than fall back to
   every address. The person watches in any browser on the tailnet at `http://<machine>:6080/vnc.html` (the
   VNC password from step 2), or with a VNC viewer at `<machine>:5900`. Add
   `Environment=PULSE_SERVER=unix:/run/cognitrix-pulse/native` to the `cognitrix` service too, so apps
   agents open (Firefox among them) have sound. `--password-store=basic` keeps Chrome from waiting on a desktop keyring the VM doesn't
   have; `--force-renderer-accessibility` lets the window tools read pages too (with Apps lent).
4. **Add the Cognitrix extension.** Until it is in the Chrome Web Store, fetch it from the release, as the
   agents' user:
   ```
   tag=$(curl -fsSL https://api.github.com/repos/theonlyamos/cognitrix/releases/latest | grep -o '"tag_name": *"[^"]*"' | cut -d'"' -f4)
   mkdir -p ~/cognitrix-extension && curl -fsSL "https://github.com/theonlyamos/cognitrix/archive/refs/tags/${tag}.tar.gz" \
     | tar -xz -C ~/cognitrix-extension --strip-components=2 "cognitrix-${tag#v}/browser-extension"
   ```
   The person opens the screen (`http://<machine>:6080/vnc.html`, or a VNC viewer at `<machine>:5900`),
   and in Chrome goes to
   `chrome://extensions`, turns on **Developer mode**, chooses **Load unpacked** and picks
   `~/cognitrix-extension`. (Chrome no longer loads extensions from a command-line flag, so this one step
   is by hand.)
5. **Link it.** In the extension's settings the person types the machine's own Cognitrix address,
   `http://<its tailnet address>:8000` with `http://` typed in full (`tailscale ip -4` on the machine
   prints the address; the web page listens there, not on `localhost`), and a sign-in code from that
   Cognitrix's **Settings › Sign-ins** (they type it on the machine, never in the chat). The extension
   notes that the connection is plain http: here it never leaves the machine. Then its **Settings ›
   Computers › Your browsers** lists it. The person signs in to sites agents should use, in that Chrome
   over VNC; agents never get those passwords.

Agents then use it like any linked browser, from chats and tasks that run on this machine, and every new
site asks the person first unless they allowed it.

**The app window.** The desktop app's own window (step 1.4's package) can run on the same screen:
`DISPLAY=:99 WEBKIT_DISABLE_COMPOSITING_MODE=1 cognitrix-desktop &` as the agents' user, seen over the same
VNC. It runs its own engine, so stop the `cognitrix` service first; the two must not run at once with the
same data. None of this is needed for the device group.

## Optional: also a tailnet device

For occasional admin jobs (updates, restarts, looking at logs), the same machine can be added under
**Settings › Tailscale › Devices agents may use**. An admin picks whose agents may use devices, presses
**Allow** on the machine and types the login names agents may use, then adds List Tailnet Devices and
Run On Tailnet Device to the agents that need them. Every command is approved by a person, whatever the
agent's settings; **Always allow** only remembers the start of a command for that login on that machine.

- Sign-in is either **Tailscale SSH** (below) or **this server's SSH key** (copy the key from Settings
  into that login's `~/.ssh/authorized_keys`).
- When both are set up, give SSH its own login, not Cognitrix's user, with only the rights those admin
  jobs need, and limit it in the tailnet policy to this server as source and this machine as
  destination. Never let it log in as root.
- Agents get no folder limits, file tools, screen or undo this way, only single commands.

### Tailscale SSH

Tailscale SSH lets tailnet devices log in over the tailnet with no SSH keys or passwords: Tailscale
checks who is connecting and the tailnet policy says which logins they may use. It serves both the
person (a shell on the machine from their own devices) and the agents above. Keep the provider's web
console (or the machine's own `sshd`) working until step 5 has passed: it is the way back in if a
policy change locks the person out.

1. **Make the admin login** (not the agents' `cognitrix` user, never root) and give it only the rights
   its jobs need. Ubuntu or Debian: `sudo adduser --disabled-password --gecos "" cognitrix-admin`.
   Fedora/RHEL: `sudo useradd -m cognitrix-admin` (no password is set, so it can't log in with one).
2. **Turn it on** on the machine: `sudo tailscale set --ssh` (or `sudo tailscale up --ssh` when
   joining). It answers on port 22 of the tailnet address only; the machine's own `sshd` and public
   port are not touched.
3. **Allow it in the tailnet policy** (Tailscale admin page › Access controls). Two things are needed,
   and only for this machine and only as `cognitrix-admin`:
   - **Network access to TCP 22.** A tailnet that allows only what it lists (not "allow all") needs a
     rule letting each source reach port 22 on the machine, besides 48215 and 8000 from section 1.
   - **An `ssh` rule** saying who may log in as which login.

   Never widen a rule to `autogroup:member` on a tag, or to `autogroup:nonroot`: on a shared tailnet
   that lets every member in, as every non-root login, including the agents' `cognitrix` user. A tag
   matches every machine that carries it, so give this machine a tag of its own
   (`--advertise-tags=tag:cloud-computer` when it joins, listed under `tagOwners`) if it is tagged.

   **For the person**, named by their own login (or a group of admins), with a `check`: Tailscale
   asks them to confirm in a browser now and then. If the machine is signed in as the person (not
   tagged), `autogroup:self` already means "only their own devices":
   ```
   "acls": [
     {"action": "accept", "src": ["you@example.com"], "dst": ["tag:cloud-computer:22"]}
   ],
   "ssh": [
     {"action": "check", "src": ["you@example.com"], "dst": ["tag:cloud-computer"],
      "users": ["cognitrix-admin"]}
   ]
   ```
   **For agents**, the source is the device the Cognitrix server runs on:
   - The server runs on the person's own (untagged) device: the person's rule above already covers
     it, `check` included. When Tailscale wants the check, Run On Tailnet Device returns a link; the
     person opens it and the agent runs the command again. Keep the `check`.
   - The server is a tagged, unattended device (for example `tag:cognitrix`): nobody is there to open a
     check link, so it gets its own `accept` rule, from that tag only, to this machine's tag only, as
     `cognitrix-admin` only. A tagged source can only reach tagged machines. The person still approves
     every command in Cognitrix.
     ```
     "acls": [
       {"action": "accept", "src": ["tag:cognitrix"], "dst": ["tag:cloud-computer:22"]}
     ],
     "ssh": [
       {"action": "accept", "src": ["tag:cognitrix"], "dst": ["tag:cloud-computer"],
        "users": ["cognitrix-admin"]}
     ]
     ```
   Add tests to the same policy file, so Tailscale refuses to save a policy that lets others in. Use
   another member's login (or a made-up one) for the denied case:
   ```
   "sshTests": [
     {"src": "you@example.com", "dst": ["tag:cloud-computer"],
      "check": ["cognitrix-admin"], "deny": ["cognitrix", "root"]},
     {"src": "someone-else@example.com", "dst": ["tag:cloud-computer"],
      "deny": ["cognitrix-admin", "cognitrix", "root"]}
   ]
   ```
   (For the tagged server, add `{"src": "tag:cognitrix", ... "accept": ["cognitrix-admin"],
   "deny": ["cognitrix", "root"]}`.)
4. **Check it** from one of the person's devices: `ssh cognitrix-admin@<machine>` (its tailnet name or
   `100.x` address) logs in, after a sign-in link the first time; `ssh cognitrix@<machine>` and
   `ssh root@<machine>` are refused. If a second member is on the tailnet, their
   `ssh cognitrix-admin@<machine>` must be refused too.
5. **Give it to the agents.** Add the machine in **Settings › Tailscale › Devices agents may use** with
   `cognitrix-admin` as the login and Tailscale SSH as the way in, then add **List Tailnet Devices** and
   **Run On Tailnet Device** to the agents that need it (no agent has them by default). Check it from a
   chat: List Tailnet Devices should show the machine as online with "you may run commands as
   cognitrix-admin (Tailscale SSH)", and a harmless Run On Tailnet Device call (`uptime`) should come
   back once the person approves it. "Tailscale wants the person to confirm it's them" is the `check`
   working: open the link and run it again. If it can't connect at all, check the port 22 rule, then
   that step 2 was run. Once this works from both the person's device and the server, the public SSH
   port can be closed in the provider's firewall.

## When it doesn't work

- `pair` says the port is in use: Cognitrix is running on the machine. Stop it (or the service) and
  pair again, or pair in its Settings › Devices.
- The machine's web page doesn't open: it listens on the tailnet address only. Open it from a device on
  the tailnet, and check `systemctl status cognitrix`: it waits while Tailscale has no address.
- The web page shows a blank dark screen: it is being opened over plain http, where the app crashes on
  `crypto.randomUUID is not a function`. Use the HTTPS address (section 3, "HTTPS for the web page").
- The HTTPS address gives a 502: `tailscale serve` proxies to an address the engine doesn't listen on.
  Compare `ss -ltnp | grep :8000` with `tailscale serve status`.
- The browser says `ERR_NAME_NOT_RESOLVED` for `*.ts.net` while `nslookup` on the same computer
  resolves it: the browser's Secure DNS (DNS over HTTPS) bypasses Tailscale's MagicDNS. In Brave or
  Chrome, go to Settings › Privacy and security › Security › Use secure DNS, and turn it off or pick
  "your current service provider". The person changes this setting.
- The machine keeps dropping offline: the kernel is likely killing the engine for memory. Check
  `systemctl show cognitrix -p NRestarts` (it climbs), `dmesg | grep -i 'killed process'`,
  `free -m` and `df -h /tmp`. Then clear `/tmp` leftovers and add swap (section 3, "Memory").
- The machine's name in `tailscale status` can differ from its device name in Cognitrix (for example
  its cloud hostname). Use the tailnet name for `ssh`, `ping` and the HTTPS address.
- `Connection refused` / timeouts: `tailscale status` on both sides, `tailscale ping <device>`, the
  tailnet policy (port 48215), and that Cognitrix runs on the device showing the code.
- The code is refused: it expired or was used. Show a new one.
- The machine isn't in the computer chip: it's listed once it is in the person's device group (offline
  ones show as offline). Lending needs a shared folder and a switch on there, and works only while it is
  online and syncing with the device the chat runs on.
- Agents can't see the machine's Chrome: the chat runs on another device. Pick the machine in the chat's
  computer chip.
