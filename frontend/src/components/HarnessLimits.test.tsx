import { beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { CliLimitsCard, LimitsGauge, OutOfUsageCard } from './HarnessLimits';
import { cliFor, forgetLimits, paceOf, resetIn, resetLimitsStore, toneOf } from '@/lib/harnessLimits';

const get = vi.hoisted(() => vi.fn());
const post = vi.hoisted(() => vi.fn());
const del = vi.hoisted(() => vi.fn());
vi.mock('@/lib/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/api')>()),
  api: { get, post, delete: del },
}));

const inHours = (h: number) => new Date(Date.now() + h * 3_600_000).toISOString();

const claude = (over = {}) => ({
  key: 'claude-code', label: 'Claude Code', installed: true, reports_limits: true, plan: 'Max',
  checked_at: new Date().toISOString(), error: '', hit: null,
  windows: [
    { id: 'five_hour', label: '5-hour session', used: 62, resets_at: inHours(1.8), minutes: 300, kind: 'session' },
    { id: 'seven_day', label: 'Weekly', used: 41, resets_at: inHours(96), minutes: 10080, kind: 'weekly' },
    { id: 'seven_day_fable', label: 'Weekly · Fable', used: 84, resets_at: inHours(96), minutes: 10080, kind: 'weekly' },
  ],
  ...over,
});

function answer(clis: unknown[], extra: Record<string, unknown> = {}) {
  get.mockImplementation((path: string) => {
    if (path === '/usage/harness-limits') return Promise.resolve({ data: { clis, now: new Date().toISOString() } });
    if (path in extra) return Promise.resolve({ data: extra[path] });
    return Promise.resolve({ data: {} });
  });
}

beforeEach(() => {
  get.mockReset(); post.mockReset(); del.mockReset();
  localStorage.clear();
  resetLimitsStore();
});

describe('limit helpers', () => {
  it('colours, pace and countdown', () => {
    expect([toneOf(10), toneOf(80), toneOf(97)]).toEqual(['ok', 'warn', 'bad']);
    const w = { id: 'x', label: 'x', used: 90, resets_at: inHours(4), minutes: 300, kind: 'session' };
    expect(paceOf(w)).toBe('ahead'); // 20% of the window passed, 90% used
    expect(paceOf({ ...w, used: 5 })).toBe('under');
    expect(resetIn(inHours(1.5))).toMatch(/1 h (29|30) m/);
    expect(resetIn(inHours(30))).toBe('');
  });
});

describe('chat box gauge', () => {
  it('shows the tightest window and every window when opened', async () => {
    answer([claude()]);
    render(<MemoryRouter><LimitsGauge provider="claude-code" /></MemoryRouter>);
    const button = await screen.findByRole('button', { name: /Claude Code plan limits: 16% left/ });
    fireEvent.click(button);
    expect(await screen.findByRole('dialog', { name: 'Claude Code plan limits' })).toBeTruthy();
    expect(screen.getByText('Weekly · Fable')).toBeTruthy();
    expect(screen.getByText('5-hour session')).toBeTruthy();
    expect(screen.getAllByText('Ahead of pace').length).toBeGreaterThan(0);
  });

  it("prefers this computer's CLI over sandbox, and falls back to sandbox when local is absent", () => {
    const sandbox = claude({ where: 'sandbox', plan: 'Pro' });
    expect(cliFor({ clis: [sandbox], now: '' }, 'claude-code')).toBe(sandbox);
    const local = claude({ where: 'computer' });
    expect(cliFor({ clis: [sandbox, local], now: '' }, 'claude-code')).toBe(local);
    render(<CliLimitsCard cli={sandbox} />);
    expect(screen.getByText('Claude Code · in your sandbox')).toBeTruthy();
  });

  it("drops an answer that arrives after a sign-out (it may be someone else's)", async () => {
    const releases: ((v: unknown) => void)[] = [];
    get.mockImplementation(() => new Promise((resolve) => { releases.push(resolve); }));
    const { rerender } = render(<MemoryRouter><LimitsGauge provider="claude-code" /></MemoryRouter>);
    await waitFor(() => expect(get).toHaveBeenCalled());
    forgetLimits(); // asks again for whoever is signed in now
    releases[0]({ data: { clis: [claude()], now: new Date().toISOString() } });
    await Promise.resolve();
    rerender(<MemoryRouter><LimitsGauge provider="claude-code" /></MemoryRouter>);
    expect(screen.queryByRole('button', { name: /Claude Code plan limits/ })).toBeNull();
    // The new person's own answer does show.
    releases[1]({ data: { clis: [claude()], now: new Date().toISOString() } });
    expect(await screen.findByRole('button', { name: /Claude Code plan limits/ })).toBeTruthy();
  });

  it('is not shown for agents on a model API', () => {
    answer([claude()]);
    const { container } = render(<MemoryRouter><LimitsGauge provider="anthropic" /></MemoryRouter>);
    expect(container.textContent).toBe('');
    expect(get).not.toHaveBeenCalled();
  });
});

