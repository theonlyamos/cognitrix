import { forwardRef, useImperativeHandle, useRef } from 'react';
import { describe, expect, it, vi, beforeEach, afterEach } from 'vitest';
import { act, render, screen, fireEvent } from '@testing-library/react';
import { TerminalDrawer } from './TerminalDrawer';

const api = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn(), put: vi.fn(), patch: vi.fn(), delete: vi.fn() }));

interface MockHandle {
  send: ReturnType<typeof vi.fn>;
  focus: ReturnType<typeof vi.fn>;
  selection: ReturnType<typeof vi.fn>;
  clearSelection: ReturnType<typeof vi.fn>;
  findNext: ReturnType<typeof vi.fn>;
  findPrevious: ReturnType<typeof vi.fn>;
  clearSearch: ReturnType<typeof vi.fn>;
  ready: ReturnType<typeof vi.fn>;
}

const xterm = vi.hoisted(() => ({
  props: [] as Array<Record<string, unknown>>,
  handles: [] as MockHandle[],
  nextResult: true,
  ready: true,
}));

vi.mock('@/lib/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/api')>()),
  api,
}));

vi.mock('./XtermView', () => ({
  XtermView: forwardRef(function FakeXterm(props: Record<string, unknown>, ref) {
    xterm.props.push(props);
    const handleRef = useRef<MockHandle | null>(null);
    if (!handleRef.current) {
      handleRef.current = {
        send: vi.fn(),
        focus: vi.fn(),
        selection: vi.fn(() => ''),
        clearSelection: vi.fn(),
        findNext: vi.fn(() => xterm.nextResult),
        findPrevious: vi.fn(() => xterm.nextResult),
        clearSearch: vi.fn(),
        ready: vi.fn(() => xterm.ready),
      };
      xterm.handles.push(handleRef.current);
    }
    const handle = handleRef.current;
    useImperativeHandle(ref, () => handle, [handle]);
    return (
      <div
        data-testid={props.readOnly ? 'job-view' : 'term-view'}
        data-visible={String(props.visible)}
        data-autofocus={String(props.autoFocus)}
      />
    );
  }),
}));

const place = (over: Record<string, unknown> = {}) => ({
  id: 'sandbox', kind: 'sandbox', label: "Ada's sandbox", available: true, reason: '',
  folders: [{ path: '/home/agent/work/ada', name: 'ada' }], ...over,
});

const term = (over: Record<string, unknown> = {}) => ({
  id: 't1', chat: 's1', place: 'sandbox', place_label: "Ada's sandbox", title: 'bash', cwd: '/home/agent/work/ada',
  created: 1, running: true, exit_code: null, ...over,
});

const job = (over: Record<string, unknown> = {}) => ({
  key: 'local:shell_1', title: 'npm run dev', agent: 'Ada', running: true, status: 'running', started: 2, cwd: '/x', place: 'this_pc', ...over,
});

function routes(terminals = [term()], jobs: Array<Record<string, unknown>> = []) {
  api.get.mockImplementation(async (url: string) => {
    if (url === '/terminals/places') return { data: { places: [place()], default: 'sandbox' } };
    if (url === '/terminals') return { data: { terminals, jobs } };
    throw new Error(url);
  });
  api.post.mockResolvedValue({ data: { path: 'terminals/socket?ticket=x' } });
  api.delete.mockResolvedValue({ data: {} });
}

const show = () => render(
  <div data-chat-column>
    <TerminalDrawer
      sessionId="s1"
      agentId="a1"
      agentName="Ada"
      onClose={vi.fn()}
      onAsk={vi.fn()}
      maximized={false}
      onMaximize={vi.fn()}
    />
  </div>,
);

beforeEach(() => {
  Object.values(api).forEach((fn) => fn.mockReset());
  xterm.props = [];
  xterm.handles = [];
  xterm.nextResult = true;
  xterm.ready = true;
});

afterEach(() => {
  vi.useRealTimers();
});

