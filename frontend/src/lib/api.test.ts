import { describe, expect, it } from 'vitest';
import type { AxiosAdapter } from 'axios';
import { serverChanges } from '@/lib/serverChanges';
import { api } from './api';

const answered: AxiosAdapter = async (config) => ({ data: null, status: 200, statusText: 'OK', headers: {}, config });

describe('api request interceptor', () => {
  it('notes a change while the call itself runs, before any await', async () => {
    const before = serverChanges();
    const sent = api.post('/agents', {}, { adapter: answered });
    // Synchronous interceptors run inside api.post; async ones only a microtask later.
    expect(serverChanges()).toBe(before + 1);
    await sent;
    expect(serverChanges()).toBe(before + 2); // and again once answered
  });

  it('notes nothing for a read', async () => {
    const before = serverChanges();
    await api.get('/agents', { adapter: answered });
    expect(serverChanges()).toBe(before);
  });
});
