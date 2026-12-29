import axios from 'axios';
import { api, errorMessage } from '@/lib/api';
import { setCustomAcpLabels } from '@/lib/providers';

/** One coding agent CLI on this computer (GET /system/coding-clis,
 *  cognitrix/providers/harness_updates.py). */
export interface CliJob {
  key: string;
  status: 'queued' | 'running' | 'updated' | 'unchanged' | 'failed';
  started_at: number | null;
  finished_at: number | null;
  from_version: string | null;
  to_version: string | null;
  output: string;
  message: string;
}

export interface CodingCli {
  key: string;
  label: string;
  installed: boolean;
  path: string | null;
  version: string | null;
  latest: string | null;
  /** Who installed it: npm, pnpm, bun, yarn, volta, brew, native, agy, or a
   *  manual-only one (nix, winget, choco, scoop, mise, unknown). */
  method: string | null;
  can_update: boolean;
  /** The update command to run by hand when Cognitrix can't. */
  manual: string;
  update_available: boolean;
  /** Chats it is working in right now. */
  busy: number;
  job: CliJob | null;
}

export interface CodingClis {
  clis: CodingCli[];
  /** Unix seconds. */
  checked_at: number;
}

export interface SandboxClis {
  enabled: boolean;
  running: boolean;
  /** A newer sandbox computer image is ready (it brings newer CLIs). */
  image_update?: boolean;
  clis: { key: string; label: string; version: string | null; latest: string | null; update_available: boolean }[];
  error?: string;
}

export const updating = (cli: CodingCli) => cli.job?.status === 'queued' || cli.job?.status === 'running';

export async function loadCodingClis(refresh = false): Promise<CodingClis> {
  return (await api.get<CodingClis>('/system/coding-clis', { params: refresh ? { refresh: true } : {} })).data;
}

export async function loadSandboxClis(): Promise<SandboxClis> {
  return (await api.get<SandboxClis>('/system/coding-clis/sandbox')).data;
}

export type UpdateStart = { ok: true; job: CliJob } | { ok: false; busy: boolean; message: string };

/** Ask the engine to update one CLI. A CLI working in a chat is refused
 *  (busy) unless ``force``. */
export async function updateCodingCli(key: string, force = false): Promise<UpdateStart> {
  try {
    const { data } = await api.post<{ job: CliJob }>(`/system/coding-clis/${encodeURIComponent(key)}/update`, { force });
    return { ok: true, job: data.job };
  } catch (err) {
    if (axios.isAxiosError(err) && err.response?.status === 409) {
      const detail = (err.response.data as { detail?: { message?: string } })?.detail;
      return { ok: false, busy: true, message: detail?.message || errorMessage(err) };
    }
    const detail = axios.isAxiosError(err) ? (err.response?.data as { detail?: unknown })?.detail : null;
    const message = detail && typeof detail === 'object' && 'message' in detail
      ? String((detail as { message: unknown }).message) : errorMessage(err);
    return { ok: false, busy: false, message };
  }
}

/** Plan sign-ins for the CLIs in the person's sandbox computer
 *  (/computer/sandbox/plan-signins, cognitrix/common/sandbox_plans.py).
 *  The token never comes back, only its last four characters. */
/** A Codex sign-in under way: the link to open and the code to type there. */
export interface PlanLogin {
  state: 'waiting' | 'failed';
  url: string;
  code: string;
  error: string;
  expires_at: string;
}

export interface PlanSignIn {
  harness: string;
  /** token: a pasted token (Claude Code); codex: ChatGPT device code. */
  kind?: 'token' | 'codex';
  saved: boolean;
  unreadable?: boolean;
  /** Token's last four characters, or the account's email. */
  hint: string;
  saved_at: string | null;
  plan?: string;
  /** Why a saved sign-in stopped working (the provider refused a renewal). */
  problem?: string;
  login?: PlanLogin | null;
}

export interface PlanSignIns {
  clis: Record<string, PlanSignIn>;
  /** Whether other keys reach the sandbox hidden; plan tokens always do. */
  hiding?: boolean;
}

export async function loadPlanSignIns(): Promise<PlanSignIns> {
  return (await api.get<PlanSignIns>('/computer/sandbox/plan-signins')).data;
}

export async function savePlanSignIn(cli: string, token: string): Promise<PlanSignIns> {
  return (await api.put<PlanSignIns>(`/computer/sandbox/plan-signins/${encodeURIComponent(cli)}`, { token })).data;
}

