import {
  Fragment,
  useCallback,
  useEffect,
  useId,
  useMemo,
  useRef,
  useState,
  type ReactNode,
  type SyntheticEvent,
} from 'react';
import { Link, useInRouterContext } from 'react-router-dom';
import {
  AlertCircle,
  Copy,
  Download,
  FileText,
  Image as ImageIcon,
  Loader2,
  Maximize2,
} from 'lucide-react';
import { CardChart, type CardChartKind, type CardChartReferenceLine, type CardChartSeries } from '@/components/cards/CardChart';
import { CardCallout, type CardCalloutTone } from '@/components/cards/primitives/CardCallout';
import { CardCode } from '@/components/cards/primitives/CardCode';
import {
  CardInput,
  CardMetricSparkline,
  CardSelect,
  CardSlider,
  CardTable,
  CardTabs,
  CardToggle,
  type CardSelectOption,
} from '@/components/cards/primitives/CardControls';
import { CardDiff } from '@/components/cards/primitives/CardDiff';
import { CardEmbed } from '@/components/cards/primitives/CardEmbed';
import { CardProgress, type CardProgressStep, type CardProgressStepStatus, type CardProgressTone } from '@/components/cards/primitives/CardProgress';
import { api } from '@/lib/api';
import {
  MAX_EMBED_HTML_BYTES,
  classifyCardImageUrl,
  isSafeCardLinkUrl,
  type CardGap,
  type CardSurface,
} from '@/lib/cards';
import { tr } from '@/lib/i18n';
import { cn } from '@/lib/utils';
import { GestureGate } from './gestureGate';
import { InputEchoGuard } from './inputEchoGuard';
import {
  MAX_RENDER_DEPTH,
  MAX_RENDER_VNODES,
  isUiPrimitiveTag,
  type HydrationPayload,
  type UiEventMeta,
  type UiIntent,
  type UiIntentKind,
  type VElementNode,
  type VNode,
} from './vdomTypes';

export const MAX_ACTION_BAR_BUTTONS = 6;

export interface PrimitiveRendererProps {
  root: VNode | null;
  streaming?: boolean;
  hydrations?: Record<string, HydrationPayload>;
  /** Last Worker-acknowledged `inputSeq` per controlId, or a global monotonic ack sequence. */
  ackSeqs?: Record<string, number> | number;
  /** Optional external GestureGate instance shared with the Worker host. */
  gestureGate?: GestureGate;
  /** Optional external InputEchoGuard instance shared with the Worker host. */
  inputEchoGuard?: InputEchoGuard;
  layoutMode?: 'inline' | 'stage';
  onEvent?: (handlerId: string, payload: unknown, meta?: UiEventMeta) => void;
  onIntent?: (intent: UiIntent) => void;
  onIntentDropped?: (intent: UiIntent, reason: string) => void;
}

const GAP_CLASS: Record<CardGap, string> = {
  xs: 'gap-1.5',
  sm: 'gap-2.5',
  md: 'gap-4',
  lg: 'gap-6',
};

const SURFACE_CLASS: Record<CardSurface, string> = {
  none: '',
  subtle: 'rounded-md bg-panel-2/40 p-3',
  panel: 'rounded-md border border-line bg-panel p-3.5',
};

const CHART_KINDS: ReadonlySet<string> = new Set<CardChartKind>([
  'bar',
  'line',
  'area',
  'pie',
  'scatter',
]);

const INTENT_KINDS: ReadonlySet<string> = new Set<UiIntentKind>([
  'send_action',
  'open_stage',
  'copy',
  'download',
]);

const isRecord = (v: unknown): v is Record<string, unknown> =>
  Boolean(v) && typeof v === 'object' && !Array.isArray(v);

const asString = (v: unknown, fallback = ''): string => {
  if (typeof v === 'string') return v;
  if (typeof v === 'number' && Number.isFinite(v)) return String(v);
  return fallback;
};

const asOptionalString = (v: unknown): string | undefined => {
  const s = asString(v, '');
  return s.length > 0 ? s : undefined;
};

const asFiniteNumber = (v: unknown): number | undefined => {
  if (typeof v === 'number' && Number.isFinite(v)) return v;
  if (typeof v === 'string' && v.trim() !== '') {
    const n = Number(v);
    if (Number.isFinite(n)) return n;
  }
  return undefined;
};

const asBoolean = (v: unknown, fallback = false): boolean =>
  typeof v === 'boolean' ? v : fallback;

const asGap = (v: unknown): CardGap =>
  v === 'xs' || v === 'sm' || v === 'md' || v === 'lg' ? v : 'md';

const asSurface = (v: unknown): CardSurface =>
  v === 'none' || v === 'subtle' || v === 'panel' ? v : 'none';

const asNumberArray = (v: unknown): number[] => {
  if (!Array.isArray(v)) return [];
  const out: number[] = [];
  for (const item of v) {
    const n = asFiniteNumber(item);
    if (n !== undefined) out.push(n);
  }
  return out;
};

const asStringArray = (v: unknown): string[] =>
  Array.isArray(v) ? v.map((item) => asString(item, '')) : [];

const utf8ByteLength = (text: string): number => {
  if (typeof TextEncoder !== 'undefined') {
    return new TextEncoder().encode(text).length;
  }
  return text.length * 2;
};

function hostnameOf(url: string): string {
  try {
    return new URL(url).hostname;
  } catch {
    return '';
  }
}

function formatByteSize(bytes: number): string {
  if (!Number.isFinite(bytes) || bytes < 0) return '';
  if (bytes < 1024) return `${Math.round(bytes)} B`; // i18n-ignore
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`; // i18n-ignore
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`; // i18n-ignore
}

function hasControlChars(value: string): boolean {
  for (let i = 0; i < value.length; i += 1) {
    const code = value.charCodeAt(i);
    if (code < 0x20 || code === 0x7f) return true;
  }
  return false;
}

type ArtifactImageSource =
  | { kind: 'direct'; url: string }
  | { kind: 'api_blob'; apiPath: string }
  | { kind: 'invalid' };

