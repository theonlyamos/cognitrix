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

## Who runs it

Run it as the account that owns the install:

```
sudo cognitrix-engine update      # engine in a root-owned folder (/opt), or the .deb/.rpm
cognitrix update                  # uv, pipx or pip install in your home folder: as yourself, no sudo
```

An install a user owns is never updated as root, because root would then run code that user can change.
Run as root, the command refuses and names the account to use (`sudo -u <account> ...`). The steps that do
need root, restarting a system service and writing the timer, go through `sudo` for just those commands.
An install whose files or folders more than one account can change is refused either way, until one
account owns it.

## Options

| Command | What it does |
| --- | --- |
| `update` | Install the newest version and restart the service. On a terminal it asks first; in a script add `--yes`. |
| `update --check` | Only say whether a newer version exists. Exits with 100 when one does and its download for this machine is published, otherwise 0. |
| `update --to 0.7.30` | Install that exact version, older or newer. |
| `update --rollback` | Engine download only: put back the version the last update replaced. |
| `update --no-restart` | Don't restart the service. The engine download is then only staged (in `<folder>.pending`), and takes over at the next `update` you run. A Python package is installed in place, and the service keeps the old code until it restarts. |
| `update --service NAME` | The service to restart (repeat for several; `user:NAME` for one in your own `systemctl --user`). By default it restarts the running services whose main program is this install: the engine program itself, the install's `cognitrix` script, or its Python with `-m cognitrix`. |

`--check`, `--rollback` and `--auto` don't go together.

If the update installed but a restart failed, the command exits with 1 and says so. The next `update`
tries the restart again, even when there is nothing new to install.

## What it checks

Downloads come from the GitHub release:

- The file must be the one for the requested version and this machine, and there must be exactly one.
- Its SHA-256 must match the checksum GitHub lists for it. If GitHub lists no checksum, or the file
  doesn't match, nothing is installed.
- When the release is signed (the repository has the desktop updater's signing key set), the engine
  is built with the matching public key and also checks the file's `.sig`. A file that is unsigned,
  signed by another key, or signed for another download (the signed comment must name the file) is
  refused. `COGNITRIX_UPDATE_PUBKEY` sets the key by hand: the base64 public key from the desktop updater
  settings. `--auto on` saves that key into the timer, so scheduled runs check it too.
- Before the engine folder is switched, the new engine must start and report exactly the requested
  version (`cognitrix-engine --version`; engines older than 0.7.26 are only checked with `--help`).
- After a .deb/.rpm or Python install, the installed version must be the requested one.

The Python package is fetched by uv, pipx or pip from PyPI in the usual way. A uv or pipx install keeps
its extras, `--with` packages and Python; an update replaces a version pin left by an earlier `--to`, so
later updates aren't stuck on it.

**Going back to an older release with a signed engine:** releases from before signing was set up have no
`.sig` for the engine download, so a signed engine refuses them with `--to`. Use `--rollback` (the engine
keeps the version it replaced in `<folder>.previous`), or install that release's download by hand.

## How the engine download is replaced

The new version is unpacked next to the old folder, on the same disk, made readable for the service's
account (whatever umask the update ran with), and checked. Then the folders are switched in one step
(Linux `renameat2` exchange), so `/opt/cognitrix-engine` always holds a complete engine. The old one moves
to `/opt/cognitrix-engine.previous`, and `update --rollback` switches them back. Only the one previous
version is kept. On a file system that can't switch in one step it uses renames, and an interrupted switch
is put right on the next run.

One update or rollback runs at a time per install. The .deb and .rpm are installed with `apt-get`, or with
`dnf`, `yum`, `zypper` or `rpm` (`downgrade` for an older version where that matters).

## Automatic updates (opt-in)

```
sudo cognitrix-engine update --auto on            # check daily at 04:00 server time
sudo cognitrix-engine update --auto on --at 02:30
cognitrix-engine update --auto status             # running or not, next and last check, last result
sudo cognitrix-engine update --auto off
```

(`cognitrix update --auto on` for a Python install, as its owner.)

This writes a systemd timer for this install, `cognitrix-update-<id>.timer`, that runs `update --yes` every
day at the time you pick. The exact time is spread over the next 30 minutes, and a missed run happens at
the next boot. Each install on a machine gets its own timer, so two installs don't overwrite each other.
It restarts the Cognitrix services that were running when you turned it on, or the ones you name with
`--service`; with `--no-restart` it restarts nothing (and the engine download is only staged). Logs are in
`journalctl -u cognitrix-update-<id>`.

For an install a user owns, the daily update runs as that user, with uv or pipx found where they were when
you turned it on. Root only restarts the system service, from a second unit
(`cognitrix-update-<id>-restart.path`) that watches for a finished update. `--auto off` stops the timer
first and lets an update that is running finish before removing it.

A restart interrupts the chat turns and task runs that are running; chat turns pick up again when the
engine is back. Pick a quiet time with `--at`.

## Not covered

- The desktop app on Windows, macOS or a Linux desktop: it checks twice a day and updates itself from Settings.
- A source checkout or an editable install: update it with `git pull`.
- The sandbox computer's Docker image updates itself every 6 hours.
