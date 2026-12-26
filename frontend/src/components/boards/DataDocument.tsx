import { useCallback, useEffect, useRef, useState } from 'react';
import { api, errorMessage } from '@/lib/api';
import { SheetEditor } from '@/components/boards/SheetEditor';
import { WhiteboardEditor } from '@/components/boards/WhiteboardEditor';
import { tr } from '@/lib/i18n';

interface DataDocumentProps {
  pageId: string;
  format: 'sheet' | 'whiteboard';
  /** The newest version the server has (the viewer polls it). */
  latest: number;
  /** The newest head version ID the server has (detects same-number sync head swaps). */
  latestVersionId?: string;
  onSaved?: () => void;
}

/** A sheet or whiteboard someone can edit. Loads the newest copy and loads
 *  it again when an agent publishes a new version or sync replaces the head,
 *  unless the person is in the middle of their own changes (then saving tells
 *  them to reload). */
export function DataDocument({ pageId, format, latest, latestVersionId = '', onSaved }: DataDocumentProps) {
  const [doc, setDoc] = useState<{ version: number; versionId: string; source: string; key: number } | null>(null);
  const [error, setError] = useState('');
  /** Versions this editor saved itself: no need to reload for those. */
  const mine = useRef(0);
  const seenVersionIds = useRef<Set<string>>(new Set());
  const triedLatestVersionId = useRef('');
  const busy = useRef(false);
  const [dirty, setDirty] = useState(false);

  const load = useCallback(async () => {
    if (busy.current) return;
    busy.current = true;
    try {
      const { data } = await api.get<{ source: string; version: number; version_id?: string }>(`/artifact-pages/${pageId}/source`);
      mine.current = data.version;
      const loadedVid = data.version_id || '';
      if (loadedVid) seenVersionIds.current.add(loadedVid);
      setDirty(false);
      setDoc((d) => ({ version: data.version, versionId: loadedVid, source: data.source, key: (d?.key ?? 0) + 1 }));
      setError('');
    } catch (e) {
      setError(errorMessage(e, tr('ui.boards.dataDocument.couldNotOpenIt')));
    } finally {
      busy.current = false;
    }
  }, [pageId]);

  useEffect(() => {
    mine.current = 0;
    seenVersionIds.current.clear();
    triedLatestVersionId.current = '';
    setDoc(null);
    void load();
  }, [load]);

  // Someone else (an agent or a synced peer) published a newer version or swapped the head.
  useEffect(() => {
    if (!doc || dirty) return;
    const versionAdvanced = latest > mine.current;
    const headSwapped = Boolean(
      latestVersionId
      && seenVersionIds.current.size > 0
      && !seenVersionIds.current.has(latestVersionId)
      && triedLatestVersionId.current !== latestVersionId,
    );
    if (versionAdvanced || headSwapped) {
      if (headSwapped) triedLatestVersionId.current = latestVersionId;
      void load();
    }
  }, [latest, latestVersionId, doc, dirty, load]);

  const saved = (version: number, more: boolean, versionId?: string) => {
    mine.current = Math.max(mine.current, version);
    if (versionId) seenVersionIds.current.add(versionId);
    if (!more) setDirty(false);
    onSaved?.();
  };

  if (error && !doc) return <p role="alert" className="p-4 text-[13px] text-danger-ink">{error}</p>;
  if (!doc) return <div role="status" className="flex h-full items-center justify-center font-mono text-[12px] text-fg-dim">{tr('ui.boards.dataDocument.loading')}</div>;
  const props = {
    pageId, version: doc.version, versionId: doc.versionId, source: doc.source,
    onSaved: saved, onReload: () => void load(), onChange: () => setDirty(true),
  };
  return format === 'sheet' ? <SheetEditor key={doc.key} {...props} /> : <WhiteboardEditor key={doc.key} {...props} />;
}
