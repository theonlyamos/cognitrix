import { useEffect, useRef, useState } from 'react';
import { BookmarkPlus, Check, Layers, Loader2 } from 'lucide-react';
import { InfoCard } from '@/components/cards/InfoCard';
import { useOptionalStage } from '@/context/StageContext';
import { errorMessage } from '@/lib/api';
import { evaluateDerived } from '@/lib/cardExpr';
import { getCardOverrides } from '@/lib/cardStateStore';
import { saveCardAsArtifact, useInteractiveCard } from '@/lib/interactiveCardRegistry';
import type { StageTarget } from '@/lib/stage';

// i18n-ignore
const DEFAULT_TITLE = 'Interactive View';
// i18n-ignore
const SAVE_AS_ARTIFACT_LABEL = 'Save as Artifact';
// i18n-ignore
const SAVING_LABEL = 'Saving…';
// i18n-ignore
const SAVED_LABEL = 'Saved as Artifact';
// i18n-ignore
const LOADING_VIEW_MESSAGE = 'Loading interactive view…';
// i18n-ignore
const EMPTY_STATE_MESSAGE = 'This interactive view is no longer available.';
// i18n-ignore
const CLOSE_STAGE_LABEL = 'Close Stage';
// i18n-ignore
const SAVE_FAILED_FALLBACK = 'Could not save artifact.';

export interface InteractiveStageViewProps {
  target: Extract<StageTarget, { kind: 'interactive' }>;
  onClose?: () => void;
}

export function InteractiveStageView({ target, onClose }: InteractiveStageViewProps) {
  const stage = useOptionalStage();
  const resolvedSessionId = target.sessionId ?? stage?.chatSlots?.sessionId ?? undefined;
  const loadingHistory = Boolean(stage?.chatSlots?.loadingHistory);
  const sessionCard = useInteractiveCard(resolvedSessionId, target.cardId);
  const localCard = useInteractiveCard(undefined, target.cardId);
  const card = sessionCard ?? localCard;

  const [saving, setSaving] = useState(false);
  const [saved, setSaved] = useState<{ id: string; title: string } | null>(null);
  const [saveError, setSaveError] = useState<string | null>(null);

  const mountedRef = useRef(true);
  const saveSeqRef = useRef(0);
  const activeTargetRef = useRef({ sessionId: resolvedSessionId, cardId: target.cardId });
  activeTargetRef.current = { sessionId: resolvedSessionId, cardId: target.cardId };

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      saveSeqRef.current += 1;
    };
  }, []);

  useEffect(() => {
    saveSeqRef.current += 1;
    setSaving(false);
    setSaved(null);
    setSaveError(null);
  }, [resolvedSessionId, target.cardId]);

  const heading =
    target.title?.trim() ||
    target.label?.trim() ||
    card?.title?.trim() ||
    DEFAULT_TITLE;

  const handleSave = async () => {
    if (!card || saving) return;
    const reqSeq = ++saveSeqRef.current;
    const sessionAtStart = resolvedSessionId;
    const cardIdAtStart = target.cardId;
    const isStale = () =>
      !mountedRef.current ||
      saveSeqRef.current !== reqSeq ||
      activeTargetRef.current.sessionId !== sessionAtStart ||
      activeTargetRef.current.cardId !== cardIdAtStart;

    setSaving(true);
    setSaveError(null);
    try {
      const overrides = getCardOverrides(sessionAtStart, card.id);
      const snapshotState = evaluateDerived({ ...(card.state ?? {}), ...overrides }, card.derived);
      const created = await saveCardAsArtifact(
        card,
        Object.keys(snapshotState).length > 0 ? snapshotState : undefined,
      );
      if (isStale()) return;
      setSaved(created);
      stage?.openStage({ kind: 'artifact', id: created.id, label: created.title });
    } catch (err) {
      if (isStale()) return;
      setSaveError(errorMessage(err, SAVE_FAILED_FALLBACK));
    } finally {
      if (mountedRef.current && saveSeqRef.current === reqSeq) {
        setSaving(false);
      }
    }
  };

  if (!card) {
    if (loadingHistory) {
      return (
        <div
          role="status"
          aria-live="polite"
          className="flex h-full min-h-[240px] items-center justify-center gap-2 p-6 text-[13px] text-fg-dim"
          data-testid="interactive-stage-loading"
        >
          <Loader2 size={16} className="animate-spin text-accent-ink" aria-hidden="true" />
          <span>{LOADING_VIEW_MESSAGE}</span>
        </div>
      );
    }

    return (
      <div
        className="flex h-full min-h-[240px] items-center justify-center p-6"
        data-testid="interactive-stage-empty"
      >
        <div className="w-full max-w-sm rounded-xl border border-line bg-panel-2 p-5 text-center">
          <span className="mx-auto mb-2.5 grid h-10 w-10 place-items-center rounded-full border border-line bg-panel text-fg-dim">
            <Layers size={18} aria-hidden="true" />
          </span>
          <p className="text-[13px] text-fg-dim">{EMPTY_STATE_MESSAGE}</p>
          {onClose && (
            <button
              type="button"
              onClick={onClose}
              className="mt-4 inline-flex min-h-9 items-center justify-center rounded-md border border-line bg-panel px-3.5 py-1.5 text-[12.5px] font-medium text-fg-dim transition-colors hover:border-fg-dim hover:text-fg"
            >
              {CLOSE_STAGE_LABEL}
            </button>
          )}
        </div>
      </div>
    );
  }

  return (
    <div className="flex h-full min-h-0 flex-col" data-testid="interactive-stage-view">
      <div className="flex flex-none flex-wrap items-center justify-between gap-2 border-b border-line bg-panel px-4 py-2.5">
        <div className="min-w-0 flex-1">
          <h2 className="truncate text-[14px] font-semibold text-fg">{heading}</h2>
          {card.subtitle && (
            <p className="truncate text-[12px] text-fg-dim">{card.subtitle}</p>
          )}
        </div>
        <div className="flex flex-none items-center gap-2">
          {saved && (
            <span
              role="status"
              aria-live="polite"
              className="inline-flex items-center gap-1 rounded-full bg-ok/15 px-2.5 py-1 text-[11.5px] font-medium text-ok"
            >
              <Check size={12} aria-hidden="true" />
              {SAVED_LABEL}
            </span>
          )}
          <button
            type="button"
            onClick={() => {
              void handleSave();
            }}
            disabled={saving}
            className="inline-flex min-h-8 items-center gap-1.5 rounded-md border border-line bg-panel-2 px-3 py-1 text-[12.5px] font-medium text-fg transition-colors hover:border-fg-dim disabled:pointer-events-none disabled:opacity-50"
          >
            {saving ? (
              <Loader2 size={13} className="animate-spin" aria-hidden="true" />
            ) : (
              <BookmarkPlus size={13} aria-hidden="true" />
            )}
            <span>{saving ? SAVING_LABEL : SAVE_AS_ARTIFACT_LABEL}</span>
          </button>
        </div>
      </div>

      {saveError && (
        <div
          role="alert"
          className="flex-none border-b border-danger/30 bg-danger/10 px-4 py-2 text-[12px] text-danger-ink"
        >
          {saveError}
        </div>
      )}

      <div
        className="cui-container min-h-0 flex-1 overflow-y-auto p-4 sm:p-6"
        style={{ containerType: 'inline-size' }}
      >
        <div className="mx-auto w-full max-w-4xl">
          <InfoCard card={card} sessionId={resolvedSessionId} layoutMode="stage" />
        </div>
      </div>
    </div>
  );
}

export default InteractiveStageView;
