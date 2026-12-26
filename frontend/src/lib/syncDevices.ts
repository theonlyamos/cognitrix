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
  /** Advertised on a live peer connection. Offline and older status APIs omit it. */
  supports_calls?: boolean;
  supports_blobs?: boolean;
  /** Whether this device acts as an always-on artifact mirror for the group. */
  mirror?: boolean;
  /** Maximum local mirror cache budget in MB. */
  mirror_budget_mb?: number;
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
  waiting_for_runs?: boolean;
}

export interface ThisDevice {
  id: string;
  name: string;
  addresses: string[];
  port: number;
  public_address: string;
  mirror?: boolean;
  mirror_budget_mb?: number;
}

export interface DevicesStatus {
  this: ThisDevice;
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

/** The most recent in-flight choice for each chat, including across navigation. */
const runsOnSaves = new Map<string, Promise<RunsOn>>();
export const pendingRunsOnSave = (sessionId: string) => runsOnSaves.get(sessionId);

/** This device lent to the group's other devices as a computer (Use as a computer). */
export interface LentComputer {
  folders: { path: string; writable: boolean }[];
  powers: ('files' | 'commands' | 'apps' | 'record')[];
  paused: boolean;
  /** An agent's screen video is being made on this device now. */
  recording?: boolean;
  /** Only sent: stop (and delete) that video now. */
  stop_recording?: boolean;
}

export const devicesApi = {
  status: async () => (await api.get<DevicesStatus>('/devices')).data,
  updateThis: async (body: { name?: string; public_address?: string; mirror?: boolean; mirror_budget_mb?: number }) =>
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
  computer: async () => (await api.get<LentComputer>('/devices/computer')).data,
  setComputer: async (body: Partial<LentComputer>) => (await api.put<LentComputer>('/devices/computer', body)).data,
  /** Which device runs a chat's turns (picked in the computer chip), and one running a turn of it now. */
  runsOn: async (sessionId: string) => {
    await pendingRunsOnSave(sessionId)?.catch(() => {});
    return (await api.get<RunsOn>(`/devices/chats/${encodeURIComponent(sessionId)}/runs-on`)).data;
  },
  /** ``computer`` (the computer chip's one pick): the chat's computer saved in the same request. */
  setRunsOn: async (sessionId: string, device: string | null, computer?: string | null) => {
    const save = async () => (await api.put<RunsOn>(
      `/devices/chats/${encodeURIComponent(sessionId)}/runs-on`,
      computer === undefined ? { device } : { device, computer },
    )).data;
    const previous = pendingRunsOnSave(sessionId);
    const pending = previous ? previous.then(save, save) : save();
    runsOnSaves.set(sessionId, pending);
    try {
      return await pending;
    } finally {
      if (pendingRunsOnSave(sessionId) === pending) runsOnSaves.delete(sessionId);
    }
  },
  inspectHandoff: async (
    sessionId: string,
    params?: { source_path?: string; target_device?: string; target_path?: string; include_secrets?: boolean },
  ) => (await api.get<HandoffInspectResult>(
    `/devices/chats/${encodeURIComponent(sessionId)}/handoff/inspect`,
    { params },
  )).data,
  startHandoff: async (sessionId: string, body: HandoffStartBody) => (await api.post<HandoffTransfer>(
    `/devices/chats/${encodeURIComponent(sessionId)}/handoff`,
    body,
  )).data,
  getHandoff: async (handoffId: string) => (await api.get<HandoffTransfer>(
    `/devices/handoffs/${encodeURIComponent(handoffId)}`,
  )).data,
};

export interface RunsOn {
  /** The saved device id (including this device), or null to follow the sender. */
  runs_on: string | null;
  running_on: string | null;
  running_on_name: string | null;
  /** The chat's computer, when it was saved in the same request. */
  computer?: string | null;
}

export interface HandoffBlocker {
  code: string;
  message: string;
}

export interface HandoffSecretItem {
  path: string;
  reason: string;
  scope?: string;
  size?: number;
}

export interface HandoffSourceRepo {
  path: string;
  repo: {
    name: string;
    origin_url: string;
    origin_canonical: string;
    root_commits: string[];
  };
  branch: string;
  head_sha: string;
  base_head_sha: string;
  commit_count: number;
  commits: { sha: string; subject: string }[];
  staged: { path: string; status: string }[];
  unstaged: { path: string; status: string }[];
  untracked: { path: string; size: number }[];
  excluded_secrets: HandoffSecretItem[];
  include_secrets: boolean;
  estimated_bytes: number;
  ready: boolean;
  blockers: HandoffBlocker[];
}

export interface HandoffTargetRepo {
  path: string;
  exists: boolean;
  is_git_repo: boolean;
  clean: boolean;
  dirty_count?: number;
  dirty_files?: string[];
  repo_matches?: boolean;
  current_branch?: string;
  head_sha?: string;
  branch_exists?: boolean;
  branch_sha?: string | null;
  ready: boolean;
  blockers: HandoffBlocker[];
}

export interface HandoffDeviceOption {
  id: string;
  name: string;
  platform: string;
  online: boolean;
  supports_calls?: boolean | null;
}

export interface HandoffInspectResult {
  session_id: string;
  this_device: { id: string; name: string };
  devices: HandoffDeviceOption[];
  source_candidates: string[];
  source: HandoffSourceRepo | null;
  target_device: string | null;
  target: {
    device_id: string;
    device_name: string;
    target: HandoffTargetRepo | null;
    candidates: HandoffTargetRepo[];
  } | null;
}

export interface HandoffStartBody {
  target_device: string;
  source_path?: string;
  target_path?: string;
  include_secrets?: boolean;
  stash_on_sender?: boolean;
  switch_thread?: boolean;
}

export interface HandoffTransfer {
  id: string;
  session_id: string;
  source_device: string;
  source_device_name?: string;
  target_device: string;
  target_device_name: string;
  source_path: string;
  target_path: string;
  status: 'preparing' | 'transferring' | 'applying' | 'completed' | 'failed';
  stage: string;
  created_at: string;
  completed_at: string | null;
  include_secrets: boolean;
  stash_on_sender: boolean;
  switch_thread: boolean;
  excluded_secrets: HandoffSecretItem[];
  applied?: {
    ok: boolean;
    target_path: string;
    branch: string;
    head_sha: string;
    commit_count: number;
    staged_count: number;
    unstaged_count: number;
    untracked_count: number;
    folders_updated?: boolean;
  } | null;
  stashed: boolean;
  stash_ref: string;
  stash_note: string;
  thread_switched: boolean;
  error_code: string;
  error: string;
}
