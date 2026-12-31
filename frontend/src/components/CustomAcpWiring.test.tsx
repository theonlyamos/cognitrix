import { beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import GeneralTab from '@/components/agent/GeneralTab';
import ToolsTab from '@/components/agent/ToolsTab';
import AgentPage from '@/pages/AgentPage';
import ChatModelPicker, { clearChatProviderCache } from '@/components/ChatModelPicker';
import { AssistantSetupDialog, type OnboardingStatus } from '@/components/AssistantSetup';
import { clearCustomAcpLabels, providerLabel } from '@/lib/providers';
import { clearCustomAcpHarnessesCache } from '@/hooks/useCustomAcpHarnesses';
import { clearModelCache } from '@/lib/liveModels';
import { draftFrom, type AgentDraft, type TabProps } from '@/lib/agentDraft';

const { apiGet, apiPost } = vi.hoisted(() => ({
  apiGet: vi.fn(),
  apiPost: vi.fn(),
}));

vi.mock('@/lib/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/api')>()),
  api: { get: apiGet, post: apiPost, put: vi.fn(), delete: vi.fn() },
}));

const CUSTOM_HARNESSES = [
  {
    id: 'kiro',
    provider_key: 'acp:kiro',
    label: 'Kiro CLI',
    command: 'kiro-cli',
    args: ['acp'],
    env_keys: [],
    models: ['kiro-fast'],
    enabled: true,
    installed: true,
  },
  {
    id: 'disabled-cli',
    provider_key: 'acp:disabled-cli',
    label: 'Disabled CLI',
    command: 'disabled-cli',
    args: [],
    env_keys: [],
    models: [],
    enabled: false,
    installed: false,
  },
];

function makeDraft(over: Partial<AgentDraft> = {}): AgentDraft {
  return {
    ...draftFrom({
      id: 'agent-1',
      name: 'Coder',
      description: 'Helps write code',
      system_prompt: 'You are helpful.',
      llm: { provider: 'openai', model: 'gpt-6.2-sol' },
      reviewer: { mode: 'always' },
      tools: [],
    }),
    ...over,
  };
}

function makeTabProps(over: Partial<TabProps> = {}): TabProps {
  return {
    agent: { id: 'agent-1', name: 'Coder', tools: [] } as TabProps['agent'],
    draft: makeDraft(),
    update: vi.fn(),
    overview: null,
    overviewError: null,
    refreshOverview: vi.fn(),
    options: {
      reviewer: { mode: 'always', provider: 'openai', model: 'gpt-6.2-sol', max_allow: 'medium' },
      coding_clis: [],
      default_max_runs_per_day: 20,
    },
    catalog: [],
    goTo: vi.fn(),
    openChat: vi.fn(),
    remove: vi.fn(),
    ...over,
  };
}

