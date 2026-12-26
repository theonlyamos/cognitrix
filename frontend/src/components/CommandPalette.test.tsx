import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter, useLocation } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import CommandPalette from '@/components/CommandPalette';
import { ActiveViewProvider } from '@/context/ActiveViewContext';
import { StageProvider, useStage } from '@/context/StageContext';
import {
  CHAT_ACTIVE_VIEW_KEY,
  CHAT_AUTOSEND_KEY,
  CHAT_DRAFT_KEY,
  takeChatPendingActiveView,
} from '@/lib/chatDraft';
import { setShellMode } from '@/lib/uiMode';

const apiGet = vi.hoisted(() => vi.fn());

vi.mock('@/lib/api', () => ({
  api: { get: apiGet },
  API_BASE: '/api/v1',
}));

function LocationEcho() {
  const loc = useLocation();
  return <div data-testid="location">{`${loc.pathname}${loc.search}`}</div>;
}

function StageEcho() {
  const stage = useStage();
  return (
    <div data-testid="stage-state">
      {stage.isOpen && stage.activeTarget ? JSON.stringify(stage.activeTarget) : 'closed'}
    </div>
  );
}

function mockDefaultApi(searchImpl?: (q: string) => Promise<{ data: Array<{ id: string; title: string; snippet?: string }> }>) {
  apiGet.mockImplementation((path: string, opts?: { params?: { q?: string } }) => {
    if (path === '/agents') {
      return Promise.resolve({
        data: [{ id: 'agent-1', name: 'Researcher', llm: { provider: 'anthropic', model: 'claude-sonnet' } }],
      });
    }
    if (path === '/tasks') {
      return Promise.resolve({
        data: [{ id: 'task-1', title: 'Weekly digest', status: 'completed' }],
      });
    }
    if (path === '/teams') return Promise.resolve({ data: [] });
    if (path === '/sessions/chats') {
      return Promise.resolve({ data: [{ id: 'chat-1', title: 'Release notes' }] });
    }
    if (path === '/projects') {
      return Promise.resolve({ data: { projects: [{ id: 'proj-1', name: 'Apollo', description: 'Core' }] } });
    }
    if (path === '/artifact-pages') {
      return Promise.resolve({ data: { pages: [{ id: 'page-1', title: 'Design Spec' }] } });
    }
    if (path === '/hosted-apps') {
      return Promise.resolve({ data: { apps: [{ id: 'app-1', title: 'Metrics Board' }] } });
    }
    if (path === '/knowledge') {
      return Promise.resolve({ data: { collections: [{ id: 'kb-1', name: 'Runbooks' }] } });
    }
    if (path === '/memories') {
      return Promise.resolve({ data: { memories: [{ id: 'mem-1', content: 'Prefers concise diffs' }] } });
    }
    if (path === '/sessions/search') {
      if (searchImpl) return searchImpl(String(opts?.params?.q ?? ''));
      return Promise.resolve({ data: [{ id: 'chat-2', title: 'Found chat', snippet: 'matching snippet' }] });
    }
    return Promise.resolve({ data: [] });
  });
}

