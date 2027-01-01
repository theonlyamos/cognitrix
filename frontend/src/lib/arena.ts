// Arena: several agents or models answer the same prompt side by side, the
// person votes (names hidden until then), and the votes make a leaderboard.
// Backend: cognitrix/api/routes/arena.py.
import { api } from '@/lib/api';

export type ArenaKind = 'chat' | 'code';
export type ArenaChoice = string; // 'A'..'D', 'tie', 'bad', or '' (no vote)

export interface ArenaStats { files: number; added: number; removed: number; changed?: string[] }
export interface ArenaTests {
  ok?: boolean; exit?: number; passed?: number; failed?: number; total?: number; output?: string; skipped?: string;
}

export interface ArenaReply {
  status: 'running' | 'testing' | 'done' | 'stopped' | 'failed';
  reply?: string;
  live?: string;
  error?: string;
  tokens?: number;
  cost?: number;
  seconds?: number;
  tool_calls?: number;
  stats?: ArenaStats;
  tests?: ArenaTests;
  /** The turn waits on the person's OK for a tool call (its chat is hidden). */
  approval?: { id: string; tool: string; preview: string; risk: string; needs_device: boolean };
}

export interface ArenaJudge {
  status?: 'running' | 'done' | 'failed';
  winner?: string;
  scores?: Record<string, number>;
  verdict?: string;
  by?: string;
  /** Blind and not voted yet: the pick stays hidden until the person votes. */
  sealed?: boolean;
}

export interface ArenaRound {
  index: number;
  prompt: string;
  started: string;
  finished: string;
  replies: Record<string, ArenaReply>;
  vote: ArenaChoice;
  judge: ArenaJudge | null;
}

export interface ArenaContender {
  label: string;
  name: string;
  detail: string;
  kind: string;
  chat_id: string;
  /** How to pick this contender again; only once names are shown. */
  key?: string;
  hidden: boolean;
  tokens: number;
  cost: number;
  stats: ArenaStats | null;
  tests: ArenaTests | null;
  merged: boolean;
  /** The commit of this contender's latest finished answer: what a merge lands. */
  commit?: string;
  copy: { path: string; branch: string; removed: boolean; remove_error?: boolean } | null;
}

export interface ArenaMatch {
  id: string;
  title: string;
  kind: ArenaKind;
  category: string;
  blind: boolean;
  revealed: boolean;
  judge: 'off' | 'ai';
  status: 'starting' | 'running' | 'ready' | 'stopped';
  folder: string;
  test_command: string;
  /** Code matches: the branch a merge goes into. */
  target_branch?: string;
  set_id: string;
  created: string;
  updated: string;
  contenders: ArenaContender[];
  rounds: ArenaRound[];
  commands: boolean | null;
}

export interface ArenaSummary {
  id: string;
  title: string;
  kind: ArenaKind;
  category: string;
  status: ArenaMatch['status'];
  created: string;
  rounds: number;
  set_id: string;
  contenders: { label: string; name: string }[];
  winner: string;
  voted: boolean;
}

export interface ArenaRow {
  key: string;
  name: string;
  detail: string;
  kind: string;
  rating: number;
  wins: number;
  losses: number;
  ties: number;
  games: number;
  votes: number;
  verdicts: number;
  last: string;
  rank: number;
}

export interface ArenaBoard { rows: ArenaRow[]; votes: number; verdicts: number; category: string }

export interface ArenaOptions {
  agents: { id: string; name: string; provider: string; model: string; cli: boolean; main: boolean }[];
  models: { id: string; label: string; detail: string }[];
  clis: { provider: string; label: string; models: string[]; available: boolean; why: string; names?: Record<string, string> }[];
  main_agent_id: string;
  commands: boolean;
  categories: string[];
}

export interface ArenaSet {
  id: string;
  name: string;
  category: string;
  prompts: string[];
  last_run: {
    status?: string; matches?: string[]; total?: number; started?: string; finished?: string; error?: string;
    judge_failed?: number;
  };
  created: string;
}

/** A contender as the new-match form keeps it: an agent, and '' for its own model. */
export interface ContenderPick { agent_id: string; model: string }

export interface NewMatch {
  prompt: string;
  contenders: ContenderPick[];
  kind: ArenaKind;
  blind: boolean;
  judge: 'off' | 'ai';
  category: string;
  folder?: string;
  test_command?: string;
  title?: string;
}

export const LETTERS = ['A', 'B', 'C', 'D'] as const;
export const MAX_CONTENDERS = 4;

