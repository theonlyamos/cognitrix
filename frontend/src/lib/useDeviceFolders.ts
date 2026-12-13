import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { errorMessage } from '@/lib/api';
import {
  deviceFolderSource,
  getDeviceChatFolders,
  getDeviceFolderDefaults,
  setDeviceChatFolders,
  type DeviceChatFolders,
  type FolderSource,
  type WorkFolder,
} from '@/lib/folders';
import { tr } from '@/lib/i18n';

export type DeviceFoldersStatus = 'loading' | 'error' | 'ready';

interface Loaded {
  key: string;
  status: DeviceFoldersStatus;
  folders: WorkFolder[];
  error: string;
}

/** Folders picked for a new chat, sent with its first message and not yet
 * known to be saved there (``sid`` once the chat has its id). */
interface Unconfirmed {
  sid: string | null;
  device: string;
  folders: WorkFolder[];
}

/**
 * The folders a chat uses on another device of the group that it runs on
 * (the computer chip's pick). Folders are each device's own, so the chat box
 * shows and changes that device's list for the chat; a new chat's picks go
 * with its first message (``device_folders``). ``device`` null: the chat runs
 * here and uses this install's folders.
 *
 * - A list is only changed once it is known (``status`` ready): a pending or
 *   failed read never becomes a replacement list.
 * - Every read and write names the device the picker shows; a late answer for
 *   another chat, device or an older read is dropped.
 * - Saves run one after another, and Send waits for them (``beforeSend``).
 * - A new chat's picks belong to that draft: ``reset`` (new chat, other agent)
 *   drops them, and if the first message never reached the device they are
 *   saved there before the next one.
 */
