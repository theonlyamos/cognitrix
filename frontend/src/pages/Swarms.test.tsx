import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, expect, it, vi } from 'vitest';
import { api } from '@/lib/api';
import Swarms from './Swarms';
import { detail, overview } from './Swarms.fixtures';

afterEach(() => vi.restoreAllMocks());

const renderPage = (path = '/swarms') => render(
  <MemoryRouter initialEntries={[path]} future={{ v7_startTransition: true, v7_relativeSplatPath: true }}>
    <Swarms />
  </MemoryRouter>,
);

const mockGets = () => vi.spyOn(api, 'get').mockImplementation(async (path) => {
  if (path === '/swarms/overview') return { data: overview() };
  if (path === '/swarms/s1') return { data: detail() };
  if (path === '/swarms/s1/workers/pgvector/result') return { data: { text: '## pgvector\n\nFull write-up.' } };
  throw new Error(`Unexpected GET ${path}`);
});

it('lists running swarms first, with slots in use and the stuck one flagged', async () => {
  mockGets();
  renderPage();

  const list = await screen.findByRole('navigation', { name: 'Helper jobs' });
  expect(within(list).getByText('Compare 6 vector databases for the memory store')).toBeInTheDocument();
  expect(within(list).queryByText('Fix the 4 failing settings tests')).not.toBeInTheDocument();
  expect(within(list).getByText('May be stuck')).toBeInTheDocument();
  expect(screen.getByText('3 / 20')).toBeInTheDocument();
  expect(screen.getByText('2 waiting for a slot')).toBeInTheDocument();

  fireEvent.click(screen.getByRole('tab', { name: /Finished/ }));
  expect(within(list).getByText('Fix the 4 failing settings tests')).toBeInTheDocument();
  expect(within(list).getByText('Done, some failed')).toBeInTheDocument();
});

it('opens a swarm: helpers against their caps, a result, and stopping one helper', async () => {
  mockGets();
  const post = vi.spyOn(api, 'post').mockResolvedValue({ data: {} });
  renderPage('/swarms?open=s1');

  const main = await screen.findByRole('main', { name: 'Helper job' });
  expect(await within(main).findByText('weaviate')).toBeInTheDocument();
  expect(within(main).getByText('860k of 1.0M cap')).toBeInTheDocument();
  expect(within(main).getByText('Near its 1.0M token cap; wrapping up.')).toBeInTheDocument();
  expect(within(main).getByText('Waits for pgvector, qdrant, weaviate, milvus, chroma, lancedb')).toBeInTheDocument();

  fireEvent.click(within(main).getAllByRole('button', { name: 'Show result' })[0]);
  expect(await within(main).findByText('Full write-up.')).toBeInTheDocument();

  const weaviate = within(main).getByText('weaviate').closest('li')!;
  fireEvent.click(within(weaviate).getByRole('button', { name: 'Stop' }));
  await waitFor(() => expect(post).toHaveBeenCalledWith('/swarms/s1/workers/weaviate/stop'));
});

it('stops every running swarm from the header', async () => {
  mockGets();
  const post = vi.spyOn(api, 'post').mockResolvedValue({ data: { stopped: 1 } });
  renderPage();

  fireEvent.click(await screen.findByRole('button', { name: /Stop all/ }));
  await waitFor(() => expect(post).toHaveBeenCalledWith('/swarms/stop-all'));
  expect(await screen.findByText('Stopped 1 job.')).toBeInTheDocument();
});
