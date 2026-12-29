import { describe, expect, it } from 'vitest';
import {
  MAX_EMBED_HTML_BYTES,
  buttonMessage,
  classifyCardImageUrl,
  parseCard,
  parsePress,
  type Card,
} from '@/lib/cards';
import { renderCardToMarkdown } from '@/lib/interactiveCardRegistry';

describe('cards.ts SEC-4 image URL validation', () => {
  it('accepts safe /api/v1/<path> URLs and rejects empty, //, encoded traversal, backslash, control, and malformed encodings', () => {
    expect(classifyCardImageUrl('/api/v1/files/img-1.png')).toEqual({
      ok: true,
      url: '/api/v1/files/img-1.png',
      external: false,
    });
    expect(classifyCardImageUrl('/api/v1/files/my%20img.png?v=1')).toEqual({
      ok: true,
      url: '/api/v1/files/my%20img.png?v=1',
      external: false,
    });

    const rejected = [
      '/api/v1/',
      '/api/v1/?x=1',
      '/api/v1/#hash',
      '/api/v1//evil.png',
      '/api/v1/files//nested.png',
      '/api/v1/../secret.png',
      '/api/v1/%2e%2e/secret.png',
      '/api/v1/%252e%252e/secret.png',
      '/api/v1/%5csecret.png',
      '/api/v1/%255csecret.png',
      '/api/v1/%2f%2fevil.png',
      '/api/v1/%00null.png',
      '/api/v1/%0d%0aheader.png',
      '/api/v1/%ZZmalformed.png',
    ];
    for (const url of rejected) {
      expect(classifyCardImageUrl(url), `expected ${url} to be rejected`).toEqual({ ok: false });
    }
  });
});

