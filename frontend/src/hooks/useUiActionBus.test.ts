import { act, renderHook } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import {
  APPLIED_ACTIONS_STORAGE_KEY,
  isSafeInternalRoute,
  useUiActionBus,
} from '@/hooks/useUiActionBus';
import { UI_SYNC_CHANNEL, dispatchLocalUiActions } from '@/lib/uiActions';

class FakeBroadcastChannel {
  static instances: FakeBroadcastChannel[] = [];
  readonly name: string;
  private listeners = new Set<(event: MessageEvent) => void>();
  closed = false;

  constructor(name: string) {
    this.name = name;
    FakeBroadcastChannel.instances.push(this);
  }

  postMessage(data: unknown) {
    for (const peer of FakeBroadcastChannel.instances) {
      if (peer === this || peer.closed || peer.name !== this.name) continue;
      const event = { data } as MessageEvent;
      for (const listener of peer.listeners) listener(event);
    }
  }

  addEventListener(type: string, listener: (event: MessageEvent) => void) {
    if (type === 'message') this.listeners.add(listener);
  }

  removeEventListener(type: string, listener: (event: MessageEvent) => void) {
    if (type === 'message') this.listeners.delete(listener);
  }

  close() {
    this.closed = true;
    this.listeners.clear();
  }
}

function makeEvent(overrides: Record<string, unknown> = {}) {
  return {
    type: 'ui_action',
    action_id: `uia_${Math.random().toString(16).slice(2, 10)}`,
    seq: 1,
    action: 'open_stage',
    payload: { target: { kind: 'settings', section: 'assistant' } },
    session_id: 'sess-1',
    ephemeral: true,
    emitted_at: '2026-12-25T12:00:00Z',
    ...overrides,
  };
}

