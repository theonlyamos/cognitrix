import { createRef } from 'react';
import { describe, expect, it, vi, beforeEach, afterEach } from 'vitest';
import { render, cleanup } from '@testing-library/react';
import { XtermView, type XtermHandle } from './XtermView';

const mocks = vi.hoisted(() => ({
  keyHandler: null as ((event: KeyboardEvent) => boolean) | null,
  loadedAddons: [] as unknown[],
  clearSelection: vi.fn(),
  disposeTerminal: vi.fn(),
  findNext: vi.fn(() => true),
  findPrevious: vi.fn(() => true),
  clearDecorations: vi.fn(),
  disposeSearch: vi.fn(),
}));

vi.mock('@xterm/xterm', () => ({
  Terminal: vi.fn().mockImplementation(() => ({
    loadAddon: vi.fn((addon: unknown) => { mocks.loadedAddons.push(addon); }),
    open: vi.fn(),
    attachCustomKeyEventHandler: vi.fn((fn: (event: KeyboardEvent) => boolean) => { mocks.keyHandler = fn; }),
    onData: vi.fn(() => ({ dispose: vi.fn() })),
    onSelectionChange: vi.fn(() => ({ dispose: vi.fn() })),
    onResize: vi.fn(() => ({ dispose: vi.fn() })),
    focus: vi.fn(),
    getSelection: vi.fn(() => ''),
    hasSelection: vi.fn(() => false),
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
    fit: vi.fn(),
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
  mocks.loadedAddons = [];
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
  it('loads SearchAddon, exposes findNext/findPrevious/clearSearch, and disposes on unmount', () => {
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
    expect(mocks.disposeSearch).toHaveBeenCalledTimes(1);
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
});