describe('cards.ts BE-3 embed byte limit & BE-4/BE-12/UI-14 schema parity', () => {
  it('enforces MAX_EMBED_HTML_BYTES (128 KiB) using UTF-8 byte length', () => {
    expect(MAX_EMBED_HTML_BYTES).toBe(128 * 1024);

    // 45_000 3-byte UTF-8 chars = 135_000 bytes (> 128 KiB), even though string.length < 100_000
    const multibyteTooBig = '€'.repeat(45_000);
    expect(multibyteTooBig.length).toBeLessThan(100_000);
    expect(new TextEncoder().encode(multibyteTooBig).length).toBeGreaterThan(MAX_EMBED_HTML_BYTES);

    const rejectedCard = parseCard({
      id: 'embed-big',
      title: 'Big Embed',
      blocks: [{ type: 'embed', title: 'Viz', html: multibyteTooBig, fallback: 'fallback' }],
    });
    expect(rejectedCard?.blocks).toEqual([]);

    const exactAscii = 'a'.repeat(MAX_EMBED_HTML_BYTES);
    const acceptedCard = parseCard({
      id: 'embed-ok',
      title: 'OK Embed',
      blocks: [{ type: 'embed', title: 'Viz', html: exactAscii, fallback: 'fallback' }],
    });
    expect(acceptedCard?.blocks).toHaveLength(1);
    expect(acceptedCard?.blocks[0].type).toBe('embed');

    const overByOne = 'a'.repeat(MAX_EMBED_HTML_BYTES + 1);
    const overCard = parseCard({
      id: 'embed-over',
      title: 'Over Embed',
      blocks: [{ type: 'embed', title: 'Viz', html: overByOne, fallback: 'fallback' }],
    });
    expect(overCard?.blocks).toEqual([]);
  });

  it('supports $expr Progress.steps, Progress tone "info", and literal-array repeat.items (BE-4)', () => {
    const parsed = parseCard({
      id: 'be4-card',
      version: 2,
      title: 'BE-4 Parity',
      state: {
        dynamicSteps: [
          { label: 'Fetch', status: 'done' },
          { label: 'Analyze', status: 'active' },
        ],
      },
      blocks: [
        {
          type: 'progress',
          mode: 'steps',
          label: 'Pipeline',
          tone: 'info',
          steps: { $expr: 'state.dynamicSteps' },
        },
        {
          type: 'progress',
          mode: 'bar',
          label: 'Info bar',
          value: 50,
          tone: 'info',
        },
        {
          type: 'repeat',
          items: ['Alpha', 'Beta'],
          template: { type: 'text', text: { $expr: 'item' } },
        },
        {
          type: 'text',
          text: { $expr: 'item.name' },
          repeat: { items: [{ name: 'One' }, { name: 'Two' }] },
        },
      ],
    });

    expect(parsed).not.toBeNull();
    expect(parsed!.blocks).toHaveLength(4);
    expect(parsed!.blocks[0]).toMatchObject({
      type: 'progress',
      mode: 'steps',
      tone: 'info',
      steps: { $expr: 'state.dynamicSteps' },
    });
    expect(parsed!.blocks[1]).toMatchObject({
      type: 'progress',
      mode: 'bar',
      tone: 'info',
      value: 50,
    });
    expect(parsed!.blocks[2]).toMatchObject({
      type: 'repeat',
      items: ['Alpha', 'Beta'],
    });
    expect(parsed!.blocks[3]).toMatchObject({
      type: 'text',
      repeat: { items: [{ name: 'One' }, { name: 'Two' }] },
    });

    const md = renderCardToMarkdown(parsed!);
    expect(md).toContain('**Pipeline**');
    expect(md).toContain('- [x] **Fetch** (done)');
    expect(md).toContain('- [ ] **Analyze** (active)');
    expect(md).toContain('Alpha');
    expect(md).toContain('Beta');
    expect(md).toContain('One');
    expect(md).toContain('Two');
  });

  it('parses disabled on slider/toggle/select/input and allows Grid.minColWidth up to 640 (BE-12)', () => {
    const parsed = parseCard({
      id: 'be12-card',
      version: 2,
      title: 'Controls & Grid',
      blocks: [
        { type: 'slider', label: 'Rate', stateKey: 'rate', min: 0, max: 100, disabled: true },
        { type: 'toggle', label: 'Active', stateKey: 'active', disabled: true },
        {
          type: 'select',
          label: 'Tier',
          stateKey: 'tier',
          options: [{ value: 'a', label: 'A' }],
          disabled: false,
        },
        { type: 'input', label: 'Query', stateKey: 'q', disabled: true },
        {
          type: 'grid',
          cols: 'auto',
          minColWidth: 640,
          blocks: [{ type: 'text', text: 'Cell' }],
        },
        {
          type: 'grid',
          cols: 'auto',
          minColWidth: 641,
          blocks: [{ type: 'text', text: 'Over cap' }],
        },
      ],
    });

    expect(parsed).not.toBeNull();
    expect(parsed!.blocks[0]).toMatchObject({ type: 'slider', disabled: true });
    expect(parsed!.blocks[1]).toMatchObject({ type: 'toggle', disabled: true });
    expect(parsed!.blocks[2]).toMatchObject({ type: 'select', disabled: false });
    expect(parsed!.blocks[3]).toMatchObject({ type: 'input', disabled: true });
    expect(parsed!.blocks[4]).toMatchObject({ type: 'grid', minColWidth: 640 });
    expect((parsed!.blocks[5] as { minColWidth?: number }).minColWidth).toBeUndefined();
  });

  it('validates stage button stageTarget via normalizeStageTarget (UI-14)', () => {
    const parsed = parseCard({
      id: 'ui14-card',
      version: 2,
      title: 'Stage Buttons',
      blocks: [
        {
          type: 'actions',
          buttons: [
            { label: 'Expand Self', kind: 'stage' },
            {
              label: 'Open Artifact',
              kind: 'stage',
              stageTarget: { kind: 'artifact', id: 'page_123', extraDropped: true },
            },
            {
              label: 'Evil Stage',
              kind: 'stage',
              stageTarget: { kind: 'evil_kind', id: 'x' },
            },
            {
              label: 'Traversal Stage',
              kind: 'stage',
              stageTarget: { kind: 'interactive', cardId: '../secret' },
            },
          ],
        },
      ],
    });

    expect(parsed).not.toBeNull();
    const actions = parsed!.blocks[0];
    expect(actions.type).toBe('actions');
    if (actions.type === 'actions') {
      expect(actions.buttons).toHaveLength(2);
      expect(actions.buttons[0]).toMatchObject({ label: 'Expand Self', kind: 'stage' });
      expect(actions.buttons[0].stageTarget).toBeUndefined();
      expect(actions.buttons[1]).toMatchObject({
        label: 'Open Artifact',
        kind: 'stage',
        stageTarget: { kind: 'artifact', id: 'page_123' },
      });
    }
  });
});

