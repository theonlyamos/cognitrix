import { act, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ArtifactFrame } from './ArtifactFrame';
import { ThemeProvider, useTheme } from '@/context/ThemeContext';

vi.mock('@/lib/artifactPages', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/artifactPages')>()),
  frameSrc: (u: string) => u,
}));

function Harness() {
  const { theme, setTheme } = useTheme();
  return (
    <>
      <button type="button" onClick={() => setTheme(theme === 'dark' ? 'light' : 'dark')}>
        toggle-theme
      </button>
      <ArtifactFrame url="/api/v1/artifact-frame/tok" title="Artifact preview" />
    </>
  );
}

beforeEach(() => {
  localStorage.clear();
  document.documentElement.classList.remove('dark');
});

afterEach(() => {
  vi.restoreAllMocks();
  document.documentElement.classList.remove('dark');
});

describe('ArtifactFrame theme sync', () => {
  it('posts theme on ready and whenever theme changes', () => {
    localStorage.setItem('darkMode', 'false');
    render(
      <ThemeProvider>
        <Harness />
      </ThemeProvider>,
    );

    const iframe = screen.getByTitle('Artifact preview') as HTMLIFrameElement;
    expect(iframe.style.colorScheme).toBe('light');
    const win = iframe.contentWindow!;
    const posted: Record<string, unknown>[] = [];
    vi.spyOn(win, 'postMessage').mockImplementation((msg: unknown) => {
      posted.push(msg as Record<string, unknown>);
    });

    // Foreign-source messages (not from iframe.contentWindow) must be ignored.
    act(() => {
      window.dispatchEvent(new MessageEvent('message', { data: { cognitrix: 1, type: 'ready' }, source: window }));
      window.dispatchEvent(new MessageEvent('message', { data: { cognitrix: 1, type: 'ready' }, source: null }));
    });
    expect(posted).toHaveLength(0);

    act(() => {
      window.dispatchEvent(new MessageEvent('message', { data: { cognitrix: 1, type: 'ready' }, source: win }));
    });
    expect(posted).toContainEqual({
      cognitrix: 1,
      type: 'theme',
      theme: 'light',
      tokens: expect.any(Object),
      reduceMotion: expect.any(Boolean),
    });

    posted.length = 0;
    act(() => {
      screen.getByRole('button', { name: 'toggle-theme' }).click();
    });
    expect(iframe.style.colorScheme).toBe('dark');
    expect(posted).toContainEqual({
      cognitrix: 1,
      type: 'theme',
      theme: 'dark',
      tokens: expect.any(Object),
      reduceMotion: expect.any(Boolean),
    });

    // A subsequent ready (e.g. iframe reload) receives the updated live theme.
    posted.length = 0;
    act(() => {
      window.dispatchEvent(new MessageEvent('message', { data: { cognitrix: 1, type: 'ready' }, source: win }));
    });
    expect(posted).toContainEqual({
      cognitrix: 1,
      type: 'theme',
      theme: 'dark',
      tokens: expect.any(Object),
      reduceMotion: expect.any(Boolean),
    });
  });
});
