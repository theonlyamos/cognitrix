import { useEffect, useRef, useState, type FormEvent, type ReactNode } from 'react';
import { Link, useNavigate, useParams } from 'react-router-dom';
import {
  EyeOff, Eye, FolderGit2, GitBranch, Gavel, GitMerge, GitCompare, RotateCcw, Square, Trash2, Trophy, Send, X,
} from 'lucide-react';
import { useResource } from '@/hooks/useResource';
import { errorMessage } from '@/lib/api';
import {
  arenaApi, contenderTotals, cost, duration, judgeScore, pickFromKey, roundFinished, roundWinner,
  type ArenaContender, type ArenaMatch as Match, type ArenaReply, type ArenaRound,
} from '@/lib/arena';
import { Button } from '@/lib/components/ui/button';
import { Textarea } from '@/lib/components/ui/textarea';
import { PageHeader, LoadingState, ErrorState, Spinner } from '@/components/list-ui';
import MarkdownMessage from '@/components/MarkdownMessage';
import type { MatchPrefill } from '@/components/arena/NewMatchForm';
import { cn } from '@/lib/utils';
import { tr } from '@/lib/i18n';
import { DockToStageButton } from '@/components/stage/DockToStageButton';

/** Blind and not voted yet: the judge's pick waits, so it can't sway the vote. */
function sealed(match: Match, round: ArenaRound | undefined): boolean {
  return Boolean(round?.judge?.sealed) || (match.blind && !match.revealed && !round?.vote);
}

function busyNow(match: Match | null): boolean {
  if (!match) return false;
  if (match.status === 'running' || match.status === 'starting') return true;
  return match.rounds.some((r) => r.judge?.status === 'running');
}

export interface ArenaMatchProps {
  embedded?: boolean;
  matchId?: string;
}

/** One match: every round's answers side by side, the vote, the judge, and
 *  for code the results table with merge. */
