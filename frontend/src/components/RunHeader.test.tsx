import { act, render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { Fragment } from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { ChatMessageRow } from '@/components/ChatMessageRow';
import { RunHeader, useRunFolds, workedLabel, workingLabel } from '@/components/RunHeader';
import type { ChatMessage } from '@/context/SessionContext';
import { headerRows, runOfStepRow, turnRuns, type TurnRun } from '@/lib/turnRuns';

afterEach(() => vi.useRealTimers());

const run = (over: Partial<TurnRun> = {}): TurnRun => ({
  key: 'u1', start: 1, end: 4, userIndex: 0, toolRowIds: ['t1'], assistantRowIds: ['a1', 'a2'], finalReplyIndex: 3,
  live: false, durationMs: 185_000, failed: false, stopped: false, ...over,
});

describe('run header labels', () => {
  it('counts up while live, naming the running tool, subtitle, or rolling gist', () => {
    expect(workingLabel(400)).toBe('Working…');
    expect(workingLabel(724_000, 'Run_On_Device')).toBe('Working · 12m 04s · Run On Device');
    expect(workingLabel(15_000, 'read_file', 'src/App.tsx')).toBe('Working · 15s · read file · src/App.tsx');
    expect(workingLabel(15_000, 'read_file', 'src/App.tsx', 'Inspecting routes')).toBe('Working · 15s · Inspecting routes');
    expect(workingLabel(400, undefined, undefined, 'Checking logs')).toBe('Working… · Checking logs');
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
  { id: 'a0', role: 'assistant', content: '', thinking: 'Plan the search first', thinkingMs: 5_000 },
  { id: 'a1', role: 'assistant', content: "I'll search the FreeCAD files next.", thinking: 'Check folder layout', thinkingMs: 3_000 },
  { id: 't1', role: 'tool', content: '', tools: [{ id: 'x1', name: 'list_files', status: 'done', result: 'a.FCStd' }] },
  {
    id: 't2', role: 'tool', content: '', tools: [{
      id: 'x2', name: 'show_card', status: 'done', result: 'shown',
      card: { id: 'c1', title: 'Pick a plan', blocks: [{ type: 'text', text: 'Plan details' }] },
    }],
  },
  { id: 'a2', role: 'assistant', content: 'All done.', thinking: 'Summarize the findings', thinkingMs: 14_000, durationMs: 65_000 },
];

function Chat({ messages = chat, busy = false }: { messages?: ChatMessage[]; busy?: boolean }) {
  const isUserTurn = (m: ChatMessage) => m.role === 'user' && !m.steered;
  const runs = turnRuns(messages, isUserTurn, busy);
  const headers = headerRows(runs);
  const ofStep = runOfStepRow(runs);
  const folds = useRunFolds();
  return (
    <>
      {messages.map((m, i) => {
        const r = headers.get(i);
        return (
          <Fragment key={m.id}>
            {r && <RunHeader run={r} folded={folds.folded(r)} onToggle={folds.toggle} />}
            <ChatMessageRow message={m} isLast={i === messages.length - 1} streaming={false} foldSteps={folds.folded(ofStep.get(m.id))} />
          </Fragment>
        );
      })}
    </>
  );
}

describe('folding a finished run', () => {
  it('hides tool chips and thinking blocks but keeps narration, cards and the reply; the header opens them', async () => {
    render(<Chat />);
    const header = screen.getByRole('button', { name: /Worked for 1m 05s/ });
    expect(header.getAttribute('aria-expanded')).toBe('false');
    expect(screen.queryByText('list files')).toBeNull();
    expect(screen.queryByText('show card')).toBeNull();
    expect(screen.queryByRole('button', { name: /Thought for 5s/ })).toBeNull();
    expect(screen.queryByRole('button', { name: /Thought for 3s/ })).toBeNull();
    expect(screen.queryByRole('button', { name: /Thought for 14s/ })).toBeNull();
    expect(screen.getByText("I'll search the FreeCAD files next.")).toBeTruthy();
    expect(screen.getByText('Pick a plan')).toBeTruthy();
    expect(screen.getByText('All done.')).toBeTruthy();
    await userEvent.click(header);
    expect(header.getAttribute('aria-expanded')).toBe('true');
    expect(screen.getByText('list files')).toBeTruthy();
    expect(screen.getByText('show card')).toBeTruthy();
    expect(screen.getByRole('button', { name: /Thought for 5s/ })).toBeTruthy();
    expect(screen.getByRole('button', { name: /Thought for 3s/ })).toBeTruthy();
    expect(screen.getByRole('button', { name: /Thought for 14s/ })).toBeTruthy();
    await userEvent.click(header);
    expect(screen.queryByText('list files')).toBeNull();
    expect(screen.queryByRole('button', { name: /Thought for 5s/ })).toBeNull();
    expect(screen.queryByRole('button', { name: /Thought for 14s/ })).toBeNull();
  });

  it('folds inline <think> tags under the run header too', async () => {
    const inlineChat: ChatMessage[] = [
      { id: 'u1', role: 'user', content: 'check it', timestamp: '2026-12-18T10:00:00Z' },
      { id: 'a0', role: 'assistant', content: '<think>Check logs first</think>', thinkingMs: 4_000 },
      { id: 't1', role: 'tool', content: '', tools: [{ id: 'x1', name: 'list_files', status: 'done', result: 'ok' }] },
      { id: 'a1', role: 'assistant', content: '<think>Wrap up</think>\nFinished.', thinkingMs: 2_000, durationMs: 20_000 },
    ];
    render(<Chat messages={inlineChat} />);
    const header = screen.getByRole('button', { name: /Worked for 20s/ });
    expect(screen.queryByRole('button', { name: /Thought for 4s/ })).toBeNull();
    expect(screen.queryByRole('button', { name: /Thought for 2s/ })).toBeNull();
    expect(screen.getByText('Finished.')).toBeTruthy();
    await userEvent.click(header);
    expect(screen.getByRole('button', { name: /Thought for 4s/ })).toBeTruthy();
    expect(screen.getByRole('button', { name: /Thought for 2s/ })).toBeTruthy();
  });

  it('keeps thinking visible on turns without tools', () => {
    const plainChat: ChatMessage[] = [
      { id: 'u1', role: 'user', content: 'hi', timestamp: '2026-12-18T10:00:00Z' },
      { id: 'a1', role: 'assistant', content: 'Hello!', thinking: 'Greet warmly', thinkingMs: 4_000, durationMs: 6_000 },
    ];
    render(<Chat messages={plainChat} />);
    expect(screen.queryByRole('button', { name: /Worked for/ })).toBeNull();
    expect(screen.getByRole('button', { name: /Thought for 4s/ })).toBeTruthy();
    expect(screen.getByText('Hello!')).toBeTruthy();
  });

  it('keeps every step and thought in view while the turn is live', () => {
    render(<Chat busy />);
    expect(screen.getByText(/^Working/)).toBeTruthy();
    expect(screen.getByText('list files')).toBeTruthy();
    expect(screen.getByRole('button', { name: /Thought for 5s/ })).toBeTruthy();
    expect(screen.getByRole('button', { name: /Thought for 14s/ })).toBeTruthy();
  });

  it('renders live gist, checklist, and dismissible live preview when live, and keeps checklist when finished run is unfolded', async () => {
    const user = userEvent.setup();
    const onDismissPreview = vi.fn();
    const steps = [
      { title: 'Inspect codebase', status: 'done' as const },
      { title: 'Apply patch', status: 'in_progress' as const },
    ];
    const preview = {
      image: 'data:image/png;base64,AAAA',
      window: 'Chrome',
      tool: 'click_in_window',
      point: { x: 500, y: 250, normalized: true },
    };

    const { rerender } = render(
      <RunHeader
        run={run({ live: true, runningTool: 'click_in_window', runningToolSubtitle: 'Chrome · (500, 250)' })}
        folded={false}
        onToggle={() => {}}
        gist="Clicking Continue in Chrome"
        steps={steps}
        preview={preview}
        onDismissPreview={onDismissPreview}
      />,
    );

    expect(screen.getByText(/Clicking Continue in Chrome/)).toBeTruthy();
    expect(screen.getByText(/Clicking Continue in Chrome/)).toHaveAttribute('title', expect.stringContaining('Clicking Continue in Chrome'));
    expect(screen.getByText('1/2')).toBeTruthy();
    expect(screen.getByText('Apply patch')).toBeTruthy();
    expect(screen.getByRole('img', { name: 'Chrome' })).toBeTruthy();
    expect(screen.getByTestId('preview-reticle')).toBeTruthy();

    await user.click(screen.getByRole('button', { name: 'Dismiss preview' }));
    expect(onDismissPreview).toHaveBeenCalledOnce();

    // Finished and folded: neither checklist nor preview renders
    rerender(
      <RunHeader
        run={run({ live: false, durationMs: 30_000, latestSteps: steps })}
        folded
        onToggle={() => {}}
        steps={steps}
        preview={preview}
      />,
    );
    expect(screen.queryByText('1/2')).toBeNull();
    expect(screen.queryByRole('img', { name: 'Chrome' })).toBeNull();

    // Finished and unfolded: checklist shows, preview stays hidden
    rerender(
      <RunHeader
        run={run({ live: false, durationMs: 30_000, latestSteps: steps })}
        folded={false}
        onToggle={() => {}}
        steps={steps}
        preview={preview}
      />,
    );
    expect(screen.getByText('1/2')).toBeTruthy();
    expect(screen.queryByRole('img', { name: 'Chrome' })).toBeNull();
  });
});
