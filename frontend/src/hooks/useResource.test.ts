import { act, renderHook, waitFor } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import { useResource } from './useResource';

const apiGet = vi.hoisted(() => vi.fn());
vi.mock('@/lib/api', async (importOriginal) => ({
  ...await importOriginal<typeof import('@/lib/api')>(),
  api: { get: apiGet },
}));

describe('useResource', () => {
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
});
