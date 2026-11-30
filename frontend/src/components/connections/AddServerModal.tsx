import { useEffect, useRef, useState, type KeyboardEvent, type ReactNode } from 'react';
import { Check, ChevronDown, ChevronRight, ClipboardPaste, Globe, Play, SquareTerminal, X } from 'lucide-react';
import { errorMessage } from '@/lib/api';
import { addCustomApp, signInWithBrowser } from '@/lib/apps';
import {
  KEEP_SECRET,
  addMcpServer,
  checkMcpServer,
  splitTools,
  updateMcpServer,
  type McpCheckResult,
  type McpServer,
  type McpServerInput,
} from '@/lib/mcp';
import { cleanName, nameFromUrl, parsePastedServer, type PastedServer } from '@/lib/pasteServer';
import { Input } from '@/lib/components/ui/input';
import { Select } from '@/lib/components/ui/select';
import { Field } from '@/components/form';
import { Modal } from '@/components/meetings/Overlay';
import { buttonClass, primaryButtonClass, quietButtonClass } from '@/components/settings/ui';
import { Switch } from '@/components/connections/parts';
import { cn } from '@/lib/utils';
import { tr, trn } from '@/lib/i18n';

interface Pair { key: string; value: string }

type Kind = 'web' | 'local';
type SignIn = 'auto' | 'own' | 'none';

interface Draft {
  kind: Kind;
  name: string;
  /** False once the person types a name, so the address stops renaming it. */
  autoName: boolean;
  description: string;
  url: string;
  transport: 'auto' | 'http' | 'sse';
  signIn: SignIn;
  clientId: string;
  clientSecret: string;
  headers: Pair[];
  command: string;
  args: string[];
  env: Pair[];
  cwd: string;
  timeout: string;
  toolMinutes: string;
  /** The saved limit and how it was shown, so an untouched field saves the
   *  exact seconds back (10 seconds shows as 0.2 minutes). */
  toolSaved: { minutes: string; seconds: number } | null;
  restart: boolean;
  shared: boolean;
}

const BLANK: Pair[] = [{ key: '', value: '' }];

const EMPTY: Draft = {
  kind: 'web', name: '', autoName: true, description: '', url: '', transport: 'auto', signIn: 'auto',
  clientId: '', clientSecret: '', headers: BLANK, command: '', args: [], env: BLANK, cwd: '',
  timeout: '30', toolMinutes: '', toolSaved: null, restart: true, shared: false,
};

const pairs = (values: Record<string, string> | undefined): Pair[] => {
  const list = Object.entries(values ?? {}).map(([key, value]) => ({ key, value }));
  return list.length ? list : BLANK;
};

function draftFromServer(server: McpServer): Draft {
  // Stored values never come back, so existing names start as "keep".
  const keep = (names: string[]) => (names.length ? names.map((key) => ({ key, value: KEEP_SECRET })) : BLANK);
  const toolMinutes = server.tool_timeout ? minutesText(server.tool_timeout) : '';
  return {
    ...EMPTY,
    kind: server.transport === 'stdio' ? 'local' : 'web',
    name: server.name,
    autoName: false,
    description: server.description,
    url: server.url ?? '',
    transport: server.transport === 'stdio' ? 'auto' : server.transport,
    signIn: 'none',
    headers: keep(server.header_names),
    command: server.command ?? '',
    args: [...server.args],
    env: keep(server.env_names),
    cwd: server.cwd ?? '',
    timeout: String(server.timeout || 30),
    toolMinutes,
    toolSaved: server.tool_timeout ? { minutes: toolMinutes, seconds: server.tool_timeout } : null,
    restart: server.restart !== false,
    shared: server.shared,
  };
}

const minutesText = (seconds: number) => String(Math.round(seconds / 6) / 10);

