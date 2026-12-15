import { useCallback, useEffect, useMemo, useRef, useState, type KeyboardEvent as ReactKeyboardEvent, type PointerEvent as ReactPointerEvent } from 'react';
import { ChevronDown, ChevronUp, Maximize2, Minimize2, Monitor, Plus, Search, Square, X, Box, MessageSquareQuote } from 'lucide-react';
import { cn } from '@/lib/utils';
import { errorMessage } from '@/lib/api';
import { tr } from '@/lib/i18n';
import {
  adoptDraft, closeTerminal, folderName, isTerminalFindShortcut, jobSocket, listTerminals, loadDrawerHeight, loadPlaces, openTerminal,
  saveDrawerHeight, stopJob, terminalSocket, type AgentJob, type TerminalDraft, type TerminalInfo, type TerminalList,
  type TerminalPlace,
} from '@/lib/terminals';
import { XtermView, type XtermHandle } from './XtermView';

interface Props {
  sessionId: string | null;
  /**
   * A new chat with no record yet: where it will work (its computer, folders,
   * sandbox switch and project). When the chat gets its id, its terminals
   * move to it and the drawer stays as it is.
   */
  draft?: TerminalDraft | null;
  agentId: string | null;
  agentName: string;
  onClose: () => void;
  /** Selected output goes into the message box as a quote. */
  onAsk: (text: string) => void;
  /** Maximized: the drawer takes the chat's place (the thread hides). */
  maximized: boolean;
  onMaximize: (on: boolean) => void;
}

type Tab = { kind: 'term'; id: string } | { kind: 'job'; key: string };

const POLL_MS = 4000;
const MIN_HEIGHT = 140;
const FIND_DEBOUNCE_MS = 120;
// A failed list is asked again this often before the drawer says so (and it
// never opens a shell on a list it couldn't read).
const LIST_RETRY_MS = [400, 1200, 3000];

const sleep = (ms: number) => new Promise((resolve) => { window.setTimeout(resolve, ms); });

function placeIcon(kind: TerminalPlace['kind'] | undefined) {
  if (kind === 'sandbox') return <Box aria-hidden size={13} />;
  return <Monitor aria-hidden size={13} />;
}

/** Has the view's buffer got output yet? Before that "no match" would be false. */
function viewReady(view: XtermHandle): boolean {
  return typeof view.ready !== 'function' || view.ready();
}

function tabKey(tab: Tab | null): string {
  if (!tab) return '';
  return tab.kind === 'term' ? `t:${tab.id}` : `j:${tab.key}`;
}

