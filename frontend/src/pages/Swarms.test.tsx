import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, expect, it, vi } from 'vitest';
import { api } from '@/lib/api';
import Swarms from './Swarms';
import { NOW, detail, overview } from './Swarms.fixtures';

afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
  delete (document as { hidden?: boolean }).hidden;
});

const renderPage = (path = '/swarms') => render(
  <MemoryRouter initialEntries={[path]} future={{ v7_startTransition: true, v7_relativeSplatPath: true }}>
    <Swarms />
  </MemoryRouter>,
);

type Routes = Record<string, () => unknown>;

/** GETs answered from `routes` (a function per path, so a test can change its answer). */
const mockGets = (routes: Routes = {}) => vi.spyOn(api, 'get').mockImplementation(async (path) => {
  const all: Routes = {
    '/swarms/overview': overview,
    '/swarms/s1': detail,
    '/swarms/s1/workers/pgvector/result': () => ({ text: '## pgvector\n\nFull write-up.' }),
    ...routes,
  };
  const answer = all[path as string];
  if (!answer) throw new Error(`Unexpected GET ${path}`);
  return { data: answer() };
});

const getsTo = (get: ReturnType<typeof mockGets>, path: string) => get.mock.calls.filter(([p]) => p === path).length;

const setHidden = (hidden: boolean) => {
  Object.defineProperty(document, 'hidden', { configurable: true, get: () => hidden });
  document.dispatchEvent(new Event('visibilitychange'));
};

it('lists running swarms first, with slots in use and the stuck one flagged', async () => {
  mockGets();
  renderPage();

  const list = await screen.findByRole('navigation', { name: 'Helper jobs' });
  expect(within(list).getByText('Compare 6 vector databases for the memory store')).toBeInTheDocument();
  expect(within(list).queryByText('Fix the 4 failing settings tests')).not.toBeInTheDocument();
  expect(within(list).getByText('May be stuck')).toBeInTheDocument();
  expect(screen.getByText('3 / 20')).toBeInTheDocument();
  expect(screen.getByText('2 waiting for a slot')).toBeInTheDocument();
  expect(screen.getByText('2.8M tokens · $4.12')).toBeInTheDocument();
  expect(screen.getByRole('link', { name: 'Helper limits' })).toHaveAttribute('href', '/settings/usage#helpers');

  fireEvent.click(screen.getByRole('tab', { name: /Finished/ }));
  expect(within(list).getByText('Fix the 4 failing settings tests')).toBeInTheDocument();
  expect(within(list).getByText('Done, some failed')).toBeInTheDocument();
});

it('opens a swarm: helpers against their caps, a result, and stopping one helper', async () => {
  mockGets();
  const post = vi.spyOn(api, 'post').mockResolvedValue({ data: {} });
  renderPage('/swarms?open=s1');

  const main = await screen.findByRole('region', { name: 'Helper job' });
  expect(await within(main).findByText('weaviate')).toBeInTheDocument();
  expect(within(main).getByText('860k of 1.0M cap')).toBeInTheDocument();
  expect(within(main).getByText('Reached its 1.0M token cap; wrapping up.')).toBeInTheDocument();
  expect(within(main).getByText('Waits for pgvector, qdrant, weaviate, milvus, chroma, lancedb')).toBeInTheDocument();

  fireEvent.click(within(main).getAllByRole('button', { name: 'Show result' })[0]);
  expect(await within(main).findByText('Full write-up.')).toBeInTheDocument();

  const weaviate = within(main).getByText('weaviate').closest('li')!;
  fireEvent.click(within(weaviate).getByRole('button', { name: 'Stop' }));
  await waitFor(() => expect(post).toHaveBeenCalledWith('/swarms/s1/workers/weaviate/stop'));
});

it('asks before stopping every running swarm, then stops them', async () => {
  mockGets();
  const post = vi.spyOn(api, 'post').mockResolvedValue({ data: { stopped: 1 } });
  renderPage();

  fireEvent.click(await screen.findByRole('button', { name: /Stop all/ }));
  expect(post).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole('button', { name: 'Cancel' }));
  expect(screen.queryByRole('button', { name: 'Yes, stop all' })).not.toBeInTheDocument();

  fireEvent.click(screen.getByRole('button', { name: /Stop all/ }));
  fireEvent.click(screen.getByRole('button', { name: 'Yes, stop all' }));
  await waitFor(() => expect(post).toHaveBeenCalledWith('/swarms/stop-all'));
  expect(await screen.findByText('Stopped 1 job.')).toBeInTheDocument();
});

