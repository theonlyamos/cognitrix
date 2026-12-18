import { afterEach, describe, expect, it, vi, beforeEach } from 'vitest';
import { act, render, screen, fireEvent, waitFor } from '@testing-library/react';
import { ComputerPanel } from './ComputerPanel';

const lib = vi.hoisted(() => ({
  sandboxStatus: vi.fn(),
  openViewer: vi.fn(),
  takeOver: vi.fn(),
  handBack: vi.fn(),
  resetSandbox: vi.fn(),
  updateSandbox: vi.fn(),
  startTeaching: vi.fn(),
  stopTeaching: vi.fn(),
  teachingStatus: vi.fn(),
  draftTaughtSkill: vi.fn(),
  saveTaughtSkill: vi.fn(),
  wakeSandbox: vi.fn(),
}));
const rfb = vi.hoisted(() => ({
  made: [] as { url: string; password?: string; viewOnly: boolean; disconnect: ReturnType<typeof vi.fn>; dispatchEvent: (e: Event) => boolean }[],
}));

vi.mock('@/lib/sandbox', async (orig) => ({ ...(await orig<typeof import('@/lib/sandbox')>()), ...lib }));
vi.mock('@novnc/novnc/lib/rfb', () => ({
  default: class extends EventTarget {
    viewOnly = true;
    scaleViewport = false;
    background = '';
    disconnect = vi.fn();
    constructor(_el: HTMLElement, public url: string, opts?: { credentials?: { password?: string } }) {
      super();
      rfb.made.push(Object.assign(this, { password: opts?.credentials?.password }));
    }
    focus() {}
  },
}));

function setDocumentHidden(hidden: boolean) {
  Object.defineProperty(document, 'hidden', { configurable: true, value: hidden });
  document.dispatchEvent(new Event('visibilitychange'));
}

const agents = [{ id: 'A1', name: 'Researcher' }, { id: 'b2', name: 'Writer' }];

beforeEach(() => {
  Object.values(lib).forEach((fn) => fn.mockReset());
  rfb.made = [];
  lib.openViewer.mockResolvedValue({ url: 'ws://x/screen?ticket=t', password: 'view' });
  lib.handBack.mockResolvedValue(undefined);
  Object.defineProperty(document, 'hidden', { configurable: true, value: false });
});

afterEach(() => {
  Object.defineProperty(document, 'hidden', { configurable: true, value: false });
  vi.useRealTimers();
});

