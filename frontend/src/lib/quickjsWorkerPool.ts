// Lazy 2-Worker QuickJS-WASM pool with 500ms RPC watchdog, single-instance fault
// isolation, automatic worker respawn, and healthy widget remount from stateSnapshot.

import quickjsWasmUrl from '@jitl/quickjs-wasmfile-release-sync/wasm?url';
import {
  RPC_WATCHDOG_MS,
  clonePrototypeFreeRecord,
  type HydrationPayload,
  type UiEventMeta,
  type WorkerRequest,
  type WorkerResponse,
} from './vdomProtocol';

export const DEFAULT_WORKER_POOL_SIZE = 2;
export const DEFAULT_WASM_INIT_TIMEOUT_MS = 5_000;

let cachedHostWasmModulePromise: Promise<WebAssembly.Module> | null = null;

/**
 * Fetches and compiles the bundled same-origin QuickJS release-sync WASM asset
 * on the HOST main thread (where `connect-src 'self'` permits `/assets/*.wasm`),
 * caching the compiled `WebAssembly.Module` so sandboxed Workers with
 * `connect-src 'none'` never call `fetch()` or `WebAssembly.compile()`.
 */
export function compileQuickJsWasmModule(): Promise<WebAssembly.Module> {
  if (!cachedHostWasmModulePromise) {
    cachedHostWasmModulePromise = fetch(quickjsWasmUrl, { credentials: 'same-origin' })
      .then((res) => {
        if (!res.ok) {
          throw new Error(`Failed to fetch QuickJS WASM (${res.status}): ${quickjsWasmUrl}`);
        }
        return res.arrayBuffer();
      })
      .then((bytes) => WebAssembly.compile(bytes))
      .catch((err) => {
        cachedHostWasmModulePromise = null;
        throw err;
      });
  }
  return cachedHostWasmModulePromise;
}

const MINIMAL_WASM_MODULE = new Uint8Array([0x00, 0x61, 0x73, 0x6d, 0x01, 0x00, 0x00, 0x00]);

/**
 * Checks whether WebAssembly is supported and permitted (not blocked by CSP).
 */
export function isWasmSupported(): boolean {
  try {
    if (typeof WebAssembly !== 'object' || WebAssembly === null) return false;
    if (typeof WebAssembly.validate !== 'function') return false;
    if (!WebAssembly.validate(MINIMAL_WASM_MODULE)) return false;
    if (typeof WebAssembly.Module === 'function') {
      new WebAssembly.Module(MINIMAL_WASM_MODULE);
    }
    return true;
  } catch {
    return false;
  }
}

export interface WorkerLike {
  postMessage(message: WorkerRequest): void;
  terminate(): void;
  onmessage: ((event: { data: WorkerResponse }) => void) | null;
  onerror: ((event: { message?: string; error?: unknown }) => void) | null;
}

export type WorkerFactory = (slotIndex: number) => WorkerLike;

export interface QuickJsWorkerPoolOptions {
  poolSize?: number;
  watchdogMs?: number;
  initTimeoutMs?: number;
  workerFactory?: WorkerFactory;
  loadWasmModule?: () => Promise<WebAssembly.Module>;
  wasmSupported?: () => boolean;
  onInstanceFaulted?: (instanceId: string, code: string, message: string) => void;
  onInstanceRemounted?: (instanceId: string, response: WorkerResponse) => void;
}

interface TrackedInstance {
  instanceId: string;
  code: string;
  rev: number;
  stateSnapshot: Record<string, unknown>;
  hydrations: Record<string, HydrationPayload>;
  mounted: boolean;
}

interface PendingRpc {
  requestId: string;
  request: WorkerRequest;
  resolve: (response: WorkerResponse) => void;
  timer: ReturnType<typeof setTimeout>;
  internal?: boolean;
  expectedTracked?: TrackedInstance;
  enqueuedGeneration?: number;
}

interface QueuedRpc {
  request: WorkerRequest;
  resolve: (response: WorkerResponse) => void;
  expectedTracked?: TrackedInstance;
  enqueuedGeneration?: number;
}

interface WorkerSlot {
  index: number;
  worker: WorkerLike | null;
  initPromise: Promise<void> | null;
  generation: number;
  instances: Map<string, TrackedInstance>;
  pending: Map<string, PendingRpc>;
  queue: QueuedRpc[];
  draining: boolean;
  recovering: Promise<void> | null;
}

function defaultWorkerFactory(): WorkerLike {
  return new Worker(new URL('../workers/quickjsUiWorker.ts', import.meta.url), {
    type: 'module',
  }) as unknown as WorkerLike;
}

export class QuickJsWorkerPool {
  private readonly poolSize: number;
  private readonly watchdogMs: number;
  private readonly initTimeoutMs: number;
  private readonly workerFactory: WorkerFactory;
  private readonly loadWasmModule: (() => Promise<WebAssembly.Module>) | null;
  private readonly wasmCheck: () => boolean;
  private readonly onInstanceFaulted?: (instanceId: string, code: string, message: string) => void;
  private readonly onInstanceRemounted?: (instanceId: string, response: WorkerResponse) => void;

