import {
  useCallback, useEffect, useId, useLayoutEffect, useMemo, useRef, useState,
  type CSSProperties, type KeyboardEvent as ReactKeyboardEvent,
} from 'react';
import { createPortal } from 'react-dom';
import { ArrowUpRight, ChevronDown, Plus, X } from 'lucide-react';
import { AgentBadge } from '@/components/StartChat';
import { DeviceIcon } from '@/components/SidebarChats';
import type { AgentAvatar } from '@/lib/agentAvatar';
import {
  chatDevice, chatTimestampMs, compareChatTimeDesc, deviceChipCode, deviceLabel, deviceNameWithOs,
  isSnoozedChat, type ChatRanOn,
} from '@/lib/chatGroups';
import { dateLocale, tr } from '@/lib/i18n';
import { projectSwatch, type Project } from '@/lib/projects';
import { cn } from '@/lib/utils';

export interface BreadcrumbChat {
  id: string;
  title: string;
  kind: 'agent' | 'team';
  agent_id: string | null;
  team_id: string | null;
  project_id?: string | null;
  updated_at?: string;
  pinned?: boolean;
  archived?: boolean;
  snoozed_until?: string | null;
  settled?: boolean;
  running?: boolean;
  waiting?: boolean;
  ran_on?: ChatRanOn | null;
}

export interface ProjectBreadcrumbProps {
  project: Project;
  projects: Project[];
  chats: BreadcrumbChat[];
  activeChatId: string | null;
  chatTitle: string;
  runningIds?: ReadonlySet<string>;
  waitingIds?: ReadonlySet<string>;
  agentName: (chat: BreadcrumbChat) => string;
  agentAvatar?: (chat: BreadcrumbChat) => AgentAvatar | null | undefined;
  onSelectChat: (chat: BreadcrumbChat) => void;
  onNewInProject: (project: Project) => void;
  onOpenOverview: (project: Project) => void;
}

const MOBILE_BREAKPOINT = 768;

function isMobileViewport(): boolean {
  return typeof window !== 'undefined' && window.innerWidth < MOBILE_BREAKPOINT;
}

function fmtShortTime(iso: string | null | undefined, nowMs: number): string {
  const ms = chatTimestampMs(iso);
  if (ms <= 0) return '';
  const secs = Math.max(0, Math.floor((nowMs - ms) / 1000));
  if (secs < 60) return tr('ui.sidebarChats.now');
  if (secs < 3600) return `${Math.floor(secs / 60)}m`;
  if (secs < 86_400) return `${Math.floor(secs / 3600)}h`;
  if (secs < 7 * 86_400) return `${Math.floor(secs / 86_400)}d`;
  return new Intl.DateTimeFormat(dateLocale(), { month: 'short', day: 'numeric' }).format(new Date(ms));
}

/**
 * In-chat `● Project Name ▾ / Chat Title` breadcrumb switcher:
 * - Desktop (`>= 768px`): opens an anchored popover with project switcher tabs,
 *   active sibling chats, `+ New in Project`, and `Project Overview ↗`.
 * - Phone (`< 768px`): 1-tap `44px+` stacked header pill opening a touch-sized
 *   bottom sheet with `>= 44px` targets throughout.
 */