function draftFromPaste(pasted: PastedServer, before: Draft): Draft {
  // Time limits and "start again" from a pasted Cognitrix config are kept.
  const toolMinutes = pasted.toolTimeout ? minutesText(pasted.toolTimeout) : '';
  const base: Draft = {
    ...EMPTY, shared: before.shared, name: pasted.name, description: pasted.description ?? '',
    timeout: pasted.timeout ? String(Math.round(pasted.timeout)) : EMPTY.timeout,
    toolMinutes,
    toolSaved: pasted.toolTimeout ? { minutes: toolMinutes, seconds: Math.round(pasted.toolTimeout) } : null,
    restart: pasted.restart ?? true,
  };
  if (pasted.kind === 'web') {
    return { ...base, kind: 'web', url: pasted.url ?? '', transport: pasted.transport ?? 'auto', headers: pairs(pasted.headers) };
  }
  return {
    ...base, kind: 'local', command: pasted.command ?? '',
    args: pasted.args ?? [], env: pairs(pasted.env), cwd: pasted.cwd ?? '',
  };
}

const toRecord = (list: Pair[]): Record<string, string> =>
  Object.fromEntries(list.filter((p) => p.key.trim() && p.value !== '').map((p) => [p.key.trim(), p.value]));

const seconds = (text: string, fallback: number): number => {
  const n = Math.round(Number(text));
  return Number.isFinite(n) && n > 0 ? n : fallback;
};

const toolSeconds = (minutes: string): number | null => {
  const n = Number(minutes);
  return Number.isFinite(n) && n > 0 ? Math.round(n * 60) : null;
};

function inputFrom(draft: Draft): McpServerInput {
  const local = draft.kind === 'local';
  return {
    name: draft.name.trim(),
    transport: local ? 'stdio' : draft.transport,
    description: draft.description,
    url: local ? null : draft.url.trim(),
    headers: local ? {} : toRecord(draft.headers),
    command: local ? draft.command.trim() : null,
    args: local ? draft.args : [],
    env: local ? toRecord(draft.env) : {},
    cwd: local ? draft.cwd.trim() : null,
    timeout: seconds(draft.timeout, 30),
    tool_timeout: draft.toolSaved && draft.toolSaved.minutes === draft.toolMinutes ? draft.toolSaved.seconds : toolSeconds(draft.toolMinutes),
    restart: draft.restart,
  };
}

/** Add (or edit) an MCP server: paste anything, change what was filled in,
 *  open Advanced settings only when needed, and try it before saving. */
