// Pure-JS runtime bootstrap evaluated inside each fresh QuickJS JSContext.
// Exposes ONLY: h, Fragment, useState, useMemo, useReducer, dispatch, useHydration.
// Keyed hook state lives OUTSIDE the guest component closure so streaming `update_code`
// recompilations preserve user state (sliders, inputs, tabs, reducers).

import {
  ALLOWED_UI_INTENT_KINDS,
  ALLOWED_UI_PRIMITIVES,
  MAX_DEPTH,
  MAX_INTENTS_PER_CYCLE,
  MAX_VNODES,
} from '../lib/vdomProtocol';

export const QUICKJS_RUNTIME_EXPOSED_GLOBALS = [
  'h',
  'Fragment',
  'useState',
  'useMemo',
  'useReducer',
  'dispatch',
  'useHydration',
] as const;

/**
 * Generates the pure-JS bootstrap script evaluated once per fresh QuickJS JSContext.
 * Returns a private controller object handle (never attached to `globalThis`) with:
 * - `mountFactory(factoryFn, persistedStateJson, hydrationsJson)` -> JSON string
 * - `updateFactory(factoryFn)` -> JSON string
 * - `invokeEvent(handlerId, payloadJson)` -> JSON string
 * - `hydrate(hydrationJson)` -> JSON string
 * - `getStateSnapshot()` -> JSON string
 */
