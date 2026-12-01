import { useEffect, useState } from 'react';
import { ChevronRight, Folder, X } from 'lucide-react';
import { api, errorMessage } from '@/lib/api';
import { cn } from '@/lib/utils';
import { buttonClass, primaryButtonClass, quietButtonClass } from './ui';

interface Checked { path: string; ok: boolean; problem: string; writable?: boolean }
interface Entry { name: string; path: string; can_allow: boolean; can_open: boolean }
interface Listing { path: string | null; parent: string | null; entries: Entry[]; truncated: boolean; can_allow?: boolean }

const split = (value: string) => value.split('\n').map((p) => p.trim()).filter(Boolean);

/** Settings › Advanced: the folders people may add working folders from. The value is
 *  one path per line, so the page's own Save and Discard buttons apply. */
export function AllowedFolders({ value, onChange, disabled }: { value: string; onChange: (next: string) => void; disabled: boolean }) {
  const paths = split(value);
  const [checked, setChecked] = useState<Record<string, Checked>>({});
  const [fallback, setFallback] = useState<string[]>([]);
  const [browsing, setBrowsing] = useState(false);
  const [listing, setListing] = useState<Listing | null>(null);
  const [typed, setTyped] = useState('');
  const [error, setError] = useState('');

  useEffect(() => {
    if (disabled) return;
    let live = true;
    api.post<{ folders: Checked[]; default: string[] }>('/settings/app/folders/check', { paths: split(value) })
      .then(({ data }) => {
        if (!live) return;
        const byPath: Record<string, Checked> = {};
        split(value).forEach((p, i) => { if (data.folders[i]) byPath[p] = data.folders[i]; });
        setChecked(byPath);
        setFallback(data.default || []);
      })
      .catch(() => {});
    return () => { live = false; };
  }, [value, disabled]);

  const open = async (path: string | null) => {
    setError('');
    try {
      const { data } = await api.get<Listing>('/settings/app/folders/browse', { params: path ? { path } : {} });
      setListing(data);
    } catch (e) {
      setError(errorMessage(e, 'Could not open that folder.'));
    }
  };

  const add = (path: string) => {
    const clean = path.trim();
    if (!clean || paths.includes(clean)) return;
    onChange([...paths, clean].join('\n'));
    setTyped('');
  };

  return (
    <div className="flex flex-col gap-2.5">
      {paths.length === 0 ? (
        <p className="rounded-lg border border-line bg-panel-2 px-3 py-2.5 text-[12.5px] leading-relaxed text-fg-dim">
          No folders named. People can add folders {fallback.length ? <>inside <span className="font-mono text-fg">{fallback.join(', ')}</span></> : 'anywhere that is not protected'}.
        </p>
      ) : (
        <ul className="divide-y divide-line rounded-lg border border-line bg-panel-2">
          {paths.map((path) => {
            const state = checked[path];
            return (
              <li key={path} className="flex items-start gap-2.5 px-3 py-2">
                <Folder size={14} className="mt-0.5 flex-none text-fg-dim" aria-hidden />
                <div className="min-w-0 flex-1">
                  <div className="break-all font-mono text-[12.5px]">{path}</div>
                  {state && !state.ok && <div className="mt-0.5 text-[12px] text-danger-ink">{state.problem}</div>}
                  {state?.ok && state.writable === false && <div className="mt-0.5 text-[12px] text-fg-dim">Agents can read here but this machine won't let them write.</div>}
                </div>
                {!disabled && (
                  <button type="button" className="flex-none rounded p-0.5 text-fg-dim hover:text-fg" aria-label={`Remove ${path}`} title="Remove"
                    onClick={() => onChange(paths.filter((p) => p !== path).join('\n'))}>
                    <X size={14} />
                  </button>
                )}
              </li>
            );
          })}
        </ul>
      )}

      {!disabled && (
        <div className="flex flex-wrap items-center gap-2">
          <button type="button" className={buttonClass} onClick={() => { setBrowsing((v) => !v); if (!listing) void open(null); }}>
            {browsing ? 'Close the folder list' : 'Choose a folder'}
          </button>
          <input value={typed} onChange={(e) => setTyped(e.target.value)} placeholder="Or type a full path" aria-label="Folder path"
            onKeyDown={(e) => { if (e.key === 'Enter') { e.preventDefault(); add(typed); } }}
            className="h-9 min-w-[200px] flex-1 rounded-lg border border-line bg-panel-2 px-3 font-mono text-[12.5px] outline-none focus:border-accent" />
          <button type="button" disabled={!typed.trim()} className={buttonClass} onClick={() => add(typed)}>Add</button>
        </div>
      )}

      {browsing && !disabled && (
        <div className="rounded-lg border border-line bg-panel-2">
          <div className="flex flex-wrap items-center gap-2 border-b border-line px-3 py-2">
            <span className="min-w-0 flex-1 break-all font-mono text-[12px] text-fg-dim">{listing?.path || 'This machine'}</span>
            {listing?.path && (
              <button type="button" className={quietButtonClass} onClick={() => void open(listing.parent)}>Up</button>
            )}
            {listing?.path && listing.can_allow && (
              <button type="button" disabled={paths.includes(listing.path)} className={primaryButtonClass} onClick={() => add(listing.path!)}>
                {paths.includes(listing.path) ? 'Already allowed' : 'Allow this folder'}
              </button>
            )}
          </div>
          {error && <p role="alert" className="px-3 py-2 text-[12.5px] text-danger-ink">{error}</p>}
          <ul className="max-h-64 overflow-auto py-1">
            {listing && listing.entries.length === 0 && <li className="px-3 py-2 text-[12.5px] text-fg-dim">No folders inside.</li>}
            {listing?.entries.map((entry) => (
              <li key={entry.path}>
                <button type="button" disabled={!entry.can_open} onClick={() => void open(entry.path)}
                  className={cn('flex w-full items-center gap-2 px-3 py-1.5 text-left text-[13px]', entry.can_open ? 'hover:bg-panel' : 'cursor-not-allowed opacity-50')}>
                  <Folder size={13} className="flex-none text-fg-dim" aria-hidden />
                  <span className="min-w-0 flex-1 truncate">{entry.name}</span>
                  {!entry.can_open ? <span className="text-[11.5px] text-fg-dim">Protected</span> : <ChevronRight size={13} className="text-fg-dim" aria-hidden />}
                </button>
              </li>
            ))}
            {listing?.truncated && <li className="px-3 py-2 text-[12px] text-fg-dim">Only the first folders are listed. Type the path to reach the rest.</li>}
          </ul>
        </div>
      )}
    </div>
  );
}
