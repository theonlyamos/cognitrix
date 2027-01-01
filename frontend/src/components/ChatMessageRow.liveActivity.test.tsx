import { act, render, renderHook, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import type { ReactNode } from 'react';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ChatMessageRow, withoutThinking } from '@/components/ChatMessageRow';
import { SessionProvider, useSession, type ChatMessage } from '@/context/SessionContext';
import { STREAM_FLUSH_MS } from '@/hooks/useGroupedText';
import { thinkingLive } from '@/lib/savedReply';

vi.mock('@/components/MarkdownMessage', () => ({
  default: ({ content }: { content: string }) => <div>{content}</div>,
}));

vi.mock('@/components/StreamingMessage', () => ({
  default: ({ content }: { content: string }) => <div>{content}</div>,
}));

function wrapper({ children }: { children: ReactNode }) {
  return (
    <MemoryRouter future={{ v7_relativeSplatPath: true, v7_startTransition: true }}>
      <SessionProvider>{children}</SessionProvider>
    </MemoryRouter>
  );
}

describe('ChatMessageRow live activity & code-aware thinking', () => {
  afterEach(() => {
    vi.useRealTimers();
  });

  beforeEach(() => {
    vi.restoreAllMocks();
  });

  it('keeps <think> inside inline code spans and fenced code blocks intact', () => {
    expect(withoutThinking('Use `<think>` in Markdown.')).toBe('Use `<think>` in Markdown.');
    expect(withoutThinking('```xml\n<think>keep me\n```')).toBe('```xml\n<think>keep me\n```');
    expect(withoutThinking('<think>secret</think>\nVisible `<think>` tag')).toBe('Visible `<think>` tag');
  });

  it('renders a live ThinkingBlock for dedicated thinking SSE deltas and settles once timed', () => {
    const liveMsg: ChatMessage = {
      id: 'think-live',
      role: 'assistant',
      content: '',
      thinking: '**Checking auth**\nInspecting middleware',
    };
    expect(thinkingLive(liveMsg)).toBe(true);

    const { rerender } = render(
      <ChatMessageRow message={liveMsg} isLast streaming />,
    );
    expect(screen.getByRole('button', { name: /Thinking/i })).toBeInTheDocument();
    expect(screen.getByText('Inspecting middleware')).toBeInTheDocument();

    const settledMsg: ChatMessage = {
      ...liveMsg,
      content: 'Auth looks good.',
      thinkingMs: 4_000,
    };
    expect(thinkingLive(settledMsg)).toBe(false);

    rerender(<ChatMessageRow message={settledMsg} isLast streaming={false} />);
    expect(screen.getByRole('button', { name: /Thought for 4s/i })).toBeInTheDocument();
    expect(screen.getByText(/Checking auth/)).toBeInTheDocument();
  });

  it('does not treat literal `<think>` in backticks as live thinking while streaming', async () => {
    const msg: ChatMessage = {
      id: 'code-think',
      role: 'assistant',
      content: 'Explain `<think>` tags safely.',
    };
    render(<ChatMessageRow message={msg} isLast streaming />);
    expect(screen.queryByRole('button', { name: /Thinking/i })).not.toBeInTheDocument();
    await waitFor(() => {
      expect(screen.getByText('Explain `<think>` tags safely.')).toBeInTheDocument();
    });
  });

  it('shows inline tool subtitles and ok/err/neutral badges on collapsed summaries', () => {
    const msg: ChatMessage = {
      id: 'tool-subtitles',
      role: 'tool',
      content: '',
      tools: [
        {
          id: 't1',
          name: 'read_file',
          status: 'done',
          params: JSON.stringify({ Path: '/repo/frontend/src/App.tsx', StartLine: 1, EndLine: 20 }),
          result: 'ok',
        },
        {
          id: 't2',
          name: 'run_command',
          status: 'done',
          params: JSON.stringify({ CommandLine: 'vitest run', toolSummary: 'Run unit tests' }),
          result: 'Test suite finished: 12 passed in 1.2s',
        },
        {
          id: 't3',
          name: 'run_command',
          status: 'error',
          params: JSON.stringify({ CommandLine: 'pytest' }),
          result: 'Pytest summary: 2 failed in 0.8s',
        },
        {
          id: 't4',
          name: 'edit_file',
          status: 'done',
          params: JSON.stringify({ Path: '/repo/src/index.ts', Target: 'a\nb', Replacement: 'a\nc\nd' }),
          result: 'updated',
        },
      ],
    };

    render(<ChatMessageRow message={msg} isLast streaming={false} />);

    expect(screen.getByText('src/App.tsx L1-20')).toBeInTheDocument();
    expect(screen.getByText('Run unit tests')).toBeInTheDocument();

    const okBadge = screen.getByText('12 passed');
    expect(okBadge).toHaveAttribute('data-badge-tone', 'ok');

    const errBadge = screen.getByText('2 failed');
    expect(errBadge).toHaveAttribute('data-badge-tone', 'err');

    const neutralBadge = screen.getByText('+2 -1');
    expect(neutralBadge).toHaveAttribute('data-badge-tone', 'neutral');
  });

  it('suppresses completed error-free checklist tool chips while keeping running and errored ones', () => {
    const doneOnly: ChatMessage = {
      id: 'tool-checklist-done',
      role: 'tool',
      content: '',
      tools: [
        {
          id: 'c1',
          name: 'update_steps',
          status: 'done',
          params: JSON.stringify({ steps: [{ title: 'Step 1', status: 'done' }] }),
          result: 'ok',
        },
      ],
    };
    const { container, unmount } = render(<ChatMessageRow message={doneOnly} isLast streaming={false} />);
    expect(container.innerHTML).toBe('');
    unmount();

    // Suppresses only when hasRunHeader is true AND extractStepsFromTool(tool.name, tool.params) !== null.
    const noHeader = render(<ChatMessageRow message={doneOnly} isLast streaming={false} hasRunHeader={false} />);
    expect(screen.getByText('update steps')).toBeInTheDocument();
    noHeader.unmount();

    const invalidChecklist: ChatMessage = {
      id: 'tool-checklist-invalid',
      role: 'tool',
      content: '',
      tools: [
        {
          id: 'c-bad',
          name: 'update_steps',
          status: 'done',
          params: JSON.stringify({ steps: [] }),
          result: 'ok',
        },
      ],
    };
    const invalid = render(<ChatMessageRow message={invalidChecklist} isLast streaming={false} hasRunHeader />);
    expect(screen.getByText('update steps')).toBeInTheDocument();
    invalid.unmount();

    const runningAndError: ChatMessage = {
      id: 'tool-checklist-active',
      role: 'tool',
      content: '',
      tools: [
        {
          id: 'c2',
          name: 'update_steps',
          status: 'running',
          params: JSON.stringify({ steps: [{ title: 'Step 1', status: 'in_progress' }] }),
        },
        {
          id: 'c3',
          name: 'update_steps',
          status: 'error',
          params: JSON.stringify({ steps: [{ title: 'Step 2', status: 'failed' }] }),
          result: 'Failed to update steps',
        },
      ],
    };
    render(<ChatMessageRow message={runningAndError} isLast streaming={false} />);
    expect(screen.getAllByText('update steps')).toHaveLength(2);
  });

  it('groups 3+ consecutive same-category tools into a collapsible phase group and expands to member chips', async () => {
    const user = userEvent.setup();
    const msg: ChatMessage = {
      id: 'tool-phase-group',
      role: 'tool',
      content: '',
      tools: [
        { id: 'e1', name: 'read_file', status: 'done', params: JSON.stringify({ Path: '/repo/src/a.ts' }), result: 'a' },
        { id: 'e2', name: 'read_file', status: 'done', params: JSON.stringify({ Path: '/repo/src/b.ts' }), result: 'b' },
        { id: 'e3', name: 'grep', status: 'error', params: JSON.stringify({ pattern: 'foo', path: '/repo/src' }), result: '0 matches' },
      ],
    };

    const { container } = render(<ChatMessageRow message={msg} isLast streaming={false} />);

    const groupDetails = container.querySelector('details[data-tool-group="explore"]');
    expect(groupDetails).not.toBeNull();
    expect(groupDetails?.hasAttribute('open')).toBe(false);
    expect(screen.getByText('Explored 2 files, 1 search')).toBeInTheDocument();
    expect(groupDetails?.querySelector('summary')?.textContent).toContain('✗');

    await user.click(screen.getByText('Explored 2 files, 1 search'));
    expect(groupDetails?.hasAttribute('open')).toBe(true);
    expect(screen.getAllByText('read file')).toHaveLength(2);
    expect(screen.getByText('grep')).toBeInTheDocument();
    expect(screen.getByText('src/a.ts')).toBeInTheDocument();
    expect(screen.getByText('src/b.ts')).toBeInTheDocument();
    expect(screen.getByText('"foo" in repo/src')).toBeInTheDocument();
  });

  it('keeps rich cards rendered individually when foldSteps is true', () => {
    const msg: ChatMessage = {
      id: 'tool-folded-rich',
      role: 'tool',
      content: '',
      tools: [
        { id: 'r1', name: 'read_file', status: 'done', params: JSON.stringify({ Path: '/repo/src/a.ts' }), result: 'a' },
        { id: 'r2', name: 'read_file', status: 'done', params: JSON.stringify({ Path: '/repo/src/b.ts' }), result: 'b' },
        {
          id: 'r3',
          name: 'read_file',
          status: 'done',
          params: JSON.stringify({ Path: '/repo/src/c.ts' }),
          result: 'c',
          card: { id: 'card-1', title: 'Visible Card', blocks: [{ type: 'text', text: 'Card body' }] },
        },
      ],
    };

    const { container } = render(<ChatMessageRow message={msg} isLast streaming={false} foldSteps />);
    expect(container.querySelector('details[data-tool-group]')).toBeNull();
    expect(screen.getByText('Visible Card')).toBeInTheDocument();
    expect(screen.queryByText('read file')).not.toBeInTheDocument();
  });

  it('SessionContext.appendThinkingDelta flushes buffered words first so thinking and words never interleave', () => {
    vi.useFakeTimers();
    const { result } = renderHook(() => useSession(), { wrapper });

    act(() => {
      result.current.addMessage('user', 'Check');
      result.current.appendToLastMessage('Part 1');
      result.current.appendToLastMessage(' Part 2');
      result.current.appendThinkingDelta('Reasoning note');
    });

    expect(result.current.messages).toHaveLength(2);
    expect(result.current.messages[1]).toMatchObject({
      role: 'assistant',
      content: 'Part 1 Part 2',
      thinking: 'Reasoning note',
    });

    act(() => {
      vi.advanceTimersByTime(STREAM_FLUSH_MS * 2);
    });
    expect(result.current.messages[1].content).toBe('Part 1 Part 2');
  });

  it('keeps literal <think> tags visible in separated thinkingStream rows and flips thinkingStream to done on answer text', async () => {
    vi.useFakeTimers();
    const { result } = renderHook(() => useSession(), { wrapper });

    act(() => {
      result.current.addMessage('user', 'Explain tags');
      result.current.appendThinkingDelta('Planning answer');
    });
    expect(result.current.messages[1]).toMatchObject({
      thinking: 'Planning answer',
      thinkingStream: 'live',
      thinkingBlocks: 1,
    });

    act(() => {
      result.current.appendToLastMessage('Use <think> literally.');
      vi.advanceTimersByTime(STREAM_FLUSH_MS * 2);
    });
    expect(result.current.messages[1]).toMatchObject({
      content: 'Use <think> literally.',
      thinkingStream: 'done',
      thinkingBlocks: 1,
    });

    vi.useRealTimers();
    render(<ChatMessageRow message={result.current.messages[1]} isLast streaming />);
    expect(screen.queryByRole('button', { name: /Thinking/i })).not.toBeInTheDocument();
    await waitFor(() => {
      expect(screen.getByText('Use <think> literally.')).toBeInTheDocument();
    });
  });

  it('folds inline <think> tags when a saved legacy row has plain: false', async () => {
    const legacySaved: ChatMessage = {
      id: 'legacy-saved',
      role: 'assistant',
      content: '<think>**Check plan**\nInternal hidden detail</think>\nClean visible reply.',
      plain: false,
      closed: true,
    };
    const { container } = render(<ChatMessageRow message={legacySaved} isLast streaming={false} />);
    expect(screen.queryByText(/Internal hidden detail/)).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: /Thought it through/i })).toBeInTheDocument();
    await waitFor(() => {
      expect(screen.getByText('Clean visible reply.')).toBeInTheDocument();
    });
    expect(container.querySelector('[data-reply-source]')?.textContent).not.toContain('<think>');
  });
});
