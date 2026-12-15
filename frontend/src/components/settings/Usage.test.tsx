import { describe, expect, it, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import { UsageSettings, formatCost, formatTokens } from './Usage';

const get = vi.hoisted(() => vi.fn());
vi.mock('@/lib/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/api')>()),
  api: { get },
}));

const totals = { calls: 3, prompt_tokens: 1_500_000, completion_tokens: 20_000, cached_tokens: 750_000, cache_write_tokens: 0, cost: 4.2, unpriced_tokens: 0, api_cost: 9.5, api_unpriced_tokens: 0, cache_saved: 2.25 };
const part = { prompt_tokens: 1_000_000, completion_tokens: 15_000, cached_tokens: 700_000, cost: 0, api_cost: 5.3 };
const summary = (over = {}) => ({
  days: 30,
  prices_available: true,
  total: totals,
  by_day: [
    { ...totals, day: '2026-11-08', calls: 0, cost: 0, api_cost: 0, prompt_tokens: 0, completion_tokens: 0, cached_tokens: 0, models: {}, agents: {} },
    { ...totals, day: '2026-11-09',
      models: { 'claude-code/opus': part, 'anthropic/claude-opus-5-5': { ...part, prompt_tokens: 500_000, completion_tokens: 5_000, cached_tokens: 50_000, cost: 4.2, api_cost: 4.2 } },
      agents: { a1: { ...part, prompt_tokens: 1_500_000, completion_tokens: 20_000, cached_tokens: 750_000, cost: 4.2, api_cost: 9.5 } } },
  ],
  by_model: [
    { ...totals, provider: 'claude-code', model: 'opus', prompt_tokens: 1_000_000, completion_tokens: 15_000, cached_tokens: 700_000, cost: 0, unpriced_tokens: 1_015_000, api_cost: 5.3 },
    { ...totals, provider: 'anthropic', model: 'claude-opus-5-5', prompt_tokens: 500_000, completion_tokens: 5_000, cached_tokens: 50_000, cost: 4.2, api_cost: 4.2 },
  ],
  by_agent: [{ ...totals, agent_id: 'a1', agent_name: 'Assistant' }],
  ...over,
});

beforeEach(() => { get.mockReset(); localStorage.clear(); });

describe('usage formatting', () => {
  it('shortens tokens and keeps tiny costs honest', () => {
    expect(formatTokens(950)).toBe('950');
    expect(formatTokens(1_500)).toBe('1.5k');
    expect(formatTokens(2_300_000)).toBe('2.3M');
    expect(formatCost(0)).toBe('$0.00');
    expect(formatCost(0.004)).toBe('under $0.01');
    expect(formatCost(4.2)).toBe('$4.20');
    expect(formatCost(-0.001)).toBe('$0.00');
    expect(formatCost(-3)).toBe('$0.00');
    expect(formatCost(Number.NaN)).toBe('$0.00');
  });
});

