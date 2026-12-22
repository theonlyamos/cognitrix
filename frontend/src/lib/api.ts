import axios from 'axios';
import { AUTH_EXPIRED_EVENT } from '@/lib/session';
import { noteServerChange } from '@/lib/serverChanges';

/** Base URL for the versioned API. Defaults to the current origin — in
 *  production the SPA is served by the API itself, so requests are same-origin
 *  (`/api/v1`). Set VITE_BACKEND_URL for a cross-origin dev server, e.g.
 *  http://localhost:8000. */
export const API_BASE = `${import.meta.env.VITE_BACKEND_URL ?? ''}/api/v1`;

/** The browser's IANA timezone (for example "Africa/Accra"), or '' when unknown. */
export function browserTimezone(): string {
  try {
    return Intl.DateTimeFormat().resolvedOptions().timeZone || '';
  } catch {
    return '';
  }
}

/** Single axios instance. Auth token is attached from localStorage per request. */
export const api = axios.create({ baseURL: API_BASE });

api.interceptors.request.use((config) => {
  const token = localStorage.getItem('token');
  if (token) config.headers.Authorization = `Bearer ${token}`;
  // Agents are told today's date in the person's timezone, not the server's.
  const timezone = browserTimezone();
  if (timezone) config.headers['X-Timezone'] = timezone;
  // A change is on its way: reads from before it are not handed out again (lib/sharedGet.ts).
  if ((config.method ?? 'get').toLowerCase() !== 'get') noteServerChange();
  return config;
  // synchronous: run while the request call itself runs, not a microtask later,
  // so a part that mounts right after a save can't share a read from before it.
}, undefined, { synchronous: true });

// And once it has landed (or failed part-way), for reads that began while it was in flight.
api.interceptors.response.use((response) => {
  if ((response.config.method ?? 'get').toLowerCase() !== 'get') noteServerChange();
  return response;
}, (error) => {
  if (axios.isAxiosError(error) && (error.config?.method ?? 'get').toLowerCase() !== 'get') noteServerChange();
  return Promise.reject(error);
});

// A signed-in request refused with 401 may mean the sign-in ended (signed
// out on another device, or expired); UserProvider checks and signs out.
api.interceptors.response.use(undefined, (error) => {
  if (axios.isAxiosError(error) && error.response?.status === 401 && error.config?.headers?.Authorization) {
    window.dispatchEvent(new Event(AUTH_EXPIRED_EVENT));
  }
  return Promise.reject(error);
});

/** Normalize a backend error `detail` payload (string, validation array, or object) into plain text. */
export function detailText(detail: unknown): string {
  if (typeof detail === 'string') return detail.trim() ? detail : '';
  if (Array.isArray(detail)) {
    const parts = detail
      .map((item) => {
        if (typeof item === 'string') return item.trim();
        if (item && typeof item === 'object') {
          const rec = item as { msg?: unknown; message?: unknown };
          const raw = typeof rec.msg === 'string' ? rec.msg : typeof rec.message === 'string' ? rec.message : '';
          return raw.replace(/^Value error,\s*/i, '').trim();
        }
        return '';
      })
      .filter(Boolean);
    return Array.from(new Set(parts)).join('; ');
  }
  if (detail && typeof detail === 'object') {
    const rec = detail as { message?: unknown; detail?: unknown };
    if (typeof rec.message === 'string' && rec.message.trim()) return rec.message;
    if (typeof rec.detail === 'string' && rec.detail.trim()) return rec.detail;
  }
  return '';
}

/** Normalize an axios/network error into a human-readable message. */
export function errorMessage(err: unknown, fallback = 'Something went wrong.'): string {
  if (axios.isAxiosError(err)) {
    if (err.response) {
      const detail = detailText((err.response.data as { detail?: unknown } | undefined)?.detail);
      return detail || `Request failed (${err.response.status}).`;
    }
    return 'Unable to reach the server. Check your connection and try again.';
  }
  return fallback;
}
