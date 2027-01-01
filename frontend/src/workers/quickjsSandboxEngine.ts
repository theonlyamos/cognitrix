// Worker-agnostic QuickJS-WASM sandbox engine for Cognitrix Intelligent UI Phase 2.
// Can run inside a Dedicated Web Worker (browser/Tauri) OR directly in Node/Vitest.

import RELEASE_SYNC from '@jitl/quickjs-wasmfile-release-sync';
import {
  newQuickJSWASMModuleFromVariant,
  newVariant,
  type QuickJSContext,
  type QuickJSHandle,
  type QuickJSRuntime,
  type QuickJSWASMModule,
} from 'quickjs-emscripten-core';
import { compileUiJsx } from '../lib/jsxToH';
import {
  EVENT_CPU_MS,
  MOUNT_CPU_MS,
  UPDATE_CPU_MS,
  WORKER_MEMORY_LIMIT_BYTES,
  WORKER_STACK_SIZE_BYTES,
  clonePrototypeFreeRecord,
  diffVNodes,
  validateUiIntents,
  validateVNodeTree,
  type VNode,
  type WorkerRequest,
  type WorkerResponse,
} from '../lib/vdomProtocol';
import { buildQuickJsUiRuntimeBootstrap } from './quickjsUiRuntime';

export type QuickJsModuleLoader = () => Promise<QuickJSWASMModule>;

export interface QuickJsSandboxEngineOptions {
  loadModule?: QuickJsModuleLoader;
  wasmModule?: WebAssembly.Module;
  memoryLimitBytes?: number;
  stackSizeBytes?: number;
  mountCpuMs?: number;
  eventCpuMs?: number;
  updateCpuMs?: number;
}

interface SandboxInstance {
  instanceId: string;
  runtime: QuickJSRuntime;
  context: QuickJSContext;
  controller: QuickJSHandle;
  setDeadline: (deadlineMs: number) => void;
  wasOomAborted: () => boolean;
  resetOomAborted: () => void;
  checkMemoryExceeded: () => boolean;
  rev: number;
  lastTree: VNode | null;
  lastStateSnapshot: Record<string, unknown>;
}

interface RawRenderPayload {
  stale?: boolean;
  tree: unknown;
  intents: unknown;
  stateSnapshot: unknown;
}

let cachedFallbackModulePromise: Promise<QuickJSWASMModule> | null = null;

/**
 * Instantiates QuickJS-WASM directly from a host-compiled `WebAssembly.Module`
 * using Emscripten's `instantiateWasm` hook (via `newVariant`), performing ZERO
 * `fetch()`, `XMLHttpRequest`, or `WebAssembly.compile()` calls inside the Worker
 * so strict `connect-src 'none'` CSP policies are preserved.
 */
export async function loadQuickJsFromWasm(init: {
  wasmModule?: WebAssembly.Module;
}): Promise<QuickJSWASMModule> {
  if (init.wasmModule) {
    const variant = newVariant(RELEASE_SYNC, {
      wasmModule: init.wasmModule,
    });
    return newQuickJSWASMModuleFromVariant(variant);
  }
  return newQuickJSWASMModuleFromVariant(RELEASE_SYNC);
}

async function defaultLoadQuickJsModule(): Promise<QuickJSWASMModule> {
  if (!cachedFallbackModulePromise) {
    cachedFallbackModulePromise = newQuickJSWASMModuleFromVariant(RELEASE_SYNC).catch((err) => {
      cachedFallbackModulePromise = null;
      throw err;
    });
  }
  return cachedFallbackModulePromise;
}

const RUNTIME_BOOTSTRAP_SOURCE = buildQuickJsUiRuntimeBootstrap();

function wrapGuestCompiledCode(compiledCode: string): string {
  return `(function(h, Fragment, useState, useMemo, useReducer, dispatch, useHydration) {\n"use strict";\n${compiledCode}\nreturn __ui_default__;\n})`;
}

