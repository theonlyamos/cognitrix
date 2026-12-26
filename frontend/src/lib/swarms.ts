import { useCallback, useEffect, useRef, useState, useSyncExternalStore } from 'react';
import { api } from '@/lib/api';

export type WorkerStatus = 'queued' | 'running' | 'reviewing' | 'done' | 'failed' | 'stopped';

export interface SwarmWorker {
  id: string;
  name: string;
  role: string;
  agent_id: string;
  agent_name: string;
  model: string;
  brief: string;
  depends_on: string[];
  may_edit: boolean;
  status: WorkerStatus;
  stalled: boolean;
  chat_id: string;
  summary: string;
  error: string;
  tokens: number;
  review: string;
  review_notes?: string;
  changed: number;
  branch: string;
  merged: boolean;
  added_by: string;
  last_step: string;
  /** Its agent's coding CLI could not run here: why, and it used `model` instead. */
  instead_of?: string;
  /** A planned part: what will happen because its agent's coding CLI can't run here. */
  cli_note?: string;
  /** The sandbox desktop its turns use while it works ('' before it starts, or on a paired PC). */
  desktop?: string;
  /** The provider of `model` ('' = its agent's own model). */
  provider?: string;
  /** How its model was chosen: lead, person, settings, agent_page or auto. */
  model_picked?: string;
  /** The model picked for it failed at once, so it ran on its agent's own model: why. */
  fallback?: string;
  /** Reasoning effort for its turns ('' = its agent's own). */
  effort?: string;
  /** The kind of job (research, extract, code, review, write, vision, reason). */
  kind?: string;
  /** Made up for this swarm by the lead, with its own instructions. */
  temporary?: boolean;
  instructions?: string;
  /** Tool sets or tool names the lead gave it ([] = the usual ones). */
  tools?: string[];
  /** Its token cap (0 = none). */
  max_tokens?: number;
  /** About what it cost in dollars, at list prices. */
  cost?: number;
  /** 0 = under cap, 1 = soft-capped (asked to wrap up), 2 = stopped at hard cap. */
  capped?: number;
  /** Warned near its token cap; it is wrapping up (or wrapped up after hitting soft cap). */
  cap_warned?: boolean;
  /** Stopped at its token cap: its result is what it had so far. */
  cut_short?: boolean;
  /** What its last turn had written when it was stopped. */
  stopped_partial?: string;
  started_at?: string;
  finished_at?: string;
}

export interface Swarm {
  id: string;
  session_id: string;
  agent_name: string;
  title: string;
  mode: 'fanout' | 'best_of';
  /** planned: written down by a Project team lead, waiting for the person's Start. */
  status: 'planned' | 'starting' | 'running' | 'done' | 'partial_failed' | 'failed' | 'stopped';
  stop_reason: string;
  /** Who a planned part can be given to (the project's agents; the lead first). */
  /** cli_note / cli_note_look: what a part given to this agent will run on when its coding CLI can't run here. */
  team?: { id: string; name: string; lead: boolean; cli_note?: string; cli_note_look?: string }[];
  project_id?: string;
  task_id?: string;
  run_id?: string;
  judge: { winner?: string; verdict?: string };
  ledger: { total: number; done: number; failed: number; stopped: number; running: number; queued: number; capped?: number; cut_short?: number; tokens: number; token_budget: number };
  started_at: string;
  finished_at: string;
  workers: SwarmWorker[];
}

/** A change to a planned part, sent with Start: the agent (by id, since two
 *  agents can share a name), its job, or leaving it out. */
export interface PlanChange {
  name: string;
  agent_id?: string;
  brief?: string;
  remove?: boolean;
  /** 'provider/model', a size (small, medium, large) or '' for its agent's own. */
  model?: string;
  effort?: string;
  /** Own instructions: the part becomes a temporary worker. */
  instructions?: string;
}

export type PlanEdit = Omit<PlanChange, 'name'>;
type PlanEdits = Record<string, PlanEdit>;

// One set of changes per plan, shared by every card that shows it (the chat
// and the sidebar), so both always start the same version of the plan.
const planEdits = new Map<string, PlanEdits>();
const planListeners = new Set<() => void>();
const NO_EDITS: PlanEdits = {};
const emitPlanEdits = () => planListeners.forEach((fn) => fn());
const subscribePlanEdits = (fn: () => void) => {
  planListeners.add(fn);
  return () => { planListeners.delete(fn); };
};

export function usePlanEdits(swarmId: string) {
  const edits = useSyncExternalStore(subscribePlanEdits, () => planEdits.get(swarmId) ?? NO_EDITS);
  const change = useCallback((name: string, e: PlanEdit) => {
    const current = planEdits.get(swarmId) ?? NO_EDITS;
    planEdits.set(swarmId, { ...current, [name]: { ...current[name], ...e } });
    emitPlanEdits();
  }, [swarmId]);
  const clear = useCallback(() => {
    planEdits.delete(swarmId);
    emitPlanEdits();
  }, [swarmId]);
  return { edits, change, clear };
}

