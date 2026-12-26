import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { useEffect, useState, type ReactNode } from 'react';
import { act, fireEvent, render, screen } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { StageProvider, useStage, type StageContextValue } from '@/context/StageContext';
import MobileStageSheet from '@/components/stage/MobileStageSheet';

const cssSource = readFileSync(resolve(process.cwd(), 'src/app.css'), 'utf8');

const stageHostSlot = vi.hoisted(() => ({
  renderExtra: null as (() => ReactNode) | null,
}));

vi.mock('@/components/stage/StageHost', async () => {
  const { useOptionalStage } = await import('@/context/StageContext');
  function StageHostStub() {
    const stage = useOptionalStage();
    return (
      <div data-testid="mobile-stage-host-stub" data-stage-kind={stage?.activeTarget?.kind ?? ''}>
        {stage?.activeTarget?.kind ?? 'empty'}
        {stageHostSlot.renderExtra?.()}
      </div>
    );
  }
  return { default: StageHostStub, StageHost: StageHostStub };
});

function setViewportWidth(width: number) {
  Object.defineProperty(window, 'innerWidth', {
    configurable: true,
    writable: true,
    value: width,
  });
}

function mountMobileSheet(width = 390) {
  setViewportWidth(width);
  const ctxRef: { current: StageContextValue | null } = { current: null };

  function Harness() {
    ctxRef.current = useStage();
    return <MobileStageSheet />;
  }

  const view = render(
    <MemoryRouter
      initialEntries={['/home']}
      future={{ v7_startTransition: true, v7_relativeSplatPath: true }}
    >
      <StageProvider>
        <Harness />
      </StageProvider>
    </MemoryRouter>,
  );

  return {
    get stage() {
      return ctxRef.current!;
    },
    ...view,
  };
}

