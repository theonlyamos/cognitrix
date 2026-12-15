import { forwardRef, useImperativeHandle } from 'react';
import { describe, expect, it, vi, beforeEach } from 'vitest';
import { act, render, screen, fireEvent, waitFor } from '@testing-library/react';
import { TerminalDrawer } from './TerminalDrawer';

const api = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn(), put: vi.fn(), patch: vi.fn(), delete: vi.fn() }));
const xterm = vi.hoisted(() => ({ props: [] as Array<Record<string, unknown>>, sent: [] as string[] }));

vi.mock('@/lib/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/api')>()),
  api,
}));

// xterm.js needs a real canvas: stand in for the terminal view.
vi.mock('./XtermView', () => ({
  XtermView: forwardRef(function FakeXterm(props: Record<string, unknown>, ref) {
    xterm.props.push(props);
    useImperativeHandle(ref, () => ({
      send: (d: string) => xterm.sent.push(d), focus: () => undefined, selection: () => '', clearSelection: () => undefined,
      findNext: () => false, findPrevious: () => false, clearSearch: () => undefined,
    }));
    return <div data-testid={props.readOnly ? 'job-view' : 'term-view'} data-visible={String(props.visible)} />;
  }),
}));

const place = (over: Record<string, unknown> = {}) => ({
  id: 'sandbox', kind: 'sandbox', label: "Ada's sandbox", available: true, reason: '',
  folders: [{ path: '/home/agent/work/ada', name: 'ada' }, { path: '/home/agent', name: 'Home' }], ...over,
});
const term = (over: Record<string, unknown> = {}) => ({
  id: 't1', chat: 's1', place: 'sandbox', place_label: "Ada's sandbox", title: 'bash', cwd: '/home/agent/work/ada',
  created: 1, running: true, exit_code: null, ...over,
});
const job = { key: 'local:shell_1', title: 'npm run dev', agent: 'Ada', running: true, status: 'running', started: 2, cwd: '/x', place: 'this_pc' };

function routes(list: { terminals: unknown[]; jobs: unknown[] }, places = [place()]) {
  api.get.mockImplementation(async (url: string) => {
    if (url === '/terminals/places') return { data: { places, default: places.find((p) => p.available)?.id ?? null } };
    if (url === '/terminals') return { data: list };
    throw new Error(url);
  });
  api.post.mockImplementation(async (url: string) => {
    if (url === '/terminals') return { data: term({ id: 'new1' }) };
    return { data: { path: 'terminals/socket?ticket=x' } };
  });
  api.delete.mockResolvedValue({ data: {} });
}

const show = (over: Partial<Parameters<typeof TerminalDrawer>[0]> = {}) => render(
  <div data-chat-column>
    <TerminalDrawer sessionId="s1" agentId="a1" agentName="Ada" onClose={vi.fn()} onAsk={vi.fn()} maximized={false}
      onMaximize={vi.fn()} {...over} />
  </div>,
);

beforeEach(() => {
  Object.values(api).forEach((fn) => fn.mockReset());
  xterm.props = [];
  xterm.sent = [];
});

