import React, { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState } from 'react';
import { api } from '@/lib/api';
import { desktop, isDesktop, onDesktopEvent, systemNotify, type EngineStatus } from '@/lib/desktop';
import { usePolling } from '@/hooks/usePolling';
import { useUser } from '@/context/AppContext';
import { getViewingChat, isLookingAtChat, subscribeViewingChat } from '@/lib/chatPresence';
import { chatIdFromHref } from '@/lib/chatNav';
import { answerApproval, approvalPreview, approvalTitle } from '@/lib/approvals';
import { tr } from '@/lib/i18n';
import { stripInlineThinking } from '@/components/ThinkingBlock';
import {
  ASKED_KEY, OFF_KEY, answerPushOffer, canOfferPush, enablePush, getPushState, keepPushOn, reportPresence, syncMutedEvents,
} from '@/lib/push';
import { useInRouterContext, useLocation } from 'react-router-dom';

/** Events the app can notify about. Matches the rows on the Notifications screen. */
export type NotificationEvent =
  | 'approval'
  | 'question'
  | 'agent_alert'
  | 'chat_reply'
  | 'task_finished'
  | 'task_failed'
  | 'refused'
  | 'engine';

export const EVENT_LABELS: Record<NotificationEvent, { title: string; detail: string; alwaysInApp?: boolean }> = {
  approval: { get title() { return tr('ui.notificationsContext.approvalNeeded'); }, get detail() { return tr('ui.notificationsContext.aChatOrTaskIs'); }, alwaysInApp: true },
  question: { get title() { return tr('ui.notificationsContext.agentAsksAQuestion'); }, get detail() { return tr('ui.notificationsContext.aChatIsWaitingFor'); }, alwaysInApp: true },
  agent_alert: { get title() { return tr('ui.notificationsContext.agentAlert'); }, get detail() { return tr('ui.notificationsContext.anAgentUsedNotifyMe'); } },
  chat_reply: { get title() { return tr('ui.notificationsContext.chatReply'); }, get detail() { return tr('ui.notificationsContext.anAgentFinishedReplyingWhile'); } },
  task_finished: { get title() { return tr('ui.notificationsContext.taskFinished'); }, get detail() { return tr('ui.notificationsContext.onlyWhenTheWindowIsn'); } },
  task_failed: { get title() { return tr('ui.notificationsContext.taskFailed'); }, get detail() { return tr('ui.notificationsContext.withTheReasonAndA'); } },
  refused: { get title() { return tr('ui.notificationsContext.commandRefusedOrAddressBlocked'); }, get detail() { return tr('ui.notificationsContext.outsideTheWorkingFolderOr'); } },
  engine: { get title() { return tr('ui.notificationsContext.engineStopped'); }, get detail() { return tr('ui.notificationsContext.theLocalEngineQuitOr'); }, alwaysInApp: true },
};

/** Events the server also pushes to a browser with push on (common/webpush.py
 *  EVENTS). Switching one off on this browser stops its pushes too. */
const PUSHED_EVENTS: NotificationEvent[] = ['approval', 'question', 'agent_alert', 'chat_reply', 'task_finished', 'task_failed'];

/** A reply's first words for a notification (160 characters at most), never
 *  including the model's `<think>` reasoning (closed or not). */
export function replyPreview(text: string, max = 160): string {
  const clean = stripInlineThinking(text);
  const flat = clean.replace(/\s+/g, ' ').trim();
  return flat.length > max ? `${flat.slice(0, max - 1)}…` : flat;
}

/** The pushed events this browser switched off. */
export function mutedEvents(prefs: NotificationPrefs): string[] {
  return PUSHED_EVENTS.filter((event) => !(prefs[event] ?? DEFAULT_PREFS[event]).desktop);
}

export interface ChannelPrefs {
  inApp: boolean;
  desktop: boolean;
}

export type NotificationPrefs = Record<NotificationEvent, ChannelPrefs>;

const DEFAULT_PREFS: NotificationPrefs = {
  approval: { inApp: true, desktop: true },
  question: { inApp: true, desktop: true },
  agent_alert: { inApp: true, desktop: true },
  chat_reply: { inApp: false, desktop: true },
  task_finished: { inApp: true, desktop: true },
  task_failed: { inApp: true, desktop: true },
  refused: { inApp: true, desktop: false },
  engine: { inApp: true, desktop: true },
};

