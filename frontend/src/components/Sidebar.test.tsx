import { render, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import Sidebar from '@/components/Sidebar';
import { ThemeProvider } from '@/context/ThemeContext';

const notificationsState = vi.hoisted(() => ({
  notifications: [
    {
      id: 'n1',
      event: 'approval',
      title: 'Approval needed',
      body: 'Run deploy script',
      href: '/inbox',
      read: false,
      createdAt: Date.now() - 30_000,
    },
  ],
  inbox: [
    {
      id: 'i1',
      kind: 'approval',
      session_id: 'c1',
    },
  ],
  unread: 1,
  markAllRead: vi.fn(),
  markRead: vi.fn(),
  push: vi.fn(),
  refreshInbox: vi.fn(),
}));

vi.mock('@/lib/api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/lib/api')>();
  const pending = () => new Promise<never>(() => {});
  return {
    ...actual,
    api: { ...actual.api, get: vi.fn(pending), post: vi.fn(pending), put: vi.fn(pending), patch: vi.fn(pending), delete: vi.fn(pending) },
  };
});

vi.mock('@/context/AppContext', () => ({
  useUser: () => ({ user: { id: 'u1', name: 'Test User', email: 'test@example.com' }, logout: vi.fn() }),
}));

vi.mock('@/context/NotificationsContext', () => ({
  useNotifications: () => notificationsState,
  useOptionalNotifications: () => notificationsState,
}));

describe('Sidebar notifications popover', () => {
  beforeEach(() => {
    localStorage.clear();
  });

  it('toggles NotificationPopover open and closed when clicking the Inbox bell twice, and keeps the Needs you banner >= 44px on mobile', async () => {
    const user = userEvent.setup();
    render(
      <MemoryRouter initialEntries={['/home']} future={{ v7_relativeSplatPath: true, v7_startTransition: true }}>
        <ThemeProvider>
          <Sidebar />
        </ThemeProvider>
      </MemoryRouter>,
    );

    const bell = screen.getByRole('button', { name: /Inbox: 1 waiting/i });
    expect(bell).toHaveAttribute('aria-expanded', 'false');

    // First click opens the popover.
    await user.click(bell);
    expect(bell).toHaveAttribute('aria-expanded', 'true');
    const dialog = screen.getByRole('dialog', { name: 'Notifications' });
    expect(dialog).toBeInTheDocument();

    // "Needs you" inbox banner meets the 44px mobile touch target.
    const banner = within(dialog).getByRole('link', { name: /Open your inbox to answer/i });
    expect(banner).toHaveClass('min-h-11', 'md:min-h-0');

    // Second click on the bell toggles it closed instead of immediately reopening it.
    await user.click(bell);
    expect(bell).toHaveAttribute('aria-expanded', 'false');
    expect(screen.queryByRole('dialog', { name: 'Notifications' })).not.toBeInTheDocument();

    // Opening again and pressing Escape closes the popover and restores focus to the bell.
    await user.click(bell);
    expect(screen.getByRole('dialog', { name: 'Notifications' })).toBeInTheDocument();
    await user.keyboard('{Escape}');
    expect(screen.queryByRole('dialog', { name: 'Notifications' })).not.toBeInTheDocument();
    expect(bell).toHaveFocus();
  });
});
