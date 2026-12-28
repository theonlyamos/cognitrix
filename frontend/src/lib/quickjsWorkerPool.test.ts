import { afterEach, describe, expect, it, vi } from 'vitest';
import { QuickJsSandboxEngine } from '../workers/quickjsSandboxEngine';
import {
  QuickJsWorkerPool,
  isWasmSupported,
  type WorkerFactory,
  type WorkerLike,
} from './quickjsWorkerPool';
import {
  applyVdomPatch,
  type VElementNode,
  type VNode,
  type WorkerRequest,
  type WorkerResponse,
} from './vdomProtocol';

/**
 * In-process WorkerLike backed by a REAL QuickJsSandboxEngine (real QuickJS-WASM).
 * Optional `shouldHang` hook lets tests simulate a hung worker for watchdog verification.
 */
function createRealQuickJsTestWorker(options?: {
  shouldHang?: (req: WorkerRequest) => boolean;
  onTerminate?: () => void;
}): WorkerLike {
  const engine = new QuickJsSandboxEngine();
  let terminated = false;
  let queue: Promise<void> = Promise.resolve();

  const worker: WorkerLike = {
    onmessage: null,
    onerror: null,
    postMessage(req: WorkerRequest) {
      if (terminated) return;
      if (options?.shouldHang?.(req)) {
        // Deliberately never reply to trigger the host RPC watchdog
        return;
      }
      queue = queue.then(async () => {
        if (terminated) return;
        const res = await engine.handleRequest(req);
        if (terminated) return;
        worker.onmessage?.({ data: res });
      });
    },
    terminate() {
      terminated = true;
      options?.onTerminate?.();
      engine.dispose();
    },
  };

  return worker;
}

