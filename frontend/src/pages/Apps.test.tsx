import { fireEvent, render, screen } from '@testing-library/react';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import Apps from './Apps';
import { AppCard } from '@/components/hosted-apps/AppCard';
import { publishedAppFrom, savedAppsView } from '@/lib/hostedApps';

const apiGet = vi.hoisted(() => vi.fn());
vi.mock('@/lib/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/api')>()),
  api: { get: apiGet, post: vi.fn(), put: vi.fn(), delete: vi.fn() },
}));

const app = (over: Record<string, unknown>) => ({
  id: 'a1', slug: 'support-log-abc', title: 'Support log', description: 'Calls this week', status: 'online', version: 3, latest: 3,
  last_error: '', runtime: 'sandbox', branch: '', role: 'owner', owner: { id: 'u1', name: 'Ada' }, agent: { id: 'g1', name: 'Builder' },
  session_id: 's1', task_id: '', access: 'private', shared_with: {}, pinned: false, sleep_after: 15, visits_7d: [1, 2, 0, 4, 3, 1, 2],
  uses_api: false, command: 'python app.py', install: '', folder: '/work/support', link: '/apps/open/support-log-abc', thumb_url: '',
  created: '2026-11-12 10:00:00', updated: '2026-11-13 10:00:00', ...over,
});

const LIST = { runtime: 'sandbox', apps: [app({}), app({ id: 'a2', slug: 'okr-x', title: 'OKR tracker', status: 'asleep', access: 'workspace' })] };

function show(entry = '/apps?tab=apps') {
  return render(
    <MemoryRouter initialEntries={[entry]}>
      <Routes>
        <Route path="/apps" element={<Apps />} />
        <Route path="/apps/:id" element={<div>one app</div>} />
      </Routes>
    </MemoryRouter>,
  );
}

describe('Apps page', () => {
  beforeEach(() => {
    localStorage.clear();
    apiGet.mockReset();
    apiGet.mockImplementation(() => Promise.resolve({ data: LIST }));
  });

  it('shows live cards by default and remembers the table', async () => {
    show();
    expect((await screen.findAllByText('Support log')).length).toBeGreaterThan(0);
    expect(screen.getByRole('radio', { name: 'Cards' })).toHaveAttribute('aria-checked', 'true');
    expect(screen.queryByRole('table')).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole('radio', { name: 'Table' }));
    expect(screen.getByRole('table')).toBeInTheDocument();
    expect(savedAppsView()).toBe('table');
  });

  it('filters to asleep apps', async () => {
    show();
    await screen.findAllByText('OKR tracker');
    fireEvent.click(screen.getByRole('tab', { name: /Asleep/ }));
    expect(screen.queryAllByText('Support log')).toHaveLength(0);
    expect(screen.getAllByText('OKR tracker').length).toBeGreaterThan(0);
  });
});

describe('Library All tab', () => {
  const page = { id: 'p1', title: 'Weekly numbers', format: 'html', version: 1, viewer_version: 1, size_bytes: 10, role: 'owner',
    owner: { id: 'u1', name: 'Ada' }, agent: null, session_id: 's1', task_id: '', live: false, access: 'private', pinned: false,
    powers: [], open_comments: 0, created: '2026-11-14 10:00:00', updated: '2026-11-14 10:00:00' };
  const sheet = { ...page, id: 'p2', title: 'Budget', format: 'sheet', updated: '2026-11-11 10:00:00' };
  const ARTIFACTS = {
    public_links: true, pages: [page, sheet],
    images: [{ id: 'i1', kind: 'image', title: 'A red fox', mime_type: 'image/png', session_id: 's1', agent: null, width: 1, height: 1, size_bytes: 1, created: '2026-11-10 09:00:00', updated: '2026-11-10 09:00:00' }],
    files: [{ id: 'f1', kind: 'file', title: 'notes.md', mime_type: 'application/pdf', path: '/w/notes.md', session_id: 's1', task_id: '', agent: null, size_bytes: 9, created: '2026-11-09 09:00:00', updated: '2026-11-09 09:00:00' }],
  };
  const KNOWLEDGE = [{ id: 'k1', name: 'Product docs', description: 'Help center', created: '2026-11-01 09:00:00', documents: [{ id: 'd1' }, { id: 'd2' }] }];

  beforeEach(() => {
    localStorage.clear();
    apiGet.mockReset();
    apiGet.mockImplementation((url: string) => Promise.resolve({
      data: url === '/hosted-apps' ? LIST : url === '/artifact-pages' ? ARTIFACTS : url === '/knowledge' ? KNOWLEDGE : {},
    }));
  });

  it('is the first tab and lists every kind together, each tagged, newest first', async () => {
    show('/apps');
    const tabs = screen.getAllByRole('tab');
    expect(tabs[0]).toHaveTextContent('All');
    expect(tabs[0]).toHaveAttribute('aria-selected', 'true');
    expect(await screen.findByText('Support log')).toBeInTheDocument();
    await screen.findByText('Product docs');
    for (const title of ['OKR tracker', 'Weekly numbers', 'Budget', 'notes.md']) expect(screen.getByText(title)).toBeInTheDocument();
    const tags = screen.getAllByTestId('kind-tag').map((t) => t.textContent);
    // Apps (Nov 13), page (Nov 14), sheet, image, doc, knowledge: sorted by date.
    expect(tags).toEqual(['Page', 'App', 'App', 'Sheet', 'Image', 'Doc', 'Knowledge']);
    expect(screen.getByText(/2 sources/)).toBeInTheDocument();
  });

  it('searches across kinds and the other tabs still filter', async () => {
    show('/apps');
    await screen.findByText('Product docs');
    fireEvent.change(screen.getByPlaceholderText('Search'), { target: { value: 'help' } });
    expect(screen.getByText('Product docs')).toBeInTheDocument();
    expect(screen.queryByText('Support log')).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole('tab', { name: 'Media' }));
    expect(await screen.findByText('A red fox')).toBeInTheDocument();
    expect(screen.queryByText('Weekly numbers')).not.toBeInTheDocument();
    expect(screen.queryAllByTestId('kind-tag')).toHaveLength(0);
  });

  it('maps legacy ?tab=images URLs to the Media tab', async () => {
    show('/apps?tab=images');
    expect(screen.getByRole('tab', { name: 'Media' })).toHaveAttribute('aria-selected', 'true');
    expect(await screen.findByText('A red fox')).toBeInTheDocument();
    expect(screen.queryByText('Weekly numbers')).not.toBeInTheDocument();
  });
});

