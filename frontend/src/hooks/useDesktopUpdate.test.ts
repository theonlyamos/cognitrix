import { createElement, Fragment } from 'react';
import { act, render, renderHook, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import {
  __resetDesktopUpdateStoreForTests,
  hasDesktopUpdateStatusApi,
  useDesktopCurrentVersion,
  useDesktopUpdate,
} from './useDesktopUpdate';
import type { UpdateInfo, UpdateProgress, UpdateStatus } from '@/lib/desktop';

type EventHandler = (event: { payload: unknown }) => void;

const tauriInvoke = vi.hoisted(() => vi.fn());
const eventListeners = vi.hoisted(() => new Map<string, Set<EventHandler>>());
const tauriListen = vi.hoisted(() =>
  vi.fn(async (event: string, handler: EventHandler) => {
    let set = eventListeners.get(event);
    if (!set) {
      set = new Set();
      eventListeners.set(event, set);
    }
    set.add(handler);
    return () => {
      set?.delete(handler);
    };
  }),
);

vi.mock('@tauri-apps/api/core', () => ({
  invoke: tauriInvoke,
}));

vi.mock('@tauri-apps/api/event', () => ({
  listen: tauriListen,
}));

class FakeBroadcastChannel {
  static channels = new Map<string, Set<FakeBroadcastChannel>>();
  readonly name: string;
  onmessage: ((event: MessageEvent) => void) | null = null;
  closed = false;

  constructor(name: string) {
    this.name = name;
    let set = FakeBroadcastChannel.channels.get(name);
    if (!set) {
      set = new Set();
      FakeBroadcastChannel.channels.set(name, set);
    }
    set.add(this);
  }

  postMessage(data: unknown): void {
    if (this.closed) return;
    const peers = FakeBroadcastChannel.channels.get(this.name);
    if (!peers) return;
    for (const peer of Array.from(peers)) {
      if (peer === this || peer.closed) continue;
      peer.onmessage?.({ data } as MessageEvent);
    }
  }

  close(): void {
    this.closed = true;
    FakeBroadcastChannel.channels.get(this.name)?.delete(this);
  }

  static reset(): void {
    FakeBroadcastChannel.channels.clear();
  }
}

function deferredPromise<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason?: unknown) => void;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

function enableDesktop() {
  (window as unknown as { __TAURI_INTERNALS__?: Record<string, unknown> }).__TAURI_INTERNALS__ = {};
}

function emitDesktopEvent(event: string, payload: unknown) {
  const handlers = eventListeners.get(event);
  if (!handlers) return;
  for (const handler of Array.from(handlers)) {
    handler({ payload });
  }
}

function makeStatus(overrides: Partial<UpdateStatus> = {}): UpdateStatus {
  return {
    enabled: true,
    current: '0.7.36',
    phase: 'idle',
    version: null,
    notes: null,
    downloaded: 0,
    total: null,
    error: null,
    ...overrides,
  };
}

