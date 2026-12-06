import { api } from '@/lib/api';

/** What a paired PC lets agents do: work with files, run commands. */
export type DevicePower = 'files' | 'commands' | 'apps' | 'tasks' | 'page' | 'act' | 'terminal';

export interface DeviceFolder {
  path: string;
  writable: boolean;
}

/** One of the person's own PCs, paired with this account. */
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
  /** Its machine name on the tailnet, when it paired through the Tailscale private address. */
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

/** A PC on my tailnet asking to pair without a code, waiting for my yes. */
export interface PairRequest {
  id: string;
  name: string;
  platform: string;
  /** The Tailscale login the PC is signed in as (linked to my account). */
  login: string;
  /** Its machine name on the tailnet, '' when unknown. */
  node: string;
  address: string;
  client: 'desktop' | 'cli';
  expires_in: number;
}

export async function pairRequests(): Promise<PairRequest[]> {
  return (await api.get<{ requests: PairRequest[] }>('/computer/devices/pair-requests')).data.requests || [];
}

export async function answerPairRequest(id: string, approve: boolean): Promise<PairRequest[]> {
  const { data } = await api.post<{ requests: PairRequest[] }>(
    `/computer/devices/pair-requests/${encodeURIComponent(id)}/${approve ? 'approve' : 'deny'}`);
  return data.requests || [];
}

export interface PairCode {
  code: string;
  expires_in: number;
  /** This server's address, for `cognitrix connect`. */
  server: string;
}

export type PairCodeStatus =
  | { status: 'waiting'; expires_in: number }
  | { status: 'expired' }
  | { status: 'paired'; device_id: string; device?: PairedDevice };

async function everyDevice(): Promise<PairedDevice[]> {
  return (await api.get<{ devices: PairedDevice[] }>('/computer/devices')).data.devices || [];
}

/** The person's paired PCs: the computers a chat, project or task can work on. */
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

export async function makePairCode(): Promise<PairCode> {
  return (await api.post<PairCode>('/computer/devices/pair-codes')).data;
}

export async function pairCodeStatus(code: string): Promise<PairCodeStatus> {
  return (await api.get<PairCodeStatus>(`/computer/devices/pair-codes/${encodeURIComponent(code)}`)).data;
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

// ── Desktop app: link this PC to a web account ──

export interface PcLink {
  linked: boolean;
  server: string;
  account: string;
  device_id: string;
  name: string;
  folders: DeviceFolder[];
  powers: DevicePower[];
  paused: boolean;
  /** Connection to the web account: online, connecting, offline, unpaired. */
  status: string;
  error: string | null;
  connected_since: string | null;
  default_name: string;
  platform: string;
  /** Where this PC's sign-in is kept: Credential Manager, Keychain, Secret Service or a file path. */
  token_kept_in?: string;
  /** Every address of the server this link keeps, the tailnet one first. */
  servers?: string[];
  /** The address the connection is on right now. */
  connected_to?: string;
}

/** A Cognitrix server found on this PC's tailnet. */
export interface FoundServer {
  name: string;
  server: string;
  version: string;
  /** This PC's Tailscale login is linked to an account there: it can pair without a code. */
  ask_to_pair: boolean;
}

export async function findServers(): Promise<FoundServer[]> {
  return (await api.get<{ servers: FoundServer[] }>('/computer/link/find')).data.servers || [];
}

/** This PC's request to pair without a code: none, pending, approved, denied or expired. */
export interface AskedPairing {
  status: 'none' | 'pending' | 'approved' | 'denied' | 'expired' | 'used';
  server: string;
  account: string;
}

export async function askServer(server: string, name: string): Promise<AskedPairing> {
  return (await api.post<AskedPairing>('/computer/link/ask', { server, name })).data;
}

export async function askedPairing(): Promise<AskedPairing> {
  return (await api.get<AskedPairing>('/computer/link/ask')).data;
}

export async function forgetAskedPairing(): Promise<void> {
  await api.delete('/computer/link/ask');
}

export async function finishAskedPairing(body: { name: string; folders: DeviceFolder[]; powers: DevicePower[] }): Promise<PcLink> {
  return (await api.post<PcLink>('/computer/link/ask/finish', body)).data;
}

export async function getPcLink(): Promise<PcLink> {
  return (await api.get<PcLink>('/computer/link')).data;
}

/** Whose account a code belongs to, before anything is allowed. */
export async function previewPcLink(server: string, code: string): Promise<{ account: string; expires_in: number }> {
  return (await api.post<{ account: string; expires_in: number }>('/computer/link/preview', { server, code })).data;
}

export async function makePcLink(body: { server: string; code: string; name: string; folders: DeviceFolder[]; powers: DevicePower[] }): Promise<PcLink> {
  return (await api.post<PcLink>('/computer/link', body)).data;
}

export async function changePcLink(patch: Partial<Pick<PcLink, 'name' | 'folders' | 'powers' | 'paused'>>): Promise<PcLink> {
  return (await api.patch<PcLink>('/computer/link', patch)).data;
}

export async function removePcLink(): Promise<PcLink> {
  return (await api.delete<PcLink>('/computer/link')).data;
}

/** A fresh picture of the PC's screen (only when the PC allows apps). */
export async function deviceScreen(id: string): Promise<{ image: string; at: number }> {
  return (await api.get<{ image: string; at: number }>(`/computer/devices/${encodeURIComponent(id)}/screen`)).data;
}

// ── Desktop app: hand tasks to the linked web account ──

export interface SentTask {
  id: string;
  title: string;
  status: string;
  result: string;
  /** The task on the web account. */
  url: string;
}

export async function remoteAgents(): Promise<{ id: string; name: string }[]> {
  return (await api.get<{ agents: { id: string; name: string }[] }>('/computer/link/remote/agents')).data.agents || [];
}

export async function sendTaskToWeb(body: { title: string; description: string; steps: string[]; agent_id: string | null }): Promise<{ task_id: string; url: string }> {
  return (await api.post<{ task_id: string; url: string }>('/computer/link/remote/tasks', body)).data;
}

export async function sentTasks(): Promise<SentTask[]> {
  return (await api.get<{ tasks: SentTask[] }>('/computer/link/remote/tasks')).data.tasks || [];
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
