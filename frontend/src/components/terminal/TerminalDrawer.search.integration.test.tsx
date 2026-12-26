import { describe, expect, it, vi, beforeEach, afterEach } from 'vitest';
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { TerminalDrawer } from './TerminalDrawer';

const api = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn(), put: vi.fn(), patch: vi.fn(), delete: vi.fn() }));

interface FakeTerminalInstance {
  focus: ReturnType<typeof vi.fn>;
  clearSelection: ReturnType<typeof vi.fn>;
  fireSelection: (text: string) => void;
  selection: string;
}

const xtermRuntime = vi.hoisted(() => ({
  instances: [] as FakeTerminalInstance[],
  searchResult: true,
  findNextCalls: 0,
}));

vi.mock('@/lib/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/api')>()),
  api,
}));

vi.mock('@xterm/xterm', () => ({
  Terminal: vi.fn().mockImplementation(() => {
    const selectionListeners: Array<() => void> = [];
    const inst: FakeTerminalInstance = {
      focus: vi.fn(),
      clearSelection: vi.fn(() => {
        inst.selection = '';
        selectionListeners.forEach((fn) => fn());
      }),
      fireSelection: (text: string) => {
        inst.selection = text;
        selectionListeners.forEach((fn) => fn());
      },
      selection: '',
    };
    xtermRuntime.instances.push(inst);
    return {
      _inst: inst,
      loadAddon: vi.fn((addon: { _attach?: (i: FakeTerminalInstance) => void }) => {
        addon._attach?.(inst);
      }),
      open: vi.fn(),
      attachCustomKeyEventHandler: vi.fn(),
      onData: vi.fn(() => ({ dispose: vi.fn() })),
      onSelectionChange: vi.fn((fn: () => void) => {
        selectionListeners.push(fn);
        return { dispose: vi.fn() };
      }),
      onResize: vi.fn(() => ({ dispose: vi.fn() })),
      focus: inst.focus,
      getSelection: vi.fn(() => inst.selection),
      hasSelection: vi.fn(() => Boolean(inst.selection)),
      clearSelection: inst.clearSelection,
      reset: vi.fn(),
      write: vi.fn((_data: string, cb?: () => void) => { cb?.(); }),
      dispose: vi.fn(),
      options: {},
      cols: 80,
      rows: 24,
    };
  }),
}));

vi.mock('@xterm/addon-fit', () => ({
  FitAddon: vi.fn().mockImplementation(() => ({
    fit: vi.fn(),
    dispose: vi.fn(),
  })),
}));

vi.mock('@xterm/addon-search', () => ({
  SearchAddon: vi.fn().mockImplementation(() => {
    let attached: FakeTerminalInstance | null = null;
    return {
      _attach(inst: FakeTerminalInstance) { attached = inst; },
      findNext: vi.fn((query: string) => {
        xtermRuntime.findNextCalls += 1;
        if (xtermRuntime.searchResult) attached?.fireSelection(query);
        return xtermRuntime.searchResult;
      }),
      findPrevious: vi.fn((query: string) => {
        if (xtermRuntime.searchResult) attached?.fireSelection(query);
        return xtermRuntime.searchResult;
      }),
      clearDecorations: vi.fn(),
      dispose: vi.fn(),
    };
  }),
}));

class FakeResizeObserver {
  observe = vi.fn();
  disconnect = vi.fn();
  unobserve = vi.fn();
}

class FakeWebSocket {
  static OPEN = 1;
  static instances: FakeWebSocket[] = [];
  readyState = 1;
  send = vi.fn();
  close = vi.fn();
  onopen: (() => void) | null = null;
  onmessage: ((event: { data: string }) => void) | null = null;
  onclose: ((event: { code: number }) => void) | null = null;
  constructor() {
    FakeWebSocket.instances.push(this);
  }
}

const place = () => ({
  id: 'sandbox', kind: 'sandbox', label: "Ada's sandbox", available: true, reason: '',
  folders: [{ path: '/home/agent/work/ada', name: 'ada' }],
});

const term = (over: Record<string, unknown> = {}) => ({
  id: 't1', chat: 's1', place: 'sandbox', place_label: "Ada's sandbox", title: 'bash', cwd: '/home/agent/work/ada',
  created: 1, running: true, exit_code: null, ...over,
});

let rafQueue: FrameRequestCallback[] = [];

