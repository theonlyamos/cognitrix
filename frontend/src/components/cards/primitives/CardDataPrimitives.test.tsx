import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { act, fireEvent, render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { CardChart, CHART_SERIES_COLORS } from '@/components/cards/CardChart';
import { CardDiff } from '@/components/cards/primitives/CardDiff';
import { CardCode } from '@/components/cards/primitives/CardCode';
import { CardCallout } from '@/components/cards/primitives/CardCallout';
import { CardProgress } from '@/components/cards/primitives/CardProgress';
import { CARD_EMBED_CSP, CARD_EMBED_FRAME_PATH, CardEmbed } from '@/components/cards/primitives/CardEmbed';
import {
  CardInput,
  CardSelect,
  CardSlider,
  CardTable,
  CardToggle,
} from '@/components/cards/primitives/CardControls';

afterEach(() => {
  vi.restoreAllMocks();
  document.documentElement.classList.remove('dark', 'reduce-motion');
});

function mockResizeObserver() {
  const callbacks: Array<ResizeObserverCallback> = [];
  class MockResizeObserver implements ResizeObserver {
    constructor(cb: ResizeObserverCallback) {
      callbacks.push(cb);
    }
    observe() {}
    unobserve() {}
    disconnect() {}
  }
  const prev = globalThis.ResizeObserver;
  globalThis.ResizeObserver = MockResizeObserver;
  return {
    triggerWidth(width: number) {
      act(() => {
        for (const cb of callbacks) {
          cb([{ contentRect: { width } } as ResizeObserverEntry], {} as ResizeObserver);
        }
      });
    },
    restore() {
      globalThis.ResizeObserver = prev;
    },
  };
}

describe('CardChart', () => {
  it('supports bar, line, area, pie, and scatter kinds using --chart-1..5 tokens and min-h-[180px]', () => {
    expect(CHART_SERIES_COLORS).toEqual([
      'var(--chart-1)',
      'var(--chart-2)',
      'var(--chart-3)',
      'var(--chart-4)',
      'var(--chart-5)',
    ]);

    const labels = ['Q1', 'Q2', 'Q3'];
    const series = [
      { name: 'Actual', values: [10, 25, 18] },
      { name: 'Plan', values: [12, 20, 22] },
    ];

    for (const kind of ['bar', 'line', 'area', 'pie', 'scatter'] as const) {
      const { container, unmount } = render(
        <CardChart chart={{ kind, title: `${kind} chart`, labels, series }} />,
      );
      expect(screen.getByRole('img', { name: `${kind} chart` })).toBeInTheDocument();
      const group = screen.getByRole('group', { name: `${kind} chart` });
      expect(group).toHaveAttribute('tabindex', '0');
      expect(group.className).toContain('min-h-[180px]');
      expect(container.innerHTML).toContain('var(--chart-1)');
      if (kind !== 'pie') {
        expect(container.innerHTML).toContain('var(--chart-2)');
      }
      unmount();
    }
  });

  it('adds SVG dash patterns and distinct point markers on multi-series line charts', () => {
    const { container } = render(
      <CardChart
        chart={{
          kind: 'line',
          title: 'Multi-series',
          labels: ['Jan', 'Feb', 'Mar'],
          series: [
            { name: 'A', values: [1, 3, 2] },
            { name: 'B', values: [2, 2, 4] },
            { name: 'C', values: [3, 1, 3] },
          ],
        }}
      />,
    );

    const polylines = [...container.querySelectorAll('polyline')];
    expect(polylines).toHaveLength(3);
    expect(polylines[0].getAttribute('stroke-dasharray')).toBeNull();
    expect(polylines[1].getAttribute('stroke-dasharray')).toBeTruthy();
    expect(polylines[2].getAttribute('stroke-dasharray')).toBeTruthy();
    expect(polylines[1].getAttribute('stroke-dasharray')).not.toBe(polylines[2].getAttribute('stroke-dasharray'));

    expect(container.querySelector('[data-marker="circle"]')).toBeInTheDocument();
    expect(container.querySelector('[data-marker="square"]')).toBeInTheDocument();
    expect(container.querySelector('[data-marker="diamond"]')).toBeInTheDocument();
  });

  it('renders referenceLine, hover tooltip, keyboard Left/Right scrubbing, and click-to-select', async () => {
    const onSelectPoint = vi.fn();
    const { container } = render(
      <CardChart
        chart={{
          kind: 'scatter',
          title: 'Latency',
          unit: 'ms',
          labels: ['Mon', 'Tue', 'Wed'],
          series: [{ name: 'p95', values: [120, 180, 95] }],
        }}
        referenceLine={{ value: 150, label: 'SLO' }}
        selectedIndex={1}
        onSelectPoint={onSelectPoint}
      />,
    );

    const refGroup = screen.getByTestId('chart-reference-line');
    expect(refGroup).toHaveTextContent('SLO (150)');

    // Selected index renders tooltip immediately
    expect(screen.getByTestId('chart-tooltip')).toHaveTextContent('Tue');
    expect(screen.getByTestId('chart-tooltip')).toHaveTextContent('(selected)');

    // Keyboard arrow scrubbing (advances from active/selected index 1 -> 2 -> 1 -> 0)
    const group = screen.getByRole('group', { name: 'Latency' });
    group.focus();
    fireEvent.keyDown(group, { key: 'ArrowRight' });
    expect(screen.getByTestId('chart-tooltip')).toHaveTextContent('Wed');
    fireEvent.keyDown(group, { key: 'ArrowLeft' });
    expect(screen.getByTestId('chart-tooltip')).toHaveTextContent('Tue');
    fireEvent.keyDown(group, { key: 'ArrowLeft' });
    expect(screen.getByTestId('chart-tooltip')).toHaveTextContent('Mon');

    fireEvent.keyDown(group, { key: 'Enter' });
    expect(onSelectPoint).toHaveBeenCalledWith(0, 'Mon');

    // Click-to-select via hit target
    const wedHit = container.querySelector('[data-hit-index="2"]')!;
    await userEvent.click(wedHit);
    expect(onSelectPoint).toHaveBeenCalledWith(2, 'Wed');
  });

  it('supports pie chart selection and keyboard scrubbing', async () => {
    const onSelectPoint = vi.fn();
    render(
      <CardChart
        chart={{
          kind: 'pie',
          title: 'Share',
          labels: ['Web', 'Mobile'],
          series: [{ name: 'Traffic', values: [70, 30] }],
        }}
        onSelectPoint={onSelectPoint}
      />,
    );

    const group = screen.getByRole('group', { name: 'Share' });
    fireEvent.keyDown(group, { key: 'ArrowRight' });
    expect(screen.getByTestId('chart-tooltip')).toHaveTextContent('Web');
    expect(screen.getByTestId('chart-tooltip')).toHaveTextContent('70%');

    await userEvent.click(screen.getByRole('button', { name: /Mobile/ }));
    expect(onSelectPoint).toHaveBeenCalledWith(1, 'Mobile');
  });

  it('guards shrinking labels (UI-2), zero-total empty ring (UI-13), keyboard legend focus/activation (UI-8), and 44px legend buttons (UI-17)', async () => {
    const onSelectPoint = vi.fn();
    const { rerender } = render(
      <CardChart
        chart={{
          kind: 'pie',
          title: 'Shrinking Pie',
          labels: ['A', 'B', 'C'],
          series: [{ name: 'Val', values: [10, 20, 30] }],
        }}
        onSelectPoint={onSelectPoint}
      />,
    );

    const btnC = screen.getByRole('button', { name: /C/ });
    expect(btnC.className).toContain('min-h-11');
    // Focus legend button -> updates tooltip via onFocus (UI-8)
    fireEvent.focus(btnC);
    expect(screen.getByTestId('chart-tooltip')).toHaveTextContent('C');

    // Pressing Enter on legend button must NOT be hijacked by parent handleKeyDown (UI-8)
    fireEvent.keyDown(btnC, { key: 'Enter' });
    expect(onSelectPoint).not.toHaveBeenCalled();

    // Shrink labels from 3 to 1 while inspectedIndex was 2 -> must NOT throw (UI-2)
    rerender(
      <CardChart
        chart={{
          kind: 'pie',
          title: 'Shrinking Pie',
          labels: ['Only'],
          series: [{ name: 'Val', values: [0] }],
        }}
        onSelectPoint={onSelectPoint}
      />,
    );

    // Zero total draws neutral dashed empty ring and shows 0% (UI-13)
    const emptyRing = screen.getByTestId('pie-empty-ring');
    expect(emptyRing).toHaveAttribute('stroke', 'var(--line)');
    expect(emptyRing).toHaveAttribute('stroke-dasharray', '4 4');
    expect(screen.getByRole('button', { name: /Only/ })).toHaveTextContent('0%');

    // Also verify non-pie CardChart survives shrinking labels while inspectedIndex is out of range (UI-2)
    rerender(
      <CardChart
        chart={{
          kind: 'bar',
          title: 'Shrinking Bar',
          labels: ['M1', 'M2', 'M3'],
          series: [{ name: 'S', values: [1, 2, 3] }],
        }}
      />,
    );
    const barGroup = screen.getByRole('group', { name: 'Shrinking Bar' });
    fireEvent.keyDown(barGroup, { key: 'End' });
    expect(screen.getByTestId('chart-tooltip')).toHaveTextContent('M3');
    rerender(
      <CardChart
        chart={{
          kind: 'bar',
          title: 'Shrinking Bar',
          labels: ['M1'],
          series: [{ name: 'S', values: [Number.NaN] }],
        }}
      />,
    );
    expect(screen.queryByTestId('chart-tooltip')).not.toBeInTheDocument();
  });
});

describe('CardDiff', () => {
  it('shows "No differences" for identical inputs', () => {
    render(<CardDiff title="config.ts" before={'a\nb\nc'} after={'a\nb\nc'} />);
    expect(screen.getByText('No differences')).toBeInTheDocument();
  });

  it('renders unified diff with +/- gutters, tokenized classes, and sr-only Added/Removed labels', () => {
    render(
      <CardDiff
        title="settings.json"
        before={'{\n  "timeout": 10\n}'}
        after={'{\n  "timeout": 30\n}'}
        layout="unified"
      />,
    );

    const removedSr = screen.getByText('Removed');
    expect(removedSr).toHaveClass('sr-only');
    expect(removedSr.parentElement).toHaveClass('text-danger-ink');
    expect(removedSr.parentElement).toHaveTextContent('-');

    const addedSr = screen.getByText('Added');
    expect(addedSr).toHaveClass('sr-only');
    expect(addedSr.parentElement?.className).toContain('text-[var(--ok-ink,var(--ok))]');
    expect(addedSr.parentElement).toHaveTextContent('+');
  });

  it('collapses long unchanged hunks and expands them on click', async () => {
    const lines = Array.from({ length: 20 }, (_, i) => `line ${i + 1}`);
    const before = lines.join('\n');
    const afterLines = [...lines];
    afterLines[18] = 'line 19 modified';
    const after = afterLines.join('\n');

    render(<CardDiff before={before} after={after} layout="unified" collapseUnchanged />);

    expect(screen.queryByText('line 1')).not.toBeInTheDocument();
    const expandBtn = screen.getByRole('button', { name: /Show \d+ unchanged lines/ });
    await userEvent.click(expandBtn);
    expect(screen.getByText('line 1')).toBeInTheDocument();
  });

  it('switches layout="auto" from unified to split at container width >= 680px', () => {
    const ro = mockResizeObserver();
    try {
      const { container } = render(
        <CardDiff before={'alpha\nbeta'} after={'alpha\ngamma'} layout="auto" beforeLabel="Old" afterLabel="New" />,
      );
      const root = container.firstElementChild as HTMLElement;
      expect(root).toHaveAttribute('data-diff-layout', 'unified');

      ro.triggerWidth(720);
      expect(root).toHaveAttribute('data-diff-layout', 'split');
      expect(screen.getByText('Old')).toBeInTheDocument();
      expect(screen.getByText('New')).toBeInTheDocument();

      ro.triggerWidth(500);
      expect(root).toHaveAttribute('data-diff-layout', 'unified');
    } finally {
      ro.restore();
    }
  });

  it('bounds diffs to 500 lines per side with a truncation notice', () => {
    const bigBefore = Array.from({ length: 520 }, (_, i) => `row-${i}`).join('\n');
    const bigAfter = Array.from({ length: 520 }, (_, i) => (i === 5 ? 'row-5-changed' : `row-${i}`)).join('\n');
    render(<CardDiff before={bigBefore} after={bigAfter} layout="unified" collapseUnchanged={false} />);
    expect(screen.getByText(/Showing first 500 lines per side/)).toBeInTheDocument();
    expect(screen.queryByText('row-510')).not.toBeInTheDocument();
  });
});

describe('CardCode', () => {
  it('renders filename, language, line numbers, highlighted lines, and hljs syntax tokens', () => {
    const code = 'const answer = 42;\n// comment\nreturn "ok";';
    const { container } = render(
      <CardCode
        code={code}
        language="ts"
        filename="calc.ts"
        highlightLines={[2]}
        showLineNumbers
      />,
    );

    expect(screen.getByText('calc.ts')).toBeInTheDocument();
    expect(screen.getByText('ts')).toBeInTheDocument();
    expect(container.querySelector('.hljs-keyword')).toHaveTextContent('const');
    expect(container.querySelector('.hljs-number')).toHaveTextContent('42');
    expect(container.querySelector('.hljs-comment')).toHaveTextContent('// comment');
    expect(container.querySelector('.hljs-string')).toHaveTextContent('"ok"');

    const line2 = container.querySelector('[data-line-number="2"]');
    expect(line2).toHaveAttribute('data-highlighted', 'true');
    expect(screen.getByText('Highlighted line')).toHaveClass('sr-only');
  });

  it('copies raw code via accessible copy button and respects copyable={false} / showLineNumbers={false}', async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, 'clipboard', {
      value: { writeText },
      configurable: true,
    });

    const { container, rerender } = render(<CardCode code={'echo "hi"'} language="bash" copyable />);
    const copyBtn = screen.getByRole('button', { name: 'Copy code' });
    await userEvent.click(copyBtn);
    expect(writeText).toHaveBeenCalledWith('echo "hi"');
    expect(screen.getByRole('button', { name: 'Copied code' })).toBeInTheDocument();

    rerender(<CardCode code={'plain'} copyable={false} showLineNumbers={false} />);
    expect(screen.queryByRole('button', { name: /Copy/i })).not.toBeInTheDocument();
    expect(container.querySelector('[data-line-number="1"] [aria-hidden="true"]')).toBeNull();
  });
});