describe('QuickJsSandboxEngine (real QuickJS-WASM)', () => {
  const engines: QuickJsSandboxEngine[] = [];

  function makeEngine(): QuickJsSandboxEngine {
    const engine = new QuickJsSandboxEngine();
    engines.push(engine);
    return engine;
  }

  afterEach(() => {
    while (engines.length > 0) {
      engines.pop()?.dispose();
    }
  });

  it('executes stateful useState, useMemo, useReducer, dispatch intents, and useHydration', async () => {
    const engine = makeEngine();
    const code = `
      function reducer(state, action) {
        if (action.type === "add") return state + action.amount;
        return state;
      }
      export default function CounterCard() {
        const [count, setCount] = useState(2);
        const [total, send] = useReducer(reducer, 10);
        const doubled = useMemo(() => count * 2, [count]);
        const media = useHydration("img-1");
        return (
          <Stack gap="md">
            <Metric label="Count" value={count} />
            <Metric label="Doubled" value={doubled} />
            <Metric label="Total" value={total} />
            <Metric label="MediaStatus" value={media.status} />
            <Slider
              min={0}
              max={20}
              value={count}
              onChange={(next) => {
                setCount(next);
                send({ type: "add", amount: 5 });
                dispatch({ kind: "send_action", payload: { action: "adjusted", value: next } });
              }}
            />
          </Stack>
        );
      }
    `;

    const mounted = await engine.handleRequest({
      type: 'mount',
      requestId: 'r1',
      instanceId: 'w1',
      code,
      rev: 1,
    });
    expect(mounted.type).toBe('tree_full');
    if (mounted.type !== 'tree_full' || !mounted.tree || mounted.tree.kind !== 'element') return;

    let currentTree: VNode | null = mounted.tree;
    const slider = mounted.tree.children[4] as VElementNode;
    const onChangeId = slider.handlers?.onChange;
    expect(onChangeId).toBe('h_0');
    expect((mounted.tree.children[0] as VElementNode).props.value).toBe(2);
    expect((mounted.tree.children[1] as VElementNode).props.value).toBe(4);
    expect((mounted.tree.children[2] as VElementNode).props.value).toBe(10);
    expect((mounted.tree.children[3] as VElementNode).props.value).toBe('pending');

    // Trigger event
    const ev = await engine.handleRequest({
      type: 'event',
      requestId: 'r2',
      instanceId: 'w1',
      handlerId: onChangeId!,
      payload: 7,
      inputSeq: 3,
    });
    expect(ev.type).toBe('tree_patch');
    if (ev.type !== 'tree_patch') return;
    expect(ev.inputSeq).toBe(3);
    expect(ev.intents).toHaveLength(1);
    expect(ev.intents[0].kind).toBe('send_action');
    expect(ev.intents[0].payload.value).toBe(7);

    currentTree = applyVdomPatch(currentTree, ev.ops);
    expect(currentTree?.kind).toBe('element');
    if (currentTree?.kind === 'element') {
      expect((currentTree.children[0] as VElementNode).props.value).toBe(7);
      expect((currentTree.children[1] as VElementNode).props.value).toBe(14);
      expect((currentTree.children[2] as VElementNode).props.value).toBe(15);
    }

    // Hydrate node
    const hyd = await engine.handleRequest({
      type: 'hydrate',
      requestId: 'r3',
      instanceId: 'w1',
      hydration: {
        nodeId: 'img-1',
        status: 'ready',
        data: { url: '/api/v1/artifacts/a1/raw' },
      },
    });
    expect(hyd.type).toBe('tree_patch');
    if (hyd.type !== 'tree_patch') return;
    currentTree = applyVdomPatch(currentTree, hyd.ops);
    if (currentTree?.kind === 'element') {
      expect((currentTree.children[3] as VElementNode).props.value).toBe('ready');
    }
  });

  it('preserves keyed hook state across streaming update_code and recovers from invalid mid-stream chunks', async () => {
    const engine = makeEngine();
    const v1 = `
      export default function SliderApp() {
        const [rate, setRate] = useState(5);
        return (
          <Stack>
            <Metric label="Rate" value={rate} />
            <Slider min={0} max={100} value={rate} onChange={(v) => setRate(v)} />
          </Stack>
        );
      }
    `;
    const m = await engine.handleRequest({
      type: 'mount',
      requestId: 'm1',
      instanceId: 'stream-1',
      code: v1,
      rev: 1,
    });
    expect(m.type).toBe('tree_full');
    if (m.type !== 'tree_full' || !m.tree || m.tree.kind !== 'element') return;
    let tree: VNode | null = m.tree;
    const handlerId = (m.tree.children[1] as VElementNode).handlers?.onChange;
    expect(handlerId).toBeDefined();
    if (!handlerId) return;

    // User drags slider to 42
    const drag = await engine.handleRequest({
      type: 'event',
      requestId: 'e1',
      instanceId: 'stream-1',
      handlerId,
      payload: 42,
    });
    expect(drag.type).toBe('tree_patch');
    if (drag.type !== 'tree_patch') return;
    tree = applyVdomPatch(tree, drag.ops);

    // Invalid mid-stream update_code fails recoverably and leaves mounted state untouched
    const broken = await engine.handleRequest({
      type: 'update_code',
      requestId: 'u-bad',
      instanceId: 'stream-1',
      code: 'export default function SliderApp() { const [rate, setRate] = useState(5); return (',
      rev: 2,
    });
    expect(broken.type).toBe('error');
    if (broken.type === 'error') {
      expect(broken.recoverable).toBe(true);
    }

    // Next valid streamed chunk adds a Callout and updates a label; user's rate === 42 MUST survive!
    const v2 = `
      export default function SliderApp() {
        const [rate, setRate] = useState(5);
        const projected = useMemo(() => rate * 10, [rate]);
        return (
          <Stack>
            <Metric label="Selected Rate" value={rate} />
            <Slider min={0} max={100} value={rate} onChange={(v) => setRate(v)} />
            <Callout tone="ok">{projected}</Callout>
          </Stack>
        );
      }
    `;
    const u2 = await engine.handleRequest({
      type: 'update_code',
      requestId: 'u2',
      instanceId: 'stream-1',
      code: v2,
      rev: 3,
    });
    expect(u2.type).toBe('tree_patch');
    if (u2.type !== 'tree_patch') return;
    tree = applyVdomPatch(tree, u2.ops);
    expect(tree?.kind).toBe('element');
    if (tree?.kind === 'element') {
      expect((tree.children[0] as VElementNode).props.label).toBe('Selected Rate');
      expect((tree.children[0] as VElementNode).props.value).toBe(42);
      const callout = tree.children[2] as VElementNode;
      expect(callout.tag).toBe('Callout');
      expect(callout.children[0]).toEqual({ kind: 'text', text: '420' });
    }
  });

  it('aborts an infinite loop in under 600ms via QuickJS interrupt handler', async () => {
    const engine = makeEngine();
    const start = performance.now();
    const res = await engine.handleRequest({
      type: 'mount',
      requestId: 'inf-1',
      instanceId: 'evil-loop',
      code: `
        export default function Hang() {
          while (true) {}
          return <Stack />;
        }
      `,
      rev: 1,
    });
    const elapsed = performance.now() - start;
    expect(res.type).toBe('error');
    if (res.type === 'error') {
      expect(res.code).toBe('CPU_LIMIT_EXCEEDED');
      expect(res.recoverable).toBe(false);
    }
    expect(elapsed).toBeLessThan(600);
  });

  it('aborts a 16 MB memory allocation bomb cleanly (single-shot and multi-chunk)', async () => {
    const engine = makeEngine();
    const singleShot = await engine.handleRequest({
      type: 'mount',
      requestId: 'oom-1',
      instanceId: 'evil-oom-1',
      code: `
        export default function Bomb() {
          const buf = new Uint8Array(20 * 1024 * 1024);
          return <Callout>{buf.length}</Callout>;
        }
      `,
      rev: 1,
    });
    expect(singleShot.type).toBe('error');
    if (singleShot.type === 'error') {
      expect(singleShot.code).toBe('MEMORY_LIMIT_EXCEEDED');
      expect(singleShot.recoverable).toBe(false);
    }

    const chunked = await engine.handleRequest({
      type: 'mount',
      requestId: 'oom-2',
      instanceId: 'evil-oom-2',
      code: `
        const retained = [];
        export default function Bomb2() {
          for (let i = 0; i < 32; i += 1) {
            retained.push(new Uint8Array(1024 * 1024));
          }
          return <Callout>{retained.length}</Callout>;
        }
      `,
      rev: 1,
    });
    expect(chunked.type).toBe('error');
    if (chunked.type === 'error') {
      expect(chunked.code).toBe('MEMORY_LIMIT_EXCEEDED');
      expect(chunked.recoverable).toBe(false);
    }

    const stringBomb = await engine.handleRequest({
      type: 'mount',
      requestId: 'oom-3',
      instanceId: 'evil-oom-3',
      code: `
        export default function Bomb3() {
          const bag = [];
          for (let i = 0; i < 40000; i += 1) {
            bag.push("x".repeat(1024) + i);
          }
          return <Callout>{bag.length}</Callout>;
        }
      `,
      rev: 1,
    });
    expect(stringBomb.type).toBe('error');
    if (stringBomb.type === 'error') {
      expect(stringBomb.code).toBe('MEMORY_LIMIT_EXCEEDED');
      expect(stringBomb.recoverable).toBe(false);
    }
  });

  it('isolates prototype pollution and exposes zero browser/network globals', async () => {
    const engine = makeEngine();
    const res = await engine.handleRequest({
      type: 'mount',
      requestId: 'sec-1',
      instanceId: 'sec-probe',
      code: `
        export default function Probe() {
          let polluted = false;
          try {
            const p = Object.getPrototypeOf({});
            p.isAdmin = true;
            polluted = ({}).isAdmin === true;
          } catch (e) {
            polluted = false;
          }
          const globals = {
            hasFetch: typeof globalThis["fetch"] !== "undefined",
            hasWindow: typeof globalThis["window"] !== "undefined",
            hasXhr: typeof globalThis["XMLHttpRequest"] !== "undefined",
            hasDocument: typeof globalThis["document"] !== "undefined",
            hasWs: typeof globalThis["WebSocket"] !== "undefined",
            hasLocalStorage: typeof globalThis["localStorage"] !== "undefined",
            hasImportScripts: typeof globalThis["importScripts"] !== "undefined",
            hasEval: typeof globalThis["eval"] !== "undefined",
            hasFunction: typeof globalThis["Function"] !== "undefined",
            hasUseState: typeof useState === "function",
          };
          return <Metric label="Probe" value={polluted ? "FAIL" : "OK"} details={globals} />;
        }
      `,
      rev: 1,
    });

    expect(res.type).toBe('tree_full');
    if (res.type !== 'tree_full' || !res.tree || res.tree.kind !== 'element') return;

    // Host Object.prototype MUST remain completely unpolluted
    expect(({} as Record<string, unknown>).isAdmin).toBeUndefined();
    expect(res.tree.props.value).toBe('OK');

    const details = res.tree.props.details as Record<string, boolean>;
    expect(details.hasFetch).toBe(false);
    expect(details.hasWindow).toBe(false);
    expect(details.hasXhr).toBe(false);
    expect(details.hasDocument).toBe(false);
    expect(details.hasWs).toBe(false);
    expect(details.hasLocalStorage).toBe(false);
    expect(details.hasImportScripts).toBe(false);
    expect(details.hasEval).toBe(false);
    expect(details.hasFunction).toBe(false);
    expect(details.hasUseState).toBe(true);
  });
});

