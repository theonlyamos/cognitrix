import { act, render, renderHook, screen } from '@testing-library/react';
import { MemoryRouter, useNavigate } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { SIDEBAR_STATE_CHANGED_EVENT } from '@/components/Sidebar';
import {
  ACTIVE_VIEW_MIRROR_TTL_MS,
  ACTIVE_VIEW_STORAGE_KEY,
  ActiveViewProvider,
  clearMirroredActiveView,
  readMirroredActiveView,
  routeToStageTarget,
  stageTargetToActiveViewStage,
  stageTargetToQueryParams,
  useActiveView,
  useOptionalActiveView,
  usePublishViewContext,
  type ActiveViewPublishOverride,
  type ActiveViewState,
} from '@/context/ActiveViewContext';
import { UserProvider, useUser } from '@/context/AppContext';
import { StageProvider, useStage } from '@/context/StageContext';
import { ThemeProvider } from '@/context/ThemeContext';
import { setChatNav } from '@/lib/chatNav';
import {
  CHAT_ACTIVE_VIEW_KEY,
  CHAT_AUTOSEND_KEY,
  CHAT_DRAFT_KEY,
  saveChatAutoSend,
  saveChatDraft,
  saveChatPendingActiveView,
  takeChatAutoSend,
  takeChatDraft,
  takeChatPendingActiveView,
} from '@/lib/chatDraft';
import { setLanguage } from '@/lib/i18n';
import { setSpeechPrefs } from '@/lib/speech';
import { setShellMode } from '@/lib/uiMode';

function ViewProbe({ onChange }: { onChange: (state: ActiveViewState) => void }) {
  const state = useActiveView();
  onChange(state);
  return (
    <div>
      <span data-testid="summary">{state.summary}</span>
      <span data-testid="route">{state.snapshot.route}</span>
    </div>
  );
}

function Publisher({ override }: { override: ActiveViewPublishOverride | null }) {
  usePublishViewContext(override);
  return null;
}

