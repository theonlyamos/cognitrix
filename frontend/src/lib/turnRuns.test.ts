import { describe, expect, it } from 'vitest';
import type { ChatMessage } from '@/context/SessionContext';
import { hasRunHeader, headerRows, runOfStepRow, runOfToolRow, turnRuns } from './turnRuns';

const isUserTurn = (m: ChatMessage) => m.role === 'user' && !m.steered;
const tool = (id: string, name: string, status: 'running' | 'done' | 'error' | 'stopped' = 'done', result = 'ok'): ChatMessage =>
  ({ id, role: 'tool', content: '', tools: [{ id: `${id}-t`, name, status, result }] });

const chat: ChatMessage[] = [
  { id: 'u1', role: 'user', content: 'hi', timestamp: '2026-12-18T10:00:00Z' },
  { id: 'a1', role: 'assistant', content: 'Hello!', durationMs: 1200 },
  { id: 'u2', role: 'user', content: 'find the files', timestamp: '2026-12-18T10:01:00Z' },
  { id: 'a2', role: 'assistant', content: "I'll search first." },
  tool('t1', 'list_files'),
  { id: 's1', role: 'user', content: 'also the docs', steered: true },
  tool('t2', 'read_file'),
  { id: 'a3', role: 'assistant', content: 'Found them.', durationMs: 125_000, timestamp: '2026-12-18T10:03:05Z' },
];