  private readonly slots: WorkerSlot[];
  private readonly instanceToSlot = new Map<string, number>();
  private readonly faultedInstances = new Set<string>();
  private readonly instanceRemountListeners = new Map<
    string,
    Set<(response: WorkerResponse) => void>
  >();
  private wasmModulePromise: Promise<WebAssembly.Module> | null = null;
  private nextSlotCursor = 0;
  private reqCounter = 0;
  private disposed = false;

  constructor(options: QuickJsWorkerPoolOptions = {}) {
    this.poolSize = Math.max(1, options.poolSize ?? DEFAULT_WORKER_POOL_SIZE);
    this.watchdogMs = options.watchdogMs ?? RPC_WATCHDOG_MS;
    this.initTimeoutMs = options.initTimeoutMs ?? DEFAULT_WASM_INIT_TIMEOUT_MS;
    this.workerFactory = options.workerFactory ?? defaultWorkerFactory;
    // Always pre-compile the bundled same-origin WASM asset on the host main thread
    // for real browser Workers (so Workers with `connect-src 'none'` never call
    // fetch() or WebAssembly.compile()), or when explicitly provided.
    this.loadWasmModule =
      options.loadWasmModule ?? (options.workerFactory ? null : compileQuickJsWasmModule);
    this.wasmCheck = options.wasmSupported ?? isWasmSupported;
    this.onInstanceFaulted = options.onInstanceFaulted;
    this.onInstanceRemounted = options.onInstanceRemounted;

    this.slots = [];
    for (let i = 0; i < this.poolSize; i += 1) {
      this.slots.push({
        index: i,
        worker: null,
        initPromise: null,
        generation: 0,
        instances: new Map(),
        pending: new Map(),
        queue: [],
        draining: false,
        recovering: null,
      });
    }
  }

  private nextRequestId(prefix = 'rpc'): string {
    this.reqCounter += 1;
    return `${prefix}_${this.reqCounter}`;
  }

  public getInstanceSlot(instanceId: string): number | null {
    return this.instanceToSlot.get(instanceId) ?? null;
  }

  /**
   * Subscribe an active mounted host to worker-slot recovery remount responses
   * for its `instanceId` so its VNode tree and generation-prefixed handler IDs
   * stay in sync after a sibling fault respawns the worker.
   */
  public subscribeInstanceRemounted(
    instanceId: string,
    listener: (response: WorkerResponse) => void,
  ): () => void {
    let set = this.instanceRemountListeners.get(instanceId);
    if (!set) {
      set = new Set();
      this.instanceRemountListeners.set(instanceId, set);
    }
    set.add(listener);
    return () => {
      const current = this.instanceRemountListeners.get(instanceId);
      if (!current) return;
      current.delete(listener);
      if (current.size === 0) {
        this.instanceRemountListeners.delete(instanceId);
      }
    };
  }

  public getStateSnapshot(instanceId: string): Record<string, unknown> | null {
    const slotIdx = this.instanceToSlot.get(instanceId);
    if (slotIdx === undefined) return null;
    const tracked = this.slots[slotIdx].instances.get(instanceId);
    return tracked ? clonePrototypeFreeRecord(tracked.stateSnapshot) : null;
  }

  public isFaulted(instanceId: string): boolean {
    return this.faultedInstances.has(instanceId);
  }

  public getActiveWorkerCount(): number {
    let count = 0;
    for (const slot of this.slots) {
      if (slot.worker !== null) count += 1;
    }
    return count;
  }

  private pickSlotIndex(): number {
    let bestIdx = this.nextSlotCursor % this.poolSize;
    let bestCount = this.slots[bestIdx].instances.size;
    for (let offset = 1; offset < this.poolSize; offset += 1) {
      const idx = (this.nextSlotCursor + offset) % this.poolSize;
      const count = this.slots[idx].instances.size;
      if (count < bestCount) {
        bestCount = count;
        bestIdx = idx;
      }
    }
    this.nextSlotCursor = (bestIdx + 1) % this.poolSize;
    return bestIdx;
  }

  private ensureWorker(slot: WorkerSlot): WorkerLike {
    if (slot.worker) return slot.worker;
    const generation = slot.generation;
    const worker = this.workerFactory(slot.index);

    worker.onmessage = (event) => {
      if (this.disposed || slot.generation !== generation) return;
      this.handleWorkerMessage(slot, event.data);
    };

    worker.onerror = (event) => {
      if (this.disposed || slot.generation !== generation) return;
      const msg = event?.message || (event?.error instanceof Error ? event.error.message : 'Worker crashed');
      // Attribute crash to the oldest pending non-internal request if present
      const firstPending = Array.from(slot.pending.values()).find((p) => !p.internal);
      const offender = firstPending?.request.instanceId ?? null;
      void this.recoverSlot(slot, offender, 'WORKER_CRASHED', msg);
    };

    slot.worker = worker;
    return worker;
  }

