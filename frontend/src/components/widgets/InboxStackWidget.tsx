import { useCallback, useEffect, useId, useMemo, useRef, useState, type FormEvent } from 'react';
import { Link } from 'react-router-dom';
import { CheckCircle2, HelpCircle, Inbox, Lock, ShieldCheck } from 'lucide-react';
import type { CardAnswer, QuestionItem } from '@/components/QuestionCard';
import {
  Tier2ApprovalCard,
  isAppControlApproval,
  type Tier2SettledState,
} from '@/components/widgets/Tier2ApprovalCard';
import {
  useOptionalNotifications,
  type InboxApproval,
  type InboxItem,
  type InboxQuestion,
} from '@/context/NotificationsContext';
import { api, errorMessage } from '@/lib/api';
import { answerApproval, approvalPreview, approvalTitle } from '@/lib/approvals';
import { isSafeInternalRoute, type InlineWidgetPayload, type StageLink } from '@/lib/uiActions';
import { cn } from '@/lib/utils';

interface SecretQuestionSpec {
  name?: string;
  kind?: 'token' | 'basic' | string;
  hosts?: string[];
  hint?: string;
  description?: string;
}

function getHttpStatus(err: unknown): number | undefined {
  if (!err || typeof err !== 'object') return undefined;
  const e = err as { response?: { status?: number }; status?: number };
  return e.response?.status ?? e.status;
}

function isTaskApproval(item: InboxApproval): boolean {
  return item.source === 'task' || (item.source !== 'chat' && Boolean(item.task_id));
}

function extractAnswerOnDevice(obj: unknown): string | undefined {
  if (!obj || typeof obj !== 'object') return undefined;
  const val = (obj as { answer_on_device?: unknown }).answer_on_device;
  return typeof val === 'string' && val.trim() ? val.trim() : undefined;
}

function parseSecretSpec(raw: unknown): SecretQuestionSpec | null {
  if (!raw) return null;
  if (typeof raw !== 'object' || Array.isArray(raw)) return {};
  const rec = raw as Record<string, unknown>;
  const hosts = Array.isArray(rec.hosts)
    ? rec.hosts.filter((h): h is string => typeof h === 'string' && h.trim().length > 0)
    : undefined;
  return {
    ...(typeof rec.name === 'string' && rec.name.trim() ? { name: rec.name.trim() } : {}),
    ...(typeof rec.kind === 'string' && rec.kind.trim() ? { kind: rec.kind.trim().toLowerCase() } : {}),
    ...(hosts && hosts.length > 0 ? { hosts } : {}),
    ...(typeof rec.hint === 'string' && rec.hint.trim() ? { hint: rec.hint.trim() } : {}),
    ...(typeof rec.description === 'string' && rec.description.trim() ? { description: rec.description.trim() } : {}),
  };
}

function StageLinkControl({
  link,
  onOpenStage,
}: {
  link: StageLink;
  onOpenStage?: (stage: Record<string, unknown>, link: StageLink) => void;
}) {
  const cls =
    'inline-flex min-h-[44px] items-center text-[12px] font-medium text-accent-ink underline-offset-2 hover:underline sm:min-h-0';
  if (link.stage && onOpenStage) {
    return (
      <button type="button" onClick={() => onOpenStage(link.stage!, link)} className={cls}>
        {link.label}
      </button>
    );
  }
  if (link.route && isSafeInternalRoute(link.route)) {
    return (
      <Link to={link.route} className={cls}>
        {link.label}
      </Link>
    );
  }
  return null;
}

function SettledPill({ state }: { state: Tier2SettledState }) {
  const label =
    state === 'resolved_elsewhere'
      ? 'Resolved on another device' // i18n-ignore
      : state === 'expired'
        ? 'Request expired' // i18n-ignore
        : state === 'approved'
          ? '✓ Approved' // i18n-ignore
          : '✕ Denied'; // i18n-ignore
  return (
    <div
      role="status"
      data-settled={state}
      className="inline-flex items-center rounded-full border border-line bg-panel-2 px-3 py-1 text-[12px] text-fg-dim"
    >
      {label}
    </div>
  );
}