describe('CardCallout', () => {
  it('renders all tones with Lucide icon, sr-only tone label, and text-fg body', () => {
    const tones = [
      ['neutral', 'Note'],
      ['info', 'Information'],
      ['ok', 'Success'],
      ['warn', 'Warning'],
      ['danger', 'Error'],
    ] as const;

    for (const [tone, expectedLabel] of tones) {
      const { container, unmount } = render(
        <CardCallout tone={tone} title={`${tone} title`} text="Body copy here" />,
      );
      const box = container.firstElementChild as HTMLElement;
      expect(box).toHaveAttribute('data-tone', tone);
      expect(box).toHaveAttribute('role', tone === 'danger' ? 'alert' : 'note');
      expect(box.querySelector('svg')).toBeInTheDocument();
      expect(screen.getByText(`${expectedLabel}:`)).toHaveClass('sr-only');
      const body = screen.getByText('Body copy here');
      expect(body).toHaveClass('text-fg');
      unmount();
    }
  });

  it('supports collapsible and defaultCollapsed toggling', async () => {
    render(
      <CardCallout
        tone="warn"
        title="Migration note"
        text="Hidden until expanded"
        collapsible
        defaultCollapsed
      />,
    );

    const toggle = screen.getByRole('button', { name: /Migration note/ });
    expect(toggle).toHaveAttribute('aria-expanded', 'false');
    expect(screen.queryByText('Hidden until expanded')).not.toBeInTheDocument();

    await userEvent.click(toggle);
    expect(toggle).toHaveAttribute('aria-expanded', 'true');
    expect(screen.getByText('Hidden until expanded')).toBeInTheDocument();
  });
});

