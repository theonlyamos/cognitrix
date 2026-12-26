import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from 'react';
import { Link, useNavigate } from 'react-router-dom';
import { AppWindow, AudioLines, BookOpen, Download, FileText, Image as ImageIcon, LayoutPanelTop, MessageCircle, Pin, Plus, Search, Shapes, Table2, Video, X, type LucideIcon } from 'lucide-react';
import { ArtifactPreview } from '@/components/ArtifactPreview';
import { FileCard as DeliveredCard, SyncAvailabilityBar } from '@/components/files/FileCards';
import type { ProducedFileDetails } from '@/lib/producedFiles';
import { useLiveRefresh } from '@/lib/useLiveRefresh';
import { AccessBadge, LiveBadge } from '@/components/artifacts/ArtifactViewer';
import { EmptyState, ErrorState, LoadingState, PageHeader } from '@/components/list-ui';
import { AppTile } from '@/components/hosted-apps/AppTile';
import type { AppList, AppSummary } from '@/lib/hostedApps';
import type { KnowledgeCollection } from '@/pages/Knowledge';
import { api, errorMessage } from '@/lib/api';
import {
  ago, frameSrc, parseStamp, pinArtifactPageOffline, sizeLabel,
  type ArtifactList, type FileItem, type ImageItem, type PageDetail, type PageSummary, type SyncAvailability,
} from '@/lib/artifactPages';
import { cn } from '@/lib/utils';
import { tr } from '@/lib/i18n';

type Filter = 'all' | 'apps' | 'pages' | 'pinned' | 'live' | 'shared' | 'public' | 'media' | 'documents' | 'boards' | 'sheets' | 'whiteboards';
type Item =
  | { kind: 'page'; key: string; when: number; page: PageSummary }
  | { kind: 'image'; key: string; when: number; image: ImageItem }
  | { kind: 'file'; key: string; when: number; file: FileItem }
  | { kind: 'delivered'; key: string; when: number; delivered: ProducedFileDetails }
  | { kind: 'app'; key: string; when: number; app: AppSummary }
  | { kind: 'knowledge'; key: string; when: number; collection: KnowledgeCollection };

/** What one thing in the Library is, shown on its card in the All tab. */
type TagKind = 'app' | 'page' | 'sheet' | 'whiteboard' | 'image' | 'video' | 'audio' | 'document' | 'file' | 'knowledge';
const TAGS: Record<TagKind, { icon: LucideIcon; label: () => string }> = {
  app: { icon: AppWindow, label: () => tr('ui.artifacts.kindApp') },
  page: { icon: LayoutPanelTop, label: () => tr('ui.artifacts.kindPage') },
  sheet: { icon: Table2, label: () => tr('ui.artifacts.kindSheet') },
  whiteboard: { icon: Shapes, label: () => tr('ui.artifacts.kindWhiteboard') },
  image: { icon: ImageIcon, label: () => tr('ui.artifacts.kindImage') },
  video: { icon: Video, label: () => tr('ui.artifacts.kindVideo') },
  audio: { icon: AudioLines, label: () => tr('ui.artifacts.kindAudio') },
  document: { icon: FileText, label: () => tr('ui.artifacts.kindDocument') },
  file: { icon: Download, label: () => tr('ui.artifacts.kindFile') },
  knowledge: { icon: BookOpen, label: () => tr('ui.artifacts.kindKnowledge') },
};
function KindTag({ kind }: { kind: TagKind }) {
  const { icon: Icon, label } = TAGS[kind];
  return (
    <span data-testid="kind-tag" className="inline-flex w-fit items-center gap-1 rounded border border-line px-1.5 py-px font-mono text-[10px] uppercase tracking-wide text-fg-dim">
      <Icon size={10} aria-hidden />{label()}
    </span>
  );
}
const pageTag = (page: PageSummary): TagKind => page.format === 'sheet' ? 'sheet' : page.format === 'whiteboard' ? 'whiteboard' : 'page';

const FILTERS: { id: Filter; label: string }[] = [
  { id: 'all', get label() { return tr('ui.artifacts.all'); } },
  { id: 'apps', get label() { return tr('ui.artifacts.apps'); } },
  { id: 'pages', get label() { return tr('ui.artifacts.pages'); } },
  { id: 'boards', get label() { return tr('ui.artifacts.sheetsBoards'); } },
  { id: 'sheets', get label() { return tr('ui.artifacts.sheets'); } },
  { id: 'whiteboards', get label() { return tr('ui.artifacts.whiteboards'); } },
  { id: 'media', get label() { return tr('ui.artifacts.media'); } },
  { id: 'documents', get label() { return tr('ui.artifacts.documents'); } },
  { id: 'pinned', get label() { return tr('ui.artifacts.pinned'); } },
  { id: 'live', get label() { return tr('ui.artifacts.live'); } },
  { id: 'shared', get label() { return tr('ui.artifacts.sharedWithMe'); } },
  { id: 'public', get label() { return tr('ui.artifacts.public'); } },
];

