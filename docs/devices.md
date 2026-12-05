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

The code never crosses the network: the devices prove to each other that they
know it, then agree on a key. Ten wrong tries in ten minutes cancel the code.

## How devices reach each other

Devices listen on port **48215** (change it with `COGNITRIX_DEVICES_PORT`, and
the listening address with `COGNITRIX_DEVICES_HOST`). They try, in order:

- the same local network;
- [Tailscale](tailscale.md), when both devices are on your tailnet;
- an address you typed, such as a cloud computer's public name. Set it under
  **This device › Other address** so your other devices learn it.

There is no relay. A device that none of these reach syncs when it next can.
Everything between devices is encrypted and signed with each device's own key.

## What syncs and what stays on each device

Syncs: agents, teams, projects, personal skills, chats and their messages,
chat search, memories and memory cards, memory and theme settings.

Stays on each device: working folders and their paths, the sandbox, coding
agent CLI sign-ins, running processes, and which computer a chat runs on.

When two devices change the same thing while apart, each field keeps the newest
change. Chat messages from both devices are all kept.

On a team install with several people, only your own things sync: each person
has their own device group.

## Remove a device

**Settings › Devices › Remove** stops a device from syncing. The other devices
learn it at their next sync and refuse it from then on. The removed device
keeps what it had. **Leave group** does the same from the device itself.

## Not yet

Coming in the next phases: choosing which device runs a chat turn, task home
devices with take-over, files, keys and saved sign-ins sealed for the group,
using a paired device as a computer, and moving today's paired PCs over. Until
then [Pair your PC](pair-your-pc.md) still works as before.
