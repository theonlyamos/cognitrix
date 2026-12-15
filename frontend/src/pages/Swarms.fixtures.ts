// Sample swarms for the Helpers page's tests (and screenshots).
import type { Swarm } from '@/lib/swarms';
import type { SwarmOverview } from './Swarms';

/** The fixtures' "now": tests that show times freeze the clock here. */
export const NOW = Date.parse('2026-12-15T12:00:00Z');

const ago = (minutes: number) => new Date(NOW - minutes * 60_000).toISOString();

const ledger = (o: Partial<SwarmOverview['swarms'][number]['ledger']>) => ({
  total: 0, queued: 0, running: 0, reviewing: 0, done: 0, failed: 0, stopped: 0,
  stalled: [] as string[], tokens: 0, budget_tokens: 0, cost: 0, token_budget: 60_000_000, finished: false, ...o,
});

const base = { mode: 'fanout' as const, agent_id: 'a1', stop_reason: '', run_id: '', project_id: '', limits: { concurrency: 20, max_workers: 100, token_budget: 60_000_000 } };

export const overview = (): SwarmOverview => ({
  total: 3,
  now: { running_swarms: 1, planned_swarms: 0, working: 3, waiting: 2, tokens: 2_840_000, cost: 4.12 },
  limits: { per_person: 20, concurrency: 20, max_workers: 100, token_budget: 60_000_000 },
  swarms: [
    {
      ...base, id: 's1', title: 'Compare 6 vector databases for the memory store', status: 'running', agent_name: 'Ada',
      session_id: 'c1', task_id: '', started_at: ago(14), finished_at: '',
      ledger: ledger({ total: 7, done: 2, running: 3, queued: 2, stalled: ['chroma'], tokens: 2_840_000, budget_tokens: 3_100_000, cost: 4.12 }),
      workers: [
        { name: 'pgvector', status: 'done', stalled: false, last_step: '' },
        { name: 'qdrant', status: 'done', stalled: false, last_step: '' },
        { name: 'weaviate', status: 'running', stalled: false, last_step: 'Web Fetch' },
        { name: 'milvus', status: 'running', stalled: false, last_step: 'Run Code' },
        { name: 'chroma', status: 'running', stalled: true, last_step: '' },
        { name: 'lancedb', status: 'queued', stalled: false, last_step: '' },
        { name: 'summary', status: 'queued', stalled: false, last_step: '' },
      ],
    },
    {
      ...base, id: 's2', title: 'Fix the 4 failing settings tests', status: 'done', agent_name: 'Coder', session_id: 'c2',
      task_id: 't9', started_at: ago(180), finished_at: ago(150),
      ledger: ledger({ total: 4, done: 3, failed: 1, tokens: 1_920_000, budget_tokens: 2_000_000, cost: 2.6, finished: true }),
      workers: ['drift', 'toggle', 'labels', 'anchors'].map((name, i) => ({ name, status: i === 3 ? 'failed' as const : 'done' as const, stalled: false, last_step: '' })),
    },
    {
      ...base, id: 's3', title: 'Draft release notes in three tones', status: 'stopped', mode: 'best_of', agent_name: 'Writer', session_id: 'c3',
      task_id: '', started_at: ago(60 * 26), finished_at: ago(60 * 25), stop_reason: 'Stopped by you.',
      ledger: ledger({ total: 3, done: 1, stopped: 2, tokens: 240_000, budget_tokens: 240_000, cost: 0.31, finished: true }),
      workers: ['plain', 'playful', 'formal'].map((name, i) => ({ name, status: i ? 'stopped' as const : 'done' as const, stalled: false, last_step: '' })),
    },
  ],
});

const worker = (o: Partial<Swarm['workers'][number]>): Swarm['workers'][number] => ({
  id: o.name ?? 'w', name: 'w', role: 'Researcher', agent_id: 'a2', agent_name: 'Researcher', model: 'claude-haiku-5-5',
  brief: '', depends_on: [], may_edit: false, status: 'queued', stalled: false, chat_id: '', summary: '', error: '',
  tokens: 0, review: '', changed: 0, branch: '', merged: false, added_by: '', last_step: '', max_tokens: 1_000_000, cost: 0, ...o,
});

export const detail = (): Swarm & Record<string, unknown> => ({
  id: 's1', session_id: 'c1', agent_name: 'Ada', title: 'Compare 6 vector databases for the memory store', mode: 'fanout',
  status: 'running', stop_reason: '', judge: {}, started_at: ago(14), finished_at: '', task_id: '',
  limits: { concurrency: 20, max_workers: 100, token_budget: 60_000_000 },
  ledger: ledger({ total: 7, done: 2, running: 3, queued: 2, stalled: ['chroma'], tokens: 2_840_000, budget_tokens: 3_100_000, cost: 4.12 }),
  workers: [
    worker({ name: 'pgvector', status: 'done', chat_id: 'w1', tokens: 410_000, cost: 0.52, started_at: ago(14), finished_at: ago(6),
      summary: 'pgvector is the simplest fit: it runs inside the Postgres we already have, HNSW indexes keep queries under 20 ms at 1M rows.' }),
    worker({ name: 'qdrant', status: 'done', chat_id: 'w2', tokens: 380_000, cost: 0.48, started_at: ago(14), finished_at: ago(5),
      summary: 'Qdrant is the fastest at filtered search, but it is one more server to run and back up.' }),
    worker({ name: 'weaviate', status: 'running', chat_id: 'w3', tokens: 860_000, cost: 1.1, cap_warned: true, last_step: 'Web Fetch', started_at: ago(14) }),
    worker({ name: 'milvus', status: 'running', chat_id: 'w4', tokens: 520_000, cost: 0.9, last_step: 'Run Code', started_at: ago(12),
      model: 'gpt-6.2-sol', effort: 'medium', role: 'Benchmarker' }),
    worker({ name: 'chroma', status: 'running', chat_id: 'w5', tokens: 670_000, cost: 1.12, stalled: true, started_at: ago(12) }),
    worker({ name: 'lancedb', status: 'queued' }),
    worker({ name: 'summary', status: 'queued', depends_on: ['pgvector', 'qdrant', 'weaviate', 'milvus', 'chroma', 'lancedb'], role: 'Writer', agent_name: 'Writer' }),
  ],
});
