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

export interface DesktopUpdateSnapshot {
  status: UpdateStatus | null;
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
  deferredVersion: string | null;
  checking: boolean;
  localError: string | null;
}

const EMPTY_SNAPSHOT: DesktopUpdateSnapshot = Object.freeze({
  status: null,
  deferred: false,
  checking: false,
  error: null,
});

const listeners = new Set<() => void>();

let state: StoreState = {
  status: null,
  deferredVersion: null,
  checking: false,
  localError: null,
};

let snapshot: DesktopUpdateSnapshot = EMPTY_SNAPSHOT;
let started = false;
let hasStatusApi = false;
let runGen = 0;
let statusEventGen = 0;
let stopStatus: (() => void) | null = null;
let stopProgress: (() => void) | null = null;

function buildSnapshot(): DesktopUpdateSnapshot {
  const { status, deferredVersion, checking, localError } = state;
  const deferred = Boolean(status?.version && deferredVersion === status.version);
  const error = localError ?? status?.error ?? null;
  return {
    status,
    deferred,
    checking: checking || status?.phase === 'checking',
    error,
  };
}

function emit(): void {
  snapshot = buildSnapshot();
  for (const listener of listeners) listener();
}

function syncDeferredForVersion(version: string | null): void {
  if (version && state.deferredVersion && state.deferredVersion !== version) {
    state.deferredVersion = null;
    writeDeferred(null);
  }
}

function applyStatus(next: UpdateStatus): void {
  syncDeferredForVersion(next.version);
  state = {
    ...state,
    status: next,
    localError: null,
  };
  emit();
}

function applyProgress(progress: UpdateProgress | null): void {
  if (progress) {
    syncDeferredForVersion(progress.version);
    const prev = state.status;
    state = {
      ...state,
      localError: null,
      status: {
        enabled: prev?.enabled ?? true,
        current: prev?.current ?? '',
        phase: progress.phase,
        version: progress.version,
        notes: prev?.version === progress.version ? (prev?.notes ?? null) : null,
        downloaded: progress.downloaded,
        total: progress.total,
        error: null,
      },
    };
    emit();
    return;
  }

  // `null` signals the install/download stream ended without restart.
  // When the shell supports `update-status`, let `update-status` own the final phase
  // unless we are stuck in `installing` with no newer status event.
  const prev = state.status;
  if (!prev) return;
  if (!hasStatusApi && (prev.phase === 'installing' || prev.phase === 'downloading')) {
    state = {
      ...state,
      status: {
        ...prev,
        phase: 'idle',
        downloaded: 0,
        total: null,
      },
    };
    emit();
  }
}

async function hydrate(gen: number): Promise<void> {
  const status = await desktop.updateStatus();
  if (gen !== runGen || !isDesktop()) return;
  if (status) {
    hasStatusApi = true;
    if (statusEventGen < gen) {
      applyStatus(status);
    }
    return;
  }

  // Older desktop shell fallback: version from getSettings, active progress from updateProgress.
  const [settings, progress] = await Promise.all([
    desktop.getSettings().catch(() => null),
    desktop.updateProgress(),
  ]);
  if (gen !== runGen || !isDesktop() || statusEventGen >= gen) return;

  const current = settings?.version ?? state.status?.current ?? '';
  if (progress) {
    applyStatus({
      enabled: state.status?.enabled ?? true,
      current,
      phase: progress.phase,
      version: progress.version,
      notes: state.status?.notes ?? null,
      downloaded: progress.downloaded,
      total: progress.total,
      error: null,
    });
  } else if (current && !state.status) {
    applyStatus({
      enabled: false,
      current,
      phase: 'idle',
      version: null,
      notes: null,
      downloaded: 0,
      total: null,
      error: null,
    });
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

  void onDesktopEvent<UpdateStatus>('update-status', (payload) => {
    if (gen !== runGen || !payload) return;
    hasStatusApi = true;
    statusEventGen = gen;
    applyStatus(payload);
  }).then((off) => {
    if (gen === runGen) stopStatus = off;
    else off();
  }).catch(() => {});

  void onDesktopEvent<UpdateProgress | null>('update-progress', (payload) => {
    if (gen !== runGen) return;
    applyProgress(payload);
  }).then((off) => {
    if (gen === runGen) stopProgress = off;
    else off();
  }).catch(() => {});

  void hydrate(gen);
}

function stop(): void {
  runGen++;
  started = false;
  stopStatus?.();
  stopStatus = null;
  stopProgress?.();
  stopProgress = null;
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

async function check(): Promise<UpdateInfo | null> {
  if (!isDesktop()) return null;
  state = { ...state, checking: true, localError: null };
  emit();
  try {
    const info = await desktop.checkForUpdate();
    if (!info) return null;
    syncDeferredForVersion(info.available);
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
        // Older shell without background download field: treat available update as ready to install.
        nextPhase = 'ready';
      } else {
        // New shell started (or is running) the background download for this release.
        nextPhase = 'downloading';
      }
    } else if (nextPhase !== 'installing') {
      nextPhase = 'idle';
    }

    state = {
      ...state,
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
    state = {
      ...state,
      localError: errorReason(err, tr('ui.settings.couldnTCheckForUpdates')),
    };
    emit();
    return null;
  } finally {
    state = { ...state, checking: false };
    emit();
  }
}

async function install(): Promise<void> {
  if (!isDesktop()) return;
  const prev = state.status;
  if (prev?.phase === 'installing' || prev?.phase === 'downloading') return;
  state = {
    ...state,
    localError: null,
    status: {
      enabled: prev?.enabled ?? true,
      current: prev?.current ?? '',
      phase: 'installing',
      version: prev?.version ?? null,
      notes: prev?.notes ?? null,
      downloaded: prev?.downloaded ?? 0,
      total: prev?.total ?? null,
      error: null,
    },
  };
  emit();
  try {
    await desktop.installUpdate();
  } catch (err) {
    if (hasStatusApi) {
      const live = await desktop.updateStatus();
      if (live && (live.phase === 'downloading' || live.phase === 'installing')) {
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
        downloaded: cur?.downloaded ?? 0,
        total: cur?.total ?? null,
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
  emit();
}

function dismissError(): void {
  const cur = state.status;
  state = {
    ...state,
    localError: null,
    status: cur
      ? {
          ...cur,
          phase: cur.phase === 'error' ? 'idle' : cur.phase,
          error: null,
        }
      : null,
  };
  emit();
}

/** True when the shell answered `update_status` or emitted `update-status`. */
export function hasDesktopUpdateStatusApi(): boolean {
  return hasStatusApi;
}

/** Reset module-level store state between unit tests. */
export function __resetDesktopUpdateStoreForTests(): void {
  stop();
  listeners.clear();
  hasStatusApi = false;
  statusEventGen = 0;
  state = {
    status: null,
    deferredVersion: null,
    checking: false,
    localError: null,
  };
  snapshot = EMPTY_SNAPSHOT;
  writeDeferred(null);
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