function classifyQuickJsError(message: string): { code: string; fatal: boolean } {
  const lower = message.toLowerCase();
  if (lower.includes('interrupted')) {
    return { code: 'CPU_LIMIT_EXCEEDED', fatal: true };
  }
  if (
    lower.includes('out of memory') ||
    lower.includes('memory') ||
    lower.includes('string too long') ||
    lower.includes('allocation')
  ) {
    return { code: 'MEMORY_LIMIT_EXCEEDED', fatal: true };
  }
  if (lower.includes('stack') && lower.includes('overflow')) {
    return { code: 'STACK_OVERFLOW', fatal: true };
  }
  if (lower.includes('maximum call stack')) {
    return { code: 'STACK_OVERFLOW', fatal: true };
  }
  return { code: 'RUNTIME_ERROR', fatal: false };
}

function extractErrorMessage(
  runtime: QuickJSRuntime,
  context: QuickJSContext,
  errorHandle: QuickJSHandle,
  memoryLimitBytes: number,
): string {
  // Temporarily lift the memory limit so reading an OOM error object cannot double-fault.
  runtime.setMemoryLimit(-1);
  try {
    const dumped = context.dump(errorHandle);
    if (dumped === null) return 'InternalError: out of memory';
    if (typeof dumped === 'string') return dumped;
    if (dumped && typeof dumped === 'object') {
      const rec = dumped as Record<string, unknown>;
      const name = typeof rec.name === 'string' ? rec.name : '';
      const msg = typeof rec.message === 'string' ? rec.message : '';
      if (name && msg) return `${name}: ${msg}`;
      if (msg) return msg;
      if (name) return name;
    }
    return String(dumped ?? 'Unknown QuickJS error');
  } catch {
    return 'InternalError: out of memory';
  } finally {
    runtime.setMemoryLimit(memoryLimitBytes);
  }
}

export class QuickJsSandboxEngine {
  private readonly loadModule: QuickJsModuleLoader;
  private readonly memoryLimitBytes: number;
  private readonly stackSizeBytes: number;
  private readonly mountCpuMs: number;
  private readonly eventCpuMs: number;
  private readonly updateCpuMs: number;
  private readonly instances = new Map<string, SandboxInstance>();
  private module: QuickJSWASMModule | null = null;
  private modulePromise: Promise<QuickJSWASMModule> | null = null;
  private wasmModule?: WebAssembly.Module;

  constructor(options: QuickJsSandboxEngineOptions = {}) {
    this.loadModule = options.loadModule ?? defaultLoadQuickJsModule;
    this.wasmModule = options.wasmModule;
    this.memoryLimitBytes = options.memoryLimitBytes ?? WORKER_MEMORY_LIMIT_BYTES;
    this.stackSizeBytes = options.stackSizeBytes ?? WORKER_STACK_SIZE_BYTES;
    this.mountCpuMs = options.mountCpuMs ?? MOUNT_CPU_MS;
    this.eventCpuMs = options.eventCpuMs ?? EVENT_CPU_MS;
    this.updateCpuMs = options.updateCpuMs ?? UPDATE_CPU_MS;
  }

  private async ensureModule(): Promise<QuickJSWASMModule> {
    if (this.module) return this.module;
    if (!this.modulePromise) {
      const loader = this.wasmModule
        ? () => loadQuickJsFromWasm({ wasmModule: this.wasmModule })
        : this.loadModule;
      this.modulePromise = loader().then(
        (mod) => {
          this.module = mod;
          return mod;
        },
        (err) => {
          this.modulePromise = null;
          throw err;
        },
      );
    }
    return this.modulePromise;
  }

  public hasInstance(instanceId: string): boolean {
    return this.instances.has(instanceId);
  }

  public getInstanceCount(): number {
    return this.instances.size;
  }

  public async handleRequest(req: WorkerRequest): Promise<WorkerResponse> {
    switch (req.type) {
      case 'init_wasm':
        return this.handleInitWasm(req);
      case 'mount':
        return this.handleMount(req);
      case 'update_code':
        return this.handleUpdateCode(req);
      case 'event':
        return this.handleEvent(req);
      case 'hydrate':
        return this.handleHydrate(req);
      case 'unmount':
        return this.handleUnmount(req);
    }
  }

