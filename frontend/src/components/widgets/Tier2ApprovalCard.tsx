import { useCallback, useEffect, useState } from 'react';
import { ShieldAlert } from 'lucide-react';
import { errorMessage } from '@/lib/api';
import { cn } from '@/lib/utils';

const APP_CONTROL_TOOLS = new Set([
  'manage_settings',
  'manage_usage',
  'manage_connections',
  'manage_skills',
  'manage_app_ui',
  'manage_system',
]);

export type Tier2SettledState = 'approved' | 'denied' | 'expired' | 'resolved_elsewhere';

export interface Tier2ApprovalLike {
  request_id?: string;
  id?: string;
  tool_name: string;
  params?: Record<string, unknown>;
  risk_level?: string;
  categories?: string[];
  details?: string;
  answer_on_device?: string;
  needs_device?: boolean;
  agent_name?: string;
  task_title?: string;
  source?: 'chat' | 'task';
  answering?: boolean;
  answerError?: string;
}

export interface Tier2ApprovalCardProps {
  approval: Tier2ApprovalLike;
  onApprove: (requestId: string) => Promise<boolean | void> | boolean | void;
  onDeny: (requestId: string) => Promise<boolean | void> | boolean | void;
  settledState?: Tier2SettledState | null;
  autoSettle?: boolean;
  answering?: boolean;
  error?: string | null;
  disabled?: boolean;
  className?: string;
}

function normalizeToolName(name: unknown): string {
  if (typeof name !== 'string') return '';
  return name.trim().toLowerCase().replace(/[\s-]+/g, '_');
}

/** Return true when an approval request is a Tier 2 app self-control action. */
export function isAppControlApproval(a: unknown): boolean {
  if (!a || typeof a !== 'object') return false;
  const obj = a as { categories?: unknown; tool_name?: unknown };
  if (Array.isArray(obj.categories)) {
    for (const cat of obj.categories) {
      if (typeof cat === 'string' && cat.trim().toLowerCase() === 'app_control') {
        return true;
      }
    }
  }
  return APP_CONTROL_TOOLS.has(normalizeToolName(obj.tool_name));
}

function formatValue(val: unknown): string {
  if (val === null) return 'null'; // i18n-ignore
  if (val === undefined) return '';
  if (typeof val === 'string') return val;
  if (typeof val === 'number' || typeof val === 'boolean') return String(val);
  try {
    return JSON.stringify(val);
  } catch {
    return String(val);
  }
}

interface ParsedDiff {
  scope: string | null;
  before: string | null;
  after: string | null;
}

function extractDiff(approval: Tier2ApprovalLike): ParsedDiff {
  const params = approval.params && typeof approval.params === 'object' ? approval.params : {};
  let scope: string | null = null;
  let before: string | null = null;
  let after: string | null = null;

  if (typeof params.scope === 'string' && params.scope.trim()) {
    scope = params.scope.trim();
  } else {
    const scopeBits: string[] = [];
    for (const key of [
      'target',
      'agent_id',
      'agent',
      'provider',
      'app_id',
      'app',
      'server_id',
      'server',
      'key',
      'section',
      'device_id',
      'device',
    ]) {
      const val = params[key];
      if (val !== undefined && val !== null && String(val).trim() !== '') {
        scopeBits.push(`${key}=${formatValue(val)}`);
      }
    }
    if (scopeBits.length > 0) scope = scopeBits.slice(0, 3).join(', ');
  }

  if ('before' in params && params.before !== undefined) {
    before = formatValue(params.before);
  } else if ('current' in params && params.current !== undefined) {
    before = formatValue(params.current);
  }

  if ('after' in params && params.after !== undefined) {
    after = formatValue(params.after);
  } else if ('proposed' in params && params.proposed !== undefined) {
    after = formatValue(params.proposed);
  }

  const details = typeof approval.details === 'string' ? approval.details.trim() : '';
  if (details) {
    const segments = details.split(';').map((s) => s.trim()).filter(Boolean);
    if (!scope) {
      const scopeSeg = segments.find((s) => /^scope\s*:/i.test(s));
      if (scopeSeg) {
        const extracted = scopeSeg.replace(/^scope\s*:\s*/i, '').trim();
        if (extracted) scope = extracted;
      }
    }
    if (before === null && after === null) {
      const arrowSeg = segments.find((s) => s.includes('->')) ?? (details.includes('->') ? details : '');
      if (arrowSeg) {
        const cleaned = arrowSeg.replace(/^changes\s*:\s*/i, '').trim();
        const idx = cleaned.indexOf('->');
        if (idx !== -1) {
          const left = cleaned.slice(0, idx).trim();
          const right = cleaned.slice(idx + 2).trim();
          if (left || right) {
            before = left || '(none)'; // i18n-ignore
            after = right || '(none)'; // i18n-ignore
          }
        }
      }
    }
  }

  return { scope, before, after };
}

