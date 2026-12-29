import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const { mermaidState, mermaidInitializeMock, mermaidParseMock, mermaidRenderMock } = vi.hoisted(() => ({
  mermaidState: { loaded: false },
  mermaidInitializeMock: vi.fn(),
  mermaidParseMock: vi.fn().mockResolvedValue({ diagramType: 'flowchart-v2' }),
  mermaidRenderMock: vi.fn().mockImplementation(async (id: string) => ({
    svg: `<svg data-testid="rendered-mermaid" id="${id}"><text>Flow</text></svg>`,
  })),
}));

vi.mock('mermaid', () => {
  mermaidState.loaded = true;
  return {
    default: {
      initialize: mermaidInitializeMock,
      parse: mermaidParseMock,
      render: mermaidRenderMock,
    },
  };
});

async function withFreshMarkdownModules<T>(
  setup: () => void,
  run: (mods: {
    render: typeof import('@testing-library/react').render;
    screen: typeof import('@testing-library/react').screen;
    act: typeof import('@testing-library/react').act;
    MemoryRouter: typeof import('react-router-dom').MemoryRouter;
    MarkdownMessage: typeof import('@/components/MarkdownMessage').default;
  }) => Promise<T>,
): Promise<T> {
  const prevLoaded = mermaidState.loaded;
  vi.resetModules();
  mermaidState.loaded = false;
  setup();
  const rtl = await import('@testing-library/react');
  const router = await import('react-router-dom');
  const md = await import('@/components/MarkdownMessage');
  try {
    return await run({
      render: rtl.render,
      screen: rtl.screen,
      act: rtl.act,
      MemoryRouter: router.MemoryRouter,
      MarkdownMessage: md.default,
    });
  } finally {
    rtl.cleanup();
    vi.doUnmock('@/components/MermaidBlock');
    vi.resetModules();
    mermaidState.loaded = prevLoaded;
  }
}

import MarkdownMessage from '@/components/MarkdownMessage';
import { api } from '@/lib/api';
import { localFilePath } from '@/lib/localFilePath';

const css = readFileSync(resolve(process.cwd(), 'src/app.css'), 'utf8');

