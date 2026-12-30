import { useCallback, useEffect, useId, useMemo, useRef, useState, type FormEvent } from 'react';
import { Link } from 'react-router-dom';
import { Check, Copy, ExternalLink, Eye, EyeOff, Lock, ShieldCheck } from 'lucide-react';
import { SignInWaiting, useChatGPTSignIn } from '@/components/settings/ChatGPTPlan';
import { api, errorMessage } from '@/lib/api';
import { clearModelCache } from '@/lib/liveModels';
import { notifyVoiceSettingsChanged } from '@/lib/voice';
import {
  isSafeInternalRoute,
  type InlineWidgetField,
  type InlineWidgetPayload,
  type StageLink,
} from '@/lib/uiActions';
import { cn } from '@/lib/utils';
import { tr } from '@/lib/i18n';

type AllowedWidgetMethod = 'POST' | 'PUT' | 'PATCH';

const ALLOWED_METHODS = new Set<AllowedWidgetMethod>(['POST', 'PUT', 'PATCH']);
const SECRET_FIELD_NAME_RE = /(secret|password|passwd|token|api_key|apikey|private_key|auth_key|credential|headers|env|value)/i;

const ALLOWED_WIDGET_ENDPOINT_PREFIXES = [
  '/providers/keys/',
  '/providers/chatgpt/plan/sign-in',
  '/computer/sandbox/plan-signins/',
  '/settings/app',
  '/audio/settings',
  '/tailscale',
  '/devices/pair-code',
  '/mcp/',
  '/channels/',
  '/credentials',
] as const;

function matchesAllowedPrefix(pathOnly: string, prefix: string): boolean {
  if (prefix.endsWith('/')) {
    return pathOnly.startsWith(prefix) && pathOnly.length > prefix.length;
  }
  return pathOnly === prefix || pathOnly.startsWith(`${prefix}/`);
}

function hasControlChar(value: string): boolean {
  for (let i = 0; i < value.length; i += 1) {
    const code = value.charCodeAt(i);
    if (code <= 0x1f || code === 0x7f) return true;
  }
  return false;
}

function hasControlOrWsOrBackslash(value: string): boolean {
  return hasControlChar(value) || /[\s\\]/.test(value);
}

const isRecord = (v: unknown): v is Record<string, unknown> =>
  Boolean(v) && typeof v === 'object' && !Array.isArray(v);

/**
 * Strictly validate a widget's `data.endpoint` and normalize it for `api.request`.
 *
 * Accepts only concrete `/api/v1/...` paths with no traversal segments (`..` or
 * percent-encoded `%2e%2e`), double slashes, backslashes, control characters,
 * whitespace, or `{placeholder}` templates. Strips the leading `/api/v1` prefix
 * because `api` (`@/lib/api`) already sets `baseURL` to `.../api/v1`.
 */
export function resolveSafeApiEndpoint(
  raw: unknown,
  allowedPrefixes: readonly string[] = ALLOWED_WIDGET_ENDPOINT_PREFIXES,
): string | null {
  if (typeof raw !== 'string') return null;
  const trimmed = raw.trim();
  if (!trimmed.startsWith('/api/v1/') || trimmed.length > 512) return null;
  if (hasControlOrWsOrBackslash(trimmed)) return null;
  if (trimmed.includes('//')) return null;
  if (trimmed.includes('{') || trimmed.includes('}')) return null;
  const pathOnly = trimmed.split('?', 1)[0].split('#', 1)[0];
  const segments = pathOnly.split('/').filter(Boolean);
  if (segments.length < 3) return null;
  for (const seg of segments) {
    if (seg === '.' || seg === '..') return null;
    let decoded = seg;
    let stable = false;
    for (let round = 0; round < 5; round += 1) {
      try {
        const next = decodeURIComponent(decoded);
        if (next === decoded) {
          stable = true;
          break;
        }
        decoded = next;
      } catch {
        return null;
      }
    }
    if (!stable) {
      try {
        if (decodeURIComponent(decoded) !== decoded) return null;
      } catch {
        return null;
      }
    }
    if (
      decoded === '.'
      || decoded === '..'
      || decoded.includes('/')
      || decoded.includes('\\')
      || hasControlChar(decoded)
    ) {
      return null;
    }
  }
  const normalized = trimmed.slice('/api/v1'.length);
  const normalizedPath = pathOnly.slice('/api/v1'.length);
  if (!allowedPrefixes.some((prefix) => matchesAllowedPrefix(normalizedPath, prefix))) {
    return null;
  }
  return normalized;
}