function getHttpStatus(err: unknown): number | undefined {
  if (!err || typeof err !== 'object') return undefined;
  const e = err as { response?: { status?: number }; status?: number };
  return e.response?.status ?? e.status;
}

const SETTLED_LABELS: Record<Tier2SettledState, string> = {
  approved: '✓ Approved · Change applied', // i18n-ignore
  denied: '✕ Denied · No changes made', // i18n-ignore
  expired: 'Request expired', // i18n-ignore
  resolved_elsewhere: 'Resolved on another device', // i18n-ignore
};

export function Tier2ApprovalCard({
  approval,
  onApprove,
  onDeny,
  settledState,
  autoSettle = true,
  answering,
  error,
  disabled = false,
  className,
}: Tier2ApprovalCardProps) {
  const requestId = approval.request_id || approval.id || '';
  const [localBusy, setLocalBusy] = useState(false);
  const [localSettled, setLocalSettled] = useState<Tier2SettledState | null>(null);
  const [localError, setLocalError] = useState<string | null>(null);

  useEffect(() => {
    setLocalBusy(false);
    setLocalSettled(null);
    setLocalError(null);
  }, [requestId]);

  const errorText = error ?? approval.answerError ?? localError;
  const effectiveSettled = settledState ?? (errorText ? null : localSettled);
  const isBusy = Boolean(answering || approval.answering || localBusy || disabled);
  const nonDevice = Boolean(approval.answer_on_device || approval.needs_device);

  const handleDecision = useCallback(
    async (approved: boolean) => {
      if (isBusy || effectiveSettled) return;
      setLocalBusy(true);
      setLocalError(null);
      try {
        const result = approved ? await onApprove(requestId) : await onDeny(requestId);
        if (autoSettle && result !== false) {
          setLocalSettled(approved ? 'approved' : 'denied');
        }
      } catch (err) {
        const status = getHttpStatus(err);
        if (status === 404 || (status === 409 && approval.source === 'task')) {
          setLocalSettled('resolved_elsewhere');
        } else if (status === 410) {
          setLocalSettled('expired');
        } else {
          setLocalError(errorMessage(err, 'Could not submit decision.')); // i18n-ignore
        }
      } finally {
        setLocalBusy(false);
      }
    },
    [isBusy, effectiveSettled, onApprove, onDeny, requestId, autoSettle, approval.source],
  );

  if (effectiveSettled) {
    const toneClass =
      effectiveSettled === 'approved'
        ? 'border-ok/35 bg-ok/12 text-ok'
        : effectiveSettled === 'denied'
          ? 'border-danger-ink/35 bg-danger/10 text-danger-ink'
          : 'border-line bg-panel-2 text-fg-dim';
    return (
      <div
        role="status"
        data-tier="2"
        data-settled={effectiveSettled}
        className={cn(
          'inline-flex items-center gap-2 rounded-full border px-3 py-1 text-[12px] font-medium',
          toneClass,
          className,
        )}
      >
        <span>{SETTLED_LABELS[effectiveSettled]}</span>
      </div>
    );
  }

  const diff = extractDiff(approval);
  const toolLabel = (approval.tool_name || 'app_control').replace(/_/g, ' ');
  const actorLabel = approval.agent_name || approval.task_title || 'Assistant'; // i18n-ignore
  const params = approval.params && typeof approval.params === 'object' ? approval.params : {};
  const fallbackParams = Object.entries(params).filter(
    ([k]) => k !== 'before' && k !== 'current' && k !== 'after' && k !== 'proposed' && k !== 'scope',
  );

  return (
    <div
      role="alert"
      aria-live="assertive"
      data-tier="2"
      data-request-id={requestId || undefined}
      className={cn(
        'rounded-xl border-[1.5px] border-warn-ink/40 border-l-4 border-l-warn-ink bg-panel p-3.5 text-[13px] text-fg',
        className,
      )}
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-1.5 font-mono text-[11px] font-semibold uppercase tracking-wider text-warn-ink">
          <ShieldAlert size={14} className="shrink-0 text-warn-ink" aria-hidden="true" />
          {/* i18n-ignore */}
          <span>TIER 2 · PERSON-ONLY APPROVAL</span>
        </div>
        <span className="inline-flex items-center rounded-full border border-warn-ink/35 bg-warn/15 px-2 py-0.5 text-[11px] font-medium text-warn-ink">
          {'Auto-reviewer disabled' /* i18n-ignore */}
        </span>
      </div>

      <div className="mt-2 space-y-1">
        <div className="font-medium text-fg">
          {/* i18n-ignore */}
          {actorLabel} requested <span className="font-mono">{toolLabel}</span>
        </div>
        {approval.details && <p className="text-[12.5px] text-fg-dim">{approval.details}</p>}
      </div>

      {(diff.scope || diff.before !== null || diff.after !== null || fallbackParams.length > 0) && (
        <div className="mt-2.5 space-y-1 rounded-lg border border-line bg-panel-2 p-2.5 font-mono text-[12px]">
          {diff.scope && (
            <div className="text-fg-dim">
              {/* i18n-ignore */}
              <span className="font-semibold">Scope:</span> {diff.scope}
            </div>
          )}
          {(diff.before !== null || diff.after !== null) ? (
            <>
              <div className="break-words text-danger-ink">
                {/* i18n-ignore */}
                − Current: {diff.before ?? '(none)'}
              </div>
              <div className="break-words text-ok">
                {/* i18n-ignore */}
                + Proposed: {diff.after ?? '(none)'}
              </div>
            </>
          ) : (
            <div className="break-words text-fg-dim">
              {fallbackParams
                .slice(0, 6)
                .map(([k, v]) => `${k}=${formatValue(v)}`)
                .join(' · ')}
            </div>
          )}
        </div>
      )}

      <fieldset disabled={isBusy} aria-busy={isBusy} className="mt-3 min-w-0">
        {nonDevice ? (
          <div className="flex flex-wrap items-center justify-between gap-2">
            <p className="text-[12.5px] text-warn-ink">
              {approval.answer_on_device
                ? // i18n-ignore
                  `Open this chat on ${approval.answer_on_device} to approve.`
                : 'Review & approve on a signed-in Cognitrix device.' /* i18n-ignore */
              }
            </p>
            <button
              type="button"
              disabled={isBusy}
              onClick={() => void handleDecision(false)}
              className="inline-flex min-h-[44px] items-center justify-center rounded-lg border border-danger-ink/35 bg-danger/10 px-3.5 py-1.5 text-[12.5px] font-medium text-danger-ink transition-opacity hover:opacity-90 disabled:opacity-60 sm:min-h-[36px]"
            >
              {/* i18n-ignore */}
              Deny
            </button>
          </div>
        ) : (
          <div className="flex flex-wrap items-center gap-2">
            <button
              type="button"
              disabled={isBusy}
              onClick={() => void handleDecision(true)}
              className="inline-flex min-h-[44px] items-center justify-center rounded-lg bg-accent px-3.5 py-1.5 text-[12.5px] font-medium text-accent-foreground transition-opacity hover:opacity-90 disabled:opacity-60 sm:min-h-[36px]"
            >
              {/* i18n-ignore */}
              Approve once
            </button>
            <button
              type="button"
              disabled={isBusy}
              onClick={() => void handleDecision(false)}
              className="inline-flex min-h-[44px] items-center justify-center rounded-lg border border-danger-ink/35 bg-danger/10 px-3.5 py-1.5 text-[12.5px] font-medium text-danger-ink transition-opacity hover:opacity-90 disabled:opacity-60 sm:min-h-[36px]"
            >
              {/* i18n-ignore */}
              Deny
            </button>
          </div>
        )}
      </fieldset>

      {errorText && (
        <p role="alert" className="mt-2 text-[12px] text-danger-ink">
          {errorText}
        </p>
      )}
    </div>
  );
}
