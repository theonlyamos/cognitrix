import { lazy, memo, Suspense, useCallback, useState } from 'react';
import { BookmarkPlus, Check, Copy, GitBranch, LoaderCircle, Pencil, RefreshCw, Volume2, VolumeOff } from 'lucide-react';
import { ArtifactPreview } from '@/components/ArtifactPreview';
import { AnsweredQuestions, answeredSummary } from '@/components/AnsweredQuestions';
import { ArtifactCard } from '@/components/artifacts/ArtifactCard';
import { AppViewCard } from '@/components/appviews/AppViewCard';
import { InfoCard, InfoCardPending } from '@/components/cards/InfoCard';
import { AppCard } from '@/components/hosted-apps/AppCard';
import { FileCards } from '@/components/files/FileCards';
import { FilesShelf } from '@/components/files/FilesShelf';
import { MemoryNotice } from '@/components/MemoryNotice';
import { SentQuotes } from '@/components/SelectionReply';
import { splitQuotes } from '@/lib/quoteReply';
import { splitPage } from '@/lib/pageContent';
import { SentPageCard } from '@/components/SentPageCard';
import { ChangeNoticeGroup } from '@/components/ChangeNotice';
import { WidgetGroup } from '@/components/InlineWidgetCard';
import { ThemeNotice, themeChanges } from '@/components/ThemeNotice';
import { isShowCardToolName, type ChatMessage, type ToolArtifact, type ToolUse } from '@/context/SessionContext';
import { appViewFrom } from '@/lib/appViews';
import { publishedFrom } from '@/lib/artifactPages';
import { publishedAppFrom } from '@/lib/hostedApps';
import { memoryChange } from '@/lib/memories';
import { groupToolUses } from '@/lib/toolGroups';
import { extractStepsFromTool, formatToolSubtitle, isChecklistToolName, normalizeToolName } from '@/lib/toolSummary';
import type { StageLink } from '@/lib/uiActions';
import {
  BlockedEndpointNotice, RefusedNotice, SignInNeededNotice, blockedEndpoint, isRefusal, signInNeeded,
} from '@/components/SafetyNotices';
import { splitAuthor } from '@/lib/sharedChats';
import { parsePress, requestCardAction } from '@/lib/cards';
import { normalizeStageTarget } from '@/lib/stage';
import { useOptionalStage } from '@/context/StageContext';
import { nextStep } from '@/lib/proactive';
import { speakText, stopSpeaking, useSpeechState } from '@/lib/speech';
import { cn } from '@/lib/utils';
import { tr } from '@/lib/i18n';
import { fmtFullTime, fmtTime, fmtTook } from '@/lib/messageTime';
import { hasOpenThinkBlock, stripInlineThinking, ThinkingBlock, thinkingText } from '@/components/ThinkingBlock';
import { thinkBlocks, thinkingLive } from '@/lib/savedReply';

// Fetched as soon as the chat page loads, alongside the chat itself, so the
// first reply doesn't wait for it (it is not part of the app's first bundle).
const loadStreamingMessage = () => import('@/components/StreamingMessage');
const StreamingMessage = lazy(loadStreamingMessage);
void loadStreamingMessage().catch(() => {});

const humanizeTool = (name: string) => name.replace(/_/g, ' ');

const prettyJson = (value: string) => {
  try {
    return JSON.stringify(JSON.parse(value), null, 2);
  } catch {
    return value;
  }
};