/** The terminal drawer under a chat: your shells and agents' live commands, in tabs. */
export function TerminalDrawer({ sessionId, draft, agentId, agentName, onClose, onAsk, maximized, onMaximize }: Props) {
  const [places, setPlaces] = useState<TerminalPlace[] | null>(null);
  const [placeId, setPlaceId] = useState<string | null>(null);
  const [folder, setFolder] = useState<string | null>(null);
  const [terms, setTerms] = useState<TerminalInfo[]>([]);
  const [jobs, setJobs] = useState<AgentJob[]>([]);
  const [hiddenJobs, setHiddenJobs] = useState<string[]>([]);
  const [active, setActive] = useState<Tab | null>(null);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const [menu, setMenu] = useState<'' | 'place' | 'folder'>('');
  const [selection, setSelection] = useState('');
  const [height, setHeight] = useState(loadDrawerHeight);
  const [ctrlArmed, setCtrlArmed] = useState(false);
  const [findOpen, setFindOpen] = useState(false);
  const [findQuery, setFindQuery] = useState('');
  const [findCase, setFindCase] = useState(false);
  // The last search's outcome (null: none to report) and a counter so stepping
  // to another match re-announces it in the live region.
  const [findResult, setFindResult] = useState<{ matched: boolean | null; tick: number }>({ matched: null, tick: 0 });
  const showFindResult = useCallback((matched: boolean | null) => {
    setFindResult((prev) => ({ matched, tick: prev.tick + 1 }));
  }, []);
  const findNotFound = findResult.matched === false;
  const [findFocusTick, setFindFocusTick] = useState(0);
  const findInputRef = useRef<HTMLInputElement>(null);
  const findDebounceRef = useRef<number | undefined>(undefined);
  const views = useRef(new Map<string, XtermHandle | null>());
  const started = useRef(false);
  // Live tabs connect once they are first opened, not while hidden.
  const [visited, setVisited] = useState<string[]>([]);
  const draftKey = sessionId ? null : draft?.key ?? null;
  // Where the draft works, as a stable value (the object is new each render).
  const draftJson = sessionId || !draft ? '' : JSON.stringify(draft);
  const draftRef = useRef(draft);
  draftRef.current = draft;
  // What the drawer showed last: a draft that just got its chat id moves over.
  const shownFor = useRef<{ session: string | null; draft: string | null }>({ session: sessionId, draft: draftKey });

  const place = useMemo(() => places?.find((p) => p.id === placeId) ?? null, [places, placeId]);

  /** The chat's terminals and agents' commands, or null when they couldn't be read. */
  const refresh = useCallback(async (): Promise<TerminalList | null> => {
    try {
      const list = await listTerminals(sessionId, draftKey);
      setTerms(list.terminals);
      setJobs(list.jobs);
      const failed = tr('ui.terminal.couldnTLoadTerminals');
      setError((was) => (was === failed ? '' : was));
      return list;
    } catch {
      return null;
    }
  }, [sessionId, draftKey]);

  const create = useCallback(async (where: string | null, inFolder: string | null) => {
    if (!where) return;
    setBusy(true);
    setError('');
    try {
      const box = document.querySelector('[data-terminal-body]');
      // A first guess at the size; the terminal fits itself once it is on screen.
      const cols = box ? Math.max(40, Math.floor(box.clientWidth / 8)) : 100;
      const rows = box ? Math.max(8, Math.floor(box.clientHeight / 17)) : 24;
      const made = await openTerminal({
        session_id: sessionId, agent_id: agentId, draft: draftRef.current, place: where, folder: inFolder, cols, rows,
      });
      setTerms((prev) => [...prev.filter((t) => t.id !== made.id), made]);
      setActive({ kind: 'term', id: made.id });
    } catch (err) {
      setError(errorMessage(err, tr('ui.terminal.couldnTOpenATerminal')));
    } finally {
      setBusy(false);
    }
  }, [sessionId, agentId]);

  // First open: where this chat works, then the chat's terminals (or a new one).
  useEffect(() => {
    let alive = true;
    const before = shownFor.current;
    shownFor.current = { session: sessionId, draft: draftKey };
    // The draft was just saved as this chat: its terminals come along, and
    // nothing new opens (the drawer already shows them).
    const adopting = !before.session && before.draft && sessionId ? before.draft : null;
    if (!adopting) started.current = false;
    (async () => {
      if (adopting && sessionId) {
        try { await adoptDraft(adopting, sessionId); } catch { /* listed under the draft still; retried below */ }
      }
      let found: Awaited<ReturnType<typeof loadPlaces>> | null = null;
      try {
        found = await loadPlaces(sessionId, agentId, sessionId ? null : (draftJson ? JSON.parse(draftJson) as TerminalDraft : null));
      } catch (err) {
        if (alive) setError(errorMessage(err, tr('ui.terminal.couldnTLoadWhereTerminals')));
      }
      if (!alive) return;
      const list = found?.places ?? [];
      setPlaces(list);
      const first = found?.default ?? null;
      setPlaceId(first);
      setFolder(list.find((p) => p.id === first)?.folders[0]?.path ?? null);
      let current = await refresh();
      for (const wait of LIST_RETRY_MS) {
        if (current || !alive) break;
        await sleep(wait);
        current = alive ? await refresh() : null;
      }
      if (!alive || started.current) return;
      if (!current) {
        // Unknown is not empty: never start another shell on a list that failed.
        setError(tr('ui.terminal.couldnTLoadTerminals'));
        return;
      }
      started.current = true;
      if (current.terminals.length) {
        setActive({ kind: 'term', id: current.terminals[current.terminals.length - 1].id });
      } else if (first && list.find((p) => p.id === first)?.available) {
        // Your own shell first; agents' commands sit beside it as live tabs.
        void create(first, list.find((p) => p.id === first)?.folders[0]?.path ?? null);
      } else if (current.jobs.some((j) => j.running)) {
        setActive({ kind: 'job', key: current.jobs.filter((j) => j.running).slice(-1)[0].key });
      }
    })();
    return () => { alive = false; };
  }, [sessionId, draftKey, draftJson, agentId, refresh, create]);

  // New live commands from agents appear while the drawer is open.
  useEffect(() => {
    const timer = window.setInterval(() => { void refresh(); }, POLL_MS);
    return () => window.clearInterval(timer);
  }, [refresh]);

  const shownJobs = jobs.filter((j) => !hiddenJobs.includes(j.key));
  const tabs: Tab[] = [
    ...terms.map((t) => ({ kind: 'term', id: t.id }) as Tab),
    ...shownJobs.map((j) => ({ kind: 'job', key: j.key }) as Tab),
  ];
  const activeKey = tabKey(active);
  useEffect(() => {
    if (active?.kind === 'job' && !visited.includes(active.key)) setVisited((prev) => [...prev, active.key]);
  }, [active, visited]);
  useEffect(() => {
    // The open tab went away (closed, or the command was cleared): show another,
    // or, when it was the last one, forget it and its search.
    if (!active || tabs.some((t) => tabKey(t) === activeKey)) return;
    if (tabs.length) {
      setActive(tabs[tabs.length - 1]);
      return;
    }
    setActive(null);
    cancelFindDebounce();
    setFindOpen(false);
    showFindResult(null);
    setSelection('');
  }, [activeKey, tabs.length]); // eslint-disable-line react-hooks/exhaustive-deps

  const closeTab = async (tab: Tab) => {
    if (tab.kind === 'job') {
      setHiddenJobs((prev) => [...prev, tab.key]);
      return;
    }
    setTerms((prev) => prev.filter((t) => t.id !== tab.id));
    views.current.delete(`t:${tab.id}`);
    try { await closeTerminal(tab.id); } catch { /* already gone */ }
  };

  const activeJob = active?.kind === 'job' ? jobs.find((j) => j.key === active.key) : undefined;
  const activeTerm = active?.kind === 'term' ? terms.find((t) => t.id === active.id) : undefined;
  const activeMounted = active ? (active.kind !== 'job' || visited.includes(active.key)) : false;

  const cancelFindDebounce = useCallback(() => {
    if (findDebounceRef.current !== undefined) {
      window.clearTimeout(findDebounceRef.current);
      findDebounceRef.current = undefined;
    }
  }, []);

  useEffect(() => () => cancelFindDebounce(), [cancelFindDebounce]);

  const openFind = useCallback(() => {
    cancelFindDebounce();
    setSelection('');
    setFindOpen(true);
    setFindFocusTick((n) => n + 1);
    if (findQuery) {
      const view = views.current.get(activeKey);
      if (!activeMounted || !view || !viewReady(view)) {
        showFindResult(null);
        return;
      }
      const matched = view.findNext(findQuery, { caseSensitive: findCase, incremental: true });
      showFindResult(matched);
    }
  }, [activeKey, activeMounted, cancelFindDebounce, findQuery, findCase, showFindResult]);

  const closeFind = useCallback(() => {
    cancelFindDebounce();
    setFindOpen(false);
    showFindResult(null);
    setSelection('');
    views.current.get(activeKey)?.clearSearch();
    views.current.get(activeKey)?.focus();
  }, [activeKey, cancelFindDebounce, showFindResult]);

  const toggleFind = useCallback(() => {
    if (findOpen) closeFind();
    else openFind();
  }, [findOpen, closeFind, openFind]);

  const runFindNext = useCallback(() => {
    cancelFindDebounce();
    if (!findQuery) return;
    const view = views.current.get(activeKey);
    if (!activeMounted || !view || !viewReady(view)) {
      showFindResult(null);
      return;
    }
    const matched = view.findNext(findQuery, { caseSensitive: findCase });
    showFindResult(matched);
  }, [activeKey, activeMounted, cancelFindDebounce, findQuery, findCase, showFindResult]);

  const runFindPrev = useCallback(() => {
    cancelFindDebounce();
    if (!findQuery) return;
    const view = views.current.get(activeKey);
    if (!activeMounted || !view || !viewReady(view)) {
      showFindResult(null);
      return;
    }
    const matched = view.findPrevious(findQuery, { caseSensitive: findCase });
    showFindResult(matched);
  }, [activeKey, activeMounted, cancelFindDebounce, findQuery, findCase, showFindResult]);

  const onFindChange = (value: string) => {
    setFindQuery(value);
    cancelFindDebounce();
    if (!value) {
      views.current.get(activeKey)?.clearSearch();
      showFindResult(null);
      return;
    }
    const targetKey = activeKey;
    const caseSensitive = findCase;
    findDebounceRef.current = window.setTimeout(() => {
      findDebounceRef.current = undefined;
      const view = views.current.get(targetKey);
      if (!view || !viewReady(view)) {
        showFindResult(null);
        return;
      }
      const matched = view.findNext(value, { caseSensitive, incremental: true });
      showFindResult(matched);
    }, FIND_DEBOUNCE_MS);
  };

  const toggleFindCase = () => {
    cancelFindDebounce();
    const nextCase = !findCase;
    setFindCase(nextCase);
    if (findQuery) {
      const view = views.current.get(activeKey);
      if (!activeMounted || !view || !viewReady(view)) {
        showFindResult(null);
        return;
      }
      const matched = view.findNext(findQuery, { caseSensitive: nextCase, incremental: true });
      showFindResult(matched);
    }
  };

  const onDrawerKeyDown = (event: ReactKeyboardEvent<HTMLElement>) => {
    if (event.defaultPrevented) return;
    if (isTerminalFindShortcut(event)) {
      event.preventDefault();
      openFind();
    }
  };

  useEffect(() => {
    if (!findOpen) return;
    const el = findInputRef.current;
    if (!el) return;
    el.focus();
    el.select();
  }, [findOpen, findFocusTick]);

  const prevTab = useRef({ key: activeKey, mounted: activeMounted });
  useEffect(() => {
    const prev = prevTab.current;
    prevTab.current = { key: activeKey, mounted: activeMounted };
    const switched = prev.key !== activeKey;
    const justMounted = !switched && !prev.mounted && activeMounted;
    if (!switched && !justMounted) return;
    if (switched) {
      cancelFindDebounce();
      if (prev.key) {
        views.current.get(prev.key)?.clearSearch?.();
        views.current.get(prev.key)?.clearSelection?.();
      }
      setSelection('');
    }
    if (findOpen && findQuery && activeKey) {
      const view = views.current.get(activeKey);
      if (!activeMounted || !view || !viewReady(view)) {
        showFindResult(null);
        return;
      }
      const matched = view.findNext(findQuery, { caseSensitive: findCase, incremental: true });
      showFindResult(matched);
    } else {
      showFindResult(null);
    }
  }, [activeKey, activeMounted, findOpen, findQuery, findCase, cancelFindDebounce, showFindResult]);

  // A tab's first output arrived: run the open search on it now, instead of the
  // "no matches" an empty, still-connecting buffer would have given.
  const findStateRef = useRef({ findOpen, findQuery, findCase, activeKey });
  findStateRef.current = { findOpen, findQuery, findCase, activeKey };
  const onViewReady = (key: string) => {
    const s = findStateRef.current;
    if (!s.findOpen || !s.findQuery || s.activeKey !== key || findDebounceRef.current !== undefined) return;
    const view = views.current.get(key);
    if (!view) return;
    showFindResult(view.findNext(s.findQuery, { caseSensitive: s.findCase, incremental: true }));
  };

  const ask = () => {
    const text = selection.trim();
    if (!text) return;
    const where = activeTerm ? `${activeTerm.place_label}, ${folderName(activeTerm.cwd)}` : activeJob?.title ?? '';
    onAsk(`${tr('ui.terminal.terminalOutputWhere', { where })}\n${text}`);
    views.current.get(activeKey)?.clearSelection();
    setSelection('');
  };

  const key = (data: string) => {
    views.current.get(activeKey)?.send(data);
    views.current.get(activeKey)?.focus();
  };

  // Drag the top edge to resize.
  const drag = (event: ReactPointerEvent<HTMLDivElement>) => {
    if (maximized) return;
    event.preventDefault();
    const startY = event.clientY;
    const startHeight = height;
    const parent = (event.currentTarget.closest('[data-chat-column]') as HTMLElement | null)?.clientHeight ?? window.innerHeight;
    let latest = startHeight;
    const move = (e: PointerEvent) => {
      latest = Math.max(MIN_HEIGHT, Math.min(parent - 160, startHeight + (startY - e.clientY)));
      setHeight(latest);
    };
    const up = () => {
      window.removeEventListener('pointermove', move);
      window.removeEventListener('pointerup', up);
      saveDrawerHeight(latest);
    };
    window.addEventListener('pointermove', move);
    window.addEventListener('pointerup', up);
  };

  const usable = (places ?? []).filter((p) => p.available);

  return (
    <section
      aria-label={tr('ui.terminal.terminal')}
      className={cn(
        'flex min-h-0 flex-col bg-panel',
        // Phones: a full-screen sheet over the chat (max-md: isn't built here, so mobile first).
        'fixed inset-0 z-50 pb-safe pt-safe px-safe md:static md:z-auto md:border-t md:border-line md:p-0',
        maximized ? 'md:flex-1' : 'md:flex-none',
      )}
      style={maximized ? undefined : { ['--terminal-h' as string]: `${height}px` }}
      data-terminal-drawer
      onKeyDown={onDrawerKeyDown}
    >
      <div className={cn('flex h-full flex-col md:h-[var(--terminal-h)]', maximized && 'md:h-full')}>
        {!maximized && (
          <div
            role="separator"
            aria-orientation="horizontal"
            aria-label={tr('ui.terminal.resizeTheTerminal')}
            onPointerDown={drag}
            className="hidden h-1.5 flex-none cursor-row-resize items-center justify-center md:flex"
          >
            <span aria-hidden className="h-[3px] w-10 rounded-full bg-line" />
          </div>
        )}

        {/* Tabs and tools */}
        <div className="flex h-10 flex-none items-center gap-1 border-b border-line px-2">
          <div role="tablist" aria-label={tr('ui.terminal.terminals')} className="flex min-w-0 flex-1 items-center gap-0.5 overflow-x-auto">
            {terms.map((t) => {
              const on = activeKey === `t:${t.id}`;
              return (
                <div key={t.id} className={cn('group flex flex-none items-center rounded-md text-[12.5px]', on ? 'bg-panel-2 text-fg' : 'text-fg-dim hover:text-fg')}>
                  <button type="button" role="tab" aria-selected={on} onClick={() => setActive({ kind: 'term', id: t.id })}
                    className="flex items-center gap-1.5 py-1 pl-2.5 pr-1" title={`${t.place_label} · ${t.cwd}`}>
                    <span aria-hidden className={cn('h-[7px] w-[7px] rounded-full', t.running ? 'bg-ok' : 'bg-fg-dim/50')} />
                    <span className="max-w-[11rem] truncate">{t.title || tr('ui.terminal.shell')}</span>
                    <span className="hidden max-w-[8rem] truncate text-fg-dim lg:inline">{folderName(t.cwd)}</span>
                  </button>
                  <button type="button" onClick={() => void closeTab({ kind: 'term', id: t.id })}
                    aria-label={tr('ui.terminal.closeName', { name: t.title || tr('ui.terminal.shell') })}
                    className="mr-1 rounded p-0.5 opacity-60 hover:bg-panel hover:opacity-100">
                    <X aria-hidden size={12} />
                  </button>
                </div>
              );
            })}
            {shownJobs.map((j) => {
              const on = activeKey === `j:${j.key}`;
              return (
                <div key={j.key} className={cn('group flex flex-none items-center rounded-md text-[12.5px]', on ? 'bg-panel-2 text-fg' : 'text-fg-dim hover:text-fg')}>
                  <button type="button" role="tab" aria-selected={on} onClick={() => setActive({ kind: 'job', key: j.key })}
                    className="flex items-center gap-1.5 py-1 pl-2.5 pr-1" title={`${j.agent}: ${j.title}`}>
                    <span aria-hidden className={cn('h-[7px] w-[7px] rounded-full', j.running ? 'animate-pulse bg-accent' : 'bg-fg-dim/50')} />
                    <span className="max-w-[12rem] truncate">{j.agent} · {j.title}</span>
                    {j.running && <span className="rounded border border-line px-1 font-mono text-[10px] text-violet-ink">{tr('ui.terminal.live')}</span>}
                  </button>
                  <button type="button" onClick={() => void closeTab({ kind: 'job', key: j.key })}
                    aria-label={tr('ui.terminal.hideName', { name: j.title })}
                    className="mr-1 rounded p-0.5 opacity-60 hover:bg-panel hover:opacity-100">
                    <X aria-hidden size={12} />
                  </button>
                </div>
              );
            })}
            <button type="button" onClick={() => void create(placeId, folder)} disabled={busy || !place?.available}
              aria-label={tr('ui.terminal.newTerminal')} title={tr('ui.terminal.newTerminal')}
              className="flex-none rounded-md p-1.5 text-fg-dim hover:bg-panel-2 hover:text-fg disabled:opacity-40">
              <Plus aria-hidden size={14} />
            </button>
          </div>

          {/* Where new terminals open */}
          <div className="relative flex flex-none items-center gap-1">
            {activeJob?.running && sessionId && (
              <button type="button" onClick={() => void stopJob(sessionId, activeJob.key).then(refresh).catch(() => undefined)}
                className="flex items-center gap-1 rounded-md border border-line px-2 py-1 text-[12px] text-danger-ink hover:bg-panel-2">
                <Square aria-hidden size={11} />{tr('ui.terminal.stop')}
              </button>
            )}
            <button type="button" onClick={() => setMenu(menu === 'place' ? '' : 'place')} aria-haspopup="menu" aria-expanded={menu === 'place'}
              disabled={!places?.length}
              className="flex items-center gap-1.5 rounded-md border border-line px-2 py-1 text-[12px] hover:bg-panel-2 disabled:opacity-40"
              title={tr('ui.terminal.whereNewTerminalsOpen')}>
              {placeIcon(place?.kind)}
              <span className="hidden max-w-[9rem] truncate sm:inline">{place?.label ?? tr('ui.terminal.nowhere')}</span>
              <ChevronDown aria-hidden size={12} />
            </button>
            {place && place.folders.length > 0 && (
              <button type="button" onClick={() => setMenu(menu === 'folder' ? '' : 'folder')} aria-haspopup="menu" aria-expanded={menu === 'folder'}
                className="flex items-center gap-1 rounded-md border border-line px-2 py-1 text-[12px] text-fg-dim hover:bg-panel-2 hover:text-fg"
                title={folder ?? ''}>
                <span className="max-w-[5rem] truncate sm:max-w-[8rem]">{folder ? folderName(folder) : ''}</span>
                <ChevronDown aria-hidden size={12} />
              </button>
            )}
            {menu === 'place' && (
              <div role="menu" className="absolute right-0 top-full z-30 mt-2 max-h-[60vh] w-72 max-w-[calc(100vw-1.5rem)] overflow-y-auto rounded-lg border border-line bg-panel p-1.5 shadow-xl">
                <div className="px-2.5 pb-1 pt-1.5 font-mono text-[10.5px] uppercase tracking-wider text-fg-dim">{tr('ui.terminal.openTheTerminalOn')}</div>
                {(places ?? []).map((p) => (
                  <button key={p.id} type="button" role="menuitemradio" aria-checked={p.id === placeId} disabled={!p.available}
                    onClick={() => { setPlaceId(p.id); setFolder(p.folders[0]?.path ?? null); setMenu(''); void create(p.id, p.folders[0]?.path ?? null); }}
                    className={cn('flex w-full items-start gap-2.5 rounded-md px-2.5 py-2 text-left text-[13px]',
                      p.id === placeId ? 'bg-panel-2' : 'hover:bg-panel-2', !p.available && 'cursor-not-allowed opacity-55')}>
                    <span className="mt-0.5">{placeIcon(p.kind)}</span>
                    <span className="min-w-0 flex-1">
                      <span className="block truncate">{p.label}</span>
                      <span className="block text-[11.5px] text-fg-dim">
                        {p.available ? (p.kind === 'this_pc' ? tr('ui.terminal.yourOwnShell')
                          : tr('ui.terminal.linuxOnTheAgentsComputer')) : p.reason}
                      </span>
                    </span>
                  </button>
                ))}
                {!places?.length && <div className="px-2.5 py-2 text-[12.5px] text-fg-dim">{tr('ui.terminal.noPlaceCanRunATerminal')}</div>}
              </div>
            )}
            {menu === 'folder' && place && (
              <div role="menu" className="absolute right-0 top-full z-30 mt-2 max-h-[60vh] w-72 max-w-[calc(100vw-1.5rem)] overflow-y-auto rounded-lg border border-line bg-panel p-1.5 shadow-xl">
                <div className="px-2.5 pb-1 pt-1.5 font-mono text-[10.5px] uppercase tracking-wider text-fg-dim">{tr('ui.terminal.startIn')}</div>
                {place.folders.map((f) => (
                  <button key={f.path} type="button" role="menuitemradio" aria-checked={f.path === folder}
                    onClick={() => { setFolder(f.path); setMenu(''); void create(place.id, f.path); }}
                    className={cn('block w-full rounded-md px-2.5 py-2 text-left text-[13px]', f.path === folder ? 'bg-panel-2' : 'hover:bg-panel-2')}>
                    <span className="block truncate">{f.name}</span>
                    <span className="block truncate font-mono text-[11px] text-fg-dim">{f.path}</span>
                  </button>
                ))}
              </div>
            )}
            <button
              type="button"
              onClick={toggleFind}
              aria-pressed={findOpen}
              aria-label={tr('ui.terminal.findInTerminal')}
              title={tr('ui.terminal.findInTerminalShortcut')}
              className={cn(
                'rounded-md p-1.5 text-fg-dim hover:bg-panel-2 hover:text-fg',
                findOpen && 'bg-panel-2 text-fg',
              )}
            >
              <Search aria-hidden size={14} />
            </button>
            <button type="button" onClick={() => onMaximize(!maximized)} className="hidden rounded-md p-1.5 text-fg-dim hover:bg-panel-2 hover:text-fg md:block"
              aria-label={maximized ? tr('ui.terminal.restoreTheTerminal') : tr('ui.terminal.maximizeTheTerminal')}
              title={maximized ? tr('ui.terminal.restoreTheTerminal') : tr('ui.terminal.maximizeTheTerminal')}>
              {maximized ? <Minimize2 aria-hidden size={14} /> : <Maximize2 aria-hidden size={14} />}
            </button>
            <button type="button" onClick={onClose} className="rounded-md p-1.5 text-fg-dim hover:bg-panel-2 hover:text-fg"
              aria-label={tr('ui.terminal.closeTheTerminalCtrlJ')} title={tr('ui.terminal.closeTheTerminalCtrlJ')}>
              <X aria-hidden size={15} />
            </button>
          </div>
        </div>

        {/* Inline find bar */}
        {findOpen && (
          <div
            role="search"
            aria-label={tr('ui.terminal.findInTerminal')}
            onKeyDown={(e) => {
              if (e.key === 'Escape') {
                e.preventDefault();
                e.stopPropagation();
                closeFind();
              }
            }}
            className="flex flex-none items-center gap-1.5 border-b border-line bg-panel px-2.5 py-1.5 text-[12.5px]"
          >
            <Search aria-hidden size={13} className="flex-none text-fg-dim" />
            <input
              ref={findInputRef}
              type="text"
              value={findQuery}
              onChange={(e) => onFindChange(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === 'Enter') {
                  e.preventDefault();
                  if (e.shiftKey) runFindPrev();
                  else runFindNext();
                }
              }}
              aria-label={tr('ui.terminal.searchTerminal')}
              placeholder={tr('ui.terminal.findInTerminalPlaceholder')}
              className="min-w-0 flex-1 rounded border border-line bg-bg px-2 py-0.5 text-[12.5px] text-fg outline-none focus:border-accent"
            />
            <span
              role="status"
              aria-live="polite"
              className={cn(
                'flex-none text-[11.5px] text-fg-dim',
                !(findQuery && findNotFound) && 'sr-only',
              )}
            >
              {/* Keyed by the search count so each step is announced again. */}
              <span key={findResult.tick}>
                {!findQuery || findResult.matched === null ? ''
                  : findResult.matched ? tr('ui.terminal.matchFound') : tr('ui.terminal.noMatches')}
              </span>
            </span>
            <button
              type="button"
              onClick={toggleFindCase}
              aria-pressed={findCase}
              aria-label={tr('ui.terminal.matchCase')}
              title={tr('ui.terminal.matchCase')}
              className={cn(
                'flex-none rounded border px-1.5 py-0.5 font-mono text-[11px]',
                findCase
                  ? 'border-accent bg-panel-2 text-fg'
                  : 'border-line text-fg-dim hover:bg-panel-2 hover:text-fg',
              )}
            >
              {tr('ui.terminal.matchCaseShort')}
            </button>
            <button
              type="button"
              onClick={runFindPrev}
              disabled={!findQuery}
              aria-label={tr('ui.terminal.previousMatch')}
              title={tr('ui.terminal.previousMatchShiftEnter')}
              className="flex-none rounded p-1 text-fg-dim hover:bg-panel-2 hover:text-fg disabled:opacity-40"
            >
              <ChevronUp aria-hidden size={14} />
            </button>
            <button
              type="button"
              onClick={runFindNext}
              disabled={!findQuery}
              aria-label={tr('ui.terminal.nextMatch')}
              title={tr('ui.terminal.nextMatchEnter')}
              className="flex-none rounded p-1 text-fg-dim hover:bg-panel-2 hover:text-fg disabled:opacity-40"
            >
              <ChevronDown aria-hidden size={14} />
            </button>
            <button
              type="button"
              onClick={closeFind}
              aria-label={tr('ui.terminal.closeFindBar')}
              title={tr('ui.terminal.closeEscape')}
              className="flex-none rounded p-1 text-fg-dim hover:bg-panel-2 hover:text-fg"
            >
              <X aria-hidden size={14} />
            </button>
          </div>
        )}

        {/* The terminals themselves: kept mounted so switching tabs keeps them live. */}
        <div className="relative min-h-0 flex-1 bg-bg" data-terminal-body onClick={() => menu && setMenu('')}>
          {terms.map((t) => (
            <div key={t.id} className={cn('absolute inset-0', activeKey !== `t:${t.id}` && 'invisible')}>
              <XtermView
                ref={(h) => { views.current.set(`t:${t.id}`, h); }}
                visible={activeKey === `t:${t.id}`}
                autoFocus={!findOpen}
                connect={() => terminalSocket(t.id)}
                onToggleKey={onClose}
                onFindKey={openFind}
                onReady={() => onViewReady(`t:${t.id}`)}
                onSelection={(text) => { if (activeKey === `t:${t.id}`) setSelection(text); }}
                onExit={(code) => setTerms((prev) => prev.map((x) => (x.id === t.id ? { ...x, running: false, exit_code: code } : x)))}
                onClosed={() => setTerms((prev) => prev.filter((x) => x.id !== t.id))}
                ctrlArmed={ctrlArmed}
                onCtrlUsed={() => setCtrlArmed(false)}
              />
            </div>
          ))}
          {sessionId && shownJobs.filter((j) => visited.includes(j.key)).map((j) => (
            <div key={j.key} className={cn('absolute inset-0', activeKey !== `j:${j.key}` && 'invisible')}>
              <XtermView
                ref={(h) => { views.current.set(`j:${j.key}`, h); }}
                readOnly
                visible={activeKey === `j:${j.key}`}
                autoFocus={!findOpen}
                connect={() => jobSocket(sessionId, j.key)}
                onToggleKey={onClose}
                onFindKey={openFind}
                onReady={() => onViewReady(`j:${j.key}`)}
                onSelection={(text) => { if (activeKey === `j:${j.key}`) setSelection(text); }}
              />
            </div>
          ))}
          {!tabs.length && (
            <div className="flex h-full items-center justify-center p-6 text-center text-[13px] text-fg-dim">
              {busy ? tr('ui.terminal.openingATerminal') : error || (usable.length
                ? tr('ui.terminal.noTerminalsYetPressToOpenOne')
                : (places?.[0]?.reason || tr('ui.terminal.noPlaceCanRunATerminal')))}
            </div>
          )}
          {error && tabs.length > 0 && (
            <div role="alert" className="absolute left-3 right-3 top-2 rounded-md border border-danger/40 bg-panel px-3 py-2 text-[12.5px] text-danger-ink shadow">
              {error}
              <button type="button" onClick={() => setError('')} className="ml-2 underline">{tr('ui.terminal.dismiss')}</button>
            </div>
          )}
          {selection.trim() && (
            <div className="absolute bottom-3 right-4 z-10 flex gap-1 rounded-lg border border-line bg-panel p-1 shadow-xl">
              <button type="button" onClick={ask} className="flex items-center gap-1.5 rounded-md bg-accent px-2.5 py-1 text-[12.5px] font-medium text-accent-foreground">
                <MessageSquareQuote aria-hidden size={13} />{tr('ui.terminal.askName', { name: agentName })}
              </button>
              <button type="button" onClick={() => { void navigator.clipboard?.writeText(selection).catch(() => undefined); }}
                className="rounded-md px-2.5 py-1 text-[12.5px] hover:bg-panel-2">{tr('ui.terminal.copy')}</button>
            </div>
          )}
        </div>

        {/* Phones: the keys a soft keyboard doesn't have. */}
        <div className="flex flex-none gap-1.5 border-t border-line bg-panel p-2 md:hidden" aria-label={tr('ui.terminal.extraKeys')}>
          {([
            ['Esc', '\x1b'], ['Tab', '\t'], ['↑', '\x1b[A'], ['↓', '\x1b[B'], ['←', '\x1b[D'], ['→', '\x1b[C'],
          ] as const).map(([label, seq]) => (
            <button key={label} type="button" onClick={() => key(seq)}
              className="flex-1 rounded-md border border-line bg-panel-2 py-2 font-mono text-[12px]">{label}</button>
          ))}
          <button type="button" aria-pressed={ctrlArmed} onClick={() => setCtrlArmed((v) => !v)}
            className={cn('flex-1 rounded-md border border-line py-2 font-mono text-[12px]', ctrlArmed ? 'bg-accent text-accent-foreground' : 'bg-panel-2')}>
            <kbd className="font-mono">Ctrl</kbd>
          </button>
        </div>
      </div>
    </section>
  );
}
