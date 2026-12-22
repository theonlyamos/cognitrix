import { describe, expect, it, vi } from 'vitest';
import { render, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { SwarmCard } from './SwarmCard';
import type { Swarm, SwarmWorker } from '@/lib/swarms';

vi.mock('@/lib/api', () => ({
  api: {
    get: vi.fn().mockResolvedValue({ data: {
      models: [{ provider: 'google', model: 'gemini-4-neon', size: 'medium', tags: [], efforts: ['low', 'medium', 'high'], price_in: 3, price_out: 15, notes: true }],
      kinds: {}, efforts: ['low', 'medium', 'high', 'xhigh'],
    } }),
    post: vi.fn(),
  },
}));

const worker = (name: string, patch: Partial<SwarmWorker> = {}): SwarmWorker => ({
  id: name, name, role: 'Researcher', agent_id: 'a2', agent_name: 'Researcher', model: '', brief: `find ${name}`,
  depends_on: [], may_edit: false, status: 'running', stalled: false, chat_id: `chat-${name}`, summary: '', error: '',
  tokens: 1200, review: '', changed: 0, branch: '', merged: false, added_by: '', last_step: 'Web Search', ...patch,
});

const swarm = (patch: Partial<Swarm> = {}): Swarm => ({
  id: 's1', session_id: 'c1', agent_name: 'Assistant', title: 'Pricing research', mode: 'fanout', status: 'running',
  stop_reason: '', judge: {},
  ledger: { total: 3, done: 1, failed: 0, stopped: 0, running: 1, queued: 1, tokens: 5200, token_budget: 2_000_000 },
  started_at: '', finished_at: '',
  workers: [
    worker('acme', { status: 'done', summary: 'Acme charges $10 a seat.', last_step: '' }),
    worker('globex'),
    worker('initech', { status: 'queued', chat_id: '', depends_on: ['acme'], last_step: '' }),
  ],
  ...patch,
});

describe('SwarmCard', () => {
  it('shows progress and what each worker is doing, and stops one worker or all', async () => {
    const user = userEvent.setup();
    const onStop = vi.fn();
    const onStopWorker = vi.fn();
    const onOpenChat = vi.fn();
    render(<SwarmCard swarm={swarm()} onStop={onStop} onStopWorker={onStopWorker} onOpenChat={onOpenChat} />);

    const card = screen.getByRole('region', { name: 'Helpers: Pricing research' });
    expect(within(card).getByText(/1 of 3 done/)).toBeInTheDocument();
    expect(within(card).getByRole('progressbar')).toHaveAttribute('aria-valuenow', '1');
    expect(within(card).getByText('Acme charges $10 a seat.')).toBeInTheDocument();
    expect(within(card).getByText('Using Web Search')).toBeInTheDocument();
    expect(within(card).getByText('Waits for acme')).toBeInTheDocument();

    await user.click(within(card).getAllByRole('button', { name: 'Open its chat' })[1]);
    expect(onOpenChat).toHaveBeenCalledWith('chat-globex');
    await user.click(within(card).getAllByRole('button', { name: 'Stop' })[0]);
    expect(onStopWorker).toHaveBeenCalledWith('s1', 'globex');
    await user.click(within(card).getByRole('button', { name: 'Stop all' }));
    expect(onStop).toHaveBeenCalledWith('s1');
  });

  it('is folded once finished, marks the picked attempt and offers a merge', async () => {
    const user = userEvent.setup();
    const onMerge = vi.fn().mockResolvedValue('Merged 2 changed file(s).');
    render(
      <SwarmCard
        swarm={swarm({
          status: 'done', mode: 'best_of', judge: { winner: 'attempt-2', verdict: 'Attempt 2 covers every case.' },
          ledger: { total: 2, done: 2, failed: 0, stopped: 0, running: 0, queued: 0, tokens: 900, token_budget: 0 },
          workers: [
            worker('attempt-1', { status: 'done', summary: 'First try.' }),
            worker('attempt-2', { status: 'done', summary: 'Second try.', branch: 'cognitrix-swarm/s1/attempt-2', changed: 2 }),
          ],
        })}
        onStop={vi.fn()}
        onStopWorker={vi.fn()}
        onMerge={onMerge}
      />,
    );
    expect(screen.queryByRole('button', { name: 'Stop all' })).not.toBeInTheDocument();
    expect(screen.queryByText('Second try.')).not.toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: /Pricing research/ }));
    expect(screen.getByText('PICKED')).toBeInTheDocument();
    expect(screen.getByText('Attempt 2 covers every case.')).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: 'Merge 2 changed files' }));
    expect(onMerge).toHaveBeenCalledWith('s1', 'attempt-2');
    expect(await screen.findByText('Merged 2 changed file(s).')).toBeInTheDocument();
  });
  it('shows a Project team plan: give a part to another agent, change a job, leave one out, then Start', async () => {
    const user = userEvent.setup();
    const onStartPlan = vi.fn().mockResolvedValue(undefined);
    const onStop = vi.fn();
    render(
      <SwarmCard
        swarm={swarm({
          status: 'planned', title: 'Apple Pay',
          team: [{ id: 'a1', name: 'Lead', lead: true }, { id: 'a2', name: 'Coder', lead: false }, { id: 'a3', name: 'Tester', lead: false }],
          workers: [
            worker('api', { status: 'queued', role: 'Coder', chat_id: '', may_edit: true, brief: 'add the endpoint' }),
            worker('tests', { status: 'queued', role: 'Tester', agent_id: 'a3', agent_name: 'Tester', chat_id: '', depends_on: ['api'], brief: 'test it' }),
            worker('docs', { status: 'queued', role: 'Coder', chat_id: '', brief: 'write docs' }),
          ],
        })}
        onStop={onStop}
        onStopWorker={vi.fn()}
        onStartPlan={onStartPlan}
      />,
    );
    const card = screen.getByRole('region', { name: 'Plan: Apple Pay' });
    expect(within(card).getByText('Plan · 3 parts · waiting for you')).toBeInTheDocument();
    expect(within(card).getByText('after api')).toBeInTheDocument();

    await user.selectOptions(within(card).getByRole('combobox', { name: 'Who does tests' }), 'Coder');
    await user.click(within(card).getAllByRole('button', { name: 'Edit job' })[0]);
    const job = within(card).getByRole('textbox', { name: 'Job for api' });
    await user.clear(job);
    await user.type(job, 'add the pay endpoint');
    await user.click(within(card).getAllByRole('button', { name: 'Leave out' })[2]);
    expect(within(card).getByText('Plan · 2 parts · waiting for you')).toBeInTheDocument();

    await user.click(within(card).getByRole('button', { name: 'Start 2 parts' }));
    expect(onStartPlan).toHaveBeenCalledWith('s1', [
      { name: 'tests', agent_id: 'a2' },
      { name: 'api', brief: 'add the pay endpoint' },
      { name: 'docs', remove: true },
    ]);
  });

  it('drops a plan with the plan-only call, shares changes between cards, and asks for a new agent when one left', async () => {
    const user = userEvent.setup();
    const onDropPlan = vi.fn().mockResolvedValue(undefined);
    const onStop = vi.fn();
    const plan = swarm({
      id: 's9', status: 'planned', title: 'Search', project_id: 'p1',
      team: [{ id: 'a1', name: 'Lead', lead: true }, { id: 'a2', name: 'Coder', lead: false }, { id: 'a4', name: 'Coder', lead: false }],
      workers: [
        worker('ui', { status: 'queued', role: 'Designer', agent_id: 'gone', agent_name: 'Designer', chat_id: '', brief: 'draw it' }),
        worker('api', { status: 'queued', role: 'Coder', chat_id: '', brief: 'build it' }),
      ],
    });
    render(
      <>
        <SwarmCard swarm={plan} onStop={onStop} onStopWorker={vi.fn()} onStartPlan={vi.fn()} onDropPlan={onDropPlan} />
        <SwarmCard swarm={plan} compact onStop={onStop} onStopWorker={vi.fn()} onStartPlan={vi.fn()} onDropPlan={onDropPlan} />
      </>,
    );
    const [first, second] = screen.getAllByRole('region', { name: 'Plan: Search' });
    expect(within(first).getByRole('button', { name: 'Start 2 parts' })).toBeDisabled();
    expect(within(first).getByText('Pick someone in the project for ui, or leave it out.')).toBeInTheDocument();
    // Two agents called Coder: picked by id, and the other card follows.
    await user.selectOptions(within(first).getByRole('combobox', { name: 'Who does ui' }), 'a4');
    expect(within(second).getByRole('combobox', { name: 'Who does ui' })).toHaveValue('a4');
    expect(within(second).getByRole('button', { name: 'Start 2 parts' })).toBeEnabled();
    await user.click(within(second).getAllByRole('button', { name: 'Leave out' })[1]);
    expect(within(first).getByRole('button', { name: 'Start 1 part' })).toBeInTheDocument();

    await user.click(within(first).getByRole('button', { name: 'Drop plan' }));
    expect(onDropPlan).toHaveBeenCalledWith('s9');
    expect(onStop).not.toHaveBeenCalled();
  });

  it('says when a coding CLI cannot run here, for whoever is picked, and on the finished part', async () => {
    const user = userEvent.setup();
    const note = 'Claude Code runs only in the desktop app, not on this server, so this part will use claude-sonnet-5-5 instead.';
    const plan = swarm({
      id: 's10', status: 'planned', title: 'Audit', project_id: 'p1',
      team: [{ id: 'a1', name: 'Lead', lead: true }, { id: 'a2', name: 'Coder', lead: false, cli_note: note, cli_note_look: note }],
      workers: [
        worker('cli', { status: 'queued', agent_id: 'a2', chat_id: '', cli_note: note }),
        worker('docs', { status: 'queued', agent_id: 'a1', chat_id: '' }),
      ],
    });
    const { unmount } = render(<SwarmCard swarm={plan} onStop={vi.fn()} onStopWorker={vi.fn()} onStartPlan={vi.fn()} />);
    expect(screen.getAllByText(note)).toHaveLength(1);
    // The second part given to the same agent warns too.
    await user.selectOptions(screen.getByRole('combobox', { name: 'Who does docs' }), 'a2');
    expect(screen.getAllByText(note)).toHaveLength(2);
    unmount();
    const ran = swarm({ workers: [worker('cli', { status: 'done', model: 'claude-sonnet-5-5',
      instead_of: 'Claude Code runs only in the desktop app, not on this server' })] });
    render(<SwarmCard swarm={{ ...ran, workers: [
      ...ran.workers,
      worker('raw', { status: 'done', review: 'failed' }),
      worker('detailed', { status: 'done', review: 'failed', review_notes: 'The review could not run: Google is out of credit.' }),
    ] }}
      onStop={vi.fn()} onStopWorker={vi.fn()} />);
    expect(screen.getByText('Worked on claude-sonnet-5-5: Claude Code runs only in the desktop app, not on this server.')).toBeInTheDocument();
    expect(screen.getAllByText('Not checked: the review could not run.')).toHaveLength(2);
    const reason = screen.getByText('The review could not run: Google is out of credit.');
    expect(reason).toBeInTheDocument();
    expect(reason.parentElement).toHaveAttribute('title', 'The review could not run: Google is out of credit.');
  });

  it('shows each helper\'s model, effort and cost, a fallback, a cap, and lets a plan change model and effort', async () => {
    const user = userEvent.setup();
    const { unmount } = render(<SwarmCard swarm={swarm({
      workers: [
        worker('scout', { status: 'done', temporary: true, model: 'gemini-3.5-flash-lite', effort: 'low', cost: 0.031, last_step: '' }),
        worker('judge', { status: 'done', fallback: 'gemini-4-carbon failed: model retired', last_step: '' }),
        worker('reader', { status: 'done', cut_short: true, max_tokens: 60000, last_step: '' }),
        worker('writer', { status: 'running', cap_warned: true, max_tokens: 200000 }),
      ],
    })} onStop={vi.fn()} onStopWorker={vi.fn()} />);
    expect(screen.getByText(/made for this job · gemini-3.5-flash-lite · low effort · done · 1k tokens · \$0\.03/)).toBeInTheDocument();
    expect(screen.getByText('Ran on its agent’s own model: gemini-4-carbon failed: model retired')).toBeInTheDocument();
    expect(screen.getByText('Reached its 60k token cap; its result is what it had so far.')).toBeInTheDocument();
    expect(screen.getByText('Near its 200k token cap; wrapping up.')).toBeInTheDocument();
    unmount();

    const onStartPlan = vi.fn().mockResolvedValue(undefined);
    render(<SwarmCard swarm={swarm({
      status: 'planned', title: 'Prices',
      workers: [worker('scout', { status: 'queued', chat_id: '', temporary: true, instructions: 'You compare prices.', model: 'claude-haiku-5-5', effort: 'low' })],
    })} onStop={vi.fn()} onStopWorker={vi.fn()} onStartPlan={onStartPlan} />);
    const card = screen.getByRole('region', { name: 'Plan: Prices' });
    await user.click(within(card).getByRole('button', { name: 'Edit job' }));
    expect(await within(card).findByRole('option', { name: 'google/gemini-4-neon ($3 / $15 per 1M)' })).toBeInTheDocument();
    await user.selectOptions(within(card).getByRole('combobox', { name: 'Model' }), 'same');
    await user.selectOptions(within(card).getByRole('combobox', { name: 'Effort' }), 'high');
    const instructions = within(card).getByRole('textbox', { name: 'Instructions for scout' });
    expect(instructions).toHaveValue('You compare prices.');
    await user.click(within(card).getByRole('button', { name: 'Start 1 part' }));
    expect(onStartPlan).toHaveBeenCalledWith('s1', [{ name: 'scout', model: 'same', effort: 'high' }]);
  });
});