describe('MarkdownMessage code copy action', () => {
  function renderCodeBlock() {
    const codePreRule = /\.md-code pre\s*\{[\s\S]*?\}/.exec(css)?.[0] ?? '';
    const copyRule = /\.md-copy\s*\{[\s\S]*?\}/.exec(css)?.[0] ?? '';
    return render(
      <>
        <style>{`${codePreRule}\n${copyRule}`}</style>
        <MemoryRouter future={{ v7_relativeSplatPath: true, v7_startTransition: true }}>
          <MarkdownMessage content={'```ts\nconst answer = 42;\n```'} />
        </MemoryRouter>
      </>,
    );
  }

  it('renders a named copy button for fenced code', () => {
    renderCodeBlock();

    expect(screen.getByRole('button', { name: 'copy' })).toHaveClass('md-copy');
  });

  it('keeps the copy action visible and 44px on touch while scoping hover reveal to fine pointers', () => {
    const baseRule = /\.md-copy\s*\{([\s\S]*?)\}/.exec(css)?.[1] ?? '';
    const finePointerStart = css.indexOf(
      '@media (min-width: 768px) and (hover: hover) and (pointer: fine)',
    );
    const finePointerRule = finePointerStart >= 0 ? css.slice(finePointerStart) : '';

    expect(baseRule).toContain('min-width: 44px');
    expect(baseRule).toContain('min-height: 44px');
    expect(baseRule).toContain('opacity: 1');
    expect(finePointerStart).toBeGreaterThan(-1);
    expect(finePointerRule).toMatch(/\.md-copy\s*\{[\s\S]*?opacity:\s*0/);
    expect(finePointerRule).toContain('.md-code:hover .md-copy');
  });

  it('reserves touch-mode code space above text and restores compact fine-pointer padding', () => {
    const { container } = renderCodeBlock();
    const pre = container.querySelector('pre');
    const finePointerStart = css.indexOf(
      '@media (min-width: 768px) and (hover: hover) and (pointer: fine)',
    );
    const finePointerRule = finePointerStart >= 0 ? css.slice(finePointerStart) : '';

    expect(pre).not.toBeNull();
    expect(getComputedStyle(pre!).paddingTop).toBe('3.25rem');
    expect(finePointerRule).toContain('.md-code pre { padding-top: .8em; }');
  });
});

describe('MarkdownMessage mermaid diagrams', () => {
  beforeEach(() => {
    mermaidInitializeMock.mockClear();
    mermaidParseMock.mockClear().mockResolvedValue({ diagramType: 'flowchart-v2' });
    mermaidRenderMock.mockClear().mockImplementation(async (id: string) => ({
      svg: `<svg data-testid="rendered-mermaid" id="${id}"><text>Flow</text></svg>`,
    }));
  });

  afterEach(() => {
    Object.defineProperty(navigator, 'clipboard', { value: undefined, configurable: true });
    document.body.innerHTML = '';
  });

  it('does not load MermaidBlock or mermaid for ordinary fenced code blocks', async () => {
    await withFreshMarkdownModules(
      () => {},
      async ({ render: freshRender, screen: freshScreen, act: freshAct, MemoryRouter: FreshRouter, MarkdownMessage: FreshMd }) => {
        freshRender(
          <FreshRouter future={{ v7_relativeSplatPath: true, v7_startTransition: true }}>
            <FreshMd content={'```ts\nconst answer = 42;\n```'} />
          </FreshRouter>,
        );

        expect(freshScreen.getByRole('button', { name: 'copy' })).toHaveClass('md-copy');
        await freshAct(async () => {
          await Promise.resolve();
        });
        expect(mermaidState.loaded).toBe(false);
        expect(mermaidInitializeMock).not.toHaveBeenCalled();
      },
    );
  });

  it('does not treat hyphenated fences like mermaid-notes as mermaid diagrams', async () => {
    await withFreshMarkdownModules(
      () => {},
      async ({ render: freshRender, screen: freshScreen, act: freshAct, MemoryRouter: FreshRouter, MarkdownMessage: FreshMd }) => {
        const { container } = freshRender(
          <FreshRouter future={{ v7_relativeSplatPath: true, v7_startTransition: true }}>
            <FreshMd content={'```mermaid-notes\nflowchart TD\nA --> B\n```'} />
          </FreshRouter>,
        );

        expect(freshScreen.getByRole('button', { name: 'copy' })).toHaveClass('md-copy');
        expect(container.querySelector('.md-code')).not.toBeNull();
        expect(container.querySelector('.md-mermaid')).toBeNull();
        await freshAct(async () => {
          await Promise.resolve();
        });
        expect(mermaidState.loaded).toBe(false);
        expect(mermaidParseMock).not.toHaveBeenCalled();
      },
    );
  });

  it('renders mermaid blocks lazily without hljs token spans, supports toggle/copy, and falls back on error', async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, 'clipboard', { value: { writeText }, configurable: true });

    const source = 'flowchart TD\nA --> B';
    const { container, rerender } = render(
      <MemoryRouter future={{ v7_relativeSplatPath: true, v7_startTransition: true }}>
        <MarkdownMessage content={`\`\`\`mermaid\n${source}\n\`\`\``} />
      </MemoryRouter>,
    );

    // Wait for lazy MermaidBlock chunk + 200ms debounce + async parse/render
    const svg = await screen.findByTestId('rendered-mermaid', {}, { timeout: 3000 });
    expect(mermaidState.loaded).toBe(true);
    expect(svg).toBeInTheDocument();
    expect(container.querySelector('.md-mermaid-viewport')).not.toBeNull();

    // Switch to Source view and confirm rehype-highlight left mermaid as plain text (no .hljs-* spans)
    fireEvent.click(screen.getByRole('button', { name: 'Source' }));
    const codeEl = container.querySelector('.md-mermaid pre code.language-mermaid');
    expect(codeEl?.textContent).toBe(source);
    expect(codeEl?.querySelectorAll('span')).toHaveLength(0);

    // Copy raw source
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: 'copy' }));
      await Promise.resolve();
    });
    expect(writeText).toHaveBeenCalledWith(source);
    expect(screen.getByRole('button', { name: 'copied' })).toBeInTheDocument();

    // Switch back to Diagram view
    fireEvent.click(screen.getByRole('button', { name: 'Diagram' }));
    expect(screen.getByTestId('rendered-mermaid')).toBeInTheDocument();

    // Syntax error fallback without orphan nodes
    mermaidParseMock.mockRejectedValueOnce(new Error('Invalid syntax'));
    const badSource = 'flowchart TD\nBAD ???';
    rerender(
      <MemoryRouter future={{ v7_relativeSplatPath: true, v7_startTransition: true }}>
        <MarkdownMessage content={`\`\`\`mermaid\n${badSource}\n\`\`\``} />
      </MemoryRouter>,
    );

    expect(await screen.findByText('Diagram source (invalid syntax)', {}, { timeout: 3000 })).toBeInTheDocument();
    expect(container.querySelector('pre code.language-mermaid')?.textContent).toBe(badSource);
    expect(document.querySelector('[id^="dcognitrix-mermaid-"]')).toBeNull();
  });

  it('renders uppercase Mermaid fences and multiple mermaid blocks in one message', async () => {
    const { container } = render(
      <MemoryRouter future={{ v7_relativeSplatPath: true, v7_startTransition: true }}>
        <MarkdownMessage
          content={[
            '```Mermaid',
            'flowchart TD',
            'A --> B',
            '```',
            '',
            '```mermaid',
            'sequenceDiagram',
            'Alice->>Bob: Hello',
            '```',
          ].join('\n')}
        />
      </MemoryRouter>,
    );

    await waitFor(() => {
      expect(screen.getAllByTestId('rendered-mermaid')).toHaveLength(2);
    }, { timeout: 3000 });
    expect(container.querySelectorAll('.md-mermaid')).toHaveLength(2);
    expect(mermaidRenderMock).toHaveBeenCalledTimes(2);
  });

  it('handles streaming unclosed mermaid fences gracefully and renders once complete', async () => {
    const { container, rerender } = render(
      <MemoryRouter future={{ v7_relativeSplatPath: true, v7_startTransition: true }}>
        <MarkdownMessage content={'```mermaid\nflowchart TD\nA --> '} />
      </MemoryRouter>,
    );

    await waitFor(() => {
      expect(container.querySelector('.md-mermaid pre code.language-mermaid')).not.toBeNull();
    }, { timeout: 3000 });

    rerender(
      <MemoryRouter future={{ v7_relativeSplatPath: true, v7_startTransition: true }}>
        <MarkdownMessage content={'```mermaid\nflowchart TD\nA --> B\n```'} />
      </MemoryRouter>,
    );

    expect(await screen.findByTestId('rendered-mermaid', {}, { timeout: 3000 })).toBeInTheDocument();
  });

  it('falls back to CodeBlock when MermaidBlock chunk fails to load', async () => {
    const errorSpy = vi.spyOn(console, 'error').mockImplementation(() => {});
    try {
      await withFreshMarkdownModules(
        () => {
          vi.doMock('@/components/MermaidBlock', () => Promise.reject(new Error('Chunk load failed')));
        },
        async ({ render: freshRender, screen: freshScreen, MemoryRouter: FreshRouter, MarkdownMessage: FreshMd }) => {
          const { container } = freshRender(
            <FreshRouter future={{ v7_relativeSplatPath: true, v7_startTransition: true }}>
              <FreshMd content={'```mermaid\nflowchart TD\nA --> B\n```'} />
            </FreshRouter>,
          );

          expect(await freshScreen.findByRole('button', { name: 'copy' }, { timeout: 3000 })).toHaveClass('md-copy');
          expect(container.querySelector('.md-code pre code')?.textContent).toContain('A --> B');
        },
      );
    } finally {
      errorSpy.mockRestore();
    }
  });

  it('resets MermaidErrorBoundary fallback when mermaid source changes', async () => {
    const errorSpy = vi.spyOn(console, 'error').mockImplementation(() => {});
    try {
      await withFreshMarkdownModules(
        () => {
          vi.doMock('@/components/MermaidBlock', () => ({
            default: ({ source }: { source: string }) => {
              if (source.includes('BOOM')) throw new Error('Render crash');
              return <div data-testid="recovered-mermaid">{source}</div>;
            },
          }));
        },
        async ({ render: freshRender, screen: freshScreen, MemoryRouter: FreshRouter, MarkdownMessage: FreshMd }) => {
          const { container, rerender } = freshRender(
            <FreshRouter future={{ v7_relativeSplatPath: true, v7_startTransition: true }}>
              <FreshMd content={'```mermaid\nflowchart TD\nBOOM\n```'} />
            </FreshRouter>,
          );

          expect(await freshScreen.findByRole('button', { name: 'copy' }, { timeout: 3000 })).toHaveClass('md-copy');
          expect(container.querySelector('.md-code pre code')?.textContent).toContain('BOOM');

          rerender(
            <FreshRouter future={{ v7_relativeSplatPath: true, v7_startTransition: true }}>
              <FreshMd content={'```mermaid\nflowchart TD\nA --> C\n```'} />
            </FreshRouter>,
          );
          expect(await freshScreen.findByTestId('recovered-mermaid', {}, { timeout: 3000 })).toHaveTextContent('A --> C');
        },
      );
    } finally {
      errorSpy.mockRestore();
    }
  });

  it('defines responsive touch and fine-pointer styles for .md-mermaid in app.css', () => {
    const btnRule = /\.md-mermaid-btn\s*\{([\s\S]*?)\}/.exec(css)?.[1] ?? '';
    const viewportRule = /\.md-mermaid-viewport\s*\{([\s\S]*?)\}/.exec(css)?.[1] ?? '';
    const finePointerStart = css.indexOf(
      '@media (min-width: 768px) and (hover: hover) and (pointer: fine)',
    );
    const finePointerSection = finePointerStart >= 0 ? css.slice(finePointerStart) : '';

    expect(btnRule).toContain('min-width: 44px');
    expect(btnRule).toContain('min-height: 44px');
    expect(viewportRule).toContain('overflow-x: auto');
    expect(finePointerSection).toContain('.md-mermaid-toolbar { opacity: 0; }');
    expect(finePointerSection).toContain('.md-mermaid:hover .md-mermaid-toolbar');
  });
});