interface ChatMessageRowProps {
  message: ChatMessage;
  isLast: boolean;
  streaming: boolean;
  sessionId?: string;
  onEditSource?: (artifact: ToolArtifact) => void;
  selectedEditSourceId?: string;
  /** Reword this message and send it again (the person's own messages). */
  onEdit?: (message: ChatMessage) => void;
  /** Ask for a new answer to the last question (the latest reply only). */
  onRegenerate?: () => void;
  /** Start a new chat that keeps everything up to and including this reply. */
  onBranch?: (message: ChatMessage) => void;
  /** Save how this chat did its job as a playbook (the last reply only). */
  onPlaybook?: () => void;
  /** Say yes to the "Next step: …" a reply ends with (the latest reply only). */
  onNextStep?: (step: string) => void;
  /** Tool call ids (comma separated) whose card a later one in the same turn replaces: a page
   *  published again, or a page in the person's browser looked at again. */
  supersededCards?: string;
  /** Whether a local file link in a reply can be opened directly in the Changes panel. */
  canOpenFile?: (path: string) => boolean;
  /** Opens a changed file's diff in the Changes panel. */
  onOpenFile?: (path: string) => void;
  /** Opens a Dynamic Stage target from an inline ChangeNotice or widget. */
  onOpenStage?: (stage: Record<string, unknown>, link: StageLink) => void;
  /** Sends a chat message triggered by an interactive UI block action. */
  onSendAction?: (message: string) => void;
  /** Dispatches UI actions returned by a Tier 1 Undo response. */
  onUiActions?: (actions: unknown[]) => void;
  /** Request IDs of approvals already shown as live chat cards, so inline inbox_stack widgets suppress duplicates. */
  activeApprovalIds?: ReadonlySet<string> | string[];
  /** A step row (tool or assistant) in a finished turn whose run header is
   *  folded: tool chips and thinking blocks go, while anything the person
   *  sees or acts on (reply words, cards, answered questions, notices,
   *  previews, files) stays. */
  foldSteps?: boolean;
  /** Whether this row's turn displays a RunHeader (hosting the checklist). */
  hasRunHeader?: boolean;
}

/** The person's words, with any quoted reply text shown as a quote above them. */
function UserText({ content }: { content: string }) {
  const sent = splitPage(content);
  const { quotes, text } = splitQuotes(sent.text);
  return (
    <>
      <SentQuotes quotes={quotes} />
      {text && <div className="whitespace-pre-wrap break-words leading-relaxed">{text}</div>}
      {sent.page && <SentPageCard page={sent.page} />}
    </>
  );
}

const actionClass =
  'inline-flex min-h-11 min-w-11 items-center justify-center rounded-md text-fg-dim transition-colors hover:bg-panel-2 hover:text-fg focus-visible:text-fg md:min-h-0 md:min-w-0 md:p-1';
const iconProps = { size: 14, strokeWidth: 1.75, 'aria-hidden': true } as const;

/** Reasoning the model streamed inside <think> tags is not part of the answer. */
export const withoutThinking = (text: string) => stripInlineThinking(text).trim();

const hasRichToolOutput = (tool: ToolUse) => Boolean(
  tool.card
  || tool.files?.length
  || tool.page
  || tool.notices?.length
  || tool.widgets?.length
  || tool.artifacts?.length
  || normalizeToolName(tool.name) === 'show_card'
  || (tool.status === 'done' && answeredSummary(tool.name, tool.params, tool.result))
  || (tool.status !== 'running' && isRefusal(tool.result))
  || (tool.status !== 'running' && signInNeeded(tool.result))
  || (tool.status === 'done' && memoryChange(tool.name, tool.result))
  || (tool.status !== 'running' && !tool.notices?.length && themeChanges(tool.name, tool.result).length > 0)
  || (tool.status === 'done' && publishedFrom(tool.name, tool.result ?? undefined))
  || (tool.status === 'done' && appViewFrom(tool.result))
  || (tool.status === 'done' && publishedAppFrom(tool.name, tool.result ?? undefined)),
);