describe('TerminalDrawer search', () => {
  it('opens the find bar via the toolbar button, exposes search/status landmarks, and closes via Escape from any control', async () => {
    routes();
    show();
    await screen.findByRole('tab', { selected: true });

    const btn = screen.getByRole('button', { name: 'Find in terminal' });
    expect(btn).toHaveAttribute('title', 'Find in terminal (Ctrl+Shift+F / ⌘F)');
    fireEvent.click(btn);

    const searchRegion = screen.getByRole('search', { name: 'Find in terminal' });
    expect(searchRegion).toBeInTheDocument();
    const statusRegion = screen.getByRole('status');
    expect(statusRegion).toBeInTheDocument();
    expect(statusRegion).toHaveTextContent('');

    const input = screen.getByRole('textbox', { name: 'Search terminal' });
    expect(input).toBeInTheDocument();
    expect(document.activeElement).toBe(input);

    // Escape from a button inside the find bar (not just the input) closes it.
    const caseBtn = screen.getByRole('button', { name: 'Match case' });
    caseBtn.focus();
    fireEvent.keyDown(caseBtn, { key: 'Escape' });
    expect(screen.queryByRole('textbox', { name: 'Search terminal' })).not.toBeInTheDocument();
    expect(xterm.handles[0].clearSearch).toHaveBeenCalledTimes(1);
    expect(xterm.handles[0].focus).toHaveBeenCalledTimes(1);
  });

  it('opens via Cmd+F, Ctrl+Shift+F, and XtermView onFindKey, but ignores plain Ctrl+F', async () => {
    routes();
    show();
    const tab = await screen.findByRole('tab', { selected: true });

    // Plain Ctrl+F should NOT open the find bar (shell readline forward-char).
    fireEvent.keyDown(tab, { key: 'f', ctrlKey: true });
    expect(screen.queryByRole('textbox', { name: 'Search terminal' })).not.toBeInTheDocument();

    // Ctrl+Shift+F on the drawer/tab opens it.
    fireEvent.keyDown(tab, { key: 'F', ctrlKey: true, shiftKey: true });
    expect(screen.getByRole('textbox', { name: 'Search terminal' })).toBeInTheDocument();

    // Close and reopen via Cmd+F.
    fireEvent.click(screen.getByRole('button', { name: 'Close find bar' }));
    expect(screen.queryByRole('textbox', { name: 'Search terminal' })).not.toBeInTheDocument();

    fireEvent.keyDown(tab, { key: 'f', metaKey: true });
    expect(screen.getByRole('textbox', { name: 'Search terminal' })).toBeInTheDocument();

    // Close and reopen via XtermView's onFindKey callback.
    fireEvent.click(screen.getByRole('button', { name: 'Close find bar' }));
    const latestProps = xterm.props[xterm.props.length - 1] as { onFindKey?: () => void };
    act(() => latestProps.onFindKey?.());
    expect(screen.getByRole('textbox', { name: 'Search terminal' })).toBeInTheDocument();
  });

  it('debounces incremental search on typing (~120 ms), shows No matches when false, and clears immediately when emptied', async () => {
    routes();
    show();
    await screen.findByRole('tab', { selected: true });
    vi.useFakeTimers();

    fireEvent.click(screen.getByRole('button', { name: 'Find in terminal' }));
    const input = screen.getByRole('textbox', { name: 'Search terminal' });

    xterm.nextResult = true;
    fireEvent.change(input, { target: { value: 'e' } });
    fireEvent.change(input, { target: { value: 'er' } });
    fireEvent.change(input, { target: { value: 'err' } });
    expect(xterm.handles[0].findNext).not.toHaveBeenCalled();

    act(() => { vi.advanceTimersByTime(120); });
    expect(xterm.handles[0].findNext).toHaveBeenCalledTimes(1);
    expect(xterm.handles[0].findNext).toHaveBeenCalledWith('err', { caseSensitive: false, incremental: true });
    expect(screen.getByRole('status')).toHaveTextContent('Match found');

    xterm.nextResult = false;
    fireEvent.change(input, { target: { value: 'error404' } });
    act(() => { vi.advanceTimersByTime(120); });
    expect(xterm.handles[0].findNext).toHaveBeenLastCalledWith('error404', { caseSensitive: false, incremental: true });
    expect(screen.getByRole('status')).toHaveTextContent('No matches');

    fireEvent.change(input, { target: { value: '' } });
    expect(xterm.handles[0].clearSearch).toHaveBeenCalled();
    expect(screen.getByRole('status')).toHaveTextContent(/^$/);
  });

  it('calls findNext on Enter / Next button and findPrevious on Shift+Enter / Prev button, cancelling pending debounce', async () => {
    routes();
    show();
    await screen.findByRole('tab', { selected: true });
    vi.useFakeTimers();

    fireEvent.click(screen.getByRole('button', { name: 'Find in terminal' }));
    const input = screen.getByRole('textbox', { name: 'Search terminal' });
    fireEvent.change(input, { target: { value: 'warn' } });
    expect(xterm.handles[0].findNext).not.toHaveBeenCalled();

    // Pressing Enter immediately runs findNext and cancels the pending debounced call.
    fireEvent.keyDown(input, { key: 'Enter' });
    expect(xterm.handles[0].findNext).toHaveBeenCalledTimes(1);
    expect(xterm.handles[0].findNext).toHaveBeenCalledWith('warn', { caseSensitive: false });
    act(() => { vi.advanceTimersByTime(200); });
    expect(xterm.handles[0].findNext).toHaveBeenCalledTimes(1);

    fireEvent.keyDown(input, { key: 'Enter', shiftKey: true });
    expect(xterm.handles[0].findPrevious).toHaveBeenCalledWith('warn', { caseSensitive: false });

    fireEvent.click(screen.getByRole('button', { name: 'Next match' }));
    expect(xterm.handles[0].findNext).toHaveBeenCalledTimes(2);

    fireEvent.click(screen.getByRole('button', { name: 'Previous match' }));
    expect(xterm.handles[0].findPrevious).toHaveBeenCalledTimes(2);
  });

  it('toggles case sensitivity and re-runs search with caseSensitive: true', async () => {
    routes();
    show();
    await screen.findByRole('tab', { selected: true });

    fireEvent.click(screen.getByRole('button', { name: 'Find in terminal' }));
    const input = screen.getByRole('textbox', { name: 'Search terminal' });
    const caseBtn = screen.getByRole('button', { name: 'Match case' });

    expect(caseBtn).toHaveAttribute('aria-pressed', 'false');
    fireEvent.change(input, { target: { value: 'Error' } });
    xterm.handles[0].findNext.mockClear();

    fireEvent.click(caseBtn);
    expect(caseBtn).toHaveAttribute('aria-pressed', 'true');
    expect(xterm.handles[0].findNext).toHaveBeenCalledWith('Error', { caseSensitive: true, incremental: true });

    fireEvent.keyDown(input, { key: 'Enter' });
    expect(xterm.handles[0].findNext).toHaveBeenCalledWith('Error', { caseSensitive: true });
  });

  it('preserves and selects existing query on reopen', async () => {
    routes();
    show();
    await screen.findByRole('tab', { selected: true });

    fireEvent.click(screen.getByRole('button', { name: 'Find in terminal' }));
    const input = screen.getByRole('textbox', { name: 'Search terminal' }) as HTMLInputElement;
    fireEvent.change(input, { target: { value: 'hello' } });
    fireEvent.keyDown(input, { key: 'Escape' });

    fireEvent.click(screen.getByRole('button', { name: 'Find in terminal' }));
    const reopened = screen.getByRole('textbox', { name: 'Search terminal' }) as HTMLInputElement;
    expect(reopened.value).toBe('hello');
    expect(reopened.selectionStart).toBe(0);
    expect(reopened.selectionEnd).toBe(5);
  });

  it('clears search and selection on the old tab, disables autoFocus while find is open, and re-runs search on the new tab', async () => {
    routes([term({ id: 't1', title: 'bash-1' }), term({ id: 't2', title: 'bash-2' })]);
    show();
    expect(await screen.findByRole('tab', { selected: true })).toHaveTextContent('bash-2');

    // Before find is open, autoFocus is true.
    expect(screen.getAllByTestId('term-view')[1]).toHaveAttribute('data-autofocus', 'true');

    fireEvent.click(screen.getByRole('button', { name: 'Find in terminal' }));
    expect(screen.getAllByTestId('term-view')[1]).toHaveAttribute('data-autofocus', 'false');

    const input = screen.getByRole('textbox', { name: 'Search terminal' });
    vi.useFakeTimers();
    fireEvent.change(input, { target: { value: 'needle' } });
    act(() => { vi.advanceTimersByTime(120); });
    expect(xterm.handles[1].findNext).toHaveBeenCalledWith('needle', { caseSensitive: false, incremental: true });

    xterm.handles[0].findNext.mockClear();
    xterm.handles[1].clearSearch.mockClear();
    xterm.handles[1].clearSelection.mockClear();

    fireEvent.click(screen.getByRole('tab', { name: /bash-1/ }));
    expect(xterm.handles[1].clearSearch).toHaveBeenCalledTimes(1);
    expect(xterm.handles[1].clearSelection).toHaveBeenCalledTimes(1);
    expect(xterm.handles[0].findNext).toHaveBeenCalledWith('needle', { caseSensitive: false, incremental: true });
    expect(screen.getAllByTestId('term-view')[0]).toHaveAttribute('data-autofocus', 'false');
  });

  it('does not show false No matches when switching to an unvisited lazy job tab and re-runs search once mounted', async () => {
    routes([term({ id: 't1', title: 'bash-1' })], [job()]);
    show();
    await screen.findByRole('tab', { selected: true });

    fireEvent.click(screen.getByRole('button', { name: 'Find in terminal' }));
    const input = screen.getByRole('textbox', { name: 'Search terminal' });
    vi.useFakeTimers();
    fireEvent.change(input, { target: { value: 'server ready' } });
    act(() => { vi.advanceTimersByTime(120); });
    vi.useRealTimers();

    // Job view has not been mounted yet.
    expect(screen.queryByTestId('job-view')).not.toBeInTheDocument();

    xterm.nextResult = true;
    fireEvent.click(screen.getByRole('tab', { name: /Ada · npm run dev/ }));

    expect(await screen.findByTestId('job-view')).toBeInTheDocument();
    // Handles[0] is t1, handles[1] is the newly mounted job view.
    expect(xterm.handles).toHaveLength(2);
    expect(xterm.handles[1].findNext).toHaveBeenCalledWith('server ready', { caseSensitive: false, incremental: true });
    expect(screen.getByRole('status')).not.toHaveTextContent('No matches');
  });

  it('waits for a lazy job tab first output before searching it, then announces the match', async () => {
    routes([term({ id: 't1', title: 'bash-1' })], [job()]);
    show();
    await screen.findByRole('tab', { selected: true });
    fireEvent.click(screen.getByRole('button', { name: 'Find in terminal' }));
    fireEvent.change(screen.getByRole('textbox', { name: 'Search terminal' }), { target: { value: 'ready' } });
    fireEvent.keyDown(screen.getByRole('textbox', { name: 'Search terminal' }), { key: 'Enter' });
    expect(screen.getByRole('status')).toHaveTextContent('Match found');

    // The job's socket hasn't written anything yet: no verdict, no search.
    xterm.ready = false;
    xterm.nextResult = false;
    fireEvent.click(screen.getByRole('tab', { name: /Ada · npm run dev/ }));
    await screen.findByTestId('job-view');
    expect(xterm.handles[1].findNext).not.toHaveBeenCalled();
    expect(screen.getByRole('status')).not.toHaveTextContent('No matches');

    // Output arrives: the search runs then.
    xterm.ready = true;
    xterm.nextResult = true;
    const jobProps = xterm.props.filter((p) => p.readOnly).slice(-1)[0];
    act(() => { (jobProps.onReady as () => void)(); });
    expect(xterm.handles[1].findNext).toHaveBeenCalledWith('ready', { caseSensitive: false, incremental: true });
    expect(screen.getByRole('status')).toHaveTextContent('Match found');
  });

  it('clears the find bar and active tab when the last terminal tab closes', async () => {
    routes([term({ id: 't1', title: 'bash-1' })], []);
    show();
    await screen.findByRole('tab', { selected: true });
    fireEvent.click(screen.getByRole('button', { name: 'Find in terminal' }));
    xterm.nextResult = false;
    fireEvent.change(screen.getByRole('textbox', { name: 'Search terminal' }), { target: { value: 'zzz' } });
    fireEvent.keyDown(screen.getByRole('textbox', { name: 'Search terminal' }), { key: 'Enter' });
    expect(screen.getByRole('status')).toHaveTextContent('No matches');

    await act(async () => { fireEvent.click(screen.getByRole('button', { name: 'Close bash-1' })); });
    expect(screen.queryByRole('tab')).toBeNull();
    expect(screen.queryByRole('search')).toBeNull();
    expect(screen.queryByText('No matches')).toBeNull();
  });
});
