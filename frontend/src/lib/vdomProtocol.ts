// Canonical VDOM node types, host-worker protocol, tree validation, and diff/patch
// primitives for the Cognitrix Intelligent UI Phase 2 streaming runtime.

export const ALLOWED_UI_PRIMITIVES = [
  'Stack',
  'Grid',
  'Tabs',
  'Metric',
  'Chart',
  'Table',
  'Diff',
  'Code',
  'Callout',
  'Progress',
  'Slider',
  'Toggle',
  'Select',
  'Input',
  'ActionBar',
  'Embed',
  'ArtifactImage',
  'FilePreview',
] as const;

export type UiPrimitiveTag = (typeof ALLOWED_UI_PRIMITIVES)[number];

export const ALLOWED_UI_PRIMITIVES_SET: ReadonlySet<string> = new Set<string>(ALLOWED_UI_PRIMITIVES);

export const MAX_VNODES = 300;
export const MAX_DEPTH = 12;
export const MAX_TEXT_BYTES = 64_000;
export const WORKER_MEMORY_LIMIT_BYTES = 16 * 1024 * 1024;
export const WORKER_STACK_SIZE_BYTES = 512 * 1024;
export const MOUNT_CPU_MS = 150;
export const EVENT_CPU_MS = 50;
export const UPDATE_CPU_MS = 40;
export const RPC_WATCHDOG_MS = 500;

export const MAX_IMAGE_DATA_URL_BYTES = 1_048_576; // 1 MB
export const MAX_LINK_URL_LENGTH = 2_000;
export const MAX_INTENTS_PER_CYCLE = 16;

export const FORBIDDEN_PROPS: ReadonlySet<string> = new Set([
  'style',
  'className',
  'class',
  'dangerouslySetInnerHTML',
  'innerHTML',
  'outerHTML',
  'id',
  'name',
  'form',
  'srcDoc',
  'srcdoc',
  '__proto__',
  'constructor',
  'prototype',
]);

const FORBIDDEN_PROPS_LOWER: ReadonlySet<string> = new Set(
  Array.from(FORBIDDEN_PROPS, (prop) => prop.toLowerCase()),
);

const BLOCKED_OBJECT_KEYS: ReadonlySet<string> = new Set([
  '__proto__',
  'constructor',
  'prototype',
]);

export interface VElementNode {
  kind: 'element';
  tag: UiPrimitiveTag;
  key?: string;
  props: Record<string, unknown>;
  handlers?: Record<string, string>;
  children: VNode[];
}

export interface VTextNode {
  kind: 'text';
  text: string;
}

export interface VFragmentNode {
  kind: 'fragment';
  key?: string;
  children: VNode[];
}

export type VNode = VElementNode | VTextNode | VFragmentNode;

export type UiIntentKind = 'send_action' | 'open_stage' | 'copy' | 'download';

export const ALLOWED_UI_INTENT_KINDS: ReadonlySet<string> = new Set<UiIntentKind>([
  'send_action',
  'open_stage',
  'copy',
  'download',
]);

export interface UiIntent {
  kind: UiIntentKind;
  payload: Record<string, unknown>;
}

export interface HydrationPayload {
  nodeId: string;
  status: 'pending' | 'ready' | 'error';
  data?: Record<string, unknown>;
  error?: string;
}

export type PatchOp =
  | { op: 'replace'; path: number[]; node: VNode | null }
  | {
      op: 'props';
      path: number[];
      set: Record<string, unknown>;
      remove: string[];
      handlers?: Record<string, string> | null;
    }
  | { op: 'text'; path: number[]; text: string }
  | { op: 'insert'; path: number[]; index: number; node: VNode }
  | { op: 'remove'; path: number[]; index: number }
  | { op: 'children'; path: number[]; children: VNode[] };

export type WorkerRequest =
  | {
      type: 'init_wasm';
      requestId: string;
      instanceId: string;
      wasmModule: WebAssembly.Module;
    }
  | {
      type: 'mount';
      requestId: string;
      instanceId: string;
      code: string;
      rev?: number;
      persistedState?: Record<string, unknown>;
      hydrations?: Record<string, HydrationPayload>;
      handlerGeneration?: number;
    }
  | {
      type: 'update_code';
      requestId: string;
      instanceId: string;
      code: string;
      rev: number;
    }
  | {
      type: 'event';
      requestId: string;
      instanceId: string;
      handlerId: string;
      payload?: unknown;
      inputSeq?: number;
      controlId?: string;
    }
  | {
      type: 'hydrate';
      requestId: string;
      instanceId: string;
      hydration: HydrationPayload;
    }
  | {
      type: 'unmount';
      requestId: string;
      instanceId: string;
    };

