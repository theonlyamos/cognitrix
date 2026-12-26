import { act, renderHook } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import {
  CHILL_NEW_PATH,
  CHILL_PATH,
  SHELL_MODE_CHANGED_EVENT,
  SHELL_MODE_STORAGE_KEY,
  getShellMode,
  getUiMode,
  isLandingPath,
  isModeSwitchKey,
  setShellMode,
  setUiMode,
  subscribeShellMode,
  useShellMode,
} from '@/lib/uiMode';

describe('uiMode', () => {
  beforeEach(() => localStorage.clear());

  it('remembers chill mode, full by default', () => {
    expect(CHILL_PATH).toBe('/chill');
    expect(CHILL_NEW_PATH).toBe('/chill?new=1');
    expect(getUiMode()).toBe('full');
    setUiMode('chill');
    expect(getUiMode()).toBe('chill');
  });

  it('switches with Ctrl+Shift+.', () => {
    const key = (init: KeyboardEventInit) => new KeyboardEvent('keydown', init);
    expect(isModeSwitchKey(key({ ctrlKey: true, shiftKey: true, code: 'Period', key: '>' }))).toBe(true);
    expect(isModeSwitchKey(key({ metaKey: true, shiftKey: true, code: 'Period', key: '.' }))).toBe(true);
    // Ctrl+. alone is the chat's side panel.
    expect(isModeSwitchKey(key({ ctrlKey: true, code: 'Period', key: '.' }))).toBe(false);
  });

  it('only replaces the pages the app opens on', () => {
    expect(isLandingPath('/home', '')).toBe(true);
    expect(isLandingPath('/dashboard', '')).toBe(true);
    expect(isLandingPath('/home', '?chat=1')).toBe(false);
    expect(isLandingPath('/agents', '')).toBe(false);
  });
});

describe('shellMode', () => {
  beforeEach(() => localStorage.clear());

  it('defaults to stage and migrates legacy uiMode when shellMode is unset', () => {
    expect(getShellMode()).toBe('stage');

    setUiMode('full');
    expect(getShellMode()).toBe('classic');

    setUiMode('chill');
    expect(getShellMode()).toBe('stage');

    // Explicit shellMode takes precedence over legacy uiMode.
    setUiMode('full');
    setShellMode('stage');
    expect(localStorage.getItem(SHELL_MODE_STORAGE_KEY)).toBe('stage');
    expect(getShellMode()).toBe('stage');
  });

  it('ignores invalid stored shellMode values and falls back to legacy migration', () => {
    localStorage.setItem(SHELL_MODE_STORAGE_KEY, 'unknown');
    expect(getShellMode()).toBe('stage');

    setUiMode('full');
    expect(getShellMode()).toBe('classic');
  });

  it('fires cognitrix:shell-mode-changed and notifies subscribeShellMode listeners', () => {
    const listener = vi.fn();
    const eventListener = vi.fn();
    const unsub = subscribeShellMode(listener);
    window.addEventListener(SHELL_MODE_CHANGED_EVENT, eventListener);

    setShellMode('classic');
    expect(listener).toHaveBeenCalledTimes(1);
    expect(eventListener).toHaveBeenCalledTimes(1);
    expect(getShellMode()).toBe('classic');

    // Cross-tab storage event for shellMode triggers listener.
    localStorage.setItem(SHELL_MODE_STORAGE_KEY, 'stage');
    window.dispatchEvent(new StorageEvent('storage', { key: SHELL_MODE_STORAGE_KEY, newValue: 'stage' }));
    expect(listener).toHaveBeenCalledTimes(2);

    // Unrelated storage keys do not trigger listener.
    window.dispatchEvent(new StorageEvent('storage', { key: 'unrelatedKey', newValue: '1' }));
    expect(listener).toHaveBeenCalledTimes(2);

    // Storage clear (key === null) triggers listener.
    window.dispatchEvent(new StorageEvent('storage', { key: null }));
    expect(listener).toHaveBeenCalledTimes(3);

    unsub();
    window.removeEventListener(SHELL_MODE_CHANGED_EVENT, eventListener);
    setShellMode('classic');
    expect(listener).toHaveBeenCalledTimes(3);
  });

  it('updates React subscribers via useShellMode()', () => {
    const { result } = renderHook(() => useShellMode());
    expect(result.current).toBe('stage');

    act(() => {
      setShellMode('classic');
    });
    expect(result.current).toBe('classic');

    act(() => {
      localStorage.setItem(SHELL_MODE_STORAGE_KEY, 'stage');
      window.dispatchEvent(new StorageEvent('storage', { key: SHELL_MODE_STORAGE_KEY, newValue: 'stage' }));
    });
    expect(result.current).toBe('stage');
  });
});
