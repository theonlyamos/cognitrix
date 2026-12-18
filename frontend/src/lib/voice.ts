import { api } from '@/lib/api';

export interface LocalWhisperModelInfo {
  downloaded: boolean;
}

export interface LocalWhisperStatus {
  available: boolean;
  backend: 'faster-whisper' | 'whisper.cpp' | '';
  faster_whisper_installed: boolean;
  whisper_cpp_configured: boolean;
  whisper_cpp_found: boolean;
  models: Record<string, LocalWhisperModelInfo>;
  selected_downloaded: boolean;
  can_download?: boolean;
}

export interface VoiceProviderOption {
  id: string;
  label: string;
  models: string[];
  default_model: string;
  /** False for offline/local providers that do not require an API key. */
  needs_key?: boolean;
  /** The engine has its own key for this provider. */
  server_key: boolean;
  /** The user saved their own key for this provider. */
  user_key: boolean;
  key_hint: string | null;
  key_url: string;
  local?: LocalWhisperStatus;
}

export interface VoiceSettings {
  /** '' means Auto: the first provider with a key. */
  provider: string;
  /** '' means the provider's default model. */
  model: string;
  effective: { provider: string; model: string; ready: boolean };
  max_seconds: number;
  providers: VoiceProviderOption[];
}

export interface VoiceSettingsUpdate {
  provider?: string;
  model?: string;
  /** A key for `provider`; '' removes the saved one. */
  api_key?: string;
}

const VOICE_SETTINGS_EVENT = 'cognitrix:voice-settings';
const VOICE_SETTINGS_STORAGE_KEY = 'cognitrix:voice-settings-updated';

/** Tell open voice inputs (including other desktop windows like QuickAsk) to re-fetch settings. */
export function notifyVoiceSettingsChanged(): void {
  try {
    localStorage.setItem(VOICE_SETTINGS_STORAGE_KEY, String(Date.now()));
  } catch {
    /* storage may be unavailable */
  }
  window.dispatchEvent(new Event(VOICE_SETTINGS_EVENT));
}

export function onVoiceSettingsChanged(listener: () => void): () => void {
  const onStorage = (e: StorageEvent) => {
    if (e.key === VOICE_SETTINGS_STORAGE_KEY) listener();
  };
  window.addEventListener(VOICE_SETTINGS_EVENT, listener);
  window.addEventListener('storage', onStorage);
  return () => {
    window.removeEventListener(VOICE_SETTINGS_EVENT, listener);
    window.removeEventListener('storage', onStorage);
  };
}

/** Base audio MIME type for an upload: drops codec params and maps video/* (some browsers' MediaRecorder) to audio/*, else the fallback. */
export function normalizeAudioMimeType(raw?: string | null, fallback = 'audio/webm'): string {
  for (const t of [raw, fallback]) {
    const base = (t || '').split(';')[0].trim().toLowerCase();
    if (/^(audio|video)\/./.test(base)) return base.replace(/^video\//, 'audio/');
  }
  return 'audio/webm';
}

export async function getVoiceSettings(): Promise<VoiceSettings> {
  return (await api.get<VoiceSettings>('/audio/settings')).data;
}

export async function saveVoiceSettings(update: VoiceSettingsUpdate): Promise<VoiceSettings> {
  return (await api.put<VoiceSettings>('/audio/settings', update)).data;
}

export interface LocalWhisperDownloadResult {
  model: string;
  backend: string;
  downloaded: boolean;
  already_present: boolean;
  settings: VoiceSettings;
}

export async function downloadLocalWhisperModel(model: string): Promise<LocalWhisperDownloadResult> {
  return (await api.post<LocalWhisperDownloadResult>('/audio/local/download', { model }, { timeout: 600_000 })).data;
}

export async function transcribeAudio(audio: Blob, signal?: AbortSignal): Promise<string> {
  const contentType = normalizeAudioMimeType(audio.type, 'audio/wav');
  const res = await api.post<{ text: string }>('/audio/transcriptions', audio, {
    headers: { 'Content-Type': contentType },
    signal,
    timeout: 180_000,
  });
  return res.data?.text ?? '';
}

/** Put `text` into `value` at the selection, with a space on either side
 *  where it would otherwise run into the existing words. Returns the new value
 *  and where the cursor should go. */
export function insertTranscript(
  value: string,
  text: string,
  start = value.length,
  end = start,
): { value: string; cursor: number } {
  const clean = text.trim();
  if (!clean) return { value, cursor: end };
  const before = value.slice(0, start);
  const after = value.slice(end);
  const lead = before && !/\s$/.test(before) ? ' ' : '';
  const trail = after && !/^\s/.test(after) ? ' ' : '';
  const inserted = `${lead}${clean}${trail}`;
  return { value: before + inserted + after, cursor: before.length + lead.length + clean.length };
}

export function formatDuration(seconds: number): string {
  const s = Math.max(0, Math.floor(seconds));
  return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, '0')}`;
}
