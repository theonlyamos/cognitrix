import { useEffect, useMemo, useRef, useState, type FormEvent, type ReactNode } from 'react';
import { useInRouterContext, useLocation } from 'react-router-dom';
import { ChevronDown, ChevronRight, Pencil, Play, Plus, Search, Trash2 } from 'lucide-react';
import { errorMessage } from '@/lib/api';
import {
  connectWithToken,
  disconnectApp,
  listApps,
  setAppOptions,
  signInWithBrowser,
  signOutServer,
  startAppSignIn,
  startServerSignIn,
  testApp,
  type AppConnection,
  type AppList,
  type CatalogApp,
  type CheckResult,
  type Provider,
} from '@/lib/apps';
import {
  deleteMcpServer,
  isConnectedApp,
  listMcpServerTools,
  listMcpServers,
  splitTools,
  testMcpServer,
  updateMcpServer,
  connectionAccess, setConnectionAccess, type ConnectionAccess,
  type McpServer,
  type McpServerList,
  type McpTestResult,
} from '@/lib/mcp';
import { Input } from '@/lib/components/ui/input';
import { Field } from '@/components/form';
import { AppSetupGuide } from '@/components/apps/AppSetupGuide';
import { CheckList } from '@/components/apps/CheckList';
import { ComposioSection } from '@/components/apps/ComposioSection';
import { AddServerModal } from '@/components/connections/AddServerModal';
import { AppTile, Switch } from '@/components/connections/parts';
import { Group, Segmented, StatusPill, SubHeading, buttonClass, primaryButtonClass, quietButtonClass } from '@/components/settings/ui';
import { cn } from '@/lib/utils';
import { tr, trn } from '@/lib/i18n';

const PROVIDER_NAMES: Record<Provider, string> = { google: 'Google', github: 'GitHub', slack: 'Slack', microsoft: 'Microsoft' };

type Filter = 'all' | 'apps' | 'servers';

/** One row of "Yours": a signed-in app, a server added by address that signs
 *  in, or a plain MCP server. */
type Mine =
  | { kind: 'app'; key: string; name: string; app: CatalogApp; conn: AppConnection }
  | { kind: 'custom'; key: string; name: string; conn: AppConnection; server?: McpServer }
  | { kind: 'server'; key: string; name: string; server: McpServer };

const needsAttention = (item: Mine) => item.kind !== 'server' && item.conn.status === 'needs_reauth' && item.conn.enabled !== false;

const matches = (query: string, ...texts: (string | null | undefined)[]) =>
  !query || texts.some((t) => (t ?? '').toLowerCase().includes(query));

function ConnectionsListWithRouter({ addSignal }: { addSignal: number }) {
  const { search } = useLocation();
  const focusServer = useMemo(() => new URLSearchParams(search).get('server')?.trim() || null, [search]);
  return <ConnectionsListInner addSignal={addSignal} focusServer={focusServer} />;
}

/** Settings › Connections › Apps and servers: everything agents can reach in
 *  one list. Signed-in apps and MCP servers first, then the apps still to connect. */
export function ConnectionsList({ addSignal = 0 }: {
  /** Bumped by the page's "Add server" button to open the add dialog. */
  addSignal?: number;
}) {
  const inRouter = useInRouterContext();
  if (inRouter) return <ConnectionsListWithRouter addSignal={addSignal} />;
  const focusServer = typeof window !== 'undefined'
    ? new URLSearchParams(window.location.search).get('server')?.trim() || null
    : null;
  return <ConnectionsListInner addSignal={addSignal} focusServer={focusServer} />;
}