export default function ArenaMatch({
  embedded = false,
  matchId: matchIdProp,
}: ArenaMatchProps = {}) {
  const { matchId: routeMatchId = '' } = useParams();
  const matchId = matchIdProp ?? routeMatchId;
  const navigate = useNavigate();
  const path = `/arena/matches/${matchId}`;
  const { data, loading, error, refetch, loadedPath } = useResource<Match>(path);
  const [match, setMatch] = useState<Match | null>(null);
  const [shown, setShown] = useState('A');
  const [actionError, setActionError] = useState('');
  const [busy, setBusy] = useState('');
  // The match this page shows now; answers for an earlier one are dropped.
  const current = useRef(matchId);

  // A new match id: forget everything about the old one.
  useEffect(() => {
    current.current = matchId;
    setMatch(null);
    setShown('A');
    setActionError('');
    setBusy('');
  }, [matchId]);

  useEffect(() => {
    if (data && loadedPath === path && data.id === matchId) setMatch(data);
  }, [data, loadedPath, path, matchId]);

  // Poll while answers or the judge are being written: the next poll starts
  // only after the last one answered, so a slow server never drops snapshots.
  const live = busyNow(match);
  useEffect(() => {
    if (!live) return;
    let stopped = false;
    let timer = 0;
    const tick = async () => {
      await refetch({ silent: true });
      if (!stopped) timer = window.setTimeout(tick, 1500);
    };
    timer = window.setTimeout(tick, 1500);
    return () => { stopped = true; window.clearTimeout(timer); };
  }, [live, refetch]);

  const act = async (name: string, work: () => Promise<Match>, fallback: string): Promise<boolean> => {
    const id = current.current;
    setBusy(name);
    setActionError('');
    try {
      const next = await work();
      if (current.current === id && next.id === id) setMatch(next);
      return true;
    } catch (err) {
      if (current.current === id) setActionError(errorMessage(err, fallback));
      return false;
    } finally {
      if (current.current === id) setBusy('');
    }
  };

  const shownMatch = match && match.id === matchId ? match : null;
  if (loading && !shownMatch) return <LoadingState label={tr('ui.arenaMatch.loadingMatch')} />;
  if (error && !shownMatch) return <ErrorState message={error} onRetry={() => refetch()} />;
  if (!shownMatch) return null;
  const m = shownMatch;

  const last = m.rounds[m.rounds.length - 1];
  const running = m.status === 'running' || m.status === 'starting';

  const remove = async () => {
    if (!window.confirm(tr('ui.arenaMatch.deleteThisMatchItsVotes'))) return;
    try {
      await arenaApi.remove(m.id);
      navigate('/arena');
    } catch (err) {
      setActionError(errorMessage(err, tr('ui.arenaMatch.couldNotDeleteTheMatch')));
    }
  };

  const rematch = async () => {
    const picks = m.contenders.map((c) => pickFromKey(c.key));
    if (m.contenders.some((c) => c.hidden) || !picks.every(Boolean)) {
      // Names still hidden: the server knows the lineup, so it starts the
      // rematch itself and the names stay hidden.
      setBusy('rematch');
      setActionError('');
      try {
        const next = await arenaApi.rematch(m.id);
        navigate(`/arena/matches/${next.id}`);
      } catch (err) {
        setActionError(errorMessage(err, tr('ui.arenaMatch.couldNotStartTheRematch')));
        setBusy('');
      }
      return;
    }
    const prefill: MatchPrefill = {
      prompt: m.rounds[0]?.prompt ?? '',
      kind: m.kind,
      folder: m.folder,
      test_command: m.test_command,
      category: m.category === 'general' ? '' : m.category,
      blind: m.blind,
      judge: m.judge === 'ai',
      contenders: picks as NonNullable<(typeof picks)[number]>[],
    };
    try { sessionStorage.setItem('arena.prefill', JSON.stringify(prefill)); } catch { /* ignore */ }
    navigate('/arena?tab=matches&new=1');
  };

  const headerActions = (
    <>
      {m.status === 'running' && (
        <Button size="sm" variant="outline" disabled={busy === 'stop'} onClick={() => act('stop', () => arenaApi.stop(m.id), tr('ui.arenaMatch.couldNotStopTheRound'))}>
          <Square size={13} aria-hidden />{tr('ui.arenaMatch.stop')}
        </Button>
      )}
      <Button size="sm" variant="ghost" disabled={busy === 'rematch'} onClick={() => void rematch()} aria-label={tr('ui.arenaMatch.rematch')}>
        <RotateCcw size={14} aria-hidden /><span className="hidden sm:inline">{tr('ui.arenaMatch.rematch')}</span>
      </Button>
      <Button size="sm" variant="ghost" onClick={remove} aria-label={tr('ui.arenaMatch.deleteMatch')}>
        <Trash2 size={14} aria-hidden />
      </Button>
      {!embedded && <DockToStageButton kind="arena" id={m.id} />}
    </>
  );

  return (
    <div className="flex h-full min-h-0 flex-col">
      {embedded ? (
        <header className="flex min-h-12 flex-none items-center justify-between gap-2 border-b border-line px-4 py-2">
          <h1 className="min-w-0 flex-1 truncate text-[15px] font-semibold tracking-tight">{m.title}</h1>
          <div className="flex flex-none items-center gap-1">{headerActions}</div>
        </header>
      ) : (
        <PageHeader title={m.title} trail={[{ label: tr('ui.arenaMatch.arena'), to: '/arena' }]}>
          {headerActions}
        </PageHeader>
      )}

      <div className="min-h-0 flex-1 overflow-y-auto">
        <div className={cn('mx-auto w-full max-w-7xl space-y-5', embedded ? 'px-4 py-3' : 'px-4 py-5 md:px-6')}>
          <Chips match={m} />

          {/* Phone (and embedded stage pane): one contender at a time. */}
          <div role="tablist" aria-label={tr('ui.arenaMatch.contenders')} className={cn('flex gap-1 rounded-lg bg-panel-2 p-1', !embedded && 'md:hidden')}>
            {m.contenders.map((c) => (
              <button
                key={c.label}
                type="button"
                role="tab"
                aria-selected={shown === c.label}
                onClick={() => setShown(c.label)}
                className={cn('min-h-10 flex-1 truncate rounded-md px-2 text-[13px]', embedded && 'md:min-h-8', shown === c.label ? 'bg-bg font-medium shadow-sm' : 'text-fg-dim')}
              >
                {c.hidden ? c.label : c.name}
              </button>
            ))}
          </div>

          {m.rounds.map((round) => {
            const done = roundFinished(round) && !(round === last && running);
            return (
              <div key={round.index} className="space-y-3">
                <RoundView match={m} round={round} shown={shown} embedded={embedded} onAnswered={() => void refetch({ silent: true })} />
                {done && (
                  <VoteBar
                    match={m}
                    round={round}
                    busy={busy === `vote:${round.index}`}
                    onVote={(choice) => act(`vote:${round.index}`, () => arenaApi.vote(m.id, round.index, choice), tr('ui.arenaMatch.couldNotSaveYourVote'))}
                  />
                )}
                <JudgeCard
                  match={m}
                  round={round}
                  finished={done}
                  busy={busy === `judge:${round.index}`}
                  onAsk={() => act(`judge:${round.index}`, () => arenaApi.judge(m.id, round.index), tr('ui.arenaMatch.couldNotAskTheJudge'))}
                />
              </div>
            );
          })}

          {m.kind === 'code' && last && (
            <CodeResults
              match={m}
              finished={roundFinished(last) && !running}
              busy={busy}
              onMerge={(c) => {
                if (!window.confirm(tr('ui.arenaMatch.mergeNameIntoBranch', { name: c.name, branch: m.target_branch || '' }))) return;
                void act('merge', () => arenaApi.merge(m.id, c.label, c.commit ?? ''), tr('ui.arenaMatch.couldNotMerge'));
              }}
              onDiscard={() => {
                if (!window.confirm(tr('ui.arenaMatch.removeEveryContenderSCopy'))) return;
                void act('discard', () => arenaApi.discard(m.id), tr('ui.arenaMatch.couldNotRemoveTheCopies'));
              }}
            />
          )}

          {actionError && <p role="alert" className="text-[13px] text-danger-ink">{actionError}</p>}
        </div>
      </div>

      {m.status !== 'stopped' && (
        <FollowUp
          key={m.id}
          match={m}
          disabled={running}
          onSend={(text) => act('follow', () => arenaApi.followUp(m.id, text), tr('ui.arenaMatch.couldNotSendTheFollow'))}
          busy={busy === 'follow'}
        />
      )}
    </div>
  );
}