function CopyButton({ text }: { text: string }) {
  const [copied, setCopied] = useState(false);
  return (
    <button
      type="button"
      className={actionClass}
      aria-label={copied ? tr('ui.chatMessageRow.copied') : tr('ui.chatMessageRow.copy')}
      title={copied ? tr('ui.chatMessageRow.copied') : tr('ui.chatMessageRow.copy')}
      onClick={() => {
        void navigator.clipboard?.writeText(text).then(() => {
          setCopied(true);
          window.setTimeout(() => setCopied(false), 1500);
        }).catch(() => {});
      }}
    >
      {copied ? <Check {...iconProps} className="text-accent-ink" /> : <Copy {...iconProps} />}
    </button>
  );
}

/** Read a reply aloud, or stop reading it. */
function ListenButton({ id, text, plain }: { id: string; text: string; plain?: boolean }) {
  const speech = useSpeechState();
  const mine = speech.id === id;
  const active = mine && speech.phase !== 'idle';
  const loading = active && speech.phase === 'loading';
  const label = active ? (loading ? tr('ui.chatMessageRow.loadingStop') : tr('ui.chatMessageRow.stop')) : tr('ui.chatMessageRow.listen');
  return (
    <>
      <button
        type="button"
        className={cn(actionClass, active && 'text-accent-ink')}
        aria-pressed={active}
        aria-label={label}
        title={label}
        onClick={() => (active ? stopSpeaking() : void speakText(id, text, null, { plain }))}
      >
        {loading ? <LoaderCircle {...iconProps} className="animate-spin" />
          : active ? <VolumeOff {...iconProps} />
          : <Volume2 {...iconProps} />}
      </button>
      {mine && speech.error && <span role="alert" className="font-mono text-[10.5px] text-danger-ink">{speech.error}</span>}
    </>
  );
}

