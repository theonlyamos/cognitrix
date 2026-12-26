import { useCallback, useEffect, useRef, useState, type ReactNode } from 'react';
import {
  Box, CheckCircle2, Cloud, CloudOff, Download, File, FileArchive, FileAudio, FileCode, FileImage, FileSpreadsheet,
  FileText, FileVideo, Loader2, Maximize2, Pause, Pin, Play, Presentation, RotateCcw, Type,
} from 'lucide-react';
import { errorMessage } from '@/lib/api';
import {
  downloadFile, fileMeta, fileSrc, fmtDuration, forgetDetails, getFile, loadDetails, pinProducedFileOffline, requestOpenFile,
  type FileKind, type ProducedFileDetails, type ProducedFileRef, type SyncAvailability,
} from '@/lib/producedFiles';
import { cn } from '@/lib/utils';
import { tr } from '@/lib/i18n';

function useDetails(id: string, enabled: boolean) {
  const [data, setData] = useState<ProducedFileDetails | null>(null);
  const [failed, setFailed] = useState(false);
  useEffect(() => {
    if (!enabled) return;
    let alive = true;
    loadDetails(id).then((d) => { if (alive) setData(d); }).catch(() => { if (alive) setFailed(true); });
    return () => { alive = false; };
  }, [id, enabled]);
  return { data, failed };
}

function useVisible<T extends Element>() {
  const ref = useRef<T>(null);
  const [visible, setVisible] = useState(false);
  useEffect(() => {
    const el = ref.current;
    if (!el || visible) return;
    if (typeof IntersectionObserver === 'undefined') { setVisible(true); return; }
    const io = new IntersectionObserver((entries) => {
      if (entries.some((e) => e.isIntersecting)) { setVisible(true); io.disconnect(); }
    }, { rootMargin: '300px 0px' });
    io.observe(el);
    return () => io.disconnect();
  }, [visible]);
  return { ref, visible };
}

export function KindIcon({ kind, size = 18 }: { kind: FileKind; size?: number }) {
  const props = { size, 'aria-hidden': true } as const;
  switch (kind) {
    case 'image': return <FileImage {...props} />;
    case 'video': return <FileVideo {...props} />;
    case 'audio': return <FileAudio {...props} />;
    case 'pdf': case 'doc': case 'text': return <FileText {...props} />;
    case 'slides': return <Presentation {...props} />;
    case 'sheet': return <FileSpreadsheet {...props} />;
    case 'archive': return <FileArchive {...props} />;
    case 'code': case 'html': case 'data': return <FileCode {...props} />;
    case 'model': return <Box {...props} />;
    case 'font': return <Type {...props} />;
    default: return <File {...props} />;
  }
}

const kindTone: Partial<Record<FileKind, string>> = {
  pdf: 'text-danger-ink', sheet: 'text-ok', slides: 'text-warn-ink', doc: 'text-accent-ink',
};

function open(file: ProducedFileRef, url?: string) {
  if (requestOpenFile(file.id)) return;
  if (url) window.open(fileSrc(url), '_blank', 'noopener');
}

function Frame({ children, className }: { children: ReactNode; className?: string }) {
  return <div className={cn('relative grid aspect-video w-full place-items-center overflow-hidden bg-panel-2', className)}>{children}</div>;
}

function Placeholder({ file }: { file: ProducedFileRef }) {
  return (
    <Frame>
      <span className={cn('grid h-12 w-12 place-items-center rounded-xl border border-line bg-panel text-fg-dim', kindTone[file.kind])}>
        <KindIcon kind={file.kind} size={22} />
      </span>
    </Frame>
  );
}

function ImagePreview({ file, d }: { file: ProducedFileRef; d: ProducedFileDetails | null }) {
  const src = d?.thumb_url || (file.mime_type === 'image/svg+xml' ? d?.url : undefined);
  if (!src) return <Placeholder file={file} />;
  return (
    <Frame>
      <img src={fileSrc(src)} alt={file.name} loading="lazy" className="h-full w-full object-contain" />
    </Frame>
  );
}

