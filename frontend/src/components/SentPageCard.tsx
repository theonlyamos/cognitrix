import { useEffect, useState } from 'react';
import { api } from '@/lib/api';
import { pageHost, type SentPage } from '@/lib/pageContent';
import { tr } from '@/lib/i18n';
import { cn } from '@/lib/utils';

/** The picture of the tab that came with a page (only its owner can fetch it). */
function usePagePicture(shot: string) {
  const [url, setUrl] = useState('');
  useEffect(() => {
    if (!shot) return;
    let made = '';
    let gone = false;
    api.get(`/browser/shots/${shot}`, { responseType: 'blob' })
      .then((r) => {
        if (gone) return;
        made = URL.createObjectURL(r.data as Blob);
        setUrl(made);
      })
      .catch(() => {});
    return () => {
      gone = true;
      if (made) URL.revokeObjectURL(made);
      setUrl('');
    };
  }, [shot]);
  return url;
}

/** The page a linked browser sent with a message, shown in place of its text,
 *  or a tab an agent looked at in the person's browser (under that tool call). */
export function SentPageCard({ page, className }: { page: SentPage; className?: string }) {
  const host = pageHost(page.url);
  const picture = usePagePicture(page.shot);
  const [open, setOpen] = useState(false);
  const detail = [
    host,
    page.looked ? tr('ui.sentPage.inYourBrowser') : page.addressOnly ? tr('ui.sentPage.addressOnly') : page.selection ? tr('ui.sentPage.pageAndSelection') : tr('ui.sentPage.pageText'),
  ].filter(Boolean).join(' · ');
  const body = (
    <>
      <svg aria-hidden width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round" className="flex-none text-fg-dim">
        <circle cx="12" cy="12" r="9" /><path d="M3 12h18M12 3a14 14 0 0 1 0 18M12 3a14 14 0 0 0 0 18" />
      </svg>
      <span className="min-w-0">
        <span className="block truncate text-[12.5px] font-medium">{page.title || host || tr('ui.sentPage.aPage')}</span>
        <span className="block truncate text-[11.5px] text-fg-dim">{detail}</span>
      </span>
    </>
  );
  const text = 'flex min-w-0 flex-1 items-center gap-2 px-2.5 py-1.5 text-left';
  return (
    <div className={cn('mt-1.5 flex max-w-full items-stretch overflow-hidden rounded-lg border border-line bg-panel-2/60', className)}>
      {page.url
        ? <a href={page.url} target="_blank" rel="noopener noreferrer" title={page.looked ? tr('ui.sentPage.openThePage') : tr('ui.sentPage.sentFromYourBrowser')} className={cn(text, 'transition-colors hover:bg-panel-2')}>{body}</a>
        : <div title={page.looked ? tr('ui.sentPage.openThePage') : tr('ui.sentPage.sentFromYourBrowser')} className={text}>{body}</div>}
      {picture && (
        <button type="button" onClick={() => setOpen(true)} aria-label={tr('ui.sentPage.showThePicture')} className="flex-none border-l border-line">
          <img src={picture} alt="" className="block h-[52px] w-[84px] object-cover object-top" />
        </button>
      )}
      {open && picture && (
        <div className="fixed inset-0 z-[70] flex items-center justify-center bg-black/60 p-4" onClick={() => setOpen(false)}>
          <div role="dialog" aria-modal="true" aria-label={tr('ui.sentPage.pictureOfThePage')} onKeyDown={(e) => { if (e.key === 'Escape') setOpen(false); }}>
            <img src={picture} alt={page.title || host} className="max-h-[85vh] max-w-full rounded-lg border border-line shadow-lg" />
            <button type="button" autoFocus onClick={() => setOpen(false)} className="sr-only">{tr('ui.sentPage.close')}</button>
          </div>
        </div>
      )}
    </div>
  );
}
