import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { ComputerPreview } from './ComputerPreview';

const lib = vi.hoisted(() => ({
  openViewer: vi.fn(),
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
  },
}));

function setDocumentHidden(hidden: boolean) {
  Object.defineProperty(document, 'hidden', { configurable: true, value: hidden });
  document.dispatchEvent(new Event('visibilitychange'));
}

type ObserverEntry = { callback: IntersectionObserverCallback; targets: Set<Element> };

function installControllableIntersectionObserver() {
  const records: ObserverEntry[] = [];
  class MockIntersectionObserver implements IntersectionObserver {
    readonly root = null;
    readonly rootMargin = '0px';
    readonly thresholds = [0];
    readonly record: ObserverEntry;
    constructor(callback: IntersectionObserverCallback) {
      this.record = { callback, targets: new Set() };
      records.push(this.record);
    }
    observe(target: Element) { this.record.targets.add(target); }
    unobserve(target: Element) { this.record.targets.delete(target); }
    disconnect() { this.record.targets.clear(); }
    takeRecords(): IntersectionObserverEntry[] { return []; }
  }
  Object.defineProperty(globalThis, 'IntersectionObserver', {
    configurable: true,
    writable: true,
    value: MockIntersectionObserver,
  });
  return {
    setIntersecting(isIntersecting: boolean) {
      for (const record of records) {
        for (const target of record.targets) {
          record.callback([{ isIntersecting, target } as IntersectionObserverEntry], {} as IntersectionObserver);
        }
      }
    },
    uninstall() {
      delete (globalThis as { IntersectionObserver?: typeof IntersectionObserver }).IntersectionObserver;
    },
  };
}

beforeEach(() => {
  lib.openViewer.mockReset();
  lib.openViewer.mockResolvedValue({ url: 'ws://x/preview?ticket=t', password: 'view' });
  rfb.made = [];
  Object.defineProperty(document, 'hidden', { configurable: true, value: false });
});

afterEach(() => {
  Object.defineProperty(document, 'hidden', { configurable: true, value: false });
  delete (globalThis as { IntersectionObserver?: typeof IntersectionObserver }).IntersectionObserver;
  vi.useRealTimers();
});

