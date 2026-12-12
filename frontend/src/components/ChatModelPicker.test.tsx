import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { act } from 'react';
import ChatModelPicker, { clearChatProviderCache, modelLabels, shortModel } from './ChatModelPicker';
import { clearModelCache } from '@/lib/liveModels';

const apiGet = vi.hoisted(() => vi.fn());
vi.mock('@/lib/api', () => ({ api: { get: apiGet } }));

const LLM = { provider: 'openai', model: 'gpt-6.1-sol' };

describe('ChatModelPicker', () => {
  beforeEach(() => {
    clearChatProviderCache();
    clearModelCache();
    apiGet.mockReset().mockImplementation(async (url: string) => {
      if (url === '/providers/chat-options') {
        return { data: { providers: [{ id: 'openai', default_model: 'gpt-6.1-sol' }, { id: 'anthropic', default_model: 'claude-sonnet-5-5' }] } };
      }
      return { data: { models: [], live: false } };
    });
  });

  it('shows the agent model and picks another provider and model', async () => {
    const user = userEvent.setup();
    const onChange = vi.fn();
    render(<ChatModelPicker agentLlm={LLM} value={null} onChange={onChange} />);
    await user.click(screen.getByRole('button', { name: 'Model: gpt-6.1-sol (agent default). Change' }));
    await user.click(await screen.findByRole('tab', { name: 'Anthropic' }));
    await user.click(await screen.findByRole('option', { name: 'Claude Opus 5.5' }));
    expect(onChange).toHaveBeenCalledWith({ provider: 'anthropic', model: 'claude-opus-5-5' });
  });

  it('treats the agent model as no override and takes a typed model', async () => {
    const user = userEvent.setup();
    const onChange = vi.fn();
    render(<ChatModelPicker agentLlm={LLM} value={{ provider: 'openai', model: 'gpt-5.5' }} onChange={onChange} />);
    await user.click(screen.getByRole('button', { name: 'Model: gpt-5.5. Change' }));
    await user.click(screen.getByRole('option', { name: 'GPT-6.1 Sol' }));
    expect(onChange).toHaveBeenLastCalledWith(null);
    await user.click(screen.getByRole('button', { name: 'Model: gpt-5.5. Change' }));
    await waitFor(() => expect(apiGet).toHaveBeenCalledWith('/providers/chat-options'));
    await user.type(screen.getByLabelText('Other model name'), 'gpt-next{Enter}');
    expect(onChange).toHaveBeenLastCalledWith({ provider: 'openai', model: 'gpt-next' });
  });

  it('refreshes the list from the button at the top right', async () => {
    const user = userEvent.setup();
    let round = 0;
    apiGet.mockImplementation(async (url: string) => {
      if (url === '/providers/chat-options') return { data: { providers: [{ id: 'codex', default_model: '' }] } };
      if (url.startsWith('/providers/codex/models')) {
        round += 1;
        return { data: { models: round === 1 ? ['gpt-6.2-sol'] : ['gpt-6.4-nova', 'gpt-6.2-sol'], live: true, complete: true } };
      }
      return { data: { models: [], live: false } };
    });
    render(<ChatModelPicker agentLlm={{ provider: 'codex', model: 'gpt-6.2-sol' }} value={null} onChange={vi.fn()} />);
    await user.click(screen.getByRole('button', { name: 'Model: gpt-6.2-sol (agent default). Change' }));
    expect(await screen.findByRole('option', { name: 'GPT-6.2 Sol' })).toBeInTheDocument();
    // A complete CLI list hides built-in models it no longer offers.
    expect(screen.queryByRole('option', { name: 'GPT-5.5' })).not.toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: 'Refresh the model list' }));
    expect(await screen.findByRole('option', { name: 'GPT-6.4 Nova' })).toBeInTheDocument();
    expect(apiGet).toHaveBeenCalledWith('/providers/codex/models?refresh=true');
  });

  it('says when it shows the built-in list', async () => {
    const user = userEvent.setup();
    apiGet.mockImplementation(async (url: string) => {
      if (url === '/providers/chat-options') return { data: { providers: [] } };
      return { data: { models: [], live: false, reason: "Couldn't list openai models" } };
    });
    render(<ChatModelPicker agentLlm={LLM} value={null} onChange={vi.fn()} />);
    await user.click(screen.getByRole('button', { name: 'Model: gpt-6.1-sol (agent default). Change' }));
    expect(await screen.findByRole('status')).toHaveTextContent("Couldn't list openai models. Showing the built-in list.");
    expect(screen.getByRole('option', { name: 'GPT-6.1 Sol' })).toBeInTheDocument();
  });

  it('says when a refresh fails and keeps the last list with its time', async () => {
    const user = userEvent.setup();
    apiGet.mockImplementation(async (url: string) => {
      if (url === '/providers/chat-options') return { data: { providers: [{ id: 'codex', default_model: '' }] } };
      if (url.includes('refresh=true')) throw new Error('offline');
      return { data: { models: ['gpt-6.4-nova'], live: true, complete: true, fetched_at: '2026-12-12T09:30:00Z' } };
    });
    render(<ChatModelPicker agentLlm={{ provider: 'codex', model: 'gpt-6.2-sol' }} value={null} onChange={vi.fn()} />);
    await user.click(screen.getByRole('button', { name: /Change$/ }));
    expect(await screen.findByRole('option', { name: 'GPT-6.4 Nova' })).toBeInTheDocument();
    expect(screen.queryByRole('status')).not.toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: 'Refresh the model list' }));
    expect(await screen.findByRole('status')).toHaveTextContent(/Couldn't update\. Showing the list from/);
    expect(screen.getByRole('option', { name: 'GPT-6.4 Nova' })).toBeInTheDocument();
  });

  it('says when the engine shows an older saved list', async () => {
    const user = userEvent.setup();
    apiGet.mockImplementation(async (url: string) => {
      if (url === '/providers/chat-options') return { data: { providers: [] } };
      return { data: { models: ['gpt-6.4-nova'], live: false, reason: "Couldn't update the OpenAI list", fetched_at: '2026-12-12T09:30:00Z' } };
    });
    render(<ChatModelPicker agentLlm={LLM} value={null} onChange={vi.fn()} />);
    await user.click(screen.getByRole('button', { name: /Change$/ }));
    expect(await screen.findByRole('status')).toHaveTextContent(/Showing the list from/);
  });

  it('lists the agent own key models', async () => {
    const user = userEvent.setup();
    render(<ChatModelPicker agentLlm={LLM} agentId={7} value={null} onChange={vi.fn()} />);
    await user.click(screen.getByRole('button', { name: /Change$/ }));
    await waitFor(() => expect(apiGet).toHaveBeenCalledWith('/providers/openai/models?agent_id=7'));
  });

  it('shows a provider whose key was just saved', async () => {
    const user = userEvent.setup();
    let saved = false;
    apiGet.mockImplementation(async (url: string) => {
      if (url === '/providers/chat-options') {
        return { data: { providers: [{ id: 'openai', default_model: '' }, ...(saved ? [{ id: 'groq', default_model: '' }] : [])] } };
      }
      return { data: { models: [], live: false } };
    });
    render(<ChatModelPicker agentLlm={LLM} value={null} onChange={vi.fn()} />);
    await user.click(screen.getByRole('button', { name: /Change$/ }));
    await screen.findByRole('tab', { name: 'OpenAI' });
    expect(screen.queryByRole('tab', { name: 'Groq' })).not.toBeInTheDocument();
    saved = true;
    act(() => clearModelCache());
    expect(await screen.findByRole('tab', { name: 'Groq' })).toBeInTheDocument();
  });

  it('tells apart the same model on two routes', async () => {
    const user = userEvent.setup();
    apiGet.mockImplementation(async (url: string) => {
      if (url === '/providers/chat-options') return { data: { providers: [] } };
      return { data: { models: ['openai/gpt-5.5', 'github-copilot/gpt-5.5'], live: true } };
    });
    render(<ChatModelPicker agentLlm={{ provider: 'opencode', model: '' }} value={null} onChange={vi.fn()} />);
    await user.click(screen.getByRole('button', { name: /Change$/ }));
    expect(await screen.findByRole('option', { name: 'GPT-5.5 (openai)' })).toBeInTheDocument();
    expect(screen.getByRole('option', { name: 'GPT-5.5 (github-copilot)' })).toBeInTheDocument();
    expect(modelLabels(['a/x', 'a/x:free'], { 'a/x': 'X', 'a/x:free': 'X' })).toEqual({ 'a/x': 'X (a/x)', 'a/x:free': 'X (a/x:free)' });
  });

  it('shows for agents on a coding agent CLI and picks another of its models', async () => {
    const user = userEvent.setup();
    const onChange = vi.fn();
    render(<ChatModelPicker agentLlm={{ provider: 'claude-code', model: 'claude-sonnet-5-5' }} value={null} onChange={onChange} />);
    await user.click(screen.getByRole('button', { name: 'Model: claude-sonnet-5-5 (agent default). Change' }));
    expect(await screen.findByRole('tab', { name: 'Claude Code' })).toHaveAttribute('aria-selected', 'true');
    // The rail: the CLIs first, then the API keys, each with its logo.
    const tabs = screen.getAllByRole('tab').map((t) => t.getAttribute('aria-label'));
    expect(tabs[0]).toBe('Claude Code');
    expect(tabs.indexOf('Anthropic')).toBeGreaterThan(0);
    expect(screen.getByRole('tab', { name: 'Claude Code' }).querySelector('svg')).not.toBeNull();
    // Arrow keys move along the rail and back.
    screen.getByRole('tab', { name: 'Claude Code' }).focus();
    await user.keyboard('{ArrowDown}');
    expect(screen.getByRole('tab', { name: tabs[1]! })).toHaveAttribute('aria-selected', 'true');
    expect(screen.getByRole('tab', { name: tabs[1]! })).toHaveFocus();
    await user.keyboard('{ArrowUp}');
    expect(screen.getByRole('tab', { name: 'Claude Code' })).toHaveAttribute('aria-selected', 'true');
    await user.click(screen.getByRole('option', { name: 'Claude Opus 5.5' }));
    expect(onChange).toHaveBeenCalledWith({ provider: 'claude-code', model: 'claude-opus-5-5' });
  });

  it("names the CLI when the agent uses the CLI's own default model", () => {
    render(<ChatModelPicker agentLlm={{ provider: 'codex', model: '' }} value={null} onChange={vi.fn()} />);
    expect(screen.getByRole('button', { name: /Change$/ })).toHaveTextContent('Codex');
  });

  it('shows a readable name for a provider-prefixed model', () => {
    expect(shortModel('anthropic/claude-sonnet-5.5')).toBe('Claude Sonnet 5.5');
  });
});