const PAGEABLE = ['text/markdown', 'text/plain', 'text/html'];
const READABLE = /^(text\/|application\/(json|xml)$)/;
const when = (stamp: string) => parseStamp(stamp)?.getTime() ?? 0;
/** Sheets and whiteboards people edit, as opposed to pages they look at. */
export const isDataPage = (page: PageSummary) => page.format === 'sheet' || page.format === 'whiteboard';
const card = 'flex min-w-0 flex-col rounded-[12px] border border-line bg-panel transition-colors';
const smallButton = 'inline-flex h-8 items-center gap-1 rounded-md border border-line px-2 text-[12px] hover:bg-panel-2 disabled:opacity-50';

/** True once the element has scrolled near the screen, so a list only loads the previews people can see. */
function useSeen<T extends Element>() {
  const ref = useRef<T>(null);
  const [seen, setSeen] = useState(false);
  useEffect(() => {
    const el = ref.current;
    if (!el || seen || typeof IntersectionObserver === 'undefined') return;
    const observer = new IntersectionObserver((entries) => {
      if (entries.some((entry) => entry.isIntersecting)) setSeen(true);
    }, { rootMargin: '200px' });
    observer.observe(el);
    return () => observer.disconnect();
  }, [seen]);
  return [ref, seen] as const;
}

/** A small live picture of a page: the page itself, drawn at a quarter size.
 *  It cannot be clicked or typed into, and has none of the page's powers. */
function PageThumb({ page, fallback, skip }: { page: PageSummary; fallback: ReactNode; skip?: boolean }) {
  const [ref, seen] = useSeen<HTMLDivElement>();
  const [url, setUrl] = useState('');
  const [shown, setShown] = useState(false);
  useEffect(() => {
    if (skip) {
      setUrl('');
      setShown(false);
      return;
    }
    if (!seen) return;
    let live = true;
    api.get<{ url: string }>(`/artifact-pages/${page.id}/frame`)
      .then(({ data }) => { if (live && data?.url) setUrl(data.url); })
      .catch(() => { /* the icon stays */ });
    return () => { live = false; };
  }, [seen, skip, page.id, page.viewer_version]);
  return (
    <div ref={ref} className="absolute inset-0 overflow-hidden rounded-t-[12px]">
      {!shown && <div className="flex h-full items-center justify-center">{fallback}</div>}
      {url && (
        <iframe
          src={frameSrc(url)}
          title=""
          aria-hidden
          tabIndex={-1}
          loading="lazy"
          sandbox="allow-scripts"
          referrerPolicy="no-referrer"
          onLoad={() => setShown(true)}
          data-testid="page-thumbnail"
          className={cn('pointer-events-none absolute left-0 top-0 h-[400%] w-[400%] origin-top-left scale-[0.25] border-0 bg-panel', !shown && 'opacity-0')}
        />
      )}
    </div>
  );
}

const THUMB_TEXT_BYTES = 200_000;

/** The first lines of a text document, small, in place of a generic icon. */
function FileThumb({ file, fallback }: { file: FileItem; fallback: ReactNode }) {
  const [ref, seen] = useSeen<HTMLDivElement>();
  const [text, setText] = useState('');
  const readable = READABLE.test(file.mime_type) && file.size_bytes <= THUMB_TEXT_BYTES;
  useEffect(() => {
    if (!seen || !readable) return;
    let live = true;
    api.get(`/artifact-pages/files/${file.id}`, { responseType: 'text', transformResponse: (v) => v })
      .then(({ data }) => { if (live) setText(String(data ?? '').slice(0, 1200)); })
      .catch(() => { /* the icon stays */ });
    return () => { live = false; };
  }, [seen, readable, file.id, file.updated]);
  return (
    <div ref={ref} className="absolute inset-0 overflow-hidden rounded-t-[12px]">
      {text.trim() ? (
        <pre aria-hidden data-testid="file-thumbnail" className="h-full overflow-hidden whitespace-pre-wrap break-words bg-panel px-3 py-2.5 font-mono text-[7.5px] leading-[1.45] text-fg-dim">{text}</pre>
      ) : (
        <div className="flex h-full items-center justify-center">{fallback}</div>
      )}
    </div>
  );
}