describe('ComputerPreview', () => {
  it('disconnects on document.hidden, does not reconnect while hidden, and reconnects when visible again', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    render(<ComputerPreview desktop="a1" label="Researcher" onOpen={() => {}} />);
    await waitFor(() => expect(rfb.made.length).toBe(1));
    act(() => { rfb.made[0].dispatchEvent(new Event('connect')); });
    expect(screen.getByText('LIVE')).toBeInTheDocument();

    act(() => { setDocumentHidden(true); });
    expect(rfb.made[0].disconnect).toHaveBeenCalledTimes(1);
    expect(screen.getByText('PAUSED')).toBeInTheDocument();

    await act(async () => { await vi.advanceTimersByTimeAsync(6000); });
    expect(lib.openViewer).toHaveBeenCalledTimes(1);
    expect(rfb.made.length).toBe(1);

    act(() => { setDocumentHidden(false); });
    await waitFor(() => expect(rfb.made.length).toBe(2));
    expect(lib.openViewer).toHaveBeenCalledTimes(2);
    act(() => { rfb.made[1].dispatchEvent(new Event('connect')); });
    expect(screen.getByText('LIVE')).toBeInTheDocument();
  });

  it('cancels any pending reconnect timeout when hidden and does not open viewer while hidden', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    render(<ComputerPreview desktop="a1" label="Researcher" onOpen={() => {}} />);
    await waitFor(() => expect(rfb.made.length).toBe(1));

    act(() => { rfb.made[0].dispatchEvent(new Event('disconnect')); });
    expect(screen.getByText('RECONNECTING')).toBeInTheDocument();

    await act(async () => { await vi.advanceTimersByTimeAsync(2000); });
    act(() => { setDocumentHidden(true); });
    expect(screen.getByText('PAUSED')).toBeInTheDocument();

    await act(async () => { await vi.advanceTimersByTimeAsync(10000); });
    expect(lib.openViewer).toHaveBeenCalledTimes(1);

    act(() => { setDocumentHidden(false); });
    await waitFor(() => expect(lib.openViewer).toHaveBeenCalledTimes(2));
  });

  it('does not call openViewer when mounted while document is hidden', async () => {
    Object.defineProperty(document, 'hidden', { configurable: true, value: true });
    render(<ComputerPreview desktop="a1" label="Researcher" onOpen={() => {}} />);
    expect(screen.getByText('PAUSED')).toBeInTheDocument();
    expect(lib.openViewer).not.toHaveBeenCalled();

    act(() => { setDocumentHidden(false); });
    await waitFor(() => expect(rfb.made.length).toBe(1));
    expect(lib.openViewer).toHaveBeenCalledTimes(1);
  });

  it('respects IntersectionObserver: pauses offscreen and reconnects when back onscreen', async () => {
    const io = installControllableIntersectionObserver();
    try {
      render(<ComputerPreview desktop="a1" label="Researcher" onOpen={() => {}} />);
      expect(screen.getByText('PAUSED')).toBeInTheDocument();
      expect(lib.openViewer).not.toHaveBeenCalled();

      act(() => { io.setIntersecting(true); });
      await waitFor(() => expect(rfb.made.length).toBe(1));
      act(() => { rfb.made[0].dispatchEvent(new Event('connect')); });
      expect(screen.getByText('LIVE')).toBeInTheDocument();

      act(() => { io.setIntersecting(false); });
      expect(rfb.made[0].disconnect).toHaveBeenCalledTimes(1);
      expect(screen.getByText('PAUSED')).toBeInTheDocument();

      // Visibility changes while still offscreen must not trigger a reconnect.
      act(() => { setDocumentHidden(true); });
      act(() => { setDocumentHidden(false); });
      expect(lib.openViewer).toHaveBeenCalledTimes(1);

      act(() => { io.setIntersecting(true); });
      await waitFor(() => expect(rfb.made.length).toBe(2));
      expect(lib.openViewer).toHaveBeenCalledTimes(2);
    } finally {
      io.uninstall();
    }
  });

  it('pauses after idleTimeoutMs and resets the timer on preview activity', async () => {
    vi.useFakeTimers();
    const { container } = render(<ComputerPreview desktop="a1" label="Researcher" idleTimeoutMs={1000} onOpen={() => {}} />);
    await act(async () => { await Promise.resolve(); await Promise.resolve(); });
    expect(rfb.made.length).toBe(1);
    act(() => { rfb.made[0].dispatchEvent(new Event('connect')); });
    expect(screen.getByText('LIVE')).toBeInTheDocument();

    await act(async () => { await vi.advanceTimersByTimeAsync(600); });
    fireEvent.pointerMove(container.firstElementChild!);
    await act(async () => { await vi.advanceTimersByTimeAsync(600); });
    expect(rfb.made[0].disconnect).not.toHaveBeenCalled();

    await act(async () => { await vi.advanceTimersByTimeAsync(500); });
    expect(rfb.made[0].disconnect).toHaveBeenCalledTimes(1);
    expect(screen.getByText('PAUSED')).toBeInTheDocument();
  });

  it('uses capped exponential backoff on repeated failures and stops retrying after cap', async () => {
    vi.useFakeTimers();
    lib.openViewer.mockRejectedValue(new Error('offline'));

    render(<ComputerPreview desktop="a1" label="Researcher" idleTimeoutMs={Number.POSITIVE_INFINITY} onOpen={() => {}} />);
    await act(async () => { await Promise.resolve(); await Promise.resolve(); });
    expect(lib.openViewer).toHaveBeenCalledTimes(1);

    // Retry delays: 5s, 10s, 20s, 40s, 60s.
    await act(async () => { await vi.advanceTimersByTimeAsync(4999); });
    expect(lib.openViewer).toHaveBeenCalledTimes(1);
    await act(async () => { await vi.advanceTimersByTimeAsync(1); });
    expect(lib.openViewer).toHaveBeenCalledTimes(2);

    await act(async () => { await vi.advanceTimersByTimeAsync(9999); });
    expect(lib.openViewer).toHaveBeenCalledTimes(2);
    await act(async () => { await vi.advanceTimersByTimeAsync(1); });
    expect(lib.openViewer).toHaveBeenCalledTimes(3);

    await act(async () => { await vi.advanceTimersByTimeAsync(20_000); });
    expect(lib.openViewer).toHaveBeenCalledTimes(4);

    await act(async () => { await vi.advanceTimersByTimeAsync(40_000); });
    expect(lib.openViewer).toHaveBeenCalledTimes(5);

    await act(async () => { await vi.advanceTimersByTimeAsync(60_000); });
    expect(lib.openViewer).toHaveBeenCalledTimes(6);

    // After cap is reached, no further retries run forever.
    await act(async () => { await vi.advanceTimersByTimeAsync(300_000); });
    expect(lib.openViewer).toHaveBeenCalledTimes(6);
  });

  it('resumes an idle-paused preview when the pointer comes back', async () => {
    vi.useFakeTimers();
    const { container } = render(<ComputerPreview desktop="a1" label="Researcher" idleTimeoutMs={1000} onOpen={() => {}} />);
    await act(async () => { await Promise.resolve(); await Promise.resolve(); });
    act(() => { rfb.made[0].dispatchEvent(new Event('connect')); });

    await act(async () => { await vi.advanceTimersByTimeAsync(1100); });
    expect(screen.getByText('PAUSED')).toBeInTheDocument();
    expect(rfb.made.length).toBe(1);

    // Still paused with no one around.
    await act(async () => { await vi.advanceTimersByTimeAsync(10_000); });
    expect(rfb.made.length).toBe(1);

    fireEvent.pointerMove(container.firstElementChild!);
    await act(async () => { await Promise.resolve(); await Promise.resolve(); });
    expect(lib.openViewer).toHaveBeenCalledTimes(2);
    expect(rfb.made.length).toBe(2);
    act(() => { rfb.made[1].dispatchEvent(new Event('connect')); });
    expect(screen.getByText('LIVE')).toBeInTheDocument();
  });

  it('tries again on pointer activity after the retry cap is reached', async () => {
    vi.useFakeTimers();
    lib.openViewer.mockRejectedValue(new Error('offline'));
    const { container } = render(<ComputerPreview desktop="a1" label="Researcher" idleTimeoutMs={0} onOpen={() => {}} />);
    await act(async () => { await Promise.resolve(); await Promise.resolve(); });
    for (const delay of [5_000, 10_000, 20_000, 40_000, 60_000]) {
      await act(async () => { await vi.advanceTimersByTimeAsync(delay); });
    }
    expect(lib.openViewer).toHaveBeenCalledTimes(6);
    await act(async () => { await vi.advanceTimersByTimeAsync(300_000); });
    expect(lib.openViewer).toHaveBeenCalledTimes(6);

    fireEvent.pointerDown(container.firstElementChild!);
    await act(async () => { await Promise.resolve(); await Promise.resolve(); });
    expect(lib.openViewer).toHaveBeenCalledTimes(7);

    // The backoff starts over rather than retrying on every event.
    fireEvent.pointerMove(container.firstElementChild!);
    await act(async () => { await Promise.resolve(); await Promise.resolve(); });
    expect(lib.openViewer).toHaveBeenCalledTimes(7);
    await act(async () => { await vi.advanceTimersByTimeAsync(5_000); });
    expect(lib.openViewer).toHaveBeenCalledTimes(8);
  });
});
