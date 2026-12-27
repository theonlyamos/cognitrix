import { useSyncExternalStore } from 'react';
import {
  desktop,
  isDesktop,
  onDesktopEvent,
  type UpdateInfo,
  type UpdateProgress,
  type UpdateStatus,
} from '@/lib/desktop';
import { tr } from '@/lib/i18n';

const DEFERRED_KEY = 'cognitrix.update.deferredVersion';
const UPDATE_SYNC_CHANNEL = 'cognitrix-desktop-update';

type UpdateSyncMessage =
  | { type: 'defer'; version: string | null }
  | { type: 'dismiss-error' }
  | { type: 'sync-request' }
  | { type: 'sync-state'; deferredVersion: string | null };

function readDeferred(): string | null {
  try {
    return typeof sessionStorage !== 'undefined' ? sessionStorage.getItem(DEFERRED_KEY) : null;
  } catch {
    return null;
  }
}

function writeDeferred(version: string | null): void {
  try {
    if (typeof sessionStorage === 'undefined') return;
    if (version) sessionStorage.setItem(DEFERRED_KEY, version);
    else sessionStorage.removeItem(DEFERRED_KEY);
  } catch {
    /* storage unavailable */
  }
}

function errorReason(err: unknown, fallback: string): string {
  return typeof err === 'string' ? err : err instanceof Error ? err.message : fallback;
}

function updateStatusEqual(a: UpdateStatus | null, b: UpdateStatus | null): boolean {
  if (a === b) return true;
  if (!a || !b) return false;
  return (
    a.enabled === b.enabled &&
    a.current === b.current &&
    a.phase === b.phase &&
    a.version === b.version &&
    a.notes === b.notes &&
    a.downloaded === b.downloaded &&
    a.total === b.total &&
    a.error === b.error
  );
}

export interface DesktopUpdateSnapshot {
  status: UpdateStatus | null;
  hydrated: boolean;
  deferred: boolean;
  checking: boolean;
  error: string | null;
}

export interface DesktopUpdateHook extends DesktopUpdateSnapshot {
  install: () => Promise<void>;
  check: () => Promise<UpdateInfo | null>;
  defer: () => void;
  dismissError: () => void;
}

interface StoreState {
  status: UpdateStatus | null;
  hydrated: boolean;
  deferredVersion: string | null;
  checking: boolean;
  localError: string | null;
}

const EMPTY_SNAPSHOT: DesktopUpdateSnapshot = Object.freeze({
  status: null,
  hydrated: false,
  deferred: false,
  checking: false,
  error: null,
});

const listeners = new Set<() => void>();

let state: StoreState = {
  status: null,
  hydrated: false,
  deferredVersion: null,
  checking: false,
  localError: null,
};

let snapshot: DesktopUpdateSnapshot = EMPTY_SNAPSHOT;
let started = false;
let hasStatusApi = false;
let runGen = 0;
let statusEventGen = 0;
let progressEventGen = 0;
let stopStatus: (() => void) | null = null;
let stopProgress: (() => void) | null = null;
let syncChannel: BroadcastChannel | null = null;
let inFlightCheck: Promise<UpdateInfo | null> | null = null;

function buildSnapshot(): DesktopUpdateSnapshot {
  const { status, hydrated, deferredVersion, checking, localError } = state;
  const deferred = Boolean(status?.version && deferredVersion === status.version);
  const error = localError ?? status?.error ?? null;
  return {
    status,
    hydrated,
    deferred,
    checking: checking || status?.phase === 'checking',
    error,
  };
}

function emit(): void {
  snapshot = buildSnapshot();
  for (const listener of listeners) listener();
}

function postSync(msg: UpdateSyncMessage): void {
  try {
    syncChannel?.postMessage(msg);
  } catch {
    /* channel unavailable or closed */
  }
}

function syncDeferredForVersion(version: string | null): boolean {
  if (version && state.deferredVersion && state.deferredVersion !== version) {
    state = { ...state, deferredVersion: null };
    writeDeferred(null);
    return true;
  }
  return false;
}

function applyStatus(next: UpdateStatus, opts?: { markHydrated?: boolean }): void {
  const deferredChanged = syncDeferredForVersion(next.version);
  const statusChanged = !updateStatusEqual(state.status, next);
  const keepLocalError =
    state.localError !== null &&
    next.error === null &&
    (next.phase === 'idle' || next.phase === 'ready') &&
    state.status?.phase !== 'error' &&
    (!next.version || next.version === state.status?.version);
  const nextLocalError = keepLocalError ? state.localError : null;
  const errorChanged = state.localError !== nextLocalError;
  const hydratedChanged = Boolean(opts?.markHydrated && !state.hydrated);
  if (!deferredChanged && !statusChanged && !errorChanged && !hydratedChanged) return;
  state = {
    ...state,
    status: next,
    localError: nextLocalError,
    hydrated: opts?.markHydrated ? true : state.hydrated,
  };
  emit();
}