export function AddServerModal({ open, server, canAddLocal, canAddShared, onClose, onSaved }: {
  open: boolean;
  /** Set to edit a saved server. */
  server?: McpServer | null;
  canAddLocal: boolean;
  canAddShared: boolean;
  onClose: () => void;
  /** ``closed`` is true when the dialog was closed (or reopened for another
   *  server) while the save ran: the list should refresh, nothing more. */
  onSaved: (problem?: string, closed?: boolean) => void;
}) {
  const [draft, setDraft] = useState<Draft>(EMPTY);
  const [pasteText, setPasteText] = useState('');
  const [pasted, setPasted] = useState<PastedServer | 'unreadable' | null>(null);
  const [advanced, setAdvanced] = useState(false);
  const [check, setCheck] = useState<McpCheckResult | null>(null);
  const [busy, setBusy] = useState<'check' | 'save' | null>(null);
  const [error, setError] = useState('');

  // Counts each time the dialog opens, closes or changes server. A save or
  // test that began before the latest change belongs to a dialog that is
  // gone: it must not add a server, or close or fill in the dialog open now.
  const session = useRef(0);
  useEffect(() => {
    session.current += 1;
    if (!open) return;
    setDraft(server ? draftFromServer(server) : EMPTY);
    setPasteText(''); setPasted(null); setAdvanced(false); setCheck(null); setBusy(null); setError('');
  }, [open, server]);

  // A test answers for the draft it was asked about. If the form changed
  // while it ran, the answer is dropped instead of shown against (and used
  // to save) a different server.
  const latest = useRef(draft);
  latest.current = draft;

  const editing = Boolean(server?.id);
  const local = draft.kind === 'local';
  const set = (patch: Partial<Draft>) => { setDraft((d) => ({ ...d, ...patch })); setCheck(null); };

  const onPaste = (text: string) => {
    setPasteText(text);
    setCheck(null);
    setError('');
    if (!text.trim()) { setPasted(null); return; }
    const found = parsePastedServer(text);
    if (!found) {
      // What was filled in from the paste before no longer matches the box:
      // empty it, so Add can't save the earlier server by mistake.
      if (pasted && pasted !== 'unreadable') setDraft((d) => ({ ...EMPTY, shared: d.shared }));
      setPasted('unreadable');
      return;
    }
    setPasted(found);
    setDraft((d) => draftFromPaste(found, d));
  };

  const setUrl = (url: string) => set({ url, ...(draft.autoName ? { name: nameFromUrl(url.trim()) } : {}) });

  const blockedLocal = local && !canAddLocal && !editing;
  const ready = Boolean(draft.name.trim()) && (local ? Boolean(draft.command.trim()) : Boolean(draft.url.trim())) && !blockedLocal;

  const runCheck = async () => {
    setBusy('check');
    setError('');
    const asked = draft;
    const mine = session.current;
    const current = () => session.current === mine && latest.current === asked;
    try {
      const result = await checkMcpServer({ ...inputFrom(asked), shared: asked.shared, id: server?.id ?? null });
      if (current()) setCheck(result);
    } catch (e) {
      if (!current()) return;
      setCheck(null);
      setError(errorMessage(e, tr('ui.connections.addServerModal.couldNotTestTheServer')));
    } finally {
      if (session.current === mine) setBusy(null);
    }
  };

  const save = async () => {
    if (!ready) return;
    setBusy('save');
    setError('');
    const input = inputFrom(draft);
    const mine = session.current;
    // False once Cancel was pressed (or the dialog moved on to another server).
    const wanted = () => session.current === mine;
    // Something was saved: tell the list, without touching a dialog that isn't this one any more.
    const done = (problem?: string) => {
      if (!wanted()) onSaved(problem, true);
      else if (problem) onSaved(problem);
      else onSaved();
    };
    let added = false;
    try {
      if (server?.id) {
        await updateMcpServer(server.id, input);
        done();
        return;
      }
      const plain = () => addMcpServer({ ...input, shared: draft.shared });
      const own = draft.signIn === 'own';
      const isToken = (k: string) => k.toLowerCase() === 'authorization';
      const hasToken = Object.keys(input.headers ?? {}).some(isToken);
      // A token in the headers is the sign-in, unless the person chose to sign in with their own OAuth app.
      const noSignIn = local || draft.signIn === 'none' || (hasToken && !own) || (draft.signIn === 'auto' && check !== null && !check.needs_sign_in);
      if (noSignIn) {
        await plain();
        done();
        return;
      }
      // The server may ask for a sign-in: the browser window has to open from
      // this click, so it is opened first and closed again if nothing asks.
      let problem: string | undefined;
      const result = await signInWithBrowser(async () => {
        // Checked as the server will be saved: a shared one reads no personal saved sign-ins.
        const asks = own || (await checkMcpServer({ ...input, shared: draft.shared })).needs_sign_in;
        // Cancelled while that check ran: nothing has been added, and nothing will be.
        if (!wanted()) return null;
        if (!asks) {
          await plain();
          added = true;
          return null;
        }
        const app = await addCustomApp(input.name, input.url ?? '', {
          description: input.description, timeout: input.timeout, tool_timeout: input.tool_timeout,
          transport: draft.transport, sign_in: own,
          ...(own ? { client_id: draft.clientId.trim(), client_secret: draft.clientSecret.trim() } : {}),
        });
        added = true;
        // The sign-in is the Authorization header from here on: a typed one is left out.
        const extra = Object.fromEntries(Object.entries(input.headers ?? {}).filter(([k]) => !isToken(k)));
        if (Object.keys(extra).length) await updateMcpServer(app.connection.server_id, { headers: extra });
        problem = app.error;
        return app.flow;
      });
      if (!added) return;
      if (problem) done(tr('ui.connections.addServerModal.addedButSignInCouldn', { problem }));
      else if (result.status === 'error') done(result.error || tr('ui.connections.addServerModal.addedButTheSignIn'));
      else done();
    } catch (e) {
      if (wanted()) setError(errorMessage(e, tr('ui.connections.addServerModal.couldNotSaveTheServer')));
      else if (added) done(); // saved, then a later step failed after the dialog closed
    } finally {
      if (wanted()) setBusy(null);
    }
  };

  const argCount = draft.args.length;
  const summary = local
    ? (argCount
      ? trn(argCount, 'ui.connections.addServerModal.argumentsSummary_one', 'ui.connections.addServerModal.argumentsSummary_other')
      : tr('ui.connections.addServerModal.argumentsVariablesFolderTimeLimits'))
    : tr('ui.connections.addServerModal.headersSignInTimeLimitsSharing');

  const footer = (
    <>
      {/* A signed-in server is tested from its row, with its sign-in. */}
      {server?.auth_type !== 'oauth' && (
        <button type="button" onClick={() => void runCheck()} disabled={!ready || busy !== null} className={cn(buttonClass, 'gap-1.5')}>
          <Play size={12} aria-hidden />
          {busy === 'check' ? tr('ui.connections.addServerModal.testing') : check ? tr('ui.connections.addServerModal.testAgain') : tr('ui.connections.addServerModal.testConnection')}
        </button>
      )}
      <span className="flex-1" />
      <button type="button" onClick={onClose} className={quietButtonClass}>{tr('ui.connections.addServerModal.cancel')}</button>
      <button type="submit" form="add-server-form" disabled={!ready || busy !== null} className={primaryButtonClass}>
        {busy === 'save' ? (editing ? tr('ui.connections.addServerModal.saving') : tr('ui.connections.addServerModal.adding')) : editing ? tr('ui.connections.addServerModal.save') : tr('ui.connections.addServerModal.addServer')}
      </button>
    </>
  );

  return (
    <Modal open={open} title={editing ? tr('ui.connections.addServerModal.editName', { name: server?.name }) : tr('ui.connections.addServerModal.addAnMcpServer')} onClose={onClose} footer={footer} className="md:max-w-[580px]">
      <form id="add-server-form" className="space-y-4" onSubmit={(e) => { e.preventDefault(); void save(); }}>
        {!editing && (
          <div>
            <label htmlFor="paste-server" className="mb-1.5 flex items-center gap-1.5 text-[13px] font-medium">
              <ClipboardPaste size={14} aria-hidden className="text-fg-dim" />
              {tr('ui.connections.addServerModal.pasteAnAddressACommand')}
            </label>
            <textarea
              id="paste-server"
              autoFocus
              rows={pasteText.includes('\n') ? 4 : 2}
              value={pasteText}
              onChange={(e) => onPaste(e.target.value)}
              spellCheck={false}
              placeholder="https://mcp.example.com/mcp"
              className="block w-full resize-none rounded-[10px] border-[1.5px] border-dashed border-line bg-bg px-3 py-2 font-mono text-[12px] leading-relaxed outline-none placeholder:text-fg-dim/70 focus:border-accent-ink"
            />
            {pasted === 'unreadable' && (
              <p className="mt-1.5 text-[12px] text-warn-ink">{tr('ui.connections.addServerModal.weCouldnTReadThat')}</p>
            )}
            {pasted && pasted !== 'unreadable' && (
              <p role="status" className="mt-1.5 flex flex-wrap items-center gap-2 text-[12px] text-fg-dim">
                <span className="inline-flex items-center gap-1 rounded-full bg-ok/15 px-2 py-0.5 font-medium text-ok">
                  <Check size={12} aria-hidden />
                  {pasted.kind === 'web' ? tr('ui.connections.addServerModal.webAddress') : tr('ui.connections.addServerModal.commandOnThisComputer')}
                </span>
                {(pasted.count ?? 1) > 1
                  ? tr('ui.connections.addServerModal.theConfigHasCountServers', { count: pasted.count, name: pasted.name })
                  : tr('ui.connections.addServerModal.weFilledInTheRest')}
              </p>
            )}
          </div>
        )}

        {(canAddLocal || local) && (
          <div role="radiogroup" aria-label={tr('ui.connections.addServerModal.kindOfServer')} className="inline-flex gap-0.5 rounded-lg border border-line bg-bg p-0.5">
            {([['web', tr('ui.connections.addServerModal.webAddress'), Globe], ['local', tr('ui.connections.addServerModal.commandOnThisComputer'), SquareTerminal]] as const).map(([value, label, Icon]) => (
              <button key={value} type="button" role="radio" aria-checked={draft.kind === value} disabled={editing}
                onClick={() => set({ kind: value })}
                className={cn('inline-flex h-8 items-center gap-1.5 rounded-md px-2.5 text-[12.5px] md:h-7',
                  draft.kind === value ? 'bg-panel font-medium text-fg shadow-[0_0_0_1px_var(--line)]' : 'text-fg-dim hover:text-fg')}>
                <Icon size={14} aria-hidden />{label}
              </button>
            ))}
          </div>
        )}
        {blockedLocal && (
          <p role="alert" className="text-[12.5px] text-danger-ink">{tr('ui.connections.addServerModal.onlyAnAdminCanAdd')}</p>
        )}

        {local ? (
          <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
            <Field label={tr('ui.connections.addServerModal.name')} required>
              <Input value={draft.name} onChange={(e) => set({ name: cleanName(e.target.value), autoName: false })} placeholder={tr('ui.connections.addServerModal.postgres')} className="font-mono" />
            </Field>
            <Field label={tr('ui.connections.addServerModal.command')} required>
              <Input value={draft.command} onChange={(e) => set({ command: e.target.value })} placeholder="npx" className="font-mono" />
            </Field>
          </div>
        ) : (
          <>
            <Field label={tr('ui.connections.addServerModal.address')} required>
              <Input value={draft.url} onChange={(e) => setUrl(e.target.value)} placeholder="https://mcp.example.com/mcp" inputMode="url" />
            </Field>
            <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
              <Field label={tr('ui.connections.addServerModal.name')} required>
                <Input value={draft.name} onChange={(e) => set({ name: cleanName(e.target.value), autoName: false })} placeholder={tr('ui.connections.addServerModal.tracker')} className="font-mono" />
              </Field>
              <Field label={tr('ui.connections.addServerModal.description')}>
                <Input value={draft.description} onChange={(e) => set({ description: e.target.value })} placeholder={tr('ui.connections.addServerModal.whatItSFor')} />
              </Field>
            </div>
            {!editing && draft.signIn !== 'none' && (
              <p className="text-[12px] text-fg-dim">{tr('ui.connections.addServerModal.ifTheServerAsksYou')}</p>
            )}
          </>
        )}

        <div className="overflow-hidden rounded-[10px] border border-line">
          <button type="button" aria-expanded={advanced} aria-controls="server-advanced" onClick={() => setAdvanced((v) => !v)}
            className="flex w-full items-center gap-2 px-3 py-2.5 text-left text-[13px] font-medium hover:bg-panel-2">
            {advanced ? <ChevronDown size={15} aria-hidden /> : <ChevronRight size={15} aria-hidden />}
            {tr('ui.connections.addServerModal.advancedSettings')}
            {!advanced && <span className="ml-auto min-w-0 truncate text-[12px] font-normal text-fg-dim">{summary}</span>}
          </button>
          {advanced && (
            <div id="server-advanced" className="space-y-4 border-t border-line bg-panel-2/40 px-3 py-3.5">
              {local ? (
                <>
                  <ArgChips args={draft.args} onChange={(args) => set({ args })} />
                  <PairRows label={tr('ui.connections.addServerModal.environmentVariables')} addLabel={tr('ui.connections.addServerModal.addVariable')} pairs={draft.env} onChange={(env) => set({ env })} />
                  <Field label={tr('ui.connections.addServerModal.workingFolder')} hint={tr('ui.connections.addServerModal.optional')}>
                    <Input value={draft.cwd} onChange={(e) => set({ cwd: e.target.value })} placeholder="~/projects/shop" className="font-mono" />
                  </Field>
                  <Field label={tr('ui.connections.addServerModal.description')} hint={tr('ui.connections.addServerModal.optional')}>
                    <Input value={draft.description} onChange={(e) => set({ description: e.target.value })} placeholder={tr('ui.connections.addServerModal.whatItSFor')} />
                  </Field>
                </>
              ) : (
                <>
                  <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                    <Field label={tr('ui.connections.addServerModal.connectionType')}>
                      <Select value={draft.transport} onChange={(e) => set({ transport: e.target.value as Draft['transport'] })}>
                        <option value="auto">{tr('ui.connections.addServerModal.workItOutForMe')}</option>
                        <option value="http">{tr('ui.connections.addServerModal.streamableHttp')}</option>
                        <option value="sse">{tr('ui.connections.addServerModal.sseOlderServers')}</option>
                      </Select>
                    </Field>
                    {!editing && (
                      <Field label={tr('ui.connections.addServerModal.signIn')}>
                        <Select value={draft.signIn} onChange={(e) => set({ signIn: e.target.value as SignIn })}>
                          <option value="auto">{tr('ui.connections.addServerModal.inTheBrowserIfAsked')}</option>
                          <option value="own">{tr('ui.connections.addServerModal.withMyOwnOauthApp')}</option>
                          <option value="none">{tr('ui.connections.addServerModal.noSignIn')}</option>
                        </Select>
                      </Field>
                    )}
                  </div>
                  {!editing && draft.signIn === 'own' && (
                    <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                      <Field label={tr('ui.connections.addServerModal.clientId')} required>
                        <Input value={draft.clientId} onChange={(e) => set({ clientId: e.target.value })} autoComplete="off" className="font-mono" />
                      </Field>
                      <Field label={tr('ui.connections.addServerModal.clientSecret')} hint={tr('ui.connections.addServerModal.ifItHasOne')}>
                        <Input type="password" value={draft.clientSecret} onChange={(e) => set({ clientSecret: e.target.value })} autoComplete="off" />
                      </Field>
                    </div>
                  )}
                  <PairRows label={tr('ui.connections.addServerModal.headers')} addLabel={tr('ui.connections.addServerModal.addHeader')} pairs={draft.headers} onChange={(headers) => set({ headers })} valuePlaceholder={tr('ui.connections.addServerModal.bearer')} />
                </>
              )}
              <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                <Field label={local ? tr('ui.connections.addServerModal.giveUpStartingAfter') : tr('ui.connections.addServerModal.giveUpConnectingAfter')}>
                  <UnitInput value={draft.timeout} onChange={(timeout) => set({ timeout })} unit="seconds" placeholder="30" />
                </Field>
                <Field label={tr('ui.connections.addServerModal.letAToolRunFor')}>
                  <UnitInput value={draft.toolMinutes} onChange={(toolMinutes) => set({ toolMinutes })} unit="minutes" placeholder={tr('ui.connections.addServerModal.appSetting')} />
                </Field>
              </div>
              {local && (
                <ToggleRow label={tr('ui.connections.addServerModal.startItAgainIfIt')} checked={draft.restart} onChange={(restart) => set({ restart })} />
              )}
              {canAddShared && !editing && (
                <ToggleRow label={tr('ui.connections.addServerModal.shareWithEveryoneOnThis')} checked={draft.shared} onChange={(shared) => set({ shared })}
                  detail={draft.signIn === 'none' || local ? undefined : tr('ui.connections.addServerModal.aServerThatNeedsA')} />
              )}
            </div>
          )}
        </div>

        {check && <CheckCard check={check} name={draft.name.trim() || tr('ui.connections.addServerModal.theServer')} local={local} />}
        {error && <p role="alert" className="text-[12.5px] text-danger-ink">{error}</p>}
      </form>
    </Modal>
  );
}