function PageCard({ page, tagged }: { page: PageSummary; tagged?: boolean }) {
  const [availability, setAvailability] = useState<SyncAvailability | undefined>(page.availability);
  const [pinnedOffline, setPinnedOffline] = useState<boolean>(Boolean(page.pinned_offline ?? page.availability?.pinned_offline));
  const [pinning, setPinning] = useState(false);
  const [resuming, setResuming] = useState(false);
  const [refreshing, setRefreshing] = useState(false);
  const [syncError, setSyncError] = useState('');
  const aliveRef = useRef(true);
  const refreshingRef = useRef(false);
  const pageIdRef = useRef(page.id);
  pageIdRef.current = page.id;

  useEffect(() => {
    aliveRef.current = true;
    return () => { aliveRef.current = false; };
  }, []);

  useEffect(() => {
    setAvailability(page.availability);
    setPinnedOffline(Boolean(page.pinned_offline ?? page.availability?.pinned_offline));
  }, [page.id, page.availability, page.pinned_offline]);

  const isRemoteOffline = availability?.state === 'remote_offline';

  const refreshAvailability = useCallback(async (silent = false) => {
    if (refreshingRef.current) return;
    const targetId = page.id;
    refreshingRef.current = true;
    if (!silent) {
      setRefreshing(true);
      setSyncError('');
    }
    try {
      const { data } = await api.get<PageDetail>(`/artifact-pages/${targetId}`);
      if (!aliveRef.current || pageIdRef.current !== targetId) return;
      if (data.availability) setAvailability(data.availability);
      if (data.pinned_offline !== undefined) setPinnedOffline(Boolean(data.pinned_offline));
    } catch (e) {
      if (aliveRef.current && pageIdRef.current === targetId && !silent) setSyncError(errorMessage(e, tr('ui.sync.resumeFailed')));
    } finally {
      refreshingRef.current = false;
      if (aliveRef.current && !silent) setRefreshing(false);
    }
  }, [page.id]);

  useEffect(() => {
    if (availability?.state !== 'remote_offline' && availability?.state !== 'fetching') return;
    const onReconnect = () => {
      if (document.hidden) return;
      void refreshAvailability(true);
    };
    window.addEventListener('online', onReconnect);
    window.addEventListener('focus', onReconnect);
    document.addEventListener('visibilitychange', onReconnect);
    return () => {
      window.removeEventListener('online', onReconnect);
      window.removeEventListener('focus', onReconnect);
      document.removeEventListener('visibilitychange', onReconnect);
    };
  }, [availability?.state, refreshAvailability]);

  const togglePinOffline = async () => {
    setPinning(true);
    setSyncError('');
    try {
      const res = await pinArtifactPageOffline(page.id, !pinnedOffline);
      setPinnedOffline(res.pinned_offline);
      setAvailability(res.availability);
    } catch (e) {
      setSyncError(errorMessage(e, tr('ui.sync.pinOfflineFailed')));
    } finally {
      setPinning(false);
    }
  };

  const resume = async () => {
    setResuming(true);
    setSyncError('');
    try {
      await api.get(`/artifact-pages/${page.id}/source`);
      const { data } = await api.get<PageDetail>(`/artifact-pages/${page.id}`);
      if (data.availability) setAvailability(data.availability);
      if (data.pinned_offline !== undefined) setPinnedOffline(Boolean(data.pinned_offline));
    } catch (e) {
      setSyncError(errorMessage(e, tr('ui.sync.resumeFailed')));
    } finally {
      setResuming(false);
    }
  };

  const body = (
    <>
      <div className="relative h-36 rounded-t-[12px] border-b border-line bg-panel-2">
        <PageThumb page={page} skip={Boolean(availability && availability.state !== 'available_offline')} fallback={page.format === 'sheet' ? <Table2 size={30} className="text-fg-dim/60" aria-label={tr('ui.artifacts.sheet')} />
          : page.format === 'whiteboard' ? <Shapes size={30} className="text-fg-dim/60" aria-label={tr('ui.artifacts.whiteboard')} />
          : <LayoutPanelTop size={30} className="text-fg-dim/60" aria-hidden />} />
        <span className="absolute left-2.5 top-2.5 flex items-center gap-1.5">
          {page.live && <LiveBadge />}
          {page.pinned && <span className="inline-flex items-center gap-1 rounded-md bg-panel px-1.5 py-0.5 font-mono text-[10.5px] text-fg-dim"><Pin size={10} />{tr('ui.artifacts.pinned')}</span>}
        </span>
        <span className="absolute bottom-2.5 right-2.5 rounded-md bg-panel px-1.5 py-0.5 font-mono text-[10.5px] text-fg-dim">v{page.viewer_version}</span>
      </div>
      <div className="flex min-w-0 flex-col gap-1.5 p-3">
        {tagged && <KindTag kind={pageTag(page)} />}
        <h3 className={cn('truncate text-[14px] font-semibold', !isRemoteOffline && 'group-hover:text-accent-ink')} title={page.title}>{page.title}</h3>
        <p className="truncate font-mono text-[11px] text-fg-dim">
          {page.role === 'owner' ? (page.agent?.name ? tr('ui.artifacts.byName', { name: page.agent.name }) : page.format === 'sheet' ? tr('ui.artifacts.sheet_542e') : page.format === 'whiteboard' ? tr('ui.artifacts.whiteboard_d70e') : tr('ui.artifacts.page')) : tr('ui.artifacts.sharedByName', { name: page.owner.name })} · {ago(page.updated)}
        </p>
        <div className="flex items-center gap-2">
          <AccessBadge access={page.access} />
          {page.open_comments > 0 && (
            <span className="inline-flex items-center gap-1 font-mono text-[10.5px] text-fg-dim"><MessageCircle size={11} />{page.open_comments}</span>
          )}
        </div>
      </div>
    </>
  );

  return (
    <div className={cn(card, 'group', isRemoteOffline ? 'opacity-75' : 'hover:border-fg-dim')}>
      {isRemoteOffline ? (
        <div aria-disabled="true" className="flex min-w-0 flex-1 cursor-not-allowed flex-col">{body}</div>
      ) : (
        <Link to={`/artifacts/${page.id}`} className="flex min-w-0 flex-1 flex-col">{body}</Link>
      )}
      {availability && (
        <SyncAvailabilityBar
          availability={availability}
          pinnedOffline={pinnedOffline}
          pinning={pinning}
          resuming={resuming}
          refreshing={refreshing}
          onTogglePin={page.role === 'owner' ? () => { void togglePinOffline(); } : undefined}
          onResume={() => { void resume(); }}
          onRefresh={() => { void refreshAvailability(false); }}
          className="px-3 py-2"
        />
      )}
      {syncError && <p role="alert" className="px-3 pb-2 text-[11.5px] text-danger-ink">{syncError}</p>}
    </div>
  );
}

