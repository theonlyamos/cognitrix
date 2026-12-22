import { createElement as h } from 'react';
import { act, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import {
  ACTION_PACING_LEVELS,
  SERVICE_TIERS,
  actionPacingLabel,
  actionPacingShort,
  extractHistoryServiceTiers,
  extractReturnedTier,
  formatReturnedTier,
  normalizeActionPacing,
  normalizeServiceTier,
  serviceTierLabel,
  serviceTierShort,
  supportsServiceTier,
} from '@/lib/speed';
import { draftFrom, payloadFrom, type AgentRecord } from '@/lib/agentDraft';
import { SessionProvider, type ChatMessage } from '@/context/SessionContext';
import AgentDetail from '@/pages/AgentDetail';
import AgentPage from '@/pages/AgentPage';
import Home from '@/pages/Home';
import { clearModelCache } from '@/lib/liveModels';

const harness = vi.hoisted(() => ({
  resources: new Map<string, { data?: unknown; loading?: boolean; error?: string | null }>(),
  emptyList: [] as unknown[],
  refetch: vi.fn(),
  setData: vi.fn(),
  onMessage: null as null | ((event: Record<string, unknown>) => void),
  apiGet: vi.fn(),
  apiPost: vi.fn(),
  apiPut: vi.fn(),
  apiPatch: vi.fn(),
  apiDelete: vi.fn(),
}));

vi.mock('@/hooks/useResource', () => ({
  useResource: (path: string | null) => {
    const state = path ? harness.resources.get(path) : undefined;
    return {
      data: state?.data ?? (path?.startsWith('/sessions/agents/') ? harness.emptyList : undefined),
      loading: state?.loading ?? false,
      error: state?.error ?? null,
      loadedPath: path,
      refetch: harness.refetch,
      setData: harness.setData,
    };
  },
}));

vi.mock('@/lib/api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/lib/api')>();
  return {
    ...actual,
    api: {
      get: harness.apiGet,
      post: harness.apiPost,
      put: harness.apiPut,
      patch: harness.apiPatch,
      delete: harness.apiDelete,
    },
  };
});

vi.mock('@/hooks/useSSE', () => ({
  useSSE: ({ onMessage }: { onMessage: (event: Record<string, unknown>) => void }) => {
    harness.onMessage = onMessage;
    return { isConnected: true, error: null, reconnect: vi.fn(), streamId: 'stream-1' };
  },
}));

vi.mock('@/components/MarkdownMessage', () => ({
  default: ({ content }: { content: string }) => h('div', null, content),
}));