function CheckCard({ check, name, local }: { check: McpCheckResult; name: string; local: boolean }) {
  if (check.needs_sign_in) {
    return (
      <div role="status" className="rounded-[10px] border border-line bg-bg px-3 py-2.5 text-[12.5px]">
        <span className="font-semibold">{tr('ui.connections.addServerModal.nameIsReachableAndAsks', { name })}</span>{' '}
        <span className="text-fg-dim">{tr('ui.connections.addServerModal.pressAddServerAndA')}</span>
      </div>
    );
  }
  if (!check.connected) {
    return <p role="alert" className="rounded-[10px] border border-danger/35 bg-danger/5 px-3 py-2.5 text-[12.5px] text-danger-ink">{check.error || tr('ui.connections.addServerModal.couldNotConnect')}</p>;
  }
  const { free, asks } = splitTools(check.tools);
  const names = (list: typeof free) => list.slice(0, 4).map((t) => t.name).join(', ') + (list.length > 4 ? ' …' : '');
  return (
    <div role="status" className="space-y-2.5">
      <div className="flex flex-wrap items-center gap-2 rounded-[10px] border border-ok/35 bg-ok/5 px-3 py-2.5">
        <div className="min-w-0 flex-1">
          <div className="text-[13px] font-semibold">{local ? tr('ui.connections.addServerModal.nameStartsAndAnswers', { name }) : tr('ui.connections.addServerModal.nameIsReachable', { name })}</div>
          {check.ms !== null && <div className="text-[12px] text-fg-dim">{tr('ui.connections.addServerModal.answeredInMsMs', { ms: check.ms })}</div>}
        </div>
        <span className="inline-flex items-center gap-1 rounded-full bg-ok/15 px-2 py-0.5 text-[11.5px] font-medium text-ok">
          <Check size={12} aria-hidden />
          {trn(check.tools.length, 'ui.count.tools_one', 'ui.count.tools_other')}
        </span>
      </div>
      {check.tools.length > 0 && (
        <div>
          <div className="mb-1.5 text-[12.5px] font-medium">{tr('ui.connections.addServerModal.whatAgentsMayDoWithout')}</div>
          <ul className="divide-y divide-line rounded-[10px] border border-line bg-bg">
            {free.length > 0 && (
              <ToolGroup title={free.length === 1 ? tr('ui.connections.addServerModal.n1ToolRunsWithoutAsking') : tr('ui.connections.addServerModal.lengthToolsRunWithoutAsking', { length: free.length })} names={names(free)} badge="Allowed" tone="ok" />
            )}
            {asks.length > 0 && (
              <ToolGroup title={asks.length === 1 ? tr('ui.connections.addServerModal.n1ToolAsksYouFirst') : tr('ui.connections.addServerModal.lengthToolsAskYouFirst', { length: asks.length })} names={names(asks)} badge="Asks first" tone="warn" />
            )}
          </ul>
          <p className="mt-1.5 text-[12px] text-fg-dim">{tr('ui.connections.addServerModal.youCanSetAllowAsk')}</p>
        </div>
      )}
    </div>
  );
}