function Chip({ children, icon }: { children: ReactNode; icon?: ReactNode }) {
  return (
    <span className="inline-flex min-h-7 items-center gap-1.5 rounded-full border border-line bg-panel px-2.5 text-[12.5px] text-fg-dim">
      {icon}{children}
    </span>
  );
}

function Chips({ match }: { match: Match }) {
  const folderName = match.folder.split(/[\\/]/).filter(Boolean).pop() ?? match.folder;
  return (
    <div className="flex flex-wrap gap-1.5">
      {match.kind === 'code' && match.folder && <Chip icon={<FolderGit2 size={13} aria-hidden />}><span title={match.folder}>{folderName}</span></Chip>}
      {match.kind === 'code' && <Chip icon={<GitBranch size={13} aria-hidden />}>{tr('ui.arenaMatch.eachInItsOwnGit')}</Chip>}
      {match.judge === 'ai' && (
        <Chip icon={<Gavel size={13} aria-hidden />}>{match.kind === 'code' ? tr('ui.arenaMatch.judgeTestsThenReviewerAgent') : tr('ui.arenaMatch.aiJudge')}</Chip>
      )}
      {match.blind && (
        <Chip icon={match.revealed ? <Eye size={13} aria-hidden /> : <EyeOff size={13} aria-hidden />}>
          {match.revealed ? tr('ui.arenaMatch.namesShown') : tr('ui.arenaMatch.blind')}
        </Chip>
      )}
      {match.kind === 'code' && match.target_branch && (
        <Chip icon={<GitMerge size={13} aria-hidden />}>{tr('ui.arenaMatch.mergesIntoBranch', { branch: match.target_branch })}</Chip>
      )}
      {match.test_command && (
        <Chip><span title={tr('ui.arenaMatch.testCommandRunsHere')}><code className="font-mono text-[12px]">{match.test_command}</code></span></Chip>
      )}
    </div>
  );
}

function statusLabel(reply: ArenaReply | undefined): string {
  switch (reply?.status) {
    case 'running': return tr('ui.arena.common.writingDots');
    case 'testing': return tr('ui.arenaMatch.runningTests');
    case 'stopped': return tr('ui.arena.common.stopped');
    case 'failed': return tr('ui.arena.common.failed');
    case 'done': return tr('ui.arena.common.done');
    default: return '';
  }
}

