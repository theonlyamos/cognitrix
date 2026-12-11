import type { ReactNode } from 'react';
import { Link } from 'react-router-dom';
import { Pin } from 'lucide-react';
import { AccessLabel, AppStatusBadge, AppThumbnail, Sparkline } from '@/components/hosted-apps/parts';
import { AppIcon } from '@/components/hosted-apps/InstallApp';
import { ago } from '@/lib/artifactPages';
import type { AppSummary } from '@/lib/hostedApps';
import { cn } from '@/lib/utils';
import { tr } from '@/lib/i18n';

function AgentChip({ app }: { app: AppSummary }) {
  const name = app.role === 'owner' ? app.agent?.name || 'agent' : `shared by ${app.owner.name}`;
  return <span className="truncate font-mono text-[11px] text-fg-dim">{name} · {ago(app.updated)}</span>;
}

/** One app in the Library's card grid. ``tag`` names what it is in the All tab. */
export function AppTile({ app, tag }: { app: AppSummary; tag?: ReactNode }) {
  return (
    <Link to={`/apps/${app.id}`} className={cn('group flex min-w-0 flex-col overflow-hidden rounded-[12px] border border-line bg-panel transition-colors hover:border-fg-dim')}>
      <div className="relative border-b border-line">
        <AppThumbnail app={app} className={cn(tag ? 'h-36 w-full' : 'aspect-[16/9] w-full', app.status === 'asleep' && 'opacity-70 grayscale')} />
        <span className="absolute left-2.5 top-2.5 rounded-full border border-line bg-panel px-2 py-0.5"><AppStatusBadge app={app} /></span>
        {app.pinned && <span className="absolute right-2.5 top-2.5 inline-flex items-center gap-1 rounded-md bg-panel px-1.5 py-0.5 font-mono text-[10.5px] text-fg-dim"><Pin size={10} />{tr('ui.apps.pinned')}</span>}
      </div>
      <div className="flex min-w-0 flex-col gap-1.5 p-3">
        {tag}
        <div className="flex items-center gap-2">
          <AppIcon title={app.title} slug={app.slug} src={app.icon_url} size={24} />
          <h3 className="min-w-0 flex-1 truncate text-[14px] font-semibold group-hover:text-accent-ink" title={app.title}>{app.title}</h3>
          {app.branch && <span className="flex-none rounded border border-line px-1.5 font-mono text-[10px] text-fg-dim">{app.branch}</span>}
        </div>
        <div className="flex items-center gap-2">
          <AccessLabel access={app.access} />
          <span className="ml-auto">{app.status !== 'building' && <Sparkline values={app.visits_7d} width={70} height={20} />}</span>
        </div>
        <AgentChip app={app} />
      </div>
    </Link>
  );
}
