import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  deviceFolderSource,
  getDeviceChatFolders,
  setDeviceChatFolders,
  type DeviceChatFolders,
  type FolderSource,
  type WorkFolder,
} from '@/lib/folders';

const shown = (r: DeviceChatFolders) => r.folders ?? r.defaults ?? [];

/**
 * The folders a chat uses on another device of the group that it runs on
 * (the computer chip's pick). Folders are each device's own, so the chat box
 * shows and changes that device's list for the chat; a new chat's picks go
 * with its first message (``device_folders``). ``device`` null: the chat runs
 * here and uses this install's folders.
 */
export function useDeviceFolders(sessionId: string | null, device: { id: string; name: string } | null, busy: boolean) {
  const deviceId = device?.id ?? null;
  const deviceName = device?.name ?? '';
  const [saved, setSaved] = useState<{ key: string; folders: WorkFolder[] } | null>(null);
  const [draft, setDraft] = useState<{ device: string; folders: WorkFolder[] } | null>(null);
  const key = sessionId && deviceId ? `${sessionId}:${deviceId}` : null;

  useEffect(() => {
    if (!sessionId || !deviceId || busy) return;
    let live = true;
    const k = `${sessionId}:${deviceId}`;
    // Re-read after each turn: an approved folder request changes the list there.
    getDeviceChatFolders(sessionId)
      .then((r) => { if (live) setSaved({ key: k, folders: shown(r) }); })
      .catch(() => {});
    return () => { live = false; };
  }, [sessionId, deviceId, busy]);

  // A new chat's picks belong to the device they were made on.
  const draftFolders = !sessionId && deviceId && draft?.device === deviceId ? draft.folders : null;
  const draftRef = useRef<WorkFolder[] | null>(null);
  draftRef.current = draftFolders;

  const source = useMemo<FolderSource | undefined>(
    () => (deviceId ? deviceFolderSource(deviceId, deviceName) : undefined),
    [deviceId, deviceName],
  );
  const folders = !deviceId ? null : sessionId ? (saved?.key === key ? saved.folders : []) : (draftFolders ?? []);

  const change = useCallback(async (next: WorkFolder[]) => {
    if (!deviceId) return;
    if (!sessionId) { setDraft({ device: deviceId, folders: next }); return; }
    const r = await setDeviceChatFolders(sessionId, next);
    setSaved({ key: `${sessionId}:${deviceId}`, folders: shown(r) });
  }, [sessionId, deviceId]);

  return { source, folders, change, draftRef };
}
