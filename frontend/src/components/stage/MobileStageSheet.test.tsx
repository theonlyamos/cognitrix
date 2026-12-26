import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { act, fireEvent, render, screen } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { StageProvider, useStage, type StageContextValue } from '@/context/StageContext';
import MobileStageSheet from '@/components/stage/MobileStageSheet';

const cssSource = readFileSync(resolve(process.cwd(), 'src/app.css'), 'utf8');

vi.mock('@/components/stage/StageHost', async () => {
  const { useOptionalStage } = await import('@/context/StageContext');
  function StageHostStub() {
    const stage = useOptionalStage();
    return (
      <div data-testid="mobile-stage-host-stub" data-stage-kind={stage?.activeTarget?.kind ?? ''}>
        {stage?.activeTarget?.kind ?? 'empty'}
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
});