function ImageCard({ image, tagged }: { image: ImageItem; tagged?: boolean }) {
  return (
    <div className={card}>
      <div className="min-w-0 overflow-hidden rounded-t-[12px] border-b border-line bg-panel-2 p-2 [&_img]:max-h-40 [&_img]:w-full [&_img]:object-contain">
        <ArtifactPreview sourcePath={image.source_path}
          artifact={{ id: image.id, mime_type: image.mime_type, origin: 'generated', filename: undefined, width: image.width ?? undefined, height: image.height ?? undefined }} />
      </div>
      <div className="flex min-w-0 flex-col gap-1 p-3">
        {tagged && <KindTag kind="image" />}
        <h3 className="line-clamp-2 text-[13px] font-medium" title={image.title}>{image.title}</h3>
        <p className="truncate font-mono text-[11px] text-fg-dim">
          {tr('ui.artifacts.image')}{image.agent?.name ? tr('ui.artifacts.byName_0543', { name: image.agent.name }) : ''} · {ago(image.created)}
        </p>
      </div>
    </div>
  );
}

function FileCard({ file, onOpen, onChanged, tagged, removable = true }: {
  file: FileItem; onOpen: (file: FileItem) => void; onChanged: () => void; tagged?: boolean;
  /** Remove takes it off every list (not only a project's), so a project's Library leaves it out. */
  removable?: boolean;
}) {
  const navigate = useNavigate();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const run = async (work: () => Promise<void>) => {
    setBusy(true);
    setError('');
    try { await work(); } catch (e) { setError(errorMessage(e, tr('ui.artifacts.thatDidNotWork'))); } finally { setBusy(false); }
  };
  const download = () => run(async () => {
    const { data } = await api.get(`/artifact-pages/files/${file.id}`, { params: { download: true }, responseType: 'blob' });
    const href = URL.createObjectURL(data as Blob);
    const link = document.createElement('a');
    link.href = href;
    link.download = file.title;
    link.click();
    window.setTimeout(() => URL.revokeObjectURL(href), 1000);
  });
  const extension = file.title.includes('.') ? file.title.split('.').pop()!.toUpperCase().slice(0, 5) : 'FILE';
  return (
    <div className={card}>
      <div className="relative h-36 rounded-t-[12px] border-b border-line bg-panel-2">
        <FileThumb file={file} fallback={<FileText size={30} className="text-fg-dim/60" aria-hidden />} />
        <span className="absolute bottom-2.5 right-2.5 rounded-md bg-panel px-1.5 py-0.5 font-mono text-[10.5px] text-fg-dim">{extension}</span>
      </div>
      <div className="flex min-w-0 flex-col gap-1.5 p-3">
        {tagged && <KindTag kind="document" />}
        <h3 className="truncate text-[14px] font-semibold" title={file.path}>{file.title}</h3>
        <p className="truncate font-mono text-[11px] text-fg-dim">
          {sizeLabel(file.size_bytes)}{file.agent?.name ? tr('ui.artifacts.byName_0543', { name: file.agent.name }) : ''} · {ago(file.updated)}
        </p>
        <div className="mt-1 flex flex-wrap items-center gap-1.5">
          {READABLE.test(file.mime_type) && <button type="button" className={smallButton} disabled={busy} onClick={() => onOpen(file)}>{tr('ui.artifacts.open')}</button>}
          <button type="button" className={smallButton} disabled={busy} onClick={() => void download()} aria-label={tr('ui.artifacts.downloadTitle', { title: file.title })}><Download size={13} /></button>
          {PAGEABLE.includes(file.mime_type) && (
            <button type="button" className={smallButton} disabled={busy} title={tr('ui.artifacts.makeAPageYouCan')}
              onClick={() => void run(async () => {
                const { data } = await api.post<{ id: string }>(`/artifact-pages/files/${file.id}/publish`, {});
                navigate(`/artifacts/${data.id}`);
              })}>
              {tr('ui.artifacts.makeAPage')}
            </button>
          )}
          {removable && (
            <button type="button" className={cn(smallButton, 'ml-auto border-transparent text-fg-dim')} disabled={busy} title={tr('ui.artifacts.takeItOffThisList')}
              onClick={() => void run(async () => { await api.delete(`/artifact-pages/files/${file.id}`); onChanged(); })}>
              {tr('ui.artifacts.remove')}
            </button>
          )}
        </div>
        {error && <p role="alert" className="text-[12px] text-danger-ink">{error}</p>}
      </div>
    </div>
  );
}