describe('turnRuns', () => {
  it('finds only turns with tool rows, keeping steered messages in the turn', () => {
    const runs = turnRuns(chat, isUserTurn, false);
    expect(runs).toHaveLength(1);
    expect(runs[0]).toMatchObject({
      key: 'u2', start: 3, end: 8, userIndex: 2, toolRowIds: ['t1', 't2'], assistantRowIds: ['a2', 'a3'], finalReplyIndex: 7,
      live: false, durationMs: 125_000, failed: false, stopped: false, startedAt: '2026-12-18T10:01:00Z',
    });
    expect(hasRunHeader(runs[0])).toBe(true);
  });

  it('is live on the newest turn while busy, with the tool running now', () => {
    const live = [...chat.slice(0, 6), tool('t2', 'run_on_device', 'running')];
    const [run] = turnRuns(live, isUserTurn, true);
    expect(run.live).toBe(true);
    expect(run.runningTool).toBe('run_on_device');
    expect(hasRunHeader(run)).toBe(true);
  });

  it('falls back to the last timestamp minus the start, and has no header without any time', () => {
    const noDuration = chat.map((m) => (m.id === 'a3' ? { ...m, durationMs: undefined } : m));
    expect(turnRuns(noDuration, isUserTurn, false)[0].durationMs).toBe(125_000);
    const noTime = noDuration.map((m) => ({ ...m, timestamp: undefined }));
    const [run] = turnRuns(noTime, isUserTurn, false);
    expect(run.durationMs).toBeUndefined();
    expect(hasRunHeader(run)).toBe(false);
  });

  it('times a team turn from its first start to its last reply, one after another or at once', () => {
    const asked: ChatMessage = { id: 'u', role: 'user', content: '@all check it', timestamp: '2026-12-18T10:00:00Z' };
    // Teammates in turn: 60s then 10s, each reply with its own time.
    const inTurn: ChatMessage[] = [
      asked, tool('t1', 'read_file'),
      { id: 'a1', role: 'assistant', content: 'Ada: done.', durationMs: 60_000, timestamp: '2026-12-18T10:01:00Z' },
      tool('t2', 'list_files'),
      { id: 'a2', role: 'assistant', content: 'Ben: done.', durationMs: 10_000, timestamp: '2026-12-18T10:01:10Z' },
    ];
    expect(turnRuns(inTurn, isUserTurn, false)[0].durationMs).toBe(70_000);
    // Without the person's own time, the first reply's start is the turn's.
    const unstamped = inTurn.map((m) => (m.id === 'u' ? { ...m, timestamp: undefined } : m));
    expect(turnRuns(unstamped, isUserTurn, false)[0].durationMs).toBe(70_000);
    // At the same time: 40s and 30s answers both done 40s in.
    const together: ChatMessage[] = [
      asked, tool('t1', 'read_file'),
      { id: 'a1', role: 'assistant', content: 'Ada: done.', durationMs: 40_000, timestamp: '2026-12-18T10:00:40Z' },
      { id: 'a2', role: 'assistant', content: 'Ben: done.', durationMs: 30_000, timestamp: '2026-12-18T10:00:40Z' },
    ];
    expect(turnRuns(together, isUserTurn, false)[0].durationMs).toBe(40_000);
  });

  it('marks failed and stopped turns', () => {
    const failed = chat.map((m) => (m.id === 'a3' ? { ...m, failed: true } : m));
    expect(turnRuns(failed, isUserTurn, false)[0].failed).toBe(true);
    const stopped = [...chat.slice(0, 6), tool('t2', 'read_file', 'stopped', 'Stopped by user.'), chat[7]];
    expect(turnRuns(stopped, isUserTurn, false)[0].stopped).toBe(true);
    // A tool cut off by an engine restart is not the person's stop.
    const interrupted = [...chat.slice(0, 6), tool('t2', 'read_file', 'stopped', 'Interrupted: the app restarted'), chat[7]];
    expect(turnRuns(interrupted, isUserTurn, false)[0].stopped).toBe(false);
  });

  it('places the header at the first shown row when the list starts inside the turn', () => {
    const runs = turnRuns(chat, isUserTurn, false);
    expect([...headerRows(runs).keys()]).toEqual([3]);
    expect([...headerRows(runs, 5).keys()]).toEqual([5]);
    expect([...headerRows(runs, 8).keys()]).toEqual([]);
    expect([...runOfToolRow(runs).keys()]).toEqual(['t1', 't2']);
    expect([...runOfStepRow(runs).keys()]).toEqual(['t1', 't2', 'a2', 'a3']);
  });

  it('computes runningToolSubtitle for live tools and extracts latestSteps from the last checklist call', () => {
    const withChecklist: ChatMessage[] = [
      { id: 'u1', role: 'user', content: 'ship it', timestamp: '2026-12-18T10:00:00Z' },
      {
        id: 't1',
        role: 'tool',
        content: '',
        tools: [
          {
            id: 'c1',
            name: 'update_steps',
            status: 'done',
            params: JSON.stringify({
              steps: [
                { title: 'Read code', status: 'in_progress' },
                { title: 'Run tests', status: 'pending' },
              ],
            }),
          },
          {
            id: 'c2',
            name: 'TodoWrite',
            status: 'done',
            params: JSON.stringify({
              todos: [
                { content: 'Read code', status: 'completed' },
                { content: 'Run tests', status: 'active' },
              ],
            }),
          },
          {
            id: 'r1',
            name: 'read_file',
            status: 'running',
            params: JSON.stringify({ Path: '/repo/frontend/src/App.tsx', StartLine: 10, EndLine: 40 }),
          },
        ],
      },
    ];

    const [liveRun] = turnRuns(withChecklist, isUserTurn, true);
    expect(liveRun.runningTool).toBe('read_file');
    expect(liveRun.runningToolSubtitle).toBe('src/App.tsx L10-40');
    expect(liveRun.latestSteps).toEqual([
      { title: 'Read code', status: 'done' },
      { title: 'Run tests', status: 'in_progress' },
    ]);

    const finishedMessages: ChatMessage[] = [
      ...withChecklist.slice(0, 1),
      {
        ...withChecklist[1],
        tools: withChecklist[1].tools!.map((t) => ({ ...t, status: 'done' as const })),
      },
      { id: 'a1', role: 'assistant', content: 'Done.', durationMs: 12_000, timestamp: '2026-12-18T10:00:12Z' },
    ];
    const [doneRun] = turnRuns(finishedMessages, isUserTurn, false);
    expect(doneRun.runningTool).toBeUndefined();
    expect(doneRun.runningToolSubtitle).toBeUndefined();
    expect(doneRun.latestSteps).toEqual([
      { title: 'Read code', status: 'done' },
      { title: 'Run tests', status: 'in_progress' },
    ]);
  });
});