function SecretQuestionRow({
  item,
  secret,
  canEdit,
  settledState,
  onAnswered,
  onSettled,
}: {
  item: InboxQuestion;
  secret: SecretQuestionSpec;
  canEdit: boolean;
  settledState?: Tier2SettledState;
  onAnswered: (id: string) => void;
  onSettled: (id: string, state: Tier2SettledState) => void;
}) {
  const uid = useId();
  const [busy, setBusy] = useState(false);
  const [value, setValue] = useState('');
  const [username, setUsername] = useState('');
  const [password, setPassword] = useState('');
  const [error, setError] = useState<string | null>(null);

  const q = item.question ?? { request_id: item.id };
  const requestId = typeof q.request_id === 'string' && q.request_id.trim() ? q.request_id.trim() : item.id;
  const answerOnDevice = extractAnswerOnDevice(q);
  const isBasic = secret.kind === 'basic';
  const ready = isBasic ? Boolean(username.trim() && password) : Boolean(value.trim());

  const wipeSecrets = useCallback(() => {
    setValue('');
    setUsername('');
    setPassword('');
  }, []);

  useEffect(() => () => {
    setValue('');
    setUsername('');
    setPassword('');
  }, []);

  const handleSave = useCallback(
    async (e: FormEvent) => {
      e.preventDefault();
      if (!canEdit || busy || !ready || answerOnDevice) return;
      setBusy(true);
      setError(null);
      const body = isBasic
        ? { username: username.trim(), password }
        : { value: value.trim() };
      try {
        await api.post(`/credentials/requests/${encodeURIComponent(requestId)}`, body);
        onAnswered(item.id);
      } catch (err) {
        const status = getHttpStatus(err);
        if (status === 404) {
          onSettled(item.id, 'resolved_elsewhere');
        } else if (status === 410) {
          onSettled(item.id, 'expired');
        } else {
          setError(errorMessage(err, 'Could not save sign-in.')); // i18n-ignore
        }
      } finally {
        wipeSecrets();
        setBusy(false);
      }
    },
    [canEdit, busy, ready, answerOnDevice, isBasic, username, password, value, requestId, item.id, onAnswered, onSettled, wipeSecrets],
  );

  const handleDecline = useCallback(async () => {
    if (!canEdit || busy) return;
    setBusy(true);
    setError(null);
    try {
      await api.post('/agents/question', {
        request_id: requestId,
        action: 'cancel',
      });
      onAnswered(item.id);
    } catch (err) {
      const status = getHttpStatus(err);
      if (status === 404) {
        onSettled(item.id, 'resolved_elsewhere');
      } else if (status === 410) {
        onSettled(item.id, 'expired');
      } else {
        setError(errorMessage(err, 'Could not decline request.')); // i18n-ignore
      }
    } finally {
      wipeSecrets();
      setBusy(false);
    }
  }, [canEdit, busy, requestId, item.id, onAnswered, onSettled, wipeSecrets]);

  if (settledState === 'resolved_elsewhere' || settledState === 'expired') {
    return <SettledPill state={settledState} />;
  }

  return (
    <div className="rounded-xl border border-info-ink/40 border-l-4 border-l-info-ink bg-panel p-3 text-[13px] text-fg">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-1.5 font-mono text-[10.5px] uppercase tracking-wider text-info-ink">
          <Lock size={13} aria-hidden="true" />
          {/* i18n-ignore */}
          <span>Sign-in request{item.agent_name ? ` · ${item.agent_name}` : ''}</span>
        </div>
        <span className="inline-flex items-center gap-1 rounded-full border border-info-ink/35 bg-info/10 px-2 py-0.5 text-[11px] font-medium text-info-ink">
          <ShieldCheck size={11} aria-hidden="true" />
          {/* i18n-ignore */}
          <span>Saved directly to your vault — never sent to the model</span>
        </span>
      </div>

      <div className="mt-1.5 font-medium text-fg">
        {/* i18n-ignore */}
        {String(q.prompt || q.header || 'Sign-in requested')}
      </div>
      {typeof q.details === 'string' && q.details && (
        <p className="mt-1 text-[12px] text-fg-dim">{q.details}</p>
      )}
      {secret.hint && <p className="mt-1 text-[12px] text-fg-dim">{secret.hint}</p>}
      {(() => {
        const visibleHosts = (secret.hosts ?? []).filter((h) => h.toLowerCase() !== 'sandbox.invalid');
        if (!secret.name && visibleHosts.length === 0) return null;
        return (
          <div className="mt-1 flex flex-wrap gap-2 font-mono text-[11.5px] text-fg-dim">
            {secret.name && <span>{secret.name}</span>}
            {visibleHosts.length > 0 && <span>{visibleHosts.join(', ')}</span>}
          </div>
        );
      })()}

      {answerOnDevice ? (
        <div className="mt-2.5 flex flex-wrap items-center justify-between gap-2">
          <p className="text-[12.5px] text-warn-ink">
            {/* i18n-ignore */}
            {`Open this chat on ${answerOnDevice} to save the sign-in.`}
          </p>
          <button
            type="button"
            disabled={!canEdit || busy}
            onClick={() => void handleDecline()}
            className="inline-flex min-h-[36px] items-center rounded-lg border border-line bg-panel-2 px-3 py-1 text-[12.5px] font-medium text-fg hover:text-danger-ink disabled:opacity-50"
          >
            {/* i18n-ignore */}
            Decline
          </button>
        </div>
      ) : (
        <form onSubmit={(e) => void handleSave(e)} autoComplete="off" className="mt-2.5 space-y-2">
          {isBasic ? (
            <div className="flex flex-col gap-2 sm:flex-row">
              <input
                id={`${uid}-username`}
                type="text"
                aria-label="Username" // i18n-ignore
                placeholder="Username" // i18n-ignore
                autoComplete="off"
                autoCapitalize="off"
                autoCorrect="off"
                spellCheck={false}
                disabled={!canEdit || busy}
                value={username}
                onChange={(e) => setUsername(e.target.value)}
                className="h-9 min-w-0 flex-1 rounded-lg border border-line bg-panel-2 px-2.5 font-mono text-[12.5px] text-fg outline-none focus:border-accent disabled:opacity-50"
              />
              <input
                id={`${uid}-password`}
                type="password"
                aria-label="Password" // i18n-ignore
                placeholder="Password" // i18n-ignore
                autoComplete="new-password"
                autoCapitalize="off"
                autoCorrect="off"
                spellCheck={false}
                disabled={!canEdit || busy}
                value={password}
                onChange={(e) => setPassword(e.target.value)}
                className="h-9 min-w-0 flex-1 rounded-lg border border-line bg-panel-2 px-2.5 font-mono text-[12.5px] text-fg outline-none focus:border-accent disabled:opacity-50"
              />
            </div>
          ) : (
            <input
              id={`${uid}-token`}
              type="password"
              aria-label={secret.name || 'Secret value'} // i18n-ignore
              placeholder={secret.name ? `${secret.name} value` : 'Token or API key'} // i18n-ignore
              autoComplete="new-password"
              autoCapitalize="off"
              autoCorrect="off"
              spellCheck={false}
              disabled={!canEdit || busy}
              value={value}
              onChange={(e) => setValue(e.target.value)}
              className="h-9 w-full rounded-lg border border-line bg-panel-2 px-2.5 font-mono text-[12.5px] text-fg outline-none focus:border-accent disabled:opacity-50"
            />
          )}
          <div className="flex flex-wrap items-center gap-2">
            <button
              type="submit"
              disabled={!canEdit || busy || !ready}
              className="inline-flex min-h-[36px] items-center rounded-lg bg-accent px-3 py-1 text-[12.5px] font-medium text-accent-foreground disabled:opacity-50"
            >
              {/* i18n-ignore */}
              {busy ? 'Saving…' : 'Save to vault'}
            </button>
            <button
              type="button"
              disabled={!canEdit || busy}
              onClick={() => void handleDecline()}
              className="inline-flex min-h-[36px] items-center rounded-lg border border-line bg-panel-2 px-3 py-1 text-[12.5px] font-medium text-fg hover:text-danger-ink disabled:opacity-50"
            >
              {/* i18n-ignore */}
              Decline
            </button>
          </div>
        </form>
      )}

      {error && (
        <p role="alert" className="mt-2 text-[12px] text-danger-ink">
          {error}
        </p>
      )}
    </div>
  );
}