describe('localFilePath', () => {
  it.each([
    ['file:///C:/Users/me/.gemini/config/mcp_config.json', 'C:/Users/me/.gemini/config/mcp_config.json'],
    ['file:///home/me/a%20b.md', '/home/me/a b.md'],
    ['file://localhost/home/me/x.md', '/home/me/x.md'],
    ['file:/home/me/x.md', '/home/me/x.md'],
    ['file://fileserver/share/notes.txt', '\\\\fileserver\\share\\notes.txt'],
    ['file://localhost-backup/share/x.txt', '\\\\localhost-backup\\share\\x.txt'],
    ['file:///home/me/x.py#L12', '/home/me/x.py'],
    ['file:///home/me/x.py?line=12', '/home/me/x.py'],
    ['file:///home/me/a%23b.md', '/home/me/a#b.md'],
    ['file:///home/me/100%25.md', '/home/me/100%.md'],
    ['C:\\Users\\me\\x.json', 'C:\\Users\\me\\x.json'],
    ['C:%5CUsers%5CMe%5Cnotes.txt', 'C:\\Users\\Me\\notes.txt'],
    ['C:/Users/Me/caf%C3%A9%20x.txt', 'C:/Users/Me/café x.txt'],
  ])('reads %s', (href, path) => {
    expect(localFilePath(href)).toBe(path);
  });
  it('leaves web and app links alone', () => {
    expect(localFilePath('https://example.com')).toBeNull();
    expect(localFilePath('/tasks/1')).toBeNull();
    expect(localFilePath(undefined)).toBeNull();
  });
});