  private handleWorkerMessage(slot: WorkerSlot, response: WorkerResponse): void {
    const pending = slot.pending.get(response.requestId);
    if (!pending) return;
    clearTimeout(pending.timer);
    slot.pending.delete(response.requestId);

    const tracked = slot.instances.get(response.instanceId);
    const matchesTracked = !pending.expectedTracked || tracked === pending.expectedTracked;
    if (tracked && matchesTracked && (response.type === 'tree_full' || response.type === 'tree_patch')) {
      tracked.rev = response.rev;
      tracked.stateSnapshot = clonePrototypeFreeRecord(response.stateSnapshot);
      tracked.mounted = true;
      if (pending.request.type === 'mount' || pending.request.type === 'update_code') {
        tracked.code = pending.request.code;
      } else if (pending.request.type === 'hydrate') {
        tracked.hydrations[pending.request.hydration.nodeId] = pending.request.hydration;
      }
    } else if (
      tracked &&
      matchesTracked &&
      response.type === 'error' &&
      !response.recoverable &&
      pending.request.type === 'mount' &&
      !tracked.mounted
    ) {
      slot.instances.delete(response.instanceId);
      if (this.instanceToSlot.get(response.instanceId) === slot.index) {
        this.instanceToSlot.delete(response.instanceId);
      }
    }

    pending.resolve(response);
  }

  private getHostWasmModule(): Promise<WebAssembly.Module> {
    if (!this.loadWasmModule) {
      return Promise.reject(new Error('No host WASM module loader configured.'));
    }
    if (!this.wasmModulePromise) {
      this.wasmModulePromise = this.loadWasmModule().catch((err) => {
        this.wasmModulePromise = null;
        throw err;
      });
    }
    return this.wasmModulePromise;
  }

  private ensureWorkerInitialized(slot: WorkerSlot): Promise<void> {
    if (!this.loadWasmModule) {
      this.ensureWorker(slot);
      return Promise.resolve();
    }
    if (slot.initPromise) {
      return slot.initPromise;
    }

    const expectedGeneration = slot.generation;
    const initTask = (async () => {
      const wasmModule = await this.getHostWasmModule();
      if (this.disposed || slot.generation !== expectedGeneration) return;
      this.ensureWorker(slot);

      const initReq: WorkerRequest = {
        type: 'init_wasm',
        requestId: this.nextRequestId('init'),
        instanceId: '__worker__',
        wasmModule,
      };
      const res = await this.postRawToSlot(slot, initReq, {
        internal: true,
        timeoutMs: Math.max(this.watchdogMs, this.initTimeoutMs),
      });
      if (res.type !== 'wasm_ready') {
        const msg = res.type === 'error' ? res.message : `Unexpected init_wasm response: ${res.type}`;
        throw new Error(msg);
      }
    })().catch((err) => {
      if (slot.initPromise === initTask) {
        slot.initPromise = null;
      }
      if (slot.generation === expectedGeneration && slot.worker) {
        const dead = slot.worker;
        slot.worker = null;
        dead.onmessage = null;
        dead.onerror = null;
        try {
          dead.terminate();
        } catch {
          // Ignore terminate errors
        }
      }
      throw err;
    });

    slot.initPromise = initTask;
    return initTask;
  }

  private makeStaleEventNoopResponse(
    request: Extract<WorkerRequest, { type: 'event' }>,
    tracked: TrackedInstance,
  ): WorkerResponse {
    return {
      type: 'tree_patch',
      requestId: request.requestId,
      instanceId: request.instanceId,
      baseRev: tracked.rev,
      rev: tracked.rev,
      ops: [],
      intents: [],
      stateSnapshot: clonePrototypeFreeRecord(tracked.stateSnapshot),
      ...(request.inputSeq !== undefined ? { inputSeq: request.inputSeq } : {}),
      ...(request.controlId !== undefined ? { controlId: request.controlId } : {}),
    };
  }

  private postRawToSlot(
    slot: WorkerSlot,
    request: WorkerRequest,
    options?: {
      internal?: boolean;
      timeoutMs?: number;
      expectedTracked?: TrackedInstance;
      enqueuedGeneration?: number;
    },
  ): Promise<WorkerResponse> {
    const worker = this.ensureWorker(slot);
    const generation = slot.generation;
    const timeoutMs = options?.timeoutMs ?? this.watchdogMs;

    return new Promise<WorkerResponse>((resolve) => {
      const timer = setTimeout(() => {
        if (this.disposed || slot.generation !== generation) return;
        void this.recoverSlot(
          slot,
          request.type === 'init_wasm' ? null : request.instanceId,
          'WATCHDOG_TIMEOUT',
          `Widget exceeded ${timeoutMs}ms execution watchdog and was terminated.`,
        );
      }, timeoutMs);

      slot.pending.set(request.requestId, {
        requestId: request.requestId,
        request,
        resolve,
        timer,
        internal: options?.internal,
        expectedTracked: options?.expectedTracked,
        enqueuedGeneration: options?.enqueuedGeneration ?? generation,
      });

      try {
        worker.postMessage(request);
      } catch (err) {
        clearTimeout(timer);
        slot.pending.delete(request.requestId);
        resolve({
          type: 'error',
          requestId: request.requestId,
          instanceId: request.instanceId,
          rev: 'rev' in request && typeof request.rev === 'number' ? request.rev : 0,
          code: 'POST_MESSAGE_FAILED',
          message: err instanceof Error ? err.message : String(err),
          recoverable: false,
        });
      }
    });
  }

