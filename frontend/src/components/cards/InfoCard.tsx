import { lazy, Suspense, useEffect, useRef, useState, type ReactNode } from 'react';
import { Link, useInRouterContext } from 'react-router-dom';
import { BookmarkPlus, Check, Copy, ExternalLink, Image as ImageIcon, Loader2, Maximize2 } from 'lucide-react';
import { CardChart } from '@/components/cards/CardChart';
import { CardCallout } from '@/components/cards/primitives/CardCallout';
import { CardCode } from '@/components/cards/primitives/CardCode';
import {
  CardInput,
  CardMetricSparkline,
  CardSelect,
  CardSlider,
  CardTable,
  CardTabs,
  CardToggle,
} from '@/components/cards/primitives/CardControls';
import { CardDiff } from '@/components/cards/primitives/CardDiff';
import { CardEmbed } from '@/components/cards/primitives/CardEmbed';
import { CardProgress } from '@/components/cards/primitives/CardProgress';
import { useOptionalStage } from '@/context/StageContext';
import { errorMessage } from '@/lib/api';
import { evaluateDerived, isBlockedKey, safeEvaluateExpr, type ExprValue } from '@/lib/cardExpr';
import { useCardState } from '@/lib/cardStateStore';
import {
  buttonMessage,
  classifyCardImageUrl,
  isExprRef,
  isSafeCardLinkUrl,
  requestCardAction,
  type Card,
  type CardBlock,
  type CardButton,
  type CardCalloutTone,
  type CardGap,
  type CardLocalOp,
  type CardProgressStepStatus,
  type CardProgressTone,
  type CardSurface,
  type CardTone,
  type ExprOr,
} from '@/lib/cards';
import { fetchExternalImageBlobUrl } from '@/lib/externalImage';
import { tr } from '@/lib/i18n';
import { registerInteractiveCard, saveCardAsArtifact } from '@/lib/interactiveCardRegistry';
import { cn } from '@/lib/utils';

const MarkdownMessage = lazy(() => import('@/components/MarkdownMessage'));

const MAX_REPEAT_ITEMS = 50;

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

interface RenderScope {
  state: Record<string, ExprValue>;
  item?: unknown;
  index?: number;
}

interface RenderRuntime {
  card: Card;
  sessionId?: string;
  layoutMode: 'inline' | 'stage';
  streaming: boolean;
  state: Record<string, ExprValue>;
  pressed: string | null;
  copiedKey: string | null;
  actionNote: string | null;
  setKey: (key: string, value: unknown) => void;
  patch: (updates: Record<string, unknown>) => void;
  reset: () => void;
  onButtonClick: (button: CardButton, scope: RenderScope, buttonKey: string) => void;
}

function evalExpr(expr: string, scope: RenderScope, fallback: ExprValue = null): ExprValue {
  return safeEvaluateExpr(expr, scope.state, fallback, {
    item: scope.item,
    index: scope.index,
  });
}

function isTruthyExpr(val: ExprValue): boolean {
  if (val === null || val === false || val === 0 || val === '') return false;
  if (Array.isArray(val)) return val.length > 0;
  if (typeof val === 'object') return Object.keys(val).length > 0;
  return Boolean(val);
}

function resolveString(val: ExprOr<string> | undefined, scope: RenderScope, fallback = ''): string {
  if (val === undefined) return fallback;
  if (!isExprRef(val)) return val;
  const out = evalExpr(val.$expr, scope, fallback);
  if (out === null || out === undefined) return fallback;
  return typeof out === 'string' ? out : String(out);
}

function resolveNumber(val: ExprOr<number> | undefined, scope: RenderScope, fallback = 0): number {
  if (val === undefined) return fallback;
  if (!isExprRef(val)) return val;
  const out = evalExpr(val.$expr, scope, fallback);
  if (typeof out === 'number' && Number.isFinite(out)) return out;
  if (typeof out === 'string' && out.trim() !== '') {
    const parsed = Number(out);
    if (Number.isFinite(parsed)) return parsed;
  }
  return fallback;
}

function resolveStringArray(val: ExprOr<string[]>, scope: RenderScope): string[] {
  const raw = isExprRef(val) ? evalExpr(val.$expr, scope, []) : val;
  if (!Array.isArray(raw)) return [];
  return raw.map((entry) => (entry === null || entry === undefined ? '' : String(entry)));
}

function resolveNumberArray(val: ExprOr<number[]> | undefined, scope: RenderScope): number[] {
  if (val === undefined) return [];
  const raw = isExprRef(val) ? evalExpr(val.$expr, scope, []) : val;
  if (!Array.isArray(raw)) return [];
  return raw.map((n) => {
    if (typeof n === 'number' && Number.isFinite(n)) return n;
    const parsed = Number(n);
    return Number.isFinite(parsed) ? parsed : 0;
  });
}

function resolveTableRows(
  block: Extract<CardBlock, { type: 'table' }>,
  scope: RenderScope,
): string[][] {
  const keys = block.columnKeys ?? block.columns;
  if (!isExprRef(block.rows)) {
    return block.rows.map((row) => row.map((cell) => resolveString(cell, scope, '')));
  }
  const evaluated = evalExpr(block.rows.$expr, scope, []);
  if (!Array.isArray(evaluated)) return [];
  const out: string[][] = [];
  for (const row of evaluated) {
    if (Array.isArray(row)) {
      const cells = block.columns.map((_, idx) => {
        const v = row[idx];
        return v === null || v === undefined ? '' : String(v);
      });
      out.push(cells);
    } else if (row && typeof row === 'object') {
      const rec = row as Record<string, unknown>;
      const cells = keys.map((k, idx) => {
        const colName = block.columns[idx];
        const raw =
          Object.prototype.hasOwnProperty.call(rec, k)
            ? rec[k]
            : Object.prototype.hasOwnProperty.call(rec, colName)
              ? rec[colName]
              : Object.prototype.hasOwnProperty.call(rec, k.toLowerCase())
                ? rec[k.toLowerCase()]
                : '';
        return raw === null || raw === undefined ? '' : String(raw);
      });
      out.push(cells);
    }
  }
  return out;
}

function normalizeResolvedCardTone(raw: string): CardTone {
  const s = raw.trim().toLowerCase();
  switch (s) {
    case 'good':
    case 'positive':
      return 'good';
    case 'ok':
    case 'success':
      return 'ok';
    case 'warn':
    case 'warning':
      return 'warn';
    case 'bad':
    case 'negative':
      return 'bad';
    case 'danger':
    case 'error':
      return 'danger';
    case 'info':
      return 'info';
    default:
      return 'neutral';
  }
}

