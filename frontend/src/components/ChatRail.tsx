import { useCallback, useEffect, useRef, useState, type ReactNode } from 'react';
import { createPortal } from 'react-dom';
import { Check, Clock } from 'lucide-react';
import { cn } from '@/lib/utils';
import type { AgentAvatar } from '@/lib/agentAvatar';
import { AgentBadge } from '@/components/StartChat';
import { ARCHIVED_KEY, SETTLED_KEY, SNOOZED_KEY } from '@/lib/chatGroups';
import { tr } from '@/lib/i18n';

export interface RailChat {
  id: string;
  title: string;
  /** "2h", or what the row shows instead of a time. */
  when: string;
  running?: boolean;
  waiting?: boolean;
  selected?: boolean;
}

export interface RailGroup {
  key: string;
  /** 'device' in By device view; 'project' in Rail-Only Focus Mode quick project-dot flyouts. */
  kind: 'agent' | 'team' | 'device' | 'project';
  id: string;
  name: string;
  avatar?: AgentAvatar | null;
  /** Project swatch colour (kind 'project'). */
  color?: string;
  /** The device's icon (kind 'device'). */
  icon?: ReactNode;
  /** The device's name with its OS (kind 'device'), for the tooltip and screen readers. */
  label?: string;
  chats: RailChat[];
  /** The chat on screen belongs to this group. */
  current?: boolean;
}

interface ChatRailProps {
  groups: RailGroup[];
  pinned: RailChat[];
  snoozedCount?: number;
  settledCount?: number;
  archivedCount: number;
  /** Back to the full list; with a key, with that section open and in view. */
  onExpand: (sectionKey?: string) => void;
  onNew: () => void;
  onNewWith: (group: RailGroup) => void;
  onOpenChat: (chatId: string) => void;
  /** Inside the app sidebar, which has its own expand and New chat buttons. */
  bare?: boolean;
}

const FLYOUT_WIDTH = 276;
const PINNED = '__pinned';

/** The chat list, minimized: project-dot flyouts and agent/team/device tiles.
 *  A thumbnail opens a flyout with that group's chats, so the list never has to widen. */