function RoundView({ match, round, shown, embedded = false, onAnswered }: {
  match: Match; round: ArenaRound; shown: string; embedded?: boolean; onAnswered: () => void;
}) {
  const winner = sealed(match, round) ? '' : roundWinner(round);
  const cols = match.contenders.length;
  return (
    <section aria-label={tr('ui.arenaMatch.roundValue', { value: round.index + 1 })} className="space-y-3">
      <div className="flex justify-end">
        <div className="max-w-[85%] whitespace-pre-wrap rounded-2xl rounded-br-md bg-panel-2 px-4 py-2.5 text-[14px]">{round.prompt}</div>
      </div>
      <div className={cn('grid gap-3', !embedded && cols === 2 && 'md:grid-cols-2', !embedded && cols === 3 && 'md:grid-cols-3', !embedded && cols === 4 && 'md:grid-cols-2 xl:grid-cols-4')}>
        {match.contenders.map((c) => (
          <Column
            key={c.label}
            match={match}
            contender={c}
            reply={round.replies[c.label]}
            won={winner === c.label}
            onAnswered={onAnswered}
            className={shown === c.label ? '' : embedded ? 'hidden' : 'hidden md:flex'}
          />
        ))}
      </div>
    </section>
  );
}

function Column({ match, contender, reply, won, className, onAnswered }: {
  match: Match; contender: ArenaContender; reply: ArenaReply | undefined; won: boolean; className?: string;
  onAnswered: () => void;
}) {
  const running = reply?.status === 'running';
  const text = running ? reply?.live ?? '' : reply?.reply ?? '';
  return (
    <article
      aria-label={contender.name}
      className={cn(
        'flex min-w-0 flex-col rounded-[10px] border bg-panel',
        won ? 'border-accent' : 'border-line',
        className,
      )}
    >
      <header className="flex items-center gap-2 border-b border-line px-3.5 py-2.5">
        <span className="flex h-6 w-6 flex-none items-center justify-center rounded-full bg-panel-2 font-mono text-[11.5px] font-semibold">
          {contender.label}
        </span>
        <span className="min-w-0 flex-1">
          <span className="block truncate text-[13.5px] font-medium">{contender.name}</span>
          {contender.detail && <span className="block truncate text-[11.5px] text-fg-dim">{contender.detail}</span>}
        </span>
        {won && (
          <span className="inline-flex flex-none items-center gap-1 rounded-full bg-accent px-2 py-0.5 text-[11px] font-semibold text-accent-foreground">
            <Trophy size={11} aria-hidden />{tr('ui.arenaMatch.winner')}
          </span>
        )}
        <span className={cn('flex flex-none items-center gap-1.5 text-[11.5px]', running || reply?.status === 'testing' ? 'text-accent-ink' : 'text-fg-dim')}>
          {(running || reply?.status === 'testing') && <Spinner className="h-3 w-3" />}
          {statusLabel(reply)}
        </span>
      </header>
      <div className="min-h-[120px] flex-1 overflow-x-auto px-3.5 py-3 text-[14px] leading-relaxed">
        {text ? <div className="md break-words"><MarkdownMessage content={text} /></div> : running ? (
          <p className="text-[13px] text-fg-dim">{reply?.tool_calls ? tr('ui.arenaMatch.workingToolCallsToolCalls', { tool_calls: reply.tool_calls }) : tr('ui.arenaMatch.thinking')}</p>
        ) : null}
        {reply?.approval && <ApprovalBox approval={reply.approval} onAnswered={onAnswered} />}
        {reply?.error && <p className="mt-2 text-[13px] text-danger-ink">{reply.error}</p>}
      </div>
      <footer className="flex flex-wrap items-center gap-x-3 gap-y-1 border-t border-line px-3.5 py-2 font-mono text-[11.5px] text-fg-dim">
        {reply?.seconds ? <span>{duration(reply.seconds)}</span> : null}
        {reply?.tokens ? <span>{tr('ui.arenaMatch.tokensTokens', { tokens: reply.tokens.toLocaleString() })}</span> : null}
        {cost(reply?.cost) && <span>{cost(reply?.cost)}</span>}
        {reply?.tool_calls ? <span>{tr('ui.arenaMatch.toolCallsToolCalls', { tool_calls: reply.tool_calls })}</span> : null}
        {reply?.stats && <span>{tr('ui.arenaMatch.filesFilesAddedRemoved', { files: reply.stats.files, added: reply.stats.added, removed: reply.stats.removed })}</span>}
        {reply?.tests && <TestsText tests={reply.tests} />}
        {!contender.hidden && contender.chat_id && match.kind !== 'code' && (
          <Link to={`/chat/${contender.chat_id}`} className="ml-auto font-sans text-accent-ink hover:underline">{tr('ui.arenaMatch.openChat')}</Link>
        )}
      </footer>
    </article>
  );
}

