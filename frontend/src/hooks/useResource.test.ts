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
});