export function ChatRail({
  groups,
  pinned,
  snoozedCount = 0,
  settledCount = 0,
  archivedCount,
  onExpand,
  onNew,
  onNewWith,
  onOpenChat,
  bare = false,
}: ChatRailProps) {
  const [open, setOpen] = useState<{ key: string; top: number; left: number } | null>(null);
  const [tip, setTip] = useState<{ key: string; text: string; top: number; left: number } | null>(null);
  const railRef = useRef<HTMLElement>(null);
  const flyoutRef = useRef<HTMLDivElement>(null);
  const closeTimer = useRef(0);
  const openTimer = useRef(0);

  const clearTimers = () => {
    window.clearTimeout(closeTimer.current);
    window.clearTimeout(openTimer.current);
  };
  useEffect(() => clearTimers, []);

  const clearTip = useCallback(() => setTip(null), []);
  const showTip = useCallback((key: string, text: string, anchor: HTMLElement) => {
    const rect = anchor.getBoundingClientRect();
    setTip({ key, text, top: rect.top + rect.height / 2, left: rect.right + 10 });
  }, []);

  const show = useCallback((key: string, anchor: HTMLElement) => {
    const rect = anchor.getBoundingClientRect();
    setTip(null);
    setOpen({ key, top: rect.top, left: rect.right + 8 });
  }, []);
  const close = useCallback(() => {
    clearTimers();
    setTip(null);
    setOpen(null);
  }, []);

  useEffect(() => {
    if (!tip) return;
    window.addEventListener('resize', clearTip);
    return () => window.removeEventListener('resize', clearTip);
  }, [tip, clearTip]);

  // Hover opens after a beat and closes a beat after the pointer leaves both
  // the thumbnail and the flyout; a click or the keyboard opens it at once.
  const hoverIn = (key: string, anchor: HTMLElement) => {
    clearTimers();
    openTimer.current = window.setTimeout(() => show(key, anchor), open ? 60 : 220);
  };
  const hoverOut = () => {
    clearTimers();
    closeTimer.current = window.setTimeout(() => setOpen(null), 260);
  };

  useEffect(() => {
    if (!open) return;
    const onDown = (event: MouseEvent) => {
      const target = event.target as Node;
      if (!flyoutRef.current?.contains(target) && !railRef.current?.contains(target)) close();
    };
    const onKey = (event: KeyboardEvent) => {
      if (event.key !== 'Escape') return;
      event.preventDefault();
      const key = open.key;
      close();
      railRef.current?.querySelector<HTMLElement>(`[data-rail-key="${CSS.escape(key)}"]`)?.focus();
    };
    document.addEventListener('mousedown', onDown);
    document.addEventListener('keydown', onKey);
    window.addEventListener('resize', close);
    return () => {
      document.removeEventListener('mousedown', onDown);
      document.removeEventListener('keydown', onKey);
      window.removeEventListener('resize', close);
    };
  }, [open, close]);

  // Keep the flyout on screen when its thumbnail is near the bottom.
  const [shift, setShift] = useState(0);
  useEffect(() => {
    if (!open || !flyoutRef.current) {
      setShift(0);
      return;
    }
    const overflow = open.top + flyoutRef.current.offsetHeight + 12 - window.innerHeight;
    setShift(overflow > 0 ? Math.min(overflow, open.top - 8) : 0);
  }, [open]);

  const tile = (
    key: string,
    label: string,
    content: ReactNode,
    opts: { current?: boolean; running?: boolean; tip?: string } = {},
  ) => (
    <button
      key={key}
      type="button"
      data-rail-key={key}
      aria-label={label}
      aria-haspopup="dialog"
      aria-expanded={open?.key === key}
      onClick={(e) => (open?.key === key ? close() : (clearTimers(), show(key, e.currentTarget)))}
      onMouseEnter={(e) => {
        if (opts.tip) showTip(key, opts.tip, e.currentTarget);
        hoverIn(key, e.currentTarget);
      }}
      onMouseLeave={() => {
        clearTip();
        hoverOut();
      }}
      onFocus={(e) => {
        if (opts.tip) showTip(key, opts.tip, e.currentTarget);
      }}
      onBlur={clearTip}
      className={cn(
        'cx-rail-trigger relative grid h-11 w-11 flex-none place-items-center rounded-[10px] transition-colors hover:bg-panel-2 md:h-[38px] md:w-[38px]',
        (opts.current || open?.key === key) && 'bg-panel-2',
      )}
    >
      {opts.current && <span aria-hidden className="absolute -left-[7px] bottom-2 top-2 w-[3px] rounded-r bg-accent-ink dark:bg-accent" />}
      {content}
      {opts.running && (
        <span aria-label={tr('ui.chatRail.working')} title={tr('ui.chatRail.working_3b4d')} className="absolute right-0.5 top-0.5 h-2.5 w-2.5 animate-pulse rounded-full border-2 border-panel bg-accent" />
      )}
    </button>
  );

  const projects = groups.filter((g) => g.kind === 'project');
  const agents = groups.filter((g) => g.kind === 'agent');
  const teams = groups.filter((g) => g.kind === 'team');
  const devices = groups.filter((g) => g.kind === 'device');

  const groupTile = (g: RailGroup) => {
    const unit = g.chats.length === 1 ? tr('ui.chatRail.chat') : tr('ui.chatRail.chats');
    if (g.kind === 'project') {
      return tile(
        g.key,
        tr('ui.chatRail.projectChats', { name: g.name, count: g.chats.length, value: unit }),
        <span aria-hidden="true" className="grid h-[26px] w-[26px] place-items-center rounded-[8px] border border-line bg-panel">
          <span className="h-2 w-2 rounded-full" style={{ backgroundColor: g.color || 'var(--accent)' }} />
        </span>,
        { current: g.current, running: g.chats.some((c) => c.running), tip: `${g.name} (${g.chats.length})` },
      );
    }
    return tile(
      g.key,
      g.kind === 'device'
        ? tr('ui.chatRail.deviceChats', { name: g.label || g.name, count: g.chats.length, value: unit })
        : `${g.name}${g.kind === 'team' ? ' team' : ''}, ${g.chats.length} ${unit}`,
      g.kind === 'device'
        ? <span aria-hidden title={g.label || g.name} className="grid h-7 w-7 place-items-center rounded-[7px] border border-line bg-panel-2 text-fg">{g.icon}</span>
        : <AgentBadge name={g.name} team={g.kind === 'team'} avatar={g.avatar} size="lg" />,
      { current: g.current, running: g.chats.some((c) => c.running) },
    );
  };

  const shownGroup = open && open.key !== PINNED ? groups.find((g) => g.key === open.key) : undefined;
  const shownChats = open?.key === PINNED ? pinned : shownGroup?.chats;

  return (
    <nav ref={railRef} aria-label={tr('ui.chatRail.conversationsMinimized')} className={cn('flex h-full min-h-0 w-full flex-col items-center gap-1', bare ? 'py-0.5' : 'py-2.5')}>
      {!bare && (<>
      <button
        type="button"
        onClick={() => onExpand()}
        aria-label={tr('ui.chatRail.showTheFullChatList')}
        title={tr('ui.chatRail.showTheFullChatList')}
        className="grid h-9 w-9 flex-none place-items-center rounded-lg text-fg-dim hover:bg-panel-2 hover:text-fg"
      >
        <svg aria-hidden width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><path d="m13 17 5-5-5-5M6 17l5-5-5-5" /></svg>
      </button>
      <button
        type="button"
        onClick={onNew}
        aria-label={tr('ui.chatRail.newChat')}
        title={tr('ui.chatRail.newChat')}
        className="grid h-9 w-9 flex-none place-items-center rounded-lg border border-line text-[15px] hover:border-fg-dim"
      >
        <span aria-hidden>+</span>
      </button>
      <span aria-hidden className="my-0.5 h-px w-6 flex-none bg-line" />
      </>)}
      <div
        className="flex min-h-0 w-full flex-1 flex-col items-center gap-1 overflow-y-auto overscroll-contain [scrollbar-width:none]"
        onScroll={() => { clearTip(); close(); }}
      >
        {projects.map(groupTile)}
        {projects.length > 0 && (pinned.length > 0 || agents.length > 0 || teams.length > 0) && (
          <span aria-hidden className="my-0.5 h-px w-6 flex-none bg-line" />
        )}
        {pinned.length > 0 && tile(PINNED, `Pinned, ${pinned.length} ${pinned.length === 1 ? 'chat' : 'chats'}`,
          <span aria-hidden className="font-mono text-[13px] text-fg-dim">▲</span>)}
        {agents.map(groupTile)}
        {agents.length > 0 && teams.length > 0 && <span aria-hidden className="my-0.5 h-px w-6 flex-none bg-line" />}
        {teams.map(groupTile)}
        {devices.map(groupTile)}
      </div>
      {snoozedCount > 0 && (
        <button
          type="button"
          onClick={() => onExpand(SNOOZED_KEY)}
          aria-label={tr('ui.chatRail.snoozedSnoozedcountValue', { snoozedCount, value: snoozedCount === 1 ? tr('ui.chatRail.chat') : tr('ui.chatRail.chats') })}
          title={tr('ui.chatRail.snoozedSnoozedcount', { snoozedCount })}
          className="grid h-8 w-8 flex-none place-items-center rounded-lg text-fg-dim hover:bg-panel-2 hover:text-fg"
        >
          <Clock aria-hidden size={14} />
        </button>
      )}
      {settledCount > 0 && (
        <button
          type="button"
          onClick={() => onExpand(SETTLED_KEY)}
          aria-label={tr('ui.chatRail.settledSettledcountValue', { settledCount, value: settledCount === 1 ? tr('ui.chatRail.chat') : tr('ui.chatRail.chats') })}
          title={tr('ui.chatRail.settledSettledcount', { settledCount })}
          className="grid h-8 w-8 flex-none place-items-center rounded-lg text-fg-dim hover:bg-panel-2 hover:text-fg"
        >
          <Check aria-hidden size={14} />
        </button>
      )}
      {archivedCount > 0 && (
        <button
          type="button"
          onClick={() => onExpand(ARCHIVED_KEY)}
          aria-label={tr('ui.chatRail.archivedArchivedcountValue', { archivedCount, value: archivedCount === 1 ? tr('ui.chatRail.chat') : tr('ui.chatRail.chats') })}
          title={tr('ui.chatRail.archivedArchivedcount', { archivedCount })}
          className="grid h-8 w-8 flex-none place-items-center rounded-lg text-fg-dim hover:bg-panel-2 hover:text-fg"
        >
          <svg aria-hidden width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"><rect x="3" y="4" width="18" height="5" rx="1" /><path d="M5 9v10a1 1 0 0 0 1 1h12a1 1 0 0 0 1-1V9M10 13h4" /></svg>
        </button>
      )}

      {open && shownChats && (
        <div
          ref={flyoutRef}
          role="dialog"
          data-popover=""
          aria-label={shownGroup ? tr('ui.chatRail.nameChats', { name: shownGroup.name }) : tr('ui.chatRail.pinnedChats')}
          onMouseEnter={clearTimers}
          onMouseLeave={hoverOut}
          style={{ top: open.top - 4 - shift, left: open.left, width: FLYOUT_WIDTH }}
          className="animate-rise fixed z-50 flex max-h-[min(70vh,480px)] flex-col overflow-hidden rounded-xl border border-line bg-panel shadow-panel"
        >
          <div className="flex flex-none items-center gap-2 border-b border-line px-3 py-2">
            {shownGroup?.kind === 'project'
              ? <span aria-hidden="true" className="h-2.5 w-2.5 flex-none rounded-full" style={{ backgroundColor: shownGroup.color || 'var(--accent)' }} />
              : shownGroup?.kind === 'device'
                ? <span aria-hidden className="grid h-[22px] w-[22px] flex-none place-items-center rounded-[5px] border border-line bg-panel-2">{shownGroup.icon}</span>
                : shownGroup
                  ? <AgentBadge name={shownGroup.name} team={shownGroup.kind === 'team'} avatar={shownGroup.avatar} />
                  : <span aria-hidden className="w-[22px] text-center font-mono text-[12px] text-fg-dim">▲</span>}
            <span className="min-w-0 flex-1 truncate text-[12.5px] font-semibold">
              {shownGroup ? shownGroup.name : tr('ui.chatRail.pinned')}
              {shownGroup?.kind === 'team' && <span className="ml-1.5 rounded-[3px] border border-line px-1 align-[1px] font-mono text-[9.5px] font-normal text-fg-dim">{tr('ui.chatRail.team')}</span>}
            </span>
            {shownGroup && shownGroup.kind !== 'device' && (
              <button
                type="button"
                onClick={() => { close(); onNewWith(shownGroup); }}
                aria-label={shownGroup.kind === 'project'
                  ? tr('ui.chatRail.newChatInProject', { name: shownGroup.name })
                  : tr('ui.chatRail.newChatWithName', { name: shownGroup.name })}
                title={shownGroup.kind === 'project'
                  ? tr('ui.chatRail.newChatInProject', { name: shownGroup.name })
                  : tr('ui.chatRail.newChatWithName', { name: shownGroup.name })}
                className="grid h-6 w-6 flex-none place-items-center rounded border border-line text-[13px] text-fg-dim hover:border-fg-dim hover:text-fg"
              >
                <span aria-hidden>+</span>
              </button>
            )}
          </div>
          <ul className="min-h-0 flex-1 overflow-y-auto overscroll-contain">
            {shownChats.map((chat) => (
              <li key={chat.id}>
                <button
                  type="button"
                  aria-current={chat.selected ? 'true' : undefined}
                  onClick={() => { close(); onOpenChat(chat.id); }}
                  className={cn('flex min-h-10 w-full items-center gap-2 border-b border-line px-3 py-2 text-left text-[12.5px] hover:bg-panel-2', chat.selected && 'bg-panel-2')}
                >
                  <span aria-hidden className={cn('h-1.5 w-1.5 flex-none rounded-full', chat.waiting ? 'bg-warn' : chat.running ? 'animate-pulse bg-accent' : 'bg-transparent')} />
                  <span className={cn('min-w-0 flex-1 truncate', chat.selected && 'font-medium')}>{chat.title}</span>
                  <span className={cn('flex-none font-mono text-[10px]', chat.waiting ? 'text-warn-ink' : chat.running ? 'text-accent-ink' : 'text-fg-dim')}>
                    {chat.waiting ? tr('ui.sidebarChats.waitBadge') : chat.running ? tr('ui.chatRail.working') : chat.when}
                  </span>
                </button>
              </li>
            ))}
          </ul>
          <div className="flex flex-none items-center justify-between border-t border-line px-3 py-2 font-mono text-[10.5px] text-fg-dim">
            <span>{shownChats.length} {shownChats.length === 1 ? tr('ui.chatRail.chat') : tr('ui.chatRail.chats')}</span>
            <button type="button" onClick={() => { const key = open.key; close(); onExpand(key === PINNED ? 'pinned' : key); }} className="font-sans text-[11px] font-semibold text-accent-ink hover:underline">
              {shownGroup?.kind === 'project' ? `${tr('ui.chatRail.expandPanel')} ⌘[` : tr('ui.chatRail.openInFullList')}
            </button>
          </div>
        </div>
      )}
      {tip && open?.key !== tip.key && createPortal(
        <span
          aria-hidden="true"
          data-testid="rail-floating-tip"
          style={{ top: tip.top, left: tip.left }}
          className="cx-rail-tip cx-rail-tip-fixed"
        >
          <span>{tip.text}</span>
        </span>,
        document.body,
      )}
    </nav>
  );
}