function applyProgress(progress: UpdateProgress | null): void {
  if (progress) {
    const deferredChanged = syncDeferredForVersion(progress.version);
    const prev = state.status;
    const nextStatus: UpdateStatus = {
      enabled: prev?.enabled ?? true,
      current: prev?.current ?? '',
      phase: progress.phase,
      version: progress.version,
      notes: prev?.version === progress.version ? (prev?.notes ?? null) : null,
      downloaded: progress.downloaded,
      total: progress.total,
      error: null,
    };
    const statusChanged = !updateStatusEqual(prev, nextStatus);
    const errorChanged = state.localError !== null;
    if (!deferredChanged && !statusChanged && !errorChanged) return;
    state = {
      ...state,
      localError: null,
      status: nextStatus,
    };
    emit();
    return;
  }

  // `null` signals the install/download stream ended without restart.
  // When the shell supports `update-status`, let `update-status` own the final phase.
  const prev = state.status;
  if (!prev) return;
  if (!hasStatusApi && (prev.phase === 'installing' || prev.phase === 'downloading')) {
    const nextStatus: UpdateStatus = {
      ...prev,
      phase: 'idle',
      downloaded: 0,
      total: null,
    };
    if (updateStatusEqual(prev, nextStatus)) return;
    state = {
      ...state,
      status: nextStatus,
    };
    emit();
  }
}

function clearErrorLocally(): void {
  const cur = state.status;
  const nextStatus: UpdateStatus | null = cur
    ? {
        ...cur,
        phase: cur.phase === 'error' ? 'idle' : cur.phase,
        error: null,
      }
    : null;
  if (state.localError === null && updateStatusEqual(cur, nextStatus)) return;
  state = {
    ...state,
    localError: null,
    status: nextStatus,
  };
  emit();
}

async function hydrate(gen: number): Promise<void> {
  const status = await desktop.updateStatus();
  if (gen !== runGen || !isDesktop()) return;
  if (status) {
    hasStatusApi = true;
    if (statusEventGen < gen) {
      applyStatus(status, { markHydrated: true });
    } else if (!state.hydrated) {
      state = { ...state, hydrated: true };
      emit();
    }
    return;
  }

  // Older desktop shell fallback: version from getSettings, active progress from updateProgress.
  const [settings, progress] = await Promise.all([
    desktop.getSettings().catch(() => null),
    desktop.updateProgress(),
  ]);
  if (gen !== runGen || !isDesktop()) return;
  if (statusEventGen >= gen) {
    if (!state.hydrated) {
      state = { ...state, hydrated: true };
      emit();
    }
    return;
  }

  const current = settings?.version ?? state.status?.current ?? '';
  if (progress && progressEventGen < gen) {
    applyStatus(
      {
        enabled: state.status?.enabled ?? true,
        current,
        phase: progress.phase,
        version: progress.version,
        notes: state.status?.notes ?? null,
        downloaded: progress.downloaded,
        total: progress.total,
        error: null,
      },
      { markHydrated: true },
    );
  } else if (current && !state.status && progressEventGen < gen) {
    applyStatus(
      {
        enabled: false,
        current,
        phase: 'idle',
        version: null,
        notes: null,
        downloaded: 0,
        total: null,
        error: null,
      },
      { markHydrated: true },
    );
  } else if (current && state.status && !state.status.current) {
    applyStatus({ ...state.status, current }, { markHydrated: true });
  } else if (!state.hydrated) {
    state = { ...state, hydrated: true };
    emit();
  }
}

async function boot(gen: number): Promise<void> {
  const [offStatus, offProgress] = await Promise.all([
    onDesktopEvent<UpdateStatus>('update-status', (payload) => {
      if (gen !== runGen || !payload) return;
      hasStatusApi = true;
      statusEventGen = gen;
      applyStatus(payload);
    }).catch(() => null),
    onDesktopEvent<UpdateProgress | null>('update-progress', (payload) => {
      if (gen !== runGen) return;
      progressEventGen = gen;
      applyProgress(payload);
    }).catch(() => null),
  ]);

  if (gen !== runGen || !isDesktop()) {
    offStatus?.();
    offProgress?.();
    return;
  }

  stopStatus = offStatus;
  stopProgress = offProgress;

  await hydrate(gen);
}

