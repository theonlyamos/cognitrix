import { api } from '@/lib/api';

/** One device in the person's device group (Settings › Devices). */
export interface SyncDevice {
  id: string;
  name: string;
  platform: string;
  version: string;
  added_at: string | null;
  removed_at: string | null;
  this: boolean;
  online: boolean;
  /** Unix seconds of the last change swapped with it. */
  synced_at: number | null;
  /** The address it was last reached at. */
  route: string;
  error: string;
  /** This device's changes it hasn't had yet (null: not known). */
  to_send: number | null;
}

export interface PairRequest {
  id: string;
  device: string;
  name: string;
  platform: string;
  version: string;
  check: string;
  at: number;
  address: string;
}

export interface JoinState {
  state?: 'connecting' | 'waiting' | 'finalizing' | 'joined' | 'denied' | 'failed' | 'canceled';
  address?: string;
  check?: string;
  name?: string;
  message?: string;
  /** The mode the join was started with (start fresh or keep and merge). */
  fresh?: boolean;
}

export interface DevicesStatus {
  this: { id: string; name: string; addresses: string[]; port: number; public_address: string };
  unavailable: string;
  listen_error?: string;
  grouped: boolean;
  removed?: boolean;
  mine: boolean;
  devices: SyncDevice[];
  requests: PairRequest[];
  join: JoinState;
  code_open?: boolean;
  to_collect?: number;
}

export interface PairCode {
  code: string;
  expires_in: number;
  addresses: string[];
  port: number;
  name: string;
}

export interface FoundDevice {
  device: string;
  name: string;
  address: string;
  via: 'network' | 'tailscale';
  pairing: boolean;
  version: string;
}

export const devicesApi = {
  status: async () => (await api.get<DevicesStatus>('/devices')).data,
  updateThis: async (body: { name?: string; public_address?: string }) =>
    (await api.patch<DevicesStatus>('/devices/this', body)).data,
  makeCode: async () => (await api.post<PairCode>('/devices/pair-code')).data,
  cancelCode: async () => { await api.delete('/devices/pair-code'); },
  allow: async (id: string) => (await api.post<DevicesStatus>(`/devices/requests/${encodeURIComponent(id)}/allow`)).data,
  deny: async (id: string) => (await api.post<DevicesStatus>(`/devices/requests/${encodeURIComponent(id)}/deny`)).data,
  join: async (body: { address: string; code: string; fresh: boolean }) =>
    (await api.post<JoinState>('/devices/join', body)).data,
  joinStatus: async () => (await api.get<JoinState>('/devices/join')).data,
  cancelJoin: async () => { await api.delete('/devices/join'); },
  find: async () => (await api.post<{ found: FoundDevice[] }>('/devices/find')).data.found,
  syncNow: async () => { await api.post('/devices/sync-now'); },
  /** ``untold``: devices that weren't online to hear it (remove this one there). */
  leave: async () => (await api.post<DevicesStatus & { untold?: string[] }>('/devices/leave')).data,
  remove: async (id: string) => (await api.delete<DevicesStatus>(`/devices/${encodeURIComponent(id)}`)).data,
  /** Which device runs a chat's turns ("Runs on"), and one running a turn of it now. */
  runsOn: async (sessionId: string) =>
    (await api.get<RunsOn>(`/devices/chats/${encodeURIComponent(sessionId)}/runs-on`)).data,
};

export interface RunsOn {
  /** Another device of the group, or null: where each message is sent from. */
  runs_on: string | null;
  running_on: string | null;
  running_on_name: string | null;
}