it('refreshes the open job right after Stop all, and keeps the filter the person is on', async () => {
  let stopped = false;
  const finished = () => {
    const o = overview();
    o.now.running_swarms = 0;
    o.swarms = o.swarms.map((s) => ({ ...s, status: 'stopped' as const }));
    return o;
  };
  const get = mockGets({ '/swarms/overview': () => (stopped ? finished() : overview()) });
  vi.spyOn(api, 'post').mockImplementation(async () => {
    stopped = true;
    return { data: { stopped: 2 } };
  });
  renderPage('/swarms?open=s1');

  const main = await screen.findByRole('region', { name: 'Helper job' });
  await within(main).findByText('weaviate');
  const before = getsTo(get, '/swarms/s1');

  fireEvent.click(screen.getByRole('button', { name: /Stop all/ }));
  fireEvent.click(screen.getByRole('button', { name: 'Yes, stop all' }));
  expect(await screen.findByText('Stopped 2 jobs.')).toBeInTheDocument();
  await waitFor(() => expect(getsTo(get, '/swarms/s1')).toBeGreaterThan(before));
  // Still on Active (now empty), not switched to All behind the person's back.
  expect(await screen.findByText('Nothing is running right now.')).toBeInTheDocument();
  expect(screen.getByRole('tab', { name: /Active/ })).toHaveAttribute('aria-selected', 'true');
});

it.each(['overview', 'settings', 'models', 'stop-all', '..%2Fsettings', 'a%2Fb', 'a%5Cb', 'a%20b', 'a%23b', 'a%3Fb'])(
  'refuses ?open=%s without asking the server for it',
  async (open) => {
    const get = mockGets();
    renderPage(`/swarms?open=${open}`);

    const main = await screen.findByRole('region', { name: 'Helper job' });
    expect(await within(main).findByText('There is no such job.')).toBeInTheDocument();
    expect(within(main).getByRole('button', { name: /All jobs/ })).toBeInTheDocument();
    await waitFor(() => expect(getsTo(get, '/swarms/overview')).toBeGreaterThan(0));
    expect(get.mock.calls.every(([p]) => p === '/swarms/overview')).toBe(true);
  },
);

it('encodes the swarm id and worker names in every request', async () => {
  const get = mockGets({
    '/swarms/caf%C3%A9': () => ({ ...detail(), id: 'café' }),
    '/swarms/caf%C3%A9/workers/pgvector/result': () => ({ text: 'Encoded result.' }),
  });
  const post = vi.spyOn(api, 'post').mockResolvedValue({ data: {} });
  renderPage('/swarms?open=caf%C3%A9');

  const main = await screen.findByRole('region', { name: 'Helper job' });
  await within(main).findByText('weaviate');
  expect(get).toHaveBeenCalledWith('/swarms/caf%C3%A9');
  fireEvent.click(within(main).getAllByRole('button', { name: 'Show result' })[0]);
  expect(await within(main).findByText('Encoded result.')).toBeInTheDocument();
  fireEvent.click(screen.getByRole('button', { name: 'Stop the job' }));
  await waitFor(() => expect(post).toHaveBeenCalledWith('/swarms/caf%C3%A9/stop'));
});

it('shows an error, not a crash, when the job comes back in the wrong shape', async () => {
  mockGets({ '/swarms/s1': () => ({ detail: 'Not Found' }) });
  renderPage('/swarms?open=s1');

  const main = await screen.findByRole('region', { name: 'Helper job' });
  expect(await within(main).findByText('Could not read this job. Try again.')).toBeInTheDocument();
});

it('keeps the back button above the loading state on phones', async () => {
  vi.spyOn(api, 'get').mockImplementation(async (path) => {
    if (path === '/swarms/overview') return { data: overview() };
    return new Promise(() => {});
  });
  renderPage('/swarms?open=s1');

  const main = await screen.findByRole('region', { name: 'Helper job' });
  expect(within(main).getByRole('button', { name: /All jobs/ })).toBeInTheDocument();
  expect(within(main).getByText('Loading the job…')).toBeInTheDocument();
});