export function ProjectBreadcrumb({
  project,
  projects,
  chats,
  activeChatId,
  chatTitle,
  runningIds,
  waitingIds,
  agentName,
  agentAvatar,
  onSelectChat,
  onNewInProject,
  onOpenOverview,
}: ProjectBreadcrumbProps) {
  const [open, setOpen] = useState(false);
  const [selectedProjectId, setSelectedProjectId] = useState(project.id);
  const [mobile, setMobile] = useState(isMobileViewport);
  const [popoverStyle, setPopoverStyle] = useState<CSSProperties>({});
  const idBase = useId();
  const triggerRef = useRef<HTMLButtonElement>(null);
  const panelRef = useRef<HTMLDivElement>(null);
  const tabRefs = useRef<Map<string, HTMLButtonElement>>(new Map());
  const tabId = (pid: string) => `${idBase}-tab-${pid}`;
  const panelId = `${idBase}-panel`;

  const close = useCallback((returnFocus = false) => {
    setOpen(false);
    if (returnFocus) triggerRef.current?.focus();
  }, []);

  // Close when switching chats or moving to another project.
  useEffect(() => {
    setOpen(false);
    setSelectedProjectId(project.id);
  }, [activeChatId, project.id]);

  // Reset tab selection to the current chat's project each time the switcher opens,
  // and move focus into the dialog (onto the active project tab).
  useEffect(() => {
    if (!open) return;
    setSelectedProjectId(project.id);
    setMobile(isMobileViewport());
    const activeTab = tabRefs.current.get(project.id);
    if (activeTab) activeTab.focus();
    else panelRef.current?.focus();
  }, [open, project.id]);

  // Keep desktop popover anchored cleanly under the trigger and track viewport breakpoint.
  useLayoutEffect(() => {
    if (!open) return;
    const place = () => {
      const nextMobile = isMobileViewport();
      setMobile(nextMobile);
      if (nextMobile) return;
      const rect = triggerRef.current?.getBoundingClientRect();
      if (!rect) return;
      const width = Math.min(326, Math.max(260, window.innerWidth - 24));
      const left = Math.max(12, Math.min(rect.left, window.innerWidth - width - 12));
      const maxTop = Math.max(12, window.innerHeight - 320);
      const top = Math.max(12, Math.min(rect.bottom + 6, maxTop));
      setPopoverStyle({ left, top, width });
    };
    place();
    window.addEventListener('resize', place);
    return () => window.removeEventListener('resize', place);
  }, [open]);

  // Dismiss on outside click (desktop) and Escape (both desktop and phone),
  // and trap Tab focus inside the modal bottom sheet on phone.
  useEffect(() => {
    if (!open) return;
    const onDown = (event: MouseEvent) => {
      if (isMobileViewport()) return;
      const target = event.target as Node;
      if (panelRef.current?.contains(target) || triggerRef.current?.contains(target)) return;
      setOpen(false);
    };
    const onKey = (event: KeyboardEvent) => {
      if (event.key === 'Escape') {
        event.preventDefault();
        close(true);
        return;
      }
      if (event.key === 'Tab' && mobile && panelRef.current) {
        const focusables = Array.from(
          panelRef.current.querySelectorAll<HTMLElement>(
            'button:not([disabled]), [href], input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])',
          ),
        ).filter((el) => el.tabIndex >= 0);
        if (focusables.length === 0) {
          event.preventDefault();
          return;
        }
        const first = focusables[0];
        const last = focusables[focusables.length - 1];
        const active = document.activeElement as HTMLElement | null;
        if (event.shiftKey) {
          if (!active || active === first || !panelRef.current.contains(active)) {
            event.preventDefault();
            last.focus();
          }
        } else if (!active || active === last || !panelRef.current.contains(active)) {
          event.preventDefault();
          first.focus();
        }
      }
    };
    document.addEventListener('mousedown', onDown);
    document.addEventListener('keydown', onKey);
    return () => {
      document.removeEventListener('mousedown', onDown);
      document.removeEventListener('keydown', onKey);
    };
  }, [open, mobile, close]);

  const nowMs = Date.now();

  const orderedProjects = useMemo(() => {
    const byId = new Map<string, Project>();
    for (const p of projects) {
      if (p.id && !p.archived) byId.set(p.id, p);
    }
    if (!byId.has(project.id)) byId.set(project.id, project);

    const latestByProject = new Map<string, string>();
    for (const c of chats) {
      if (!c.project_id || c.archived || c.settled || isSnoozedChat(c, nowMs)) continue;
      const prev = latestByProject.get(c.project_id);
      if (!prev || compareChatTimeDesc(c.updated_at, prev) < 0) {
        if (c.updated_at) latestByProject.set(c.project_id, c.updated_at);
      }
    }

    return [...byId.values()].sort((a, b) =>
      Number(!!b.pinned) - Number(!!a.pinned)
      || compareChatTimeDesc(latestByProject.get(a.id), latestByProject.get(b.id))
      || a.name.localeCompare(b.name));
  }, [projects, project, chats, nowMs]);

  const selectedProject = useMemo(
    () => orderedProjects.find((p) => p.id === selectedProjectId) ?? project,
    [orderedProjects, selectedProjectId, project],
  );

  const siblingChats = useMemo(() => {
    return chats
      .filter((c) => (
        c.project_id === selectedProject.id
        && !c.archived
        && (!c.settled || c.id === activeChatId)
        && (!isSnoozedChat(c, nowMs) || c.id === activeChatId)
      ))
      .sort((a, b) =>
        Number(!!b.pinned) - Number(!!a.pinned)
        || compareChatTimeDesc(a.updated_at, b.updated_at));
  }, [chats, selectedProject.id, activeChatId, nowMs]);

  const onTabKeyDown = (event: ReactKeyboardEvent<HTMLButtonElement>, index: number) => {
    if (orderedProjects.length === 0) return;
    let nextIdx: number | null = null;
    if (event.key === 'ArrowRight') nextIdx = (index + 1) % orderedProjects.length;
    else if (event.key === 'ArrowLeft') nextIdx = (index - 1 + orderedProjects.length) % orderedProjects.length;
    else if (event.key === 'Home') nextIdx = 0;
    else if (event.key === 'End') nextIdx = orderedProjects.length - 1;
    if (nextIdx === null) return;
    event.preventDefault();
    const targetProject = orderedProjects[nextIdx];
    setSelectedProjectId(targetProject.id);
    tabRefs.current.get(targetProject.id)?.focus();
  };

  const switcherBody = (
    <>
      {mobile && (
        <>
          <div aria-hidden="true" className="mx-auto mb-2.5 h-1 w-9 rounded-full bg-fg-dim/30" />
          <div className="mb-2 flex items-center justify-between gap-2">
            <span className="text-[14px] font-bold text-fg">{tr('ui.projectBreadcrumb.switchProjectChat')}</span>
            <button
              type="button"
              onClick={() => close(true)}
              aria-label={tr('ui.projectBreadcrumb.closeSwitcher')}
              className="grid h-11 w-11 flex-none place-items-center rounded-[10px] text-fg-dim transition-colors hover:bg-panel-2 hover:text-fg"
            >
              <X className="h-4 w-4" strokeWidth={2.2} aria-hidden="true" />
            </button>
          </div>
        </>
      )}

      {/* Project switcher tabs */}
      <div
        role="tablist"
        aria-label={tr('ui.projectBreadcrumb.projects')}
        className="mb-1.5 flex gap-1 overflow-x-auto border-b border-line pb-2 [scrollbar-width:none]"
      >
        {orderedProjects.map((p, index) => {
          const active = p.id === selectedProject.id;
          return (
            <button
              key={p.id}
              id={tabId(p.id)}
              ref={(el) => {
                if (el) tabRefs.current.set(p.id, el);
                else tabRefs.current.delete(p.id);
              }}
              type="button"
              role="tab"
              aria-selected={active}
              aria-controls={panelId}
              tabIndex={active ? 0 : -1}
              onClick={() => setSelectedProjectId(p.id)}
              onKeyDown={(e) => onTabKeyDown(e, index)}
              className={cn(
                'inline-flex flex-none items-center gap-1.5 rounded-full border text-[12px] font-semibold transition-colors',
                mobile ? 'min-h-11 px-3' : 'h-[26px] px-2.5 text-[11px]',
                active
                  ? 'border-accent-ink bg-panel-2 text-fg'
                  : 'border-line bg-bg text-fg-dim hover:text-fg',
              )}
            >
              <span
                aria-hidden="true"
                className="h-2 w-2 flex-none rounded-full"
                style={{ backgroundColor: projectSwatch(p) }}
              />
              <span className="max-w-[10rem] truncate">{p.name}</span>
            </button>
          );
        })}
      </div>

      {/* Sibling chats in selected project */}
      <div
        id={panelId}
        role="tabpanel"
        aria-labelledby={tabId(selectedProject.id)}
        className={cn(
          'flex flex-col gap-0.5 overflow-y-auto overscroll-contain [scrollbar-width:thin]',
          mobile ? 'max-h-[42dvh]' : 'max-h-[210px]',
        )}
      >
        {siblingChats.length === 0 ? (
          <p className="px-2 py-4 text-center text-[12px] text-fg-dim">
            {tr('ui.projectBreadcrumb.noActiveChats', { name: selectedProject.name })}
          </p>
        ) : (
          siblingChats.map((c) => {
            const selected = c.id === activeChatId;
            const busy = !!c.running || !!runningIds?.has(c.id);
            const waiting = !busy && (!!c.waiting || !!waitingIds?.has(c.id));
            const who = agentName(c);
            const device = chatDevice(c);
            const offServer = device && device.kind !== 'server';
            const deviceName = offServer ? deviceLabel(device) : '';
            const deviceCode = offServer ? deviceChipCode(device.kind) : '';
            const deviceTip = offServer ? tr('ui.chatDevices.ranOnName', { name: deviceNameWithOs(deviceName, device.platform) }) : '';
            const shortTime = fmtShortTime(c.updated_at, nowMs);

            return (
              <button
                key={c.id}
                type="button"
                aria-current={selected ? 'page' : undefined}
                onClick={() => {
                  close(false);
                  onSelectChat(c);
                }}
                className={cn(
                  'relative flex w-full items-center gap-2 rounded-[8px] px-2 text-left transition-colors',
                  mobile ? 'min-h-11 text-[13.5px]' : 'min-h-[32px] text-[12.5px]',
                  selected
                    ? 'bg-panel-2 font-semibold text-fg'
                    : 'text-fg/90 hover:bg-panel-2',
                )}
              >
                {selected && (
                  <span
                    aria-hidden="true"
                    className="absolute bottom-1.5 left-0 top-1.5 w-[2.5px] rounded-r bg-accent-ink dark:bg-accent"
                  />
                )}
                <AgentBadge name={who} team={c.kind === 'team'} avatar={agentAvatar?.(c)} size="sm" />
                <span className="min-w-0 flex-1 truncate">{c.title}</span>
                {offServer && deviceName && (
                  <span
                    role="img"
                    title={deviceTip}
                    aria-label={deviceTip}
                    className="inline-flex h-[17px] flex-none items-center gap-0.5 rounded border border-line bg-bg px-1 font-mono text-[9px] font-semibold text-fg-dim"
                  >
                    <DeviceIcon kind={device.kind} form={device.form} size={10} />
                    <span aria-hidden="true">{deviceCode || deviceName}</span>
                  </span>
                )}
                {busy ? (
                  <span className="inline-flex h-[18px] flex-none items-center gap-0.5 rounded-full border border-accent-ink/35 bg-accent/20 px-1.5 font-mono text-[9.5px] font-bold text-accent-ink">
                    <span aria-hidden="true">●</span>
                    <span>{tr('ui.sidebarChats.runBadge')}</span>
                  </span>
                ) : waiting ? (
                  <span className="inline-flex h-[18px] flex-none items-center gap-0.5 rounded-full border border-warn-ink/35 bg-warn/20 px-1.5 font-mono text-[9.5px] font-bold text-warn-ink">
                    <span aria-hidden="true">▲</span>
                    <span>{tr('ui.sidebarChats.waitBadge')}</span>
                  </span>
                ) : shortTime ? (
                  <span className="flex-none font-mono text-[10px] text-fg-dim">{shortTime}</span>
                ) : null}
              </button>
            );
          })
        )}
      </div>

      {/* Footer actions: + New in Project & Project Overview ↗ */}
      <div className={cn('mt-2 flex gap-1.5 border-t border-line pt-2', mobile && 'gap-2 pt-2.5')}>
        <button
          type="button"
          onClick={() => {
            close(false);
            onNewInProject(selectedProject);
          }}
          className={cn(
            'inline-flex flex-1 items-center justify-center gap-1.5 rounded-[8px] bg-accent px-3 font-semibold text-accent-foreground transition-opacity hover:opacity-90',
            mobile ? 'min-h-11 text-[13px]' : 'h-[30px] text-[12px]',
          )}
        >
          <Plus className="h-3.5 w-3.5 flex-none" strokeWidth={2.5} aria-hidden="true" />
          <span className="truncate">{tr('ui.projectBreadcrumb.newInProject', { name: selectedProject.name })}</span>
        </button>
        <button
          type="button"
          onClick={() => {
            close(false);
            onOpenOverview(selectedProject);
          }}
          className={cn(
            'inline-flex flex-none items-center justify-center gap-1 rounded-[8px] border border-line bg-bg px-3 font-semibold text-fg transition-colors hover:border-fg-dim hover:bg-panel-2',
            mobile ? 'min-h-11 text-[13px]' : 'h-[30px] text-[12px]',
          )}
        >
          <span>{tr('ui.projectBreadcrumb.projectOverview')}</span>
          <ArrowUpRight className="h-3.5 w-3.5 flex-none text-fg-dim" strokeWidth={2.2} aria-hidden="true" />
        </button>
      </div>
    </>
  );

  return (
    <div className="flex min-w-0 flex-1 flex-nowrap items-center gap-2 overflow-hidden">
      <button
        ref={triggerRef}
        type="button"
        data-testid="project-breadcrumb-trigger"
        aria-haspopup="dialog"
        aria-expanded={open}
        aria-label={tr('ui.projectBreadcrumb.switchProjectChatName', { name: project.name })}
        onClick={() => {
          setMobile(isMobileViewport());
          setOpen((v) => !v);
        }}
        className={cn(
          'inline-flex min-h-11 min-w-0 flex-1 flex-col justify-center rounded-[10px] border border-line bg-bg px-2.5 py-1 text-left transition-colors hover:border-accent-ink md:h-[30px] md:min-h-0 md:max-w-[16rem] md:flex-none md:flex-row md:items-center md:gap-1.5 md:rounded-lg md:bg-panel-2 md:px-2.5 md:py-0',
          open && 'border-accent-ink',
        )}
      >
        <span className="flex min-w-0 items-center gap-1.5 text-[11px] font-bold leading-tight text-fg-dim md:text-[12.5px] md:font-semibold md:text-fg">
          <span
            aria-hidden="true"
            className="h-2 w-2 flex-none rounded-full"
            style={{ backgroundColor: projectSwatch(project) }}
          />
          <span className="min-w-0 truncate">{project.name}</span>
          <ChevronDown
            aria-hidden="true"
            className={cn('h-3 w-3 flex-none text-fg-dim transition-transform', open && 'rotate-180')}
            strokeWidth={2.5}
          />
        </span>
        <span className="block min-w-0 truncate text-[13px] font-semibold leading-tight text-fg md:hidden">
          {chatTitle}
        </span>
      </button>

      <span aria-hidden="true" className="hidden flex-none text-[13px] text-fg-dim md:inline">/</span>
      <h1 className="sr-only min-w-0 truncate text-[13.5px] font-semibold text-fg md:not-sr-only">
        {chatTitle}
      </h1>

      {open && createPortal(
        mobile ? (
          <>
            <div
              data-testid="project-breadcrumb-backdrop"
              aria-hidden="true"
              className="fixed inset-0 z-[60] bg-black/45"
              onClick={() => close(true)}
            />
            <div
              ref={panelRef}
              tabIndex={-1}
              role="dialog"
              aria-modal="true"
              aria-label={tr('ui.projectBreadcrumb.switchProjectChat')}
              data-testid="project-breadcrumb-sheet"
              className="animate-rise fixed inset-x-0 bottom-0 z-[60] rounded-t-[18px] border-t border-line bg-panel px-3.5 pb-[calc(1rem+env(safe-area-inset-bottom,0px))] pt-2.5 text-fg shadow-panel"
            >
              {switcherBody}
            </div>
          </>
        ) : (
          <div
            ref={panelRef}
            tabIndex={-1}
            role="dialog"
            aria-label={tr('ui.projectBreadcrumb.switchProjectChat')}
            data-testid="project-breadcrumb-popover"
            style={popoverStyle}
            className="animate-rise fixed z-[60] rounded-xl border border-line bg-panel p-2 text-fg shadow-panel"
          >
            {switcherBody}
          </div>
        ),
        document.body,
      )}
    </div>
  );
}
