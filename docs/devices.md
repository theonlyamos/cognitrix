# Your devices: pair them and they share everything

Every Cognitrix install is a complete setup that works on its own: the desktop
app, `pip install cognitrix` / `uv tool install cognitrix` on a laptop or a
cloud computer, or a server. There is no central server. You pair your devices
to each other, and from then on they share and sync your agents, teams,
projects, personal skills, chats, memory and settings whenever they can reach
each other. When a device is off or offline it keeps working with what it has
and catches up when it is back.

## First run and signing in

A device nobody uses yet opens on a welcome with three choices:

- **Start fresh here** makes you this device's owner. In the desktop app your
  name is enough; in a browser (a VM or server you reach over the network) you
  also choose an email and password, because others can reach that page.
- **Pair with my devices** makes your account here, then joins the device whose
  code you type (Settings › Devices › Add a device, or `cognitrix pair`). Devices
  found on your network or tailnet are offered first. Both screens show a check
  number: allow the new device on the other one only when they match.
- **Join a team install** opens the invite link someone sent you, on the device
  that runs your team's Cognitrix.

After that, the desktop app opens straight in for the one person who uses the
device. Settings › People › "Open the desktop app without signing in" turns that
off. Only the app's own window can do it: a browser on the same PC, or anyone on
the network, still signs in. After you sign out, the app waits for you to click
Open instead of opening by itself.

Where people do sign in (a team install, or a VM in a browser), the page shows
who signed in on that browser before, then a passkey, approving from another
device with a code, your Tailscale login when it's linked, and a password last.

## Pair a device

1. On a device that is already set up, open **Settings › Devices** and choose
   **Show a pairing code**. The code works for 10 minutes and only once.
2. On the new device, open **Settings › Devices**, under **Join a device**:
   - choose **Find nearby devices** (same network or same tailnet), or type the
     address shown next to the code, such as `192.168.1.20:48215` or
     `laptop.your-tailnet.ts.net:48215`;
   - type the code;
   - choose **Keep and merge what is here** (the default) or **Start fresh from
     the group**. A fresh join replaces your local agents, teams, projects,
     personal skills, chats, memories, tasks and triggers with the group's
     copies. Finish or cancel active task runs before starting fresh. If a run
     starts while the other device is approving the join, the join waits for
     it to finish and pauses new starts for your tasks. Previous run details
     remain accessible on the device that ran them.
     Saved sign-ins are replaced too, except ones kept on this device only;
     provider keys kept here stay, and the other provider keys here wait for
     the group's instead of going out.
3. Both devices show a four-digit **check number**. If they match, choose
   **Allow** on the first device.

The code never crosses the network. The two devices run SPAKE2 with it, a
standard password-authenticated key exchange, so a device listening on the
network, or pretending to be the other device, learns nothing it could guess
the code from later: each guess costs one live try. Both devices then prove
they got the same key (the new device first, then the one that showed it).
The new device trusts nothing, and deletes nothing when you chose Start fresh,
until the other device has proved it. Ten wrong tries in ten minutes cancel
the code, and a code brings one request only.

While a join waits for approval, the choice you made (keep and merge, or start
fresh) is shown as sent; to change it, cancel and join again. Once the other
device allows the join it can't be canceled any more: the device joins first
and only then clears its own things for Start fresh, and if it is shut down in
between it finishes clearing before it syncs anything. If you show a
code and cancel it before any device joins, this device is free to join
another one.

### From a terminal

On a machine without the desktop app (a VM or server set up with pip or uv),
pair with `cognitrix pair`. With the engine download (or the desktop app's
engine) the command is `cognitrix-engine pair`; it takes the same arguments.

```
cognitrix pair                                 # show a code here, allow the device that uses it
cognitrix pair 192.168.1.20:48215 K7QF-29XM    # join the group of the device showing that code
cognitrix pair ADDRESS CODE --fresh            # join, replacing what's here with the group's
cognitrix pair --status                        # this device and its group
cognitrix pair --leave                         # take this device out of its group
```

Both ends show the check number as above. It works whether or not Cognitrix
is running on that machine:

