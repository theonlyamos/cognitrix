import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { InfoCard } from '@/components/cards/InfoCard';
import { PanelButton, PanelCard } from '@/components/cards/PanelCard';
import { StageProvider, useStage } from '@/context/StageContext';
import { api } from '@/lib/api';
import {
  buttonMessage,
  classifyCardImageUrl,
  isSafeCardLinkUrl,
  onCardAction,
  parseCard,
  parsePress,
} from '@/lib/cards';
import { clearCardStateStoreForTests } from '@/lib/cardStateStore';
import {
  clearInteractiveCardRegistry,
  getInteractiveCard,
  renderCardToMarkdown,
} from '@/lib/interactiveCardRegistry';
import { parseChatEntries, toChatMessages } from '@/lib/transcript';

const RAW = {
  id: 'card_abc',
  title: 'Weekly sales',
  subtitle: 'Nov 7-13',
  blocks: [
    { type: 'fields', items: [{ label: 'Revenue', value: '$48,210', change: '+12%', tone: 'good' }, { label: 'Refunds', value: '1.8%', change: '+0.6 pt', tone: 'bad' }] },
    { type: 'chart', kind: 'bar', title: 'Revenue by day', unit: '$k', labels: ['Mon', 'Tue'], series: [{ name: 'Revenue', values: [5.1, 6.2] }] },
    { type: 'table', title: 'Top products', columns: ['Product', 'Units'], rows: [['Linen shirt', '212']], numeric: [false, true] },
    { type: 'actions', buttons: [{ label: 'Email to team', action: 'email_team', style: 'primary' }, { label: 'Open report', url: 'https://example.com/r' }] },
    { type: 'script', code: 'alert(1)' },
  ],
};

afterEach(() => {
  localStorage.clear();
  clearCardStateStoreForTests();
  clearInteractiveCardRegistry();
  vi.restoreAllMocks();
});

describe('agent cards', () => {
  it('keeps only the shapes it knows', () => {
    const card = parseCard(RAW)!;
    expect(card.blocks.map((b) => b.type)).toEqual(['fields', 'chart', 'table', 'actions']);
    expect(parseCard({ blocks: [{ type: 'actions', buttons: [{ label: 'x', url: 'javascript:alert(1)' }] }] })).toBeNull();
    expect(parseCard('nope')).toBeNull();
  });

  it('draws the card and sends a press to the chat', async () => {
    const card = parseCard(RAW)!;
    const got = vi.fn();
    const off = onCardAction(got);
    render(<InfoCard card={card} />);
    expect(screen.getByText('Weekly sales')).toBeInTheDocument();
    expect(screen.getByText('$48,210')).toBeInTheDocument();
    expect(screen.getByText('+0.6 pt')).toHaveClass('text-danger-ink');
    expect(screen.getByRole('img', { name: 'Revenue by day' })).toBeInTheDocument();
    const link = screen.getByRole('link', { name: /Open report/ });
    expect(link).toHaveAttribute('href', 'https://example.com/r');
    expect(link).toHaveTextContent('example.com');

    await userEvent.click(screen.getByRole('button', { name: 'Email to team' }));
    expect(got).toHaveBeenCalledWith('[Pressed "Email to team" on card "Weekly sales" (action: email_team)]');
    expect(screen.getByRole('button', { name: /Email to team/ })).toHaveAttribute('aria-pressed', 'true');
    off();
  });

  it('says so when no chat can take the press', async () => {
    render(<InfoCard card={{ ...parseCard(RAW)!, id: 'card_other' }} />);
    await userEvent.click(screen.getByRole('button', { name: 'Email to team' }));
    expect(screen.getByText('Buttons work in the chat this card came from.')).toBeInTheDocument();
  });

  it('gives the buttons back when the press could not be sent', async () => {
    const off = onCardAction(() => Promise.resolve(false));
    render(<InfoCard card={{ ...parseCard(RAW)!, id: 'card_failed' }} />);
    await userEvent.click(screen.getByRole('button', { name: 'Email to team' }));
    expect(await screen.findByText(/Couldn't send that/)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Email to team' })).not.toBeDisabled();
    expect(localStorage.getItem('cognitrix:card-pressed') ?? '').not.toContain('card_failed');
    off();
  });

  it('keeps bars visible on a full chart', () => {
    const labels = Array.from({ length: 40 }, (_, i) => `d${i}`);
    const series = Array.from({ length: 4 }, (_, s) => ({ name: `s${s}`, values: labels.map((_, i) => i + s) }));
    const card = parseCard({ id: 'card_dense', title: 'Dense', blocks: [{ type: 'chart', kind: 'bar', title: 'Dense', labels, series }] })!;
    const { container } = render(<InfoCard card={card} />);
    const widths = [...container.querySelectorAll('rect')].map((r) => Number(r.getAttribute('width')));
    expect(widths.length).toBeGreaterThanOrEqual(160);
    expect(Math.min(...widths)).toBeGreaterThan(0);
  });

  it('reads a press message back', () => {
    const card = parseCard(RAW)!;
    const text = buttonMessage(card, { label: 'Look into refunds', action: 'refunds', value: 'linen' });
    expect(parsePress(text)).toEqual({ label: 'Look into refunds', card: 'Weekly sales', action: 'refunds' });
    expect(parsePress('hello')).toBeNull();
  });

  it('restores the card from a saved chat', () => {
    const messages = toChatMessages(parseChatEntries([
      { role: 'assistant', type: 'tool_calls', content: '', tool_calls: [{ name: 'Show Card', arguments: {}, tool_call_id: 't1' }] },
      { role: 'tool', tool_call_id: 't1', content: 'Showed', outcome: { status: 'success', card: RAW } },
    ]));
    expect(messages[0].tools?.[0].card?.title).toBe('Weekly sales');
  });

  it('panel cards hold facts, a body and actions', async () => {
    const approve = vi.fn();
    render(
      <PanelCard tag="approval" title="Run Bash?" fields={[{ label: 'Risk', value: 'high' }]} footer={<PanelButton kind="primary" onClick={approve}>approve</PanelButton>}>
        <pre>rm -rf build</pre>
      </PanelCard>,
    );
    const panel = screen.getByRole('heading', { name: 'Run Bash?' }).closest('section')!;
    expect(within(panel).getByText('high')).toBeInTheDocument();
    await userEvent.click(within(panel).getByRole('button', { name: 'approve' }));
    expect(approve).toHaveBeenCalled();
  });
});