describe('TerminalDrawer', () => {
  it('opens a terminal where the chat works when there is none yet', async () => {
    routes({ terminals: [], jobs: [job] });
    show();
    await waitFor(() => expect(api.post).toHaveBeenCalledWith('/terminals', expect.objectContaining({
      session_id: 's1', agent_id: 'a1', place: 'sandbox', folder: '/home/agent/work/ada',
    }), expect.anything()));
    expect(await screen.findByRole('tab', { selected: true })).toHaveTextContent('bash');
    // The agent's command is still there, beside it.
    expect(screen.getByText('Ada · npm run dev')).toBeInTheDocument();
  });

  it('reopens the chat\'s terminals and shows agents\' commands as live tabs', async () => {
    routes({ terminals: [term()], jobs: [job] });
    show();
    expect(await screen.findByText('Ada · npm run dev')).toBeInTheDocument();
    expect(screen.getByText('LIVE')).toBeInTheDocument();
    expect(api.post.mock.calls.filter(([url]) => url === '/terminals')).toEqual([]);
    // A live tab connects only once it is opened.
    expect(screen.queryByTestId('job-view')).not.toBeInTheDocument();

    fireEvent.click(screen.getByText('Ada · npm run dev'));
    expect(await screen.findByTestId('job-view')).toBeInTheDocument();
    fireEvent.click(await screen.findByRole('button', { name: /Stop/ }));
    await waitFor(() => expect(api.post).toHaveBeenCalledWith('/terminals/jobs/stop', { session_id: 's1', key: 'local:shell_1' }));
  });

  it('sends selected output to the agent as a quote', async () => {
    routes({ terminals: [term()], jobs: [] });
    const onAsk = vi.fn();
    show({ onAsk });
    await screen.findByRole('tab', { selected: true });
    const view = xterm.props[xterm.props.length - 1] as { onSelection: (t: string) => void };
    act(() => view.onSelection('Error: port 3000 in use'));
    fireEvent.click(await screen.findByRole('button', { name: 'Ask Ada' }));
    expect(onAsk).toHaveBeenCalledWith("Terminal output (Ada's sandbox, ada):\nError: port 3000 in use");
  });

  it('closes a terminal tab on the server', async () => {
    routes({ terminals: [term()], jobs: [] });
    show();
    fireEvent.click(await screen.findByRole('button', { name: 'Close bash' }));
    await waitFor(() => expect(api.delete).toHaveBeenCalledWith('/terminals/t1', expect.anything()));
  });

  it('says why when no place can run a terminal', async () => {
    routes({ terminals: [], jobs: [] }, [place({ available: false, reason: "Terminals on Fly computers aren't supported yet." })]);
    show();
    expect(await screen.findByText("Terminals on Fly computers aren't supported yet.")).toBeInTheDocument();
    expect(api.post.mock.calls.filter(([url]) => url === '/terminals')).toEqual([]);
  });

  it('never opens another shell when the list could not be read', async () => {
    routes({ terminals: [], jobs: [] });
    const ok = api.get.getMockImplementation()!;
    api.get.mockImplementation(async (url: string, ...rest: unknown[]) => {
      if (url === '/terminals') throw new Error('offline');
      return ok(url, ...rest);
    });
    show();
    expect(await screen.findByText("Couldn't load this chat's terminals. Trying again…", undefined, { timeout: 8000 }))
      .toBeInTheDocument();
    expect(api.post.mock.calls.filter(([url]) => url === '/terminals')).toEqual([]);
  }, 10000);

  it('keeps a draft chat\'s terminal when the chat is saved', async () => {
    routes({ terminals: [], jobs: [] });
    const draft = { key: 'draftkey01', computer: 'dev1', folders: null, run_in_sandbox: null, project_id: null };
    const { rerender } = show({ sessionId: null, draft });
    await waitFor(() => expect(api.post).toHaveBeenCalledWith('/terminals', expect.objectContaining({
      session_id: null, draft,
    }), expect.anything()));
    expect(api.get).toHaveBeenCalledWith('/terminals/places', expect.objectContaining({
      params: expect.objectContaining({ draft: JSON.stringify(draft) }),
    }));
    const opened = api.post.mock.calls.filter(([url]) => url === '/terminals').length;
    // The first message saved the chat: same drawer, its terminals move over, nothing new opens.
    rerender(
      <div data-chat-column>
        <TerminalDrawer sessionId="s9" draft={null} agentId="a1" agentName="Ada" onClose={vi.fn()} onAsk={vi.fn()}
          maximized={false} onMaximize={vi.fn()} />
      </div>,
    );
    await waitFor(() => expect(api.post).toHaveBeenCalledWith('/terminals/adopt', { draft_key: 'draftkey01', session_id: 's9' }));
    await waitFor(() => expect(api.get).toHaveBeenCalledWith('/terminals', expect.objectContaining({
      params: expect.objectContaining({ session_id: 's9' }),
    })));
    expect(api.post.mock.calls.filter(([url]) => url === '/terminals').length).toBe(opened);
  });

  it('opens the place and folder menus below the toolbar (the phone sheet\'s top)', async () => {
    routes({ terminals: [term()], jobs: [] });
    show();
    await screen.findByRole('tab', { selected: true });
    fireEvent.click(screen.getByTitle('Where new terminals open'));
    expect(screen.getByRole('menu').className).toContain('top-full');
    expect(screen.getByRole('menu').className).not.toContain('bottom-full');
    // The folder pick is there on phones too.
    expect(screen.getByTitle('/home/agent/work/ada').className).not.toContain('hidden');
  });

  it('sends the phone key row\'s keys to the open terminal', async () => {
    routes({ terminals: [term()], jobs: [] });
    show();
    await screen.findByRole('tab', { selected: true });
    fireEvent.click(screen.getByRole('button', { name: 'Esc' }));
    fireEvent.click(screen.getByRole('button', { name: '↑' }));
    expect(xterm.sent).toEqual(['\x1b', '\x1b[A']);
  });
});
