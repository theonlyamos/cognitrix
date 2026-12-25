import { fireEvent, render, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ProjectBreadcrumb, type BreadcrumbChat } from '@/components/ProjectBreadcrumb';
import type { Project } from '@/lib/projects';

function makeProject(overrides: Partial<Project> & { id: string; name: string }): Project {
  return {
    description: '',
    instructions: '',
    color: 'green',
    agents: ['agent-1'],
    folders: [],
    knowledge: [],
    computer: null,
    pc_folders: [],
    use_account_memory: true,
    pinned: false,
    archived: false,
    created: '2026-12-01T00:00:00Z',
    updated: '2026-12-20T00:00:00Z',
    ...overrides,
  };
}

const PROJECTS: Project[] = [
  makeProject({ id: 'p-cx', name: 'Cognitrix', color: 'green', pinned: true }),
  makeProject({ id: 'p-cob', name: 'CareOnBoard', color: 'blue' }),
  makeProject({ id: 'p-arch', name: 'Old Archived', color: 'slate', archived: true }),
];

const CHATS: BreadcrumbChat[] = [
  {
    id: 'c-active',
    title: 'Mermaid diagram rendering',
    kind: 'agent',
    agent_id: 'a-eng',
    team_id: null,
    project_id: 'p-cx',
    updated_at: '2026-12-25T07:00:00Z',
    ran_on: { kind: 'sandbox', id: 'sandbox', name: 'Cloud Sandbox' },
  },
  {
    id: 'c-newer',
    title: 'Sidebar & project chat layout',
    kind: 'agent',
    agent_id: 'a-des',
    team_id: null,
    project_id: 'p-cx',
    updated_at: '2026-12-25T08:00:00Z',
    running: true,
    ran_on: { kind: 'server', id: 'srv-1', name: 'Server' },
  },
  {
    id: 'c-wait',
    title: 'PR #369 audit fixes',
    kind: 'agent',
    agent_id: 'a-eng',
    team_id: null,
    project_id: 'p-cx',
    updated_at: '2026-12-25T07:30:00Z',
  },
  {
    id: 'c-done',
    title: 'Settled thread',
    kind: 'agent',
    agent_id: 'a-eng',
    team_id: null,
    project_id: 'p-cx',
    updated_at: '2026-12-24T12:00:00Z',
    settled: true,
  },
  {
    id: 'c-archived',
    title: 'Archived thread',
    kind: 'agent',
    agent_id: 'a-eng',
    team_id: null,
    project_id: 'p-cx',
    updated_at: '2026-12-24T10:00:00Z',
    archived: true,
  },
  {
    id: 'c-cob-1',
    title: 'Group outing roster expansion',
    kind: 'agent',
    agent_id: 'a-eng',
    team_id: null,
    project_id: 'p-cob',
    updated_at: '2026-12-25T06:00:00Z',
    ran_on: { kind: 'paired', id: 'pc-1', name: 'DESKTOP-97FVSRU', platform: 'Windows' },
  },
];

function setViewportWidth(width: number) {
  Object.defineProperty(window, 'innerWidth', { configurable: true, writable: true, value: width });
  fireEvent(window, new Event('resize'));
}