describe('MobileStageSheet', () => {
  beforeEach(() => {
    localStorage.clear();
    setViewportWidth(390);
  });

  afterEach(() => {
    stageHostSlot.renderExtra = null;
    vi.restoreAllMocks();
  });

  it('does not render when closed or on desktop viewports', () => {
    const desktop = mountMobileSheet(1280);
    act(() => {
      desktop.stage.openStage({ kind: 'inbox', label: 'Inbox' }, { source: 'assistant' });
    });
    expect(document.getElementById('dynamic-stage')).toBeNull();
    desktop.unmount();

    const mobile = mountMobileSheet(390);
    expect(document.getElementById('dynamic-stage')).toBeNull();
    mobile.unmount();
  });

  it('renders cx-stage-sheet, cx-mobile-sheet, sheet-safe, max-h-[92dvh], and 44px touch targets on header controls', () => {
    const h = mountMobileSheet(390);

    act(() => {
      h.stage.openStage({ kind: 'settings', section: 'models', label: 'Models' }, { source: 'assistant' });
    });

    const sheet = document.getElementById('dynamic-stage')!;
    expect(sheet).not.toBeNull();
    expect(sheet).toHaveClass('cx-stage-sheet', 'cx-mobile-sheet', 'sheet-safe', 'max-h-[92dvh]', 'h-[46dvh]', 'z-50');
    expect(sheet).toHaveAttribute('data-stage-sheet', 'true');
    expect(sheet).toHaveAttribute('role', 'region');
    expect(sheet).not.toHaveAttribute('aria-modal');
    expect(screen.queryByTestId('mobile-stage-scrim')).toBeNull();

    const controls = [
      screen.getByRole('button', { name: 'Toggle Stage height' }),
      screen.getByRole('button', { name: 'Back' }),
      screen.getByRole('button', { name: 'Forward' }),
      screen.getByRole('button', { name: 'Pop out' }),
      screen.getByRole('button', { name: 'Expand' }),
      screen.getByRole('button', { name: 'Close Stage' }),
    ];

    for (const button of controls) {
      expect(button).toHaveClass('min-h-11', 'min-w-11');
    }

    // Toggle to full height and verify modal role, scrim, and max-h-[92dvh]
    fireEvent.click(screen.getByRole('button', { name: 'Expand' }));
    expect(h.stage.mobileState).toBe('full');
    expect(sheet).toHaveClass('h-[92dvh]', 'max-h-[92dvh]');
    expect(sheet).toHaveAttribute('role', 'dialog');
    expect(sheet).toHaveAttribute('aria-modal', 'true');
    expect(screen.getByRole('button', { name: 'Peek' })).toHaveClass('min-h-11', 'min-w-11');

    // Tapping scrim collapses back to peek
    fireEvent.click(screen.getByTestId('mobile-stage-scrim'));
    expect(h.stage.mobileState).toBe('peek');
    expect(sheet).toHaveClass('h-[46dvh]');
  });

  it('renders 44px touch targets on multi-tab controls and switches tabs cleanly', () => {
    const h = mountMobileSheet(390);

    act(() => {
      h.stage.openStage({ kind: 'inbox', label: 'Inbox' }, { source: 'user' });
      h.stage.openStage({ kind: 'meeting', label: 'Meetings' }, { source: 'user' });
    });

    const tablist = screen.getByRole('tablist', { name: 'Stage tabs' });
    const tabs = tablist.querySelectorAll('[role="tab"]');
    expect(tabs).toHaveLength(2);
    for (const tab of tabs) {
      expect(tab).toHaveClass('min-h-11', 'min-w-11');
    }

    expect(screen.getByTestId('mobile-stage-host-stub')).toHaveAttribute('data-stage-kind', 'meeting');
    fireEvent.click(screen.getByRole('tab', { name: 'Inbox' }));
    expect(screen.getByTestId('mobile-stage-host-stub')).toHaveAttribute('data-stage-kind', 'inbox');

    fireEvent.click(screen.getByRole('button', { name: 'Close Stage' }));
    expect(document.getElementById('dynamic-stage')).toBeNull();
  });

  it('defines safe-area padding, mobile sheet styles, widget highlight, and reduced-motion rules in app.css', () => {
    expect(cssSource).toContain('.sheet-safe { padding-bottom: env(safe-area-inset-bottom, 0px); }');
    expect(cssSource).toContain('.cx-stage-sheet,\n.cx-mobile-sheet');
    expect(cssSource).toContain('[data-widget-highlight="true"]');

    const reducedMotionBlock = cssSource.slice(cssSource.lastIndexOf('@media (prefers-reduced-motion: reduce)'));
    expect(reducedMotionBlock).toContain('.cx-stage-pane');
    expect(reducedMotionBlock).toContain('.cx-stage-resizer');
    expect(reducedMotionBlock).toContain('.cx-stage-sheet');
    expect(reducedMotionBlock).toContain('.cx-mobile-sheet');
    expect(reducedMotionBlock).toContain('.cx-stage-sync-pill');
    expect(reducedMotionBlock).toContain('[data-widget-highlight="true"]');
    expect(reducedMotionBlock).toContain('transition: none;');
    expect(reducedMotionBlock).toContain('animation: none;');
  });

  it('closes the full modal on Escape and manages focus on open and close', () => {
    setViewportWidth(390);
    const ctxRef: { current: StageContextValue | null } = { current: null };

    function Harness() {
      ctxRef.current = useStage();
      return (
        <>
          <button
            type="button"
            onClick={() => ctxRef.current?.openStage({ kind: 'inbox', label: 'Inbox' }, { source: 'user' })}
          >
            Open mobile stage
          </button>
          <MobileStageSheet />
        </>
      );
    }

    render(
      <MemoryRouter
        initialEntries={['/home']}
        future={{ v7_startTransition: true, v7_relativeSplatPath: true }}
      >
        <StageProvider>
          <Harness />
        </StageProvider>
      </MemoryRouter>,
    );

    const trigger = screen.getByRole('button', { name: 'Open mobile stage' });
    trigger.focus();
    expect(document.activeElement).toBe(trigger);

    // Peek mode does not close on Escape.
    act(() => {
      ctxRef.current?.openStage({ kind: 'inbox', label: 'Inbox' }, { source: 'assistant' });
    });
    expect(ctxRef.current?.mobileState).toBe('peek');
    fireEvent.keyDown(window, { key: 'Escape' });
    expect(ctxRef.current?.mobileState).toBe('peek');
    expect(document.getElementById('dynamic-stage')).not.toBeNull();

    // Opening full modal moves focus into the dialog (close button).
    trigger.focus();
    fireEvent.click(trigger);
    expect(ctxRef.current?.mobileState).toBe('full');
    const dialog = screen.getByRole('dialog', { name: 'Dynamic Stage' });
    expect(dialog).toHaveAttribute('aria-modal', 'true');
    expect(document.activeElement).toBe(screen.getByRole('button', { name: 'Close Stage' }));

    // Pressing Escape dismisses the full modal and restores focus to the trigger.
    fireEvent.keyDown(window, { key: 'Escape' });
    expect(ctxRef.current?.mobileState).toBe('closed');
    expect(document.getElementById('dynamic-stage')).toBeNull();
    expect(document.activeElement).toBe(trigger);
  });

  it('closes a nested non-modal dialog on first Escape and closes the full mobile stage on the second Escape', () => {
    setViewportWidth(390);
    const ctxRef: { current: StageContextValue | null } = { current: null };

    function NestedThemeEditorStub() {
      const [open, setOpen] = useState(true);

      useEffect(() => {
        if (!open) return;
        const onKey = (event: KeyboardEvent) => {
          if (event.key === 'Escape') {
            setOpen(false);
          }
        };
        document.addEventListener('keydown', onKey);
        return () => document.removeEventListener('keydown', onKey);
      }, [open]);

      if (!open) return null;
      return (
        <div role="dialog" aria-modal="false" aria-label="Nested Theme Editor">
          <input aria-label="Theme name" defaultValue="Custom" />
        </div>
      );
    }

    stageHostSlot.renderExtra = () => <NestedThemeEditorStub />;

    function Harness() {
      ctxRef.current = useStage();
      return (
        <>
          <button
            type="button"
            onClick={() => ctxRef.current?.openStage({ kind: 'settings', section: 'appearance', label: 'Appearance' }, { source: 'user' })}
          >
            Open mobile stage
          </button>
          <MobileStageSheet />
        </>
      );
    }

    render(
      <MemoryRouter
        initialEntries={['/home']}
        future={{ v7_startTransition: true, v7_relativeSplatPath: true }}
      >
        <StageProvider>
          <Harness />
        </StageProvider>
      </MemoryRouter>,
    );

    const trigger = screen.getByRole('button', { name: 'Open mobile stage' });
    trigger.focus();
    fireEvent.click(trigger);

    expect(ctxRef.current?.mobileState).toBe('full');
    const stageSheet = document.getElementById('dynamic-stage')!;
    const nestedDialog = screen.getByRole('dialog', { name: 'Nested Theme Editor' });
    expect(stageSheet.contains(nestedDialog)).toBe(true);

    // First Escape closes only the nested dialog (without calling preventDefault), keeping Stage open.
    fireEvent.keyDown(screen.getByLabelText('Theme name'), { key: 'Escape' });
    expect(screen.queryByRole('dialog', { name: 'Nested Theme Editor' })).toBeNull();
    expect(ctxRef.current?.mobileState).toBe('full');
    expect(document.getElementById('dynamic-stage')).not.toBeNull();

    // Second Escape closes the mobile Stage and restores focus to the trigger.
    fireEvent.keyDown(document, { key: 'Escape' });
    expect(ctxRef.current?.mobileState).toBe('closed');
    expect(document.getElementById('dynamic-stage')).toBeNull();
    expect(document.activeElement).toBe(trigger);
  });

  it('does not close the full mobile stage on Escape when a foreground overlay is open or removes itself synchronously', () => {
    const h = mountMobileSheet(390);
    act(() => {
      h.stage.openStage({ kind: 'inbox', label: 'Inbox' }, { source: 'user' });
    });
    expect(h.stage.mobileState).toBe('full');

    // Foreground alertdialog blocks Escape.
    const alertDialog = document.createElement('div');
    alertDialog.setAttribute('role', 'alertdialog');
    alertDialog.textContent = 'Confirm action';
    document.body.appendChild(alertDialog);
    try {
      fireEvent.keyDown(document, { key: 'Escape' });
      expect(h.stage.mobileState).toBe('full');
      expect(document.getElementById('dynamic-stage')).not.toBeNull();
    } finally {
      alertDialog.remove();
    }

    // Foreground menu blocks Escape.
    const menu = document.createElement('div');
    menu.setAttribute('role', 'menu');
    menu.textContent = 'Options';
    document.body.appendChild(menu);
    try {
      fireEvent.keyDown(document, { key: 'Escape' });
      expect(h.stage.mobileState).toBe('full');
      expect(document.getElementById('dynamic-stage')).not.toBeNull();
    } finally {
      menu.remove();
    }

    // Open mobile navigation drawer trigger blocks Escape.
    const navTrigger = document.createElement('button');
    navTrigger.setAttribute('aria-controls', 'primary-navigation');
    navTrigger.setAttribute('aria-expanded', 'true');
    document.body.appendChild(navTrigger);
    try {
      fireEvent.keyDown(document, { key: 'Escape' });
      expect(h.stage.mobileState).toBe('full');
      expect(document.getElementById('dynamic-stage')).not.toBeNull();
    } finally {
      navTrigger.remove();
    }

    // A dialog that synchronously removes itself from the DOM on document keydown without preventDefault().
    const syncDialog = document.createElement('div');
    syncDialog.setAttribute('role', 'dialog');
    syncDialog.setAttribute('aria-modal', 'false');
    document.body.appendChild(syncDialog);
    const removeOnEscape = (event: KeyboardEvent) => {
      if (event.key === 'Escape') {
        syncDialog.remove();
      }
    };
    document.addEventListener('keydown', removeOnEscape);
    try {
      fireEvent.keyDown(syncDialog, { key: 'Escape' });
      expect(syncDialog.isConnected).toBe(false);
      expect(h.stage.mobileState).toBe('full');
      expect(document.getElementById('dynamic-stage')).not.toBeNull();
    } finally {
      document.removeEventListener('keydown', removeOnEscape);
      syncDialog.remove();
    }

    // Once no foreground overlay remains, Escape closes the mobile Stage.
    fireEvent.keyDown(document, { key: 'Escape' });
    expect(h.stage.mobileState).toBe('closed');
    expect(document.getElementById('dynamic-stage')).toBeNull();
  });

  it('ignores Escape when modifier keys are pressed', () => {
    const h = mountMobileSheet(390);
    act(() => {
      h.stage.openStage({ kind: 'inbox', label: 'Inbox' }, { source: 'user' });
    });
    expect(h.stage.mobileState).toBe('full');

    for (const modifiers of [
      { shiftKey: true },
      { ctrlKey: true },
      { metaKey: true },
      { altKey: true },
    ]) {
      fireEvent.keyDown(window, { key: 'Escape', ...modifiers });
      expect(h.stage.mobileState).toBe('full');
      expect(document.getElementById('dynamic-stage')).not.toBeNull();
    }

    fireEvent.keyDown(window, { key: 'Escape' });
    expect(h.stage.mobileState).toBe('closed');
    expect(document.getElementById('dynamic-stage')).toBeNull();
  });

  it('keeps focus on an in-sheet text input when promoting from peek to full and does not refocus it on demote', () => {
    stageHostSlot.renderExtra = () => (
      <input type="text" aria-label="Stage search" />
    );

    const h = mountMobileSheet(390);
    act(() => {
      h.stage.openStage({ kind: 'inbox', label: 'Inbox' }, { source: 'assistant' });
    });
    expect(h.stage.mobileState).toBe('peek');

    const input = screen.getByLabelText('Stage search');
    act(() => {
      input.focus();
      fireEvent.focusIn(input);
    });

    expect(h.stage.mobileState).toBe('full');
    expect(document.activeElement).toBe(input);
    expect(document.activeElement).not.toBe(screen.getByRole('button', { name: 'Close Stage' }));

    const peekButton = screen.getByRole('button', { name: 'Peek' });
    act(() => {
      peekButton.focus();
      fireEvent.click(peekButton);
    });
    expect(h.stage.mobileState).toBe('peek');
    expect(document.activeElement).not.toBe(input);

    act(() => {
      input.focus();
      fireEvent.focusIn(input);
    });
    expect(h.stage.mobileState).toBe('full');
    expect(document.activeElement).toBe(input);

    act(() => {
      input.blur();
      fireEvent.click(screen.getByTestId('mobile-stage-scrim'));
    });
    expect(h.stage.mobileState).toBe('peek');
    expect(document.activeElement).not.toBe(input);
  });
});