function normalizeResolvedCalloutTone(raw: string): CardCalloutTone {
  const s = raw.trim().toLowerCase();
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

function normalizeResolvedProgressTone(raw: string): CardProgressTone {
  return normalizeResolvedCalloutTone(raw);
}

function normalizeResolvedStepStatus(raw: string): CardProgressStepStatus {
  const s = raw.trim().toLowerCase();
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
    case 'pending':
    default:
      return 'pending';
  }
}

function resolveProgressSteps(
  rawSteps: Extract<CardBlock, { type: 'progress' }>['steps'],
  scope: RenderScope,
): Array<{ label: string; status: CardProgressStepStatus; detail?: string }> | undefined {
  if (rawSteps === undefined) return undefined;
  if (!isExprRef(rawSteps)) {
    return rawSteps.map((s) => ({
      label: resolveString(s.label, scope, ''),
      status: normalizeResolvedStepStatus(resolveString(s.status, scope, 'pending')),
      ...(s.detail !== undefined ? { detail: resolveString(s.detail, scope, '') || undefined } : {}),
    }));
  }
  const evaluated = evalExpr(rawSteps.$expr, scope, []);
  if (!Array.isArray(evaluated)) return [];
  const out: Array<{ label: string; status: CardProgressStepStatus; detail?: string }> = [];
  for (const entry of evaluated) {
    if (!entry || typeof entry !== 'object' || Array.isArray(entry)) continue;
    const rec = entry as Record<string, unknown>;
    const labelVal = rec.label;
    const label =
      labelVal === null || labelVal === undefined
        ? ''
        : typeof labelVal === 'string'
          ? labelVal
          : String(labelVal);
    if (!label) continue;
    const statusRaw = rec.status === null || rec.status === undefined ? 'pending' : String(rec.status);
    const detailRaw =
      rec.detail !== undefined && rec.detail !== null ? String(rec.detail) : undefined;
    out.push({
      label,
      status: normalizeResolvedStepStatus(statusRaw),
      ...(detailRaw ? { detail: detailRaw } : {}),
    });
  }
  return out;
}

function resolveRepeatItems(items: string | unknown[], scope: RenderScope): unknown[] {
  if (Array.isArray(items)) return items;
  const raw = evalExpr(items, scope, []);
  return Array.isArray(raw) ? raw : [];
}

function buildRepeatItemKey(
  keyPath: string,
  keyExpr: string | undefined,
  childScope: RenderScope,
  idx: number,
  seen: Map<string, number>,
  used: Set<string>,
): string {
  let base: string;
  if (keyExpr) {
    const raw = evalExpr(keyExpr, childScope, idx);
    if (typeof raw === 'string' && raw.length > 0) {
      base = raw;
    } else if (typeof raw === 'number' && Number.isFinite(raw)) {
      base = String(raw);
    } else {
      base = String(idx);
    }
  } else {
    base = String(idx);
  }
  let n = seen.get(base) ?? 0;
  let candidate = n === 0 ? base : `${base}#${n}`;
  while (used.has(candidate)) {
    n += 1;
    candidate = `${base}#${n}`;
  }
  seen.set(base, n + 1);
  used.add(candidate);
  return `${keyPath}:r:${candidate}`;
}

function fallbackCopyText(text: string): boolean {
  if (typeof document === 'undefined' || !document.body) return false;
  const textarea = document.createElement('textarea');
  textarea.value = text;
  textarea.setAttribute('readonly', '');
  textarea.style.position = 'fixed';
  textarea.style.opacity = '0';
  textarea.style.pointerEvents = 'none';
  document.body.appendChild(textarea);
  textarea.select();
  let ok = false;
  try {
    ok = typeof document.execCommand === 'function' && document.execCommand('copy');
  } catch {
    ok = false;
  } finally {
    document.body.removeChild(textarea);
  }
  return ok;
}

function toneTextClass(tone: CardTone): string {
  switch (tone) {
    case 'good':
    case 'ok':
      return 'text-[var(--ok-ink,var(--ok))]';
    case 'bad':
    case 'danger':
      return 'text-danger-ink';
    case 'warn':
      return 'text-warn-ink';
    case 'info':
      return 'text-info-ink';
    default:
      return 'text-fg-dim';
  }
}

function hostnameOf(url: string): string {
  try {
    return new URL(url).hostname;
  } catch {
    return '';
  }
}

const Label = ({ children }: { children: ReactNode }) => (
  <div className="font-mono text-[10px] uppercase tracking-[0.12em] text-fg-dim">{children}</div>
);

function Fields({
  items,
  scope,
}: {
  items: Extract<CardBlock, { type: 'fields' }>['items'];
  scope: RenderScope;
}) {
  return (
    <div className="flex flex-wrap gap-x-7 gap-y-3">
      {items.map((f, i) => {
        const label = resolveString(f.label, scope, '');
        const value = resolveString(f.value, scope, '—');
        const unit = f.unit !== undefined ? resolveString(f.unit, scope, '') : '';
        const change = f.change !== undefined ? resolveString(f.change, scope, '') : '';
        const tone = normalizeResolvedCardTone(resolveString(f.tone, scope, 'neutral'));
        const sparkline = f.sparkline !== undefined ? resolveNumberArray(f.sparkline, scope) : [];

        return (
          <div key={i} className="min-h-[54px] min-w-0">
            <Label>{label}</Label>
            <div className="mt-0.5 flex items-baseline gap-1 text-[21px] font-semibold leading-tight tracking-[-0.01em] tabular-nums">
              <span>{value}</span>
              {unit && <span className="font-mono text-[12px] font-normal text-fg-dim">{unit}</span>}
            </div>
            {change && (
              <div className={cn('font-mono text-[11px]', toneTextClass(tone))}>
                {change}
              </div>
            )}
            {sparkline.length >= 2 && (
              <CardMetricSparkline values={sparkline} tone={tone} label={label} />
            )}
          </div>
        );
      })}
    </div>
  );
}

