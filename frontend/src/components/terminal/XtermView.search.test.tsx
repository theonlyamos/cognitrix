import { createRef } from 'react';
import { describe, expect, it, vi, beforeEach, afterEach } from 'vitest';
import { render, cleanup, act } from '@testing-library/react';
import { XtermView, type XtermHandle } from './XtermView';

const mocks = vi.hoisted(() => ({
  keyHandler: null as ((event: KeyboardEvent) => boolean) | null,
  selectionListeners: [] as Array<() => void>,
  currentSelection: '',
  loadedAddons: [] as unknown[],
  focus: vi.fn(),
  fit: vi.fn(),
  clearSelection: vi.fn(),
  disposeTerminal: vi.fn(),
  findNext: vi.fn(() => true),
  findPrevious: vi.fn(() => true),
  clearDecorations: vi.fn(),
  disposeSearch: vi.fn(),
  fireSelection(text: string) {
    mocks.currentSelection = text;
    for (const fn of mocks.selectionListeners) fn();
  },
}));

vi.mock('@xterm/xterm', () => ({
  Terminal: vi.fn().mockImplementation(() => ({
    loadAddon: vi.fn((addon: unknown) => { mocks.loadedAddons.push(addon); }),
    open: vi.fn(),
    attachCustomKeyEventHandler: vi.fn((fn: (event: KeyboardEvent) => boolean) => { mocks.keyHandler = fn; }),
    onData: vi.fn(() => ({ dispose: vi.fn() })),
    onSelectionChange: vi.fn((fn: () => void) => {
      mocks.selectionListeners.push(fn);
      return {
        dispose: vi.fn(() => {
          mocks.selectionListeners = mocks.selectionListeners.filter((l) => l !== fn);
        }),
      };
    }),
    onResize: vi.fn(() => ({ dispose: vi.fn() })),
    focus: mocks.focus,
    getSelection: vi.fn(() => mocks.currentSelection),
    hasSelection: vi.fn(() => Boolean(mocks.currentSelection)),
    clearSelection: mocks.clearSelection,
    reset: vi.fn(),
    write: vi.fn(),
    dispose: mocks.disposeTerminal,
    options: {},
    cols: 80,
    rows: 24,
  })),
}));

vi.mock('@xterm/addon-fit', () => ({
  FitAddon: vi.fn().mockImplementation(() => ({
    fit: mocks.fit,
    dispose: vi.fn(),
  })),
}));

vi.mock('@xterm/addon-search', () => ({
  SearchAddon: vi.fn().mockImplementation(() => ({
    findNext: mocks.findNext,
    findPrevious: mocks.findPrevious,
    clearDecorations: mocks.clearDecorations,
    dispose: mocks.disposeSearch,
  })),
}));

class FakeResizeObserver {
  observe = vi.fn();
  disconnect = vi.fn();
  unobserve = vi.fn();
}