  private async handleInitWasm(
    req: Extract<WorkerRequest, { type: 'init_wasm' }>,
  ): Promise<WorkerResponse> {
    try {
      if (!(req.wasmModule instanceof WebAssembly.Module)) {
        return {
          type: 'error',
          requestId: req.requestId,
          instanceId: req.instanceId,
          rev: 0,
          code: 'WASM_INIT_FAILED',
          message: 'init_wasm requires a pre-compiled WebAssembly.Module.',
          recoverable: false,
        };
      }
      this.wasmModule = req.wasmModule;
      if (!this.module) {
        this.modulePromise = null;
        await this.ensureModule();
      }
      return {
        type: 'wasm_ready',
        requestId: req.requestId,
        instanceId: req.instanceId,
      };
    } catch (err) {
      return {
        type: 'error',
        requestId: req.requestId,
        instanceId: req.instanceId,
        rev: 0,
        code: 'WASM_INIT_FAILED',
        message: err instanceof Error ? err.message : String(err),
        recoverable: false,
      };
    }
  }

  private createFreshInstance(module: QuickJSWASMModule, instanceId: string): SandboxInstance {
    const runtime = module.newRuntime();
    runtime.setMemoryLimit(this.memoryLimitBytes);
    runtime.setMaxStackSize(this.stackSizeBytes);

    const context = runtime.newContext();
    let deadline = Number.POSITIVE_INFINITY;
    let oomAborted = false;

    const readUsedBytes = (): number => {
      runtime.setMemoryLimit(-1);
      try {
        const usage = runtime.computeMemoryUsage();
        try {
          const prop = context.getProp(usage, 'memory_used_size');
          try {
            return context.getNumber(prop);
          } finally {
            prop.dispose();
          }
        } finally {
          usage.dispose();
        }
      } catch {
        return Number.POSITIVE_INFINITY;
      } finally {
        runtime.setMemoryLimit(this.memoryLimitBytes);
      }
    };

    const checkMemoryExceeded = (): boolean => readUsedBytes() > this.memoryLimitBytes;

    runtime.setInterruptHandler(() => {
      if (Date.now() > deadline) return true;
      if (deadline !== Number.POSITIVE_INFINITY && checkMemoryExceeded()) {
        oomAborted = true;
        return true;
      }
      return false;
    });

    const setDeadline = (next: number) => {
      deadline = next;
    };

    try {
      setDeadline(Date.now() + this.mountCpuMs);
      const bootRes = context.evalCode(RUNTIME_BOOTSTRAP_SOURCE, 'quickjs-ui-runtime.js');
      if (bootRes.error) {
        const msg = extractErrorMessage(runtime, context, bootRes.error, this.memoryLimitBytes);
        bootRes.error.dispose();
        throw new Error(`Failed to bootstrap QuickJS UI runtime: ${msg}`);
      }
      const controller = bootRes.value;
      return {
        instanceId,
        runtime,
        context,
        controller,
        setDeadline,
        wasOomAborted: () => oomAborted,
        resetOomAborted: () => {
          oomAborted = false;
        },
        checkMemoryExceeded,
        rev: 0,
        lastTree: null,
        lastStateSnapshot: {},
      };
    } catch (err) {
      context.dispose();
      runtime.dispose();
      throw err;
    } finally {
      setDeadline(Number.POSITIVE_INFINITY);
    }
  }

  private disposeInstance(instance: SandboxInstance): void {
    instance.setDeadline(Number.POSITIVE_INFINITY);
    try {
      instance.controller.dispose();
    } catch {
      // Ignore double-dispose
    }
    try {
      instance.context.dispose();
    } catch {
      // Ignore
    }
    try {
      instance.runtime.dispose();
    } catch {
      // Ignore
    }
  }

