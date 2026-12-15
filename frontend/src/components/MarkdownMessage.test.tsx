import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { act, fireEvent, render, screen } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, describe, expect, it, vi } from 'vitest';
import MarkdownMessage from '@/components/MarkdownMessage';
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

  it('keeps the usual filter for images', () => {
    const { container } = renderMd('![a](file:///example/picture.png) ![b](https://example.com/b.png)');
    const [local, web] = Array.from(container.querySelectorAll('img'));
    expect(local.getAttribute('src') ?? '').toBe('');
    expect(web.getAttribute('src')).toBe('https://example.com/b.png');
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