describe('Show_Card v2 security & parser hardening', () => {
  it('rejects protocol-relative //evil.tld and unsafe link URLs while keeping valid internal & https links', () => {
    expect(isSafeCardLinkUrl('//evil.tld')).toBe(false);
    expect(isSafeCardLinkUrl('//evil.tld/phish')).toBe(false);
    expect(isSafeCardLinkUrl('/\\evil.tld')).toBe(false);
    expect(isSafeCardLinkUrl('javascript:alert(1)')).toBe(false);
    expect(isSafeCardLinkUrl('data:text/html,<script>alert(1)</script>')).toBe(false);
    expect(isSafeCardLinkUrl('/tasks/123')).toBe(true);
    expect(isSafeCardLinkUrl('https://example.com/path')).toBe(true);

    const parsed = parseCard({
      id: 'card_sec_links',
      title: 'Link check',
      blocks: [
        {
          type: 'actions',
          buttons: [
            { label: 'Bad proto-rel', url: '//evil.tld/steal' },
            { label: 'Bad backslash', url: '/\\evil.tld' },
            { label: 'Bad js', url: 'javascript:alert(1)' },
            { label: 'Good internal', url: '/projects/p1' },
            { label: 'Good external', url: 'https://docs.cognitrix.dev/guide' },
          ],
        },
      ],
    })!;
    expect(parsed.blocks).toHaveLength(1);
    const actions = parsed.blocks[0];
    expect(actions.type).toBe('actions');
    if (actions.type === 'actions') {
      expect(actions.buttons.map((b) => b.label)).toEqual(['Good internal', 'Good external']);
    }
  });

  it('classifies image URLs cleanly and rejects http://, //, javascript:, svg, html, and >1MB data URIs', () => {
    const tinyPng = 'data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=';
    expect(classifyCardImageUrl(tinyPng)).toEqual({ ok: true, url: tinyPng, external: false });
    expect(classifyCardImageUrl('/api/v1/artifacts/abc123/raw')).toEqual({
      ok: true,
      url: '/api/v1/artifacts/abc123/raw',
      external: false,
    });
    expect(classifyCardImageUrl('https://cdn.example.com/chart.png')).toEqual({
      ok: true,
      url: 'https://cdn.example.com/chart.png',
      external: true,
    });

    expect(classifyCardImageUrl('http://insecure.example.com/a.png').ok).toBe(false);
    expect(classifyCardImageUrl('//evil.tld/a.png').ok).toBe(false);
    expect(classifyCardImageUrl('javascript:alert(1)').ok).toBe(false);
    expect(classifyCardImageUrl('data:image/svg+xml;base64,PHN2Zz48L3N2Zz4=').ok).toBe(false);
    expect(classifyCardImageUrl('data:text/html;base64,PHNjcmlwdD4=').ok).toBe(false);
    expect(classifyCardImageUrl('/api/v1/../secret').ok).toBe(false);
    expect(classifyCardImageUrl(`data:image/png;base64,${'A'.repeat(1_000_001)}`).ok).toBe(false);
  });

  it('renders external https:// images as zero-exfiltration click-to-load placeholders', async () => {
    const tinyPng = 'data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=';
    const card = parseCard({
      id: 'card_img_sec',
      title: 'Images',
      blocks: [
        { type: 'image', url: 'https://tracker.example.com/pixel.png?k=SECRET', alt: 'Remote chart' },
        { type: 'image', url: tinyPng, alt: 'Inline png' },
        { type: 'image', url: 'http://blocked.example.com/x.png', alt: 'Blocked http' },
        { type: 'image', url: 'data:image/svg+xml;base64,PHN2Zz48L3N2Zz4=', alt: 'Blocked svg' },
      ],
    })!;

    expect(card.blocks).toHaveLength(2);
    render(<InfoCard card={card} />);

    // Inline data:image/png auto-renders, remote https:// does NOT auto-mount <img>
    expect(screen.getByAltText('Inline png')).toBeInTheDocument();
    expect(screen.queryByAltText('Remote chart')).not.toBeInTheDocument();

    const placeholder = screen.getByTestId('card-external-image-placeholder');
    expect(placeholder).toHaveTextContent('Remote chart');
    expect(placeholder).toHaveTextContent('tracker.example.com');

    // Only after explicit click does the <img> mount with no-referrer
    await userEvent.click(within(placeholder).getByRole('button', { name: 'Load image' }));
    const loadedImg = screen.getByAltText('Remote chart');
    expect(loadedImg).toHaveAttribute('src', 'https://tracker.example.com/pixel.png?k=SECRET');
    expect(loadedImg).toHaveAttribute('referrerpolicy', 'no-referrer');
  });

  it('enforces nesting depth <= 4', () => {
    const makeNested = (depth: number): Record<string, unknown> => {
      if (depth === 0) return { type: 'text', text: 'leaf' };
      return { type: 'stack', blocks: [makeNested(depth - 1)] };
    };
    const okCard = parseCard({ id: 'd4', title: 'Depth 4', blocks: [makeNested(4)] });
    expect(okCard?.blocks).toHaveLength(1);

    const tooDeep = parseCard({ id: 'd5', title: 'Depth 5', blocks: [makeNested(5)] });
    expect(tooDeep?.blocks).toHaveLength(0);
  });
});