  private async dispatchNowToSlot(
    slot: WorkerSlot,
    request: WorkerRequest,
    options?: {
      internal?: boolean;
      expectedTracked?: TrackedInstance;
      enqueuedGeneration?: number;
    },
  ): Promise<WorkerResponse> {
    const rev = 'rev' in request && typeof request.rev === 'number' ? request.rev : 0;
    if (this.disposed) {
      return {
        type: 'error',
        requestId: request.requestId,
        instanceId: request.instanceId,
        rev,
        code: 'POOL_DISPOSED',
        message: 'Worker pool has been disposed.',
        recoverable: false,
      };
    }

    try {
      await this.ensureWorkerInitialized(slot);
    } catch (err) {
      const tracked = slot.instances.get(request.instanceId);
      const matchesTracked = !options?.expectedTracked || tracked === options.expectedTracked;
      if (tracked && matchesTracked && request.type === 'mount' && !tracked.mounted) {
        slot.instances.delete(request.instanceId);
        if (this.instanceToSlot.get(request.instanceId) === slot.index) {
          this.instanceToSlot.delete(request.instanceId);
        }
      }
      return {
        type: 'error',
        requestId: request.requestId,
        instanceId: request.instanceId,
        rev,
        code: 'WASM_INIT_FAILED',
        message: err instanceof Error ? err.message : String(err),
        recoverable: false,
      };
    }

    if (this.disposed) {
      return {
        type: 'error',
        requestId: request.requestId,
        instanceId: request.instanceId,
        rev,
        code: 'POOL_DISPOSED',
        message: 'Worker pool has been disposed.',
        recoverable: false,
      };
    }

    if (!options?.internal && request.type !== 'unmount') {
      if (request.type !== 'mount' && this.faultedInstances.has(request.instanceId)) {
        return {
          type: 'error',
          requestId: request.requestId,
          instanceId: request.instanceId,
          rev,
          code: 'INSTANCE_FAULTED',
          message: `Widget instance "${request.instanceId}" is isolated after a prior fault.`,
          recoverable: false,
        };
      }
      const current = slot.instances.get(request.instanceId);
      if (!current || (options?.expectedTracked && current !== options.expectedTracked)) {
        return {
          type: 'error',
          requestId: request.requestId,
          instanceId: request.instanceId,
          rev,
          code: 'INSTANCE_NOT_FOUND',
          message: `Widget instance "${request.instanceId}" is not mounted.`,
          recoverable: false,
        };
      }
      if (
        request.type === 'event' &&
        options?.enqueuedGeneration !== undefined &&
        options.enqueuedGeneration < slot.generation
      ) {
        return this.makeStaleEventNoopResponse(request, current);
      }
    }

    const effectiveRequest: WorkerRequest =
      request.type === 'mount' && request.handlerGeneration !== slot.generation
        ? { ...request, handlerGeneration: slot.generation }
        : request;

    return this.postRawToSlot(slot, effectiveRequest, options);
  }

  private async drainSlotQueue(slot: WorkerSlot): Promise<void> {
    if (slot.draining) return;
    slot.draining = true;
    try {
      while (!this.disposed && slot.queue.length > 0) {
        if (slot.recovering) {
          await slot.recovering;
          continue;
        }
        const entry = slot.queue.shift();
        if (!entry) break;
        const { request, resolve, expectedTracked, enqueuedGeneration } = entry;
        const rev = 'rev' in request && typeof request.rev === 'number' ? request.rev : 0;

        if (this.disposed) {
          resolve({
            type: 'error',
            requestId: request.requestId,
            instanceId: request.instanceId,
            rev,
            code: 'POOL_DISPOSED',
            message: 'Worker pool has been disposed.',
            recoverable: false,
          });
          continue;
        }

        if (request.type === 'unmount') {
          if (!slot.worker) {
            resolve({
              type: 'tree_full',
              requestId: request.requestId,
              instanceId: request.instanceId,
              rev: 0,
              tree: null,
              intents: [],
              stateSnapshot: {},
            });
            continue;
          }
        } else {
          if (request.type !== 'mount' && this.faultedInstances.has(request.instanceId)) {
            resolve({
              type: 'error',
              requestId: request.requestId,
              instanceId: request.instanceId,
              rev,
              code: 'INSTANCE_FAULTED',
              message: `Widget instance "${request.instanceId}" is isolated after a prior fault.`,
              recoverable: false,
            });
            continue;
          }
          const current = slot.instances.get(request.instanceId);
          if (!current || (expectedTracked && current !== expectedTracked)) {
            resolve({
              type: 'error',
              requestId: request.requestId,
              instanceId: request.instanceId,
              rev,
              code: 'INSTANCE_NOT_FOUND',
              message: `Widget instance "${request.instanceId}" is not mounted.`,
              recoverable: false,
            });
            continue;
          }
          if (
            request.type === 'event' &&
            enqueuedGeneration !== undefined &&
            enqueuedGeneration < slot.generation
          ) {
            resolve(this.makeStaleEventNoopResponse(request, current));
            continue;
          }
        }

        const res = await this.dispatchNowToSlot(slot, request, {
          expectedTracked,
          enqueuedGeneration,
        });
        resolve(res);
      }
    } finally {
      slot.draining = false;
      if (!this.disposed && slot.queue.length > 0 && !slot.recovering) {
        void this.drainSlotQueue(slot);
      }
    }
  }