it('keeps polling a starting swarm', async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  const get = mockGets({ '/swarms/s1': () => ({ ...detail(), status: 'starting' }) });
  renderPage('/swarms?open=s1');

  const main = await screen.findByRole('region', { name: 'Helper job' });
  await within(main).findByText('weaviate');
  expect(within(main).getAllByText('May be stuck').length).toBeGreaterThan(0);
  const before = getsTo(get, '/swarms/s1');
  await act(() => vi.advanceTimersByTimeAsync(2600));
  expect(getsTo(get, '/swarms/s1')).toBeGreaterThan(before);
});

it('pauses polling while the tab is hidden and looks again when it comes back', async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  const get = mockGets();
  renderPage();
  await screen.findByRole('navigation', { name: 'Helper jobs' });

  setHidden(true);
  const before = getsTo(get, '/swarms/overview');
  await act(() => vi.advanceTimersByTimeAsync(10_000));
  expect(getsTo(get, '/swarms/overview')).toBe(before);

  await act(async () => setHidden(false));
  await waitFor(() => expect(getsTo(get, '/swarms/overview')).toBe(before + 1));
});

it('warns with Retry when a refresh fails but older data is on screen', async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  let fail = false;
  const get = mockGets({
    '/swarms/overview': () => {
      if (fail) throw new Error('Network down');
      return overview();
    },
  });
  renderPage();
  await screen.findByRole('navigation', { name: 'Helper jobs' });

  fail = true;
  await act(() => vi.advanceTimersByTimeAsync(3100));
  const banner = await screen.findByText(/Could not refresh, so this may be out of date/);
  expect(screen.getByRole('navigation', { name: 'Helper jobs' })).toBeInTheDocument();

  fail = false;
  const before = getsTo(get, '/swarms/overview');
  fireEvent.click(within(banner.closest('[role="alert"]') as HTMLElement).getByRole('button', { name: 'Retry' }));
  await waitFor(() => expect(screen.queryByText(/Could not refresh/)).not.toBeInTheDocument());
  expect(getsTo(get, '/swarms/overview')).toBeGreaterThan(before);
});

it('hides start and run times for a planned swarm and keeps the plan’s error in the plan', async () => {
  vi.useFakeTimers({ toFake: ['Date'], now: NOW });
  mockGets({ '/swarms/s1': () => ({ ...detail(), status: 'planned', finished_at: '' }) });
  vi.spyOn(api, 'post').mockRejectedValue({ response: { data: { detail: 'Over your token budget.' } } });
  renderPage('/swarms?open=s1');

  const main = await screen.findByRole('region', { name: 'Helper job' });
  expect(await within(main).findByText('Led by Ada')).toBeInTheDocument();
  expect(within(main).queryByText(/started|running for/)).not.toBeInTheDocument();

  fireEvent.click(within(main).getByRole('button', { name: /^Start/ }));
  expect(await within(main).findByText('Over your token budget.')).toBeInTheDocument();
  // Shown once, by the plan card (the page's own note stays empty).
  expect(within(main).getAllByText('Over your token budget.')).toHaveLength(1);
});

it('does not count a finished swarm with no end time as still running', async () => {
  vi.useFakeTimers({ toFake: ['Date'], now: NOW });
  mockGets({ '/swarms/s1': () => ({ ...detail(), status: 'done', finished_at: '' }) });
  renderPage('/swarms?open=s1');

  const main = await screen.findByRole('region', { name: 'Helper job' });
  expect(await within(main).findByText(/started 14 min/)).toBeInTheDocument();
  expect(within(main).queryByText(/running for|took/)).not.toBeInTheDocument();
});

it('shows a result that failed to load with Retry, and loads it on Retry', async () => {
  let fail = true;
  mockGets({
    '/swarms/s1/workers/pgvector/result': () => {
      if (fail) throw new Error('Result unavailable');
      return { text: 'Loaded on retry.' };
    },
  });
  renderPage('/swarms?open=s1');

  const main = await screen.findByRole('region', { name: 'Helper job' });
  await within(main).findByText('weaviate');
  fireEvent.click(within(main).getAllByRole('button', { name: 'Show result' })[0]);
  const alert = await within(main).findByRole('alert');
  expect(alert).toHaveTextContent('Could not load the result.');

  fail = false;
  fireEvent.click(within(alert).getByRole('button', { name: 'Retry' }));
  expect(await within(main).findByText('Loaded on retry.')).toBeInTheDocument();
});

