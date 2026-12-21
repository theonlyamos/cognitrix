import { render, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import { beforeEach, describe, expect, it, vi } from 'vitest';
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
  beforeEach(() => {
    localStorage.clear();
  });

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

  it('shows Home, Agents, and Projects directly and tucks Library, Tasks, and Arena behind More', async () => {
    render(
      <MemoryRouter initialEntries={['/home']} future={{ v7_relativeSplatPath: true, v7_startTransition: true }}>
        <ThemeProvider><Sidebar /></ThemeProvider>
      </MemoryRouter>,
    );
    const nav = screen.getByRole('navigation', { name: 'Main' });

    expect(within(nav).getByRole('link', { name: 'Home' })).toBeInTheDocument();
    expect(within(nav).getByRole('link', { name: 'Agents' })).toBeInTheDocument();
    expect(within(nav).getByRole('link', { name: 'Projects' })).toBeInTheDocument();
    expect(within(nav).queryByRole('link', { name: 'Library' })).not.toBeInTheDocument();
    expect(within(nav).queryByRole('link', { name: 'Tasks' })).not.toBeInTheDocument();
    expect(within(nav).queryByRole('link', { name: /^Arena/ })).not.toBeInTheDocument();

    const moreToggle = within(nav).getByRole('button', { name: 'More' });
    expect(moreToggle).toHaveAttribute('aria-expanded', 'false');

    await userEvent.click(moreToggle);

    expect(moreToggle).toHaveAttribute('aria-expanded', 'true');
    expect(within(nav).getByRole('link', { name: 'Library' })).toBeInTheDocument();
    expect(within(nav).getByRole('link', { name: 'Tasks' })).toBeInTheDocument();
    expect(within(nav).getByRole('link', { name: /^Arena/ })).toBeInTheDocument();
    const hrefs = within(nav).getAllByRole('link').map((el) => el.getAttribute('href'));
    expect(hrefs).toEqual([
      '/dashboard', '/agents', '/projects',
      '/apps', '/tasks', '/arena', '/board', '/swarms', '/meetings', '/payments',
    ]);
  });

  it.each([
    ['/tasks', 'Tasks'],
    ['/apps', 'Library'],
    ['/artifacts', 'Library'],
    ['/knowledge', 'Library'],
  ])('auto-opens More and marks the active link when navigating directly to %s', (route, expectedLabel) => {
    render(
      <MemoryRouter initialEntries={[route]} future={{ v7_relativeSplatPath: true, v7_startTransition: true }}>
        <ThemeProvider><Sidebar /></ThemeProvider>
      </MemoryRouter>,
    );
    const nav = screen.getByRole('navigation', { name: 'Main' });
    expect(within(nav).getByRole('button', { name: 'More' })).toHaveAttribute('aria-expanded', 'true');
    expect(within(nav).getByRole('link', { name: expectedLabel })).toHaveAttribute('aria-current', 'page');
  });

  it('keeps New chat and Search accessible on one expanded row and stacked when collapsed', async () => {
    const onOpenSearch = vi.fn();
    const { unmount } = render(
      <MemoryRouter initialEntries={['/home']} future={{ v7_relativeSplatPath: true, v7_startTransition: true }}>
        <ThemeProvider><Sidebar onOpenSearch={onOpenSearch} /></ThemeProvider>
      </MemoryRouter>,
    );

    const newChat = screen.getByRole('button', { name: 'New chat' });
    const search = screen.getByRole('button', { name: 'Search' });
    expect(newChat).toHaveClass('flex-1', 'min-h-11');
    expect(search).toHaveClass('min-h-11', 'w-11', 'md:h-10', 'md:w-10');
    expect(search).toHaveAttribute('title', 'Search (Ctrl K)');
    expect(newChat.parentElement).toBe(search.parentElement);
    expect(newChat.parentElement).toHaveClass('flex-row', 'gap-1.5');

    await userEvent.click(search);
    expect(onOpenSearch).toHaveBeenCalledOnce();
    unmount();

    localStorage.setItem('sidebar.collapsed', '1');
    render(
      <MemoryRouter initialEntries={['/home']} future={{ v7_relativeSplatPath: true, v7_startTransition: true }}>
        <ThemeProvider><Sidebar onOpenSearch={onOpenSearch} /></ThemeProvider>
      </MemoryRouter>,
    );

    const collapsedNewChat = screen.getByRole('button', { name: 'New chat' });
    const collapsedSearch = screen.getByRole('button', { name: 'Search' });
    expect(collapsedNewChat.parentElement).toHaveClass('md:flex-col', 'md:items-center', 'md:px-0');
    expect(collapsedSearch).toHaveAttribute('title', 'Search (Ctrl K)');
  });
});
