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

describe('Sidebar stacking and Option A v3 dual-rail layout', () => {
  beforeEach(() => {
    localStorage.clear();
  });

  // A transform on the wide-screen sidebar makes it a stacking context, and
  // page content (the chat transcript) then covers popovers & focus flyouts.
  // The drawer transform is for phones only.
  it('has no transform on wide screens and uses 308px expanded / 52px focus rail widths', () => {
    const { container, unmount } = render(
      <MemoryRouter initialEntries={['/home']} future={{ v7_relativeSplatPath: true, v7_startTransition: true }}>
        <ThemeProvider><Sidebar /></ThemeProvider>
      </MemoryRouter>,
    );
    const expandedAside = container.querySelector('#primary-navigation')!;
    expect(expandedAside).toHaveClass('md:transform-none', 'md:w-[308px]');
    expect(screen.getByTestId('app-rail')).toHaveClass('md:w-[52px]');
    expect(screen.getByTestId('sidebar-column')).toHaveClass('md:w-[256px]');
    unmount();

    localStorage.setItem('sidebar.collapsed', '1');
    const { container: collapsedContainer } = render(
      <MemoryRouter initialEntries={['/home']} future={{ v7_relativeSplatPath: true, v7_startTransition: true }}>
        <ThemeProvider><Sidebar /></ThemeProvider>
      </MemoryRouter>,
    );
    const collapsedAside = collapsedContainer.querySelector('#primary-navigation')!;
    const classes = collapsedAside.className.split(/\s+/);
    expect(classes).toContain('md:transform-none');
    expect(classes).toContain('md:w-[52px]');
    expect(classes.filter((c) => c.startsWith('md:') && /translate|rotate|scale|skew/.test(c))).toEqual([]);
  });

  it('keeps the chat column scrollable while the account button lives in the rail outside it', async () => {
    localStorage.removeItem('sidebar.collapsed');
    render(
      <MemoryRouter initialEntries={['/home']} future={{ v7_relativeSplatPath: true, v7_startTransition: true }}>
        <ThemeProvider><Sidebar mobileOpen /></ThemeProvider>
      </MemoryRouter>,
    );
    const scroller = screen.getByTestId('sidebar-scroll');
    expect(scroller).toHaveClass('min-h-0', 'flex-1');
    const rail = screen.getByTestId('app-rail');
    expect(within(rail).getByRole('button', { name: 'Account menu' })).toBeInTheDocument();
    expect(scroller).not.toContainElement(within(rail).getByRole('button', { name: 'Account menu' }));
  });

  it('shows Home, Agents, and Projects on the rail and opens an anchored More popover for secondary destinations', async () => {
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
    const popover = within(nav).getByRole('dialog', { name: 'More tools' });
    expect(within(popover).getByRole('link', { name: 'Library' })).toBeInTheDocument();
    expect(within(popover).getByRole('link', { name: 'Tasks' })).toBeInTheDocument();
    expect(within(popover).getByRole('link', { name: /^Arena/ })).toBeInTheDocument();
    const hrefs = within(nav).getAllByRole('link').map((el) => el.getAttribute('href'));
    expect(hrefs).toEqual([
      '/dashboard', '/agents', '/projects',
      '/apps', '/tasks', '/arena', '/board', '/swarms', '/meetings', '/payments',
    ]);

    // Escape closes the popover and returns focus to More.
    await userEvent.keyboard('{Escape}');
    expect(moreToggle).toHaveAttribute('aria-expanded', 'false');
    expect(moreToggle).toHaveFocus();
  });

  it.each([
    ['/tasks', 'Tasks'],
    ['/apps', 'Library'],
    ['/artifacts', 'Library'],
    ['/knowledge', 'Library'],
  ])('highlights the active secondary route on the rail without covering the page with an auto-opened popover (%s)', (route, expectedLabel) => {
    render(
      <MemoryRouter initialEntries={[route]} future={{ v7_relativeSplatPath: true, v7_startTransition: true }}>
        <ThemeProvider><Sidebar /></ThemeProvider>
      </MemoryRouter>,
    );
    const nav = screen.getByRole('navigation', { name: 'Main' });
    const more = within(nav).getByRole('button', { name: 'More' });
    expect(more).toHaveAttribute('aria-expanded', 'false');
    expect(more).not.toHaveClass('cx-rail-active');
    expect(within(nav).getByRole('link', { name: expectedLabel })).toHaveAttribute('aria-current', 'page');
  });

  it('places New chat, Search ⌘K, and Collapse on the compact top bar when expanded and stacks them on the 52px focus rail when collapsed', async () => {
    const onOpenSearch = vi.fn();
    const { unmount } = render(
      <MemoryRouter initialEntries={['/home']} future={{ v7_relativeSplatPath: true, v7_startTransition: true }}>
        <ThemeProvider><Sidebar onOpenSearch={onOpenSearch} /></ThemeProvider>
      </MemoryRouter>,
    );

    const newChat = screen.getByRole('button', { name: 'New chat' });
    const search = screen.getByRole('button', { name: 'Search' });
    const collapse = screen.getByRole('button', { name: 'Collapse sidebar' });
    expect(newChat).toHaveClass('flex-1', 'min-h-11');
    expect(search).toHaveAttribute('title', 'Search (Ctrl K)');
    expect(search).toHaveTextContent('⌘K');
    expect(newChat.parentElement).toBe(search.parentElement);
    expect(collapse.parentElement).toBe(newChat.parentElement);

    await userEvent.click(search);
    expect(onOpenSearch).toHaveBeenCalledOnce();
    unmount();

    localStorage.setItem('sidebar.collapsed', '1');
    render(
      <MemoryRouter initialEntries={['/home']} future={{ v7_relativeSplatPath: true, v7_startTransition: true }}>
        <ThemeProvider><Sidebar onOpenSearch={onOpenSearch} /></ThemeProvider>
      </MemoryRouter>,
    );

    const focusActions = screen.getByTestId('focus-rail-actions');
    expect(focusActions).toHaveClass('flex-col', 'items-center');
    expect(within(focusActions).getByRole('button', { name: 'Expand sidebar' })).toBeInTheDocument();
    expect(within(focusActions).getByRole('button', { name: 'New chat' })).toBeInTheDocument();
    expect(within(focusActions).getByRole('button', { name: 'Search' })).toHaveAttribute('title', 'Search (Ctrl K)');
  });

  it('renders a 5-item touch bottom nav rail dock (Home, Agents, Projects, More, Inbox) with 44px+ targets and explicit drawer close button on mobile', async () => {
    const onNavigate = vi.fn();
    render(
      <MemoryRouter initialEntries={['/home']} future={{ v7_relativeSplatPath: true, v7_startTransition: true }}>
        <ThemeProvider><Sidebar mobileOpen onNavigate={onNavigate} /></ThemeProvider>
      </MemoryRouter>,
    );

    const dock = screen.getByTestId('mobile-nav-dock');
    expect(dock).toHaveClass('grid', 'grid-cols-5');

    const home = within(dock).getByRole('link', { name: 'Home' });
    const agents = within(dock).getByRole('link', { name: 'Agents' });
    const projects = within(dock).getByRole('link', { name: 'Projects' });
    const more = within(dock).getByRole('button', { name: 'More' });
    const inbox = within(dock).getByRole('button', { name: 'Inbox' });

    for (const item of [home, agents, projects, more, inbox]) {
      expect(item).toHaveClass('min-h-11');
    }

    const closeBtn = screen.getByRole('button', { name: 'Close drawer' });
    expect(closeBtn).toHaveClass('h-11', 'w-11', 'md:hidden');
    await userEvent.click(closeBtn);
    expect(onNavigate).toHaveBeenCalledOnce();
  });
});