interface StructuredQuestionDraft {
  picks: string[];
  text: string;
  skipped: boolean;
}

function normalizeQuestionItems(q: InboxQuestion['question']): QuestionItem[] {
  const rawQuestions = Array.isArray(q.questions) ? q.questions : [];
  const valid = rawQuestions.filter(
    (entry): entry is QuestionItem =>
      Boolean(entry) &&
      typeof entry === 'object' &&
      !Array.isArray(entry) &&
      typeof (entry as QuestionItem).id === 'string' &&
      typeof (entry as QuestionItem).prompt === 'string',
  );
  if (valid.length > 0) {
    return valid.map((it) => {
      const options = Array.isArray(it.options) ? it.options : [];
      return {
        ...it,
        options,
        multiple: Boolean(it.multiple && options.length > 0),
        allow_free_text: it.allow_free_text ?? (options.length === 0),
      };
    });
  }
  const options = Array.isArray(q.options) ? q.options : [];
  const recommendedMany = Array.isArray(q.recommended_option_ids)
    ? q.recommended_option_ids.filter((id): id is string => typeof id === 'string' && id.trim().length > 0)
    : undefined;
  return [
    {
      id: 'q1',
      prompt: String(q.prompt || q.header || 'Agent question'), // i18n-ignore
      details: typeof q.details === 'string' ? q.details : undefined,
      options,
      multiple: Boolean(q.multiple && options.length > 0),
      allow_free_text: q.allow_free_text ?? true,
      recommended_option_id: q.recommended_option_id ?? null,
      ...(recommendedMany && recommendedMany.length > 0 ? { recommended_option_ids: recommendedMany } : {}),
    },
  ];
}

function recommendedSetFor(it: QuestionItem): Set<string> {
  const set = new Set<string>();
  if (Array.isArray(it.recommended_option_ids)) {
    for (const id of it.recommended_option_ids) {
      if (typeof id === 'string' && id) set.add(id);
    }
  }
  if (typeof it.recommended_option_id === 'string' && it.recommended_option_id) {
    set.add(it.recommended_option_id);
  }
  return set;
}

function emptyDraft(): StructuredQuestionDraft {
  return { picks: [], text: '', skipped: false };
}

