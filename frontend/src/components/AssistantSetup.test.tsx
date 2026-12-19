import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import AssistantSetup from './AssistantSetup';
import { AGENTS_CHANGED_EVENT } from '@/lib/providers';

const apiGet = vi.hoisted(() => vi.fn());
const apiPost = vi.hoisted(() => vi.fn());

vi.mock('@/lib/api', () => ({
  api: { get: apiGet, post: apiPost },
  API_BASE: '/api/v1',
  errorMessage: (_e: unknown, fallback: string) => fallback,
}));

const status = (over: Record<string, unknown> = {}) => ({
  needs_setup: true,
  has_agents: false,
  suggested: { name: 'Assistant', provider: 'anthropic', model: 'claude-sonnet-5-5' },
  providers: [
    { id: 'anthropic', needs_key: true, has_key: true, default_model: 'claude-sonnet-5-5' },
    { id: 'openai', needs_key: true, has_key: false, default_model: 'gpt-5.5' },
    { id: 'ollama', needs_key: false, has_key: false, default_model: 'llama3.2' },
  ],
  ...over,
});

function renderSetup() {
  return render(
    <MemoryRouter>
      <AssistantSetup />
    </MemoryRouter>,
  );
}

describe('first-run assistant setup', () => {
  beforeEach(() => {
    apiGet.mockReset();
    apiPost.mockReset();
    localStorage.clear();
  });

  it('stays hidden once setup is done', async () => {
    apiGet.mockResolvedValue({ data: status({ needs_setup: false }) });
    renderSetup();
    await waitFor(() => expect(apiGet).toHaveBeenCalledWith('/onboarding'));
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
  });

  it('creates the assistant with the chosen name and model, then selects it', async () => {
    apiGet.mockResolvedValue({ data: status() });
    apiPost.mockResolvedValue({ data: { agent: { id: 'a1' } } });
    const changed = vi.fn();
    window.addEventListener(AGENTS_CHANGED_EVENT, changed);
    renderSetup();

    const name = await screen.findByLabelText(/NAME/);
    fireEvent.change(name, { target: { value: 'Jarvis' } });
    fireEvent.click(screen.getByRole('button', { name: 'Create assistant' }));

    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());
    expect(apiPost).toHaveBeenCalledWith('/onboarding/assistant', {
      name: 'Jarvis', provider: 'anthropic', model: 'claude-sonnet-5-5', proactive: true,
    });
    expect(localStorage.getItem('selectedAgentId')).toBe('a1');
    expect(changed).toHaveBeenCalled();
    window.removeEventListener(AGENTS_CHANGED_EVENT, changed);
  });

  it('offers the coding agent CLIs and sends the picked one with its mode', async () => {
    const clis = [
      { id: 'codex', needs_key: false, has_key: false, default_model: 'gpt-6.2-sol', harness: true, installed: true },
      { id: 'antigravity-cli', needs_key: false, has_key: false, default_model: 'gemini-3.8-flash-medium', harness: true, installed: false },
    ];
    apiGet.mockImplementation((url: string) => Promise.resolve({
      data: url === '/onboarding' ? status({ providers: [...status().providers, ...clis] }) : { harnesses: ['codex'] },
    }));
    apiPost.mockResolvedValue({ data: { agent: { id: 'a2' } } });
    renderSetup();
    const provider = await screen.findByLabelText(/PROVIDER/);
    expect(screen.getByRole('group', { name: 'Coding agents on this computer' })).toBeInTheDocument();
    expect(screen.getByRole('option', { name: 'Codex ✓' })).toBeInTheDocument();
    expect(screen.getByRole('option', { name: 'Antigravity CLI' })).toBeInTheDocument();

    fireEvent.change(provider, { target: { value: 'antigravity-cli' } });
    fireEvent.click(screen.getByRole('button', { name: 'Create assistant' }));
    expect(await screen.findByRole('alert')).toHaveTextContent(/isn't installed/);
    expect(apiPost).not.toHaveBeenCalled();

    fireEvent.change(provider, { target: { value: 'codex' } });
    expect(screen.getByLabelText(/MODEL/)).toHaveValue('gpt-6.2-sol');
    fireEvent.click(screen.getByRole('button', { name: 'Create assistant' }));
    await waitFor(() => expect(apiPost).toHaveBeenCalledWith('/onboarding/assistant', {
      name: 'Assistant', provider: 'codex', model: 'gpt-6.2-sol', harness_mode: 'edit', proactive: true,
    }));
  });

  it('asks for a key only when the provider has none', async () => {
    apiGet.mockResolvedValue({ data: status() });
    renderSetup();
    const provider = await screen.findByLabelText(/PROVIDER/);
    expect(screen.queryByLabelText(/API KEY/)).not.toBeInTheDocument();

    fireEvent.change(provider, { target: { value: 'openai' } });
    expect(screen.getByLabelText(/MODEL/)).toHaveValue('gpt-5.5');
    fireEvent.click(screen.getByRole('button', { name: 'Create assistant' }));
    expect(await screen.findByRole('alert')).toHaveTextContent(/API key/);
    expect(apiPost).not.toHaveBeenCalled();

    apiPost.mockResolvedValue({ data: { agent: { id: 'a2' } } });
    fireEvent.change(screen.getByLabelText(/API KEY/), { target: { value: 'sk-mine' } });
    fireEvent.click(screen.getByRole('button', { name: 'Create assistant' }));
    await waitFor(() => expect(apiPost).toHaveBeenCalledWith('/onboarding/assistant', {
      name: 'Assistant', provider: 'openai', model: 'gpt-5.5', api_key: 'sk-mine', proactive: true,
    }));
  });

  it('skips setup', async () => {
    apiGet.mockResolvedValue({ data: status() });
    apiPost.mockResolvedValue({ data: { agent: { id: 'a3' } } });
    renderSetup();
    fireEvent.click(await screen.findByRole('button', { name: 'Skip and use defaults' }));
    await waitFor(() => expect(apiPost).toHaveBeenCalledWith('/onboarding/skip'));
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());
  });
});

