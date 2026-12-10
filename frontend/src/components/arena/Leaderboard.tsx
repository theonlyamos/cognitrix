import { Trophy } from 'lucide-react';
import { useState } from 'react';
import { useResource } from '@/hooks/useResource';
import { FilterChips } from '@/components/list-ui';
import type { ArenaBoard } from '@/lib/arena';
import { cn } from '@/lib/utils';
import { tr } from '@/lib/i18n';

const CATEGORIES = ['all', 'code', 'writing', 'research'] as const;
type Category = (typeof CATEGORIES)[number];

function categoryLabel(c: Category): string {
  switch (c) {
    case 'code': return tr('ui.arena.common.code');
    case 'writing': return tr('ui.arena.common.writing');
    case 'research': return tr('ui.arena.common.research');
    default: return tr('ui.arena.common.all');
  }
}

/** The person's own ratings: from their votes (counted double) and the
 *  judge's verdicts. `compact` is the side panel next to the match list. */
export default function Leaderboard({ compact = false }: { compact?: boolean }) {
  const [category, setCategory] = useState<Category>('all');
  const path = category === 'all' ? '/arena/leaderboard' : `/arena/leaderboard?category=${category}`;
  const { data, loading, error } = useResource<ArenaBoard>(path);
  const rows = (data?.rows ?? []).slice(0, compact ? 8 : 100);

  return (
    <section aria-label={tr('ui.arena.leaderboard.yourLeaderboard')} className={cn(compact && 'rounded-[10px] border border-line bg-panel p-4')}>
      {compact && <h2 className="mb-3 text-[15px] font-semibold">{tr('ui.arena.leaderboard.yourLeaderboard')}</h2>}
      <FilterChips
        label={tr('ui.arena.leaderboard.category')}
        value={category}
        onChange={setCategory}
        options={CATEGORIES.map((c) => ({ id: c, label: categoryLabel(c) }))}
      />
      {error && <p className="mt-3 text-[13px] text-danger-ink">{error}</p>}
      {!error && !loading && rows.length === 0 && (
        <p className="mt-4 text-[13px] text-fg-dim">
          {tr('ui.arena.leaderboard.noRatingsYetVoteOn')}
        </p>
      )}
      {rows.length > 0 && (
        <ol className={cn('mt-3 divide-y divide-line', !compact && 'rounded-[10px] border border-line bg-panel')}>
          {!compact && (
            <li aria-hidden className="hidden items-center gap-3 px-4 py-2 text-[12px] uppercase tracking-wide text-fg-dim sm:flex">
              <span className="w-6">#</span>
              <span className="flex-1">{tr('ui.arena.leaderboard.contender')}</span>
              <span className="w-16 text-right">{tr('ui.arena.leaderboard.rating')}</span>
              <span className="w-20 text-right">{tr('ui.arena.leaderboard.wLT')}</span>
              <span className="w-16 text-right">{tr('ui.arena.leaderboard.games')}</span>
            </li>
          )}
          {rows.map((row) => (
            <li key={row.key} className={cn('flex items-center gap-3', compact ? 'py-2' : 'px-4 py-2.5')}>
              <span className={cn('w-6 flex-none font-mono text-[13px]', row.rank === 1 ? 'text-accent-ink' : 'text-fg-dim')}>
                {row.rank === 1 ? <Trophy size={15} aria-label={tr('ui.arena.leaderboard.first')} /> : row.rank}
              </span>
              <span className="min-w-0 flex-1">
                <span className="block truncate text-[14px] font-medium">{row.name}</span>
                {row.detail && <span className="block truncate text-[12px] text-fg-dim">{row.detail}</span>}
              </span>
              <span className={cn('flex-none text-right font-mono text-[14px] font-semibold', compact ? 'w-11' : 'w-16')}>{row.rating}</span>
              <span className={cn('flex-none text-right font-mono text-[12.5px] text-fg-dim', compact ? 'w-11' : 'w-20')}>
                {compact ? `${row.wins}–${row.losses}` : `${row.wins}–${row.losses}–${row.ties}`}
              </span>
              {!compact && <span className="hidden w-16 flex-none text-right font-mono text-[12.5px] text-fg-dim sm:block">{row.games}</span>}
            </li>
          ))}
        </ol>
      )}
      {data && (data.votes > 0 || data.verdicts > 0) && (
        <p className="mt-3 text-[12px] text-fg-dim">
          {tr('ui.arena.leaderboard.fromVotesOfYourVotes', { votes: data.votes, verdicts: data.verdicts })}
        </p>
      )}
    </section>
  );
}