describe('ProjectBreadcrumb', () => {
  const originalWidth = window.innerWidth;

  beforeEach(() => {
    setViewportWidth(1280);
  });

  afterEach(() => {
    setViewportWidth(originalWidth);
  });

  it('opens a desktop sibling-chat & project switcher popover with + New in Project and Project Overview', async () => {
    const onSelectChat = vi.fn();
    const onNewInProject = vi.fn();
    const onOpenOverview = vi.fn();
    const user = userEvent.setup();

    render(
      <ProjectBreadcrumb
        project={PROJECTS[0]}
        projects={PROJECTS}
        chats={CHATS}
        activeChatId="c-active"
        chatTitle="Mermaid diagram rendering"
        waitingIds={new Set(['c-wait'])}
        agentName={(c) => (c.agent_id === 'a-des' ? 'Designer' : 'Engineer')}
        onSelectChat={onSelectChat}
        onNewInProject={onNewInProject}
        onOpenOverview={onOpenOverview}
      />,
    );

    const trigger = screen.getByTestId('project-breadcrumb-trigger');
    expect(trigger).toHaveAttribute('aria-haspopup', 'dialog');
    expect(trigger).toHaveAttribute('aria-expanded', 'false');
    expect(trigger).toHaveTextContent('Cognitrix');
    expect(screen.getByRole('heading', { name: 'Mermaid diagram rendering' })).toBeInTheDocument();

    await user.click(trigger);
    expect(trigger).toHaveAttribute('aria-expanded', 'true');

    const popover = screen.getByTestId('project-breadcrumb-popover');
    // Archived project is excluded from tabs; active tab takes initial focus and wires ARIA relationships.
    const tabs = within(popover).getAllByRole('tab');
    expect(tabs.map((t) => t.textContent)).toEqual(['Cognitrix', 'CareOnBoard']);
    expect(tabs[0]).toHaveAttribute('aria-selected', 'true');
    expect(tabs[0]).toHaveAttribute('tabindex', '0');
    expect(tabs[1]).toHaveAttribute('tabindex', '-1');
    expect(tabs[0]).toHaveFocus();

    // Sibling chats exclude archived and non-active settled threads, ordered newest first.
    const panel = within(popover).getByRole('tabpanel', { name: 'Cognitrix' });
    expect(tabs[0]).toHaveAttribute('aria-controls', panel.id);
    expect(panel).toHaveAttribute('aria-labelledby', tabs[0].id);
    const rows = within(panel).getAllByRole('button');
    expect(rows.map((r) => r.textContent)).toEqual([
      expect.stringContaining('Sidebar & project chat layout'),
      expect.stringContaining('PR #369 audit fixes'),
      expect.stringContaining('Mermaid diagram rendering'),
    ]);
    // Current chat is marked active; Run/Wait badges and off-server SBX chip appear (server chip omitted).
    expect(rows[2]).toHaveAttribute('aria-current', 'page');
    expect(rows[0]).toHaveTextContent('Run');
    expect(rows[1]).toHaveTextContent('Wait');
    expect(within(rows[2]).getByRole('img', { name: /Ran on Sandbox/i })).toBeInTheDocument();
    expect(within(rows[2]).getByText('SBX')).toBeInTheDocument();
    expect(within(rows[0]).queryByRole('img', { name: /Server/i })).not.toBeInTheDocument();

    // Switching to another project tab updates sibling chats and footer buttons.
    await user.click(tabs[1]);
    expect(tabs[1]).toHaveAttribute('aria-selected', 'true');
    const cobPanel = within(popover).getByRole('tabpanel', { name: 'CareOnBoard' });
    expect(cobPanel).toHaveAttribute('aria-labelledby', tabs[1].id);
    expect(within(cobPanel).getByRole('button', { name: /Group outing roster expansion/ })).toBeInTheDocument();
    expect(within(cobPanel).getByRole('img', { name: /DESKTOP-97FVSRU/i })).toBeInTheDocument();

    // + New in CareOnBoard triggers callback and closes popover.
    await user.click(within(popover).getByRole('button', { name: 'New in CareOnBoard' }));
    expect(onNewInProject).toHaveBeenCalledWith(PROJECTS[1]);
    expect(screen.queryByTestId('project-breadcrumb-popover')).not.toBeInTheDocument();

    // Reopen and click Project Overview ↗.
    await user.click(trigger);
    await user.click(within(screen.getByTestId('project-breadcrumb-popover')).getByRole('button', { name: 'Project Overview' }));
    expect(onOpenOverview).toHaveBeenCalledWith(PROJECTS[0]);
    expect(screen.queryByTestId('project-breadcrumb-popover')).not.toBeInTheDocument();

    // Reopen and select a sibling chat.
    await user.click(trigger);
    await user.click(within(screen.getByTestId('project-breadcrumb-popover')).getByRole('button', { name: /PR #369 audit fixes/ }));
    expect(onSelectChat).toHaveBeenCalledWith(expect.objectContaining({ id: 'c-wait' }));
    expect(screen.queryByTestId('project-breadcrumb-popover')).not.toBeInTheDocument();
  });

  it('closes the desktop popover on Escape and restores focus to the breadcrumb trigger', async () => {
    const user = userEvent.setup();
    render(
      <ProjectBreadcrumb
        project={PROJECTS[0]}
        projects={PROJECTS}
        chats={CHATS}
        activeChatId="c-active"
        chatTitle="Mermaid diagram rendering"
        agentName={() => 'Engineer'}
        onSelectChat={vi.fn()}
        onNewInProject={vi.fn()}
        onOpenOverview={vi.fn()}
      />,
    );

    const trigger = screen.getByTestId('project-breadcrumb-trigger');
    await user.click(trigger);
    expect(screen.getByTestId('project-breadcrumb-popover')).toBeInTheDocument();

    await user.keyboard('{Escape}');
    expect(screen.queryByTestId('project-breadcrumb-popover')).not.toBeInTheDocument();
    expect(trigger).toHaveFocus();
  });

  it('renders a 1-tap 44px+ bottom sheet switcher on phone viewports (390×844)', async () => {
    setViewportWidth(390);
    const onSelectChat = vi.fn();
    const user = userEvent.setup();

    render(
      <ProjectBreadcrumb
        project={PROJECTS[0]}
        projects={PROJECTS}
        chats={CHATS}
        activeChatId="c-active"
        chatTitle="Mermaid diagram rendering"
        agentName={() => 'Engineer'}
        onSelectChat={onSelectChat}
        onNewInProject={vi.fn()}
        onOpenOverview={vi.fn()}
      />,
    );

    const trigger = screen.getByTestId('project-breadcrumb-trigger');
    expect(trigger).toHaveClass('min-h-11');
    expect(trigger).toHaveTextContent('Cognitrix');
    expect(trigger).toHaveTextContent('Mermaid diagram rendering');

    await user.click(trigger);

    const sheet = screen.getByTestId('project-breadcrumb-sheet');
    expect(sheet).toHaveAttribute('role', 'dialog');
    expect(sheet).toHaveAttribute('aria-modal', 'true');
    expect(screen.getByTestId('project-breadcrumb-backdrop')).toBeInTheDocument();

    // Every interactive target inside the mobile bottom sheet is >= 44px.
    const closeBtn = within(sheet).getByRole('button', { name: 'Close project chat switcher' });
    expect(closeBtn).toHaveClass('h-11', 'w-11');
    for (const tab of within(sheet).getAllByRole('tab')) {
      expect(tab).toHaveClass('min-h-11');
    }
    const panel = within(sheet).getByRole('tabpanel', { name: 'Cognitrix' });
    for (const row of within(panel).getAllByRole('button')) {
      expect(row).toHaveClass('min-h-11');
    }
    expect(within(sheet).getByRole('button', { name: 'New in Cognitrix' })).toHaveClass('min-h-11');
    expect(within(sheet).getByRole('button', { name: 'Project Overview' })).toHaveClass('min-h-11');

    // Focus trap wraps Tab from last focusable back to first (close button) and Shift+Tab back to last.
    const overviewBtn = within(sheet).getByRole('button', { name: 'Project Overview' });
    overviewBtn.focus();
    expect(overviewBtn).toHaveFocus();
    await user.tab();
    expect(closeBtn).toHaveFocus();
    await user.tab({ shift: true });
    expect(overviewBtn).toHaveFocus();

    // Tapping the backdrop closes the bottom sheet and restores focus.
    await user.click(screen.getByTestId('project-breadcrumb-backdrop'));
    expect(screen.queryByTestId('project-breadcrumb-sheet')).not.toBeInTheDocument();
    expect(trigger).toHaveFocus();
  });

  it('supports ArrowLeft/ArrowRight roving-tabindex navigation and excludes future-snoozed sibling chats', async () => {
    const user = userEvent.setup();
    const futureSnooze = new Date(Date.now() + 3_600_000).toISOString();
    const pastSnooze = new Date(Date.now() - 3_600_000).toISOString();
    const chatsWithSnooze: BreadcrumbChat[] = [
      ...CHATS,
      {
        id: 'c-snoozed-future',
        title: 'Hidden snoozed thread',
        kind: 'agent',
        agent_id: 'a-eng',
        team_id: null,
        project_id: 'p-cx',
        updated_at: '2026-12-25T08:30:00Z',
        snoozed_until: futureSnooze,
      },
      {
        id: 'c-snoozed-past',
        title: 'Resurfaced snoozed thread',
        kind: 'agent',
        agent_id: 'a-eng',
        team_id: null,
        project_id: 'p-cx',
        updated_at: '2026-12-25T08:15:00Z',
        snoozed_until: pastSnooze,
      },
    ];

    render(
      <ProjectBreadcrumb
        project={PROJECTS[0]}
        projects={PROJECTS}
        chats={chatsWithSnooze}
        activeChatId="c-active"
        chatTitle="Mermaid diagram rendering"
        agentName={() => 'Engineer'}
        onSelectChat={vi.fn()}
        onNewInProject={vi.fn()}
        onOpenOverview={vi.fn()}
      />,
    );

    await user.click(screen.getByTestId('project-breadcrumb-trigger'));
    const popover = screen.getByTestId('project-breadcrumb-popover');
    const tabs = within(popover).getAllByRole('tab');
    expect(tabs[0]).toHaveFocus();

    // Future-snoozed sibling is excluded; expired-snooze sibling is included.
    const panel = within(popover).getByRole('tabpanel', { name: 'Cognitrix' });
    expect(within(panel).queryByText('Hidden snoozed thread')).not.toBeInTheDocument();
    expect(within(panel).getByText('Resurfaced snoozed thread')).toBeInTheDocument();

    // ArrowRight moves selection and focus to CareOnBoard; ArrowLeft moves back to Cognitrix.
    await user.keyboard('{ArrowRight}');
    expect(tabs[1]).toHaveAttribute('aria-selected', 'true');
    expect(tabs[1]).toHaveAttribute('tabindex', '0');
    expect(tabs[0]).toHaveAttribute('tabindex', '-1');
    expect(tabs[1]).toHaveFocus();
    expect(within(popover).getByRole('tabpanel', { name: 'CareOnBoard' })).toBeInTheDocument();

    await user.keyboard('{ArrowLeft}');
    expect(tabs[0]).toHaveAttribute('aria-selected', 'true');
    expect(tabs[0]).toHaveFocus();
  });

  it('prioritizes the Wait badge over Run when a sibling chat is both running and awaiting input', async () => {
    const user = userEvent.setup();
    render(
      <ProjectBreadcrumb
        project={PROJECTS[0]}
        projects={PROJECTS}
        chats={CHATS}
        activeChatId="c-active"
        chatTitle="Mermaid diagram rendering"
        runningIds={new Set(['c-newer', 'c-wait'])}
        waitingIds={new Set(['c-newer', 'c-wait'])}
        agentName={() => 'Engineer'}
        onSelectChat={vi.fn()}
        onNewInProject={vi.fn()}
        onOpenOverview={vi.fn()}
      />,
    );

    await user.click(screen.getByTestId('project-breadcrumb-trigger'));
    const panel = within(screen.getByTestId('project-breadcrumb-popover')).getByRole('tabpanel', { name: 'Cognitrix' });
    const row = within(panel).getByRole('button', { name: /Sidebar & project chat layout/ });
    expect(row).toHaveTextContent('Wait');
    expect(row).not.toHaveTextContent('Run');
  });
});
