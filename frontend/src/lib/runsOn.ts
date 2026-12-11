import { tr } from '@/lib/i18n';
import type { SyncDevice } from '@/lib/syncDevices';

/** Which of the person's devices runs this chat's turns (cognitrix/devices/turns.py), picked in the computer chip. */
export interface RunsOnChoice {
  /** The person's device group, this device included. */
  devices: SyncDevice[];
  /** A saved device, null to follow the sender, or undefined while the choice loads. */
  value: string | null | undefined;
  /** One pick in the computer chip: the chat's computer and the device that runs it, saved together. */
  onPick: (computer: string | null, deviceId: string | null) => void;
  /** Another device running a turn of this chat right now. */
  runningOn?: string | null;
  disabled?: boolean;
}

export type Availability = 'online' | 'offline' | 'updateRequired';

export function availability(device: SyncDevice): Availability {
  if (device.this) return 'online';
  if (!device.online) return 'offline';
  return device.supports_calls === false ? 'updateRequired' : 'online';
}

/** What the computer chip says about Runs on. `show` is false until there's another device to pick. */
export function runsOnState({ devices, value, runningOn }: RunsOnChoice) {
  const here = devices.find((d) => d.this) ?? null;
  const others = devices.filter((d) => !d.this && !d.removed_at);
  const picked = value ? devices.find((d) => d.id === value && !d.removed_at) ?? null : null;
  const running = runningOn ? devices.find((d) => d.id === runningOn) ?? null : null;
  const status = picked ? availability(picked) : null;
  const unavailable = status === 'offline' || status === 'updateRequired';
  const removed = !!value && !picked;
  // Only a device other than this one is worth naming on the chip.
  const elsewhere = removed || (!!picked && !picked.this);
  let label: string | null = null;
  if (picked) label = picked.name;
  if (removed) label = tr('ui.runsOn.removedDevice');
  if (label && status === 'updateRequired') label = `${label} · ${tr('ui.runsOn.updateRequired')}`;
  let title: string | null = null;
  if (picked && status) {
    const hints = {
      online: 'ui.runsOn.turnsRunOn',
      offline: 'ui.runsOn.offlineWillFail',
      updateRequired: 'ui.runsOn.updateHint',
    } as const;
    title = tr(hints[status], { name: picked.name });
  }
  if (running) title = tr('ui.runsOn.runningOnNow', { name: running.name });
  return {
    show: others.length > 0 || !!value,
    here, others, picked, running, unavailable, removed, elsewhere, label, title,
    choices: picked?.this ? [picked, ...others] : others,
  };
}
