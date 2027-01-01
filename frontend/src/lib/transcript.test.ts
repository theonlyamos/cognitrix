import { describe, expect, it } from 'vitest';
import { parseChatEntries, toChatMessages } from '@/lib/transcript';

describe('parseChatEntries tool results', () => {
  it('attaches paired results without duplicating them and retains orphans', () => {
    const entries = parseChatEntries([
      {
        role: 'assistant',
        type: 'tool_calls',
        content: 'Checking both sources.',
        tool_calls: [{
          name: 'read_file',
          arguments: { path: 'README.md' },
          tool_call_id: 'call-paired',
        }],
      },
      { role: 'tool', tool_call_id: 'call-paired', content: 'paired contents' },
      { role: 'tool', tool_call_id: 'call-orphan', content: 'orphan contents' },
    ]);

    expect(entries).toEqual([
      {
        kind: 'tool_calls',
        content: 'Checking both sources.',
        name: undefined,
        tools: [{
          id: 'call-paired',
          name: 'read_file',
          args: '{"path":"README.md"}',
          result: 'paired contents',
          status: 'done',
          artifacts: undefined,
        }],
      },
      { kind: 'tool_result', content: 'orphan contents' },
    ]);
  });

  it('preserves failed tool status and valid artifacts in restored chat', () => {
    const entries = parseChatEntries([
      {
        role: 'assistant', type: 'tool_calls', content: '',
        tool_calls: [{ name: 'generate_image', arguments: {}, tool_call_id: 'call-1' }],
      },
      {
        role: 'tool', tool_call_id: 'call-1', content: 'provider failed',
        outcome: {
          status: 'error',
          artifacts: [
            { id: 'good', mime_type: 'image/png', filename: 'good.png' },
            { id: '', mime_type: 7 as unknown as string },
          ],
        },
      },
    ]);
    const messages = toChatMessages(entries);
    expect(messages[0].tools?.[0].status).toBe('error');
    expect(messages[0].tools?.[0].artifacts).toEqual([
      { id: 'good', mime_type: 'image/png', filename: 'good.png' },
    ]);
  });

  it('preserves tool_call_id on restored tool calls in toChatMessages', () => {
    const entries = parseChatEntries([
      {
        role: 'assistant',
        type: 'tool_calls',
        content: '',
        tool_calls: [
          { name: 'show_card', arguments: { title: 'Status' }, tool_call_id: 'call-card-42' },
          { name: 'read_file', arguments: { path: 'a.ts' } },
        ],
      },
      {
        role: 'tool',
        tool_call_id: 'call-card-42',
        content: 'Shown.',
        outcome: {
          status: 'success',
          card: {
            id: 'card-status',
            title: 'Status',
            blocks: [{ type: 'text', text: 'All green' }],
          },
        },
      },
    ]);

    const messages = toChatMessages(entries);
    expect(messages).toHaveLength(1);
    expect(messages[0].role).toBe('tool');
    expect(messages[0].tools?.[0].id).toBe('call-card-42');
    expect(messages[0].tools?.[0].card?.id).toBe('card-status');
    expect(messages[0].tools?.[1].id).toBeUndefined();
    expect('id' in (messages[0].tools?.[1] ?? {})).toBe(false);
  });

  it('restores a persisted stopped tool as stopped rather than failed', () => {
    const entries = parseChatEntries([
      {
        role: 'assistant', type: 'tool_calls', content: '',
        tool_calls: [{ name: 'generate_image', arguments: {}, tool_call_id: 'call-stopped' }],
      },
      {
        role: 'tool', tool_call_id: 'call-stopped', content: 'Stopped by user.',
        outcome: { status: 'stopped' },
      },
    ]);

    expect(toChatMessages(entries)[0].tools?.[0]).toEqual(expect.objectContaining({
      status: 'stopped',
      result: 'Stopped by user.',
    }));
  });

  it('restores only valid persisted image artifact descriptors', () => {
    const messages = toChatMessages(parseChatEntries([
      {
        role: 'User',
        type: 'image',
        content: '[Current image artifact: attached-1]',
        artifact: {
          id: 'attached-1',
          mime_type: 'image/png',
          filename: 'reference.png',
          width: 640,
          height: 480,
        },
      },
      {
        role: 'User',
        type: 'image',
        content: 'unsafe',
        artifact: { id: '../bad', mime_type: 42 },
      },
    ]));

    expect(messages).toHaveLength(1);
    expect(messages[0]).toEqual(expect.objectContaining({
      role: 'user',
      artifacts: [{
        id: 'attached-1',
        mime_type: 'image/png',
        origin: 'uploaded',
        filename: 'reference.png',
        width: 640,
        height: 480,
      }],
    }));
  });

  it('groups safe uploaded and generated image entries with their preceding user message', () => {
    const messages = toChatMessages(parseChatEntries([
      { role: 'user', type: 'text', content: 'Make these work together' },
      { role: 'user', type: 'image', artifact: { id: 'upload-1', mime_type: 'image/jpeg', origin: 'uploaded', filename: 'source.jpg', width: 400, height: 300, storage_key: 'never expose' } },
      { role: 'user', type: 'image', artifact: { id: 'generated-1', mime_type: 'image/png', origin: 'generated', filename: 'result.png', width: 800, height: 600 } },
      { role: 'user', type: 'image_selection', content: 'unsafe selection', artifact: { id: 'must-not-render', mime_type: 'image/png' } },
      { role: 'user', type: 'image', artifact: { id: '../bad', mime_type: 'image/png' } },
    ]));

    expect(messages).toEqual([expect.objectContaining({
      role: 'user',
      content: 'Make these work together',
      artifacts: [
        { id: 'upload-1', mime_type: 'image/jpeg', origin: 'uploaded', filename: 'source.jpg', width: 400, height: 300 },
        { id: 'generated-1', mime_type: 'image/png', origin: 'generated', filename: 'result.png', width: 800, height: 600 },
      ],
    })]);
  });

  it('drops artifacts with invalid image dimensions', () => {
    const messages = toChatMessages(parseChatEntries([
      { role: 'user', type: 'text', content: 'sizes' },
      ...[0, -1, 1.5, Infinity].map((width, index) => ({ role: 'user', type: 'image', artifact: { id: `bad-size-${index}`, mime_type: 'image/png', width, height: 4 } })),
      { role: 'user', type: 'image', artifact: { id: 'valid-size', mime_type: 'image/png', width: 8, height: 4 } },
    ]));
    expect(messages[0].artifacts).toEqual([{ id: 'valid-size', mime_type: 'image/png', origin: 'uploaded', width: 8, height: 4 }]);
  });
});