  private sendToSlot(
    slot: WorkerSlot,
    request: WorkerRequest,
    options?: {
      internal?: boolean;
      expectedTracked?: TrackedInstance;
      enqueuedGeneration?: number;
    },
  ): Promise<WorkerResponse> {
    if (this.disposed) {
      return Promise.resolve({
        type: 'error',
        requestId: request.requestId,
        instanceId: request.instanceId,
        rev: 'rev' in request && typeof request.rev === 'number' ? request.rev : 0,
        code: 'POOL_DISPOSED',
        message: 'Worker pool has been disposed.',
        recoverable: false,
      });
    }

    const enqueuedGeneration = options?.enqueuedGeneration ?? slot.generation;
    if (options?.internal) {
      return this.dispatchNowToSlot(slot, request, { ...options, enqueuedGeneration });
    }

    return new Promise<WorkerResponse>((resolve) => {
      slot.queue.push({
        request,
        resolve,
        expectedTracked: options?.expectedTracked,
        enqueuedGeneration,
      });
      void this.drainSlotQueue(slot);
    });
  }

  private async recoverSlot(
    slot: WorkerSlot,
    offendingInstanceId: string | null,
    errorCode: string,
    errorMessage: string,
  ): Promise<void> {
    if (this.disposed) return;

    // 1. Terminate ONLY this slot's worker (sibling workers are untouched).
    slot.generation += 1;
    const deadWorker = slot.worker;
    slot.worker = null;
    slot.initPromise = null;
    if (deadWorker) {
      deadWorker.onmessage = null;
      deadWorker.onerror = null;
      try {
        deadWorker.terminate();
      } catch {
        // Ignore terminate errors
      }
    }

    // 2. Drain pending RPCs on this slot, clearing all timers.
    const orphanedPending = Array.from(slot.pending.values());
    slot.pending.clear();
    for (const entry of orphanedPending) {
      clearTimeout(entry.timer);
    }

    // 3. Isolate ONLY the offending instanceId.
    if (offendingInstanceId !== null) {
      slot.instances.delete(offendingInstanceId);
      if (this.instanceToSlot.get(offendingInstanceId) === slot.index) {
        this.instanceToSlot.delete(offendingInstanceId);
      }
      this.faultedInstances.add(offendingInstanceId);
      this.onInstanceFaulted?.(offendingInstanceId, errorCode, errorMessage);

      // Immediately resolve any queued (not-yet-sent) RPCs for the offending instance.
      if (slot.queue.length > 0) {
        const retainedQueue: QueuedRpc[] = [];
        for (const queued of slot.queue) {
          if (queued.request.instanceId === offendingInstanceId) {
            queued.resolve({
              type: 'error',
              requestId: queued.request.requestId,
              instanceId: offendingInstanceId,
              rev:
                'rev' in queued.request && typeof queued.request.rev === 'number'
                  ? queued.request.rev
                  : 0,
              code: errorCode,
              message: errorMessage,
              recoverable: false,
            });
          } else {
            retainedQueue.push(queued);
          }
        }
        slot.queue = retainedQueue;
      }
    }

    // Resolve all pending RPCs for the offending instance immediately with error.
    const survivingPending: PendingRpc[] = [];
    for (const entry of orphanedPending) {
      if (offendingInstanceId !== null && entry.request.instanceId === offendingInstanceId) {
        entry.resolve({
          type: 'error',
          requestId: entry.requestId,
          instanceId: offendingInstanceId,
          rev: 'rev' in entry.request && typeof entry.request.rev === 'number' ? entry.request.rev : 0,
          code: errorCode,
          message: errorMessage,
          recoverable: false,
        });
      } else if (!entry.internal) {
        survivingPending.push(entry);
      } else {
        entry.resolve({
          type: 'error',
          requestId: entry.requestId,
          instanceId: entry.request.instanceId,
          rev: 0,
          code: errorCode,
          message: errorMessage,
          recoverable: false,
        });
      }
    }

    // 4. Respawn worker and re-mount all surviving healthy instances from latest code + stateSnapshot.
    const survivingInstances = Array.from(slot.instances.values()).filter((inst) => inst.mounted);
    if (survivingInstances.length === 0 && survivingPending.length === 0) {
      return;
    }

    const recoveryTask = (async () => {
      if (this.disposed) return;

      const remountedOk = new Set<string>();
      for (const inst of survivingInstances) {
        if (this.disposed) return;
        if (slot.instances.get(inst.instanceId) !== inst) continue;
        const req: WorkerRequest = {
          type: 'mount',
          requestId: this.nextRequestId('remount'),
          instanceId: inst.instanceId,
          code: inst.code,
          rev: inst.rev,
          persistedState: clonePrototypeFreeRecord(inst.stateSnapshot),
          hydrations: { ...inst.hydrations },
          handlerGeneration: slot.generation,
        };
        const res = await this.sendToSlot(slot, req, { internal: true, expectedTracked: inst });
        if (slot.instances.get(inst.instanceId) !== inst) continue;
        if (res.type === 'tree_full' || res.type === 'tree_patch') {
          remountedOk.add(inst.instanceId);
          this.onInstanceRemounted?.(inst.instanceId, res);
          const remountListeners = this.instanceRemountListeners.get(inst.instanceId);
          if (remountListeners) {
            for (const listener of Array.from(remountListeners)) {
              try {
                listener(res);
              } catch {
                // Ignore subscriber errors so sibling recovery continues
              }
            }
          }
        } else {
          slot.instances.delete(inst.instanceId);
          if (this.instanceToSlot.get(inst.instanceId) === slot.index) {
            this.instanceToSlot.delete(inst.instanceId);
          }
          this.faultedInstances.add(inst.instanceId);
          this.onInstanceFaulted?.(
            inst.instanceId,
            res.type === 'error' ? res.code : 'REMOUNT_FAILED',
            res.type === 'error' ? res.message : `Unexpected remount response: ${res.type}`,
          );
        }
      }

      // Replay any pending RPCs belonging to surviving healthy instances.
      for (const entry of survivingPending) {
        if (this.disposed) return;
        const id = entry.request.instanceId;
        const rev =
          'rev' in entry.request && typeof entry.request.rev === 'number' ? entry.request.rev : 0;
        let current: TrackedInstance | undefined;
        if (entry.request.type !== 'unmount') {
          current = slot.instances.get(id);
          if (!current || (entry.expectedTracked && current !== entry.expectedTracked)) {
            entry.resolve({
              type: 'error',
              requestId: entry.requestId,
              instanceId: id,
              rev,
              code: 'INSTANCE_NOT_FOUND',
              message: `Widget instance "${id}" is not mounted.`,
              recoverable: false,
            });
            continue;
          }
        }
        if (entry.request.type === 'mount' || entry.request.type === 'unmount' || remountedOk.has(id)) {
          if (
            entry.request.type === 'event' &&
            current &&
            entry.enqueuedGeneration !== undefined &&
            entry.enqueuedGeneration < slot.generation
          ) {
            entry.resolve(this.makeStaleEventNoopResponse(entry.request, current));
            continue;
          }
          const replayRes = await this.dispatchNowToSlot(slot, entry.request, {
            expectedTracked: entry.expectedTracked,
            enqueuedGeneration: entry.enqueuedGeneration,
          });
          entry.resolve(replayRes);
        } else {
          entry.resolve({
            type: 'error',
            requestId: entry.requestId,
            instanceId: id,
            rev,
            code: 'REMOUNT_FAILED',
            message: 'Healthy widget could not be remounted after worker respawn.',
            recoverable: false,
          });
        }
      }
    })();

    slot.recovering = recoveryTask;
    try {
      await recoveryTask;
    } finally {
      if (slot.recovering === recoveryTask) {
        slot.recovering = null;
      }
      if (!this.disposed && slot.queue.length > 0) {
        void this.drainSlotQueue(slot);
      }
    }
  }