function VideoPreview({ file, d, disabled }: { file: ProducedFileRef; d: ProducedFileDetails | null; disabled?: boolean }) {
  const [playing, setPlaying] = useState(false);
  const duration = fmtDuration(file.info?.duration);
  if (playing && d?.url && !disabled) {
    return (
      <Frame className="bg-black">
        <video src={fileSrc(d.url)} poster={d.thumb_url ? fileSrc(d.thumb_url) : undefined} controls autoPlay playsInline
          className="h-full w-full" onClick={(e) => e.stopPropagation()} />
      </Frame>
    );
  }
  return (
    <Frame className="bg-black">
      {d?.thumb_url && <img src={fileSrc(d.thumb_url)} alt="" loading="lazy" className="absolute inset-0 h-full w-full object-contain" />}
      <button
        type="button"
        disabled={disabled}
        onClick={(e) => {
          e.stopPropagation();
          if (disabled) return;
          if (d?.url) setPlaying(true);
          else open(file);
        }}
        aria-label={tr('ui.producedFiles.playName', { name: file.name })}
        className={cn(
          'relative grid h-12 w-12 place-items-center rounded-full bg-white/20 text-white backdrop-blur transition-colors',
          disabled ? 'cursor-not-allowed opacity-45' : 'hover:bg-white/30',
        )}
      >
        <Play size={20} aria-hidden className="ml-0.5" fill="currentColor" />
      </button>
      {duration && <span className="absolute bottom-1.5 right-2 rounded bg-black/60 px-1.5 py-px font-mono text-[11px] text-white">{duration}</span>}
    </Frame>
  );
}

function AudioPreview({ file, d, disabled }: { file: ProducedFileRef; d: ProducedFileDetails | null; disabled?: boolean }) {
  const audio = useRef<HTMLAudioElement>(null);
  const [playing, setPlaying] = useState(false);
  const [progress, setProgress] = useState(0);
  const peaks = file.info?.peaks?.length ? file.info.peaks : Array.from({ length: 32 }, (_, i) => 0.3 + 0.5 * Math.abs(Math.sin(i * 1.7)));
  const toggle = (e: React.MouseEvent) => {
    e.stopPropagation();
    if (disabled) return;
    const el = audio.current;
    if (!el) { open(file); return; }
    if (el.paused) void el.play().catch(() => {});
    else el.pause();
  };
  return (
    <div className="flex items-center gap-3 bg-panel-2 px-3 py-3.5">
      <button
        type="button"
        disabled={disabled}
        onClick={toggle}
        aria-label={playing ? tr('ui.producedFiles.pauseName', { name: file.name }) : tr('ui.producedFiles.playName', { name: file.name })}
        className={cn(
          'grid h-9 w-9 flex-none place-items-center rounded-full bg-accent text-accent-foreground transition-opacity',
          disabled ? 'cursor-not-allowed opacity-40' : 'hover:opacity-90',
        )}
      >
        {playing ? <Pause size={15} aria-hidden fill="currentColor" /> : <Play size={15} aria-hidden fill="currentColor" className="ml-0.5" />}
      </button>
      <div className="flex h-8 min-w-0 flex-1 items-center gap-[2px]" aria-hidden>
        {peaks.map((p, i) => (
          <i key={i} className={cn('flex-1 rounded-[1px]', i / peaks.length < progress ? 'bg-accent' : 'bg-accent/35')}
            style={{ height: `${Math.max(12, p * 100)}%` }} />
        ))}
      </div>
      <span className="flex-none font-mono text-[11px] text-fg-dim">{fmtDuration(file.info?.duration)}</span>
      {d?.url && (
        <audio
          ref={audio}
          src={fileSrc(d.url)}
          preload="none"
          onPlay={() => setPlaying(true)}
          onPause={() => setPlaying(false)}
          onEnded={() => { setPlaying(false); setProgress(0); }}
          onTimeUpdate={(e) => {
            const el = e.currentTarget;
            if (el.duration) setProgress(el.currentTime / el.duration);
          }}
        />
      )}
    </div>
  );
}

