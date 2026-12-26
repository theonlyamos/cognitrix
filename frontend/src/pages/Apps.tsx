import { useEffect, useMemo, useState } from 'react';
import { Link, useNavigate, useSearchParams } from 'react-router-dom';
import { AppWindow, LayoutGrid, Pin, Rows3, Search } from 'lucide-react';
import { AccessLabel, AppStatusBadge, Sparkline } from '@/components/hosted-apps/parts';
import { AppTile } from '@/components/hosted-apps/AppTile';
import { AppIcon } from '@/components/hosted-apps/InstallApp';
import { refreshShortcutIcons, useInstalledApps } from '@/lib/installedApps';
import { EmptyState, ErrorState, LoadingState } from '@/components/list-ui';
import { api, errorMessage } from '@/lib/api';
import { ago } from '@/lib/artifactPages';
import { saveAppsView, savedAppsView, type AppList, type AppSummary, type AppsView } from '@/lib/hostedApps';
import { cn } from '@/lib/utils';
import Artifacts, { type ArtifactKind } from '@/pages/Artifacts';
import Knowledge from '@/pages/Knowledge';
import { PageHeader, NewButton } from '@/components/list-ui';
import { tr } from '@/lib/i18n';
import { DockToStageButton } from '@/components/stage/DockToStageButton';

type Tab = 'all' | 'apps' | 'knowledge' | ArtifactKind;
type Filter = 'all' | 'online' | 'asleep' | 'pinned' | 'mine';

const TABS: { id: Tab; label: string }[] = [
  { id: 'all', get label() { return tr('ui.apps.allTab'); } },
  { id: 'apps', get label() { return tr('ui.apps.apps'); } },
  { id: 'pages', get label() { return tr('ui.apps.pages'); } },
  { id: 'boards', get label() { return tr('ui.apps.sheetsBoards'); } },
  { id: 'media', get label() { return tr('ui.apps.media'); } },
  { id: 'documents', get label() { return tr('ui.apps.docs'); } },
  { id: 'knowledge', get label() { return tr('ui.apps.knowledge'); } },
  { id: 'shared', get label() { return tr('ui.apps.sharedWithMe'); } },
];
const FILTERS: { id: Filter; label: string }[] = [
  { id: 'all', get label() { return tr('ui.apps.all'); } },
  { id: 'online', get label() { return tr('ui.apps.online'); } },
  { id: 'asleep', get label() { return tr('ui.apps.asleep'); } },
  { id: 'pinned', get label() { return tr('ui.apps.pinned'); } },
  { id: 'mine', get label() { return tr('ui.apps.mine'); } },
];