/** A contender's turn waits on the person: its chat is hidden, so the card is here. */
function ApprovalBox({ approval, onAnswered }: { approval: NonNullable<ArenaReply['approval']>; onAnswered: () => void }) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const answer = async (approved: boolean) => {
    setBusy(true);
    setError('');
    try {
      await arenaApi.answerApproval(approval.id, approved);
      onAnswered();
    } catch (err) {
      setError(errorMessage(err, tr('ui.arenaMatch.couldNotAnswerTheApproval')));
      setBusy(false);
    }
  };
  return (
    <div className="mt-3 space-y-2 rounded-lg border border-accent/40 bg-accent/5 p-3" role="group" aria-label={tr('ui.arenaMatch.waitsForYourOk')}>
      <p className="text-[13px] font-medium">{tr('ui.arenaMatch.wantsToRunTool', { tool: approval.tool })}</p>
      {approval.preview && <pre className="max-h-32 overflow-auto whitespace-pre-wrap rounded bg-panel-2 px-2 py-1.5 font-mono text-[11.5px]">{approval.preview}</pre>}
      <div className="flex gap-2">
        <Button size="sm" disabled={busy} onClick={() => void answer(true)}>{tr('ui.arenaMatch.allow')}</Button>
        <Button size="sm" variant="ghost" disabled={busy} onClick={() => void answer(false)}>{tr('ui.arenaMatch.deny')}</Button>
      </div>
      {error && <p role="alert" className="text-[12.5px] text-danger-ink">{error}</p>}
    </div>
  );
}

function TestsText({ tests }: { tests: NonNullable<ArenaReply['tests']> }) {
  if (tests.skipped) return <span title={tests.skipped}>{tr('ui.arenaMatch.testsNotRun')}</span>;
  if (tests.failed) return <span className="text-danger-ink">{tr('ui.arenaMatch.passedPassedFailedFailed', { passed: tests.passed ?? 0, failed: tests.failed })}</span>;
  if (tests.ok) return <span className="text-accent-ink">{tests.passed ? tr('ui.arenaMatch.passedPassed', { passed: tests.passed }) : tr('ui.arenaMatch.testsPass')}</span>;
  return <span className="text-danger-ink">{tr('ui.arenaMatch.testsFailed')}</span>;
}

function choiceText(choice: string, match: Match): string {
  if (choice === 'tie') return tr('ui.arena.common.tie');
  if (choice === 'bad') return tr('ui.arenaMatch.bothBad');
  const name = match.contenders.find((c) => c.label === choice)?.name ?? choice;
  return tr('ui.arenaMatch.nameIsBetter', { name });
}

/** A better / Tie / Both bad / B better, or one button per contender for 3–4. */
function VoteBar({ match, round, busy, onVote }: {
  match: Match; round: ArenaRound; busy: boolean; onVote: (choice: string) => void;
}) {
  const [changing, setChanging] = useState(false);
  if (round.vote && !changing) {
    return (
      <div className="flex flex-wrap items-center gap-3 rounded-[10px] border border-line bg-panel px-4 py-3 text-[14px]">
        <span>{tr('ui.arenaMatch.youVoted')}{' '}<strong>{choiceText(round.vote, match)}</strong></span>
        <button type="button" onClick={() => setChanging(true)} className="text-[13px] text-accent-ink hover:underline">{tr('ui.arenaMatch.change')}</button>
      </div>
    );
  }
  const two = match.contenders.length === 2;
  const button = (choice: string, label: string, strong = false) => (
    <Button
      key={choice}
      variant={strong ? 'outline' : 'subtle'}
      size="sm"
      disabled={busy}
      onClick={() => { setChanging(false); onVote(choice); }}
      className="min-w-0 flex-1"
    >
      {label}
    </Button>
  );
  const [a, b] = match.contenders;
  return (
    <div className="space-y-2 rounded-[10px] border border-line bg-panel p-3">
      <p className="px-1 text-[13px] text-fg-dim">
        {match.blind && !match.revealed ? tr('ui.arenaMatch.whichAnswerIsBetterNames') : tr('ui.arenaMatch.whichAnswerIsBetter')}
      </p>
      <div className="grid grid-cols-2 gap-2 sm:flex">
        {two ? (
          <>
            {button(a.label, tr('ui.arenaMatch.nameIsBetter', { name: a.hidden ? a.label : a.name }), true)}
            {button('tie', tr('ui.arena.common.tie'))}
            {button('bad', tr('ui.arenaMatch.bothBad'))}
            {button(b.label, tr('ui.arenaMatch.nameIsBetter', { name: b.hidden ? b.label : b.name }), true)}
          </>
        ) : (
          <>
            {match.contenders.map((c) => button(c.label, tr('ui.arenaMatch.nameWins', { name: c.hidden ? c.label : c.name }), true))}
            {button('tie', tr('ui.arena.common.tie'))}
            {button('bad', tr('ui.arenaMatch.allBad'))}
          </>
        )}
      </div>
      {round.vote && (
        <button type="button" onClick={() => { setChanging(false); onVote(''); }} className="px-1 text-[12.5px] text-fg-dim hover:text-fg hover:underline">
          {tr('ui.arenaMatch.takeMyVoteBack')}
        </button>
      )}
    </div>
  );
}