describe('CardProgress', () => {
  it('renders bar mode with role="progressbar", clamped values, and motion-reduce:transition-none', () => {
    const { container } = render(
      <CardProgress mode="bar" label="Upload" value={150} max={200} tone="ok" />,
    );
    const bar = screen.getByRole('progressbar', { name: 'Upload' });
    expect(bar).toHaveAttribute('aria-valuenow', '150');
    expect(bar).toHaveAttribute('aria-valuemin', '0');
    expect(bar).toHaveAttribute('aria-valuemax', '200');
    expect(screen.getByText('75%')).toBeInTheDocument();
    const fill = bar.firstElementChild as HTMLElement;
    expect(fill.style.width).toBe('75%');
    expect(fill.className).toContain('motion-reduce:transition-none');
    expect(container.querySelector('svg')).toBeInTheDocument();
  });

  it('renders steps mode with non-color icons, sr-only statuses, and switches vertical when >4 steps or <640px', () => {
    const ro = mockResizeObserver();
    try {
      const fourSteps = [
        { label: 'Fetch', status: 'done' as const, detail: '200 OK' },
        { label: 'Parse', status: 'active' as const },
        { label: 'Validate', status: 'pending' as const },
        { label: 'Deploy', status: 'error' as const, detail: 'Timeout' },
      ];
      const { container, rerender } = render(<CardProgress mode="steps" label="Pipeline" steps={fourSteps} />);
      const root = container.firstElementChild as HTMLElement;

      expect(screen.getByText('Completed')).toHaveClass('sr-only');
      expect(screen.getByText('In progress')).toHaveClass('sr-only');
      expect(screen.getByText('Pending')).toHaveClass('sr-only');
      expect(screen.getByText('Error')).toHaveClass('sr-only');
      expect(screen.getByText('200 OK')).toBeInTheDocument();
      expect(screen.getByText('Timeout')).toBeInTheDocument();
      expect(screen.getByText('Parse').closest('li')).toHaveAttribute('aria-current', 'step');

      ro.triggerWidth(720);
      expect(root).toHaveAttribute('data-orientation', 'horizontal');

      ro.triggerWidth(500);
      expect(root).toHaveAttribute('data-orientation', 'vertical');

      // >4 steps stays vertical even on wide containers
      ro.triggerWidth(900);
      rerender(
        <CardProgress
          mode="steps"
          steps={[...fourSteps, { label: 'Verify', status: 'pending' }]}
        />,
      );
      expect(root).toHaveAttribute('data-orientation', 'vertical');
    } finally {
      ro.restore();
    }
  });
});