describe('QuickJsWorkerPool (2-Worker pool, watchdog, isolation & WASM fallback)', () => {
  const pools: QuickJsWorkerPool[] = [];

  afterEach(() => {
    while (pools.length > 0) {
      pools.pop()?.dispose();
    }
    vi.restoreAllMocks();
  });

  it('lazily spawns 2 workers, isolates watchdog timeout to offending widget, respawns & remounts healthy widget with state, and leaves sibling worker untouched', async () => {
    const spawnedBySlot: number[] = [];
    const terminatedSlots: number[] = [];
    const faultedEvents: Array<{ id: string; code: string }> = [];
    const remountedEvents: Array<{ id: string; response: WorkerResponse }> = [];

    const factory: WorkerFactory = (slotIndex) => {
      spawnedBySlot.push(slotIndex);
      return createRealQuickJsTestWorker({
        shouldHang: (req) => req.instanceId === 'bad-widget' && req.type === 'event',
        onTerminate: () => {
          terminatedSlots.push(slotIndex);
        },
      });
    };

    const pool = new QuickJsWorkerPool({
      poolSize: 2,
      watchdogMs: 80,
      workerFactory: factory,
      onInstanceFaulted: (id, code) => faultedEvents.push({ id, code }),
      onInstanceRemounted: (id, response) => remountedEvents.push({ id, response }),
    });
    pools.push(pool);

    // Lazy: zero workers spawned on construction
    expect(pool.getActiveWorkerCount()).toBe(0);
    expect(spawnedBySlot).toEqual([]);

    const counterCode = `
      export default function Counter() {
        const [n, setN] = useState(1);
        return (
          <Stack>
            <Metric label="N" value={n} />
            <Slider value={n} onChange={(v) => setN(v)} />
          </Stack>
        );
      }
    `;

    // Mount healthy-slot0 -> slot 0
    const m0 = await pool.mount('healthy-slot0', counterCode, { rev: 1 });
    expect(m0.type).toBe('tree_full');
    expect(pool.getInstanceSlot('healthy-slot0')).toBe(0);
    expect(pool.getActiveWorkerCount()).toBe(1);

    // Mount sibling-slot1 -> slot 1
    const m1 = await pool.mount('sibling-slot1', counterCode, { rev: 1 });
    expect(m1.type).toBe('tree_full');
    expect(pool.getInstanceSlot('sibling-slot1')).toBe(1);
    expect(pool.getActiveWorkerCount()).toBe(2);

    // Update state on healthy-slot0 to 99 so we verify stateSnapshot survives respawn!
    const ev0 = await pool.dispatchEvent('healthy-slot0', 'h_0', 99);
    expect(ev0.type).toBe('tree_patch');
    expect(pool.getStateSnapshot('healthy-slot0')?.['root#0']).toBe(99);

    // Update state on sibling-slot1 to 77
    const ev1 = await pool.dispatchEvent('sibling-slot1', 'h_0', 77);
    expect(ev1.type).toBe('tree_patch');

    // Mount bad-widget -> lands on slot 0 (round-robin tie-breaker with slot 0 & 1 both at 1)
    const mBad = await pool.mount('bad-widget', counterCode, { rev: 1 });
    expect(mBad.type).toBe('tree_full');
    const badSlot = pool.getInstanceSlot('bad-widget');
    expect(badSlot).toBe(0);

    // Trigger hung event on bad-widget -> watchdog fires!
    const hangRes = await pool.dispatchEvent('bad-widget', 'h_0', 123);
    expect(hangRes.type).toBe('error');
    if (hangRes.type === 'error') {
      expect(hangRes.code).toBe('WATCHDOG_TIMEOUT');
      expect(hangRes.recoverable).toBe(false);
    }

    // ONLY slot 0 was terminated; slot 1 (sibling) was NEVER terminated!
    expect(terminatedSlots).toEqual([0]);
    expect(pool.isFaulted('bad-widget')).toBe(true);
    expect(pool.isFaulted('healthy-slot0')).toBe(false);
    expect(pool.isFaulted('sibling-slot1')).toBe(false);
    expect(faultedEvents).toEqual([{ id: 'bad-widget', code: 'WATCHDOG_TIMEOUT' }]);

    // Wait briefly for recovery remount (or dispatch directly — pool awaits slot.recovering)
    const afterRespawn = await pool.dispatchEvent('healthy-slot0', 'h_0', 100);
    expect(afterRespawn.type).toBe('tree_patch');
    expect(remountedEvents.some((r) => r.id === 'healthy-slot0')).toBe(true);

    // Verify healthy-slot0 was remounted WITH its persisted stateSnapshot (99) before event 100
    const remountTree = remountedEvents.find((r) => r.id === 'healthy-slot0')?.response;
    expect(remountTree?.type).toBe('tree_full');
    if (remountTree?.type === 'tree_full' && remountTree.tree?.kind === 'element') {
      expect((remountTree.tree.children[0] as VElementNode).props.value).toBe(99);
    }

    // Verify sibling-slot1 stayed completely untouched and responsive
    const siblingEv = await pool.dispatchEvent('sibling-slot1', 'h_0', 78);
    expect(siblingEv.type).toBe('tree_patch');
    expect(terminatedSlots).toEqual([0]);
    expect(spawnedBySlot).toEqual([0, 1, 0]);
  });

  it('detects WebAssembly support and returns WASM_UNSUPPORTED without spawning workers when disabled', async () => {
    expect(isWasmSupported()).toBe(true);

    // Mock WebAssembly.validate returning false
    const validateSpy = vi.spyOn(WebAssembly, 'validate').mockReturnValue(false);
    expect(isWasmSupported()).toBe(false);
    validateSpy.mockRestore();

    let spawnCount = 0;
    const pool = new QuickJsWorkerPool({
      wasmSupported: () => false,
      workerFactory: () => {
        spawnCount += 1;
        return createRealQuickJsTestWorker();
      },
    });
    pools.push(pool);

    const res = await pool.mount('w-no-wasm', '<Stack><Metric label="A" value={1} /></Stack>');
    expect(res.type).toBe('error');
    if (res.type === 'error') {
      expect(res.code).toBe('WASM_UNSUPPORTED');
      expect(res.recoverable).toBe(false);
    }
    expect(spawnCount).toBe(0);
    expect(pool.getActiveWorkerCount()).toBe(0);
  });
});