describe('toChatMessages speakers', () => {
  it('labels group chat replies and tool rows with the agent name', () => {
    const entries = parseChatEntries([
      { role: 'User', type: 'text', content: '@alice hi' },
      { role: 'assistant', name: 'Alice', type: 'tool_calls', content: 'Checking', tool_calls: [{ name: 'search', tool_call_id: 't1' }] },
      { role: 'tool', tool_call_id: 't1', content: 'ok' },
      { role: 'assistant', name: 'Alice', type: 'text', content: 'Done. @Bob over to you' },
    ]);
    const grouped = toChatMessages(entries, { speakers: true });
    expect(grouped.map((m) => [m.role, m.speaker])).toEqual([
      ['user', undefined], ['assistant', 'Alice'], ['tool', 'Alice'], ['assistant', 'Alice'],
    ]);
    expect(toChatMessages(entries).some((m) => m.speaker)).toBe(false);
  });
});

describe('turn timing on restored replies', () => {
  it('puts the end time and duration on the turn reply and the start time on the question', () => {
    const messages = toChatMessages(parseChatEntries([
      { role: 'user', type: 'text', content: 'Plan my week' },
      { role: 'assistant', type: 'tool_calls', content: 'Checking.', tool_calls: [{ name: 'calendar', arguments: {}, tool_call_id: 'c1' }] },
      { role: 'tool', tool_call_id: 'c1', content: 'ok' },
      { role: 'assistant', type: 'text', content: 'Here is your week.' },
      { role: 'system', type: 'turn_timing', content: 'Took 12.5s', duration: 12.5, at: '2026-11-17T10:00:12.500Z' },
    ]));
    const user = messages.find((m) => m.role === 'user');
    const preamble = messages.find((m) => m.content === 'Checking.');
    const reply = messages.find((m) => m.content === 'Here is your week.');
    expect(user?.timestamp).toBe('2026-11-17T10:00:00.000Z');
    expect(preamble?.durationMs).toBeUndefined();
    expect(reply).toMatchObject({ timestamp: '2026-11-17T10:00:12.500Z', durationMs: 12500 });
  });

  it('shows the duration of older turns that have no end time', () => {
    const messages = toChatMessages(parseChatEntries([
      { role: 'user', type: 'text', content: 'hi' },
      { role: 'assistant', type: 'text', content: 'hello' },
      { role: 'system', type: 'turn_timing', content: 'Took 1s', duration: 1.2 },
    ]));
    expect(messages[0].timestamp).toBeUndefined();
    expect(messages[1]).toMatchObject({ durationMs: 1200 });
    expect(messages[1].timestamp).toBeUndefined();
  });

  it('does not move a turn timing onto an earlier turn reply', () => {
    const messages = toChatMessages(parseChatEntries([
      { role: 'user', type: 'text', content: 'one' },
      { role: 'assistant', type: 'text', content: 'first' },
      { role: 'system', type: 'turn_timing', content: 'Took 1s', duration: 1, at: '2026-11-17T10:00:01Z' },
      { role: 'assistant', type: 'text', content: 'second' },
      { role: 'system', type: 'turn_timing', content: 'Took 2s', duration: 2, at: '2026-11-17T10:00:05Z' },
    ]));
    expect(messages[1].durationMs).toBe(1000);
    expect(messages[2].durationMs).toBe(2000);
  });
});