  private callControllerMethod(
    instance: SandboxInstance,
    methodName: string,
    args: QuickJSHandle[],
    cpuBudgetMs: number,
  ): { ok: true; payload: RawRenderPayload } | { ok: false; code: string; message: string; fatal: boolean } {
    const { runtime, context, controller, setDeadline } = instance;
    instance.resetOomAborted();
    const fnHandle = context.getProp(controller, methodName);
    try {
      setDeadline(Date.now() + cpuBudgetMs);
      const callRes = context.callFunction(fnHandle, controller, ...args);
      if (callRes.error) {
        const msg = extractErrorMessage(runtime, context, callRes.error, this.memoryLimitBytes);
        callRes.error.dispose();
        if (instance.wasOomAborted()) {
          return {
            ok: false,
            code: 'MEMORY_LIMIT_EXCEEDED',
            message: `Memory usage exceeded ${this.memoryLimitBytes} bytes.`,
            fatal: true,
          };
        }
        const classified = classifyQuickJsError(msg);
        return { ok: false, code: classified.code, message: msg, fatal: classified.fatal };
      }
      const jsonStr = context.getString(callRes.value);
      callRes.value.dispose();
      if (instance.wasOomAborted() || instance.checkMemoryExceeded()) {
        return {
          ok: false,
          code: 'MEMORY_LIMIT_EXCEEDED',
          message: `Memory usage exceeded ${this.memoryLimitBytes} bytes.`,
          fatal: true,
        };
      }
      const parsed = JSON.parse(jsonStr) as RawRenderPayload;
      return { ok: true, payload: parsed };
    } catch (err) {
      if (instance.wasOomAborted()) {
        return {
          ok: false,
          code: 'MEMORY_LIMIT_EXCEEDED',
          message: `Memory usage exceeded ${this.memoryLimitBytes} bytes.`,
          fatal: true,
        };
      }
      const msg = err instanceof Error ? err.message : String(err);
      const classified = classifyQuickJsError(msg);
      return { ok: false, code: classified.code, message: msg, fatal: classified.fatal };
    } finally {
      setDeadline(Number.POSITIVE_INFINITY);
      fnHandle.dispose();
    }
  }

  private compileGuestFactory(
    instance: SandboxInstance,
    compiledJs: string,
    cpuBudgetMs: number,
  ): { ok: true; factory: QuickJSHandle } | { ok: false; code: string; message: string; fatal: boolean } {
    const { runtime, context, setDeadline } = instance;
    instance.resetOomAborted();
    try {
      setDeadline(Date.now() + cpuBudgetMs);
      const evalRes = context.evalCode(wrapGuestCompiledCode(compiledJs), `widget-${instance.instanceId}.js`);
      if (evalRes.error) {
        const msg = extractErrorMessage(runtime, context, evalRes.error, this.memoryLimitBytes);
        evalRes.error.dispose();
        if (instance.wasOomAborted()) {
          return {
            ok: false,
            code: 'MEMORY_LIMIT_EXCEEDED',
            message: `Memory usage exceeded ${this.memoryLimitBytes} bytes.`,
            fatal: true,
          };
        }
        const classified = classifyQuickJsError(msg);
        return { ok: false, code: classified.code, message: msg, fatal: classified.fatal };
      }
      if (instance.wasOomAborted() || instance.checkMemoryExceeded()) {
        evalRes.value.dispose();
        return {
          ok: false,
          code: 'MEMORY_LIMIT_EXCEEDED',
          message: `Memory usage exceeded ${this.memoryLimitBytes} bytes.`,
          fatal: true,
        };
      }
      return { ok: true, factory: evalRes.value };
    } catch (err) {
      if (instance.wasOomAborted()) {
        return {
          ok: false,
          code: 'MEMORY_LIMIT_EXCEEDED',
          message: `Memory usage exceeded ${this.memoryLimitBytes} bytes.`,
          fatal: true,
        };
      }
      const msg = err instanceof Error ? err.message : String(err);
      const classified = classifyQuickJsError(msg);
      return { ok: false, code: classified.code, message: msg, fatal: classified.fatal };
    } finally {
      setDeadline(Number.POSITIVE_INFINITY);
    }
  }

