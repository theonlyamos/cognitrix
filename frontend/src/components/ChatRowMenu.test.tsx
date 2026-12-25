import { render, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, expect, it, vi } from 'vitest';
import { ChatRowMenu, type ChatRowAction } from './ChatRowMenu';

describe('ChatRowMenu', () => {
  it('moves focus to the first enabled item when opened via keyboard, supports arrow navigation, and restores focus on close', async () => {
    const user = userEvent.setup();
    const onPin = vi.fn();
    const onArchive = vi.fn();
    const actions: ChatRowAction[] = [
      { label: 'Rename', onSelect: vi.fn(), disabled: true },
      { label: 'Pin', onSelect: onPin },
      { label: 'Export', onSelect: vi.fn(), disabled: true },
      { label: 'Archive', onSelect: onArchive },
    ];

    render(
      <div>
        <button type="button">Before</button>
        <ChatRowMenu compact label="More actions for Demo" actions={actions} />
        <button type="button">After</button>
      </div>,
    );

    const trigger = screen.getByRole('button', { name: 'More actions for Demo' });
    trigger.focus();
    await user.keyboard('{Enter}');

    const menu = screen.getByRole('menu', { name: 'More actions for Demo' });
    expect(menu.parentElement).toBe(document.body);

    const pinItem = within(menu).getByRole('menuitem', { name: 'Pin' });
    const archiveItem = within(menu).getByRole('menuitem', { name: 'Archive' });
    expect(pinItem).toHaveFocus();

    // ArrowDown skips disabled Export and lands on Archive, then wraps to Pin.
    await user.keyboard('{ArrowDown}');
    expect(archiveItem).toHaveFocus();
    await user.keyboard('{ArrowDown}');
    expect(pinItem).toHaveFocus();

    // ArrowUp wraps backwards to Archive; Home/End jump to first/last enabled items.
    await user.keyboard('{ArrowUp}');
    expect(archiveItem).toHaveFocus();
    await user.keyboard('{Home}');
    expect(pinItem).toHaveFocus();
    await user.keyboard('{End}');
    expect(archiveItem).toHaveFocus();

    // Escape closes the portaled menu and restores focus to the trigger.
    await user.keyboard('{Escape}');
    expect(screen.queryByRole('menu', { name: 'More actions for Demo' })).not.toBeInTheDocument();
    expect(trigger).toHaveFocus();

    // Reopen with Space -> first enabled item focused; Shift+Tab out closes and restores focus to trigger.
    await user.keyboard(' ');
    expect(screen.getByRole('menuitem', { name: 'Pin' })).toHaveFocus();
    await user.keyboard('{Shift>}{Tab}{/Shift}');
    expect(screen.queryByRole('menu', { name: 'More actions for Demo' })).not.toBeInTheDocument();
    expect(trigger).toHaveFocus();

    // Open with ArrowUp -> last enabled item focused; Tab past last item closes and restores focus to trigger.
    await user.keyboard('{ArrowUp}');
    expect(screen.getByRole('menuitem', { name: 'Archive' })).toHaveFocus();
    await user.keyboard('{Tab}');
    expect(screen.queryByRole('menu', { name: 'More actions for Demo' })).not.toBeInTheDocument();
    expect(trigger).toHaveFocus();

    // Activating an item via Enter closes the menu, restores focus to trigger, and runs onSelect.
    await user.keyboard('{Enter}');
    expect(screen.getByRole('menuitem', { name: 'Pin' })).toHaveFocus();
    await user.keyboard('{Enter}');
    expect(onPin).toHaveBeenCalledOnce();
    expect(screen.queryByRole('menu', { name: 'More actions for Demo' })).not.toBeInTheDocument();
    expect(trigger).toHaveFocus();
  });

  it('closes on outside click without stealing focus from the clicked element', async () => {
    const user = userEvent.setup();
    render(
      <div>
        <ChatRowMenu compact label="More actions for Demo" actions={[{ label: 'Pin', onSelect: vi.fn() }]} />
        <button type="button">Outside target</button>
      </div>,
    );

    const trigger = screen.getByRole('button', { name: 'More actions for Demo' });
    const outside = screen.getByRole('button', { name: 'Outside target' });
    await user.click(trigger);
    expect(screen.getByRole('menuitem', { name: 'Pin' })).toHaveFocus();

    await user.click(outside);
    expect(screen.queryByRole('menu', { name: 'More actions for Demo' })).not.toBeInTheDocument();
    expect(outside).toHaveFocus();
  });
});
