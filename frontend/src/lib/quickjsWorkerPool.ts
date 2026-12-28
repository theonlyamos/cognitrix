// Lazy 2-Worker QuickJS-WASM pool with 500ms RPC watchdog, single-instance fault
// isolation, automatic worker respawn, and healthy widget remount from stateSnapshot.

import {
  RPC_WATCHDOG_MS,
  clonePrototypeFreeRecord,
  type HydrationPayload,
  type WorkerRequest,
  type WorkerResponse,
} from './vdomProtocol';

export const DEFAULT_WORKER_POOL_SIZE = 2;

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
  workerFactory?: WorkerFactory;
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
}

interface WorkerSlot {
  index: number;
  worker: WorkerLike | null;
  generation: number;
  instances: Map<string, TrackedInstance>;
  pending: Map<string, PendingRpc>;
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
  private readonly workerFactory: WorkerFactory;
  private readonly wasmCheck: () => boolean;
  private readonly onInstanceFaulted?: (instanceId: string, code: string, message: string) => void;
  private readonly onInstanceRemounted?: (instanceId: string, response: WorkerResponse) => void;

  private readonly slots: WorkerSlot[];
  private readonly instanceToSlot = new Map<string, number>();
  private readonly faultedInstances = new Set<string>();
  private nextSlotCursor = 0;
  private reqCounter = 0;
  private disposed = false;

  constructor(options: QuickJsWorkerPoolOptions = {}) {
    this.poolSize = Math.max(1, options.poolSize ?? DEFAULT_WORKER_POOL_SIZE);
    this.watchdogMs = options.watchdogMs ?? RPC_WATCHDOG_MS;
    this.workerFactory = options.workerFactory ?? defaultWorkerFactory;
    this.wasmCheck = options.wasmSupported ?? isWasmSupported;
    this.onInstanceFaulted = options.onInstanceFaulted;
    this.onInstanceRemounted = options.onInstanceRemounted;

    this.slots = [];
    for (let i = 0; i < this.poolSize; i += 1) {
      this.slots.push({
        index: i,
        worker: null,
        generation: 0,
        instances: new Map(),
        pending: new Map(),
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
    if (tracked && (response.type === 'tree_full' || response.type === 'tree_patch')) {
      tracked.rev = response.rev;
      tracked.stateSnapshot = clonePrototypeFreeRecord(response.stateSnapshot);
      tracked.mounted = true;
      if (pending.request.type === 'mount' || pending.request.type === 'update_code') {
        tracked.code = pending.request.code;
      } else if (pending.request.type === 'hydrate') {
        tracked.hydrations[pending.request.hydration.nodeId] = pending.request.hydration;
      }
    } else if (tracked && response.type === 'error' && !response.recoverable && pending.request.type === 'mount' && !tracked.mounted) {
      slot.instances.delete(response.instanceId);
      if (this.instanceToSlot.get(response.instanceId) === slot.index) {
        this.instanceToSlot.delete(response.instanceId);
      }
    }

    pending.resolve(response);
  }

  private sendToSlot(
    slot: WorkerSlot,
    request: WorkerRequest,
    options?: { internal?: boolean },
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

    const worker = this.ensureWorker(slot);
    const generation = slot.generation;

    return new Promise<WorkerResponse>((resolve) => {
      const timer = setTimeout(() => {
        if (this.disposed || slot.generation !== generation) return;
        void this.recoverSlot(
          slot,
          request.instanceId,
          'WATCHDOG_TIMEOUT',
          `Widget exceeded ${this.watchdogMs}ms execution watchdog and was terminated.`,
        );
      }, this.watchdogMs);

      slot.pending.set(request.requestId, {
        requestId: request.requestId,
        request,
        resolve,
        timer,
        internal: options?.internal,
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
      this.ensureWorker(slot);

      const remountedOk = new Set<string>();
      for (const inst of survivingInstances) {
        if (this.disposed) return;
        const req: WorkerRequest = {
          type: 'mount',
          requestId: this.nextRequestId('remount'),
          instanceId: inst.instanceId,
          code: inst.code,
          rev: inst.rev,
          persistedState: clonePrototypeFreeRecord(inst.stateSnapshot),
          hydrations: { ...inst.hydrations },
        };
        const res = await this.sendToSlot(slot, req, { internal: true });
        if (res.type === 'tree_full' || res.type === 'tree_patch') {
          remountedOk.add(inst.instanceId);
          this.onInstanceRemounted?.(inst.instanceId, res);
        } else {
          slot.instances.delete(inst.instanceId);
          if (this.instanceToSlot.get(inst.instanceId) === slot.index) {
            this.instanceToSlot.delete(inst.instanceId);
          }
          this.faultedInstances.add(inst.instanceId);
          this.onInstanceFaulted?.(inst.instanceId, res.code, res.message);
        }
      }

      // Replay any pending RPCs belonging to surviving healthy instances.
      for (const entry of survivingPending) {
        if (this.disposed) return;
        const id = entry.request.instanceId;
        if (entry.request.type === 'mount' || remountedOk.has(id)) {
          const replayRes = await this.sendToSlot(slot, entry.request);
          entry.resolve(replayRes);
        } else {
          entry.resolve({
            type: 'error',
            requestId: entry.requestId,
            instanceId: id,
            rev: 'rev' in entry.request && typeof entry.request.rev === 'number' ? entry.request.rev : 0,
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
    if (slot.recovering) await slot.recovering;

    const tracked: TrackedInstance = {
      instanceId,
      code,
      rev,
      stateSnapshot: options?.persistedState ? clonePrototypeFreeRecord(options.persistedState) : {},
      hydrations: options?.hydrations ? { ...options.hydrations } : {},
      mounted: false,
    };
    slot.instances.set(instanceId, tracked);

    return this.sendToSlot(slot, {
      type: 'mount',
      requestId,
      instanceId,
      code,
      rev,
      ...(options?.persistedState ? { persistedState: tracked.stateSnapshot } : {}),
      ...(options?.hydrations ? { hydrations: tracked.hydrations } : {}),
    });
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

    return this.sendToSlot(slot, {
      type: 'update_code',
      requestId,
      instanceId,
      code,
      rev,
    });
  }

  public async dispatchEvent(
    instanceId: string,
    handlerId: string,
    payload?: unknown,
    inputSeq?: number,
  ): Promise<WorkerResponse> {
    const requestId = this.nextRequestId('event');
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

    return this.sendToSlot(slot, {
      type: 'event',
      requestId,
      instanceId,
      handlerId,
      ...(payload !== undefined ? { payload } : {}),
      ...(inputSeq !== undefined ? { inputSeq } : {}),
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
    if (tracked) {
      tracked.hydrations[hydration.nodeId] = hydration;
    }

    return this.sendToSlot(slot, {
      type: 'hydrate',
      requestId,
      instanceId,
      hydration,
    });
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
      slot.instances.clear();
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