/** A knowledge collection in the All tab; it opens the Knowledge tab. */
function KnowledgeCard({ collection }: { collection: KnowledgeCollection }) {
  const count = collection.documents.length;
  return (
    <Link to="/apps?tab=knowledge" className={cn(card, 'group hover:border-fg-dim')}>
      <div className="relative flex h-36 items-center justify-center rounded-t-[12px] border-b border-line bg-panel-2">
        <BookOpen size={30} className="text-fg-dim/60" aria-hidden />
      </div>
      <div className="flex min-w-0 flex-col gap-1.5 p-3">
        <KindTag kind="knowledge" />
        <h3 className="truncate text-[14px] font-semibold group-hover:text-accent-ink" title={collection.name}>{collection.name}</h3>
        <p className="truncate font-mono text-[11px] text-fg-dim">
          {count === 1 ? tr('ui.artifacts.oneSource') : tr('ui.artifacts.countSources', { count })}{collection.created ? ` · ${ago(collection.created)}` : ''}
        </p>
        {collection.description && <p className="line-clamp-2 text-[12px] text-fg-dim">{collection.description}</p>}
      </div>
    </Link>
  );
}

function FileReader({ file, onClose }: { file: FileItem; onClose: () => void }) {
  const [text, setText] = useState<string | null>(null);
  const [error, setError] = useState('');
  useEffect(() => {
    let live = true;
    api.get(`/artifact-pages/files/${file.id}`, { responseType: 'text', transformResponse: (v) => v })
      .then(({ data }) => { if (live) setText(String(data)); })
      .catch((e) => { if (live) setError(errorMessage(e, tr('ui.artifacts.couldNotOpenThatFile'))); });
    const onKey = (event: KeyboardEvent) => { if (event.key === 'Escape') onClose(); };
    window.addEventListener('keydown', onKey);
    return () => { live = false; window.removeEventListener('keydown', onKey); };
  }, [file.id, onClose]);
  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/50 p-0 md:p-8" onMouseDown={(e) => { if (e.target === e.currentTarget) onClose(); }}>
      <div role="dialog" aria-modal="true" aria-label={file.title} className="flex h-full w-full max-w-4xl flex-col overflow-hidden border-line bg-panel md:h-auto md:max-h-full md:rounded-[12px] md:border">
        <header className="flex h-12 flex-none items-center gap-2 border-b border-line px-3">
          <FileText size={15} className="text-fg-dim" aria-hidden />
          <h2 className="min-w-0 flex-1 truncate text-[14px] font-semibold">{file.title}</h2>
          <button type="button" onClick={onClose} aria-label={tr('ui.artifacts.close')} autoFocus className="grid h-9 w-9 place-items-center rounded-md text-fg-dim hover:bg-panel-2 hover:text-fg"><X size={16} /></button>
        </header>
        {error ? <p role="alert" className="p-4 text-[13px] text-danger-ink">{error}</p> : (
          <pre className="min-h-40 flex-1 overflow-auto whitespace-pre-wrap break-words p-4 font-mono text-[12.5px] leading-relaxed">{text ?? 'loading…'}</pre>
        )}
        <footer className="flex-none truncate border-t border-line px-3 py-2 font-mono text-[11px] text-fg-dim">{file.path}</footer>
      </div>
    </div>
  );
}

/** Start a blank sheet or whiteboard and open it. */
export function NewDocumentButtons() {
  const navigate = useNavigate();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const start = async (format: 'sheet' | 'whiteboard') => {
    setBusy(true);
    setError('');
    try {
      const { data } = await api.post<{ id: string }>('/artifact-pages', { format });
      navigate(`/artifacts/${data.id}`);
    } catch (e) {
      setError(errorMessage(e, tr('ui.artifacts.couldNotStartIt')));
      setBusy(false);
    }
  };
  return (
    <div className="flex flex-wrap items-center gap-2">
      <button type="button" disabled={busy} onClick={() => void start('sheet')}
        className="inline-flex h-9 items-center gap-1.5 rounded-md bg-accent px-3 text-[13px] font-semibold text-accent-foreground disabled:opacity-60 md:h-8">
        <Plus size={14} aria-hidden /><Table2 size={14} aria-hidden />{' '}{tr('ui.artifacts.newSheet')}
      </button>
      <button type="button" disabled={busy} onClick={() => void start('whiteboard')}
        className="inline-flex h-9 items-center gap-1.5 rounded-md border border-line bg-panel px-3 text-[13px] font-medium hover:bg-panel-2 disabled:opacity-60 md:h-8">
        <Plus size={14} aria-hidden /><Shapes size={14} aria-hidden />{' '}{tr('ui.artifacts.newWhiteboard')}
      </button>
      {error && <p role="alert" className="w-full text-[12px] text-danger-ink">{error}</p>}
    </div>
  );
}

