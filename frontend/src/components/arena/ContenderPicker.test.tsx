import { useState } from 'react';
import { act, cleanup, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import ContenderPicker from '@/components/arena/ContenderPicker';
import { defaultContenders, type ArenaOptions, type ContenderPick } from '@/lib/arena';
import {
  MODELS_CHANGED_EVENT,
  UPDATING_POLL_MS,
  clearModelCache,
  fetchProviderModels,
  listKey,
  type LiveModels,
} from '@/lib/liveModels';

const apiGet = vi.hoisted(() => vi.fn());
vi.mock('@/lib/api', () => ({ api: { get: apiGet } }));

function PickerHarness({
  options,
  initial,
}: {
  options: ArenaOptions;
  initial: ContenderPick[];
}) {
  const [value, setValue] = useState<ContenderPick[]>(initial);
  return <ContenderPicker options={options} value={value} onChange={setValue} />;
}

const BASE_OPTIONS: ArenaOptions = {
  agents: [{ id: 'a1', name: 'Assistant', provider: 'claude-code', model: 'claude-opus-5-6', cli: true, main: true }],
  models: [
    { id: 'openai/gpt-6.2-sol', label: 'GPT-6.2 Sol', detail: 'OpenAI' },
  ],
  clis: [],
  main_agent_id: 'a1',
  commands: false,
  categories: ['general', 'code'],
};

describe('ContenderPicker', () => {
  beforeEach(() => {
    clearModelCache();
    apiGet.mockReset();
  });

  afterEach(() => {
    cleanup();
    clearModelCache();
    vi.useRealTimers();
    vi.restoreAllMocks();
  });

  it('fetches live models for every available harness including custom acp:* harnesses with empty static models', async () => {
    const liveResponses: Record<string, LiveModels> = {
      '/providers/claude-code/models': {
        models: ['claude-opus-5-6', 'claude-sonnet-5-6', 'claude-opus-live-extra'],
        live: true,
      },
      '/providers/codex/models': {
        models: ['gpt-6.3-astra', 'gpt-6.4-codex-live'],
        live: true,
      },
      '/providers/antigravity-cli/models': {
        models: ['gemini-4-neon-high', 'gemini-4-hydrogen-xhigh'],
        live: true,
      },
      '/providers/opencode/models': {
        models: ['openai/gpt-6.2-sol', 'openrouter/deepseek-v4.1-flash'],
        live: true,
      },
      '/providers/copilot-cli/models': {
        models: ['auto', 'gpt-6.2-sol', 'claude-sonnet-5.6-copilot'],
        live: true,
      },
      '/providers/acp%3Amy-agent/models': {
        models: ['acp-fast', 'acp-deep'],
        live: true,
      },
    };
    apiGet.mockImplementation(async (path: string) => {
      const data = liveResponses[path];
      if (!data) throw new Error(`Unexpected GET ${path}`);
      return { data };
    });

    const options: ArenaOptions = {
      ...BASE_OPTIONS,
      clis: [
        { provider: 'claude-code', label: 'Claude Code', models: ['claude-opus-5-6'], available: true, why: '' },
        { provider: 'codex', label: 'Codex', models: ['gpt-6.3-astra'], available: true, why: '' },
        { provider: 'antigravity-cli', label: 'Antigravity CLI', models: ['gemini-3.8-flash-medium'], available: true, why: '' },
        { provider: 'opencode', label: 'OpenCode', models: ['openai/gpt-6.2-sol'], available: true, why: '' },
        { provider: 'copilot-cli', label: 'GitHub Copilot CLI', models: ['auto'], available: true, why: '' },
        { provider: 'acp:my-agent', label: 'My ACP Agent', models: [], available: true, why: '' },
      ],
    };

    render(
      <PickerHarness
        options={options}
        initial={[
          { agent_id: '', model: 'claude-code/claude-opus-5-6' },
          { agent_id: '', model: 'codex/gpt-6.3-astra' },
        ]}
      />,
    );

    const firstSelect = screen.getByRole('combobox', { name: 'Contender 1 model' });
    await waitFor(() => {
      expect(within(firstSelect).getByRole('option', { name: 'My ACP Agent · acp-deep' })).toBeInTheDocument();
    });

    for (const path of Object.keys(liveResponses)) {
      expect(apiGet).toHaveBeenCalledWith(path);
    }

    expect(within(firstSelect).getByRole('group', { name: 'Claude Code' })).toBeInTheDocument();
    expect(within(firstSelect).getByRole('option', { name: 'Claude Code · claude-opus-live-extra' })).toHaveValue('claude-code/claude-opus-live-extra');
    expect(within(firstSelect).getByRole('group', { name: 'Codex' })).toBeInTheDocument();
    expect(within(firstSelect).getByRole('option', { name: 'Codex · gpt-6.4-codex-live' })).toHaveValue('codex/gpt-6.4-codex-live');
    expect(within(firstSelect).getByRole('group', { name: 'Antigravity CLI' })).toBeInTheDocument();
    expect(within(firstSelect).getByRole('option', { name: 'Antigravity CLI · gemini-4-hydrogen-xhigh' })).toHaveValue('antigravity-cli/gemini-4-hydrogen-xhigh');
    expect(within(firstSelect).getByRole('group', { name: 'OpenCode' })).toBeInTheDocument();
    expect(within(firstSelect).getByRole('option', { name: 'OpenCode · openrouter/deepseek-v4.1-flash' })).toHaveValue('opencode/openrouter/deepseek-v4.1-flash');
    expect(within(firstSelect).getByRole('group', { name: 'GitHub Copilot CLI' })).toBeInTheDocument();
    expect(within(firstSelect).getByRole('option', { name: 'GitHub Copilot CLI · claude-sonnet-5.6-copilot' })).toHaveValue('copilot-cli/claude-sonnet-5.6-copilot');
    expect(within(firstSelect).getByRole('group', { name: 'My ACP Agent' })).toBeInTheDocument();
    expect(within(firstSelect).getByRole('option', { name: 'My ACP Agent · acp-fast' })).toHaveValue('acp:my-agent/acp-fast');
  });

  it('does not fetch live models for unavailable harnesses and renders their options disabled', async () => {
    apiGet.mockResolvedValue({
      data: { models: ['claude-opus-5-6', 'claude-live-1'], live: true },
    });

    const options: ArenaOptions = {
      ...BASE_OPTIONS,
      clis: [
        { provider: 'claude-code', label: 'Claude Code', models: ['claude-opus-5-6'], available: true, why: '' },
        { provider: 'codex', label: 'Codex', models: ['gpt-6.3-astra'], available: false, why: 'Not signed in' },
      ],
    };

    render(
      <PickerHarness
        options={options}
        initial={[
          { agent_id: '', model: 'claude-code/claude-opus-5-6' },
          { agent_id: '', model: 'openai/gpt-6.2-sol' },
        ]}
      />,
    );

    const firstSelect = screen.getByRole('combobox', { name: 'Contender 1 model' });
    await waitFor(() => {
      expect(within(firstSelect).getByRole('option', { name: 'Claude Code · claude-live-1' })).toBeInTheDocument();
    });

    expect(apiGet).toHaveBeenCalledTimes(1);
    expect(apiGet).toHaveBeenCalledWith('/providers/claude-code/models');
    expect(apiGet).not.toHaveBeenCalledWith('/providers/codex/models');

    const codexOpt = within(firstSelect).getByRole('option', { name: 'Codex · gpt-6.3-astra' });
    expect(codexOpt).toBeDisabled();
    expect(codexOpt).toHaveAttribute('title', 'Not signed in');
  });

  it('makes zero provider model requests when options.clis is empty', () => {
    render(
      <PickerHarness
        options={{ ...BASE_OPTIONS, clis: [] }}
        initial={[
          { agent_id: '', model: 'openai/gpt-6.2-sol' },
          { agent_id: '', model: '' },
        ]}
      />,
    );
    expect(apiGet).not.toHaveBeenCalled();
  });

  it('respects retired and complete live lists while keeping the currently selected model on that contender', async () => {
    apiGet.mockResolvedValue({
      data: {
        models: ['claude-opus-5-6', 'claude-brand-new'],
        retired: { 'claude-fable-5-2': '2026-10-01' },
        complete: true,
        live: true,
      },
    });

    const options: ArenaOptions = {
      ...BASE_OPTIONS,
      clis: [
        {
          provider: 'claude-code',
          label: 'Claude Code',
          models: ['claude-opus-5-6', 'claude-sonnet-5-6', 'claude-haiku-5-5', 'claude-fable-5-2'],
          available: true,
          why: '',
        },
      ],
    };

    render(
      <PickerHarness
        options={options}
        initial={[
          { agent_id: '', model: 'claude-code/claude-haiku-5-5' },
          { agent_id: '', model: 'openai/gpt-6.2-sol' },
        ]}
      />,
    );

    const firstSelect = screen.getByRole('combobox', { name: 'Contender 1 model' });
    const secondSelect = screen.getByRole('combobox', { name: 'Contender 2 model' });

    await waitFor(() => {
      expect(within(firstSelect).getByRole('option', { name: 'Claude Code · claude-brand-new' })).toBeInTheDocument();
    });

    // Contender 1 keeps its selected model even though complete: true omitted it,
    // while hiding retired/unlisted models.
    expect(firstSelect).toHaveValue('claude-code/claude-haiku-5-5');
    expect(within(firstSelect).getByRole('option', { name: 'Claude Code · claude-haiku-5-5' })).toBeInTheDocument();
    expect(within(firstSelect).getByRole('option', { name: 'Claude Code · claude-opus-5-6' })).toBeInTheDocument();
    expect(within(firstSelect).queryByRole('option', { name: 'Claude Code · claude-sonnet-5-6' })).not.toBeInTheDocument();
    expect(within(firstSelect).queryByRole('option', { name: 'Claude Code · claude-fable-5-2' })).not.toBeInTheDocument();

    // Contender 2 has a different selection, so claude-haiku-5-5 is excluded there.
    expect(within(secondSelect).queryByRole('option', { name: 'Claude Code · claude-haiku-5-5' })).not.toBeInTheDocument();
    expect(within(secondSelect).queryByRole('option', { name: 'Claude Code · claude-fable-5-2' })).not.toBeInTheDocument();
    expect(within(secondSelect).getByRole('option', { name: 'Claude Code · claude-brand-new' })).toBeInTheDocument();
  });

  it('polls while updating is true until the live list settles', async () => {
    vi.useFakeTimers();
    apiGet
      .mockResolvedValueOnce({
        data: { models: ['claude-opus-5-6'], live: true, updating: true },
      })
      .mockResolvedValueOnce({
        data: { models: ['claude-opus-5-6', 'claude-settled-model'], live: true, updating: false },
      });

    const options: ArenaOptions = {
      ...BASE_OPTIONS,
      clis: [
        { provider: 'claude-code', label: 'Claude Code', models: ['claude-opus-5-6'], available: true, why: '' },
      ],
    };

    render(
      <PickerHarness
        options={options}
        initial={[
          { agent_id: '', model: 'claude-code/claude-opus-5-6' },
          { agent_id: '', model: 'openai/gpt-6.2-sol' },
        ]}
      />,
    );

    const firstSelect = screen.getByRole('combobox', { name: 'Contender 1 model' });
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(apiGet).toHaveBeenCalledTimes(1);
    expect(within(firstSelect).queryByRole('option', { name: 'Claude Code · claude-settled-model' })).not.toBeInTheDocument();

    await act(async () => {
      await vi.advanceTimersByTimeAsync(UPDATING_POLL_MS);
    });

    expect(apiGet).toHaveBeenCalledTimes(2);
    expect(within(firstSelect).getByRole('option', { name: 'Claude Code · claude-settled-model' })).toBeInTheDocument();

    // No further polling once settled.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(UPDATING_POLL_MS * 3);
    });
    expect(apiGet).toHaveBeenCalledTimes(2);
  });

  it('refetches when MODELS_CHANGED_EVENT fires for a matching provider or wildcard', async () => {
    apiGet
      .mockResolvedValueOnce({ data: { models: ['claude-opus-5-6'], live: true } })
      .mockResolvedValueOnce({ data: { models: ['claude-opus-5-6', 'claude-after-event'], live: true } });

    const options: ArenaOptions = {
      ...BASE_OPTIONS,
      clis: [
        { provider: 'claude-code', label: 'Claude Code', models: ['claude-opus-5-6'], available: true, why: '' },
      ],
    };

    render(
      <PickerHarness
        options={options}
        initial={[
          { agent_id: '', model: 'claude-code/claude-opus-5-6' },
          { agent_id: '', model: 'openai/gpt-6.2-sol' },
        ]}
      />,
    );

    const firstSelect = screen.getByRole('combobox', { name: 'Contender 1 model' });
    await waitFor(() => expect(apiGet).toHaveBeenCalledTimes(1));

    // Unrelated provider event should not trigger a fetch.
    act(() => {
      window.dispatchEvent(new CustomEvent(MODELS_CHANGED_EVENT, { detail: { key: listKey('codex') } }));
    });
    expect(apiGet).toHaveBeenCalledTimes(1);

    // Wildcard reset (clearModelCache) triggers a refetch.
    act(() => {
      clearModelCache();
    });
    await waitFor(() => {
      expect(within(firstSelect).getByRole('option', { name: 'Claude Code · claude-after-event' })).toBeInTheDocument();
    });
    expect(apiGet).toHaveBeenCalledTimes(2);
  });

  it('omits empty Models optgroup, groups each harness separately, and renders fallback option for unrecognized prefilled pick.model', async () => {
    apiGet.mockResolvedValue({
      data: { models: ['claude-opus-5-6'], live: true },
    });

    const options: ArenaOptions = {
      ...BASE_OPTIONS,
      models: [],
      clis: [
        { provider: 'claude-code', label: 'Claude Code', models: ['claude-opus-5-6'], available: true, why: '' },
        { provider: 'codex', label: 'Codex', models: ['gpt-6.3-astra'], available: false, why: 'Not installed' },
      ],
    };

    render(
      <PickerHarness
        options={options}
        initial={[
          { agent_id: '', model: 'custom-provider/rematch-model-v1' },
          { agent_id: '', model: 'claude-code/claude-opus-5-6' },
        ]}
      />,
    );

    const firstSelect = screen.getByRole('combobox', { name: 'Contender 1 model' });
    const secondSelect = screen.getByRole('combobox', { name: 'Contender 2 model' });
    await waitFor(() => expect(apiGet).toHaveBeenCalledWith('/providers/claude-code/models'));

    // Empty "Models" optgroup must not render.
    expect(within(firstSelect).queryByRole('group', { name: 'Models' })).not.toBeInTheDocument();
    // Each harness has its own optgroup (no flat "Coding agent CLIs" group).
    expect(within(firstSelect).queryByRole('group', { name: 'Coding agent CLIs' })).not.toBeInTheDocument();
    expect(within(firstSelect).getByRole('group', { name: 'Claude Code' })).toBeInTheDocument();
    expect(within(firstSelect).getByRole('group', { name: 'Codex' })).toBeInTheDocument();

    // Unrecognized prefilled pick.model keeps its fallback option and remains selected.
    expect(firstSelect).toHaveValue('custom-provider/rematch-model-v1');
    expect(within(firstSelect).getByRole('option', { name: 'custom-provider/rematch-model-v1' })).toHaveValue(
      'custom-provider/rematch-model-v1',
    );
    expect(secondSelect).toHaveValue('claude-code/claude-opus-5-6');
  });

  it('defaultContenders picks two distinct available harness models in harness-only mode', () => {
    const options: ArenaOptions = {
      agents: [{ id: 'a1', name: 'Assistant', provider: 'claude-code', model: 'claude-opus-5-6', cli: true, main: true }],
      models: [],
      clis: [
        { provider: 'claude-code', label: 'Claude Code', models: ['claude-opus-5-6', 'claude-sonnet-5-6'], available: true, why: '' },
        { provider: 'codex', label: 'Codex', models: ['gpt-6.3-astra'], available: true, why: '' },
      ],
      main_agent_id: 'a1',
      commands: false,
      categories: ['general'],
    };

    expect(defaultContenders(options)).toEqual([
      { agent_id: '', model: 'claude-code/claude-opus-5-6' },
      { agent_id: '', model: 'codex/gpt-6.3-astra' },
    ]);
  });

  it('does not resurrect backend-filtered retired models before live fetch finishes or on failure', async () => {
    let resolveFetch: (v: { data: LiveModels }) => void = () => {};
    apiGet.mockImplementation(() => new Promise((resolve) => { resolveFetch = resolve; }));

    // Backend already stripped retired/unlisted models (e.g. claude-fable-5-2, claude-haiku-5-5)
    // from cli.models. ContenderPicker must NOT pull them back from static MODELS['claude-code'].
    const options: ArenaOptions = {
      ...BASE_OPTIONS,
      clis: [
        { provider: 'claude-code', label: 'Claude Code', models: ['claude-opus-5-6'], available: true, why: '' },
        { provider: 'codex', label: 'Codex', models: ['gpt-6.3-astra'], available: false, why: 'Not signed in' },
      ],
    };

    render(
      <PickerHarness
        options={options}
        initial={[
          { agent_id: '', model: 'claude-code/claude-opus-5-6' },
          { agent_id: '', model: 'openai/gpt-6.2-sol' },
        ]}
      />,
    );

    const firstSelect = screen.getByRole('combobox', { name: 'Contender 1 model' });
    expect(within(firstSelect).queryByRole('option', { name: 'Claude Code · claude-fable-5-2' })).not.toBeInTheDocument();
    expect(within(firstSelect).queryByRole('option', { name: 'Claude Code · claude-haiku-5-5' })).not.toBeInTheDocument();
    expect(within(firstSelect).queryByRole('option', { name: 'Codex · gpt-5.5' })).not.toBeInTheDocument();

    resolveFetch({ data: { models: [], live: false, failed: true } });
    await waitFor(() => expect(apiGet).toHaveBeenCalledTimes(1));
    expect(within(firstSelect).queryByRole('option', { name: 'Claude Code · claude-fable-5-2' })).not.toBeInTheDocument();
    expect(within(firstSelect).getByRole('option', { name: 'Claude Code · claude-opus-5-6' })).toBeInTheDocument();
  });

  it('keeps visible agents saved harness models even when live fetch returns complete: true', async () => {
    apiGet.mockResolvedValue({
      data: { models: ['gpt-6.3-astra'], complete: true, live: true },
    });

    const options: ArenaOptions = {
      ...BASE_OPTIONS,
      agents: [
        { id: 'a1', name: 'Coder', provider: 'codex', model: 'gpt-saved-custom', cli: true, main: true },
      ],
      clis: [
        {
          provider: 'codex',
          label: 'Codex',
          models: ['gpt-6.3-astra', 'gpt-unlisted-other', 'gpt-saved-custom'],
          available: true,
          why: '',
        },
      ],
    };

    render(
      <PickerHarness
        options={options}
        initial={[
          { agent_id: '', model: 'openai/gpt-6.2-sol' },
          { agent_id: '', model: 'codex/gpt-6.3-astra' },
        ]}
      />,
    );

    const firstSelect = screen.getByRole('combobox', { name: 'Contender 1 model' });
    await waitFor(() => {
      expect(within(firstSelect).queryByRole('option', { name: 'Codex · gpt-unlisted-other' })).not.toBeInTheDocument();
    });
    expect(within(firstSelect).getByRole('option', { name: 'Codex · gpt-saved-custom' })).toBeInTheDocument();
  });

  it('renders backend cli.names and live.names display names and disambiguates duplicate names', async () => {
    apiGet.mockImplementation(async (path: string) => {
      if (path === '/providers/antigravity-cli/models') {
        return {
          data: {
            models: ['gemini-4-neon-high', 'gemini-4-carbon-high'],
            names: {
              'gemini-4-neon-high': 'Gemini 4 Neon Live',
              'gemini-4-carbon-high': 'Gemini 4 Carbon (High)',
            },
            live: true,
          },
        };
      }
      if (path === '/providers/opencode/models') {
        return {
          data: {
            models: ['openai/gpt-5.5', 'github-copilot/gpt-5.5'],
            names: {
              'openai/gpt-5.5': 'GPT-5.5',
              'github-copilot/gpt-5.5': 'GPT-5.5',
            },
            live: true,
          },
        };
      }
      throw new Error(`Unexpected GET ${path}`);
    });

    const options: ArenaOptions = {
      ...BASE_OPTIONS,
      clis: [
        {
          provider: 'antigravity-cli',
          label: 'Antigravity CLI',
          models: ['gemini-4-neon-high'],
          names: { 'gemini-4-neon-high': 'Gemini 4 Neon Cached' },
          available: true,
          why: '',
        },
        {
          provider: 'opencode',
          label: 'OpenCode',
          models: ['openai/gpt-5.5'],
          available: true,
          why: '',
        },
      ],
    };

    render(
      <PickerHarness
        options={options}
        initial={[
          { agent_id: '', model: 'antigravity-cli/gemini-4-neon-high' },
          { agent_id: '', model: 'opencode/openai/gpt-5.5' },
        ]}
      />,
    );

    const firstSelect = screen.getByRole('combobox', { name: 'Contender 1 model' });
    await waitFor(() => {
      expect(within(firstSelect).getByRole('option', { name: 'Antigravity CLI · Gemini 4 Neon Live' })).toBeInTheDocument();
    });
    expect(within(firstSelect).getByRole('option', { name: 'Antigravity CLI · Gemini 4 Carbon (High)' })).toBeInTheDocument();
    expect(within(firstSelect).getByRole('option', { name: 'OpenCode · GPT-5.5 (openai)' })).toHaveValue('opencode/openai/gpt-5.5');
    expect(within(firstSelect).getByRole('option', { name: 'OpenCode · GPT-5.5 (github-copilot)' })).toHaveValue('opencode/github-copilot/gpt-5.5');
  });

  it('prunes stale live entries when a harness becomes unavailable and handles single-provider change events', async () => {
    apiGet
      .mockResolvedValueOnce({ data: { models: ['claude-opus-5-6', 'claude-live-v1'], live: true } })
      .mockResolvedValueOnce({ data: { models: ['claude-opus-5-6', 'claude-live-v2'], live: true } })
      .mockRejectedValueOnce(new Error('offline'));

    const availableOptions: ArenaOptions = {
      ...BASE_OPTIONS,
      clis: [
        { provider: 'claude-code', label: 'Claude Code', models: ['claude-opus-5-6'], available: true, why: '' },
      ],
    };
    const unavailableOptions: ArenaOptions = {
      ...BASE_OPTIONS,
      clis: [
        { provider: 'claude-code', label: 'Claude Code', models: ['claude-opus-5-6'], available: false, why: 'Blocked' },
      ],
    };

    const { rerender } = render(
      <PickerHarness
        options={availableOptions}
        initial={[
          { agent_id: '', model: 'claude-code/claude-opus-5-6' },
          { agent_id: '', model: 'openai/gpt-6.2-sol' },
        ]}
      />,
    );

    const firstSelect = screen.getByRole('combobox', { name: 'Contender 1 model' });
    await waitFor(() => {
      expect(within(firstSelect).getByRole('option', { name: 'Claude Code · claude-live-v1' })).toBeInTheDocument();
    });

    // Single-provider refresh from another picker fires MODELS_CHANGED_EVENT for that provider.
    await act(async () => {
      await fetchProviderModels('claude-code', { refresh: true, origin: 999 });
    });
    await waitFor(() => {
      expect(within(firstSelect).getByRole('option', { name: 'Claude Code · claude-live-v2' })).toBeInTheDocument();
    });
    expect(apiGet).toHaveBeenCalledTimes(2);

    // Harness becomes unavailable -> live entry is pruned.
    rerender(
      <PickerHarness
        options={unavailableOptions}
        initial={[
          { agent_id: '', model: 'claude-code/claude-opus-5-6' },
          { agent_id: '', model: 'openai/gpt-6.2-sol' },
        ]}
      />,
    );
    expect(within(firstSelect).queryByRole('option', { name: 'Claude Code · claude-live-v2' })).not.toBeInTheDocument();

    // Harness becomes available again, cache cleared, fetch fails -> pruned entry does not reappear.
    act(() => {
      clearModelCache();
    });
    rerender(
      <PickerHarness
        options={availableOptions}
        initial={[
          { agent_id: '', model: 'claude-code/claude-opus-5-6' },
          { agent_id: '', model: 'openai/gpt-6.2-sol' },
        ]}
      />,
    );
    await waitFor(() => expect(apiGet).toHaveBeenCalledTimes(3));
    expect(within(firstSelect).queryByRole('option', { name: 'Claude Code · claude-live-v2' })).not.toBeInTheDocument();
  });

  it('drops provisional live models when a partial (complete: false) replacement arrives or fails', async () => {
    vi.useFakeTimers();
    apiGet
      .mockResolvedValueOnce({
        data: {
          models: ['gemini-prev-acct-only'],
          names: { 'gemini-prev-acct-only': 'Previous Account Model' },
          live: true,
          updating: true,
          provisional: true,
          complete: false,
        },
      })
      .mockResolvedValueOnce({
        data: {
          models: ['gemini-curr-acct-live'],
          names: { 'gemini-curr-acct-live': 'Current Account Model' },
          live: true,
          updating: false,
          provisional: false,
          complete: false,
        },
      });

    const options: ArenaOptions = {
      ...BASE_OPTIONS,
      clis: [
        {
          provider: 'antigravity-cli',
          label: 'Antigravity CLI',
          models: ['gemini-3.8-flash-medium'],
          available: true,
          why: '',
        },
      ],
    };

    render(
      <PickerHarness
        options={options}
        initial={[
          { agent_id: '', model: 'antigravity-cli/gemini-3.8-flash-medium' },
          { agent_id: '', model: 'openai/gpt-6.2-sol' },
        ]}
      />,
    );

    const firstSelect = screen.getByRole('combobox', { name: 'Contender 1 model' });
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(within(firstSelect).getByRole('option', { name: 'Antigravity CLI · Previous Account Model' })).toBeInTheDocument();

    // Once the verified partial (complete: false) list arrives, the provisional model is discarded.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(UPDATING_POLL_MS);
    });
    expect(within(firstSelect).queryByRole('option', { name: 'Antigravity CLI · Previous Account Model' })).not.toBeInTheDocument();
    expect(within(firstSelect).getByRole('option', { name: 'Antigravity CLI · Current Account Model' })).toBeInTheDocument();
    expect(within(firstSelect).getByRole('option', { name: 'Antigravity CLI · gemini-3.8-flash-medium' })).toBeInTheDocument();

    // And if a subsequent provisional refresh fails, the provisional model is also discarded.
    apiGet
      .mockResolvedValueOnce({
        data: {
          models: ['gemini-other-provisional'],
          names: { 'gemini-other-provisional': 'Other Provisional' },
          live: true,
          updating: true,
          provisional: true,
          complete: false,
        },
      })
      .mockRejectedValueOnce(new Error('cli failed'));
    act(() => {
      clearModelCache();
    });
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(within(firstSelect).getByRole('option', { name: 'Antigravity CLI · Other Provisional' })).toBeInTheDocument();
    await act(async () => {
      await vi.advanceTimersByTimeAsync(UPDATING_POLL_MS);
    });
    expect(within(firstSelect).queryByRole('option', { name: 'Antigravity CLI · Other Provisional' })).not.toBeInTheDocument();
    expect(within(firstSelect).getByRole('option', { name: 'Antigravity CLI · gemini-3.8-flash-medium' })).toBeInTheDocument();
  });

  it('discards terminal provisional responses (provisional: true without updating) when backend refresh fails', async () => {
    vi.useFakeTimers();
    apiGet
      .mockResolvedValueOnce({
        data: {
          models: ['gemini-prev-acct-only'],
          names: { 'gemini-prev-acct-only': 'Previous Account Model' },
          live: true,
          updating: true,
          provisional: true,
          complete: false,
          fetched_at: '2026-12-31T23:00:00Z',
        },
      })
      .mockResolvedValueOnce({
        data: {
          models: ['gemini-prev-acct-only'],
          names: { 'gemini-prev-acct-only': 'Previous Account Model' },
          live: false,
          provisional: true,
          complete: false,
          fetched_at: '2026-12-31T23:00:00Z',
        },
      });

    const options: ArenaOptions = {
      ...BASE_OPTIONS,
      clis: [
        {
          provider: 'antigravity-cli',
          label: 'Antigravity CLI',
          models: ['gemini-3.8-flash-medium'],
          available: true,
          why: '',
        },
      ],
    };

    render(
      <PickerHarness
        options={options}
        initial={[
          { agent_id: '', model: 'antigravity-cli/gemini-3.8-flash-medium' },
          { agent_id: '', model: 'openai/gpt-6.2-sol' },
        ]}
      />,
    );

    const firstSelect = screen.getByRole('combobox', { name: 'Contender 1 model' });
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(within(firstSelect).getByRole('option', { name: 'Antigravity CLI · Previous Account Model' })).toBeInTheDocument();

    // Backend background refresh fails and returns HTTP 200 with provisional: true, live: false, updating: false.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(UPDATING_POLL_MS);
    });
    expect(apiGet).toHaveBeenCalledTimes(2);
    expect(within(firstSelect).queryByRole('option', { name: 'Antigravity CLI · Previous Account Model' })).not.toBeInTheDocument();
    expect(within(firstSelect).getByRole('option', { name: 'Antigravity CLI · gemini-3.8-flash-medium' })).toBeInTheDocument();

    // Polling stops once the terminal response arrives.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(UPDATING_POLL_MS * 3);
    });
    expect(apiGet).toHaveBeenCalledTimes(2);
  });
});