function QuestionRow({
  item,
  canEdit,
  settledState,
  onAnswered,
  onSettled,
}: {
  item: InboxQuestion;
  canEdit: boolean;
  settledState?: Tier2SettledState;
  onAnswered: (id: string) => void;
  onSettled: (id: string, state: Tier2SettledState) => void;
}) {
  const q = item.question ?? { request_id: item.id };
  const requestId = typeof q.request_id === 'string' && q.request_id.trim() ? q.request_id.trim() : item.id;
  const secretSpec = parseSecretSpec(q.secret);
  const items = useMemo(() => normalizeQuestionItems(q), [q]);
  const isStructured = items.length > 1 || items.some((it) => Boolean(it.multiple));

  const [busy, setBusy] = useState(false);
  const [text, setText] = useState('');
  const [step, setStep] = useState(0);
  const [drafts, setDrafts] = useState<StructuredQuestionDraft[]>(() => items.map(() => emptyDraft()));
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    setStep(0);
    setDrafts(items.map(() => emptyDraft()));
    setText('');
    setError(null);
  }, [requestId, items.length]);

  const submitAnswer = useCallback(
    async (body: { option_id?: string; text?: string; answers?: CardAnswer[] }) => {
      if (!canEdit || busy) return;
      setBusy(true);
      setError(null);
      try {
        await api.post('/agents/question', {
          request_id: requestId,
          action: 'answer',
          ...body,
        });
        onAnswered(item.id);
      } catch (err) {
        const status = getHttpStatus(err);
        if (status === 404) {
          onSettled(item.id, 'resolved_elsewhere');
        } else if (status === 410) {
          onSettled(item.id, 'expired');
        } else {
          setError(errorMessage(err, 'Could not send answer.')); // i18n-ignore
        }
      } finally {
        setBusy(false);
      }
    },
    [canEdit, busy, requestId, item.id, onAnswered, onSettled],
  );

  if (secretSpec !== null) {
    return (
      <SecretQuestionRow
        item={item}
        secret={secretSpec}
        canEdit={canEdit}
        settledState={settledState}
        onAnswered={onAnswered}
        onSettled={onSettled}
      />
    );
  }

  if (settledState === 'resolved_elsewhere' || settledState === 'expired') {
    return <SettledPill state={settledState} />;
  }

  const answerOnDevice = extractAnswerOnDevice(q);

  if (isStructured) {
    const safeStep = Math.min(step, Math.max(0, items.length - 1));
    const cur = items[safeStep];
    const draft = drafts[safeStep] ?? emptyDraft();
    const recommendedIds = recommendedSetFor(cur);
    const stepAnswered = draft.picks.length > 0 || Boolean(draft.text.trim());
    const isLast = safeStep === items.length - 1;

    const updateCurrent = (updater: (prev: StructuredQuestionDraft) => StructuredQuestionDraft) => {
      setDrafts((prev) =>
        items.map((_, idx) => {
          const base = prev[idx] ?? emptyDraft();
          return idx === safeStep ? updater(base) : base;
        }),
      );
    };

    const toggleOption = (optionId: string) => {
      if (!canEdit || busy) return;
      updateCurrent((prev) => {
        if (cur.multiple) {
          const exists = prev.picks.includes(optionId);
          return {
            ...prev,
            skipped: false,
            picks: exists ? prev.picks.filter((id) => id !== optionId) : [...prev.picks, optionId],
          };
        }
        return {
          picks: [optionId],
          text: '',
          skipped: false,
        };
      });
    };

    const advance = (skip = false) => {
      if (!canEdit || busy) return;
      if (!skip && !stepAnswered) return;
      const nextDrafts = items.map((_, idx) => {
        const base = drafts[idx] ?? emptyDraft();
        if (idx !== safeStep) return base;
        return skip ? { picks: [], text: '', skipped: true } : { ...base, skipped: false };
      });
      setDrafts(nextDrafts);
      if (!isLast) {
        setStep(safeStep + 1);
        return;
      }
      const answers: CardAnswer[] = items.map((it, idx) => {
        const d = nextDrafts[idx] ?? emptyDraft();
        const trimmed = d.text.trim();
        if (d.skipped || (d.picks.length === 0 && !trimmed)) {
          return { question_id: it.id, skipped: true };
        }
        if (!it.multiple && trimmed) {
          return { question_id: it.id, text: trimmed };
        }
        return {
          question_id: it.id,
          ...(d.picks.length > 0 ? { option_ids: d.picks } : {}),
          ...(trimmed ? { text: trimmed } : {}),
        };
      });
      void submitAnswer({ answers });
    };

    return (
      <div className="rounded-xl border border-info-ink/35 border-l-4 border-l-info-ink bg-panel p-3 text-[13px] text-fg">
        <div className="flex items-center gap-1.5 font-mono text-[10.5px] uppercase tracking-wider text-info-ink">
          <HelpCircle size={13} aria-hidden="true" />
          <span>
            {/* i18n-ignore */}
            {items.length > 1 ? `Question ${safeStep + 1} of ${items.length}` : 'Question'}
            {item.agent_name ? ` · ${item.agent_name}` : ''}
          </span>
        </div>
        <div className="mt-1.5 font-medium text-fg">{cur.prompt}</div>
        {cur.details && <p className="mt-1 text-[12px] text-fg-dim">{cur.details}</p>}
        {cur.multiple && !answerOnDevice && (
          <p className="mt-1 font-mono text-[11px] text-fg-dim">
            {/* i18n-ignore */}
            Select one or more
          </p>
        )}
        {answerOnDevice && (
          <p className="mt-1.5 text-[12px] text-warn-ink">
            {/* i18n-ignore */}
            {`Open this chat on ${answerOnDevice} to answer.`}
          </p>
        )}

        {!answerOnDevice && cur.options.length > 0 && (
          <div
            className="mt-2.5 flex flex-wrap gap-1.5"
            role={cur.multiple ? 'group' : 'radiogroup'}
            aria-label={cur.prompt}
          >
            {cur.options.map((opt) => {
              const selected = draft.picks.includes(opt.id);
              const recommended = recommendedIds.has(opt.id);
              return (
                <button
                  key={opt.id}
                  type="button"
                  role={cur.multiple ? 'checkbox' : 'radio'}
                  aria-checked={selected}
                  disabled={!canEdit || busy}
                  onClick={() => toggleOption(opt.id)}
                  className={cn(
                    'min-h-[36px] rounded-lg border px-2.5 py-1 text-left text-[12.5px] transition-colors disabled:opacity-50',
                    selected
                      ? 'border-accent bg-accent/15 font-medium text-fg'
                      : recommended
                        ? 'border-accent-ink/70 bg-accent/5 text-fg hover:border-accent-ink'
                        : 'border-line bg-panel-2 text-fg hover:border-fg-dim',
                  )}
                >
                  {opt.label}
                </button>
              );
            })}
          </div>
        )}

        {!answerOnDevice && (cur.allow_free_text !== false || cur.options.length === 0) && (
          <div className="mt-2.5">
            <input
              type="text"
              aria-label={cur.options.length > 0 ? 'Other answer' : 'Reply to question'} // i18n-ignore
              placeholder={cur.options.length > 0 ? 'Or type another answer…' : 'Type your answer…'} // i18n-ignore
              disabled={!canEdit || busy}
              value={draft.text}
              onChange={(e) => {
                const val = e.target.value;
                updateCurrent((prev) => ({
                  ...prev,
                  text: val,
                  skipped: false,
                  ...(!cur.multiple && val.trim() ? { picks: [] } : {}),
                }));
              }}
              onKeyDown={(e) => {
                if (e.key === 'Enter' && stepAnswered) {
                  e.preventDefault();
                  advance(false);
                }
              }}
              className="h-9 w-full rounded-lg border border-line bg-panel-2 px-2.5 text-[12.5px] text-fg outline-none focus:border-accent disabled:opacity-50"
            />
          </div>
        )}

        {!answerOnDevice && (
          <div className="mt-2.5 flex flex-wrap items-center gap-2">
            <button
              type="button"
              disabled={!canEdit || busy}
              onClick={() => advance(true)}
              className="inline-flex min-h-[36px] items-center rounded-lg border border-line bg-panel-2 px-2.5 py-1 text-[12px] text-fg-dim hover:text-fg disabled:opacity-50"
            >
              {/* i18n-ignore */}
              Skip
            </button>
            <span className="flex-1" />
            {safeStep > 0 && (
              <button
                type="button"
                disabled={!canEdit || busy}
                onClick={() => setStep(safeStep - 1)}
                className="inline-flex min-h-[36px] items-center rounded-lg border border-line bg-panel-2 px-2.5 py-1 text-[12px] font-medium text-fg disabled:opacity-50"
              >
                {/* i18n-ignore */}
                Back
              </button>
            )}
            <button
              type="button"
              disabled={!canEdit || busy || !stepAnswered}
              onClick={() => advance(false)}
              className="inline-flex min-h-[36px] items-center rounded-lg bg-accent px-3 py-1 text-[12.5px] font-medium text-accent-foreground disabled:opacity-50"
            >
              {/* i18n-ignore */}
              {isLast ? (items.length > 1 ? 'Send answers' : 'Send answer') : 'Next'}
            </button>
          </div>
        )}

        {error && (
          <p role="alert" className="mt-2 text-[12px] text-danger-ink">
            {error}
          </p>
        )}
      </div>
    );
  }

  const single = items[0];

  return (
    <div className="rounded-xl border border-info-ink/35 border-l-4 border-l-info-ink bg-panel p-3 text-[13px] text-fg">
      <div className="flex items-center gap-1.5 font-mono text-[10.5px] uppercase tracking-wider text-info-ink">
        <HelpCircle size={13} aria-hidden="true" />
        {/* i18n-ignore */}
        <span>Question{item.agent_name ? ` · ${item.agent_name}` : ''}</span>
      </div>
      <div className="mt-1.5 font-medium text-fg">{single.prompt}</div>
      {single.details && (
        <p className="mt-1 text-[12px] text-fg-dim">{single.details}</p>
      )}
      {answerOnDevice && (
        <p className="mt-1.5 text-[12px] text-warn-ink">
          {/* i18n-ignore */}
          {`Open this chat on ${answerOnDevice} to answer.`}
        </p>
      )}

      {!answerOnDevice && single.options.length > 0 && (
        <div className="mt-2.5 flex flex-wrap gap-1.5">
          {single.options.map((opt) => (
            <button
              key={opt.id}
              type="button"
              disabled={!canEdit || busy}
              onClick={() => void submitAnswer({ option_id: opt.id })}
              className={cn(
                'min-h-[36px] rounded-lg border px-2.5 py-1 text-left text-[12.5px] transition-colors disabled:opacity-50',
                opt.id === single.recommended_option_id
                  ? 'border-accent-ink bg-accent/10 font-medium text-fg'
                  : 'border-line bg-panel-2 text-fg hover:border-fg-dim',
              )}
            >
              {opt.label}
            </button>
          ))}
        </div>
      )}

      {!answerOnDevice && (single.allow_free_text !== false || single.options.length === 0) && (
        <form
          className="mt-2.5 flex gap-2"
          onSubmit={(e) => {
            e.preventDefault();
            if (text.trim()) void submitAnswer({ text: text.trim() });
          }}
        >
          <input
            type="text"
            aria-label="Reply to question" // i18n-ignore
            placeholder="Type your answer…" // i18n-ignore
            disabled={!canEdit || busy}
            value={text}
            onChange={(e) => setText(e.target.value)}
            className="h-9 min-w-0 flex-1 rounded-lg border border-line bg-panel-2 px-2.5 text-[12.5px] text-fg outline-none focus:border-accent disabled:opacity-50"
          />
          <button
            type="submit"
            disabled={!canEdit || busy || !text.trim()}
            className="inline-flex min-h-[36px] items-center rounded-lg bg-accent px-3 py-1 text-[12.5px] font-medium text-accent-foreground disabled:opacity-50"
          >
            {/* i18n-ignore */}
            Send
          </button>
        </form>
      )}

      {error && (
        <p role="alert" className="mt-2 text-[12px] text-danger-ink">
          {error}
        </p>
      )}
    </div>
  );
}