export interface SwarmLimits {
  enabled: boolean;
  concurrency: number;
  max_workers: number;
  token_budget: number;
  auto_start: number;
  /** Token cap of a worker that only reads, and of one that edits (0 = none). */
  reader_cap: number;
  editor_cap: number;
  /** The model for each kind of job ('default' for any kind): 'provider/model' or a size. */
  worker_models: Record<string, string>;
  worker_effort: string;
  blocked_providers: string[];
  /** Providers an admin limited this person's workers to ([] = any). */
  admin_providers: string[];
  kinds: string[];
  ceilings: { concurrency: number; max_workers: number; token_budget: number };
}

/** A model the person's workers can use now. Prices are $ per 1M tokens. */
export interface WorkerModel {
  provider: string;
  model: string;
  size: string;
  tags: string[];
  efforts: string[];
  price_in: number | null;
  price_out: number | null;
  /** False for a model without notes (the lead's own, a custom one). */
  notes: boolean;
}

export interface WorkerModelMenu {
  models: WorkerModel[];
  kinds: Record<string, { size: string; tags: string[]; effort: string }>;
  efforts: string[];
}

/** The models workers can use, for the pickers. A new ``reload`` value
 *  fetches the list again (after a change to which providers are allowed). */
export function useWorkerModels(enabled = true, reload = 0): WorkerModelMenu | null {
  const [menu, setMenu] = useState<WorkerModelMenu | null>(null);
  useEffect(() => {
    if (!enabled) return;
    let live = true;
    api.get<WorkerModelMenu>('/swarms/models')
      .then(({ data }) => { if (live) setMenu(data); })
      .catch(() => { if (live) setMenu({ models: [], kinds: {}, efforts: [] }); });
    return () => { live = false; };
  }, [enabled, reload]);
  return menu;
}

export const modelId = (m: { provider: string; model: string }) => `${m.provider}/${m.model}`;

const FALLBACK_EFFORTS = ['low', 'medium', 'high'];

/** The efforts a planned part can pick, for the model it will run on: that
 *  model's own when the menu knows it, else the general list. */
export function effortsFor(menu: WorkerModelMenu | null, model: string): string[] {
  const found = model ? menu?.models.find((m) => modelId(m) === model || m.model === model) : undefined;
  if (found) return found.efforts;
  return menu?.efforts?.length ? menu.efforts : FALLBACK_EFFORTS;
}

/** "$0.42", "<$0.01", '' for nothing spent. */
export function costLabel(dollars: number | undefined): string {
  if (!dollars) return '';
  if (dollars < 0.01) return '<$0.01';
  return `$${dollars < 10 ? dollars.toFixed(2) : Math.round(dollars)}`;
}

export const ENDED: WorkerStatus[] = ['done', 'failed', 'stopped'];