describe('CardEmbed', () => {
  it('does NOT mount iframe while streaming is true, and clamps height to 120..560 (default 320)', () => {
    const { rerender } = render(
      <CardEmbed title="Interactive Plot" html="<p>Hi</p>" fallback="Plain text fallback" streaming height={50} />,
    );
    expect(screen.queryByTitle('Interactive Plot')).not.toBeInTheDocument();
    expect(screen.getByTestId('embed-streaming')).toHaveStyle({ height: '120px' });

    rerender(<CardEmbed title="Interactive Plot" html="<p>Hi</p>" fallback="Plain text fallback" height={50} />);
    expect(screen.getByTitle('Interactive Plot')).toHaveStyle({ height: '120px' });

    rerender(<CardEmbed title="Interactive Plot" html="<p>Hi</p>" fallback="Plain text fallback" height={999} />);
    expect(screen.getByTitle('Interactive Plot')).toHaveStyle({ height: '560px' });

    rerender(<CardEmbed title="Interactive Plot" html="<p>Hi</p>" fallback="Plain text fallback" />);
    expect(screen.getByTitle('Interactive Plot')).toHaveStyle({ height: '320px' });
  });

  it('serves embeds via server-hosted sandbox frame (no srcDoc), enforces opaque sandbox, and posts render+theme payload', () => {
    document.documentElement.classList.add('dark', 'reduce-motion');

    render(
      <CardEmbed
        title="Sandbox Demo"
        html="<canvas id='c'></canvas><script>window.__ran=1</script>"
        fallback="Canvas summary"
      />,
    );

    const iframe = screen.getByTitle('Sandbox Demo') as HTMLIFrameElement;
    expect(iframe.tagName).toBe('IFRAME');

    const sandbox = iframe.getAttribute('sandbox') ?? '';
    expect(sandbox.trim()).toBe('allow-scripts');
    expect(sandbox).not.toContain('allow-same-origin');
    expect(sandbox).not.toContain('allow-top-navigation');
    expect(sandbox).not.toContain('allow-popups');
    expect(sandbox).not.toContain('allow-forms');

    expect(iframe.getAttribute('referrerpolicy')).toBe('no-referrer');
    expect(iframe.getAttribute('srcdoc')).toBeNull();
    expect(iframe.getAttribute('src')).toMatch(new RegExp(`${CARD_EMBED_FRAME_PATH.replace(/\//g, '\\/')}$`));
    expect(CARD_EMBED_CSP).toContain("connect-src 'none'");
    expect(CARD_EMBED_CSP).toContain("script-src 'unsafe-inline'");

    // Verify atomic render+theme postMessage on load
    const postMessage = vi.fn();
    Object.defineProperty(iframe, 'contentWindow', {
      value: { postMessage },
      configurable: true,
    });

    fireEvent.load(iframe);
    expect(postMessage).toHaveBeenCalledTimes(1);
    expect(postMessage).toHaveBeenCalledWith(
      expect.objectContaining({
        cognitrix: 1,
        type: 'render',
        html: "<canvas id='c'></canvas><script>window.__ran=1</script>",
        theme: 'dark',
        reduceMotion: true,
        tokens: expect.objectContaining({
          '--bg': expect.any(String),
          '--fg': expect.any(String),
          '--accent': expect.any(String),
        }),
      }),
      '*',
    );
  });

  it('toggles cleanly between interactive view and fallback text', async () => {
    render(
      <CardEmbed
        title="Audio Synth"
        html="<button>Play</button>"
        fallback="C major chord progression (C4-E4-G4)"
      />,
    );

    expect(screen.getByTitle('Audio Synth')).toBeInTheDocument();
    const toggle = screen.getByRole('button', { name: 'Fallback' });
    await userEvent.click(toggle);

    expect(screen.queryByTitle('Audio Synth')).not.toBeInTheDocument();
    expect(screen.getByTestId('embed-fallback')).toHaveTextContent('C major chord progression (C4-E4-G4)');

    const backBtn = screen.getByRole('button', { name: 'Interactive' });
    expect(backBtn).not.toHaveAttribute('aria-pressed');
    await userEvent.click(backBtn);
    expect(screen.getByTitle('Audio Synth')).toBeInTheDocument();
  });

  it('throttles/one-shots ready handler and ignores messages from foreign window sources (SEC-6)', () => {
    render(
      <CardEmbed
        title="Security Demo"
        html="<p>Test</p>"
        fallback="Fallback text"
      />,
    );
    const iframe = screen.getByTitle('Security Demo') as HTMLIFrameElement;
    expect(iframe.getAttribute('srcdoc')).toBeNull();
    expect(iframe.getAttribute('src')).toContain(CARD_EMBED_FRAME_PATH);

    const postMessage = vi.fn();
    const fakeWin = { postMessage };
    Object.defineProperty(iframe, 'contentWindow', {
      value: fakeWin,
      configurable: true,
    });

    // Foreign source is ignored
    window.dispatchEvent(new MessageEvent('message', { source: window, data: { cognitrix: 1, type: 'ready' } }));
    expect(postMessage).not.toHaveBeenCalled();

    // Dispatch multiple ready messages from iframe — only first triggers sendRender
    window.dispatchEvent(new MessageEvent('message', { source: fakeWin as unknown as Window, data: { cognitrix: 1, type: 'ready' } }));
    window.dispatchEvent(new MessageEvent('message', { source: fakeWin as unknown as Window, data: { cognitrix: 1, type: 'ready' } }));
    window.dispatchEvent(new MessageEvent('message', { source: fakeWin as unknown as Window, data: { cognitrix: 1, type: 'ready' } }));
    expect(postMessage).toHaveBeenCalledTimes(1);
    expect(postMessage).toHaveBeenCalledWith(
      expect.objectContaining({ cognitrix: 1, type: 'render', html: '<p>Test</p>' }),
      '*',
    );
  });
});

