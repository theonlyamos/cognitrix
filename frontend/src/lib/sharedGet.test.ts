import { beforeEach, describe, expect, it, vi } from 'vitest';
import { noteServerChange } from '@/lib/serverChanges';
import { LIGHT, SHARE_MS, freshGet, keptAnswer, resetSharedGets, sharedGet } from './sharedGet';

const apiGet = vi.hoisted(() => vi.fn());
vi.mock('@/lib/api', () => ({ api: { get: apiGet } }));

describe('sharedGet', () => {
  let reads = 0;
  beforeEach(() => {
    resetSharedGets();
    reads = 0;
    apiGet.mockReset();
    apiGet.mockImplementation(async (path: string) => ({ data: `${path}#${++reads}` }));
    localStorage.setItem('token', 'me');
    vi.useRealTimers();
  });

  it('gives parts that ask at the same time one read', async () => {
    const [a, b] = await Promise.all([sharedGet('/agents'), sharedGet('/agents')]);
    expect([a, b]).toEqual(['/agents#1', '/agents#1']);
    expect(await sharedGet('/agents')).toBe('/agents#1'); // a moment later too
    expect(await sharedGet('/teams')).toBe('/teams#2'); // another question is its own read
    expect(apiGet).toHaveBeenCalledTimes(2);
  });

  it('reads again once the moment has passed', async () => {
    vi.useFakeTimers();
    await sharedGet('/agents');
    vi.advanceTimersByTime(SHARE_MS + 1);
    expect(await sharedGet('/agents')).toBe('/agents#2');
  });

  it('never hands out an answer from before a change', async () => {
    await sharedGet('/agents');
    noteServerChange(); // someone saved an agent
    expect(await sharedGet('/agents')).toBe('/agents#2');

    // A read that began before a change is not shared with a part that asks after it.
    let answer: (value: unknown) => void = () => {};
    apiGet.mockImplementationOnce(() => new Promise((resolve) => { answer = resolve; }));
    const early = sharedGet('/tasks');
    noteServerChange();
    const late = sharedGet('/tasks');
    answer({ data: 'before the change' });
    expect(await early).toBe('before the change');
    expect(await late).toBe('/tasks#3');
  });

  it('always asks the server for a refresh, and shares that answer after', async () => {
    await sharedGet('/agents');
    expect(await freshGet('/agents')).toBe('/agents#2');
    expect(await sharedGet('/agents')).toBe('/agents#2');
  });

  it('does not share a failed read', async () => {
    apiGet.mockImplementationOnce(() => Promise.reject(new Error('offline')));
    await expect(sharedGet('/agents')).rejects.toThrow('offline');
    expect(await sharedGet('/agents')).toBe('/agents#1');
  });

  it('keeps lists for the next page that shows them, for the same sign-in only', async () => {
    await sharedGet('/agents');
    await sharedGet('/agents/abc');
    expect(keptAnswer('/agents')).toBe('/agents#1');
    expect(keptAnswer('/agents/abc')).toBeUndefined(); // one record, as a form would edit: never shown stale
    noteServerChange();
    expect(keptAnswer('/agents')).toBe('/agents#1'); // still shown while the current list is read
    localStorage.setItem('token', 'someone else');
    expect(keptAnswer('/agents')).toBeUndefined();
    expect(await sharedGet('/agents')).toBe('/agents#3');
  });

  it('treats the same path with other query values as another read', async () => {
    const [light, again, whole] = await Promise.all([
      sharedGet('/agents', LIGHT), sharedGet('/agents', LIGHT), sharedGet('/agents'),
    ]);
    expect(light).toBe(again);
    expect(whole).not.toBe(light);
    expect(apiGet).toHaveBeenCalledTimes(2);
    expect(apiGet).toHaveBeenCalledWith('/agents', { params: { light: true } });
    expect(apiGet).toHaveBeenCalledWith('/agents');
    // Each is kept for the page that asks for that one.
    expect(keptAnswer('/agents', LIGHT)).toBe(light);
    expect(keptAnswer('/agents')).toBe(whole);
  });
});