function ToolGroup({ title, names, badge, tone }: { title: string; names: string; badge: string; tone: 'ok' | 'warn' }) {
  return (
    <li className="flex items-center gap-3 px-3 py-2">
      <div className="min-w-0 flex-1">
        <div className="text-[13px] font-medium">{title}</div>
        <div className="truncate font-mono text-[11.5px] text-fg-dim">{names}</div>
      </div>
      <span className={cn('flex-none rounded-full px-2 py-0.5 text-[11.5px] font-medium', tone === 'ok' ? 'bg-ok/15 text-ok' : 'bg-warn/20 text-warn-ink')}>{badge}</span>
    </li>
  );
}

function UnitInput({ value, onChange, unit, placeholder, ...rest }: {
  value: string; onChange: (v: string) => void; unit: string; placeholder?: string; id?: string;
}) {
  return (
    <div className="relative">
      <Input {...rest} value={value} onChange={(e) => onChange(e.target.value.replace(/[^0-9.]/g, ''))} inputMode="decimal" placeholder={placeholder} className="pr-[72px]" />
      <span aria-hidden className="pointer-events-none absolute inset-y-0 right-3 flex items-center text-[12.5px] text-fg-dim">{unit}</span>
    </div>
  );
}

function ToggleRow({ label, detail, checked, onChange }: { label: string; detail?: ReactNode; checked: boolean; onChange: (v: boolean) => void }) {
  return (
    <div className="flex items-start gap-3">
      <div className="min-w-0 flex-1">
        <div className="text-[13px] font-medium">{label}</div>
        {detail && <div className="mt-0.5 text-[12px] text-fg-dim">{detail}</div>}
      </div>
      <Switch label={label} checked={checked} onChange={onChange} />
    </div>
  );
}

