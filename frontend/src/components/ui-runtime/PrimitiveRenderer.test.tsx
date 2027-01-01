import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { api } from '@/lib/api';
import { applyVdomPatch, validateVNodeTree } from '@/lib/vdomProtocol';
import { QuickJsSandboxEngine } from '@/workers/quickjsSandboxEngine';
import { GestureGate, createRafCoalescer } from './gestureGate';

vi.mock('@/lib/api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/lib/api')>();
  return {
    ...actual,
    api: {
      ...actual.api,
      get: vi.fn(),
    },
  };
});
import { InputEchoGuard } from './inputEchoGuard';
import { PrimitiveRenderer, type PrimitiveRendererProps } from './PrimitiveRenderer';
import {
  ALLOWED_UI_PRIMITIVES,
  GESTURE_WINDOW_MS,
  MAX_INTENTS_PER_SECOND,
  MAX_RENDER_DEPTH,
  MAX_RENDER_VNODES,
  RAF_COALESCE_INTERVAL_MS,
  type HydrationPayload,
  type UiIntent,
  type VElementNode,
  type VNode,
} from './vdomTypes';

const TINY_PNG =
  'data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=';

function el(
  tag: VElementNode['tag'],
  props: Record<string, unknown> = {},
  children: VNode[] = [],
  extras: Partial<Pick<VElementNode, 'key' | 'handlers'>> = {},
): VElementNode {
  return {
    kind: 'element',
    tag,
    props,
    children,
    ...extras,
  };
}

function simulateTrustedClick(gate: GestureGate, target: Element): void {
  gate.recordTrustedEvent({ isTrusted: true });
  fireEvent.click(target);
}

const mockedApiGet = vi.mocked(api.get);
const originalCreateObjectURL = Object.getOwnPropertyDescriptor(URL, 'createObjectURL');
const originalRevokeObjectURL = Object.getOwnPropertyDescriptor(URL, 'revokeObjectURL');
let createObjectUrlMock: ReturnType<typeof vi.fn>;
let revokeObjectUrlMock: ReturnType<typeof vi.fn>;

beforeEach(() => {
  mockedApiGet.mockReset();
  createObjectUrlMock = vi.fn(() => 'blob:http://localhost/default-object-url');
  revokeObjectUrlMock = vi.fn();
  Object.defineProperty(URL, 'createObjectURL', {
    configurable: true,
    writable: true,
    value: createObjectUrlMock,
  });
  Object.defineProperty(URL, 'revokeObjectURL', {
    configurable: true,
    writable: true,
    value: revokeObjectUrlMock,
  });
});

afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
  if (originalCreateObjectURL) {
    Object.defineProperty(URL, 'createObjectURL', originalCreateObjectURL);
  } else {
    delete (URL as unknown as Record<string, unknown>).createObjectURL;
  }
  if (originalRevokeObjectURL) {
    Object.defineProperty(URL, 'revokeObjectURL', originalRevokeObjectURL);
  } else {
    delete (URL as unknown as Record<string, unknown>).revokeObjectURL;
  }
});

describe('vdomTypes constants & allowlist', () => {
  it('exports the exact 18 allowed primitives and budget constants', () => {
    expect(ALLOWED_UI_PRIMITIVES).toEqual([
      'Stack',
      'Grid',
      'Tabs',
      'Metric',
      'Chart',
      'Table',
      'Diff',
      'Code',
      'Callout',
      'Progress',
      'Slider',
      'Toggle',
      'Select',
      'Input',
      'ActionBar',
      'Embed',
      'ArtifactImage',
      'FilePreview',
    ]);
    expect(MAX_RENDER_VNODES).toBe(300);
    expect(MAX_RENDER_DEPTH).toBe(12);
    expect(GESTURE_WINDOW_MS).toBe(1000);
    expect(MAX_INTENTS_PER_SECOND).toBe(5);
    expect(RAF_COALESCE_INTERVAL_MS).toBe(33);
  });
});

describe('GestureGate & createRafCoalescer', () => {
  it('drops mount-time, microtask, timer, and synthetic isTrusted:false intents and increments droppedCount', async () => {
    let now = 10_000;
    const gate = new GestureGate({ now: () => now });
    const intent: UiIntent = { kind: 'send_action', payload: { action: 'submit' } };

    // Mount-time intent without any gesture
    expect(gate.canDispatchIntent(intent)).toEqual({
      allowed: false,
      reason: 'missing_trusted_gesture',
    });
    expect(gate.droppedCount).toBe(1);

    // Microtask intent without gesture
    await Promise.resolve();
    expect(gate.canDispatchIntent({ kind: 'open_stage', payload: {} }).allowed).toBe(false);
    expect(gate.droppedCount).toBe(2);

    // Synthetic event (isTrusted: false) must NOT open gesture window
    expect(gate.recordTrustedEvent({ isTrusted: false })).toBe(false);
    expect(gate.recordTrustedEvent({})).toBe(false);
    expect(gate.canDispatchIntent({ kind: 'copy', payload: { text: 'x' } }).allowed).toBe(false);
    expect(gate.droppedCount).toBe(3);

    // Trusted gesture opens 1000ms window
    expect(gate.recordTrustedEvent({ isTrusted: true })).toBe(true);
    expect(gate.canDispatchIntent({ kind: 'send_action', payload: {} }).allowed).toBe(true);
    expect(gate.canDispatchIntent({ kind: 'open_stage', payload: {} }).allowed).toBe(true);
    expect(gate.canDispatchIntent({ kind: 'copy', payload: {} }).allowed).toBe(true);
    expect(gate.canDispatchIntent({ kind: 'download', payload: {} }).allowed).toBe(true);

    // Timer firing after >1000ms expires the gesture window
    now += 1001;
    expect(gate.canDispatchIntent(intent)).toEqual({
      allowed: false,
      reason: 'missing_trusted_gesture',
    });
    expect(gate.droppedCount).toBe(4);
  });

  it('enforces the <= 5 intents/sec sliding window rate cap', () => {
    let now = 50_000;
    const gate = new GestureGate({ now: () => now });
    gate.recordTrustedEvent({ isTrusted: true }, now);

    for (let i = 0; i < 5; i += 1) {
      now += 100;
      expect(gate.canDispatchIntent({ kind: 'send_action', payload: { i } }, now)).toEqual({
        allowed: true,
      });
    }

    // 6th intent within 1000ms must be dropped
    now += 50;
    expect(gate.canDispatchIntent({ kind: 'send_action', payload: { i: 5 } }, now)).toEqual({
      allowed: false,
      reason: 'rate_limit_exceeded',
    });
    expect(gate.droppedCount).toBe(1);

    // Refresh gesture and advance past the first timestamp (>1000ms since first intent at 50100)
    now = 51_101;
    gate.recordTrustedEvent({ isTrusted: true }, now);
    expect(gate.canDispatchIntent({ kind: 'download', payload: {} }, now)).toEqual({
      allowed: true,
    });
  });

  it('createRafCoalescer coalesces bursts to <= 30 Hz and supports cancel()', () => {
    vi.useFakeTimers();
    const flushed: number[] = [];
    const coalescer = createRafCoalescer<number>((val) => flushed.push(val), 33);

    // Burst 20 updates in the same frame -> only the latest value flushes
    for (let i = 1; i <= 20; i += 1) {
      coalescer.push(i);
    }
    expect(coalescer.pending()).toBe(true);
    expect(flushed).toHaveLength(0);

    vi.advanceTimersByTime(16);
    expect(flushed).toEqual([20]);
    expect(coalescer.pending()).toBe(false);

    // Another burst over 300ms (10 pushes every 10ms) -> capped at <= 30 Hz (<= 10 flushes in 300ms)
    for (let step = 1; step <= 30; step += 1) {
      coalescer.push(100 + step);
      vi.advanceTimersByTime(10);
    }
    vi.advanceTimersByTime(64);
    expect(flushed[flushed.length - 1]).toBe(130);
    // Initial flush + at most ~9 flushes across 364ms (<= 30 Hz)
    expect(flushed.length).toBeLessThanOrEqual(11);

    // cancel() prevents pending flush from firing
    const beforeCancel = flushed.length;
    coalescer.push(999);
    expect(coalescer.pending()).toBe(true);
    coalescer.cancel();
    expect(coalescer.pending()).toBe(false);
    vi.advanceTimersByTime(200);
    expect(flushed).toHaveLength(beforeCancel);
  });
});