beforeEach(() => {
  Object.values(api).forEach((fn) => fn.mockReset());
  xtermRuntime.instances = [];
  xtermRuntime.searchResult = true;
  xtermRuntime.findNextCalls = 0;
  FakeWebSocket.instances = [];
  rafQueue = [];
  vi.stubGlobal('ResizeObserver', FakeResizeObserver);
  vi.stubGlobal('WebSocket', FakeWebSocket);
  vi.stubGlobal('requestAnimationFrame', vi.fn((cb: FrameRequestCallback) => {
    rafQueue.push(cb);
    return rafQueue.length;
  }));
  vi.stubGlobal('cancelAnimationFrame', vi.fn());
  api.get.mockImplementation(async (url: string) => {
    if (url === '/terminals/places') return { data: { places: [place()], default: 'sandbox' } };
    if (url === '/terminals') {
      return { data: { terminals: [term({ id: 't1', title: 'bash-1' }), term({ id: 't2', title: 'bash-2' })], jobs: [] } };
    }
    throw new Error(url);
  });
  api.post.mockResolvedValue({ data: { path: 'terminals/socket?ticket=x' } });
});

afterEach(() => {
  vi.useRealTimers();
  cleanup();
  vi.unstubAllGlobals();
});

describe('TerminalDrawer + XtermView focus and selection integration', () => {
  it('does not steal focus on tab switch while find bar is open, suppresses Ask/Copy during search, and clears selection on tab switch', async () => {
    render(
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

    expect(await screen.findByRole('tab', { selected: true })).toHaveTextContent('bash-2');
    await waitFor(() => {
      expect(xtermRuntime.instances).toHaveLength(2);
      expect(rafQueue.length).toBeGreaterThan(0);
    });
    act(() => { rafQueue.splice(0).forEach((cb) => cb(0)); });

    // Initial visible tab (t2 = instances[1]) gets focus when find bar is closed.
    expect(xtermRuntime.instances[1].focus).toHaveBeenCalledTimes(1);
    xtermRuntime.instances[0].focus.mockClear();
    xtermRuntime.instances[1].focus.mockClear();

    // User manually selects text on tab 2: Ask/Copy popup appears.
    act(() => { xtermRuntime.instances[1].fireSelection('manual output line'); });
    expect(screen.getByRole('button', { name: 'Ask Ada' })).toBeInTheDocument();

    // Switching to tab 1 clears tab 2's selection so Ask/Copy does not leak.
    fireEvent.click(screen.getByRole('tab', { name: /bash-1/ }));
    expect(screen.queryByRole('button', { name: 'Ask Ada' })).not.toBeInTheDocument();
    act(() => { rafQueue.splice(0).forEach((cb) => cb(0)); });
    expect(xtermRuntime.instances[0].focus).toHaveBeenCalledTimes(1);
    xtermRuntime.instances[0].focus.mockClear();
    xtermRuntime.instances[1].focus.mockClear();

    // Open find bar and search: SearchAddon fires onSelectionChange via xterm.select(),
    // but Ask/Copy must NOT appear.
    fireEvent.click(screen.getByRole('button', { name: 'Find in terminal' }));
    const input = screen.getByRole('textbox', { name: 'Search terminal' });
    expect(document.activeElement).toBe(input);

    // Deliver initial terminal output so XtermView marks itself ready for search.
    await act(async () => { await Promise.resolve(); });
    act(() => {
      FakeWebSocket.instances.forEach((ws) => {
        ws.onmessage?.({ data: JSON.stringify({ t: 'hello', d: 'needle output\r\n' }) });
      });
    });

    vi.useFakeTimers();
    fireEvent.change(input, { target: { value: 'needle' } });
    act(() => { vi.advanceTimersByTime(120); });
    vi.useRealTimers();
    expect(xtermRuntime.findNextCalls).toBeGreaterThan(0);
    expect(screen.queryByRole('button', { name: 'Ask Ada' })).not.toBeInTheDocument();

    // Switch back to tab 2 while find bar is open: tab 2 must NOT steal focus!
    fireEvent.click(screen.getByRole('tab', { name: /bash-2/ }));
    act(() => { rafQueue.splice(0).forEach((cb) => cb(0)); });
    expect(xtermRuntime.instances[1].focus).not.toHaveBeenCalled();
    expect(screen.queryByRole('button', { name: 'Ask Ada' })).not.toBeInTheDocument();
  });
});
