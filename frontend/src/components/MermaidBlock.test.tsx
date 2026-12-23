import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const { initializeMock, parseMock, renderMock } = vi.hoisted(() => ({
  initializeMock: vi.fn(),
  parseMock: vi.fn(),
  renderMock: vi.fn(),
}));

vi.mock('mermaid', () => ({
  default: {
    initialize: initializeMock,
    parse: parseMock,
    render: renderMock,
  },
}));

import MermaidBlock from '@/components/MermaidBlock';

describe('MermaidBlock', () => {
  const setClipboard = (clipboard: unknown) =>
    Object.defineProperty(navigator, 'clipboard', { value: clipboard, configurable: true });

  const flushRender = async (ms: number) => {
    await act(async () => {
      await vi.advanceTimersByTimeAsync(ms);
      for (let i = 0; i < 12; i++) await Promise.resolve();
    });
  };

  beforeEach(() => {
    vi.useFakeTimers();
    initializeMock.mockReset();
    parseMock.mockReset().mockResolvedValue({ diagramType: 'flowchart-v2' });
    renderMock.mockReset().mockImplementation(async (id: string) => ({
      svg: `<svg data-testid="mermaid-svg" id="${id}"><g><text>A to B</text></g></svg>`,
    }));
    document.documentElement.classList.remove('dark');
    document.documentElement.removeAttribute('style');
  });

  afterEach(() => {
    vi.useRealTimers();
    setClipboard(undefined);
    document.documentElement.classList.remove('dark');
    document.documentElement.removeAttribute('style');
    document.body.innerHTML = '';
  });

  it('shows raw source while debouncing, then validates and renders SVG with strict Cognitrix config', async () => {
    const source = 'flowchart TD\nA --> B';
    const { container } = render(<MermaidBlock source={source} />);

    // During 200ms debounce, shows raw code block without invalid-syntax badge
    expect(container.querySelector('pre code.language-mermaid')?.textContent).toBe(source);
    expect(screen.queryByText('Diagram source (invalid syntax)')).toBeNull();
    expect(parseMock).not.toHaveBeenCalled();

    await flushRender(200);

    expect(initializeMock).toHaveBeenCalledWith(
      expect.objectContaining({
        startOnLoad: false,
        securityLevel: 'strict',
        maxTextSize: 50_000,
        maxEdges: 500,
        secure: expect.arrayContaining([
          'secure',
          'securityLevel',
          'startOnLoad',
          'maxTextSize',
          'maxEdges',
          'suppressErrorRendering',
          'themeCSS',
          'theme',
          'themeVariables',
          'fontFamily',
          'htmlLabels',
        ]),
        suppressErrorRendering: true,
        theme: 'base',
        themeVariables: expect.objectContaining({
          darkMode: false,
          background: '#ffffff',
          primaryColor: '#eeeee9',
          primaryTextColor: '#16181a',
          primaryBorderColor: '#4e6b00',
          activationBorderColor: '#4e6b00',
          lineColor: '#5a5f5c',
          secondaryColor: '#ffffff',
          tertiaryColor: '#eeeee9',
        }),
      }),
    );
    expect(parseMock).toHaveBeenCalledWith(source);
    expect(renderMock).toHaveBeenCalledWith(expect.stringMatching(/^cognitrix-mermaid-\d+$/), source);
    expect(screen.getByTestId('mermaid-svg')).toBeInTheDocument();
  });

  it('supports toggling between Diagram and Source views', async () => {
    const source = 'flowchart LR\nStart --> End';
    const { container } = render(<MermaidBlock source={source} />);

    await flushRender(200);

    const diagramBtn = screen.getByRole('button', { name: 'Diagram' });
    const sourceBtn = screen.getByRole('button', { name: 'Source' });
    expect(diagramBtn).toHaveAttribute('aria-pressed', 'true');
    expect(sourceBtn).toHaveAttribute('aria-pressed', 'false');
    expect(screen.getByTestId('mermaid-svg')).toBeInTheDocument();

    fireEvent.click(sourceBtn);
    expect(diagramBtn).toHaveAttribute('aria-pressed', 'false');
    expect(sourceBtn).toHaveAttribute('aria-pressed', 'true');
    expect(screen.queryByTestId('mermaid-svg')).toBeNull();
    expect(container.querySelector('pre code.language-mermaid')?.textContent).toBe(source);

    fireEvent.click(diagramBtn);
    expect(screen.getByTestId('mermaid-svg')).toBeInTheDocument();
  });

  it('copies raw Mermaid source and cleans up the copied timer on unmount', async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    setClipboard({ writeText });
    const source = 'sequenceDiagram\nAlice->>Bob: Hi';

    const { unmount } = render(<MermaidBlock source={source} />);
    await flushRender(200);

    const copyBtn = screen.getByRole('button', { name: 'copy' });
    await act(async () => {
      fireEvent.click(copyBtn);
      await Promise.resolve();
    });
    expect(writeText).toHaveBeenCalledWith(source);
    expect(screen.getByRole('button', { name: 'copied' })).toBeInTheDocument();
    expect(vi.getTimerCount()).toBe(1);

    await act(async () => {
      await vi.advanceTimersByTimeAsync(1200);
    });
    expect(screen.getByRole('button', { name: 'copy' })).toBeInTheDocument();

    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: 'copy' }));
      await Promise.resolve();
    });
    expect(vi.getTimerCount()).toBe(1);
    unmount();
    expect(vi.getTimerCount()).toBe(0);
  });

  it('does not show copied when clipboard is unavailable or rejects', async () => {
    const source = 'flowchart TD\nA --> B';
    setClipboard(undefined);
    render(<MermaidBlock source={source} />);
    await flushRender(200);

    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: 'copy' }));
      await Promise.resolve();
    });
    expect(screen.queryByRole('button', { name: 'copied' })).toBeNull();
    expect(screen.getByRole('button', { name: 'copy' })).toBeInTheDocument();

    const rejectWrite = vi.fn().mockRejectedValue(new Error('Clipboard denied'));
    setClipboard({ writeText: rejectWrite });
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: 'copy' }));
      await Promise.resolve();
    });
    expect(rejectWrite).toHaveBeenCalledWith(source);
    expect(screen.queryByRole('button', { name: 'copied' })).toBeNull();
    expect(screen.getByRole('button', { name: 'copy' })).toBeInTheDocument();
  });

  it('re-renders when <html class="dark"> toggles or custom CSS variables change', async () => {
    const source = 'flowchart TD\nA --> B';
    render(<MermaidBlock source={source} />);

    await flushRender(200);
    expect(renderMock).toHaveBeenCalledTimes(1);
    expect(initializeMock).toHaveBeenLastCalledWith(
      expect.objectContaining({
        themeVariables: expect.objectContaining({
          darkMode: false,
          background: '#ffffff',
        }),
      }),
    );

    await act(async () => {
      document.documentElement.classList.add('dark');
      for (let i = 0; i < 6; i++) await Promise.resolve();
    });
    await flushRender(0);

    expect(renderMock).toHaveBeenCalledTimes(2);
    expect(initializeMock).toHaveBeenLastCalledWith(
      expect.objectContaining({
        themeVariables: expect.objectContaining({
          darkMode: true,
          background: '#141619',
        }),
      }),
    );

    await act(async () => {
      document.documentElement.style.setProperty('--panel', '#123456');
      for (let i = 0; i < 6; i++) await Promise.resolve();
    });
    await flushRender(0);

    expect(renderMock).toHaveBeenCalledTimes(3);
    expect(initializeMock).toHaveBeenLastCalledWith(
      expect.objectContaining({
        themeVariables: expect.objectContaining({
          darkMode: true,
          background: '#123456',
        }),
      }),
    );
  });

  it('debounces rapid streaming updates and ignores stale async renders', async () => {
    const { rerender } = render(<MermaidBlock source={'flowchart TD\nA'} />);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(100);
    });
    rerender(<MermaidBlock source={'flowchart TD\nA -->'} />);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(100);
    });
    rerender(<MermaidBlock source={'flowchart TD\nA --> B'} />);

    expect(parseMock).not.toHaveBeenCalled();

    let resolveFirstRender!: (val: { svg: string }) => void;
    renderMock.mockImplementationOnce(
      () =>
        new Promise<{ svg: string }>((resolve) => {
          resolveFirstRender = resolve;
        }),
    );

    await flushRender(200);
    expect(parseMock).toHaveBeenCalledTimes(1);
    expect(parseMock).toHaveBeenCalledWith('flowchart TD\nA --> B');

    // A newer update arrives before the first render finishes; it queues behind the in-flight render.
    renderMock.mockResolvedValueOnce({
      svg: '<svg data-testid="mermaid-svg-new"><g /></svg>',
    });
    rerender(<MermaidBlock source={'flowchart TD\nA --> C'} />);
    await flushRender(200);

    // Once the stale first render resolves, it must be discarded and the queued newer render runs.
    await act(async () => {
      resolveFirstRender({ svg: '<svg data-testid="mermaid-svg-stale"><g /></svg>' });
      for (let i = 0; i < 12; i++) await Promise.resolve();
    });
    expect(screen.queryByTestId('mermaid-svg-stale')).toBeNull();
    expect(screen.getByTestId('mermaid-svg-new')).toBeInTheDocument();
  });

  it('falls back to raw source with a quiet status badge and cleans up orphan nodes on syntax error', async () => {
    const badSource = 'flowchart TD\nA ---> ???';
    parseMock.mockRejectedValueOnce(new Error('Syntax error in text'));

    const { container, rerender } = render(<MermaidBlock source={badSource} />);
    await flushRender(200);

    expect(renderMock).not.toHaveBeenCalled();
    expect(container.querySelector('pre code.language-mermaid')?.textContent).toBe(badSource);
    expect(screen.getByRole('status')).toHaveTextContent('Diagram source (invalid syntax)');
    expect(screen.queryByRole('button', { name: 'Diagram' })).toBeNull();
    expect(screen.queryByRole('button', { name: 'Source' })).toBeNull();

    // Also test orphan #d${renderId} cleanup when render() fails after injecting a temp node
    const stillBad = 'flowchart TD\nB ---> ???';
    renderMock.mockImplementationOnce(async (id: string) => {
      const orphan = document.createElement('div');
      orphan.id = `d${id}`;
      document.body.appendChild(orphan);
      throw new Error('Render failed');
    });

    rerender(<MermaidBlock source={stillBad} />);
    await flushRender(200);

    expect(document.querySelector('[id^="dcognitrix-mermaid-"]')).toBeNull();
    expect(screen.getByRole('status')).toHaveTextContent('Diagram source (invalid syntax)');
  });

  it('serializes concurrent multi-block renders and theme switches on the global singleton', async () => {
    let resolveFirst!: (val: { svg: string }) => void;
    renderMock
      .mockImplementationOnce(
        () =>
          new Promise<{ svg: string }>((resolve) => {
            resolveFirst = resolve;
          }),
      )
      .mockResolvedValueOnce({
        svg: '<svg data-testid="mermaid-svg-second"><g /></svg>',
      });

    render(
      <>
        <MermaidBlock source={'flowchart TD\nA --> B'} />
        <MermaidBlock source={'flowchart LR\nC --> D'} />
      </>,
    );

    await flushRender(200);
    // Second block must wait behind first block's in-flight render.
    expect(initializeMock).toHaveBeenCalledTimes(1);
    expect(parseMock).toHaveBeenCalledTimes(1);
    expect(renderMock).toHaveBeenCalledTimes(1);

    await act(async () => {
      resolveFirst({ svg: '<svg data-testid="mermaid-svg-first"><g /></svg>' });
      for (let i = 0; i < 8; i++) await Promise.resolve();
    });

    expect(initializeMock).toHaveBeenCalledTimes(2);
    expect(parseMock).toHaveBeenCalledTimes(2);
    expect(renderMock).toHaveBeenCalledTimes(2);
    expect(screen.getByTestId('mermaid-svg-first')).toBeInTheDocument();
    expect(screen.getByTestId('mermaid-svg-second')).toBeInTheDocument();

    cleanup();

    // Theme switch during an in-flight render also waits sequentially and cleans up superseded work.
    initializeMock.mockClear();
    renderMock.mockReset();
    let resolveInFlight!: (val: { svg: string }) => void;
    let inFlightId = '';
    renderMock
      .mockImplementationOnce((id: string) => {
        inFlightId = id;
        const orphan = document.createElement('div');
        orphan.id = `d${id}`;
        document.body.appendChild(orphan);
        return new Promise<{ svg: string }>((resolve) => {
          resolveInFlight = resolve;
        });
      })
      .mockResolvedValueOnce({
        svg: '<svg data-testid="mermaid-svg-themed"><g /></svg>',
      });

    const { rerender } = render(<MermaidBlock source={'flowchart TD\nX --> Y'} />);
    await flushRender(200);
    expect(renderMock).toHaveBeenCalledTimes(1);

    await act(async () => {
      document.documentElement.classList.add('dark');
      for (let i = 0; i < 6; i++) await Promise.resolve();
    });
    await flushRender(0);
    expect(renderMock).toHaveBeenCalledTimes(1);

    await act(async () => {
      resolveInFlight({ svg: '<svg data-testid="mermaid-svg-stale-theme"><g /></svg>' });
      for (let i = 0; i < 10; i++) await Promise.resolve();
    });

    expect(document.getElementById(`d${inFlightId}`)).toBeNull();
    expect(renderMock).toHaveBeenCalledTimes(2);
    expect(initializeMock).toHaveBeenLastCalledWith(
      expect.objectContaining({
        themeVariables: expect.objectContaining({ darkMode: true }),
      }),
    );
    expect(screen.queryByTestId('mermaid-svg-stale-theme')).toBeNull();
    expect(screen.getByTestId('mermaid-svg-themed')).toBeInTheDocument();
    rerender(<MermaidBlock source={'flowchart TD\nX --> Y'} />);
  });

  it('sanitizes SVG links after bindFunctions and ignores unrelated <html> class mutations', async () => {
    const bindFunctions = vi.fn();
    renderMock.mockResolvedValueOnce({
      svg: [
        '<svg data-testid="mermaid-svg" xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink">',
        '<a data-testid="link-https" href="https://example.com"><text>Ext</text></a>',
        '<a data-testid="link-mailto" xlink:href="mailto:hi@example.com"><text>Mail</text></a>',
        '<a data-testid="link-hash" href="#node1"><text>Hash</text></a>',
        '<a data-testid="link-js" href="javascript:alert(1)"><text>JS</text></a>',
        '<a data-testid="link-data" xlink:href="data:text/html,hi"><text>Data</text></a>',
        '<a data-testid="link-rel" href="/tasks/1"><text>Rel</text></a>',
        '</svg>',
      ].join(''),
      bindFunctions,
    });

    render(<MermaidBlock source={'flowchart TD\nA --> B'} />);
    await flushRender(200);

    expect(bindFunctions).toHaveBeenCalledTimes(1);
    const httpsLink = screen.getByTestId('link-https');
    expect(httpsLink).toHaveAttribute('href', 'https://example.com');
    expect(httpsLink).toHaveAttribute('target', '_blank');
    expect(httpsLink).toHaveAttribute('rel', 'noreferrer nofollow');

    const mailLink = screen.getByTestId('link-mailto');
    expect(mailLink.getAttributeNS('http://www.w3.org/1999/xlink', 'href')).toBe('mailto:hi@example.com');
    expect(mailLink).toHaveAttribute('target', '_blank');
    expect(mailLink).toHaveAttribute('rel', 'noreferrer nofollow');

    expect(screen.getByTestId('link-hash')).toHaveAttribute('href', '#node1');
    expect(screen.getByTestId('link-js').hasAttribute('href')).toBe(false);
    expect(screen.getByTestId('link-data').getAttributeNS('http://www.w3.org/1999/xlink', 'href')).toBeNull();
    expect(screen.getByTestId('link-data').hasAttribute('xlink:href')).toBe(false);
    expect(screen.getByTestId('link-rel').hasAttribute('href')).toBe(false);

    // Toggling Source -> Diagram re-invokes bindFunctions
    fireEvent.click(screen.getByRole('button', { name: 'Source' }));
    fireEvent.click(screen.getByRole('button', { name: 'Diagram' }));
    expect(bindFunctions).toHaveBeenCalledTimes(2);

    // Unrelated <html> class mutations must NOT re-render the diagram
    await act(async () => {
      document.documentElement.classList.add('app-scroll-locked', 'reduce-motion');
      for (let i = 0; i < 6; i++) await Promise.resolve();
    });
    await flushRender(0);
    expect(renderMock).toHaveBeenCalledTimes(1);
    document.documentElement.classList.remove('app-scroll-locked', 'reduce-motion');
  });

  it('handles empty/whitespace source without invoking mermaid and cleans up on unmount mid-render', async () => {
    const { container } = render(<MermaidBlock source={'   \n\t  '} />);
    await flushRender(400);
    expect(parseMock).not.toHaveBeenCalled();
    expect(renderMock).not.toHaveBeenCalled();
    expect(container.querySelector('pre code.language-mermaid')?.textContent).toBe('   \n\t  ');
    expect(screen.queryByRole('status')).toBeNull();

    let resolveRender!: (val: { svg: string }) => void;
    let pendingId = '';
    renderMock.mockImplementationOnce((id: string) => {
      pendingId = id;
      const orphan = document.createElement('div');
      orphan.id = `d${id}`;
      document.body.appendChild(orphan);
      return new Promise<{ svg: string }>((resolve) => {
        resolveRender = resolve;
      });
    });

    const mounted = render(<MermaidBlock source={'flowchart TD\nA --> B'} />);
    await flushRender(200);
    expect(renderMock).toHaveBeenCalledTimes(1);
    mounted.unmount();

    await act(async () => {
      resolveRender({ svg: '<svg><g /></svg>' });
      for (let i = 0; i < 8; i++) await Promise.resolve();
    });
    expect(document.getElementById(`d${pendingId}`)).toBeNull();
  });
});