export function buildQuickJsUiRuntimeBootstrap(): string {
  const allowedTagsJson = JSON.stringify(Array.from(ALLOWED_UI_PRIMITIVES));
  const allowedIntentsJson = JSON.stringify(Array.from(ALLOWED_UI_INTENT_KINDS));

  return `(function () {
  "use strict";

  const ALLOWED_TAGS = Object.create(null);
  const _tags = ${allowedTagsJson};
  for (let i = 0; i < _tags.length; i += 1) {
    ALLOWED_TAGS[_tags[i]] = true;
  }

  const ALLOWED_INTENTS = Object.create(null);
  const _intents = ${allowedIntentsJson};
  for (let i = 0; i < _intents.length; i += 1) {
    ALLOWED_INTENTS[_intents[i]] = true;
  }

  const MAX_NODES = ${MAX_VNODES};
  const MAX_TREE_DEPTH = ${MAX_DEPTH};
  const MAX_INTENTS = ${MAX_INTENTS_PER_CYCLE};

  const BLOCKED_KEYS = Object.create(null);
  BLOCKED_KEYS["__proto__"] = true;
  BLOCKED_KEYS["constructor"] = true;
  BLOCKED_KEYS["prototype"] = true;

  const Fragment = Symbol.for("cognitrix.ui.Fragment");

  // Keyed hook store lives outside the compiled guest module closure so
  // streaming update_code recompilations never reset user-modified state.
  let hookStore = Object.create(null);
  let memoStore = Object.create(null);
  let hydrationStore = Object.create(null);

  let activeComponent = null;
  let activeHandlers = Object.create(null);
  let handlerIdByKey = Object.create(null);
  let nextHandlerSeq = 0;
  let handlerGeneration = 0;
  let handlerPrefix = "h_";
  let pendingIntents = [];
  let pendingUpdateRollback = null;

  // Per-render cursor state
  let rendering = false;
  let currentCompKey = "root";
  let currentHookIndex = 0;
  let stateDirty = false;

  function isBlocked(key) {
    return Boolean(BLOCKED_KEYS[key]) || (typeof key === "string" && key.startsWith("__"));
  }

  function cloneSafe(val, depth) {
    if (depth > 10) return null;
    if (val === null || val === undefined) return null;
    const t = typeof val;
    if (t === "boolean" || t === "string") return val;
    if (t === "number") return Number.isFinite(val) ? (Object.is(val, -0) ? 0 : val) : null;
    if (t === "function" || t === "symbol" || t === "bigint") return undefined;
    if (Array.isArray(val)) {
      const out = [];
      for (let i = 0; i < val.length; i += 1) {
        const c = cloneSafe(val[i], depth + 1);
        if (c !== undefined) out.push(c);
      }
      return out;
    }
    if (t === "object") {
      const out = Object.create(null);
      const keys = Object.keys(val);
      for (let i = 0; i < keys.length; i += 1) {
        const k = keys[i];
        if (isBlocked(k)) continue;
        const c = cloneSafe(val[k], depth + 1);
        if (c !== undefined) out[k] = c;
      }
      return out;
    }
    return undefined;
  }

  function h(type, props) {
    const children = [];
    for (let i = 2; i < arguments.length; i += 1) {
      children.push(arguments[i]);
    }
    return {
      __uiEl: true,
      type: type,
      props: props && typeof props === "object" ? props : null,
      children: children,
    };
  }

  function nextSlotKey() {
    if (!rendering) {
      throw new Error("Hooks can only be called during component render.");
    }
    const idx = currentHookIndex;
    currentHookIndex += 1;
    return currentCompKey + "#" + idx;
  }

  function useState(initialValue) {
    const slotKey = nextSlotKey();
    if (!Object.prototype.hasOwnProperty.call(hookStore, slotKey)) {
      const init = typeof initialValue === "function" ? initialValue() : initialValue;
      hookStore[slotKey] = { kind: "state", value: init };
    }
    const slot = hookStore[slotKey];
    const setState = function (next) {
      const prev = slot.value;
      const computed = typeof next === "function" ? next(prev) : next;
      if (!Object.is(prev, computed)) {
        slot.value = computed;
        stateDirty = true;
      }
    };
    return [slot.value, setState];
  }

  function useReducer(reducer, initialArg, init) {
    const slotKey = nextSlotKey();
    if (!Object.prototype.hasOwnProperty.call(hookStore, slotKey)) {
      const start = typeof init === "function" ? init(initialArg) : initialArg;
      hookStore[slotKey] = { kind: "reducer", value: start, reducer: reducer };
    } else {
      hookStore[slotKey].reducer = reducer;
    }
    const slot = hookStore[slotKey];
    const dispatchAction = function (action) {
      const prev = slot.value;
      const next = slot.reducer(prev, action);
      if (!Object.is(prev, next)) {
        slot.value = next;
        stateDirty = true;
      }
    };
    return [slot.value, dispatchAction];
  }

  function depsEqual(a, b) {
    if (!Array.isArray(a) || !Array.isArray(b) || a.length !== b.length) return false;
    for (let i = 0; i < a.length; i += 1) {
      if (!Object.is(a[i], b[i])) return false;
    }
    return true;
  }

  function useMemo(factory, deps) {
    const slotKey = nextSlotKey();
    const existing = memoStore[slotKey];
    if (existing && deps !== undefined && depsEqual(existing.deps, deps)) {
      return existing.value;
    }
    const value = factory();
    memoStore[slotKey] = {
      deps: Array.isArray(deps) ? deps.slice() : null,
      value: value,
    };
    return value;
  }

  function dispatch(intent) {
    if (!intent || typeof intent !== "object" || Array.isArray(intent)) return;
    const kind = intent.kind;
    if (typeof kind !== "string" || !ALLOWED_INTENTS[kind]) return;
    if (pendingIntents.length >= MAX_INTENTS) return;
    const payload = cloneSafe(intent.payload || {}, 0) || Object.create(null);
    pendingIntents.push({ kind: kind, payload: payload });
  }

  function useHydration(nodeId) {
    const id = String(nodeId == null ? "" : nodeId);
    const entry = hydrationStore[id];
    if (!entry) {
      return { nodeId: id, status: "pending" };
    }
    return cloneSafe(entry, 0);
  }

  function exportStateSnapshot() {
    const snap = Object.create(null);
    const keys = Object.keys(hookStore);
    for (let i = 0; i < keys.length; i += 1) {
      const k = keys[i];
      const slot = hookStore[k];
      if (!slot) continue;
      const safe = cloneSafe(slot.value, 0);
      if (safe !== undefined) {
        snap[k] = safe;
      }
    }
    return snap;
  }

  function renderTree(componentFn, baseHandlerIdByKey) {
    const baseIds = baseHandlerIdByKey || null;
    let nextHandlers = Object.create(null);
    let nextHandlerIdByKey = Object.create(null);
    let nodeCount = 0;

    function registerHandler(slotKey, fn) {
      let id = baseIds && baseIds[slotKey];
      if (typeof id !== "string" || nextHandlers[id] !== undefined) {
        id = handlerPrefix + nextHandlerSeq;
        nextHandlerSeq += 1;
      }
      nextHandlers[id] = fn;
      nextHandlerIdByKey[slotKey] = id;
      return id;
    }

    function normalizeChildren(rawList, parentNodePath, parentHandlerPath, depth) {
      const out = [];
      const seenKeys = Object.create(null);

      function pushList(list, nodePrefix, handlerPrefix) {
        const len = list.length;
        for (let i = 0; i < len; i += 1) {
          const item = list[i];
          if (item === null || item === undefined || typeof item === "boolean") {
            continue;
          }
          const nodeSeg = nodePrefix + "/" + i;
          const handlerSeg = handlerPrefix + "/" + len + ":" + i;
          if (Array.isArray(item)) {
            pushList(item, nodeSeg, handlerSeg);
            continue;
          }
          const converted = materialize(
            item,
            parentNodePath,
            nodeSeg,
            parentHandlerPath,
            handlerSeg,
            depth,
            seenKeys,
          );
          if (converted !== null) {
            out.push(converted);
          }
        }
      }

      pushList(rawList, "", "");
      return out;
    }

    function materialize(
      raw,
      parentNodePath,
      fallbackNodeSegment,
      parentHandlerPath,
      fallbackHandlerSegment,
      depth,
      seenKeys,
    ) {
      if (raw === null || raw === undefined || typeof raw === "boolean") {
        return null;
      }
      if (depth > MAX_TREE_DEPTH) {
        throw new Error("VNode tree depth exceeded " + MAX_TREE_DEPTH + ".");
      }
      nodeCount += 1;
      if (nodeCount > MAX_NODES) {
        throw new Error("VNode count exceeded " + MAX_NODES + ".");
      }

      if (typeof raw === "string" || typeof raw === "number") {
        return { kind: "text", text: String(raw) };
      }

      if (Array.isArray(raw)) {
        const children = normalizeChildren(
          raw,
          parentNodePath + fallbackNodeSegment,
          parentHandlerPath + fallbackHandlerSegment,
          depth + 1,
        );
        return { kind: "fragment", children: children };
      }

      if (typeof raw !== "object" || !raw.__uiEl) {
        return { kind: "text", text: String(raw) };
      }

      const rawProps = raw.props || null;
      const explicitKey =
        rawProps && rawProps.key !== undefined && rawProps.key !== null
          ? String(rawProps.key)
          : undefined;
      let nodePath;
      let handlerNodePath;
      if (explicitKey !== undefined) {
        const keyToken = "/k:" + JSON.stringify(explicitKey);
        if (seenKeys) {
          const dupCount = seenKeys[explicitKey] || 0;
          seenKeys[explicitKey] = dupCount + 1;
          const suffix = dupCount === 0 ? keyToken : keyToken + "~" + dupCount;
          nodePath = parentNodePath + suffix;
          handlerNodePath = parentHandlerPath + suffix;
        } else {
          nodePath = parentNodePath + keyToken;
          handlerNodePath = parentHandlerPath + keyToken;
        }
      } else {
        nodePath = parentNodePath + fallbackNodeSegment;
        handlerNodePath = parentHandlerPath + fallbackHandlerSegment;
      }

      if (raw.type === Fragment) {
        const children = normalizeChildren(raw.children || [], nodePath, handlerNodePath, depth + 1);
        const frag = { kind: "fragment", children: children };
        if (explicitKey !== undefined) frag.key = explicitKey;
        return frag;
      }

      if (typeof raw.type === "function") {
        const compProps = Object.create(null);
        if (rawProps) {
          const pKeys = Object.keys(rawProps);
          for (let i = 0; i < pKeys.length; i += 1) {
            const k = pKeys[i];
            if (isBlocked(k) || k === "key") continue;
            compProps[k] = rawProps[k];
          }
        }
        if (raw.children && raw.children.length > 0) {
          compProps.children = raw.children.length === 1 ? raw.children[0] : raw.children;
        }
        const compName =
          typeof raw.type.name === "string" && raw.type.name.length > 0 ? raw.type.name : "fn";
        const compPath = nodePath + "/$" + compName;
        const compHandlerPath = handlerNodePath + "/$" + compName;
        const prevKey = currentCompKey;
        const prevIdx = currentHookIndex;
        currentCompKey = compPath;
        currentHookIndex = 0;
        let rendered;
        try {
          rendered = raw.type(compProps);
        } finally {
          currentCompKey = prevKey;
          currentHookIndex = prevIdx;
        }
        const renderedNode = materialize(
          rendered,
          compPath,
          "",
          compHandlerPath,
          "",
          depth + 1,
          null,
        );
        if (explicitKey !== undefined && renderedNode !== null) {
          return { kind: "fragment", key: explicitKey, children: [renderedNode] };
        }
        return renderedNode;
      }

      if (typeof raw.type !== "string" || !ALLOWED_TAGS[raw.type]) {
        throw new Error("Disallowed UI primitive tag: " + String(raw.type));
      }

      const cleanProps = Object.create(null);
      const elementHandlers = Object.create(null);
      let hasHandlers = false;

      if (rawProps) {
        const pKeys = Object.keys(rawProps);
        for (let i = 0; i < pKeys.length; i += 1) {
          const k = pKeys[i];
          if (k === "key" || isBlocked(k)) continue;
          const v = rawProps[k];
          if (v === undefined) continue;
          if (typeof v === "function") {
            if (k.length > 2 && k.startsWith("on")) {
              elementHandlers[k] = registerHandler(
                handlerNodePath + "@" + raw.type + "#" + k,
                v,
              );
              hasHandlers = true;
            }
            continue;
          }
          if (raw.type === "Tabs" && k === "tabs" && Array.isArray(v)) {
            const cleanTabs = [];
            const seenTabIds = Object.create(null);
            for (let ti = 0; ti < v.length; ti += 1) {
              const rawTab = v[ti];
              if (typeof rawTab === "string") {
                seenTabIds[rawTab] = (seenTabIds[rawTab] || 0) + 1;
                cleanTabs.push(rawTab);
                continue;
              }
              if (!rawTab || typeof rawTab !== "object" || Array.isArray(rawTab)) continue;
              const rawId =
                typeof rawTab.id === "string" && rawTab.id.trim().length > 0
                  ? rawTab.id.trim()
                  : typeof rawTab.value === "string" && rawTab.value.trim().length > 0
                    ? rawTab.value.trim()
                    : "tab-" + ti;
              const tabDup = seenTabIds[rawId] || 0;
              seenTabIds[rawId] = tabDup + 1;
              const tabSegment =
                "/tab:" + JSON.stringify(rawId) + (tabDup === 0 ? "" : "~" + tabDup);
              const tabNodePath = nodePath + tabSegment;
              const tabHandlerPath = handlerNodePath + tabSegment;
              const cleanTab = Object.create(null);
              const tKeys = Object.keys(rawTab);
              for (let tki = 0; tki < tKeys.length; tki += 1) {
                const tk = tKeys[tki];
                if (isBlocked(tk)) continue;
                const tv = rawTab[tk];
                if (tv === undefined) continue;
                if (tk === "content") {
                  if (tv === null || typeof tv === "boolean") continue;
                  if (typeof tv === "string") {
                    cleanTab.content = tv;
                  } else if (typeof tv === "number") {
                    if (Number.isFinite(tv)) {
                      cleanTab.content = String(Object.is(tv, -0) ? 0 : tv);
                    }
                  } else if (Array.isArray(tv)) {
                    cleanTab.content = normalizeChildren(tv, tabNodePath, tabHandlerPath, depth + 1);
                  } else if (typeof tv === "object" && tv.__uiEl) {
                    const mat = materialize(
                      tv,
                      tabNodePath,
                      "/0",
                      tabHandlerPath,
                      "/0",
                      depth + 1,
                      null,
                    );
                    if (mat !== null) {
                      cleanTab.content = mat;
                    }
                  }
                  continue;
                }
                if (typeof tv === "function") continue;
                const clonedTv = cloneSafe(tv, 0);
                if (clonedTv !== undefined) {
                  cleanTab[tk] = clonedTv;
                }
              }
              cleanTabs.push(cleanTab);
            }
            cleanProps[k] = cleanTabs;
            continue;
          }
          const cloned = cloneSafe(v, 0);
          if (cloned !== undefined) {
            cleanProps[k] = cloned;
          }
        }
      }

      if (raw.type === "ActionBar" && rawProps) {
        const listKey = Array.isArray(rawProps.buttons)
          ? "buttons"
          : Array.isArray(rawProps.actions)
            ? "actions"
            : null;
        if (listKey !== null) {
          const rawButtons = rawProps[listKey];
          const seenBtnActions = Object.create(null);
          let validButtons = 0;
          for (let i = 0; i < rawButtons.length && validButtons < 6; i += 1) {
            const btn = rawButtons[i];
            if (!btn || typeof btn !== "object" || Array.isArray(btn)) continue;
            const lbl =
              typeof btn.label === "string"
                ? btn.label.trim()
                : typeof btn.label === "number" && Number.isFinite(btn.label)
                  ? String(btn.label)
                  : "";
            if (!lbl) continue;
            validButtons += 1;
            const hasActionName = typeof btn.action === "string" && btn.action.length > 0;
            let btnActionDup = 0;
            if (hasActionName) {
              btnActionDup = seenBtnActions[btn.action] || 0;
              seenBtnActions[btn.action] = btnActionDup + 1;
            }
            const cb =
              typeof btn.onClick === "function"
                ? btn.onClick
                : typeof btn.onAction === "function"
                  ? btn.onAction
                  : typeof btn.onPress === "function"
                    ? btn.onPress
                    : null;
            if (cb !== null) {
              const btnSlot = hasActionName
                ? (btnActionDup === 0
                    ? "onAction:" + JSON.stringify(btn.action)
                    : "onAction:" + JSON.stringify(btn.action) + "~" + btnActionDup)
                : "onAction" + i + "[" + rawButtons.length + "]";
              elementHandlers["onAction" + i] = registerHandler(
                handlerNodePath + "@ActionBar#" + btnSlot,
                cb,
              );
              hasHandlers = true;
            }
          }
        }
      }

      const children = normalizeChildren(raw.children || [], nodePath, handlerNodePath, depth + 1);
      const el = {
        kind: "element",
        tag: raw.type,
        props: cleanProps,
        children: children,
      };
      if (explicitKey !== undefined) el.key = explicitKey;
      if (hasHandlers) el.handlers = elementHandlers;
      return el;
    }

    let tree = null;
    let passes = 0;
    do {
      passes += 1;
      if (passes > 10) {
        throw new Error("Too many re-renders during a single cycle.");
      }
      stateDirty = false;
      nodeCount = 0;
      nextHandlers = Object.create(null);
      nextHandlerIdByKey = Object.create(null);
      currentCompKey = "root";
      currentHookIndex = 0;
      rendering = true;
      try {
        const rootOutput = componentFn();
        tree = materialize(rootOutput, "root", "", "root", "", 1, null);
      } finally {
        rendering = false;
      }
    } while (stateDirty);

    return { tree: tree, handlers: nextHandlers, handlerIdByKey: nextHandlerIdByKey };
  }

  function invokeFactory(factoryFn) {
    const comp = factoryFn(h, Fragment, useState, useMemo, useReducer, dispatch, useHydration);
    if (typeof comp !== "function") {
      throw new Error("UI module did not export a renderable component function.");
    }
    return comp;
  }

  function snapshotHookStore() {
    const entries = Object.create(null);
    const keys = Object.keys(hookStore);
    for (let i = 0; i < keys.length; i += 1) {
      const k = keys[i];
      const slot = hookStore[k];
      entries[k] = {
        slot: slot,
        kind: slot.kind,
        value: slot.value,
        reducer: slot.reducer,
      };
    }
    return { keys: keys, entries: entries };
  }

  function restoreHookStoreSnapshot(snapshot) {
    const restoredStore = Object.create(null);
    const keys = snapshot.keys;
    for (let i = 0; i < keys.length; i += 1) {
      const k = keys[i];
      const entry = snapshot.entries[k];
      entry.slot.kind = entry.kind;
      entry.slot.value = entry.value;
      if (entry.reducer !== undefined) {
        entry.slot.reducer = entry.reducer;
      } else {
        delete entry.slot.reducer;
      }
      restoredStore[k] = entry.slot;
    }
    hookStore = restoredStore;
  }

  const controller = {
    mountFactory: function (factoryFn, persistedStateJson, hydrationsJson, handlerGen) {
      hookStore = Object.create(null);
      memoStore = Object.create(null);
      hydrationStore = Object.create(null);
      activeHandlers = Object.create(null);
      handlerIdByKey = Object.create(null);
      nextHandlerSeq = 0;
      handlerGeneration =
        typeof handlerGen === "number" && Number.isSafeInteger(handlerGen) && handlerGen >= 0
          ? handlerGen
          : 0;
      handlerPrefix = handlerGeneration > 0 ? "h_g" + handlerGeneration + "_" : "h_";
      pendingIntents = [];
      pendingUpdateRollback = null;

      if (typeof persistedStateJson === "string" && persistedStateJson.length > 0) {
        const parsed = JSON.parse(persistedStateJson);
        if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
          const keys = Object.keys(parsed);
          for (let i = 0; i < keys.length; i += 1) {
            const k = keys[i];
            if (isBlocked(k)) continue;
            hookStore[k] = { kind: "state", value: cloneSafe(parsed[k], 0) };
          }
        }
      }

      if (typeof hydrationsJson === "string" && hydrationsJson.length > 0) {
        const parsedH = JSON.parse(hydrationsJson);
        if (parsedH && typeof parsedH === "object" && !Array.isArray(parsedH)) {
          const keys = Object.keys(parsedH);
          for (let i = 0; i < keys.length; i += 1) {
            const k = keys[i];
            if (isBlocked(k)) continue;
            hydrationStore[k] = cloneSafe(parsedH[k], 0);
          }
        }
      }

      const comp = invokeFactory(factoryFn);
      const rendered = renderTree(comp, Object.create(null));
      activeComponent = comp;
      activeHandlers = rendered.handlers;
      handlerIdByKey = rendered.handlerIdByKey;
      const intents = pendingIntents.slice();
      pendingIntents = [];
      return JSON.stringify({
        tree: rendered.tree,
        intents: intents,
        stateSnapshot: exportStateSnapshot(),
      });
    },

    updateFactory: function (factoryFn) {
      // Snapshot original component, handlers, handler identity map/counter, hook slot
      // identities/values, and memoStore so either a render throw or a post-render host
      // validation rejection rolls back cleanly.
      const prevComponent = activeComponent;
      const prevHandlers = activeHandlers;
      const prevHandlerIdByKey = handlerIdByKey;
      const prevNextHandlerSeq = nextHandlerSeq;
      const prevHookSnapshot = snapshotHookStore();
      const prevMemoStore = memoStore;
      pendingUpdateRollback = null;
      // Clear memo cache on code change so updated useMemo formulas recompute with preserved state
      memoStore = Object.create(null);
      pendingIntents = [];

      try {
        const comp = invokeFactory(factoryFn);
        // Empty baseHandlerIdByKey forces fresh monotonic handler IDs on every code update so
        // in-flight events from prior code revisions can never invoke newly replaced callbacks.
        const rendered = renderTree(comp, Object.create(null));
        activeComponent = comp;
        activeHandlers = rendered.handlers;
        handlerIdByKey = rendered.handlerIdByKey;
        pendingUpdateRollback = {
          prevComponent: prevComponent,
          prevHandlers: prevHandlers,
          prevHandlerIdByKey: prevHandlerIdByKey,
          prevNextHandlerSeq: prevNextHandlerSeq,
          prevHookSnapshot: prevHookSnapshot,
          prevMemoStore: prevMemoStore,
        };
        const intents = pendingIntents.slice();
        pendingIntents = [];
        return JSON.stringify({
          tree: rendered.tree,
          intents: intents,
          stateSnapshot: exportStateSnapshot(),
        });
      } catch (err) {
        // Roll back hookStore, activeComponent, activeHandlers, handler IDs & memoStore cleanly.
        restoreHookStoreSnapshot(prevHookSnapshot);
        activeComponent = prevComponent;
        activeHandlers = prevHandlers;
        handlerIdByKey = prevHandlerIdByKey;
        nextHandlerSeq = prevNextHandlerSeq;
        memoStore = prevMemoStore;
        pendingIntents = [];
        stateDirty = false;
        pendingUpdateRollback = null;
        throw err;
      }
    },

    commitUpdate: function () {
      pendingUpdateRollback = null;
      return "{}";
    },

    rollbackUpdate: function () {
      if (pendingUpdateRollback) {
        restoreHookStoreSnapshot(pendingUpdateRollback.prevHookSnapshot);
        activeComponent = pendingUpdateRollback.prevComponent;
        activeHandlers = pendingUpdateRollback.prevHandlers;
        handlerIdByKey = pendingUpdateRollback.prevHandlerIdByKey;
        nextHandlerSeq = pendingUpdateRollback.prevNextHandlerSeq;
        memoStore = pendingUpdateRollback.prevMemoStore;
        pendingUpdateRollback = null;
      }
      pendingIntents = [];
      stateDirty = false;
      return "{}";
    },

    invokeEvent: function (handlerId, payloadJson) {
      if (!activeComponent) {
        throw new Error("No active component mounted.");
      }
      const hid = String(handlerId);
      const fn = activeHandlers[hid];
      if (typeof fn !== "function") {
        const staleMatch = /^h_(?:g([0-9]+)_)?([0-9]+)$/.exec(hid);
        if (staleMatch !== null) {
          const rawGen = staleMatch[1];
          const rawSeq = staleMatch[2];
          const gen = rawGen === undefined ? 0 : Number(rawGen);
          const seq = Number(rawSeq);
          const validGen =
            rawGen === undefined ||
            (Number.isSafeInteger(gen) && String(gen) === rawGen && gen >= 0);
          const validSeq = Number.isSafeInteger(seq) && String(seq) === rawSeq && seq >= 0;
          if (
            validGen &&
            validSeq &&
            (gen < handlerGeneration || (gen === handlerGeneration && seq < nextHandlerSeq))
          ) {
            return JSON.stringify({
              stale: true,
              tree: null,
              intents: [],
              stateSnapshot: exportStateSnapshot(),
            });
          }
        }
        throw new Error("Unknown event handler: " + hid);
      }
      pendingIntents = [];
      stateDirty = false;
      const payload =
        typeof payloadJson === "string" && payloadJson.length > 0
          ? JSON.parse(payloadJson)
          : undefined;
      fn(payload);
      const rendered = renderTree(activeComponent, handlerIdByKey);
      activeHandlers = rendered.handlers;
      handlerIdByKey = rendered.handlerIdByKey;
      const intents = pendingIntents.slice();
      pendingIntents = [];
      return JSON.stringify({
        tree: rendered.tree,
        intents: intents,
        stateSnapshot: exportStateSnapshot(),
      });
    },

    hydrate: function (hydrationJson) {
      if (!activeComponent) {
        throw new Error("No active component mounted.");
      }
      const payload = JSON.parse(hydrationJson);
      if (payload && typeof payload === "object" && typeof payload.nodeId === "string") {
        hydrationStore[payload.nodeId] = cloneSafe(payload, 0);
      }
      pendingIntents = [];
      const rendered = renderTree(activeComponent, handlerIdByKey);
      activeHandlers = rendered.handlers;
      handlerIdByKey = rendered.handlerIdByKey;
      const intents = pendingIntents.slice();
      pendingIntents = [];
      return JSON.stringify({
        tree: rendered.tree,
        intents: intents,
        stateSnapshot: exportStateSnapshot(),
      });
    },

    getStateSnapshot: function () {
      return JSON.stringify(exportStateSnapshot());
    },
  };

  // Expose ONLY the 7 sandboxed UI runtime primitives on globalThis (read-only)
  const exposed = {
    h: h,
    Fragment: Fragment,
    useState: useState,
    useMemo: useMemo,
    useReducer: useReducer,
    dispatch: dispatch,
    useHydration: useHydration,
  };
  const exposedKeys = Object.keys(exposed);
  for (let i = 0; i < exposedKeys.length; i += 1) {
    const k = exposedKeys[i];
    Object.defineProperty(globalThis, k, {
      value: exposed[k],
      writable: false,
      enumerable: true,
      configurable: false,
    });
  }

  // Capture Function, AsyncFunction, GeneratorFunction, and AsyncGeneratorFunction
  // prototypes before removing globalThis.Function.
  const fnProto = Function.prototype;
  const asyncFnProto = Object.getPrototypeOf(async function () {});
  const genFnProto = Object.getPrototypeOf(function* () {});
  const asyncGenFnProto = Object.getPrototypeOf(async function* () {});

  // Strip dynamic code execution entrypoints inside the guest context
  try {
    delete globalThis.eval;
  } catch (_) {}
  try {
    delete globalThis.Function;
  } catch (_) {}

  const fnProtos = [fnProto, asyncFnProto, genFnProto, asyncGenFnProto];
  for (let i = 0; i < fnProtos.length; i += 1) {
    try {
      if (fnProtos[i]) {
        Object.defineProperty(fnProtos[i], "constructor", {
          value: undefined,
          writable: false,
          enumerable: false,
          configurable: false,
        });
      }
    } catch (_) {}
  }

  // Freeze built-in prototypes inside the guest JSContext to stop prototype pollution
  const toFreeze = [
    Object.prototype,
    Array.prototype,
    fnProto,
    asyncFnProto,
    genFnProto,
    asyncGenFnProto,
    String.prototype,
    Number.prototype,
    Boolean.prototype,
    RegExp.prototype,
    Date.prototype,
    Error.prototype,
    TypeError.prototype,
    RangeError.prototype,
    SyntaxError.prototype,
    Map.prototype,
    Set.prototype,
    Promise.prototype,
    Math,
    JSON,
  ];
  for (let i = 0; i < toFreeze.length; i += 1) {
    try {
      if (toFreeze[i]) Object.freeze(toFreeze[i]);
    } catch (_) {}
  }

  return controller;
})();`;
}