  private wasmUnsupportedError(requestId: string, instanceId: string, rev = 0): WorkerResponse {
    return {
      type: 'error',
      requestId,
      instanceId,
      rev,
      code: 'WASM_UNSUPPORTED',
      message: 'WebAssembly is not supported or blocked by CSP in this environment.',
      recoverable: false,
    };
  }

  public async mount(
    instanceId: string,
    code: string,
    options?: {
      rev?: number;
      persistedState?: Record<string, unknown>;
      hydrations?: Record<string, HydrationPayload>;
    },
  ): Promise<WorkerResponse> {
    const requestId = this.nextRequestId('mount');
    const rev = options?.rev ?? 1;
    if (!this.wasmCheck()) {
      return this.wasmUnsupportedError(requestId, instanceId, rev);
    }

    // Explicit mount clears any prior fault quarantine (e.g. user clicked Retry)
    this.faultedInstances.delete(instanceId);

    let slotIdx = this.instanceToSlot.get(instanceId);
    if (slotIdx === undefined) {
      slotIdx = this.pickSlotIndex();
      this.instanceToSlot.set(instanceId, slotIdx);
    }
    const slot = this.slots[slotIdx];
    if (slot.recovering) {
      await slot.recovering;
      if (this.disposed) {
        return {
          type: 'error',
          requestId,
          instanceId,
          rev,
          code: 'POOL_DISPOSED',
          message: 'Worker pool has been disposed.',
          recoverable: false,
        };
      }
      if (this.instanceToSlot.get(instanceId) !== slot.index) {
        return {
          type: 'error',
          requestId,
          instanceId,
          rev,
          code: 'INSTANCE_NOT_FOUND',
          message: `Widget instance "${instanceId}" is not mounted.`,
          recoverable: false,
        };
      }
    }

    const tracked: TrackedInstance = {
      instanceId,
      code,
      rev,
      stateSnapshot: options?.persistedState ? clonePrototypeFreeRecord(options.persistedState) : {},
      hydrations: options?.hydrations ? { ...options.hydrations } : {},
      mounted: false,
    };
    slot.instances.set(instanceId, tracked);

    return this.sendToSlot(
      slot,
      {
        type: 'mount',
        requestId,
        instanceId,
        code,
        rev,
        ...(options?.persistedState ? { persistedState: tracked.stateSnapshot } : {}),
        ...(options?.hydrations ? { hydrations: tracked.hydrations } : {}),
        handlerGeneration: slot.generation,
      },
      { expectedTracked: tracked },
    );
  }