function resolveMethod(raw: unknown): AllowedWidgetMethod {
  if (typeof raw === 'string') {
    const upper = raw.trim().toUpperCase();
    if (ALLOWED_METHODS.has(upper as AllowedWidgetMethod)) {
      return upper as AllowedWidgetMethod;
    }
  }
  return 'POST';
}

export function parseWidgetFields(raw: unknown): InlineWidgetField[] {
  if (!Array.isArray(raw)) return [];
  const out: InlineWidgetField[] = [];
  for (const item of raw) {
    if (!isRecord(item)) continue;
    const name = typeof item.name === 'string' ? item.name.trim() : '';
    if (!name || !/^[A-Za-z0-9_.-]{1,128}$/.test(name)) continue;
    const label = typeof item.label === 'string' && item.label.trim() ? item.label.trim() : name;
    const type = typeof item.type === 'string' && item.type.trim() ? item.type.trim().toLowerCase() : 'text';
    const required = Boolean(item.required);
    const placeholder =
      typeof item.placeholder === 'string' && item.placeholder.trim()
        ? item.placeholder.trim()
        : undefined;
    out.push({ name, label, type, required, ...(placeholder ? { placeholder } : {}) });
  }
  return out;
}

function parseSecretMapInput(raw: string): { ok: true; value: Record<string, string> } | { ok: false } {
  const trimmed = raw.trim();
  if (!trimmed) return { ok: true, value: {} };
  if (trimmed.startsWith('{')) {
    try {
      const parsed: unknown = JSON.parse(trimmed);
      if (!isRecord(parsed)) return { ok: false };
      const out: Record<string, string> = {};
      for (const [k, v] of Object.entries(parsed)) {
        const key = k.trim();
        if (!key || typeof v !== 'string') return { ok: false };
        out[key] = v;
      }
      return { ok: true, value: out };
    } catch {
      return { ok: false };
    }
  }
  const out: Record<string, string> = {};
  for (const line of trimmed.split(/\r?\n/)) {
    const entry = line.trim();
    if (!entry) continue;
    const eqIdx = entry.indexOf('=');
    const colonIdx = entry.indexOf(':');
    const sepIdx =
      eqIdx > 0 && (colonIdx === -1 || eqIdx < colonIdx)
        ? eqIdx
        : colonIdx > 0
          ? colonIdx
          : -1;
    if (sepIdx <= 0) return { ok: false };
    const key = entry.slice(0, sepIdx).trim();
    const val = entry.slice(sepIdx + 1).trim();
    if (!key) return { ok: false };
    out[key] = val;
  }
  return { ok: true, value: out };
}

function parseHostsInput(raw: string): string[] {
  return raw
    .split(/[\s,]+/)
    .map((h) => h.trim())
    .filter(Boolean);
}

function extractSafeExternalUrl(data: unknown): string | null {
  if (!isRecord(data)) return null;
  for (const key of ['authorize_url', 'auth_url', 'url']) {
    const candidate = data[key];
    if (typeof candidate !== 'string') continue;
    const trimmed = candidate.trim();
    if (/^https?:\/\/\S+$/i.test(trimmed)) return trimmed;
  }
  return null;
}

function extractPairCode(data: unknown): { code: string; expiresAt?: string } | null {
  if (!isRecord(data)) return null;
  const raw = typeof data.code === 'string'
    ? data.code.trim()
    : typeof data.pair_code === 'string'
      ? data.pair_code.trim()
      : '';
  if (!raw) return null;
  let expiresAt = typeof data.expires_at === 'string' && data.expires_at.trim()
    ? data.expires_at.trim()
    : undefined;
  if (!expiresAt && typeof data.expires_in === 'number' && Number.isFinite(data.expires_in) && data.expires_in > 0) {
    expiresAt = new Date(Date.now() + data.expires_in * 1000).toISOString();
  }
  return { code: raw, ...(expiresAt ? { expiresAt } : {}) };
}

