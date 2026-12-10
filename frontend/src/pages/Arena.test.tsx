import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { afterEach, expect, it, vi } from 'vitest';
import { api } from '@/lib/api';
import Arena from './Arena';
import ArenaMatch from './ArenaMatch';
import type { ArenaMatch as Match, ArenaOptions } from '@/lib/arena';

afterEach(() => vi.restoreAllMocks());

const renderAt = (path: string) => render(
  <MemoryRouter initialEntries={[path]} future={{ v7_startTransition: true, v7_relativeSplatPath: true }}>
    <Routes>
      <Route path="/arena" element={<Arena />} />
      <Route path="/arena/:matchId" element={<ArenaMatch />} />
    </Routes>
  </MemoryRouter>,
);

const OPTIONS: ArenaOptions = {
  agents: [{ id: 'a1', name: 'Assistant', provider: 'openai', model: 'gpt-6.2-sol', cli: false, main: true }],
  models: [
    { id: 'openai/gpt-6.2-sol', label: 'GPT-6.2 Sol', detail: 'OpenAI' },
    { id: 'anthropic/claude-opus-5-5', label: 'Claude Opus 5.5', detail: 'Anthropic' },
  ],
  clis: [],
  main_agent_id: 'a1',
  commands: false,
  categories: ['general', 'code', 'writing', 'research'],
};

const contender = (label: string, name: string, hidden: boolean) => ({
  label, name, detail: hidden ? '' : 'Model', kind: hidden ? '' : 'model', chat_id: hidden ? '' : `c${label}`,
  key: hidden ? undefined : `model:p/${label}`, hidden, tokens: 0, cost: 0, stats: null, tests: null, merged: false, copy: null,
});

function match(voted: string): Match {
  const hidden = !voted;
  return {
    id: 'm1', title: 'Explain mutexes', kind: 'chat', category: 'general', blind: true, revealed: !hidden,
    judge: 'off', status: 'ready', folder: '', test_command: '', set_id: '', created: '2026-12-10T06:00:00Z', updated: '',
    contenders: [contender('A', hidden ? 'Contender A' : 'GPT-6.2 Sol', hidden), contender('B', hidden ? 'Contender B' : 'Claude Opus 5.5', hidden)],
    rounds: [{
      index: 0, prompt: 'Explain mutexes', started: '', finished: 'x', vote: voted, judge: {},
      replies: { A: { status: 'done', reply: 'Answer from A' }, B: { status: 'done', reply: 'Answer from B' } },
    }],
    commands: null,
  };
}

it('starts a match with two models picked by default', async () => {
  vi.spyOn(api, 'get').mockImplementation(async (path) => {
    if (path === '/arena/options') return { data: OPTIONS };
    if (path === '/arena/matches') return { data: { matches: [] } };
    if (String(path).startsWith('/arena/leaderboard')) return { data: { rows: [], votes: 0, verdicts: 0, category: 'all' } };
    if (path === '/arena/matches/m1') return { data: match('') };
    throw new Error(`Unexpected GET ${path}`);
  });
  const post = vi.spyOn(api, 'post').mockResolvedValue({ data: match('') });

  renderAt('/arena?new=1');
  fireEvent.change(await screen.findByPlaceholderText(/mutex and a semaphore/), { target: { value: 'Explain mutexes' } });
  fireEvent.click(screen.getByRole('button', { name: 'Start match' }));

  await waitFor(() => expect(post).toHaveBeenCalledWith('/arena/matches', expect.objectContaining({
    prompt: 'Explain mutexes',
    blind: true,
    contenders: [
      { agent_id: '', model: 'openai/gpt-6.2-sol' },
      { agent_id: '', model: 'anthropic/claude-opus-5-5' },
    ],
  })));
  expect(await screen.findAllByText('Answer from A')).not.toHaveLength(0);
});

it('hides names until the vote, then shows who won', async () => {
  vi.spyOn(api, 'get').mockResolvedValue({ data: match('') });
  const post = vi.spyOn(api, 'post').mockResolvedValue({ data: match('B') });

  renderAt('/arena/m1');
  expect(await screen.findByRole('button', { name: 'A is better' })).toBeInTheDocument();
  expect(screen.queryByText('Claude Opus 5.5')).not.toBeInTheDocument();

  fireEvent.click(screen.getByRole('button', { name: 'B is better' }));
  await waitFor(() => expect(post).toHaveBeenCalledWith('/arena/matches/m1/vote', { round: 0, choice: 'B' }));
  expect(await screen.findByText('Claude Opus 5.5 is better')).toBeInTheDocument();
  expect(screen.getAllByText('Winner')).not.toHaveLength(0);
});