describe('ComputerPanel', () => {
  it('offers to restart onto a newer version only when one is ready', async () => {
    const desktops = [{ name: 'a1', display: ':1', held_by: null, running: true }];
    lib.sandboxStatus.mockResolvedValue({ enabled: true, running: true, desktops, update_available: true });
    lib.updateSandbox.mockResolvedValue(undefined);
    render(<ComputerPanel agents={agents} onClose={() => {}} />);
    fireEvent.click(await screen.findByRole('button', { name: 'Update' }));
    expect(screen.getByText(/files and logins stay/)).toBeInTheDocument();
    lib.sandboxStatus.mockResolvedValue({ enabled: true, running: true, desktops, update_available: false });
    fireEvent.click(screen.getByRole('button', { name: 'Restart' }));
    await waitFor(() => expect(lib.updateSandbox).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(screen.queryByRole('button', { name: 'Update' })).not.toBeInTheDocument());
    expect(lib.resetSandbox).not.toHaveBeenCalled();
  });

  it('says a hosted computer is asleep and wakes it', async () => {
    lib.sandboxStatus.mockResolvedValue({ enabled: true, running: false, desktops: [], host: 'fly', asleep: true });
    lib.wakeSandbox.mockResolvedValue(undefined);
    render(<ComputerPanel agents={agents} focusAgentId="A1" onClose={() => {}} />);
    expect(await screen.findByText(/asleep because nobody used it/)).toBeInTheDocument();
    lib.sandboxStatus.mockResolvedValue({ enabled: true, running: true, desktops: [{ name: 'a1', display: ':1', held_by: null, running: true }], host: 'fly' });
    fireEvent.click(screen.getByRole('button', { name: 'Wake it now' }));
    await waitFor(() => expect(lib.wakeSandbox).toHaveBeenCalledWith('a1'));
    await waitFor(() => expect(rfb.made.length).toBe(1));
  });

  it('says when a hosted computer is on the tailnet', async () => {
    lib.sandboxStatus.mockResolvedValue({
      enabled: true, running: true, host: 'fly', desktops: [],
      tailnet: { name: 'cognitrix-sandbox-abc', dns: 'cognitrix-sandbox-abc.tail1234.ts.net', online: true },
    });
    render(<ComputerPanel agents={agents} onClose={() => {}} />);
    expect(await screen.findByText('On your tailnet')).toHaveAttribute('title', 'cognitrix-sandbox-abc.tail1234.ts.net');
  });

  it("takes over the desktop an agent asked for, once", async () => {
    lib.sandboxStatus.mockResolvedValue({
      enabled: true, running: true,
      desktops: [{ name: 'a1', display: ':1', held_by: null, running: true }, { name: 'b2', display: ':2', held_by: null, running: true }],
    });
    lib.takeOver.mockResolvedValue('full');
    const started = vi.fn();
    render(<ComputerPanel agents={agents} focusAgentId="A1" takeOverRequest={{ desktop: 'b2', at: 1 }} onTakeOverStarted={started} onClose={() => {}} />);
    await waitFor(() => expect(lib.takeOver).toHaveBeenCalledWith('b2'));
    expect(started).toHaveBeenCalled();
    expect(await screen.findByRole('button', { name: 'Hand back' })).toBeInTheDocument();
    expect(lib.takeOver).toHaveBeenCalledTimes(1);
  });

  it('explains how to turn it on when it is off', async () => {
    lib.sandboxStatus.mockResolvedValue({ enabled: false, running: false, desktops: [] });
    render(<ComputerPanel agents={agents} onClose={() => {}} />);
    expect(await screen.findByText(/sandboxed computer is off/)).toBeInTheDocument();
  });

  it("shows each agent's desktop, view-only, and takes over and hands back", async () => {
    lib.sandboxStatus.mockResolvedValue({
      enabled: true, running: true,
      desktops: [{ name: 'a1', display: ':1', held_by: null, running: true }, { name: 'b2', display: ':2', held_by: null, running: true }],
    });
    lib.takeOver.mockResolvedValue('full');
    render(<ComputerPanel agents={agents} focusAgentId="b2" onClose={() => {}} />);
    expect(await screen.findByRole('tab', { name: 'Researcher' })).toBeInTheDocument();
    expect(screen.getByRole('tab', { name: 'Writer' })).toHaveAttribute('aria-selected', 'true');
    await waitFor(() => expect(rfb.made.length).toBe(1));
    expect(rfb.made[0]).toMatchObject({ password: 'view', viewOnly: true });

    fireEvent.click(screen.getByRole('button', { name: 'Take over' }));
    await waitFor(() => expect(lib.takeOver).toHaveBeenCalledWith('b2'));
    expect(await screen.findByText(/You're in control/)).toBeInTheDocument();
    await waitFor(() => expect(rfb.made[rfb.made.length - 1]).toMatchObject({ password: 'full', viewOnly: false }));

    fireEvent.click(screen.getByRole('button', { name: 'Hand back' }));
    await waitFor(() => expect(lib.handBack).toHaveBeenCalledWith('b2'));
    expect(await screen.findByRole('button', { name: 'Take over' })).toBeInTheDocument();
  });

  it("opens on a project's shared desktop and names it after the project", async () => {
    lib.sandboxStatus.mockResolvedValue({
      enabled: true, running: true,
      desktops: [{ name: 'a1', display: ':1', held_by: null, running: true }, { name: 'project-p1', display: ':2', held_by: null, running: true }],
    });
    render(<ComputerPanel agents={agents} focusAgentId="A1" focusDesktop="project-p1"
      desktopLabels={{ 'project-p1': 'Website' }} onClose={() => {}} />);
    expect(await screen.findByRole('tab', { name: 'Website' })).toHaveAttribute('aria-selected', 'true');
    expect(screen.getByRole('tab', { name: 'Researcher' })).toHaveAttribute('aria-selected', 'false');
  });

  it('says a desktop opened from a preview has stopped, instead of showing another one', async () => {
    lib.sandboxStatus.mockResolvedValue({
      enabled: true, running: true, desktops: [{ name: 'b2', display: ':2', held_by: null, running: true }],
    });
    render(<ComputerPanel agents={agents} focusAgentId="A1" requestedDesktop="a1" onClose={() => {}} />);
    expect(await screen.findByText(/Researcher's desktop isn't running any more/)).toBeInTheDocument();
    expect(rfb.made.length).toBe(0);
    expect(screen.queryByRole('button', { name: 'Take over' })).toBeNull();
    fireEvent.click(screen.getByRole('tab', { name: 'Writer' }));
    await waitFor(() => expect(rfb.made.length).toBe(1));
    expect(screen.queryByText(/isn't running any more/)).toBeNull();
  });

  it('keeps the tab you picked when the first desktop goes and comes back', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      const a1 = { name: 'a1', display: ':1', held_by: null, running: true };
      const b2 = { name: 'b2', display: ':2', held_by: null, running: true };
      lib.sandboxStatus.mockResolvedValue({ enabled: true, running: true, desktops: [a1, b2] });
      render(<ComputerPanel agents={agents} focusAgentId="A1" focusDesktop="a1" onClose={() => {}} />);
      expect(await screen.findByRole('tab', { name: 'Researcher' })).toHaveAttribute('aria-selected', 'true');
      fireEvent.click(screen.getByRole('tab', { name: 'Writer' }));
      lib.sandboxStatus.mockResolvedValue({ enabled: true, running: true, desktops: [b2] });
      await act(async () => { await vi.advanceTimersByTimeAsync(4000); });
      lib.sandboxStatus.mockResolvedValue({ enabled: true, running: true, desktops: [a1, b2] });
      await act(async () => { await vi.advanceTimersByTimeAsync(4000); });
      expect(await screen.findByRole('tab', { name: 'Researcher' })).toHaveAttribute('aria-selected', 'false');
      expect(screen.getByRole('tab', { name: 'Writer' })).toHaveAttribute('aria-selected', 'true');
    } finally {
      vi.useRealTimers();
    }
  });

  it("teaches on a project's shared desktop with the chat's agent", async () => {
    lib.sandboxStatus.mockResolvedValue({
      enabled: true, running: true, desktops: [{ name: 'project-p1', display: ':1', held_by: null, running: true }],
    });
    lib.startTeaching.mockResolvedValue('full');
    lib.teachingStatus.mockResolvedValue({ recording: true, steps: [], text: '' });
    lib.stopTeaching.mockResolvedValue({ steps: [{ kind: 'click', app: 'chromium', target: 'link' }], text: '' });
    lib.draftTaughtSkill.mockResolvedValue({ name: 'x', description: 'x', body: 'x' });
    render(<ComputerPanel agents={agents} focusDesktop="project-p1" desktopLabels={{ 'project-p1': 'Website' }}
      desktopAgents={{ 'project-p1': 'b2' }} onClose={() => {}} />);
    await waitFor(() => expect(rfb.made.length).toBe(1));
    fireEvent.click(screen.getByRole('button', { name: 'Teach a task' }));
    await waitFor(() => expect(lib.startTeaching).toHaveBeenCalledWith('project-p1'));
    fireEvent.click(await screen.findByRole('button', { name: 'Done' }));
    await screen.findByRole('dialog', { name: 'Teach a task' });
    fireEvent.click(screen.getByRole('button', { name: 'Write the skill' }));
    await waitFor(() => expect(lib.draftTaughtSkill).toHaveBeenCalledWith(
      expect.objectContaining({ desktop: 'project-p1', agentId: 'b2' })));
  });

  it('teaches a task: records while you show it, then writes and saves a skill', async () => {
    lib.sandboxStatus.mockResolvedValue({
      enabled: true, running: true, desktops: [{ name: 'a1', display: ':1', held_by: null, running: true }],
    });
    const steps = [
      { kind: 'click', app: 'chromium', target: "button 'Invoices'" },
      { kind: 'type', app: 'chromium', target: 'entry', text: 'march' },
    ];
    lib.startTeaching.mockResolvedValue('full');
    lib.teachingStatus.mockResolvedValue({ recording: true, steps: steps.slice(0, 1), text: '' });
    lib.stopTeaching.mockResolvedValue({ steps, text: '' });
    lib.draftTaughtSkill.mockResolvedValue({ name: 'download-invoice', description: 'Download an invoice.', body: '## Steps\n1. Open Invoices' });
    lib.saveTaughtSkill.mockResolvedValue(undefined);
    render(<ComputerPanel agents={agents} focusAgentId="A1" onClose={() => {}} />);
    await waitFor(() => expect(rfb.made.length).toBe(1));

    fireEvent.click(screen.getByRole('button', { name: 'Teach a task' }));
    await waitFor(() => expect(lib.startTeaching).toHaveBeenCalledWith('a1'));
    expect(await screen.findByText(/Recording\. Do the task/)).toBeInTheDocument();
    await waitFor(() => expect(rfb.made[rfb.made.length - 1]).toMatchObject({ password: 'full', viewOnly: false }));
    expect(await screen.findByText(/Click button 'Invoices' in chromium/)).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: 'Done' }));
    await waitFor(() => expect(lib.stopTeaching).toHaveBeenCalledWith('a1'));
    const dialog = await screen.findByRole('dialog', { name: 'Teach a task' });
    expect(dialog).toHaveTextContent('Type "march" into entry in chromium');
    fireEvent.change(screen.getByPlaceholderText(/Download this month/), { target: { value: 'Get the invoice' } });
    fireEvent.click(screen.getByRole('button', { name: 'Write the skill' }));
    await waitFor(() => expect(lib.draftTaughtSkill).toHaveBeenCalledWith(
      expect.objectContaining({ steps, title: 'Get the invoice', desktop: 'a1', agentId: 'A1' })));
    fireEvent.change(await screen.findByDisplayValue('Download an invoice.'), { target: { value: 'Get an invoice.' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save skill' }));
    await waitFor(() => expect(lib.saveTaughtSkill).toHaveBeenCalledWith(
      expect.objectContaining({ name: 'download-invoice', description: 'Get an invoice.' })));
    expect(await screen.findByText(/Saved as your skill/)).toBeInTheDocument();
    expect(lib.handBack).not.toHaveBeenCalled();
  });

  it('expands to fill the window, goes full screen, and collapses with Esc', async () => {
    lib.sandboxStatus.mockResolvedValue({
      enabled: true, running: true,
      desktops: [{ name: 'a1', display: ':1', held_by: null, running: true }, { name: 'b2', display: ':2', held_by: null, running: true }],
    });
    render(<ComputerPanel agents={agents} focusAgentId="a1" onClose={() => {}} />);
    await waitFor(() => expect(rfb.made.length).toBe(1));
    const panel = screen.getByRole('region', { name: "Agents' computer" });
    expect(panel).toHaveAttribute('data-view', 'docked');

    fireEvent.click(screen.getByRole('button', { name: 'Expand' }));
    expect(panel).toHaveAttribute('data-view', 'expanded');
    // One bar: the desktop tabs, Take over and Full screen sit together, and
    // the same live screen stays connected.
    expect(screen.getByRole('tab', { name: 'Writer' })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Take over' })).toBeInTheDocument();
    expect(rfb.made.length).toBe(1);

    const requestFullscreen = vi.fn(async function (this: HTMLElement) {
      Object.defineProperty(document, 'fullscreenElement', { configurable: true, value: this });
      document.dispatchEvent(new Event('fullscreenchange'));
    });
    panel.requestFullscreen = requestFullscreen;
    fireEvent.click(screen.getByRole('button', { name: 'Full screen' }));
    await waitFor(() => expect(panel).toHaveAttribute('data-view', 'fullscreen'));
    expect(screen.getByRole('button', { name: 'Exit full screen' })).toBeInTheDocument();
    act(() => {
      Object.defineProperty(document, 'fullscreenElement', { configurable: true, value: null });
      document.dispatchEvent(new Event('fullscreenchange'));
    });
    await waitFor(() => expect(panel).toHaveAttribute('data-view', 'expanded'));

    fireEvent.keyDown(document.body, { key: 'Escape' });
    expect(panel).toHaveAttribute('data-view', 'docked');
    expect(screen.getByRole('button', { name: 'Expand' })).toBeInTheDocument();
    expect(rfb.made.length).toBe(1);
  });

  it('leaves Esc to the desktop only while you are in control', async () => {
    lib.sandboxStatus.mockResolvedValue({
      enabled: true, running: true, desktops: [{ name: 'a1', display: ':1', held_by: null, running: true }],
    });
    lib.takeOver.mockResolvedValue('full');
    render(<ComputerPanel agents={agents} focusAgentId="a1" onClose={() => {}} />);
    await waitFor(() => expect(rfb.made.length).toBe(1));
    const panel = screen.getByRole('region', { name: "Agents' computer" });
    const screenEl = screen.getByLabelText("Researcher's screen");

    // Watching: Esc from the (focused) screen still collapses.
    fireEvent.click(screen.getByRole('button', { name: 'Expand' }));
    fireEvent.keyDown(screenEl, { key: 'Escape' });
    expect(panel).toHaveAttribute('data-view', 'docked');

    // In control: Esc belongs to the desktop.
    fireEvent.click(screen.getByRole('button', { name: 'Expand' }));
    fireEvent.click(screen.getByRole('button', { name: 'Take over' }));
    expect(await screen.findByRole('button', { name: 'Hand back' })).toBeInTheDocument();
    fireEvent.keyDown(screenEl, { key: 'Escape' });
    expect(panel).toHaveAttribute('data-view', 'expanded');
  });

  it('pauses sandboxStatus polling while document.hidden and reloads immediately when visible again', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    lib.sandboxStatus.mockResolvedValue({
      enabled: true, running: true, desktops: [{ name: 'a1', display: ':1', held_by: null, running: true }],
    });
    render(<ComputerPanel agents={agents} focusAgentId="A1" onClose={() => {}} />);
    await waitFor(() => expect(lib.sandboxStatus).toHaveBeenCalledTimes(1));

    act(() => { setDocumentHidden(true); });
    await act(async () => { await vi.advanceTimersByTimeAsync(12000); });
    expect(lib.sandboxStatus).toHaveBeenCalledTimes(1);

    act(() => { setDocumentHidden(false); });
    await waitFor(() => expect(lib.sandboxStatus).toHaveBeenCalledTimes(2));

    await act(async () => { await vi.advanceTimersByTimeAsync(4000); });
    await waitFor(() => expect(lib.sandboxStatus).toHaveBeenCalledTimes(3));
  });

  it('disconnects view-only RFB on document.hidden and automatically reconnects on visibility', async () => {
    lib.sandboxStatus.mockResolvedValue({
      enabled: true, running: true, desktops: [{ name: 'a1', display: ':1', held_by: null, running: true }],
    });
    render(<ComputerPanel agents={agents} focusAgentId="A1" onClose={() => {}} />);
    await waitFor(() => expect(rfb.made.length).toBe(1));
    act(() => { rfb.made[0].dispatchEvent(new Event('connect')); });

    act(() => { setDocumentHidden(true); });
    expect(rfb.made[0].disconnect).toHaveBeenCalledTimes(1);
    expect(screen.getByText(/Researcher's desktop \(paused\)/)).toBeInTheDocument();

    act(() => { setDocumentHidden(false); });
    await waitFor(() => expect(rfb.made.length).toBe(2));
  });

  it('pauses view-only RFB after idle timeout, stops 4s polling while idlePaused, resets on panel activity, and resumes on click', async () => {
    vi.useFakeTimers();
    lib.sandboxStatus.mockResolvedValue({
      enabled: true, running: true, desktops: [{ name: 'a1', display: ':1', held_by: null, running: true }],
    });
    render(<ComputerPanel agents={agents} focusAgentId="A1" idleTimeoutMs={1000} onClose={() => {}} />);
    await act(async () => { await Promise.resolve(); await Promise.resolve(); await Promise.resolve(); });
    expect(rfb.made.length).toBe(1);
    const panel = screen.getByRole('region', { name: "Agents' computer" });

    // Activity on the panel keeps the preview alive past the original deadline.
    await act(async () => { await vi.advanceTimersByTimeAsync(600); });
    fireEvent.pointerMove(panel);
    await act(async () => { await vi.advanceTimersByTimeAsync(600); });
    expect(rfb.made[0].disconnect).not.toHaveBeenCalled();

    // Going idle past the timeout disconnects and shows the Resume banner.
    await act(async () => { await vi.advanceTimersByTimeAsync(500); });
    expect(rfb.made[0].disconnect).toHaveBeenCalledTimes(1);
    expect(screen.getByText('Preview paused while idle')).toBeInTheDocument();
    const resumeBtn = screen.getByRole('button', { name: 'Resume' });

    // 4s status polling must stop while idlePaused.
    const statusCallsWhenPaused = lib.sandboxStatus.mock.calls.length;
    await act(async () => { await vi.advanceTimersByTimeAsync(12000); });
    expect(lib.sandboxStatus).toHaveBeenCalledTimes(statusCallsWhenPaused);

    // Tab visibility changes while idle-paused must not auto-reconnect or poll.
    act(() => { setDocumentHidden(true); });
    act(() => { setDocumentHidden(false); });
    await act(async () => { await Promise.resolve(); });
    expect(rfb.made.length).toBe(1);
    expect(lib.sandboxStatus).toHaveBeenCalledTimes(statusCallsWhenPaused);
    expect(screen.getByText('Preview paused while idle')).toBeInTheDocument();

    // Resume refreshes status first; openViewer waits for it.
    let resolveStatus!: (val: unknown) => void;
    lib.sandboxStatus.mockImplementationOnce(() => new Promise((r) => { resolveStatus = r; }));
    const viewerCalls = lib.openViewer.mock.calls.length;
    fireEvent.click(resumeBtn);
    expect(screen.queryByText('Preview paused while idle')).not.toBeInTheDocument();
    await act(async () => { await Promise.resolve(); await Promise.resolve(); await Promise.resolve(); });
    expect(lib.sandboxStatus.mock.calls.length).toBeGreaterThan(statusCallsWhenPaused);
    expect(lib.openViewer).toHaveBeenCalledTimes(viewerCalls);
    expect(rfb.made.length).toBe(1);
    await act(async () => {
      resolveStatus({ enabled: true, running: true, desktops: [{ name: 'a1', display: ':1', held_by: null, running: true }] });
      await Promise.resolve(); await Promise.resolve(); await Promise.resolve();
    });
    expect(rfb.made.length).toBe(2);
  });

  it('refreshes sandboxStatus before calling openViewer on tab return and skips openViewer if asleep', async () => {
    let resolveStatus!: (val: unknown) => void;
    lib.sandboxStatus
      .mockResolvedValueOnce({
        enabled: true, running: true, desktops: [{ name: 'a1', display: ':1', held_by: null, running: true }],
      })
      .mockImplementationOnce(() => new Promise((r) => { resolveStatus = r; }));

    render(<ComputerPanel agents={agents} focusAgentId="A1" onClose={() => {}} />);
    await waitFor(() => expect(rfb.made.length).toBe(1));
    expect(lib.openViewer).toHaveBeenCalledTimes(1);

    act(() => { setDocumentHidden(true); });
    expect(rfb.made[0].disconnect).toHaveBeenCalledTimes(1);

    // Returning to the tab triggers sandboxStatus first; openViewer must wait for it.
    act(() => { setDocumentHidden(false); });
    await waitFor(() => expect(lib.sandboxStatus).toHaveBeenCalledTimes(2));
    expect(lib.openViewer).toHaveBeenCalledTimes(1);

    // Sandbox went asleep while hidden: openViewer must NOT be called.
    await act(async () => {
      resolveStatus({ enabled: true, running: false, desktops: [], host: 'fly', asleep: true });
    });
    expect(await screen.findByText(/asleep because nobody used it/)).toBeInTheDocument();
    expect(lib.openViewer).toHaveBeenCalledTimes(1);
  });

  it('only treats the status as verified once sandboxStatus succeeds after a tab return', async () => {
    lib.sandboxStatus.mockResolvedValueOnce({
      enabled: true, running: true, desktops: [{ name: 'a1', display: ':1', held_by: null, running: true }],
    });
    render(<ComputerPanel agents={agents} focusAgentId="A1" onClose={() => {}} />);
    await waitFor(() => expect(rfb.made.length).toBe(1));
    act(() => { setDocumentHidden(true); });

    vi.useFakeTimers();
    lib.sandboxStatus.mockRejectedValueOnce(new Error('offline'));
    await act(async () => { setDocumentHidden(false); });
    await act(async () => { await Promise.resolve(); await Promise.resolve(); });
    expect(lib.sandboxStatus).toHaveBeenCalledTimes(2);
    // The failed read must not unlock openViewer.
    expect(lib.openViewer).toHaveBeenCalledTimes(1);
    expect(screen.getByText("Researcher's desktop (paused)")).toBeInTheDocument();

    lib.sandboxStatus.mockResolvedValue({
      enabled: true, running: true, desktops: [{ name: 'a1', display: ':1', held_by: null, running: true }],
    });
    await act(async () => { await vi.advanceTimersByTimeAsync(4000); });
    expect(lib.openViewer).toHaveBeenCalledTimes(2);
  });

  it('resumes idle pause after hand-back', async () => {
    vi.useFakeTimers();
    lib.sandboxStatus.mockResolvedValue({
      enabled: true, running: true, desktops: [{ name: 'a1', display: ':1', held_by: null, running: true }],
    });
    lib.takeOver.mockResolvedValue('full');
    render(<ComputerPanel agents={agents} focusAgentId="A1" idleTimeoutMs={500} onClose={() => {}} />);
    await act(async () => { await Promise.resolve(); await Promise.resolve(); await Promise.resolve(); });
    expect(rfb.made.length).toBe(1);

    fireEvent.click(screen.getByRole('button', { name: 'Take over' }));
    await act(async () => { await Promise.resolve(); await Promise.resolve(); await Promise.resolve(); });
    expect(rfb.made.length).toBe(2);

    // While in control, waiting past idleTimeoutMs stays connected.
    await act(async () => { await vi.advanceTimersByTimeAsync(1000); });
    expect(screen.queryByText('Preview paused while idle')).not.toBeInTheDocument();

    // After handing back, view-only idle pause restarts and pauses after idleTimeoutMs.
    fireEvent.click(screen.getByRole('button', { name: 'Hand back' }));
    await act(async () => { await Promise.resolve(); await Promise.resolve(); await Promise.resolve(); });
    expect(rfb.made.length).toBe(3);

    await act(async () => { await vi.advanceTimersByTimeAsync(600); });
    expect(rfb.made[2].disconnect).toHaveBeenCalledTimes(1);
    expect(screen.getByText('Preview paused while idle')).toBeInTheDocument();
  });

  it('cancels an in-flight openViewer when hidden before it resolves', async () => {
    let resolveViewer!: (val: { url: string; password: string }) => void;
    lib.sandboxStatus.mockResolvedValue({
      enabled: true, running: true, desktops: [{ name: 'a1', display: ':1', held_by: null, running: true }],
    });
    lib.openViewer.mockImplementationOnce(() => new Promise((r) => { resolveViewer = r; }));

    render(<ComputerPanel agents={agents} focusAgentId="A1" onClose={() => {}} />);
    await waitFor(() => expect(lib.openViewer).toHaveBeenCalledTimes(1));
    expect(rfb.made.length).toBe(0);

    // Hide the tab while openViewer is still in flight.
    act(() => { setDocumentHidden(true); });
    await act(async () => {
      resolveViewer({ url: 'ws://x/screen?ticket=late', password: 'view' });
      await Promise.resolve();
    });
    expect(rfb.made.length).toBe(0);
  });

  it('clears stale errors on Reconnect and on connect, and treats non-finite idleTimeoutMs as disabled', async () => {
    vi.useFakeTimers();
    lib.sandboxStatus.mockResolvedValue({
      enabled: true, running: true, desktops: [{ name: 'a1', display: ':1', held_by: null, running: true }],
    });
    lib.openViewer.mockRejectedValueOnce(new Error('temporary glitch'));

    render(<ComputerPanel agents={agents} focusAgentId="A1" idleTimeoutMs={Number.POSITIVE_INFINITY} onClose={() => {}} />);
    await act(async () => { await Promise.resolve(); await Promise.resolve(); await Promise.resolve(); });
    expect(screen.getByRole('alert')).toHaveTextContent("Couldn't open the screen.");

    // Clicking Reconnect immediately clears the stale error and reconnects.
    fireEvent.click(screen.getByRole('button', { name: 'Reconnect' }));
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
    await act(async () => { await Promise.resolve(); await Promise.resolve(); await Promise.resolve(); });
    expect(rfb.made.length).toBe(1);
    act(() => { rfb.made[0].dispatchEvent(new Event('connect')); });
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();

    // Non-finite idleTimeoutMs disables idle pause.
    await act(async () => { await vi.advanceTimersByTimeAsync(10 * 60 * 1000); });
    expect(screen.queryByText('Preview paused while idle')).not.toBeInTheDocument();
    expect(rfb.made[0].disconnect).not.toHaveBeenCalled();
  });

  it('clears idle pause automatically when clicking Take over and stays connected while in control', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    lib.sandboxStatus.mockResolvedValue({
      enabled: true, running: true, desktops: [{ name: 'a1', display: ':1', held_by: null, running: true }],
    });
    lib.takeOver.mockResolvedValue('full');
    render(<ComputerPanel agents={agents} focusAgentId="A1" idleTimeoutMs={500} onClose={() => {}} />);
    await waitFor(() => expect(rfb.made.length).toBe(1));

    await act(async () => { await vi.advanceTimersByTimeAsync(600); });
    expect(screen.getByText('Preview paused while idle')).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: 'Take over' }));
    await waitFor(() => expect(lib.takeOver).toHaveBeenCalledWith('a1'));
    await waitFor(() => expect(rfb.made.length).toBe(2));
    expect(rfb.made[1]).toMatchObject({ password: 'full', viewOnly: false });
    expect(screen.queryByText('Preview paused while idle')).not.toBeInTheDocument();

    // While in control, neither hiding the tab nor waiting past idleTimeoutMs disconnects RFB.
    act(() => { setDocumentHidden(true); });
    await act(async () => { await vi.advanceTimersByTimeAsync(2000); });
    expect(rfb.made[1].disconnect).not.toHaveBeenCalled();
    expect(screen.queryByText('Preview paused while idle')).not.toBeInTheDocument();
    expect(rfb.made.length).toBe(2);
  });

  it('clears idle pause automatically when clicking Teach a task and stays connected while teaching', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    lib.sandboxStatus.mockResolvedValue({
      enabled: true, running: true, desktops: [{ name: 'a1', display: ':1', held_by: null, running: true }],
    });
    lib.startTeaching.mockResolvedValue('full');
    lib.stopTeaching.mockResolvedValue({ steps: [], text: '' });
    lib.teachingStatus.mockResolvedValue({ recording: true, steps: [], text: '' });
    render(<ComputerPanel agents={agents} focusAgentId="A1" idleTimeoutMs={500} onClose={() => {}} />);
    await waitFor(() => expect(rfb.made.length).toBe(1));

    await act(async () => { await vi.advanceTimersByTimeAsync(600); });
    expect(screen.getByText('Preview paused while idle')).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: 'Teach a task' }));
    await waitFor(() => expect(lib.startTeaching).toHaveBeenCalledWith('a1'));
    await waitFor(() => expect(rfb.made.length).toBe(2));
    expect(screen.queryByText('Preview paused while idle')).not.toBeInTheDocument();

    act(() => { setDocumentHidden(true); });
    await act(async () => { await vi.advanceTimersByTimeAsync(2000); });
    expect(rfb.made[1].disconnect).not.toHaveBeenCalled();
    expect(screen.queryByText('Preview paused while idle')).not.toBeInTheDocument();
  });
});