describe('ActiveViewContext', () => {
  beforeEach(() => {
    localStorage.clear();
    sessionStorage.clear();
    setShellMode('stage');
    setLanguage('en');
    setSpeechPrefs({ provider: '', voice: '', autoRead: false });
    setChatNav({ activeChatId: null, runningIds: [] });
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.restoreAllMocks();
  });

  it('returns null from useOptionalActiveView and throws from useActiveView outside provider', () => {
    const { result } = renderHook(() => useOptionalActiveView());
    expect(result.current).toBeNull();

    const spy = vi.spyOn(console, 'error').mockImplementation(() => {});
    expect(() => renderHook(() => useActiveView())).toThrow(/ActiveViewProvider/);
    spy.mockRestore();
  });

  it('derives structured snapshot, local summary, and routeStageTarget across routes', () => {
    let latest: ActiveViewState | null = null;
    const cases: Array<{
      entry: string;
      summary: string;
      route: string;
      stageKind: string | null;
      projectId?: string;
    }> = [
      { entry: '/settings/assistant', summary: 'Settings · Assistant', route: '/settings/assistant', stageKind: 'settings' },
      { entry: '/swarms', summary: 'Swarms', route: '/swarms', stageKind: 'swarm' },
      { entry: '/inbox', summary: 'Inbox', route: '/inbox', stageKind: 'inbox' },
      { entry: '/tasks/task-42', summary: 'Task', route: '/tasks/task-42', stageKind: 'task' },
      { entry: '/projects/proj-9', summary: 'Project', route: '/projects/proj-9', stageKind: 'project', projectId: 'proj-9' },
      { entry: '/home', summary: 'Assistant', route: '/home', stageKind: null },
    ];

    for (const c of cases) {
      latest = null;
      const { unmount } = render(
        <MemoryRouter initialEntries={[c.entry]}>
          <ThemeProvider>
            <ActiveViewProvider>
              <ViewProbe onChange={(s) => { latest = s; }} />
            </ActiveViewProvider>
          </ThemeProvider>
        </MemoryRouter>,
      );

      expect(latest).not.toBeNull();
      expect(latest!.summary).toBe(c.summary);
      expect(latest!.snapshot.route).toBe(c.route);
      expect(latest!.snapshot.shell_mode).toBe('stage');
      expect(latest!.snapshot.language).toBe('en');
      expect(latest!.snapshot.voice_read_aloud).toBe(false);
      expect(latest!.routeStageTarget?.kind ?? null).toBe(c.stageKind);
      if (c.projectId) {
        expect(latest!.snapshot.project_id).toBe(c.projectId);
      }
      // Never put summary inside snapshot or localStorage
      expect('summary' in latest!.snapshot).toBe(false);
      const storedRaw = localStorage.getItem(ACTIVE_VIEW_STORAGE_KEY);
      expect(storedRaw).toBeTruthy();
      expect(JSON.parse(storedRaw!)).not.toHaveProperty('summary');
      unmount();
    }
  });

  it('tracks open Dynamic Stage target on /home via stageTargetToActiveViewStage', () => {
    let latest: ActiveViewState | null = null;
    let openStageFn: ReturnType<typeof useStage>['openStage'] | null = null;

    function StageController() {
      const stage = useStage();
      openStageFn = stage.openStage;
      return null;
    }

    render(
      <MemoryRouter initialEntries={['/home?chat=sess-1']}>
        <StageProvider>
          <ActiveViewProvider>
            <StageController />
            <ViewProbe onChange={(s) => { latest = s; }} />
          </ActiveViewProvider>
        </StageProvider>
      </MemoryRouter>,
    );

    expect(latest!.summary).toBe('Assistant');
    expect(latest!.snapshot.stage).toBeUndefined();
    expect(latest!.snapshot.session_id).toBe('sess-1');
    expect(latest!.routeStageTarget).toBeNull();

    act(() => {
      openStageFn?.({ kind: 'settings', section: 'assistant' });
    });

    expect(latest!.summary).toBe('Settings · Assistant');
    expect(latest!.snapshot.stage).toEqual({ kind: 'settings', section: 'assistant' });
    expect(latest!.routeStageTarget).toBeNull();

    act(() => {
      openStageFn?.({ kind: 'project', id: 'proj-5', tab: 'tasks' });
    });

    expect(latest!.summary).toBe('Project');
    expect(latest!.snapshot.stage).toEqual({ kind: 'project', id: 'proj-5', tab: 'tasks' });
    expect(latest!.snapshot.project_id).toBe('proj-5');
  });

  it('supports usePublishViewContext overrides without leaking summary to snapshot or localStorage and cleans up on unmount', () => {
    let latest: ActiveViewState | null = null;
    const { rerender } = render(
      <MemoryRouter initialEntries={['/projects/proj-1']}>
        <ActiveViewProvider>
          <Publisher
            override={{
              summary: 'Project · Apollo Secret DOM Title',
              project_id: 'proj-override',
              session_id: 'sess-override',
              sidebar_open: true,
            }}
          />
          <ViewProbe onChange={(s) => { latest = s; }} />
        </ActiveViewProvider>
      </MemoryRouter>,
    );

    expect(screen.getByTestId('summary')).toHaveTextContent('Project · Apollo Secret DOM Title');
    expect(latest!.snapshot.project_id).toBe('proj-override');
    expect(latest!.snapshot.session_id).toBe('sess-override');
    expect(latest!.snapshot.sidebar_open).toBe(true);
    expect('summary' in latest!.snapshot).toBe(false);

    const raw = localStorage.getItem(ACTIVE_VIEW_STORAGE_KEY)!;
    expect(raw).not.toContain('Apollo Secret DOM Title');
    expect(JSON.parse(raw)).toMatchObject({
      route: '/projects/proj-1',
      project_id: 'proj-override',
      session_id: 'sess-override',
    });

    // Unmount Publisher -> reverts to derived summary and project_id
    rerender(
      <MemoryRouter initialEntries={['/projects/proj-1']}>
        <ActiveViewProvider>
          <ViewProbe onChange={(s) => { latest = s; }} />
        </ActiveViewProvider>
      </MemoryRouter>,
    );

    expect(screen.getByTestId('summary')).toHaveTextContent('Project');
    expect(latest!.snapshot.project_id).toBe('proj-1');
    expect(latest!.snapshot.session_id).toBeUndefined();
  });

  it('mirrors snapshot immediately on mount, throttles subsequent writes to 500ms, and cancels timer on unmount', () => {
    vi.useFakeTimers();
    let navTo: ((path: string) => void) | null = null;

    function NavDriver() {
      const navigate = useNavigate();
      navTo = navigate;
      return null;
    }

    const { unmount } = render(
      <MemoryRouter initialEntries={['/inbox']}>
        <ActiveViewProvider>
          <NavDriver />
        </ActiveViewProvider>
      </MemoryRouter>,
    );

    // Immediate mirror on initial mount
    expect(readMirroredActiveView()).toMatchObject({ route: '/inbox' });

    // Rapid route changes within 500ms are throttled
    act(() => {
      vi.advanceTimersByTime(100);
      navTo?.('/swarms');
    });
    expect(readMirroredActiveView()).toMatchObject({ route: '/inbox' });

    act(() => {
      vi.advanceTimersByTime(100);
      navTo?.('/settings/voice');
    });
    expect(readMirroredActiveView()).toMatchObject({ route: '/inbox' });

    // Advance remaining 300ms (total 500ms since initial write) -> latest snapshot flushes
    act(() => {
      vi.advanceTimersByTime(300);
    });
    expect(readMirroredActiveView()).toMatchObject({ route: '/settings/voice' });

    // Trigger another throttled change, then unmount before 500ms -> no write after unmount
    act(() => {
      vi.advanceTimersByTime(100);
      navTo?.('/tasks');
    });
    expect(readMirroredActiveView()).toMatchObject({ route: '/settings/voice' });

    unmount();
    act(() => {
      vi.advanceTimersByTime(1000);
    });
    expect(readMirroredActiveView()).toMatchObject({ route: '/settings/voice' });
  });

  it('readMirroredActiveView safely validates JSON, route prefix, and strips disallowed fields', () => {
    expect(readMirroredActiveView()).toBeNull();

    localStorage.setItem(ACTIVE_VIEW_STORAGE_KEY, '{not valid json');
    expect(readMirroredActiveView()).toBeNull();

    localStorage.setItem(ACTIVE_VIEW_STORAGE_KEY, JSON.stringify({ route: 'https://evil.example/x' }));
    expect(readMirroredActiveView()).toBeNull();

    localStorage.setItem(ACTIVE_VIEW_STORAGE_KEY, JSON.stringify({ route: '//evil.example/x' }));
    expect(readMirroredActiveView()).toBeNull();

    localStorage.setItem(ACTIVE_VIEW_STORAGE_KEY, JSON.stringify({ route: 'settings' }));
    expect(readMirroredActiveView()).toBeNull();

    localStorage.setItem(
      ACTIVE_VIEW_STORAGE_KEY,
      JSON.stringify({
        route: '/settings/appearance',
        shell_mode: 'stage',
        color_mode: 'dark',
        language: 'fr',
        viewport: 'tablet',
        voice_read_aloud: true,
        sidebar_open: false,
        summary: 'MUST BE STRIPPED',
        domText: 'SECRET',
      }),
    );
    const parsed = readMirroredActiveView();
    expect(parsed).toEqual({
      route: '/settings/appearance',
      shell_mode: 'stage',
      color_mode: 'dark',
      language: 'fr',
      viewport: 'tablet',
      voice_read_aloud: true,
      sidebar_open: false,
    });
    expect(parsed).not.toHaveProperty('summary');
    expect(parsed).not.toHaveProperty('domText');
  });

  it('exports routeToStageTarget, stageTargetToActiveViewStage, and stageTargetToQueryParams helpers', () => {
    const target = routeToStageTarget('/settings/assistant');
    expect(target).toEqual({ kind: 'settings', section: 'assistant' });
    expect(stageTargetToActiveViewStage(target!)).toEqual({ kind: 'settings', section: 'assistant' });
    expect(stageTargetToQueryParams(target!)).toBe('stage=settings&stage_sub=assistant');
    expect(stageTargetToQueryParams({ kind: 'invalid' })).toBeNull();
  });

  it('skips localStorage mirroring when mirror={false} while keeping local ActiveView state working', () => {
    localStorage.setItem(
      ACTIVE_VIEW_STORAGE_KEY,
      JSON.stringify({ route: '/projects/keep-me', _mirrored_at: Date.now() }),
    );
    let latest: ActiveViewState | null = null;

    render(
      <MemoryRouter initialEntries={['/home?chat=popout-chat']}>
        <ActiveViewProvider mirror={false}>
          <ViewProbe onChange={(s) => { latest = s; }} />
        </ActiveViewProvider>
      </MemoryRouter>,
    );

    expect(latest!.snapshot.route).toBe('/home');
    expect(latest!.snapshot.session_id).toBe('popout-chat');
    expect(readMirroredActiveView()).toEqual({ route: '/projects/keep-me' });
  });

  it('stamps mirrored snapshots with _mirrored_at, expires stale snapshots past TTL, and strips _mirrored_at on read', () => {
    vi.useFakeTimers();
    const baseTime = new Date('2026-12-26T10:00:00Z').getTime();
    vi.setSystemTime(baseTime);

    render(
      <MemoryRouter initialEntries={['/inbox']}>
        <ActiveViewProvider>
          <ViewProbe onChange={() => {}} />
        </ActiveViewProvider>
      </MemoryRouter>,
    );

    const stored = JSON.parse(localStorage.getItem(ACTIVE_VIEW_STORAGE_KEY)!);
    expect(stored._mirrored_at).toBe(baseTime);

    const fresh = readMirroredActiveView();
    expect(fresh).toMatchObject({ route: '/inbox' });
    expect(fresh).not.toHaveProperty('_mirrored_at');

    // Just within TTL -> still valid
    vi.setSystemTime(baseTime + ACTIVE_VIEW_MIRROR_TTL_MS);
    expect(readMirroredActiveView()).toMatchObject({ route: '/inbox' });

    // Past TTL -> expired (returns null)
    vi.setSystemTime(baseTime + ACTIVE_VIEW_MIRROR_TTL_MS + 1);
    expect(readMirroredActiveView()).toBeNull();

    // Invalid timestamp -> rejected
    localStorage.setItem(
      ACTIVE_VIEW_STORAGE_KEY,
      JSON.stringify({ route: '/inbox', _mirrored_at: 'not-a-number' }),
    );
    expect(readMirroredActiveView()).toBeNull();
  });

  it('clears mirrored activeView via clearMirroredActiveView and on AppContext logout', () => {
    localStorage.setItem(
      ACTIVE_VIEW_STORAGE_KEY,
      JSON.stringify({ route: '/projects/secret-proj', _mirrored_at: Date.now() }),
    );
    clearMirroredActiveView();
    expect(localStorage.getItem(ACTIVE_VIEW_STORAGE_KEY)).toBeNull();

    // Verify UserProvider.logout clears mirrored activeView
    localStorage.setItem(
      ACTIVE_VIEW_STORAGE_KEY,
      JSON.stringify({ route: '/projects/user-a-proj', _mirrored_at: Date.now() }),
    );
    let logoutFn: (() => void) | null = null;
    function LogoutHarness() {
      const { logout } = useUser();
      logoutFn = logout;
      return null;
    }

    render(
      <UserProvider>
        <LogoutHarness />
      </UserProvider>,
    );

    act(() => {
      logoutFn?.();
    });
    expect(localStorage.getItem(ACTIVE_VIEW_STORAGE_KEY)).toBeNull();
    expect(readMirroredActiveView()).toBeNull();
  });

  it('updates sidebar_open in the same tab when SIDEBAR_STATE_CHANGED_EVENT fires', () => {
    setShellMode('classic');
    let latest: ActiveViewState | null = null;

    render(
      <MemoryRouter initialEntries={['/dashboard']}>
        <ActiveViewProvider>
          <ViewProbe onChange={(s) => { latest = s; }} />
        </ActiveViewProvider>
      </MemoryRouter>,
    );

    expect(latest!.snapshot.sidebar_open).toBe(true);

    act(() => {
      localStorage.setItem('sidebar.collapsed', '1');
      window.dispatchEvent(new Event(SIDEBAR_STATE_CHANGED_EVENT));
    });
    expect(latest!.snapshot.sidebar_open).toBe(false);

    act(() => {
      localStorage.setItem('sidebar.collapsed', '0');
      window.dispatchEvent(new Event(SIDEBAR_STATE_CHANGED_EVENT));
    });
    expect(latest!.snapshot.sidebar_open).toBe(true);
  });

  it('includes query-selected entities from full-page routes in snapshot.stage and localStorage mirror', () => {
    const cases: Array<{
      entry: string;
      route: string;
      expectedStage: Record<string, unknown>;
    }> = [
      {
        entry: '/swarms?open=sw-42',
        route: '/swarms',
        expectedStage: { kind: 'swarm', id: 'sw-42' },
      },
      {
        entry: '/meetings?open=mtg-7',
        route: '/meetings',
        expectedStage: { kind: 'meeting', id: 'mtg-7' },
      },
      {
        entry: '/inbox?tab=recent&item=it-9',
        route: '/inbox',
        expectedStage: { kind: 'inbox', id: 'it-9', tab: 'recent' },
      },
      {
        entry: '/board?board=ops&post=post-3',
        route: '/board',
        expectedStage: { kind: 'board', id: 'post-3' },
      },
    ];

    for (const c of cases) {
      localStorage.clear();
      let latest: ActiveViewState | null = null;
      const { unmount } = render(
        <MemoryRouter initialEntries={[c.entry]}>
          <ActiveViewProvider>
            <ViewProbe onChange={(s) => { latest = s; }} />
          </ActiveViewProvider>
        </MemoryRouter>,
      );

      expect(latest!.snapshot.route).toBe(c.route);
      expect(latest!.snapshot.stage).toEqual(c.expectedStage);
      expect(readMirroredActiveView()).toMatchObject({
        route: c.route,
        stage: c.expectedStage,
      });
      unmount();
    }
  });

  it('clears derived Stage target, project_id, and summary when shell mode switches from stage to classic', () => {
    let latest: ActiveViewState | null = null;
    let openStageFn: ReturnType<typeof useStage>['openStage'] | null = null;

    function StageController() {
      const stage = useStage();
      openStageFn = stage.openStage;
      return null;
    }

    render(
      <MemoryRouter initialEntries={['/home?chat=sess-1']}>
        <StageProvider>
          <ActiveViewProvider>
            <StageController />
            <ViewProbe onChange={(s) => { latest = s; }} />
          </ActiveViewProvider>
        </StageProvider>
      </MemoryRouter>,
    );

    act(() => {
      openStageFn?.({ kind: 'project', id: 'proj-5', tab: 'tasks' });
    });

    expect(latest!.snapshot.stage).toEqual({ kind: 'project', id: 'proj-5', tab: 'tasks' });
    expect(latest!.snapshot.project_id).toBe('proj-5');
    expect(latest!.summary).toBe('Project');

    // Switching to Classic mode hides Stage even though StageProvider retains its state.
    act(() => {
      setShellMode('classic');
    });

    expect(latest!.snapshot.shell_mode).toBe('classic');
    expect(latest!.snapshot.stage).toBeUndefined();
    expect(latest!.snapshot.project_id).toBeUndefined();
    expect(latest!.summary).toBe('Assistant');

    // Switching back to Stage mode restores the retained Stage target.
    act(() => {
      setShellMode('stage');
    });

    expect(latest!.snapshot.shell_mode).toBe('stage');
    expect(latest!.snapshot.stage).toEqual({ kind: 'project', id: 'proj-5', tab: 'tasks' });
    expect(latest!.snapshot.project_id).toBe('proj-5');
    expect(latest!.summary).toBe('Project');
  });
});