/** Zero-exfiltration click-to-load placeholder for external HTTPS images. */
export function CardExternalImage({ url, alt }: { url: string; alt?: string }) {
  const [imgState, setImgState] = useState<{
    url: string;
    phase: 'loading' | 'loaded' | 'failed';
    blobUrl: string | null;
  } | null>(null);
  const abortRef = useRef<AbortController | null>(null);
  const blobUrlRef = useRef<string | null>(null);
  const host = hostnameOf(url);

  useEffect(() => {
    abortRef.current?.abort();
    abortRef.current = null;
    if (blobUrlRef.current) {
      URL.revokeObjectURL(blobUrlRef.current);
      blobUrlRef.current = null;
    }
    setImgState(null);
    return () => {
      abortRef.current?.abort();
      abortRef.current = null;
      if (blobUrlRef.current) {
        URL.revokeObjectURL(blobUrlRef.current);
        blobUrlRef.current = null;
      }
    };
  }, [url]);

  const activeState = imgState && imgState.url === url ? imgState : null;
  const loadPhase = activeState?.phase ?? 'idle';
  const blobUrl = activeState?.phase === 'loaded' ? activeState.blobUrl : null;

  const handleLoad = async () => {
    if (loadPhase === 'loading') return;
    const targetUrl = url;
    abortRef.current?.abort();
    const controller = new AbortController();
    abortRef.current = controller;
    setImgState({ url: targetUrl, phase: 'loading', blobUrl: null });
    try {
      const nextUrl = await fetchExternalImageBlobUrl(targetUrl, controller.signal);
      if (controller.signal.aborted) {
        URL.revokeObjectURL(nextUrl);
        return;
      }
      if (blobUrlRef.current) {
        URL.revokeObjectURL(blobUrlRef.current);
      }
      blobUrlRef.current = nextUrl;
      setImgState({ url: targetUrl, phase: 'loaded', blobUrl: nextUrl });
    } catch {
      if (controller.signal.aborted) return;
      if (blobUrlRef.current) {
        URL.revokeObjectURL(blobUrlRef.current);
        blobUrlRef.current = null;
      }
      setImgState({ url: targetUrl, phase: 'failed', blobUrl: null });
    }
  };

  if (loadPhase === 'loaded' && blobUrl) {
    return (
      <img
        src={blobUrl}
        alt={alt || ''}
        className="max-h-80 max-w-full rounded border border-line"
        loading="lazy"
        referrerPolicy="no-referrer"
        onError={() => {
          if (blobUrlRef.current) {
            URL.revokeObjectURL(blobUrlRef.current);
            blobUrlRef.current = null;
          }
          setImgState({ url, phase: 'failed', blobUrl: null });
        }}
      />
    );
  }

  const failed = loadPhase === 'failed';
  const loading = loadPhase === 'loading';

  return (
    <div
      data-testid="card-external-image-placeholder"
      className="flex flex-wrap items-center gap-3 rounded-md border border-line bg-panel-2/60 px-3 py-2.5 text-[12.5px] text-fg"
    >
      <ImageIcon className="h-4 w-4 flex-none text-fg-dim" aria-hidden="true" />
      <div className="min-w-0 flex-1">
        <div className="truncate font-medium text-fg">{alt || tr('ui.cards.infoCard.externalImage')}</div>
        <div className="flex flex-wrap items-center gap-1.5 font-mono text-[11px] text-fg-dim">
          {host && <span>{host}</span>}
          {failed && <span className="text-warn-ink">{tr('ui.cards.infoCard.blockedOrUnavailable')}</span>}
        </div>
      </div>
      <div className="flex flex-none items-center gap-1.5">
        {!failed && (
          <button
            type="button"
            disabled={loading}
            onClick={() => void handleLoad()}
            className="inline-flex min-h-11 items-center gap-1 rounded border border-line bg-panel px-2.5 py-1 text-[12px] font-medium text-fg transition-colors hover:border-fg-dim disabled:cursor-wait disabled:opacity-60 md:min-h-8"
          >
            {loading && <Loader2 className="h-3.5 w-3.5 animate-spin" aria-hidden="true" />}
            {tr('ui.cards.infoCard.loadImage')}
          </button>
        )}
        <a
          href={url}
          target="_blank"
          rel="noopener noreferrer nofollow"
          className="inline-flex min-h-11 items-center gap-1 rounded border border-line bg-panel px-2.5 py-1 text-[12px] text-fg-dim transition-colors hover:border-fg-dim hover:text-fg md:min-h-8"
        >
          <span>{tr('ui.cards.infoCard.open')}</span>
          <ExternalLink className="h-3 w-3" aria-hidden="true" />
        </a>
      </div>
    </div>
  );
}