function ArgChips({ args, onChange }: { args: string[]; onChange: (args: string[]) => void }) {
  const [text, setText] = useState('');
  const add = () => {
    if (!text.trim()) return;
    onChange([...args, text.trim()]);
    setText('');
  };
  const onKeyDown = (e: KeyboardEvent<HTMLInputElement>) => {
    if (e.key === 'Enter') { e.preventDefault(); add(); }
    else if (e.key === 'Backspace' && !text && args.length) onChange(args.slice(0, -1));
  };
  return (
    <Field label={tr('ui.connections.addServerModal.arguments')} hint={tr('ui.connections.addServerModal.enterAddsOne')} composite>
      <div role="group" className="flex min-h-10 flex-wrap items-center gap-1.5 rounded-lg border border-line bg-bg px-2 py-1.5 focus-within:border-accent-ink">
        {args.map((arg, i) => (
          <span key={`${arg}-${i}`} className="inline-flex max-w-full items-center gap-1 rounded bg-panel-2 py-0.5 pl-1.5 pr-0.5 font-mono text-[11.5px]">
            <span className="truncate">{arg}</span>
            <button type="button" aria-label={tr('ui.connections.addServerModal.removeArgumentArg', { arg })} onClick={() => onChange(args.filter((_, j) => j !== i))}
              className="grid h-5 w-5 flex-none place-items-center rounded text-fg-dim hover:bg-line hover:text-fg">
              <X size={11} aria-hidden />
            </button>
          </span>
        ))}
        <input aria-label={tr('ui.connections.addServerModal.addAnArgument')} value={text} onChange={(e) => setText(e.target.value)} onKeyDown={onKeyDown} onBlur={add}
          placeholder={args.length ? '' : tr('ui.connections.addServerModal.yScopeServerName')} spellCheck={false}
          className="h-6 min-w-[120px] flex-1 bg-transparent font-mono text-[12px] outline-none placeholder:text-fg-dim/70" />
      </div>
    </Field>
  );
}