export interface AppNotification {
  id: string;
  event: NotificationEvent;
  title: string;
  body: string;
  /** In-app route to open, e.g. /tasks/abc or /inbox. */
  href?: string;
  createdAt: number;
  read: boolean;
  /** Same tag as the push message for this item, so the browser shows one. */
  tag?: string;
  /** An approval's id: the Windows notification gets Approve and Deny buttons. */
  approvalId?: string;
  /** This approval can only be granted on its card in the app. */
  needsDevice?: boolean;
  /** Stays on screen until the person acts. */
  urgent?: boolean;
  /** Sound again even though a notification with this tag is up (a new
   *  reply in the same chat, a task that finished again). */
  renotify?: boolean;
}

export interface InboxApproval {
  kind: 'approval';
  /** 'chat' when a chat turn is waiting on it; task runs leave it out. */
  source?: 'chat' | 'task';
  id: string;
  /** Chat approvals: the chat, where it opens, and which agent asks. */
  session_id?: string;
  href?: string;
  agent_name?: string;
  full_shell?: boolean;
  needs_device?: boolean;
  run_id: string;
  task_id: string | null;
  step_index: number | null;
  tool_name: string;
  params: Record<string, unknown>;
  risk_level: string;
  details: string;
  status: string;
  created_at: string;
  task_title: string;
}

export interface InboxQuestion {
  kind: 'question';
  id: string;
  session_id: string;
  stream_id: string;
  /** Where it is answered (its chat), and which agent asks. */
  href?: string;
  agent_name?: string;
  question: {
    request_id: string;
    prompt?: string;
    header?: string;
    options?: { id: string; label: string; description?: string | null }[];
    allow_free_text?: boolean;
    recommended_option_id?: string | null;
    auto_submit_seconds?: number | null;
    auto_submit_at?: string | null;
    [key: string]: unknown;
  };
  created_at: string | null;
}

export interface InboxNotification {
  kind: 'notification';
  id: string;
  /** Held back by quiet hours or the daily alert limit: listed, never popped. */
  quiet?: boolean;
  task_id: string | null;
  run_id: string | null;
  session_id: string | null;
  title: string;
  message: string;
  /** In-app page the alert opens, e.g. /settings/apps for "Reconnect Gmail". */
  link?: string | null;
  created_at: string | null;
  task_title: string;
}

/** Something a standing assistant offered to do (agent page, Check-ins). */
export interface InboxOffer {
  kind: 'offer';
  id: string;
  /** Held back by quiet hours or the daily alert limit: listed, never popped. */
  quiet?: boolean;
  agent_id: string;
  agent_name: string;
  title: string;
  details: string;
  plan: string;
  created_at: string | null;
}

/** A skill learned from work, waiting for review before agents can use it. */
export interface InboxSkillDraft {
  kind: 'skill_draft';
  id: string;
  agent_id: string | null;
  agent_name: string;
  session_id: string | null;
  name: string;
  description: string;
  body: string;
  mine: boolean;
  can_approve: boolean;
  /** An admin can save the skill for everyone on the server. */
  can_share?: boolean;
  created_at: string | null;
}

export type InboxItem = InboxApproval | InboxQuestion | InboxNotification | InboxOffer | InboxSkillDraft;

interface TaskSummary {
  id: string;
  title: string;
  status?: string;
  /** "creator": the agent that made the task hears about it and decides whether to tell you. */
  report_to_effective?: string;
}