describe('speed helpers (lib/speed.ts)', () => {
  it('defines expected SERVICE_TIERS and ACTION_PACING_LEVELS', () => {
    expect(SERVICE_TIERS.map((t) => t.value)).toEqual(['standard', 'fast', 'ultrafast']);
    expect(ACTION_PACING_LEVELS.map((p) => p.value)).toEqual(['deliberate', 'balanced', 'fast']);
    expect(serviceTierLabel('fast')).toBe('Fast');
    expect(serviceTierShort('ultrafast')).toBe('Ultra');
    expect(actionPacingLabel('deliberate')).toBe('Deliberate');
    expect(actionPacingShort('balanced')).toBe('Bal');
  });

  it('detects supporting providers for service_tier', () => {
    expect(supportsServiceTier('openai')).toBe(true);
    expect(supportsServiceTier('OPENAI')).toBe(true);
    expect(supportsServiceTier('anthropic')).toBe(true);

    expect(supportsServiceTier('chatgpt')).toBe(false);
    expect(supportsServiceTier('groq')).toBe(false);
    expect(supportsServiceTier('ollama')).toBe(false);
    expect(supportsServiceTier('vertex')).toBe(false);
    expect(supportsServiceTier('google')).toBe(false);
    expect(supportsServiceTier('bedrock')).toBe(false);
    expect(supportsServiceTier('claude-code')).toBe(false);
    expect(supportsServiceTier('')).toBe(false);
    expect(supportsServiceTier(null)).toBe(false);
  });

  it('normalizes service_tier and action_pacing inputs', () => {
    expect(normalizeServiceTier(' FAST ')).toBe('fast');
    expect(normalizeServiceTier('ultrafast')).toBe('ultrafast');
    expect(normalizeServiceTier('invalid')).toBe('');
    expect(normalizeServiceTier(42)).toBe('');

    expect(normalizeActionPacing(' Deliberate ')).toBe('deliberate');
    expect(normalizeActionPacing('balanced')).toBe('balanced');
    expect(normalizeActionPacing('turbo')).toBe('');
    expect(normalizeActionPacing(null)).toBe('');
  });

  it('formats non-default returned tiers and suppresses default/standard tiers', () => {
    expect(formatReturnedTier(null)).toBeNull();
    expect(formatReturnedTier(undefined)).toBeNull();
    expect(formatReturnedTier('')).toBeNull();
    expect(formatReturnedTier('default')).toBeNull();
    expect(formatReturnedTier('standard')).toBeNull();
    expect(formatReturnedTier('standard_only')).toBeNull();
    expect(formatReturnedTier('auto')).toBeNull();
    expect(formatReturnedTier('on_demand')).toBeNull();

    expect(formatReturnedTier('priority')).toBe('Priority');
    expect(formatReturnedTier('PRIORITY')).toBe('Priority');
    expect(formatReturnedTier('fast')).toBe('Fast');
    expect(formatReturnedTier('ultrafast')).toBe('Ultrafast');
    expect(formatReturnedTier('flex')).toBe('Flex');
    expect(formatReturnedTier('scale')).toBe('Scale');
    expect(formatReturnedTier('performance')).toBe('Performance');
    expect(formatReturnedTier('custom_tier')).toBe('Custom tier');
  });

  it('extracts returned service_tier from events and saved history', () => {
    expect(extractReturnedTier({ service_tier: 'priority' })).toBe('priority');
    expect(extractReturnedTier({ timing: { service_tier: 'flex' } })).toBe('flex');
    expect(extractReturnedTier({ usage: { service_tier: 'fast' } })).toBe('fast');
    expect(extractReturnedTier({ timing: {} })).toBeNull();

    const raw = [
      { role: 'user', type: 'text', content: 'One' },
      { role: 'assistant', type: 'text', content: 'Answer 1' },
      { role: 'system', type: 'turn_timing', service_tier: 'priority' },
      { role: 'user', type: 'text', content: 'Two' },
      { role: 'assistant', type: 'text', content: 'Answer 2' },
      { role: 'system', type: 'turn_timing', timing: { service_tier: 'flex' } },
    ];
    const msgs: ChatMessage[] = [
      { id: 'm1', role: 'user', content: 'One' },
      { id: 'm2', role: 'assistant', content: 'Answer 1' },
      { id: 'm3', role: 'user', content: 'Two' },
      { id: 'm4', role: 'assistant', content: 'Answer 2' },
    ];
    expect(extractHistoryServiceTiers(raw, msgs)).toEqual({
      m2: 'priority',
      m4: 'flex',
    });
  });

  it('round-trips service_tier in agentDraft while preserving fast_mode compatibility', () => {
    const record: AgentRecord = {
      id: 'a1',
      name: 'Fast Bot',
      system_prompt: 'Be quick.',
      llm: { provider: 'openai', model: 'gpt-6.2-sol', service_tier: 'fast', fast_mode: false },
      tools: [],
    };
    const draft = draftFrom(record);
    expect(draft.serviceTier).toBe('fast');
    const payload = payloadFrom('a1', draft, [], []) as { llm: Record<string, unknown> };
    expect(payload.llm.service_tier).toBe('fast');
    expect(payload.llm.fast_mode).toBe(false);

    // Unsupported provider drops service_tier cleanly, while CLI harness preserves fast_mode.
    const cliPayload = payloadFrom('a1', { ...draft, provider: 'codex', fastMode: true }, [], []) as { llm: Record<string, unknown> };
    expect(cliPayload.llm.service_tier).toBe('');
    expect(cliPayload.llm.fast_mode).toBe(true);
  });
});