describe('useDesktopUpdate', () => {
  beforeEach(() => {
    tauriInvoke.mockReset();
    tauriListen.mockClear();
    eventListeners.clear();
    FakeBroadcastChannel.reset();
    vi.stubGlobal('BroadcastChannel', FakeBroadcastChannel);
    sessionStorage.clear();
    __resetDesktopUpdateStoreForTests();
    delete (window as unknown as { __TAURI_INTERNALS__?: Record<string, unknown> }).__TAURI_INTERNALS__;
  });

  afterEach(() => {
    __resetDesktopUpdateStoreForTests();
    FakeBroadcastChannel.reset();
    vi.unstubAllGlobals();
    sessionStorage.clear();
    delete (window as unknown as { __TAURI_INTERNALS__?: Record<string, unknown> }).__TAURI_INTERNALS__;
  });

  it('awaits both listener registrations before calling updateStatus and tears down if unmounted early (M3)', async () => {
    enableDesktop();
    const statusOff = vi.fn();
    const progressOff = vi.fn();
    const listenStatusDef = deferredPromise<() => void>();
    const listenProgressDef = deferredPromise<() => void>();

    tauriListen.mockImplementationOnce(() => listenStatusDef.promise);
    tauriListen.mockImplementationOnce(() => listenProgressDef.promise);
    tauriInvoke.mockResolvedValue(makeStatus({ phase: 'idle' }));

    const { unmount } = renderHook(() => useDesktopUpdate());

    // update_status must not be called until both listeners are registered.
    await waitFor(() => expect(tauriListen).toHaveBeenCalledTimes(2));
    expect(tauriInvoke).not.toHaveBeenCalled();

    // Unmount before listeners resolve -> both unsubscribes are called, update_status never invoked.
    unmount();
    await act(async () => {
      listenStatusDef.resolve(statusOff);
      listenProgressDef.resolve(progressOff);
      await Promise.resolve();
    });

    expect(statusOff).toHaveBeenCalledTimes(1);
    expect(progressOff).toHaveBeenCalledTimes(1);
    expect(tauriInvoke).not.toHaveBeenCalled();
  });

  it('sets hydrated=true after hydration and ignores stale updateProgress once a live event arrived (M2)', async () => {
    enableDesktop();
    const progressDef = deferredPromise<UpdateProgress | null>();
    tauriInvoke.mockImplementation(async (command: string) => {
      if (command === 'update_status') return null;
      if (command === 'get_desktop_settings') return { version: '0.7.30' };
      if (command === 'update_progress') return progressDef.promise;
      return null;
    });

    const { result } = renderHook(() => useDesktopUpdate());
    expect(result.current.hydrated).toBe(false);

    await waitFor(() => expect(eventListeners.get('update-progress')?.size).toBe(1));

    // A live progress event arrives before update_progress resolves.
    act(() => {
      emitDesktopEvent('update-progress', {
        phase: 'downloading',
        version: '0.7.32',
        downloaded: 80,
        total: 100,
      } satisfies UpdateProgress);
    });

    // Stale update_progress resolves with older byte count -> must NOT clobber 80/100.
    await act(async () => {
      progressDef.resolve({
        phase: 'downloading',
        version: '0.7.32',
        downloaded: 10,
        total: 100,
      });
      await Promise.resolve();
    });

    await waitFor(() => expect(result.current.hydrated).toBe(true));
    expect(hasDesktopUpdateStatusApi()).toBe(false);
    expect(result.current.status?.downloaded).toBe(80);
    expect(result.current.status?.current).toBe('0.7.30');
  });

  it('does not overwrite authoritative update-status events from UpdateInfo when hasStatusApi is true (H1)', async () => {
    enableDesktop();
    const checkDef = deferredPromise<UpdateInfo>();
    tauriInvoke.mockImplementation(async (command: string) => {
      if (command === 'update_status') return makeStatus({ phase: 'idle' });
      if (command === 'check_for_update') return checkDef.promise;
      return null;
    });

    const { result } = renderHook(() => useDesktopUpdate());
    await waitFor(() => expect(result.current.hydrated).toBe(true));
    expect(hasDesktopUpdateStatusApi()).toBe(true);

    // 1. Fast background download failure arrives before check_for_update resolves.
    let checkPromise!: Promise<UpdateInfo | null>;
    act(() => {
      checkPromise = result.current.check();
    });

    act(() => {
      emitDesktopEvent(
        'update-status',
        makeStatus({ phase: 'error', version: '0.7.38', error: 'Hash mismatch' }),
      );
    });

    await act(async () => {
      checkDef.resolve({
        enabled: true,
        current: '0.7.36',
        available: '0.7.38',
        notes: 'New release',
        downloaded: false,
      });
      await checkPromise;
    });

    expect(result.current.status?.phase).toBe('error');
    expect(result.current.status?.error).toBe('Hash mismatch');
    expect(result.current.checking).toBe(false);

    // 2. Overlapping Busy download of 0.7.37 must not be clobbered by checkForUpdate returning 0.7.38.
    act(() => {
      emitDesktopEvent(
        'update-status',
        makeStatus({ phase: 'downloading', version: '0.7.37', downloaded: 40, total: 100 }),
      );
    });
    tauriInvoke.mockImplementation(async (command: string) => {
      if (command === 'check_for_update') {
        return {
          enabled: true,
          current: '0.7.36',
          available: '0.7.38',
          notes: 'Hotfix',
          downloaded: false,
        } satisfies UpdateInfo;
      }
      return null;
    });

    await act(async () => {
      await result.current.check();
    });

    expect(result.current.status?.phase).toBe('downloading');
    expect(result.current.status?.version).toBe('0.7.37');
    expect(result.current.status?.downloaded).toBe(40);
  });

  it('reconciles via updateStatus on check() when hasStatusApi is true and status is null (H1)', async () => {
    enableDesktop();
    __resetDesktopUpdateStoreForTests({ hasStatusApi: true });
    let updateStatusCalls = 0;
    tauriInvoke.mockImplementation(async (command: string) => {
      if (command === 'update_status') {
        updateStatusCalls++;
        if (updateStatusCalls === 1) return null;
        return makeStatus({
          phase: 'downloading',
          version: '0.7.38',
          notes: 'From status',
          downloaded: 50,
          total: 100,
        });
      }
      if (command === 'check_for_update') {
        return {
          enabled: true,
          current: '0.7.36',
          available: '0.7.38',
          notes: 'From check',
          downloaded: false,
        } satisfies UpdateInfo;
      }
      return null;
    });

    const { result } = renderHook(() => useDesktopUpdate());
    await waitFor(() => expect(result.current.hydrated).toBe(true));
    expect(hasDesktopUpdateStatusApi()).toBe(true);
    expect(result.current.status).toBeNull();

    await act(async () => {
      await result.current.check();
    });

    expect(updateStatusCalls).toBe(2);
    expect(result.current.status).toMatchObject({
      phase: 'downloading',
      version: '0.7.38',
      notes: 'From status',
      downloaded: 50,
      total: 100,
    });
    expect(result.current.checking).toBe(false);
  });

  it('synthesizes UpdateStatus from UpdateInfo on check() only on legacy shells without updateStatus (H1)', async () => {
    enableDesktop();
    tauriInvoke.mockImplementation(async (command: string) => {
      if (command === 'update_status') return null;
      if (command === 'get_desktop_settings') return { version: '0.7.30' };
      if (command === 'update_progress') return null;
      if (command === 'check_for_update') {
        return {
          enabled: true,
          current: '0.7.30',
          available: '0.7.31',
          notes: 'Legacy release',
        } satisfies UpdateInfo;
      }
      return null;
    });

    const { result } = renderHook(() => useDesktopUpdate());
    await waitFor(() => expect(result.current.hydrated).toBe(true));
    expect(hasDesktopUpdateStatusApi()).toBe(false);

    await act(async () => {
      await result.current.check();
    });

    expect(result.current.status).toMatchObject({
      enabled: true,
      current: '0.7.30',
      phase: 'ready',
      version: '0.7.31',
      notes: 'Legacy release',
    });
  });

  it('adopts live non-installing status in install() catch instead of forcing error (H2)', async () => {
    enableDesktop();
    tauriInvoke.mockImplementation(async (command: string) => {
      if (command === 'update_status') {
        return makeStatus({ phase: 'ready', version: '0.7.37' });
      }
      return null;
    });

    const { result } = renderHook(() => useDesktopUpdate());
    await waitFor(() => expect(result.current.status?.phase).toBe('ready'));

    // Backend returns "already up to date" and resets state to idle.
    tauriInvoke.mockImplementation(async (command: string) => {
      if (command === 'install_update') throw new Error('Cognitrix is already up to date.');
      if (command === 'update_status') return makeStatus({ phase: 'idle', version: null, error: null });
      return null;
    });

    await act(async () => {
      await result.current.install();
    });

    expect(result.current.status?.phase).toBe('idle');
    expect(result.current.error).toBeNull();

    // Backend restores previously staged ready build.
    act(() => {
      emitDesktopEvent('update-status', makeStatus({ phase: 'error', version: '0.7.37', error: 'Temporary' }));
    });
    tauriInvoke.mockImplementation(async (command: string) => {
      if (command === 'install_update') throw new Error('Busy');
      if (command === 'update_status') return makeStatus({ phase: 'ready', version: '0.7.37', error: null });
      return null;
    });

    await act(async () => {
      await result.current.install();
    });

    expect(result.current.status?.phase).toBe('ready');
    expect(result.current.error).toBeNull();

    // Concurrent install already running in another window -> preserve live installing state.
    tauriInvoke.mockImplementation(async (command: string) => {
      if (command === 'install_update') throw new Error('The update is already installing.');
      if (command === 'update_status') {
        return makeStatus({ phase: 'installing', version: '0.7.37', error: null });
      }
      return null;
    });

    await act(async () => {
      await result.current.install();
    });

    expect(result.current.status?.phase).toBe('installing');
    expect(result.current.error).toBeNull();
  });

  it('optimistically sets installing only from ready and downloading from error/idle (L6)', async () => {
    enableDesktop();
    const installDef = deferredPromise<void>();
    tauriInvoke.mockImplementation(async (command: string) => {
      if (command === 'update_status') return makeStatus({ phase: 'error', version: '0.7.37', error: 'Offline' });
      if (command === 'install_update') return installDef.promise;
      return null;
    });

    const { result } = renderHook(() => useDesktopUpdate());
    await waitFor(() => expect(result.current.status?.phase).toBe('error'));

    act(() => {
      void result.current.install();
    });

    expect(result.current.status?.phase).toBe('downloading');

    await act(async () => {
      installDef.resolve();
      await Promise.resolve();
    });

    // From ready -> optimistic phase is 'installing'.
    const installDef2 = deferredPromise<void>();
    tauriInvoke.mockImplementation(async (command: string) => {
      if (command === 'install_update') return installDef2.promise;
      return null;
    });
    act(() => {
      emitDesktopEvent('update-status', makeStatus({ phase: 'ready', version: '0.7.37' }));
    });

    act(() => {
      void result.current.install();
    });
    expect(result.current.status?.phase).toBe('installing');

    await act(async () => {
      installDef2.resolve();
      await Promise.resolve();
    });
  });

  it('deduplicates concurrent check() calls, emits once on completion, and ignores stale results after unmount (L7)', async () => {
    enableDesktop();
    const checkDef = deferredPromise<UpdateInfo>();
    let checkCalls = 0;
    tauriInvoke.mockImplementation(async (command: string) => {
      if (command === 'update_status') return makeStatus({ phase: 'idle' });
      if (command === 'check_for_update') {
        checkCalls++;
        return checkDef.promise;
      }
      return null;
    });

    let renders = 0;
    const { result, unmount } = renderHook(() => {
      renders++;
      return useDesktopUpdate();
    });
    await waitFor(() => expect(result.current.hydrated).toBe(true));

    renders = 0;
    let p1!: Promise<UpdateInfo | null>;
    let p2!: Promise<UpdateInfo | null>;
    act(() => {
      p1 = result.current.check();
      p2 = result.current.check();
    });
    expect(p1).toBe(p2);
    expect(renders).toBe(1); // checking: true
    await waitFor(() => expect(checkCalls).toBe(1));

    renders = 0;
    await act(async () => {
      checkDef.resolve({
        enabled: true,
        current: '0.7.36',
        available: null,
        notes: null,
        downloaded: false,
      });
      await p1;
    });
    expect(renders).toBe(1); // single emit combining completion + checking: false
    expect(result.current.checking).toBe(false);

    // Unmount during an in-flight check ignores the stale result.
    const staleDef = deferredPromise<UpdateInfo>();
    tauriInvoke.mockImplementation(async (command: string) => {
      if (command === 'check_for_update') return staleDef.promise;
      return null;
    });
    let stalePromise!: Promise<UpdateInfo | null>;
    act(() => {
      stalePromise = result.current.check();
    });
    unmount();
    await act(async () => {
      staleDef.resolve({
        enabled: true,
        current: '0.7.36',
        available: '0.7.99',
        notes: null,
      });
      const res = await stalePromise;
      expect(res).toBeNull();
    });
  });

  it('suppresses duplicate status/progress emits and keeps useDesktopCurrentVersion stable on progress ticks (M9)', async () => {
    enableDesktop();
    tauriInvoke.mockImplementation(async (command: string) => {
      if (command === 'update_status') {
        return makeStatus({ phase: 'downloading', version: '0.7.37', downloaded: 10, total: 100 });
      }
      return null;
    });

    let fullRenders = 0;
    let versionRenders = 0;

    function FullReader() {
      fullRenders++;
      useDesktopUpdate();
      return null;
    }

    function VersionReader() {
      versionRenders++;
      const v = useDesktopCurrentVersion();
      return createElement('span', null, v);
    }

    render(createElement(Fragment, null, createElement(FullReader), createElement(VersionReader)));

    await waitFor(() => expect(versionRenders).toBeGreaterThanOrEqual(2));
    fullRenders = 0;
    versionRenders = 0;

    // Identical update-status followed by identical update-progress -> zero re-renders.
    act(() => {
      emitDesktopEvent(
        'update-status',
        makeStatus({ phase: 'downloading', version: '0.7.37', downloaded: 10, total: 100 }),
      );
      emitDesktopEvent('update-progress', {
        phase: 'downloading',
        version: '0.7.37',
        downloaded: 10,
        total: 100,
      } satisfies UpdateProgress);
    });
    expect(fullRenders).toBe(0);
    expect(versionRenders).toBe(0);

    // Distinct progress tick -> FullReader re-renders once, VersionReader does NOT re-render.
    act(() => {
      emitDesktopEvent(
        'update-status',
        makeStatus({ phase: 'downloading', version: '0.7.37', downloaded: 25, total: 100 }),
      );
      emitDesktopEvent('update-progress', {
        phase: 'downloading',
        version: '0.7.37',
        downloaded: 25,
        total: 100,
      } satisfies UpdateProgress);
    });
    expect(fullRenders).toBe(1);
    expect(versionRenders).toBe(0);
  });

  it('calls dismissUpdateError, syncs defer/dismiss across windows via BroadcastChannel, handles sync handshake, and closes channel on stop (M10)', async () => {
    enableDesktop();
    const peer = new FakeBroadcastChannel('cognitrix-desktop-update');
    const peerReceived: unknown[] = [];
    peer.onmessage = (e) => {
      peerReceived.push(e.data);
      if ((e.data as { type?: string })?.type === 'sync-request') {
        peer.postMessage({ type: 'sync-state', deferredVersion: '0.7.37' });
      }
    };

    const clearedStatus = makeStatus({ phase: 'idle', version: null, error: null });
    tauriInvoke.mockImplementation(async (command: string) => {
      if (command === 'update_status') return makeStatus({ phase: 'ready', version: '0.7.37' });
      if (command === 'dismiss_update_error') return clearedStatus;
      return null;
    });

    const { result, unmount } = renderHook(() => useDesktopUpdate());

    // Newly opened window sends sync-request and inherits deferredVersion via sync-state.
    await waitFor(() => expect(result.current.hydrated).toBe(true));
    expect(peerReceived).toContainEqual({ type: 'sync-request' });
    expect(result.current.deferred).toBe(true);
    expect(sessionStorage.getItem('cognitrix.update.deferredVersion')).toBe('0.7.37');

    // Receiving defer from another window updates state + sessionStorage.
    act(() => {
      emitDesktopEvent('update-status', makeStatus({ phase: 'ready', version: '0.7.38' }));
    });
    expect(result.current.deferred).toBe(false);

    act(() => {
      peer.postMessage({ type: 'defer', version: '0.7.38' });
    });
    expect(result.current.deferred).toBe(true);
    expect(sessionStorage.getItem('cognitrix.update.deferredVersion')).toBe('0.7.38');

    // Calling defer() locally broadcasts to peers.
    act(() => {
      emitDesktopEvent('update-status', makeStatus({ phase: 'ready', version: '0.7.39' }));
    });
    act(() => {
      result.current.defer();
    });
    expect(peerReceived).toContainEqual({ type: 'defer', version: '0.7.39' });

    // dismissError() clears immediately, broadcasts dismiss-error, and calls dismiss_update_error.
    act(() => {
      emitDesktopEvent('update-status', makeStatus({ phase: 'error', version: '0.7.39', error: 'Boom' }));
    });
    expect(result.current.status?.phase).toBe('error');

    act(() => {
      result.current.dismissError();
    });
    expect(result.current.status?.phase).toBe('idle');
    expect(result.current.error).toBeNull();
    expect(peerReceived).toContainEqual({ type: 'dismiss-error' });
    await waitFor(() => expect(tauriInvoke).toHaveBeenCalledWith('dismiss_update_error', undefined));

    // Receiving dismiss-error from another window clears local error.
    act(() => {
      emitDesktopEvent('update-status', makeStatus({ phase: 'error', version: '0.7.39', error: 'Remote err' }));
    });
    expect(result.current.status?.phase).toBe('error');
    act(() => {
      peer.postMessage({ type: 'dismiss-error' });
    });
    expect(result.current.status?.phase).toBe('idle');
    expect(result.current.error).toBeNull();

    // Unmounting closes the store's BroadcastChannel cleanly.
    const channelsBeforeUnmount = FakeBroadcastChannel.channels.get('cognitrix-desktop-update')?.size ?? 0;
    expect(channelsBeforeUnmount).toBe(2);
    unmount();
    expect(FakeBroadcastChannel.channels.get('cognitrix-desktop-update')?.size).toBe(1);
    peer.close();
  });

  it('resets checking to false on stop() when all subscribers unmount mid-check (R2)', async () => {
    enableDesktop();
    const resolveDef = deferredPromise<UpdateInfo>();
    tauriInvoke.mockImplementation(async (command: string) => {
      if (command === 'update_status') return makeStatus({ phase: 'idle' });
      if (command === 'check_for_update') return resolveDef.promise;
      return null;
    });

    const first = renderHook(() => useDesktopUpdate());
    await waitFor(() => expect(first.result.current.hydrated).toBe(true));

    let p1!: Promise<UpdateInfo | null>;
    act(() => {
      p1 = first.result.current.check();
    });
    expect(first.result.current.checking).toBe(true);

    first.unmount();
    await act(async () => {
      resolveDef.resolve({
        enabled: true,
        current: '0.7.36',
        available: null,
        notes: null,
        downloaded: false,
      });
      expect(await p1).toBeNull();
    });

    const second = renderHook(() => useDesktopUpdate());
    expect(second.result.current.checking).toBe(false);
    await waitFor(() => expect(second.result.current.hydrated).toBe(true));
    expect(second.result.current.checking).toBe(false);

    // Also verify rejection after unmount leaves checking false and error null on remount.
    const rejectDef = deferredPromise<UpdateInfo>();
    tauriInvoke.mockImplementation(async (command: string) => {
      if (command === 'update_status') return makeStatus({ phase: 'idle' });
      if (command === 'check_for_update') return rejectDef.promise;
      return null;
    });

    let p2!: Promise<UpdateInfo | null>;
    act(() => {
      p2 = second.result.current.check();
    });
    expect(second.result.current.checking).toBe(true);

    second.unmount();
    await act(async () => {
      rejectDef.reject(new Error('Cancelled'));
      expect(await p2).toBeNull();
    });

    const third = renderHook(() => useDesktopUpdate());
    expect(third.result.current.checking).toBe(false);
    expect(third.result.current.error).toBeNull();
    await waitFor(() => expect(third.result.current.hydrated).toBe(true));
    expect(third.result.current.checking).toBe(false);
  });

  it('preserves manual check() error across late CheckGuard idle/ready update-status and clears it on active phase or new check() (R4)', async () => {
    enableDesktop();
    const checkDef = deferredPromise<UpdateInfo>();
    tauriInvoke.mockImplementation(async (command: string) => {
      if (command === 'update_status') return makeStatus({ phase: 'idle' });
      if (command === 'check_for_update') return checkDef.promise;
      return null;
    });

    const { result } = renderHook(() => useDesktopUpdate());
    await waitFor(() => expect(result.current.hydrated).toBe(true));

    let checkPromise!: Promise<UpdateInfo | null>;
    act(() => {
      checkPromise = result.current.check();
    });
    act(() => {
      emitDesktopEvent('update-status', makeStatus({ phase: 'checking', version: null, error: null }));
    });

    await act(async () => {
      checkDef.reject(new Error('Network offline'));
      await checkPromise;
    });
    expect(result.current.error).toBe('Network offline');

    // Late CheckGuard::drop idle event must not wipe the manual check() error.
    act(() => {
      emitDesktopEvent('update-status', makeStatus({ phase: 'idle', version: null, error: null }));
    });
    expect(result.current.status?.phase).toBe('idle');
    expect(result.current.checking).toBe(false);
    expect(result.current.error).toBe('Network offline');

    // Active phase clears the preserved local error.
    act(() => {
      emitDesktopEvent(
        'update-status',
        makeStatus({ phase: 'downloading', version: '0.7.37', downloaded: 0, total: 100, error: null }),
      );
    });
    expect(result.current.error).toBeNull();

    // Same preservation when restoring ready with same version, then cleared by a new check().
    act(() => {
      emitDesktopEvent('update-status', makeStatus({ phase: 'ready', version: '0.7.37', error: null }));
    });
    tauriInvoke.mockImplementation(async (command: string) => {
      if (command === 'check_for_update') throw new Error('Timed out');
      return null;
    });
    await act(async () => {
      await result.current.check();
    });
    expect(result.current.error).toBe('Timed out');

    act(() => {
      emitDesktopEvent('update-status', makeStatus({ phase: 'ready', version: '0.7.37', error: null }));
    });
    expect(result.current.error).toBe('Timed out');

    tauriInvoke.mockImplementation(async (command: string) => {
      if (command === 'check_for_update') {
        return {
          enabled: true,
          current: '0.7.36',
          available: '0.7.37',
          notes: null,
          downloaded: true,
        } satisfies UpdateInfo;
      }
      return null;
    });
    await act(async () => {
      await result.current.check();
    });
    expect(result.current.error).toBeNull();
  });

  it('resets downloaded/total on local install() error fallback (including when hasStatusApi live.phase === prev.phase) and optimistic retry download (R5)', async () => {
    enableDesktop();
    let updateStatusCalls = 0;
    tauriInvoke.mockImplementation(async (command: string) => {
      if (command === 'update_status') {
        updateStatusCalls++;
        return makeStatus({ phase: 'ready', version: '0.7.37', downloaded: 100, total: 100 });
      }
      if (command === 'install_update') throw new Error('Installer failed');
      return null;
    });

    const { result } = renderHook(() => useDesktopUpdate());
    await waitFor(() => expect(result.current.status?.phase).toBe('ready'));
    expect(hasDesktopUpdateStatusApi()).toBe(true);

    // live.phase ('ready') === prev.phase ('ready') -> falls back to local phase: 'error' with reset bytes.
    await act(async () => {
      await result.current.install();
    });
    expect(updateStatusCalls).toBe(2);
    expect(result.current.status?.phase).toBe('error');
    expect(result.current.status?.error).toBe('Installer failed');
    expect(result.current.error).toBe('Installer failed');
    expect(result.current.status?.downloaded).toBe(0);
    expect(result.current.status?.total).toBeNull();

    // Even if backend emitted error with stale bytes, retrying sets optimistic downloading with 0 / null.
    act(() => {
      emitDesktopEvent(
        'update-status',
        makeStatus({ phase: 'error', version: '0.7.37', downloaded: 100, total: 100, error: 'Stale bytes' }),
      );
    });
    const retryDef = deferredPromise<void>();
    tauriInvoke.mockImplementation(async (command: string) => {
      if (command === 'install_update') return retryDef.promise;
      return null;
    });

    act(() => {
      void result.current.install();
    });
    expect(result.current.status?.phase).toBe('downloading');
    expect(result.current.status?.downloaded).toBe(0);
    expect(result.current.status?.total).toBeNull();
    expect(result.current.error).toBeNull();

    await act(async () => {
      retryDef.resolve();
      await Promise.resolve();
    });
  });

  it('handles update-progress null by resetting downloading->idle only on legacy shells, letting update-status own modern shells', async () => {
    enableDesktop();
    tauriInvoke.mockImplementation(async (command: string) => {
      if (command === 'update_status') return null;
      if (command === 'get_desktop_settings') return { version: '0.7.30' };
      if (command === 'update_progress') {
        return {
          phase: 'downloading',
          version: '0.7.31',
          downloaded: 50,
          total: 100,
        } satisfies UpdateProgress;
      }
      return null;
    });

    const legacy = renderHook(() => useDesktopUpdate());
    await waitFor(() => expect(legacy.result.current.status?.phase).toBe('downloading'));
    expect(hasDesktopUpdateStatusApi()).toBe(false);

    act(() => {
      emitDesktopEvent('update-progress', null);
    });
    expect(legacy.result.current.status?.phase).toBe('idle');
    expect(legacy.result.current.status?.downloaded).toBe(0);
    expect(legacy.result.current.status?.total).toBeNull();
    legacy.unmount();

    // Modern shell: update-progress null does not overwrite downloading; update-status owns the final phase.
    __resetDesktopUpdateStoreForTests();
    eventListeners.clear();
    tauriInvoke.mockImplementation(async (command: string) => {
      if (command === 'update_status') {
        return makeStatus({ phase: 'downloading', version: '0.7.37', downloaded: 50, total: 100 });
      }
      return null;
    });

    const modern = renderHook(() => useDesktopUpdate());
    await waitFor(() => expect(modern.result.current.status?.phase).toBe('downloading'));
    expect(hasDesktopUpdateStatusApi()).toBe(true);

    act(() => {
      emitDesktopEvent('update-progress', null);
    });
    expect(modern.result.current.status?.phase).toBe('downloading');
    expect(modern.result.current.status?.downloaded).toBe(50);

    act(() => {
      emitDesktopEvent('update-status', makeStatus({ phase: 'ready', version: '0.7.37', downloaded: 100, total: 100 }));
    });
    expect(modern.result.current.status?.phase).toBe('ready');
  });
});
