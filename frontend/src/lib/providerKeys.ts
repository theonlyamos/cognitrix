import { api } from '@/lib/api';

export interface ProviderKey {
  id: string;
  /** saved: saved from Settings; local: needs no key; none: missing. */
  source: 'saved' | 'local' | 'none';
  env_var: string;
  /** Last four characters of a saved key, e.g. "…3f2a". */
  hint: string | null;
  base_url: string;
  /** Kept on this device: not shared with the person's other devices. */
  device_only?: boolean;
  /** Google Vertex AI: the credential is a service-account key file (JSON), and
   *  `hint` is the service account's address. */
  kind?: 'service_account';
  project?: string;
  location?: string;
}

export interface ProviderKeyList {
  providers: ProviderKey[];
  can_edit: boolean;
  /** In a device group: keys go to the person's other devices unless kept here. */
  shared?: boolean;
}

export const listProviderKeys = async () => (await api.get<ProviderKeyList>('/providers/keys')).data;
export const saveProviderKey = async (id: string, apiKey: string) =>
  (await api.put<ProviderKey>(`/providers/keys/${id}`, { api_key: apiKey })).data;
export const removeProviderKey = async (id: string) => (await api.delete<ProviderKey>(`/providers/keys/${id}`)).data;
export const testProviderKey = async (id: string) =>
  (await api.post<{ ok: boolean; message: string }>(`/providers/keys/${id}/test`)).data;
export const keepProviderKeyHere = async (id: string, deviceOnly: boolean) =>
  (await api.put<ProviderKey>(`/providers/keys/${id}/device-only`, { device_only: deviceOnly })).data;