describe('Show_Card v2 reactive calculator, controls, ops, repeat, visibleWhen & primitives', () => {
  it('runs a reactive calculator with Slider, Toggle, Select, Input, derived expressions, visibleWhen, and local ops', async () => {
    const card = parseCard({
      id: 'card_calc',
      version: 2,
      title: 'Q4 Scenario Calculator',
      state: {
        price: 100,
        qty: 5,
        discountPct: 10,
        vip: false,
        tier: 'pro',
        note: 'Base',
      },
      derived: {
        subtotal: 'state.price * state.qty',
        effectiveDiscount: 'state.vip ? state.discountPct + 5 : state.discountPct',
        total: 'round(state.subtotal * (1 - state.effectiveDiscount / 100), 2)',
        totalFmt: 'fmtCurrency(state.total, "USD", 2)',
      },
      blocks: [
        {
          type: 'fields',
          items: [
            {
              label: 'Total',
              value: { $expr: 'state.totalFmt' },
              unit: 'USD',
              tone: 'ok',
              sparkline: [320, 410, 450, 480],
            },
            { label: 'Tier', value: { $expr: 'upper(state.tier)' } },
          ],
        },
        {
          type: 'grid',
          cols: 2,
          blocks: [
            {
              type: 'slider',
              label: 'Discount',
              stateKey: 'discountPct',
              min: 0,
              max: 50,
              step: 5,
              format: 'percent',
            },
            {
              type: 'toggle',
              label: 'VIP bonus (+5%)',
              stateKey: 'vip',
              description: 'Adds extra 5% savings',
            },
            {
              type: 'select',
              label: 'Plan tier',
              stateKey: 'tier',
              options: [
                { value: 'starter', label: 'Starter' },
                { value: 'pro', label: 'Pro' },
                { value: 'team', label: 'Team' },
              ],
            },
            {
              type: 'input',
              label: 'Quantity',
              stateKey: 'qty',
              inputType: 'number',
              unit: 'seats',
              min: 1,
              max: 100,
            },
          ],
        },
        {
          type: 'callout',
          visibleWhen: 'state.vip == true',
          tone: 'ok',
          title: 'VIP active',
          text: { $expr: 'concat("Extra savings applied for ", state.note)' },
        },
        {
          type: 'actions',
          buttons: [
            {
              label: '+1 seat',
              kind: 'local',
              ops: [{ op: 'inc', key: 'qty', delta: 1, max: 100 }],
            },
            {
              label: 'Reset',
              kind: 'local',
              ops: [{ op: 'reset' }],
            },
            {
              label: 'Apply scenario',
              kind: 'agent_message',
              action: 'apply_scenario',
              style: 'primary',
              includeState: ['discountPct', 'vip', 'tier', 'total'],
            },
          ],
        },
      ],
    })!;

    const got = vi.fn();
    const off = onCardAction(got);

    render(<InfoCard card={card} sessionId="sess_calc" />);

    // Initial derived total: 100 * 5 * 0.90 = $450.00
    expect(screen.getByText('$450.00')).toBeInTheDocument();
    expect(screen.getByText('PRO')).toBeInTheDocument();
    expect(screen.getByRole('img', { name: 'Total trend' })).toBeInTheDocument();
    expect(screen.queryByText('VIP active')).not.toBeInTheDocument();

    // Drag slider from 10% -> 20%: 500 * 0.80 = $400.00
    const slider = screen.getByLabelText('Discount');
    fireEvent.change(slider, { target: { value: '20' } });
    expect(screen.getByText('$400.00')).toBeInTheDocument();

    // Toggle VIP switch on (+5% -> 25% off): 500 * 0.75 = $375.00; visibleWhen callout appears
    const toggle = screen.getByRole('switch', { name: 'VIP bonus (+5%)' });
    await userEvent.click(toggle);
    expect(toggle).toHaveAttribute('aria-checked', 'true');
    expect(screen.getByText('$375.00')).toBeInTheDocument();
    expect(screen.getByText('VIP active')).toBeInTheDocument();
    expect(screen.getByText('Extra savings applied for Base')).toBeInTheDocument();

    // Segmented select (<=4 short options renders radiogroup)
    await userEvent.click(screen.getByRole('radio', { name: 'Team' }));
    expect(screen.getByText('TEAM')).toBeInTheDocument();

    // Local inc op: qty 5 -> 6, 600 * 0.75 = $450.00 (repeatable!)
    await userEvent.click(screen.getByRole('button', { name: '+1 seat' }));
    expect(screen.getByText('$450.00')).toBeInTheDocument();
    await userEvent.click(screen.getByRole('button', { name: '+1 seat' }));
    expect(screen.getByText('$525.00')).toBeInTheDocument();

    // Send agent_message with allowlisted includeState
    await userEvent.click(screen.getByRole('button', { name: 'Apply scenario' }));
    expect(got).toHaveBeenCalledTimes(1);
    const sentMsg = got.mock.calls[0][0] as string;
    expect(sentMsg).toBe(
      '[Pressed "Apply scenario" on card "Q4 Scenario Calculator" (action: apply_scenario, state: {"discountPct":20,"vip":true,"tier":"team","total":525})]',
    );
    expect(parsePress(sentMsg)).toEqual({
      label: 'Apply scenario',
      card: 'Q4 Scenario Calculator',
      action: 'apply_scenario',
      state: { discountPct: 20, vip: true, tier: 'team', total: 525 },
    });

    // Local reset op restores initial server seed
    await userEvent.click(screen.getByRole('button', { name: 'Reset' }));
    expect(screen.getByText('$450.00')).toBeInTheDocument();
    expect(screen.queryByText('VIP active')).not.toBeInTheDocument();

    // Registered in interactiveCardRegistry
    expect(getInteractiveCard('sess_calc', 'card_calc')?.id).toBe('card_calc');
    off();
  });

  it('supports repeat blocks (capped at 50) and evaluates item/index expressions', () => {
    const manyItems = Array.from({ length: 60 }, (_, i) => ({ id: `k_${i}`, name: `Row ${i + 1}` }));
    const card = parseCard({
      id: 'card_repeat',
      version: 2,
      title: 'Repeated items',
      state: { items: manyItems },
      blocks: [
        {
          type: 'text',
          repeat: { items: 'state.items', keyExpr: 'item.id' },
          text: { $expr: 'concat(index + 1, ": ", item.name)' },
        },
      ],
    })!;

    render(<InfoCard card={card} />);
    expect(screen.getByText('1: Row 1')).toBeInTheDocument();
    expect(screen.getByText('50: Row 50')).toBeInTheDocument();
    expect(screen.queryByText('51: Row 51')).not.toBeInTheDocument();
  });

  it('renders Tabs (preserving active tab on stream), searchable/sortable/selectable Table, Diff, Code, Callout, Progress, and Embed', async () => {
    const baseSpec = {
      id: 'card_all_prims',
      version: 2,
      title: 'Deployment Inspector',
      state: { selectedRow: null },
      blocks: [
        {
          type: 'tabs',
          variant: 'pill',
          defaultTab: 'data',
          tabs: [
            {
              id: 'data',
              label: 'Data',
              blocks: [
                {
                  type: 'table',
                  title: 'Services',
                  columns: ['Service', 'Latency'],
                  rows: [
                    ['auth', '42'],
                    ['billing', '120'],
                    ['search', '18'],
                  ],
                  numeric: [false, true],
                  searchable: true,
                  sortable: true,
                  selectStateKey: 'selectedRow',
                },
              ],
            },
            {
              id: 'changes',
              label: 'Changes',
              blocks: [
                {
                  type: 'diff',
                  title: 'config.yaml',
                  before: 'replicas: 2\n',
                  after: 'replicas: 4\n',
                  layout: 'unified',
                },
                {
                  type: 'code',
                  filename: 'deploy.sh',
                  language: 'bash',
                  code: 'kubectl apply -f deploy.yaml',
                },
                {
                  type: 'callout',
                  tone: 'warn',
                  title: 'Heads up',
                  text: 'Rolling restart takes ~30s',
                },
                {
                  type: 'progress',
                  mode: 'bar',
                  label: 'Rollout',
                  value: 60,
                  max: 100,
                  tone: 'ok',
                },
              ],
            },
          ],
        },
        {
          type: 'embed',
          title: 'Live topology',
          html: '<div>Canvas</div>',
          fallback: '3 healthy nodes',
          height: 200,
        },
      ],
    };

    const card1 = parseCard(baseSpec)!;
    const { rerender } = render(<InfoCard card={card1} streaming />);

    // Embed does not mount iframe while streaming; header buttons hidden while streaming
    expect(screen.queryByTitle('Live topology')).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Save as Artifact' })).not.toBeInTheDocument();

    // Sort table ascending by Latency
    await userEvent.click(screen.getByRole('button', { name: 'Latency' }));
    const tbody = screen.getByRole('table').querySelector('tbody')!;
    const firstRowCells = within(tbody.querySelectorAll('tr')[0]).getAllByRole('cell');
    expect(firstRowCells[0]).toHaveTextContent('search');

    // Search table
    const filterInput = screen.getByRole('searchbox', { name: 'Filter Services' });
    await userEvent.type(filterInput, 'bill');
    expect(screen.getByText('billing')).toBeInTheDocument();
    expect(screen.queryByText('search')).not.toBeInTheDocument();
    await userEvent.clear(filterInput);

    // Switch to Changes tab
    await userEvent.click(screen.getByRole('tab', { name: 'Changes' }));
    expect(screen.getByText('config.yaml')).toBeInTheDocument();
    expect(screen.getByText('deploy.sh')).toBeInTheDocument();
    expect(screen.getByText('Heads up')).toBeInTheDocument();
    expect(screen.getByRole('progressbar', { name: 'Rollout' })).toHaveAttribute('aria-valuenow', '60');

    // Append a third tab on stream update -> active tab "Changes" MUST be preserved!
    const card2 = parseCard({
      ...baseSpec,
      blocks: [
        {
          ...baseSpec.blocks[0],
          tabs: [
            ...(baseSpec.blocks[0] as { tabs: unknown[] }).tabs,
            { id: 'logs', label: 'Logs', blocks: [{ type: 'text', text: 'All green' }] },
          ],
        },
        baseSpec.blocks[1],
      ],
    })!;
    rerender(<InfoCard card={card2} streaming={false} />);
    expect(screen.getByRole('tab', { name: 'Changes' })).toHaveAttribute('aria-selected', 'true');
    expect(screen.getByRole('tab', { name: 'Logs' })).toBeInTheDocument();
    expect(screen.getByTitle('Live topology')).toBeInTheDocument();
  });

  it('wires Expand in Stage & Save as Artifact header buttons and renders clean Stage mode', async () => {
    const card = parseCard({
      id: 'card_stage_promo',
      version: 2,
      title: 'Runway Planner',
      state: { months: 18 },
      derived: { summary: 'concat(state.months, " months")' },
      blocks: [
        { type: 'fields', items: [{ label: 'Runway', value: { $expr: 'state.summary' } }] },
        {
          type: 'actions',
          buttons: [{ label: 'Open big view', kind: 'stage' }],
        },
      ],
    })!;

    // Render Card markdown snapshot cleanly (no [object Object])
    const md = renderCardToMarkdown(card, { months: 24 });
    expect(md).toContain('- **Runway:** 24 months');
    expect(md).not.toContain('[object Object]');

    const postSpy = vi.spyOn(api, 'post').mockResolvedValueOnce({
      data: { id: 'art-v2', title: 'Runway Planner' },
    } as never);

    let stageState: ReturnType<typeof useStage> | null = null;
    function StageProbe() {
      stageState = useStage();
      return <InfoCard card={card} sessionId="sess_stage" />;
    }

    render(
      <MemoryRouter initialEntries={['/home']} future={{ v7_startTransition: true, v7_relativeSplatPath: true }}>
        <StageProvider>
          <StageProbe />
        </StageProvider>
      </MemoryRouter>,
    );

    const root = screen.getByTestId('info-card');
    expect(root).toHaveClass('cui-root', 'cui-container');

    // Expand in Stage header button opens interactive Stage
    await userEvent.click(screen.getByRole('button', { name: 'Expand in Stage' }));
    expect(stageState!.activeTarget).toEqual(
      expect.objectContaining({ kind: 'interactive', cardId: 'card_stage_promo' }),
    );

    // Save as Artifact header button posts evaluated Markdown
    await userEvent.click(screen.getByRole('button', { name: 'Save as Artifact' }));
    await waitFor(() => {
      expect(postSpy).toHaveBeenCalledWith(
        '/artifact-pages',
        expect.objectContaining({
          title: 'Runway Planner',
          format: 'markdown',
          content: expect.stringContaining('- **Runway:** 18 months'),
        }),
      );
    });

    // Stage mode hides inline header actions and Style C left border rule
    const { unmount } = render(<InfoCard card={card} layoutMode="stage" />);
    const stageCards = screen.getAllByTestId('info-card');
    const stageCard = stageCards[stageCards.length - 1];
    expect(stageCard).toHaveAttribute('data-layout-mode', 'stage');
    expect(stageCard.firstElementChild?.className).not.toContain('border-l-[3px]');
    unmount();
  });
});