- **Cognitrix is running** (a service on a server, or the app): the command
  asks it to pair, so the service keeps running, keeps the group and goes on
  with its usual work (chats and commands from the other devices included).
  The running app listens for this on `127.0.0.1` only, and the command finds
  it through `control.json` in the devices folder (`~/.cognitrix/devices`),
  which only that account can read. So run the command as the same account
  the service runs as (for example `sudo -u cognitrix cognitrix-engine pair ...`).
  The app finds the account in its own database, so the folder you run the
  command from doesn't matter. A version from before this, or one running as
  another account, can't be asked: the command says so, and you pair in its
  Settings › Devices instead.
- **Cognitrix isn't running**: the command runs device sync itself while it
  pairs, then ends. Meanwhile it only pairs and syncs: chats and commands the
  other devices send are turned away until Cognitrix itself is started there.
  Start Cognitrix afterwards and it keeps syncing.

Without `--yes` the command asks you to allow the device that used the code;
where nobody can answer (a script), it allows nothing. It only ever answers a
device that used the code it showed: a code made in Settings or another
terminal meanwhile is answered there. Stopping the command (Ctrl+C) lets go of
its code, or cancels its own join, and nothing else.

`--leave` asks first (`--yes` skips the question), leaves only the group it
showed you, and tells the other devices. Devices that didn't confirm they
heard it are named: if this device still shows in their Settings › Devices,
remove it there. What is on this device stays. When this install's database
can't be used for sync, it stays in the group instead of forgetting it.
`--leave` also forgets a group this device was removed from (asking first),
so it can join another one. `--status` only reads.

Agents see your group's devices in **Manage Paired Computers** too.

## How devices reach each other

Devices listen on port **48215** (change it with `COGNITRIX_DEVICES_PORT`, and
the listening address with `COGNITRIX_DEVICES_HOST`). They try, in order:

- the same local network;
- [Tailscale](tailscale.md), when both devices are on your tailnet;
- an address you typed, such as a cloud computer's public name. Set it under
  **This device › Other address** so your other devices learn it.

There is no relay. A device that none of these reach syncs when it next can.
Everything between devices is encrypted and signed with each device's own key.

**Docker and Fly.** The Compose file publishes port 48215 (TCP for syncing,
UDP for Find nearby devices). Inside a container the device only knows its
container address, so type the host's address under **This device › Other
address**. On a server whose Tailscale is the built-in one (Docker, Fly),
connections to tailnet addresses go through its local Tailscale helper, so
pairing and syncing over the tailnet work there too.

## What syncs and what stays on each device

Syncs: agents, teams, projects, personal skills, chats and their messages,
chat search, memories and memory cards, tasks and their triggers, personal
memory, proactivity and theme settings, saved sign-ins, and the provider keys
of **Settings › Models and keys**.

Stays on each device: working folders and their paths, the sandbox, coding
agent CLI sign-ins, running processes, which computer a chat runs on and the
sites and tools allowed for that chat, incognito chats, a public link's
visitor chats, and sharing on a server (an agent shared with everyone there,
memory shared with the team): those mean other people on that install. A
key you typed for an agent goes with the agent.

## Keys and saved sign-ins

Saved sign-ins and provider keys go to your other devices sealed with the
group key: a key only the devices of your group hold, made when the group is.
On each device they are kept sealed with that install's own key as before,
and they never sit in the sync log (which keeps changes for devices that are
away) any other way than sealed for the group.

To keep one on a single device, choose **Keep on this device only** on the
sign-in, or **Keep here only** next to the provider key. It then doesn't go
to your other devices, and theirs doesn't replace it. A sign-in kept here
wins over one of the same name from another device: agents, sandbox
commands and Http Request all use the one kept here, and the values of both are
hidden in what agents see. Turning it on later stops sharing its changes; a
copy already on another device stays there until you remove it there, and
removing the one kept here doesn't remove theirs. Turning it off again sends
this device's value to the others. **Keep here only** works before a key is
saved and before the device joins a group, so a key meant to stay never goes
out first.

Only the model providers' keys of Models and keys are shared: the Connected
Apps OAuth clients and other services' keys in the same file stay where they
are. A key changed with `cognitrix keys` while the app runs goes out too.

A sign-in or key this device can't open (its data folder was restored without
its secrets key) is never sent as empty or taken for a removal: the group's
copy mends it here when there is one.