export interface UiEventMeta {
  controlId?: string;
  inputSeq?: number;
}

export type WorkerResponse =
  | {
      type: 'wasm_ready';
      requestId: string;
      instanceId: string;
    }
  | {
      type: 'tree_full';
      requestId: string;
      instanceId: string;
      rev: number;
      tree: VNode | null;
      intents: UiIntent[];
      stateSnapshot: Record<string, unknown>;
      inputSeq?: number;
      controlId?: string;
    }
  | {
      type: 'tree_patch';
      requestId: string;
      instanceId: string;
      baseRev: number;
      rev: number;
      ops: PatchOp[];
      intents: UiIntent[];
      stateSnapshot: Record<string, unknown>;
      inputSeq?: number;
      controlId?: string;
    }
  | {
      type: 'error';
      requestId: string;
      instanceId: string;
      rev: number;
      code: string;
      message: string;
      recoverable: boolean;
    };

export interface VNodeTreeStats {
  nodeCount: number;
  maxDepth: number;
  textBytes: number;
}

export type ValidateVNodeTreeResult =
  | { ok: true; tree: VNode | null; stats: VNodeTreeStats }
  | { ok: false; code: string; message: string };

const utf8Encoder = typeof TextEncoder !== 'undefined' ? new TextEncoder() : null;

function utf8ByteLength(value: string): number {
  if (utf8Encoder) return utf8Encoder.encode(value).byteLength;
  let bytes = 0;
  for (let i = 0; i < value.length; i += 1) {
    const code = value.charCodeAt(i);
    if (code < 0x80) bytes += 1;
    else if (code < 0x800) bytes += 2;
    else if (code >= 0xd800 && code <= 0xdbff && i + 1 < value.length) {
      bytes += 4;
      i += 1;
    } else {
      bytes += 3;
    }
  }
  return bytes;
}

function hasControlChars(value: string): boolean {
  for (let i = 0; i < value.length; i += 1) {
    const code = value.charCodeAt(i);
    if (code <= 0x1f || code === 0x7f) return true;
  }
  return false;
}

function hasWhitespace(value: string): boolean {
  for (let i = 0; i < value.length; i += 1) {
    const code = value.charCodeAt(i);
    if (code === 0x20 || code === 0x09 || code === 0x0a || code === 0x0d || code === 0x0c || code === 0x0b) {
      return true;
    }
  }
  return false;
}

export function isBlockedObjectKey(key: string): boolean {
  return BLOCKED_OBJECT_KEYS.has(key) || key.startsWith('__');
}

export function isUiPrimitiveTag(tag: unknown): tag is UiPrimitiveTag {
  return typeof tag === 'string' && ALLOWED_UI_PRIMITIVES_SET.has(tag);
}

/** Checks whether a prop key (and optional value) is forbidden on a VElementNode. */
export function isForbiddenProp(key: string, value?: unknown): boolean {
  if (isBlockedObjectKey(key)) return true;
  const lower = key.toLowerCase();
  if (FORBIDDEN_PROPS.has(key) || FORBIDDEN_PROPS_LOWER.has(lower)) return true;
  if (lower.startsWith('data-')) return true;
  // Reject any inline string `on*` event attribute (and any `on*` prop inside `props`
  // when its value is a string; interactive handlers must live in `node.handlers`).
  if (lower.length > 2 && lower.startsWith('on')) {
    const third = key.charCodeAt(2);
    const isAlpha = (third >= 65 && third <= 90) || (third >= 97 && third <= 122);
    if (isAlpha && (typeof value === 'string' || value === undefined)) {
      return true;
    }
  }
  return false;
}

const DATA_IMAGE_RE = /^data:image\/(png|jpeg|gif|webp);base64,[A-Za-z0-9+/=]+$/;
const SAFE_API_MEDIA_RE = /^\/api\/v1\/(artifacts|files)\//;
const SAFE_HANDLER_NAME_RE = /^on[A-Z][A-Za-z0-9]*$/;
const SAFE_HANDLER_ID_RE = /^h_(?:g[0-9]+_)?[0-9]+$/;

/** Validates link URLs (http/https or safe same-origin relative path). */
export function isSafeUiLinkUrl(raw: string): boolean {
  const url = raw.trim();
  if (
    !url ||
    url.length > MAX_LINK_URL_LENGTH ||
    hasControlChars(url) ||
    hasWhitespace(url) ||
    url.includes('\\')
  ) {
    return false;
  }
  if (url.startsWith('/')) {
    return !url.startsWith('//') && !url.startsWith('/\\');
  }
  const lower = url.toLowerCase();
  if (!lower.startsWith('https://') && !lower.startsWith('http://')) {
    return false;
  }
  try {
    const parsed = new URL(url);
    return (parsed.protocol === 'http:' || parsed.protocol === 'https:') && Boolean(parsed.hostname);
  } catch {
    return false;
  }
}

