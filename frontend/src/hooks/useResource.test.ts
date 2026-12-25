import { StrictMode, createElement, type ReactNode } from 'react';
import { act, renderHook, waitFor } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { noteServerChange } from '@/lib/serverChanges';
import { LIGHT, resetSharedGets } from '@/lib/sharedGet';
import { useResource } from './useResource';

const apiGet = vi.hoisted(() => vi.fn());
vi.mock('@/lib/api', async (importOriginal) => ({
  ...await importOriginal<typeof import('@/lib/api')>(),
  api: { get: apiGet },
}));

describe('useResource', () => {
  beforeEach(() => {
    resetSharedGets();
    apiGet.mockReset();
    localStorage.setItem('token', 'me'); // answers are only shared within a sign-in
  });

  it("keeps the newest path's data when an older request answers last", async () => {
    const answers: Record<string, (value: unknown) => void> = {};
    apiGet.mockImplementation((path: string) => new Promise((resolve) => { answers[path] = resolve; }));
    const { result, rerender } = renderHook(({ path }) => useResource<string>(path), { initialProps: { path: '/a' } });
    rerender({ path: '/b' });
    await act(async () => answers['/b']({ data: 'B' }));
    await act(async () => answers['/a']({ data: 'A' }));
    await waitFor(() => expect(result.current.loading).toBe(false));
    expect(result.current.data).toBe('B');
    expect(result.current.loadedPath).toBe('/b');
  });

  it('stops loading when the path goes away while a request is out', async () => {
    apiGet.mockImplementation(() => new Promise(() => {}));
    const { result, rerender } = renderHook(({ path }: { path: string | null }) => useResource<string>(path), { initialProps: { path: '/a' as string | null } });
    expect(result.current.loading).toBe(true);
    rerender({ path: null });
    await waitFor(() => expect(result.current.loading).toBe(false));
  });

  it('reads once for two parts that appear together, and again for a refresh', async () => {
    let reads = 0;
    apiGet.mockClear();
    apiGet.mockImplementation(async () => ({ data: `list ${++reads}` }));
    const first = renderHook(() => useResource<string>('/things'));
    const second = renderHook(() => useResource<string>('/things'));
    await waitFor(() => expect(second.result.current.data).toBe('list 1'));
    expect(first.result.current.data).toBe('list 1');
    expect(apiGet).toHaveBeenCalledTimes(1);

    await act(async () => { await first.result.current.refetch(); });
    expect(first.result.current.data).toBe('list 2');
    expect(apiGet).toHaveBeenCalledTimes(2);
  });

  it('starts with a list this session already read, then shows the current one', async () => {
    let answer: (value: unknown) => void = () => {};
    apiGet.mockImplementationOnce(async () => ({ data: ['old agent'] }));
    const earlier = renderHook(() => useResource<string[]>('/agents'));
    await waitFor(() => expect(earlier.result.current.data).toEqual(['old agent']));
    earlier.unmount();
    await act(async () => { await new Promise((resolve) => setTimeout(resolve, 0)); });

    const { noteServerChange } = await import('@/lib/serverChanges');
    noteServerChange(); // so the next read goes to the server
    apiGet.mockImplementationOnce(() => new Promise((resolve) => { answer = resolve; }));
    const later = renderHook(() => useResource<string[]>('/agents'));
    expect(later.result.current.data).toEqual(['old agent']);
    expect(later.result.current.loading).toBe(false);
    expect(later.result.current.loadedPath).toBe('/agents');
    await act(async () => answer({ data: ['old agent', 'new agent'] }));
    expect(later.result.current.data).toEqual(['old agent', 'new agent']);
  });

  it('starts with the kept list read with the same params, never the one without', async () => {
    apiGet.mockImplementationOnce(async () => ({ data: ['light agent'] }));
    const earlier = renderHook(() => useResource<string[]>('/agents', LIGHT));
    await waitFor(() => expect(earlier.result.current.data).toEqual(['light agent']));
    earlier.unmount();

    noteServerChange();
    apiGet.mockImplementation(() => new Promise(() => {}));
    const whole = renderHook(() => useResource<string[]>('/agents'));
    expect(whole.result.current.data).toBeNull(); // not the light list
    expect(whole.result.current.loading).toBe(true);

    const light = renderHook(() => useResource<string[]>('/agents', LIGHT));
    expect(light.result.current.data).toEqual(['light agent']);
    expect(light.result.current.loading).toBe(false);
  });

  it('does not flash loading over a kept list under StrictMode', async () => {
    apiGet.mockImplementationOnce(async () => ({ data: ['old agent'] }));
    const earlier = renderHook(() => useResource<string[]>('/agents'));
    await waitFor(() => expect(earlier.result.current.data).toEqual(['old agent']));
    earlier.unmount();

    noteServerChange();
    let answer: (value: unknown) => void = () => {};
    apiGet.mockImplementationOnce(() => new Promise((resolve) => { answer = resolve; }));
    const seen: boolean[] = [];
    const wrapper = ({ children }: { children: ReactNode }) => createElement(StrictMode, null, children);
    const { result } = renderHook(() => {
      const resource = useResource<string[]>('/agents');
      seen.push(resource.loading);
      return resource;
    }, { wrapper });
    await act(async () => answer({ data: ['old agent', 'new agent'] }));
    expect(result.current.data).toEqual(['old agent', 'new agent']);
    expect(seen).not.toContain(true);
    expect(apiGet).toHaveBeenCalledTimes(2); // both StrictMode effects shared one read
  });

  it('drops an answer that lands after unmounting', async () => {
    apiGet.mockImplementationOnce(async () => ({ data: 'first' }));
    const { result, unmount } = renderHook(() => useResource<string>('/thing'));
    await waitFor(() => expect(result.current.data).toBe('first'));
    let answer: (value: unknown) => void = () => {};
    apiGet.mockImplementationOnce(() => new Promise((resolve) => { answer = resolve; }));
    let refresh: Promise<void> = Promise.resolve();
    act(() => { refresh = result.current.refetch(); });
    expect(result.current.loading).toBe(true);
    const errors = vi.spyOn(console, 'error').mockImplementation(() => {});
    unmount();
    await act(async () => { answer({ data: 'late' }); await refresh; });
    expect(result.current.data).toBe('first');
    expect(errors).not.toHaveBeenCalled();
    errors.mockRestore();
  });

  it('drops an older in-flight refetch when a newer refetch resolves first, and rethrows when throwOnError is set', async () => {
    apiGet.mockImplementationOnce(async () => ({ data: ['v0'] }));
    const { result } = renderHook(() => useResource<string[]>('/sessions/chats'));
    await waitFor(() => expect(result.current.data).toEqual(['v0']));

    let resolveOlder: (value: unknown) => void = () => {};
    let resolveNewer: (value: unknown) => void = () => {};
    apiGet
      .mockImplementationOnce(() => new Promise((resolve) => { resolveOlder = resolve; }))
      .mockImplementationOnce(() => new Promise((resolve) => { resolveNewer = resolve; }));

    let olderPromise: Promise<void> = Promise.resolve();
    let newerPromise: Promise<void> = Promise.resolve();
    act(() => {
      olderPromise = result.current.refetch({ silent: true, throwOnError: true });
      newerPromise = result.current.refetch({ silent: true });
    });

    await act(async () => {
      resolveNewer({ data: ['v2-newer'] });
      await newerPromise;
    });
    expect(result.current.data).toEqual(['v2-newer']);

    // Older in-flight response resolves later: must NOT overwrite newer data.
    await act(async () => {
      resolveOlder({ data: ['v1-older'] });
      await olderPromise;
    });
    expect(result.current.data).toEqual(['v2-newer']);

    // throwOnError rethrows so callers (like version polling) can retry on failure.
    apiGet.mockRejectedValueOnce(new Error('offline'));
    await expect(
      act(async () => {
        await result.current.refetch({ silent: true, throwOnError: true });
      }),
    ).rejects.toThrow('offline');
  });
});