function SheetPreview({ file }: { file: ProducedFileRef }) {
  const rows = file.info?.preview;
  if (!rows?.length) return <Placeholder file={file} />;
  return (
    <Frame className="place-items-stretch bg-panel p-2">
      <div className="overflow-hidden">
        <table className="w-full table-fixed border-collapse font-mono text-[10.5px]">
          <tbody>
            {rows.slice(0, 6).map((row, i) => (
              <tr key={i} className={i === 0 ? 'bg-ok/10 font-semibold' : undefined}>
                {row.slice(0, 5).map((cell, j) => (
                  <td key={j} className="truncate border border-line px-1.5 py-[3px] text-fg">{cell}</td>
                ))}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </Frame>
  );
}

function PagePreview({ file, d }: { file: ProducedFileRef; d: ProducedFileDetails | null }) {
  if (d?.thumb_url) {
    return (
      <Frame className="bg-panel-2 pt-3">
        <img src={fileSrc(d.thumb_url)} alt="" loading="lazy"
          className="h-full max-w-[70%] self-start rounded-t-sm border border-b-0 border-line bg-white object-cover object-top shadow-sm" />
      </Frame>
    );
  }
  const lines = file.info?.excerpt || (file.info?.titles || []).join('\n');
  if (!lines) return <Placeholder file={file} />;
  return (
    <Frame className="place-items-stretch bg-panel-2 px-4 pt-3">
      <div className="overflow-hidden rounded-t-sm border border-b-0 border-line bg-panel px-3 py-2 text-[11px] leading-snug text-fg-dim">
        <p className="line-clamp-6 whitespace-pre-line">{lines}</p>
      </div>
    </Frame>
  );
}

function TextPreview({ file }: { file: ProducedFileRef }) {
  if (!file.info?.excerpt) return <Placeholder file={file} />;
  return (
    <Frame className="place-items-stretch bg-panel-2 p-3">
      <pre className="overflow-hidden whitespace-pre-wrap break-words font-mono text-[10.5px] leading-snug text-fg-dim">{file.info.excerpt.slice(0, 500)}</pre>
    </Frame>
  );
}

function ArchivePreview({ file }: { file: ProducedFileRef }) {
  const first = file.info?.first || [];
  return (
    <Frame className="place-items-stretch bg-panel-2 p-3">
      <div className="flex min-w-0 items-start gap-3">
        <span className="grid h-10 w-10 flex-none place-items-center rounded-lg border border-line bg-panel text-fg-dim"><FileArchive size={18} aria-hidden /></span>
        <ul className="min-w-0 flex-1 space-y-0.5 font-mono text-[11px] text-fg-dim">
          {first.map((name) => <li key={name} className="truncate">{name}</li>)}
          {(file.info?.count || 0) > first.length && <li>{tr('ui.producedFiles.andMore', { count: (file.info?.count || 0) - first.length })}</li>}
        </ul>
      </div>
    </Frame>
  );
}

function Preview({ file, d, disabled }: { file: ProducedFileRef; d: ProducedFileDetails | null; disabled?: boolean }) {
  switch (file.kind) {
    case 'image': return <ImagePreview file={file} d={d} />;
    case 'video': return <VideoPreview file={file} d={d} disabled={disabled} />;
    case 'audio': return <AudioPreview file={file} d={d} disabled={disabled} />;
    case 'sheet': return <SheetPreview file={file} />;
    case 'pdf': case 'doc': case 'slides': return <PagePreview file={file} d={d} />;
    case 'text': case 'html': case 'data': return <TextPreview file={file} />;
    case 'archive': return <ArchivePreview file={file} />;
    default: return <Placeholder file={file} />;
  }
}

export function offlineHintText(availability: SyncAvailability): string {
  return availability.device_name
    ? tr('ui.sync.availableWhenOnline', { device: availability.device_name })
    : tr('ui.sync.availableWhenDeviceOnline');
}

/** Pre-click offline availability strip + per-device Pin offline toggle.
 *  Rendered only when ``availability`` is present (omitted for single-device / older responses). */
export function SyncAvailabilityBar({
  availability,
  pinnedOffline = false,
  pinning = false,
  resuming,
  refreshing,
  onTogglePin,
  onResume,
  onRefresh,
  className,
}: {
  availability: SyncAvailability;
  pinnedOffline?: boolean;
  pinning?: boolean;
  resuming?: boolean;
  refreshing?: boolean;
  onTogglePin?: () => void;
  onResume?: () => void;
  onRefresh?: () => void;
  className?: string;
}) {
  const { state, device_name: deviceName, progress = 0, total = 0 } = availability;
  const pct = total > 0 ? Math.min(100, Math.max(0, Math.round((progress / total) * 100))) : null;

  let statusNode: ReactNode = null;
  if (state === 'available_offline') {
    statusNode = (
      <span data-sync-state="available_offline" className="inline-flex min-w-0 items-center gap-1 font-mono text-[10.5px] text-fg-dim">
        <CheckCircle2 size={11} aria-hidden className="flex-none text-ok" />
        <span className="truncate">{tr('ui.sync.availableOffline')}</span>
      </span>
    );
  } else if (state === 'remote_online') {
    statusNode = (
      <span data-sync-state="remote_online" className="inline-flex min-w-0 items-center gap-1 font-mono text-[10.5px] text-fg-dim">
        <Cloud size={11} aria-hidden className="flex-none" />
        <span className="truncate">
          {deviceName ? tr('ui.sync.onDevice', { device: deviceName }) : tr('ui.sync.onAnotherDevice')}
        </span>
      </span>
    );
  } else if (state === 'remote_offline') {
    statusNode = (
      <span data-sync-state="remote_offline" className="inline-flex min-w-0 items-center gap-1 text-[11px] text-fg-dim">
        <CloudOff size={11} aria-hidden className="flex-none" />
        <span className="truncate" title={offlineHintText(availability)}>{offlineHintText(availability)}</span>
        {onRefresh && (
          <button
            type="button"
            disabled={refreshing}
            onClick={(e) => {
              e.stopPropagation();
              e.preventDefault();
              onRefresh();
            }}
            aria-label={tr('ui.artifacts.retry')}
            title={tr('ui.artifacts.retry')}
            className="ml-1 inline-flex h-5 flex-none items-center gap-1 rounded border border-line bg-panel-2/60 px-1.5 font-mono text-[10px] text-fg-dim transition-colors hover:bg-panel-2 hover:text-fg disabled:opacity-60"
          >
            {refreshing ? <Loader2 size={10} aria-hidden className="animate-spin" /> : <RotateCcw size={10} aria-hidden />}
            <span>{tr('ui.artifacts.retry')}</span>
          </button>
        )}
      </span>
    );
  } else if (state === 'fetching') {
    statusNode = (
      <span data-sync-state="fetching" className="inline-flex min-w-0 flex-1 items-center gap-1.5 font-mono text-[10.5px] text-fg-dim">
        <Loader2 size={11} aria-hidden className="flex-none animate-spin text-accent-ink" />
        <span className="flex-none">{pct !== null ? tr('ui.sync.fetchingPercent', { percent: pct }) : tr('ui.sync.fetching')}</span>
        {pct !== null && (
          <span
            role="progressbar"
            aria-label={tr('ui.sync.fetchingPercent', { percent: pct })}
            aria-valuenow={pct}
            aria-valuemin={0}
            aria-valuemax={100}
            className="h-1 min-w-10 max-w-20 flex-1 overflow-hidden rounded-full bg-panel-2"
          >
            <span className="block h-full bg-accent transition-[width]" style={{ width: `${pct}%` }} />
          </span>
        )}
      </span>
    );
  } else if (state === 'interrupted') {
    statusNode = (
      <button
        type="button"
        disabled={resuming}
        data-sync-state="interrupted"
        onClick={(e) => {
          e.stopPropagation();
          e.preventDefault();
          onResume?.();
        }}
        className="inline-flex min-w-0 items-center gap-1 rounded border border-warn/40 bg-warn/10 px-1.5 py-0.5 font-mono text-[10.5px] text-warn-ink hover:bg-warn/20 disabled:opacity-60"
      >
        {resuming ? <Loader2 size={10} aria-hidden className="flex-none animate-spin" /> : <RotateCcw size={10} aria-hidden className="flex-none" />}
        <span className="truncate">{tr('ui.sync.interruptedResume')}</span>
      </button>
    );
  }

  return (
    <div className={cn('flex min-w-0 items-center justify-between gap-2 border-t border-line px-2.5 py-1.5', className)}>
      <div className="flex min-w-0 flex-1 items-center gap-1.5">{statusNode}</div>
      {onTogglePin && (
        <button
          type="button"
          disabled={pinning}
          aria-pressed={pinnedOffline}
          title={pinnedOffline ? tr('ui.sync.unpinOfflineTitle') : tr('ui.sync.pinOfflineTitle')}
          onClick={(e) => {
            e.stopPropagation();
            e.preventDefault();
            onTogglePin();
          }}
          className={cn(
            'inline-flex h-6 flex-none items-center gap-1 rounded border px-1.5 font-mono text-[10.5px] transition-colors disabled:opacity-60',
            pinnedOffline
              ? 'border-accent/50 bg-accent/15 text-accent-ink hover:bg-accent/20'
              : 'border-line bg-panel-2/60 text-fg-dim hover:bg-panel-2 hover:text-fg',
          )}
        >
          {pinning
            ? <Loader2 size={10} aria-hidden className="animate-spin" />
            : <Pin size={10} aria-hidden fill={pinnedOffline ? 'currentColor' : 'none'} />}
          <span>{pinnedOffline ? tr('ui.sync.pinnedOffline') : tr('ui.sync.pinOffline')}</span>
        </button>
      )}
    </div>
  );
}

export function FileCard({ file }: { file: ProducedFileRef | ProducedFileDetails }) {
  const { ref, visible } = useVisible<HTMLDivElement>();
  const hasDetails = 'available' in file;
  const { data } = useDetails(file.id, visible && !hasDetails);
  const [override, setOverride] = useState<ProducedFileDetails | null>(null);
  const [downloading, setDownloading] = useState(false);
  const [pinning, setPinning] = useState(false);
  const [resuming, setResuming] = useState(false);
  const [refreshing, setRefreshing] = useState(false);
  const [error, setError] = useState('');
  const aliveRef = useRef(true);
  const refreshingRef = useRef(false);
  const fileIdRef = useRef(file.id);
  fileIdRef.current = file.id;

  useEffect(() => {
    aliveRef.current = true;
    return () => { aliveRef.current = false; };
  }, []);

  const initialAvail = 'availability' in file ? file.availability : undefined;
  const initialPinned = 'pinned_offline' in file ? file.pinned_offline : undefined;

  useEffect(() => {
    setOverride(null);
  }, [file.id, initialAvail?.state, initialAvail?.pinned_offline, initialPinned]);

  const details = override ?? (hasDetails ? file : data);
  const availability = details?.availability ?? initialAvail;
  const pinnedOffline = Boolean(details?.pinned_offline ?? availability?.pinned_offline ?? initialPinned ?? false);
  const isRemoteOffline = availability?.state === 'remote_offline';

  const refreshAvailability = useCallback(async (silent = false) => {
    if (refreshingRef.current) return;
    const targetId = file.id;
    refreshingRef.current = true;
    if (!silent) {
      setRefreshing(true);
      setError('');
    }
    try {
      forgetDetails(targetId);
      const next = await loadDetails(targetId, true);
      if (aliveRef.current && fileIdRef.current === targetId) setOverride(next);
    } catch (err) {
      if (aliveRef.current && fileIdRef.current === targetId && !silent) setError(errorMessage(err, tr('ui.sync.resumeFailed')));
    } finally {
      refreshingRef.current = false;
      if (aliveRef.current && !silent) setRefreshing(false);
    }
  }, [file.id]);

  useEffect(() => {
    if (!visible || (availability?.state !== 'remote_offline' && availability?.state !== 'fetching')) return;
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
  }, [visible, availability?.state, refreshAvailability]);

  const openIfAllowed = () => {
    if (isRemoteOffline) return;
    open(file, details?.url);
  };

  const download = async (e: React.MouseEvent) => {
    e.stopPropagation();
    if (isRemoteOffline) return;
    setDownloading(true);
    setError('');
    try {
      await downloadFile(file.id);
    } catch (err) {
      setError(errorMessage(err, tr('ui.producedFiles.downloadFailed')));
    } finally {
      setDownloading(false);
    }
  };

  const togglePin = async () => {
    setPinning(true);
    setError('');
    try {
      const res = await pinProducedFileOffline(file.id, !pinnedOffline);
      setOverride((prev) => ({
        ...(prev ?? details ?? (file as ProducedFileDetails)),
        pinned_offline: res.pinned_offline,
        availability: res.availability,
      }));
    } catch (err) {
      setError(errorMessage(err, tr('ui.sync.pinOfflineFailed')));
    } finally {
      setPinning(false);
    }
  };

  const resume = async () => {
    setResuming(true);
    setError('');
    try {
      forgetDetails(file.id);
      const next = await getFile(file.id, true);
      setOverride(next);
    } catch (err) {
      setError(errorMessage(err, tr('ui.sync.resumeFailed')));
    } finally {
      setResuming(false);
    }
  };

  return (
    <div
      ref={ref}
      className={cn(
        'group relative flex min-w-0 flex-col overflow-hidden rounded-[10px] border border-line bg-panel text-left transition-colors',
        isRemoteOffline ? 'opacity-75' : 'hover:border-fg-dim',
      )}
    >
      <div
        role="button"
        tabIndex={isRemoteOffline ? -1 : 0}
        aria-disabled={isRemoteOffline || undefined}
        onClick={openIfAllowed}
        onKeyDown={(e) => {
          if (e.target !== e.currentTarget) return;
          if (!isRemoteOffline && (e.key === 'Enter' || e.key === ' ')) {
            e.preventDefault();
            openIfAllowed();
          }
        }}
        aria-label={tr('ui.producedFiles.openName', { name: file.name })}
        className={cn(
          'relative flex min-w-0 flex-1 flex-col focus-visible:outline focus-visible:outline-2 focus-visible:outline-accent',
          isRemoteOffline ? 'cursor-not-allowed' : 'cursor-pointer',
        )}
      >
        <Preview file={file} d={details} disabled={isRemoteOffline} />
        <span aria-hidden className="pointer-events-none absolute right-2 top-2 hidden h-7 w-7 place-items-center rounded-md border border-line bg-panel/90 text-fg-dim [.chill_&]:grid">
          <Maximize2 size={13} />
        </span>
        <div className="flex min-w-0 items-center gap-2 border-t border-line px-2.5 py-2">
          <span className={cn('flex-none text-fg-dim', kindTone[file.kind])}><KindIcon kind={file.kind} size={15} /></span>
          <span className="min-w-0 flex-1">
            <span className="block truncate text-[13px] font-medium" title={file.name}>{file.name}</span>
            <span className="block truncate font-mono text-[10.5px] text-fg-dim">{fileMeta(file)}</span>
          </span>
          <button
            type="button"
            disabled={downloading || isRemoteOffline}
            onClick={(e) => { void download(e); }}
            aria-label={tr('ui.producedFiles.downloadName', { name: file.name })}
            title={isRemoteOffline && availability ? offlineHintText(availability) : tr('ui.producedFiles.download')}
            className="grid h-11 w-11 flex-none place-items-center rounded-md text-fg-dim transition-colors hover:bg-panel-2 hover:text-fg disabled:cursor-not-allowed disabled:opacity-45 md:h-8 md:w-8"
          >
            {downloading ? <Loader2 size={15} aria-hidden className="animate-spin" /> : <Download size={15} aria-hidden />}
          </button>
        </div>
      </div>
      {availability && (
        <SyncAvailabilityBar
          availability={availability}
          pinnedOffline={pinnedOffline}
          pinning={pinning}
          resuming={resuming}
          refreshing={refreshing}
          onTogglePin={() => { void togglePin(); }}
          onResume={() => { void resume(); }}
          onRefresh={() => { void refreshAvailability(false); }}
        />
      )}
      {error && <p role="alert" title={error} className="border-t border-line px-2.5 py-1 text-[11px] text-danger-ink">{error}</p>}
    </div>
  );
}

/** Files as preview cards: one wide card for a single file, a grid for more. */
export function FileCards({ files, caption }: { files: ProducedFileRef[]; caption?: string }) {
  if (!files.length) return null;
  return (
    <div className="w-full max-w-2xl space-y-1.5">
      {caption && <p className="text-[12.5px] text-fg-dim">{caption}</p>}
      <div className={cn('grid gap-2.5', files.length === 1 ? 'max-w-md grid-cols-1' : 'grid-cols-1 sm:grid-cols-2')}>
        {files.map((f) => <FileCard key={f.id} file={f} />)}
      </div>
    </div>
  );
}
