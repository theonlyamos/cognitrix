# Your devices: pair them and they share everything

Every Cognitrix install is a complete setup that works on its own: the desktop
app, `pip install cognitrix` / `uv tool install cognitrix` on a laptop or a
cloud computer, or a server. There is no central server. You pair your devices
to each other, and from then on they share and sync your agents, teams,
projects, personal skills, chats, memory and settings whenever they can reach
each other. When a device is off or offline it keeps working with what it has
and catches up when it is back.

## Pair a device

1. On a device that is already set up, open **Settings › Devices** and choose
   **Show a pairing code**. The code works for 10 minutes and only once.
2. On the new device, open **Settings › Devices**, under **Join a device**:
   - choose **Find nearby devices** (same network or same tailnet), or type the
     address shown next to the code, such as `192.168.1.20:48215` or
     `laptop.your-tailnet.ts.net:48215`;
   - type the code;
   - choose **Keep and merge what is here** (the default) or **Start fresh from
     the group** (deletes this device's agents, chats, projects and memory and
     takes the group's).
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
chat search, memories and memory cards, memory and theme settings.

Stays on each device: working folders and their paths, the sandbox, coding
agent CLI sign-ins, running processes, which computer a chat runs on and the
sites and tools allowed for that chat, incognito chats, a public link's
visitor chats, and sharing on a server (an agent shared with everyone there,
memory shared with the team): those mean other people on that install. A
provider key the server holds or held (Settings › Models and keys, including
one since replaced) stays too, in sub-agents as well; each device uses its
own. A key you typed for an agent goes with the agent.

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

Once you have two devices, the chat box shows **Runs on**. A chat's turns run
on the device you send the message from, unless you pick another one there:
then the message goes to that device, which runs the turn with its own
folders, apps and keys, and its reply shows here as it's written. The chat
remembers the pick, on every device.

- Connected devices that support remote turns reserve the chat before starting
  work. A disconnected device can work offline after its last known hold
  expires in three minutes. Devices that stay disconnected can start
  independent turns. When they reconnect, they settle competing reservations.
- Approvals and questions appear where you sent the message and stay visible
  when you reopen the chat. Sign-in forms and approvals that require a signed-in
  device tell you which device to open. Mid-turn messages and withdrawals reach
  the device running the turn.
- If the target is offline before dispatch, you can choose **This device** or
  wait for it to reconnect. If a connection breaks during a turn, check the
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

## A chat's files

Folders and files don't sync. A chat's own files do, when you open them:

- the pictures in a chat (ones you sent, ones its agent drew) come from the
  device the chat runs on, or another of your devices that's online and has
  them, the first time you open them. Each device makes its own thumbnails,
  and fetched pictures count toward the chat's image limit there.
- a file an agent made (shown as a card in its reply, or under Files) comes
  from the device it was made on, which gets it from its own sandbox or
  paired PC if need be. Only opening, previewing or downloading it fetches
  it; seeing its card doesn't. If that device is offline, opening it says
  so: try again once it's back. Where a file sits on that device stays there.

Once fetched, a file is kept on the device you opened it on, like one made
there. When the agent makes it again, or you delete it (or its chat) on any
device, the copies kept on your other devices go too. Files of incognito
chats and of task runs stay where they are, and are never sent.

A device updating to this version sends the pictures and files of chats it
had already synced, and takes in the ones it was sent before.

## Not yet

Coming in the next phases: task home devices with take-over, files, keys and
saved sign-ins sealed for the group, using a paired device as a computer, and
moving today's paired PCs over. Until then [Pair your PC](pair-your-pc.md)
still works as before.
