import { api } from '@/lib/api';

/** What a computer lets agents do (files, commands, apps), or a linked browser (page, act). */
export type DevicePower = 'files' | 'commands' | 'apps' | 'page' | 'act';

export interface DeviceFolder {
  path: string;
  writable: boolean;
}

/** A computer agents can work on (one of the person's own devices lending itself), or a linked browser. */
export interface PairedDevice {
  id: string;
  name: string;
  platform: string;
  online: boolean;
  paused: boolean;
  folders: DeviceFolder[];
  powers: DevicePower[];
  version?: string;
  paired_at?: string;
  last_seen_at?: string;
  tailnet_node?: string;
  /** 'browser' for a browser linked with the Cognitrix extension, else a PC. */
  client?: 'pc' | 'browser';
  /** One of the person's own devices lending itself (Settings › Devices there): not renamed or unpaired here. */
  group?: boolean;
  /** A browser's always-allowed sites: where agents may act without asking for the site. */
  sites?: string[];
  /** A linked browser with "Ask before a new site" off: agents may use any site there. */
  any_site?: boolean;
}

async function everyDevice(): Promise<PairedDevice[]> {
  return (await api.get<{ devices: PairedDevice[] }>('/computer/devices')).data.devices || [];
}

/** The computers a chat, project or task can work on. */
export async function listDevices(): Promise<PairedDevice[]> {
  return (await everyDevice()).filter((d) => d.client !== 'browser');
}

/** The person's linked browsers (the Cognitrix extension). They share pages; they are not computers. */
export async function listBrowsers(): Promise<PairedDevice[]> {
  return (await everyDevice()).filter((d) => d.client === 'browser');
}

/** Take a site off a browser's always-allowed list (the browser has to be online). */
export async function removeBrowserSite(id: string, host: string): Promise<PairedDevice> {
  return (await api.post<{ device: PairedDevice }>(`/browser/devices/${encodeURIComponent(id)}/sites/remove`, { host })).data.device;
}

export async function renameDevice(id: string, name: string): Promise<PairedDevice> {
  return (await api.patch<PairedDevice>(`/computer/devices/${encodeURIComponent(id)}`, { name })).data;
}

export async function unpairDevice(id: string): Promise<void> {
  await api.delete(`/computer/devices/${encodeURIComponent(id)}`);
}

export interface ChatComputer {
  /** The PC this chat works on, or null for the agent's usual computer. */
  computer: string | null;
  device: PairedDevice | null;
}

// Keep choices in click order for each chat, including across navigation.
const computerSaves = new Map<string, Promise<ChatComputer>>();

export function pendingChatComputerSave(sessionId: string) {
  return computerSaves.get(sessionId);
}

export async function getChatComputer(sessionId: string): Promise<ChatComputer> {
  // Read the saved choice even if the most recent attempt failed.
  await pendingChatComputerSave(sessionId)?.catch(() => {});
  return (await api.get<ChatComputer>(`/computer/devices/chats/${encodeURIComponent(sessionId)}`)).data;
}

export async function setChatComputer(sessionId: string, computer: string | null): Promise<ChatComputer> {
  const save = async () => (await api.put<ChatComputer>(
    `/computer/devices/chats/${encodeURIComponent(sessionId)}`, { computer },
  )).data;
  const previous = pendingChatComputerSave(sessionId);
  const pending = previous ? previous.then(save, save) : save();
  computerSaves.set(sessionId, pending);
  try {
    return await pending;
  } finally {
    if (pending === pendingChatComputerSave(sessionId)) computerSaves.delete(sessionId);
  }
}

export const platformLabel = (platform: string) => {
  const p = (platform || '').toLowerCase();
  if (p.includes('win')) return 'Windows';
  if (p.includes('darwin') || p.includes('mac')) return 'macOS';
  if (p.includes('linux')) return 'Linux';
  return '';
};

/** A fresh picture of the PC's screen (only when the PC allows apps). */
export async function deviceScreen(id: string): Promise<{ image: string; at: number }> {
  return (await api.get<{ image: string; at: number }>(`/computer/devices/${encodeURIComponent(id)}/screen`)).data;
}

// ── Undo for agents' edits on a PC ──

export interface PcChange {
  path: string;
  kind: 'changed' | 'created' | 'deleted';
  at?: number;
  restorable: boolean;
}

/** Files agents in this chat changed on its PC. */
export async function pcChanges(sessionId: string): Promise<PcChange[]> {
  return (await api.get<{ changes: PcChange[] }>(`/computer/devices/chats/${encodeURIComponent(sessionId)}/changes`)).data.changes || [];
}

/** Put files back as they were before this chat's agents changed them; null for all. */
export async function undoPcChanges(sessionId: string, paths: string[] | null): Promise<{ path: string; ok: boolean; error?: string }[]> {
  return (await api.post<{ restored: { path: string; ok: boolean; error?: string }[] }>(`/computer/devices/chats/${encodeURIComponent(sessionId)}/undo`, { paths })).data.restored || [];
}