export function tokensLabel(n: number): string {
  if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(n >= 10_000_000 ? 0 : 1)}M`;
  if (n >= 1000) return `${Math.round(n / 1000)}k`;
  return String(n);
}

/** "2 of 5 done, 1 failed" */
export function progressLabel(swarm: Swarm): string {
  const l = swarm.ledger;
  const parts = [`${l.done} of ${l.total} done`];
  if (l.failed) parts.push(`${l.failed} failed`);
  if (l.stopped) parts.push(`${l.stopped} stopped`);
  return parts.join(', ');
}

/** Content signature for a chat's swarms so Stage slot renderers refresh when
 *  worker statuses, merge state, or ledger counts change during polling. */
export function stageSwarmsSignature(swarms: Swarm[]): string {
  return JSON.stringify(swarms);
}

/** The swarms of one chat, refreshed every few seconds while any is running
 *  (or while the chat is busy, when one may be about to start). */
export function useChatSwarms(sessionId: string | null, busy: boolean) {
  const [swarms, setSwarms] = useState<Swarm[]>([]);
  const sidRef = useRef(sessionId);
  sidRef.current = sessionId;

  const load = useCallback(async () => {
    const sid = sidRef.current;
    if (!sid) {
      setSwarms([]);
      return;
    }
    try {
      const { data } = await api.get<Swarm[]>('/swarms', { params: { session_id: sid } });
      if (sidRef.current === sid) setSwarms(Array.isArray(data) ? data : []);
    } catch {
      // Keep what is shown; the next refresh tries again.
    }
  }, []);

  useEffect(() => {
    setSwarms([]);
    void load();
  }, [sessionId, load]);

  const running = swarms.some((s) => s.status === 'running');
  useEffect(() => {
    if (!sessionId || !(running || busy)) return;
    const id = window.setInterval(() => void load(), running ? 2500 : 4000);
    return () => window.clearInterval(id);
  }, [sessionId, running, busy, load]);
  // One more look when the agent's turn ends, for a swarm it started at the very end.
  useEffect(() => {
    if (!busy) void load();
  }, [busy, load]);

  const stop = useCallback(async (swarmId: string) => {
    await api.post(`/swarms/${swarmId}/stop`);
    await load();
  }, [load]);
  const stopWorker = useCallback(async (swarmId: string, name: string) => {
    await api.post(`/swarms/${swarmId}/workers/${encodeURIComponent(name)}/stop`);
    await load();
  }, [load]);
  const merge = useCallback(async (swarmId: string, name: string): Promise<string> => {
    const { data } = await api.post<{ merged: boolean; message: string }>(`/swarms/${swarmId}/workers/${encodeURIComponent(name)}/merge`);
    await load();
    return data.message;
  }, [load]);

  // The swarm Start or Drop returns is shown at once: a failed refresh after
  // them never leaves a plan's buttons on screen.
  const apply = useCallback((row: Swarm | undefined) => {
    if (row && row.id) setSwarms((prev) => prev.map((s) => (s.id === row.id ? row : s)));
  }, []);
  const startPlan = useCallback(async (swarmId: string, changes: PlanChange[]) => {
    try {
      const { data } = await api.post<Swarm>(`/swarms/${swarmId}/start`, { changes });
      apply(data);
    } finally {
      await load();
    }
  }, [load, apply]);

  // Only a plan that has not started: never stops work started from another tab.
  const dropPlan = useCallback(async (swarmId: string) => {
    try {
      const { data } = await api.post<Swarm>(`/swarms/${swarmId}/drop`);
      apply(data);
    } finally {
      await load();
    }
  }, [load, apply]);

  return { swarms, reload: load, stop, stopWorker, merge, startPlan, dropPlan };
}

/** Stop every running swarm owned by the current user. */
export async function stopAllSwarms(): Promise<{ stopped: number }> {
  const { data } = await api.post<{ stopped: number }>('/swarms/stop-all');
  return data ?? { stopped: 0 };
}

/** Stop one swarm by id. */
export async function stopSwarm(swarmId: string): Promise<void> {
  await api.post(`/swarms/${encodeURIComponent(swarmId)}/stop`);
}

const POLL_ACTIVE_MS = 5_000;
const POLL_IDLE_MS = 20_000;
const EMPTY_SWARMS: Swarm[] = [];

/**
 * Every currently running swarm for the signed-in user across all chats.
 * Polls every 5s while any swarm is active or the drawer is open, every 20s
 * otherwise, pauses while the tab is hidden, and refreshes when visible again.
 */
export function useRunningSwarms(open = false) {
  const [swarms, setSwarms] = useState<Swarm[]>(EMPTY_SWARMS);
  const [loading, setLoading] = useState(true);
  const mountedRef = useRef(true);
  const seqRef = useRef(0);
  const fetchedRef = useRef(false);

  useEffect(() => {
    mountedRef.current = true;
    return () => { mountedRef.current = false; };
  }, []);

  const refresh = useCallback(async () => {
    const seq = ++seqRef.current;
    try {
      const { data } = await api.get<Swarm[]>('/swarms');
      if (mountedRef.current && seq === seqRef.current) {
        const rows = Array.isArray(data) && data.length > 0 ? data : EMPTY_SWARMS;
        setSwarms((prev) => (rows.length === 0 && prev.length === 0 ? prev : rows));
      }
    } catch {
      // Keep the last known list; the next poll tries again.
    } finally {
      if (mountedRef.current && seq === seqRef.current) setLoading(false);
    }
  }, []);

  useEffect(() => {
    if (!fetchedRef.current) {
      fetchedRef.current = true;
      void refresh();
      return;
    }
    if (open) void refresh();
  }, [open, refresh]);

  const active = swarms.length > 0 || open;
  useEffect(() => {
    const intervalMs = active ? POLL_ACTIVE_MS : POLL_IDLE_MS;
    const timer = window.setInterval(() => {
      if (!document.hidden) void refresh();
    }, intervalMs);
    const onVisibility = () => {
      if (!document.hidden) void refresh();
    };
    document.addEventListener('visibilitychange', onVisibility);
    return () => {
      window.clearInterval(timer);
      document.removeEventListener('visibilitychange', onVisibility);
    };
  }, [active, refresh]);

  const stopOne = useCallback(async (swarmId: string) => {
    await stopSwarm(swarmId);
    await refresh();
  }, [refresh]);

  const stopAll = useCallback(async () => {
    const result = await stopAllSwarms();
    await refresh();
    return result;
  }, [refresh]);

  return { swarms, loading, refresh, stopOne, stopAll };
}