describe('cards.ts BE-9/FE-7 buttonMessage & linear parsePress', () => {
  it('collapses newlines, clamps label/title, trims includeState one-by-one, and omits state when 1st key > 1024', () => {
    const card: Card = {
      id: 'c1',
      title: `Line1\r\nLine2 ${'T'.repeat(250)}`,
      blocks: [],
    };
    const msg = buttonMessage(
      card,
      {
        label: `Go\nNow ${'L'.repeat(100)}`,
        action: 'apply',
        includeState: ['first', 'second', 'third'],
      },
      {
        first: 'ok',
        second: 'x'.repeat(2000),
        third: 'never-reached',
      },
    );

    expect(msg).not.toContain('\n');
    expect(msg).not.toContain('\r');
    const parsed = parsePress(msg);
    expect(parsed).not.toBeNull();
    expect(parsed!.label.length).toBeLessThanOrEqual(60);
    expect(parsed!.card.length).toBeLessThanOrEqual(200);
    expect(parsed!.action).toBe('apply');
    expect(parsed!.state).toEqual({ first: 'ok' });

    // When the very first key already exceeds 1024 bytes, omit state: completely
    const omitted = buttonMessage(
      { id: 'c2', title: 'Big First Key', blocks: [] },
      { label: 'Send', action: 'send', includeState: ['huge'] },
      { huge: 'z'.repeat(1200) },
    );
    expect(omitted).toBe('[Pressed "Send" on card "Big First Key" (action: send)]');
    expect(parsePress(omitted)).toEqual({
      label: 'Send',
      card: 'Big First Key',
      action: 'send',
    });
  });

  it('prevents value->state spoofing and runs in linear time without backtracking', () => {
    const spoofed = '[Pressed "Go" on card "Demo" (action: go, value: ok, state: {"admin":true})]';
    const parsedSpoof = parsePress(spoofed);
    expect(parsedSpoof).toEqual({ label: 'Go', card: 'Demo', action: 'go' });
    expect(parsedSpoof?.state).toBeUndefined();

    const legitState = '[Pressed "Go" on card "Demo" (action: go, state: {"qty":3})]';
    expect(parsePress(legitState)).toEqual({
      label: 'Go',
      card: 'Demo',
      action: 'go',
      state: { qty: 3 },
    });

    // Adversarial backtracking input must complete fast (< 50ms)
    const adversarial = `[Pressed "a" on card "b" (action: act${', value: x, state: {'.repeat(4000)}])]`;
    const t0 = performance.now();
    const res = parsePress(adversarial);
    const elapsed = performance.now() - t0;
    expect(elapsed).toBeLessThan(50);
    expect(res?.state).toBeUndefined();
  });

  it('escapes backslashes before pipes in Markdown table cells (renderCardToMarkdown)', () => {
    const card: Card = {
      id: 'escape-cell',
      title: 'Escaping',
      blocks: [
        {
          type: 'table',
          columns: ['Path', 'Note'],
          rows: [
            ['C:\\dir\\', 'a\\|b'],
          ],
        },
      ],
    };
    const md = renderCardToMarkdown(card);
    expect(md).toContain('| C:\\\\dir\\\\ | a\\\\\\|b |');
  });
});