describe('InputEchoGuard', () => {
  it('blocks stale Worker acks while local edits are ahead and accepts once caught up', () => {
    const guard = new InputEchoGuard();

    expect(guard.shouldAcceptWorkerValue('search', 0)).toBe(true);

    const s1 = guard.nextSeq('search', 'a');
    const s2 = guard.nextSeq('search', 'ab');
    expect(s1).toBe(1);
    expect(s2).toBe(2);

    expect(guard.shouldAcceptWorkerValue('search', 0)).toBe(false);
    expect(guard.shouldAcceptWorkerValue('search', 1)).toBe(false);
    expect(guard.resolveValue('search', 'stale', 1)).toBe('ab');

    expect(guard.acknowledge('search', 1)).toBe(false);
    expect(guard.hasPending('search')).toBe(true);

    expect(guard.shouldAcceptWorkerValue('search', 2)).toBe(true);
    expect(guard.resolveValue('search', 'ab-worker', 2)).toBe('ab-worker');
    expect(guard.acknowledge('search', 2)).toBe(true);
    expect(guard.hasPending('search')).toBe(false);

    // Out-of-order stale patch after ack is still rejected; seq stays monotonic
    expect(guard.shouldAcceptWorkerValue('search', 1)).toBe(false);
    expect(guard.nextSeq('search', 'abc')).toBe(3);
  });
});