function StandardApprovalRow({
  item,
  canEdit,
  settledState,
  onApprove,
  onDeny,
}: {
  item: InboxApproval;
  canEdit: boolean;
  settledState?: Tier2SettledState;
  onApprove: () => Promise<void>;
  onDeny: () => Promise<void>;
}) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const answerOnDevice = extractAnswerOnDevice(item);
  const nonDevice = Boolean(answerOnDevice || item.needs_device);
  const preview = approvalPreview(item, 180);

  const decide = useCallback(
    async (approved: boolean) => {
      if (!canEdit || busy) return;
      setBusy(true);
      setError(null);
      try {
        if (approved) await onApprove();
        else await onDeny();
      } catch (err) {
        setError(errorMessage(err, 'Could not submit decision.')); // i18n-ignore
      } finally {
        setBusy(false);
      }
    },
    [canEdit, busy, onApprove, onDeny],
  );

  if (settledState) {
    return <SettledPill state={settledState} />;
  }

  return (
    <div className="rounded-xl border border-line bg-panel-2/60 p-3 text-[13px] text-fg">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <span className="font-medium text-fg">{approvalTitle(item)}</span>
        {item.risk_level && (
          <span className="rounded-full border border-line bg-panel px-2 py-0.5 font-mono text-[11px] text-fg-dim">
            {item.risk_level}
          </span>
        )}
      </div>
      {item.details && <p className="mt-1 text-[12px] text-fg-dim">{item.details}</p>}
      {preview && preview !== '{}' && (
        <div className="mt-2 truncate rounded-md border border-line bg-panel px-2.5 py-1.5 font-mono text-[11.5px] text-fg-dim">
          {preview}
        </div>
      )}

      {nonDevice ? (
        <div className="mt-2.5 flex flex-wrap items-center justify-between gap-2">
          <p className="text-[12px] text-warn-ink">
            {answerOnDevice
              ? // i18n-ignore
                `Open this chat on ${answerOnDevice} to approve.`
              : 'Review & approve on a signed-in Cognitrix device.' /* i18n-ignore */
            }
          </p>
          <button
            type="button"
            disabled={!canEdit || busy}
            onClick={() => void decide(false)}
            className="inline-flex min-h-[36px] items-center rounded-lg border border-danger-ink/35 bg-danger/10 px-3 py-1 text-[12.5px] font-medium text-danger-ink disabled:opacity-50"
          >
            {/* i18n-ignore */}
            Deny
          </button>
        </div>
      ) : (
        <div className="mt-2.5 flex flex-wrap items-center gap-2">
          <button
            type="button"
            disabled={!canEdit || busy}
            onClick={() => void decide(true)}
            className="inline-flex min-h-[36px] items-center rounded-lg bg-accent px-3 py-1 text-[12.5px] font-medium text-accent-foreground disabled:opacity-50"
          >
            {/* i18n-ignore */}
            Allow
          </button>
          <button
            type="button"
            disabled={!canEdit || busy}
            onClick={() => void decide(false)}
            className="inline-flex min-h-[36px] items-center rounded-lg border border-danger-ink/35 bg-danger/10 px-3 py-1 text-[12.5px] font-medium text-danger-ink disabled:opacity-50"
          >
            {/* i18n-ignore */}
            Deny
          </button>
        </div>
      )}

      {error && (
        <p role="alert" className="mt-2 text-[12px] text-danger-ink">
          {error}
        </p>
      )}
    </div>
  );
}