export function useDeviceFolders({ sessionId, device, busy, agentId, projectId }: {
  sessionId: string | null;
  device: { id: string; name: string } | null;
  busy: boolean;
  agentId: string | null;
  projectId: string | null;
}) {
  const deviceId = device?.id ?? null;
  const deviceName = device?.name ?? '';
  const key = !deviceId ? null : sessionId ? `chat:${sessionId}:${deviceId}` : `draft:${deviceId}:${agentId}:${projectId}`;
  const keyRef = useRef(key);
  keyRef.current = key;

  const [loaded, setLoaded] = useState<Loaded | null>(null);
  const [draft, setDraft] = useState<{ key: string; folders: WorkFolder[] } | null>(null);
  const [reload, setReload] = useState(0);
  const seq = useRef(0);
  const unconfirmed = useRef<Unconfirmed | null>(null);
  // Checks and saves in flight, in order; Send waits for them.
  const pending = useRef<Promise<unknown>>(Promise.resolve());
  const failedSave = useRef<string | null>(null);

  // The chat gets its id from its first reply: picks sent with it are now that chat's.
  useEffect(() => {
    const u = unconfirmed.current;
    if (sessionId && u && u.sid === null) u.sid = sessionId;
  }, [sessionId]);

  const shownFor = useCallback((sid: string, dev: string, r: DeviceChatFolders) => {
    const u = unconfirmed.current;
    if (u && u.sid === sid && u.device === dev) {
      if (r.folders !== null) unconfirmed.current = null; // saved there with the first message
      else return u.folders; // not there yet: saved before the next message
    }
    return r.folders ?? r.defaults ?? [];
  }, []);

  useEffect(() => {
    if (!key || !deviceId || busy) return;
    const mine = ++seq.current;
    setLoaded((prev) => (prev?.key === key && prev.status === 'ready' ? prev : { key, status: 'loading', folders: [], error: '' }));
    const read = sessionId
      ? getDeviceChatFolders(sessionId, deviceId).then((r) => {
        if (r.device !== deviceId) throw new Error(tr('ui.folderChips.deviceChanged'));
        return shownFor(sessionId, deviceId, r);
      })
      : agentId ? getDeviceFolderDefaults(deviceId, agentId, projectId) : Promise.resolve([] as WorkFolder[]);
    read.then(
      (folders) => { if (seq.current === mine && keyRef.current === key) setLoaded({ key, status: 'ready', folders, error: '' }); },
      (e) => {
        if (seq.current === mine && keyRef.current === key) {
          setLoaded({ key, status: 'error', folders: [], error: errorMessage(e, tr('ui.folderChips.couldNotReadDeviceFolders', { name: deviceName })) });
        }
      },
    );
    // Re-read after each turn: an approved folder request changes the list there.
  }, [key, sessionId, deviceId, deviceName, agentId, projectId, busy, reload, shownFor]);

  const track = useCallback(<T,>(work: () => Promise<T>): Promise<T> => {
    const next = pending.current.then(work, work);
    pending.current = next.catch(() => {});
    return next;
  }, []);

  const source = useMemo<FolderSource | undefined>(() => {
    if (!deviceId) return undefined;
    const raw = deviceFolderSource(deviceId, deviceName);
    // A folder being checked is a change on its way: Send waits for it too.
    return { ...raw, check: (path: string) => track(() => raw.check(path)) };
  }, [deviceId, deviceName, track]);

  const draftFolders = !sessionId && key && draft?.key === key ? draft.folders : null;
  const current = loaded?.key === key ? loaded : null;
  const status: DeviceFoldersStatus = current?.status ?? 'loading';
  const folders = !deviceId ? null : draftFolders ?? current?.folders ?? [];

  const change = useCallback(async (next: WorkFolder[]) => {
    const k = keyRef.current;
    if (!k || !deviceId) return;
    if (!sessionId) { setDraft({ key: k, folders: next }); return; }
    const sid = sessionId;
    await track(async () => {
      seq.current += 1; // an older read answering after this save is dropped
      try {
        const r = await setDeviceChatFolders(sid, deviceId, next);
        if (r.device !== deviceId) throw new Error(tr('ui.folderChips.deviceChanged'));
        failedSave.current = null;
        const u = unconfirmed.current;
        if (u && u.sid === sid) unconfirmed.current = null;
        if (keyRef.current === k) setLoaded({ key: k, status: 'ready', folders: r.folders ?? r.defaults ?? [], error: '' });
      } catch (e) {
        failedSave.current = k;
        throw e;
      }
    });
  }, [sessionId, deviceId, track]);

  /** Before a message goes: wait for folder checks and saves. A new chat's
   * picks come back to send with it; ``false``: don't send (a save failed). */
  const beforeSend = useCallback(async (): Promise<false | { deviceFolders: WorkFolder[] | null }> => {
    const k = keyRef.current;
    if (!k || !deviceId) return { deviceFolders: null };
    await pending.current;
    if (keyRef.current !== k) return false; // the chat or device changed while waiting
    if (!sessionId) {
      const picked = draft?.key === k ? draft.folders : null;
      unconfirmed.current = picked ? { sid: null, device: deviceId, folders: picked } : null;
      return { deviceFolders: picked };
    }
    if (failedSave.current === k) return false;
    const u = unconfirmed.current;
    if (u && u.sid === sessionId && u.device === deviceId) {
      // The first message didn't reach the device: save its picks there first.
      try {
        await change(u.folders);
      } catch (e) {
        setLoaded({ key: k, status: 'error', folders: u.folders, error: errorMessage(e, tr('ui.folderChips.couldNotSaveDeviceFolders', { name: deviceName })) });
        return false;
      }
    }
    return { deviceFolders: null };
  }, [sessionId, deviceId, deviceName, draft, change]);

  /** A new chat or another agent: a draft's picks don't carry over. */
  const reset = useCallback(() => {
    setDraft(null);
    const u = unconfirmed.current;
    if (u && u.sid === null) unconfirmed.current = null;
  }, []);

  const retry = useCallback(() => setReload((n) => n + 1), []);

  return {
    source,
    folders,
    status,
    error: current?.status === 'error' ? current.error : '',
    retry,
    change,
    beforeSend,
    reset,
  };
}
