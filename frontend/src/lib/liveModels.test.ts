import { renderHook, waitFor } from '@testing-library/react';
import { act } from 'react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { clearModelCache, currentModels, fetchProviderModels, useProviderModels } from '@/lib/liveModels';

const apiGet = vi.hoisted(() => vi.fn());
vi.mock('@/lib/api', () => ({ api: { get: apiGet } }));

function deferred<T>() {
  let resolve!: (v: T) => void;
  let reject!: (e: unknown) => void;
  const promise = new Promise<T>((a, b) => { resolve = a; reject = b; });
  return { promise, resolve, reject };
}

describe('liveModels', () => {
  beforeEach(() => {
    clearModelCache();
    apiGet.mockReset();
  });

  it('never shows a slow answer for another provider', async () => {
    const slow = deferred<{ data: unknown }>();
    apiGet.mockImplementation((url: string) =>
      url.startsWith('/providers/openai') ? slow.promise : Promise.resolve({ data: { models: ['claude-opus-5-5'], live: true } }));
    const { result, rerender } = renderHook(({ p }) => useProviderModels(p), { initialProps: { p: 'openai' } });
    rerender({ p: 'anthropic' });
    await waitFor(() => expect(result.current.found.models).toEqual(['claude-opus-5-5']));
    await act(async () => { slow.resolve({ data: { models: ['gpt-6.4-nova'], live: true } }); });
    expect(result.current.found.models).toEqual(['claude-opus-5-5']);
  });

  it('uses only the latest answer for the same provider after the lists were cleared', async () => {
    const first = deferred<{ data: unknown }>();
    const second = deferred<{ data: unknown }>();
    apiGet.mockReturnValueOnce(first.promise).mockReturnValueOnce(second.promise);
    const { result } = renderHook(() => useProviderModels('openai'));
    act(() => clearModelCache());
    await act(async () => { second.resolve({ data: { models: ['new'], live: true } }); });
    await act(async () => { first.resolve({ data: { models: ['old'], live: true } }); });
    expect(result.current.found.models).toEqual(['new']);
  });

  it('lets only the latest request drop a failed entry', async () => {
    const first = deferred<{ data: unknown }>();
    apiGet.mockReturnValueOnce(first.promise).mockResolvedValueOnce({ data: { models: ['b'], live: true } });
    const older = fetchProviderModels('groq');
    await fetchProviderModels('groq', { refresh: true });
    first.reject(new Error('late'));
    expect((await older).failed).toBe(true);
    // The newer answer is still the page's copy: no third request.
    expect((await fetchProviderModels('groq')).models).toEqual(['b']);
    expect(apiGet).toHaveBeenCalledTimes(2);
  });

  it('asks again soon when it got no list, so opening again needs no Refresh', async () => {
    vi.useFakeTimers({ toFake: ['Date'] });
    try {
      apiGet.mockResolvedValueOnce({ data: { models: [], live: false, reason: 'slow' } })
        .mockResolvedValueOnce({ data: { models: ['a', 'b'], live: true } });
      expect((await fetchProviderModels('codex')).models).toEqual([]);
      // Straight away it's the same answer, not a new request...
      expect((await fetchProviderModels('codex')).models).toEqual([]);
      expect(apiGet).toHaveBeenCalledTimes(1);
      // ...but well before ten minutes it asks again.
      vi.setSystemTime(Date.now() + 21_000);
      expect((await fetchProviderModels('codex')).models).toEqual(['a', 'b']);
      vi.setSystemTime(Date.now() + 5 * 60_000);
      await fetchProviderModels('codex');
      expect(apiGet).toHaveBeenCalledTimes(2);
    } finally {
      vi.useRealTimers();
    }
  });

  it('shows an older list at once and swaps in the new one when it is ready', async () => {
    apiGet.mockResolvedValueOnce({ data: { models: ['old'], live: true, updating: true } })
      .mockResolvedValueOnce({ data: { models: ['old'], live: true, updating: true } })
      .mockResolvedValueOnce({ data: { models: ['new', 'old'], live: true } });
    const { result } = renderHook(() => useProviderModels('antigravity-cli'));
    await waitFor(() => expect(result.current.found.models).toEqual(['old']));
    await waitFor(() => expect(result.current.found.models).toEqual(['new', 'old']), { timeout: 5000 });
    expect(apiGet).toHaveBeenCalledTimes(3);
    expect(apiGet).not.toHaveBeenCalledWith(expect.stringContaining('refresh=true'));
  });

  it('keeps a refreshed list when a later answer has none', async () => {
    vi.useFakeTimers({ toFake: ['Date'] });
    try {
      apiGet.mockResolvedValueOnce({ data: { models: [], live: false, reason: 'slow' } })
        .mockResolvedValueOnce({ data: { models: ['a', 'b'], live: true } })
        .mockResolvedValueOnce({ data: { models: [], live: false, reason: 'down' } });
      const { result } = renderHook(() => useProviderModels('codex'));
      await waitFor(() => expect(apiGet).toHaveBeenCalledTimes(1));
      await act(async () => { await result.current.refresh(); });
      expect(result.current.found.models).toEqual(['a', 'b']);
      vi.setSystemTime(Date.now() + 11 * 60_000);
      await act(async () => { window.dispatchEvent(new Event('focus')); });
      await waitFor(() => expect(apiGet).toHaveBeenCalledTimes(3));
      expect(result.current.found.models).toEqual(['a', 'b']);
    } finally {
      vi.useRealTimers();
    }
  });

  it('treats a complete empty list as nothing to offer', () => {
    expect(currentModels('openai', { models: [], live: true, complete: true })).toEqual([]);
    expect(currentModels('openai', { models: [], live: true, complete: true }, ['gpt-5.5'])).toEqual(['gpt-5.5']);
    expect(currentModels('openai', { models: [], live: false }).length).toBeGreaterThan(0);
  });
});