/** Validates image/media URLs: only base64 raster data URLs (<=1MB) or same-origin artifact/file API paths. */
export function isSafeUiMediaUrl(raw: string): boolean {
  const url = raw.trim();
  if (!url || hasControlChars(url) || hasWhitespace(url) || url.includes('\\')) {
    return false;
  }
  if (url.toLowerCase().startsWith('data:')) {
    return url.length <= MAX_IMAGE_DATA_URL_BYTES && DATA_IMAGE_RE.test(url);
  }
  if (!url.startsWith('/') || url.includes('//') || !SAFE_API_MEDIA_RE.test(url)) {
    return false;
  }
  const pathOnly = url.split(/[?#]/)[0];
  if (!SAFE_API_MEDIA_RE.test(pathOnly)) return false;
  let decoded = pathOnly;
  for (let round = 0; round < 5; round += 1) {
    if (decoded.includes('//') || decoded.includes('\\') || hasControlChars(decoded)) {
      return false;
    }
    if (decoded.split('/').some((seg) => seg === '..')) return false;
    let next: string;
    try {
      next = decodeURIComponent(decoded);
    } catch {
      return false;
    }
    if (next === decoded) break;
    decoded = next;
  }
  return !decoded.includes('//') && !decoded.includes('\\') && !hasControlChars(decoded) && !decoded.split('/').some((seg) => seg === '..');
}

const LINK_URL_KEYS_LOWER: ReadonlySet<string> = new Set([
  'href',
  'url',
  'actionurl',
  'downloadurl',
]);
const MEDIA_URL_KEYS_LOWER: ReadonlySet<string> = new Set([
  'src',
  'imageurl',
  'thumbnailurl',
  'poster',
  'previewurl',
]);

function isMediaTag(tag: UiPrimitiveTag): boolean {
  return tag === 'ArtifactImage' || tag === 'FilePreview';
}

/** Sanitizes URL-bearing props explicitly at the VElementNode boundary without mutating arbitrary nested data records. */
function sanitizeVElementPropsUrls(tag: UiPrimitiveTag, props: Record<string, unknown>): void {
  const mediaTag = isMediaTag(tag);
  for (const key of Object.keys(props)) {
    const val = props[key];
    if (typeof val !== 'string') continue;
    const lower = key.toLowerCase();
    if (MEDIA_URL_KEYS_LOWER.has(lower) || (mediaTag && (lower === 'url' || lower === 'downloadurl'))) {
      if (!isSafeUiMediaUrl(val)) {
        delete props[key];
      }
    } else if (LINK_URL_KEYS_LOWER.has(lower)) {
      if (!isSafeUiLinkUrl(val)) {
        delete props[key];
      }
    }
  }

  if (tag === 'ActionBar') {
    for (const listKey of ['actions', 'buttons'] as const) {
      const list = props[listKey];
      if (!Array.isArray(list)) continue;
      for (let i = 0; i < list.length; i += 1) {
        const entry = list[i];
        if (!entry || typeof entry !== 'object' || Array.isArray(entry)) continue;
        const entryRec = entry as Record<string, unknown>;
        for (const k of Object.keys(entryRec)) {
          if (typeof entryRec[k] === 'string' && LINK_URL_KEYS_LOWER.has(k.toLowerCase())) {
            if (!isSafeUiLinkUrl(entryRec[k] as string)) {
              delete entryRec[k];
            }
          }
        }
      }
    }
  }
}

/** Creates a prototype-free record object (`Object.create(null)`). */
export function createNullProtoRecord<T = unknown>(): Record<string, T> {
  return Object.create(null) as Record<string, T>;
}

const MAX_VALUE_DEPTH = 10;

interface TextBudget {
  bytes: number;
}

function addTextBytes(budget: TextBudget, text: string): boolean {
  budget.bytes += utf8ByteLength(text);
  return budget.bytes <= MAX_TEXT_BYTES;
}

/** Prototype-free recursive clone for JSON-like values, enforcing depth, text byte, and dangerous key limits. */
function cloneSafeValue(
  value: unknown,
  budget: TextBudget,
  depth: number,
): { ok: true; value: unknown; omit?: boolean } | { ok: false; code: string; message: string } {
  if (depth > MAX_VALUE_DEPTH) {
    return { ok: false, code: 'MAX_PROP_DEPTH_EXCEEDED', message: 'Prop value nesting exceeds limit.' };
  }
  if (value === null || value === undefined) {
    return { ok: true, value: value ?? null };
  }
  if (typeof value === 'boolean') {
    return { ok: true, value };
  }
  if (typeof value === 'number') {
    return { ok: true, value: Number.isFinite(value) ? (Object.is(value, -0) ? 0 : value) : null };
  }
  if (typeof value === 'string') {
    if (!addTextBytes(budget, value)) {
      return {
        ok: false,
        code: 'MAX_TEXT_BYTES_EXCEEDED',
        message: `Tree text size exceeded ${MAX_TEXT_BYTES} bytes.`,
      };
    }
    return { ok: true, value };
  }
  if (typeof value === 'function' || typeof value === 'symbol' || typeof value === 'bigint') {
    return { ok: true, value: undefined, omit: true };
  }
  if (Array.isArray(value)) {
    const out: unknown[] = [];
    for (let i = 0; i < value.length; i += 1) {
      const cloned = cloneSafeValue(value[i], budget, depth + 1);
      if (!cloned.ok) return cloned;
      if (!cloned.omit) out.push(cloned.value);
    }
    return { ok: true, value: out };
  }
  if (typeof value === 'object') {
    const out = createNullProtoRecord();
    for (const key of Object.keys(value as Record<string, unknown>)) {
      if (isBlockedObjectKey(key)) continue;
      const lowerKey = key.toLowerCase();
      if (lowerKey === 'dangerouslysetinnerhtml' || lowerKey === 'innerhtml' || lowerKey === 'outerhtml' || lowerKey === 'srcdoc') {
        continue;
      }
      const rawProp = (value as Record<string, unknown>)[key];
      if (rawProp === undefined) continue;
      const cloned = cloneSafeValue(rawProp, budget, depth + 1);
      if (!cloned.ok) return cloned;
      if (!cloned.omit) {
        out[key] = cloned.value;
      }
    }
    return { ok: true, value: out };
  }
  return { ok: true, value: undefined, omit: true };
}

/** Prototype-free clone for arbitrary JSON-like records (state snapshots, intent payloads, hydrations). */
export function clonePrototypeFreeRecord(raw: unknown): Record<string, unknown> {
  const out = createNullProtoRecord();
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return out;
  const budget: TextBudget = { bytes: 0 };
  for (const key of Object.keys(raw as Record<string, unknown>)) {
    if (isBlockedObjectKey(key)) continue;
    const val = (raw as Record<string, unknown>)[key];
    if (val === undefined) continue;
    const cloned = cloneSafeValue(val, budget, 0);
    if (cloned.ok && !cloned.omit) {
      out[key] = cloned.value;
    }
  }
  return out;
}

/** Validates and sanitizes an array of UI intents emitted by the guest runtime. */
export function validateUiIntents(raw: unknown): UiIntent[] {
  if (!Array.isArray(raw)) return [];
  const out: UiIntent[] = [];
  for (let i = 0; i < raw.length && out.length < MAX_INTENTS_PER_CYCLE; i += 1) {
    const item = raw[i];
    if (!item || typeof item !== 'object' || Array.isArray(item)) continue;
    const rec = item as Record<string, unknown>;
    const kind = rec.kind;
    if (typeof kind !== 'string' || !ALLOWED_UI_INTENT_KINDS.has(kind)) continue;
    const payload = clonePrototypeFreeRecord(rec.payload);
    // Validate URL fields inside intent payloads if present
    for (const key of Object.keys(payload)) {
      if (LINK_URL_KEYS_LOWER.has(key.toLowerCase()) && typeof payload[key] === 'string') {
        if (!isSafeUiLinkUrl(payload[key] as string)) {
          delete payload[key];
        }
      }
    }
    out.push({ kind: kind as UiIntentKind, payload });
  }
  return out;
}

/**
 * Validates a VNode tree against the Cognitrix Phase 2 security & resource policy:
 * - Closed primitive allowlist (`ALLOWED_UI_PRIMITIVES`)
 * - Caps: `MAX_VNODES = 300`, `MAX_DEPTH = 12`, `MAX_TEXT_BYTES = 64_000`
 * - Strips forbidden props (`FORBIDDEN_PROPS`, `data-*`, string `on*`, blocked keys)
 * - Prototype-free cloning (`Object.create(null)` for props/handlers/nested records)
 * - URL safety on link and media props
 */
export function validateVNodeTree(raw: unknown): ValidateVNodeTreeResult {
  if (raw === null || raw === undefined) {
    return { ok: true, tree: null, stats: { nodeCount: 0, maxDepth: 0, textBytes: 0 } };
  }

  let nodeCount = 0;
  let maxDepth = 0;
  const textBudget: TextBudget = { bytes: 0 };

  function walk(node: unknown, depth: number): { ok: true; node: VNode } | { ok: false; code: string; message: string } {
    if (depth > MAX_DEPTH) {
      return {
        ok: false,
        code: 'MAX_DEPTH_EXCEEDED',
        message: `VNode tree depth exceeded ${MAX_DEPTH}.`,
      };
    }
    nodeCount += 1;
    if (nodeCount > MAX_VNODES) {
      return {
        ok: false,
        code: 'MAX_VNODES_EXCEEDED',
        message: `VNode count exceeded ${MAX_VNODES}.`,
      };
    }
    if (depth > maxDepth) maxDepth = depth;

    if (!node || typeof node !== 'object' || Array.isArray(node)) {
      return { ok: false, code: 'INVALID_VNODE', message: 'Expected a VNode object.' };
    }

    const rec = node as Record<string, unknown>;
    const kind = rec.kind;

    if (kind === 'text') {
      const text = typeof rec.text === 'string' ? rec.text : String(rec.text ?? '');
      if (!addTextBytes(textBudget, text)) {
        return {
          ok: false,
          code: 'MAX_TEXT_BYTES_EXCEEDED',
          message: `Tree text size exceeded ${MAX_TEXT_BYTES} bytes.`,
        };
      }
      return { ok: true, node: { kind: 'text', text } };
    }

    if (kind === 'fragment') {
      const rawChildren = Array.isArray(rec.children) ? rec.children : [];
      const children: VNode[] = [];
      for (let i = 0; i < rawChildren.length; i += 1) {
        const res = walk(rawChildren[i], depth + 1);
        if (!res.ok) return res;
        children.push(res.node);
      }
      const key = typeof rec.key === 'string' && rec.key.length > 0 ? rec.key : undefined;
      const frag: VFragmentNode = key !== undefined ? { kind: 'fragment', key, children } : { kind: 'fragment', children };
      return { ok: true, node: frag };
    }

    if (kind === 'element') {
      const tag = rec.tag;
      if (!isUiPrimitiveTag(tag)) {
        return {
          ok: false,
          code: 'DISALLOWED_TAG',
          message: `Disallowed UI primitive tag: ${String(tag)}`,
        };
      }

      const props = createNullProtoRecord();
      if (rec.props && typeof rec.props === 'object' && !Array.isArray(rec.props)) {
        const rawProps = rec.props as Record<string, unknown>;
        for (const propKey of Object.keys(rawProps)) {
          const propVal = rawProps[propKey];
          if (propVal === undefined) continue;
          if (isForbiddenProp(propKey, propVal)) continue;
          // Reject any non-handler `on*` keys in `props` (handlers belong in `node.handlers`)
          const lowerPropKey = propKey.toLowerCase();
          if (lowerPropKey.length > 2 && lowerPropKey.startsWith('on') && typeof propVal === 'string') {
            continue;
          }
          if (tag === 'Tabs' && propKey === 'tabs' && Array.isArray(propVal)) {
            const validatedTabs: unknown[] = [];
            for (let ti = 0; ti < propVal.length; ti += 1) {
              const rawTab = propVal[ti];
              if (typeof rawTab === 'string') {
                const clonedStr = cloneSafeValue(rawTab, textBudget, 1);
                if (!clonedStr.ok) return clonedStr;
                if (!clonedStr.omit) validatedTabs.push(clonedStr.value);
                continue;
              }
              if (!rawTab || typeof rawTab !== 'object' || Array.isArray(rawTab)) continue;
              const rawTabRec = rawTab as Record<string, unknown>;
              const cleanTab = createNullProtoRecord();
              for (const tk of Object.keys(rawTabRec)) {
                if (isBlockedObjectKey(tk)) continue;
                const lowerTk = tk.toLowerCase();
                if (
                  lowerTk === 'dangerouslysetinnerhtml' ||
                  lowerTk === 'innerhtml' ||
                  lowerTk === 'outerhtml' ||
                  lowerTk === 'srcdoc'
                ) {
                  continue;
                }
                const tv = rawTabRec[tk];
                if (tv === undefined) continue;
                if (tk === 'content') {
                  if (tv === null || typeof tv === 'boolean') continue;
                  if (typeof tv === 'string') {
                    const clonedContentStr = cloneSafeValue(tv, textBudget, 1);
                    if (!clonedContentStr.ok) return clonedContentStr;
                    if (!clonedContentStr.omit) cleanTab.content = clonedContentStr.value;
                  } else if (Array.isArray(tv)) {
                    const validatedContent: VNode[] = [];
                    for (let ci = 0; ci < tv.length; ci += 1) {
                      const walked = walk(tv[ci], depth + 1);
                      if (!walked.ok) return walked;
                      validatedContent.push(walked.node);
                    }
                    cleanTab.content = validatedContent;
                  } else if (typeof tv === 'object' && 'kind' in tv) {
                    const walked = walk(tv, depth + 1);
                    if (!walked.ok) return walked;
                    cleanTab.content = walked.node;
                  }
                  continue;
                }
                const clonedTv = cloneSafeValue(tv, textBudget, 1);
                if (!clonedTv.ok) return clonedTv;
                if (!clonedTv.omit) {
                  cleanTab[tk] = clonedTv.value;
                }
              }
              validatedTabs.push(cleanTab);
            }
            props[propKey] = validatedTabs;
            continue;
          }
          const cloned = cloneSafeValue(propVal, textBudget, 0);
          if (!cloned.ok) return cloned;
          if (!cloned.omit) {
            props[propKey] = cloned.value;
          }
        }

        sanitizeVElementPropsUrls(tag, props);

        // For media hydration primitives ONLY (`ArtifactImage` / `FilePreview`), normalize
        // a non-empty string `id` into `props.nodeId` when no explicit hydration ID prop
        // (`nodeId`, `artifactId`, `fileId`) is already set. `id` itself stays stripped.
        if (isMediaTag(tag)) {
          const hasHydrationId =
            (typeof props.nodeId === 'string' && props.nodeId.trim().length > 0) ||
            (typeof props.artifactId === 'string' && props.artifactId.trim().length > 0) ||
            (typeof props.fileId === 'string' && props.fileId.trim().length > 0);
          if (!hasHydrationId && typeof rawProps.id === 'string' && rawProps.id.trim().length > 0) {
            const clonedId = cloneSafeValue(rawProps.id.trim(), textBudget, 0);
            if (!clonedId.ok) return clonedId;
            if (!clonedId.omit) {
              props.nodeId = clonedId.value;
            }
          }
        }
      }

      let handlers: Record<string, string> | undefined;
      if (rec.handlers && typeof rec.handlers === 'object' && !Array.isArray(rec.handlers)) {
        const rawHandlers = rec.handlers as Record<string, unknown>;
        const cleanHandlers = createNullProtoRecord<string>();
        let hasAny = false;
        for (const hKey of Object.keys(rawHandlers)) {
          if (isBlockedObjectKey(hKey) || !SAFE_HANDLER_NAME_RE.test(hKey)) continue;
          const hVal = rawHandlers[hKey];
          if (typeof hVal === 'string' && SAFE_HANDLER_ID_RE.test(hVal)) {
            cleanHandlers[hKey] = hVal;
            hasAny = true;
          }
        }
        if (hasAny) handlers = cleanHandlers;
      }

      const rawChildren = Array.isArray(rec.children) ? rec.children : [];
      const children: VNode[] = [];
      for (let i = 0; i < rawChildren.length; i += 1) {
        const res = walk(rawChildren[i], depth + 1);
        if (!res.ok) return res;
        children.push(res.node);
      }

      const key = typeof rec.key === 'string' && rec.key.length > 0 ? rec.key : undefined;
      const el: VElementNode = {
        kind: 'element',
        tag,
        ...(key !== undefined ? { key } : {}),
        props,
        ...(handlers !== undefined ? { handlers } : {}),
        children,
      };
      return { ok: true, node: el };
    }

    return { ok: false, code: 'INVALID_VNODE', message: `Unknown VNode kind: ${String(kind)}` };
  }

  const rootResult = walk(raw, 1);
  if (!rootResult.ok) return rootResult;
  return {
    ok: true,
    tree: rootResult.node,
    stats: { nodeCount, maxDepth, textBytes: textBudget.bytes },
  };
}

function deepEqual(a: unknown, b: unknown): boolean {
  if (Object.is(a, b)) return true;
  if (typeof a !== typeof b || a === null || b === null) return false;
  if (Array.isArray(a) || Array.isArray(b)) {
    if (!Array.isArray(a) || !Array.isArray(b) || a.length !== b.length) return false;
    for (let i = 0; i < a.length; i += 1) {
      if (!deepEqual(a[i], b[i])) return false;
    }
    return true;
  }
  if (typeof a === 'object' && typeof b === 'object') {
    const aKeys = Object.keys(a as Record<string, unknown>);
    const bKeys = Object.keys(b as Record<string, unknown>);
    if (aKeys.length !== bKeys.length) return false;
    for (let i = 0; i < aKeys.length; i += 1) {
      const k = aKeys[i];
      if (!Object.prototype.hasOwnProperty.call(b, k)) return false;
      if (!deepEqual((a as Record<string, unknown>)[k], (b as Record<string, unknown>)[k])) return false;
    }
    return true;
  }
  return false;
}

function cloneNode(node: VNode): VNode {
  if (node.kind === 'text') {
    return { kind: 'text', text: node.text };
  }
  if (node.kind === 'fragment') {
    return {
      kind: 'fragment',
      ...(node.key !== undefined ? { key: node.key } : {}),
      children: node.children.map(cloneNode),
    };
  }
  const props = createNullProtoRecord();
  for (const k of Object.keys(node.props)) {
    props[k] = clonePlainValue(node.props[k]);
  }
  let handlers: Record<string, string> | undefined;
  if (node.handlers) {
    handlers = createNullProtoRecord<string>();
    for (const k of Object.keys(node.handlers)) {
      handlers[k] = node.handlers[k];
    }
  }
  return {
    kind: 'element',
    tag: node.tag,
    ...(node.key !== undefined ? { key: node.key } : {}),
    props,
    ...(handlers !== undefined ? { handlers } : {}),
    children: node.children.map(cloneNode),
  };
}

function clonePlainValue(val: unknown): unknown {
  if (val === null || val === undefined || typeof val !== 'object') return val;
  if (Array.isArray(val)) return val.map(clonePlainValue);
  const out = createNullProtoRecord();
  for (const k of Object.keys(val as Record<string, unknown>)) {
    if (isBlockedObjectKey(k)) continue;
    out[k] = clonePlainValue((val as Record<string, unknown>)[k]);
  }
  return out;
}

function nodeKey(node: VNode): string | undefined {
  return node.kind === 'text' ? undefined : node.key;
}

function hasKeyReorder(prevChildren: VNode[], nextChildren: VNode[]): boolean {
  const prevKeys = new Map<string, number>();
  for (let i = 0; i < prevChildren.length; i += 1) {
    const k = nodeKey(prevChildren[i]);
    if (k !== undefined) prevKeys.set(k, i);
  }
  if (prevKeys.size === 0) return false;
  for (let i = 0; i < nextChildren.length; i += 1) {
    const k = nodeKey(nextChildren[i]);
    if (k !== undefined) {
      const oldIdx = prevKeys.get(k);
      if (oldIdx !== undefined && oldIdx !== i) {
        return true;
      }
    }
  }
  return false;
}

/** Computes a minimal list of `PatchOp`s transforming `prev` into `next`. */
export function diffVNodes(prev: VNode | null, next: VNode | null): PatchOp[] {
  const ops: PatchOp[] = [];

  function diffChildren(prevChildren: VNode[], nextChildren: VNode[], path: number[]): void {
    if (hasKeyReorder(prevChildren, nextChildren)) {
      ops.push({ op: 'children', path: [...path], children: nextChildren.map(cloneNode) });
      return;
    }

    const common = Math.min(prevChildren.length, nextChildren.length);
    for (let i = 0; i < common; i += 1) {
      diffNode(prevChildren[i], nextChildren[i], [...path, i]);
    }
    if (nextChildren.length > prevChildren.length) {
      for (let i = prevChildren.length; i < nextChildren.length; i += 1) {
        ops.push({ op: 'insert', path: [...path], index: i, node: cloneNode(nextChildren[i]) });
      }
    } else if (prevChildren.length > nextChildren.length) {
      for (let i = prevChildren.length - 1; i >= nextChildren.length; i -= 1) {
        ops.push({ op: 'remove', path: [...path], index: i });
      }
    }
  }

  function diffNode(a: VNode | null, b: VNode | null, path: number[]): void {
    if (a === null && b === null) return;
    if (a === null || b === null) {
      ops.push({ op: 'replace', path: [...path], node: b ? cloneNode(b) : null });
      return;
    }
    if (a.kind !== b.kind) {
      ops.push({ op: 'replace', path: [...path], node: cloneNode(b) });
      return;
    }
    if (a.kind === 'text' && b.kind === 'text') {
      if (a.text !== b.text) {
        ops.push({ op: 'text', path: [...path], text: b.text });
      }
      return;
    }
    if (a.kind === 'fragment' && b.kind === 'fragment') {
      if (a.key !== b.key) {
        ops.push({ op: 'replace', path: [...path], node: cloneNode(b) });
        return;
      }
      diffChildren(a.children, b.children, path);
      return;
    }
    if (a.kind === 'element' && b.kind === 'element') {
      if (a.tag !== b.tag || a.key !== b.key) {
        ops.push({ op: 'replace', path: [...path], node: cloneNode(b) });
        return;
      }

      const set = createNullProtoRecord();
      const remove: string[] = [];
      let propsChanged = false;

      for (const k of Object.keys(a.props)) {
        if (!Object.prototype.hasOwnProperty.call(b.props, k)) {
          remove.push(k);
          propsChanged = true;
        }
      }
      for (const k of Object.keys(b.props)) {
        if (!Object.prototype.hasOwnProperty.call(a.props, k) || !deepEqual(a.props[k], b.props[k])) {
          set[k] = clonePlainValue(b.props[k]);
          propsChanged = true;
        }
      }

      const handlersChanged = !deepEqual(a.handlers ?? null, b.handlers ?? null);
      if (propsChanged || handlersChanged) {
        let nextHandlers: Record<string, string> | null | undefined;
        if (handlersChanged) {
          if (b.handlers && Object.keys(b.handlers).length > 0) {
            const clonedHandlers = createNullProtoRecord<string>();
            for (const k of Object.keys(b.handlers)) {
              clonedHandlers[k] = b.handlers[k];
            }
            nextHandlers = clonedHandlers;
          } else {
            nextHandlers = null;
          }
        }
        ops.push({
          op: 'props',
          path: [...path],
          set,
          remove,
          ...(handlersChanged ? { handlers: nextHandlers } : {}),
        });
      }

      diffChildren(a.children, b.children, path);
    }
  }

  diffNode(prev, next, []);
  return ops;
}

function getNodeAtPath(root: VNode | null, path: number[]): VNode | null {
  let curr = root;
  for (let i = 0; i < path.length; i += 1) {
    if (!curr || curr.kind === 'text') return null;
    const idx = path[i];
    if (idx < 0 || idx >= curr.children.length) return null;
    curr = curr.children[idx];
  }
  return curr;
}

/** Applies a sequence of `PatchOp`s immutably to `prev`, returning the updated `VNode | null`. */
export function applyVdomPatch(prev: VNode | null, ops: readonly PatchOp[]): VNode | null {
  let root: VNode | null = prev ? cloneNode(prev) : null;

  for (let i = 0; i < ops.length; i += 1) {
    const op = ops[i];

    if (op.op === 'replace') {
      if (op.path.length === 0) {
        root = op.node ? cloneNode(op.node) : null;
        continue;
      }
      const parent = getNodeAtPath(root, op.path.slice(0, -1));
      const idx = op.path[op.path.length - 1];
      if (!parent || parent.kind === 'text' || idx < 0 || idx >= parent.children.length) {
        continue;
      }
      if (op.node === null) {
        parent.children.splice(idx, 1);
      } else {
        parent.children[idx] = cloneNode(op.node);
      }
      continue;
    }

    const target = getNodeAtPath(root, op.path);
    if (!target) continue;

    switch (op.op) {
      case 'text': {
        if (target.kind === 'text') {
          target.text = op.text;
        }
        break;
      }
      case 'props': {
        if (target.kind === 'element') {
          const nextProps = createNullProtoRecord();
          for (const k of Object.keys(target.props)) {
            nextProps[k] = target.props[k];
          }
          for (let r = 0; r < op.remove.length; r += 1) {
            delete nextProps[op.remove[r]];
          }
          for (const k of Object.keys(op.set)) {
            if (!isForbiddenProp(k, op.set[k])) {
              nextProps[k] = clonePlainValue(op.set[k]);
            }
          }
          target.props = nextProps;
          if (op.handlers !== undefined) {
            if (op.handlers === null || Object.keys(op.handlers).length === 0) {
              delete target.handlers;
            } else {
              const nextHandlers = createNullProtoRecord<string>();
              for (const hk of Object.keys(op.handlers)) {
                if (!isBlockedObjectKey(hk)) {
                  nextHandlers[hk] = op.handlers[hk];
                }
              }
              target.handlers = nextHandlers;
            }
          }
        }
        break;
      }
      case 'insert': {
        if (target.kind !== 'text') {
          const idx = Math.max(0, Math.min(op.index, target.children.length));
          target.children.splice(idx, 0, cloneNode(op.node));
        }
        break;
      }
      case 'remove': {
        if (target.kind !== 'text' && op.index >= 0 && op.index < target.children.length) {
          target.children.splice(op.index, 1);
        }
        break;
      }
      case 'children': {
        if (target.kind !== 'text') {
          target.children = op.children.map(cloneNode);
        }
        break;
      }
    }
  }

  return root;
}
