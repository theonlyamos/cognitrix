import { describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { ChatRail, type RailGroup } from './ChatRail';
import { ARCHIVED_KEY, SETTLED_KEY, SNOOZED_KEY } from '@/lib/chatGroups';

const groups: RailGroup[] = [
  { key: 'agent:a1', kind: 'agent', id: 'a1', name: 'Assistant', current: true, chats: [
    { id: 'c1', title: 'Plan a trip to Lisbon', when: '2m ago', running: true, selected: true },
    { id: 'c2', title: 'Market today', when: '1d ago' },
  ] },
  { key: 'team:t1', kind: 'team', id: 't1', name: 'Launch Team', chats: [{ id: 'c3', title: 'Launch plan', when: '1h ago' }] },
];

function setup(overrides: Partial<Parameters<typeof ChatRail>[0]> = {}) {
  const props = {
    groups,
    pinned: [{ id: 'c2', title: 'Market today', when: '1d ago' }],
    archivedCount: 2,
    onExpand: vi.fn(),
    onNew: vi.fn(),
    onNewWith: vi.fn(),
    onOpenChat: vi.fn(),
    ...overrides,
  };
  render(<ChatRail {...props} />);
  return props;
}

describe('ChatRail', () => {
  it('shows one thumbnail per agent and team, with chat counts in their names', () => {
    setup();
    expect(screen.getByRole('button', { name: 'Assistant, 2 chats' })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Launch Team team, 1 chat' })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Pinned, 1 chat' })).toBeInTheDocument();
    expect(screen.getByLabelText('working')).toBeInTheDocument();
  });

  it('opens a flyout with that agent\'s chats and opens the picked chat', async () => {
    const user = userEvent.setup();
    const props = setup();
    await user.click(screen.getByRole('button', { name: 'Assistant, 2 chats' }));
    const flyout = screen.getByRole('dialog', { name: 'Assistant chats' });
    expect(within(flyout).getByRole('button', { name: /Plan a trip to Lisbon/ })).toHaveAttribute('aria-current', 'true');
    await user.click(within(flyout).getByRole('button', { name: /Market today/ }));
    expect(props.onOpenChat).toHaveBeenCalledWith('c2');
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
  });

  it('starts a chat with the agent from the flyout and closes on Escape', async () => {
    const user = userEvent.setup();
    const props = setup();
    await user.click(screen.getByRole('button', { name: 'Launch Team team, 1 chat' }));
    await user.click(screen.getByRole('button', { name: 'New chat with Launch Team' }));
    expect(props.onNewWith).toHaveBeenCalledWith(expect.objectContaining({ key: 'team:t1' }));

    await user.click(screen.getByRole('button', { name: 'Assistant, 2 chats' }));
    await user.keyboard('{Escape}');
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Assistant, 2 chats' })).toHaveFocus();
  });

  it('goes back to the full list, at a section when asked', async () => {
    const user = userEvent.setup();
    const props = setup();
    await user.click(screen.getByRole('button', { name: 'Show the full chat list' }));
    expect(props.onExpand).toHaveBeenCalledWith();
    await user.click(screen.getByRole('button', { name: 'Archived, 2 chats' }));
    expect(props.onExpand).toHaveBeenCalledWith('archived');
    await user.click(screen.getByRole('button', { name: 'Assistant, 2 chats' }));
    await user.click(screen.getByRole('button', { name: /open in full list/ }));
    expect(props.onExpand).toHaveBeenCalledWith('agent:a1');
  });

  it('shows snoozed and settled rail buttons when counts > 0 and expands their sections', async () => {
    const user = userEvent.setup();
    const props = setup({ snoozedCount: 1, settledCount: 3, archivedCount: 2 });

    await user.click(screen.getByRole('button', { name: 'Snoozed, 1 chat' }));
    expect(props.onExpand).toHaveBeenCalledWith(SNOOZED_KEY);

    await user.click(screen.getByRole('button', { name: 'Done, 3 chats' }));
    expect(props.onExpand).toHaveBeenCalledWith(SETTLED_KEY);

    await user.click(screen.getByRole('button', { name: 'Archived, 2 chats' }));
    expect(props.onExpand).toHaveBeenCalledWith(ARCHIVED_KEY);
  });

  it('omits snoozed and settled rail buttons when counts are 0', () => {
    setup({ snoozedCount: 0, settledCount: 0, archivedCount: 0 });
    expect(screen.queryByRole('button', { name: /^Snoozed,/ })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /^Done,/ })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /^Archived,/ })).not.toBeInTheDocument();
  });

  it('shows device tiles with their own icon and no new-chat button in their flyout', async () => {
    const user = userEvent.setup();
    const props = setup({
      groups: [{ key: 'device:paired:pc-1', kind: 'device', id: 'pc-1', name: 'DESKTOP-97FVSRU', icon: <svg data-testid="pc-icon" />,
        chats: [{ id: 'c9', title: 'Fix the build', when: '3m ago' }] }],
      pinned: [],
    });
    const tile = screen.getByRole('button', { name: 'DESKTOP-97FVSRU, 1 chat' });
    expect(within(tile).getByTestId('pc-icon')).toBeInTheDocument();
    await user.click(tile);
    const flyout = screen.getByRole('dialog', { name: 'DESKTOP-97FVSRU chats' });
    expect(within(flyout).queryByRole('button', { name: /New chat with/ })).not.toBeInTheDocument();
    await user.click(within(flyout).getByRole('button', { name: /Fix the build/ }));
    expect(props.onOpenChat).toHaveBeenCalledWith('c9');
    expect(props.onNewWith).not.toHaveBeenCalled();
  });

  it('portals Focus Mode project tooltips to document.body with fixed positioning so overflow-y-auto never clips them', async () => {
    const user = userEvent.setup();
    setup({
      groups: [
        {
          key: 'project:p1',
          kind: 'project',
          id: 'p1',
          name: 'Cognitrix',
          color: '#22c55e',
          chats: [{ id: 'c1', title: 'Dual-rail build', when: '2m' }],
        },
      ],
      pinned: [],
    });

    const projectBtn = screen.getByRole('button', { name: 'Cognitrix, 1 chat' });
    await user.hover(projectBtn);

    const tip = screen.getByTestId('rail-floating-tip');
    expect(tip).toHaveTextContent('Cognitrix (1)');
    expect(tip).toHaveClass('cx-rail-tip', 'cx-rail-tip-fixed');
    expect(tip.parentElement).toBe(document.body);
    expect(projectBtn).not.toContainElement(tip);

    // Opening the flyout hides the floating tooltip.
    await user.click(projectBtn);
    expect(screen.queryByTestId('rail-floating-tip')).not.toBeInTheDocument();
    expect(screen.getByRole('dialog', { name: 'Cognitrix chats' })).toBeInTheDocument();

    // Closing, blurring, and focusing again shows the tooltip; blur clears it.
    await user.keyboard('{Escape}');
    await user.unhover(projectBtn);
    fireEvent.blur(projectBtn);
    expect(screen.queryByTestId('rail-floating-tip')).not.toBeInTheDocument();

    fireEvent.focus(projectBtn);
    expect(screen.getByTestId('rail-floating-tip')).toHaveTextContent('Cognitrix (1)');
    fireEvent.blur(projectBtn);
    expect(screen.queryByTestId('rail-floating-tip')).not.toBeInTheDocument();
  });

  it('prioritizes waiting status over running status in the flyout when a run is awaiting user input', async () => {
    const user = userEvent.setup();
    setup({
      groups: [
        {
          key: 'agent:a1',
          kind: 'agent',
          id: 'a1',
          name: 'Assistant',
          chats: [
            { id: 'c-both', title: 'Approval while running', when: '1m', running: true, waiting: true },
            { id: 'c-run', title: 'Regular running', when: '1m', running: true },
          ],
        },
      ],
      pinned: [],
    });

    await user.click(screen.getByRole('button', { name: 'Assistant, 2 chats' }));
    const flyout = screen.getByRole('dialog', { name: 'Assistant chats' });
    expect(within(flyout).getByRole('button', { name: /Approval while running/ })).toHaveTextContent('Wait');
    expect(within(flyout).getByRole('button', { name: /Regular running/ })).toHaveTextContent('working');
  });
});