export async function removePlanSignIn(cli: string): Promise<PlanSignIns> {
  return (await api.delete<PlanSignIns>(`/computer/sandbox/plan-signins/${encodeURIComponent(cli)}`)).data;
}

/** Start signing Codex in to the person's plan (ChatGPT device code, in the sandbox). */
export async function startPlanLogin(cli: string): Promise<PlanSignIns> {
  return (await api.post<PlanSignIns>(`/computer/sandbox/plan-signins/${encodeURIComponent(cli)}/login`)).data;
}

export async function checkPlanLogin(cli: string): Promise<PlanSignIns> {
  return (await api.get<PlanSignIns>(`/computer/sandbox/plan-signins/${encodeURIComponent(cli)}/login`)).data;
}

export async function cancelPlanLogin(cli: string): Promise<PlanSignIns> {
  return (await api.delete<PlanSignIns>(`/computer/sandbox/plan-signins/${encodeURIComponent(cli)}/login`)).data;
}

/** One entry from the ACP agent registry (GET /system/coding-agents/acp/registry). */
export interface AcpRegistryAgent {
  id: string;
  name: string;
  description?: string;
  version?: string;
  homepage?: string;
  command?: string;
  args?: string[];
  installed?: boolean;
}

export interface AcpRegistryResponse {
  agents: AcpRegistryAgent[];
  cached_at: number;
  source: 'remote' | 'cache' | 'bundled';
}

/** One configured custom/registry ACP harness (GET/POST /system/coding-agents/acp/custom). */
export interface CustomAcpHarness {
  id: string;
  provider_key: string;
  label: string;
  command: string;
  args: string[];
  env_keys: string[];
  models: string[];
  enabled: boolean;
  registry_id?: string;
  installed?: boolean;
  path?: string | null;
}

export interface CustomAcpHarnessesResponse {
  harnesses: CustomAcpHarness[];
}

export interface CreateCustomAcpHarnessInput {
  id?: string;
  label: string;
  command: string;
  args?: string[];
  env?: Record<string, string>;
  models?: string[];
  registry_id?: string;
}

function isCustomAcpResponse(data: unknown): data is CustomAcpHarnessesResponse {
  if (!data || typeof data !== 'object' || 'desktop' in data) return false;
  const harnesses = (data as { harnesses?: unknown }).harnesses;
  if (!Array.isArray(harnesses)) return false;
  return harnesses.every(
    (h) => h && typeof h === 'object'
      && typeof (h as { id?: unknown }).id === 'string'
      && typeof (h as { command?: unknown }).command === 'string',
  );
}

const MISSING_ACP_ROUTE_STATUSES = new Set([403, 404, 405, 501]);

function errorHttpStatus(err: unknown): number | undefined {
  if (axios.isAxiosError(err)) return err.response?.status;
  if (err && typeof err === 'object' && 'response' in err) {
    const status = (err as { response?: { status?: unknown } }).response?.status;
    if (typeof status === 'number') return status;
  }
  return undefined;
}

/** Load configured custom ACP harnesses. Returns null ONLY when the backend does not
 *  expose the route (403/404/405/501) or returns a non-ACP fallback payload.
 *  Re-throws 5xx and network errors so callers can display an inline retry state. */
export async function loadCustomAcpHarnesses(): Promise<CustomAcpHarnessesResponse | null> {
  try {
    const res = await api.get<CustomAcpHarnessesResponse>('/system/coding-agents/acp/custom');
    const data = res?.data;
    if (!isCustomAcpResponse(data)) return null;
    setCustomAcpLabels(data.harnesses);
    return data;
  } catch (err) {
    const status = errorHttpStatus(err);
    if (status !== undefined && MISSING_ACP_ROUTE_STATUSES.has(status)) {
      return null;
    }
    throw err;
  }
}

export async function saveCustomAcpHarness(input: CreateCustomAcpHarnessInput): Promise<CustomAcpHarness> {
  const { data } = await api.post<{ harness: CustomAcpHarness }>('/system/coding-agents/acp/custom', input);
  return data.harness;
}

export async function deleteCustomAcpHarness(id: string): Promise<{ deleted: boolean }> {
  return (await api.delete<{ deleted: boolean }>(`/system/coding-agents/acp/custom/${encodeURIComponent(id)}`)).data;
}

export async function loadAcpRegistry(refresh = false): Promise<AcpRegistryResponse> {
  return (await api.get<AcpRegistryResponse>('/system/coding-agents/acp/registry', {
    params: refresh ? { refresh: 1 } : {},
  })).data;
}