describe('out-of-usage card', () => {
  const hit = { window: 'seven_day_fable', resets_at: inHours(2), at: new Date().toISOString(), message: 'limit' };
  const failed = { turn: 3, text: 'Run the migration' };
  const fallbacks = {
    plans: [{ provider: 'codex', model: 'gpt-6.2-sol', label: 'Codex', plan: 'ChatGPT Pro', left: 17 }],
    api: [{ provider: 'anthropic', model: 'claude-fable-5-2' }],
    blocked: true, back_at: inHours(20), window: 'seven_day_fable',
  };
  const card = (over: Partial<Parameters<typeof OutOfUsageCard>[0]> = {}) => (
    <MemoryRouter>
      <OutOfUsageCard provider="claude-code" model="claude-fable-5-2" agentLlm={{ provider: 'claude-code', model: 'claude-fable-5-2' }}
        sessionId="s1" failedTurn={failed} busy={false} onUse={() => {}} {...over} />
    </MemoryRouter>
  );

  it('offers sending at the reset, another plan and the API', async () => {
    answer([claude({ hit })], {
      '/usage/harness-limits/fallbacks': fallbacks,
      '/usage/harness-limits/waiting': { waiting: [] },
    });
    post.mockResolvedValue({ data: { id: 'h1', at: inHours(20), session_id: 's1' } });
    const onUse = vi.fn();
    render(card({ onUse }));
    expect(await screen.findByText(/Claude Code is out of usage until/)).toBeTruthy();
    expect(screen.getByText(/Weekly · Fable limit \(Max\) ran out/)).toBeTruthy();
    fireEvent.click(await screen.findByRole('button', { name: 'Use Codex · ChatGPT Pro' }));
    await waitFor(() => expect(onUse).toHaveBeenCalledWith({ provider: 'codex', model: 'gpt-6.2-sol' }));
    fireEvent.click(screen.getByRole('button', { name: /with your Anthropic key/ }));
    await waitFor(() => expect(onUse).toHaveBeenLastCalledWith({ provider: 'anthropic', model: 'claude-fable-5-2' }));
    fireEvent.click(screen.getByRole('button', { name: /^Send at / }));
    await waitFor(() => expect(post).toHaveBeenCalledWith('/usage/harness-limits/waiting', {
      session_id: 's1', turn: 3, expected: 'Run the migration', provider: 'claude-code', model: 'claude-fable-5-2',
    }));
    expect(await screen.findByRole('button', { name: "Don't send it" })).toBeTruthy();
  });

  it('takes a held message out of the queue before answering it another way', async () => {
    answer([claude({ hit })], {
      '/usage/harness-limits/fallbacks': fallbacks,
      '/usage/harness-limits/waiting': { waiting: [{ id: 'h1', at: inHours(20), session_id: 's1' }] },
    });
    const order: string[] = [];
    del.mockImplementation(() => { order.push('cancel'); return Promise.resolve({ data: { ok: true } }); });
    const onUse = vi.fn(() => { order.push('use'); });
    render(card({ onUse }));
    await screen.findByRole('button', { name: "Don't send it" });
    fireEvent.click(screen.getByRole('button', { name: 'Use Codex · ChatGPT Pro' }));
    await waitFor(() => expect(order).toEqual(['cancel', 'use']));
  });

  it("doesn't answer again when the held message can't be cancelled", async () => {
    answer([claude({ hit })], {
      '/usage/harness-limits/fallbacks': fallbacks,
      '/usage/harness-limits/waiting': { waiting: [{ id: 'h1', at: inHours(20), session_id: 's1' }] },
    });
    del.mockRejectedValue(new Error('Not found'));
    const onUse = vi.fn();
    render(card({ onUse }));
    await screen.findByRole('button', { name: "Don't send it" });
    fireEvent.click(screen.getByRole('button', { name: 'Use Codex · ChatGPT Pro' }));
    expect(await screen.findByRole('alert')).toBeTruthy();
    expect(onUse).not.toHaveBeenCalled();
  });

  it('stays away when only another model is out', async () => {
    answer([claude({ hit })], {
      '/usage/harness-limits/fallbacks': { ...fallbacks, blocked: false, back_at: null },
      '/usage/harness-limits/waiting': { waiting: [] },
    });
    const { container } = render(card({ model: 'sonnet' }));
    await waitFor(() => expect(get).toHaveBeenCalledWith('/usage/harness-limits/fallbacks', expect.anything()));
    await new Promise((r) => setTimeout(r, 0));
    expect(container.textContent).toBe('');
  });

  it('drops a hold answer that comes back after moving to another chat', async () => {
    answer([claude({ hit })], {
      '/usage/harness-limits/fallbacks': fallbacks,
      '/usage/harness-limits/waiting': { waiting: [] },
    });
    let finish: (v: unknown) => void = () => {};
    post.mockReturnValue(new Promise((r) => { finish = r; }));
    const { rerender } = render(card());
    fireEvent.click(await screen.findByRole('button', { name: /^Send at / }));
    rerender(card({ sessionId: 's2' }));
    finish({ data: { id: 'h1', at: inHours(20), session_id: 's1' } });
    await new Promise((r) => setTimeout(r, 0));
    expect(screen.queryByRole('button', { name: "Don't send it" })).toBeNull();
  });

  it('keeps a held message cancellable after the limit clears', async () => {
    answer([claude()], { '/usage/harness-limits/waiting': { waiting: [{ id: 'h1', at: inHours(1), session_id: 's1' }] } });
    del.mockResolvedValue({ data: { ok: true } });
    render(card({ provider: 'anthropic', failedTurn: null }));
    fireEvent.click(await screen.findByRole('button', { name: "Don't send it" }));
    await waitFor(() => expect(del).toHaveBeenCalledWith('/usage/harness-limits/waiting/h1'));
  });

  it('stays away when the CLI has room', async () => {
    answer([claude()]);
    const { container } = render(card({ model: '', failedTurn: null }));
    await waitFor(() => expect(get).toHaveBeenCalled());
    expect(container.textContent).toBe('');
  });
});