function hasRenderableStageLink(
  link: StageLink | null | undefined,
  onOpenStage?: (stage: Record<string, unknown>, link: StageLink) => void,
): boolean {
  return Boolean(
    link && ((link.stage && onOpenStage) || (link.route && isSafeInternalRoute(link.route))),
  );
}

function StageLinkFallback({
  link,
  onOpenStage,
  className,
}: {
  link: StageLink;
  onOpenStage?: (stage: Record<string, unknown>, link: StageLink) => void;
  className?: string;
}) {
  const baseClass = cn(
    'inline-flex min-h-[44px] items-center gap-1 text-[12.5px] font-medium text-accent-ink underline-offset-2 hover:underline sm:min-h-0',
    className,
  );
  if (link.stage && onOpenStage) {
    return (
      <button type="button" onClick={() => onOpenStage(link.stage!, link)} className={baseClass}>
        {link.label}
      </button>
    );
  }
  if (link.route && isSafeInternalRoute(link.route)) {
    return (
      <Link to={link.route} className={baseClass}>
        {link.label}
      </Link>
    );
  }
  return null;
}

function isSecretField(field: InlineWidgetField, cardKind: string): boolean {
  if (field.type === 'password' || field.type === 'secret_map') return true;
  if (field.type === 'toggle' || field.type === 'number' || field.type === 'hosts') return false;
  if (cardKind === 'vertex_json') return true;
  return SECRET_FIELD_NAME_RE.test(field.name);
}

export interface AuthSecretCardWidgetProps {
  widget: InlineWidgetPayload;
  onOpenStage?: (stage: Record<string, unknown>, link: StageLink) => void;
}

