import type { ChatMessage } from '@/context/SessionContext';
import { splitTurns } from '@/lib/chillTurns';
import { extractStepsFromTool, formatToolSubtitle, type RunStep } from '@/lib/toolSummary';

/**
 * A turn in which the agent worked through tool calls: what the run header
 * above its activity needs to know. Turns without a tool row have none (their
 * reply keeps its own "took …" footer).
 */
export interface TurnRun {
  /** Stable for the turn (its user message, else its first row): keys the clock and the fold. */
  key: string;
  /** First row of the agent's activity (the row after the person's message). */
  start: number;
  /** One past the turn's last row. */
  end: number;
  /** The person's message that opened the turn, or -1 (replies before any). */
  userIndex: number;
  /** Ids of the turn's `role: 'tool'` rows: what the fold hides. */
  toolRowIds: string[];
  /** Ids of the turn's `role: 'assistant'` rows: their thinking folds under the run header too. */
  assistantRowIds: string[];
  /** The turn's final reply (its last assistant row with words), or -1. */
  finalReplyIndex: number;
  /** Still running: the newest turn while the agent is busy. */
  live: boolean;
  /** When the turn started (the person's message), for the live clock. */
  startedAt?: string;
  /** How long the whole turn took: from its earliest start (the person's
   *  message, or a reply's end minus its own time) to its latest timestamp.
   *  Several teammates may answer one message, one after another or at the
   *  same time, each with its own time. Undefined when there is no time at all. */
  durationMs?: number;
  /** Ended in an error (its last assistant row failed). */
  failed: boolean;
  /** Stopped by the person: a tool in it was cut off ("Stopped by user."). */
  stopped: boolean;
  /** The tool running right now (live turns), as named in the chat. */
  runningTool?: string;
  /** Concise subtitle for the currently running tool (live turns). */
  runningToolSubtitle?: string;
  /** Latest checklist steps captured from checklist tool calls in this turn. */
  latestSteps?: RunStep[];
}

/** The text a tool cut off by Stop carries, live (SessionContext) and saved (sessions/base.py). */
const STOPPED_BY_USER = 'Stopped by user.';

const time = (value?: string) => {
  if (!value) return NaN;
  return new Date(value).getTime();
};

/**
 * The chat's turns that ran tools, in order. ``busy`` says whether the agent
 * is working on the newest turn right now.
 */
export function turnRuns(messages: ChatMessage[], isUserTurn: (m: ChatMessage) => boolean, busy: boolean): TurnRun[] {
  const ranges = splitTurns(messages, isUserTurn);
  const runs: TurnRun[] = [];
  ranges.forEach((range, turnIndex) => {
    const userIndex = range.user ?? -1;
    const start = range.user === null ? range.start : range.user + 1;
    const toolRowIds: string[] = [];
    const assistantRowIds: string[] = [];
    let finalReplyIndex = -1;
    let lastAssistant = -1;
    let stopped = false;
    let runningTool: string | undefined;
    let runningToolSubtitle: string | undefined;
    let latestSteps: RunStep[] | undefined;
    // The turn's span: replies with a time and an end also say when they began.
    let begin = Infinity;
    let finish = -Infinity;
    let longest: number | undefined;
    for (let i = start; i < range.end; i += 1) {
      const m = messages[i];
      if (m.role === 'tool' && m.tools?.length) {
        toolRowIds.push(m.id);
        for (const tool of m.tools) {
          if (tool.status === 'stopped' && (tool.result ?? '').startsWith(STOPPED_BY_USER)) stopped = true;
          if (tool.status === 'running') {
            runningTool = tool.name;
            runningToolSubtitle = formatToolSubtitle(tool.name, tool.params, tool.result, tool.status).subtitle;
          }
          const steps = extractStepsFromTool(tool.name, tool.params);
          if (steps && steps.length > 0) latestSteps = steps;
        }
      }
      if (m.role === 'assistant') {
        assistantRowIds.push(m.id);
        lastAssistant = i;
        if (m.content.trim()) finalReplyIndex = i;
      }
      const stamp = time(m.timestamp);
      if (Number.isFinite(stamp)) {
        finish = Math.max(finish, stamp);
      }
      if (m.role === 'assistant' && m.durationMs !== undefined && m.durationMs > 0) {
        longest = Math.max(longest ?? 0, m.durationMs);
        if (Number.isFinite(stamp)) begin = Math.min(begin, stamp - m.durationMs);
      }
    }
    if (!toolRowIds.length) return;
    const live = busy && turnIndex === ranges.length - 1;
    const startedAt = userIndex >= 0 ? messages[userIndex].timestamp : undefined;
    const from = time(startedAt);
    if (Number.isFinite(from)) begin = Math.min(begin, from);
    const span = Number.isFinite(begin) && Number.isFinite(finish) && finish > begin ? finish - begin : undefined;
    // No reply ends on the clock: at least the longest reply's own time.
    const durationMs = span !== undefined || longest !== undefined ? Math.max(span ?? 0, longest ?? 0) : undefined;
    runs.push({
      key: userIndex >= 0 ? messages[userIndex].id : messages[start]?.id ?? String(start),
      start,
      end: range.end,
      userIndex,
      toolRowIds,
      assistantRowIds,
      finalReplyIndex,
      live,
      startedAt,
      durationMs,
      failed: !live && lastAssistant >= 0 && !!messages[lastAssistant].failed,
      stopped: !live && stopped,
      runningTool: live ? runningTool : undefined,
      ...(live && runningToolSubtitle ? { runningToolSubtitle } : {}),
      ...(latestSteps ? { latestSteps } : {}),
    });
  });
  return runs;
}

/**
 * Where each run's header goes in a list drawn from ``shownFrom``: at the
 * turn's first agent row, or at the first shown row when the list starts
 * inside the turn. Maps a row index to the run whose header comes before it.
 */
export function headerRows(runs: TurnRun[], shownFrom = 0): Map<number, TurnRun> {
  const at = new Map<number, TurnRun>();
  for (const run of runs) {
    if (run.end <= shownFrom) continue;
    at.set(Math.max(run.start, shownFrom), run);
  }
  return at;
}

/** Each run's tool rows, by row id: the run they belong to. */
export function runOfToolRow(runs: TurnRun[]): Map<string, TurnRun> {
  const of = new Map<string, TurnRun>();
  for (const run of runs) for (const id of run.toolRowIds) of.set(id, run);
  return of;
}

/** Each run's tool and assistant rows, by row id: the run they belong to. */
export function runOfStepRow(runs: TurnRun[]): Map<string, TurnRun> {
  const of = new Map<string, TurnRun>();
  for (const run of runs) {
    for (const id of run.toolRowIds) of.set(id, run);
    for (const id of run.assistantRowIds) of.set(id, run);
  }
  return of;
}

/** Whether a header is drawn at all: live, or finished with a time to show. */
export const hasRunHeader = (run: TurnRun) => run.live || (run.durationMs !== undefined && run.durationMs > 0);
