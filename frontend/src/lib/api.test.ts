import { describe, expect, it } from 'vitest';
import type { AxiosAdapter } from 'axios';
import { serverChanges } from '@/lib/serverChanges';
import { api, detailText, errorMessage } from './api';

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

describe('errorMessage', () => {
  const axiosError = (status: number, data: unknown) => ({
    isAxiosError: true,
    response: { status, data },
  });

  it('returns plain string details as-is', () => {
    expect(errorMessage(axiosError(400, { detail: 'Bad request' }))).toBe('Bad request');
  });

  it('normalizes FastAPI 422 validation error arrays into a readable string', () => {
    const err = axiosError(422, {
      detail: [
        {
          type: 'value_error',
          loc: ['body', 'llm'],
          msg: "Value error, Missing service-account key file for provider 'vertex'. Add it in Settings, Models and keys.",
          input: { provider: 'vertex', model: 'google/gemini-3.6-flash' },
          ctx: { error: {} },
        },
      ],
    });
    const message = errorMessage(err);
    expect(typeof message).toBe('string');
    expect(message).toBe("Missing service-account key file for provider 'vertex'. Add it in Settings, Models and keys.");
  });

  it('joins multiple FastAPI validation error items into one string', () => {
    const err = axiosError(422, {
      detail: [
        { type: 'missing', loc: ['body', 'name'], msg: 'Field required' },
        { type: 'value_error', loc: ['body', 'llm'], msg: 'Value error, Invalid project id.' },
      ],
    });
    expect(errorMessage(err)).toBe('Field required; Invalid project id.');
  });

  it('extracts message from object detail payloads and falls back safely for unknown shapes', () => {
    expect(errorMessage(axiosError(409, { detail: { message: 'Claude Code is busy.', busy: true } }))).toBe('Claude Code is busy.');
    expect(errorMessage(axiosError(422, { detail: [] }))).toBe('Request failed (422).');
    expect(errorMessage(axiosError(500, { detail: { code: 123 } }))).toBe('Request failed (500).');
  });
});

describe('detailText', () => {
  it('normalizes strings, validation arrays, and object payloads without leaking [object Object]', () => {
    expect(detailText('Plain detail')).toBe('Plain detail');
    expect(detailText('   ')).toBe('');
    expect(detailText([
      { msg: 'Value error, First error' },
      { message: 'Second error' },
      { msg: 'Value error, First error' },
      'Third error',
    ])).toBe('First error; Second error; Third error');
    expect(detailText({ message: 'Object message' })).toBe('Object message');
    expect(detailText({ detail: 'Nested detail' })).toBe('Nested detail');
    expect(detailText({ code: 42 })).toBe('');
    expect(detailText([])).toBe('');
    expect(detailText(null)).toBe('');
    expect(detailText(undefined)).toBe('');
    expect(detailText(123)).toBe('');
  });
});
