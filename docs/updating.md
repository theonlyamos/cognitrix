# Updating a server

The desktop app updates itself, and the engine inside it is updated with it.
A server is different. It runs one of these, and nothing updates them on its own:

- **the engine download**, `cognitrix-engine-<version>-linux-<arch>.tar.gz`, unpacked into a
  folder such as `/opt/cognitrix-engine`
- **the desktop app's .deb or .rpm**, used without its window (the engine is in
  `/usr/lib/Cognitrix/engine`)
- **the Python package**, from `uv tool install cognitrix`, pipx or pip

The `update` command works out which one it is, installs the newest release and restarts the
systemd service that runs it.

```
sudo cognitrix-engine update              # engine download or .deb/.rpm
cognitrix update                          # Python package, as the user who installed it
```

With uv, pipx or pip, run it as the account that installed Cognitrix. With `sudo`, use the full path
(`sudo $(which cognitrix) update`). The upgrade itself still runs as that account, and root only restarts
the service.

## Options

| Command | What it does |
| --- | --- |
| `update` | Install the newest version and restart the service. On a terminal it asks first; in a script add `--yes`. |
| `update --check` | Only say whether a newer version exists. Exits with 100 when one does, 0 when up to date. |
| `update --to 0.7.24` | Install that exact version, older or newer. |
| `update --rollback` | Engine download only: put back the version the last update replaced. |
| `update --no-restart` | Leave the service running the old version until you restart it yourself. |
| `update --service NAME` | The service to restart (repeat for several). By default it restarts the running services whose main program is this install. |

## What it checks

Downloads come from the GitHub release:

- The file's SHA-256 must match the checksum GitHub lists for it. If GitHub lists no checksum, or the
  file doesn't match, nothing is installed.
- When the release is signed (the repository has the desktop updater's signing key set), the engine
  is built with the matching public key and also checks the file's `.sig`. A file that is unsigned,
  or signed by another key, or signed for another download, is refused. `COGNITRIX_UPDATE_PUBKEY` sets
  the key by hand: the base64 public key from the desktop updater settings.
- Before the engine folder is swapped, the new engine must start (`cognitrix-engine --version`).

The Python package is fetched by uv, pipx or pip from PyPI in the usual way.

## How the engine download is replaced

The new version is unpacked next to the old folder, on the same disk. If it starts, the folders are
swapped: `/opt/cognitrix-engine` becomes the new version and the old one moves to
`/opt/cognitrix-engine.previous`. The running engine keeps working until the restart.
`update --rollback` swaps them back. Only the one previous version is kept.

The .deb and .rpm are installed with `apt-get`, or with `dnf`, `yum`, `zypper` or `rpm`.

## Automatic updates (opt-in)

```
sudo cognitrix-engine update --auto on            # check daily at 04:00 server time
sudo cognitrix-engine update --auto on --at 02:30
cognitrix-engine update --auto status             # on or off, next and last check, last result
sudo cognitrix-engine update --auto off
```

This writes a systemd timer, `cognitrix-update.timer`, that runs `update --yes` every day at the time
you pick. The exact time is spread over the next 30 minutes, and a missed run happens at the next boot.
It also restarts the Cognitrix services that were running when you turned it on, or the ones you name
with `--service`. Logs are in `journalctl -u cognitrix-update`.

For a Python install owned by a user, the daily update runs as that user, so root never runs code that
user can change. A second unit, `cognitrix-update-restart.path`, restarts the service as root when an
update has finished.

A restart interrupts the chat turns and task runs that are running; chat turns pick up again when the
engine is back. Pick a quiet time with `--at`.

## Not covered

- The desktop app on Windows, macOS or a Linux desktop: it checks twice a day and updates itself from Settings.
- A source checkout or an editable install: update it with `git pull`.
- The sandbox computer's Docker image updates itself every 6 hours.