function AppTable({ apps }: { apps: AppSummary[] }) {
  const navigate = useNavigate();
  return (
    <div className="overflow-x-auto">
      <table className="w-full min-w-[760px] border-collapse text-[13px]">
        <thead>
          <tr className="text-left text-[12px] text-fg-dim">
            {[{ label: tr('ui.apps.name') }, { label: tr('ui.apps.status') }, { label: tr('ui.apps.whoCanOpen') }, { label: tr('ui.apps.visitsLast7Days') }, { label: tr('ui.apps.builtBy') }, { label: tr('ui.apps.updated') }].map((h) => (
              <th key={h.label} className="border-b border-line px-3 py-2 font-medium">{h.label}</th>
            ))}
          </tr>
        </thead>
        <tbody>
          {apps.map((app) => (
            <tr key={app.id} className="cursor-pointer hover:bg-panel-2" onClick={() => navigate(`/apps/${app.id}`)}>
              <td className="border-b border-line px-3 py-2.5">
                <Link to={`/apps/${app.id}`} className="flex min-w-0 items-center gap-3" onClick={(e) => e.stopPropagation()}>
                  <AppIcon title={app.title} slug={app.slug} src={app.icon_url} size={32} />
                  <span className="min-w-0">
                    <span className="block truncate font-medium">{app.title}{app.pinned && <Pin size={11} className="ml-1.5 inline text-fg-dim" aria-label={tr('ui.apps.pinned')} />}</span>
                    <span className="block truncate font-mono text-[11px] text-fg-dim">/apps/open/{app.slug}{app.branch ? tr('ui.apps.branchBranch', { branch: app.branch }) : ''}</span>
                  </span>
                </Link>
              </td>
              <td className="border-b border-line px-3 py-2.5">
                <AppStatusBadge app={app} />
                {app.last_error && app.status !== 'online' && <span className="mt-0.5 block max-w-[220px] truncate font-mono text-[10.5px] text-fg-dim" title={app.last_error}>{app.last_error}</span>}
              </td>
              <td className="border-b border-line px-3 py-2.5"><AccessLabel access={app.access} /></td>
              <td className="border-b border-line px-3 py-2.5">{app.status === 'building' ? <span className="text-fg-dim">–</span> : <Sparkline values={app.visits_7d} />}</td>
              <td className="border-b border-line px-3 py-2.5 text-fg-dim">{app.role === 'owner' ? app.agent?.name || '–' : app.owner.name}</td>
              <td className="border-b border-line px-3 py-2.5 font-mono text-[11.5px] text-fg-dim">{ago(app.updated)}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function PhoneRow({ app }: { app: AppSummary }) {
  return (
    <Link to={`/apps/${app.id}`} className="flex items-center gap-3 border-b border-line px-1 py-3">
      <AppIcon title={app.title} slug={app.slug} src={app.icon_url} size={40} />
      <span className="min-w-0 flex-1">
        <span className="block truncate text-[14px] font-medium">{app.title}</span>
        <span className="mt-0.5 flex items-center gap-2"><AppStatusBadge app={app} /><span className="font-mono text-[11px] text-fg-dim">{ago(app.updated)}</span></span>
      </span>
    </Link>
  );
}

function AppsTab({ embedded = false }: { embedded?: boolean }) {
  const [data, setData] = useState<AppList | null>(null);
  const [error, setError] = useState('');
  const [filter, setFilter] = useState<Filter>('all');
  const [query, setQuery] = useState('');
  const [view, setView] = useState<AppsView>(savedAppsView);
  const { apps: installed } = useInstalledApps();

  const load = async () => {
    try {
      const { data: list } = await api.get<AppList>('/hosted-apps');
      setData(list);
      setError('');
    } catch (e) {
      setError(errorMessage(e, tr('ui.apps.couldNotLoadYourApps')));
    }
  };
  useEffect(() => {
    void load();
    // Building and waking apps change on their own; keep the list current.
    const timer = window.setInterval(() => void load(), 15000);
    return () => window.clearInterval(timer);
  }, []);
  // Shortcuts on this computer follow the app's icon when it changes.
  useEffect(() => {
    if (data) void refreshShortcutIcons(data.apps, installed);
  }, [data, installed]);

  const apps = useMemo(() => {
    const needle = query.trim().toLowerCase();
    return (data?.apps ?? []).filter((app) => {
      if (needle && !`${app.title} ${app.slug} ${app.description}`.toLowerCase().includes(needle)) return false;
      switch (filter) {
        case 'all': return true;
        case 'online': return app.status === 'online';
        case 'asleep': return app.status === 'asleep';
        case 'pinned': return app.pinned;
        case 'mine': return app.role === 'owner';
      }
    }).sort((a, b) => Number(b.pinned) - Number(a.pinned));
  }, [data, filter, query]);

  const pickView = (next: AppsView) => { setView(next); saveAppsView(next); };

  if (error && !data) return <ErrorState message={error} onRetry={() => void load()} />;
  if (!data) return <LoadingState label={tr('ui.apps.loadingApps')} />;
  if (data.apps.length === 0) {
    return (
      <EmptyState icon={<AppWindow size={20} />} title={tr('ui.apps.noAppsYet')}
        desc={data.runtime === null
          ? tr('ui.apps.appsRunOnTheAgents')
          : tr('ui.apps.describeAToolDashboardOr')}
        action={<Link to="/apps/new" className="rounded-md bg-accent px-4 py-2 text-[13px] font-semibold text-accent-foreground">{tr('ui.apps.createApp')}</Link>} />
    );
  }
  return (
    <div className={cn('min-h-0 flex-1 overflow-y-auto', embedded ? 'px-3 py-3' : 'px-4 py-4 md:px-6')}>
      <div className={cn('flex flex-col gap-3', !embedded && 'md:flex-row md:items-center')}>
        <div role="tablist" aria-label={tr('ui.apps.filterApps')} className={cn('-mx-4 flex flex-none gap-1.5 overflow-x-auto px-4', !embedded && 'md:mx-0 md:px-0')}>
          {FILTERS.map((f) => (
            <button key={f.id} type="button" role="tab" aria-selected={filter === f.id} onClick={() => setFilter(f.id)}
              className={cn('h-9 flex-none whitespace-nowrap rounded-full border px-3 text-[12.5px] md:h-8',
                filter === f.id ? 'border-fg bg-fg text-bg' : 'border-line text-fg-dim hover:text-fg')}>
              {f.label}
            </button>
          ))}
        </div>
        <div className={cn('flex items-center gap-2', !embedded && 'md:ml-auto')}>
          <label className={cn('relative flex-1', !embedded && 'md:w-60 md:flex-none')}>
            <span className="sr-only">{tr('ui.apps.searchApps')}</span>
            <Search size={14} className="pointer-events-none absolute left-2.5 top-1/2 -translate-y-1/2 text-fg-dim" aria-hidden />
            <input value={query} onChange={(e) => setQuery(e.target.value)} placeholder={tr('ui.apps.searchApps')} type="search"
              className="h-10 w-full rounded-md border border-line bg-panel pl-8 pr-3 text-[13px] outline-none focus:border-fg-dim md:h-8" />
          </label>
          {!embedded && (
            <div role="radiogroup" aria-label={tr('ui.apps.showAppsAs')} className="hidden flex-none overflow-hidden rounded-md border border-line md:flex">
              {([['cards', LayoutGrid, 'Cards'], ['table', Rows3, 'Table']] as const).map(([id, Icon, label]) => (
                <button key={id} type="button" role="radio" aria-checked={view === id} title={label} aria-label={label}
                  onClick={() => pickView(id)}
                  className={cn('grid h-8 w-9 place-items-center', view === id ? 'bg-panel-2 text-fg' : 'text-fg-dim hover:text-fg')}>
                  <Icon size={15} aria-hidden />
                </button>
              ))}
            </div>
          )}
        </div>
      </div>
      {apps.length === 0 ? (
        <p className="py-16 text-center text-[13px] text-fg-dim">{tr('ui.apps.nothingMatches')}</p>
      ) : embedded ? (
        <div className="mt-2">{apps.map((app) => <PhoneRow key={app.id} app={app} />)}</div>
      ) : (
        <>
          {/* Phones always get a compact list; the toggle is for wider screens. */}
          <div className="mt-2 md:hidden">{apps.map((app) => <PhoneRow key={app.id} app={app} />)}</div>
          <div className="mt-4 hidden md:block">
            {view === 'table' ? <AppTable apps={apps} /> : (
              <div className="grid grid-cols-1 gap-4 sm:grid-cols-2 xl:grid-cols-3 2xl:grid-cols-4">
                {apps.map((app) => <AppTile key={app.id} app={app} />)}
              </div>
            )}
          </div>
        </>
      )}
    </div>
  );
}

export interface AppsProps {
  embedded?: boolean;
  initialTab?: Tab | 'images';
}

function resolveTab(raw: string | null | undefined): Tab {
  const cleaned = String(raw || '').trim().toLowerCase();
  const normalized = cleaned === 'images' ? 'media' : cleaned;
  return (TABS.find((t) => t.id === normalized)?.id ?? 'all') as Tab;
}

/** The Library: live apps agents built, the pages, media and documents they made, and the knowledge they read.
 *  The first tab, All, lists all of it together; the others show one kind. */
export default function Apps({ embedded = false, initialTab }: AppsProps = {}) {
  const [params, setParams] = useSearchParams();
  const resolvedInitialTab = resolveTab(initialTab);
  const [localTab, setLocalTab] = useState<Tab>(resolvedInitialTab);
  useEffect(() => {
    if (!embedded) return;
    setLocalTab(resolvedInitialTab);
  }, [embedded, resolvedInitialTab]);
  const tab = embedded ? localTab : resolveTab(params.get('tab'));
  const selectTab = (next: Tab) => {
    if (embedded) {
      setLocalTab(next);
      return;
    }
    setParams(next === 'all' ? {} : { tab: next }, { replace: true });
  };
  return (
    <div className="flex h-full min-h-0 flex-col">
      {embedded ? (
        <header className="flex min-h-12 flex-none items-center justify-between gap-2 border-b border-line px-4 py-2">
          <h1 className="truncate text-[15px] font-semibold tracking-tight">{tr('ui.apps.library')}</h1>
          <NewButton to="/apps/new" label={tr('ui.apps.newApp')} />
        </header>
      ) : (
        <PageHeader title={tr('ui.apps.library')} subtitle={tr('ui.apps.whatYourAgentsMadeAnd')}>
          <DockToStageButton kind="hosted_app" sub={tab === 'all' ? undefined : tab} />
          <NewButton to="/apps/new" label={tr('ui.apps.newApp')} />
        </PageHeader>
      )}
      <nav role="tablist" aria-label={tr('ui.apps.whatToShow')} className={cn('flex flex-none gap-1 overflow-x-auto border-b border-line px-2', !embedded && 'md:px-5')}>
        {TABS.map((t) => (
          <button key={t.id} type="button" role="tab" aria-selected={tab === t.id}
            onClick={() => selectTab(t.id)}
            className={cn('-mb-px whitespace-nowrap border-b-2 px-3 py-2.5 text-[13.5px]',
              tab === t.id ? 'border-accent font-medium text-fg' : 'border-transparent text-fg-dim hover:text-fg')}>
            {t.label}
          </button>
        ))}
      </nav>
      {tab === 'apps' ? <AppsTab embedded={embedded} /> : tab === 'knowledge' ? <div className="min-h-0 flex-1"><Knowledge embedded /></div> : <div className="min-h-0 flex-1"><Artifacts key={tab} kind={tab} /></div>}
    </div>
  );
}