  private async handleMount(req: Extract<WorkerRequest, { type: 'mount' }>): Promise<WorkerResponse> {
    const rev = req.rev ?? 1;
    const compiled = compileUiJsx(req.code);
    if (!compiled.ok) {
      return {
        type: 'error',
        requestId: req.requestId,
        instanceId: req.instanceId,
        rev,
        code: compiled.code,
        message: compiled.message,
        recoverable: compiled.recoverable,
      };
    }

    const existing = this.instances.get(req.instanceId);
    if (existing) {
      this.disposeInstance(existing);
      this.instances.delete(req.instanceId);
    }

    const module = await this.ensureModule();
    let instance: SandboxInstance;
    try {
      instance = this.createFreshInstance(module, req.instanceId);
    } catch (err) {
      return {
        type: 'error',
        requestId: req.requestId,
        instanceId: req.instanceId,
        rev,
        code: 'BOOTSTRAP_FAILED',
        message: err instanceof Error ? err.message : String(err),
        recoverable: false,
      };
    }

    const factoryRes = this.compileGuestFactory(instance, compiled.code, this.mountCpuMs);
    if (!factoryRes.ok) {
      this.disposeInstance(instance);
      return {
        type: 'error',
        requestId: req.requestId,
        instanceId: req.instanceId,
        rev,
        code: factoryRes.code,
        message: factoryRes.message,
        recoverable: !factoryRes.fatal,
      };
    }

    const stateHandle = instance.context.newString(
      req.persistedState ? JSON.stringify(req.persistedState) : '',
    );
    const hydrateHandle = instance.context.newString(
      req.hydrations ? JSON.stringify(req.hydrations) : '',
    );
    const handlerGenHandle = instance.context.newNumber(
      typeof req.handlerGeneration === 'number' &&
        Number.isSafeInteger(req.handlerGeneration) &&
        req.handlerGeneration >= 0
        ? req.handlerGeneration
        : 0,
    );

    let callRes: ReturnType<QuickJsSandboxEngine['callControllerMethod']>;
    try {
      callRes = this.callControllerMethod(
        instance,
        'mountFactory',
        [factoryRes.factory, stateHandle, hydrateHandle, handlerGenHandle],
        this.mountCpuMs,
      );
    } finally {
      factoryRes.factory.dispose();
      stateHandle.dispose();
      hydrateHandle.dispose();
      handlerGenHandle.dispose();
    }

    if (!callRes.ok) {
      this.disposeInstance(instance);
      return {
        type: 'error',
        requestId: req.requestId,
        instanceId: req.instanceId,
        rev,
        code: callRes.code,
        message: callRes.message,
        recoverable: !callRes.fatal,
      };
    }

    const validated = validateVNodeTree(callRes.payload.tree);
    if (!validated.ok) {
      this.disposeInstance(instance);
      return {
        type: 'error',
        requestId: req.requestId,
        instanceId: req.instanceId,
        rev,
        code: validated.code,
        message: validated.message,
        recoverable: false,
      };
    }

    const intents = validateUiIntents(callRes.payload.intents);
    const stateSnapshot = clonePrototypeFreeRecord(callRes.payload.stateSnapshot);

    instance.rev = rev;
    instance.lastTree = validated.tree;
    instance.lastStateSnapshot = stateSnapshot;
    this.instances.set(req.instanceId, instance);

    return {
      type: 'tree_full',
      requestId: req.requestId,
      instanceId: req.instanceId,
      rev,
      tree: validated.tree,
      intents,
      stateSnapshot,
    };
  }

