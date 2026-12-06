import { desktop, isDesktop } from '@/lib/desktop';

/** In the desktop app: the header that shows a request comes from the app's own
 *  window (a browser on the same PC can't send it). Empty anywhere else. */
export async function appWindowHeaders(): Promise<Record<string, string>> {
  if (!isDesktop()) return {};
  const token = await desktop.terminalToken().catch(() => null);
  return token ? { 'X-Cognitrix-Desktop-Token': token } : {};
}