beforeEach(() => {
  mocks.keyHandler = null;
  mocks.selectionListeners = [];
  mocks.currentSelection = '';
  mocks.loadedAddons = [];
  mocks.focus.mockReset();
  mocks.fit.mockReset();
  mocks.clearSelection.mockReset();
  mocks.disposeTerminal.mockReset();
  mocks.findNext.mockReset().mockReturnValue(true);
  mocks.findPrevious.mockReset().mockReturnValue(true);
  mocks.clearDecorations.mockReset();
  mocks.disposeSearch.mockReset();
  vi.stubGlobal('ResizeObserver', FakeResizeObserver);
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe('XtermView search', () => {
  it('loads SearchAddon, exposes findNext/findPrevious/clearSearch, and lets xterm.dispose handle addon disposal', () => {
    const ref = createRef<XtermHandle>();
    const { unmount } = render(
      <XtermView ref={ref} visible={false} connect={() => new Promise(() => undefined)} />,
    );

    expect(mocks.loadedAddons).toHaveLength(2);
    expect(ref.current?.findNext('foo', { caseSensitive: true, incremental: true })).toBe(true);
    expect(mocks.findNext).toHaveBeenCalledWith('foo', { caseSensitive: true, incremental: true });

    expect(ref.current?.findPrevious('foo', { caseSensitive: false })).toBe(true);
    expect(mocks.findPrevious).toHaveBeenCalledWith('foo', { caseSensitive: false });

    ref.current?.clearSearch();
    expect(mocks.clearDecorations).toHaveBeenCalledTimes(1);
    expect(mocks.clearSelection).toHaveBeenCalledTimes(1);

    unmount();
    expect(mocks.disposeSearch).not.toHaveBeenCalled();
    expect(mocks.disposeTerminal).toHaveBeenCalledTimes(1);
  });

  it('intercepts Cmd+F and Ctrl+Shift+F while leaving plain Ctrl+F for shell readline', () => {
    const onFindKey = vi.fn();
    render(
      <XtermView visible={false} connect={() => new Promise(() => undefined)} onFindKey={onFindKey} />,
    );

    expect(mocks.keyHandler).toBeTypeOf('function');

    // Plain Ctrl+F: must pass through to terminal.
    const plainCtrlF = new KeyboardEvent('keydown', { key: 'f', ctrlKey: true, cancelable: true });
    expect(mocks.keyHandler!(plainCtrlF)).toBe(true);
    expect(plainCtrlF.defaultPrevented).toBe(false);
    expect(onFindKey).not.toHaveBeenCalled();

    // Ctrl+Shift+F: intercepted.
    const ctrlShiftF = new KeyboardEvent('keydown', { key: 'F', ctrlKey: true, shiftKey: true, cancelable: true });
    expect(mocks.keyHandler!(ctrlShiftF)).toBe(false);
    expect(ctrlShiftF.defaultPrevented).toBe(true);
    expect(onFindKey).toHaveBeenCalledTimes(1);

    // Cmd+F: intercepted.
    const cmdF = new KeyboardEvent('keydown', { key: 'f', metaKey: true, cancelable: true });
    expect(mocks.keyHandler!(cmdF)).toBe(false);
    expect(cmdF.defaultPrevented).toBe(true);
    expect(onFindKey).toHaveBeenCalledTimes(2);
  });

  it('gates terminal focus on autoFocus when becoming visible', () => {
    const rafCallbacks: FrameRequestCallback[] = [];
    vi.stubGlobal('requestAnimationFrame', vi.fn((cb: FrameRequestCallback) => {
      rafCallbacks.push(cb);
      return rafCallbacks.length;
    }));
    vi.stubGlobal('cancelAnimationFrame', vi.fn());

    const { rerender } = render(
      <XtermView visible={false} autoFocus={false} connect={() => new Promise(() => undefined)} />,
    );

    rerender(
      <XtermView visible={true} autoFocus={false} connect={() => new Promise(() => undefined)} />,
    );
    act(() => { rafCallbacks.splice(0).forEach((cb) => cb(0)); });
    expect(mocks.fit).toHaveBeenCalledTimes(1);
    expect(mocks.focus).not.toHaveBeenCalled();

    rerender(
      <XtermView visible={false} autoFocus={true} connect={() => new Promise(() => undefined)} />,
    );
    rerender(
      <XtermView visible={true} autoFocus={true} connect={() => new Promise(() => undefined)} />,
    );
    act(() => { rafCallbacks.splice(0).forEach((cb) => cb(0)); });
    expect(mocks.fit).toHaveBeenCalledTimes(2);
    expect(mocks.focus).toHaveBeenCalledTimes(1);
  });

  it('suppresses onSelection during search highlight while preserving manual selections', () => {
    const onSelection = vi.fn();
    const ref = createRef<XtermHandle>();
    mocks.findNext.mockImplementation(() => {
      mocks.fireSelection('matched text');
      return true;
    });
    mocks.findPrevious.mockImplementation(() => {
      mocks.fireSelection('prev match');
      return true;
    });
    mocks.clearSelection.mockImplementation(() => {
      mocks.fireSelection('');
    });

    render(
      <XtermView ref={ref} visible={true} connect={() => new Promise(() => undefined)} onSelection={onSelection} />,
    );

    ref.current?.findNext('matched');
    ref.current?.findPrevious('prev');
    ref.current?.clearSearch();
    expect(onSelection).not.toHaveBeenCalled();

    // User-driven selection outside search must still propagate.
    mocks.fireSelection('user selected line');
    expect(onSelection).toHaveBeenCalledTimes(1);
    expect(onSelection).toHaveBeenCalledWith('user selected line');
  });
});