function JudgeCard({ match, round, finished, busy, onAsk }: {
  match: Match; round: ArenaRound; finished: boolean; busy: boolean; onAsk: () => void;
}) {
  const judge = round.judge;
  if (!judge?.status) {
    if (!finished) return null;
    return (
      <div>
        <Button size="sm" variant="outline" onClick={onAsk} disabled={busy}>
          <Gavel size={14} aria-hidden />{match.kind === 'code' ? tr('ui.arenaMatch.askTheReviewer') : tr('ui.arenaMatch.askTheAiJudge')}
        </Button>
      </div>
    );
  }
  if (judge.status === 'running') {
    return (
      <div className="flex items-center gap-2 rounded-[10px] border border-line bg-panel px-4 py-3 text-[13.5px] text-fg-dim">
        <Spinner className="h-3.5 w-3.5 text-accent" />{tr('ui.arenaMatch.theJudgeIsReadingThe')}
      </div>
    );
  }
  if (judge.status === 'failed') {
    return (
      <div className="flex flex-wrap items-center gap-3 rounded-[10px] border border-line bg-panel px-4 py-3 text-[13.5px]">
        <span className="text-danger-ink">{judge.verdict}</span>
        <Button size="sm" variant="ghost" onClick={onAsk} disabled={busy}>{tr('ui.arenaMatch.tryAgain')}</Button>
      </div>
    );
  }
  if (sealed(match, round)) {
    return (
      <div className="flex items-center gap-2 rounded-[10px] border border-line bg-panel px-4 py-3 text-[13.5px] text-fg-dim">
        <Gavel size={15} aria-hidden />{tr('ui.arenaMatch.theJudgeHasMadeIts')}
      </div>
    );
  }
  const winnerName = judge.winner === 'tie' ? tr('ui.arena.common.tie') : (match.contenders.find((c) => c.label === judge.winner)?.name ?? judge.winner);
  const scores = Object.entries(judge.scores ?? {});
  return (
    <section aria-label={tr('ui.arenaMatch.judgeSVerdict')} className="rounded-[10px] border border-line bg-panel p-4">
      <div className="flex flex-wrap items-center gap-2">
        <Gavel size={15} className="text-accent-ink" aria-hidden />
        <h3 className="text-[14px] font-semibold">{match.kind === 'code' ? tr('ui.arenaMatch.reviewerSVerdict') : tr('ui.arenaMatch.judgeSVerdict_c1eb')}</h3>
        {judge.winner && <span className="text-[13.5px] text-fg-dim">{tr('ui.arenaMatch.picks')}{' '}<strong className="text-fg">{winnerName}</strong></span>}
        {scores.length > 0 && (
          <span className="ml-auto flex gap-2 font-mono text-[12px] text-fg-dim">
            {scores.map(([label, score]) => <span key={label}>{label} {score}/10</span>)}
          </span>
        )}
      </div>
      {judge.verdict && <div className="md mt-2 break-words text-[13.5px] leading-relaxed text-fg/90"><MarkdownMessage content={judge.verdict} /></div>}
      {judge.by && !(match.blind && !match.revealed) && <p className="mt-2 font-mono text-[11px] text-fg-dim">{judge.by}</p>}
    </section>
  );
}

