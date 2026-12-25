import { act, render, screen } from '@testing-library/react';
import { MemoryRouter, useLocation } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import {
  MAX_STAGE_HISTORY,
  MAX_STAGE_TABS,
  MIN_STAGE_WIDTH,
  STAGE_WIDTH_STORAGE_KEY,
  StageProvider,
  useOptionalStage,
  useStage,
  type StageContextValue,
} from '@/context/StageContext';

function setInnerWidth(width: number) {
  Object.defineProperty(window, 'innerWidth', {
    configurable: true,
    writable: true,
    value: width,
  });
}

function mountStage(initialEntries: string[] = ['/home'], disabled = false) {
  const ctxRef: { current: StageContextValue | null } = { current: null };
  const locRef: { current: { pathname: string; search: string; hash: string } | null } = {
    current: null,
  };

  function Probe() {
    ctxRef.current = useStage();
    const loc = useLocation();
    locRef.current = { pathname: loc.pathname, search: loc.search, hash: loc.hash };
    return (
      <div data-stage-sheet="true">
        <input data-testid="sheet-input" type="text" />
      </div>
    );
  }

  const view = render(
    <MemoryRouter
      initialEntries={initialEntries}
      future={{ v7_startTransition: true, v7_relativeSplatPath: true }}
    >
      <StageProvider disabled={disabled}>
        <Probe />
      </StageProvider>
    </MemoryRouter>,
  );

  return {
    get stage() {
      return ctxRef.current!;
    },
    get location() {
      return locRef.current!;
    },
    ...view,
  };
}