describe('MarkdownMessage file links', () => {
  const renderMd = (content: string) => render(
    <MemoryRouter future={{ v7_relativeSplatPath: true, v7_startTransition: true }}><MarkdownMessage content={content} /></MemoryRouter>,
  );
  const setClipboard = (clipboard: unknown) =>
    Object.defineProperty(navigator, 'clipboard', { value: clipboard, configurable: true });
  afterEach(() => setClipboard(undefined));

  it.each([
    ['[notes](C:\\Users\\Me\\notes.txt)', 'C:\\Users\\Me\\notes.txt'],
    ['[cafe](C:/Users/Me/café.txt)', 'C:/Users/Me/café.txt'],
    ['[space](<C:/Users/Me/my file.txt>)', 'C:/Users/Me/my file.txt'],
    ['[cfg](file:///C:/x/mcp_config.json#L3)', 'C:/x/mcp_config.json'],
  ])('copies the path rendered from %s', async (content, path) => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    setClipboard({ writeText });
    renderMd(content);
    expect(screen.queryByRole('link')).toBeNull();
    const button = screen.getByRole('button');
    expect(button.getAttribute('title')).toBe(path);
    fireEvent.click(button);
    expect(writeText).toHaveBeenCalledWith(path);
    expect(await screen.findByText('copied')).toBeTruthy();
  });

  it('waits for the clipboard before saying copied', async () => {
    let done: () => void = () => {};
    setClipboard({ writeText: () => new Promise<void>((resolve) => { done = resolve; }) });
    renderMd('[x](file:///tmp/x.txt)');
    fireEvent.click(screen.getByRole('button', { name: 'x' }));
    expect(screen.queryByText('copied')).toBeNull();
    await act(async () => { done(); });
    expect(screen.getByText('copied')).toBeTruthy();
  });

  it.each([
    ['unavailable', undefined],
    ['refused', { writeText: () => Promise.reject(new Error('denied')) }],
  ])('shows the full path when the clipboard is %s', async (_why, clipboard) => {
    setClipboard(clipboard);
    renderMd('[x](file:///tmp/dir/x.txt)');
    fireEvent.click(screen.getByRole('button', { name: 'x' }));
    expect(await screen.findByText('/tmp/dir/x.txt')).toBeTruthy();
    expect(screen.queryByText('copied')).toBeNull();
  });

  it('keeps the usual filter for images and loads external images via POST proxy blob URL', async () => {
    const pngBlob = new Blob([new Uint8Array([0x89, 0x50, 0x4e, 0x47])], { type: 'image/png' });
    let resolvePost!: (value: unknown) => void;
    const postSpy = vi.spyOn(api, 'post').mockImplementationOnce(
      () => new Promise((resolve) => { resolvePost = resolve; }) as never,
    );
    const origCreate = URL.createObjectURL;
    const origRevoke = URL.revokeObjectURL;
    const createMock = vi.fn().mockReturnValueOnce('blob:https://app.local/md-img-1');
    const revokeMock = vi.fn();
    Object.defineProperty(URL, 'createObjectURL', { value: createMock, configurable: true, writable: true });
    Object.defineProperty(URL, 'revokeObjectURL', { value: revokeMock, configurable: true, writable: true });

    try {
      const { container, unmount } = renderMd('![a](file:///example/picture.png) ![b](https://example.com/b.png)');
      // file:/// is blocked to plain alt text only; external https:// is click-to-load with zero proxy call
      expect(container.querySelectorAll('img')).toHaveLength(0);
      expect(postSpy).not.toHaveBeenCalled();
      expect(screen.getByText('a')).toBeTruthy();
      expect(screen.getByText('b')).toBeTruthy();
      expect(screen.getByText('example.com')).toBeTruthy();

      const loadButton = screen.getByRole('button', { name: 'Load inline' });
      fireEvent.click(loadButton);
      expect(loadButton).toBeDisabled();
      expect(postSpy).toHaveBeenCalledWith(
        '/media/external-image',
        { url: 'https://example.com/b.png' },
        expect.objectContaining({ responseType: 'blob', signal: expect.any(AbortSignal) }),
      );

      await act(async () => {
        resolvePost({ data: pngBlob, headers: { 'content-type': 'image/png' } });
      });

      const imgs = await waitFor(() => {
        const list = Array.from(container.querySelectorAll('img'));
        expect(list).toHaveLength(1);
        return list;
      });
      expect(imgs[0].getAttribute('src')).toBe('blob:https://app.local/md-img-1');
      expect(imgs[0].getAttribute('src')).not.toBe('https://example.com/b.png');
      expect(createMock).toHaveBeenCalledTimes(1);

      unmount();
      expect(revokeMock).toHaveBeenCalledWith('blob:https://app.local/md-img-1');
    } finally {
      postSpy.mockRestore();
      Object.defineProperty(URL, 'createObjectURL', { value: origCreate, configurable: true, writable: true });
      Object.defineProperty(URL, 'revokeObjectURL', { value: origRevoke, configurable: true, writable: true });
    }
  });

  it('shows fallback error and Open image link when external image proxy fails', async () => {
    const postSpy = vi.spyOn(api, 'post').mockRejectedValueOnce(new Error('415 Unsupported'));
    try {
      const { container } = renderMd('![chart](https://example.com/bad.svg)');
      expect(container.querySelectorAll('img')).toHaveLength(0);
      expect(postSpy).not.toHaveBeenCalled();

      fireEvent.click(screen.getByRole('button', { name: 'Load inline' }));

      expect(await screen.findByText(/Could not load inline/i)).toBeInTheDocument();
      expect(container.querySelectorAll('img')).toHaveLength(0);
      expect(screen.getByRole('link', { name: 'Open image' })).toHaveAttribute(
        'href',
        'https://example.com/bad.svg',
      );
    } finally {
      postSpy.mockRestore();
    }
  });

  it('aborts in-flight fetch and clears stale blob URL without flashing when external image URL changes', async () => {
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
      .mockReturnValueOnce('blob:https://app.local/md-url-a')
      .mockReturnValueOnce('blob:https://app.local/md-url-b');
    const revokeMock = vi.fn();
    Object.defineProperty(URL, 'createObjectURL', { value: createMock, configurable: true, writable: true });
    Object.defineProperty(URL, 'revokeObjectURL', { value: revokeMock, configurable: true, writable: true });

    try {
      const { container, rerender, unmount } = render(
        <MemoryRouter future={{ v7_relativeSplatPath: true, v7_startTransition: true }}>
          <MarkdownMessage content="![first](https://a.example.com/1.png)" />
        </MemoryRouter>,
      );

      fireEvent.click(screen.getByRole('button', { name: 'Load inline' }));
      await waitFor(() => {
        expect(container.querySelector('img')?.getAttribute('src')).toBe('blob:https://app.local/md-url-a');
      });

      // Switch URL: stale blob URL must never remain rendered and must be revoked
      rerender(
        <MemoryRouter future={{ v7_relativeSplatPath: true, v7_startTransition: true }}>
          <MarkdownMessage content="![second](https://b.example.com/2.png)" />
        </MemoryRouter>,
      );
      expect(container.querySelectorAll('img')).toHaveLength(0);
      expect(revokeMock).toHaveBeenCalledWith('blob:https://app.local/md-url-a');
      expect(screen.getByText('b.example.com')).toBeInTheDocument();

      // Start loading B, then unmount before it resolves: signal must abort and no blob URL leaked
      fireEvent.click(screen.getByRole('button', { name: 'Load inline' }));
      expect(secondSignal?.aborted).toBe(false);
      unmount();
      expect(secondSignal?.aborted).toBe(true);

      await act(async () => {
        resolveSecond({ data: pngBlob, headers: { 'content-type': 'image/png' } });
      });
      expect(createMock).toHaveBeenCalledTimes(1);
    } finally {
      postSpy.mockRestore();
      Object.defineProperty(URL, 'createObjectURL', { value: origCreate, configurable: true, writable: true });
      Object.defineProperty(URL, 'revokeObjectURL', { value: origRevoke, configurable: true, writable: true });
    }
  });

  it('still drops javascript links', () => {
    renderMd('[x](javascript:alert(1))');
    expect(screen.getByText('x').closest('a')?.getAttribute('href') ?? '').toBe('');
  });

  it('opens changed files on click and exposes a secondary copy button', async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    setClipboard({ writeText });
    const onOpenFile = vi.fn();
    render(
      <MemoryRouter future={{ v7_relativeSplatPath: true, v7_startTransition: true }}>
        <MarkdownMessage
          content="[Home.tsx](file:///repo/src/pages/Home.tsx#L10)"
          canOpenFile={(p) => p.endsWith('Home.tsx')}
          onOpenFile={onOpenFile}
        />
      </MemoryRouter>,
    );

    const openBtn = screen.getByRole('button', { name: 'Home.tsx' });
    expect(openBtn).toHaveAttribute('title', 'Open diff: /repo/src/pages/Home.tsx');
    fireEvent.click(openBtn);
    expect(onOpenFile).toHaveBeenCalledWith('/repo/src/pages/Home.tsx');
    expect(writeText).not.toHaveBeenCalled();

    const copyBtn = screen.getByRole('button', { name: 'Copy path /repo/src/pages/Home.tsx' });
    fireEvent.click(copyBtn);
    expect(writeText).toHaveBeenCalledWith('/repo/src/pages/Home.tsx');
    expect(await screen.findByText('copied')).toBeTruthy();
  });

  it('falls back to copy-on-click when canOpenFile returns false', async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    setClipboard({ writeText });
    const onOpenFile = vi.fn();
    render(
      <MemoryRouter future={{ v7_relativeSplatPath: true, v7_startTransition: true }}>
        <MarkdownMessage
          content="[README.md](file:///repo/README.md)"
          canOpenFile={() => false}
          onOpenFile={onOpenFile}
        />
      </MemoryRouter>,
    );

    const btn = screen.getByRole('button', { name: 'README.md' });
    expect(btn).toHaveAttribute('title', '/repo/README.md');
    expect(screen.queryByRole('button', { name: /copy path/i })).toBeNull();
    fireEvent.click(btn);
    expect(onOpenFile).not.toHaveBeenCalled();
    expect(writeText).toHaveBeenCalledWith('/repo/README.md');
    expect(await screen.findByText('copied')).toBeTruthy();
  });
  it('opens relative and POSIX path links that match a changed file', () => {
    const onOpenFile = vi.fn();
    render(
      <MemoryRouter future={{ v7_relativeSplatPath: true, v7_startTransition: true }}>
        <MarkdownMessage
          content={'[app](src/app.ts#L3) and [abs](/repo/src/app.ts) and [task](/tasks/1)'}
          canOpenFile={(p) => p.includes('app.ts')}
          onOpenFile={onOpenFile}
        />
      </MemoryRouter>,
    );
    fireEvent.click(screen.getByRole('button', { name: 'app' }));
    expect(onOpenFile).toHaveBeenCalledWith('src/app.ts#L3');
    fireEvent.click(screen.getByRole('button', { name: 'abs' }));
    expect(onOpenFile).toHaveBeenCalledWith('/repo/src/app.ts');
    expect(screen.getByRole('link', { name: 'task' })).toHaveAttribute('href', '/tasks/1');
  });

  it('clears the copied-feedback timer on unmount', async () => {
    vi.useFakeTimers();
    try {
      setClipboard({ writeText: vi.fn().mockResolvedValue(undefined) });
      const { unmount } = render(
        <MemoryRouter future={{ v7_relativeSplatPath: true, v7_startTransition: true }}>
          <MarkdownMessage content="[README.md](file:///repo/README.md)" />
        </MemoryRouter>,
      );
      await act(async () => { fireEvent.click(screen.getByRole('button', { name: 'README.md' })); });
      expect(vi.getTimerCount()).toBe(1);
      unmount();
      expect(vi.getTimerCount()).toBe(0);
    } finally {
      vi.useRealTimers();
    }
  });
});
