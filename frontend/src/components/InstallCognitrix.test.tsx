import { act, render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { InstallOffer } from '@/components/InstallCognitrix';
import { offerInstallForTests, resetInstallForTests } from '@/lib/install';

const originalUA = navigator.userAgent;

function setUserAgent(ua: string) {
  Object.defineProperty(window.navigator, 'userAgent', { value: ua, configurable: true });
}

describe('InstallOffer', () => {
  beforeEach(() => {
    localStorage.clear();
    setUserAgent('Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140.0 Safari/537.36');
    resetInstallForTests();
  });
  afterEach(() => {
    setUserAgent(originalUA);
    resetInstallForTests();
  });

  it('shows nothing until the browser offers an install', () => {
    render(<InstallOffer collapsed={false} />);
    expect(screen.queryByText('Install app')).toBeNull();
  });

  it("opens the browser's install dialog and goes away once installed", async () => {
    const prompt = vi.fn(async () => {});
    render(<InstallOffer collapsed={false} />);
    act(() => offerInstallForTests({ prompt, userChoice: Promise.resolve({ outcome: 'accepted' as const }) }));
    await userEvent.click(screen.getByText('Install app'));
    expect(prompt).toHaveBeenCalledOnce();
    expect(screen.queryByText('Install app')).toBeNull();
  });

  it('can be hidden, and stays hidden', async () => {
    const { unmount } = render(<InstallOffer collapsed={false} />);
    act(() => offerInstallForTests({ prompt: async () => {}, userChoice: Promise.resolve({ outcome: 'dismissed' as const }) }));
    await userEvent.click(screen.getByRole('button', { name: 'Hide install offer' }));
    expect(screen.queryByText('Install app')).toBeNull();
    unmount();
    resetInstallForTests();
    act(() => offerInstallForTests({ prompt: async () => {}, userChoice: Promise.resolve({ outcome: 'dismissed' as const }) }));
    render(<InstallOffer collapsed={false} />);
    expect(screen.queryByText('Install app')).toBeNull();
  });

  it('explains Add to Home Screen on an iPhone', async () => {
    setUserAgent('Mozilla/5.0 (iPhone; CPU iPhone OS 19_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/19.0 Mobile/15E148 Safari/604.1');
    resetInstallForTests();
    render(<InstallOffer collapsed={false} />);
    await userEvent.click(screen.getByText('Install app'));
    expect(screen.getByRole('dialog', { name: 'Install Cognitrix' })).toBeTruthy();
    expect(screen.getByText(/Add to Home Screen/)).toBeTruthy();
  });

  it('sends a page open inside another iOS app to Safari first', async () => {
    setUserAgent('Mozilla/5.0 (iPhone; CPU iPhone OS 19_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Mobile/15E148 Instagram 400.0');
    resetInstallForTests();
    render(<InstallOffer collapsed={false} />);
    await userEvent.click(screen.getByText('Install app'));
    expect(screen.getByText(/Open this page in Safari/)).toBeTruthy();
  });

  it('offers Add to Dock only from Safari 17 on a Mac', () => {
    setUserAgent('Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/16.6 Safari/605.1.15');
    resetInstallForTests();
    const { unmount } = render(<InstallOffer collapsed={false} />);
    expect(screen.queryByText('Install app')).toBeNull();
    unmount();
    setUserAgent('Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/19.1 Safari/605.1.15');
    resetInstallForTests();
    render(<InstallOffer collapsed={false} />);
    expect(screen.getByText('Install app')).toBeTruthy();
  });

  it('keeps keyboard focus inside the instructions', async () => {
    setUserAgent('Mozilla/5.0 (iPhone; CPU iPhone OS 19_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/19.0 Mobile/15E148 Safari/604.1');
    resetInstallForTests();
    render(<><a href="/agents">Behind</a><InstallOffer collapsed={false} /></>);
    await userEvent.click(screen.getByText('Install app'));
    const dialog = screen.getByRole('dialog', { name: 'Install Cognitrix' });
    expect(document.activeElement).toBe(screen.getByRole('button', { name: 'Close' }));
    await userEvent.tab({ shift: true });
    expect(dialog.contains(document.activeElement)).toBe(true);
    await userEvent.tab();
    expect(dialog.contains(document.activeElement)).toBe(true);
  });

  it('never shows in the desktop app', () => {
    (window as unknown as Record<string, unknown>).__TAURI_INTERNALS__ = {};
    try {
      resetInstallForTests();
      render(<InstallOffer collapsed={false} />);
      act(() => offerInstallForTests({ prompt: async () => {}, userChoice: Promise.resolve({ outcome: 'dismissed' as const }) }));
      expect(screen.queryByText('Install app')).toBeNull();
    } finally {
      delete (window as unknown as Record<string, unknown>).__TAURI_INTERNALS__;
    }
  });
});