describe('Speed & pacing UI integration', () => {
  beforeEach(() => {
    clearModelCache();
    harness.resources.clear();
    harness.onMessage = null;
    harness.apiGet.mockReset().mockResolvedValue({ data: [] });
    harness.apiPost.mockReset().mockResolvedValue({ data: { id: 'agent-1' } });
    harness.apiPut.mockReset().mockResolvedValue({ data: {} });
    harness.apiPatch.mockReset().mockResolvedValue({ data: {} });
    harness.apiDelete.mockReset().mockResolvedValue({ data: {} });
    localStorage.clear();
    Element.prototype.scrollTo = vi.fn();
    Element.prototype.scrollIntoView = vi.fn();
    vi.stubGlobal('IntersectionObserver', class {
      observe() {}
      unobserve() {}
      disconnect() {}
      takeRecords() { return []; }
    });
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it('shows service_tier picker in AgentDetail for supporting providers and saves it', async () => {
    harness.resources.set('/agents/agent-1', {
      data: {
        id: 'agent-1',
        name: 'OpenAI Agent',
        system_prompt: 'Be fast.',
        llm: { provider: 'openai', model: 'gpt-6.2-sol', service_tier: 'standard' },
        tools: [],
      },
    });
    harness.resources.set('/agents/agent-1/overview', {
      data: {
        stats: { chats_week: 0, running_chats: 0, task_runs_week: 0, failed_runs_week: 0, pending_approvals: 0 },
        recent_chats: [],
        tasks: [],
        approvals: [],
        teams: [],
      },
    });
    harness.resources.set('/agents/options', {
      data: { reviewer: { mode: 'off', provider: '', model: '', max_allow: 'medium' }, coding_clis: [], default_max_runs_per_day: 24 },
    });
    harness.resources.set('/tools', { data: [] });

    render(
      h(
        MemoryRouter,
        { initialEntries: ['/agents/agent-1/general'], future: { v7_relativeSplatPath: true, v7_startTransition: true } },
        h(
          Routes,
          null,
          h(Route, { path: '/agents/:agentId/:tab', element: h(AgentDetail) }),
        ),
      ),
    );

    const speedSelect = screen.getByLabelText('Speed tier');
    expect(speedSelect).toHaveValue('standard');
    // Speed tier lives inside the Model card alongside Reasoning (not above Identity).
    const modelHeading = screen.getByRole('heading', { name: 'Model' });
    const modelCard = modelHeading.closest('section') ?? modelHeading.parentElement?.parentElement;
    expect(modelCard).toContainElement(speedSelect);
    expect(modelCard).toContainElement(screen.getByLabelText(/^Reasoning/i));

    await userEvent.selectOptions(speedSelect, 'ultrafast');
    await userEvent.click(screen.getByRole('button', { name: 'Save changes' }));

    await waitFor(() => expect(harness.apiPost).toHaveBeenCalledWith(
      '/agents',
      expect.objectContaining({
        llm: expect.objectContaining({ provider: 'openai', service_tier: 'ultrafast' }),
      }),
    ));

    // Switching to an unsupported provider hides the Speed tier picker and resets service_tier to ''.
    await userEvent.selectOptions(screen.getByLabelText('Provider'), 'ollama');
    expect(screen.queryByLabelText('Speed tier')).not.toBeInTheDocument();
  });

  it('shows service_tier picker in AgentPage and submits it on agent creation (and clears for unsupported providers)', async () => {
    harness.resources.set('/tools', { data: [] });
    harness.resources.set('/agents', { data: [] });

    const { unmount } = render(
      h(
        MemoryRouter,
        { initialEntries: ['/agents/new'], future: { v7_relativeSplatPath: true, v7_startTransition: true } },
        h(
          Routes,
          null,
          h(Route, { path: '/agents/new', element: h(AgentPage) }),
          h(Route, { path: '/agents/:agentId', element: h('div', null, 'Created') }),
        ),
      ),
    );

    await userEvent.type(screen.getByPlaceholderText('Research Assistant'), 'Turbo Helper');
    await userEvent.type(screen.getByLabelText('What is it for?'), 'Fast responses.');
    await userEvent.click(screen.getByRole('button', { name: 'Change model' }));
    await userEvent.selectOptions(screen.getByLabelText(/Provider/i), 'openai');

    const speedSelect = screen.getByLabelText('Speed tier');
    await userEvent.selectOptions(speedSelect, 'fast');
    await userEvent.click(screen.getByRole('button', { name: /Create agent/ }));

    await waitFor(() => expect(harness.apiPost).toHaveBeenCalledWith(
      '/agents',
      expect.objectContaining({
        llm: expect.objectContaining({ provider: 'openai', service_tier: 'fast' }),
      }),
    ));

    unmount();
    harness.apiPost.mockClear();

    render(
      h(
        MemoryRouter,
        { initialEntries: ['/agents/new'], future: { v7_relativeSplatPath: true, v7_startTransition: true } },
        h(
          Routes,
          null,
          h(Route, { path: '/agents/new', element: h(AgentPage) }),
          h(Route, { path: '/agents/:agentId', element: h('div', null, 'Created') }),
        ),
      ),
    );

    await userEvent.type(screen.getByPlaceholderText('Research Assistant'), 'Local Helper');
    await userEvent.type(screen.getByLabelText('What is it for?'), 'Runs locally.');
    await userEvent.click(screen.getByRole('button', { name: 'Change model' }));
    await userEvent.selectOptions(screen.getByLabelText(/Provider/i), 'ollama');
    expect(screen.queryByLabelText('Speed tier')).not.toBeInTheDocument();
    await userEvent.click(screen.getByRole('button', { name: /Create agent/ }));

    await waitFor(() => expect(harness.apiPost).toHaveBeenCalledWith(
      '/agents',
      expect.objectContaining({
        llm: expect.objectContaining({ provider: 'ollama', service_tier: '' }),
      }),
    ));
  });

  it('sends per-turn service_tier and action_pacing from Home composer, supports keyboard nav, highlights explicit standard/balanced, and renders returned tier badge', async () => {
    const chats = [{ id: 'c1', title: 'Speed chat', message_count: 2, kind: 'agent', agent_id: 'agent-1', team_id: null }];
    harness.resources.set('/agents', {
      data: [{ id: 'agent-1', name: 'OpenAI Agent', llm: { provider: 'openai', model: 'gpt-6.2-sol' } }],
    });
    harness.resources.set('/sessions/agents/agent-1?exclude_tasks=true', { data: chats });
    harness.resources.set('/sessions/chats', { data: chats });
    harness.apiGet.mockImplementation(async (path: string) => {
      if (path === '/sessions/c1/chat') {
        return {
          data: [
            { role: 'user', type: 'text', content: 'Previous' },
            { role: 'assistant', type: 'text', content: 'Prior answer' },
            { role: 'system', type: 'turn_timing', service_tier: 'default' },
          ],
        };
      }
      if (path === '/sessions/c1/model') return { data: { chat_model: {} } };
      return { data: [] };
    });
    localStorage.setItem('selectedAgentId', 'agent-1');
    localStorage.setItem('chatSession:agent-1', 'c1');

    // Warm the lazy MarkdownMessage module before mounting Home so Suspense doesn't swap mid-assertion.
    await import('@/components/MarkdownMessage');

    render(
      h(
        MemoryRouter,
        { initialEntries: ['/home?chat=c1'], future: { v7_relativeSplatPath: true, v7_startTransition: true } },
        h(SessionProvider, null, h(Home)),
      ),
    );

    await waitFor(() => expect(screen.getByText('Prior answer')).toBeInTheDocument(), { timeout: 5000 });
    // Default tier does not render a badge.
    expect(screen.queryByTestId('service-tier-badge')).not.toBeInTheDocument();

    // Keyboard navigation, aria-controls, phone-safe bottom-sheet classes, and Escape focus return.
    const speedTrigger = screen.getByTestId('speed-dial');
    await userEvent.click(speedTrigger);
    const listbox = screen.getByRole('listbox', { name: 'Model speed' });
    expect(speedTrigger).toHaveAttribute('aria-controls', listbox.id);
    expect(listbox.className).toContain('fixed');
    expect(listbox.className).toContain('inset-x-0');
    expect(listbox.className).toContain('bottom-0');

    const options = screen.getAllByRole('option');
    expect(document.activeElement).toBe(options[0]);
    await userEvent.keyboard('{ArrowDown}');
    expect(document.activeElement).toBe(options[1]);
    await userEvent.keyboard('{End}');
    expect(document.activeElement).toBe(options[options.length - 1]);
    await userEvent.keyboard('{Home}');
    expect(document.activeElement).toBe(options[0]);
    await userEvent.keyboard('{ArrowUp}');
    expect(document.activeElement).toBe(options[options.length - 1]);
    await userEvent.keyboard('{Escape}');
    expect(screen.queryByRole('listbox', { name: 'Model speed' })).not.toBeInTheDocument();
    expect(document.activeElement).toBe(speedTrigger);

    // Explicit Standard / Balanced overrides still highlight their dials.
    await userEvent.click(speedTrigger);
    await userEvent.click(screen.getByRole('option', { name: /^Standard\b/i }));
    expect(speedTrigger.className).toContain('bg-accent/10');

    const pacingTrigger = screen.getByTestId('pacing-dial');
    await userEvent.click(pacingTrigger);
    await userEvent.click(screen.getByRole('option', { name: /^Balanced\b/i }));
    expect(pacingTrigger.className).toContain('bg-accent/10');

    // Pick Fast speed and Fast action pacing from the composer dials.
    await userEvent.click(speedTrigger);
    await userEvent.click(screen.getByRole('option', { name: /^Fast\b/i }));

    await userEvent.click(pacingTrigger);
    await userEvent.click(screen.getByRole('option', { name: /^Fast\b/i }));

    await userEvent.type(screen.getByRole('combobox', { name: 'Message the agent' }), 'Go quickly');
    await userEvent.click(screen.getByRole('button', { name: 'Send' }));

    await waitFor(() => expect(harness.apiPost).toHaveBeenCalledWith(
      '/agents/chat',
      expect.objectContaining({
        message: 'Go quickly',
        service_tier: 'fast',
        action_pacing: 'fast',
      }),
    ), { timeout: 5000 });

    // Returned non-default service_tier surfaces as a subtle badge on the assistant turn.
    act(() => {
      harness.onMessage!({ type: 'generate', session_id: 'c1', content: 'Priority reply!' });
      harness.onMessage!({ type: 'turn_complete', session_id: 'c1', service_tier: 'priority' });
    });

    const badge = await screen.findByTestId('service-tier-badge', {}, { timeout: 5000 });
    expect(badge).toHaveTextContent('Priority');
  });
});