/** Whether a delivered file belongs in the Media tab (images, videos, audio). */
export const isMediaDelivered = (file: Pick<ProducedFileDetails, 'kind' | 'mime_type'>): boolean =>
  file.kind === 'image' || file.kind === 'video' || file.kind === 'audio' || /^(image|video|audio)\//.test(file.mime_type);

const deliveredTag = (file: Pick<ProducedFileDetails, 'kind' | 'mime_type'>): TagKind => {
  if (file.kind === 'image' || file.mime_type.startsWith('image/')) return 'image';
  if (file.kind === 'video' || file.mime_type.startsWith('video/')) return 'video';
  if (file.kind === 'audio' || file.mime_type.startsWith('audio/')) return 'audio';
  return 'file';
};

/** Which slice a tab of the Apps page shows. */
export type ArtifactKind = 'all' | 'pages' | 'boards' | 'media' | 'documents' | 'shared';
const KIND_FILTERS: Record<ArtifactKind, Filter[]> = {
  all: ['all'],
  pages: ['pages', 'pinned', 'live', 'public'],
  boards: ['boards', 'sheets', 'whiteboards'],
  media: ['media'],
  documents: ['documents'],
  shared: ['shared'],
};
const KIND_EMPTY: Record<ArtifactKind, string> = {
  get all() { return tr('ui.artifacts.everythingYourAgentsMake'); },
  pages: 'Pages agents publish beside a chat (reports, dashboards, checklists) show up here.',
  boards: 'Spreadsheets and whiteboards you and your agents both edit. Start one here, or ask an agent for a budget, tracker or diagram.',
  get media() { return tr('ui.artifacts.mediaEmpty'); },
  documents: 'Documents agents write in your chats show up here.',
  shared: 'Pages other people share with you show up here.',
};

/** A file an agent delivered (Share File): the chat's own file card, with the kind tag. */
function DeliveredItem({ file }: { file: ProducedFileDetails }) {
  return (
    <div className="flex min-w-0 flex-col gap-1.5">
      <DeliveredCard file={file} />
      <span className="px-1"><KindTag kind={deliveredTag(file)} /></span>
    </div>
  );
}

/** The filters a project's Library offers (shown only when it has some of that kind). */
const PROJECT_FILTERS: Filter[] = ['all', 'apps', 'pages', 'sheets', 'whiteboards', 'media', 'documents'];

/** Everything agents made: published pages, generated images and written
 *  documents. On its own it's the old Artifacts page; ``kind`` shows one
 *  slice of it inside a tab of the Apps page; ``projectId`` shows a project's
 *  Library: everything made in that project's chats and tasks, apps included. */
