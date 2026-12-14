import { useCallback, useState } from 'react';
import { AlertTriangle, Monitor, Globe, Play } from 'lucide-react';
import { tr } from '@/lib/i18n';
import { friendlyTime } from '@/lib/plain';
import { fmtDuration } from '@/lib/producedFiles';
import { useArtifactBlob } from '@/hooks/useArtifactBlob';
import { type Recording } from '@/lib/recordings';
import { cn } from '@/lib/utils';

const sourceLabel = (r: Recording) => (r.source === 'sandbox' ? tr('ui.recordings.sandboxDesktop')
  : r.source === 'desktop' ? tr('ui.recordings.pairedComputer') : tr('ui.recordings.yourBrowser'));

/** One recording of a run: the video to play, where it was recorded, how long and when. */
export function RecordingCard({ recording, className }: { recording: Recording; className?: string }) {
  const [broken, setBroken] = useState(false);
  // Only download the video once the person asks to play it, not every ready card at once.
  const [requested, setRequested] = useState(false);
  const source = sourceLabel(recording);
  const duration = fmtDuration(recording.duration_s ?? undefined);
  const when = friendlyTime(recording.started_at);
  const Icon = recording.source === 'browser' ? Globe : Monitor;
  const title = tr('ui.recordings.recordingFromSource', { source });
  // <video src> can't send the bearer token: fetch it signed in and play a blob URL.
  // ponytail: whole file in memory (capped server-side); range-streamed signed links if they get long.
  const video = useArtifactBlob(recording.id, 'original', recording.status === 'ready' && requested,
    `/recordings/${encodeURIComponent(recording.id)}/video`);
  const failed = recording.status === 'failed' || broken || video.state === 'error';
  // The Play button that had focus is gone once the video is there: move focus to
  // the player, unless the person has already moved it elsewhere. Stable so it runs once.
  const focusPlayer = useCallback((el: HTMLVideoElement | null) => {
    if (el && (!document.activeElement || document.activeElement === document.body)) el.focus();
  }, []);

  return (
    <figure aria-label={title} className={cn('overflow-hidden rounded-lg border border-line bg-panel', className)}>
      {recording.status === 'recording' ? (
        <div role="status" className="flex aspect-video w-full items-center justify-center gap-2 bg-panel-2 text-[12.5px] text-fg-dim">
          <span aria-hidden className="h-2 w-2 flex-none rounded-full bg-danger motion-safe:animate-pulse" />
          {tr('ui.recordings.recording')}
        </div>
      ) : failed ? (
        <div role="note" className="flex aspect-video w-full flex-col items-center justify-center gap-1.5 bg-panel-2 px-4 text-center text-[12.5px] text-danger-ink">
          <AlertTriangle size={18} aria-hidden />
          {recording.status === 'failed' ? tr('ui.recordings.thisRecordingFailed') : tr('ui.recordings.couldNotPlayThisRecording')}
        </div>
      ) : !requested ? (
        <button
          type="button"
          onClick={() => setRequested(true)}
          // Visible text stays "Play"; the name tells several cards' buttons apart.
          aria-label={tr('ui.recordings.playRecordingFromSourceAt', { source, time: when })}
          className="flex aspect-video w-full items-center justify-center gap-2 bg-panel-2 text-[12.5px] font-medium text-fg-dim hover:text-fg focus-visible:-outline-offset-2"
        >
          <Play size={18} aria-hidden />
          {tr('ui.recordings.play')}
        </button>
      ) : !video.url ? (
        <div role="status" aria-busy="true" aria-label={title} className="aspect-video w-full animate-pulse bg-panel-2" />
      ) : (
        <video
          ref={focusPlayer}
          controls
          autoPlay
          preload="metadata"
          playsInline
          src={video.url}
          aria-label={title}
          onError={() => setBroken(true)}
          className="aspect-video w-full bg-black"
        />
      )}
      <figcaption className="flex min-w-0 flex-wrap items-center gap-x-2 gap-y-0.5 px-3 py-2 text-[12.5px]">
        <Icon size={14} aria-hidden className="flex-none text-fg-dim" />
        <span className="min-w-0 truncate font-medium">{source}</span>
        {duration && <span className="flex-none font-mono text-[11px] text-fg-dim tnum">{duration}</span>}
        {when && (
          <time dateTime={recording.started_at ?? undefined} className="ml-auto flex-none text-[11.5px] text-fg-dim">
            {when}
          </time>
        )}
        {recording.incomplete && recording.status === 'ready' && (
          <span role="note" className="w-full text-[11.5px] text-danger-ink">{tr('ui.recordings.partMissing')}</span>
        )}
      </figcaption>
    </figure>
  );
}

/** A list of recordings; nothing at all when there are none. */
export function RecordingCards({ recordings, className }: { recordings: Recording[]; className?: string }) {
  if (!recordings.length) return null;
  return (
    <section aria-label={tr('ui.recordings.recordings')} className={cn('grid gap-2 sm:grid-cols-2', className)}>
      {recordings.map((r) => <RecordingCard key={r.id} recording={r} />)}
    </section>
  );
}