function openSyncChannel(gen: number): void {
  if (typeof BroadcastChannel === 'undefined') return;
  try {
    const ch = new BroadcastChannel(UPDATE_SYNC_CHANNEL);
    ch.onmessage = (event: MessageEvent<UpdateSyncMessage>) => {
      if (gen !== runGen || !isDesktop()) return;
      const msg = event.data;
      if (!msg || typeof msg !== 'object') return;
      if (msg.type === 'defer') {
        const nextDeferred = typeof msg.version === 'string' && msg.version ? msg.version : null;
        if (state.deferredVersion !== nextDeferred) {
          state = { ...state, deferredVersion: nextDeferred };
          writeDeferred(nextDeferred);
          emit();
        }
      } else if (msg.type === 'dismiss-error') {
        clearErrorLocally();
      } else if (msg.type === 'sync-request') {
        if (state.deferredVersion) {
          postSync({ type: 'sync-state', deferredVersion: state.deferredVersion });
        }
      } else if (msg.type === 'sync-state') {
        const incoming =
          typeof msg.deferredVersion === 'string' && msg.deferredVersion ? msg.deferredVersion : null;
        if (incoming && !state.deferredVersion) {
          if (state.status?.version && state.status.version !== incoming) return;
          state = { ...state, deferredVersion: incoming };
          writeDeferred(incoming);
          emit();
        }
      }
    };
    syncChannel = ch;
    if (!state.deferredVersion) {
      postSync({ type: 'sync-request' });
    }
  } catch {
    syncChannel = null;
  }
}

function start(): void {
  if (started || !isDesktop()) return;
  started = true;
  const gen = ++runGen;

  const storedDeferred = readDeferred();
  if (storedDeferred !== state.deferredVersion) {
    state = { ...state, deferredVersion: storedDeferred };
    snapshot = buildSnapshot();
  }

  openSyncChannel(gen);
  void boot(gen);
}

function stop(): void {
  runGen++;
  started = false;
  inFlightCheck = null;
  if (state.checking) {
    state = { ...state, checking: false };
    snapshot = buildSnapshot();
  }
  stopStatus?.();
  stopStatus = null;
  stopProgress?.();
  stopProgress = null;
  if (syncChannel) {
    try {
      syncChannel.close();
    } catch {
      /* ignore */
    }
    syncChannel = null;
  }
}

function subscribe(listener: () => void): () => void {
  if (!isDesktop()) return () => {};
  listeners.add(listener);
  if (listeners.size === 1) start();
  return () => {
    listeners.delete(listener);
    if (listeners.size === 0) stop();
  };
}

function getSnapshot(): DesktopUpdateSnapshot {
  if (!isDesktop()) return EMPTY_SNAPSHOT;
  return snapshot;
}

function getCurrentVersionSnapshot(): string {
  if (!isDesktop()) return '';
  return state.status?.current?.trim() || '';
}

function check(): Promise<UpdateInfo | null> {
  if (!isDesktop()) return Promise.resolve(null);
  if (inFlightCheck) return inFlightCheck;

  const gen = runGen;
  state = { ...state, checking: true, localError: null };
  emit();

  let run: Promise<UpdateInfo | null> | null = null;
  run = (async (): Promise<UpdateInfo | null> => {
    try {
      const info = await desktop.checkForUpdate();
      if (gen !== runGen || !isDesktop()) return null;
      if (!info) {
        state = { ...state, checking: false };
        emit();
        return null;
      }

      syncDeferredForVersion(info.available);

      if (hasStatusApi) {
        let nextStatus = state.status;
        if (!nextStatus) {
          const reconciled = await desktop.updateStatus();
          if (gen !== runGen || !isDesktop()) return null;
          if (state.status) {
            nextStatus = state.status;
          } else if (reconciled) {
            syncDeferredForVersion(reconciled.version);
            nextStatus = reconciled;
          }
        }
        state = {
          ...state,
          checking: false,
          localError: null,
          status: nextStatus,
        };
        emit();
        return info;
      }

      // Legacy shell without update_status / update-status: synthesize UpdateStatus from UpdateInfo.
      const prev = state.status;
      let nextPhase = prev?.phase ?? 'idle';
      if (info.available) {
        if (info.downloaded === true) {
          nextPhase = 'ready';
        } else if (
          prev?.version === info.available &&
          (prev.phase === 'downloading' || prev.phase === 'ready' || prev.phase === 'installing')
        ) {
          nextPhase = prev.phase;
        } else if (info.downloaded === undefined) {
          nextPhase = 'ready';
        } else {
          nextPhase = 'downloading';
        }
      } else if (nextPhase !== 'installing') {
        nextPhase = 'idle';
      }

      state = {
        ...state,
        checking: false,
        localError: null,
        status: {
          enabled: info.enabled,
          current: info.current,
          phase: nextPhase,
          version: info.available,
          notes: info.notes ?? (prev?.version === info.available ? prev.notes : null),
          downloaded: info.available && prev?.version === info.available ? prev.downloaded : 0,
          total: info.available && prev?.version === info.available ? prev.total : null,
          error: null,
        },
      };
      emit();
      return info;
    } catch (err) {
      if (gen !== runGen || !isDesktop()) return null;
      state = {
        ...state,
        checking: false,
        localError: errorReason(err, tr('ui.settings.couldnTCheckForUpdates')),
      };
      emit();
      return null;
    } finally {
      if (inFlightCheck === run) {
        inFlightCheck = null;
      }
    }
  })();

  inFlightCheck = run;
  return run;
}