describe('PrimitiveRenderer: all 16 primitives + 2 hydration nodes', () => {
  it('renders Stack, Grid, Metric (tokens + sparkline + min-h), Chart, Table, Diff, Code, Callout, Progress', () => {
    const onEvent = vi.fn();
    const tree = el('Stack', { gap: 'md', surface: 'subtle' }, [
      el('Grid', { cols: 2, gap: 'sm' }, [
        el('Metric', {
          label: 'ARR',
          value: '$1.4M',
          unit: 'USD',
          change: '+18%',
          tone: 'ok',
          sparkline: [10, 12, 15, 19],
        }),
        el('Metric', {
          label: 'Error rate',
          value: '2.4%',
          change: '+0.8%',
          tone: 'bad',
        }),
        el('Metric', {
          label: 'Quota',
          value: '85%',
          change: 'near cap',
          tone: 'warn',
        }),
        el('Metric', {
          label: 'Active',
          value: '42',
          change: 'live',
          tone: 'accent',
        }),
      ]),
      el(
        'Chart',
        {
          kind: 'bar',
          title: 'Daily Requests',
          unit: 'req',
          labels: ['Mon', 'Tue'],
          series: [{ name: 'API', values: [120, 180] }],
        },
        [],
        { handlers: { onSelectPoint: 'h_chart' } },
      ),
      el(
        'Table',
        {
          title: 'Services',
          columns: ['Name', 'Latency'],
          rows: [
            ['Gateway', '12ms'],
            ['Worker', '45ms'],
          ],
          numeric: [false, true],
          sortable: true,
        },
        [],
        { handlers: { onSelectRow: 'h_row' } },
      ),
      el('Diff', {
        title: 'Config diff',
        before: 'timeout: 10',
        after: 'timeout: 30',
        layout: 'unified',
      }),
      el('Code', {
        code: 'const ready = true;',
        language: 'ts',
        filename: 'index.ts',
      }),
      el('Callout', {
        title: 'Heads up',
        text: 'Latency rose slightly.',
        tone: 'warn',
      }),
      el('Progress', {
        mode: 'bar',
        label: 'Indexing',
        value: 60,
        max: 100,
        tone: 'ok',
      }),
    ]);

    render(<PrimitiveRenderer root={tree} onEvent={onEvent} />);

    // Metric checks: tabular-nums, min-h-[54px], tone tokens, sparkline
    const arrValue = screen.getByText('$1.4M').closest('div');
    expect(arrValue).toHaveClass('tabular-nums');
    expect(screen.getByText('ARR').closest('div.min-h-\\[54px\\]')).toBeInTheDocument();
    expect(screen.getByText('+18%').className).toContain('--ok-ink');
    expect(screen.getByText('+0.8%').className).toContain('--bad-ink');
    expect(screen.getByText('near cap').className).toContain('--warn-ink');
    expect(screen.getByText('live').className).toContain('--accent-ink');
    expect(screen.getByRole('img', { name: 'ARR trend' })).toBeInTheDocument();

    // Chart, Table, Diff, Code, Callout, Progress
    expect(screen.getByRole('img', { name: 'Daily Requests' })).toBeInTheDocument();
    expect(screen.getByText('Gateway')).toBeInTheDocument();
    expect(screen.getByText('Config diff')).toBeInTheDocument();
    expect(screen.getByText('index.ts')).toBeInTheDocument();
    expect(screen.getByText('Latency rose slightly.')).toBeInTheDocument();
    expect(screen.getByRole('progressbar', { name: 'Indexing' })).toHaveAttribute('aria-valuenow', '60');

    // Interactive Table row selection forwards to onEvent
    fireEvent.click(screen.getByText('Gateway').closest('tr')!);
    expect(onEvent).toHaveBeenCalledWith('h_row', { rowIndex: 0, row: ['Gateway', '12ms'] });
  });

  it('renders Tabs and preserves active tab across streaming tab appends', () => {
    const initialTree = el(
      'Tabs',
      {
        defaultTab: 'overview',
        tabs: [
          { id: 'overview', label: 'Overview' },
          { id: 'details', label: 'Details' },
        ],
      },
      [
        { kind: 'text', text: 'Overview body' },
        { kind: 'text', text: 'Details body' },
      ],
      { key: 'main-tabs' },
    );

    const { rerender } = render(<PrimitiveRenderer root={initialTree} streaming />);
    expect(screen.getByText('Overview body')).toBeInTheDocument();

    // Switch to Details tab (Radix tabs activates on mouseDown / click / keyboard)
    const detailsTab = screen.getByRole('tab', { name: 'Details' });
    fireEvent.mouseDown(detailsTab, { button: 0, ctrlKey: false });
    fireEvent.click(detailsTab);
    expect(detailsTab).toHaveAttribute('aria-selected', 'true');
    expect(screen.getByText('Details body')).toBeInTheDocument();

    // Streaming appends a 3rd tab; Details must remain active
    const appendedTree = el(
      'Tabs',
      {
        defaultTab: 'overview',
        tabs: [
          { id: 'overview', label: 'Overview' },
          { id: 'details', label: 'Details' },
          { id: 'logs', label: 'Logs' },
        ],
      },
      [
        { kind: 'text', text: 'Overview body' },
        { kind: 'text', text: 'Details body' },
        { kind: 'text', text: 'Logs body' },
      ],
      { key: 'main-tabs' },
    );

    rerender(<PrimitiveRenderer root={appendedTree} streaming />);
    expect(screen.getByRole('tab', { name: 'Logs' })).toBeInTheDocument();
    expect(screen.getByRole('tab', { name: 'Details' })).toHaveAttribute('aria-selected', 'true');
    expect(screen.getByText('Details body')).toBeInTheDocument();
  });

  it('wires Slider, Toggle, Select, and Input through InputEchoGuard so stale Worker patches never overwrite live edits', () => {
    const onEvent = vi.fn();
    const guard = new InputEchoGuard();

    const makeTree = (values: {
      slider: number;
      toggle: boolean;
      select: string;
      input: string;
    }) =>
      el('Stack', {}, [
        el(
          'Slider',
          { label: 'Budget', min: 0, max: 100, step: 5, value: values.slider },
          [],
          { key: 'budget', handlers: { onChange: 'h_slider' } },
        ),
        el(
          'Toggle',
          { label: 'Auto-scale', checked: values.toggle },
          [],
          { key: 'autoscale', handlers: { onChange: 'h_toggle' } },
        ),
        el(
          'Select',
          {
            label: 'Region',
            value: values.select,
            options: [
              { value: 'us', label: 'US' },
              { value: 'eu', label: 'EU' },
            ],
          },
          [],
          { key: 'region', handlers: { onChange: 'h_select' } },
        ),
        el(
          'Input',
          { label: 'Filter', value: values.input },
          [],
          { key: 'filter', handlers: { onChange: 'h_input' } },
        ),
        el(
          'Input',
          { label: 'Explicit', controlId: 'custom-explicit-id', value: values.input },
          [],
          { key: 'explicit', handlers: { onChange: 'h_explicit' } },
        ),
      ]);

    const { rerender } = render(
      <PrimitiveRenderer
        root={makeTree({ slider: 20, toggle: false, select: 'us', input: '' })}
        inputEchoGuard={guard}
        ackSeqs={{
          'root/k:budget': 0,
          'root/k:autoscale': 0,
          'root/k:region': 0,
          'root/k:filter': 0,
          'custom-explicit-id': 0,
        }}
        onEvent={onEvent}
      />,
    );

    // Live typing in Input
    const input = screen.getByLabelText('Filter') as HTMLInputElement;
    fireEvent.change(input, { target: { value: 'hel' } });
    fireEvent.change(input, { target: { value: 'hello' } });
    expect(input.value).toBe('hello');
    expect(onEvent).toHaveBeenCalledWith('h_input', 'hello', {
      controlId: 'root/k:filter',
      inputSeq: 2,
    });

    // Explicit props.controlId remains directly honored
    const explicitInput = screen.getByLabelText('Explicit') as HTMLInputElement;
    fireEvent.change(explicitInput, { target: { value: 'direct' } });
    expect(onEvent).toHaveBeenCalledWith('h_explicit', 'direct', {
      controlId: 'custom-explicit-id',
      inputSeq: 1,
    });

    // Live drag in Slider
    const slider = screen.getByLabelText('Budget') as HTMLInputElement;
    fireEvent.change(slider, { target: { value: '75' } });
    expect(slider.value).toBe('75');
    expect(onEvent).toHaveBeenCalledWith('h_slider', 75, {
      controlId: 'root/k:budget',
      inputSeq: 1,
    });

    // Toggle & Select
    fireEvent.click(screen.getByRole('switch', { name: 'Auto-scale' }));
    expect(onEvent).toHaveBeenCalledWith('h_toggle', true, {
      controlId: 'root/k:autoscale',
      inputSeq: 1,
    });
    fireEvent.click(screen.getByRole('radio', { name: 'EU' }));
    expect(onEvent).toHaveBeenCalledWith('h_select', 'eu', {
      controlId: 'root/k:region',
      inputSeq: 1,
    });

    // Stale Worker patch arrives (ackSeq < currentSeq) -> MUST NOT clobber live edits
    rerender(
      <PrimitiveRenderer
        root={makeTree({ slider: 20, toggle: false, select: 'us', input: 'hel' })}
        inputEchoGuard={guard}
        ackSeqs={{
          'root/k:budget': 0,
          'root/k:autoscale': 0,
          'root/k:region': 0,
          'root/k:filter': 1,
          'custom-explicit-id': 0,
        }}
        onEvent={onEvent}
      />,
    );
    expect((screen.getByLabelText('Filter') as HTMLInputElement).value).toBe('hello');
    expect((screen.getByLabelText('Explicit') as HTMLInputElement).value).toBe('direct');
    expect((screen.getByLabelText('Budget') as HTMLInputElement).value).toBe('75');
    expect(screen.getByRole('switch', { name: 'Auto-scale' })).toHaveAttribute('aria-checked', 'true');
    expect(screen.getByRole('radio', { name: 'EU' })).toHaveAttribute('aria-checked', 'true');

    // Caught-up Worker patch arrives (ackSeq === currentSeq) -> accepted cleanly
    rerender(
      <PrimitiveRenderer
        root={makeTree({ slider: 80, toggle: true, select: 'eu', input: 'hello!' })}
        inputEchoGuard={guard}
        ackSeqs={{
          'root/k:budget': 1,
          'root/k:autoscale': 1,
          'root/k:region': 1,
          'root/k:filter': 2,
          'custom-explicit-id': 1,
        }}
        onEvent={onEvent}
      />,
    );
    expect((screen.getByLabelText('Filter') as HTMLInputElement).value).toBe('hello!');
    expect((screen.getByLabelText('Explicit') as HTMLInputElement).value).toBe('hello!');
    expect((screen.getByLabelText('Budget') as HTMLInputElement).value).toBe('80');
    expect(guard.hasPending('root/k:filter')).toBe(false);
    expect(guard.hasPending('root/k:budget')).toBe(false);
    expect(guard.hasPending('custom-explicit-id')).toBe(false);
  });

  it('enforces ActionBar max 6 buttons, link validation, external domain badge, and GestureGate', () => {
    const gate = new GestureGate();
    const onIntent = vi.fn();
    const onIntentDropped = vi.fn();

    const tree = el('ActionBar', {
      buttons: [
        { label: 'Run check', kind: 'send_action', action: 'run_check', style: 'primary' },
        { label: 'Open Stage', kind: 'open_stage', stageTarget: { kind: 'card', id: 'c1' } },
        { label: 'Docs', url: 'https://docs.example.com/guide' },
        { label: 'Internal', url: '/tasks/42' },
        { label: 'Bad JS', url: 'javascript:alert(1)' },
        { label: 'Bad ProtoRel', url: '//evil.tld/phish' },
        { label: 'Copy ID', kind: 'copy', copyText: 'abc-123' },
        { label: 'Extra 6th', kind: 'send_action', action: 'six' },
        { label: 'Overflow 7th', kind: 'send_action', action: 'seven' },
        { label: 'Overflow 8th', kind: 'send_action', action: 'eight' },
      ],
    });

    render(
      <MemoryRouter>
        <PrimitiveRenderer
          root={tree}
          gestureGate={gate}
          onIntent={onIntent}
          onIntentDropped={onIntentDropped}
        />
      </MemoryRouter>,
    );

    // Unsafe links dropped; max 6 rendered items (Run check, Open Stage, Docs, Internal, Copy ID, Extra 6th)
    expect(screen.queryByText('Bad JS')).not.toBeInTheDocument();
    expect(screen.queryByText('Bad ProtoRel')).not.toBeInTheDocument();
    expect(screen.queryByText('Overflow 7th')).not.toBeInTheDocument();
    expect(screen.queryByText('Overflow 8th')).not.toBeInTheDocument();
    expect(screen.getByText('Extra 6th')).toBeInTheDocument();

    // External link shows target domain badge + noopener
    const externalLink = screen.getByRole('link', { name: /Docs/ });
    expect(externalLink).toHaveAttribute('href', 'https://docs.example.com/guide');
    expect(externalLink).toHaveTextContent('docs.example.com');
    expect(externalLink).toHaveAttribute('rel', 'noopener noreferrer nofollow');

    // Internal link works safely
    expect(screen.getByRole('link', { name: 'Internal' })).toHaveAttribute('href', '/tasks/42');

    // Synthetic click (isTrusted: false) feeds root capture handlers, MUST be dropped by GestureGate
    const recordSpy = vi.spyOn(gate, 'recordTrustedEvent');
    const runBtn = screen.getByRole('button', { name: 'Run check' });
    fireEvent.pointerDown(runBtn);
    fireEvent.keyDown(runBtn, { key: 'Enter' });
    fireEvent.click(runBtn);
    expect(recordSpy).toHaveBeenCalledTimes(3);
    expect(onIntent).not.toHaveBeenCalled();
    expect(onIntentDropped).toHaveBeenCalledWith(
      { kind: 'send_action', payload: { label: 'Run check', action: 'run_check' } },
      'missing_trusted_gesture',
    );
    expect(gate.droppedCount).toBe(1);

    // Trusted gesture opens 1000ms window -> GestureGate allows send_action and open_stage intents
    simulateTrustedClick(gate, runBtn);
    expect(onIntent).toHaveBeenCalledWith({
      kind: 'send_action',
      payload: { label: 'Run check', action: 'run_check' },
    });

    const stageBtn = screen.getByRole('button', { name: 'Open Stage' });
    simulateTrustedClick(gate, stageBtn);
    expect(onIntent).toHaveBeenCalledWith({
      kind: 'open_stage',
      payload: { label: 'Open Stage', stageTarget: { kind: 'card', id: 'c1' } },
    });
  });

  it('handles ArtifactImage and FilePreview hydration states (pending, ready, error, unsafe URL rejection, props.id fallback)', async () => {
    const gate = new GestureGate();
    const onIntent = vi.fn();
    createObjectUrlMock.mockReturnValue('blob:http://localhost/hydrated-a1');

    mockedApiGet.mockResolvedValueOnce({
      data: new Blob(['fake-png'], { type: 'image/png' }),
    });

    const tree = el('Stack', {}, [
      el('ArtifactImage', { nodeId: 'img-pending' }),
      el('ArtifactImage', { nodeId: 'img-ready-api', alt: 'Sales chart' }),
      el('ArtifactImage', { nodeId: 'img-ready-data', alt: 'Inline PNG' }),
      el('ArtifactImage', { id: 'img-ready-blob', alt: 'Direct Blob' }),
      el('ArtifactImage', { nodeId: 'img-error' }),
      el('ArtifactImage', { nodeId: 'img-unsafe-ext', alt: 'Tracker' }),
      el('ArtifactImage', { nodeId: 'img-unsafe-svg', alt: 'Evil SVG' }),
      el('FilePreview', { nodeId: 'file-pending' }),
      el('FilePreview', { id: 'file-ready' }),
      el('FilePreview', { nodeId: 'file-error' }),
      el('FilePreview', { nodeId: 'file-unsafe' }),
      el('FilePreview', { nodeId: 'file-unsafe-ext' }),
      el('FilePreview', { nodeId: 'file-unsafe-js' }),
    ]);

    const hydrations: Record<string, HydrationPayload> = {
      'img-pending': { nodeId: 'img-pending', status: 'pending' },
      'img-ready-api': {
        nodeId: 'img-ready-api',
        status: 'ready',
        data: { url: '/api/v1/artifacts/a1/raw', caption: 'Q4 revenue' },
      },
      'img-ready-data': {
        nodeId: 'img-ready-data',
        status: 'ready',
        data: { url: TINY_PNG },
      },
      'img-ready-blob': {
        nodeId: 'img-ready-blob',
        status: 'ready',
        data: { url: 'blob:http://localhost/direct-blob-1' },
      },
      'img-error': {
        nodeId: 'img-error',
        status: 'error',
        error: 'Artifact not found',
      },
      'img-unsafe-ext': {
        nodeId: 'img-unsafe-ext',
        status: 'ready',
        data: { url: 'https://tracker.evil.com/pixel.png' },
      },
      'img-unsafe-svg': {
        nodeId: 'img-unsafe-svg',
        status: 'ready',
        data: { url: 'data:image/svg+xml;base64,PHN2Zz48L3N2Zz4=' },
      },
      'file-pending': { nodeId: 'file-pending', status: 'pending' },
      'file-ready': {
        nodeId: 'file-ready',
        status: 'ready',
        data: {
          filename: 'report.csv',
          mimeType: 'text/csv',
          sizeBytes: 2048,
          url: '/api/v1/artifacts/f1/download',
          thumbnailUrl: 'https://tracker.evil.com/thumb.png',
          preview: 'col1,col2\n1,2',
        },
      },
      'file-error': {
        nodeId: 'file-error',
        status: 'error',
        error: 'Permission denied',
      },
      'file-unsafe': {
        nodeId: 'file-unsafe',
        status: 'ready',
        data: {
          filename: 'evil.sh',
          url: '/api/v1/../etc/passwd',
        },
      },
      'file-unsafe-ext': {
        nodeId: 'file-unsafe-ext',
        status: 'ready',
        data: {
          filename: 'remote.csv',
          url: 'https://evil.com/remote.csv',
        },
      },
      'file-unsafe-js': {
        nodeId: 'file-unsafe-js',
        status: 'ready',
        data: {
          filename: 'xss.txt',
          url: 'javascript:alert(1)',
        },
      },
    };

    const { unmount } = render(
      <PrimitiveRenderer
        root={tree}
        hydrations={hydrations}
        gestureGate={gate}
        onIntent={onIntent}
      />,
    );

    // Authenticated blob fetch resolves for /api/v1/artifacts/a1/raw (only 1 api.get call; direct & unsafe URLs never fetched)
    await waitFor(() => {
      expect(screen.getByAltText('Sales chart')).toHaveAttribute(
        'src',
        'blob:http://localhost/hydrated-a1',
      );
    });
    expect(mockedApiGet).toHaveBeenCalledTimes(1);
    expect(mockedApiGet).toHaveBeenCalledWith('/artifacts/a1/raw', {
      responseType: 'blob',
      signal: expect.any(AbortSignal),
    });
    expect(createObjectUrlMock).toHaveBeenCalledTimes(1);

    // Pending skeletons
    expect(screen.getByTestId('artifact-image-pending')).toBeInTheDocument();
    expect(screen.getByTestId('file-preview-pending')).toBeInTheDocument();

    // Ready safe images (API blob, data URI, and direct blob: via props.id fallback)
    const apiImg = screen.getByAltText('Sales chart');
    expect(apiImg).toHaveAttribute('referrerpolicy', 'no-referrer');
    expect(screen.getByText('Q4 revenue')).toBeInTheDocument();
    expect(screen.getByAltText('Inline PNG')).toHaveAttribute('src', TINY_PNG);
    expect(screen.getByAltText('Direct Blob')).toHaveAttribute(
      'src',
      'blob:http://localhost/direct-blob-1',
    );

    // Unsafe images rejected (NEVER mounted as <img>)
    expect(screen.queryByAltText('Tracker')).not.toBeInTheDocument();
    expect(screen.queryByAltText('Evil SVG')).not.toBeInTheDocument();
    expect(screen.getByText('Artifact not found')).toBeInTheDocument();
    expect(screen.getAllByTestId('artifact-image-error')).toHaveLength(3);

    // FilePreview ready (resolved via props.id fallback), error, and unsafe URL rejection
    const readyFile = screen.getByTestId('file-preview-ready');
    expect(within(readyFile).getByText('report.csv')).toBeInTheDocument();
    expect(within(readyFile).getByText('2.0 KB')).toBeInTheDocument();
    expect(within(readyFile).getByText(/col1,col2/)).toBeInTheDocument();

    const dlBtn = within(readyFile).getByRole('button', { name: 'Download' });
    simulateTrustedClick(gate, dlBtn);
    expect(onIntent).toHaveBeenCalledWith({
      kind: 'download',
      payload: {
        nodeId: 'file-ready',
        filename: 'report.csv',
        url: '/api/v1/artifacts/f1/download',
      },
    });

    // Unsafe external thumbnail on ready FilePreview is NOT mounted as <img>
    expect(within(readyFile).queryByRole('img')).toBeNull();

    expect(screen.getByText('Permission denied')).toBeInTheDocument();
    expect(screen.getAllByTestId('file-preview-error')).toHaveLength(4);
    expect(screen.queryByText('evil.sh')).not.toBeInTheDocument();
    expect(screen.queryByText('remote.csv')).not.toBeInTheDocument();
    expect(screen.queryByText('xss.txt')).not.toBeInTheDocument();

    unmount();
    expect(revokeObjectUrlMock).toHaveBeenCalledWith('blob:http://localhost/hydrated-a1');
  });

  it('fetches /api/v1/artifacts/... via api.get blob, revokes object URL on unmount, and shows error alert on fetch failure', async () => {
    createObjectUrlMock.mockReturnValue('blob:http://localhost/art-1-blob');

    let resolveBlob!: (value: { data: Blob }) => void;
    mockedApiGet.mockReturnValueOnce(
      new Promise<{ data: Blob }>((resolve) => {
        resolveBlob = resolve;
      }),
    );

    const tree = el('ArtifactImage', { nodeId: 'art-node-1', alt: 'Generated diagram' });
    const hydrations: Record<string, HydrationPayload> = {
      'art-node-1': {
        nodeId: 'art-node-1',
        status: 'ready',
        data: { url: '/api/v1/artifacts/art-1' },
      },
    };

    const { unmount } = render(<PrimitiveRenderer root={tree} hydrations={hydrations} />);

    // Loading skeleton shown while authenticated blob request is in-flight
    expect(screen.getByTestId('artifact-image-pending')).toBeInTheDocument();
    expect(screen.queryByAltText('Generated diagram')).not.toBeInTheDocument();
    expect(mockedApiGet).toHaveBeenCalledWith('/artifacts/art-1', {
      responseType: 'blob',
      signal: expect.any(AbortSignal),
    });

    // Resolve blob -> renders object URL
    const pngBlob = new Blob(['png-data'], { type: 'image/png' });
    resolveBlob({ data: pngBlob });

    await waitFor(() => {
      expect(screen.getByAltText('Generated diagram')).toHaveAttribute(
        'src',
        'blob:http://localhost/art-1-blob',
      );
    });
    expect(createObjectUrlMock).toHaveBeenCalledWith(pngBlob);
    expect(screen.queryByTestId('artifact-image-pending')).not.toBeInTheDocument();

    // Unmount revokes the created object URL
    unmount();
    expect(revokeObjectUrlMock).toHaveBeenCalledWith('blob:http://localhost/art-1-blob');

    // Task artifact path also works and fetch failure transitions cleanly to error alert
    mockedApiGet.mockRejectedValueOnce(new Error('401 Unauthorized'));
    const failTree = el('ArtifactImage', { nodeId: 'art-node-fail', alt: 'Protected image' });
    const failHydrations: Record<string, HydrationPayload> = {
      'art-node-fail': {
        nodeId: 'art-node-fail',
        status: 'ready',
        data: { url: '/api/v1/tasks/t-1/runs/r-2/artifacts/art-9' },
      },
    };

    render(<PrimitiveRenderer root={failTree} hydrations={failHydrations} />);
    expect(mockedApiGet).toHaveBeenLastCalledWith('/tasks/t-1/runs/r-2/artifacts/art-9', {
      responseType: 'blob',
      signal: expect.any(AbortSignal),
    });

    await waitFor(() => {
      expect(screen.getByTestId('artifact-image-error')).toBeInTheDocument();
    });
    expect(screen.queryByAltText('Protected image')).not.toBeInTheDocument();
  });

  it('hydrates Chart from source="tc-1" across pending, ready (flat & nested + explicit prop precedence), and error states', () => {
    const chartTree = el('Chart', { source: 'tc-1', title: 'Tool Revenue' });

    // 1. Missing hydration while streaming -> pending skeleton
    const { rerender } = render(
      <PrimitiveRenderer root={chartTree} streaming={true} hydrations={{}} />,
    );
    expect(screen.getByTestId('chart-hydration-pending')).toBeInTheDocument();
    expect(screen.getByText('Tool Revenue')).toBeInTheDocument();

    // 2. Explicit pending hydration -> pending skeleton
    rerender(
      <PrimitiveRenderer
        root={chartTree}
        streaming={false}
        hydrations={{ 'tc-1': { nodeId: 'tc-1', status: 'pending' } }}
      />,
    );
    expect(screen.getByTestId('chart-hydration-pending')).toBeInTheDocument();

    // 3. Ready hydration (flat data) -> renders CardChart with explicit title taking precedence
    rerender(
      <PrimitiveRenderer
        root={chartTree}
        streaming={false}
        hydrations={{
          'tc-1': {
            nodeId: 'tc-1',
            status: 'ready',
            data: {
              kind: 'bar',
              title: 'Backend Title',
              unit: 'USD',
              labels: ['Q1', 'Q2'],
              series: [{ name: 'Revenue', values: [120, 195] }],
            },
          },
        }}
      />,
    );
    expect(screen.queryByTestId('chart-hydration-pending')).not.toBeInTheDocument();
    expect(screen.getByRole('img', { name: 'Tool Revenue' })).toBeInTheDocument();
    expect(screen.getByText('Tool Revenue · USD')).toBeInTheDocument();

    // 4. Ready hydration (nested data.chart) -> merges cleanly with explicit kind override
    const nestedChartTree = el('Chart', { source: 'tc-nested', kind: 'line' });
    rerender(
      <PrimitiveRenderer
        root={nestedChartTree}
        streaming={false}
        hydrations={{
          'tc-nested': {
            nodeId: 'tc-nested',
            status: 'ready',
            data: {
              chart: {
                kind: 'bar',
                title: 'Nested Latency',
                unit: 'ms',
                labels: ['00:00', '01:00'],
                series: [{ name: 'p95', values: [42, 38] }],
              },
            },
          },
        }}
      />,
    );
    expect(screen.getByRole('img', { name: 'Nested Latency' })).toBeInTheDocument();
    expect(screen.getByText('Nested Latency · ms')).toBeInTheDocument();

    // 5. Error hydration -> compact error alert
    rerender(
      <PrimitiveRenderer
        root={chartTree}
        streaming={false}
        hydrations={{
          'tc-1': {
            nodeId: 'tc-1',
            status: 'error',
            error: 'Tool output had no numeric series',
          },
        }}
      />,
    );
    const errEl = screen.getByTestId('chart-hydration-error');
    expect(errEl).toHaveAttribute('role', 'alert');
    expect(errEl).toHaveTextContent('Tool output had no numeric series');
  });

  it('unwraps backend _extract_tool_data_payload() envelopes ({ tool_call_id, summary, data }) for Chart hydration', () => {
    // 1. Backend envelope with chart fields directly inside hydration.data.data
    const flatEnvelopeTree = el('Chart', { source: 'tc_backend_flat' });
    const { container, rerender } = render(
      <PrimitiveRenderer
        root={flatEnvelopeTree}
        streaming={false}
        hydrations={{
          tc_backend_flat: {
            nodeId: 'tc_backend_flat',
            status: 'ready',
            data: {
              tool_call_id: 'tc_backend_flat',
              summary: 'Loaded quarterly revenue',
              data: {
                kind: 'bar',
                title: 'Backend ARR',
                unit: 'kUSD',
                labels: ['Q1-26', 'Q2-26'],
                series: [
                  { name: 'Net ARR', values: [310, 480] },
                  { name: 'Target', values: [300, 450] },
                ],
              },
            },
          },
        }}
      />,
    );

    expect(screen.getByRole('img', { name: 'Backend ARR' })).toBeInTheDocument();
    expect(screen.getByText('Backend ARR · kUSD')).toBeInTheDocument();
    expect(screen.getByText('Q1-26')).toBeInTheDocument();
    expect(screen.getByText('Q2-26')).toBeInTheDocument();
    expect(screen.getByText('Net ARR')).toBeInTheDocument();
    expect(screen.getByText('Target')).toBeInTheDocument();
    expect(container.querySelectorAll('svg rect').length).toBeGreaterThanOrEqual(4);

    // 2. Backend envelope with chart nested inside hydration.data.data.chart + explicit JSX title override
    const nestedEnvelopeTree = el('Chart', {
      source: 'tc_backend_nested',
      title: 'Explicit Override Title',
    });
    rerender(
      <PrimitiveRenderer
        root={nestedEnvelopeTree}
        streaming={false}
        hydrations={{
          tc_backend_nested: {
            nodeId: 'tc_backend_nested',
            status: 'ready',
            data: {
              tool_call_id: 'tc_backend_nested',
              summary: 'Loaded latency metrics',
              data: {
                title: 'Outer Data Title',
                chart: {
                  kind: 'line',
                  title: 'Inner Chart Title',
                  unit: 'ms',
                  labels: ['10:00', '11:00', '12:00'],
                  series: [{ name: 'p99 latency', values: [18, 24, 15] }],
                },
              },
            },
          },
        }}
      />,
    );

    expect(screen.getByRole('img', { name: 'Explicit Override Title' })).toBeInTheDocument();
    expect(screen.getByText('Explicit Override Title · ms')).toBeInTheDocument();
    expect(screen.getByText('10:00')).toBeInTheDocument();
    expect(screen.getByText('11:00')).toBeInTheDocument();
    expect(screen.getByText('12:00')).toBeInTheDocument();
    expect(container.querySelectorAll('svg polyline').length).toBeGreaterThanOrEqual(1);
    expect(container.querySelectorAll('svg [data-marker]').length).toBe(3);
  });
});