describe('chatDraft helpers', () => {
  beforeEach(() => {
    sessionStorage.clear();
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it('saves and takes draft, auto-send, and pending active_view with StrictMode-safe 0ms clear', () => {
    vi.useFakeTimers();

    expect(takeChatDraft()).toBe('');
    saveChatDraft('Summarize open PRs');
    expect(sessionStorage.getItem(CHAT_DRAFT_KEY)).toBe('Summarize open PRs');
    expect(takeChatDraft()).toBe('Summarize open PRs');
    expect(takeChatDraft()).toBe('');

    saveChatAutoSend(true);
    expect(sessionStorage.getItem(CHAT_AUTOSEND_KEY)).toBe('1');
    expect(takeChatAutoSend()).toBe(true);
    // StrictMode second render within same tick still reads true
    expect(takeChatAutoSend()).toBe(true);
    vi.advanceTimersByTime(0);
    expect(takeChatAutoSend()).toBe(false);

    // Unset active_view returns hasOverride: false
    expect(takeChatPendingActiveView()).toEqual({ hasOverride: false, value: null });

    // Detached (explicit null) returns hasOverride: true, value: null
    saveChatPendingActiveView(null);
    expect(sessionStorage.getItem(CHAT_ACTIVE_VIEW_KEY)).toBe('null');
    expect(takeChatPendingActiveView()).toEqual({ hasOverride: true, value: null });
    expect(takeChatPendingActiveView()).toEqual({ hasOverride: true, value: null });
    vi.advanceTimersByTime(0);
    expect(takeChatPendingActiveView()).toEqual({ hasOverride: false, value: null });

    // Attached snapshot returns hasOverride: true, value: snapshot
    saveChatPendingActiveView({ route: '/settings/assistant', shell_mode: 'stage' });
    expect(takeChatPendingActiveView()).toEqual({
      hasOverride: true,
      value: { route: '/settings/assistant', shell_mode: 'stage' },
    });
    vi.advanceTimersByTime(0);
    expect(takeChatPendingActiveView()).toEqual({ hasOverride: false, value: null });
  });
});