describe('a reply picked up after a restart', () => {
  it('shows the restart note as an app notice, not as the person speaking', () => {
    const chat = [
      { role: 'User', type: 'text', content: 'find me a flat' },
      { role: 'User', type: 'steer', content: '[System: the app restarted…]', resumed: true },
      { role: 'assistant', type: 'text', content: 'Here are three flats.' },
    ];
    const messages = toChatMessages(parseChatEntries(chat));
    expect(messages.map((m) => m.role)).toEqual(['user', 'system', 'assistant']);
    expect(messages[1].content).toMatch(/restarted/);
    expect(messages[1].content).not.toContain('[System');
  });
});

describe('failed turns', () => {
  it('keep their failed mark when a chat is reopened', () => {
    const out = toChatMessages(parseChatEntries([
      { role: 'user', type: 'text', content: 'Run it' },
      { role: 'assistant', type: 'text', content: '[No answer: this request failed. limit]', turn_error: true },
    ]));
    expect(out[1]).toMatchObject({ role: 'assistant', failed: true });
  });
});

describe('words and tool calls in one reply', () => {
  it('come back in the order they streamed, not tools first', () => {
    const out = toChatMessages(parseChatEntries([
      { role: 'user', type: 'text', content: 'What is in a.py?' },
      { role: 'assistant', type: 'tool_calls', content: '<think>Plan</think>\n\nChecking the files.',
        tool_calls: [{ name: 'Run command', tool_call_id: 'c1', arguments: { command: 'ls' } }] },
      { role: 'tool', tool_call_id: 'c1', content: 'a.py', outcome: { status: 'success' } },
      { role: 'assistant', type: 'tool_calls', content: 'Reading it.',
        tool_calls: [{ name: 'Read file', tool_call_id: 'c2', arguments: { file_path: 'a.py' } }] },
      { role: 'tool', tool_call_id: 'c2', content: 'x = 4', outcome: { status: 'success' } },
      { role: 'assistant', type: 'text', content: 'It sets x.' },
    ]));
    expect(out.map((m) => [m.role, m.content || m.tools?.[0].name])).toEqual([
      ['user', 'What is in a.py?'],
      ['assistant', '<think>Plan</think>\n\nChecking the files.'],
      ['tool', 'Run command'],
      ['assistant', 'Reading it.'],
      ['tool', 'Read file'],
      ['assistant', 'It sets x.'],
    ]);
  });
});