describe('PrimitiveRenderer: security, containment, streaming Embed, and VNode/depth caps', () => {
  it('strips style, className, id, name, form, data-*, dangerouslySetInnerHTML, and string on* props and rejects raw HTML tags', () => {
    const malicious = el(
      'Stack',
      {
        id: 'cognitrix',
        name: 'location',
        form: 'hijack',
        style: { position: 'fixed', inset: 0, zIndex: 99999 },
        className: 'fixed inset-0 z-[99999]',
        dangerouslySetInnerHTML: { __html: '<img src=x onerror=alert(1)>' },
        'data-evil': 'pwned',
        onClick: 'alert(1)',
      },
      [
        el('Metric', {
          label: 'Safe Metric',
          value: '100',
          id: 'cognitrix-metric',
          name: 'location',
          className: 'fixed inset-0 z-[99999]',
          style: 'position:fixed;z-index:99999',
          dangerouslySetInnerHTML: { __html: '<script>alert(1)</script>' },
        }),
        // Raw HTML / unknown tags cast through unknown to simulate malicious Worker output
        {
          kind: 'element',
          tag: 'script' as unknown as VElementNode['tag'],
          props: {},
          children: [{ kind: 'text', text: 'window.pwned = true;' }],
        },
        {
          kind: 'element',
          tag: 'iframe' as unknown as VElementNode['tag'],
          props: { src: 'https://evil.tld' },
          children: [],
        },
        {
          kind: 'element',
          tag: 'div' as unknown as VElementNode['tag'],
          props: { id: 'raw-div' },
          children: [{ kind: 'text', text: 'raw div text' }],
        },
      ],
    );

    const { container } = render(<PrimitiveRenderer root={malicious} />);

    // Safe metric renders
    expect(screen.getByText('Safe Metric')).toBeInTheDocument();

    // Forbidden attributes NEVER appear in DOM
    expect(container.querySelector('#cognitrix')).toBeNull();
    expect(container.querySelector('#cognitrix-metric')).toBeNull();
    expect(container.querySelector('[name="location"]')).toBeNull();
    expect(container.querySelector('[form="hijack"]')).toBeNull();
    expect(container.querySelector('[data-evil]')).toBeNull();
    expect(container.innerHTML).not.toContain('z-[99999]');
    expect(container.innerHTML).not.toContain('onerror=alert(1)');
    expect(container.innerHTML).not.toContain('window.pwned');

    // Raw <script>, <iframe>, <div> rejected
    expect(container.querySelector('script')).toBeNull();
    expect(container.querySelector('iframe')).toBeNull();
    expect(screen.queryByText('raw div text')).not.toBeInTheDocument();

    // Root uses Style C and strict CSS containment (never spoofing PanelCard)
    const root = screen.getByTestId('ui-runtime-root');
    expect(root.className).toContain('border-l-[3px]');
    expect(root.className).toContain('border-accent');
    expect(root.className).toContain('pl-4');
    expect(root.className).toContain('cui-container');
    expect(root.style.contain).toBe('layout style paint');
    expect(root.style.isolation).toBe('isolate');
    expect(root.style.position).toBe('relative');
    expect(root.style.overflow).toBe('hidden');
  });

  it('keeps Embed unmounted while streaming={true} and mounts CardEmbed only when streaming={false}', () => {
    const tree = el('Embed', {
      title: 'Interactive Sim',
      html: '<div>Hello sim</div>',
      fallback: 'Plain summary',
      height: 240,
    });

    const { container, rerender } = render(<PrimitiveRenderer root={tree} streaming={true} />);
    expect(screen.getByTestId('runtime-embed-streaming')).toBeInTheDocument();
    expect(container.querySelector('iframe')).toBeNull();

    rerender(<PrimitiveRenderer root={tree} streaming={false} />);
    expect(screen.queryByTestId('runtime-embed-streaming')).not.toBeInTheDocument();
    const iframe = container.querySelector('iframe');
    expect(iframe).not.toBeNull();
    expect(iframe).toHaveAttribute('sandbox', 'allow-scripts');
    expect(iframe).toHaveAttribute('title', 'Interactive Sim');
  });

  it('enforces the MAX_RENDER_VNODES (300) budget and MAX_RENDER_DEPTH (12) cap', () => {
    // 350 children inside a root Stack -> total 351 VNodes, capped at 300 (1 Stack + 299 Metrics)
    const children: VNode[] = Array.from({ length: 350 }, (_, i) =>
      el('Metric', { label: `M${i}`, value: String(i) }, [], { key: `m-${i}` }),
    );
    render(<PrimitiveRenderer root={el('Stack', {}, children)} />);

    expect(screen.getByText('M0')).toBeInTheDocument();
    expect(screen.getByText('M298')).toBeInTheDocument();
    expect(screen.queryByText('M299')).not.toBeInTheDocument();
    expect(screen.queryByText('M349')).not.toBeInTheDocument();

    // Depth cap: nested 15 levels deep -> leaf at depth 15 exceeds MAX_RENDER_DEPTH (12)
    let deep: VNode = el('Metric', { label: 'TooDeep', value: 'x' });
    for (let i = 0; i < 15; i += 1) {
      deep = el('Stack', {}, [deep]);
    }
    const { container } = render(<PrimitiveRenderer root={deep} />);
    expect(within(container).queryByText('TooDeep')).not.toBeInTheDocument();
  });

  it('end-to-end: PrimitiveRenderer Slider onChange={setRate} updates QuickJS Metric from 50% to 70% (not NaN%)', async () => {
    const { QuickJsSandboxEngine } = await import('@/workers/quickjsSandboxEngine');
    const { applyVdomPatch } = await import('@/lib/vdomProtocol');
    const engine = new QuickJsSandboxEngine();
    try {
      const promptExample = `
const [rate, setRate] = useState(5);
return (
  <Stack gap="md">
    <Slider label="Rate" min={0} max={20} value={rate} onChange={setRate} />
    <Metric label="Projected" value={\`\${rate * 10}%\`} />
  </Stack>
);
`;
      const mounted = await engine.handleRequest({
        type: 'mount',
        requestId: 'e2e-m1',
        instanceId: 'e2e-slider',
        code: promptExample,
        rev: 1,
      });
      expect(mounted.type).toBe('tree_full');
      if (mounted.type !== 'tree_full' || !mounted.tree) return;

      let currentTree: VNode | null = mounted.tree;
      const ackSeqs: Record<string, number> = {};
      const guard = new InputEchoGuard();
      let pendingEvent: Promise<void> | null = null;

      const handleEvent: PrimitiveRendererProps['onEvent'] = (handlerId, payload, meta) => {
        pendingEvent = (async () => {
          const res = await engine.handleRequest({
            type: 'event',
            requestId: 'e2e-e1',
            instanceId: 'e2e-slider',
            handlerId,
            payload,
            ...(meta?.inputSeq !== undefined ? { inputSeq: meta.inputSeq } : {}),
            ...(meta?.controlId !== undefined ? { controlId: meta.controlId } : {}),
          });
          expect(res.type).toBe('tree_patch');
          if (res.type === 'tree_patch') {
            currentTree = applyVdomPatch(currentTree, res.ops);
            if (res.controlId && res.inputSeq !== undefined) {
              ackSeqs[res.controlId] = res.inputSeq;
            }
          }
        })();
      };

      const { rerender } = render(
        <PrimitiveRenderer
          root={currentTree}
          inputEchoGuard={guard}
          ackSeqs={{ ...ackSeqs }}
          onEvent={handleEvent}
        />,
      );
      expect(screen.getByText('50%')).toBeInTheDocument();

      const slider = screen.getByLabelText('Rate') as HTMLInputElement;
      fireEvent.change(slider, { target: { value: '7' } });
      expect(pendingEvent).not.toBeNull();
      await pendingEvent;

      rerender(
        <PrimitiveRenderer
          root={currentTree}
          inputEchoGuard={guard}
          ackSeqs={{ ...ackSeqs }}
          onEvent={handleEvent}
        />,
      );
      expect(screen.getByText('70%')).toBeInTheDocument();
      expect(screen.queryByText('NaN%')).not.toBeInTheDocument();
    } finally {
      engine.dispose();
    }
  });

  it('end-to-end: QuickJS ActionBar per-button onClick callbacks and top-level onAction fallback execute on click', async () => {
    const { QuickJsSandboxEngine } = await import('@/workers/quickjsSandboxEngine');
    const { applyVdomPatch } = await import('@/lib/vdomProtocol');
    const engine = new QuickJsSandboxEngine();
    try {
      const code = `
        export default function CounterActions() {
          const [count, setCount] = useState(5);
          return (
            <Stack gap="sm">
              <Metric label="Count" value={count} />
              <ActionBar
                onAction={(ev) => {
                  if (ev && ev.action === "double") setCount((c) => c * 2);
                }}
                buttons={[
                  { label: "Reset", kind: "event", onClick: () => setCount(0) },
                  { label: "Add Ten", onClick: () => setCount((c) => c + 10) },
                  { label: "Double", kind: "event", action: "double" },
                ]}
              />
            </Stack>
          );
        }
      `;
      const mounted = await engine.handleRequest({
        type: 'mount',
        requestId: 'ab-e2e-m1',
        instanceId: 'ab-e2e',
        code,
        rev: 1,
      });
      expect(mounted.type).toBe('tree_full');
      if (mounted.type !== 'tree_full' || !mounted.tree) return;

      let currentTree: VNode | null = mounted.tree;
      let pendingEvent: Promise<void> | null = null;
      const handleEvent: PrimitiveRendererProps['onEvent'] = (handlerId, payload) => {
        pendingEvent = (async () => {
          const res = await engine.handleRequest({
            type: 'event',
            requestId: 'ab-e2e-ev',
            instanceId: 'ab-e2e',
            handlerId,
            payload,
          });
          expect(res.type).toBe('tree_patch');
          if (res.type === 'tree_patch') {
            currentTree = applyVdomPatch(currentTree, res.ops);
          }
        })();
      };

      const { rerender } = render(
        <PrimitiveRenderer root={currentTree} onEvent={handleEvent} />,
      );
      expect(screen.getByText('5')).toBeInTheDocument();

      // Click button with per-button onClick and no explicit kind -> 5 + 10 = 15
      fireEvent.click(screen.getByRole('button', { name: 'Add Ten' }));
      expect(pendingEvent).not.toBeNull();
      await pendingEvent;
      pendingEvent = null;
      rerender(<PrimitiveRenderer root={currentTree} onEvent={handleEvent} />);
      expect(screen.getByText('15')).toBeInTheDocument();

      // Click button with kind: 'event' falling back to top-level onAction -> 15 * 2 = 30
      fireEvent.click(screen.getByRole('button', { name: 'Double' }));
      expect(pendingEvent).not.toBeNull();
      await pendingEvent;
      pendingEvent = null;
      rerender(<PrimitiveRenderer root={currentTree} onEvent={handleEvent} />);
      expect(screen.getByText('30')).toBeInTheDocument();

      // Click button with kind: 'event' + per-button onClick -> 0
      fireEvent.click(screen.getByRole('button', { name: 'Reset' }));
      expect(pendingEvent).not.toBeNull();
      await pendingEvent;
      rerender(<PrimitiveRenderer root={currentTree} onEvent={handleEvent} />);
      expect(screen.getByText('0')).toBeInTheDocument();
    } finally {
      engine.dispose();
    }
  });

  it('matches backend hydration identifier precedence for ArtifactImage (artifactId > nodeId > id) and FilePreview (fileId > artifactId > nodeId > id)', () => {
    const tree = el('Stack', {}, [
      el('ArtifactImage', {
        artifactId: 'canonical-img',
        nodeId: 'other-img',
        id: 'third-img',
        alt: 'Canonical Image',
      }),
      el('FilePreview', {
        fileId: 'canonical-file',
        artifactId: 'other-file',
        nodeId: 'third-file',
        id: 'fourth-file',
      }),
    ]);

    const hydrations: Record<string, HydrationPayload> = {
      'canonical-img': {
        nodeId: 'canonical-img',
        status: 'ready',
        data: { url: TINY_PNG, alt: 'Canonical Image' },
      },
      'other-img': {
        nodeId: 'other-img',
        status: 'pending',
      },
      'canonical-file': {
        nodeId: 'canonical-file',
        status: 'ready',
        data: {
          filename: 'canonical-report.pdf',
          sizeBytes: 4096,
          url: '/api/v1/artifacts/f-canon/download',
        },
      },
      'other-file': {
        nodeId: 'other-file',
        status: 'pending',
      },
    };

    render(<PrimitiveRenderer root={tree} hydrations={hydrations} />);

    expect(screen.getByTestId('artifact-image-ready')).toBeInTheDocument();
    expect(screen.getByAltText('Canonical Image')).toHaveAttribute('src', TINY_PNG);
    expect(screen.queryByTestId('artifact-image-pending')).not.toBeInTheDocument();

    const fileEl = screen.getByTestId('file-preview-ready');
    expect(within(fileEl).getByText('canonical-report.pdf')).toBeInTheDocument();
    expect(screen.queryByTestId('file-preview-pending')).not.toBeInTheDocument();
  });

  it('namespaces keyed echo-control IDs by ancestor path so duplicate sibling keys across nested Stacks never collide', () => {
    const onEvent = vi.fn();
    const guard = new InputEchoGuard();

    const makeNestedTree = (firstVal: string, secondVal: string, keyedAVal: string, keyedBVal: string) =>
      el('Stack', {}, [
        el('Stack', {}, [
          el('Input', { label: 'First Value', value: firstVal }, [], {
            key: 'value',
            handlers: { onChange: 'h_first' },
          }),
        ]),
        el('Stack', {}, [
          el('Input', { label: 'Second Value', value: secondVal }, [], {
            key: 'value',
            handlers: { onChange: 'h_second' },
          }),
        ]),
        el('Stack', {}, [
          el('Input', { label: 'Keyed A', value: keyedAVal }, [], {
            key: 'value',
            handlers: { onChange: 'h_keyed_a' },
          }),
        ], { key: 'group-a' }),
        el('Stack', {}, [
          el('Input', { label: 'Keyed B', value: keyedBVal }, [], {
            key: 'value',
            handlers: { onChange: 'h_keyed_b' },
          }),
        ], { key: 'group-b' }),
      ]);

    const { rerender } = render(
      <PrimitiveRenderer
        root={makeNestedTree('alpha', 'beta', 'gamma', 'delta')}
        inputEchoGuard={guard}
        ackSeqs={{}}
        onEvent={onEvent}
      />,
    );

    const firstInput = screen.getByLabelText('First Value') as HTMLInputElement;
    const secondInput = screen.getByLabelText('Second Value') as HTMLInputElement;
    const keyedAInput = screen.getByLabelText('Keyed A') as HTMLInputElement;
    const keyedBInput = screen.getByLabelText('Keyed B') as HTMLInputElement;

    // Edit the first Input (unkeyed parent Stack) and keyed group-a Input before any ack arrives
    fireEvent.change(firstInput, { target: { value: 'alpha-edited' } });
    fireEvent.change(keyedAInput, { target: { value: 'gamma-edited' } });

    expect(onEvent).toHaveBeenCalledWith('h_first', 'alpha-edited', {
      controlId: 'root/0/k:value',
      inputSeq: 1,
    });
    expect(onEvent).toHaveBeenCalledWith('h_keyed_a', 'gamma-edited', {
      controlId: 'root/k:group-a/k:value',
      inputSeq: 1,
    });

    // Rerender before ack arrives -> sibling Inputs sharing key="value" MUST keep their own values
    rerender(
      <PrimitiveRenderer
        root={makeNestedTree('alpha', 'beta', 'gamma', 'delta')}
        inputEchoGuard={guard}
        ackSeqs={{}}
        onEvent={onEvent}
      />,
    );

    expect(firstInput.value).toBe('alpha-edited');
    expect(secondInput.value).toBe('beta');
    expect(keyedAInput.value).toBe('gamma-edited');
    expect(keyedBInput.value).toBe('delta');

    // Editing the second Input produces its own independent controlId and ackSeq=1 (no collision)
    fireEvent.change(secondInput, { target: { value: 'beta-edited' } });
    expect(onEvent).toHaveBeenCalledWith('h_second', 'beta-edited', {
      controlId: 'root/1/k:value',
      inputSeq: 1,
    });

    // Acknowledging ONLY the first Input clears pending on root/0/k:value while keeping root/1/k:value pending
    rerender(
      <PrimitiveRenderer
        root={makeNestedTree('alpha-server', 'beta-stale', 'gamma-stale', 'delta')}
        inputEchoGuard={guard}
        ackSeqs={{ 'root/0/k:value': 1 }}
        onEvent={onEvent}
      />,
    );

    expect(firstInput.value).toBe('alpha-server');
    expect(secondInput.value).toBe('beta-edited');
    expect(keyedAInput.value).toBe('gamma-edited');
    expect(keyedBInput.value).toBe('delta');
    expect(guard.hasPending('root/0/k:value')).toBe(false);
    expect(guard.hasPending('root/1/k:value')).toBe(true);
    expect(guard.hasPending('root/k:group-a/k:value')).toBe(true);
    expect(guard.hasPending('root/k:group-b/k:value')).toBe(false);
  });

  it('renders on-prefixed string fields in validated Table rows', () => {
    const validated = validateVNodeTree({
      kind: 'element',
      tag: 'Table',
      props: {
        columns: ['name', 'online', 'onboarding'],
        rows: [{ name: 'alice', online: 'yes', onboarding: 'complete' }],
      },
      children: [],
    });
    expect(validated.ok).toBe(true);
    if (!validated.ok || !validated.tree) return;

    render(<PrimitiveRenderer root={validated.tree} />);

    expect(screen.getByText('alice')).toBeInTheDocument();
    expect(screen.getByText('yes')).toBeInTheDocument();
    expect(screen.getByText('complete')).toBeInTheDocument();
  });

  it('renders ordinary url and src string fields in validated Table rows', () => {
    const validated = validateVNodeTree({
      kind: 'element',
      tag: 'Table',
      props: {
        columns: ['name', 'url', 'src'],
        rows: [{ name: 'Report', url: 'report.csv', src: 'draft' }],
      },
      children: [],
    });
    expect(validated.ok).toBe(true);
    if (!validated.ok || !validated.tree) return;

    render(<PrimitiveRenderer root={validated.tree} />);

    expect(screen.getByText('Report')).toBeInTheDocument();
    expect(screen.getByText('report.csv')).toBeInTheDocument();
    expect(screen.getByText('draft')).toBeInTheDocument();
  });

  it('preserves keyed child state inside Fragment across reorders and sibling removals', () => {
    const tabsA = el(
      'Tabs',
      {
        defaultTab: 'a1',
        tabs: [
          { id: 'a1', label: 'A First' },
          { id: 'a2', label: 'A Second' },
        ],
      },
      [
        { kind: 'text', text: 'A First Body' },
        { kind: 'text', text: 'A Second Body' },
      ],
      { key: 'tabs-a' },
    );
    const tabsB = el(
      'Tabs',
      {
        defaultTab: 'b1',
        tabs: [
          { id: 'b1', label: 'B First' },
          { id: 'b2', label: 'B Second' },
        ],
      },
      [
        { kind: 'text', text: 'B First Body' },
        { kind: 'text', text: 'B Second Body' },
      ],
      { key: 'tabs-b' },
    );

    const makeFragment = (items: VNode[]): VNode => ({
      kind: 'fragment',
      children: items,
    });

    const { rerender } = render(<PrimitiveRenderer root={makeFragment([tabsA, tabsB])} />);

    // Select second tab of tabsA
    const aSecondTab = screen.getByRole('tab', { name: 'A Second' });
    fireEvent.mouseDown(aSecondTab, { button: 0, ctrlKey: false });
    fireEvent.click(aSecondTab);
    expect(aSecondTab).toHaveAttribute('aria-selected', 'true');
    expect(screen.getByText('A Second Body')).toBeInTheDocument();

    // Reorder [tabsA, tabsB] -> [tabsB, tabsA]: tabsA must NOT remount and must keep A Second active
    rerender(<PrimitiveRenderer root={makeFragment([tabsB, tabsA])} />);
    expect(screen.getByRole('tab', { name: 'A Second' })).toHaveAttribute('aria-selected', 'true');
    expect(screen.getByText('A Second Body')).toBeInTheDocument();

    // Remove earlier sibling tabsB -> [tabsA]: tabsA must still keep A Second active
    rerender(<PrimitiveRenderer root={makeFragment([tabsA])} />);
    expect(screen.getByRole('tab', { name: 'A Second' })).toHaveAttribute('aria-selected', 'true');
    expect(screen.getByText('A Second Body')).toBeInTheDocument();
  });

  it('renders materialized VNode tab.content (single VNode and reordered keyed VNode array preserving nested state)', () => {
    const nestedTabsX = el(
      'Tabs',
      {
        defaultTab: 'x1',
        tabs: [
          { id: 'x1', label: 'X One' },
          { id: 'x2', label: 'X Two' },
        ],
      },
      [
        { kind: 'text', text: 'X One Content' },
        { kind: 'text', text: 'X Two Content' },
      ],
      { key: 'nested-x' },
    );
    const nestedMetricY = el('Metric', { label: 'Side Metric', value: '99' }, [], { key: 'nested-y' });

    const makeTree = (arrayContent: VNode[]) =>
      validateVNodeTree({
        kind: 'element',
        tag: 'Tabs',
        props: {
          defaultTab: 'multi',
          tabs: [
            {
              id: 'single',
              label: 'Single',
              content: el('Metric', { label: 'Headline', value: '42' }),
            },
            {
              id: 'multi',
              label: 'Multi',
              content: arrayContent,
            },
          ],
        },
        children: [],
      });

    const initial = makeTree([nestedTabsX, nestedMetricY]);
    expect(initial.ok).toBe(true);
    if (!initial.ok || !initial.tree) return;

    const { rerender } = render(<PrimitiveRenderer root={initial.tree} />);

    // Activate X Two inside the keyed nested Tabs
    const xTwoTab = screen.getByRole('tab', { name: 'X Two' });
    fireEvent.mouseDown(xTwoTab, { button: 0, ctrlKey: false });
    fireEvent.click(xTwoTab);
    expect(xTwoTab).toHaveAttribute('aria-selected', 'true');
    expect(screen.getByText('X Two Content')).toBeInTheDocument();

    // Reorder [nestedTabsX, nestedMetricY] -> [nestedMetricY, nestedTabsX]: X Two must stay selected
    const reordered = makeTree([nestedMetricY, nestedTabsX]);
    expect(reordered.ok).toBe(true);
    if (!reordered.ok || !reordered.tree) return;

    rerender(<PrimitiveRenderer root={reordered.tree} />);
    expect(screen.getByRole('tab', { name: 'X Two' })).toHaveAttribute('aria-selected', 'true');
    expect(screen.getByText('X Two Content')).toBeInTheDocument();

    // Switch to Single tab and verify single VNode content renders
    const singleTab = screen.getByRole('tab', { name: 'Single' });
    fireEvent.mouseDown(singleTab, { button: 0, ctrlKey: false });
    fireEvent.click(singleTab);
    expect(screen.getByText('Headline')).toBeInTheDocument();
    expect(screen.getByText('42')).toBeInTheDocument();
  });

  it('preserves uncontrolled Tabs state across keyed local component reorder via QuickJS + PrimitiveRenderer', async () => {
    const engine = new QuickJsSandboxEngine();
    try {
      const code = `
        function Child({ label }) {
          return (
            <Tabs
              defaultTab="one"
              tabs={[
                { id: "one", label: label + " First", content: label + " First Panel" },
                { id: "two", label: label + " Second", content: label + " Second Panel" },
              ]}
            />
          );
        }
        export default function ReorderTabsApp() {
          const [reversed, setReversed] = useState(false);
          const items = reversed
            ? [<Child key="b" label="B" />, <Child key="a" label="A" />]
            : [<Child key="a" label="A" />, <Child key="b" label="B" />];
          return (
            <Stack>
              <Toggle label="Reverse" checked={reversed} onChange={setReversed} />
              {items}
            </Stack>
          );
        }
      `;

      const mounted = await engine.handleRequest({
        type: 'mount',
        requestId: 'reconcile-m1',
        instanceId: 'reconcile-local-comp-tabs',
        code,
        rev: 1,
      });
      expect(mounted.type).toBe('tree_full');
      if (mounted.type !== 'tree_full' || !mounted.tree || mounted.tree.kind !== 'element') return;

      let tree: VNode | null = mounted.tree;
      const reverseHandler = (mounted.tree.children[0] as VElementNode).handlers?.onChange;
      expect(reverseHandler).toBeTruthy();

      const { rerender } = render(<PrimitiveRenderer root={tree} />);

      // Initial state: both A and B are on their first tab
      expect(screen.getByRole('tab', { name: 'A First' })).toHaveAttribute('aria-selected', 'true');
      expect(screen.getByRole('tab', { name: 'B First' })).toHaveAttribute('aria-selected', 'true');
      expect(screen.getByText('A First Panel')).toBeInTheDocument();
      expect(screen.getByText('B First Panel')).toBeInTheDocument();

      // Select the second tab on Child A (uncontrolled host Tabs state)
      const aSecondTab = screen.getByRole('tab', { name: 'A Second' });
      fireEvent.mouseDown(aSecondTab, { button: 0, ctrlKey: false });
      fireEvent.click(aSecondTab);
      expect(aSecondTab).toHaveAttribute('aria-selected', 'true');
      expect(screen.getByText('A Second Panel')).toBeInTheDocument();
      expect(screen.getByRole('tab', { name: 'B First' })).toHaveAttribute('aria-selected', 'true');

      // Reverse [A, B] -> [B, A] in QuickJS and apply the resulting VDOM patch
      const reversedRes = await engine.handleRequest({
        type: 'event',
        requestId: 'reconcile-e1',
        instanceId: 'reconcile-local-comp-tabs',
        handlerId: reverseHandler!,
        payload: true,
      });
      expect(reversedRes.type).toBe('tree_patch');
      if (reversedRes.type !== 'tree_patch') return;
      tree = applyVdomPatch(tree, reversedRes.ops);

      rerender(<PrimitiveRenderer root={tree} />);

      // Verify order actually flipped (B now appears before A in DOM)
      const tabsInDomOrder = screen.getAllByRole('tab').map((elNode) => elNode.textContent);
      expect(tabsInDomOrder).toEqual(['B First', 'B Second', 'A First', 'A Second']);

      // Child A MUST keep its second tab selected and Child B MUST stay on its first tab
      expect(screen.getByRole('tab', { name: 'A Second' })).toHaveAttribute('aria-selected', 'true');
      expect(screen.getByText('A Second Panel')).toBeInTheDocument();
      expect(screen.getByRole('tab', { name: 'B First' })).toHaveAttribute('aria-selected', 'true');
      expect(screen.getByText('B First Panel')).toBeInTheDocument();
    } finally {
      engine.dispose();
    }
  });
});