describe('UsageSettings', () => {
  it('starts on tokens, with tiles, the day chart, panels and the output strip', async () => {
    get.mockResolvedValue({ data: summary() });
    render(<UsageSettings />);
    expect(await screen.findByText('Tokens per day')).toBeInTheDocument();
    expect(screen.getByText('50% read from cache')).toBeInTheDocument();
    expect(screen.getByText('20k out')).toBeInTheDocument();
    expect(screen.getAllByText('opus').length).toBeGreaterThan(0);
    expect(screen.getByText('Assistant')).toBeInTheDocument();
    expect(screen.getByText('2026-11-09: 1.5M, 20k out')).toBeInTheDocument();
    expect(screen.getByText(/750k of 1.5M input read from cache/)).toBeInTheDocument();

    fireEvent.click(screen.getByRole('radio', { name: '7 days' }));
    await waitFor(() => expect(get).toHaveBeenLastCalledWith('/usage', { params: { days: 7 } }));
  });

  it('switches to cost: paid next to what plan use is worth at API prices', async () => {
    get.mockResolvedValue({ data: summary() });
    render(<UsageSettings />);
    fireEvent.click(await screen.findByRole('radio', { name: 'Cost' }));
    expect(screen.getByText('Cost per day at API prices')).toBeInTheDocument();
    expect(screen.getByText('you paid $4.20, plans covered the rest')).toBeInTheDocument();
    expect(screen.getByText('$5.30 covered by plans')).toBeInTheDocument();
    expect(screen.getByText('$2.25')).toBeInTheDocument();
    // Remembered for next time.
    expect(localStorage.getItem('usage.metric')).toBe('cost');
  });

  it('splits the day chart by agent or by type', async () => {
    get.mockResolvedValue({ data: summary() });
    render(<UsageSettings />);
    fireEvent.click(await screen.findByRole('radio', { name: 'Type' }));
    expect(screen.getByText(/^New input/)).toBeInTheDocument();
    expect(screen.getByText(/^Output, below the line/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole('radio', { name: 'Agent' }));
    expect(screen.getAllByText(/^Assistant/).length).toBe(2);
  });

  it('gives every model the chart shows its own colour, even past five', async () => {
    // Ranked by API cost m0..m5, but by tokens m4 and m5 lead.
    const models = [0, 1, 2, 3, 4, 5].map((i) => ({
      ...totals, provider: 'p', model: `m${i}`, api_cost: 60 - i * 10,
      prompt_tokens: i >= 4 ? 5_000_000 : 1_000 * (6 - i), completion_tokens: 0,
    }));
    const day = { ...totals, day: '2026-11-09', models: Object.fromEntries(models.map((m) => [`p/${m.model}`, { prompt_tokens: m.prompt_tokens, completion_tokens: 0, cached_tokens: 0, cost: 0, api_cost: m.api_cost }])), agents: {} };
    get.mockResolvedValue({ data: summary({ by_model: models, by_day: [day] }) });
    render(<UsageSettings />);
    await screen.findByText('Tokens per day');
    const legend = (name: string) => screen.getByText((_, el) => el?.tagName === 'SPAN' && !!el.textContent?.startsWith(`${name} `) && !!el.querySelector('i'));
    const colours = ['m4', 'm5', 'm0', 'm1', 'Other'].map((n) => legend(n).querySelector('i')!.getAttribute('style'));
    expect(new Set(colours).size).toBe(5);
  });

  it('shows tokens only when prices could not be loaded', async () => {
    get.mockResolvedValue({ data: summary({ prices_available: false }) });
    render(<UsageSettings />);
    expect(await screen.findByText('Tokens per day')).toBeInTheDocument();
    expect(screen.queryByRole('radio', { name: 'Cost' })).not.toBeInTheDocument();
    expect(screen.getByText(/could not be loaded/)).toBeInTheDocument();
  });

  it('says so when nothing has been used yet', async () => {
    const empty = { ...totals, calls: 0, prompt_tokens: 0, completion_tokens: 0, cached_tokens: 0, cost: 0 };
    get.mockResolvedValue({ data: summary({ total: empty, by_model: [], by_agent: [] }) });
    render(<UsageSettings />);
    expect(await screen.findByText(/Nothing yet for this period/)).toBeInTheDocument();
  });

  it('renders provider totals and splits the day chart by provider', async () => {
    const withProviders = summary({
      by_day: [
        { ...totals, day: '2026-11-08', calls: 0, cost: 0, api_cost: 0, prompt_tokens: 0, completion_tokens: 0, cached_tokens: 0, providers: {}, models: {}, agents: {} },
        {
          ...totals,
          day: '2026-11-09',
          providers: {
            'claude-code': part,
            anthropic: { ...part, prompt_tokens: 500_000, completion_tokens: 5_000, cached_tokens: 50_000, cost: 4.2, api_cost: 4.2 },
          },
          models: {
            'claude-code/opus': part,
            'anthropic/claude-opus-5-5': { ...part, prompt_tokens: 500_000, completion_tokens: 5_000, cached_tokens: 50_000, cost: 4.2, api_cost: 4.2 },
          },
          agents: { a1: { ...part, prompt_tokens: 1_500_000, completion_tokens: 20_000, cached_tokens: 750_000, cost: 4.2, api_cost: 9.5 } },
        },
      ],
      by_provider: [
        { ...totals, provider: 'claude-code', calls: 2, prompt_tokens: 1_000_000, completion_tokens: 15_000, cached_tokens: 700_000, cost: 0, unpriced_tokens: 1_015_000, api_cost: 5.3 },
        { ...totals, provider: 'anthropic', calls: 1, prompt_tokens: 500_000, completion_tokens: 5_000, cached_tokens: 50_000, cost: 4.2, api_cost: 4.2 },
      ],
    });
    get.mockResolvedValue({ data: withProviders });
    render(<UsageSettings />);

    const byProvider = await screen.findByRole('region', { name: 'By provider' });
    expect(byProvider).toHaveTextContent('BY PROVIDER');
    expect(byProvider).toHaveTextContent('Claude Code');
    expect(byProvider).toHaveTextContent('2 model calls · $0.00 / $5.30');
    expect(byProvider).toHaveTextContent('Anthropic');
    expect(byProvider).toHaveTextContent('1 model call · $4.20');

    fireEvent.click(screen.getByRole('radio', { name: 'Provider' }));
    expect(localStorage.getItem('usage.split')).toBe('provider');
    const legend = (name: string) => screen.getByText((_, el) => el?.tagName === 'SPAN' && !!el.textContent?.startsWith(`${name} `) && !!el.querySelector('i'));
    expect(legend('Claude Code')).toHaveTextContent('1.0M');
    expect(legend('Anthropic')).toHaveTextContent('500k');

    fireEvent.click(screen.getByRole('radio', { name: 'Cost' }));
    expect(byProvider).toHaveTextContent('2 model calls · 1.0M · $0.00 paid');
    expect(byProvider).toHaveTextContent('$5.30');
    expect(legend('Claude Code')).toHaveTextContent('$5.30');
    expect(legend('Anthropic')).toHaveTextContent('$4.20');
  });

  it('handles legacy responses without by_provider by hiding Provider split and falling back to type', async () => {
    localStorage.setItem('usage.split', 'provider');
    get.mockResolvedValue({ data: summary() });
    render(<UsageSettings />);
    expect(await screen.findByText('Tokens per day')).toBeInTheDocument();
    expect(screen.queryByRole('region', { name: 'By provider' })).not.toBeInTheDocument();
    expect(screen.queryByRole('radio', { name: 'Provider' })).not.toBeInTheDocument();
    // Saved 'provider' preference falls back to 'type' so the chart never renders blank.
    expect(screen.getByRole('radio', { name: 'Type' })).toHaveAttribute('aria-checked', 'true');
    expect(screen.getByText(/^New input/)).toBeInTheDocument();
  });
});
