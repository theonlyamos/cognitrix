// Talking to the Cognitrix server. Every call carries the sign-in token; when
// it has run out, the linked browser's own token gets a new one.

import { readEvents } from './sse.js';
import { forgetLink, load, powers, sameLink, save } from './store.js';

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

/** `body` is sent as JSON; `bytes` (a recording's video) as they are. */
async function raw(server, path, { method = 'GET', body, bytes, token = '', signal } = {}) {
  const headers = { Accept: 'application/json' };
  if (bytes !== undefined) headers['Content-Type'] = 'video/webm';
  else if (body !== undefined) headers['Content-Type'] = 'application/json';
  if (token) headers.Authorization = `Bearer ${token}`;
  try {
    return await fetch(`${server}/api/v1${path}`, {
      method, headers, signal, credentials: 'omit', cache: 'no-store',
      body: bytes !== undefined ? bytes : body === undefined ? undefined : JSON.stringify(body),
    });
  } catch (error) {
    if (error?.name === 'AbortError') throw error;
    throw new ApiError('Could not reach the server. Check the address and that this browser may reach it.', 0, 'unreachable');
  }
}

const CHANGED = 'This browser was linked again while that was on its way. Try again.';
const renewals = new Map(); // one renewal at a time for each link

/** A fresh sign-in token for the link in `config` (the saved one when left
 *  out), or '' when the server says that link is gone. Everything stays with
 *  that link: the request goes to its server, and the new token is saved (or
 *  the link forgotten) only if it is still the link this browser has. */
export async function renew(config) {
  const link = config || (await load());
  if (!link.server || !link.deviceToken) return '';
  const key = `${link.server}\n${link.deviceToken}`;
  let running = renewals.get(key);
  if (!running) {
    running = (async () => {
      const response = await raw(link.server, '/browser/session', { method: 'POST', token: link.deviceToken });
      if (response.status === 401) {
        await forgetLink(link);
        return '';
      }
      if (!response.ok) throw await failure(response);
      const token = String((await response.json()).access_token || '');
      if (!(await sameLink(link))) throw new ApiError(CHANGED, 0, 'changed');
      await save({ token });
      return token;
    })().finally(() => renewals.delete(key));
    renewals.set(key, running);
  }
  return running;
}

/** A signed-in call. Returns the Response (ok or not is the caller's to read with `json`/`stream`).
 *  The call, its retry and anything it changes belong to the link saved when
 *  it began; if the browser is linked again meanwhile, the answer is dropped. */
export async function call(path, { link: only, ...options } = {}) {
  const config = await load();
  // `link`: what is being sent was gathered under that link and goes to no other. Checked
  // against what is saved now, before anything leaves; the request and its retry then use
  // exactly those saved values.
  if (only && ((config.server || '') !== (only.server || '') || (config.deviceToken || '') !== (only.deviceToken || ''))) {
    throw new ApiError(CHANGED, 0, 'changed');
  }
  if (!config.server) throw new ApiError('Add your Cognitrix server in the extension settings first.', 0, 'no_server');
  let response = await raw(config.server, path, { ...options, token: config.token });
  if (response.status === 401 && config.deviceToken) {
    const token = await renew(config);
    if (!token) throw new ApiError('This browser is not linked any more. Link it again in the extension settings.', 401, 'not_linked');
    response = await raw(config.server, path, { ...options, token });
  }
  if (!(await sameLink(config))) throw new ApiError(CHANGED, 0, 'changed');
  if (!response.ok) {
    const error = await failure(response);
    if (error.code === 'not_linked') await forgetLink(config);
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

/** End this browser's sign-in on the server (which unlinks it), then forget
 *  it here. Returns whether the server confirmed: when it didn't, the link is
 *  kept so the person can try again, or choose to forget it here anyway
 *  (`forgetHere`) and end it in Cognitrix, Settings, Sign-ins. */
export async function unlink() {
  const config = await load();
  if (!config.server || !config.deviceToken) {
    await forgetLink();
    return true;
  }
  const signOut = (token) => raw(config.server, '/auth/sign-ins/sign-out', { method: 'POST', token });
  let confirmed = false;
  try {
    let response = config.token ? await signOut(config.token) : null;
    if (!response || response.status === 401) {
      // '' means the server no longer knows this link: it is already ended there.
      const fresh = await renew(config);
      if (!fresh) return true;
      response = await signOut(fresh);
    }
    confirmed = response.ok;
  } catch {
    confirmed = false;
  }
  if (confirmed) await forgetLink(config);
  return confirmed;
}

export function forgetHere() {
  return forgetLink();
}

/** Ask an agent. onEvent gets (event, data) as the turn goes: 'start' (the
 *  chat's id), 'chunk', 'waiting' (on: 'approval' | 'question' | ''),
 *  'stopped', 'error', 'done'. Aborting only stops listening; `stop` ends the turn. */
export async function ask(body, onEvent, signal) {
  const response = await call('/browser/ask', { method: 'POST', body, signal });
  await readEvents(response, onEvent);
}

/** Stop the turn a chat is working on. */
export function stop(sessionId) {
  return json('/agents/stop', { method: 'POST', body: { session_id: sessionId } });
}

export function send(body) {
  return json('/browser/send', { method: 'POST', body });
}

/** The chats a page can be sent to: one agent's chats. A group chat has no single agent to hand it to. */
export function agentChats(chats) {
  return (chats || []).filter((c) => c && c.kind !== 'team' && !c.team_id && !c.archived);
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
    safe('/sessions/chats', (d) => agentChats(Array.isArray(d) ? d : d.chats || d.sessions)),
    safe('/projects', (d) => (Array.isArray(d) ? d : d.projects)),
    safe('/knowledge', (d) => (Array.isArray(d) ? d : d.collections)),
  ]);
  return { agents, chats, projects, collections };
}