function ConnectionsListInner({ addSignal = 0, focusServer = null }: {
  addSignal?: number;
  focusServer?: string | null;
}) {
  const [apps, setApps] = useState<AppList | null>(null);
  const [servers, setServers] = useState<McpServerList | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [query, setQuery] = useState('');
  const [filter, setFilter] = useState<Filter>('all');
  const [open, setOpen] = useState<string | null>(null);
  // Rows with an action in flight. Per row, so one row's action can't unlock
  // (or lock) another; the ref guards double clicks before React re-renders.
  const [busy, setBusy] = useState<ReadonlySet<string>>(() => new Set());
  const busyRef = useRef<Set<string>>(new Set());
  const markBusy = (key: string, on: boolean) => {
    if (on) busyRef.current.add(key);
    else busyRef.current.delete(key);
    setBusy(new Set(busyRef.current));
  };
  const [signingIn, setSigningIn] = useState<string | null>(null);
  const [errors, setErrors] = useState<Record<string, string>>({});
  const [checks, setChecks] = useState<Record<string, CheckResult>>({});
  // Allow / Ask / Off for each whole connection, for every agent.
  const [access, setAccess] = useState<Record<string, ConnectionAccess>>({});
  useEffect(() => { connectionAccess().then(setAccess).catch(() => {}); }, []);
  const [tools, setTools] = useState<Record<string, McpTestResult | 'loading'>>({});
  const [removing, setRemoving] = useState<string | null>(null);
  const [tokenFor, setTokenFor] = useState<string | null>(null);
  const [token, setToken] = useState('');
  const [guide, setGuide] = useState<Provider | null>(null);
  const [modal, setModal] = useState<{ server: McpServer | null } | null>(null);
  const [notice, setNotice] = useState('');

  const load = async () => {
    try {
      const [a, s] = await Promise.all([listApps(), listMcpServers()]);
      setApps(a);
      setServers(s);
      setLoadError(null);
    } catch (e) {
      setLoadError(errorMessage(e, tr('ui.connections.connectionsList.couldNotLoadYourConnections')));
    }
  };

  useEffect(() => { void load(); }, []);
  // Only a new click opens the dialog: coming back to this tab mounts the
  // list again with the old count, which must not reopen a dismissed dialog.
  const toolSeq = useRef<Record<string, number>>({});
  const toolCount = useRef(0);
  const openRef = useRef(open);
  openRef.current = open;
  const seenSignal = useRef(addSignal);
  const focusedRowRef = useRef<HTMLDivElement | null>(null);
  const scrolledFocus = useRef<string | null>(null);
  useEffect(() => {
    if (addSignal === seenSignal.current) return;
    seenSignal.current = addSignal;
    setModal({ server: null });
  }, [addSignal]);

  const mine = useMemo<Mine[]>(() => {
    if (!apps || !servers) return [];
    const list: Mine[] = [];
    for (const app of apps.apps) {
      if (app.connection && app.connection.status !== 'signed_out') list.push({ kind: 'app', key: `app:${app.id}`, name: app.name, app, conn: app.connection });
    }
    for (const conn of apps.custom) {
      // The owner's editable copy, for the time limits and headers.
      const server = servers.servers.find((s) => s.id === conn.server_id);
      list.push({ kind: 'custom', key: `srv:${conn.server_id}`, name: conn.name, conn, server });
    }
    for (const server of servers.servers) {
      if (!isConnectedApp(server)) list.push({ kind: 'server', key: `srv:${server.ref}`, name: server.name, server });
    }
    // Anything that needs a new sign-in goes first.
    return list.sort((a, b) => Number(needsAttention(b)) - Number(needsAttention(a)));
  }, [apps, servers]);

  useEffect(() => {
    if (!focusServer || scrolledFocus.current === focusServer || !focusedRowRef.current) return;
    scrolledFocus.current = focusServer;
    focusedRowRef.current.scrollIntoView?.({ block: 'nearest' });
  }, [focusServer, mine]);

  if (loadError) return <p role="alert" className="text-[12.5px] text-danger-ink">{loadError}</p>;
  if (!apps || !servers) return <p className="text-[13px] text-fg-dim">{tr('ui.connections.connectionsList.loading')}</p>;

  const setError = (key: string, message: string | null) =>
    setErrors((cur) => {
      const next = { ...cur };
      if (message) next[key] = message;
      else delete next[key];
      return next;
    });

  /** Runs an action on a row. True when it went through. */
  const run = async (key: string, action: () => Promise<{ status: string; error: string | null } | void>): Promise<boolean> => {
    if (busyRef.current.has(key)) return false;
    markBusy(key, true);
    setError(key, null);
    let ok = false;
    try {
      const result = await action();
      if (result && result.status === 'error') setError(key, result.error || tr('ui.connections.connectionsList.signInFailed'));
      else ok = true;
    } catch (e) {
      setError(key, errorMessage(e, tr('ui.connections.connectionsList.somethingWentWrongPleaseTry')));
    } finally {
      // Stay busy until the list shows the result, so the old button can't be clicked again.
      await load();
      markBusy(key, false);
    }
    return ok;
  };

  // Each request for a row's tools gets a number. Only the newest may show
  // its answer, so a slow answer from before a sign-in, an option or an edit
  // changed what the connection can do never replaces the current list.
  const newest = () => { toolCount.current += 1; return toolCount.current; };

  const loadTools = async (key: string, ref: string, fresh = false) => {
    const mine = newest();
    toolSeq.current[key] = mine;
    const current = () => toolSeq.current[key] === mine;
    setTools((t) => ({ ...t, [key]: 'loading' }));
    try {
      const result = fresh ? await testMcpServer(ref) : await listMcpServerTools(ref);
      if (!current()) return;
      setTools((t) => ({ ...t, [key]: result }));
      if (result.connected) void load();
    } catch (e) {
      if (!current()) return;
      setTools((t) => ({ ...t, [key]: { connected: false, tools: [], error: errorMessage(e, tr('ui.connections.connectionsList.couldNotReachIt')) } }));
    }
  };

  /** What the connection can do changed: forget its tools (and any answer
   *  still on its way), and list them again when the row is open. */
  const toolsChanged = (key: string, ref?: string | null) => {
    toolSeq.current[key] = newest();
    if (ref && openRef.current === key) void loadTools(key, ref);
    else setTools((t) => { const next = { ...t }; delete next[key]; return next; });
  };

  const toggleOpen = (item: Mine) => {
    const next = open === item.key ? null : item.key;
    setOpen(next);
    setRemoving(null);
    if (!next || tools[item.key]) return;
    // Listing tools connects to the server, so only do it for ones that are on and signed in.
    if (item.kind === 'server' ? item.server.enabled : item.conn.status === 'connected' && item.conn.enabled) {
      void loadTools(item.key, item.kind === 'server' ? item.server.ref : item.conn.server_id);
    }
  };

  // A new sign-in can grant (or lose) tools: the list from before is out of date.
  const connect = async (app: CatalogApp) => {
    const key = `app:${app.id}`;
    setSigningIn(key);
    try {
      const ok = await run(key, () => signInWithBrowser(() => startAppSignIn(app.id)));
      toolsChanged(key, ok ? app.connection?.server_id : null);
    } finally {
      setSigningIn((cur) => (cur === key ? null : cur));
    }
  };
  const signIn = async (conn: AppConnection) => {
    const key = `srv:${conn.server_id}`;
    setSigningIn(key);
    try {
      const ok = await run(key, () => signInWithBrowser(() => startServerSignIn(conn.server_id)));
      toolsChanged(key, ok ? conn.server_id : null);
    } finally {
      setSigningIn((cur) => (cur === key ? null : cur));
    }
  };

  const saveToken = (app: CatalogApp) => (e: FormEvent) => {
    e.preventDefault();
    void run(`app:${app.id}`, async () => {
      await connectWithToken(app.id, token);
      setToken('');
      setTokenFor(null);
    }).then(() => toolsChanged(`app:${app.id}`));
  };

  const openGuide = (provider: Provider) => {
    setGuide(provider);
    requestAnimationFrame(() => document.getElementById('app-setup')?.scrollIntoView?.({ block: 'start', behavior: 'smooth' }));
  };

  const q = query.trim().toLowerCase();
  const shownMine = mine.filter((item) => {
    if (filter === 'apps' && item.kind !== 'app') return false;
    if (filter === 'servers' && item.kind === 'app') return false;
    if (item.kind === 'server') return matches(q, item.name, item.server.description, item.server.url, item.server.command);
    return matches(q, item.name, item.conn.account, item.conn.url, item.kind === 'app' ? item.app.description : '');
  });
  const more = filter === 'servers' ? [] : apps.apps
    .filter((app) => !app.connection || app.connection.status === 'signed_out')
    .filter((app) => matches(q, app.name, app.description, app.category));
  const googleNote = apps.is_admin && more.some((a) => a.provider === 'google' && a.available);

  const accessRow = (item: Mine) => {
    const id = item.kind === 'server' ? item.server.id : item.conn.server_id;
    const editable = item.kind === 'server' ? item.server.can_edit : item.kind === 'custom' ? item.server?.can_edit !== false : true;
    if (!id || !editable) return null;
    const value = access[id] || 'auto';
    return (
      <label className="flex flex-wrap items-center gap-x-3 gap-y-1.5 text-[12.5px]">
        <span className="min-w-0 flex-1 basis-[220px]">
          {tr('ui.connections.connectionsList.whatAgentsMayDoHere')}
          <span className="block text-[12px] leading-snug text-fg-dim">
            {value === 'off' ? tr('ui.connections.connectionsList.noAgentCanUseThis')
              : value === 'ask' ? tr('ui.connections.connectionsList.agentsAskYouBeforeEach')
              : value === 'allow' ? tr('ui.connections.connectionsList.agentsActWithoutAskingUnless')
              : tr('ui.connections.connectionsList.eachAgentFollowsItsOwn')}
          </span>
        </span>
        <select value={value} aria-label={tr('ui.connections.connectionsList.whatAgentsMayDoWith', { name: item.name })}
          className="h-8 rounded-lg border border-line bg-bg px-2 text-[12.5px] text-fg focus:border-accent"
          onChange={(e) => {
            const next = e.target.value as ConnectionAccess;
            const before = value;
            setAccess((all) => ({ ...all, [id]: next }));
            setConnectionAccess(id, next).catch(() => setAccess((all) => ({ ...all, [id]: before })));
          }}>
          <option value="auto">{tr('ui.connections.connectionsList.followEachAgent')}</option>
          <option value="allow">{tr('ui.connections.connectionsList.alwaysAllow')}</option>
          <option value="ask">{tr('ui.connections.connectionsList.askFirst')}</option>
          <option value="off">{tr('ui.connections.connectionsList.offForAgents')}</option>
        </select>
      </label>
    );
  };

  const toolsBlock = (item: Mine) => {
    const state = tools[item.key];
    if (!state) return null;
    if (state === 'loading') return <p className="text-[12px] text-fg-dim">{tr('ui.connections.connectionsList.connecting')}</p>;
    if (!state.connected) return <p role="alert" className="text-[12px] text-danger-ink">{state.error || tr('ui.connections.connectionsList.couldNotConnect')}</p>;
    const { free, asks } = splitTools(state.tools);
    return (
      <div className="space-y-1.5" role="status" aria-label={tr('ui.connections.connectionsList.nameTools', { name: item.name })}>
        <p className="text-[12px] text-fg-dim">
          {trn(state.tools.length, 'ui.count.tools_one', 'ui.count.tools_other')}
          {state.tools.length > 0 && tr('ui.connections.connectionsList.lengthRunWithoutAskingLength2', { length: free.length, length2: asks.length })}
        </p>
        <ul className="flex flex-wrap gap-1.5">
          {state.tools.map((t) => (
            <li key={t.name} title={t.description || undefined}
              className={cn('rounded px-1.5 py-0.5 font-mono text-[11px]', asks.includes(t) ? 'bg-warn/15 text-warn-ink' : 'bg-panel-2 text-fg-dim')}>
              {t.name}{asks.includes(t) && <span className="sr-only">{' '}{tr('ui.connections.connectionsList.asksFirst')}</span>}
            </li>
          ))}
        </ul>
      </div>
    );
  };

  const tokenForm = (app: CatalogApp, working: boolean, className: string) => (
    <form onSubmit={saveToken(app)} className={cn('flex flex-wrap items-end gap-2', className)} aria-label={tr('ui.connections.connectionsList.nameToken', { name: app.name })}>
      <div className="min-w-[220px] flex-1">
        <Field label={tr('ui.connections.connectionsList.accessToken')} hint={app.token_help || undefined}>
          <Input type="password" autoComplete="off" value={token} onChange={(e) => setToken(e.target.value)} placeholder="ghp_…" />
        </Field>
      </div>
      <button type="submit" disabled={!token.trim() || working} className={buttonClass}>{tr('ui.connections.connectionsList.saveToken')}</button>
    </form>
  );

  const removeButtons = (key: string, what: 'disconnect' | 'remove', onRemove: () => void) => removing === key ? (
    <>
      <button type="button" disabled={busy.has(key)} onClick={onRemove}
        className={cn(buttonClass, 'border-danger/40 text-danger-ink')}>{what === 'remove' ? tr('ui.connections.connectionsList.yesRemove') : tr('ui.connections.connectionsList.yesDisconnect')}</button>
      <button type="button" onClick={() => setRemoving(null)} className={quietButtonClass}>{tr('ui.connections.connectionsList.trUiConnectionsConnectionslistKeepit')}</button>
    </>
  ) : (
    <button type="button" onClick={() => setRemoving(key)} className={cn(quietButtonClass, 'gap-1.5 text-danger-ink hover:text-danger-ink')}>
      <Trash2 size={13} aria-hidden />{what === 'remove' ? tr('ui.connections.connectionsList.remove') : tr('ui.connections.connectionsList.disconnect')}
    </button>
  );

  const row = (item: Mine) => {
    const expanded = open === item.key;
    const working = busy.has(item.key);
    const stale = item.kind !== 'server' && item.conn.status === 'needs_reauth';
    const counted = tools[item.key];
    const count = counted && counted !== 'loading' && counted.connected ? counted.tools.length : null;
    let sub: ReactNode;
    let pill: ReactNode = null;
    let tag: string | null = null;
    let control: ReactNode = null;
    let subMono = false;
    let dot: 'ok' | 'warn' | null = null;

    if (item.kind === 'server') {
      const s = item.server;
      tag = s.transport === 'stdio' ? 'local' : 'remote';
      subMono = !s.description && Boolean(s.command || s.url);
      sub = s.description || (s.transport === 'stdio' ? [s.command, ...s.args].filter(Boolean).join(' ') : s.url) || (s.shared ? tr('ui.connections.connectionsList.sharedWithEveryone') : '');
      pill = !s.enabled ? <StatusPill tone="off">{tr('ui.connections.connectionsList.off')}</StatusPill>
        : s.connected ? <StatusPill tone="ok">{s.transport === 'stdio' ? tr('ui.connections.connectionsList.running') : tr('ui.connections.connectionsList.connected')}</StatusPill> : null;
      dot = s.enabled && s.connected ? 'ok' : null;
      control = s.can_edit && (
        <Switch label={tr('ui.connections.connectionsList.nameOn', { name: s.name })} checked={s.enabled} disabled={working}
          onChange={(enabled) => void run(item.key, async () => { await updateMcpServer(s.id!, { enabled }); }).then(() => toolsChanged(item.key, enabled ? s.ref : null))} />
      );
    } else {
      const c = item.conn;
      const disabled = c.enabled === false;
      const canEdit = item.kind === 'custom' ? item.server?.can_edit !== false : true;
      if (item.kind === 'custom') tag = 'remote';
      subMono = item.kind === 'custom' && !(c.status !== 'signed_out' && c.account);
      sub = c.status !== 'signed_out' && c.account ? tr('ui.connections.connectionsList.signedInAsAccount', { account: c.account }) : item.kind === 'app' ? item.app.description : c.url;
      if (disabled) {
        pill = <StatusPill tone="off">{tr('ui.connections.connectionsList.off')}</StatusPill>;
        dot = null;
        control = canEdit ? (
          <button type="button" disabled={working} className={buttonClass}
            aria-label={`${tr('ui.connections.connectionsList.enable')} ${item.name}`}
            onClick={() => void run(item.key, async () => { await updateMcpServer(c.server_id, { enabled: true }); }).then((ok) => {
              if (ok) toolsChanged(item.key, c.status === 'connected' ? c.server_id : null);
            })}>
            {tr('ui.connections.connectionsList.enable')}
          </button>
        ) : null;
      } else {
        pill = stale ? <StatusPill tone="warn">{tr('ui.connections.connectionsList.needsReconnect')}</StatusPill>
          : c.status === 'signed_out' ? <StatusPill tone="off">{tr('ui.connections.connectionsList.signedOut')}</StatusPill>
          : <StatusPill tone="ok">{tr('ui.connections.connectionsList.connected')}</StatusPill>;
        dot = stale ? 'warn' : c.status === 'connected' ? 'ok' : null;
        if (stale || c.status === 'signed_out') {
          const can = item.kind === 'custom' || item.app.available;
          const primary = can ? (
            <button type="button" disabled={working} className={stale ? primaryButtonClass : buttonClass}
              aria-label={`${stale ? tr('ui.connections.connectionsList.reconnect') : tr('ui.connections.connectionsList.signIn')} ${item.name}`}
              onClick={() => void (item.kind === 'app' ? connect(item.app) : signIn(c))}>
              {signingIn === item.key ? tr('ui.connections.connectionsList.waitingForSignIn') : stale ? tr('ui.connections.connectionsList.reconnect') : tr('ui.connections.connectionsList.signIn')}
            </button>
          ) : item.kind === 'app' && item.app.token_help ? (
            // No browser sign-in on this server: a new token is the way back in.
            <button type="button" className={stale ? primaryButtonClass : buttonClass}
              onClick={() => { setOpen(item.key); setTokenFor(item.app.id); setToken(''); }}>
              {tr('ui.connections.connectionsList.useAToken')}
            </button>
          ) : null;
          const disableBtn = stale && canEdit ? (
            <button type="button" disabled={working} className={buttonClass}
              aria-label={`${tr('ui.connections.connectionsList.disable')} ${item.name}`}
              onClick={() => void run(item.key, async () => { await updateMcpServer(c.server_id, { enabled: false }); }).then((ok) => {
                if (ok) toolsChanged(item.key, null);
              })}>
              {tr('ui.connections.connectionsList.disable')}
            </button>
          ) : null;
          if (primary && disableBtn) {
            control = (
              <div className="flex flex-none items-center gap-2">
                {primary}
                {disableBtn}
              </div>
            );
          } else {
            control = primary || disableBtn;
          }
        }
      }
    }

    const itemServerId = item.kind === 'server' ? (item.server.id ?? item.server.ref) : item.conn.server_id;
    const highlighted = Boolean(focusServer && itemServerId === focusServer);

    return (
      <div
        key={item.key}
        ref={highlighted ? focusedRowRef : undefined}
        data-highlighted={highlighted ? 'true' : undefined}
        className={cn(expanded && 'bg-panel-2/40', highlighted && 'bg-accent/10 ring-1 ring-inset ring-accent/40')}
      >
        <div className="flex items-center gap-3 px-3.5 py-2.5">
          <span className="relative flex-none">
            <AppTile id={item.kind === 'app' ? item.app.id : ''} name={item.name} />
            {/* On phones the status pill gives way to a dot on the tile. */}
            {dot && <span aria-hidden className={cn('absolute -right-1 -top-1 h-2.5 w-2.5 rounded-full border-2 border-panel sm:hidden', dot === 'ok' ? 'bg-ok' : 'bg-warn')} />}
          </span>
          <button type="button" aria-expanded={expanded} aria-label={tr('ui.connections.connectionsList.nameDetails', { name: item.name })} onClick={() => toggleOpen(item)}
            className="min-w-0 flex-1 text-left">
            <span className="flex flex-wrap items-center gap-x-2 text-[13.5px] font-medium">
              <span className={cn(item.kind !== 'app' && 'font-mono')}>{item.name}</span>
              {tag && <span className="rounded bg-panel-2 px-1.5 font-mono text-[10.5px] font-normal text-fg-dim">{tag}</span>}
              {item.kind === 'server' && item.server.shared && (
                <span className="rounded border border-line px-1.5 text-[11px] font-normal text-fg-dim">
                  {item.server.source === 'config_file' ? tr('ui.connections.connectionsList.sharedMcpJson') : tr('ui.connections.connectionsList.shared')}
                </span>
              )}
            </span>
            <span className={cn('mt-0.5 block truncate text-[12px] font-normal text-fg-dim', subMono && 'font-mono')}>{sub}</span>
          </button>
          {count !== null && <span className="hidden flex-none text-[12px] text-fg-dim sm:block">{trn(count, 'ui.count.tools_one', 'ui.count.tools_other')}</span>}
          {pill && <span className="hidden flex-none sm:block">{pill}</span>}
          {control}
          <button type="button" tabIndex={-1} aria-hidden onClick={() => toggleOpen(item)} className="grid h-8 w-7 flex-none place-items-center text-fg-dim hover:text-fg">
            {expanded ? <ChevronDown size={16} /> : <ChevronRight size={16} />}
          </button>
        </div>

        {expanded && (
          <div className="space-y-3 px-3.5 pb-3.5 sm:pl-[62px]">
            {item.kind === 'app' && (item.app.options || []).map((option) => {
              const chosen = (item.conn.options || []).includes(option.id);
              const pending = chosen && !stale && (item.conn.pending_options || []).includes(option.id);
              return (
                <div key={option.id} className="flex flex-wrap items-start gap-x-3 gap-y-1.5">
                  <label className="flex min-w-0 flex-1 basis-[220px] cursor-pointer items-start gap-2 text-[12.5px]">
                    <input type="checkbox" className="mt-0.5 h-3.5 w-3.5 flex-none accent-[var(--accent)]" checked={chosen} disabled={working}
                      onChange={(e) => void run(item.key, async () => {
                        const current = item.conn.options || [];
                        await setAppOptions(item.app.id, e.target.checked ? [...current, option.id] : current.filter((o) => o !== option.id));
                        // The option decides which tools agents get: list them again.
                        toolsChanged(item.key, item.conn.status === 'connected' && item.conn.enabled ? item.conn.server_id : null);
                      })} />
                    <span>
                      {option.label}
                      <span className="block text-[12px] leading-snug text-fg-dim">{option.description}</span>
                    </span>
                  </label>
                  {pending && (
                    <button type="button" disabled={working} onClick={() => void connect(item.app)} className={buttonClass}>
                      {signingIn === item.key ? tr('ui.connections.connectionsList.waitingForSignIn') : tr('ui.connections.connectionsList.reconnectToAllow')}
                    </button>
                  )}
                </div>
              );
            })}
            {item.kind === 'app' && tokenFor === item.app.id && tokenForm(item.app, working, '')}
            {accessRow(item)}
            {toolsBlock(item)}
            {item.kind === 'app' && checks[item.key] && <CheckList result={checks[item.key]} label={tr('ui.connections.connectionsList.nameTest', { name: item.name })} />}
            <div className="flex flex-wrap items-center gap-2">
              {item.kind === 'app' && !stale && (
                <button type="button" disabled={working || !item.conn.enabled} aria-label={tr('ui.connections.connectionsList.testName', { name: item.name })} className={cn(buttonClass, 'gap-1.5')}
                  onClick={() => void run(item.key, async () => { const r = await testApp(item.app.id); setChecks((c) => ({ ...c, [item.key]: r })); })}>
                  <Play size={12} aria-hidden />{tr('ui.connections.connectionsList.test')}
                </button>
              )}
              {item.kind === 'server' && (
                <button type="button" disabled={tools[item.key] === 'loading' || !item.server.enabled} aria-label={tr('ui.connections.connectionsList.testName', { name: item.name })} className={cn(buttonClass, 'gap-1.5')}
                  onClick={() => void loadTools(item.key, item.server.ref, true)}>
                  <Play size={12} aria-hidden />{tools[item.key] === 'loading' ? tr('ui.connections.connectionsList.connecting') : tr('ui.connections.connectionsList.test')}
                </button>
              )}
              {item.kind === 'server' && item.server.can_edit && (
                <button type="button" onClick={() => setModal({ server: item.server })} className={cn(buttonClass, 'gap-1.5')}>
                  <Pencil size={13} aria-hidden />{tr('ui.connections.connectionsList.edit')}
                </button>
              )}
              {item.kind === 'custom' && item.server?.can_edit && (
                <button type="button" onClick={() => setModal({ server: item.server! })} className={cn(buttonClass, 'gap-1.5')}>
                  <Pencil size={13} aria-hidden />{tr('ui.connections.connectionsList.edit')}
                </button>
              )}
              {item.kind === 'app' && item.app.token_help && (stale || item.conn.status === 'signed_out') && (
                <button type="button" onClick={() => { setTokenFor(tokenFor === item.app.id ? null : item.app.id); setToken(''); }} className={buttonClass}>
                  {tr('ui.connections.connectionsList.useAToken')}
                </button>
              )}
              {item.kind === 'custom' && item.conn.status === 'connected' && (
                <button type="button" disabled={working} onClick={() => void run(item.key, () => signOutServer(item.conn.server_id)).then(() => toolsChanged(item.key))} className={buttonClass}>{tr('ui.connections.connectionsList.signOut')}</button>
              )}
              {item.kind === 'app' && removeButtons(item.key, 'disconnect', () => { setRemoving(null); void run(item.key, () => disconnectApp(item.app.id)).then(() => toolsChanged(item.key)); })}
              {item.kind === 'custom' && removeButtons(item.key, 'remove', () => { setRemoving(null); setOpen(null); void run(item.key, () => deleteMcpServer(item.conn.server_id)); })}
              {item.kind === 'server' && item.server.can_edit && removeButtons(item.key, 'remove', () => { setRemoving(null); setOpen(null); void run(item.key, () => deleteMcpServer(item.server.id!)); })}
              {item.kind === 'server' && !item.server.can_edit && (
                <span className="text-[12px] text-fg-dim">
                  {item.server.source === 'config_file' ? tr('ui.connections.connectionsList.setUpInMcpJson') : tr('ui.connections.connectionsList.sharedByAnAdmin')}
                </span>
              )}
            </div>
          </div>
        )}
        {errors[item.key] && <p role="alert" className="px-3.5 pb-2.5 text-[12px] text-danger-ink sm:pl-[62px]">{errors[item.key]}</p>}
      </div>
    );
  };

  return (
    <div>
      <div className="mb-3 flex flex-wrap items-center gap-2">
        <div className="relative w-full flex-1 sm:w-auto sm:min-w-[200px] sm:max-w-[340px]">
          <Search size={14} aria-hidden className="pointer-events-none absolute left-3 top-1/2 -translate-y-1/2 text-fg-dim" />
          <Input type="search" aria-label={tr('ui.connections.connectionsList.searchAppsAndServers')} placeholder={tr('ui.connections.connectionsList.searchAppsAndServers')} value={query}
            onChange={(e) => setQuery(e.target.value)} className="pl-8" />
        </div>
        <span className="hidden flex-1 sm:block" />
        <Segmented label={tr('ui.connections.connectionsList.show')} value={filter} onChange={setFilter}
          options={[{ value: 'all', label: tr('ui.connections.connectionsList.all') }, { value: 'apps', label: tr('ui.connections.connectionsList.apps') }, { value: 'servers', label: tr('ui.connections.connectionsList.customServers') }]} />
      </div>
      {notice && <p role="alert" className="mb-3 text-[12.5px] text-warn-ink">{notice}</p>}

      <SubHeading>{tr('ui.connections.connectionsList.yoursLength', { length: shownMine.length })}</SubHeading>
      {shownMine.length > 0 ? (
        <Group>{shownMine.map(row)}</Group>
      ) : (
        <div className="rounded-[12px] border border-dashed border-line px-4 py-5 text-center">
          <p className="text-[13px] text-fg-dim">
            {q || filter !== 'all' ? tr('ui.connections.connectionsList.nothingHereMatches') : tr('ui.connections.connectionsList.nothingConnectedYetConnectAn')}
          </p>
          <button type="button" onClick={() => setModal({ server: null })} className={cn(buttonClass, 'mt-3 gap-1.5')}>
            <Plus size={14} aria-hidden />{tr('ui.connections.connectionsList.addAnMcpServer')}
          </button>
        </div>
      )}

      {more.length > 0 && (
        <>
          <SubHeading className="mt-7">{tr('ui.connections.connectionsList.moreAppsLength', { length: more.length })}</SubHeading>
          {googleNote && (
            <p className="-mt-1 mb-2 text-[12px] leading-relaxed text-fg-dim">
              {tr('ui.connections.connectionsList.googleSAppServersAre')}{' '}
              <button type="button" onClick={() => openGuide('google')} className="underline underline-offset-2 hover:text-fg">{tr('ui.connections.connectionsList.seeTheSteps')}</button>
            </p>
          )}
          <Group>
            {more.map((app) => {
              const key = `app:${app.id}`;
              const working = busy.has(key);
              return (
                <div key={app.id} className="px-3.5 py-2.5">
                  <div className="flex flex-wrap items-center gap-x-3 gap-y-2">
                    <AppTile id={app.id} name={app.name} />
                    <div className="min-w-0 flex-1 basis-[160px]">
                      <div className="text-[13.5px] font-medium">{app.name}</div>
                      <div className="mt-0.5 text-[12px] leading-snug text-fg-dim">{app.description}</div>
                    </div>
                    <div className="flex flex-none flex-wrap items-center gap-2">
                      {app.token_help && (
                        <button type="button" onClick={() => { setTokenFor(tokenFor === app.id ? null : app.id); setToken(''); }} className={quietButtonClass}>
                          {tr('ui.connections.connectionsList.useAToken')}
                        </button>
                      )}
                      {app.available ? (
                        <button type="button" disabled={working} aria-label={tr('ui.connections.connectionsList.connectName', { name: app.name })} onClick={() => void connect(app)} className={buttonClass}>
                          {working ? tr('ui.connections.connectionsList.waitingForSignIn') : tr('ui.connections.connectionsList.connect')}
                        </button>
                      ) : (
                        !app.token_help && <span className="text-[12px] text-fg-dim">{tr('ui.connections.connectionsList.notSetUpOnThis')}</span>
                      )}
                    </div>
                  </div>
                  {!app.available && apps.is_admin && (
                    <p className="mt-2 text-[12px] leading-relaxed text-fg-dim sm:pl-12">
                      {app.provider ? (
                        <button type="button" onClick={() => openGuide(app.provider as Provider)} className="underline underline-offset-2 hover:text-fg">
                          {tr('ui.connections.connectionsList.setUpItemSignIn', { item: PROVIDER_NAMES[app.provider] })}
                        </button>
                      ) : app.setup}
                    </p>
                  )}
                  {tokenFor === app.id && tokenForm(app, working, 'mt-3 sm:pl-12')}
                  {errors[key] && <p role="alert" className="mt-2 text-[12px] text-danger-ink sm:pl-12">{errors[key]}</p>}
                </div>
              );
            })}
          </Group>
        </>
      )}

      {filter !== 'servers' && apps.composio && (
        <div className="mt-7"><ComposioSection state={apps.composio} onChanged={load} /></div>
      )}
      {apps.is_admin && <div className="mt-7"><AppSetupGuide open={guide} onOpen={setGuide} onChanged={load} /></div>}

      <AddServerModal
        open={modal !== null}
        server={modal?.server}
        canAddLocal={servers.can_add_local}
        canAddShared={servers.can_add_shared}
        onClose={() => setModal(null)}
        onSaved={(problem, closed) => {
          const edited = modal?.server;
          // Saved by a dialog that was closed meanwhile: refresh the list, and
          // leave whatever dialog is open now alone.
          if (!closed) {
            if (edited) toolsChanged(`srv:${edited.ref}`);
            setModal(null);
          }
          setNotice(problem ?? '');
          void load();
        }}
      />
    </div>
  );
}