describe('useUiActionBus', () => {
  const originalBroadcastChannel = globalThis.BroadcastChannel;

  beforeEach(() => {
    sessionStorage.clear();
    FakeBroadcastChannel.instances = [];
    vi.stubGlobal('BroadcastChannel', FakeBroadcastChannel);
  });

  afterEach(() => {
    sessionStorage.clear();
    if (originalBroadcastChannel) {
      vi.stubGlobal('BroadcastChannel', originalBroadcastChannel);
    } else {
      vi.unstubAllGlobals();
    }
    vi.restoreAllMocks();
  });

  it('validates safe internal routes and rejects external or traversal paths', () => {
    expect(isSafeInternalRoute('/home')).toBe(true);
    expect(isSafeInternalRoute('/settings/appearance')).toBe(true);
    expect(isSafeInternalRoute('/tasks/task-123?show=scheduled')).toBe(true);
    expect(isSafeInternalRoute('/projects/proj_1/chats')).toBe(true);

    expect(isSafeInternalRoute('https://evil.example/phish')).toBe(false);
    expect(isSafeInternalRoute('http://localhost:3000/home')).toBe(false);
    expect(isSafeInternalRoute('//evil.example/home')).toBe(false);
    expect(isSafeInternalRoute('javascript:alert(1)')).toBe(false);
    expect(isSafeInternalRoute('/settings/../admin')).toBe(false);
    expect(isSafeInternalRoute('/home//nested')).toBe(false);
    expect(isSafeInternalRoute('/oauth/complete')).toBe(false);
    expect(isSafeInternalRoute('/passkey')).toBe(false);
    expect(isSafeInternalRoute('')).toBe(false);
    expect(isSafeInternalRoute(null)).toBe(false);
  });

  it('scopes ui_action delivery strictly to the active session_id', () => {
    const onOpenStage = vi.fn();
    const { result } = renderHook(() =>
      useUiActionBus({ sessionId: 'sess-1', onOpenStage }),
    );

    expect(
      result.current.handleEvent(makeEvent({ session_id: 'sess-other', action_id: 'uia_other' })),
    ).toBe(false);
    expect(onOpenStage).not.toHaveBeenCalled();

    expect(
      result.current.handleEvent(makeEvent({ session_id: 'sess-1', action_id: 'uia_mine' })),
    ).toBe(true);
    expect(onOpenStage).toHaveBeenCalledOnce();
  });

  it('deduplicates by action_id (persisted in sessionStorage) and monotonic seq per key', () => {
    const onSetUi = vi.fn();
    const { result } = renderHook(() =>
      useUiActionBus({ sessionId: 'sess-1', onSetUi }),
    );

    const first = makeEvent({
      action_id: 'uia_dup',
      seq: 2,
      action: 'set_ui',
      payload: { key: 'shellMode', value: 'stage' },
    });
    expect(result.current.handleEvent(first)).toBe(true);
    // Exact duplicate action_id is ignored.
    expect(result.current.handleEvent(first)).toBe(false);
    // Lower seq for the same (action, key) is ignored even with a new action_id.
    expect(
      result.current.handleEvent(
        makeEvent({
          action_id: 'uia_older_seq',
          seq: 1,
          action: 'set_ui',
          payload: { key: 'shellMode', value: 'classic' },
        }),
      ),
    ).toBe(false);
    // Different key with seq=1 is accepted.
    expect(
      result.current.handleEvent(
        makeEvent({
          action_id: 'uia_other_key',
          seq: 1,
          action: 'set_ui',
          payload: { key: 'language', value: 'fr' },
        }),
      ),
    ).toBe(true);
    // Higher seq for shellMode is accepted.
    expect(
      result.current.handleEvent(
        makeEvent({
          action_id: 'uia_newer_seq',
          seq: 3,
          action: 'set_ui',
          payload: { key: 'shellMode', value: 'classic' },
        }),
      ),
    ).toBe(true);

    expect(onSetUi).toHaveBeenCalledTimes(3);
    expect(JSON.parse(sessionStorage.getItem(APPLIED_ACTIONS_STORAGE_KEY) || '[]')).toContain(
      'uia_dup',
    );

    // Resetting sequence for a new turn allows seq=1 again with a fresh action_id.
    act(() => result.current.resetSequence());
    expect(
      result.current.handleEvent(
        makeEvent({
          action_id: 'uia_next_turn',
          seq: 1,
          action: 'set_ui',
          payload: { key: 'shellMode', value: 'stage' },
        }),
      ),
    ).toBe(true);
    expect(onSetUi).toHaveBeenCalledTimes(4);
  });

  it('dispatches all typed handlers and blocks unsafe navigate URLs', () => {
    const onOpenStage = vi.fn();
    const onCloseStage = vi.fn();
    const onNavigate = vi.fn();
    const onSetUi = vi.fn();
    const onRefreshStore = vi.fn();
    const onHighlightWidget = vi.fn();
    const onChangeNotice = vi.fn();
    const onManageThread = vi.fn();

    const { result } = renderHook(() =>
      useUiActionBus({
        sessionId: 'sess-1',
        onOpenStage,
        onCloseStage,
        onNavigate,
        onSetUi,
        onRefreshStore,
        onHighlightWidget,
        onChangeNotice,
        onManageThread,
      }),
    );

    expect(
      result.current.handleEvent(
        makeEvent({
          action_id: 'uia_1',
          seq: 1,
          action: 'open_stage',
          payload: { target: { kind: 'project', id: 'p-1' }, expanded: true },
        }),
      ),
    ).toBe(true);
    expect(onOpenStage).toHaveBeenCalledWith(
      { target: { kind: 'project', id: 'p-1' }, expanded: true },
      expect.objectContaining({ action_id: 'uia_1' }),
    );

    expect(
      result.current.handleEvent(
        makeEvent({
          action_id: 'uia_2',
          seq: 2,
          action: 'close_stage',
          payload: { kind: 'project', id: 'p-1' },
        }),
      ),
    ).toBe(true);
    expect(onCloseStage).toHaveBeenCalledWith(
      { kind: 'project', id: 'p-1' },
      expect.objectContaining({ action_id: 'uia_2' }),
    );

    // Unsafe navigate is rejected and never invokes onNavigate.
    expect(
      result.current.handleEvent(
        makeEvent({
          action_id: 'uia_bad_nav',
          seq: 3,
          action: 'navigate',
          payload: { path: 'https://evil.example' },
        }),
      ),
    ).toBe(false);
    expect(onNavigate).not.toHaveBeenCalled();

    // Safe internal navigate succeeds.
    expect(
      result.current.handleEvent(
        makeEvent({
          action_id: 'uia_good_nav',
          seq: 4,
          action: 'navigate',
          payload: { path: '/settings/usage', replace: true },
        }),
      ),
    ).toBe(true);
    expect(onNavigate).toHaveBeenCalledWith(
      { path: '/settings/usage', replace: true },
      expect.objectContaining({ action_id: 'uia_good_nav' }),
    );

    expect(
      result.current.handleEvent(
        makeEvent({
          action_id: 'uia_5',
          seq: 5,
          action: 'highlight_widget',
          payload: { widget_id: 'w-1', duration_ms: 2000, scroll_into_view: true },
        }),
      ),
    ).toBe(true);
    expect(onHighlightWidget).toHaveBeenCalledWith(
      { widget_id: 'w-1', duration_ms: 2000, scroll_into_view: true },
      expect.objectContaining({ action_id: 'uia_5' }),
    );

    expect(
      result.current.handleEvent(
        makeEvent({
          action_id: 'uia_6',
          seq: 6,
          action: 'change_notice',
          payload: { undo_id: 'und_1', category: 'ui', label: 'Pinned chat' },
        }),
      ),
    ).toBe(true);
    expect(onChangeNotice).toHaveBeenCalledWith(
      expect.objectContaining({ undo_id: 'und_1', category: 'ui', label: 'Pinned chat' }),
      expect.objectContaining({ action_id: 'uia_6' }),
    );

    expect(
      result.current.handleEvent(
        makeEvent({
          action_id: 'uia_7',
          seq: 7,
          action: 'manage_thread',
          payload: { op: 'pin', target_session_id: 'sess-1' },
        }),
      ),
    ).toBe(true);
    expect(onManageThread).toHaveBeenCalledWith(
      { op: 'pin', target_session_id: 'sess-1' },
      expect.objectContaining({ action_id: 'uia_7' }),
    );

    // Non ui_action events are ignored cleanly.
    expect(result.current.handleEvent({ type: 'generate', content: 'hi' })).toBe(false);
  });

  it('broadcasts refresh_store over BroadcastChannel and receives peer tab broadcasts', () => {
    const tab1Refresh = vi.fn();
    const tab2Refresh = vi.fn();

    const { result: tab1 } = renderHook(() =>
      useUiActionBus({ sessionId: 'sess-1', onRefreshStore: tab1Refresh }),
    );
    renderHook(() =>
      useUiActionBus({ sessionId: 'sess-2', onRefreshStore: tab2Refresh }),
    );

    const peerTab = new FakeBroadcastChannel(UI_SYNC_CHANNEL);
    const seenMessages: unknown[] = [];
    peerTab.addEventListener('message', (e) => seenMessages.push(e.data));

    // Outgoing: local refresh_store runs locally once and broadcasts to peer tabs without self-echo.
    expect(
      tab1.current.handleEvent(
        makeEvent({
          action_id: 'uia_ref_1',
          seq: 1,
          action: 'refresh_store',
          payload: { stores: ['sessions', 'projects'], entity_id: 'sess-1' },
          ephemeral: false,
        }),
      ),
    ).toBe(true);

    expect(tab1Refresh).toHaveBeenCalledTimes(1);
    expect(tab1Refresh).toHaveBeenCalledWith(
      { stores: ['sessions', 'projects'], entity_id: 'sess-1' },
      expect.objectContaining({ action_id: 'uia_ref_1' }),
    );
    expect(seenMessages).toEqual([
      { type: 'refresh_store', stores: ['sessions', 'projects'], entity_id: 'sess-1' },
    ]);

    // Incoming: a broadcast from a peer tab reaches subscribed hooks in this tab.
    peerTab.postMessage({
      type: 'refresh_store',
      stores: ['sessions', 'projects'],
      entity_id: 'sess-1',
    });
    expect(tab2Refresh).toHaveBeenCalledWith({
      stores: ['sessions', 'projects'],
      entity_id: 'sess-1',
    });
    peerTab.close();
  });

  it('supports manage_thread done op, theme/colorMode set_ui keys, and resetSequence across action types', () => {
    const onManageThread = vi.fn();
    const onSetUi = vi.fn();
    const onOpenStage = vi.fn();

    const { result } = renderHook(() =>
      useUiActionBus({
        sessionId: 'sess-1',
        onManageThread,
        onSetUi,
        onOpenStage,
      }),
    );

    expect(
      result.current.handleEvent(
        makeEvent({
          action_id: 'uia_done_1',
          seq: 2,
          action: 'manage_thread',
          payload: { op: 'done', target_session_id: 'sess-1' },
        }),
      ),
    ).toBe(true);
    expect(onManageThread).toHaveBeenCalledWith(
      { op: 'done', target_session_id: 'sess-1' },
      expect.objectContaining({ action_id: 'uia_done_1' }),
    );

    expect(
      result.current.handleEvent(
        makeEvent({
          action_id: 'uia_theme_1',
          seq: 2,
          action: 'set_ui',
          payload: { key: 'theme', value: 'nord' },
        }),
      ),
    ).toBe(true);
    expect(
      result.current.handleEvent(
        makeEvent({
          action_id: 'uia_cm_1',
          seq: 2,
          action: 'set_ui',
          payload: { key: 'colorMode', value: 'dark' },
        }),
      ),
    ).toBe(true);
    expect(
      result.current.handleEvent(
        makeEvent({
          action_id: 'uia_stage_1',
          seq: 3,
          action: 'open_stage',
          payload: { target: { kind: 'computer' } },
        }),
      ),
    ).toBe(true);

    // Lower seq rejected before resetSequence.
    expect(
      result.current.handleEvent(
        makeEvent({
          action_id: 'uia_stage_old',
          seq: 1,
          action: 'open_stage',
          payload: { target: { kind: 'inbox' } },
        }),
      ),
    ).toBe(false);

    // After resetSequence, seq=1 works across all action types.
    act(() => result.current.resetSequence());
    expect(
      result.current.handleEvent(
        makeEvent({
          action_id: 'uia_stage_new',
          seq: 1,
          action: 'open_stage',
          payload: { target: { kind: 'inbox' } },
        }),
      ),
    ).toBe(true);
    expect(
      result.current.handleEvent(
        makeEvent({
          action_id: 'uia_done_new',
          seq: 1,
          action: 'manage_thread',
          payload: { op: 'reopen', target_session_id: 'sess-1' },
        }),
      ),
    ).toBe(true);
    expect(onOpenStage).toHaveBeenCalledTimes(2);
    expect(onManageThread).toHaveBeenCalledTimes(2);
    expect(onSetUi).toHaveBeenCalledTimes(2);
  });

  it('dispatches HTTP undo ui_actions directly and via tab-local dispatchLocalUiActions while rejecting unsafe routes', () => {
    const onOpenStage = vi.fn();
    const onCloseStage = vi.fn();
    const onNavigate = vi.fn();
    const onSetUi = vi.fn();

    const { result } = renderHook(() =>
      useUiActionBus({
        sessionId: 'sess-undo',
        onOpenStage,
        onCloseStage,
        onNavigate,
        onSetUi,
      }),
    );

    const applied = result.current.dispatchActions([
      { action: 'close_stage', payload: { kind: 'settings', id: null } },
      { action: 'navigate', payload: { path: 'https://evil.example', replace: true } },
      { action: 'navigate', payload: { path: '/home', replace: true } },
      { action: 'set_ui', payload: { key: 'language', value: 'en' } },
    ]);

    expect(applied).toBe(3);
    expect(onCloseStage).toHaveBeenCalledWith({ kind: 'settings', id: null }, expect.objectContaining({ action: 'close_stage' }));
    expect(onNavigate).toHaveBeenCalledTimes(1);
    expect(onNavigate).toHaveBeenCalledWith({ path: '/home', replace: true }, expect.objectContaining({ action: 'navigate' }));
    expect(onSetUi).toHaveBeenCalledWith({ key: 'language', value: 'en' }, expect.objectContaining({ action: 'set_ui' }));

    act(() => {
      dispatchLocalUiActions([
        { action: 'open_stage', payload: { target: { kind: 'task', id: 't-1' } } },
      ]);
    });
    expect(onOpenStage).toHaveBeenCalledWith(
      { target: { kind: 'task', id: 't-1' } },
      expect.objectContaining({ action: 'open_stage' }),
    );
  });
});