function PairRows({ label, addLabel, pairs: list, onChange, valuePlaceholder }: {
  label: string; addLabel: string; pairs: Pair[]; onChange: (pairs: Pair[]) => void; valuePlaceholder?: string;
}) {
  const set = (i: number, patch: Partial<Pair>) => onChange(list.map((p, j) => (j === i ? { ...p, ...patch } : p)));
  return (
    <Field label={label} composite>
      <div role="group" className="space-y-2">
        {list.map((p, i) => (
          <div key={i} className="flex gap-2">
            <Input aria-label={tr('ui.connections.addServerModal.labelNameValue', { label, value: i + 1 })} value={p.key} placeholder={tr('ui.connections.addServerModal.name')} spellCheck={false}
              onChange={(e) => set(i, { key: e.target.value })} className="min-w-0 flex-[2] font-mono" />
            <Input
              aria-label={tr('ui.connections.addServerModal.labelValueValue', { label, value: i + 1 })}
              type="password"
              autoComplete="off"
              value={p.value === KEEP_SECRET ? '' : p.value}
              placeholder={p.value === KEEP_SECRET ? tr('ui.connections.addServerModal.savedLeaveBlankToKeep') : valuePlaceholder ?? tr('ui.connections.addServerModal.value')}
              onChange={(e) => set(i, { value: e.target.value === '' && p.value === KEEP_SECRET ? KEEP_SECRET : e.target.value })}
              className="min-w-0 flex-[3]"
            />
            <button type="button" aria-label={tr('ui.connections.addServerModal.removeLabelValue', { label: label.toLowerCase(), value: i + 1 })}
              onClick={() => onChange(list.length > 1 ? list.filter((_, j) => j !== i) : BLANK)}
              className="grid h-10 w-8 flex-none place-items-center rounded-lg text-fg-dim hover:bg-panel-2 hover:text-fg md:h-9">
              <X size={14} aria-hidden />
            </button>
          </div>
        ))}
        <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
          <button type="button" onClick={() => onChange([...list, { key: '', value: '' }])} className="text-[12.5px] font-medium text-accent-ink hover:underline">
            {`+ ${addLabel}`}
          </button>
          <span className="text-[12px] text-fg-dim">{tr('ui.connections.addServerModal.valuesAreSavedEncryptedAnd')}</span>
        </div>
      </div>
    </Field>
  );
}
