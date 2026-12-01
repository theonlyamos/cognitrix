// Linking with one click: when Cognitrix is open and signed in in a tab of
// this browser, that tab asks the server for a sign-in code. The tab's own
// sign-in never leaves it; only the code comes back.

/** Runs inside the Cognitrix tab. Must stand alone. */
export async function makeCodeInTab() {
  let token = '';
  try {
    token = window.localStorage.getItem('token') || '';
  } catch {
    token = '';
  }
  if (!token) return { error: 'signed_out' };
  try {
    const response = await fetch('/api/v1/auth/sign-ins/codes', {
      method: 'POST', headers: { Authorization: `Bearer ${token}`, Accept: 'application/json' } });
    const body = await response.json().catch(() => ({}));
    if (!response.ok) {
      const detail = body && body.detail;
      return { error: 'refused', message: typeof detail === 'string' ? detail : (detail && detail.message) || '' };
    }
    return { code: String(body.code || '') };
  } catch {
    return { error: 'unreachable' };
  }
}

export function codeProblem(result) {
  if (!result) return 'Could not reach the Cognitrix tab. Reload it and try again, or type a code.';
  if (result.error === 'signed_out') return 'Sign in to Cognitrix in that tab first, then try again.';
  if (result.error === 'refused') return result.message || 'Cognitrix would not make a sign-in code. Type one from a device you have used for longer.';
  if (result.error === 'unreachable') return 'The Cognitrix tab could not reach the server.';
  return result.code ? '' : 'Cognitrix did not give a code. Type one instead.';
}