const ARTIFACT_API_PATH_RE =
  /^\/api\/v1\/(?:artifacts\/[^/?#]+(?:\/[^/?#]+)*|tasks\/[^/?#]+(?:\/[^/?#]+)*\/artifacts\/[^/?#]+(?:\/[^/?#]+)*)$/;

/**
 * Classifies an ArtifactImage URL:
 * - Safe raster `data:image/(png|jpeg|gif|webp);base64,...` and `blob:` URLs render directly.
 * - Same-origin `/api/v1/artifacts/...` and `/api/v1/tasks/.../artifacts/...` paths are
 *   fetched via the authenticated `api` client (`responseType: 'blob'`) with `/api/v1` stripped.
 * - External `http://`/`https://` URLs, SVG data URIs, traversals, and other paths are rejected.
 */
function classifyArtifactImageSource(raw: string): ArtifactImageSource {
  const trimmed = raw.trim();
  if (!trimmed || hasControlChars(trimmed)) return { kind: 'invalid' };

  if (trimmed.toLowerCase().startsWith('blob:')) {
    if (/\s/.test(trimmed) || trimmed.includes('\\')) return { kind: 'invalid' };
    try {
      const parsed = new URL(trimmed);
      if (parsed.protocol === 'blob:') {
        return { kind: 'direct', url: trimmed };
      }
    } catch {
      return { kind: 'invalid' };
    }
    return { kind: 'invalid' };
  }

  const classified = classifyCardImageUrl(trimmed);
  if (!classified.ok || classified.external) {
    return { kind: 'invalid' };
  }

  if (classified.url.toLowerCase().startsWith('data:')) {
    return { kind: 'direct', url: classified.url };
  }

  const pathOnly = classified.url.split(/[?#]/)[0];
  let decodedPath = pathOnly;
  try {
    for (let i = 0; i < 5; i += 1) {
      const next = decodeURIComponent(decodedPath);
      if (next === decodedPath) break;
      decodedPath = next;
    }
  } catch {
    return { kind: 'invalid' };
  }
  if (!ARTIFACT_API_PATH_RE.test(decodedPath)) {
    return { kind: 'invalid' };
  }

  return {
    kind: 'api_blob',
    apiPath: classified.url.slice('/api/v1'.length),
  };
}

/**
 * Verifies a same-origin file/artifact path under `/api/v1/...`.
 * Reuses `classifyCardImageUrl`'s multi-round decode and traversal checks.
 */
function isSafeSameOriginFileUrl(raw: string): boolean {
  const trimmed = raw.trim();
  if (!trimmed.startsWith('/api/v1/')) return false;
  const classified = classifyCardImageUrl(trimmed);
  return classified.ok && !classified.external;
}

function collectTextChildren(children: VNode[] | undefined, depth = 0): string {
  if (!Array.isArray(children) || depth > 4) return '';
  const parts: string[] = [];
  for (const child of children) {
    if (!child || typeof child !== 'object') continue;
    if (child.kind === 'text' && typeof child.text === 'string') {
      parts.push(child.text);
    } else if (child.kind === 'fragment' && Array.isArray(child.children)) {
      const nested = collectTextChildren(child.children, depth + 1);
      if (nested) parts.push(nested);
    }
  }
  return parts.join('');
}

function normalizeCalloutTone(raw: unknown): CardCalloutTone {
  const s = asString(raw, 'neutral').trim().toLowerCase();
  switch (s) {
    case 'good':
    case 'success':
    case 'ok':
      return 'ok';
    case 'warn':
    case 'warning':
      return 'warn';
    case 'bad':
    case 'error':
    case 'danger':
      return 'danger';
    case 'info':
      return 'info';
    default:
      return 'neutral';
  }
}

function normalizeProgressTone(raw: unknown): CardProgressTone {
  return normalizeCalloutTone(raw);
}

function normalizeStepStatus(raw: unknown): CardProgressStepStatus {
  const s = asString(raw, 'pending').trim().toLowerCase();
  switch (s) {
    case 'done':
    case 'complete':
    case 'completed':
    case 'ok':
      return 'done';
    case 'active':
    case 'running':
    case 'in_progress':
    case 'current':
      return 'active';
    case 'error':
    case 'failed':
    case 'danger':
      return 'error';
    default:
      return 'pending';
  }
}

type MetricTone = 'neutral' | 'accent' | 'ok' | 'warn' | 'bad' | 'info';

function normalizeMetricTone(raw: unknown): MetricTone {
  const s = asString(raw, 'neutral').trim().toLowerCase();
  switch (s) {
    case 'accent':
    case 'primary':
      return 'accent';
    case 'good':
    case 'positive':
    case 'ok':
    case 'success':
      return 'ok';
    case 'warn':
    case 'warning':
      return 'warn';
    case 'bad':
    case 'negative':
    case 'danger':
    case 'error':
      return 'bad';
    case 'info':
      return 'info';
    default:
      return 'neutral';
  }
}

function metricToneTextClass(tone: MetricTone): string {
  switch (tone) {
    case 'accent':
      return 'text-[var(--accent-ink)]';
    case 'ok':
      return 'text-[var(--ok-ink,var(--ok))]';
    case 'warn':
      return 'text-[var(--warn-ink)]';
    case 'bad':
      return 'text-[var(--bad-ink,var(--danger-ink))]';
    case 'info':
      return 'text-[var(--info-ink)]';
    default:
      return 'text-fg-dim';
  }
}

function childPath(
  parentPath: string,
  child: VNode | null | undefined,
  fallbackSegment: string,
  seenKeys?: Map<string, number>,
): string {
  const rawKey =
    child && typeof child === 'object' && 'key' in child && typeof child.key === 'string'
      ? child.key.trim()
      : '';
  if (rawKey.length > 0) {
    const encoded = encodeURIComponent(rawKey);
    if (seenKeys) {
      const count = seenKeys.get(rawKey) ?? 0;
      seenKeys.set(rawKey, count + 1);
      return count === 0 ? `${parentPath}/k:${encoded}` : `${parentPath}/k:${encoded}#${count}`;
    }
    return `${parentPath}/k:${encoded}`;
  }
  return `${parentPath}/${fallbackSegment}`;
}

function resolveControlId(node: VElementNode, path: string): string {
  const props = isRecord(node.props) ? node.props : {};
  return asOptionalString(props.controlId) ?? asOptionalString(props.stateKey) ?? path;
}

function resolveAckSeq(
  node: VElementNode,
  controlId: string,
  ackSeqs: Record<string, number> | number | undefined,
): number | undefined {
  const props = isRecord(node.props) ? node.props : {};
  const nodeAck = asFiniteNumber(props.ackSeq ?? props.inputSeq);
  if (nodeAck !== undefined) return nodeAck;
  if (typeof ackSeqs === 'number' && Number.isFinite(ackSeqs)) return ackSeqs;
  if (ackSeqs && typeof ackSeqs === 'object' && Object.prototype.hasOwnProperty.call(ackSeqs, controlId)) {
    const val = ackSeqs[controlId];
    return typeof val === 'number' && Number.isFinite(val) ? val : undefined;
  }
  return undefined;
}

function resolveHandlerId(node: VElementNode, names: readonly string[]): string | undefined {
  if (!isRecord(node.handlers)) return undefined;
  for (const name of names) {
    const candidate = node.handlers[name];
    if (typeof candidate === 'string' && candidate.trim().length > 0) {
      return candidate;
    }
  }
  return undefined;
}

function sanitizePlainPayload(raw: unknown): Record<string, unknown> {
  if (!isRecord(raw)) return {};
  const out: Record<string, unknown> = {};
  for (const [k, v] of Object.entries(raw)) {
    if (k === '__proto__' || k === 'constructor' || k === 'prototype') continue;
    if (
      v === null ||
      typeof v === 'string' ||
      typeof v === 'boolean' ||
      (typeof v === 'number' && Number.isFinite(v))
    ) {
      out[k] = v;
    }
  }
  return out;
}

// ---------------------------------------------------------------------------
// Internal controlled wrappers (sync InputEchoGuard acknowledgements cleanly)
// ---------------------------------------------------------------------------

interface EchoControlAckProps {
  echoGuard: InputEchoGuard;
  controlId: string;
  workerAckSeq: number | undefined;
}

function useAcknowledgeEcho({ echoGuard, controlId, workerAckSeq }: EchoControlAckProps) {
  useEffect(() => {
    if (
      workerAckSeq !== undefined &&
      echoGuard.hasPending(controlId) &&
      echoGuard.shouldAcceptWorkerValue(controlId, workerAckSeq)
    ) {
      echoGuard.acknowledge(controlId, workerAckSeq);
    }
  }, [echoGuard, controlId, workerAckSeq]);
}

function RuntimeSlider({
  node,
  controlId,
  workerAckSeq,
  echoGuard,
  onEvent,
}: {
  node: VElementNode;
  controlId: string;
  workerAckSeq: number | undefined;
  echoGuard: InputEchoGuard;
  onEvent?: PrimitiveRendererProps['onEvent'];
}) {
  const [, setVersion] = useState(0);
  useAcknowledgeEcho({ echoGuard, controlId, workerAckSeq });

  const props = isRecord(node.props) ? node.props : {};
  const min = asFiniteNumber(props.min) ?? 0;
  const max = asFiniteNumber(props.max) ?? Math.max(min, 100);
  const rawWorkerValue = asFiniteNumber(props.value) ?? min;
  const effectiveValue = echoGuard.resolveValue(controlId, rawWorkerValue, workerAckSeq);
  const numericValue = asFiniteNumber(effectiveValue) ?? min;
  const handlerId = resolveHandlerId(node, ['onChange', 'change', 'onInput']);

  const formatRaw = asString(props.format, 'number');
  const format =
    formatRaw === 'currency' || formatRaw === 'percent' ? formatRaw : 'number';

  return (
    <CardSlider
      label={asString(props.label, '')}
      value={numericValue}
      min={min}
      max={max}
      step={asFiniteNumber(props.step)}
      unit={asOptionalString(props.unit)}
      format={format}
      currency={asOptionalString(props.currency)}
      description={asOptionalString(props.description)}
      disabled={asBoolean(props.disabled)}
      onChange={(next) => {
        const seq = echoGuard.nextSeq(controlId, next);
        setVersion((v) => v + 1);
        if (handlerId && onEvent) {
          onEvent(handlerId, next, { controlId, inputSeq: seq });
        }
      }}
    />
  );
}

function RuntimeToggle({
  node,
  controlId,
  workerAckSeq,
  echoGuard,
  onEvent,
}: {
  node: VElementNode;
  controlId: string;
  workerAckSeq: number | undefined;
  echoGuard: InputEchoGuard;
  onEvent?: PrimitiveRendererProps['onEvent'];
}) {
  const [, setVersion] = useState(0);
  useAcknowledgeEcho({ echoGuard, controlId, workerAckSeq });

  const props = isRecord(node.props) ? node.props : {};
  const rawWorkerChecked =
    typeof props.checked === 'boolean' ? props.checked : Boolean(props.value);
  const effectiveChecked = Boolean(
    echoGuard.resolveValue(controlId, rawWorkerChecked, workerAckSeq),
  );
  const handlerId = resolveHandlerId(node, ['onChange', 'onCheckedChange', 'change']);

  return (
    <CardToggle
      label={asString(props.label, '')}
      checked={effectiveChecked}
      description={asOptionalString(props.description)}
      disabled={asBoolean(props.disabled)}
      onChange={(next) => {
        const seq = echoGuard.nextSeq(controlId, next);
        setVersion((v) => v + 1);
        if (handlerId && onEvent) {
          onEvent(handlerId, next, { controlId, inputSeq: seq });
        }
      }}
    />
  );
}

function parseSelectOptions(raw: unknown): CardSelectOption[] {
  if (!Array.isArray(raw)) return [];
  const out: CardSelectOption[] = [];
  for (const entry of raw) {
    if (typeof entry === 'string') {
      out.push({ value: entry, label: entry });
    } else if (isRecord(entry)) {
      const value = asString(entry.value, '');
      const label = asString(entry.label, value);
      if (label || value) {
        out.push({ value, label: label || value });
      }
    }
  }
  return out;
}

function RuntimeSelect({
  node,
  controlId,
  workerAckSeq,
  echoGuard,
  onEvent,
}: {
  node: VElementNode;
  controlId: string;
  workerAckSeq: number | undefined;
  echoGuard: InputEchoGuard;
  onEvent?: PrimitiveRendererProps['onEvent'];
}) {
  const [, setVersion] = useState(0);
  useAcknowledgeEcho({ echoGuard, controlId, workerAckSeq });

  const props = isRecord(node.props) ? node.props : {};
  const options = parseSelectOptions(props.options);
  const rawWorkerValue = asString(props.value, options[0]?.value ?? '');
  const effectiveValue = asString(
    echoGuard.resolveValue(controlId, rawWorkerValue, workerAckSeq),
    options[0]?.value ?? '',
  );
  const handlerId = resolveHandlerId(node, ['onChange', 'onValueChange', 'change']);
  const variantRaw = asString(props.variant, 'auto');
  const variant =
    variantRaw === 'segmented' || variantRaw === 'dropdown' ? variantRaw : 'auto';

  return (
    <CardSelect
      label={asString(props.label, '')}
      value={effectiveValue}
      options={options}
      variant={variant}
      description={asOptionalString(props.description)}
      disabled={asBoolean(props.disabled)}
      onChange={(next) => {
        const seq = echoGuard.nextSeq(controlId, next);
        setVersion((v) => v + 1);
        if (handlerId && onEvent) {
          onEvent(handlerId, next, { controlId, inputSeq: seq });
        }
      }}
    />
  );
}

function RuntimeInput({
  node,
  controlId,
  workerAckSeq,
  echoGuard,
  onEvent,
}: {
  node: VElementNode;
  controlId: string;
  workerAckSeq: number | undefined;
  echoGuard: InputEchoGuard;
  onEvent?: PrimitiveRendererProps['onEvent'];
}) {
  const [, setVersion] = useState(0);
  useAcknowledgeEcho({ echoGuard, controlId, workerAckSeq });

  const props = isRecord(node.props) ? node.props : {};
  const typeRaw = asString(props.inputType ?? props.type, 'text');
  const inputType =
    typeRaw === 'number' || typeRaw === 'search' ? typeRaw : 'text';
  const rawWorkerValue: string | number =
    typeof props.value === 'number' && Number.isFinite(props.value)
      ? props.value
      : asString(props.value, '');
  const effectiveValue = echoGuard.resolveValue(controlId, rawWorkerValue, workerAckSeq);
  const safeValue: string | number =
    typeof effectiveValue === 'number' && Number.isFinite(effectiveValue)
      ? effectiveValue
      : asString(effectiveValue, '');
  const handlerId = resolveHandlerId(node, ['onChange', 'onInput', 'change']);

  return (
    <CardInput
      label={asString(props.label, '')}
      value={safeValue}
      inputType={inputType}
      placeholder={asOptionalString(props.placeholder)}
      unit={asOptionalString(props.unit)}
      min={asFiniteNumber(props.min)}
      max={asFiniteNumber(props.max)}
      step={asFiniteNumber(props.step)}
      error={asOptionalString(props.error)}
      description={asOptionalString(props.description)}
      disabled={asBoolean(props.disabled)}
      onChange={(next) => {
        const seq = echoGuard.nextSeq(controlId, next);
        setVersion((v) => v + 1);
        if (handlerId && onEvent) {
          onEvent(handlerId, next, { controlId, inputSeq: seq });
        }
      }}
    />
  );
}

// ---------------------------------------------------------------------------
// ActionBar primitive (max 6 buttons, safe links + domain badge, GestureGate)
// ---------------------------------------------------------------------------

interface ParsedActionButton {
  label: string;
  kind: UiIntentKind | 'link' | 'event';
  style: 'default' | 'primary' | 'danger';
  url?: string;
  action?: string;
  value?: string;
  copyText?: string;
  downloadUrl?: string;
  filename?: string;
  stageTarget?: Record<string, unknown>;
  payload?: Record<string, unknown>;
  handlerId?: string;
  disabled?: boolean;
}

const SAFE_HANDLER_ID_RE = /^h_[0-9]+$/;

function parseActionButtons(node: VElementNode): ParsedActionButton[] {
  const props = isRecord(node.props) ? node.props : {};
  const rawList = Array.isArray(props.buttons)
    ? props.buttons
    : Array.isArray(props.actions)
      ? props.actions
      : [];

  const out: ParsedActionButton[] = [];
  for (let i = 0; i < rawList.length && out.length < MAX_ACTION_BAR_BUTTONS; i += 1) {
    const entry = rawList[i];
    if (!isRecord(entry)) continue;
    const label = asString(entry.label, '').trim();
    if (!label) continue;

    const styleRaw = asString(entry.style ?? entry.variant, 'default').toLowerCase();
    const style: ParsedActionButton['style'] =
      styleRaw === 'primary' || styleRaw === 'danger' ? styleRaw : 'default';

    const rawUrl = asString(entry.url ?? entry.href, '').trim();
    const rawKind = asString(entry.kind ?? entry.intent, '').trim().toLowerCase();
    const explicitHandlerRaw = asOptionalString(entry.handlerId);
    const explicitHandlerId =
      explicitHandlerRaw && SAFE_HANDLER_ID_RE.test(explicitHandlerRaw)
        ? explicitHandlerRaw
        : undefined;
    const perButtonHandlerId =
      explicitHandlerId ?? resolveHandlerId(node, [`onAction${i}`, `onClick${i}`]);
    const handlerId =
      perButtonHandlerId ??
      (rawKind === 'event' ? resolveHandlerId(node, ['onAction', 'onClick']) : undefined);

    if (rawKind === 'link' || (rawUrl && !INTENT_KINDS.has(rawKind))) {
      if (!isSafeCardLinkUrl(rawUrl)) continue;
      out.push({
        label,
        kind: 'link',
        style,
        url: rawUrl,
        disabled: asBoolean(entry.disabled),
      });
      continue;
    }

    let kind: ParsedActionButton['kind'];
    if (INTENT_KINDS.has(rawKind)) {
      kind = rawKind as UiIntentKind;
    } else if (rawKind === 'stage') {
      kind = 'open_stage';
    } else if (rawKind === 'event' || (perButtonHandlerId && !rawKind) || (handlerId && !entry.action)) {
      kind = 'event';
    } else {
      kind = 'send_action';
    }

    const rawDownloadUrl = asOptionalString(entry.downloadUrl);
    const safeDownloadUrl =
      rawDownloadUrl && isSafeCardLinkUrl(rawDownloadUrl) ? rawDownloadUrl : undefined;

    out.push({
      label,
      kind,
      style,
      action: asOptionalString(entry.action),
      value: asOptionalString(entry.value),
      copyText: asOptionalString(entry.copyText),
      downloadUrl: safeDownloadUrl,
      filename: asOptionalString(entry.filename),
      stageTarget: isRecord(entry.stageTarget) ? sanitizePlainPayload(entry.stageTarget) : undefined,
      payload: isRecord(entry.payload) ? sanitizePlainPayload(entry.payload) : undefined,
      handlerId,
      disabled: asBoolean(entry.disabled),
    });
  }
  return out;
}

function RuntimeActionLink({ url, label }: { url: string; label: string }) {
  const inRouter = useInRouterContext();
  if (!isSafeCardLinkUrl(url)) return null;

  const linkClass =
    'inline-flex min-h-11 items-center gap-1.5 rounded-full border border-line bg-panel px-3 py-1 text-[13px] text-fg transition-colors hover:border-fg-dim motion-reduce:transition-none md:min-h-0';

  if (url.startsWith('/') && !url.startsWith('//')) {
    return inRouter ? (
      <Link to={url} className={linkClass}>
        {label}
      </Link>
    ) : (
      <a href={url} className={linkClass}>
        {label}
      </a>
    );
  }

  const host = hostnameOf(url);
  return (
    <a href={url} target="_blank" rel="noopener noreferrer nofollow" className={linkClass}>
      <span>{label}</span>
      {host && (
        <span className="rounded bg-panel-2 px-1.5 py-0.5 font-mono text-[10px] text-fg-dim">
          {host}
        </span>
      )}
      <span aria-hidden="true" className="text-fg-dim">
        ↗
      </span>
    </a>
  );
}

function RuntimeActionBar({
  node,
  dispatchGatedIntent,
  onEvent,
}: {
  node: VElementNode;
  dispatchGatedIntent: (intent: UiIntent) => boolean;
  onEvent?: PrimitiveRendererProps['onEvent'];
}) {
  const buttons = parseActionButtons(node);
  const groupId = useId();
  if (buttons.length === 0) return null;

  return (
    <div role="group" className="flex flex-wrap gap-2">
      {buttons.map((btn, idx) => {
        const key = `${groupId}-${idx}`;
        if (btn.kind === 'link' && btn.url) {
          return <RuntimeActionLink key={key} url={btn.url} label={btn.label} />;
        }

        const handleClick = () => {
          if (btn.disabled) return;
          if (btn.kind === 'event') {
            if (btn.handlerId && onEvent) {
              onEvent(btn.handlerId, {
                index: idx,
                label: btn.label,
                ...(btn.action ? { action: btn.action } : {}),
                ...(btn.value !== undefined ? { value: btn.value } : {}),
                ...(btn.payload ?? {}),
              });
            }
            return;
          }

          const intent: UiIntent =
            btn.kind === 'open_stage'
              ? {
                  kind: 'open_stage',
                  payload: {
                    label: btn.label,
                    ...(btn.stageTarget ? { stageTarget: btn.stageTarget } : {}),
                    ...(btn.payload ?? {}),
                  },
                }
              : btn.kind === 'copy'
                ? {
                    kind: 'copy',
                    payload: {
                      label: btn.label,
                      text: btn.copyText ?? btn.value ?? '',
                      ...(btn.payload ?? {}),
                    },
                  }
                : btn.kind === 'download'
                  ? {
                      kind: 'download',
                      payload: {
                        label: btn.label,
                        ...(btn.downloadUrl ? { url: btn.downloadUrl } : {}),
                        ...(btn.filename ? { filename: btn.filename } : {}),
                        ...(btn.payload ?? {}),
                      },
                    }
                  : {
                      kind: 'send_action',
                      payload: {
                        label: btn.label,
                        action: btn.action ?? 'button',
                        ...(btn.value !== undefined ? { value: btn.value } : {}),
                        ...(btn.payload ?? {}),
                      },
                    };

          dispatchGatedIntent(intent);
        };

        return (
          <button
            key={key}
            type="button"
            disabled={btn.disabled}
            onClick={handleClick}
            className={cn(
              'inline-flex min-h-11 items-center gap-1.5 rounded-full border px-3 py-1 text-[13px] text-fg transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring disabled:cursor-not-allowed disabled:opacity-50 motion-reduce:transition-none md:min-h-0',
              btn.style === 'danger'
                ? 'border-line bg-panel hover:border-danger hover:text-danger-ink'
                : btn.style === 'primary'
                  ? 'border-accent-ink bg-panel text-accent-ink hover:bg-accent/10'
                  : 'border-line bg-panel hover:border-fg-dim',
            )}
          >
            {btn.kind === 'open_stage' && (
              <Maximize2 className="h-3.5 w-3.5 text-fg-dim" aria-hidden="true" />
            )}
            {btn.kind === 'copy' && (
              <Copy className="h-3.5 w-3.5 text-fg-dim" aria-hidden="true" />
            )}
            {btn.kind === 'download' && (
              <Download className="h-3.5 w-3.5 text-fg-dim" aria-hidden="true" />
            )}
            <span>{btn.label}</span>
          </button>
        );
      })}
    </div>
  );
}

// ---------------------------------------------------------------------------
// Hydration nodes: ArtifactImage & FilePreview
// ---------------------------------------------------------------------------

function RuntimeArtifactImage({
  node,
  hydrations,
}: {
  node: VElementNode;
  hydrations?: Record<string, HydrationPayload>;
}) {
  const props = isRecord(node.props) ? node.props : {};
  const nodeId =
    asOptionalString(props.artifactId) ??
    asOptionalString(props.nodeId) ??
    asOptionalString(props.id) ??
    asOptionalString(props.fileId) ??
    (typeof node.key === 'string' && node.key.trim().length > 0 ? node.key.trim() : '');
  const hydration = nodeId ? hydrations?.[nodeId] : undefined;
  const status = hydration?.status ?? 'pending';

  const data = isRecord(hydration?.data) ? hydration.data : {};
  const rawUrl = status === 'ready' ? asString(data.url ?? data.src, '').trim() : '';
  const source: ArtifactImageSource | null =
    status === 'ready' ? classifyArtifactImageSource(rawUrl) : null;
  const apiPath = source?.kind === 'api_blob' ? source.apiPath : null;

  const [blobState, setBlobState] = useState<{
    forPath: string | null;
    status: 'idle' | 'loading' | 'ready' | 'error';
    objectUrl: string | null;
  }>({ forPath: null, status: 'idle', objectUrl: null });

  useEffect(() => {
    if (!apiPath) {
      setBlobState({ forPath: null, status: 'idle', objectUrl: null });
      return;
    }

    const controller = new AbortController();
    let active = true;
    let createdUrl: string | null = null;

    setBlobState({ forPath: apiPath, status: 'loading', objectUrl: null });

    api
      .get(apiPath, {
        responseType: 'blob',
        signal: controller.signal,
      })
      .then((response) => {
        if (!active || controller.signal.aborted) return;
        const blob = response?.data as Blob | undefined;
        if (!blob) {
          setBlobState({ forPath: apiPath, status: 'error', objectUrl: null });
          return;
        }
        const mime = typeof blob.type === 'string' ? blob.type.toLowerCase() : '';
        if (mime.includes('svg') || mime.includes('html')) {
          setBlobState({ forPath: apiPath, status: 'error', objectUrl: null });
          return;
        }
        const nextUrl = URL.createObjectURL(blob);
        createdUrl = nextUrl;
        if (!active || controller.signal.aborted) {
          URL.revokeObjectURL(nextUrl);
          createdUrl = null;
          return;
        }
        setBlobState({ forPath: apiPath, status: 'ready', objectUrl: nextUrl });
      })
      .catch((error: unknown) => {
        if (!active || controller.signal.aborted) return;
        const errName = (error as { name?: string })?.name;
        if (errName === 'AbortError' || errName === 'CanceledError') return;
        setBlobState({ forPath: apiPath, status: 'error', objectUrl: null });
      });

    return () => {
      active = false;
      controller.abort();
      if (createdUrl) {
        URL.revokeObjectURL(createdUrl);
        createdUrl = null;
      }
    };
  }, [apiPath]);

  const isLoadingBlob =
    apiPath !== null &&
    (blobState.forPath !== apiPath || blobState.status === 'loading' || blobState.status === 'idle');

  if (status === 'pending' || isLoadingBlob) {
    return (
      <div
        role="status"
        aria-busy="true"
        aria-label={tr('ui.artifactPreview.loadingFullImage')}
        data-testid="artifact-image-pending"
        className="flex min-h-[160px] w-full flex-col items-center justify-center gap-2 rounded-md border border-line bg-panel-2/50 p-4 text-fg-dim"
      >
        <div className="h-24 w-full max-w-sm animate-pulse rounded bg-panel-2 motion-reduce:animate-none" />
        <span className="inline-flex items-center gap-1.5 text-[12px]">
          <ImageIcon className="h-3.5 w-3.5" aria-hidden="true" />
          <span>{tr('ui.artifactPreview.loadingFullImage')}</span>
        </span>
      </div>
    );
  }

  if (status === 'error') {
    return (
      <div
        role="alert"
        data-testid="artifact-image-error"
        className="flex items-center gap-2 rounded-md border border-line border-l-[3px] border-l-danger-ink bg-danger/10 px-3 py-2 text-[12.5px] text-danger-ink"
      >
        <AlertCircle className="h-4 w-4 flex-none" aria-hidden="true" />
        <span>{asOptionalString(hydration?.error) ?? tr('ui.cards.primitives.cardCallout.error')}</span>
      </div>
    );
  }

  const resolvedSrc =
    source?.kind === 'direct'
      ? source.url
      : source?.kind === 'api_blob' &&
          blobState.forPath === apiPath &&
          blobState.status === 'ready' &&
          blobState.objectUrl
        ? blobState.objectUrl
        : null;

  if (!resolvedSrc) {
    return (
      <div
        role="alert"
        data-testid="artifact-image-error"
        className="flex items-center gap-2 rounded-md border border-line border-l-[3px] border-l-danger-ink bg-danger/10 px-3 py-2 text-[12.5px] text-danger-ink"
      >
        <AlertCircle className="h-4 w-4 flex-none" aria-hidden="true" />
        <span>{tr('ui.cards.primitives.cardCallout.error')}</span>
      </div>
    );
  }

  const alt =
    asOptionalString(props.alt) ??
    asOptionalString(data.alt) ??
    asOptionalString(data.title) ??
    tr('ui.artifacts.kindImage');
  const caption = asOptionalString(props.caption) ?? asOptionalString(data.caption);

  return (
    <figure data-testid="artifact-image-ready" className="min-w-0 space-y-1.5">
      <img
        src={resolvedSrc}
        alt={alt}
        loading="lazy"
        referrerPolicy="no-referrer"
        className="max-h-96 max-w-full rounded border border-line"
      />
      {caption && <figcaption className="text-[12px] text-fg-dim">{caption}</figcaption>}
    </figure>
  );
}

function RuntimeFilePreview({
  node,
  hydrations,
  dispatchGatedIntent,
}: {
  node: VElementNode;
  hydrations?: Record<string, HydrationPayload>;
  dispatchGatedIntent: (intent: UiIntent) => boolean;
}) {
  const props = isRecord(node.props) ? node.props : {};
  const nodeId =
    asOptionalString(props.fileId) ??
    asOptionalString(props.artifactId) ??
    asOptionalString(props.nodeId) ??
    asOptionalString(props.id) ??
    (typeof node.key === 'string' && node.key.trim().length > 0 ? node.key.trim() : '');
  const hydration = nodeId ? hydrations?.[nodeId] : undefined;
  const status = hydration?.status ?? 'pending';

  if (status === 'pending') {
    return (
      <div
        role="status"
        aria-busy="true"
        aria-label={tr('ui.artifacts.shareDialog.loading')}
        data-testid="file-preview-pending"
        className="flex items-center gap-3 rounded-md border border-line bg-panel-2/50 px-3.5 py-3 text-[12.5px] text-fg-dim"
      >
        <Loader2 className="h-4 w-4 flex-none animate-spin motion-reduce:animate-none" aria-hidden="true" />
        <div className="min-w-0 flex-1 space-y-1.5">
          <div className="h-3.5 w-40 animate-pulse rounded bg-panel-2 motion-reduce:animate-none" />
          <div className="h-3 w-24 animate-pulse rounded bg-panel-2 motion-reduce:animate-none" />
        </div>
      </div>
    );
  }

  if (status === 'error') {
    return (
      <div
        role="alert"
        data-testid="file-preview-error"
        className="flex items-center gap-2 rounded-md border border-line border-l-[3px] border-l-danger-ink bg-danger/10 px-3 py-2 text-[12.5px] text-danger-ink"
      >
        <AlertCircle className="h-4 w-4 flex-none" aria-hidden="true" />
        <span>{asOptionalString(hydration?.error) ?? tr('ui.cards.primitives.cardCallout.error')}</span>
      </div>
    );
  }

  const data = isRecord(hydration?.data) ? hydration.data : {};
  const rawUrl = asString(data.url ?? data.downloadUrl, '').trim();

  if (rawUrl && !isSafeSameOriginFileUrl(rawUrl)) {
    return (
      <div
        role="alert"
        data-testid="file-preview-error"
        className="flex items-center gap-2 rounded-md border border-line border-l-[3px] border-l-danger-ink bg-danger/10 px-3 py-2 text-[12.5px] text-danger-ink"
      >
        <AlertCircle className="h-4 w-4 flex-none" aria-hidden="true" />
        <span>{tr('ui.cards.primitives.cardCallout.error')}</span>
      </div>
    );
  }

  const rawThumb = asString(data.thumbnailUrl ?? data.previewUrl, '').trim();
  const classifiedThumb = rawThumb ? classifyCardImageUrl(rawThumb) : null;
  const safeThumbUrl =
    classifiedThumb && classifiedThumb.ok && !classifiedThumb.external
      ? classifiedThumb.url
      : undefined;

  const filename =
    asOptionalString(data.filename) ??
    asOptionalString(data.name) ??
    asOptionalString(props.filename) ??
    tr('ui.artifacts.kindFile');
  const mimeType =
    asOptionalString(data.mimeType) ??
    asOptionalString(data.mime_type) ??
    asOptionalString(props.mimeType);
  const sizeBytes = asFiniteNumber(data.sizeBytes ?? data.size);
  const sizeLabel = sizeBytes !== undefined ? formatByteSize(sizeBytes) : '';
  const excerpt =
    asOptionalString(data.preview) ??
    asOptionalString(data.excerpt) ??
    asOptionalString(data.text);

  return (
    <div
      data-testid="file-preview-ready"
      className="min-w-0 space-y-2 rounded-md border border-line bg-panel px-3.5 py-2.5 text-fg"
    >
      <div className="flex flex-wrap items-center gap-2.5">
        <FileText className="h-4 w-4 flex-none text-fg-dim" aria-hidden="true" />
        <div className="min-w-0 flex-1">
          <div className="truncate text-[13px] font-medium text-fg">{filename}</div>
          {(mimeType || sizeLabel) && (
            <div className="flex flex-wrap items-center gap-2 font-mono text-[11px] text-fg-dim">
              {mimeType && <span>{mimeType}</span>}
              {sizeLabel && <span className="tabular-nums">{sizeLabel}</span>}
            </div>
          )}
        </div>
        {rawUrl && (
          <button
            type="button"
            onClick={() => {
              dispatchGatedIntent({
                kind: 'download',
                payload: { nodeId, filename, url: rawUrl },
              });
            }}
            className="inline-flex min-h-11 flex-none items-center gap-1.5 rounded-full border border-line bg-panel px-3 py-1 text-[12px] text-fg transition-colors hover:border-fg-dim focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring motion-reduce:transition-none md:min-h-8"
          >
            <Download className="h-3.5 w-3.5 text-fg-dim" aria-hidden="true" />
            <span>{tr('ui.settings.download')}</span>
          </button>
        )}
      </div>

      {safeThumbUrl && (
        <img
          src={safeThumbUrl}
          alt={filename}
          loading="lazy"
          referrerPolicy="no-referrer"
          className="max-h-48 max-w-full rounded border border-line"
        />
      )}

      {excerpt && (
        <pre className="max-h-40 overflow-auto rounded bg-panel-2/60 p-2.5 font-mono text-[11.5px] leading-relaxed text-fg whitespace-pre-wrap">
          {excerpt}
        </pre>
      )}
    </div>
  );
}

// ---------------------------------------------------------------------------
// Table & Chart parsing helpers
// ---------------------------------------------------------------------------

function parseTableData(props: Record<string, unknown>): {
  columns: string[];
  rows: string[][];
  numeric?: boolean[];
} {
  const rawCols = Array.isArray(props.columns) ? props.columns : [];
  const columns: string[] = [];
  const columnKeys: string[] = [];
  for (const col of rawCols) {
    if (isRecord(col)) {
      const key = asString(col.key ?? col.id ?? col.label ?? col.header, '');
      const label = asString(col.label ?? col.header ?? key, '');
      if (!label) continue;
      columns.push(label);
      columnKeys.push(key || label);
    } else {
      const label = asString(col, '');
      if (!label) continue;
      columns.push(label);
      columnKeys.push(label);
    }
  }

  const rawRows = Array.isArray(props.rows) ? props.rows : [];
  const rows: string[][] = [];
  for (const row of rawRows) {
    if (Array.isArray(row)) {
      rows.push(columns.map((_, idx) => asString(row[idx], '')));
    } else if (isRecord(row)) {
      rows.push(
        columnKeys.map((k, idx) => {
          const colLabel = columns[idx];
          const val = Object.prototype.hasOwnProperty.call(row, k)
            ? row[k]
            : Object.prototype.hasOwnProperty.call(row, colLabel)
              ? row[colLabel]
              : '';
          return asString(val, '');
        }),
      );
    }
  }

  const numeric = Array.isArray(props.numeric) ? props.numeric.map(Boolean) : undefined;
  return { columns, rows, numeric };
}

function parseChartData(props: Record<string, unknown>): {
  kind: CardChartKind;
  title?: string;
  unit?: string;
  labels: string[];
  series: CardChartSeries[];
  referenceLine?: CardChartReferenceLine;
  selectedIndex?: number;
} {
  const kindRaw = asString(props.kind, 'bar').toLowerCase();
  const kind: CardChartKind = CHART_KINDS.has(kindRaw) ? (kindRaw as CardChartKind) : 'bar';
  const labels = asStringArray(props.labels);
  const rawSeries = Array.isArray(props.series) ? props.series : [];
  const series: CardChartSeries[] = [];
  for (const s of rawSeries) {
    if (!isRecord(s)) continue;
    const values = Array.isArray(s.values)
      ? s.values.map((v) => asFiniteNumber(v) ?? 0)
      : [];
    series.push({
      name: asString(s.name, ''),
      values,
    });
  }

  let referenceLine: CardChartReferenceLine | undefined;
  if (isRecord(props.referenceLine)) {
    const val = asFiniteNumber(props.referenceLine.value);
    if (val !== undefined) {
      referenceLine = {
        value: val,
        label: asOptionalString(props.referenceLine.label),
      };
    }
  }

  const selectedIndex = asFiniteNumber(props.selectedIndex);

  return {
    kind,
    title: asOptionalString(props.title),
    unit: asOptionalString(props.unit),
    labels,
    series,
    referenceLine,
    selectedIndex:
      selectedIndex !== undefined && Number.isInteger(selectedIndex) ? selectedIndex : undefined,
  };
}

function parseProgressSteps(raw: unknown): CardProgressStep[] | undefined {
  if (!Array.isArray(raw)) return undefined;
  const out: CardProgressStep[] = [];
  for (const entry of raw) {
    if (!isRecord(entry)) continue;
    const label = asString(entry.label, '');
    if (!label) continue;
    out.push({
      label,
      status: normalizeStepStatus(entry.status),
      detail: asOptionalString(entry.detail),
    });
  }
  return out;
}

// ---------------------------------------------------------------------------
// Main VDOM Renderer
// ---------------------------------------------------------------------------

interface RenderBudget {
  count: number;
}

interface RenderContext {
  streaming: boolean;
  hydrations?: Record<string, HydrationPayload>;
  ackSeqs?: Record<string, number> | number;
  echoGuard: InputEchoGuard;
  layoutMode: 'inline' | 'stage';
  onEvent?: PrimitiveRendererProps['onEvent'];
  dispatchGatedIntent: (intent: UiIntent) => boolean;
}

function renderVNode(
  node: VNode | null | undefined,
  ctx: RenderContext,
  budget: RenderBudget,
  depth: number,
  path: string,
): ReactNode {
  if (!node || typeof node !== 'object') return null;
  if (depth > MAX_RENDER_DEPTH) return null;

  budget.count += 1;
  if (budget.count > MAX_RENDER_VNODES) return null;

  if (node.kind === 'text') {
    return typeof node.text === 'string' ? node.text : null;
  }

  if (node.kind === 'fragment') {
    if (!Array.isArray(node.children) || node.children.length === 0) return null;
    const seenKeys = new Map<string, number>();
    const rendered = node.children
      .map((child, idx) =>
        renderVNode(child, ctx, budget, depth + 1, childPath(path, child, `f${idx}`, seenKeys)),
      )
      .filter((n) => n !== null && n !== undefined && n !== false);
    if (rendered.length === 0) return null;
    return (
      <Fragment key={node.key ?? path}>
        {rendered.map((item, idx) => (
          <Fragment key={`${path}.fi${idx}`}>{item}</Fragment>
        ))}
      </Fragment>
    );
  }

  if (node.kind !== 'element' || !isUiPrimitiveTag(node.tag)) {
    return null;
  }

  const props = isRecord(node.props) ? node.props : {};
  const children = Array.isArray(node.children) ? node.children : [];
  const reactKey = node.key ?? path;

  switch (node.tag) {
    case 'Stack': {
      const direction = props.direction === 'horizontal' ? 'horizontal' : 'vertical';
      const gap = GAP_CLASS[asGap(props.gap)];
      const surface = SURFACE_CLASS[asSurface(props.surface)];
      const divider = asBoolean(props.divider);

      const seenKeys = new Map<string, number>();
      const renderedChildren = children
        .map((child, idx) => {
          const nextPath = childPath(path, child, `${idx}`, seenKeys);
          const rendered = renderVNode(child, ctx, budget, depth + 1, nextPath);
          if (rendered === null || rendered === undefined || rendered === false) return null;
          const childKey =
            child && typeof child === 'object' && 'key' in child && child.key
              ? child.key
              : `${path}.c${idx}`;
          return (
            <div key={childKey} className="min-w-0">
              {rendered}
            </div>
          );
        })
        .filter((item): item is JSX.Element => item !== null);

      return (
        <div
          key={reactKey}
          className={cn(
            'flex min-w-0',
            direction === 'horizontal' ? 'cui-stack-row' : 'flex-col',
            gap,
            surface,
            divider &&
              (direction === 'horizontal' ? 'cui-stack-row-divide' : 'divide-y divide-line'),
          )}
        >
          {renderedChildren}
        </div>
      );
    }

    case 'Grid': {
      const colsRaw = props.cols;
      const cols: 1 | 2 | 3 | 4 | 'auto' =
        colsRaw === 1 || colsRaw === 2 || colsRaw === 3 || colsRaw === 4 || colsRaw === 'auto'
          ? colsRaw
          : 2;
      const gap = GAP_CLASS[asGap(props.gap)];
      const minColRaw = asFiniteNumber(props.minColWidth);
      const minColClamped =
        minColRaw !== undefined ? Math.min(600, Math.max(80, Math.round(minColRaw))) : undefined;
      const gridClass =
        cols === 1
          ? 'grid grid-cols-1'
          : cols === 'auto'
            ? 'cui-grid-cols-auto'
            : cols === 2
              ? 'cui-grid-cols-2'
              : cols === 3
                ? 'cui-grid-cols-3'
                : 'cui-grid-cols-4';
      const gridStyle =
        cols === 'auto' && minColClamped !== undefined
          ? ({ '--cui-min-col': `${minColClamped}px` } as React.CSSProperties)
          : undefined;

      const seenKeys = new Map<string, number>();
      const renderedChildren = children
        .map((child, idx) => {
          const nextPath = childPath(path, child, `${idx}`, seenKeys);
          const rendered = renderVNode(child, ctx, budget, depth + 1, nextPath);
          if (rendered === null || rendered === undefined || rendered === false) return null;
          const childKey =
            child && typeof child === 'object' && 'key' in child && child.key
              ? child.key
              : `${path}.g${idx}`;
          return (
            <div key={childKey} className="min-w-0">
              {rendered}
            </div>
          );
        })
        .filter((item): item is JSX.Element => item !== null);

      return (
        <div key={reactKey} className={cn(gridClass, gap)} style={gridStyle}>
          {renderedChildren}
        </div>
      );
    }

    case 'Tabs': {
      const rawTabs = Array.isArray(props.tabs) ? props.tabs : [];
      const variant = props.variant === 'pill' ? 'pill' : 'underline';
      const defaultTab = asOptionalString(props.defaultTab ?? props.defaultValue);
      const controlledValue = asOptionalString(props.value);
      const changeHandler = resolveHandlerId(node, ['onValueChange', 'onChange']);

      const childByKey = new Map<string, VNode>();
      for (const child of children) {
        if (child && typeof child === 'object' && 'key' in child && typeof child.key === 'string') {
          childByKey.set(child.key, child);
        }
      }

      const seenTabIds = new Map<string, number>();
      const tabs = rawTabs
        .map((rawTab, idx) => {
          if (typeof rawTab === 'string') {
            const id = rawTab;
            const dup = seenTabIds.get(id) ?? 0;
            seenTabIds.set(id, dup + 1);
            const tabPath = `${path}/tab:${encodeURIComponent(id)}${dup === 0 ? '' : `#${dup}`}`;
            const childNode = childByKey.get(id) ?? children[idx];
            return {
              id,
              label: rawTab,
              content: renderVNode(
                childNode,
                ctx,
                budget,
                depth + 1,
                childPath(tabPath, childNode, '0'),
              ),
            };
          }
          if (!isRecord(rawTab)) return null;
          const id = asOptionalString(rawTab.id ?? rawTab.value) ?? `tab-${idx}`;
          const label = asString(rawTab.label ?? rawTab.title, id);
          const dup = seenTabIds.get(id) ?? 0;
          seenTabIds.set(id, dup + 1);
          const tabPath = `${path}/tab:${encodeURIComponent(id)}${dup === 0 ? '' : `#${dup}`}`;

          let content: ReactNode = null;
          if (typeof rawTab.content === 'string') {
            content = rawTab.content;
          } else if (Array.isArray(rawTab.content)) {
            const tabSeenKeys = new Map<string, number>();
            content = (
              <div className="space-y-3">
                {rawTab.content.map((c, ci) => (
                  <Fragment key={`${tabPath}.c${ci}`}>
                    {renderVNode(
                      c as VNode,
                      ctx,
                      budget,
                      depth + 1,
                      childPath(tabPath, c as VNode, `${ci}`, tabSeenKeys),
                    )}
                  </Fragment>
                ))}
              </div>
            );
          } else if (isRecord(rawTab.content) && 'kind' in rawTab.content) {
            const contentNode = rawTab.content as unknown as VNode;
            content = renderVNode(
              contentNode,
              ctx,
              budget,
              depth + 1,
              childPath(tabPath, contentNode, '0'),
            );
          } else {
            const childNode = childByKey.get(id) ?? children[idx];
            content = renderVNode(
              childNode,
              ctx,
              budget,
              depth + 1,
              childPath(tabPath, childNode, '0'),
            );
          }

          return { id, label, content };
        })
        .filter((t): t is { id: string; label: string; content: ReactNode } => t !== null);

      if (tabs.length === 0) return null;

      return (
        <CardTabs
          key={reactKey}
          tabs={tabs}
          variant={variant}
          value={controlledValue}
          defaultValue={defaultTab}
          onValueChange={
            changeHandler && ctx.onEvent
              ? (nextId) => ctx.onEvent?.(changeHandler, nextId)
              : undefined
          }
        />
      );
    }

    case 'Metric': {
      const label = asString(props.label, '');
      const value = asString(props.value, '—');
      const unit = asOptionalString(props.unit);
      const change = asOptionalString(props.change ?? props.delta);
      const tone = normalizeMetricTone(props.tone);
      const sparkline = asNumberArray(props.sparkline);
      const sparkTone =
        tone === 'bad'
          ? 'danger'
          : tone === 'ok'
            ? 'ok'
            : tone === 'warn'
              ? 'warn'
              : tone === 'info'
                ? 'info'
                : 'neutral';

      return (
        <div key={reactKey} className="min-h-[54px] min-w-0">
          {label && (
            <div className="font-mono text-[10px] uppercase tracking-[0.12em] text-fg-dim">
              {label}
            </div>
          )}
          <div className="mt-0.5 flex items-baseline gap-1 text-[21px] font-semibold leading-tight tracking-[-0.01em] tabular-nums">
            <span>{value}</span>
            {unit && (
              <span className="font-mono text-[12px] font-normal text-fg-dim">{unit}</span>
            )}
          </div>
          {change && (
            <div className={cn('font-mono text-[11px] tabular-nums', metricToneTextClass(tone))}>
              {change}
            </div>
          )}
          {sparkline.length >= 2 && (
            <CardMetricSparkline values={sparkline} tone={sparkTone} label={label || undefined} />
          )}
        </div>
      );
    }

    case 'Chart': {
      const inlineChart = parseChartData(props);
      const source = asOptionalString(props.source);
      const hasInlineData = inlineChart.labels.length > 0 || inlineChart.series.length > 0;
      let chartData = inlineChart;

      if (source && !hasInlineData) {
        const hydration = ctx.hydrations?.[source];
        const status = hydration?.status;

        if (status === 'pending' || (!hydration && ctx.streaming)) {
          return (
            <div
              key={reactKey}
              role="status"
              aria-busy="true"
              aria-label={tr('ui.artifacts.shareDialog.loading')}
              data-testid="chart-hydration-pending"
              className="min-w-0 space-y-2 rounded-md border border-line bg-panel-2/50 p-3.5 text-fg-dim"
            >
              {(inlineChart.title || inlineChart.unit) && (
                <div className="font-mono text-[10px] uppercase tracking-[0.12em] text-fg-dim">
                  {[inlineChart.title, inlineChart.unit].filter(Boolean).join(' · ')}
                </div>
              )}
              <div className="h-28 w-full animate-pulse rounded bg-panel-2 motion-reduce:animate-none" />
              <div className="inline-flex items-center gap-1.5 text-[12px]">
                <Loader2
                  className="h-3.5 w-3.5 animate-spin motion-reduce:animate-none"
                  aria-hidden="true"
                />
                <span>{tr('ui.artifacts.shareDialog.loading')}</span>
              </div>
            </div>
          );
        }

        if (status === 'error') {
          return (
            <div
              key={reactKey}
              role="alert"
              data-testid="chart-hydration-error"
              className="flex items-center gap-2 rounded-md border border-line border-l-[3px] border-l-danger-ink bg-danger/10 px-3 py-2 text-[12.5px] text-danger-ink"
            >
              <AlertCircle className="h-4 w-4 flex-none" aria-hidden="true" />
              <span>
                {asOptionalString(hydration?.error) ??
                  tr('ui.cards.primitives.cardCallout.error')}
              </span>
            </div>
          );
        }

        if (status === 'ready') {
          const rawData = isRecord(hydration?.data) ? hydration.data : {};
          const nestedData = isRecord(rawData.data) ? rawData.data : null;
          const nestedDataChart =
            nestedData && isRecord(nestedData.chart) ? nestedData.chart : null;
          const topChart = isRecord(rawData.chart) ? rawData.chart : null;

          const hydratedBase: Record<string, unknown> = {};
          const assignDefined = (
            src: Record<string, unknown> | null,
            skipKeys?: ReadonlySet<string>,
          ) => {
            if (!src) return;
            for (const [k, v] of Object.entries(src)) {
              if (skipKeys?.has(k) || v === undefined || v === null) continue;
              hydratedBase[k] = v;
            }
          };

          // Unwrap backend tool-data envelopes ({ tool_call_id, summary, data }) as well as
          // nested chart objects, preserving lowest-to-highest precedence before JSX props.
          assignDefined(nestedData, new Set(['chart']));
          assignDefined(nestedDataChart);
          assignDefined(topChart);
          assignDefined(rawData, new Set(['chart', 'data']));

          const mergedProps: Record<string, unknown> = { ...hydratedBase };
          for (const [k, v] of Object.entries(props)) {
            if (v === undefined || v === null) continue;
            if (typeof v === 'string' && v.trim() === '') continue;
            if ((k === 'labels' || k === 'series') && Array.isArray(v) && v.length === 0) continue;
            mergedProps[k] = v;
          }
          chartData = parseChartData(mergedProps);
        }
      }

      const selectHandler = resolveHandlerId(node, ['onSelectPoint', 'onSelect']);

      return (
        <div key={reactKey} className="min-w-0">
          {(chartData.title || chartData.unit) && (
            <div className="font-mono text-[10px] uppercase tracking-[0.12em] text-fg-dim">
              {[chartData.title, chartData.unit].filter(Boolean).join(' · ')}
            </div>
          )}
          <div className="mt-1.5">
            <CardChart
              chart={{
                type: 'chart',
                kind: chartData.kind,
                title: chartData.title,
                unit: chartData.unit,
                labels: chartData.labels,
                series: chartData.series,
                referenceLine: chartData.referenceLine,
              }}
              referenceLine={chartData.referenceLine}
              selectedIndex={chartData.selectedIndex}
              onSelectPoint={
                selectHandler && ctx.onEvent
                  ? (index, label) => ctx.onEvent?.(selectHandler, { index, label })
                  : undefined
              }
            />
          </div>
        </div>
      );
    }

    case 'Table': {
      const { columns, rows, numeric } = parseTableData(props);
      if (columns.length === 0) return null;
      const selectHandler = resolveHandlerId(node, ['onSelectRow', 'onSelect']);
      const selectedRowRaw = asFiniteNumber(props.selectedRowIndex);
      const selectedRowIndex =
        selectedRowRaw !== undefined && Number.isInteger(selectedRowRaw) ? selectedRowRaw : null;

      return (
        <CardTable
          key={reactKey}
          title={asOptionalString(props.title)}
          columns={columns}
          rows={rows}
          numeric={numeric}
          searchable={asBoolean(props.searchable)}
          sortable={asBoolean(props.sortable)}
          maxVisibleRows={asFiniteNumber(props.maxVisibleRows)}
          layoutMode={ctx.layoutMode}
          selectedRowIndex={selectedRowIndex}
          onSelectRow={
            selectHandler && ctx.onEvent
              ? (rowIndex, row) => ctx.onEvent?.(selectHandler, { rowIndex, row })
              : undefined
          }
        />
      );
    }

    case 'Diff': {
      const layoutRaw = asString(props.layout, 'auto');
      const layout =
        layoutRaw === 'unified' || layoutRaw === 'split' ? layoutRaw : 'auto';
      return (
        <CardDiff
          key={reactKey}
          title={asOptionalString(props.title)}
          before={asString(props.before, '')}
          after={asString(props.after, '')}
          beforeLabel={asOptionalString(props.beforeLabel)}
          afterLabel={asOptionalString(props.afterLabel)}
          language={asOptionalString(props.language)}
          layout={layout}
          collapseUnchanged={asBoolean(props.collapseUnchanged, true)}
        />
      );
    }

    case 'Code': {
      const code = asString(props.code, '') || collectTextChildren(children);
      const highlightLines = Array.isArray(props.highlightLines)
        ? props.highlightLines
            .map((n) => asFiniteNumber(n))
            .filter((n): n is number => n !== undefined && Number.isInteger(n))
        : undefined;
      return (
        <CardCode
          key={reactKey}
          code={code}
          language={asOptionalString(props.language)}
          filename={asOptionalString(props.filename)}
          highlightLines={highlightLines}
          showLineNumbers={asBoolean(props.showLineNumbers, true)}
          copyable={asBoolean(props.copyable, true)}
        />
      );
    }

    case 'Callout': {
      const text = asString(props.text, '') || collectTextChildren(children);
      return (
        <CardCallout
          key={reactKey}
          title={asOptionalString(props.title)}
          text={text}
          tone={normalizeCalloutTone(props.tone)}
          collapsible={asBoolean(props.collapsible)}
          defaultCollapsed={asBoolean(props.defaultCollapsed)}
        />
      );
    }

    case 'Progress': {
      const modeRaw = asString(props.mode, '');
      const mode = modeRaw === 'bar' || modeRaw === 'steps' ? modeRaw : undefined;
      return (
        <CardProgress
          key={reactKey}
          mode={mode}
          label={asOptionalString(props.label)}
          value={asFiniteNumber(props.value)}
          max={asFiniteNumber(props.max)}
          tone={normalizeProgressTone(props.tone)}
          steps={parseProgressSteps(props.steps)}
        />
      );
    }

    case 'Slider': {
      const controlId = resolveControlId(node, path);
      return (
        <RuntimeSlider
          key={reactKey}
          node={node}
          controlId={controlId}
          workerAckSeq={resolveAckSeq(node, controlId, ctx.ackSeqs)}
          echoGuard={ctx.echoGuard}
          onEvent={ctx.onEvent}
        />
      );
    }

    case 'Toggle': {
      const controlId = resolveControlId(node, path);
      return (
        <RuntimeToggle
          key={reactKey}
          node={node}
          controlId={controlId}
          workerAckSeq={resolveAckSeq(node, controlId, ctx.ackSeqs)}
          echoGuard={ctx.echoGuard}
          onEvent={ctx.onEvent}
        />
      );
    }

    case 'Select': {
      const controlId = resolveControlId(node, path);
      return (
        <RuntimeSelect
          key={reactKey}
          node={node}
          controlId={controlId}
          workerAckSeq={resolveAckSeq(node, controlId, ctx.ackSeqs)}
          echoGuard={ctx.echoGuard}
          onEvent={ctx.onEvent}
        />
      );
    }

    case 'Input': {
      const controlId = resolveControlId(node, path);
      return (
        <RuntimeInput
          key={reactKey}
          node={node}
          controlId={controlId}
          workerAckSeq={resolveAckSeq(node, controlId, ctx.ackSeqs)}
          echoGuard={ctx.echoGuard}
          onEvent={ctx.onEvent}
        />
      );
    }

    case 'ActionBar': {
      return (
        <RuntimeActionBar
          key={reactKey}
          node={node}
          dispatchGatedIntent={ctx.dispatchGatedIntent}
          onEvent={ctx.onEvent}
        />
      );
    }

    case 'Embed': {
      const title = asString(props.title, '');
      const html = asString(props.html, '');
      const fallback = asString(props.fallback, '');
      const height = asFiniteNumber(props.height);

      // CardEmbed (and its sandboxed iframe) MUST NOT mount while streaming === true.
      if (ctx.streaming) {
        return (
          <div
            key={reactKey}
            role="status"
            aria-live="polite"
            data-testid="runtime-embed-streaming"
            className="flex min-h-[120px] flex-col items-center justify-center gap-2 rounded-md border border-line bg-panel-2/40 px-4 py-6 text-center text-[12.5px] text-fg-dim"
          >
            <Loader2
              className="h-4 w-4 animate-spin text-accent-ink motion-reduce:animate-none"
              aria-hidden="true"
            />
            <span>{tr('ui.cards.primitives.cardEmbed.preparingInteractiveView')}</span>
          </div>
        );
      }

      if (!html || utf8ByteLength(html) > MAX_EMBED_HTML_BYTES) {
        return null;
      }

      return (
        <CardEmbed
          key={reactKey}
          title={title}
          html={html}
          fallback={fallback}
          height={height}
          streaming={false}
        />
      );
    }

    case 'ArtifactImage': {
      return (
        <RuntimeArtifactImage
          key={reactKey}
          node={node}
          hydrations={ctx.hydrations}
        />
      );
    }

    case 'FilePreview': {
      return (
        <RuntimeFilePreview
          key={reactKey}
          node={node}
          hydrations={ctx.hydrations}
          dispatchGatedIntent={ctx.dispatchGatedIntent}
        />
      );
    }

    default:
      return null;
  }
}

/**
 * Host React renderer for Phase 2 sandboxed Worker VDOM trees.
 *
 * - Renders only the 16 allowlisted UI primitives + 2 host-hydrated media nodes.
 * - Uses Style C accent-bar presentation (never spoofing `PanelCard`).
 * - Applies CSS containment (`layout style paint`), isolation, overflow clipping,
 *   and `@container` sizing.
 * - Captures trusted user gestures via capture-phase handlers before routing
 *   intents through `GestureGate`.
 * - Guards live controlled inputs against stale Worker patches via `InputEchoGuard`.
 */
export function PrimitiveRenderer({
  root,
  streaming = false,
  hydrations,
  ackSeqs,
  gestureGate,
  inputEchoGuard,
  layoutMode = 'inline',
  onEvent,
  onIntent,
  onIntentDropped,
}: PrimitiveRendererProps) {
  const internalGateRef = useRef<GestureGate | null>(null);
  if (!internalGateRef.current) {
    internalGateRef.current = new GestureGate();
  }
  const activeGate = gestureGate ?? internalGateRef.current;

  const internalEchoRef = useRef<InputEchoGuard | null>(null);
  if (!internalEchoRef.current) {
    internalEchoRef.current = new InputEchoGuard();
  }
  const activeEchoGuard = inputEchoGuard ?? internalEchoRef.current;

  const handleTrustedCapture = useCallback(
    (e: SyntheticEvent) => {
      activeGate.recordTrustedEvent(e.nativeEvent);
    },
    [activeGate],
  );

  const dispatchGatedIntent = useCallback(
    (intent: UiIntent): boolean => {
      const decision = activeGate.canDispatchIntent(intent);
      if (!decision.allowed) {
        onIntentDropped?.(intent, decision.reason ?? 'blocked');
        return false;
      }
      onIntent?.(intent);
      return true;
    },
    [activeGate, onIntent, onIntentDropped],
  );

  const ctx = useMemo<RenderContext>(
    () => ({
      streaming,
      hydrations,
      ackSeqs,
      echoGuard: activeEchoGuard,
      layoutMode,
      onEvent,
      dispatchGatedIntent,
    }),
    [streaming, hydrations, ackSeqs, activeEchoGuard, layoutMode, onEvent, dispatchGatedIntent],
  );

  if (!root) return null;

  const budget: RenderBudget = { count: 0 };
  const rootKey =
    root && typeof root === 'object' && 'key' in root && typeof root.key === 'string'
      ? root.key.trim()
      : '';
  const rootPath = rootKey.length > 0 ? `root/k:${encodeURIComponent(rootKey)}` : 'root';
  const rendered = renderVNode(root, ctx, budget, 0, rootPath);
  if (rendered === null || rendered === undefined || rendered === false) {
    return null;
  }

  return (
    <div
      data-testid="ui-runtime-root"
      onPointerDownCapture={handleTrustedCapture}
      onClickCapture={handleTrustedCapture}
      onKeyDownCapture={handleTrustedCapture}
      style={{
        contain: 'layout style paint',
        isolation: 'isolate',
        position: 'relative',
        overflow: 'hidden',
        containerType: 'inline-size',
      }}
      className={cn(
        'cui-container w-full border-l-[3px] border-accent py-0.5 pl-4 text-fg',
        layoutMode === 'inline' ? 'max-w-3xl' : 'max-w-none',
      )}
    >
      {rendered}
    </div>
  );
}
