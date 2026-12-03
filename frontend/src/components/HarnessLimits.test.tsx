import { beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { LimitsGauge, OutOfUsageCard } from './HarnessLimits';
import { paceOf, resetIn, resetLimitsStore, toneOf } from '@/lib/harnessLimits';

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

  it('is not shown for agents on a model API', () => {
    answer([claude()]);
    const { container } = render(<MemoryRouter><LimitsGauge provider="anthropic" /></MemoryRouter>);
    expect(container.textContent).toBe('');
    expect(get).not.toHaveBeenCalled();
  });
});

describe('out-of-usage card', () => {
  const hit = { window: 'seven_day_fable', resets_at: inHours(2), at: new Date().toISOString(), message: 'limit' };

  it('offers sending at the reset, another plan and the API', async () => {
    answer([claude({ hit })], {
      '/usage/harness-limits/fallbacks': {
        plans: [{ provider: 'codex', model: 'gpt-6.2-sol', label: 'Codex', plan: 'ChatGPT Pro', left: 17 }],
        api: [{ provider: 'anthropic', model: 'claude-fable-5-2' }],
      },
      '/usage/harness-limits/waiting': { waiting: [] },
    });
    post.mockResolvedValue({ data: { id: 'h1', at: inHours(2), session_id: 's1' } });
    const onUse = vi.fn();
    render(
      <MemoryRouter>
        <OutOfUsageCard provider="claude-code" model="claude-fable-5-2" agentLlm={{ provider: 'claude-code', model: 'claude-fable-5-2' }}
          sessionId="s1" lastText="Run the migration" busy={false} onUse={onUse} />
      </MemoryRouter>,
    );
    expect(await screen.findByText(/Claude Code is out of usage until/)).toBeTruthy();
    expect(screen.getByText(/Weekly · Fable limit \(Max\) ran out/)).toBeTruthy();
    fireEvent.click(await screen.findByRole('button', { name: 'Use Codex · ChatGPT Pro' }));
    expect(onUse).toHaveBeenCalledWith({ provider: 'codex', model: 'gpt-6.2-sol' });
    fireEvent.click(screen.getByRole('button', { name: /with your Anthropic key/ }));
    expect(onUse).toHaveBeenLastCalledWith({ provider: 'anthropic', model: 'claude-fable-5-2' });
    fireEvent.click(screen.getByRole('button', { name: /^Send at / }));
    await waitFor(() => expect(post).toHaveBeenCalledWith('/usage/harness-limits/waiting', {
      session_id: 's1', text: 'Run the migration', provider: 'claude-code', model: 'claude-fable-5-2',
    }));
    expect(await screen.findByRole('button', { name: "Don't send it" })).toBeTruthy();
  });

  it('keeps a held message cancellable after the limit clears', async () => {
    answer([claude()], { '/usage/harness-limits/waiting': { waiting: [{ id: 'h1', at: inHours(1), session_id: 's1', text: 'hi' }] } });
    del.mockResolvedValue({ data: { ok: true } });
    render(
      <MemoryRouter>
        <OutOfUsageCard provider="anthropic" model="claude-fable-5-2" sessionId="s1" lastText="" busy={false} onUse={() => {}} />
      </MemoryRouter>,
    );
    fireEvent.click(await screen.findByRole('button', { name: "Don't send it" }));
    await waitFor(() => expect(del).toHaveBeenCalledWith('/usage/harness-limits/waiting/h1'));
  });

  it('stays away when the CLI has room', async () => {
    answer([claude()]);
    const { container } = render(
      <MemoryRouter>
        <OutOfUsageCard provider="claude-code" model="" sessionId="s1" lastText="hi" busy={false} onUse={() => {}} />
      </MemoryRouter>,
    );
    await waitFor(() => expect(get).toHaveBeenCalled());
    expect(container.textContent).toBe('');
  });
});