export const ChatMessageRow = memo(function ChatMessageRow({
  message,
  isLast,
  streaming,
  sessionId,
  onEditSource,
  selectedEditSourceId,
  onEdit,
  onRegenerate,
  onBranch,
  onPlaybook,
  onNextStep,
  supersededCards,
  canOpenFile,
  onOpenFile,
  onOpenStage,
  onSendAction,
  onUiActions,
  activeApprovalIds,
  foldSteps = false,
  hasRunHeader: showRunHeader = true,
}: ChatMessageRowProps) {
  const stage = useOptionalStage();
  const handleSendUiAction = useCallback((actionMessage: string) => {
    if (onSendAction) {
      onSendAction(actionMessage);
      return;
    }
    requestCardAction(actionMessage);
  }, [onSendAction]);

  const handleOpenUiStage = useCallback((blockId: string, title?: string, scope?: string) => {
    const target: Record<string, unknown> = {
      kind: 'interactive',
      uiBlockId: blockId,
      ...(scope ? { uiBlockScope: scope } : {}),
      ...(sessionId ? { sessionId } : {}),
      ...(title ? { title } : {}),
    };
    if (onOpenStage) {
      onOpenStage(target, {
        label: title || 'Interactive View',
        stage: target,
      });
      return;
    }
    const normalized = normalizeStageTarget(target);
    if (normalized) {
      stage?.openStage(normalized, { source: 'user' });
    }
  }, [onOpenStage, sessionId, stage]);

  if (message.role === 'tool') {
    if (!message.tools?.length) return null;
    const shouldSuppressChecklistChip = (tool: ToolUse) =>
      !foldSteps
      && showRunHeader
      && isChecklistToolName(tool.name)
      && tool.status === 'done'
      && !hasRichToolOutput(tool)
      && extractStepsFromTool(tool.name, tool.params) !== null;
    const renderToolItem = (tool: ToolUse, index: number) => {
      // An answered question stays in the chat as what was asked and chosen.
      const answered = tool.status === 'done' ? answeredSummary(tool.name, tool.params, tool.result) : null;
      if (answered) {
        return (
          <div key={tool.id || index} className="w-full max-w-2xl py-1">
            <AnsweredQuestions summary={answered} />
          </div>
        );
      }
      if (shouldSuppressChecklistChip(tool)) return null;
      const { subtitle, badge, badgeTone } = !foldSteps
        ? formatToolSubtitle(tool.name, tool.params, tool.result, tool.status)
        : {};
      return (
        // Folded: an empty step (only its chip) takes no room at all.
        <div key={tool.id || index} className={cn('w-full max-w-2xl space-y-2', foldSteps && 'py-1.5 empty:hidden')}>
          {!foldSteps && (
            <details className="group/tool w-full">
              <summary className="relative inline-flex min-h-11 max-w-full list-none cursor-pointer select-none items-center gap-1.5 rounded-full px-1 py-1 text-[12.5px] text-fg-dim transition-colors hover:text-fg sm:min-h-0 [&::-webkit-details-marker]:hidden">
                {tool.status === 'running' ? (
                  <span className="think-bars shrink-0"><i /><i /><i /></span>
                ) : tool.status === 'error' ? (
                  <span className="shrink-0 text-danger-ink" aria-hidden>✗</span>
                ) : tool.status === 'stopped' ? (
                  <span className="shrink-0 text-fg-dim" aria-hidden>■</span>
                ) : (
                  <span className="shrink-0 text-accent-ink" aria-hidden>✓</span>
                )}
                <span className={cn('shrink-0 capitalize', tool.status === 'running' ? 'text-accent-ink' : 'text-fg-dim')}>
                  {humanizeTool(tool.name)}
                </span>
                {subtitle && (
                  <>
                    <span aria-hidden="true" className="shrink-0 text-fg-dim/60">·</span>
                    <span className="min-w-0 truncate text-fg-dim/80" title={subtitle}>
                      {subtitle}
                    </span>
                  </>
                )}
                {badge && (
                  <span
                    data-badge-tone={badgeTone ?? 'neutral'}
                    className={cn(
                      'shrink-0 rounded-full px-1.5 py-0.5 font-mono text-[10.5px] leading-none',
                      badgeTone === 'ok'
                        ? 'bg-accent/15 text-accent-ink'
                        : badgeTone === 'err'
                          ? 'bg-danger/15 text-danger-ink'
                          : 'bg-panel-2 text-fg-dim',
                    )}
                  >
                    {badge}
                  </span>
                )}
                {tool.status === 'running' && <span className="shrink-0 text-fg-dim">{tr('ui.chatMessageRow.running')}</span>}
                {tool.status === 'done' && <span className="sr-only">{tr('ui.chatMessageRow.completed')}</span>}
                {tool.status === 'error' && <span className="sr-only">{tr('ui.chatMessageRow.failed')}</span>}
                {tool.status === 'stopped' && <span className="sr-only">{tr('ui.chatMessageRow.stopped')}</span>}
                <svg className="ml-0.5 shrink-0 text-fg-dim transition-transform group-open/tool:rotate-90" width="9" height="9" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.5" strokeLinecap="round" strokeLinejoin="round"><path d="M9 6l6 6-6 6" /></svg>
              </summary>
              <div className="mt-1.5 space-y-2 rounded-xl border border-line bg-panel p-2.5 font-mono text-[11px]">
                {tool.params && tool.params !== '{}' && (
                  <div>
                    <div className="mb-1 text-[10px] uppercase tracking-wider text-fg-dim">params</div>
                    <pre className="max-h-40 overflow-auto whitespace-pre-wrap break-words text-fg-dim">{prettyJson(tool.params)}</pre>
                  </div>
                )}
                <div>
                  <div className="mb-1 text-[10px] uppercase tracking-wider text-fg-dim">{tr('ui.chatMessageRow.result')}</div>
                  {tool.status === 'running' ? (
                    <span className="text-fg-dim">{tr('ui.chatMessageRow.running')}</span>
                  ) : (
                    <pre className="max-h-64 overflow-auto whitespace-pre-wrap break-words text-fg-dim">{tool.result || '(no output)'}</pre>
                  )}
                </div>
              </div>
            </details>
          )}
          {tool.status !== 'running' && isRefusal(tool.result) && <RefusedNotice result={tool.result} />}
          {tool.status !== 'running' && signInNeeded(tool.result) && <SignInNeededNotice app={signInNeeded(tool.result)!} />}
          {tool.status === 'done' && <MemoryNotice toolName={tool.name} result={tool.result} />}
          {tool.status !== 'running' && !!tool.notices?.length && <ChangeNoticeGroup notices={tool.notices} onOpenStage={onOpenStage} onUiActions={onUiActions} />}
          {tool.status !== 'running' && !!tool.widgets?.length && <WidgetGroup widgets={tool.widgets} onOpenStage={onOpenStage} activeApprovalIds={activeApprovalIds} />}
          {tool.status !== 'running' && !tool.notices?.length && <ThemeNotice toolName={tool.name} result={tool.result} />}
          {tool.status === 'done' && !supersededCards?.split(',').includes(tool.id || String(index)) && <ArtifactCard toolName={tool.name} result={tool.result} />}
          {tool.status === 'done' && <AppViewCard result={tool.result} />}
          {tool.status === 'done' && tool.card ? (
            <InfoCard key={tool.id || tool.card.id || index} card={tool.card} sessionId={sessionId} streaming={false} />
          ) : tool.status === 'running' && isShowCardToolName(tool.name) ? (
            tool.card
              ? <InfoCard key={tool.id || tool.card.id || index} card={tool.card} sessionId={sessionId} streaming />
              : <InfoCardPending />
          ) : null}
          {tool.status === 'done' && <AppCard toolName={tool.name} result={tool.result} />}
          {tool.status === 'done' && !!tool.files?.length && <FileCards files={tool.files} caption={tool.files[0].caption} />}
          {/* The tab the agent looked at in the person's browser: the newest look at each page in a turn. */}
          {tool.status === 'done' && tool.page && !supersededCards?.split(',').includes(tool.id || String(index)) && <SentPageCard page={tool.page} className="mt-0 max-w-md" />}
          {tool.artifacts?.map((artifact) => (
            <ArtifactPreview
              key={artifact.id}
              artifact={artifact}
              onEditSource={onEditSource}
              selected={selectedEditSourceId === artifact.id}
            />
          ))}
        </div>
      );
    };

    const items = foldSteps
      ? message.tools.map((tool, index) => ({ kind: 'single' as const, tool, index }))
      : groupToolUses(message.tools, {
        hideChecklist: (tool) => shouldSuppressChecklistChip(tool),
        isInteractive: (tool) => hasRichToolOutput(tool),
      });
    if (items.length === 0) return null;

    return (
      <div className={cn('mx-auto w-full max-w-3xl px-4 sm:px-6', !foldSteps && 'py-1.5')} data-fold-steps={foldSteps ? '' : undefined}>
        {!foldSteps && <span className="sr-only">{tr('ui.chatMessageRow.toolSteps')}</span>}
        <div className="flex min-w-0 flex-col items-start gap-1.5">
          {items.map((item) => {
            if (item.kind === 'single') return renderToolItem(item.tool, item.index);
            return (
              <details key={item.id} className="group/phase w-full max-w-2xl" data-tool-group={item.category}>
                <summary className="relative inline-flex min-h-11 max-w-full list-none cursor-pointer select-none items-center gap-1.5 rounded-full px-1 py-1 text-[12.5px] text-fg-dim transition-colors hover:text-fg sm:min-h-0 [&::-webkit-details-marker]:hidden">
                  {item.hasError ? (
                    <span className="shrink-0 text-danger-ink" aria-hidden>✗</span>
                  ) : (
                    <span className="shrink-0 text-accent-ink" aria-hidden>✓</span>
                  )}
                  <span className="shrink-0 text-fg-dim">{item.label}</span>
                  {item.detail && (
                    <>
                      <span aria-hidden="true" className="shrink-0 text-fg-dim/60">·</span>
                      <span className="min-w-0 truncate text-fg-dim/80" title={item.detail}>
                        {item.detail}
                      </span>
                    </>
                  )}
                  <svg className="ml-0.5 shrink-0 text-fg-dim transition-transform group-open/phase:rotate-90" width="9" height="9" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.5" strokeLinecap="round" strokeLinejoin="round"><path d="M9 6l6 6-6 6" /></svg>
                </summary>
                <div className="mt-1 ml-2.5 flex flex-col items-start gap-1 border-l border-line pl-2.5">
                  {item.tools.map(({ tool, index }) => renderToolItem(tool, index))}
                </div>
              </details>
            );
          })}
        </div>
      </div>
    );
  }

  if (message.role === 'system') {
    // A note from the app in the conversation (e.g. a reply picked up after a restart).
    return (
      <div role="note" className="mx-auto w-full max-w-3xl px-4 py-1.5 sm:px-6">
        <div className="flex items-center gap-2 font-mono text-[11px] text-fg-dim">
          <span aria-hidden className="h-px flex-1 bg-line" />
          <span className="text-center">{message.content}</span>
          <span aria-hidden className="h-px flex-1 bg-line" />
        </div>
      </div>
    );
  }

  const isUser = message.role === 'user';
  // What the model wrote for the person, without its reasoning.
  // A reply whose thinking is separated (saved apart or streamed via dedicated
  // `thinking` SSE events) holds only its words: shown as they are, even when
  // they mention a <think> tag.
  const separated = Boolean(message.plain || message.thinkingStream);
  const reply = isUser || separated ? message.content : withoutThinking(message.content);
  const filesMade = !isUser ? message.filesMade ?? [] : [];
  const hasUiBlocks = !isUser && Boolean(message.uiBlocks && Object.keys(message.uiBlocks).length > 0);
  // Saved apart from the words (API replies), or inline in <think> tags
  // (streaming now, coding agent CLIs, older chats).
  const reasoning = isUser ? '' : message.thinking?.trim() || (separated ? '' : thinkingText(message.content));
  // Folded under the turn's "Worked for …" header: hide reasoning until the
  // person opens the run (live turns are never folded).
  const showReasoning = !foldSteps && !!reasoning;
  // A step that only thought before its tool calls still shows its thinking,
  // unless folded under its turn's run header.
  if (message.role === 'assistant' && !reply.trim() && !showReasoning && !(isLast && streaming) && !filesMade.length && !hasUiBlocks) return null;
  // Still inside a <think> block or streaming dedicated thinking deltas: the reasoning is what's streaming now.
  const thinkingNow = isLast && streaming && (
    separated
      ? message.thinkingStream === 'live'
      : (
          hasOpenThinkBlock(message.content)
          || (!reply.trim() && !!message.thinking?.trim() && message.thinkingMs === undefined)
        )
  );

  // A card button press: a small line, not a full message.
  const press = isUser ? parsePress(message.content) : null;
  if (press) {
    return (
      <div className="grid grid-cols-1 gap-2 border-b border-line px-4 py-2.5 sm:grid-cols-[68px_1fr] sm:gap-4 sm:px-6">
        <div className="pt-0.5 font-mono text-[11px] tracking-[0.06em] text-accent-ink">{tr('ui.chatMessageRow.you')}</div>
        <div className="font-mono text-[11.5px] text-fg-dim">
          {tr('ui.chatMessageRow.pressed')}{' '}<span className="text-fg">{press.label}</span>
          {press.card && <>{' '}{tr('ui.chatMessageRow.on')}{' '}<span className="text-fg">{press.card}</span></>}
          {message.steered && tr('ui.chatMessageRow.readWhileTheAgentWas')}
        </div>
      </div>
    );
  }
  const blockedUrl = isUser ? null : blockedEndpoint(reply);
  // Written by someone this chat is shared with (sessions/sharing.py).
  const guest = isUser ? splitAuthor(message.content) : null;
  const guestAuthor = guest?.author ?? null;
  const isStreamingRow = Boolean(isLast && streaming);
  // A reply ending "Next step: …" gets a one-tap yes (the latest reply only).
  const step = !isUser && onNextStep && !isStreamingRow ? nextStep(reply) : null;
  const streamContent = step && !isStreamingRow ? step.rest : reply;
  // A thought-only assistant step (before tool calls, or still thinking) has no
  // reply of its own, so it shouldn't show a message timestamp underneath.
  const thoughtOnly = !isUser && !reply.trim() && !filesMade.length;
  return (
    <div className={cn('group/msg mx-auto flex w-full max-w-3xl flex-col px-4 py-2.5 sm:px-6', isUser && 'items-end')}>
      {isUser && guestAuthor ? (
        <div className="mb-1 truncate text-[12px] font-semibold text-fg-dim" title={tr('ui.chatMessageRow.guestWrote', { name: guestAuthor })}>{guestAuthor}</div>
      ) : isUser ? (
        <span className="sr-only">{tr('ui.chatMessageRow.youSaid')}</span>
      ) : message.speaker ? (
        <div className="mb-1 truncate text-[12px] font-semibold text-fg-dim" title={message.speaker}>{message.speaker}</div>
      ) : (
        <span className="sr-only">{tr('ui.chatMessageRow.agent')}</span>
      )}
      <div
        className={cn('min-w-0', isUser ? 'max-w-[85%] rounded-2xl bg-panel-2 px-4 py-2.5' : 'w-full')}
        aria-live={!isUser && isLast && streaming ? 'off' : undefined}
      >
        {blockedUrl && <BlockedEndpointNotice url={blockedUrl} />}
        {isUser ? (
          <>
            <UserText content={(guestAuthor ? guest?.text : message.content) ?? ''} />
            {message.steered && (
              <div className="mt-1 font-mono text-[10.5px] text-fg-dim">{tr('ui.chatMessageRow.sentWhileTheAgentWas')}</div>
            )}
          </>
        ) : (
          <>
            {(isStreamingRow ? (reasoning || thinkingNow) : showReasoning) && (
              <ThinkingBlock
                text={reasoning}
                live={isStreamingRow && thinkingNow && thinkingLive(message)}
                ms={message.thinkingMs}
                clockKey={isStreamingRow ? `${message.id}:${message.thinkingBlocks ?? thinkBlocks(message.content)}` : undefined}
                className={thoughtOnly && (!isStreamingRow || thinkingNow) ? 'mb-0' : undefined}
              />
            )}
            {(isStreamingRow ? (reply || !thinkingNow || hasUiBlocks) : (Boolean(reply.trim()) || hasUiBlocks)) && (
              <div className="md break-words" data-reply-source="">
                <Suspense
                  fallback={(
                    <div className="whitespace-pre-wrap break-words leading-relaxed">
                      {streamContent}
                      {isStreamingRow && <span className="caret" />}
                    </div>
                  )}
                >
                  <StreamingMessage
                    stableId={message.id}
                    content={streamContent}
                    streaming={isStreamingRow}
                    sessionId={sessionId}
                    uiBlocks={message.uiBlocks}
                    canOpenFile={canOpenFile}
                    onOpenFile={onOpenFile}
                    onSendAction={handleSendUiAction}
                    onOpenStage={handleOpenUiStage}
                  />
                </Suspense>
              </div>
            )}
          </>
        )}
        {step && onNextStep && (
          <button
            type="button"
            onClick={() => onNextStep(step.step)}
            className="mt-2 inline-flex max-w-full items-center gap-1.5 rounded-full border border-accent/50 bg-accent/10 px-3 py-1.5 text-left text-[12.5px] text-fg hover:bg-accent/20"
            title={tr('ui.chatMessageRow.tellTheAgentToGo')}
          >
            <span className="font-mono text-[10.5px] tracking-[0.06em] text-accent-ink">{tr('ui.chatMessageRow.nextStep')}</span>
            <span className="min-w-0 truncate">{step.step}</span>
            <kbd
              aria-hidden="true"
              className="ml-1 hidden flex-none items-center rounded border border-accent/40 bg-panel/60 px-1.5 py-0.5 font-mono text-[10px] leading-none text-fg-dim sm:inline-flex"
            >
              {tr('ui.chatMessageRow.spaceKey')}
            </kbd>
          </button>
        )}
        {filesMade.length > 0 && !(isLast && streaming) && (
          <div className="mt-3 space-y-2.5">
            <FileCards files={filesMade.filter((f) => f.shown && !f.shared)} />
            <FilesShelf files={filesMade.filter((f) => !f.shown)} />
          </div>
        )}
        {isUser && message.artifacts?.map((artifact) => (
          <div key={artifact.id} className="mt-3">
            <ArtifactPreview
              artifact={artifact}
              onEditSource={onEditSource}
              selected={selectedEditSourceId === artifact.id}
            />
          </div>
        ))}
      </div>
      {!thoughtOnly && (message.timestamp || message.durationMs !== undefined || (reply.trim() && !(isLast && streaming))) && (
        <div className="mt-1 flex flex-wrap items-center gap-3 opacity-100 transition-opacity md:opacity-0 md:group-hover/msg:opacity-100 md:group-focus-within/msg:opacity-100">
          {(message.timestamp || (!isUser && message.durationMs !== undefined)) && (
            <span className="font-mono text-[10.5px] text-fg-dim">
              {message.timestamp && (
                <time dateTime={message.timestamp} title={fmtFullTime(message.timestamp)}>{fmtTime(message.timestamp)}</time>
              )}
              {message.timestamp && !isUser && message.durationMs !== undefined && ' · '}
              {!isUser && message.durationMs !== undefined && (
                <span title={tr('ui.chatMessageRow.answeredIn', { time: fmtTook(message.durationMs) })}>
                  {tr('ui.chatMessageRow.took', { time: fmtTook(message.durationMs) })}
                </span>
              )}
            </span>
          )}
          {reply.trim() && !(isLast && streaming) && (
          <span className="-ml-1 inline-flex flex-wrap items-center gap-0.5">
            <CopyButton text={reply} />
            {!isUser && <ListenButton id={message.id} text={message.content} plain={message.plain} />}
            {isUser && onEdit && (
              <button type="button" className={actionClass} aria-label={tr('ui.chatMessageRow.edit')} title={tr('ui.chatMessageRow.edit')} onClick={() => onEdit(message)}>
                <Pencil {...iconProps} />
              </button>
            )}
            {!isUser && onRegenerate && (
              <button type="button" className={actionClass} aria-label={tr('ui.chatMessageRow.regenerate')} title={tr('ui.chatMessageRow.regenerate')} onClick={onRegenerate}>
                <RefreshCw {...iconProps} />
              </button>
            )}
            {!isUser && onBranch && (
              <button type="button" className={actionClass} aria-label={tr('ui.chatMessageRow.branch')} title={`${tr('ui.chatMessageRow.branch')}: ${tr('ui.chatMessageRow.startANewChatFrom')}`} onClick={() => onBranch(message)}>
                <GitBranch {...iconProps} />
              </button>
            )}
            {!isUser && onPlaybook && (
              <button type="button" className={actionClass} aria-label={tr('ui.chatMessageRow.saveAsPlaybook')} title={`${tr('ui.chatMessageRow.saveAsPlaybook')}: ${tr('ui.chatMessageRow.saveTheStepsThatWorked')}`} onClick={onPlaybook}>
                <BookmarkPlus {...iconProps} />
              </button>
            )}
          </span>
          )}
        </div>
      )}
    </div>
  );
});