export const arenaApi = {
  start: (body: NewMatch) => api.post<ArenaMatch>('/arena/matches', body).then((r) => r.data),
  followUp: (id: string, text: string) => api.post<ArenaMatch>(`/arena/matches/${id}/follow-up`, { text }).then((r) => r.data),
  vote: (id: string, round: number, choice: ArenaChoice) =>
    api.post<ArenaMatch>(`/arena/matches/${id}/vote`, { round, choice }).then((r) => r.data),
  judge: (id: string, round: number) => api.post<ArenaMatch>(`/arena/matches/${id}/judge`, { round }).then((r) => r.data),
  stop: (id: string) => api.post<ArenaMatch>(`/arena/matches/${id}/stop`).then((r) => r.data),
  merge: (id: string, label: string, commit: string) =>
    api.post<ArenaMatch & { merge_summary: string }>(`/arena/matches/${id}/merge`, { label, commit }).then((r) => r.data),
  rematch: (id: string) => api.post<ArenaMatch>(`/arena/matches/${id}/rematch`).then((r) => r.data),
  answerApproval: (requestId: string, approved: boolean) =>
    api.post('/agents/approval', { request_id: requestId, approved }).then((r) => r.data),
  discard: (id: string) => api.post<ArenaMatch>(`/arena/matches/${id}/discard`).then((r) => r.data),
  remove: (id: string) => api.delete(`/arena/matches/${id}`),
  diff: (id: string, label: string) => api.get<{ label: string; diff: string }>(`/arena/matches/${id}/diff/${label}`).then((r) => r.data),
  saveSet: (body: { name: string; category: string; prompts: string[] }, id?: string) =>
    (id ? api.put<ArenaSet>(`/arena/sets/${id}`, body) : api.post<ArenaSet>('/arena/sets', body)).then((r) => r.data),
  removeSet: (id: string) => api.delete(`/arena/sets/${id}`),
  runSet: (id: string, contenders: ContenderPick[]) =>
    api.post<{ last_run: ArenaSet['last_run'] }>(`/arena/sets/${id}/run`, { contenders }).then((r) => r.data),
};

/** The winner of a round: the person's vote first, else the judge's pick. */
export function roundWinner(round: ArenaRound | undefined): string {
  if (!round) return '';
  return round.vote || round.judge?.winner || '';
}

/** Every reply of a round has ended (tests too, for code). */
export function roundFinished(round: ArenaRound | undefined): boolean {
  if (!round) return false;
  return Object.values(round.replies).every((r) => r.status !== 'running' && r.status !== 'testing');
}

/** "1m 12s" from seconds. */
export function duration(seconds: number | undefined): string {
  const s = Math.max(0, Math.round(seconds ?? 0));
  if (s < 60) return `${s}s`;
  return `${Math.floor(s / 60)}m ${String(s % 60).padStart(2, '0')}s`;
}

/** "$0.42", or "<$0.01" for tiny costs; '' for none. */
export function cost(dollars: number | undefined): string {
  const d = dollars ?? 0;
  if (d <= 0) return '';
  return d < 0.01 ? '<$0.01' : `$${d.toFixed(2)}`;
}

/** Totals for one contender over every round of a match. */
export function contenderTotals(match: ArenaMatch, label: string) {
  let seconds = 0;
  let toolCalls = 0;
  for (const round of match.rounds) {
    const reply = round.replies[label];
    if (!reply) continue;
    seconds += reply.seconds ?? 0;
    toolCalls += reply.tool_calls ?? 0;
  }
  return { seconds, toolCalls };
}

/** Average judge score of a contender, over the rounds the judge scored. */
export function judgeScore(match: ArenaMatch, label: string): number | null {
  const scores = match.rounds.map((r) => r.judge?.scores?.[label]).filter((s): s is number => typeof s === 'number');
  if (!scores.length) return null;
  return Math.round((scores.reduce((a, b) => a + b, 0) / scores.length) * 10) / 10;
}

/** The pick that made a contender, from its key ('' when names are hidden). */
export function pickFromKey(key: string | undefined): ContenderPick | null {
  if (!key) return null;
  if (key.startsWith('model:')) return { agent_id: '', model: key.slice(6) };
  if (key.startsWith('agent:')) {
    const rest = key.slice(6);
    const at = rest.indexOf('@');
    return at < 0 ? { agent_id: rest, model: '' } : { agent_id: rest.slice(0, at), model: rest.slice(at + 1) };
  }
  return null;
}

/** Two contenders to start with: the main assistant's model (API or available
 *  CLI) and the first other model or CLI the person can use, as plain models
 *  (agent ''), so the leaderboard ranks the models themselves. */
export function defaultContenders(options: ArenaOptions | null): ContenderPick[] {
  const main = options?.agents.find((a) => a.id === options.main_agent_id) ?? options?.agents[0];
  const cliModels = (options?.clis ?? [])
    .filter((c) => c.available)
    .flatMap((c) => (c.models?.length ? c.models.map((m) => `${c.provider}/${m}`) : []));
  const modelIds = (options?.models ?? []).map((m) => m.id);
  const allIds = Array.from(new Set([...modelIds, ...cliModels]));
  const own = main?.provider && main.model ? `${main.provider}/${main.model}` : '';
  const ownCliAvailable = main?.cli
    ? Boolean(options?.clis?.some((c) => c.provider === main.provider && c.available))
    : false;
  const first = (own && (allIds.includes(own) || ownCliAvailable) ? own : '')
    || allIds[0]
    || '';
  const firstProvider = first.split('/')[0] ?? '';
  const other = modelIds.find((id) => id !== first)
    ?? cliModels.find((id) => id !== first && id.split('/')[0] !== firstProvider)
    ?? allIds.find((id) => id !== first)
    ?? '';
  return [{ agent_id: '', model: first }, { agent_id: '', model: other }];
}