describe('StageContext', () => {
  beforeEach(() => {
    localStorage.clear();
    setInnerWidth(1280);
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it('useOptionalStage returns null outside provider and useStage throws', () => {
    function OutsideOptional() {
      const opt = useOptionalStage();
      return <span data-testid="opt">{opt === null ? 'none' : 'present'}</span>;
    }
    render(<OutsideOptional />);
    expect(screen.getByTestId('opt')).toHaveTextContent('none');

    function OutsideRequired() {
      useStage();
      return null;
    }
    const errSpy = vi.spyOn(console, 'error').mockImplementation(() => {});
    expect(() => render(<OutsideRequired />)).toThrow('useStage must be used within a StageProvider');
    errSpy.mockRestore();
  });

  it('deduplicates tabs, protects pinned tabs from overwrite/eviction, and refuses eviction when all 8 are pinned', () => {
    const h = mountStage();

    // Open a settings tab and pin it.
    act(() => {
      h.stage.openStage({ kind: 'settings', section: 'models', anchor: 'keys', label: 'Pinned Models' });
    });
    expect(h.stage.tabs).toHaveLength(1);
    const pinnedKey = h.stage.activeKey!;
    act(() => {
      h.stage.togglePin(pinnedKey);
    });
    expect(h.stage.tabs[0].pinned).toBe(true);

    // Incoming openStage with the same key must NOT overwrite a pinned tab.
    act(() => {
      h.stage.openStage({ kind: 'settings', section: 'models', anchor: 'other', label: 'Overwritten' });
    });
    expect(h.stage.tabs).toHaveLength(1);
    expect(h.stage.tabs[0].label).toBe('Pinned Models');
    expect(h.stage.tabs[0].target).toEqual({
      kind: 'settings',
      section: 'models',
      anchor: 'keys',
      label: 'Pinned Models',
    });

    // Fill up to MAX_STAGE_TABS (8 total: 1 pinned + 7 unpinned).
    act(() => {
      for (let i = 1; i <= 7; i += 1) {
        h.stage.openStage({ kind: 'artifact', id: `art-${i}`, label: `Art ${i}` });
      }
    });
    expect(h.stage.tabs).toHaveLength(MAX_STAGE_TABS);

    // Opening a 9th tab evicts the oldest unpinned non-active tab (`art-1`), keeping pinned tab intact.
    act(() => {
      h.stage.openStage({ kind: 'artifact', id: 'art-8', label: 'Art 8' });
    });
    expect(h.stage.tabs).toHaveLength(MAX_STAGE_TABS);
    expect(h.stage.tabs.some((t) => t.key === pinnedKey)).toBe(true);
    expect(h.stage.tabs.some((t) => t.key === 'artifact:art-1')).toBe(false);
    expect(h.stage.tabs.some((t) => t.key === 'artifact:art-8')).toBe(true);

    // Pin all 8 tabs, then attempt to open a 9th -> refused, all 8 pinned tabs remain intact.
    act(() => {
      for (const tab of h.stage.tabs) {
        if (!tab.pinned) h.stage.togglePin(tab.key);
      }
    });
    expect(h.stage.tabs.every((t) => t.pinned)).toBe(true);

    let refused: unknown = 'not-called';
    act(() => {
      refused = h.stage.openStage({ kind: 'artifact', id: 'art-9' });
    });
    expect(refused).toBeNull();
    expect(h.stage.tabs).toHaveLength(MAX_STAGE_TABS);
    expect(h.stage.tabs.some((t) => t.key === 'artifact:art-9')).toBe(false);
  });

  it('preserves pinned tabs across closeStage() and restores them via toggleStage()', () => {
    const h = mountStage();

    act(() => {
      h.stage.openStage({ kind: 'project', id: 'p1', tab: 'tasks' });
      h.stage.openStage({ kind: 'inbox', tab: 'recent' });
    });
    act(() => {
      h.stage.togglePin('project:p1');
    });
    act(() => {
      h.stage.closeStage();
    });

    expect(h.stage.isOpen).toBe(false);
    expect(h.stage.desktopMode).toBe('closed');
    expect(h.stage.tabs).toHaveLength(1);
    expect(h.stage.tabs[0].key).toBe('project:p1');
    expect(h.stage.tabs[0].pinned).toBe(true);

    // toggleStage() immediately restores the surviving pinned tab.
    act(() => {
      h.stage.toggleStage();
    });
    expect(h.stage.isOpen).toBe(true);
    expect(h.stage.activeKey).toBe('project:p1');
  });

  it('handles assistant source vs user source for desktopMode, syncedByAssistantAt, and mobileState', () => {
    const h = mountStage();

    // Expand stage manually as user.
    act(() => {
      h.stage.openStage({ kind: 'settings', section: 'account' }, { expanded: true, source: 'user' });
    });
    expect(h.stage.desktopMode).toBe('expanded');
    expect(h.stage.mobileState).toBe('full');
    expect(h.stage.syncedByAssistantAt).toBeNull();

    // Assistant open exits expanded -> open (unless expanded: true), sets syncedByAssistantAt, and mobile -> peek.
    act(() => {
      h.stage.openStage({ kind: 'settings', section: 'assistant' }, { source: 'assistant' });
    });
    expect(h.stage.desktopMode).toBe('open');
    expect(h.stage.mobileState).toBe('peek');
    expect(typeof h.stage.syncedByAssistantAt).toBe('number');

    // Assistant open with explicit expanded: true keeps expanded.
    act(() => {
      h.stage.openStage({ kind: 'swarm' }, { source: 'assistant', expanded: true });
    });
    expect(h.stage.desktopMode).toBe('expanded');
  });

  it('tracks back/forward history capped at MAX_STAGE_HISTORY', () => {
    const h = mountStage();

    act(() => {
      for (let i = 0; i < MAX_STAGE_HISTORY + 5; i += 1) {
        h.stage.openStage({ kind: 'task', id: `t-${i}` });
      }
    });
    expect(h.stage.canGoBack).toBe(true);
    expect(h.stage.canGoForward).toBe(false);

    // Go back one step and forward one step.
    act(() => {
      h.stage.goBack();
    });
    expect(h.stage.activeTarget).toEqual({ kind: 'task', id: `t-${MAX_STAGE_HISTORY + 3}` });
    expect(h.stage.canGoForward).toBe(true);

    act(() => {
      h.stage.goForward();
    });
    expect(h.stage.activeTarget).toEqual({ kind: 'task', id: `t-${MAX_STAGE_HISTORY + 4}` });
    expect(h.stage.canGoForward).toBe(false);

    // Exhaust backStack and verify it was capped at MAX_STAGE_HISTORY.
    let steps = 0;
    while (h.stage.canGoBack) {
      act(() => {
        h.stage.goBack();
      });
      steps += 1;
    }
    expect(steps).toBe(MAX_STAGE_HISTORY);
  });

  it('supports filtered closeStage, closeTab, toggleExpand, setStageWidth, popOutActiveTab, and registerChatSlots', () => {
    const h = mountStage();

    act(() => {
      h.stage.openStage({ kind: 'artifact', id: 'a1' });
      h.stage.openStage({ kind: 'settings', section: 'models' });
    });

    // Filtered close matching non-active kind removes only that tab.
    act(() => {
      h.stage.closeStage({ kind: 'artifact', id: 'a1' });
    });
    expect(h.stage.tabs.map((t) => t.key)).toEqual(['settings:models']);
    expect(h.stage.isOpen).toBe(true);

    // toggleExpand flips open <-> expanded.
    act(() => {
      h.stage.toggleExpand();
    });
    expect(h.stage.desktopMode).toBe('expanded');
    act(() => {
      h.stage.toggleExpand();
    });
    expect(h.stage.desktopMode).toBe('open');

    // setStageWidth clamps and persists.
    act(() => {
      h.stage.setStageWidth(200);
    });
    expect(h.stage.stageWidth).toBe(MIN_STAGE_WIDTH);
    expect(localStorage.getItem(STAGE_WIDTH_STORAGE_KEY)).toBe(String(MIN_STAGE_WIDTH));

    act(() => {
      h.stage.setStageWidth(600);
    });
    expect(h.stage.stageWidth).toBe(600);

    // Re-clamps width when the desktop viewport shrinks while staying above the desktop breakpoint.
    act(() => {
      setInnerWidth(1600);
      window.dispatchEvent(new Event('resize'));
    });
    act(() => {
      h.stage.setStageWidth(1000);
    });
    expect(h.stage.stageWidth).toBe(1000);
    act(() => {
      setInnerWidth(1100);
      window.dispatchEvent(new Event('resize'));
    });
    expect(h.stage.stageWidth).toBe(1100 - 52 - MIN_STAGE_WIDTH);
    act(() => {
      setInnerWidth(1600);
      window.dispatchEvent(new Event('resize'));
    });
    expect(h.stage.stageWidth).toBe(1000);

    // registerChatSlots registers and cleans up via returned unregister function.
    let unregister: (() => void) | undefined;
    act(() => {
      unregister = h.stage.registerChatSlots({ sessionId: 's1', agentId: 'ag1' });
    });
    expect(h.stage.chatSlots?.sessionId).toBe('s1');
    act(() => {
      unregister?.();
    });
    expect(h.stage.chatSlots).toBeNull();

    // popOutActiveTab navigates to canonical route and closes stage.
    let popped = false;
    act(() => {
      popped = h.stage.popOutActiveTab();
    });
    expect(popped).toBe(true);
    expect(h.stage.isOpen).toBe(false);
    expect(h.location.pathname).toBe('/settings/models');

    // popOutActiveTab returns false for chat-scoped kinds (computer / files).
    act(() => {
      h.stage.openStage({ kind: 'computer' });
    });
    act(() => {
      popped = h.stage.popOutActiveTab();
    });
    expect(popped).toBe(false);

    // closeTab closes the last tab and closes the stage.
    act(() => {
      h.stage.closeTab('computer:default');
    });
    expect(h.stage.tabs).toHaveLength(0);
    expect(h.stage.isOpen).toBe(false);
  });

  it('tracks mobile/tablet viewports and promotes mobile peek -> full on input focus / visualViewport resize inside data-stage-sheet', () => {
    setInnerWidth(820);
    const h = mountStage();
    expect(h.stage.isTabletViewport).toBe(true);
    expect(h.stage.isMobileViewport).toBe(false);

    // Add a mock visualViewport target.
    const vvTarget = new EventTarget();
    Object.defineProperty(window, 'visualViewport', {
      configurable: true,
      value: vvTarget,
    });

    // Resize down to mobile (<768px).
    act(() => {
      setInnerWidth(390);
      window.dispatchEvent(new Event('resize'));
    });
    expect(h.stage.isMobileViewport).toBe(true);
    expect(h.stage.isTabletViewport).toBe(false);

    // Assistant opens in mobile peek state.
    act(() => {
      h.stage.openStage({ kind: 'inbox' }, { source: 'assistant' });
    });
    expect(h.stage.mobileState).toBe('peek');

    // Focusing an input inside [data-stage-sheet="true"] promotes peek -> full.
    const input = screen.getByTestId('sheet-input');
    act(() => {
      input.focus();
      vvTarget.dispatchEvent(new Event('resize'));
    });
    expect(h.stage.mobileState).toBe('full');

    // Also verify visualViewport resize alone promotes when already focused and switched back to peek.
    act(() => {
      h.stage.setMobileState('peek');
    });
    expect(h.stage.mobileState).toBe('peek');
    act(() => {
      vvTarget.dispatchEvent(new Event('resize'));
    });
    expect(h.stage.mobileState).toBe('full');
  });

  it('syncs shallow ?stage= URL on /home, strips malformed params, and skips sync when disabled', () => {
    // Hydrates valid ?stage= on initial mount while preserving other query params.
    const h = mountStage(['/home?chat=c1&stage=project:p1&stage_sub=tasks']);
    expect(h.stage.isOpen).toBe(true);
    expect(h.stage.activeTarget).toEqual({ kind: 'project', id: 'p1', tab: 'tasks' });
    expect(h.location.search).toBe('?chat=c1&stage=project%3Ap1&stage_sub=tasks');

    // Updating stage updates shallow query params with replace (including settings alias normalization).
    act(() => {
      h.stage.openStage({ kind: 'settings', section: 'proactivity' } as Record<string, unknown>);
    });
    expect(h.location.search).toBe('?chat=c1&stage=settings&stage_sub=assistant');

    // Closing stage clears stage & stage_sub while preserving chat=c1.
    act(() => {
      h.stage.closeStage();
    });
    expect(h.location.search).toBe('?chat=c1');
    h.unmount();

    // Strips malformed ?stage= params while preserving chat param.
    const bad = mountStage(['/home?chat=c2&stage=artifact:../escape&stage_sub=bad']);
    expect(bad.stage.isOpen).toBe(false);
    expect(bad.location.search).toBe('?chat=c2');
    bad.unmount();

    // Skips URL sync completely when disabled (e.g. ?popout=1).
    const popout = mountStage(['/home?popout=1&stage=settings&stage_sub=models'], true);
    expect(popout.stage.isOpen).toBe(false);
    expect(popout.location.search).toBe('?popout=1&stage=settings&stage_sub=models');
    act(() => {
      popout.stage.openStage({ kind: 'inbox' });
    });
    expect(popout.stage.isOpen).toBe(true);
    expect(popout.location.search).toBe('?popout=1&stage=settings&stage_sub=models');
    popout.unmount();
  });
});