  public async updateCode(instanceId: string, code: string, rev: number): Promise<WorkerResponse> {
    const requestId = this.nextRequestId('update');
    if (!this.wasmCheck()) {
      return this.wasmUnsupportedError(requestId, instanceId, rev);
    }
    if (this.faultedInstances.has(instanceId)) {
      return {
        type: 'error',
        requestId,
        instanceId,
        rev,
        code: 'INSTANCE_FAULTED',
        message: `Widget instance "${instanceId}" is isolated after a prior fault.`,
        recoverable: false,
      };
    }

    const slotIdx = this.instanceToSlot.get(instanceId);
    if (slotIdx === undefined) {
      return this.mount(instanceId, code, { rev });
    }
    const slot = this.slots[slotIdx];
    if (slot.recovering) await slot.recovering;
    const tracked = slot.instances.get(instanceId);
    if (!tracked) {
      return {
        type: 'error',
        requestId,
        instanceId,
        rev,
        code: 'INSTANCE_NOT_FOUND',
        message: `Widget instance "${instanceId}" is not mounted.`,
        recoverable: false,
      };
    }

    return this.sendToSlot(
      slot,
      {
        type: 'update_code',
        requestId,
        instanceId,
        code,
        rev,
      },
      { expectedTracked: tracked },
    );
  }

  public async dispatchEvent(
    instanceId: string,
    handlerId: string,
    payload?: unknown,
    metaOrInputSeq?: number | UiEventMeta,
  ): Promise<WorkerResponse> {
    const requestId = this.nextRequestId('event');
    const inputSeq =
      typeof metaOrInputSeq === 'number' ? metaOrInputSeq : metaOrInputSeq?.inputSeq;
    const controlId =
      typeof metaOrInputSeq === 'object' && metaOrInputSeq !== null
        ? metaOrInputSeq.controlId
        : undefined;
    if (!this.wasmCheck()) {
      return this.wasmUnsupportedError(requestId, instanceId, 0);
    }
    if (this.faultedInstances.has(instanceId)) {
      return {
        type: 'error',
        requestId,
        instanceId,
        rev: 0,
        code: 'INSTANCE_FAULTED',
        message: `Widget instance "${instanceId}" is isolated after a prior fault.`,
        recoverable: false,
      };
    }

    const slotIdx = this.instanceToSlot.get(instanceId);
    if (slotIdx === undefined) {
      return {
        type: 'error',
        requestId,
        instanceId,
        rev: 0,
        code: 'INSTANCE_NOT_FOUND',
        message: `Widget instance "${instanceId}" is not mounted.`,
        recoverable: false,
      };
    }
    const slot = this.slots[slotIdx];
    const generationBeforeWait = slot.generation;
    if (slot.recovering) await slot.recovering;
    if (this.disposed) {
      return {
        type: 'error',
        requestId,
        instanceId,
        rev: 0,
        code: 'POOL_DISPOSED',
        message: 'Worker pool has been disposed.',
        recoverable: false,
      };
    }
    if (this.faultedInstances.has(instanceId)) {
      return {
        type: 'error',
        requestId,
        instanceId,
        rev: 0,
        code: 'INSTANCE_FAULTED',
        message: `Widget instance "${instanceId}" is isolated after a prior fault.`,
        recoverable: false,
      };
    }
    const tracked = slot.instances.get(instanceId);
    if (!tracked) {
      return {
        type: 'error',
        requestId,
        instanceId,
        rev: 0,
        code: 'INSTANCE_NOT_FOUND',
        message: `Widget instance "${instanceId}" is not mounted.`,
        recoverable: false,
      };
    }

    const eventReq: Extract<WorkerRequest, { type: 'event' }> = {
      type: 'event',
      requestId,
      instanceId,
      handlerId,
      ...(payload !== undefined ? { payload } : {}),
      ...(inputSeq !== undefined ? { inputSeq } : {}),
      ...(controlId !== undefined ? { controlId } : {}),
    };

    if (slot.generation !== generationBeforeWait) {
      return this.makeStaleEventNoopResponse(eventReq, tracked);
    }

    return this.sendToSlot(slot, eventReq, {
      expectedTracked: tracked,
      enqueuedGeneration: generationBeforeWait,
    });
  }