Updating a device that already syncs sends the sign-ins saved before the
update, and applies the ones the other devices sent while it couldn't yet.

When two devices have a different key for the same provider, the newest
change wins on both, as with anything else. Removing a key on one device
removes it on the others, unless they keep their own.

Provider keys are shared only where they are your own: on an install with
just you, or one where you are an admin (and your account is still there and
enabled). On a team server they belong to
whoever runs it, so they stay there.

Removing a device makes a new group key that the removed device never gets,
so what you save or change after that is out of its reach. What it already
had, it keeps: replace any key you don't want it to have.
The new key names the device it must never reach, so another device that hears
of the key before it hears of the removal stops syncing with that device and
never passes the key on. A device that joins gets the group's keys with its
welcome.

When two devices change the same thing while apart, each field keeps the newest
change. Chat messages from both devices are all kept, in the same order on
every device, also when a message arrives while the chat is answering. Clearing or rewinding a chat reaches the other devices too;
messages added elsewhere after that are kept. A chat deleted on one device but
answered later on another comes back whole.

The starter agents every install makes (the assistant and the starter team,
still as the template made them, with the same name and description) become
one when two devices meet, and what
points at them (chats, teams, tasks) follows. An agent you wrote or edited is
never merged with another, even one with the same name.

On a team install with several people, only your own things sync: each person
has their own device group.

## Remove a device

**Settings › Devices › Remove** stops a device from syncing. The other devices
learn it at their next sync and refuse it from then on. The removed device
keeps what it had. **Leave group** does the same from the device itself; the
devices that were offline then are named, so you can remove it on each of them
(they would otherwise keep listing it).

## Run a chat on another device

Once you have two devices, the chat box's computer chip lists your other
devices next to the sandbox and your paired PCs. A chat's turns run on the
device you send the message from, unless you pick another device there: then
the message goes to that device, which runs the turn with its own folders,
apps and keys, and its reply shows here as it's written. Picking the sandbox,
This Computer or a paired PC runs the chat where you send from again.

On the device running the turn, the tools work on its usual computer: its
sandbox while the chat box's Sandbox switch is on, the device itself (in the
agent's folders there) when it's off. That device uses what the chip showed
where you sent the message, not a computer picked for the chat on it earlier.

What the chat remembers is in two parts:

- **The device it runs on** goes with the chat to every device.
- **A paired PC or linked browser** stays with the device where you picked
  it. A linked browser belongs to the device it's linked to, so opening the
  chat on another device can show another computer there.

- Connected devices that support remote turns reserve the chat before starting
  work. A disconnected device can work offline after its last known hold
  expires in three minutes. Devices that stay disconnected can start
  independent turns. When they reconnect, they settle competing reservations.
- Approvals and questions appear where you sent the message and stay visible
  when you reopen the chat. Sign-in forms and approvals that require a signed-in
  device tell you which device to open. Mid-turn messages and withdrawals reach
  the device running the turn.
- If the target is offline before dispatch, you can pick Sandbox or This Computer in
  the computer chip, or wait for it to reconnect. If a connection breaks during a turn, check the
  chat history and any work already done before retrying.
- Pictures and files you attach go with the message to that device, and the
  agent there works with them as usual. That device needs this version or
  later: an older one says it needs an update instead of running the text
  alone. Editing or regenerating a message brings its pictures back; its
  other files stay on the device they were sent from: attach them again.
- Use **This device** for task creation.
  Incognito chats run where you open them. Choose either a paired computer
  or a remote execution device for a chat.

Agents can do the same: **Start Chat** takes a `device`, and **Run On Device**
lists your devices and starts work on one (for a folder, app or key only that
device has). Neither asks first: the work stays on your own devices.

## Tasks run on their home device

Open a task and use **Runs on** to choose its home device. The device where
you created it is its initial home. Its schedule, agent wake-ups, and page
and feed checks follow that assignment. If its home has been away for ten
minutes and an occurrence is ten minutes overdue, an available peer can take
over. Devices that lose contact with each other can both act on an occurrence.
On restart, a device first gives its peers time to send any claims it missed.