describe('Custom ACP harness wiring across GeneralTab, ToolsTab, AgentPage, ChatModelPicker, and AssistantSetup', () => {
  beforeEach(() => {
    apiGet.mockReset();
    apiPost.mockReset();
    clearCustomAcpLabels();
    clearCustomAcpHarnessesCache();
    clearChatProviderCache();
    clearModelCache();
  });

  it('hydrates enabled custom ACP harnesses and labels in GeneralTab without visiting Settings first', async () => {
    apiGet.mockImplementation((url: string) => {
      if (url === '/system/coding-agents/acp/custom') {
        return Promise.resolve({ data: { harnesses: CUSTOM_HARNESSES } });
      }
      return Promise.resolve({ data: { models: [], live: false } });
    });

    const update = vi.fn();
    render(
      <MemoryRouter>
        <GeneralTab {...makeTabProps({ update })} />
      </MemoryRouter>,
    );

    const providerSelect = screen.getByLabelText('Provider');
    const kiroOption = await within(providerSelect).findByRole('option', { name: 'Kiro CLI' });
    expect(kiroOption).toHaveValue('acp:kiro');
    expect(within(providerSelect).queryByRole('option', { name: 'Disabled CLI' })).not.toBeInTheDocument();

    const backupSelect = screen.getByLabelText('Backup model');
    expect(await within(backupSelect).findByRole('option', { name: 'Kiro CLI' })).toHaveValue('acp:kiro');

    fireEvent.change(providerSelect, { target: { value: 'acp:kiro' } });
    expect(update).toHaveBeenCalledWith(expect.objectContaining({
      provider: 'acp:kiro',
      model: 'kiro-fast',
    }));
  });

  it('hydrates enabled custom ACP harnesses and labels in ToolsTab reviewer picker', async () => {
    apiGet.mockImplementation((url: string) => {
      if (url === '/system/coding-agents/acp/custom') {
        return Promise.resolve({ data: { harnesses: CUSTOM_HARNESSES } });
      }
      return Promise.resolve({ data: { models: [], live: false } });
    });

    render(
      <MemoryRouter>
        <ToolsTab {...makeTabProps()} />
      </MemoryRouter>,
    );

    const kiroOption = await screen.findByRole('option', { name: 'Kiro CLI' });
    expect(kiroOption).toHaveValue('acp:kiro');
    expect(screen.queryByRole('option', { name: 'Disabled CLI' })).not.toBeInTheDocument();
  });

  it('hydrates enabled custom ACP harnesses and reactive labels in AgentPage', async () => {
    apiGet.mockImplementation((url: string) => {
      if (url === '/system/coding-agents/acp/custom') {
        return Promise.resolve({ data: { harnesses: CUSTOM_HARNESSES } });
      }
      if (url === '/system/info') {
        return Promise.resolve({ data: { version: '0.7.0', desktop: true, harnesses: ['claude-code'] } });
      }
      if (url === '/agents/agent-1') {
        return Promise.resolve({
          data: {
            id: 'agent-1',
            name: 'Coder',
            description: 'Helps write code',
            system_prompt: 'You are helpful.',
            llm: { provider: 'openai', model: 'gpt-6.2-sol' },
            tools: [],
          },
        });
      }
      if (url === '/tools') return Promise.resolve({ data: [] });
      if (url === '/mcp/servers') return Promise.resolve({ data: { servers: [] } });
      if (url === '/folders/info') return Promise.resolve({ data: { working_folder: '/tmp' } });
      return Promise.resolve({ data: { models: [], live: false } });
    });

    render(
      <MemoryRouter initialEntries={['/agents/agent-1/edit']}>
        <Routes>
          <Route path="/agents/:agentId/edit" element={<AgentPage />} />
        </Routes>
      </MemoryRouter>,
    );

    const kiroOption = await screen.findByRole('option', { name: 'Kiro CLI' });
    expect(kiroOption).toHaveValue('acp:kiro');
    expect(screen.queryByRole('option', { name: 'Disabled CLI' })).not.toBeInTheDocument();
  });

  it('registers custom ACP labels from /providers/chat-options in ChatModelPicker and invalidates cache on clearModelCache', async () => {
    let optionsList = [
      { id: 'openai', default_model: 'gpt-6.2-sol' },
      { id: 'acp:kiro', label: 'Kiro CLI', default_model: 'kiro-fast' },
    ];
    apiGet.mockImplementation((url: string) => {
      if (url === '/providers/chat-options') {
        return Promise.resolve({ data: { providers: optionsList } });
      }
      return Promise.resolve({ data: { models: [], live: false } });
    });

    render(
      <ChatModelPicker
        agentLlm={{ provider: 'openai', model: 'gpt-6.2-sol' }}
        value={null}
        onChange={vi.fn()}
      />,
    );

    fireEvent.click(screen.getByRole('button'));
    expect(await screen.findByRole('tab', { name: 'Kiro CLI' })).toBeInTheDocument();
    expect(providerLabel('acp:kiro')).toBe('Kiro CLI');

    // Close picker, mutate options, call clearModelCache() while closed, then reopen
    fireEvent.keyDown(document, { key: 'Escape' });
    optionsList = [
      { id: 'openai', default_model: 'gpt-6.2-sol' },
      { id: 'acp:nova', label: 'Nova ACP', default_model: 'nova-1' },
    ];
    clearModelCache();

    fireEvent.click(screen.getByRole('button'));
    expect(await screen.findByRole('tab', { name: 'Nova ACP' })).toBeInTheDocument();
    expect(screen.queryByRole('tab', { name: 'Kiro CLI' })).not.toBeInTheDocument();
    expect(providerLabel('acp:nova')).toBe('Nova ACP');
  });

  it('registers and renders custom ACP provider labels from status.providers in AssistantSetup', async () => {
    // Reject /onboarding/engines so legacy form displays status.providers directly
    apiGet.mockRejectedValue(new Error('404'));

    const status: OnboardingStatus = {
      needs_setup: true,
      has_agents: false,
      suggested: { name: 'Assistant', provider: 'openai', model: 'gpt-6.2-sol' },
      providers: [
        { id: 'openai', needs_key: true, has_key: true, default_model: 'gpt-6.2-sol' },
        {
          id: 'acp:kiro',
          label: 'Kiro CLI',
          needs_key: false,
          has_key: false,
          default_model: 'kiro-fast',
          harness: true,
          installed: true,
        },
      ],
    };

    render(
      <MemoryRouter>
        <AssistantSetupDialog status={status} onDone={vi.fn()} />
      </MemoryRouter>,
    );

    expect(await screen.findByRole('option', { name: 'Kiro CLI ✓' })).toBeInTheDocument();
    await waitFor(() => expect(providerLabel('acp:kiro')).toBe('Kiro CLI'));
  });
});
