import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import ChatModelPicker, { clearChatProviderCache, shortModel } from './ChatModelPicker';
import { clearModelCache } from './ModelPicker';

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
