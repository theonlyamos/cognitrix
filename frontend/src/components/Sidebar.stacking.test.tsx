import { render, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import { describe, expect, it, vi } from 'vitest';
import Sidebar from '@/components/Sidebar';
import { ThemeProvider } from '@/context/ThemeContext';

// Requests never settle, so nothing updates state after the test ends.
vi.mock('@/lib/api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/lib/api')>();
  const pending = () => new Promise<never>(() => {});
  return { ...actual, api: { ...actual.api, get: vi.fn(pending), post: vi.fn(pending), put: vi.fn(pending), patch: vi.fn(pending), delete: vi.fn(pending) } };
});
vi.mock('@/context/AppContext', () => ({
  useUser: () => ({ user: { id: 'u1', name: 'Test User', email: 'test@example.com' }, logout: vi.fn() }),
}));

describe('Sidebar stacking', () => {
  // A transform on the wide-screen sidebar makes it a stacking context, and
  // page content (the chat transcript) then covers the collapsed rail's chat
  // flyout and takes its clicks. The drawer transform is for phones only.
  it('has no transform on wide screens', () => {
    localStorage.setItem('sidebar.collapsed', '1');
    const { container } = render(
      <MemoryRouter initialEntries={['/home']} future={{ v7_relativeSplatPath: true, v7_startTransition: true }}>
        <ThemeProvider><Sidebar /></ThemeProvider>
      </MemoryRouter>,
    );
    const classes = container.querySelector('#primary-navigation')!.className.split(/\s+/);
    expect(classes).toContain('md:transform-none');
    expect(classes.filter((c) => c.startsWith('md:') && /translate|rotate|scale|skew/.test(c))).toEqual([]);
  });

  // On a short screen (small phone, phone sideways, More open) the menu items
  // were cut off with no way to scroll to them. Everything between the brand
  // and the account row now scrolls as one, with the account row kept outside.
  it('scrolls the menu items and chats together, with the account row outside', async () => {
    localStorage.removeItem('sidebar.collapsed');
    render(
      <MemoryRouter initialEntries={['/home']} future={{ v7_relativeSplatPath: true, v7_startTransition: true }}>
        <ThemeProvider><Sidebar mobileOpen /></ThemeProvider>
      </MemoryRouter>,
    );
    const scroller = screen.getByTestId('sidebar-scroll');
    expect(scroller).toHaveClass('min-h-0', 'flex-1', 'overflow-y-auto');
    const nav = within(scroller).getByRole('navigation', { name: 'Main' });
    await userEvent.click(within(nav).getByRole('button', { name: 'More' }));
    expect(within(scroller).getByRole('link', { name: /Payments/ })).toBeInTheDocument();
    expect(scroller).not.toContainElement(screen.getByText('Test User'));
  });
});
