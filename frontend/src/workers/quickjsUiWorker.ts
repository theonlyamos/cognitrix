// Dedicated Web Worker entrypoint wrapping QuickJsSandboxEngine.
// Both the sandbox engine and QuickJS-WASM are loaded lazily on the first request.

import type { WorkerRequest, WorkerResponse } from '../lib/vdomProtocol';
import type { QuickJsSandboxEngine } from './quickjsSandboxEngine';

let enginePromise: Promise<QuickJsSandboxEngine> | null = null;
let queue: Promise<void> = Promise.resolve();

function getEngine(): Promise<QuickJsSandboxEngine> {
  if (!enginePromise) {
    enginePromise = import('./quickjsSandboxEngine').then((mod) => new mod.QuickJsSandboxEngine());
  }
  return enginePromise;
}

interface DedicatedWorkerScopeLike {
  onmessage: ((event: MessageEvent<WorkerRequest>) => void) | null;
  postMessage(message: WorkerResponse): void;
}

const workerScope = self as unknown as DedicatedWorkerScopeLike;

workerScope.onmessage = (event: MessageEvent<WorkerRequest>) => {
  const req = event.data;
  queue = queue.then(async () => {
    try {
      const engine = await getEngine();
      const response = await engine.handleRequest(req);
      workerScope.postMessage(response);
    } catch (err) {
      const fallback: WorkerResponse = {
        type: 'error',
        requestId: req.requestId,
        instanceId: req.instanceId,
        rev: 'rev' in req && typeof req.rev === 'number' ? req.rev : 0,
        code: 'WORKER_INTERNAL_ERROR',
        message: err instanceof Error ? err.message : String(err),
        recoverable: false,
      };
      workerScope.postMessage(fallback);
    }
  });
};