/** A link button: a page of this app opens in place, external links open in a new tab with a domain badge. */
function CardLink({ url, label }: { url: string; label: string }) {
  const routed = useInRouterContext();
  if (!isSafeCardLinkUrl(url)) return null;

  const style =
    'inline-flex min-h-11 items-center gap-1.5 rounded-full border border-line bg-panel px-3 py-1 text-[13px] transition-colors hover:border-fg-dim md:min-h-0';

  if (url.startsWith('/') && !url.startsWith('//')) {
    return routed ? (
      <Link to={url} className={style}>
        {label}
      </Link>
    ) : (
      <a href={url} className={style}>
        {label}
      </a>
    );
  }

  const host = hostnameOf(url);
  return (
    <a href={url} target="_blank" rel="noopener noreferrer nofollow" className={style}>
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

function ActionButtonRow({
  buttons,
  scope,
  runtime,
  keyPrefix,
}: {
  buttons: CardButton[];
  scope: RenderScope;
  runtime: RenderRuntime;
  keyPrefix: string;
}) {
  return (
    <div className="flex flex-wrap gap-2">
      {buttons.map((b, i) => {
        const label = resolveString(b.label, scope, 'Action');
        const btnKey = `${keyPrefix}:${i}`;
        const kind = b.kind ?? (b.url ? 'link' : b.ops?.length ? 'local' : 'agent_message');

        if (kind === 'link' || b.url) {
          return b.url ? <CardLink key={btnKey} url={b.url} label={label} /> : null;
        }

        const isAgentMsg = kind === 'agent_message';
        const isLockedByPress = isAgentMsg && !b.repeatable && Boolean(runtime.pressed);
        const isThisPressed = isAgentMsg && !b.repeatable && runtime.pressed === label;
        const isCopied = kind === 'copy' && runtime.copiedKey === btnKey;

        return (
          <button
            key={btnKey}
            type="button"
            onClick={() => runtime.onButtonClick(b, scope, btnKey)}
            disabled={isLockedByPress}
            aria-pressed={isAgentMsg && !b.repeatable ? isThisPressed : undefined}
            className={cn(
              'inline-flex min-h-11 items-center gap-1.5 rounded-full border px-3 py-1 text-[13px] transition-colors motion-reduce:transition-none md:min-h-0',
              isThisPressed
                ? 'border-transparent bg-accent text-accent-foreground'
                : isLockedByPress
                  ? 'border-line bg-panel opacity-45'
                  : b.style === 'danger'
                    ? 'border-line bg-panel hover:border-danger hover:text-danger-ink'
                    : b.style === 'primary'
                      ? 'border-accent-ink bg-panel text-accent-ink hover:bg-accent/10'
                      : 'border-line bg-panel hover:border-fg-dim',
            )}
          >
            {isThisPressed && <span aria-hidden="true">✓</span>}
            {kind === 'copy' &&
              (isCopied ? (
                <Check className="h-3.5 w-3.5 text-[var(--ok-ink,var(--ok))]" aria-hidden="true" />
              ) : (
                <Copy className="h-3.5 w-3.5 text-fg-dim" aria-hidden="true" />
              ))}
            {kind === 'stage' && (
              <Maximize2 className="h-3.5 w-3.5 text-fg-dim" aria-hidden="true" />
            )}
            <span>{isCopied ? tr('ui.cards.infoCard.copied') : label}</span>
          </button>
        );
      })}
    </div>
  );
}

interface ExpandedNode {
  key: string;
  node: ReactNode;
}

function expandBlockNodes(
  block: CardBlock,
  scope: RenderScope,
  runtime: RenderRuntime,
  keyPath: string,
  allowInlineActions: boolean,
  isRepeated = false,
): ExpandedNode[] {
  // Block-level repeat: keep visibleWhen on templateBlock so it evaluates per item against childScope (UI-4)
  if (block.repeat) {
    const rep = block.repeat;
    const rawItems = resolveRepeatItems(rep.items, scope);
    if (rawItems.length === 0) return [];
    const capped = rawItems.slice(0, MAX_REPEAT_ITEMS);
    const templateBlock: CardBlock = rep.template
      ? block.visibleWhen && !rep.template.visibleWhen
        ? { ...rep.template, visibleWhen: block.visibleWhen }
        : rep.template
      : { ...block, repeat: undefined };
    const seen = new Map<string, number>();
    const used = new Set<string>();
    const out: ExpandedNode[] = [];
    capped.forEach((entry, idx) => {
      const childState: Record<string, ExprValue> =
        rep.as && rep.as !== 'item' && !isBlockedKey(rep.as)
          ? { ...scope.state, [rep.as]: entry as ExprValue }
          : scope.state;
      const childScope: RenderScope = { state: childState, item: entry, index: idx };
      const itemKey = buildRepeatItemKey(keyPath, rep.keyExpr, childScope, idx, seen, used);
      out.push(...expandBlockNodes(templateBlock, childScope, runtime, itemKey, true, true));
    });
    return out;
  }

  // visibleWhen guard
  if (block.visibleWhen) {
    const visible = evalExpr(block.visibleWhen, scope, false);
    if (!isTruthyExpr(visible)) return [];
  }

  // Standalone repeat block
  if (block.type === 'repeat') {
    const rawItems = resolveRepeatItems(block.items, scope);
    if (rawItems.length === 0) return [];
    const capped = rawItems.slice(0, MAX_REPEAT_ITEMS);
    const seen = new Map<string, number>();
    const used = new Set<string>();
    const out: ExpandedNode[] = [];
    capped.forEach((entry, idx) => {
      const childState: Record<string, ExprValue> =
        block.as && block.as !== 'item' && !isBlockedKey(block.as)
          ? { ...scope.state, [block.as]: entry as ExprValue }
          : scope.state;
      const childScope: RenderScope = { state: childState, item: entry, index: idx };
      const itemKey = buildRepeatItemKey(keyPath, block.keyExpr, childScope, idx, seen, used);
      out.push(...expandBlockNodes(block.template, childScope, runtime, itemKey, true, true));
    });
    return out;
  }

  const rendered = renderSingleBlock(block, scope, runtime, keyPath, allowInlineActions);
  if (rendered === null || rendered === undefined) return [];
  return [{ key: !isRepeated && block.id ? block.id : keyPath, node: rendered }];
}

function renderSingleBlock(
  block: CardBlock,
  scope: RenderScope,
  runtime: RenderRuntime,
  keyPath: string,
  allowInlineActions: boolean,
): ReactNode {
  switch (block.type) {
    case 'text': {
      const text = resolveString(block.text, scope, '');
      if (!text) return null;
      return (
        <div className="md break-words text-[14px]">
          <Suspense fallback={<div className="whitespace-pre-wrap">{text}</div>}>
            <MarkdownMessage content={text} />
          </Suspense>
        </div>
      );
    }

    case 'fields':
      return <Fields items={block.items} scope={scope} />;

    case 'table': {
      const title = block.title !== undefined ? resolveString(block.title, scope, '') : undefined;
      const rows = resolveTableRows(block, scope);
      const selKey = block.selectStateKey;
      const rawSel = selKey ? runtime.state[selKey] : undefined;
      const selectedRowIndex =
        typeof rawSel === 'number' && Number.isInteger(rawSel) ? rawSel : null;
      return (
        <CardTable
          title={title || undefined}
          columns={block.columns}
          rows={rows}
          numeric={block.numeric}
          searchable={block.searchable}
          sortable={block.sortable}
          maxVisibleRows={block.maxVisibleRows}
          layoutMode={runtime.layoutMode}
          selectedRowIndex={selectedRowIndex}
          onSelectRow={selKey ? (idx) => runtime.setKey(selKey, idx) : undefined}
        />
      );
    }

    case 'chart': {
      const title = block.title !== undefined ? resolveString(block.title, scope, '') : undefined;
      const unit = block.unit !== undefined ? resolveString(block.unit, scope, '') : undefined;
      const labels = resolveStringArray(block.labels, scope);
      const series = block.series.map((s) => ({
        name: resolveString(s.name, scope, ''),
        values: resolveNumberArray(s.values, scope),
      }));
      const referenceLine = block.referenceLine
        ? {
            value: resolveNumber(block.referenceLine.value, scope, 0),
            ...(block.referenceLine.label !== undefined
              ? { label: resolveString(block.referenceLine.label, scope, '') }
              : {}),
          }
        : undefined;

      const selKey = block.selectStateKey;
      let selectedIndex: number | undefined;
      if (selKey) {
        const cur = runtime.state[selKey];
        if (typeof cur === 'number' && Number.isInteger(cur) && cur >= 0 && cur < labels.length) {
          selectedIndex = cur;
        } else if (typeof cur === 'string') {
          const found = labels.indexOf(cur);
          if (found >= 0) selectedIndex = found;
        }
      }

      const handleSelectPoint = selKey
        ? (index: number, label: string) => {
            const existing = runtime.state[selKey];
            const seed = runtime.card.state?.[selKey];
            if (typeof existing === 'string' || typeof seed === 'string') {
              runtime.setKey(selKey, label);
            } else {
              runtime.setKey(selKey, index);
            }
          }
        : undefined;

      return (
        <div className="min-w-0">
          {(title || unit) && <Label>{[title, unit].filter(Boolean).join(' · ')}</Label>}
          <div className="mt-1.5">
            <CardChart
              chart={{
                type: 'chart',
                kind: block.kind,
                title: title || undefined,
                unit: unit || undefined,
                labels,
                series,
                referenceLine,
              }}
              referenceLine={referenceLine}
              selectedIndex={selectedIndex}
              onSelectPoint={handleSelectPoint}
            />
          </div>
        </div>
      );
    }

    case 'image': {
      const classified = classifyCardImageUrl(block.url);
      if (!classified.ok) return null;
      const isExternal = classified.external || Boolean(block.external);
      if (isExternal) {
        return <CardExternalImage key={classified.url} url={classified.url} alt={block.alt} />;
      }
      return (
        <img
          src={classified.url}
          alt={block.alt || ''}
          className="max-h-80 max-w-full rounded border border-line"
          loading="lazy"
          referrerPolicy="no-referrer"
        />
      );
    }

    case 'divider':
      return <hr className="border-line" />;

    case 'section': {
      const title = block.title !== undefined ? resolveString(block.title, scope, '') : '';
      return (
        <div className="space-y-3">
          {title && <div className="text-[14px] font-semibold">{title}</div>}
          <BlockList
            blocks={block.blocks}
            scope={scope}
            runtime={runtime}
            keyPrefix={`${keyPath}:sec`}
            allowInlineActions={allowInlineActions}
          />
        </div>
      );
    }

    case 'stack': {
      const dir = block.direction ?? 'vertical';
      const gap = GAP_CLASS[block.gap ?? 'md'];
      const surface = SURFACE_CLASS[block.surface ?? 'none'];
      const items = block.blocks.flatMap((child, idx) =>
        expandBlockNodes(child, scope, runtime, `${keyPath}:st:${idx}`, true),
      );
      if (items.length === 0) return null;
      return (
        <div
          className={cn(
            'flex min-w-0',
            dir === 'horizontal' ? 'cui-stack-row' : 'flex-col',
            gap,
            surface,
            block.divider && (dir === 'horizontal' ? 'cui-stack-row-divide' : 'divide-y divide-line'),
          )}
        >
          {items.map(({ key, node }) => (
            <div key={key} className="min-w-0">
              {node}
            </div>
          ))}
        </div>
      );
    }

    case 'grid': {
      const cols = block.cols ?? 2;
      const gap = GAP_CLASS[block.gap ?? 'md'];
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
      const style =
        cols === 'auto' && block.minColWidth
          ? ({ '--cui-min-col': `${block.minColWidth}px` } as React.CSSProperties)
          : undefined;
      const items = block.blocks.flatMap((child, idx) =>
        expandBlockNodes(child, scope, runtime, `${keyPath}:gr:${idx}`, true),
      );
      if (items.length === 0) return null;

      return (
        <div className={cn(gridClass, gap)} style={style}>
          {items.map(({ key, node }) => (
            <div key={key} className="min-w-0">
              {node}
            </div>
          ))}
        </div>
      );
    }

    case 'tabs': {
      const tabKey = block.stateKey;
      const controlledValue =
        tabKey && typeof runtime.state[tabKey] === 'string'
          ? (runtime.state[tabKey] as string)
          : undefined;

      return (
        <CardTabs
          variant={block.variant ?? 'underline'}
          value={tabKey ? (controlledValue ?? block.defaultTab ?? block.tabs[0]?.id ?? '') : undefined}
          defaultValue={block.defaultTab}
          onValueChange={tabKey ? (nextId) => runtime.setKey(tabKey, nextId) : undefined}
          tabs={block.tabs.map((t, ti) => ({
            id: t.id,
            label: resolveString(t.label, scope, t.id),
            content: (
              <div className="space-y-3">
                <BlockList
                  blocks={t.blocks}
                  scope={scope}
                  runtime={runtime}
                  keyPrefix={`${keyPath}:tab:${ti}`}
                  allowInlineActions
                />
              </div>
            ),
          }))}
        />
      );
    }

    case 'diff':
      return (
        <CardDiff
          title={block.title !== undefined ? resolveString(block.title, scope, '') || undefined : undefined}
          before={resolveString(block.before, scope, '')}
          after={resolveString(block.after, scope, '')}
          beforeLabel={
            block.beforeLabel !== undefined
              ? resolveString(block.beforeLabel, scope, 'Before')
              : undefined
          }
          afterLabel={
            block.afterLabel !== undefined
              ? resolveString(block.afterLabel, scope, 'After')
              : undefined
          }
          language={block.language}
          layout={block.layout}
          collapseUnchanged={block.collapseUnchanged}
        />
      );

    case 'code':
      return (
        <CardCode
          code={resolveString(block.code, scope, '')}
          language={block.language}
          filename={
            block.filename !== undefined ? resolveString(block.filename, scope, '') || undefined : undefined
          }
          highlightLines={block.highlightLines}
          showLineNumbers={block.showLineNumbers}
          copyable={block.copyable}
        />
      );

    case 'callout':
      return (
        <CardCallout
          title={block.title !== undefined ? resolveString(block.title, scope, '') || undefined : undefined}
          text={resolveString(block.text, scope, '')}
          tone={normalizeResolvedCalloutTone(resolveString(block.tone, scope, 'neutral'))}
          collapsible={block.collapsible}
          defaultCollapsed={block.defaultCollapsed}
        />
      );

    case 'progress':
      return (
        <CardProgress
          mode={block.mode}
          label={block.label !== undefined ? resolveString(block.label, scope, '') || undefined : undefined}
          value={block.value !== undefined ? resolveNumber(block.value, scope, 0) : undefined}
          max={block.max !== undefined ? resolveNumber(block.max, scope, 100) : undefined}
          tone={normalizeResolvedProgressTone(resolveString(block.tone, scope, 'neutral'))}
          steps={resolveProgressSteps(block.steps, scope)}
        />
      );

    case 'slider': {
      const rawVal = runtime.state[block.stateKey];
      const numVal =
        typeof rawVal === 'number' && Number.isFinite(rawVal)
          ? rawVal
          : typeof rawVal === 'string' && rawVal.trim() !== '' && Number.isFinite(Number(rawVal))
            ? Number(rawVal)
            : block.min;
      return (
        <CardSlider
          label={resolveString(block.label, scope, block.stateKey)}
          value={numVal}
          min={block.min}
          max={block.max}
          step={block.step}
          unit={block.unit}
          format={block.format}
          currency={block.currency}
          disabled={Boolean(block.disabled)}
          description={
            block.description !== undefined
              ? resolveString(block.description, scope, '') || undefined
              : undefined
          }
          onChange={(next) => runtime.setKey(block.stateKey, next)}
        />
      );
    }

    case 'toggle': {
      const checked = Boolean(runtime.state[block.stateKey]);
      return (
        <CardToggle
          label={resolveString(block.label, scope, block.stateKey)}
          checked={checked}
          disabled={Boolean(block.disabled)}
          description={
            block.description !== undefined
              ? resolveString(block.description, scope, '') || undefined
              : undefined
          }
          onChange={(next) => runtime.setKey(block.stateKey, next)}
        />
      );
    }

    case 'select': {
      const rawVal = runtime.state[block.stateKey];
      const value =
        rawVal !== undefined && rawVal !== null
          ? String(rawVal)
          : block.options[0]?.value ?? '';
      return (
        <CardSelect
          label={resolveString(block.label, scope, block.stateKey)}
          value={value}
          options={block.options}
          variant={block.variant}
          disabled={Boolean(block.disabled)}
          description={
            block.description !== undefined
              ? resolveString(block.description, scope, '') || undefined
              : undefined
          }
          onChange={(next) => runtime.setKey(block.stateKey, next)}
        />
      );
    }

    case 'input': {
      const rawVal = runtime.state[block.stateKey];
      const value =
        typeof rawVal === 'number' || typeof rawVal === 'string'
          ? rawVal
          : '';
      return (
        <CardInput
          label={resolveString(block.label, scope, block.stateKey)}
          value={value}
          inputType={block.inputType}
          placeholder={block.placeholder}
          unit={block.unit}
          min={block.min}
          max={block.max}
          step={block.step}
          disabled={Boolean(block.disabled)}
          description={
            block.description !== undefined
              ? resolveString(block.description, scope, '') || undefined
              : undefined
          }
          onChange={(next) => runtime.setKey(block.stateKey, next)}
        />
      );
    }

    case 'embed':
      return (
        <CardEmbed
          title={block.title}
          html={block.html}
          fallback={block.fallback}
          height={block.height}
          streaming={runtime.streaming}
        />
      );

    case 'actions': {
      if (!allowInlineActions) return null;
      return (
        <ActionButtonRow
          buttons={block.buttons}
          scope={scope}
          runtime={runtime}
          keyPrefix={keyPath}
        />
      );
    }

    default:
      return null;
  }
}

/** Blocks in order; a chart next to a table share a row on wide containers. */
function BlockList({
  blocks,
  scope,
  runtime,
  keyPrefix,
  allowInlineActions,
}: {
  blocks: CardBlock[];
  scope: RenderScope;
  runtime: RenderRuntime;
  keyPrefix: string;
  allowInlineActions: boolean;
}) {
  const out: ReactNode[] = [];
  for (let i = 0; i < blocks.length; i += 1) {
    const b = blocks[i];
    if (b.type === 'actions' && !allowInlineActions && !b.repeat) continue;
    const next = blocks[i + 1];
    if (
      next &&
      !b.repeat &&
      !next.repeat &&
      b.type !== 'repeat' &&
      next.type !== 'repeat' &&
      !b.visibleWhen &&
      !next.visibleWhen &&
      ((b.type === 'chart' && next.type === 'table') || (b.type === 'table' && next.type === 'chart'))
    ) {
      out.push(
        <div key={b.id || `${keyPrefix}:pair:${i}`} className="cui-grid-cols-2 gap-5">
          {renderSingleBlock(b, scope, runtime, `${keyPrefix}:${i}`, allowInlineActions)}
          {renderSingleBlock(next, scope, runtime, `${keyPrefix}:${i + 1}`, allowInlineActions)}
        </div>,
      );
      i += 1;
    } else {
      const expanded = expandBlockNodes(b, scope, runtime, `${keyPrefix}:${i}`, allowInlineActions);
      for (const item of expanded) {
        out.push(
          <div key={item.key} className="min-w-0">
            {item.node}
          </div>,
        );
      }
    }
  }
  return <>{out}</>;
}

/** Collect footer actions from top-level blocks and v1 `section` blocks (respecting `visibleWhen`). */
function collectFooterButtons(blocks: CardBlock[], scope: RenderScope): CardButton[] {
  const out: CardButton[] = [];
  for (const b of blocks) {
    if (b.repeat || b.type === 'repeat') continue;
    if (b.visibleWhen && !isTruthyExpr(evalExpr(b.visibleWhen, scope, false))) continue;
    if (b.type === 'actions') {
      out.push(...b.buttons);
    } else if (b.type === 'section') {
      out.push(...collectFooterButtons(b.blocks, scope));
    }
  }
  return out;
}

function executeLocalOps(
  ops: CardLocalOp[],
  scope: RenderScope,
  runtime: Pick<RenderRuntime, 'state' | 'patch' | 'reset' | 'setKey'>,
  seed: Record<string, unknown> = {},
  derived?: Record<string, string>,
): void {
  let updates: Record<string, unknown> = {};
  let hasUpdates = false;
  let workingState: Record<string, ExprValue> = { ...scope.state };

  for (const op of ops) {
    if (op.op === 'reset') {
      if (op.keys && op.keys.length > 0) {
        for (const key of op.keys) {
          if (!isBlockedKey(key)) {
            updates[key] = undefined;
            hasUpdates = true;
            if (Object.prototype.hasOwnProperty.call(seed, key)) {
              workingState[key] = seed[key] as ExprValue;
            } else {
              delete workingState[key];
            }
          }
        }
        if (derived) {
          workingState = evaluateDerived(workingState, derived);
        }
      } else {
        runtime.reset();
        updates = {};
        hasUpdates = false;
        workingState = derived
          ? evaluateDerived({ ...seed }, derived)
          : ({ ...seed } as Record<string, ExprValue>);
      }
      continue;
    }

    if (isBlockedKey(op.key)) continue;

    let mutated = false;
    if (op.op === 'toggle') {
      const next = !workingState[op.key];
      workingState[op.key] = next;
      updates[op.key] = next;
      hasUpdates = true;
      mutated = true;
    } else if (op.op === 'inc') {
      const cur = typeof workingState[op.key] === 'number' ? (workingState[op.key] as number) : 0;
      let next = cur + (op.delta ?? 1);
      if (op.min !== undefined) next = Math.max(op.min, next);
      if (op.max !== undefined) next = Math.min(op.max, next);
      workingState[op.key] = next;
      updates[op.key] = next;
      hasUpdates = true;
      mutated = true;
    } else if (op.op === 'set') {
      let nextVal: unknown;
      if (op.expr) {
        nextVal = evalExpr(op.expr, { ...scope, state: workingState }, null);
      } else if (isExprRef(op.value)) {
        nextVal = evalExpr(op.value.$expr, { ...scope, state: workingState }, null);
      } else {
        nextVal = op.value;
      }
      workingState[op.key] = nextVal as ExprValue;
      updates[op.key] = nextVal;
      hasUpdates = true;
      mutated = true;
    }

    if (mutated && derived) {
      workingState = evaluateDerived(workingState, derived);
    }
  }

  if (hasUpdates) {
    runtime.patch(updates);
  }
}

export interface InfoCardProps {
  card: Card;
  sessionId?: string;
  layoutMode?: 'inline' | 'stage';
  streaming?: boolean;
}

/** Style C reactive InfoCard (v1 & v2): reads as part of the reply with a left
 *  accent rule inline, or full-width inside Dynamic Stage. Supports reactive
 *  state/derived expressions, all 16 primitives, Stage pop-out & Save as Artifact. */
export function InfoCard({
  card,
  sessionId,
  layoutMode = 'inline',
  streaming = false,
}: InfoCardProps) {
  const stage = useOptionalStage();
  const resolvedSessionId = sessionId ?? stage?.chatSlots?.sessionId ?? undefined;

  const {
    state,
    pressed: storedPressed,
    setKey,
    patch,
    reset,
    setPressed: setStoredPressed,
  } = useCardState(resolvedSessionId, card.id, card.state, card.derived);

  const [pendingPress, setPendingPress] = useState<string | null>(null);
  const [note, setNote] = useState<string | null>(null);
  const [copiedKey, setCopiedKey] = useState<string | null>(null);
  const [savingArtifact, setSavingArtifact] = useState(false);
  const [savedArtifact, setSavedArtifact] = useState<boolean>(false);
  const [saveError, setSaveError] = useState<string | null>(null);
  const copiedTimerRef = useRef<ReturnType<typeof setTimeout>>();
  const savedTimerRef = useRef<ReturnType<typeof setTimeout>>();

  useEffect(() => {
    return () => {
      clearTimeout(copiedTimerRef.current);
      clearTimeout(savedTimerRef.current);
    };
  }, []);

  useEffect(() => {
    registerInteractiveCard(resolvedSessionId, card);
  }, [resolvedSessionId, card]);

  const effectivePressed = pendingPress ?? storedPressed;
  const rootScope: RenderScope = { state };
  const footerButtons = collectFooterButtons(card.blocks, rootScope);

  const handleButtonClick = (button: CardButton, scope: RenderScope, btnKey: string) => {
    const kind = button.kind ?? (button.url ? 'link' : button.ops?.length ? 'local' : 'agent_message');

    if (kind === 'local' && button.ops) {
      executeLocalOps(button.ops, scope, { state, patch, reset, setKey }, card.state ?? {}, card.derived);
      return;
    }

    if (kind === 'stage') {
      if (!stage) {
        setNote(tr('ui.cards.infoCard.stageViewIsAvailableIn'));
        return;
      }
      registerInteractiveCard(resolvedSessionId, card);
      const opened = stage.openStage(
        button.stageTarget ?? {
          kind: 'interactive',
          cardId: card.id,
          sessionId: resolvedSessionId,
          title: card.title,
        },
      );
      if (opened === null) {
        setNote(tr('ui.cards.infoCard.couldNotOpenStageView'));
      } else {
        setNote(null);
      }
      return;
    }

    if (kind === 'copy') {
      const textToCopy = resolveString(
        button.copyText ?? button.value ?? button.label,
        scope,
        '',
      );
      if (!textToCopy) return;
      const onCopySuccess = () => {
        setNote(null);
        setCopiedKey(btnKey);
        clearTimeout(copiedTimerRef.current);
        copiedTimerRef.current = setTimeout(
          () => setCopiedKey((cur) => (cur === btnKey ? null : cur)),
          1500,
        );
      };
      const tryFallback = () => {
        if (fallbackCopyText(textToCopy)) {
          onCopySuccess();
        } else {
          setNote(tr('ui.cards.infoCard.couldNotCopyToClipboard'));
        }
      };
      if (navigator.clipboard?.writeText) {
        void navigator.clipboard.writeText(textToCopy).then(onCopySuccess, tryFallback);
      } else {
        tryFallback();
      }
      return;
    }

    if (kind === 'agent_message') {
      if (!button.repeatable && effectivePressed) return;
      const resolvedLabel = resolveString(button.label, scope, button.action || 'button');
      const resolvedValue =
        button.value !== undefined ? resolveString(button.value, scope, '') : undefined;
      const resolvedButton: CardButton = {
        ...button,
        label: resolvedLabel,
        ...(resolvedValue ? { value: resolvedValue } : { value: undefined }),
      };
      const sent = requestCardAction(buttonMessage(card, resolvedButton, state));
      if (!sent) {
        setNote(tr('ui.cards.infoCard.buttonsWorkInTheChat'));
        return;
      }
      setNote(null);
      if (!button.repeatable) {
        setPendingPress(resolvedLabel);
        void sent.then((ok) => {
          setPendingPress(null);
          if (ok) {
            setStoredPressed(resolvedLabel);
          } else {
            setNote(tr('ui.cards.infoCard.couldnTSendThatCheck'));
          }
        });
      } else {
        void sent.then((ok) => {
          if (!ok) {
            setNote(tr('ui.cards.infoCard.couldnTSendThatCheck'));
          }
        });
      }
    }
  };

  const handleExpandInStage = () => {
    if (!stage) return;
    registerInteractiveCard(resolvedSessionId, card);
    const opened = stage.openStage({
      kind: 'interactive',
      cardId: card.id,
      sessionId: resolvedSessionId,
      title: card.title,
    });
    if (opened === null) {
      setNote(tr('ui.cards.infoCard.couldNotOpenStageView'));
    } else {
      setNote(null);
    }
  };

  const handleSaveAsArtifact = async () => {
    if (savingArtifact) return;
    setSavingArtifact(true);
    setSaveError(null);
    try {
      const created = await saveCardAsArtifact(card, state);
      setSavedArtifact(true);
      stage?.openStage({ kind: 'artifact', id: created.id, label: created.title });
      clearTimeout(savedTimerRef.current);
      savedTimerRef.current = setTimeout(() => setSavedArtifact(false), 3000);
    } catch (err) {
      setSaveError(errorMessage(err, tr('ui.cards.infoCard.couldNotSaveArtifact')));
    } finally {
      setSavingArtifact(false);
    }
  };

  const runtime: RenderRuntime = {
    card,
    sessionId: resolvedSessionId,
    layoutMode,
    streaming,
    state,
    pressed: effectivePressed,
    copiedKey,
    actionNote: note,
    setKey,
    patch,
    reset,
    onButtonClick: handleButtonClick,
  };

  const showInlineHeaderActions = layoutMode === 'inline' && !streaming;

  return (
    <div
      className={cn(
        'cui-root cui-container w-full space-y-3',
        layoutMode === 'inline' ? 'max-w-3xl' : 'max-w-none',
      )}
      data-testid="info-card"
      data-layout-mode={layoutMode}
    >
      <div
        className={cn(
          'space-y-4 py-0.5',
          layoutMode === 'inline' && 'border-l-[3px] border-accent pl-4',
        )}
      >
        {(card.title || card.subtitle || showInlineHeaderActions) && (
          <div className="flex flex-wrap items-start justify-between gap-2">
            <div className="min-w-0 flex-1">
              {card.title && (
                <div className="text-[16.5px] font-semibold leading-snug">{card.title}</div>
              )}
              {card.subtitle && (
                <div className="mt-0.5 text-[12.5px] text-fg-dim">{card.subtitle}</div>
              )}
            </div>
            {showInlineHeaderActions && (
              <div className="flex flex-none items-center gap-1">
                {stage && (
                  <button
                    type="button"
                    onClick={handleExpandInStage}
                    aria-label={tr('ui.cards.infoCard.expandInStage')}
                    title={tr('ui.cards.infoCard.expandInStage')}
                    className="inline-flex min-h-11 items-center gap-1 rounded px-2 py-1 text-[11.5px] text-fg-dim transition-colors hover:bg-panel-2 hover:text-fg motion-reduce:transition-none md:min-h-8"
                  >
                    <Maximize2 className="h-3.5 w-3.5" aria-hidden="true" />
                    <span className="hidden sm:inline">{tr('ui.cards.infoCard.expandInStage')}</span>
                  </button>
                )}
                <button
                  type="button"
                  onClick={() => {
                    void handleSaveAsArtifact();
                  }}
                  disabled={savingArtifact}
                  aria-label={tr('ui.cards.infoCard.saveAsArtifact')}
                  title={tr('ui.cards.infoCard.saveAsArtifact')}
                  className="inline-flex min-h-11 items-center gap-1 rounded px-2 py-1 text-[11.5px] text-fg-dim transition-colors hover:bg-panel-2 hover:text-fg disabled:opacity-50 motion-reduce:transition-none md:min-h-8"
                >
                  {savingArtifact ? (
                    <Loader2 className="h-3.5 w-3.5 animate-spin motion-reduce:animate-none" aria-hidden="true" />
                  ) : savedArtifact ? (
                    <Check className="h-3.5 w-3.5 text-[var(--ok-ink,var(--ok))]" aria-hidden="true" />
                  ) : (
                    <BookmarkPlus className="h-3.5 w-3.5" aria-hidden="true" />
                  )}
                  <span className="hidden sm:inline">
                    {savedArtifact ? tr('ui.cards.infoCard.saved') : tr('ui.cards.infoCard.saveAsArtifact')}
                  </span>
                </button>
              </div>
            )}
          </div>
        )}

        {saveError && (
          <div role="alert" className="font-mono text-[11.5px] text-danger-ink">
            {saveError}
          </div>
        )}

        <BlockList
          blocks={card.blocks}
          scope={rootScope}
          runtime={runtime}
          keyPrefix="root"
          allowInlineActions={false}
        />
      </div>

      {footerButtons.length > 0 && (
        <div className="space-y-1.5">
          <Label>{tr('ui.cards.infoCard.nextSteps')}</Label>
          <ActionButtonRow
            buttons={footerButtons}
            scope={rootScope}
            runtime={runtime}
            keyPrefix="footer"
          />
          {note && (
            <div role="status" aria-live="polite" className="font-mono text-[11px] text-fg-dim">
              {note}
            </div>
          )}
        </div>
      )}

      {footerButtons.length === 0 && note && (
        <div role="status" aria-live="polite" className="font-mono text-[11px] text-fg-dim">
          {note}
        </div>
      )}
    </div>
  );
}

/** While the agent is still writing the card. */
export function InfoCardPending() {
  return (
    <div
      className="w-full max-w-3xl space-y-3 border-l-[3px] border-accent/50 py-0.5 pl-4"
      aria-label={tr('ui.cards.infoCard.writingCard')}
    >
      <div className="h-4 w-48 animate-pulse rounded bg-panel-2" />
      <div className="flex gap-6">
        {[0, 1, 2].map((i) => (
          <div key={i} className="h-10 w-20 animate-pulse rounded bg-panel-2" />
        ))}
      </div>
      <div className="h-24 w-full animate-pulse rounded bg-panel-2" />
    </div>
  );
}
