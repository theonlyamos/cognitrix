import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter, Route, Routes, useNavigate } from 'react-router-dom';
import { afterEach, expect, it, vi } from 'vitest';
import { api } from '@/lib/api';
import Arena from './Arena';
import ArenaMatch from './ArenaMatch';
import type { ArenaMatch as Match, ArenaOptions } from '@/lib/arena';

afterEach(() => vi.restoreAllMocks());

function GoTo({ to }: { to: string }) {
  const navigate = useNavigate();
  return <button type="button" onClick={() => navigate(to)}>go</button>;
}

const renderAt = (path: string, goTo = '') => render(
  <MemoryRouter initialEntries={[path]} future={{ v7_startTransition: true, v7_relativeSplatPath: true }}>
    {goTo && <GoTo to={goTo} />}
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

it('drops a late answer for the match the page left', async () => {
  const m2 = { ...match(''), id: 'm2', title: 'Second match' };
  let finishVote: (value: { data: Match }) => void = () => {};
  vi.spyOn(api, 'get').mockImplementation(async (path) => ({ data: path === '/arena/matches/m2' ? m2 : match('') }));
  const post = vi.spyOn(api, 'post').mockImplementation((path) => (
    path === '/arena/matches/m1/vote' ? new Promise((resolve) => { finishVote = resolve as typeof finishVote; }) : Promise.resolve({ data: m2 })
  ));

  renderAt('/arena/m1', '/arena/m2');
  fireEvent.click(await screen.findByRole('button', { name: 'B is better' }));
  fireEvent.click(screen.getByRole('button', { name: 'go' }));
  expect(await screen.findAllByText('Second match')).not.toHaveLength(0);
  finishVote({ data: match('B') });
  await new Promise((r) => setTimeout(r, 20));
  expect(screen.queryByText('Claude Opus 5.5 is better')).not.toBeInTheDocument();
  expect(screen.getAllByText('Second match')).not.toHaveLength(0);

  fireEvent.click(screen.getByRole('button', { name: 'A is better' }));
  await waitFor(() => expect(post).toHaveBeenLastCalledWith('/arena/matches/m2/vote', { round: 0, choice: 'A' }));
});

it('shows a vote bar for every finished round', async () => {
  const two = match('');
  two.rounds.push({ ...two.rounds[0], index: 1, prompt: 'And spinlocks?' });
  vi.spyOn(api, 'get').mockResolvedValue({ data: two });
  const post = vi.spyOn(api, 'post').mockResolvedValue({ data: two });

  renderAt('/arena/m1');
  const buttons = await screen.findAllByRole('button', { name: 'A is better' });
  expect(buttons).toHaveLength(2);
  fireEvent.click(buttons[0]);
  await waitFor(() => expect(post).toHaveBeenCalledWith('/arena/matches/m1/vote', { round: 0, choice: 'A' }));
});

it('keeps a follow-up draft when the server refuses it', async () => {
  vi.spyOn(api, 'get').mockResolvedValue({ data: match('') });
  vi.spyOn(api, 'post').mockRejectedValue(new Error('busy'));

  renderAt('/arena/m1');
  const box = await screen.findByRole('textbox', { name: 'Follow-up' });
  fireEvent.change(box, { target: { value: 'Now in Rust' } });
  fireEvent.click(screen.getByRole('button', { name: 'Send to all' }));
  expect(await screen.findByRole('alert')).toBeInTheDocument();
  expect(box).toHaveValue('Now in Rust');
});

it('opens the editor fresh for each prompt set', async () => {
  const set = (id: string, name: string) => ({ id, name, category: 'general', prompts: [`${name} prompt`], last_run: {}, created: '' });
  vi.spyOn(api, 'get').mockImplementation(async (path) => {
    if (path === '/arena/options') return { data: OPTIONS };
    if (String(path).startsWith('/arena/sets')) return { data: { sets: [set('s1', 'Support'), set('s2', 'Research')] } };
    if (path === '/arena/matches') return { data: { matches: [] } };
    return { data: { rows: [], votes: 0, verdicts: 0, category: 'all' } };
  });

  renderAt('/arena?tab=sets');
  const edits = await screen.findAllByRole('button', { name: 'Edit' });
  fireEvent.click(edits[0]);
  expect(screen.getByRole('textbox', { name: 'Name' })).toHaveValue('Support');
  fireEvent.click(edits[1]);
  expect(screen.getByRole('textbox', { name: 'Name' })).toHaveValue('Research');
});