function CodeResults({ match, finished, busy, onMerge, onDiscard }: {
  match: Match; finished: boolean; busy: string; onMerge: (contender: ArenaContender) => void; onDiscard: () => void;
}) {
  const [picking, setPicking] = useState(false);
  const [comparing, setComparing] = useState(false);
  const last = match.rounds[match.rounds.length - 1];
  const winner = sealed(match, last) ? '' : roundWinner(last);
  const winnerContender = match.contenders.find((c) => c.label === winner);
  const merged = match.contenders.find((c) => c.merged);
  const copiesLeft = match.contenders.some((c) => c.copy && !c.copy.removed);
  const removeFailed = match.contenders.some((c) => c.copy?.remove_error);

  return (
    <section aria-label={tr('ui.arenaMatch.results')} className="space-y-3">
      <div className="overflow-x-auto rounded-[10px] border border-line bg-panel">
        <table className="w-full min-w-[640px] text-left text-[13px]">
          <thead className="border-b border-line text-[11.5px] uppercase tracking-wide text-fg-dim">
            <tr>
              <th className="px-4 py-2 font-medium">{tr('ui.arenaMatch.contender')}</th>
              <th className="px-3 py-2 font-medium">{tr('ui.arenaMatch.tests')}</th>
              <th className="px-3 py-2 text-right font-medium">{tr('ui.arenaMatch.files')}</th>
              <th className="px-3 py-2 text-right font-medium">{tr('ui.arenaMatch.lines')}</th>
              <th className="px-3 py-2 text-right font-medium">{tr('ui.arenaMatch.time')}</th>
              <th className="px-3 py-2 text-right font-medium">{tr('ui.arenaMatch.cost')}</th>
              <th className="px-3 py-2 text-right font-medium">{tr('ui.arenaMatch.judgeScore')}</th>
              <th className="px-4 py-2" />
            </tr>
          </thead>
          <tbody className="divide-y divide-line">
            {match.contenders.map((c) => {
              const totals = contenderTotals(match, c.label);
              const score = judgeScore(match, c.label);
              return (
                <tr key={c.label} className={cn(c.label === winner && 'bg-accent/5')}>
                  <td className="px-4 py-2.5">
                    <span className="font-medium">{c.name}</span>
                    {c.detail && <span className="block text-[11.5px] text-fg-dim">{c.detail}</span>}
                  </td>
                  <td className="px-3 py-2.5 font-mono text-[12px]">{c.tests ? <TestsText tests={c.tests} /> : '—'}</td>
                  <td className="px-3 py-2.5 text-right font-mono">{c.stats?.files ?? '—'}</td>
                  <td className="px-3 py-2.5 text-right font-mono">
                    {c.stats ? <><span className="text-accent-ink">+{c.stats.added}</span> <span className="text-danger-ink">−{c.stats.removed}</span></> : '—'}
                  </td>
                  <td className="px-3 py-2.5 text-right font-mono">{totals.seconds ? duration(totals.seconds) : '—'}</td>
                  <td className="px-3 py-2.5 text-right font-mono">{cost(c.cost) || '—'}</td>
                  <td className="px-3 py-2.5 text-right font-mono">{score === null ? '—' : score}</td>
                  <td className="px-4 py-2.5 text-right">
                    {c.merged ? (
                      <span className="rounded-full bg-accent px-2 py-0.5 text-[11px] font-semibold text-accent-foreground">{tr('ui.arenaMatch.merged')}</span>
                    ) : c.label === winner ? (
                      <span className="inline-flex items-center gap-1 rounded-full bg-accent px-2 py-0.5 text-[11px] font-semibold text-accent-foreground">
                        <Trophy size={11} aria-hidden />{tr('ui.arenaMatch.winner')}
                      </span>
                    ) : picking && copiesLeft && finished ? (
                      <Button size="sm" variant="outline" disabled={busy === 'merge'} onClick={() => onMerge(c)}>{tr('ui.arenaMatch.mergeThis')}</Button>
                    ) : null}
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>

      {merged && <p className="text-[13.5px]">{tr('ui.arenaMatch.mergedNameSBranchInto', { name: merged.name })}</p>}
      {removeFailed && <p className="text-[13px] text-danger-ink">{tr('ui.arenaMatch.someCopiesCouldNotBeRemoved')}</p>}
      {!merged && !copiesLeft && match.status === 'stopped' && <p className="text-[13.5px] text-fg-dim">{tr('ui.arenaMatch.theCopiesWereRemovedWithout')}</p>}

      {copiesLeft && finished && (
        <div className="flex flex-wrap gap-2">
          {winnerContender && (
            <Button size="sm" disabled={busy === 'merge'} onClick={() => onMerge(winnerContender)}>
              <GitMerge size={14} aria-hidden />{tr('ui.arenaMatch.mergeNameSBranch', { name: winnerContender.name })}
            </Button>
          )}
          <Button size="sm" variant="outline" onClick={() => setComparing((v) => !v)}>
            <GitCompare size={14} aria-hidden />{comparing ? tr('ui.arenaMatch.hideDiffs') : tr('ui.arenaMatch.compareDiffsSideBySide')}
          </Button>
          <Button size="sm" variant="ghost" onClick={() => setPicking((v) => !v)}>
            {picking ? tr('ui.arenaMatch.donePicking') : winnerContender ? tr('ui.arenaMatch.iDPickAnother') : tr('ui.arenaMatch.pickOneToMerge')}
          </Button>
          <Button size="sm" variant="ghost" disabled={busy === 'discard'} onClick={onDiscard}>{tr('ui.arenaMatch.discardCopies')}</Button>
        </div>
      )}
      {comparing && <Diffs match={match} onClose={() => setComparing(false)} />}
    </section>
  );
}

function Diffs({ match, onClose }: { match: Match; onClose: () => void }) {
  const [diffs, setDiffs] = useState<Record<string, string>>({});
  const [error, setError] = useState('');
  useEffect(() => {
    let cancelled = false;
    Promise.all(match.contenders.map((c) => arenaApi.diff(match.id, c.label)))
      .then((all) => { if (!cancelled) setDiffs(Object.fromEntries(all.map((d) => [d.label, d.diff]))); })
      .catch((err) => { if (!cancelled) setError(errorMessage(err, tr('ui.arenaMatch.couldNotLoadTheChanges'))); });
    return () => { cancelled = true; };
  }, [match.id, match.contenders]);

  return (
    <div className="rounded-[10px] border border-line bg-panel">
      <div className="flex items-center justify-between border-b border-line px-4 py-2">
        <span className="text-[13.5px] font-medium">{tr('ui.arenaMatch.changes')}</span>
        <button type="button" onClick={onClose} aria-label={tr('ui.arenaMatch.close')} className="rounded p-1 text-fg-dim hover:bg-panel-2 hover:text-fg"><X size={15} /></button>
      </div>
      {error && <p className="px-4 py-3 text-[13px] text-danger-ink">{error}</p>}
      <div className={cn('grid gap-px bg-line', match.contenders.length > 1 && 'md:grid-cols-2', match.contenders.length === 3 && 'xl:grid-cols-3', match.contenders.length === 4 && 'xl:grid-cols-4')}>
        {match.contenders.map((c) => (
          <div key={c.label} className="min-w-0 bg-panel">
            <p className="border-b border-line px-3 py-1.5 text-[12.5px] font-medium">{c.name}</p>
            <pre className="max-h-[480px] overflow-auto px-3 py-2 font-mono text-[11.5px] leading-[1.5]">
              {c.label in diffs
                ? (diffs[c.label] || 'No changes.').split('\n').map((line, i) => (
                    <div
                      key={i}
                      className={cn(
                        line.startsWith('+') && !line.startsWith('+++') && 'bg-accent/10 text-accent-ink',
                        line.startsWith('-') && !line.startsWith('---') && 'bg-danger/10 text-danger-ink',
                        line.startsWith('@@') && 'text-fg-dim',
                      )}
                    >
                      {line || ' '}
                    </div>
                  ))
                : 'Loading…'}
            </pre>
          </div>
        ))}
      </div>
    </div>
  );
}

function FollowUp({ match, disabled, busy, onSend }: {
  match: Match; disabled: boolean; busy: boolean; onSend: (text: string) => Promise<boolean>;
}) {
  const [text, setText] = useState('');
  const submit = async (e?: FormEvent) => {
    e?.preventDefault();
    if (!text.trim() || disabled || busy) return;
    const sent = text.trim();
    // Keep the draft until the server took it, so a refused send loses nothing.
    if (await onSend(sent)) setText((now) => (now.trim() === sent ? '' : now));
  };
  return (
    <form onSubmit={submit} className="flex-none border-t border-line bg-bg px-4 py-3 md:px-6">
      <div className="mx-auto flex w-full max-w-7xl items-end gap-2">
        <Textarea
          value={text}
          onChange={(e) => setText(e.target.value)}
          onKeyDown={(e) => { if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); void submit(); } }}
          rows={1}
          placeholder={disabled ? tr('ui.arenaMatch.waitForThisRoundTo') : tr('ui.arenaMatch.followUpWithAllLength', { length: match.contenders.length })}
          aria-label={tr('ui.arenaMatch.followUp')}
          className="max-h-40 min-h-11 resize-none"
        />
        <Button type="submit" size="icon" disabled={disabled || busy || !text.trim()} aria-label={tr('ui.arenaMatch.sendToAll')}>
          <Send size={16} aria-hidden />
        </Button>
      </div>
    </form>
  );
}