describe('CommandPalette', () => {
  beforeEach(() => {
    localStorage.clear();
    sessionStorage.clear();
    setShellMode('stage');
    apiGet.mockReset();
    mockDefaultApi();
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it('shows the live context pill, allows detaching it, and resets detached state on reopen', async () => {
    const onClose = vi.fn();
    const { rerender } = render(
      <MemoryRouter initialEntries={['/settings/assistant']}>
        <StageProvider>
          <ActiveViewProvider>
            <CommandPalette open onClose={onClose} />
          </ActiveViewProvider>
        </StageProvider>
      </MemoryRouter>,
    );

    expect(screen.getByText('Context: Settings · Assistant')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Remove screen context' }));
    expect(screen.queryByText('Context: Settings · Assistant')).toBeNull();

    // Close and reopen -> context pill returns
    rerender(
      <MemoryRouter initialEntries={['/settings/assistant']}>
        <StageProvider>
          <ActiveViewProvider>
            <CommandPalette open={false} onClose={onClose} />
          </ActiveViewProvider>
        </StageProvider>
      </MemoryRouter>,
    );
    rerender(
      <MemoryRouter initialEntries={['/settings/assistant']}>
        <StageProvider>
          <ActiveViewProvider>
            <CommandPalette open onClose={onClose} />
          </ActiveViewProvider>
        </StageProvider>
      </MemoryRouter>,
    );

    expect(screen.getByText('Context: Settings · Assistant')).toBeInTheDocument();
  });

  it('prepends Ask Assistant row, supports Shift+Enter, docks current route to Stage when attached, and omits docking when detached', async () => {
    const onClose = vi.fn();
    render(
      <MemoryRouter initialEntries={['/settings/assistant']}>
        <StageProvider>
          <ActiveViewProvider>
            <CommandPalette open onClose={onClose} />
            <LocationEcho />
          </ActiveViewProvider>
        </StageProvider>
      </MemoryRouter>,
    );

    const input = screen.getByRole('textbox', { name: /search chats/i });
    fireEvent.change(input, { target: { value: 'turn off quiet hours' } });

    const askOption = screen.getByRole('option', { name: /Ask Assistant: "turn off quiet hours"/i });
    expect(askOption).toHaveAttribute('id', 'palette-ask-assistant');
    expect(askOption.className).toContain('border-l-2');
    expect(askOption.className).toContain('border-l-accent-ink');

    // Trigger via Shift+Enter -> docks /settings/assistant into /home?stage=settings&stage_sub=assistant
    fireEvent.keyDown(input, { key: 'Enter', shiftKey: true });

    expect(onClose).toHaveBeenCalledTimes(1);
    expect(sessionStorage.getItem(CHAT_DRAFT_KEY)).toBe('turn off quiet hours');
    expect(sessionStorage.getItem(CHAT_AUTOSEND_KEY)).toBe('1');
    expect(takeChatPendingActiveView()).toEqual({
      hasOverride: true,
      value: expect.objectContaining({ route: '/settings/assistant', shell_mode: 'stage' }),
    });
    expect(screen.getByTestId('location')).toHaveTextContent('/home?stage=settings&stage_sub=assistant');
  });

  it('saves null pending active_view and skips Stage docking when screen context is detached', () => {
    const onClose = vi.fn();
    render(
      <MemoryRouter initialEntries={['/swarms']}>
        <StageProvider>
          <ActiveViewProvider>
            <CommandPalette open onClose={onClose} />
            <LocationEcho />
          </ActiveViewProvider>
        </StageProvider>
      </MemoryRouter>,
    );

    fireEvent.click(screen.getByRole('button', { name: 'Remove screen context' }));
    const input = screen.getByRole('textbox', { name: /search chats/i });
    fireEvent.change(input, { target: { value: 'what is the weather' } });
    fireEvent.keyDown(input, { key: 'Enter', shiftKey: true });

    expect(onClose).toHaveBeenCalledTimes(1);
    expect(sessionStorage.getItem(CHAT_DRAFT_KEY)).toBe('what is the weather');
    expect(sessionStorage.getItem(CHAT_ACTIVE_VIEW_KEY)).toBe('null');
    expect(takeChatPendingActiveView()).toEqual({ hasOverride: true, value: null });
    expect(screen.getByTestId('location')).toHaveTextContent('/home');
  });

  it('dispatches cognitrix:chat-draft-ready when Ask Assistant is triggered while already on /home', () => {
    const onClose = vi.fn();
    const readySpy = vi.fn();
    window.addEventListener('cognitrix:chat-draft-ready', readySpy);

    try {
      render(
        <MemoryRouter initialEntries={['/home?chat=chat-1']}>
          <StageProvider>
            <ActiveViewProvider>
              <CommandPalette open onClose={onClose} />
              <LocationEcho />
            </ActiveViewProvider>
          </StageProvider>
        </MemoryRouter>,
      );

      const input = screen.getByRole('textbox', { name: /search chats/i });
      fireEvent.change(input, { target: { value: 'summarize this chat' } });
      fireEvent.click(screen.getByRole('option', { name: /Ask Assistant: "summarize this chat"/i }));

      expect(readySpy).toHaveBeenCalledTimes(1);
      expect(sessionStorage.getItem(CHAT_DRAFT_KEY)).toBe('summarize this chat');
      expect(screen.getByTestId('location')).toHaveTextContent('/home?chat=chat-1');
    } finally {
      window.removeEventListener('cognitrix:chat-draft-ready', readySpy);
    }
  });

  it('opens Stage-capable items directly in Stage on /home and supports Alt+Enter and ↗ for full route', async () => {
    const onClose = vi.fn();
    render(
      <MemoryRouter initialEntries={['/home']}>
        <StageProvider>
          <ActiveViewProvider>
            <CommandPalette open onClose={onClose} />
            <LocationEcho />
            <StageEcho />
          </ActiveViewProvider>
        </StageProvider>
      </MemoryRouter>,
    );

    // Wait for async list fetch
    await screen.findByText('Weekly digest');

    // Stage footer hints
    expect(screen.getByText('↵ Open in Stage')).toBeInTheDocument();
    expect(screen.getByText('Alt+↵ Full page')).toBeInTheDocument();
    expect(screen.getByText('⇧↵ Ask Assistant')).toBeInTheDocument();
    expect(screen.getByText('Esc Close')).toBeInTheDocument();

    // Clicking Inbox in stage mode on /home opens Stage directly
    fireEvent.click(screen.getByRole('option', { name: /Open inbox/i }));
    expect(screen.getByTestId('stage-state')).toHaveTextContent('"kind":"inbox"');

    // Clicking trailing ↗ button on Swarms opens full page /swarms, and ↗ is a sibling (not nested inside role="option")
    const swarmsOption = screen.getByRole('option', { name: /Swarms/i });
    expect(swarmsOption.querySelector('button')).toBeNull();
    const fullPageBtn = swarmsOption.parentElement?.querySelector('button[aria-label="Open full page"]') as HTMLButtonElement;
    expect(fullPageBtn).toBeTruthy();
    expect(fullPageBtn.tabIndex).toBe(-1);
    fireEvent.click(fullPageBtn);
    expect(screen.getByTestId('location')).toHaveTextContent('/swarms');
  });

  it('navigates to /home?stage=... when opening Stage-capable item off /home and opens fullRoute on Alt+Enter', async () => {
    const onClose = vi.fn();
    render(
      <MemoryRouter initialEntries={['/dashboard']}>
        <StageProvider>
          <ActiveViewProvider>
            <CommandPalette open onClose={onClose} />
            <LocationEcho />
          </ActiveViewProvider>
        </StageProvider>
      </MemoryRouter>,
    );

    await screen.findByText('Weekly digest');

    // Click task off /home in stage mode -> navigates to /home?stage=task%3Atask-1
    fireEvent.click(screen.getByRole('option', { name: /Weekly digest/i }));
    expect(screen.getByTestId('location')).toHaveTextContent('/home?stage=task%3Atask-1');

    // Search for Appearance setting and press Alt+Enter -> opens full route /settings/appearance
    const input = screen.getByRole('textbox', { name: /search chats/i });
    fireEvent.change(input, { target: { value: 'Appearance' } });
    // Index 0 is Ask Assistant; ArrowDown moves to Appearance
    fireEvent.keyDown(input, { key: 'ArrowDown' });
    fireEvent.keyDown(input, { key: 'Enter', altKey: true });
    expect(screen.getByTestId('location')).toHaveTextContent('/settings/appearance');
  });

  it('navigates directly to fullRoute in classic mode and hides Alt+Enter/↗ Stage affordances', async () => {
    setShellMode('classic');
    const onClose = vi.fn();
    render(
      <MemoryRouter initialEntries={['/home']}>
        <StageProvider disabled>
          <ActiveViewProvider>
            <CommandPalette open onClose={onClose} />
            <LocationEcho />
          </ActiveViewProvider>
        </StageProvider>
      </MemoryRouter>,
    );

    await screen.findByText('Weekly digest');

    expect(screen.queryByText('↵ Open in Stage')).toBeNull();
    expect(screen.queryByText('Alt+↵ Full page')).toBeNull();
    expect(screen.queryByRole('button', { name: 'Open full page' })).toBeNull();

    fireEvent.click(screen.getByRole('option', { name: /Open inbox/i }));
    expect(screen.getByTestId('location')).toHaveTextContent('/inbox');
  });

  it('shows "Searching messages…" during the 250ms debounce and hides it once search settles', async () => {
    vi.useFakeTimers();
    let resolveSearch: ((v: { data: Array<{ id: string; title: string; snippet?: string }> }) => void) | null = null;
    mockDefaultApi(
      () =>
        new Promise((resolve) => {
          resolveSearch = resolve;
        }),
    );

    render(
      <MemoryRouter initialEntries={['/home']}>
        <ActiveViewProvider>
          <CommandPalette open onClose={vi.fn()} />
        </ActiveViewProvider>
      </MemoryRouter>,
    );

    const input = screen.getByRole('textbox', { name: /search chats/i });
    fireEvent.change(input, { target: { value: 'deploy' } });

    expect(screen.getByText('Searching messages…')).toBeInTheDocument();

    // Advance past 250ms debounce to fire API call
    await act(async () => {
      vi.advanceTimersByTime(250);
    });
    expect(screen.getByText('Searching messages…')).toBeInTheDocument();

    // Resolve API call
    await act(async () => {
      resolveSearch?.({ data: [{ id: 'chat-9', title: 'Deploy checklist', snippet: 'deploy steps' }] });
      await Promise.resolve();
    });

    expect(screen.queryByText('Searching messages…')).toBeNull();
    expect(screen.getByText('Deploy checklist')).toBeInTheDocument();
  });

  it('routes Stage-capable Library and Project items in stage mode', async () => {
    const onClose = vi.fn();
    render(
      <MemoryRouter initialEntries={['/home']}>
        <StageProvider>
          <ActiveViewProvider>
            <CommandPalette open onClose={onClose} />
            <StageEcho />
          </ActiveViewProvider>
        </StageProvider>
      </MemoryRouter>,
    );

    const input = screen.getByRole('textbox', { name: /search chats/i });
    await waitFor(() => expect(apiGet).toHaveBeenCalledWith('/projects'));

    fireEvent.change(input, { target: { value: 'Apollo' } });
    fireEvent.click(document.getElementById('palette-project-proj-1')!);
    expect(screen.getByTestId('stage-state')).toHaveTextContent('"kind":"project","id":"proj-1"');

    fireEvent.change(input, { target: { value: 'Design Spec' } });
    fireEvent.click(document.getElementById('palette-page-page-1')!);
    expect(screen.getByTestId('stage-state')).toHaveTextContent('"kind":"artifact","id":"page-1"');

    fireEvent.change(input, { target: { value: 'Metrics Board' } });
    fireEvent.click(document.getElementById('palette-app-app-1')!);
    expect(screen.getByTestId('stage-state')).toHaveTextContent('"kind":"hosted_app","id":"app-1"');

    fireEvent.change(input, { target: { value: 'Runbooks' } });
    fireEvent.click(document.getElementById('palette-knowledge-kb-1')!);
    expect(screen.getByTestId('stage-state')).toHaveTextContent('"kind":"hosted_app","tab":"knowledge"');
  });

  it('uses fullRoute directly in popout windows even when shellMode is stage', async () => {
    setShellMode('stage');
    const onClose = vi.fn();
    render(
      <MemoryRouter initialEntries={['/home?popout=1']}>
        <StageProvider disabled>
          <ActiveViewProvider>
            <CommandPalette open onClose={onClose} />
            <LocationEcho />
          </ActiveViewProvider>
        </StageProvider>
      </MemoryRouter>,
    );

    await screen.findByText('Weekly digest');
    expect(screen.queryByText('↵ Open in Stage')).toBeNull();
    expect(screen.queryByRole('button', { name: 'Open full page' })).toBeNull();

    fireEvent.click(screen.getByRole('option', { name: /Open inbox/i }));
    expect(screen.getByTestId('location')).toHaveTextContent('/inbox?popout=1');
  });

  it('closes on Escape when input is not focused and returns focus to input after detaching context', () => {
    const onClose = vi.fn();
    render(
      <MemoryRouter initialEntries={['/settings/assistant']}>
        <StageProvider>
          <ActiveViewProvider>
            <button type="button">Outside trigger</button>
            <CommandPalette open onClose={onClose} />
          </ActiveViewProvider>
        </StageProvider>
      </MemoryRouter>,
    );

    const input = screen.getByRole('textbox', { name: /search chats/i });
    // Input is focused synchronously on open
    expect(document.activeElement).toBe(input);

    // Detaching screen context restores focus to input
    const detachBtn = screen.getByRole('button', { name: 'Remove screen context' });
    detachBtn.focus();
    fireEvent.click(detachBtn);
    expect(document.activeElement).toBe(input);

    // Moving focus outside input still allows Escape to close the palette
    const outsideBtn = screen.getByRole('button', { name: 'Outside trigger' });
    outsideBtn.focus();
    expect(document.activeElement).toBe(outsideBtn);
    fireEvent.keyDown(outsideBtn, { key: 'Escape' });
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it('navigates to /home instead of dispatching in-place draft event when Ask Assistant is triggered on /home?team=<id>', () => {
    const onClose = vi.fn();
    const readySpy = vi.fn();
    window.addEventListener('cognitrix:chat-draft-ready', readySpy);

    try {
      render(
        <MemoryRouter initialEntries={['/home?team=team-123']}>
          <StageProvider>
            <ActiveViewProvider>
              <CommandPalette open onClose={onClose} />
              <LocationEcho />
            </ActiveViewProvider>
          </StageProvider>
        </MemoryRouter>,
      );

      const input = screen.getByRole('textbox', { name: /search chats/i });
      fireEvent.change(input, { target: { value: 'draft a rollout plan' } });
      fireEvent.click(screen.getByRole('option', { name: /Ask Assistant: "draft a rollout plan"/i }));

      expect(onClose).toHaveBeenCalledTimes(1);
      expect(readySpy).not.toHaveBeenCalled();
      expect(sessionStorage.getItem(CHAT_DRAFT_KEY)).toBe('draft a rollout plan');
      expect(sessionStorage.getItem(CHAT_AUTOSEND_KEY)).toBe('1');
      expect(screen.getByTestId('location')).toHaveTextContent('/home');
    } finally {
      window.removeEventListener('cognitrix:chat-draft-ready', readySpy);
    }
  });

  it('navigates to /home?stage=... instead of opening Stage invisibly when triggered from /chill', async () => {
    const onClose = vi.fn();
    render(
      <MemoryRouter initialEntries={['/chill']}>
        <StageProvider>
          <ActiveViewProvider>
            <CommandPalette open onClose={onClose} />
            <LocationEcho />
            <StageEcho />
          </ActiveViewProvider>
        </StageProvider>
      </MemoryRouter>,
    );

    await screen.findByText('Weekly digest');
    expect(screen.getByTestId('location')).toHaveTextContent('/chill');
    fireEvent.click(screen.getByRole('option', { name: /Open inbox/i }));

    expect(onClose).toHaveBeenCalledTimes(1);
    expect(screen.getByTestId('location')).toHaveTextContent('/home?stage=inbox');
  });

  it('preserves query-selected entity IDs in saved pending active_view when Ask Assistant is triggered from /swarms?open=<id>', () => {
    const onClose = vi.fn();
    render(
      <MemoryRouter initialEntries={['/swarms?open=sw-42']}>
        <StageProvider>
          <ActiveViewProvider>
            <CommandPalette open onClose={onClose} />
            <LocationEcho />
          </ActiveViewProvider>
        </StageProvider>
      </MemoryRouter>,
    );

    const input = screen.getByRole('textbox', { name: /search chats/i });
    fireEvent.change(input, { target: { value: 'why did this worker stall?' } });
    fireEvent.keyDown(input, { key: 'Enter', shiftKey: true });

    expect(onClose).toHaveBeenCalledTimes(1);
    expect(takeChatPendingActiveView()).toEqual({
      hasOverride: true,
      value: expect.objectContaining({
        route: '/swarms',
        stage: { kind: 'swarm', id: 'sw-42' },
      }),
    });
    expect(screen.getByTestId('location')).toHaveTextContent('/home?stage=swarm%3Asw-42');
  });
});
