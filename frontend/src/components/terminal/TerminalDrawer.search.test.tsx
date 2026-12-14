import { forwardRef, useImperativeHandle, useRef } from 'react';
import { describe, expect, it, vi, beforeEach } from 'vitest';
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
}

const xterm = vi.hoisted(() => ({
  props: [] as Array<Record<string, unknown>>,
  handles: [] as MockHandle[],
  nextResult: true,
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
      };
      xterm.handles.push(handleRef.current);
    }
    const handle = handleRef.current;
    useImperativeHandle(ref, () => handle, [handle]);
    return <div data-testid={props.readOnly ? 'job-view' : 'term-view'} data-visible={String(props.visible)} />;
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

function routes(terminals = [term()]) {
  api.get.mockImplementation(async (url: string) => {
    if (url === '/terminals/places') return { data: { places: [place()], default: 'sandbox' } };
    if (url === '/terminals') return { data: { terminals, jobs: [] } };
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
});

describe('TerminalDrawer search', () => {
  it('opens the find bar via the toolbar button and closes via Escape', async () => {
    routes();
    show();
    await screen.findByRole('tab', { selected: true });

    const btn = screen.getByRole('button', { name: 'Find in terminal' });
    expect(btn).toHaveAttribute('title', 'Find in terminal (Ctrl+Shift+F / ⌘F)');
    fireEvent.click(btn);

    const input = screen.getByRole('textbox', { name: 'Search terminal' });
    expect(input).toBeInTheDocument();
    expect(document.activeElement).toBe(input);

    fireEvent.keyDown(input, { key: 'Escape' });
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

  it('runs incremental search on typing, shows No matches when false, and clears when emptied', async () => {
    routes();
    show();
    await screen.findByRole('tab', { selected: true });

    fireEvent.click(screen.getByRole('button', { name: 'Find in terminal' }));
    const input = screen.getByRole('textbox', { name: 'Search terminal' });

    xterm.nextResult = true;
    fireEvent.change(input, { target: { value: 'err' } });
    expect(xterm.handles[0].findNext).toHaveBeenCalledWith('err', { caseSensitive: false, incremental: true });
    expect(screen.queryByText('No matches')).not.toBeInTheDocument();

    xterm.nextResult = false;
    fireEvent.change(input, { target: { value: 'error404' } });
    expect(xterm.handles[0].findNext).toHaveBeenCalledWith('error404', { caseSensitive: false, incremental: true });
    expect(screen.getByText('No matches')).toBeInTheDocument();

    fireEvent.change(input, { target: { value: '' } });
    expect(xterm.handles[0].clearSearch).toHaveBeenCalled();
    expect(screen.queryByText('No matches')).not.toBeInTheDocument();
  });

  it('calls findNext on Enter / Next button and findPrevious on Shift+Enter / Prev button', async () => {
    routes();
    show();
    await screen.findByRole('tab', { selected: true });

    fireEvent.click(screen.getByRole('button', { name: 'Find in terminal' }));
    const input = screen.getByRole('textbox', { name: 'Search terminal' });
    fireEvent.change(input, { target: { value: 'warn' } });
    xterm.handles[0].findNext.mockClear();
    xterm.handles[0].findPrevious.mockClear();

    fireEvent.keyDown(input, { key: 'Enter' });
    expect(xterm.handles[0].findNext).toHaveBeenCalledWith('warn', { caseSensitive: false });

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

  it('clears search on the old tab and re-runs search on the new tab when switching tabs', async () => {
    routes([term({ id: 't1', title: 'bash-1' }), term({ id: 't2', title: 'bash-2' })]);
    show();
    // TerminalDrawer activates the last terminal in the list (t2) initially.
    expect(await screen.findByRole('tab', { selected: true })).toHaveTextContent('bash-2');

    // Note: terms.map renders t1 first (handles[0]) and t2 second (handles[1]).
    fireEvent.click(screen.getByRole('button', { name: 'Find in terminal' }));
    const input = screen.getByRole('textbox', { name: 'Search terminal' });
    fireEvent.change(input, { target: { value: 'needle' } });
    expect(xterm.handles[1].findNext).toHaveBeenCalledWith('needle', { caseSensitive: false, incremental: true });

    xterm.handles[0].findNext.mockClear();
    xterm.handles[1].clearSearch.mockClear();

    fireEvent.click(screen.getByRole('tab', { name: /bash-1/ }));
    expect(xterm.handles[1].clearSearch).toHaveBeenCalledTimes(1);
    expect(xterm.handles[0].findNext).toHaveBeenCalledWith('needle', { caseSensitive: false, incremental: true });
  });
});