interface NotificationsContextValue {
  notifications: AppNotification[];
  unread: number;
  inbox: InboxItem[];
  inboxLoaded: boolean;
  refreshInbox: () => Promise<void>;
  /** The person opened an inbox item. A plain alert is then done: it is marked
   * read so it leaves "Needs you". Items that still wait on an answer
   * (approvals, questions, offers, skills to review) stay until answered. */
  openInboxItem: (item: InboxItem) => void;
  markAllRead: () => void;
  markRead: (id: string) => void;
  markChatRead: (chatId: string) => void;
  dismiss: (id: string) => void;
  prefs: NotificationPrefs;
  setPref: (event: NotificationEvent, channel: keyof ChannelPrefs, value: boolean) => void;
  /** Report something that happened in the UI (e.g. a refused command). */
  push: (n: Omit<AppNotification, 'id' | 'createdAt' | 'read'>) => void;
  toasts: AppNotification[];
  /** Offer to turn on notifications (the browser hasn't been asked yet, and
   *  something just happened the person would have been told about). */
  pushOffer: boolean;
  /** Ask the browser for permission and turn push on here. Resolves false when not allowed. */
  acceptPushOffer: () => Promise<boolean>;
  declinePushOffer: () => void;
  /** The browser's notification permission, kept current ('unsupported' without the API). */
  browserPermission: NotificationPermission | 'unsupported';
  /** The server sends push (GET /push): null until known, false in the desktop app. */
  pushAvailable: boolean | null;
  /** Bumped whenever push was switched on or off here or in another tab. */
  pushVersion: number;
  /** Push was switched on or off (Settings): refresh what shows it. */
  notifyPushChanged: () => void;
  dismissToast: (id: string) => void;
  engine: EngineStatus | null;
}

const NotificationsContext = createContext<NotificationsContextValue | null>(null);

const STORE_KEY = 'cognitrix.notifications';
const PREFS_KEY = 'cognitrix.notificationPrefs';
const MAX_KEPT = 60;

function readJson<T>(key: string, fallback: T): T {
  try {
    const raw = localStorage.getItem(key);
    return raw ? (JSON.parse(raw) as T) : fallback;
  } catch {
    return fallback;
  }
}

function safeParse(raw: string): Record<string, unknown> {
  try {
    const value = JSON.parse(raw) as unknown;
    return value && typeof value === 'object' ? (value as Record<string, unknown>) : {};
  } catch {
    return {};
  }
}

function writeJson(key: string, value: unknown) {
  try {
    localStorage.setItem(key, JSON.stringify(value));
  } catch {
    /* storage full or blocked: notifications just won't persist */
  }
}

function readPermission(): NotificationPermission | 'unsupported' {
  return typeof Notification === 'undefined' ? 'unsupported' : Notification.permission;
}

/** The chat on screen, from the address: /home?chat=… (and team chats, /home?team=…&chat=…). */
function chatFromAddress(pathname: string, search: string): string | null {
  if (pathname !== '/home') return null;
  return new URLSearchParams(search).get('chat') || null;
}

/** Reports the chat on screen as the address changes (only inside the router). */
function ChatAddress({ onChange }: { onChange: (chat: string | null) => void }) {
  const { pathname, search } = useLocation();
  const chat = chatFromAddress(pathname, search);
  useEffect(() => onChange(chat), [chat, onChange]);
  return null;
}

