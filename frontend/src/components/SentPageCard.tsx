import { pageHost, type SentPage } from '@/lib/pageContent';
import { tr } from '@/lib/i18n';
import { cn } from '@/lib/utils';

/** The page a linked browser sent with a message, shown in place of its text. */
export function SentPageCard({ page, className }: { page: SentPage; className?: string }) {
  const host = pageHost(page.url);
  const detail = [
    host,
    page.addressOnly ? tr('ui.sentPage.addressOnly') : page.selection ? tr('ui.sentPage.pageAndSelection') : tr('ui.sentPage.pageText'),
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
  const box = cn('mt-1.5 flex max-w-full items-center gap-2 rounded-lg border border-line bg-panel-2/60 px-2.5 py-1.5 text-left', className);
  return page.url
    ? <a href={page.url} target="_blank" rel="noopener noreferrer" title={tr('ui.sentPage.sentFromYourBrowser')} className={cn(box, 'transition-colors hover:border-accent')}>{body}</a>
    : <div title={tr('ui.sentPage.sentFromYourBrowser')} className={box}>{body}</div>;
}