async function install(): Promise<void> {
  if (!isDesktop()) return;
  const prev = state.status;
  if (prev?.phase === 'installing' || prev?.phase === 'downloading') return;
  const gen = runGen;
  const optimisticPhase = prev?.phase === 'ready' ? 'installing' : 'downloading';
  state = {
    ...state,
    localError: null,
    status: {
      enabled: prev?.enabled ?? true,
      current: prev?.current ?? '',
      phase: optimisticPhase,
      version: prev?.version ?? null,
      notes: prev?.notes ?? null,
      downloaded: optimisticPhase === 'downloading' ? 0 : (prev?.downloaded ?? 0),
      total: optimisticPhase === 'downloading' ? null : (prev?.total ?? null),
      error: null,
    },
  };
  emit();
  try {
    await desktop.installUpdate();
  } catch (err) {
    if (gen !== runGen || !isDesktop()) return;
    if (hasStatusApi) {
      const live = await desktop.updateStatus();
      if (gen !== runGen || !isDesktop()) return;
      if (live && (live.phase !== prev?.phase || live.phase === 'error')) {
        applyStatus(live);
        return;
      }
    }
    const msg = errorReason(err, tr('ui.settings.theUpdateCouldnTBe'));
    const cur = state.status;
    state = {
      ...state,
      localError: msg,
      status: {
        enabled: cur?.enabled ?? true,
        current: cur?.current ?? '',
        phase: 'error',
        version: cur?.version ?? null,
        notes: cur?.notes ?? null,
        downloaded: 0,
        total: null,
        error: msg,
      },
    };
    emit();
  }
}

function defer(): void {
  const version = state.status?.version ?? null;
  if (!version) return;
  state = { ...state, deferredVersion: version };
  writeDeferred(version);
  postSync({ type: 'defer', version });
  emit();
}

function dismissError(): void {
  clearErrorLocally();
  postSync({ type: 'dismiss-error' });
  if (!isDesktop()) return;
  const gen = runGen;
  void desktop.dismissUpdateError().then((next) => {
    if (gen !== runGen || !isDesktop() || !next) return;
    hasStatusApi = true;
    applyStatus(next);
  });
}

/** True when the shell answered `update_status` or emitted `update-status`. */
export function hasDesktopUpdateStatusApi(): boolean {
  return hasStatusApi;
}

/** Reset module-level store state between unit tests. */
export function __resetDesktopUpdateStoreForTests(opts?: { hasStatusApi?: boolean }): void {
  stop();
  listeners.clear();
  hasStatusApi = Boolean(opts?.hasStatusApi);
  statusEventGen = 0;
  progressEventGen = 0;
  inFlightCheck = null;
  state = {
    status: null,
    hydrated: false,
    deferredVersion: null,
    checking: false,
    localError: null,
  };
  snapshot = EMPTY_SNAPSHOT;
  writeDeferred(null);
}

/** Subscribe only to the installed desktop version so callers don't re-render on progress ticks. */
export function useDesktopCurrentVersion(): string {
  return useSyncExternalStore(subscribe, getCurrentVersionSnapshot, () => '');
}

export function useDesktopUpdate(): DesktopUpdateHook {
  const snap = useSyncExternalStore(subscribe, getSnapshot, () => EMPTY_SNAPSHOT);
  return {
    ...snap,
    install,
    check,
    defer,
    dismissError,
  };
}
