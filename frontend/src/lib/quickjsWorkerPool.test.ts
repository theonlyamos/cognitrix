import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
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
  type VFragmentNode,
  type VNode,
  type WorkerRequest,
  type WorkerResponse,
} from './vdomProtocol';

const nodeRequire = createRequire(import.meta.url);
let cachedTestWasmModule: Promise<WebAssembly.Module> | null = null;
function compileReleaseSyncWasmModule(): Promise<WebAssembly.Module> {
  if (!cachedTestWasmModule) {
    const wasmPath = nodeRequire.resolve('@jitl/quickjs-wasmfile-release-sync/wasm');
    const buf = readFileSync(wasmPath);
    const bytes = buf.buffer.slice(buf.byteOffset, buf.byteOffset + buf.byteLength);
    cachedTestWasmModule = WebAssembly.compile(bytes);
  }
  return cachedTestWasmModule;
}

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
        const retainedStrings = [];
        export default function Bomb3() {
          for (let i = 0; i < 4096; i += 1) {
            retainedStrings.push("x".repeat(8192) + i);
          }
          return <Callout>{retainedStrings.length}</Callout>;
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

  it('strips and freezes AsyncFunction, GeneratorFunction, and AsyncGeneratorFunction constructors', async () => {
    const engine = makeEngine();
    const res = await engine.handleRequest({
      type: 'mount',
      requestId: 'sec-fn-protos',
      instanceId: 'sec-fn-protos',
      code: `
        export default function FnProtoProbe() {
          const k = "con" + "structor";
          const attempts = {
            asyncDirect: false,
            genDirect: false,
            asyncGenDirect: false,
            asyncProto: false,
            genProto: false,
            asyncGenProto: false,
            asyncFrozen: Object.isFrozen(Object.getPrototypeOf(async function () {})),
            genFrozen: Object.isFrozen(Object.getPrototypeOf(function* () {})),
            asyncGenFrozen: Object.isFrozen(Object.getPrototypeOf(async function* () {})),
            asyncCtorType: typeof Object.getPrototypeOf(async function () {})[k],
            genCtorType: typeof Object.getPrototypeOf(function* () {})[k],
            asyncGenCtorType: typeof Object.getPrototypeOf(async function* () {})[k],
          };
          try {
            Object.getPrototypeOf(async function () {})[k]("return 1")();
            attempts.asyncProto = true;
          } catch (_) {}
          try {
            Object.getPrototypeOf(function* () {})[k]("return 2")();
            attempts.genProto = true;
          } catch (_) {}
          try {
            Object.getPrototypeOf(async function* () {})[k]("return 3")();
            attempts.asyncGenProto = true;
          } catch (_) {}
          try {
            (async function () {})[k]("return 1")();
            attempts.asyncDirect = true;
          } catch (_) {}
          try {
            (function* () {})[k]("return 2")();
            attempts.genDirect = true;
          } catch (_) {}
          try {
            (async function* () {})[k]("return 3")();
            attempts.asyncGenDirect = true;
          } catch (_) {}

          return <Metric label="FnProtos" value="OK" details={attempts} />;
        }
      `,
      rev: 1,
    });

    expect(res.type).toBe('tree_full');
    if (res.type !== 'tree_full' || !res.tree || res.tree.kind !== 'element') return;

    const details = res.tree.props.details as Record<string, unknown>;
    expect(details.asyncProto).toBe(false);
    expect(details.genProto).toBe(false);
    expect(details.asyncGenProto).toBe(false);
    expect(details.asyncDirect).toBe(false);
    expect(details.genDirect).toBe(false);
    expect(details.asyncGenDirect).toBe(false);
    expect(details.asyncFrozen).toBe(true);
    expect(details.genFrozen).toBe(true);
    expect(details.asyncGenFrozen).toBe(true);
    expect(details.asyncCtorType).toBe('undefined');
    expect(details.genCtorType).toBe('undefined');
    expect(details.asyncGenCtorType).toBe('undefined');
  });

  it('boots QuickJsSandboxEngine via pre-compiled init_wasm module with zero fetch() or Worker WebAssembly.compile() calls', async () => {
    const wasmModule = await compileReleaseSyncWasmModule();
    const fetchSpy = vi.spyOn(globalThis, 'fetch').mockImplementation(() => {
      throw new Error('CSP_BLOCKED');
    });
    const compileSpy = vi.spyOn(WebAssembly, 'compile');

    try {
      const engine = makeEngine();
      const initRes = await engine.handleRequest({
        type: 'init_wasm',
        requestId: 'init-1',
        instanceId: '__worker__',
        wasmModule,
      });
      expect(initRes).toEqual({
        type: 'wasm_ready',
        requestId: 'init-1',
        instanceId: '__worker__',
      });
      expect(compileSpy).not.toHaveBeenCalled();

      const badInit = await engine.handleRequest({
        type: 'init_wasm',
        requestId: 'init-bad',
        instanceId: '__worker__',
        wasmModule: new ArrayBuffer(8) as unknown as WebAssembly.Module,
      });
      expect(badInit.type).toBe('error');
      if (badInit.type === 'error') {
        expect(badInit.code).toBe('WASM_INIT_FAILED');
      }

      const mountRes = await engine.handleRequest({
        type: 'mount',
        requestId: 'm-csp-1',
        instanceId: 'csp-widget',
        code: `
          export default function CspWidget() {
            const [count] = useState(42);
            return (
              <Stack>
                <Metric label="Value" value={count} />
                <ArtifactImage id="a1" alt="Preview" />
              </Stack>
            );
          }
        `,
        rev: 1,
      });

      expect(mountRes.type).toBe('tree_full');
      if (mountRes.type === 'tree_full' && mountRes.tree?.kind === 'element') {
        expect((mountRes.tree.children[0] as VElementNode).props.value).toBe(42);
        const img = mountRes.tree.children[1] as VElementNode;
        expect(img.tag).toBe('ArtifactImage');
        expect(img.props.nodeId).toBe('a1');
        expect('id' in img.props).toBe(false);
      }

      // Worker MUST NOT have invoked fetch() at any point during WASM init or mount.
      expect(fetchSpy).not.toHaveBeenCalled();
    } finally {
      compileSpy.mockRestore();
      fetchSpy.mockRestore();
    }
  });

  it('gives directly nested stateful components distinct hook namespaces while preserving root hook keys', async () => {
    const engine = makeEngine();
    const code = `
      function GrandChild({ parentVal, onParent, childVal, onChild }) {
        const [grandVal, setGrandVal] = useState(13);
        return (
          <Stack>
            <Metric label="Parent" value={parentVal} />
            <Metric label="Child" value={childVal} />
            <Metric label="GrandChild" value={grandVal} />
            <Slider label="ParentSlider" min={0} max={200} value={parentVal} onChange={onParent} />
            <Slider label="ChildSlider" min={0} max={200} value={childVal} onChange={onChild} />
            <Slider label="GrandSlider" min={0} max={200} value={grandVal} onChange={setGrandVal} />
          </Stack>
        );
      }
      function Child({ parentVal, onParent }) {
        const [childVal, setChildVal] = useState(9);
        return (
          <GrandChild
            parentVal={parentVal}
            onParent={onParent}
            childVal={childVal}
            onChild={setChildVal}
          />
        );
      }
      export default function App() {
        const [parentVal, setParentVal] = useState(5);
        return <Child parentVal={parentVal} onParent={setParentVal} />;
      }
    `;

    const mounted = await engine.handleRequest({
      type: 'mount',
      requestId: 'nested-m1',
      instanceId: 'nested-direct',
      code,
      rev: 1,
    });
    expect(mounted.type).toBe('tree_full');
    if (mounted.type !== 'tree_full' || !mounted.tree || mounted.tree.kind !== 'element') return;

    let tree: VNode | null = mounted.tree;
    expect((mounted.tree.children[0] as VElementNode).props.value).toBe(5);
    expect((mounted.tree.children[1] as VElementNode).props.value).toBe(9);
    expect((mounted.tree.children[2] as VElementNode).props.value).toBe(13);
    expect(mounted.stateSnapshot['root#0']).toBe(5);
    expect(Object.keys(mounted.stateSnapshot)).toHaveLength(3);

    const parentHandler = (mounted.tree.children[3] as VElementNode).handlers?.onChange;
    const childHandler = (mounted.tree.children[4] as VElementNode).handlers?.onChange;
    const grandHandler = (mounted.tree.children[5] as VElementNode).handlers?.onChange;
    expect(parentHandler).toBeDefined();
    expect(childHandler).toBeDefined();
    expect(grandHandler).toBeDefined();

    // Update parent independently
    const ev1 = await engine.handleRequest({
      type: 'event',
      requestId: 'nested-e1',
      instanceId: 'nested-direct',
      handlerId: parentHandler!,
      payload: 50,
    });
    expect(ev1.type).toBe('tree_patch');
    if (ev1.type !== 'tree_patch') return;
    tree = applyVdomPatch(tree, ev1.ops);
    expect(tree?.kind).toBe('element');
    if (tree?.kind === 'element') {
      expect((tree.children[0] as VElementNode).props.value).toBe(50);
      expect((tree.children[1] as VElementNode).props.value).toBe(9);
      expect((tree.children[2] as VElementNode).props.value).toBe(13);
    }

    // Update child independently
    const ev2 = await engine.handleRequest({
      type: 'event',
      requestId: 'nested-e2',
      instanceId: 'nested-direct',
      handlerId: childHandler!,
      payload: 90,
    });
    expect(ev2.type).toBe('tree_patch');
    if (ev2.type !== 'tree_patch') return;
    tree = applyVdomPatch(tree, ev2.ops);
    expect(tree?.kind).toBe('element');
    if (tree?.kind === 'element') {
      expect((tree.children[0] as VElementNode).props.value).toBe(50);
      expect((tree.children[1] as VElementNode).props.value).toBe(90);
      expect((tree.children[2] as VElementNode).props.value).toBe(13);
    }

    // Update grandchild independently
    const ev3 = await engine.handleRequest({
      type: 'event',
      requestId: 'nested-e3',
      instanceId: 'nested-direct',
      handlerId: grandHandler!,
      payload: 130,
    });
    expect(ev3.type).toBe('tree_patch');
    if (ev3.type !== 'tree_patch') return;
    tree = applyVdomPatch(tree, ev3.ops);
    expect(tree?.kind).toBe('element');
    if (tree?.kind === 'element') {
      expect((tree.children[0] as VElementNode).props.value).toBe(50);
      expect((tree.children[1] as VElementNode).props.value).toBe(90);
      expect((tree.children[2] as VElementNode).props.value).toBe(130);
    }
    expect(ev3.stateSnapshot['root#0']).toBe(50);
    expect(Object.values(ev3.stateSnapshot).sort((a, b) => Number(a) - Number(b))).toEqual([
      50, 90, 130,
    ]);

    // Recursive directly-nested component must hit MAX_DEPTH cleanly
    const recursiveRes = await engine.handleRequest({
      type: 'mount',
      requestId: 'nested-rec',
      instanceId: 'nested-rec',
      code: `
        export default function Loop() {
          return <Loop />;
        }
      `,
      rev: 1,
    });
    expect(recursiveRes.type).toBe('error');
    if (recursiveRes.type === 'error') {
      expect(recursiveRes.message).toContain('VNode tree depth exceeded');
    }
  });

  it('preserves hook slot identities across rollback when update_code throws during render', async () => {
    const engine = makeEngine();
    const v1 = `
      function sumReducer(state, action) {
        if (action && action.type === "add") return state + action.amount;
        return state;
      }
      export default function CounterSlider() {
        const [val, setVal] = useState(0);
        const [total, send] = useReducer(sumReducer, 10);
        return (
          <Stack>
            <Metric label="Value" value={val} />
            <Metric label="Total" value={total} />
            <Slider
              label="Amount"
              min={0}
              max={20}
              value={val}
              onChange={(next) => {
                setVal((prev) => prev + next);
                send({ type: "add", amount: next });
              }}
            />
          </Stack>
        );
      }
    `;

    const mounted = await engine.handleRequest({
      type: 'mount',
      requestId: 'rb-m1',
      instanceId: 'rollback-slots',
      code: v1,
      rev: 1,
    });
    expect(mounted.type).toBe('tree_full');
    if (mounted.type !== 'tree_full' || !mounted.tree || mounted.tree.kind !== 'element') return;

    let tree: VNode | null = mounted.tree;
    expect((mounted.tree.children[0] as VElementNode).props.value).toBe(0);
    expect((mounted.tree.children[1] as VElementNode).props.value).toBe(10);
    expect(mounted.stateSnapshot).toEqual({ 'root#0': 0, 'root#1': 10 });

    const sliderHandler = (mounted.tree.children[2] as VElementNode).handlers?.onChange;
    expect(sliderHandler).toBeDefined();

    // Update compiles cleanly, mutates/adds hooks, and throws during render
    const brokenRender = `
      function badReducer() {
        throw new Error("should have been rolled back");
      }
      export default function CounterSlider() {
        const [val, setVal] = useState(0);
        const [total] = useReducer(badReducer, 10);
        const [extra] = useState(999);
        setVal(123);
        throw new Error("mid-render failure " + val + total + extra);
      }
    `;
    const failedUpdate = await engine.handleRequest({
      type: 'update_code',
      requestId: 'rb-u1',
      instanceId: 'rollback-slots',
      code: brokenRender,
      rev: 2,
    });
    expect(failedUpdate.type).toBe('error');
    if (failedUpdate.type === 'error') {
      expect(failedUpdate.recoverable).toBe(true);
    }

    // Invoking the retained event handler must still mutate the live rolled-back slots
    const ev = await engine.handleRequest({
      type: 'event',
      requestId: 'rb-e1',
      instanceId: 'rollback-slots',
      handlerId: sliderHandler!,
      payload: 7,
    });
    expect(ev.type).toBe('tree_patch');
    if (ev.type !== 'tree_patch') return;

    tree = applyVdomPatch(tree, ev.ops);
    expect(tree?.kind).toBe('element');
    if (tree?.kind === 'element') {
      expect((tree.children[0] as VElementNode).props.value).toBe(7);
      expect((tree.children[1] as VElementNode).props.value).toBe(17);
    }
    expect(ev.stateSnapshot).toEqual({ 'root#0': 7, 'root#1': 17 });
    expect('root#2' in ev.stateSnapshot).toBe(false);
  });

  it('rolls back active component, handlers, and hook slots when update_code fails host VNode validation', async () => {
    const engine = makeEngine();
    const v1 = `
      export default function EditableInput() {
        const [text, setText] = useState("initial");
        return (
          <Stack>
            <Metric label="Value" value={text} />
            <Input
              label="Query"
              value={text}
              onChange={(next) => setText(String(next) + ":v1")}
            />
          </Stack>
        );
      }
    `;

    const mounted = await engine.handleRequest({
      type: 'mount',
      requestId: 'val-m1',
      instanceId: 'val-rollback',
      code: v1,
      rev: 1,
    });
    expect(mounted.type).toBe('tree_full');
    if (mounted.type !== 'tree_full' || !mounted.tree || mounted.tree.kind !== 'element') return;

    let tree: VNode | null = mounted.tree;
    const onChangeId = (mounted.tree.children[1] as VElementNode).handlers?.onChange;
    expect(onChangeId).toBe('h_0');

    // Compiles and renders inside QuickJS, but exceeds host MAX_TEXT_BYTES (64KB)
    // and registers a DIFFERENT h_0 callback plus mutates hook state.
    const oversizedV2 = `
      export default function OversizedInput() {
        const [text, setText] = useState("initial");
        const [extra] = useState("leak");
        return (
          <Stack>
            <Callout>{"x".repeat(64001) + extra}</Callout>
            <Input
              label="Query"
              value={text}
              onChange={() => setText("rejected-v2")}
            />
          </Stack>
        );
      }
    `;
    const rejected = await engine.handleRequest({
      type: 'update_code',
      requestId: 'val-u1',
      instanceId: 'val-rollback',
      code: oversizedV2,
      rev: 2,
    });
    expect(rejected.type).toBe('error');
    if (rejected.type === 'error') {
      expect(rejected.code).toBe('MAX_TEXT_BYTES_EXCEEDED');
      expect(rejected.recoverable).toBe(true);
    }

    // Invoking h_0 on the still-displayed v1 tree MUST run v1's callback and return a valid tree_patch
    const ev = await engine.handleRequest({
      type: 'event',
      requestId: 'val-e1',
      instanceId: 'val-rollback',
      handlerId: onChangeId!,
      payload: 'hello',
    });
    expect(ev.type).toBe('tree_patch');
    if (ev.type !== 'tree_patch') return;

    tree = applyVdomPatch(tree, ev.ops);
    expect(tree?.kind).toBe('element');
    if (tree?.kind === 'element') {
      expect((tree.children[0] as VElementNode).props.value).toBe('hello:v1');
      expect((tree.children[1] as VElementNode).props.value).toBe('hello:v1');
    }
    expect(ev.stateSnapshot).toEqual({ 'root#0': 'hello:v1' });
    expect('root#1' in ev.stateSnapshot).toBe(false);
  });

  it('preserves keyed child component hook state across reordering, insertion, and filtering', async () => {
    const engine = makeEngine();
    const code = `
      function KeyedItem({ itemKey }) {
        const [text, setText] = useState("init-" + itemKey);
        return (
          <Input label={itemKey} value={text} onChange={setText} />
        );
      }
      export default function ListApp() {
        const [order, setOrder] = useState(["a", "b"]);
        return (
          <Stack>
            <Input
              label="OrderControl"
              value={order.join(",")}
              onChange={(csv) => setOrder(String(csv).split(",").filter(Boolean))}
            />
            {order.map((itemKey) => (
              <KeyedItem key={itemKey} itemKey={itemKey} />
            ))}
          </Stack>
        );
      }
    `;

    const mounted = await engine.handleRequest({
      type: 'mount',
      requestId: 'key-m1',
      instanceId: 'keyed-reorder',
      code,
      rev: 1,
    });
    expect(mounted.type).toBe('tree_full');
    if (mounted.type !== 'tree_full' || !mounted.tree || mounted.tree.kind !== 'element') return;

    const unwrapKeyedComp = (node: VNode, expectedKey: string): VElementNode => {
      expect(node.kind).toBe('fragment');
      if (node.kind !== 'fragment') {
        throw new Error(`Expected keyed fragment wrapper, got ${node.kind}`);
      }
      expect(node.key).toBe(expectedKey);
      expect(node.children).toHaveLength(1);
      expect(node.children[0].kind).toBe('element');
      return node.children[0] as VElementNode;
    };

    let tree: VNode | null = mounted.tree;
    const orderHandler = (mounted.tree.children[0] as VElementNode).handlers?.onChange;
    const itemA = unwrapKeyedComp(mounted.tree.children[1], 'a');
    const itemB = unwrapKeyedComp(mounted.tree.children[2], 'b');
    expect(itemA.props.label).toBe('a');
    expect(itemA.props.value).toBe('init-a');
    expect(itemB.props.label).toBe('b');
    expect(itemB.props.value).toBe('init-b');

    // Edit item "a"
    const editA = await engine.handleRequest({
      type: 'event',
      requestId: 'key-e1',
      instanceId: 'keyed-reorder',
      handlerId: itemA.handlers!.onChange!,
      payload: 'edited-a',
    });
    expect(editA.type).toBe('tree_patch');
    if (editA.type !== 'tree_patch') return;
    tree = applyVdomPatch(tree, editA.ops);
    expect(tree?.kind).toBe('element');
    if (tree?.kind !== 'element') return;
    expect(unwrapKeyedComp(tree.children[1], 'a').props.value).toBe('edited-a');

    // Reorder ["a", "b"] -> ["b", "a"]
    const reorder = await engine.handleRequest({
      type: 'event',
      requestId: 'key-e2',
      instanceId: 'keyed-reorder',
      handlerId: orderHandler!,
      payload: 'b,a',
    });
    expect(reorder.type).toBe('tree_patch');
    if (reorder.type !== 'tree_patch') return;
    tree = applyVdomPatch(tree, reorder.ops);
    expect(tree?.kind).toBe('element');
    if (tree?.kind !== 'element') return;
    expect(unwrapKeyedComp(tree.children[1], 'b').props.label).toBe('b');
    expect(unwrapKeyedComp(tree.children[1], 'b').props.value).toBe('init-b');
    expect(unwrapKeyedComp(tree.children[2], 'a').props.label).toBe('a');
    expect(unwrapKeyedComp(tree.children[2], 'a').props.value).toBe('edited-a');

    // Insert "c" at front -> ["c", "b", "a"]
    const insert = await engine.handleRequest({
      type: 'event',
      requestId: 'key-e3',
      instanceId: 'keyed-reorder',
      handlerId: (tree.children[0] as VElementNode).handlers!.onChange!,
      payload: 'c,b,a',
    });
    expect(insert.type).toBe('tree_patch');
    if (insert.type !== 'tree_patch') return;
    tree = applyVdomPatch(tree, insert.ops);
    expect(tree?.kind).toBe('element');
    if (tree?.kind !== 'element') return;
    expect(unwrapKeyedComp(tree.children[1], 'c').props.value).toBe('init-c');
    expect(unwrapKeyedComp(tree.children[2], 'b').props.value).toBe('init-b');
    expect(unwrapKeyedComp(tree.children[3], 'a').props.value).toBe('edited-a');

    // Filter down to ["a"]
    const filter = await engine.handleRequest({
      type: 'event',
      requestId: 'key-e4',
      instanceId: 'keyed-reorder',
      handlerId: (tree.children[0] as VElementNode).handlers!.onChange!,
      payload: 'a',
    });
    expect(filter.type).toBe('tree_patch');
    if (filter.type !== 'tree_patch') return;
    tree = applyVdomPatch(tree, filter.ops);
    expect(tree?.kind).toBe('element');
    if (tree?.kind !== 'element') return;
    expect(tree.children).toHaveLength(2);
    expect(unwrapKeyedComp(tree.children[1], 'a').props.label).toBe('a');
    expect(unwrapKeyedComp(tree.children[1], 'a').props.value).toBe('edited-a');
  });

  it('registers ActionBar per-button onClick callbacks under protocol-valid handler names and executes them', async () => {
    const engine = makeEngine();
    const code = `
      export default function ActionCounter() {
        const [count, setCount] = useState(5);
        return (
          <Stack>
            <Metric label="Count" value={count} />
            <ActionBar
              buttons={[
                { label: "Reset", kind: "event", onClick: () => setCount(0) },
                { label: "Bump", onClick: () => setCount((c) => c + 1) },
              ]}
            />
          </Stack>
        );
      }
    `;

    const mounted = await engine.handleRequest({
      type: 'mount',
      requestId: 'ab-m1',
      instanceId: 'action-bar-cb',
      code,
      rev: 1,
    });
    expect(mounted.type).toBe('tree_full');
    if (mounted.type !== 'tree_full' || !mounted.tree || mounted.tree.kind !== 'element') return;

    let tree: VNode | null = mounted.tree;
    const actionBar = mounted.tree.children[1] as VElementNode;
    expect(actionBar.tag).toBe('ActionBar');
    expect(actionBar.handlers?.onAction0).toMatch(/^h_[0-9]+$/);
    expect(actionBar.handlers?.onAction1).toMatch(/^h_[0-9]+$/);

    // Invoke Bump (button 1, no explicit kind)
    const bump = await engine.handleRequest({
      type: 'event',
      requestId: 'ab-e1',
      instanceId: 'action-bar-cb',
      handlerId: actionBar.handlers!.onAction1,
      payload: { index: 1, label: 'Bump' },
    });
    expect(bump.type).toBe('tree_patch');
    if (bump.type !== 'tree_patch') return;
    tree = applyVdomPatch(tree, bump.ops);
    expect(tree?.kind).toBe('element');
    if (tree?.kind !== 'element') return;
    expect((tree.children[0] as VElementNode).props.value).toBe(6);

    // Invoke Reset (button 0, kind: 'event')
    const reset = await engine.handleRequest({
      type: 'event',
      requestId: 'ab-e2',
      instanceId: 'action-bar-cb',
      handlerId: (tree.children[1] as VElementNode).handlers!.onAction0,
      payload: { index: 0, label: 'Reset' },
    });
    expect(reset.type).toBe('tree_patch');
    if (reset.type !== 'tree_patch') return;
    tree = applyVdomPatch(tree, reset.ops);
    expect(tree?.kind).toBe('element');
    if (tree?.kind !== 'element') return;
    expect((tree.children[0] as VElementNode).props.value).toBe(0);
  });

  it('preserves Slider A handler identity when conditional Toggle hides before a queued Slider A event', async () => {
    const engine = makeEngine();
    const code = `
      export default function ConditionalControls() {
        const [showToggle, setShowToggle] = useState(true);
        const [a, setA] = useState(10);
        const [b, setB] = useState(20);
        return (
          <Stack>
            {showToggle ? (
              <Toggle label="Show" checked={showToggle} onChange={setShowToggle} />
            ) : null}
            <Slider label="Slider A" min={0} max={100} value={a} onChange={setA} />
            <Slider label="Slider B" min={0} max={100} value={b} onChange={setB} />
          </Stack>
        );
      }
    `;

    const mounted = await engine.handleRequest({
      type: 'mount',
      requestId: 'cond-m1',
      instanceId: 'cond-controls',
      code,
      rev: 1,
    });
    expect(mounted.type).toBe('tree_full');
    if (mounted.type !== 'tree_full' || !mounted.tree || mounted.tree.kind !== 'element') return;

    let tree: VNode | null = mounted.tree;
    const toggleId = (mounted.tree.children[0] as VElementNode).handlers?.onChange;
    const sliderAId = (mounted.tree.children[1] as VElementNode).handlers?.onChange;
    const sliderBId = (mounted.tree.children[2] as VElementNode).handlers?.onChange;
    expect(toggleId).toBe('h_0');
    expect(sliderAId).toBe('h_1');
    expect(sliderBId).toBe('h_2');

    // First queued event hides the Toggle
    const hideToggle = await engine.handleRequest({
      type: 'event',
      requestId: 'cond-e1',
      instanceId: 'cond-controls',
      handlerId: toggleId!,
      payload: false,
    });
    expect(hideToggle.type).toBe('tree_patch');
    if (hideToggle.type !== 'tree_patch') return;
    tree = applyVdomPatch(tree, hideToggle.ops);
    expect(tree?.kind).toBe('element');
    if (tree?.kind !== 'element') return;
    expect((tree.children[0] as VElementNode).handlers?.onChange).toBe('h_1');
    expect((tree.children[1] as VElementNode).handlers?.onChange).toBe('h_2');

    // Second queued event (emitted from rev 1 for Slider A) MUST still update Slider A and leave Slider B untouched
    const moveA = await engine.handleRequest({
      type: 'event',
      requestId: 'cond-e2',
      instanceId: 'cond-controls',
      handlerId: sliderAId!,
      payload: 75,
    });
    expect(moveA.type).toBe('tree_patch');
    if (moveA.type !== 'tree_patch') return;
    tree = applyVdomPatch(tree, moveA.ops);
    expect(tree?.kind).toBe('element');
    if (tree?.kind !== 'element') return;
    expect((tree.children[0] as VElementNode).props.value).toBe(75);
    expect((tree.children[1] as VElementNode).props.value).toBe(20);
  });

  it('retires handler IDs when a dynamic unkeyed array shrinks so queued events become safe no-ops', async () => {
    const engine = makeEngine();
    const code = `
      export default function DynamicArrayControls() {
        const [showToggle, setShowToggle] = useState(true);
        const [a, setA] = useState(10);
        const [b, setB] = useState(20);
        const items = [];
        if (showToggle) {
          items.push(<Toggle label="Show" checked={showToggle} onChange={setShowToggle} />);
        }
        items.push(<Slider label="Slider A" min={0} max={100} value={a} onChange={setA} />);
        items.push(<Slider label="Slider B" min={0} max={100} value={b} onChange={setB} />);
        return <Stack>{items}</Stack>;
      }
    `;

    const mounted = await engine.handleRequest({
      type: 'mount',
      requestId: 'arr-m1',
      instanceId: 'dynamic-arr',
      code,
      rev: 1,
    });
    expect(mounted.type).toBe('tree_full');
    if (mounted.type !== 'tree_full' || !mounted.tree || mounted.tree.kind !== 'element') return;

    let tree: VNode | null = mounted.tree;
    const toggleId = (mounted.tree.children[0] as VElementNode).handlers?.onChange;
    const sliderAId = (mounted.tree.children[1] as VElementNode).handlers?.onChange;
    expect(toggleId).toBe('h_0');
    expect(sliderAId).toBe('h_1');

    // First event shrinks the unkeyed array from [Toggle, Slider A, Slider B] -> [Slider A, Slider B]
    const hideToggle = await engine.handleRequest({
      type: 'event',
      requestId: 'arr-e1',
      instanceId: 'dynamic-arr',
      handlerId: toggleId!,
      payload: false,
    });
    expect(hideToggle.type).toBe('tree_patch');
    if (hideToggle.type !== 'tree_patch') return;
    tree = applyVdomPatch(tree, hideToggle.ops);
    expect(tree?.kind).toBe('element');
    if (tree?.kind !== 'element') return;
    const nextRev = hideToggle.rev;

    // Queued event for old Slider A ID (h_1) MUST be a non-faulting no-op and MUST NOT update Slider B
    const staleA = await engine.handleRequest({
      type: 'event',
      requestId: 'arr-e2',
      instanceId: 'dynamic-arr',
      handlerId: sliderAId!,
      payload: 88,
      inputSeq: 4,
      controlId: 'slider-a',
    });
    expect(staleA.type).toBe('tree_patch');
    if (staleA.type !== 'tree_patch') return;
    expect(staleA.ops).toEqual([]);
    expect(staleA.intents).toEqual([]);
    expect(staleA.baseRev).toBe(nextRev);
    expect(staleA.rev).toBe(nextRev);
    expect(staleA.inputSeq).toBe(4);
    expect(staleA.controlId).toBe('slider-a');
    expect(staleA.stateSnapshot['root#1']).toBe(10);
    expect(staleA.stateSnapshot['root#2']).toBe(20);
  });

  it('allocates fresh handler IDs on streaming update_code and ignores stale in-flight events', async () => {
    const engine = makeEngine();
    const v1 = `
      export default function Widget() {
        const [val, setVal] = useState(5);
        return <Slider label="V1" min={0} max={100} value={val} onChange={setVal} />;
      }
    `;
    const v2 = `
      export default function Widget() {
        const [val, setVal] = useState(5);
        return (
          <Slider
            label="V2"
            min={0}
            max={100}
            value={val}
            onChange={(next) => {
              setVal(Number(next) + 100);
              dispatch({ kind: "send_action", payload: { action: "v2-triggered" } });
            }}
          />
        );
      }
    `;

    const mounted = await engine.handleRequest({
      type: 'mount',
      requestId: 'upd-m1',
      instanceId: 'stream-handler-id',
      code: v1,
      rev: 1,
    });
    expect(mounted.type).toBe('tree_full');
    if (mounted.type !== 'tree_full' || !mounted.tree || mounted.tree.kind !== 'element') return;
    const oldHandlerId = mounted.tree.handlers?.onChange;
    expect(oldHandlerId).toBe('h_0');

    const updated = await engine.handleRequest({
      type: 'update_code',
      requestId: 'upd-u1',
      instanceId: 'stream-handler-id',
      code: v2,
      rev: 2,
    });
    expect(updated.type).toBe('tree_patch');
    if (updated.type !== 'tree_patch') return;
    const v2Tree = applyVdomPatch(mounted.tree, updated.ops);
    expect(v2Tree?.kind).toBe('element');
    if (v2Tree?.kind !== 'element') return;

    const newHandlerId = v2Tree.handlers?.onChange;
    expect(newHandlerId).toBeDefined();
    expect(newHandlerId).not.toBe(oldHandlerId);

    // In-flight event carrying oldHandlerId MUST be a safe no-op (no v2 callback, no intent)
    const staleEv = await engine.handleRequest({
      type: 'event',
      requestId: 'upd-e1',
      instanceId: 'stream-handler-id',
      handlerId: oldHandlerId!,
      payload: 42,
    });
    expect(staleEv.type).toBe('tree_patch');
    if (staleEv.type !== 'tree_patch') return;
    expect(staleEv.ops).toEqual([]);
    expect(staleEv.intents).toEqual([]);
    expect(staleEv.baseRev).toBe(2);
    expect(staleEv.rev).toBe(2);
    expect(staleEv.stateSnapshot['root#0']).toBe(5);

    // Dispatching the new handler ID works normally
    const freshEv = await engine.handleRequest({
      type: 'event',
      requestId: 'upd-e2',
      instanceId: 'stream-handler-id',
      handlerId: newHandlerId!,
      payload: 7,
    });
    expect(freshEv.type).toBe('tree_patch');
    if (freshEv.type !== 'tree_patch') return;
    expect(freshEv.stateSnapshot['root#0']).toBe(107);
    expect(freshEv.intents).toEqual([
      { kind: 'send_action', payload: { action: 'v2-triggered' } },
    ]);
  });

  it('applies rapid consecutive events on the same slider using its initial handler ID', async () => {
    const engine = makeEngine();
    const code = `
      export default function RapidSlider() {
        const [val, setVal] = useState(0);
        return <Slider label="Rapid" min={0} max={100} value={val} onChange={setVal} />;
      }
    `;

    const mounted = await engine.handleRequest({
      type: 'mount',
      requestId: 'rapid-m1',
      instanceId: 'rapid-slider',
      code,
      rev: 1,
    });
    expect(mounted.type).toBe('tree_full');
    if (mounted.type !== 'tree_full' || !mounted.tree || mounted.tree.kind !== 'element') return;
    const sliderId = mounted.tree.handlers?.onChange;
    expect(sliderId).toBe('h_0');

    const e1 = await engine.handleRequest({
      type: 'event',
      requestId: 'rapid-e1',
      instanceId: 'rapid-slider',
      handlerId: sliderId!,
      payload: 15,
    });
    const e2 = await engine.handleRequest({
      type: 'event',
      requestId: 'rapid-e2',
      instanceId: 'rapid-slider',
      handlerId: sliderId!,
      payload: 35,
    });
    expect(e1.type).toBe('tree_patch');
    expect(e2.type).toBe('tree_patch');
    if (e1.type !== 'tree_patch' || e2.type !== 'tree_patch') return;
    expect(e1.stateSnapshot['root#0']).toBe(15);
    expect(e2.stateSnapshot['root#0']).toBe(35);
  });

  it('still returns RUNTIME_ERROR for truly unknown never-allocated handler IDs', async () => {
    const engine = makeEngine();
    const code = `
      export default function Simple() {
        const [val, setVal] = useState(0);
        return <Slider label="S" min={0} max={10} value={val} onChange={setVal} />;
      }
    `;

    const mounted = await engine.handleRequest({
      type: 'mount',
      requestId: 'unk-m1',
      instanceId: 'unknown-handler',
      code,
      rev: 1,
    });
    expect(mounted.type).toBe('tree_full');

    const res = await engine.handleRequest({
      type: 'event',
      requestId: 'unk-e1',
      instanceId: 'unknown-handler',
      handlerId: 'h_999',
      payload: 1,
    });
    expect(res.type).toBe('error');
    if (res.type === 'error') {
      expect(res.code).toBe('RUNTIME_ERROR');
      expect(res.message).toContain('Unknown event handler');
    }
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

  it('pre-compiles WASM module once on host and sends init_wasm to workers (and respawns) with zero Worker fetch() calls', async () => {
    const wasmModule = await compileReleaseSyncWasmModule();
    const initMessagesBySlot: number[] = [];
    const loadWasmSpy = vi.fn(async () => wasmModule);
    const fetchSpy = vi.spyOn(globalThis, 'fetch').mockImplementation(() => {
      throw new Error('CSP_BLOCKED');
    });
    const compileSpy = vi.spyOn(WebAssembly, 'compile');

    try {
      const factory: WorkerFactory = (slotIndex) => {
        const inner = createRealQuickJsTestWorker({
          shouldHang: (req) => req.instanceId === 'hang-w' && req.type === 'event',
        });
        return {
          get onmessage() {
            return inner.onmessage;
          },
          set onmessage(fn) {
            inner.onmessage = fn;
          },
          get onerror() {
            return inner.onerror;
          },
          set onerror(fn) {
            inner.onerror = fn;
          },
          postMessage(req: WorkerRequest) {
            if (req.type === 'init_wasm') {
              initMessagesBySlot.push(slotIndex);
            }
            inner.postMessage(req);
          },
          terminate() {
            inner.terminate();
          },
        };
      };

      const pool = new QuickJsWorkerPool({
        poolSize: 2,
        watchdogMs: 80,
        workerFactory: factory,
        loadWasmModule: loadWasmSpy,
      });
      pools.push(pool);

      const code = `
        export default function Counter() {
          const [n, setN] = useState(5);
          return <Slider value={n} onChange={(v) => setN(v)} />;
        }
      `;

      const m0 = await pool.mount('w0', code, { rev: 1 });
      expect(m0.type).toBe('tree_full');
      const m1 = await pool.mount('w1', code, { rev: 1 });
      expect(m1.type).toBe('tree_full');
      const mHang = await pool.mount('hang-w', code, { rev: 1 });
      expect(mHang.type).toBe('tree_full');

      // Trigger watchdog on slot 0 -> slot 0 respawns and MUST receive init_wasm again
      const hangRes = await pool.dispatchEvent('hang-w', 'h_0', 1);
      expect(hangRes.type).toBe('error');

      // Dispatch on surviving healthy widget w0 (triggers/awaits respawn + init_wasm + remount)
      const after = await pool.dispatchEvent('w0', 'h_0', 10);
      expect(after.type).toBe('tree_patch');

      // Host WASM binary loader was called ONCE (cached across both slots and respawn)
      expect(loadWasmSpy).toHaveBeenCalledTimes(1);
      // init_wasm was sent to slot 0, slot 1, and respawned slot 0
      expect(initMessagesBySlot).toEqual([0, 1, 0]);
      // Zero fetch() or Worker WebAssembly.compile() calls occurred inside any Worker
      expect(fetchSpy).not.toHaveBeenCalled();
      expect(compileSpy).not.toHaveBeenCalled();
    } finally {
      compileSpy.mockRestore();
      fetchSpy.mockRestore();
    }
  });

  it('compiles and mounts the exact PHASE2_UI_PROMPT component-body example and handles scalar Slider onChange={setRate}', async () => {
    const pool = new QuickJsWorkerPool({
      poolSize: 1,
      workerFactory: () => createRealQuickJsTestWorker(),
      loadWasmModule: compileReleaseSyncWasmModule,
    });
    pools.push(pool);

    const promptExample = `
const [rate, setRate] = useState(5);
return (
  <Stack gap="md">
    <Slider label="Rate" min={0} max={20} value={rate} onChange={setRate} />
    <Metric label="Projected" value={\`\${rate * 10}%\`} />
  </Stack>
);
`;

    const mounted = await pool.mount('prompt-example', promptExample, { rev: 1 });
    expect(mounted.type).toBe('tree_full');
    if (mounted.type !== 'tree_full' || !mounted.tree || mounted.tree.kind !== 'element') return;

    const slider = mounted.tree.children[0] as VElementNode;
    const metric = mounted.tree.children[1] as VElementNode;
    expect(slider.tag).toBe('Slider');
    expect(slider.props.value).toBe(5);
    expect(metric.tag).toBe('Metric');
    expect(metric.props.value).toBe('50%');

    const onChangeId = slider.handlers?.onChange;
    expect(onChangeId).toBeDefined();

    // Dispatch scalar value 7 with separate controlId + inputSeq metadata on the worker envelope
    const ev = await pool.dispatchEvent('prompt-example', onChangeId!, 7, {
      controlId: 'rate-slider',
      inputSeq: 2,
    });
    expect(ev.type).toBe('tree_patch');
    if (ev.type !== 'tree_patch') return;
    expect(ev.inputSeq).toBe(2);
    expect(ev.controlId).toBe('rate-slider');

    const patched = applyVdomPatch(mounted.tree, ev.ops);
    expect(patched?.kind).toBe('element');
    if (patched?.kind === 'element') {
      expect((patched.children[0] as VElementNode).props.value).toBe(7);
      expect((patched.children[1] as VElementNode).props.value).toBe('70%');
    }
  });

  it('keeps hook rendering enabled while materializing locally declared stateful child components', async () => {
    const engine = new QuickJsSandboxEngine();
    try {
      const code = `
        function counterReducer(state, action) {
          if (action === "inc") return state + 1;
          return state;
        }
        function Child() {
          const [count, setCount] = useState(3);
          const [clicks, bump] = useReducer(counterReducer, 0);
          const doubled = useMemo(() => count * 2, [count]);
          return (
            <Stack>
              <Metric label="ChildCount" value={count} />
              <Metric label="ChildDoubled" value={doubled} />
              <Metric label="ChildClicks" value={clicks} />
              <Slider
                label="ChildSlider"
                min={0}
                max={20}
                value={count}
                onChange={(next) => {
                  setCount(next);
                  bump("inc");
                }}
              />
            </Stack>
          );
        }
        export default function App() {
          return (
            <Stack>
              <Child />
            </Stack>
          );
        }
      `;

      const mounted = await engine.handleRequest({
        type: 'mount',
        requestId: 'child-m1',
        instanceId: 'child-hooks',
        code,
        rev: 1,
      });
      expect(mounted.type).toBe('tree_full');
      if (mounted.type !== 'tree_full' || !mounted.tree || mounted.tree.kind !== 'element') return;

      const innerStack = mounted.tree.children[0] as VElementNode;
      expect((innerStack.children[0] as VElementNode).props.value).toBe(3);
      expect((innerStack.children[1] as VElementNode).props.value).toBe(6);
      expect((innerStack.children[2] as VElementNode).props.value).toBe(0);
      const sliderHandler = (innerStack.children[3] as VElementNode).handlers?.onChange;
      expect(sliderHandler).toBeDefined();

      const ev = await engine.handleRequest({
        type: 'event',
        requestId: 'child-e1',
        instanceId: 'child-hooks',
        handlerId: sliderHandler!,
        payload: 9,
      });
      expect(ev.type).toBe('tree_patch');
      if (ev.type !== 'tree_patch') return;

      const patched = applyVdomPatch(mounted.tree, ev.ops);
      expect(patched?.kind).toBe('element');
      if (patched?.kind === 'element') {
        const nextInner = patched.children[0] as VElementNode;
        expect((nextInner.children[0] as VElementNode).props.value).toBe(9);
        expect((nextInner.children[1] as VElementNode).props.value).toBe(18);
        expect((nextInner.children[2] as VElementNode).props.value).toBe(1);
      }
    } finally {
      engine.dispose();
    }
  });

  it('excludes queued RPC wait time from the per-request execution watchdog on a serial worker slot', async () => {
    const terminatedSlots: number[] = [];
    const faultedEvents: Array<{ id: string; code: string }> = [];

    const factory: WorkerFactory = (slotIndex) => {
      const engine = new QuickJsSandboxEngine();
      let terminated = false;
      let queue: Promise<void> = Promise.resolve();
      const worker: WorkerLike = {
        onmessage: null,
        onerror: null,
        postMessage(req: WorkerRequest) {
          if (terminated) return;
          queue = queue.then(async () => {
            if (terminated) return;
            if (req.type === 'event') {
              await new Promise((r) => setTimeout(r, 55));
            }
            if (terminated) return;
            const res = await engine.handleRequest(req);
            if (!terminated) worker.onmessage?.({ data: res });
          });
        },
        terminate() {
          terminated = true;
          terminatedSlots.push(slotIndex);
          engine.dispose();
        },
      };
      return worker;
    };

    const pool = new QuickJsWorkerPool({
      poolSize: 1,
      watchdogMs: 90,
      workerFactory: factory,
      onInstanceFaulted: (id, code) => faultedEvents.push({ id, code }),
    });
    pools.push(pool);

    const code = `
      export default function Counter() {
        const [n, setN] = useState(0);
        return <Slider value={n} onChange={setN} />;
      }
    `;
    expect((await pool.mount('w1', code, { rev: 1 })).type).toBe('tree_full');
    expect((await pool.mount('w2', code, { rev: 1 })).type).toBe('tree_full');

    // Two concurrent 55ms requests on the same serial worker slot with a 90ms watchdog:
    // total wall time is ~110ms > 90ms, so each request MUST only be charged its own execution time.
    const [r1, r2] = await Promise.all([
      pool.dispatchEvent('w1', 'h_0', 11),
      pool.dispatchEvent('w2', 'h_0', 22),
    ]);

    expect(r1.type).toBe('tree_patch');
    expect(r2.type).toBe('tree_patch');
    expect(terminatedSlots).toEqual([]);
    expect(faultedEvents).toEqual([]);
    expect(pool.isFaulted('w1')).toBe(false);
    expect(pool.isFaulted('w2')).toBe(false);
    expect(pool.getStateSnapshot('w1')?.['root#0']).toBe(11);
    expect(pool.getStateSnapshot('w2')?.['root#0']).toBe(22);
  });

  it('still trips watchdog on a single hung request, recovers queued healthy sibling work, and resolves queued RPCs on dispose', async () => {
    const terminatedSlots: number[] = [];
    const faultedEvents: Array<{ id: string; code: string }> = [];

    const factory: WorkerFactory = (slotIndex) =>
      createRealQuickJsTestWorker({
        shouldHang: (req) => req.instanceId === 'slow-widget' && req.type === 'event',
        onTerminate: () => {
          terminatedSlots.push(slotIndex);
        },
      });

    const pool = new QuickJsWorkerPool({
      poolSize: 1,
      watchdogMs: 70,
      workerFactory: factory,
      onInstanceFaulted: (id, code) => faultedEvents.push({ id, code }),
    });
    pools.push(pool);

    const code = `
      export default function Counter() {
        const [n, setN] = useState(1);
        return <Slider value={n} onChange={setN} />;
      }
    `;
    expect((await pool.mount('slow-widget', code, { rev: 1 })).type).toBe('tree_full');
    expect((await pool.mount('healthy-queued', code, { rev: 1 })).type).toBe('tree_full');

    // Dispatch hung event on slow-widget AND queue healthy sibling work behind it:
    // - pre-recovery event (`h_0`) resolves as a safe empty tree_patch no-op
    // - non-event RPC (`hydrate`) still replays cleanly after recovery
    const [slowRes, healthyStaleEventRes, healthyHydrateRes] = await Promise.all([
      pool.dispatchEvent('slow-widget', 'h_0', 99),
      pool.dispatchEvent('healthy-queued', 'h_0', 42),
      pool.hydrate('healthy-queued', { nodeId: 'n1', status: 'ready', data: { ok: true } }),
    ]);

    expect(slowRes.type).toBe('error');
    if (slowRes.type === 'error') {
      expect(slowRes.code).toBe('WATCHDOG_TIMEOUT');
    }
    expect(healthyStaleEventRes.type).toBe('tree_patch');
    if (healthyStaleEventRes.type === 'tree_patch') {
      expect(healthyStaleEventRes.ops).toEqual([]);
    }
    expect(healthyHydrateRes.type).toBe('tree_patch');
    expect(terminatedSlots).toEqual([0]);
    expect(faultedEvents).toEqual([{ id: 'slow-widget', code: 'WATCHDOG_TIMEOUT' }]);
    expect(pool.isFaulted('slow-widget')).toBe(true);
    expect(pool.isFaulted('healthy-queued')).toBe(false);
    expect(pool.getStateSnapshot('healthy-queued')?.['root#0']).toBe(1);

    // Fresh post-recovery handler ID (`h_g1_0`) updates healthy-queued to 42
    const postRecoveryFresh = await pool.dispatchEvent('healthy-queued', 'h_g1_0', 42);
    expect(postRecoveryFresh.type).toBe('tree_patch');
    expect(pool.getStateSnapshot('healthy-queued')?.['root#0']).toBe(42);

    // dispose() must immediately resolve queued (not-yet-sent) RPCs with POOL_DISPOSED
    const holdPool = new QuickJsWorkerPool({
      poolSize: 1,
      watchdogMs: 5_000,
      workerFactory: () =>
        createRealQuickJsTestWorker({
          shouldHang: (req) => req.type === 'event',
        }),
    });
    pools.push(holdPool);
    expect((await holdPool.mount('w-dispose', code, { rev: 1 })).type).toBe('tree_full');
    const inFlight = holdPool.dispatchEvent('w-dispose', 'h_0', 1);
    const queued = holdPool.dispatchEvent('w-dispose', 'h_0', 2);
    holdPool.dispose();

    const [rInFlight, rQueued] = await Promise.all([inFlight, queued]);
    expect(rInFlight.type).toBe('error');
    expect(rQueued.type).toBe('error');
    if (rInFlight.type === 'error') expect(rInFlight.code).toBe('POOL_DISPOSED');
    if (rQueued.type === 'error') expect(rQueued.code).toBe('POOL_DISPOSED');
  });

  it('cancels a pending mount that unmounted while host WASM initialization was still in flight', async () => {
    const wasmModule = await compileReleaseSyncWasmModule();
    let resolveWasm!: (mod: WebAssembly.Module) => void;
    const deferredWasm = new Promise<WebAssembly.Module>((resolve) => {
      resolveWasm = resolve;
    });

    const receivedTypes: Array<{ type: WorkerRequest['type']; instanceId: string }> = [];
    const engines: QuickJsSandboxEngine[] = [];
    const factory: WorkerFactory = () => {
      const engine = new QuickJsSandboxEngine({
        mountCpuMs: 2_000,
        eventCpuMs: 2_000,
        updateCpuMs: 2_000,
      });
      engines.push(engine);
      let terminated = false;
      let queue = Promise.resolve();
      const worker: WorkerLike = {
        onmessage: null,
        onerror: null,
        postMessage(req) {
          if (terminated) return;
          receivedTypes.push({ type: req.type, instanceId: req.instanceId });
          queue = queue.then(async () => {
            if (terminated) return;
            const res = await engine.handleRequest(req);
            if (!terminated) worker.onmessage?.({ data: res });
          });
        },
        terminate() {
          terminated = true;
          engine.dispose();
        },
      };
      return worker;
    };

    const pool = new QuickJsWorkerPool({
      poolSize: 1,
      watchdogMs: 5_000,
      loadWasmModule: () => deferredWasm,
      workerFactory: factory,
    });
    pools.push(pool);

    const code = `
      export default function Widget() {
        return <Metric label="OK" value="1" />;
      }
    `;

    const mountPromise = pool.mount('w1', code, { rev: 1 });
    const unmountRes = await pool.unmount('w1');
    expect(unmountRes.type).toBe('tree_full');

    // Now finish host WASM load -> the cancelled mount MUST NOT post 'mount' to the worker
    resolveWasm(wasmModule);
    const mountRes = await mountPromise;

    expect(mountRes.type).toBe('error');
    if (mountRes.type === 'error') {
      expect(mountRes.code).toBe('INSTANCE_NOT_FOUND');
    }
    expect(receivedTypes.filter((m) => m.type === 'mount' && m.instanceId === 'w1')).toEqual([]);
    for (const eng of engines) {
      expect(eng.hasInstance('w1')).toBe(false);
    }
  });

  it('cancels stale mount and cleanly completes re-mount of the same instanceId during pending WASM init', async () => {
    const wasmModule = await compileReleaseSyncWasmModule();
    let resolveWasm!: (mod: WebAssembly.Module) => void;
    const deferredWasm = new Promise<WebAssembly.Module>((resolve) => {
      resolveWasm = resolve;
    });

    const receivedMounts: Array<{ instanceId: string; code: string }> = [];
    const engines: QuickJsSandboxEngine[] = [];
    const factory: WorkerFactory = () => {
      const engine = new QuickJsSandboxEngine({
        mountCpuMs: 2_000,
        eventCpuMs: 2_000,
        updateCpuMs: 2_000,
      });
      engines.push(engine);
      let terminated = false;
      let queue = Promise.resolve();
      const worker: WorkerLike = {
        onmessage: null,
        onerror: null,
        postMessage(req) {
          if (terminated) return;
          if (req.type === 'mount') {
            receivedMounts.push({ instanceId: req.instanceId, code: req.code });
          }
          queue = queue.then(async () => {
            if (terminated) return;
            const res = await engine.handleRequest(req);
            if (!terminated) worker.onmessage?.({ data: res });
          });
        },
        terminate() {
          terminated = true;
          engine.dispose();
        },
      };
      return worker;
    };

    const pool = new QuickJsWorkerPool({
      poolSize: 1,
      watchdogMs: 5_000,
      loadWasmModule: () => deferredWasm,
      workerFactory: factory,
    });
    pools.push(pool);

    const codeV1 = `
      export default function V1() {
        return <Metric label="Version" value="v1" />;
      }
    `;
    const codeV2 = `
      export default function V2() {
        return <Metric label="Version" value="v2" />;
      }
    `;

    const firstMountPromise = pool.mount('w1', codeV1, { rev: 1 });
    const unmountRes = await pool.unmount('w1');
    expect(unmountRes.type).toBe('tree_full');
    const secondMountPromise = pool.mount('w1', codeV2, { rev: 2 });

    resolveWasm(wasmModule);
    const [firstRes, secondRes] = await Promise.all([firstMountPromise, secondMountPromise]);

    expect(firstRes.type).toBe('error');
    if (firstRes.type === 'error') {
      expect(firstRes.code).toBe('INSTANCE_NOT_FOUND');
    }
    expect(secondRes.type).toBe('tree_full');
    if (secondRes.type === 'tree_full' && secondRes.tree?.kind === 'element') {
      expect(secondRes.tree.props.value).toBe('v2');
    }
    expect(receivedMounts).toHaveLength(1);
    expect(receivedMounts[0].code).toContain('v2');
    expect(engines[0].hasInstance('w1')).toBe(true);
  });

  it('preserves on-prefixed string fields in widget state snapshots across sibling-fault worker recovery', async () => {
    const remountedEvents: Array<{ id: string; response: WorkerResponse }> = [];
    const factory: WorkerFactory = () =>
      createRealQuickJsTestWorker({
        shouldHang: (req) => req.instanceId === 'bad-sibling' && req.type === 'event',
      });

    const pool = new QuickJsWorkerPool({
      poolSize: 1,
      watchdogMs: 70,
      workerFactory: factory,
      onInstanceRemounted: (id, response) => remountedEvents.push({ id, response }),
    });
    pools.push(pool);

    const healthyCode = `
      export default function UserCard() {
        const [profile, setProfile] = useState({ name: 'alice', online: 'no', onboarding: 'pending' });
        return (
          <Stack>
            <Metric label="Name" value={profile.name} />
            <Metric label="Online" value={profile.online ?? 'missing'} />
            <Metric label="Onboarding" value={profile.onboarding ?? 'missing'} />
            <Slider
              value={1}
              onChange={() => setProfile({ name: 'alice', online: 'yes', onboarding: 'step1' })}
            />
          </Stack>
        );
      }
    `;
    const badCode = `
      export default function BadSibling() {
        const [n, setN] = useState(0);
        return <Slider value={n} onChange={setN} />;
      }
    `;

    expect((await pool.mount('healthy-profile', healthyCode, { rev: 1 })).type).toBe('tree_full');
    expect((await pool.mount('bad-sibling', badCode, { rev: 1 })).type).toBe('tree_full');

    // Update healthy widget state so persisted snapshot contains on-prefixed string keys
    const updated = await pool.dispatchEvent('healthy-profile', 'h_0', 2);
    expect(updated.type).toBe('tree_patch');
    const preFaultSnapshot = pool.getStateSnapshot('healthy-profile')?.['root#0'] as Record<string, unknown>;
    expect(preFaultSnapshot).toEqual({ name: 'alice', online: 'yes', onboarding: 'step1' });

    // Fault sibling on the same slot -> triggers recoverSlot + remount from stateSnapshot
    const hangRes = await pool.dispatchEvent('bad-sibling', 'h_0', 1);
    expect(hangRes.type).toBe('error');

    // Dispatching or reading after recovery confirms healthy widget remounted with online & onboarding intact
    const postRecoveryEvent = await pool.dispatchEvent('healthy-profile', 'h_0', 3);
    expect(postRecoveryEvent.type).toBe('tree_patch');

    const remount = remountedEvents.find((e) => e.id === 'healthy-profile')?.response;
    expect(remount?.type).toBe('tree_full');
    if (remount?.type === 'tree_full' && remount.tree?.kind === 'element') {
      expect((remount.tree.children[0] as VElementNode).props.value).toBe('alice');
      expect((remount.tree.children[1] as VElementNode).props.value).toBe('yes');
      expect((remount.tree.children[2] as VElementNode).props.value).toBe('step1');
    }
    const postRecoverySnapshot = pool.getStateSnapshot('healthy-profile')?.['root#0'] as Record<string, unknown>;
    expect(postRecoverySnapshot).toEqual({ name: 'alice', online: 'yes', onboarding: 'step1' });
  });

  it('preserves ordinary url/src/href string fields in widget state snapshots across sibling-fault worker recovery', async () => {
    const remountedEvents: Array<{ id: string; response: WorkerResponse }> = [];
    const factory: WorkerFactory = () =>
      createRealQuickJsTestWorker({
        shouldHang: (req) => req.instanceId === 'bad-sibling-url' && req.type === 'event',
      });

    const pool = new QuickJsWorkerPool({
      poolSize: 1,
      watchdogMs: 70,
      workerFactory: factory,
      onInstanceRemounted: (id, response) => remountedEvents.push({ id, response }),
    });
    pools.push(pool);

    const healthyCode = `
      export default function DraftCard() {
        const [draft, setDraft] = useState({ url: 'init.csv', src: 'initial', href: 'init-notes' });
        return (
          <Stack>
            <Metric label="Url" value={draft.url ?? 'missing'} />
            <Metric label="Src" value={draft.src ?? 'missing'} />
            <Metric label="Href" value={draft.href ?? 'missing'} />
            <Slider
              value={1}
              onChange={() => setDraft({ url: 'report.csv', src: 'draft', href: 'notes' })}
            />
          </Stack>
        );
      }
    `;
    const badCode = `
      export default function BadSibling() {
        const [n, setN] = useState(0);
        return <Slider value={n} onChange={setN} />;
      }
    `;

    expect((await pool.mount('healthy-draft', healthyCode, { rev: 1 })).type).toBe('tree_full');
    expect((await pool.mount('bad-sibling-url', badCode, { rev: 1 })).type).toBe('tree_full');

    const updated = await pool.dispatchEvent('healthy-draft', 'h_0', 2);
    expect(updated.type).toBe('tree_patch');
    const preFaultSnapshot = pool.getStateSnapshot('healthy-draft')?.['root#0'] as Record<string, unknown>;
    expect(preFaultSnapshot).toEqual({ url: 'report.csv', src: 'draft', href: 'notes' });

    const hangRes = await pool.dispatchEvent('bad-sibling-url', 'h_0', 1);
    expect(hangRes.type).toBe('error');

    const postRecoveryEvent = await pool.dispatchEvent('healthy-draft', 'h_0', 3);
    expect(postRecoveryEvent.type).toBe('tree_patch');

    const remount = remountedEvents.find((e) => e.id === 'healthy-draft')?.response;
    expect(remount?.type).toBe('tree_full');
    if (remount?.type === 'tree_full' && remount.tree?.kind === 'element') {
      expect((remount.tree.children[0] as VElementNode).props.value).toBe('report.csv');
      expect((remount.tree.children[1] as VElementNode).props.value).toBe('draft');
      expect((remount.tree.children[2] as VElementNode).props.value).toBe('notes');
    }
    const postRecoverySnapshot = pool.getStateSnapshot('healthy-draft')?.['root#0'] as Record<string, unknown>;
    expect(postRecoverySnapshot).toEqual({ url: 'report.csv', src: 'draft', href: 'notes' });
  });

  it('materializes single, array, interactive, and local-component JSX inside Tabs tab.content props', async () => {
    const engine = new QuickJsSandboxEngine();
    try {
      const code = `
        function HelperBadge({ count }) {
          const [localNote] = useState("helper-ready");
          return <Metric label="Helper" value={localNote + ":" + count} />;
        }

        export default function TabbedDashboard() {
          const [count, setCount] = useState(0);
          return (
            <Tabs
              tabs={[
                { id: 'one', label: 'One', content: <Metric label="Total" value={42 + count} /> },
                {
                  id: 'two',
                  label: 'Two',
                  content: (
                    <ActionBar
                      actions={[{ label: 'Inc', onClick: () => setCount((c) => c + 1) }]}
                    />
                  ),
                },
                {
                  id: 'three',
                  label: 'Three',
                  content: [
                    <Metric key="a" label="First" value={count} />,
                    <HelperBadge key="b" count={count} />,
                  ],
                },
                { id: 'four', label: 'Four', content: { forged: true } },
              ]}
            />
          );
        }
      `;

      const mounted = await engine.handleRequest({
        type: 'mount',
        requestId: 'tabs-m1',
        instanceId: 'tabs-jsx-content',
        code,
        rev: 1,
      });
      expect(mounted.type).toBe('tree_full');
      if (mounted.type !== 'tree_full' || !mounted.tree || mounted.tree.kind !== 'element') return;

      let tree: VNode | null = mounted.tree;
      const tabsProp = mounted.tree.props.tabs as Array<Record<string, unknown>>;
      expect(tabsProp).toHaveLength(4);

      const tabOneContent = tabsProp[0].content as VElementNode;
      expect(tabOneContent).toBeDefined();
      expect(tabOneContent.kind).toBe('element');
      expect(tabOneContent.tag).toBe('Metric');
      expect(tabOneContent.props.value).toBe(42);

      const tabTwoContent = tabsProp[1].content as VElementNode;
      expect(tabTwoContent).toBeDefined();
      expect(tabTwoContent.kind).toBe('element');
      expect(tabTwoContent.tag).toBe('ActionBar');
      const incHandler = tabTwoContent.handlers?.onAction0;
      expect(incHandler).toMatch(/^h_[0-9]+$/);

      const tabThreeContent = tabsProp[2].content as VNode[];
      expect(Array.isArray(tabThreeContent)).toBe(true);
      expect(tabThreeContent).toHaveLength(2);
      expect(tabThreeContent[0].kind).toBe('element');
      expect((tabThreeContent[0] as VElementNode).key).toBe('a');
      expect((tabThreeContent[0] as VElementNode).props.value).toBe(0);
      expect(tabThreeContent[1].kind).toBe('fragment');
      const helperWrap = tabThreeContent[1] as VFragmentNode;
      expect(helperWrap.key).toBe('b');
      expect(helperWrap.children).toHaveLength(1);
      expect((helperWrap.children[0] as VElementNode).tag).toBe('Metric');
      expect((helperWrap.children[0] as VElementNode).props.value).toBe('helper-ready:0');

      // Non-__uiEl plain object content is omitted
      expect(tabsProp[3].content).toBeUndefined();

      // Firing the ActionBar button inside tab.content updates state and re-renders tab content
      const clicked = await engine.handleRequest({
        type: 'event',
        requestId: 'tabs-e1',
        instanceId: 'tabs-jsx-content',
        handlerId: incHandler!,
        payload: { index: 0, label: 'Inc' },
      });
      expect(clicked.type).toBe('tree_patch');
      if (clicked.type !== 'tree_patch') return;

      tree = applyVdomPatch(tree, clicked.ops);
      expect(tree?.kind).toBe('element');
      if (tree?.kind !== 'element') return;

      const updatedTabs = tree.props.tabs as Array<Record<string, unknown>>;
      expect((updatedTabs[0].content as VElementNode).props.value).toBe(43);
      const updatedArray = updatedTabs[2].content as VNode[];
      expect((updatedArray[0] as VElementNode).props.value).toBe(1);
      expect(updatedArray[1].kind).toBe('fragment');
      const updatedHelperWrap = updatedArray[1] as VFragmentNode;
      expect(updatedHelperWrap.key).toBe('b');
      expect((updatedHelperWrap.children[0] as VElementNode).props.value).toBe('helper-ready:1');
    } finally {
      engine.dispose();
    }
  });

  it('invalidates pre-recovery handler IDs across sibling-fault worker recovery so stale Slider A events never invoke Slider B', async () => {
    const remountedEvents: Array<{ id: string; response: WorkerResponse }> = [];
    const factory: WorkerFactory = () =>
      createRealQuickJsTestWorker({
        shouldHang: (req) => req.instanceId === 'bad-sibling-gen' && req.type === 'event',
      });

    const pool = new QuickJsWorkerPool({
      poolSize: 1,
      watchdogMs: 70,
      workerFactory: factory,
      onInstanceRemounted: (id, response) => remountedEvents.push({ id, response }),
    });
    pools.push(pool);

    const healthyCode = `
      export default function ConditionalSliders() {
        const [showToggle, setShowToggle] = useState(true);
        const [a, setA] = useState(10);
        const [b, setB] = useState(20);
        return (
          <Stack>
            {showToggle ? (
              <Toggle label="Show" checked={showToggle} onChange={setShowToggle} />
            ) : null}
            <Slider label="Slider A" min={0} max={100} value={a} onChange={setA} />
            <Slider label="Slider B" min={0} max={100} value={b} onChange={setB} />
          </Stack>
        );
      }
    `;
    const badCode = `
      export default function BadSibling() {
        const [n, setN] = useState(0);
        return <Slider value={n} onChange={setN} />;
      }
    `;

    const mounted = await pool.mount('cond-healthy', healthyCode, { rev: 1 });
    expect(mounted.type).toBe('tree_full');
    if (mounted.type !== 'tree_full' || !mounted.tree || mounted.tree.kind !== 'element') return;
    expect((mounted.tree.children[0] as VElementNode).handlers?.onChange).toBe('h_0');
    expect((mounted.tree.children[1] as VElementNode).handlers?.onChange).toBe('h_1');
    expect((mounted.tree.children[2] as VElementNode).handlers?.onChange).toBe('h_2');

    expect((await pool.mount('bad-sibling-gen', badCode, { rev: 1 })).type).toBe('tree_full');

    // Hide the leading Toggle -> Slider A keeps h_1, Slider B keeps h_2
    const hideRes = await pool.dispatchEvent('cond-healthy', 'h_0', false);
    expect(hideRes.type).toBe('tree_patch');
    expect(pool.getStateSnapshot('cond-healthy')?.['root#0']).toBe(false);
    expect(pool.getStateSnapshot('cond-healthy')?.['root#1']).toBe(10);
    expect(pool.getStateSnapshot('cond-healthy')?.['root#2']).toBe(20);

    // Trigger sibling fault AND queue a pre-recovery Slider A event (`h_1`) behind it
    const [hangRes, queuedStaleRes] = await Promise.all([
      pool.dispatchEvent('bad-sibling-gen', 'h_0', 1),
      pool.dispatchEvent('cond-healthy', 'h_1', 88, { controlId: 'slider-a', inputSeq: 5 }),
    ]);

    expect(hangRes.type).toBe('error');
    if (hangRes.type === 'error') expect(hangRes.code).toBe('WATCHDOG_TIMEOUT');

    // Queued pre-recovery `h_1` MUST be a safe no-op and MUST NOT update Slider B!
    expect(queuedStaleRes.type).toBe('tree_patch');
    if (queuedStaleRes.type === 'tree_patch') {
      expect(queuedStaleRes.ops).toEqual([]);
      expect(queuedStaleRes.intents).toEqual([]);
      expect(queuedStaleRes.inputSeq).toBe(5);
      expect(queuedStaleRes.controlId).toBe('slider-a');
    }
    expect(pool.getStateSnapshot('cond-healthy')?.['root#1']).toBe(10);
    expect(pool.getStateSnapshot('cond-healthy')?.['root#2']).toBe(20);

    // Remounted tree MUST mint generation-qualified handler IDs (`h_g1_0` for A, `h_g1_1` for B)
    const remount = remountedEvents.find((e) => e.id === 'cond-healthy')?.response;
    expect(remount?.type).toBe('tree_full');
    if (remount?.type !== 'tree_full' || !remount.tree || remount.tree.kind !== 'element') return;
    expect((remount.tree.children[0] as VElementNode).handlers?.onChange).toBe('h_g1_0');
    expect((remount.tree.children[1] as VElementNode).handlers?.onChange).toBe('h_g1_1');

    // Post-recovery pre-flush stale `h_1` event MUST also be a safe no-op (Slider B still untouched)
    const postRecoveryStale = await pool.dispatchEvent('cond-healthy', 'h_1', 99, {
      controlId: 'slider-a',
      inputSeq: 6,
    });
    expect(postRecoveryStale.type).toBe('tree_patch');
    if (postRecoveryStale.type === 'tree_patch') {
      expect(postRecoveryStale.ops).toEqual([]);
      expect(postRecoveryStale.intents).toEqual([]);
      expect(postRecoveryStale.inputSeq).toBe(6);
      expect(postRecoveryStale.controlId).toBe('slider-a');
    }
    expect(pool.getStateSnapshot('cond-healthy')?.['root#1']).toBe(10);
    expect(pool.getStateSnapshot('cond-healthy')?.['root#2']).toBe(20);

    // Fresh remounted `h_g1_0` updates Slider A only
    const freshA = await pool.dispatchEvent('cond-healthy', 'h_g1_0', 75);
    expect(freshA.type).toBe('tree_patch');
    expect(pool.getStateSnapshot('cond-healthy')?.['root#1']).toBe(75);
    expect(pool.getStateSnapshot('cond-healthy')?.['root#2']).toBe(20);

    // Never-allocated future IDs in current or future generations still return RUNTIME_ERROR
    const futureSameGen = await pool.dispatchEvent('cond-healthy', 'h_g1_999', 1);
    expect(futureSameGen.type).toBe('error');
    if (futureSameGen.type === 'error') {
      expect(futureSameGen.code).toBe('RUNTIME_ERROR');
    }

    const futureNextGen = await pool.dispatchEvent('cond-healthy', 'h_g2_0', 1);
    expect(futureNextGen.type).toBe('error');
    if (futureNextGen.type === 'error') {
      expect(futureNextGen.code).toBe('RUNTIME_ERROR');
    }
  });

  it('preserves local component keys in materialized VDOM for plain elements, inner-keyed elements, fragments/arrays, and text while preserving guest hook state across reorder', async () => {
    const engine = new QuickJsSandboxEngine();
    try {
      const code = `
        function PlainEl({ label }) {
          const [count, setCount] = useState(0);
          return (
            <ActionBar
              buttons={[{ label: label + ":" + count, onClick: () => setCount((c) => c + 1) }]}
            />
          );
        }
        function InnerKeyedEl() {
          return <Metric key="inner-metric-key" label="Inner" value="42" />;
        }
        function FragComp() {
          return (
            <>
              <Metric label="Frag1" value="1" />
              <Metric label="Frag2" value="2" />
            </>
          );
        }
        function ArrayComp() {
          return [<Metric key="arr-1" label="Arr1" value="10" />, <Metric key="arr-2" label="Arr2" value="20" />];
        }
        function TextComp() {
          return "hello-text";
        }
        function NullComp() {
          return null;
        }
        export default function App() {
          const [reversed, setReversed] = useState(false);
          const pair = reversed
            ? [<PlainEl key="b" label="B" />, <PlainEl key="a" label="A" />]
            : [<PlainEl key="a" label="A" />, <PlainEl key="b" label="B" />];
          return (
            <Stack>
              <Toggle label="Reverse" checked={reversed} onChange={setReversed} />
              {pair}
              <InnerKeyedEl key="outer-inner" />
              <FragComp key="outer-frag" />
              <ArrayComp key="outer-arr" />
              <TextComp key="outer-text" />
              <NullComp key="outer-null" />
            </Stack>
          );
        }
      `;

      const mounted = await engine.handleRequest({
        type: 'mount',
        requestId: 'comp-key-m1',
        instanceId: 'comp-key-shapes',
        code,
        rev: 1,
      });
      expect(mounted.type).toBe('tree_full');
      if (mounted.type !== 'tree_full' || !mounted.tree || mounted.tree.kind !== 'element') return;

      let tree: VNode | null = mounted.tree;
      // Children: Toggle, PlainEl("a"), PlainEl("b"), InnerKeyedEl, FragComp, ArrayComp, TextComp (NullComp omitted)
      expect(mounted.tree.children).toHaveLength(7);

      // 1. Plain element return wrapped in keyed fragment
      const wrapA = mounted.tree.children[1] as VFragmentNode;
      expect(wrapA.kind).toBe('fragment');
      expect(wrapA.key).toBe('a');
      expect(wrapA.children).toHaveLength(1);
      const actionA = wrapA.children[0] as VElementNode;
      expect(actionA.kind).toBe('element');
      expect(actionA.tag).toBe('ActionBar');
      expect((actionA.props.buttons as Array<{ label: string }>)[0].label).toBe('A:0');

      const wrapB = mounted.tree.children[2] as VFragmentNode;
      expect(wrapB.kind).toBe('fragment');
      expect(wrapB.key).toBe('b');

      // 2. Element with its own inner key preserves BOTH outer component key and inner element key
      const wrapInner = mounted.tree.children[3] as VFragmentNode;
      expect(wrapInner.kind).toBe('fragment');
      expect(wrapInner.key).toBe('outer-inner');
      expect(wrapInner.children).toHaveLength(1);
      const innerEl = wrapInner.children[0] as VElementNode;
      expect(innerEl.kind).toBe('element');
      expect(innerEl.key).toBe('inner-metric-key');

      // 3. Fragment return preserves outer component key around inner fragment
      const wrapFrag = mounted.tree.children[4] as VFragmentNode;
      expect(wrapFrag.kind).toBe('fragment');
      expect(wrapFrag.key).toBe('outer-frag');
      expect(wrapFrag.children).toHaveLength(1);
      expect(wrapFrag.children[0].kind).toBe('fragment');
      expect((wrapFrag.children[0] as VFragmentNode).children).toHaveLength(2);

      // 4. Array return preserves outer component key and inner element keys
      const wrapArr = mounted.tree.children[5] as VFragmentNode;
      expect(wrapArr.kind).toBe('fragment');
      expect(wrapArr.key).toBe('outer-arr');
      expect(wrapArr.children).toHaveLength(1);
      const innerArrFrag = wrapArr.children[0] as VFragmentNode;
      expect(innerArrFrag.kind).toBe('fragment');
      expect((innerArrFrag.children[0] as VElementNode).key).toBe('arr-1');
      expect((innerArrFrag.children[1] as VElementNode).key).toBe('arr-2');

      // 5. Text return preserves outer component key around text node
      const wrapText = mounted.tree.children[6] as VFragmentNode;
      expect(wrapText.kind).toBe('fragment');
      expect(wrapText.key).toBe('outer-text');
      expect(wrapText.children).toEqual([{ kind: 'text', text: 'hello-text' }]);

      // Increment A's guest hook state, then reverse [A, B] -> [B, A]
      const incA = await engine.handleRequest({
        type: 'event',
        requestId: 'comp-key-e1',
        instanceId: 'comp-key-shapes',
        handlerId: actionA.handlers!.onAction0!,
        payload: { index: 0, label: 'A:0' },
      });
      expect(incA.type).toBe('tree_patch');
      if (incA.type !== 'tree_patch') return;
      tree = applyVdomPatch(tree, incA.ops);

      const reverseHandler = (mounted.tree.children[0] as VElementNode).handlers!.onChange!;
      const revRes = await engine.handleRequest({
        type: 'event',
        requestId: 'comp-key-e2',
        instanceId: 'comp-key-shapes',
        handlerId: reverseHandler,
        payload: true,
      });
      expect(revRes.type).toBe('tree_patch');
      if (revRes.type !== 'tree_patch') return;
      tree = applyVdomPatch(tree, revRes.ops);
      expect(tree?.kind).toBe('element');
      if (tree?.kind !== 'element') return;

      const firstAfter = tree.children[1] as VFragmentNode;
      const secondAfter = tree.children[2] as VFragmentNode;
      expect(firstAfter.kind).toBe('fragment');
      expect(firstAfter.key).toBe('b');
      expect(
        ((firstAfter.children[0] as VElementNode).props.buttons as Array<{ label: string }>)[0]
          .label,
      ).toBe('B:0');

      expect(secondAfter.kind).toBe('fragment');
      expect(secondAfter.key).toBe('a');
      expect(
        ((secondAfter.children[0] as VElementNode).props.buttons as Array<{ label: string }>)[0]
          .label,
      ).toBe('A:1');
    } finally {
      engine.dispose();
    }
  });
});
