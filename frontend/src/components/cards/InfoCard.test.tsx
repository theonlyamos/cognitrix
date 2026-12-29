import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { CardExternalImage, InfoCard } from '@/components/cards/InfoCard';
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
import { clearCardStateStoreForTests, getCardOverrides } from '@/lib/cardStateStore';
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

  it('renders external https:// images as zero-exfiltration click-to-load placeholders backed by POST proxy blob URL', async () => {
    const tinyPng = 'data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=';
    const pngBlob = new Blob([new Uint8Array([0x89, 0x50, 0x4e, 0x47])], { type: 'image/png' });
    const postSpy = vi.spyOn(api, 'post').mockResolvedValueOnce({
      data: pngBlob,
      headers: { 'content-type': 'image/png' },
    } as never);
    const origCreate = URL.createObjectURL;
    const origRevoke = URL.revokeObjectURL;
    const createMock = vi.fn().mockReturnValueOnce('blob:https://app.local/card-img-1');
    const revokeMock = vi.fn();
    Object.defineProperty(URL, 'createObjectURL', { value: createMock, configurable: true, writable: true });
    Object.defineProperty(URL, 'revokeObjectURL', { value: revokeMock, configurable: true, writable: true });

    try {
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
      const { unmount } = render(<InfoCard card={card} />);

      // Inline data:image/png auto-renders, remote https:// does NOT auto-mount <img> or call proxy
      expect(screen.getByAltText('Inline png')).toBeInTheDocument();
      expect(screen.queryByAltText('Remote chart')).not.toBeInTheDocument();
      expect(postSpy).not.toHaveBeenCalled();

      const placeholder = screen.getByTestId('card-external-image-placeholder');
      expect(placeholder).toHaveTextContent('Remote chart');
      expect(placeholder).toHaveTextContent('tracker.example.com');

      // Only after explicit click does the proxy POST fire and mount <img src="blob:..."> with no-referrer
      await userEvent.click(within(placeholder).getByRole('button', { name: 'Load image' }));
      expect(postSpy).toHaveBeenCalledWith(
        '/media/external-image',
        { url: 'https://tracker.example.com/pixel.png?k=SECRET' },
        expect.objectContaining({ responseType: 'blob', signal: expect.any(AbortSignal) }),
      );
      const loadedImg = await screen.findByAltText('Remote chart');
      expect(loadedImg).toHaveAttribute('src', 'blob:https://app.local/card-img-1');
      expect(loadedImg.getAttribute('src')).not.toBe('https://tracker.example.com/pixel.png?k=SECRET');
      expect(loadedImg).toHaveAttribute('referrerpolicy', 'no-referrer');
      expect(createMock).toHaveBeenCalledTimes(1);

      unmount();
      expect(revokeMock).toHaveBeenCalledWith('blob:https://app.local/card-img-1');
    } finally {
      Object.defineProperty(URL, 'createObjectURL', { value: origCreate, configurable: true, writable: true });
      Object.defineProperty(URL, 'revokeObjectURL', { value: origRevoke, configurable: true, writable: true });
    }
  });

  it('clears stale blob URL and aborts in-flight fetch on CardExternalImage URL change and unmount', async () => {
    const pngBlob = new Blob([new Uint8Array([0x89, 0x50, 0x4e, 0x47])], { type: 'image/png' });
    let resolveSecond!: (value: unknown) => void;
    let secondSignal: AbortSignal | undefined;
    const postSpy = vi
      .spyOn(api, 'post')
      .mockResolvedValueOnce({ data: pngBlob, headers: { 'content-type': 'image/png' } } as never)
      .mockImplementationOnce((_path, _body, cfg) => {
        secondSignal = (cfg as { signal?: AbortSignal })?.signal;
        return new Promise((resolve) => {
          resolveSecond = resolve;
        }) as never;
      });
    const origCreate = URL.createObjectURL;
    const origRevoke = URL.revokeObjectURL;
    const createMock = vi
      .fn()
      .mockReturnValueOnce('blob:https://app.local/card-url-a')
      .mockReturnValueOnce('blob:https://app.local/card-url-b');
    const revokeMock = vi.fn();
    Object.defineProperty(URL, 'createObjectURL', { value: createMock, configurable: true, writable: true });
    Object.defineProperty(URL, 'revokeObjectURL', { value: revokeMock, configurable: true, writable: true });

    try {
      const { container, rerender, unmount } = render(
        <CardExternalImage url="https://a.example.com/1.png" alt="First" />,
      );

      await userEvent.click(screen.getByRole('button', { name: 'Load image' }));
      expect(await screen.findByAltText('First')).toHaveAttribute('src', 'blob:https://app.local/card-url-a');

      // Rapid URL prop change must immediately stop showing URL A's blob and revoke it
      rerender(<CardExternalImage url="https://b.example.com/2.png" alt="Second" />);
      expect(container.querySelectorAll('img')).toHaveLength(0);
      expect(revokeMock).toHaveBeenCalledWith('blob:https://app.local/card-url-a');
      expect(screen.getByText('b.example.com')).toBeInTheDocument();

      // Start loading B, then change URL / unmount before resolution -> aborts without leaking blob
      await userEvent.click(screen.getByRole('button', { name: 'Load image' }));
      expect(secondSignal?.aborted).toBe(false);
      unmount();
      expect(secondSignal?.aborted).toBe(true);

      await act(async () => {
        resolveSecond({ data: pngBlob, headers: { 'content-type': 'image/png' } });
      });
      expect(createMock).toHaveBeenCalledTimes(1);
      expect(postSpy).toHaveBeenCalledTimes(2);
    } finally {
      Object.defineProperty(URL, 'createObjectURL', { value: origCreate, configurable: true, writable: true });
      Object.defineProperty(URL, 'revokeObjectURL', { value: origRevoke, configurable: true, writable: true });
    }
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

    // Sort table ascending by Latency (selectable table uses role="grid" per UI-17)
    await userEvent.click(screen.getByRole('button', { name: 'Latency' }));
    const tbody = screen.getByRole('grid').querySelector('tbody')!;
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

  it('normalizes dynamic $expr tone/status and resolves $expr Progress.steps (UI-1, BE-4)', () => {
    const card = parseCard({
      id: 'card_expr_tones',
      version: 2,
      title: 'Dynamic Tones',
      state: {
        calloutTone: 'warning',
        badTone: 'not-a-tone',
        progTone: 'info',
        steps: [
          { label: 'Build', status: 'complete', detail: 'OK' },
          { label: 'Test', status: 'running' },
          { label: 'Ship', status: 'mystery' },
        ],
      },
      blocks: [
        { type: 'callout', title: 'Warn', text: 'Watch out', tone: { $expr: 'state.calloutTone' } },
        { type: 'callout', title: 'Fallback', text: 'Safe', tone: { $expr: 'state.badTone' } },
        { type: 'progress', mode: 'bar', label: 'Info bar', value: 40, max: 100, tone: { $expr: 'state.progTone' } },
        { type: 'progress', mode: 'steps', label: 'Dynamic steps', steps: { $expr: 'state.steps' } },
      ],
    })!;

    const { container } = render(<InfoCard card={card} />);
    expect(container.querySelector('[data-tone="warn"]')).toBeInTheDocument();
    expect(container.querySelector('[data-tone="neutral"]')).toBeInTheDocument();
    expect(container.querySelector('[data-progress-mode="bar"][data-tone="info"]')).toBeInTheDocument();
    expect(screen.getByText('Build')).toBeInTheDocument();
    expect(screen.getByText('Test').closest('li')).toHaveAttribute('aria-current', 'step');
    expect(screen.getByText('Ship').closest('li')).toHaveAttribute('data-step-status', 'pending');
  });

  it('resets CardExternalImage consent on url swap, revokes blob URL, blocks external:false bypass, and shows fallback on error (UI-3, SEC-4)', async () => {
    const pngBlob = new Blob([new Uint8Array([0x89, 0x50, 0x4e, 0x47])], { type: 'image/png' });
    const postSpy = vi
      .spyOn(api, 'post')
      .mockResolvedValueOnce({ data: pngBlob, headers: { 'content-type': 'image/png' } } as never)
      .mockRejectedValueOnce(new Error('502 Upstream error'));
    const origCreate = URL.createObjectURL;
    const origRevoke = URL.revokeObjectURL;
    const createMock = vi.fn().mockReturnValueOnce('blob:https://app.local/card-swap-a');
    const revokeMock = vi.fn();
    Object.defineProperty(URL, 'createObjectURL', { value: createMock, configurable: true, writable: true });
    Object.defineProperty(URL, 'revokeObjectURL', { value: revokeMock, configurable: true, writable: true });

    try {
      const cardA = parseCard({
        id: 'card_img_swap',
        title: 'Swap',
        blocks: [{ type: 'image', url: 'https://a.example.com/1.png', alt: 'Chart A', external: false }],
      })!;
      // Force external:false at runtime to verify SEC-4 defense-in-depth in InfoCard
      (cardA.blocks[0] as { external?: boolean }).external = false;

      const { rerender } = render(<InfoCard card={cardA} />);
      expect(screen.queryByAltText('Chart A')).not.toBeInTheDocument();
      expect(postSpy).not.toHaveBeenCalled();
      const loadBtn = screen.getByRole('button', { name: 'Load image' });
      expect(loadBtn.className).toContain('min-h-11');
      await userEvent.click(loadBtn);
      expect(await screen.findByAltText('Chart A')).toHaveAttribute('src', 'blob:https://app.local/card-swap-a');

      // Swapping URL must reset loaded state, revoke previous blob URL, and NOT auto-fetch the new URL
      const cardB = parseCard({
        id: 'card_img_swap',
        title: 'Swap',
        blocks: [{ type: 'image', url: 'https://b.example.com/2.png', alt: 'Chart B' }],
      })!;
      rerender(<InfoCard card={cardB} />);
      expect(revokeMock).toHaveBeenCalledWith('blob:https://app.local/card-swap-a');
      expect(screen.queryByAltText('Chart B')).not.toBeInTheDocument();
      expect(postSpy).toHaveBeenCalledTimes(1);
      const placeholderB = screen.getByTestId('card-external-image-placeholder');
      expect(placeholderB).toHaveTextContent('b.example.com');

      // Proxy failure on B shows error fallback + external Open link
      await userEvent.click(within(placeholderB).getByRole('button', { name: 'Load image' }));
      expect(await screen.findByText(/Blocked or unavailable/i)).toBeInTheDocument();
      expect(within(placeholderB).getByRole('link', { name: /Open/i })).toHaveAttribute(
        'href',
        'https://b.example.com/2.png',
      );
    } finally {
      Object.defineProperty(URL, 'createObjectURL', { value: origCreate, configurable: true, writable: true });
      Object.defineProperty(URL, 'revokeObjectURL', { value: origRevoke, configurable: true, writable: true });
    }
  });

  it('evaluates block.repeat + visibleWhen per item, supports literal array items, flattens grid/stack cells, and deduplicates keys (UI-4, UI-5, UI-6, BE-4, UI-18)', () => {
    const errSpy = vi.spyOn(console, 'error').mockImplementation(() => {});
    const card = parseCard({
      id: 'card_repeat_layout',
      version: 2,
      title: 'Repeat Layout',
      blocks: [
        {
          type: 'grid',
          cols: 2,
          blocks: [
            {
              type: 'text',
              visibleWhen: 'false',
              text: 'Hidden cell',
            },
            {
              type: 'text',
              repeat: {
                items: [
                  { k: 'dup', name: 'Alpha', show: true },
                  { k: 'dup', name: 'Beta', show: false },
                  { k: 'dup', name: 'Gamma', show: true },
                ],
                keyExpr: 'item.k',
              },
              visibleWhen: 'item.show == true',
              text: { $expr: 'item.name' },
            },
          ],
        },
        {
          type: 'stack',
          direction: 'horizontal',
          divider: true,
          blocks: [
            { type: 'text', text: 'Left' },
            { type: 'text', visibleWhen: 'false', text: 'Hidden stack item' },
            { type: 'text', text: 'Right' },
          ],
        },
      ],
    })!;

    const { container } = render(<InfoCard card={card} />);
    expect(screen.getByText('Alpha')).toBeInTheDocument();
    expect(screen.queryByText('Beta')).not.toBeInTheDocument();
    expect(screen.getByText('Gamma')).toBeInTheDocument();
    expect(screen.queryByText('Hidden cell')).not.toBeInTheDocument();
    expect(screen.queryByText('Hidden stack item')).not.toBeInTheDocument();

    // Grid has exactly 2 direct cell children (Alpha, Gamma) — no hidden empty cell or single wrapper
    const grid = container.querySelector('.cui-grid-cols-2')!;
    expect(grid.children).toHaveLength(2);

    // Horizontal stack uses @container cui class (.cui-stack-row) and has exactly 2 visible children
    const stack = container.querySelector('.cui-stack-row')!;
    expect(stack).toBeInTheDocument();
    expect(stack.className).toContain('cui-stack-row-divide');
    expect(stack.children).toHaveLength(2);

    // No React duplicate-key console errors
    const dupKeyErrors = errSpy.mock.calls.filter((args) =>
      args.some((a) => typeof a === 'string' && a.includes('same key')),
    );
    expect(dupKeyErrors).toHaveLength(0);
  });

  it('executes keyed and full reset ops in order, resets unseeded stateKey Tabs, passes disabled controls, and handles copy/stage fallbacks (UI-7, UI-10, BE-12, UI-14, UI-17)', async () => {
    const execCommand = vi.fn().mockReturnValue(true);
    Object.defineProperty(document, 'execCommand', { value: execCommand, configurable: true });
    Object.defineProperty(navigator, 'clipboard', { value: undefined, configurable: true });

    const card = parseCard({
      id: 'card_ops_tabs_disabled',
      version: 2,
      title: 'Ops & Controls',
      state: { a: 10, b: 20 },
      blocks: [
        {
          type: 'fields',
          items: [
            { label: 'A', value: { $expr: 'state.a' } },
            { label: 'B', value: { $expr: 'state.b' } },
          ],
        },
        {
          type: 'tabs',
          stateKey: 'activeTab',
          defaultTab: 'first',
          tabs: [
            { id: 'first', label: 'First Tab', blocks: [{ type: 'text', text: 'Tab 1 body' }] },
            { id: 'second', label: 'Second Tab', blocks: [{ type: 'text', text: 'Tab 2 body' }] },
          ],
        },
        { type: 'slider', label: 'Locked slider', stateKey: 'a', min: 0, max: 50, disabled: true },
        { type: 'toggle', label: 'Locked toggle', stateKey: 'flag', disabled: true },
        {
          type: 'select',
          label: 'Locked select',
          stateKey: 'pick',
          options: [{ value: 'x', label: 'X' }, { value: 'y', label: 'Y' }],
          disabled: true,
        },
        { type: 'input', label: 'Locked input', stateKey: 'note', disabled: true },
        {
          type: 'actions',
          buttons: [
            { label: 'Bump both', kind: 'local', ops: [{ op: 'set', key: 'a', value: 99 }, { op: 'set', key: 'b', value: 88 }] },
            { label: 'Reset A then +5', kind: 'local', ops: [{ op: 'reset', keys: ['a'] }, { op: 'inc', key: 'a', delta: 5 }] },
            { label: 'Full reset then set B', kind: 'local', ops: [{ op: 'reset' }, { op: 'set', key: 'b', value: 77 }] },
            { label: 'Copy summary', kind: 'copy', copyText: 'hello-copy' },
            { label: 'Open Stage', kind: 'stage' },
          ],
        },
      ],
    })!;

    render(<InfoCard card={card} sessionId="sess_ops" />);

    // Disabled controls (BE-12(1))
    expect(screen.getByLabelText('Locked slider')).toBeDisabled();
    expect(screen.getByRole('switch', { name: 'Locked toggle' })).toBeDisabled();
    expect(screen.getByRole('radio', { name: 'X' })).toBeDisabled();
    expect(screen.getByLabelText('Locked input')).toBeDisabled();

    // Switch unseeded stateKey tab to Second Tab
    await userEvent.click(screen.getByRole('tab', { name: 'Second Tab' }));
    expect(screen.getByRole('tab', { name: 'Second Tab' })).toHaveAttribute('aria-selected', 'true');

    const fieldA = screen.getByText('A').parentElement!;
    const fieldB = screen.getByText('B').parentElement!;

    // Mutate both a & b
    await userEvent.click(screen.getByRole('button', { name: 'Bump both' }));
    expect(within(fieldA).getByText('99')).toBeInTheDocument();
    expect(within(fieldB).getByText('88')).toBeInTheDocument();

    // Keyed reset A (10) then inc +5 -> 15 while B stays 88 (UI-7)
    await userEvent.click(screen.getByRole('button', { name: 'Reset A then +5' }));
    expect(within(fieldA).getByText('15')).toBeInTheDocument();
    expect(within(fieldB).getByText('88')).toBeInTheDocument();

    // Full reset restores A to 10, resets unseeded stateKey Tab back to First Tab (UI-10), AND runs following set B=77 (UI-7)
    await userEvent.click(screen.getByRole('button', { name: 'Full reset then set B' }));
    expect(within(fieldA).getByText('10')).toBeInTheDocument();
    expect(within(fieldB).getByText('77')).toBeInTheDocument();
    expect(screen.getByRole('tab', { name: 'First Tab' })).toHaveAttribute('aria-selected', 'true');

    // Copy fallback via execCommand('copy') (UI-14)
    await userEvent.click(screen.getByRole('button', { name: 'Copy summary' }));
    expect(execCommand).toHaveBeenCalledWith('copy');
    expect(screen.getByRole('button', { name: 'Copied' })).toBeInTheDocument();

    // Stage button without StageProvider announces note in role="status" (UI-14)
    await userEvent.click(screen.getByRole('button', { name: 'Open Stage' }));
    const noteEl = screen.getByText('Stage view is available in the main workspace.');
    expect(noteEl).toHaveAttribute('role', 'status');
    expect(noteEl).toHaveAttribute('aria-live', 'polite');

    // Inline header button has 44px mobile touch target (UI-17)
    expect(screen.getByRole('button', { name: 'Save as Artifact' }).className).toContain('min-h-11');
  });

  it('recomputes derived state between sequential local ops (inc, toggle, set)', async () => {
    const card = parseCard({
      id: 'card_seq_derived',
      version: 2,
      title: 'Sequential Derived Ops',
      state: { qty: 1, saved: 0, vip: false, note: '' },
      derived: {
        total: 'qty * 10',
        discounted: 'vip ? total * 0.5 : total',
      },
      blocks: [
        {
          type: 'fields',
          items: [
            { label: 'Qty', value: { $expr: 'qty' } },
            { label: 'Total', value: { $expr: 'total' } },
            { label: 'Saved', value: { $expr: 'saved' } },
            { label: 'Note', value: { $expr: 'note' } },
          ],
        },
        {
          type: 'actions',
          buttons: [
            {
              label: 'Inc and save total',
              kind: 'local',
              ops: [
                { op: 'inc', key: 'qty', delta: 1 },
                { op: 'set', key: 'saved', value: { $expr: 'total' } },
              ],
            },
            {
              label: 'Toggle VIP and note',
              kind: 'local',
              ops: [
                { op: 'toggle', key: 'vip' },
                { op: 'set', key: 'note', expr: 'concat("VIP=", discounted)' },
              ],
            },
            {
              label: 'Set qty 5 and save discounted',
              kind: 'local',
              ops: [
                { op: 'set', key: 'qty', value: 5 },
                { op: 'set', key: 'saved', value: { $expr: 'discounted' } },
              ],
            },
          ],
        },
      ],
    })!;

    render(<InfoCard card={card} sessionId="sess_seq_derived" />);

    const qtyField = screen.getByText('Qty').parentElement!;
    const totalField = screen.getByText('Total').parentElement!;
    const savedField = screen.getByText('Saved').parentElement!;
    const noteField = screen.getByText('Note').parentElement!;

    // Initial state: qty=1, total=10, saved=0
    expect(within(qtyField).getByText('1')).toBeInTheDocument();
    expect(within(totalField).getByText('10')).toBeInTheDocument();
    expect(within(savedField).getByText('0')).toBeInTheDocument();

    // 1. inc qty (1 -> 2) must recompute total (10 -> 20) before saving total
    await userEvent.click(screen.getByRole('button', { name: 'Inc and save total' }));
    expect(within(qtyField).getByText('2')).toBeInTheDocument();
    expect(within(totalField).getByText('20')).toBeInTheDocument();
    expect(within(savedField).getByText('20')).toBeInTheDocument();
    expect(getCardOverrides('sess_seq_derived', 'card_seq_derived')).toEqual({
      qty: 2,
      saved: 20,
    });

    // 2. toggle vip (false -> true) must recompute chained derived discounted (20 -> 10)
    await userEvent.click(screen.getByRole('button', { name: 'Toggle VIP and note' }));
    expect(within(noteField).getByText('VIP=10')).toBeInTheDocument();
    expect(getCardOverrides('sess_seq_derived', 'card_seq_derived')).toEqual({
      qty: 2,
      saved: 20,
      vip: true,
      note: 'VIP=10',
    });

    // 3. set qty (2 -> 5) must recompute total (50) and chained discounted (25) before saving
    await userEvent.click(screen.getByRole('button', { name: 'Set qty 5 and save discounted' }));
    expect(within(qtyField).getByText('5')).toBeInTheDocument();
    expect(within(totalField).getByText('50')).toBeInTheDocument();
    expect(within(savedField).getByText('25')).toBeInTheDocument();
    expect(getCardOverrides('sess_seq_derived', 'card_seq_derived')).toEqual({
      qty: 5,
      saved: 25,
      vip: true,
      note: 'VIP=10',
    });
  });
});