describe('starter team', () => {
  beforeEach(() => {
    apiGet.mockReset();
    apiPost.mockReset();
  });

  const team = [
    { key: 'researcher', name: 'Researcher', description: 'Finds things out', missing: true },
    { key: 'coder', name: 'Coder', description: 'Writes code', missing: true },
  ];

  it('is added by default and can be turned off', async () => {
    apiGet.mockResolvedValue({ data: status({ starter_team: team }) });
    apiPost.mockResolvedValue({ data: { agent: { id: 'a1' } } });
    renderSetup();

    const box = await screen.findByRole('checkbox', { name: /Add a starter team/ });
    expect(box).toBeChecked();
    expect(screen.getByText(/Researcher, Coder\./)).toBeInTheDocument();
    fireEvent.click(box);
    fireEvent.click(screen.getByRole('button', { name: 'Create assistant' }));

    await waitFor(() => expect(apiPost).toHaveBeenCalledWith('/onboarding/assistant', {
      name: 'Assistant', provider: 'anthropic', model: 'claude-sonnet-5-5', starter_team: false, proactive: true,
    }));
  });
});

describe('engine wizard', () => {
  beforeEach(() => {
    apiGet.mockReset();
    apiPost.mockReset();
    localStorage.clear();
  });

  const week = (used: number) => ({ id: 'weekly', label: 'Weekly', used, resets_at: null, minutes: 10080, kind: 'weekly' });
  const engine = (over: Record<string, unknown>) => ({
    kind: 'harness', installed: true, signed_in: true, plan: '', left: null, windows: [], resets_at: null,
    default_model: '', models: [], recommended: false, reason: '', blocked: null, ...over,
  });
  const scan = (engines: unknown[], recommended: string | null = null) => ({ engines, recommended, server_mode: false });
  const withChatGPT = () => status({
    providers: [...status().providers, { id: 'chatgpt', needs_key: true, has_key: false, sign_in: true, default_model: 'gpt-5.5' }],
    starter_team: [{ key: 'coder', name: 'Coder', description: 'Writes code', missing: true }],
  });

  function serve(engines: unknown, teamPlan: unknown = { agents: [], note: '' }) {
    apiGet.mockImplementation((url: string) => {
      if (url === '/onboarding') return Promise.resolve({ data: withChatGPT() });
      if (url === '/onboarding/engines') return Promise.resolve({ data: engines });
      if (url === '/onboarding/team-plan') return Promise.resolve({ data: teamPlan });
      return Promise.resolve({ data: {} });
    });
  }

  it('pre-selects the recommended engine, explains a nearly-out one, and sends the team picks', async () => {
    serve(
      scan([
        engine({ id: 'codex', label: 'Codex', plan: 'ChatGPT Pro', left: 82, default_model: 'gpt-6.2-sol', recommended: true, reason: 'Codex has the most room right now.', windows: [week(18)] }),
        engine({ id: 'antigravity-cli', label: 'Antigravity CLI', plan: 'Google AI Ultra', left: 4, reason: 'Not picked: 96% of this week is used', windows: [week(96)] }),
        engine({ id: 'copilot-cli', label: 'GitHub Copilot CLI', signed_in: null, reason: "Not picked: its usage limits aren't reported, and Codex has room" }),
        engine({ id: 'chatgpt', label: 'ChatGPT account', kind: 'chatgpt', signed_in: false }),
      ], 'codex'),
      { agents: [{ key: 'coder', name: 'Coder', provider: 'codex', model: 'gpt-6.2-sol', reason: 'Best at code' }], note: 'One on ChatGPT Pro.' },
    );
    apiPost.mockResolvedValue({ data: { agent: { id: 'a9' } } });
    renderSetup();

    expect(await screen.findByText('Codex has the most room right now.')).toBeInTheDocument();
    expect(screen.getByRole('radio', { name: /^Codex/ })).toBeChecked();
    expect(screen.getByText('Not picked: 96% of this week is used.')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Continue with ChatGPT' })).toBeInTheDocument();
    // Copilot never reports its plan (signed_in null): still a choice.
    expect(screen.getByRole('radio', { name: /GitHub Copilot CLI/ })).toBeEnabled();
    expect(screen.getByRole('radio', { name: /ChatGPT account/ })).toBeDisabled();

    fireEvent.click(screen.getByRole('button', { name: 'Next: team models' }));
    expect(await screen.findByText('Coder')).toBeInTheDocument();
    expect(apiGet).toHaveBeenCalledWith('/onboarding/team-plan', { params: { provider: 'codex', model: 'gpt-6.2-sol' } });
    expect(screen.getByText('One on ChatGPT Pro.')).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: 'Create assistant and team' }));
    await waitFor(() => expect(apiPost).toHaveBeenCalledWith('/onboarding/assistant', {
      name: 'Assistant', provider: 'codex', model: 'gpt-6.2-sol', harness_mode: 'edit', starter_team: true,
      team: [{ key: 'coder', provider: 'codex', model: 'gpt-6.2-sol' }], proactive: true,
    }));
  });

  it('never sends a team plan made for another engine, and waits for the current one', async () => {
    let resolveSecond: (v: unknown) => void = () => {};
    let plans = 0;
    apiGet.mockImplementation((url: string) => {
      if (url === '/onboarding') return Promise.resolve({ data: withChatGPT() });
      if (url === '/onboarding/engines') return Promise.resolve({ data: scan([
        engine({ id: 'codex', label: 'Codex', left: 82, default_model: 'gpt-6.2-sol', recommended: true }),
        engine({ id: 'claude-code', label: 'Claude Code', left: 60, default_model: 'claude-sonnet-5-5' }),
      ], 'codex') });
      if (url === '/onboarding/team-plan') {
        plans += 1;
        if (plans === 1) return Promise.resolve({ data: { agents: [{ key: 'coder', name: 'Coder', provider: 'codex', model: 'gpt-6.2-sol', reason: '' }], note: '' } });
        return new Promise((resolve) => { resolveSecond = resolve; });
      }
      return Promise.resolve({ data: {} });
    });
    apiPost.mockResolvedValue({ data: { agent: { id: 'a9' } } });
    renderSetup();

    fireEvent.click(await screen.findByRole('button', { name: 'Next: team models' }));
    expect(await screen.findByText('Coder')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Back' }));
    fireEvent.click(screen.getByRole('radio', { name: /^Claude Code/ }));
    fireEvent.click(screen.getByRole('button', { name: 'Next: team models' }));

    // The Codex plan is gone, and creating waits for the Claude Code one.
    expect(await screen.findByRole('status')).toBeInTheDocument();
    expect(screen.queryByText('Coder')).not.toBeInTheDocument();
    const createButton = screen.getByRole('button', { name: /^Create assistant/ });
    expect(createButton).toBeDisabled();
    fireEvent.submit(createButton.closest('form')!);
    expect(apiPost).not.toHaveBeenCalled();

    resolveSecond({ data: { agents: [{ key: 'coder', name: 'Coder', provider: 'claude-code', model: 'claude-sonnet-5-5', reason: '' }], note: '' } });
    fireEvent.click(await screen.findByRole('button', { name: 'Create assistant and team' }));
    await waitFor(() => expect(apiPost).toHaveBeenCalledWith('/onboarding/assistant', expect.objectContaining({
      provider: 'claude-code', team: [{ key: 'coder', provider: 'claude-code', model: 'claude-sonnet-5-5' }],
    })));
  });

  it('with nothing found, offers install commands and falls back to an API key', async () => {
    serve(scan([
      engine({ id: 'codex', label: 'Codex', installed: false, signed_in: false }),
      engine({ id: 'chatgpt', label: 'ChatGPT account', kind: 'chatgpt', signed_in: false }),
    ]));
    renderSetup();
    expect(await screen.findByText('No coding agents found on this computer')).toBeInTheDocument();
    expect(screen.getByText('npm install -g @openai/codex')).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: 'Use an API key' }));
    const provider = screen.getByLabelText(/PROVIDER/);
    fireEvent.change(provider, { target: { value: 'openai' } });
    fireEvent.click(screen.getByRole('button', { name: 'Next: team models' }));
    expect(await screen.findByRole('alert')).toHaveTextContent(/API key/);
  });

  it('on a shared server, says the CLIs run only in the desktop app and offers nothing to install', async () => {
    const blocked = (id: string, label: string) => engine({
      id, label, installed: false, signed_in: false,
      blocked: `${label} runs only in the desktop app, not on this server`,
      reason: `Not picked: ${label} runs only in the desktop app, not on this server`,
    });
    serve({ ...scan([
      blocked('codex', 'Codex'), blocked('claude-code', 'Claude Code'),
      engine({ id: 'chatgpt', label: 'ChatGPT account', kind: 'chatgpt', signed_in: false }),
    ]), server_mode: true });
    renderSetup();
    expect(await screen.findByRole('note')).toHaveTextContent(/run only in the desktop app/);
    expect(screen.getByRole('note')).toHaveTextContent(/ChatGPT account, an API key or Ollama/);
    expect(screen.queryByText('No coding agents found on this computer')).not.toBeInTheDocument();
    expect(screen.queryByText('npm install -g @openai/codex')).not.toBeInTheDocument();
    expect(screen.queryByText(/Not installed:/)).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Use an API key' })).toBeInTheDocument();
  });

  it('asks for the team plan again after a failed one', async () => {
    let plans = 0;
    apiGet.mockImplementation((url: string) => {
      if (url === '/onboarding') return Promise.resolve({ data: withChatGPT() });
      if (url === '/onboarding/engines') return Promise.resolve({ data: scan([
        engine({ id: 'codex', label: 'Codex', left: 82, default_model: 'gpt-6.2-sol', recommended: true }),
      ], 'codex') });
      if (url === '/onboarding/team-plan') {
        plans += 1;
        if (plans === 1) return Promise.reject(new Error('offline'));
        return Promise.resolve({ data: { agents: [{ key: 'coder', name: 'Coder', provider: 'codex', model: 'gpt-6.2-sol', reason: '' }], note: '' } });
      }
      return Promise.resolve({ data: {} });
    });
    renderSetup();
    fireEvent.click(await screen.findByRole('button', { name: 'Next: team models' }));
    await waitFor(() => expect(plans).toBe(1));
    fireEvent.click(await screen.findByRole('button', { name: 'Back' }));
    fireEvent.click(screen.getByRole('button', { name: 'Next: team models' }));
    expect(await screen.findByText('Coder')).toBeInTheDocument();
    expect(plans).toBe(2);
  });

  it('shows each specialist mode on a CLI, sends it, and lists the ones that fell back', async () => {
    serve(
      scan([
        engine({ id: 'codex', label: 'Codex', left: 82, default_model: 'gpt-6.2-sol', recommended: true }),
      ], 'codex'),
      { agents: [
        { key: 'coder', name: 'Coder', provider: 'codex', model: 'gpt-6.2-sol', reason: '', harness_mode: 'edit' },
        { key: 'reviewer', name: 'Reviewer', provider: 'codex', model: 'gpt-6.2-sol', reason: '', harness_mode: 'read_only' },
      ], note: '' },
    );
    apiPost.mockResolvedValue({ data: { agent: { id: 'a7' }, team_fallbacks: [
      { key: 'reviewer', name: 'Reviewer', provider: 'codex', model: 'gpt-6.2-sol', reason: 'Codex is not installed on this computer.' },
    ] } });
    renderSetup();
    fireEvent.click(await screen.findByRole('button', { name: 'Next: team models' }));
    expect(await screen.findByLabelText('What Reviewer can do')).toHaveValue('read_only');
    fireEvent.change(screen.getByLabelText('What Coder can do'), { target: { value: 'full' } });
    fireEvent.click(screen.getByRole('button', { name: 'Create assistant and team' }));
    await waitFor(() => expect(apiPost).toHaveBeenCalledWith('/onboarding/assistant', expect.objectContaining({
      team: [
        { key: 'coder', provider: 'codex', model: 'gpt-6.2-sol', harness_mode: 'full' },
        { key: 'reviewer', provider: 'codex', model: 'gpt-6.2-sol', harness_mode: 'read_only' },
      ],
    })));
    // Setup is done, but it says who fell back before closing.
    expect(await screen.findByText('Your assistant is ready')).toBeInTheDocument();
    expect(screen.getByText(/Codex is not installed on this computer\./)).toBeInTheDocument();
    expect(localStorage.getItem('selectedAgentId')).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'Continue' }));
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());
    expect(localStorage.getItem('selectedAgentId')).toBe('a7');
  });

  it('keeps a CLI with one used-up model selectable, on its other models', async () => {
    serve(scan([
      engine({ id: 'claude-code', label: 'Claude Code', plan: 'Claude Max', left: 60, default_model: 'claude-sonnet-5-5',
        models: ['claude-opus-5-5', 'claude-sonnet-5-5'], recommended: true,
        blocked_models: { 'claude-opus-5-5': 'Its limit is used up until 2099-01-01T00:00:00+00:00' } }),
    ], 'claude-code'));
    renderSetup();
    expect(await screen.findByRole('radio', { name: /^Claude Code/ })).toBeEnabled();
    expect(screen.getByRole('radio', { name: /^Claude Code/ })).toBeChecked();
    expect(screen.getByText(/Used up for now: claude-opus-5-5/)).toBeInTheDocument();
  });
});