export interface InboxStackWidgetProps {
  widget: InlineWidgetPayload;
  onOpenStage?: (stage: Record<string, unknown>, link: StageLink) => void;
  activeApprovalIds?: ReadonlySet<string> | string[];
}

export function InboxStackWidget({
  widget,
  onOpenStage,
  activeApprovalIds,
}: InboxStackWidgetProps) {
  const data = widget.data && typeof widget.data === 'object' ? widget.data : {};
  const hasExplicitItems = Array.isArray(data.items);
  const explicitItems = useMemo(
    () => (hasExplicitItems ? (data.items as InboxItem[]) : null),
    [hasExplicitItems, data.items],
  );
  const notifications = useOptionalNotifications();
  const canEdit = widget.can_edit !== false;

  const [fetchedItems, setFetchedItems] = useState<InboxItem[] | null>(null);
  const [loading, setLoading] = useState(false);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [answeredIds, setAnsweredIds] = useState<Set<string>>(() => new Set());
  const [answeredCount, setAnsweredCount] = useState(0);
  const [settledMap, setSettledMap] = useState<Record<string, Tier2SettledState>>({});
  const seenReportedRef = useRef<Set<string>>(new Set());

  useEffect(() => {
    if (explicitItems !== null || notifications !== null) return;
    let alive = true;
    const controller = new AbortController();
    setLoading(true);
    setLoadError(null);
    api
      .get<{ items?: InboxItem[] }>('/inbox', { signal: controller.signal })
      .then((res) => {
        if (!alive) return;
        setFetchedItems(Array.isArray(res.data?.items) ? res.data.items : []);
      })
      .catch((err) => {
        if (!alive || controller.signal.aborted) return;
        setLoadError(errorMessage(err, 'Could not load inbox items.')); // i18n-ignore
      })
      .finally(() => {
        if (alive) setLoading(false);
      });
    return () => {
      alive = false;
      controller.abort();
    };
  }, [explicitItems, notifications]);

  const rawItems: InboxItem[] = useMemo(() => {
    if (explicitItems !== null) return explicitItems;
    if (notifications !== null) return notifications.inbox;
    return fetchedItems ?? [];
  }, [explicitItems, notifications, fetchedItems]);

  const activeSet = useMemo(() => {
    if (!activeApprovalIds) return new Set<string>();
    return new Set(activeApprovalIds);
  }, [activeApprovalIds]);

  const visibleItems = useMemo(
    () =>
      rawItems.filter((item) => {
        if (!item || typeof item !== 'object' || !item.id) return false;
        if (answeredIds.has(item.id)) return false;
        if (item.kind === 'approval' && activeSet.has(item.id)) return false;
        return true;
      }),
    [rawItems, answeredIds, activeSet],
  );

  const pendingCount = useMemo(
    () => visibleItems.filter((item) => !settledMap[item.id]).length,
    [visibleItems, settledMap],
  );

  // Best-effort seen reporting once per visible chat approval ID.
  useEffect(() => {
    for (const item of visibleItems) {
      if (item.kind !== 'approval' || item.source !== 'chat') continue;
      if (settledMap[item.id]) continue;
      if (seenReportedRef.current.has(item.id)) continue;
      seenReportedRef.current.add(item.id);
      void api.post('/agents/approval/seen', { request_id: item.id }).catch(() => {});
    }
  }, [visibleItems, settledMap]);

  const markAnswered = useCallback(
    (id: string) => {
      setAnsweredIds((prev) => {
        if (prev.has(id)) return prev;
        const next = new Set(prev);
        next.add(id);
        return next;
      });
      setAnsweredCount((c) => c + 1);
      if (notifications?.refreshInbox) {
        void notifications.refreshInbox();
      }
    },
    [notifications],
  );

  const markSettled = useCallback((id: string, state: Tier2SettledState) => {
    setSettledMap((prev) => ({ ...prev, [id]: state }));
  }, []);

  const handleApprovalDecision = useCallback(
    async (item: InboxApproval, approved: boolean) => {
      try {
        await answerApproval(item, approved);
        markAnswered(item.id);
      } catch (err) {
        const status = getHttpStatus(err);
        if (status === 404 || (status === 409 && isTaskApproval(item))) {
          markSettled(item.id, 'resolved_elsewhere');
          return;
        }
        if (status === 410) {
          markSettled(item.id, 'expired');
          return;
        }
        throw err;
      }
    },
    [markAnswered, markSettled],
  );

  const stageLink: StageLink | null =
    widget.stage_link
    ?? (onOpenStage
      ? { label: 'Open Inbox', route: '/inbox', stage: { kind: 'inbox' } } // i18n-ignore
      : { label: 'Open Inbox', route: '/inbox' }); // i18n-ignore

  if (loading && rawItems.length === 0) {
    return (
      <div
        data-widget-id={widget.widget_id || undefined}
        data-widget-kind="inbox_stack"
        className="max-w-2xl rounded-xl border border-line bg-panel px-3.5 py-2.5 text-[12.5px] text-fg-dim"
      >
        {/* i18n-ignore */}
        Loading inbox…
      </div>
    );
  }

  if (!loadError && visibleItems.length === 0) {
    return (
      <div
        role="status"
        data-widget-id={widget.widget_id || undefined}
        data-widget-kind="inbox_stack"
        className="inline-flex max-w-2xl items-center gap-2 rounded-full border border-ok/35 bg-ok/12 px-3 py-1 text-[12px] font-medium text-ok"
      >
        <CheckCircle2 size={13} aria-hidden="true" />
        <span>
          {answeredCount > 0
            ? // i18n-ignore
              `✓ All caught up · ${answeredCount} answered`
            : // i18n-ignore
              '✓ All caught up'}
        </span>
      </div>
    );
  }

  return (
    <div
      data-widget-id={widget.widget_id || undefined}
      data-widget-kind="inbox_stack"
      className="max-w-2xl space-y-2.5 rounded-xl border border-line bg-panel p-3.5 text-[13px] text-fg"
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-1.5 font-medium text-fg">
          <Inbox size={14} className="shrink-0 text-warn-ink" aria-hidden="true" />
          {/* i18n-ignore */}
          <span>{widget.title || 'Needs your review'}</span>
          <span
            data-testid="inbox-pending-count"
            className="rounded-full bg-warn/15 px-2 py-0.5 text-[11px] font-medium text-warn-ink"
          >
            {pendingCount}
          </span>
        </div>
        {stageLink && <StageLinkControl link={stageLink} onOpenStage={onOpenStage} />}
      </div>

      {widget.subtitle && <p className="text-[12.5px] text-fg-dim">{widget.subtitle}</p>}

      {loadError && (
        <div role="alert" className="text-[12px] text-danger-ink">
          {loadError}
        </div>
      )}

      <div className="space-y-2">
        {visibleItems.map((item) => {
          if (item.kind === 'approval') {
            if (!isAppControlApproval(item)) {
              return (
                <StandardApprovalRow
                  key={item.id}
                  item={item}
                  canEdit={canEdit}
                  settledState={settledMap[item.id]}
                  onApprove={() => handleApprovalDecision(item, true)}
                  onDeny={() => handleApprovalDecision(item, false)}
                />
              );
            }
            const rawCategories = (item as { categories?: unknown }).categories;
            const categories = Array.isArray(rawCategories)
              ? rawCategories.filter((c): c is string => typeof c === 'string')
              : undefined;
            const answerOnDevice = extractAnswerOnDevice(item);
            return (
              <Tier2ApprovalCard
                key={item.id}
                approval={{
                  id: item.id,
                  request_id: item.id,
                  tool_name: item.tool_name,
                  params: item.params,
                  risk_level: item.risk_level,
                  ...(categories ? { categories } : {}),
                  details: item.details,
                  ...(answerOnDevice ? { answer_on_device: answerOnDevice } : {}),
                  needs_device: item.needs_device,
                  agent_name: item.agent_name,
                  task_title: item.task_title,
                  source: isTaskApproval(item) ? 'task' : 'chat',
                }}
                disabled={!canEdit}
                autoSettle={false}
                settledState={settledMap[item.id] ?? null}
                onApprove={() => handleApprovalDecision(item, true)}
                onDeny={() => handleApprovalDecision(item, false)}
              />
            );
          }

          if (item.kind === 'question') {
            return (
              <QuestionRow
                key={item.id}
                item={item}
                canEdit={canEdit}
                settledState={settledMap[item.id]}
                onAnswered={markAnswered}
                onSettled={markSettled}
              />
            );
          }

          const title =
            item.kind === 'skill_draft'
              ? item.name
              : item.title;
          return (
            <div
              key={item.id}
              className="flex items-center justify-between gap-2 rounded-lg border border-line bg-panel-2 px-3 py-2 text-[12.5px]"
            >
              <span className="truncate font-medium text-fg">{title}</span>
              {stageLink && <StageLinkControl link={stageLink} onOpenStage={onOpenStage} />}
            </div>
          );
        })}
      </div>
    </div>
  );
}