export function AuthSecretCardWidget({ widget, onOpenStage }: AuthSecretCardWidgetProps) {
  const formUid = useId();
  const data = isRecord(widget.data) ? widget.data : {};
  const stageLink = widget.stage_link ?? null;
  const note = typeof data.note === 'string' && data.note.trim() ? data.note.trim() : '';

  const cardKind = useMemo(() => {
    const raw = typeof data.card_kind === 'string' && data.card_kind.trim()
      ? data.card_kind.trim().toLowerCase()
      : typeof data.handoff_kind === 'string' && data.handoff_kind.trim()
        ? data.handoff_kind.trim().toLowerCase()
        : '';
    return raw;
  }, [data.card_kind, data.handoff_kind]);

  const isDirectToServer =
    widget.kind === 'auth_secret_card'
    || data.direct_to_server === true
    || data.direct_only === true
    || widget.tier === 3;

  const canEdit = widget.can_edit !== false;
  const apiPath = useMemo(() => resolveSafeApiEndpoint(data.endpoint), [data.endpoint]);
  const method = useMemo(() => resolveMethod(data.method), [data.method]);
  const fields = useMemo(() => parseWidgetFields(data.fields), [data.fields]);
  const isChatGPTSignIn = apiPath === '/providers/chatgpt/plan/sign-in' && method === 'POST';

  const [values, setValues] = useState<Record<string, string | boolean>>({});
  const [touched, setTouched] = useState<Set<string>>(() => new Set());
  const [revealedFields, setRevealedFields] = useState<Record<string, boolean>>({});
  const [phase, setPhase] = useState<'idle' | 'busy' | 'saved' | 'error'>('idle');
  const [errorText, setErrorText] = useState<string | null>(null);
  const [authUrl, setAuthUrl] = useState<string | null>(null);
  const [pairCode, setPairCode] = useState<{ code: string; expiresAt?: string } | null>(null);
  const [remainingSeconds, setRemainingSeconds] = useState<number | null>(null);
  const [copiedCode, setCopiedCode] = useState(false);
  const mountedRef = useRef(true);
  const copyTimerRef = useRef<number | null>(null);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      if (copyTimerRef.current !== null) {
        window.clearTimeout(copyTimerRef.current);
        copyTimerRef.current = null;
      }
    };
  }, []);

  const chatGPTSignIn = useChatGPTSignIn(() => {
    setValues({});
    setTouched(new Set());
    setRevealedFields({});
    setErrorText(null);
    setAuthUrl(null);
    setPhase('saved');
    clearModelCache();
    notifyVoiceSettingsChanged();
  });

  const chatGPTAuthUrl = useMemo(
    () => (chatGPTSignIn.authorizeUrl ? extractSafeExternalUrl({ authorize_url: chatGPTSignIn.authorizeUrl }) : null),
    [chatGPTSignIn.authorizeUrl],
  );

  useEffect(() => {
    if (!pairCode?.expiresAt) {
      setRemainingSeconds(null);
      return;
    }
    const expiryMs = Date.parse(pairCode.expiresAt);
    if (!Number.isFinite(expiryMs)) {
      setRemainingSeconds(null);
      return;
    }
    const update = () => {
      const secs = Math.max(0, Math.ceil((expiryMs - Date.now()) / 1000));
      setRemainingSeconds(secs);
    };
    update();
    const timer = window.setInterval(update, 1000);
    return () => window.clearInterval(timer);
  }, [pairCode]);

  const wipeSecretValues = useCallback(() => {
    setRevealedFields({});
    setValues((prev) => {
      let changed = false;
      const next: Record<string, string | boolean> = { ...prev };
      for (const field of fields) {
        if (isSecretField(field, cardKind) && field.name in next) {
          delete next[field.name];
          changed = true;
        }
      }
      return changed ? next : prev;
    });
  }, [fields, cardKind]);

  const handleFieldChange = useCallback((name: string, nextValue: string | boolean) => {
    setValues((prev) => ({ ...prev, [name]: nextValue }));
    setTouched((prev) => {
      if (prev.has(name)) return prev;
      const copy = new Set(prev);
      copy.add(name);
      return copy;
    });
    setPhase((prev) => (prev === 'error' ? 'idle' : prev));
    setErrorText(null);
  }, []);

  const applySuccessResponse = useCallback((responseData: unknown) => {
    setValues({});
    setTouched(new Set());
    setRevealedFields({});
    setErrorText(null);
    const nextAuthUrl = extractSafeExternalUrl(responseData);
    const nextPairCode = extractPairCode(responseData);
    setAuthUrl(nextAuthUrl);
    setPairCode(nextPairCode);
    setPhase('saved');
    clearModelCache();
    notifyVoiceSettingsChanged();
    if (nextAuthUrl && typeof window !== 'undefined' && typeof window.open === 'function') {
      window.open(nextAuthUrl, '_blank', 'noopener,noreferrer');
    }
  }, []);

  const handleSubmitForm = useCallback(
    async (e: FormEvent) => {
      e.preventDefault();
      if (!canEdit || !apiPath || phase === 'busy') return;

      if (isChatGPTSignIn) {
        if (chatGPTSignIn.starting || chatGPTSignIn.flowId) return;
        setPhase('idle');
        setErrorText(null);
        void chatGPTSignIn.start(values.new_account === true);
        return;
      }

      const payload: Record<string, unknown> = {};
      const allToggles = fields.length > 0 && fields.every((f) => f.type === 'toggle');

      for (const field of fields) {
        const raw = values[field.name];
        if (field.type === 'toggle') {
          const boolVal = raw === true;
          if (field.required || touched.has(field.name) || boolVal || allToggles) {
            payload[field.name] = boolVal;
          }
          continue;
        }

        const strVal = typeof raw === 'string' ? raw : '';
        const trimmed = strVal.trim();

        if (!trimmed) {
          if (field.required) {
            setPhase('error');
            setErrorText(tr('ui.inlineWidgetCard.pleaseFillInLabel', { label: field.label }));
            return;
          }
          continue;
        }

        if (field.type === 'number') {
          const num = Number(trimmed);
          if (!Number.isFinite(num)) {
            setPhase('error');
            setErrorText(tr('ui.inlineWidgetCard.enterAValidNumberFor', { label: field.label }));
            return;
          }
          payload[field.name] = num;
        } else if (field.type === 'hosts') {
          const hosts = parseHostsInput(trimmed);
          if (hosts.length === 0) {
            if (field.required) {
              setPhase('error');
              setErrorText(tr('ui.inlineWidgetCard.addAtLeastOneHost', { label: field.label }));
              return;
            }
            continue;
          }
          payload[field.name] = hosts;
        } else if (field.type === 'secret_map') {
          const parsed = parseSecretMapInput(trimmed);
          if (!parsed.ok) {
            setPhase('error');
            setErrorText(tr('ui.inlineWidgetCard.useKeyValueLinesOr', { label: field.label }));
            return;
          }
          if (Object.keys(parsed.value).length > 0) {
            payload[field.name] = parsed.value;
          } else if (field.required) {
            setPhase('error');
            setErrorText(tr('ui.inlineWidgetCard.pleaseFillInLabel', { label: field.label }));
            return;
          }
        } else {
          payload[field.name] = trimmed;
        }
      }

      if (Object.keys(payload).length === 0) {
        setPhase('error');
        setErrorText(tr('ui.inlineWidgetCard.enterAtLeastOneValue'));
        return;
      }

      const requestBody =
        method === 'PUT' && apiPath === '/settings/app'
          ? { values: payload }
          : payload;

      setPhase('busy');
      setErrorText(null);
      try {
        const res = await api.request({
          url: apiPath,
          method,
          data: requestBody,
        });
        applySuccessResponse(res.data);
      } catch (err) {
        setPhase('error');
        setErrorText(errorMessage(err, tr('ui.inlineWidgetCard.couldNotSaveRightNow')));
      } finally {
        wipeSecretValues();
      }
    },
    [canEdit, apiPath, phase, isChatGPTSignIn, chatGPTSignIn, fields, values, touched, method, applySuccessResponse, wipeSecretValues],
  );

  const handleDirectAction = useCallback(async () => {
    if (!canEdit || !apiPath || method !== 'POST' || phase === 'busy') return;
    if (isChatGPTSignIn) {
      if (chatGPTSignIn.starting || chatGPTSignIn.flowId) return;
      setPhase('idle');
      setErrorText(null);
      void chatGPTSignIn.start(false);
      return;
    }
    setPhase('busy');
    setErrorText(null);
    try {
      const res = await api.request({
        url: apiPath,
        method: 'POST',
        data: {},
      });
      applySuccessResponse(res.data);
    } catch (err) {
      setPhase('error');
      setErrorText(errorMessage(err, tr('ui.inlineWidgetCard.actionCouldNotBeCompleted')));
    } finally {
      wipeSecretValues();
    }
  }, [canEdit, apiPath, method, phase, isChatGPTSignIn, chatGPTSignIn, applySuccessResponse, wipeSecretValues]);

  const handleCopyCode = useCallback(() => {
    if (!pairCode?.code) return;
    void navigator.clipboard?.writeText(pairCode.code).then(() => {
      if (!mountedRef.current) return;
      setCopiedCode(true);
      if (copyTimerRef.current !== null) {
        window.clearTimeout(copyTimerRef.current);
      }
      copyTimerRef.current = window.setTimeout(() => {
        copyTimerRef.current = null;
        if (mountedRef.current) setCopiedCode(false);
      }, 1500);
    }).catch(() => {});
  }, [pairCode]);

  const showStageLink = hasRenderableStageLink(stageLink, onOpenStage);
  const isSafetyHandoff = (cardKind === 'auto_approve' || data.handoff_only === true) && fields.length === 0;

  const showDirectForm = canEdit && Boolean(apiPath) && fields.length > 0;
  const showDirectPostAction =
    !isSafetyHandoff
    && canEdit
    && Boolean(apiPath)
    && fields.length === 0
    && method === 'POST';
  const isBusy = phase === 'busy' || (isChatGPTSignIn && (chatGPTSignIn.starting || Boolean(chatGPTSignIn.flowId)));
  const displayedAuthUrl = authUrl ?? (isChatGPTSignIn ? chatGPTAuthUrl : null);
  const displayedError = errorText || (isChatGPTSignIn ? chatGPTSignIn.error : null);

  const directActionLabel =
    cardKind.includes('pair')
      ? tr('ui.inlineWidgetCard.generatePairingCode')
      : cardKind.includes('oauth') || cardKind.includes('signin')
        ? tr('ui.inlineWidgetCard.startSignIn')
        : tr('ui.inlineWidgetCard.continue');

  const pairExpired = remainingSeconds !== null && remainingSeconds <= 0;

  return (
    <div
      data-widget-id={widget.widget_id || undefined}
      data-widget-kind="auth_secret_card"
      data-card-kind={cardKind || undefined}
      className="max-w-2xl rounded-xl border-[1.5px] border-info-ink/40 border-l-4 border-l-info-ink bg-panel px-3.5 py-3 text-[13px] text-fg"
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-1.5 font-mono text-[11px] font-semibold uppercase tracking-wider text-info-ink">
          <Lock size={14} className="shrink-0 text-info-ink" aria-hidden="true" />
          {/* i18n-ignore */}
          <span>TIER 3 · DIRECT · PRIVATE</span>
        </div>
        <span className="inline-flex items-center rounded-full border border-info-ink/35 bg-info/15 px-2 py-0.5 text-[11px] font-medium text-info-ink">
          {'Zero LLM access' /* i18n-ignore */}
        </span>
      </div>

      {isDirectToServer && (
        <div className="mt-1.5 flex flex-wrap items-center gap-2">
          <span className="inline-flex items-center gap-1 rounded-full border border-info-ink/35 bg-info/10 px-2 py-0.5 text-[11px] font-medium text-info-ink">
            <ShieldCheck size={12} aria-hidden="true" />
            <span>{tr('ui.inlineWidgetCard.directToCognitrixNeverShared')}</span>
          </span>
        </div>
      )}

      <div className="mt-2 space-y-0.5">
        <div className="font-medium text-fg">
          {widget.title || tr('ui.inlineWidgetCard.secureDirectSetup')}
        </div>
        {widget.subtitle && <p className="text-[12.5px] text-fg-dim">{widget.subtitle}</p>}
        {note && <p className="text-[12px] text-fg-dim">{note}</p>}
      </div>

      {!canEdit && (
        <div
          role="status"
          className="mt-2.5 rounded-lg border border-warn-ink/35 bg-warn/15 px-2.5 py-2 text-[12.5px] text-warn-ink"
        >
          {tr('ui.inlineWidgetCard.adminAccessIsRequiredTo')}
        </div>
      )}

      {isSafetyHandoff && (
        <div className="mt-2.5 space-y-2 rounded-lg border border-info-ink/30 bg-info/10 px-3 py-2.5">
          <p className="text-[12.5px] text-info-ink">
            {'Safety switches must be reviewed and changed directly in Settings.' /* i18n-ignore */}
          </p>
          {showStageLink && stageLink && (
            <StageLinkFallback
              link={stageLink}
              onOpenStage={onOpenStage}
              className="inline-flex min-h-[44px] items-center rounded-lg bg-accent px-3 py-1.5 text-[12.5px] font-medium text-accent-foreground no-underline hover:opacity-90 hover:no-underline sm:min-h-[36px]"
            />
          )}
        </div>
      )}

      {showDirectForm && (
        <form onSubmit={(e) => void handleSubmitForm(e)} className="mt-3 space-y-2.5" noValidate>
          {fields.map((field) => {
            const inputId = `${formUid}-${field.name}`;
            const rawVal = values[field.name];
            if (field.type === 'toggle') {
              return (
                <label key={field.name} htmlFor={inputId} className="flex items-center gap-2 text-[12.5px] text-fg">
                  <input
                    id={inputId}
                    name={field.name}
                    type="checkbox"
                    checked={rawVal === true}
                    disabled={phase === 'busy'}
                    onChange={(e) => handleFieldChange(field.name, e.target.checked)}
                    className="h-4 w-4 rounded border-line accent-accent"
                  />
                  <span>{field.label}</span>
                </label>
              );
            }
            const strVal = typeof rawVal === 'string' ? rawVal : '';
            const isMultiline = field.type === 'textarea' || field.type === 'secret_map';
            const isPassword = field.type === 'password';
            const revealed = Boolean(revealedFields[field.name]);
            const inputType = isPassword
              ? revealed
                ? 'text'
                : 'password'
              : field.type === 'number'
                ? 'number'
                : 'text';
            const defaultPlaceholder =
              field.type === 'secret_map'
                ? 'KEY=value' // i18n-ignore
                : field.type === 'hosts'
                  ? 'api.example.com, hooks.example.com' // i18n-ignore
                  : undefined;

            return (
              <div key={field.name} className="space-y-1">
                <label htmlFor={inputId} className="block text-[12px] font-medium text-fg">
                  {field.label}
                  {field.required && <span className="ml-0.5 text-danger-ink" aria-hidden="true">*</span>}
                </label>
                {isMultiline ? (
                  <textarea
                    id={inputId}
                    name={field.name}
                    rows={3}
                    value={strVal}
                    required={field.required}
                    disabled={phase === 'busy'}
                    autoComplete="off"
                    autoCapitalize="off"
                    autoCorrect="off"
                    spellCheck={false}
                    placeholder={field.placeholder ?? defaultPlaceholder}
                    onChange={(e) => handleFieldChange(field.name, e.target.value)}
                    className="w-full rounded-lg border border-line bg-panel-2 px-2.5 py-1.5 font-mono text-[16px] text-fg placeholder:text-fg-dim focus:border-accent focus:outline-none disabled:opacity-60 sm:text-[12px]"
                  />
                ) : isPassword ? (
                  <div className="relative flex items-center">
                    <input
                      id={inputId}
                      name={field.name}
                      type={inputType}
                      value={strVal}
                      required={field.required}
                      disabled={phase === 'busy'}
                      autoComplete="off"
                      autoCapitalize="off"
                      autoCorrect="off"
                      spellCheck={false}
                      placeholder={field.placeholder ?? defaultPlaceholder}
                      onChange={(e) => handleFieldChange(field.name, e.target.value)}
                      className="w-full rounded-lg border border-line bg-panel-2 py-1.5 pl-2.5 pr-11 font-mono text-[16px] text-fg placeholder:text-fg-dim focus:border-accent focus:outline-none disabled:opacity-60 sm:pr-9 sm:text-[12px]"
                    />
                    <button
                      type="button"
                      disabled={phase === 'busy'}
                      aria-label={revealed ? 'Hide secret' : 'Show secret'} // i18n-ignore
                      aria-pressed={revealed}
                      onClick={() =>
                        setRevealedFields((prev) => ({ ...prev, [field.name]: !prev[field.name] }))
                      }
                      className="absolute right-1 inline-flex min-h-[44px] min-w-[44px] items-center justify-center rounded text-fg-dim hover:text-fg disabled:opacity-50 sm:right-1.5 sm:min-h-0 sm:min-w-0 sm:p-1"
                    >
                      {revealed ? <EyeOff size={14} aria-hidden="true" /> : <Eye size={14} aria-hidden="true" />}
                    </button>
                  </div>
                ) : (
                  <input
                    id={inputId}
                    name={field.name}
                    type={inputType}
                    value={strVal}
                    required={field.required}
                    disabled={phase === 'busy'}
                    autoComplete="off"
                    autoCapitalize="off"
                    autoCorrect="off"
                    spellCheck={false}
                    placeholder={field.placeholder ?? defaultPlaceholder}
                    onChange={(e) => handleFieldChange(field.name, e.target.value)}
                    className="w-full rounded-lg border border-line bg-panel-2 px-2.5 py-1.5 font-mono text-[16px] text-fg placeholder:text-fg-dim focus:border-accent focus:outline-none disabled:opacity-60 sm:text-[12px]"
                  />
                )}
              </div>
            );
          })}

          <div className="flex flex-wrap items-center gap-3 pt-0.5">
            <button
              type="submit"
              disabled={isBusy}
              className="inline-flex min-h-[44px] items-center rounded-lg bg-accent px-3 py-1.5 text-[12.5px] font-medium text-accent-foreground transition-opacity hover:opacity-90 disabled:opacity-60 sm:min-h-[36px]"
            >
              {isChatGPTSignIn
                ? (chatGPTSignIn.starting ? tr('ui.inlineWidgetCard.working') : tr('ui.inlineWidgetCard.startSignIn'))
                : (phase === 'busy' ? tr('ui.inlineWidgetCard.saving') : tr('ui.inlineWidgetCard.saveDirectly'))}
            </button>
          </div>
        </form>
      )}

      {showDirectPostAction && (
        <div className="mt-3">
          <button
            type="button"
            disabled={isBusy}
            onClick={() => void handleDirectAction()}
            className="inline-flex min-h-[44px] items-center rounded-lg bg-accent px-3 py-1.5 text-[12.5px] font-medium text-accent-foreground transition-opacity hover:opacity-90 disabled:opacity-60 sm:min-h-[36px]"
          >
            {isBusy ? tr('ui.inlineWidgetCard.working') : directActionLabel}
          </button>
        </div>
      )}

      {isChatGPTSignIn && (
        <SignInWaiting
          signIn={chatGPTSignIn}
          className="mt-2.5 space-y-2 rounded-lg border border-line bg-panel-2 p-2.5 text-[12px] leading-relaxed text-fg-dim"
        />
      )}

      {pairCode && (
        <div className="mt-2.5 flex flex-wrap items-center justify-between gap-2 rounded-lg border border-line bg-panel-2 px-3 py-2">
          <div>
            <div className="text-[11px] uppercase tracking-wider text-fg-dim">{tr('ui.inlineWidgetCard.pairingCode')}</div>
            <code className={cn('font-mono text-[15px] font-semibold tracking-wider text-fg', pairExpired && 'line-through opacity-60')}>
              {pairCode.code}
            </code>
            {remainingSeconds !== null && (
              <div className={cn('mt-0.5 text-[11.5px]', pairExpired ? 'text-danger-ink' : 'text-fg-dim')}>
                {pairExpired ? (
                  'Code expired' // i18n-ignore
                ) : (
                  // i18n-ignore
                  `Expires in ${remainingSeconds}s`
                )}
              </div>
            )}
          </div>
          {pairExpired ? (
            canEdit && apiPath && method === 'POST' && (
              <button
                type="button"
                disabled={phase === 'busy'}
                onClick={() => void handleDirectAction()}
                className="inline-flex min-h-[36px] items-center rounded-md border border-line bg-panel px-2.5 py-1 text-[12px] font-medium text-accent-ink hover:bg-panel-2 disabled:opacity-60"
              >
                {/* i18n-ignore */}
                Generate new code
              </button>
            )
          ) : (
            <button
              type="button"
              onClick={handleCopyCode}
              className="inline-flex items-center gap-1 rounded-md border border-line bg-panel px-2 py-1 text-[12px] text-fg hover:text-accent-ink"
            >
              {copiedCode ? <Check size={13} aria-hidden="true" /> : <Copy size={13} aria-hidden="true" />}
              <span>{copiedCode ? tr('ui.inlineWidgetCard.copied') : tr('ui.inlineWidgetCard.copy')}</span>
            </button>
          )}
        </div>
      )}

      {displayedAuthUrl && (
        <div className="mt-2.5 flex items-center gap-1.5 text-[12.5px]">
          <a
            href={displayedAuthUrl}
            target="_blank"
            rel="noopener noreferrer"
            className="inline-flex items-center gap-1 font-medium text-accent-ink underline-offset-2 hover:underline"
          >
            <span>{tr('ui.inlineWidgetCard.openSignInPage')}</span>
            <ExternalLink size={12} aria-hidden="true" />
          </a>
        </div>
      )}

      {phase === 'saved' && !pairCode && !displayedAuthUrl && (
        <div role="status" className="mt-2.5 flex items-center gap-1.5 text-[12.5px] text-accent-ink">
          <Check size={14} aria-hidden="true" />
          <span>{tr('ui.inlineWidgetCard.savedDirectlyToCognitrix')}</span>
        </div>
      )}

      {displayedError && (phase === 'error' || Boolean(isChatGPTSignIn && chatGPTSignIn.error)) && (
        <div role="alert" className="mt-2.5 text-[12.5px] text-danger-ink">
          {displayedError}
        </div>
      )}

      {!isSafetyHandoff && showStageLink && stageLink && (
        <div className="mt-2.5 border-t border-line/70 pt-2">
          <StageLinkFallback link={stageLink} onOpenStage={onOpenStage} />
        </div>
      )}
    </div>
  );
}
