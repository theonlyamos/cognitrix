import { act, render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { Fragment } from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { ChatMessageRow } from '@/components/ChatMessageRow';
import { RunHeader, useRunFolds, workedLabel, workingLabel } from '@/components/RunHeader';
import type { ChatMessage } from '@/context/SessionContext';
import { headerRows, runOfToolRow, turnRuns, type TurnRun } from '@/lib/turnRuns';

afterEach(() => vi.useRealTimers());

const run = (over: Partial<TurnRun> = {}): TurnRun => ({
  key: 'u1', start: 1, end: 4, userIndex: 0, toolRowIds: ['t1'], finalReplyIndex: 3,
  live: false, durationMs: 185_000, failed: false, stopped: false, ...over,
});

describe('run header labels', () => {
  it('counts up while live, naming the running tool', () => {
    expect(workingLabel(400)).toBe('Working…');
    expect(workingLabel(724_000, 'Run_On_Device')).toBe('Working · 12m 04s · Run On Device');
  });

  it('says how long it worked, and whether it failed or was stopped', () => {
    expect(workedLabel(run())).toBe('Worked for 3m 05s');
    expect(workedLabel(run({ durationMs: 14_200 }))).toBe('Worked for 14s');
    expect(workedLabel(run({ failed: true }))).toBe('Worked for 3m 05s · failed');
    expect(workedLabel(run({ stopped: true }))).toBe('Worked for 3m 05s · stopped');
  });

  it('ticks live from the turn start', () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date('2026-12-18T10:12:04Z'));
    const { container } = render(
      <RunHeader run={run({ live: true, startedAt: '2026-12-18T10:00:00Z', runningTool: 'read_file' })} folded={false} onToggle={() => {}} />,
    );
    expect(container.querySelector('.think-bars')).toBeTruthy();
    expect(screen.getByText('Working · 12m 04s · read file')).toBeTruthy();
    act(() => { vi.advanceTimersByTime(2000); });
    expect(screen.getByText('Working · 12m 06s · read file')).toBeTruthy();
    expect(screen.queryByRole('button')).toBeNull();
  });

  it('hides a finished header that has no time', () => {
    const { container } = render(<RunHeader run={run({ durationMs: undefined })} folded onToggle={() => {}} />);
    expect(container.innerHTML).toBe('');
  });
});

const chat: ChatMessage[] = [
  { id: 'u1', role: 'user', content: 'check it', timestamp: '2026-12-18T10:00:00Z' },
  { id: 'a1', role: 'assistant', content: "I'll search the FreeCAD files next." },
  { id: 't1', role: 'tool', content: '', tools: [{ id: 'x1', name: 'list_files', status: 'done', result: 'a.FCStd' }] },
  {
    id: 't2', role: 'tool', content: '', tools: [{
      id: 'x2', name: 'show_card', status: 'done', result: 'shown',
      card: { id: 'c1', title: 'Pick a plan', blocks: [{ type: 'text', text: 'Plan details' }] },
    }],
  },
  { id: 'a2', role: 'assistant', content: 'All done.', durationMs: 65_000 },
];

function Chat({ busy = false }: { busy?: boolean }) {
  const isUserTurn = (m: ChatMessage) => m.role === 'user' && !m.steered;
  const runs = turnRuns(chat, isUserTurn, busy);
  const headers = headerRows(runs);
  const ofTool = runOfToolRow(runs);
  const folds = useRunFolds();
  return (
    <>
      {chat.map((m, i) => {
        const r = headers.get(i);
        return (
          <Fragment key={m.id}>
            {r && <RunHeader run={r} folded={folds.folded(r)} onToggle={folds.toggle} />}
            <ChatMessageRow message={m} isLast={i === chat.length - 1} streaming={false} foldSteps={m.role === 'tool' && folds.folded(ofTool.get(m.id))} />
          </Fragment>
        );
      })}
    </>
  );
}

describe('folding a finished run', () => {
  it('hides tool chips but keeps narration, cards and the reply; the header opens them', async () => {
    render(<Chat />);
    const header = screen.getByRole('button', { name: /Worked for 1m 05s/ });
    expect(header.getAttribute('aria-expanded')).toBe('false');
    expect(screen.queryByText('list files')).toBeNull();
    expect(screen.queryByText('show card')).toBeNull();
    expect(screen.getByText("I'll search the FreeCAD files next.")).toBeTruthy();
    expect(screen.getByText('Pick a plan')).toBeTruthy();
    expect(screen.getByText('All done.')).toBeTruthy();
    await userEvent.click(header);
    expect(header.getAttribute('aria-expanded')).toBe('true');
    expect(screen.getByText('list files')).toBeTruthy();
    expect(screen.getByText('show card')).toBeTruthy();
    await userEvent.click(header);
    expect(screen.queryByText('list files')).toBeNull();
  });

  it('keeps every step in view while the turn is live', () => {
    render(<Chat busy />);
    expect(screen.getByText(/^Working/)).toBeTruthy();
    expect(screen.getByText('list files')).toBeTruthy();
  });
});