describe('App thumbnails', () => {
  it('shows the last Check App screenshot while an app sleeps', async () => {
    const { AppThumbnail } = await import('@/components/hosted-apps/parts');
    const { container, rerender } = render(<AppThumbnail app={app({ status: 'asleep', shot_url: '/app-shots/x.png?t=1' }) as never} />);
    expect(container.querySelector('img')).toHaveAttribute('src', '/app-shots/x.png?t=1');
    rerender(<AppThumbnail app={app({ status: 'asleep', shot_url: '' }) as never} />);
    expect(container.querySelector('img')).toBeNull();
  });
});

describe('Publish App card', () => {
  const result = 'Published "Support log" (app_id a1, version 3). It is live at /apps/open/support-log-abc.';

  it('reads what was published', () => {
    expect(publishedAppFrom('publish_app', result)).toEqual({ id: 'a1', title: 'Support log', version: 3 });
    expect(publishedAppFrom('Publish App', result)).not.toBeNull();
    expect(publishedAppFrom('publish_artifact', result)).toBeNull();
  });

  it('opens the app page', () => {
    render(
      <MemoryRouter initialEntries={['/home']}>
        <Routes>
          <Route path="/home" element={<AppCard toolName="publish_app" result={result} />} />
          <Route path="/apps/:id" element={<div>one app</div>} />
        </Routes>
      </MemoryRouter>,
    );
    fireEvent.click(screen.getByRole('button', { name: /Support log/ }));
    expect(screen.getByText('one app')).toBeInTheDocument();
  });
});

describe('Full-screen app', () => {
  it('shows a way back to Cognitrix and leaves on Esc', async () => {
    const { default: OpenApp } = await import('./OpenApp');
    const { api } = await import('@/lib/api');
    vi.mocked(api.post).mockResolvedValue({ data: { url: '/a/support-log-abc/~tok/' } });
    apiGet.mockImplementation(() => Promise.resolve({ data: app({}) }));
    render(
      <MemoryRouter initialEntries={['/apps/open/support-log-abc']}>
        <Routes>
          <Route path="/apps/open/:slug" element={<OpenApp />} />
          <Route path="/apps/:id" element={<div>app page</div>} />
        </Routes>
      </MemoryRouter>,
    );
    expect(await screen.findByTitle('Support log')).toHaveAttribute('src', '/a/support-log-abc/~tok/');
    expect(screen.getByRole('link', { name: /Back/ })).toHaveAttribute('href', '/apps/a1');
    fireEvent.keyDown(window, { key: 'Escape' });
    expect(await screen.findByText('app page')).toBeInTheDocument();
  });
});

describe('App in its own window', () => {
  it('closes instead of going back', async () => {
    const { default: OpenApp } = await import('./OpenApp');
    const { api } = await import('@/lib/api');
    vi.mocked(api.post).mockResolvedValue({ data: { url: '/a/support-log-abc/~tok/' } });
    apiGet.mockImplementation(() => Promise.resolve({ data: app({}) }));
    const close = vi.spyOn(window, 'close').mockImplementation(() => undefined);
    render(
      <MemoryRouter initialEntries={['/apps/open/support-log-abc?window=1']}>
        <Routes><Route path="/apps/open/:slug" element={<OpenApp />} /></Routes>
      </MemoryRouter>,
    );
    fireEvent.click(await screen.findByRole('button', { name: /Close/ }));
    expect(close).toHaveBeenCalled();
    close.mockRestore();
  });
});