export default function Artifacts({ kind, projectId, projectEmptyAction }: {
  kind?: ArtifactKind; projectId?: string; projectEmptyAction?: ReactNode;
} = {}) {
  const [data, setData] = useState<ArtifactList | null>(null);
  const [error, setError] = useState('');
  const [filter, setFilter] = useState<Filter>(kind ? KIND_FILTERS[kind][0] : 'all');
  useEffect(() => { if (kind) setFilter(KIND_FILTERS[kind][0]); }, [kind]);
  const inProject = Boolean(projectId);
  const [query, setQuery] = useState('');
  const [reading, setReading] = useState<FileItem | null>(null);

  const [apps, setApps] = useState<AppSummary[]>([]);
  const [collections, setCollections] = useState<KnowledgeCollection[]>([]);
  const everything = kind === 'all' || inProject;

  const [appsFailed, setAppsFailed] = useState(false);
  const loading = useRef<Promise<void> | null>(null);
  const load = () => {
    // One request at a time: a refresh while one is running waits for it.
    if (loading.current) return loading.current;
    const run = (async () => {
      try {
        // The All tab also lists apps and knowledge; either failing just leaves it out (with a notice).
        // A project's Library lists what its chats and tasks made, apps included.
        let failedApps = false;
        const [{ data: list }, allApps] = await Promise.all([
          api.get<ArtifactList>('/artifact-pages', { params: projectId ? { project_id: projectId } : undefined }),
          everything ? api.get<AppList>('/hosted-apps').then(({ data: d }) => d?.apps ?? [], () => { failedApps = true; return [] as AppSummary[]; }) : null,
          everything && !inProject ? api.get<KnowledgeCollection[]>('/knowledge').then(({ data: d }) => setCollections(Array.isArray(d) ? d : []), () => {}) : null,
        ]);
        // An engine too old to know projects answers with the whole account: never show that as the project's.
        if (projectId && list.project?.id !== projectId) {
          setError(tr('ui.artifacts.projectLibraryNeedsUpdate'));
          setData(null);
          return;
        }
        if (allApps) {
          const ids = new Set(list.project?.app_ids ?? []);
          setApps(inProject ? allApps.filter((a) => ids.has(a.id)) : allApps);
        }
        setAppsFailed(failedApps);
        setData(list);
        setError('');
      } catch (e) {
        setError(errorMessage(e, inProject ? tr('ui.artifacts.couldNotLoadProjectLibrary') : tr('ui.artifacts.couldNotLoadYourArtifacts')));
      } finally {
        loading.current = null;
      }
    })();
    loading.current = run;
    return run;
  };
  useEffect(() => { void load(); }, [projectId]); // eslint-disable-line react-hooks/exhaustive-deps
  // A project's Library follows what its chats make while it is open.
  useLiveRefresh(() => { if (inProject) void load(); });

  const delivered = data?.delivered ?? [];
  const mediaDeliveredCount = delivered.filter(isMediaDelivered).length;
  const docDeliveredCount = delivered.length - mediaDeliveredCount;

  // A project's Library offers a filter only for kinds it has.
  const filters = inProject ? FILTERS.filter((f) => PROJECT_FILTERS.includes(f.id) && (f.id === 'all' || !data || (
    f.id === 'apps' ? apps.length > 0
      : f.id === 'media' ? data.images.length + mediaDeliveredCount > 0
      : f.id === 'documents' ? data.files.length + docDeliveredCount > 0
      : f.id === 'sheets' ? data.pages.some((p) => p.format === 'sheet')
      : f.id === 'whiteboards' ? data.pages.some((p) => p.format === 'whiteboard')
      : data.pages.some((p) => !isDataPage(p)))))
    : kind ? FILTERS.filter((f) => KIND_FILTERS[kind].includes(f.id)) : FILTERS.filter((f) => !['sheets', 'whiteboards', 'apps'].includes(f.id));

  // The picked kind can disappear (its last item removed): show everything then.
  const shownFilter: Filter = inProject && !filters.some((f) => f.id === filter) ? 'all' : filter;

  const items = useMemo<Item[]>(() => {
    if (!data) return [];
    const all: Item[] = [
      ...data.pages.map((page): Item => ({ kind: 'page', key: `p${page.id}`, when: when(page.updated), page })),
      ...data.images.map((image): Item => ({ kind: 'image', key: `i${image.id}`, when: when(image.created), image })),
      ...data.files.map((file): Item => ({ kind: 'file', key: `f${file.id}`, when: when(file.updated), file })),
      ...(data.delivered ?? []).map((delivered): Item => ({ kind: 'delivered', key: `d${delivered.id}`, when: when(delivered.created), delivered })),
      ...apps.map((app): Item => ({ kind: 'app', key: `a${app.id}`, when: when(app.updated), app })),
      ...collections.map((collection): Item => ({ kind: 'knowledge', key: `k${collection.id}`, when: when(collection.created ?? ''), collection })),
    ];
    const needle = query.trim().toLowerCase();
    return all.filter((item) => {
      const title = item.kind === 'page' ? item.page.title : item.kind === 'image' ? item.image.title
        : item.kind === 'app' ? `${item.app.title} ${item.app.slug} ${item.app.description}`
        : item.kind === 'knowledge' ? `${item.collection.name} ${item.collection.description}`
        : item.kind === 'delivered' ? item.delivered.name : item.file.title;
      if (needle && !title.toLowerCase().includes(needle)) return false;
      switch (shownFilter) {
        case 'all': return true;
        case 'apps': return item.kind === 'app';
        case 'pages': return item.kind === 'page' && ((!kind && !inProject) || !isDataPage(item.page));
        case 'boards': return item.kind === 'page' && isDataPage(item.page);
        case 'sheets': return item.kind === 'page' && item.page.format === 'sheet';
        case 'whiteboards': return item.kind === 'page' && item.page.format === 'whiteboard';
        case 'media': return item.kind === 'image' || (item.kind === 'delivered' && isMediaDelivered(item.delivered));
        case 'documents': return item.kind === 'file' || (item.kind === 'delivered' && !isMediaDelivered(item.delivered));
        case 'pinned': return item.kind === 'page' && item.page.pinned;
        case 'live': return item.kind === 'page' && item.page.live;
        case 'shared': return item.kind === 'page' && item.page.role !== 'owner';
        case 'public': return item.kind === 'page' && item.page.access === 'public';
      }
    }).sort((a, b) => b.when - a.when);
  }, [data, apps, collections, shownFilter, query, kind, inProject]);

  const total = !data ? 0 : !kind || everything ? data.pages.length + data.images.length + data.files.length + delivered.length + apps.length + collections.length
    : kind === 'media' ? data.images.length + mediaDeliveredCount
    : kind === 'documents' ? data.files.length + docDeliveredCount
    : kind === 'shared' ? data.pages.filter((p) => p.role !== 'owner').length
    : kind === 'boards' ? data.pages.filter(isDataPage).length
    : data.pages.filter((p) => !isDataPage(p)).length;

  const emptyAction = inProject ? (projectEmptyAction ?? null)
    : kind === 'boards' ? <NewDocumentButtons /> : <Link to="/home" className="rounded-md bg-accent px-4 py-2 text-[13px] font-semibold text-accent-foreground">{tr('ui.artifacts.openAChat')}</Link>;

  return (
    <div className="flex h-full min-h-0 flex-col">
      {!kind && !inProject && <PageHeader title={tr('ui.artifacts.artifacts')} subtitle={tr('ui.artifacts.pagesImagesAndDocumentsYour')} />}
      {error && !data ? <ErrorState message={error} onRetry={() => void load()} /> : !data ? <LoadingState label={tr('ui.artifacts.loading')} />
        : total === 0 && appsFailed ? <ErrorState message={tr('ui.artifacts.appsDidNotLoad')} onRetry={() => void load()} /> : total === 0 ? (
        <EmptyState icon={<LayoutPanelTop size={20} />} title={tr('ui.artifacts.nothingHereYet')}
          desc={inProject ? tr('ui.artifacts.projectLibraryEmpty') : kind ? KIND_EMPTY[kind] : tr('ui.artifacts.askAnAgentToMake')}
          action={emptyAction} />
      ) : (
        <div className="min-h-0 flex-1 overflow-y-auto px-4 py-4 md:px-6">
          {appsFailed && (
            <div role="status" className="mb-3 flex items-center gap-3 rounded-md border border-line bg-panel px-3 py-2 text-[12.5px] text-fg-dim">
              <span className="flex-1">{tr('ui.artifacts.appsDidNotLoad')}</span>
              <button type="button" className={smallButton} onClick={() => void load()}>{tr('ui.artifacts.retry')}</button>
            </div>
          )}
          {/* Inside a project the pane is narrower than the screen (two menus beside it): the filters
              wrap and Search sits under them instead of being pushed out of view. */}
          <div className={cn('flex flex-col gap-3', !inProject && 'md:flex-row md:items-center')}>
            <div role="tablist" aria-label={tr('ui.artifacts.filterArtifacts')} className="-mx-4 flex min-w-0 flex-none gap-1.5 overflow-x-auto px-4 md:mx-0 md:flex-shrink md:flex-wrap md:px-0">
              {filters.length > 1 && filters.map((f) => (
                <button key={f.id} type="button" role="tab" aria-selected={shownFilter === f.id} onClick={() => setFilter(f.id)}
                  className={cn('h-9 flex-none whitespace-nowrap rounded-full border px-3 text-[12.5px] md:h-8',
                    shownFilter === f.id ? 'border-fg bg-fg text-bg' : 'border-line text-fg-dim hover:text-fg')}>
                  {f.label}
                </button>
              ))}
            </div>
            {kind === 'boards' && <div className="md:ml-auto"><NewDocumentButtons /></div>}
            <label className={cn('relative', inProject ? 'md:max-w-xs' : 'md:w-64', kind !== 'boards' && !inProject && 'md:ml-auto')}>
              <span className="sr-only">{tr('ui.artifacts.searchArtifacts')}</span>
              <Search size={14} className="pointer-events-none absolute left-2.5 top-1/2 -translate-y-1/2 text-fg-dim" aria-hidden />
              <input value={query} onChange={(e) => setQuery(e.target.value)} placeholder={tr('ui.artifacts.search')} type="search"
                className="h-10 w-full rounded-md border border-line bg-panel pl-8 pr-3 text-[13px] outline-none focus:border-fg-dim md:h-8" />
            </label>
          </div>
          {items.length === 0 ? (
            <p className="py-16 text-center text-[13px] text-fg-dim">{tr('ui.artifacts.nothingMatches')}</p>
          ) : (
            <div className="mt-4 grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-3 2xl:grid-cols-4">
              {items.map((item) => item.kind === 'page' ? <PageCard key={item.key} page={item.page} tagged={everything} />
                : item.kind === 'image' ? <ImageCard key={item.key} image={item.image} tagged={everything} />
                : item.kind === 'app' ? <AppTile key={item.key} app={item.app} tag={<KindTag kind="app" />} />
                : item.kind === 'knowledge' ? <KnowledgeCard key={item.key} collection={item.collection} />
                : item.kind === 'delivered' ? <DeliveredItem key={item.key} file={item.delivered} />
                : <FileCard key={item.key} file={item.file} onOpen={setReading} onChanged={() => void load()} tagged={everything} removable={!inProject} />)}
            </div>
          )}
        </div>
      )}
      {reading && <FileReader file={reading} onClose={() => setReading(null)} />}
    </div>
  );
}