export function NotificationsProvider({
  children,
  suppressBackground = false,
}: {
  children: React.ReactNode;
  /** Pop-out windows keep `useNotifications()` working without running duplicate
   *  inbox/task polling or raising duplicate OS notifications alongside main. */
  suppressBackground?: boolean;
}) {
  // History holds task titles and agent questions, so it is kept per account:
  // a different sign-in on the same machine never sees someone else's.
  const { user } = useUser();
  const account = user?.id || user?.email || 'anonymous';
  const storeKey = `${STORE_KEY}:${account}`;
  const prefsKey = `${PREFS_KEY}:${account}`;
  const [notifications, setNotifications] = useState<AppNotification[]>(() => readJson(storeKey, []));
  const [prefs, setPrefs] = useState<NotificationPrefs>(() => ({ ...DEFAULT_PREFS, ...readJson(prefsKey, {}) }));
  const [inbox, setInbox] = useState<InboxItem[]>([]);
  const [inboxLoaded, setInboxLoaded] = useState(false);
  const [toasts, setToasts] = useState<AppNotification[]>([]);
  const [engine, setEngine] = useState<EngineStatus | null>(null);
  const [pushOffer, setPushOffer] = useState(false);
  const [browserPermission, setBrowserPermission] = useState(readPermission);
  const [pushVersion, setPushVersion] = useState(0);
  const [pushAvailable, setPushAvailable] = useState<boolean | null>(null);
  const pushAvailableRef = useRef(pushAvailable);
  pushAvailableRef.current = pushAvailable;
  const userId = user?.id || (user?.email ?? null);
  const inRouter = useInRouterContext();
  const [routeChat, setRouteChat] = useState<string | null>(() =>
    typeof window === 'undefined' ? null : chatFromAddress(window.location.pathname, window.location.search));
  const [viewingChat, setViewingChatState] = useState<string | null>(getViewingChat);
  useEffect(() => subscribeViewingChat(setViewingChatState), []);
  const activeChat = viewingChat ?? routeChat;

  const prefsRef = useRef(prefs);
  prefsRef.current = prefs;
  const suppressBackgroundRef = useRef(suppressBackground);
  suppressBackgroundRef.current = suppressBackground;
  const seenInbox = useRef<Set<string> | null>(null);
  const inboxRef = useRef<InboxItem[]>([]);
  // Bumped when an alert is opened and again when its "read" call ends. An
  // /inbox answer from a request that started before the latest bump may still
  // list that alert, so it is thrown away (polls can overlap).
  const inboxEpoch = useRef(0);
  const taskStatus = useRef<Map<string, string> | null>(null);

  // Switch to the new account's history when the sign-in changes.
  const loadedKey = useRef(storeKey);
  useEffect(() => {
    if (loadedKey.current === storeKey) return;
    loadedKey.current = storeKey;
    setNotifications(readJson(storeKey, []));
    setPrefs({ ...DEFAULT_PREFS, ...readJson(prefsKey, {}) });
    setToasts([]);
    seenInbox.current = null;
    taskStatus.current = null;
  }, [storeKey, prefsKey]);
  useEffect(() => {
    if (loadedKey.current === storeKey) writeJson(storeKey, notifications.slice(0, MAX_KEPT));
  }, [notifications, storeKey]);
  useEffect(() => {
    if (loadedKey.current === storeKey) writeJson(prefsKey, prefs);
  }, [prefs, prefsKey, storeKey]);

  const push = useCallback((n: Omit<AppNotification, 'id' | 'createdAt' | 'read'>) => {
    const item: AppNotification = {
      ...n,
      id: `${Date.now()}-${Math.random().toString(36).slice(2, 8)}`,
      createdAt: Date.now(),
      read: false,
    };
    const channel = prefsRef.current[n.event] ?? DEFAULT_PREFS[n.event];
    const inApp = channel.inApp || EVENT_LABELS[n.event].alwaysInApp;
    // The first time there's something to be told about on a browser that
    // was never asked, offer notifications (browsers only ask after a click).
    if (!suppressBackgroundRef.current && channel.desktop && PUSHED_EVENTS.includes(n.event) && !isDesktop() && pushAvailableRef.current === true && canOfferPush()) setPushOffer(true);
    if (inApp) setNotifications((list) => [item, ...list].slice(0, MAX_KEPT));
    const popToast = () => {
      if (inApp) setToasts((list) => [item, ...list].slice(0, 3));
    };

    // "Task finished" only pops a system notification when you're elsewhere.
    // In the desktop app the shell raises its own "engine stopped" and
    // "engine couldn't start" notifications. Pop-out windows leave OS alerts to
    // the main window so desktop toasts are never raised twice.
    const away = typeof document !== 'undefined' && (document.hidden || !document.hasFocus());
    const system =
      !suppressBackgroundRef.current
      && channel.desktop
      && ((n.event !== 'task_finished' && n.event !== 'chat_reply') || away)
      && !(n.event === 'engine' && isDesktop());
    if (!system) {
      popToast();
      return;
    }
    const urgent = n.urgent || n.event === 'approval' || n.event === 'question';
    // Without an action ID, Windows offers Review and opens the card.
    const approval = n.needsDevice ? undefined : n.approvalId;
    void systemNotify({ title: n.title, body: n.body, href: n.href, urgent, tag: n.tag, renotify: n.renotify, approval }).then((shown) => {
      // In the desktop app a Windows notification replaces the in-app toast
      // (it's still listed under the bell). On the web, or when Windows
      // notifications are off, the in-app toast shows as before.
      if (!(shown && isDesktop())) popToast();
    });
  }, []);

  const refreshInbox = useCallback(async () => {
    try {
      const epoch = inboxEpoch.current;
      const { data } = await api.get<{ items: InboxItem[] }>('/inbox');
      if (epoch !== inboxEpoch.current) return;
      const items = data.items ?? [];
      setInbox(items);
      setInboxLoaded(true);
      // First load only records what's there; later loads notify on new items.
      // An approval or question from the chat on screen waits: it notifies
      // if the person leaves that chat without answering.
      const deferred = new Set<string>();
      if (seenInbox.current) {
        for (const item of items) {
          if (seenInbox.current.has(item.id)) continue;
          // Your assistant held this back (quiet hours, daily limit): it waits in the Inbox.
          if ((item.kind === 'notification' || item.kind === 'offer') && item.quiet) continue;
          if (item.kind === 'approval') {
            // The chat is on screen: its card is right there.
            if (item.source === 'chat' && isLookingAtChat(item.session_id)) {
              deferred.add(item.id);
              continue;
            }
            push({
              event: 'approval',
              title: tr('ui.notificationsContext.approvalNeededApprovaltitle', { approvalTitle: approvalTitle(item) }),
              body: approvalPreview(item) || (item.task_title ? tr('ui.notificationsContext.taskPaused', { task: item.task_title }) : tr('ui.notificationsContext.paused')),
              href: item.needs_device
                ? `/inbox?item=${encodeURIComponent(item.id)}`
                : item.href || (item.task_id ? `/tasks/${encodeURIComponent(item.task_id)}` : '/inbox'),
              tag: `approval-${item.id}`,
              approvalId: item.id,
              needsDevice: item.needs_device,
            });
          } else if (item.kind === 'notification') {
            push({
              event: 'agent_alert',
              title: item.title,
              body: item.message || (item.task_title ? tr('ui.notificationsContext.fromTask', { task: item.task_title }) : tr('ui.notificationsContext.openInboxToSee')),
              href: item.link || '/inbox',
              tag: `note-${item.id}`,
            });
          } else if (item.kind === 'offer') {
            push({
              event: 'agent_alert',
              title: tr('ui.notificationsContext.agentNameOffersTitle', { agent_name: item.agent_name || tr('ui.notificationsContext.yourAssistant'), title: item.title }),
              body: item.details || tr('ui.notificationsContext.openInboxToAccept'),
              href: '/inbox',
              tag: `offer-${item.id}`,
            });
          } else if (item.kind === 'skill_draft') {
            push({
              event: 'agent_alert',
              title: tr('ui.notificationsContext.skillToReviewName', { name: item.name }),
              body: item.description || tr('ui.notificationsContext.openInboxToReview'),
              href: '/inbox',
              tag: `skill-${item.id}`,
            });
          } else {
            if (isLookingAtChat(item.session_id)) {
              deferred.add(item.id);
              continue;
            }
            push({
              event: 'question',
              title: item.agent_name
                ? tr('ui.notificationsContext.nameAskedAQuestion', { name: item.agent_name })
                : tr('ui.notificationsContext.anAgentAskedAQuestion'),
              body: String(item.question.prompt ?? item.question.header ?? tr('ui.notificationsContext.openInboxToAnswer')),
              href: item.href || (item.session_id ? `/home?chat=${encodeURIComponent(item.session_id)}` : '/inbox'),
              // The server's push for this question uses the same tag.
              tag: item.id.startsWith('question-') ? item.id : `question-${item.id}`,
              urgent: true,
            });
          }
        }
      }
      seenInbox.current = new Set(items.map((i) => i.id).filter((id) => !deferred.has(id)));
      // A toast for an approval answered elsewhere has nothing left to do.
      const waiting = new Set(items.map((i) => i.id));
      setToasts((list) => {
        const kept = list.filter((t) => !t.approvalId || waiting.has(t.approvalId));
        return kept.length === list.length ? list : kept;
      });
      inboxRef.current = items;
    } catch {
      /* signed out or engine restarting: try again on the next tick */
    }
  }, [push]);

  const refreshTasks = useCallback(async () => {
    try {
      const { data } = await api.get<TaskSummary[]>('/tasks');
      const next = new Map((data ?? []).map((t) => [t.id, t.status ?? 'pending']));
      const previous = taskStatus.current;
      if (previous) {
        for (const task of data ?? []) {
          const before = previous.get(task.id);
          const now = task.status ?? 'pending';
          if (!before || before === now) continue;
          // The agent that made this task gets its result and alerts you itself if needed.
          if (task.report_to_effective === 'creator') continue;
          if (now === 'completed') {
            push({ event: 'task_finished', title: tr('ui.notificationsContext.taskFinishedTitle', { title: task.title }), body: 'The report is ready to review.', href: `/tasks/${task.id}`, tag: `task-${task.id}-${now}`, renotify: true });
          } else if (now === 'failed') {
            push({ event: 'task_failed', title: tr('ui.notificationsContext.taskFailedTitle', { title: task.title }), body: 'Open the task to see why and run it again.', href: `/tasks/${task.id}`, tag: `task-${task.id}-${now}`, renotify: true });
          }
        }
      }
      taskStatus.current = next;
    } catch {
      /* ignore */
    }
  }, [push]);

  useEffect(() => {
    if (suppressBackground) return;
    void refreshInbox();
    void refreshTasks();
  }, [refreshInbox, refreshTasks, suppressBackground]);
  usePolling(refreshInbox, 5000, !suppressBackground);
  usePolling(refreshTasks, 10000, !suppressBackground);

  // Engine state from the desktop shell.
  useEffect(() => {
    if (!isDesktop()) return;
    let stop: (() => void) | undefined;
    let last: string | undefined;
    void desktop.engineStatus().then((s) => s && setEngine(s));
    void onDesktopEvent<EngineStatus>('engine-status', (s) => {
      setEngine(s);
      if ((s.status === 'stopped' || s.status === 'failed') && last !== s.status) {
        push({ event: 'engine', title: tr('ui.notificationsContext.theLocalEngineStopped'), body: s.error ?? 'Restart it from Settings or the tray.', href: '/settings/engine' });
      }
      last = s.status;
    }).then((fn) => (stop = fn));
    return () => stop?.();
  }, [push]);

  // Approve / Deny pressed on a Windows notification.
  useEffect(() => {
    if (!isDesktop() || suppressBackground) return;
    let stop: (() => void) | undefined;
    void onDesktopEvent<{ approval: string; approved: boolean }>('notification-action', ({ approval, approved }) => {
      const item = inboxRef.current.find((i): i is InboxApproval => i.kind === 'approval' && i.id === approval);
      if (!item) return;
      if (approved && item.needs_device) {
        // A toast already shown by an older version may still have an Approve button.
        void desktop.showMain(`/inbox?item=${encodeURIComponent(item.id)}`);
        return;
      }
      answerApproval(item, approved)
        .catch(() => {
          push({ event: 'approval', title: tr('ui.notificationsContext.thatApprovalHasAlreadyEnded'), body: 'It was answered elsewhere or timed out.', href: '/inbox' });
        })
        .finally(() => void refreshInbox());
    }).then((fn) => (stop = fn));
    return () => stop?.();
  }, [push, refreshInbox, suppressBackground]);

  const openInboxItem = useCallback((item: InboxItem) => {
    if (item.kind !== 'notification') return;
    const drop = (list: InboxItem[]) => list.filter((i) => !(i.kind === 'notification' && i.id === item.id));
    inboxEpoch.current += 1;
    inboxRef.current = drop(inboxRef.current);
    setInbox(drop);
    void api.post(`/notifications/${encodeURIComponent(item.id)}/read`)
      .catch(() => { /* already read or gone: the next refresh shows the truth */ })
      .finally(() => {
        inboxEpoch.current += 1;
        void refreshInbox();
      });
  }, [refreshInbox]);

  const markAllRead = useCallback(() => setNotifications((list) => list.map((n) => ({ ...n, read: true }))), []);
  const markRead = useCallback((id: string) => setNotifications((list) => list.map((n) => (n.id === id ? { ...n, read: true } : n))), []);
  const markChatRead = useCallback((chatId: string) => {
    if (!chatId) return;
    setNotifications((list) => {
      let changed = false;
      const next = list.map((n) => {
        if (n.read || chatIdFromHref(n.href) !== chatId) return n;
        changed = true;
        return { ...n, read: true };
      });
      return changed ? next : list;
    });
  }, []);
  const dismiss = useCallback((id: string) => setNotifications((list) => list.filter((n) => n.id !== id)), []);
  const dismissToast = useCallback((id: string) => setToasts((list) => list.filter((n) => n.id !== id)), []);
  const setPref = useCallback((event: NotificationEvent, channel: keyof ChannelPrefs, value: boolean) => {
    setPrefs((p) => ({ ...p, [event]: { ...p[event], [channel]: value } }));
  }, []);

  // Push on the web: keep this browser subscribed once notifications are
  // allowed, and tell the server which events it switched off. What was
  // synced is kept per account: a new sign-in starts over.
  const muted = mutedEvents(prefs).join(',');
  const web = Boolean(userId) && !isDesktop();
  const mutedSynced = useRef<{ user: string; muted: string } | null>(null);
  /** Send the newest list again if prefs changed while a request was out. */
  const resyncMuted = useCallback((sent: string[], forUser: string) => {
    const now = mutedEvents(prefsRef.current);
    if (now.join(',') === sent.join(',')) return;
    void syncMutedEvents(now).then((ok) => {
      if (ok && mutedSynced.current?.user === forUser) mutedSynced.current = { user: forUser, muted: now.join(',') };
    });
  }, []);
  useEffect(() => {
    if (!userId || isDesktop() || suppressBackground) return;
    const list = muted ? muted.split(',') : [];
    const synced = mutedSynced.current;
    if (!synced || synced.user !== userId) {
      mutedSynced.current = { user: userId, muted };
      void keepPushOn(list, userId).then(() => resyncMuted(list, userId));
    } else if (synced.muted !== muted) {
      void syncMutedEvents(list).then((ok) => {
        // Only a list the server took counts as synced; a failed one is sent again on the next change.
        if (ok && mutedSynced.current?.user === userId) mutedSynced.current = { user: userId, muted: mutedEvents(prefsRef.current).join(',') };
      });
    }
  }, [muted, userId, resyncMuted, suppressBackground]);

  // Whether the server sends push at all (it doesn't in every setup).
  useEffect(() => {
    setPushAvailable(null);
    if (!userId || isDesktop() || suppressBackground) {
      if (isDesktop()) setPushAvailable(false);
      return;
    }
    let live = true;
    getPushState()
      .then((state) => { if (live) setPushAvailable(Boolean(state.available && state.public_key)); })
      .catch(() => { if (live) setPushAvailable(false); });
    return () => { live = false; };
  }, [userId, suppressBackground]);

  const notifyPushChanged = useCallback(() => {
    setPushOffer(false);
    setBrowserPermission(readPermission());
    setPushVersion((v) => v + 1);
  }, []);

  // The permission can change in the browser's own settings: check again
  // when the person comes back, and listen where the browser says.
  useEffect(() => {
    const check = () => setBrowserPermission(readPermission());
    window.addEventListener('focus', check);
    document.addEventListener('visibilitychange', check);
    let status: PermissionStatus | null = null;
    let live = true;
    navigator.permissions?.query?.({ name: 'notifications' as PermissionName })
      .then((s) => {
        if (!live) return;
        status = s;
        s.addEventListener?.('change', check);
      })
      .catch(() => {});
    return () => {
      live = false;
      window.removeEventListener('focus', check);
      document.removeEventListener('visibilitychange', check);
      status?.removeEventListener?.('change', check);
    };
  }, []);

  // Other tabs: the offer answered, push turned off or on, prefs changed.
  useEffect(() => {
    const onStorage = (event: StorageEvent) => {
      if (event.key === null) return;
      if (event.key === prefsKey) {
        const next = { ...DEFAULT_PREFS, ...(event.newValue ? safeParse(event.newValue) : {}) } as NotificationPrefs;
        setPrefs((current) => (JSON.stringify(current) === JSON.stringify(next) ? current : next));
      } else if (event.key === ASKED_KEY || event.key === OFF_KEY) {
        if (event.newValue) setPushOffer(false);
        setBrowserPermission(readPermission());
        setPushVersion((v) => v + 1);
      }
    };
    window.addEventListener('storage', onStorage);
    return () => window.removeEventListener('storage', onStorage);
  }, [prefsKey]);

  // Viewing a chat marks its notifications read so switching away later
  // doesn't return it to the sidebar's Unread filter. Pending inbox items
  // (approvals, questions) remain tracked separately in `inbox`.
  useEffect(() => {
    if (!activeChat) return;
    const markIfViewing = () => {
      if (typeof document === 'undefined' || (!document.hidden && document.hasFocus())) {
        markChatRead(activeChat);
      }
    };
    markIfViewing();
    window.addEventListener('focus', markIfViewing);
    document.addEventListener('visibilitychange', markIfViewing);
    return () => {
      window.removeEventListener('focus', markIfViewing);
      document.removeEventListener('visibilitychange', markIfViewing);
    };
  }, [activeChat, markChatRead, storeKey]);

  // Presence: tell the server when this browser is in front of the person
  // and which chat is open, so it doesn't push what is already on screen.
  useEffect(() => {
    if (!web) return;
    const focused = () => !document.hidden && document.hasFocus();
    const onFocus = () => void reportPresence(true, activeChat);
    const onBlur = () => void reportPresence(false, activeChat, true);
    const onVisibility = () => void reportPresence(focused(), activeChat, document.hidden);
    window.addEventListener('focus', onFocus);
    window.addEventListener('blur', onBlur);
    document.addEventListener('visibilitychange', onVisibility);
    const timer = window.setInterval(() => {
      if (focused()) void reportPresence(true, activeChat);
    }, 10_000);
    void reportPresence(focused(), activeChat);
    return () => {
      window.removeEventListener('focus', onFocus);
      window.removeEventListener('blur', onBlur);
      document.removeEventListener('visibilitychange', onVisibility);
      window.clearInterval(timer);
    };
  }, [web, activeChat, pushVersion]);

  const acceptPushOffer = useCallback(async () => {
    answerPushOffer();
    setPushOffer(false);
    try {
      // Asked first, straight from the click: Safari only asks from one.
      if ((await Notification.requestPermission()) !== 'granted') return false;
      const state = await getPushState();
      // Without push on the server, notifications still show while a tab is open.
      if (state.available && state.public_key) {
        const sent = mutedEvents(prefsRef.current);
        await enablePush(state.public_key, sent);
        if (userId) resyncMuted(sent, userId);
      }
      return true;
    } catch {
      return typeof Notification !== 'undefined' && Notification.permission === 'granted';
    } finally {
      setBrowserPermission(readPermission());
      setPushVersion((v) => v + 1);
    }
  }, [userId, resyncMuted]);
  const declinePushOffer = useCallback(() => {
    answerPushOffer();
    setPushOffer(false);
  }, []);

  const offerShown = pushOffer && pushAvailable === true && !isDesktop();
  const value = useMemo<NotificationsContextValue>(
    () => ({
      notifications,
      unread: notifications.filter((n) => !n.read).length,
      inbox,
      inboxLoaded,
      refreshInbox,
      openInboxItem,
      markAllRead,
      markRead,
      markChatRead,
      dismiss,
      prefs,
      setPref,
      push,
      toasts,
      pushOffer: offerShown,
      acceptPushOffer,
      declinePushOffer,
      browserPermission,
      pushAvailable,
      pushVersion,
      notifyPushChanged,
      dismissToast,
      engine,
    }),
    [notifications, inbox, inboxLoaded, refreshInbox, openInboxItem, markAllRead, markRead, markChatRead, dismiss, prefs, setPref, push, toasts, offerShown, acceptPushOffer, declinePushOffer, browserPermission, pushAvailable, pushVersion, notifyPushChanged, dismissToast, engine],
  );

  return (
    <NotificationsContext.Provider value={value}>
      {inRouter && <ChatAddress onChange={setRouteChat} />}
      {children}
    </NotificationsContext.Provider>
  );
}

export function useNotifications(): NotificationsContextValue {
  const ctx = useContext(NotificationsContext);
  if (!ctx) throw new Error('useNotifications must be used inside NotificationsProvider');
  return ctx;
}

/** Same as useNotifications, but null outside the provider (for components
 *  that also render in tests or pages without the app shell). */
export function useOptionalNotifications(): NotificationsContextValue | null {
  return useContext(NotificationsContext);
}