describe('UI-1, UI-9, UI-11, UI-12, UI-14, UI-15, UI-16, UI-17, UI-18 regressions', () => {
  it('CardCallout & CardProgress handle info tone and unknown runtime tone/status safely (UI-1, BE-4)', () => {
    const { container: c1 } = render(
      <CardCallout tone={'bogus' as never} text="Safe callout" />,
    );
    expect(c1.firstElementChild).toHaveAttribute('data-tone', 'neutral');

    const { container: c2 } = render(
      <CardProgress mode="bar" label="Info" value={50} max={100} tone="info" />,
    );
    expect(c2.firstElementChild).toHaveAttribute('data-tone', 'info');

    const { container: c3 } = render(
      <CardProgress mode="bar" label="Unknown" value={50} max={100} tone={'bogus' as never} />,
    );
    expect(c3.firstElementChild).toHaveAttribute('data-tone', 'neutral');

    render(
      <CardProgress
        mode="steps"
        steps={[{ label: 'Step X', status: 'unknown_status' as never }]}
      />,
    );
    expect(screen.getByText('Pending')).toHaveClass('sr-only');
  });

  it('CardCode falls back to execCommand copy and shows error notice on failure (UI-14)', async () => {
    Object.defineProperty(navigator, 'clipboard', { value: undefined, configurable: true });
    const execOk = vi.fn().mockReturnValue(true);
    Object.defineProperty(document, 'execCommand', { value: execOk, configurable: true });

    const { rerender } = render(<CardCode code="const x = 1;" language="ts" />);
    await userEvent.click(screen.getByRole('button', { name: 'Copy code' }));
    expect(execOk).toHaveBeenCalledWith('copy');
    expect(screen.getByRole('button', { name: 'Copied code' })).toBeInTheDocument();

    const execFail = vi.fn().mockReturnValue(false);
    Object.defineProperty(document, 'execCommand', { value: execFail, configurable: true });
    rerender(<CardCode code="const y = 2;" language="ts" />);
    await userEvent.click(screen.getByRole('button', { name: /Cop(y|ied)/ }));
    expect(screen.getAllByText('Could not copy code to clipboard.').length).toBeGreaterThan(0);
  });

  it('CardTable partitions non-numeric placeholders consistently after numbers and uses role=grid when selectable (UI-9, UI-17)', async () => {
    render(
      <CardTable
        title="Metrics"
        columns={['Name', 'Score']}
        numeric={[false, true]}
        sortable
        searchable
        rows={[
          ['Missing', '—'],
          ['High', '100'],
          ['Low', '5'],
          ['AlsoMissing', 'N/A'],
        ]}
        onSelectRow={vi.fn()}
      />,
    );

    const grid = screen.getByRole('grid');
    const sortBtn = screen.getByRole('button', { name: 'Score' });
    expect(sortBtn.className).toContain('min-h-11');

    // Ascending: 5, 100, then non-numeric placeholders
    await userEvent.click(sortBtn);
    const ascNames = [...grid.querySelectorAll('tbody tr')].map((tr) => tr.querySelector('td')?.textContent);
    expect(ascNames.slice(0, 2)).toEqual(['Low', 'High']);
    expect(ascNames.slice(2)).toEqual(['Missing', 'AlsoMissing']);

    // Descending: 100, 5, then non-numeric placeholders still at the bottom
    await userEvent.click(sortBtn);
    const descNames = [...grid.querySelectorAll('tbody tr')].map((tr) => tr.querySelector('td')?.textContent);
    expect(descNames.slice(0, 2)).toEqual(['High', 'Low']);
    expect(descNames.slice(2)).toEqual(['AlsoMissing', 'Missing']);
  });

  it('CardInput number uses text+decimal, keeps out-of-range error on blur, and wires aria-describedby (UI-11, UI-17)', async () => {
    const onChange = vi.fn();
    render(
      <CardInput
        label="Seats"
        value={5}
        inputType="number"
        min={1}
        max={10}
        description="Between 1 and 10"
        onChange={onChange}
      />,
    );

    const input = screen.getByLabelText('Seats') as HTMLInputElement;
    expect(input).toHaveAttribute('type', 'text');
    expect(input).toHaveAttribute('inputmode', 'decimal');
    const desc = screen.getByText('Between 1 and 10');
    expect(input.getAttribute('aria-describedby')).toBe(desc.id);

    // Typing "-" is not wiped and typing out-of-range value preserves error across blur
    await userEvent.clear(input);
    await userEvent.type(input, '-');
    expect(input.value).toBe('-');
    await userEvent.type(input, '5');
    expect(input.value).toBe('-5');
    fireEvent.blur(input);
    expect(input.value).toBe('-5');
    const alert = screen.getByRole('alert');
    expect(alert).toHaveTextContent('Must be at least 1');
    expect(input.getAttribute('aria-describedby')).toBe(alert.id);
  });

  it('CardSelect segmented radiogroup implements roving tabIndex and moves focus on Arrow keys (UI-12)', () => {
    const onChange = vi.fn();
    render(
      <CardSelect
        label="Mode"
        value="a"
        variant="segmented"
        options={[
          { value: 'a', label: 'Alpha' },
          { value: 'b', label: 'Beta' },
          { value: 'c', label: 'Gamma' },
        ]}
        onChange={onChange}
      />,
    );

    const radios = screen.getAllByRole('radio');
    expect(radios[0]).toHaveAttribute('tabindex', '0');
    expect(radios[1]).toHaveAttribute('tabindex', '-1');
    expect(radios[2]).toHaveAttribute('tabindex', '-1');

    radios[0].focus();
    fireEvent.keyDown(screen.getByRole('radiogroup'), { key: 'ArrowRight' });
    expect(onChange).toHaveBeenCalledWith('b');
    expect(document.activeElement).toBe(radios[1]);
  });

  it('CardSlider sanitizes degenerate bounds and uses accent-accent-ink without appearance-none (UI-16) and CardToggle has expanded touch target (UI-17)', () => {
    render(
      <>
        <CardSlider label="Degenerate" value={5} min={10} max={5} step={-2} onChange={vi.fn()} />
        <CardToggle label="Enabled" checked={false} onChange={vi.fn()} />
      </>,
    );

    const slider = screen.getByLabelText('Degenerate') as HTMLInputElement;
    expect(slider).toBeDisabled();
    expect(slider.min).toBe('10');
    expect(slider.max).toBe('10');
    expect(slider.step).toBe('1');
    expect(slider.className).not.toContain('appearance-none');
    expect(slider.className).toContain('accent-accent-ink');

    const toggle = screen.getByRole('switch', { name: 'Enabled' });
    expect(toggle.className).toContain('before:-inset-y-2.5');
  });

  it('app.css drops paint containment on .cui-root, uses --ok-ink for hljs-string, removes dead .cui-diff-split, and defines @container cui layout helpers (UI-15, UI-18)', () => {
    const css = readFileSync(resolve(process.cwd(), 'src/app.css'), 'utf8');
    expect(css).toContain('contain: layout style;');
    expect(css).not.toContain('contain: layout style paint;');
    expect(css).toContain('.md .hljs-string, .md .hljs-regexp, .md .hljs-addition { color: var(--ok-ink, var(--ok)); }');
    expect(css).not.toContain('.cui-diff-split');
    expect(css).toContain('.cui-stack-row');
    expect(css).toContain('.cui-grid-cols-2');
  });
});