  private async handleUpdateCode(
    req: Extract<WorkerRequest, { type: 'update_code' }>,
  ): Promise<WorkerResponse> {
    const instance = this.instances.get(req.instanceId);
    if (!instance) {
      return this.handleMount({
        type: 'mount',
        requestId: req.requestId,
        instanceId: req.instanceId,
        code: req.code,
        rev: req.rev,
      });
    }

    const compiled = compileUiJsx(req.code);
    if (!compiled.ok) {
      // Mid-stream invalid code leaves previous committed tree mounted & intact.
      return {
        type: 'error',
        requestId: req.requestId,
        instanceId: req.instanceId,
        rev: req.rev,
        code: compiled.code,
        message: compiled.message,
        recoverable: true,
      };
    }

    const factoryRes = this.compileGuestFactory(instance, compiled.code, this.updateCpuMs);
    if (!factoryRes.ok) {
      if (factoryRes.code === 'MEMORY_LIMIT_EXCEEDED') {
        this.disposeInstance(instance);
        this.instances.delete(req.instanceId);
      }
      return {
        type: 'error',
        requestId: req.requestId,
        instanceId: req.instanceId,
        rev: req.rev,
        code: factoryRes.code,
        message: factoryRes.message,
        recoverable: !factoryRes.fatal,
      };
    }

    let callRes: ReturnType<QuickJsSandboxEngine['callControllerMethod']>;
    try {
      callRes = this.callControllerMethod(
        instance,
        'updateFactory',
        [factoryRes.factory],
        this.updateCpuMs,
      );
    } finally {
      factoryRes.factory.dispose();
    }

    if (!callRes.ok) {
      if (callRes.code === 'MEMORY_LIMIT_EXCEEDED') {
        this.disposeInstance(instance);
        this.instances.delete(req.instanceId);
      }
      return {
        type: 'error',
        requestId: req.requestId,
        instanceId: req.instanceId,
        rev: req.rev,
        code: callRes.code,
        message: callRes.message,
        recoverable: !callRes.fatal,
      };
    }

    const validated = validateVNodeTree(callRes.payload.tree);
    if (!validated.ok) {
      const rollbackRes = this.callControllerMethod(
        instance,
        'rollbackUpdate',
        [],
        this.updateCpuMs,
      );
      if (!rollbackRes.ok && rollbackRes.fatal) {
        this.disposeInstance(instance);
        this.instances.delete(req.instanceId);
        return {
          type: 'error',
          requestId: req.requestId,
          instanceId: req.instanceId,
          rev: req.rev,
          code: rollbackRes.code,
          message: rollbackRes.message,
          recoverable: false,
        };
      }
      return {
        type: 'error',
        requestId: req.requestId,
        instanceId: req.instanceId,
        rev: req.rev,
        code: validated.code,
        message: validated.message,
        recoverable: true,
      };
    }

    this.callControllerMethod(instance, 'commitUpdate', [], this.updateCpuMs);

    const ops = diffVNodes(instance.lastTree, validated.tree);
    const intents = validateUiIntents(callRes.payload.intents);
    const stateSnapshot = clonePrototypeFreeRecord(callRes.payload.stateSnapshot);

    const baseRev = instance.rev;
    instance.rev = req.rev;
    instance.lastTree = validated.tree;
    instance.lastStateSnapshot = stateSnapshot;

    return {
      type: 'tree_patch',
      requestId: req.requestId,
      instanceId: req.instanceId,
      baseRev,
      rev: req.rev,
      ops,
      intents,
      stateSnapshot,
    };
  }

  private async handleEvent(req: Extract<WorkerRequest, { type: 'event' }>): Promise<WorkerResponse> {
    const instance = this.instances.get(req.instanceId);
    if (!instance) {
      return {
        type: 'error',
        requestId: req.requestId,
        instanceId: req.instanceId,
        rev: 0,
        code: 'INSTANCE_NOT_FOUND',
        message: `Widget instance "${req.instanceId}" is not mounted.`,
        recoverable: false,
      };
    }

    const handlerIdHandle = instance.context.newString(req.handlerId);
    const payloadHandle = instance.context.newString(
      req.payload !== undefined ? JSON.stringify(req.payload) : '',
    );

    let callRes: ReturnType<QuickJsSandboxEngine['callControllerMethod']>;
    try {
      callRes = this.callControllerMethod(
        instance,
        'invokeEvent',
        [handlerIdHandle, payloadHandle],
        this.eventCpuMs,
      );
    } finally {
      handlerIdHandle.dispose();
      payloadHandle.dispose();
    }

    if (!callRes.ok) {
      if (callRes.code === 'MEMORY_LIMIT_EXCEEDED') {
        this.disposeInstance(instance);
        this.instances.delete(req.instanceId);
      }
      return {
        type: 'error',
        requestId: req.requestId,
        instanceId: req.instanceId,
        rev: instance.rev,
        code: callRes.code,
        message: callRes.message,
        recoverable: !callRes.fatal,
      };
    }

    if (callRes.payload.stale === true) {
      return {
        type: 'tree_patch',
        requestId: req.requestId,
        instanceId: req.instanceId,
        baseRev: instance.rev,
        rev: instance.rev,
        ops: [],
        intents: [],
        stateSnapshot: instance.lastStateSnapshot,
        ...(req.inputSeq !== undefined ? { inputSeq: req.inputSeq } : {}),
        ...(req.controlId !== undefined ? { controlId: req.controlId } : {}),
      };
    }

    const validated = validateVNodeTree(callRes.payload.tree);
    if (!validated.ok) {
      return {
        type: 'error',
        requestId: req.requestId,
        instanceId: req.instanceId,
        rev: instance.rev,
        code: validated.code,
        message: validated.message,
        recoverable: false,
      };
    }

    const ops = diffVNodes(instance.lastTree, validated.tree);
    const intents = validateUiIntents(callRes.payload.intents);
    const stateSnapshot = clonePrototypeFreeRecord(callRes.payload.stateSnapshot);

    const baseRev = instance.rev;
    const nextRev = instance.rev + 1;
    instance.rev = nextRev;
    instance.lastTree = validated.tree;
    instance.lastStateSnapshot = stateSnapshot;

    return {
      type: 'tree_patch',
      requestId: req.requestId,
      instanceId: req.instanceId,
      baseRev,
      rev: nextRev,
      ops,
      intents,
      stateSnapshot,
      ...(req.inputSeq !== undefined ? { inputSeq: req.inputSeq } : {}),
      ...(req.controlId !== undefined ? { controlId: req.controlId } : {}),
    };
  }

