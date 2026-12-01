// Talking to the Cognitrix server. Every call carries the sign-in token; when
// it has run out, the linked browser's own token gets a new one.

import { readEvents } from './sse.js';
import { forgetLink, load, powers, save } from './store.js';

export class ApiError extends Error {
  constructor(message, status = 0, code = '') {
    super(message);
    this.status = status;
    this.code = code;
  }
}

/** The message and code of a failed response, whatever shape the server used. */
export function errorOf(status, body) {
  const detail = body && typeof body === 'object' ? body.detail ?? body : body;
  if (detail && typeof detail === 'object' && !Array.isArray(detail)) {
    return new ApiError(String(detail.message || detail.detail || `The server said no (${status}).`), status, String(detail.code || ''));
  }
  if (typeof detail === 'string' && detail.trim()) return new ApiError(detail.trim(), status, '');
  return new ApiError(status === 0 ? 'Could not reach the server.' : `The server said no (${status}).`, status, '');
}

async function failure(response) {
  let body = null;
  try {
    body = await response.json();
  } catch {
    body = null;
  }
  return errorOf(response.status, body);
}

async function raw(server, path, { method = 'GET', body, token = '', signal } = {}) {
  const headers = { Accept: 'application/json' };
  if (body !== undefined) headers['Content-Type'] = 'application/json';
  if (token) headers.Authorization = `Bearer ${token}`;
  try {
    return await fetch(`${server}/api/v1${path}`, {
      method, headers, signal, credentials: 'omit', cache: 'no-store',
      body: body === undefined ? undefined : JSON.stringify(body),
    });
  } catch (error) {
    if (error?.name === 'AbortError') throw error;
    throw new ApiError('Could not reach the server. Check the address and that this browser may reach it.', 0, 'unreachable');
  }
}

let renewing = null;

/** A fresh sign-in token from the linked browser's token, or '' when the link is gone. */
export async function renew() {
  renewing ??= (async () => {
    const config = await load();
    if (!config.server || !config.deviceToken) return '';
    const response = await raw(config.server, '/browser/session', { method: 'POST', token: config.deviceToken });
    if (response.status === 401) {
      await forgetLink();
      return '';
    }
    if (!response.ok) throw await failure(response);
    const token = String((await response.json()).access_token || '');
    await save({ token });
    return token;
  })().finally(() => {
    renewing = null;
  });
  return renewing;
}

/** A signed-in call. Returns the Response (ok or not is the caller's to read with `json`/`stream`). */
export async function call(path, options = {}) {
  const config = await load();
  if (!config.server) throw new ApiError('Add your Cognitrix server in the extension settings first.', 0, 'no_server');
  let response = await raw(config.server, path, { ...options, token: config.token });
  if (response.status === 401 && config.deviceToken) {
    const token = await renew();
    if (!token) throw new ApiError('This browser is not linked any more. Link it again in the extension settings.', 401, 'not_linked');
    response = await raw(config.server, path, { ...options, token });
  }
  if (!response.ok) {
    const error = await failure(response);
    if (error.code === 'not_linked') await forgetLink();
    throw error;
  }
  return response;
}

export async function json(path, options) {
  return (await call(path, options)).json();
}

/** Sign in with a code and register this browser. Saves the link. */
export async function link(server, code, name, platform, version) {
  const cleaned = String(code || '').replace(/\s+/g, '').toUpperCase();
  if (!cleaned) throw new ApiError('Type the code first.', 0, 'no_code');
  const signIn = await raw(server, '/auth/code-sign-in', {
    method: 'POST', body: { code: cleaned, device_name: name, device_kind: 'browser' } });
  if (!signIn.ok) throw await failure(signIn);
  const signed = await signIn.json();
  const token = String(signed.access_token || '');
  const config = await load();
  const made = await raw(server, '/browser/link', {
    method: 'POST', token, body: { name, platform, version, powers: powers(config) } });
  if (!made.ok) {
    const error = await failure(made);
    // Don't leave a sign-in behind that the person can't see doing anything.
    await raw(server, '/auth/sign-ins/sign-out', { method: 'POST', token }).catch(() => null);
    throw error;
  }
  const device = await made.json();
  const user = signed.user || {};
  await save({
    server, token, deviceToken: String(device.token || ''), deviceId: String(device.device_id || ''),
    account: String(user.name || user.email || ''), name: String(device.device?.name || name),
  });
  return device;
}

/** End this browser's sign-in on the server (which unlinks it) and forget it here. */
export async function unlink() {
  const config = await load();
  try {
    if (config.server && config.deviceToken) {
      const token = config.token || (await renew());
      if (token) {
        let response = await raw(config.server, '/auth/sign-ins/sign-out', { method: 'POST', token });
        if (response.status === 401) {
          const fresh = await renew();
          if (fresh) response = await raw(config.server, '/auth/sign-ins/sign-out', { method: 'POST', token: fresh });
        }
      }
    }
  } catch {
    // Unreachable: the person can still end it in Settings, Sign-ins.
  }
  await forgetLink();
}

/** Ask an agent; onEvent gets ('chunk' | 'error' | 'done', data) as the reply streams. */
export async function ask(body, onEvent, signal) {
  const response = await call('/browser/ask', { method: 'POST', body, signal });
  await readEvents(response, onEvent);
}

export function send(body) {
  return json('/browser/send', { method: 'POST', body });
}

/** Lists the pickers show. Each returns [] rather than failing the whole panel. */
export async function lists() {
  const safe = async (path, pick) => {
    try {
      return pick(await json(path)) || [];
    } catch (error) {
      if (error.code === 'not_linked' || error.status === 401) throw error;
      return [];
    }
  };
  const [agents, chats, projects, collections] = await Promise.all([
    safe('/agents', (d) => (Array.isArray(d) ? d : d.agents)),
    safe('/sessions/chats', (d) => (Array.isArray(d) ? d : d.chats || d.sessions)),
    safe('/projects', (d) => (Array.isArray(d) ? d : d.projects)),
    safe('/knowledge', (d) => (Array.isArray(d) ? d : d.collections)),
  ]);
  return { agents, chats, projects, collections };
}