describe('saved reasoning', () => {
  it('keeps a reply\'s saved thinking apart from its words, with its time', () => {
    const messages = toChatMessages(parseChatEntries([
      { role: 'user', type: 'text', content: 'Is it true?' },
      {
        role: 'assistant', type: 'tool_calls', content: '', reasoning: 'Look it up first', reasoning_ms: 2500,
        tool_calls: [{ name: 'web_search', arguments: { q: 'x' }, tool_call_id: 'c1' }],
      },
      { role: 'tool', tool_call_id: 'c1', content: 'found' },
      { role: 'assistant', type: 'thinking', content: '', reasoning: 'Still unsure' },
      { role: 'assistant', type: 'text', content: 'Mostly true. Use <think> tags.', reasoning: 'The source agrees', reasoning_ms: 14000 },
    ]));
    expect(messages[1]).toMatchObject({ role: 'assistant', content: '', thinking: 'Look it up first', thinkingMs: 2500 });
    expect(messages[2].role).toBe('tool');
    expect(messages[3]).toMatchObject({ role: 'assistant', content: '', thinking: 'Still unsure' });
    expect(messages[3].thinkingMs).toBeUndefined();
    expect(messages[4]).toMatchObject({ content: 'Mostly true. Use <think> tags.', thinking: 'The source agrees', thinkingMs: 14000 });
  });

  it('leaves replies without saved thinking as they were', () => {
    const [, reply] = toChatMessages(parseChatEntries([
      { role: 'user', type: 'text', content: 'hi' },
      { role: 'assistant', type: 'text', content: 'Hello.' },
    ]));
    expect(reply.content).toBe('Hello.');
    expect(reply.thinking).toBeUndefined();
    expect(reply.thinkingMs).toBeUndefined();
  });
});

describe('persisted Phase 2 ui_blocks restoration', () => {
  it('preserves ready and fallback ui_blocks (including hydrations) across parseChatEntries and toChatMessages', () => {
    const messages = toChatMessages(parseChatEntries([
      { role: 'user', type: 'text', content: 'Show revenue and fallback' },
      {
        role: 'assistant',
        type: 'tool_calls',
        content: 'Previewing...',
        tool_calls: [{ name: 'fetch_metrics', tool_call_id: 't1', arguments: {} }],
        ui_blocks: [
          {
            block_id: 'preamble-ui',
            title: 'Preamble Chart',
            source: 'export default function App() { return <Chart source="m1" />; }',
            markdown_fallback: '### Preamble Chart',
            status: 'ready',
            hydrated: {
              m1: {
                type: 'ui_hydrate',
                block_id: 'preamble-ui',
                node_id: 'm1',
                status: 'ready',
                data: { labels: ['Q1'], series: [{ name: 'Rev', values: [10] }] },
              },
            },
          },
        ],
      },
      { role: 'tool', tool_call_id: 't1', content: 'done', outcome: { status: 'success' } },
      {
        role: 'assistant',
        type: 'text',
        content: '```cognitrix-ui id="final-ui" title="Final"\nexport default function App() { return <Metric label="ARR" value="$1M" />; }\n```',
        ui_blocks: [
          {
            block_id: 'final-ui',
            title: 'Final',
            source: 'export default function App() { return <Metric label="ARR" value="$1M" />; }',
            markdown_fallback: '### Final\n\n- **ARR**: $1M',
            status: 'ready',
            hydrated: {},
          },
          {
            block_id: 'rejected-ui',
            title: 'Unsafe',
            source: '',
            markdown_fallback: '### Unsafe\n\n*[Interactive view unavailable]*',
            status: 'fallback',
            summary: 'rejected: eval is forbidden',
            hydrated: {},
          },
          {
            block_id: '../evil',
            source: 'bad',
            status: 'ready',
          },
        ],
      },
    ]));

    expect(messages[1].role).toBe('assistant');
    expect(messages[1].uiBlocks?.['preamble-ui']).toMatchObject({
      blockId: 'preamble-ui',
      title: 'Preamble Chart',
      complete: true,
      hydrations: {
        m1: {
          nodeId: 'm1',
          status: 'ready',
          data: { labels: ['Q1'], series: [{ name: 'Rev', values: [10] }] },
        },
      },
    });

    const finalMsg = messages[3];
    expect(finalMsg.role).toBe('assistant');
    expect(finalMsg.uiBlocks?.['final-ui']).toMatchObject({
      blockId: 'final-ui',
      title: 'Final',
      complete: true,
      fallbackMarkdown: '### Final\n\n- **ARR**: $1M',
    });
    expect(finalMsg.uiBlocks?.['rejected-ui']).toMatchObject({
      blockId: 'rejected-ui',
      source: '',
      complete: true,
      fallbackReason: 'eval is forbidden',
      fallbackMarkdown: '### Unsafe\n\n*[Interactive view unavailable]*',
    });
    expect(finalMsg.uiBlocks?.['../evil']).toBeUndefined();
  });
});