it('shows the real share past a cap without breaking the meter bounds', async () => {
  mockGets({
    '/swarms/s1': () => {
      const d = detail();
      d.workers = d.workers.map((w) => (w.name === 'weaviate' ? { ...w, tokens: 1_500_000 } : w));
      return d;
    },
    '/swarms/overview': () => {
      const o = overview();
      o.swarms[0].ledger.budget_tokens = 66_000_000;
      return o;
    },
  });
  renderPage('/swarms?open=s1');

  expect(await screen.findByText('110% of budget')).toBeInTheDocument();
  const main = await screen.findByRole('region', { name: 'Helper job' });
  const meter = await within(main).findByRole('meter', { name: '1.5M of 1.0M cap' });
  expect(within(meter.parentElement!).getByText('150%')).toBeInTheDocument();
  expect(Number(meter.getAttribute('aria-valuenow'))).toBeLessThanOrEqual(Number(meter.getAttribute('aria-valuemax')));
  expect(meter.firstElementChild).toHaveClass('bg-danger');
  expect((meter.firstElementChild as HTMLElement).style.width).toBe('100%');
});

it('lets two helper actions run at once, each with its own busy button', async () => {
  mockGets();
  vi.spyOn(api, 'post').mockReturnValue(new Promise(() => {}));
  renderPage('/swarms?open=s1');

  const main = await screen.findByRole('region', { name: 'Helper job' });
  await within(main).findByText('weaviate');
  const stopOf = (name: string) => within(within(main).getByText(name).closest('li')!).getByRole('button', { name: 'Stop' });
  fireEvent.click(stopOf('weaviate'));
  fireEvent.click(stopOf('milvus'));
  await waitFor(() => expect(stopOf('weaviate')).toBeDisabled());
  expect(stopOf('milvus')).toBeDisabled();
  expect(stopOf('chroma')).toBeEnabled();
});

it('notes a model fallback and lets a stopped helper’s last words be read in full', async () => {
  mockGets({
    '/swarms/s1': () => {
      const d = detail();
      d.workers = d.workers.map((w) => (w.name === 'milvus' ? { ...w, fallback: 'gpt-6.2-sol was not available' }
        : w.name === 'lancedb' ? { ...w, status: 'stopped' as const, stopped_partial: 'LanceDB keeps vectors in Lance files. '.repeat(20) } : w));
      return d;
    },
  });
  renderPage('/swarms?open=s1');

  const main = await screen.findByRole('region', { name: 'Helper job' });
  expect(await within(main).findByText('Ran on its agent’s own model: gpt-6.2-sol was not available')).toBeInTheDocument();
  const lancedb = within(main).getByText('lancedb').closest('li')!;
  const more = within(lancedb).getByRole('button', { name: 'Show all' });
  fireEvent.click(more);
  expect(within(lancedb).getByRole('button', { name: 'Show less' })).toHaveAttribute('aria-expanded', 'true');
});

it('clears embedded swarm selection when switching from a specific swarm to the list target', async () => {
  mockGets();
  const { rerender } = render(
    <MemoryRouter initialEntries={['/home']} future={{ v7_startTransition: true, v7_relativeSplatPath: true }}>
      <Swarms embedded swarmId="s1" />
    </MemoryRouter>,
  );

  const main = await screen.findByRole('region', { name: 'Helper job' });
  expect(await within(main).findByText('weaviate')).toBeInTheDocument();

  rerender(
    <MemoryRouter initialEntries={['/home']} future={{ v7_startTransition: true, v7_relativeSplatPath: true }}>
      <Swarms embedded swarmId={undefined} />
    </MemoryRouter>,
  );

  await waitFor(() => {
    expect(screen.queryByText('weaviate')).not.toBeInTheDocument();
  });
  expect(await screen.findByRole('navigation', { name: 'Helper jobs' })).toBeInTheDocument();
});