  private async handleHydrate(
    req: Extract<WorkerRequest, { type: 'hydrate' }>,
  ): Promise<WorkerResponse> {
    const instance = this.instances.get(req.instanceId);
    if (!instance) {
      return {
        type: 'error',
        requestId: req.requestId,
        instanceId: req.instanceId,
        rev: 0,
        code: 'INSTANCE_NOT_FOUND',
        message: `Widget instance "${req.instanceId}" is not mounted.`,
        recoverable: false,
      };
    }

    const hydrationHandle = instance.context.newString(JSON.stringify(req.hydration));
    let callRes: ReturnType<QuickJsSandboxEngine['callControllerMethod']>;
    try {
      callRes = this.callControllerMethod(
        instance,
        'hydrate',
        [hydrationHandle],
        this.updateCpuMs,
      );
    } finally {
      hydrationHandle.dispose();
    }

    if (!callRes.ok) {
      return {
        type: 'error',
        requestId: req.requestId,
        instanceId: req.instanceId,
        rev: instance.rev,
        code: callRes.code,
        message: callRes.message,
        recoverable: !callRes.fatal,
      };
    }

    const validated = validateVNodeTree(callRes.payload.tree);
    if (!validated.ok) {
      return {
        type: 'error',
        requestId: req.requestId,
        instanceId: req.instanceId,
        rev: instance.rev,
        code: validated.code,
        message: validated.message,
        recoverable: true,
      };
    }

    const ops = diffVNodes(instance.lastTree, validated.tree);
    const intents = validateUiIntents(callRes.payload.intents);
    const stateSnapshot = clonePrototypeFreeRecord(callRes.payload.stateSnapshot);

    const baseRev = instance.rev;
    const nextRev = instance.rev + 1;
    instance.rev = nextRev;
    instance.lastTree = validated.tree;
    instance.lastStateSnapshot = stateSnapshot;

    return {
      type: 'tree_patch',
      requestId: req.requestId,
      instanceId: req.instanceId,
      baseRev,
      rev: nextRev,
      ops,
      intents,
      stateSnapshot,
    };
  }

  private handleUnmount(req: Extract<WorkerRequest, { type: 'unmount' }>): WorkerResponse {
    const existing = this.instances.get(req.instanceId);
    if (existing) {
      this.disposeInstance(existing);
      this.instances.delete(req.instanceId);
    }
    return {
      type: 'tree_full',
      requestId: req.requestId,
      instanceId: req.instanceId,
      rev: 0,
      tree: null,
      intents: [],
      stateSnapshot: {},
    };
  }

  public dispose(): void {
    for (const instance of this.instances.values()) {
      this.disposeInstance(instance);
    }
    this.instances.clear();
  }
}