Mail and calendar checks, local folders and GitHub pull request watches stay
with the device where their source was connected. API-key automation uses
the device that issued the key. A webhook created by the group owner can
start work on the device that receives it.

The device that first shared the task keeps its rolling automation run count.
Other devices reserve a slot with it before executing capped work. Webhook
deliveries and overdue wake-ups wait when they cannot reach it, including
during a home-device takeover. On a clean departure or an online removal,
the device names a successor. Once the handoff reaches the group, the
successor can authorize runs after the previous 24-hour window expires.
Removing an offline budget device leaves capped work waiting for that device
to rejoin the group. User-defined schedules are outside this cap.

Run history and live run controls stay on the device that ran the task.
Delete a task on its home device. A peer with an active run keeps its controls
available until the run finishes. If a run owes a completion webhook to
another device, its completion payload syncs back for delivery. The callback
URL and signing credentials stay on the device that registered them.

The group's elected device handles the owner's morning brief, nightly chat
review and memory tidy. Meeting prep, follow-ups and stuck-work alerts run
where their inputs live. Other people on a shared server keep their local
jobs. When a device leaves, its copies of the group's shared schedules are
paused if another member remains.
## A chat's files

Folders and files don't sync. A chat's own files do, when you open them:

- the pictures in a chat (ones you sent, ones its agent drew) come from the
  device the chat runs on, or another of your devices that's online and has
  them, the first time you open them. Each device makes its own thumbnails,
  and fetched pictures count toward the chat's image limit there.
- a file an agent made (shown as a card in its reply, or under Files) comes
  from the device it was made on, which gets it from its own sandbox or a
  device it used as a computer if need be. Only opening, previewing or downloading it fetches
  it; seeing its card doesn't. If that device is offline, opening it says
  so: try again once it's back. Where a file sits on that device stays there.

Once fetched, a file is kept on the device you opened it on, like one made
there. When the agent makes it again, or you delete it (or its chat) on any
device, the copies kept on your other devices go too. Files of incognito
chats and of task runs stay where they are, and are never sent.

A device updating to this version sends the pictures and files of chats it
had already synced, and takes in the ones it was sent before.

## Use a device as a computer

To run a chat on another device and work there, pick that device in the
chat's computer chip (see above). Lending is the other way round: the chat
keeps running where it is, and its Bash, Read, Write, Edit, Glob and Grep run
in the folders another device shares. Agents do this with Start Chat
(`computer` set to the device) and Manage Paired Computers (`use`). A chat
saved earlier with a lent device picked still shows it in the chip.

Nothing is lent until you allow it on the device itself, in **Settings ›
Devices › Use this device as a computer**: share one or more folders (each one
can change, or read only), then switch on what may run there. Protected
places can't be shared: keys and sign-ins
(`~/.ssh`, cloud and browser profiles), system folders, Cognitrix's own data
folder, or a whole drive.

- **Files**: read and change files in the shared folders.
- **Commands**: run commands, starting in a shared folder that can change.
  Each command still asks you first in the chat.
- **Apps on this screen**: the window tools work on that device's own screen.

**Paused** stops everything at once. The device lends itself only while it's
online and in your group. Leaving the group stops it lending, and so does
removing its last shared folder (the switches go off with it). A terminal is
never lent. On an install several people use, only an admin can lend it, and
that is checked each time something runs, so an admin who is demoted or
disabled stops lending. Changes to what a device lends are in its audit log.

Pressing Stop in the chat, or a command running past its time limit, stops
the work on the other device too. Files agents changed there can be put back
from the chat (Undo), and Settings › Computers shows the device's screen when
it lends apps. There it is listed with what it shares; it is renamed and
removed in Settings › Devices.

## PCs paired the old way

Before device groups, a PC was paired with a server through `cognitrix connect`.
That link is gone: computers are now devices of your group that lend
themselves. To use such a PC again, install this version on it, join it to
your group with `cognitrix pair` (or Settings › Devices), and lend it there.

When this version first starts, a server forgets the PCs that were paired
with it that way (their tokens stop working and the sign-ins they used end),
and a PC removes the link it kept: the file that named the server and held
its token, and the token in the system keychain. A chat that was set to such
a PC goes back to its usual computer; a task saved with one fails with a
note to pick another computer.
