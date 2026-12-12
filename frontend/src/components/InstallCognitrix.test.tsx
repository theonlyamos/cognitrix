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