  public async hydrate(instanceId: string, hydration: HydrationPayload): Promise<WorkerResponse> {
    const requestId = this.nextRequestId('hydrate');
    if (!this.wasmCheck()) {
      return this.wasmUnsupportedError(requestId, instanceId, 0);
    }
    if (this.faultedInstances.has(instanceId)) {
      return {
        type: 'error',
        requestId,
        instanceId,
        rev: 0,
        code: 'INSTANCE_FAULTED',
        message: `Widget instance "${instanceId}" is isolated after a prior fault.`,
        recoverable: false,
      };
    }

    const slotIdx = this.instanceToSlot.get(instanceId);
    if (slotIdx === undefined) {
      return {
        type: 'error',
        requestId,
        instanceId,
        rev: 0,
        code: 'INSTANCE_NOT_FOUND',
        message: `Widget instance "${instanceId}" is not mounted.`,
        recoverable: false,
      };
    }
    const slot = this.slots[slotIdx];
    if (slot.recovering) await slot.recovering;

    const tracked = slot.instances.get(instanceId);
    if (!tracked) {
      return {
        type: 'error',
        requestId,
        instanceId,
        rev: 0,
        code: 'INSTANCE_NOT_FOUND',
        message: `Widget instance "${instanceId}" is not mounted.`,
        recoverable: false,
      };
    }
    tracked.hydrations[hydration.nodeId] = hydration;

    return this.sendToSlot(
      slot,
      {
        type: 'hydrate',
        requestId,
        instanceId,
        hydration,
      },
      { expectedTracked: tracked },
    );
  }

  public async unmount(instanceId: string): Promise<WorkerResponse> {
    const requestId = this.nextRequestId('unmount');
    this.faultedInstances.delete(instanceId);

    const slotIdx = this.instanceToSlot.get(instanceId);
    if (slotIdx === undefined) {
      return {
        type: 'tree_full',
        requestId,
        instanceId,
        rev: 0,
        tree: null,
        intents: [],
        stateSnapshot: {},
      };
    }

    this.instanceToSlot.delete(instanceId);
    const slot = this.slots[slotIdx];
    slot.instances.delete(instanceId);

    if (!slot.worker) {
      return {
        type: 'tree_full',
        requestId,
        instanceId,
        rev: 0,
        tree: null,
        intents: [],
        stateSnapshot: {},
      };
    }

    if (slot.recovering) await slot.recovering;
    if (!slot.worker) {
      return {
        type: 'tree_full',
        requestId,
        instanceId,
        rev: 0,
        tree: null,
        intents: [],
        stateSnapshot: {},
      };
    }

    return this.sendToSlot(slot, {
      type: 'unmount',
      requestId,
      instanceId,
    });
  }

  public dispose(): void {
    this.disposed = true;
    for (const slot of this.slots) {
      slot.generation += 1;
      for (const pending of slot.pending.values()) {
        clearTimeout(pending.timer);
        pending.resolve({
          type: 'error',
          requestId: pending.requestId,
          instanceId: pending.request.instanceId,
          rev: 0,
          code: 'POOL_DISPOSED',
          message: 'Worker pool disposed.',
          recoverable: false,
        });
      }
      slot.pending.clear();
      for (const queued of slot.queue) {
        queued.resolve({
          type: 'error',
          requestId: queued.request.requestId,
          instanceId: queued.request.instanceId,
          rev:
            'rev' in queued.request && typeof queued.request.rev === 'number'
              ? queued.request.rev
              : 0,
          code: 'POOL_DISPOSED',
          message: 'Worker pool disposed.',
          recoverable: false,
        });
      }
      slot.queue.length = 0;
      slot.instances.clear();
      slot.initPromise = null;
      if (slot.worker) {
        slot.worker.onmessage = null;
        slot.worker.onerror = null;
        try {
          slot.worker.terminate();
        } catch {
          // Ignore
        }
        slot.worker = null;
      }
    }
    this.instanceToSlot.clear();
    this.faultedInstances.clear();
    this.instanceRemountListeners.clear();
  }
}

let defaultPool: QuickJsWorkerPool | null = null;

export function getDefaultQuickJsWorkerPool(): QuickJsWorkerPool {
  if (!defaultPool) {
    defaultPool = new QuickJsWorkerPool();
  }
  return defaultPool;
}

export function resetDefaultQuickJsWorkerPool(): void {
  if (defaultPool) {
    defaultPool.dispose();
    defaultPool = null;
  }
}
