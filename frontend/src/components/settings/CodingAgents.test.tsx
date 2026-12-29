import { describe, expect, it, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import { CodingAgents, formatCliArgs, parseCliArgs, sanitizeCustomAcpId } from './CodingAgents';
import { clearCustomAcpLabels, providerLabel } from '@/lib/providers';
import { MODELS_CHANGED_EVENT } from '@/lib/liveModels';
import { clearCustomAcpHarnessesCache } from '@/hooks/useCustomAcpHarnesses';
import type { AcpRegistryResponse } from '@/lib/codingClis';

const { get, post, put, del } = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn(), put: vi.fn(), del: vi.fn() }));
vi.mock('@/lib/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/api')>()),
  api: { get, post, put, delete: del },
}));

const base = { path: '/x', busy: 0, job: null, manual: '', can_update: true, update_available: false };
const clis = [
  { ...base, key: 'claude-code', label: 'Claude Code', installed: true, version: '2.1.300', latest: '2.1.335', method: 'native', update_available: true, manual: 'claude update' },
  { ...base, key: 'codex', label: 'Codex', installed: true, version: '0.173.0', latest: '0.173.0', method: 'npm' },
  { ...base, key: 'opencode', label: 'OpenCode', installed: true, version: '0.70.0', latest: '0.72.0', method: 'winget', can_update: false, update_available: true, manual: 'winget upgrade opencode' },
  { ...base, key: 'copilot-cli', label: 'GitHub Copilot CLI', installed: false, version: null, latest: '1.0.120', method: null, path: null, can_update: false },
];

function serve(sandbox: object = { enabled: false, running: false, clis: [] }) {
  get.mockImplementation((url: string) => Promise.resolve({
    data: url === '/system/coding-clis' ? { clis, checked_at: Date.now() / 1000 }
      : url === '/system/coding-clis/sandbox' ? sandbox
        : { version: '0.7.0', desktop: true, harnesses: ['claude-code', 'codex', 'opencode'] },
  }));
}

beforeEach(() => {
  get.mockReset();
  post.mockReset();
  put.mockReset();
  del.mockReset();
  clearCustomAcpLabels();
  clearCustomAcpHarnessesCache();
  serve();
});

describe('coding agent CLI updates', () => {
  it('shows installed and latest versions, and updates one on request', async () => {
    post.mockResolvedValue({ data: { job: { key: 'claude-code', status: 'running', output: '', message: '' } } });
    render(<CodingAgents />);
    expect(await screen.findByText(/v2\.1\.300/)).toBeInTheDocument();
    expect(screen.getByText('2.1.335 is out')).toBeInTheDocument();
    expect(screen.getByText('UP TO DATE')).toBeInTheDocument();
    // A WinGet install can't be updated from here: the command to run instead.
    expect(screen.getByText('UPDATE AVAILABLE')).toBeInTheDocument();
    expect(screen.getByText('winget upgrade opencode')).toBeInTheDocument();
    expect(screen.getByText('NOT INSTALLED')).toBeInTheDocument();
    expect(post).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('button', { name: 'Update Claude Code to 2.1.335' }));
    await waitFor(() => expect(post).toHaveBeenCalledWith('/system/coding-clis/claude-code/update', { force: false }));
    expect(await screen.findByText('UPDATING…')).toBeInTheDocument();
  });

  it('asks before updating a CLI that is working in a chat', async () => {
    const busy = { response: { status: 409, data: { detail: { message: 'Claude Code is working in 1 chat right now.', busy: true } } }, isAxiosError: true };
    post.mockRejectedValueOnce(busy).mockResolvedValueOnce({ data: { job: { key: 'claude-code', status: 'queued', output: '', message: '' } } });
    render(<CodingAgents />);
    fireEvent.click(await screen.findByRole('button', { name: 'Update Claude Code to 2.1.335' }));
    expect(await screen.findByText(/working in 1 chat/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Update anyway' }));
    await waitFor(() => expect(post).toHaveBeenLastCalledWith('/system/coding-clis/claude-code/update', { force: true }));
  });

  it("shows the sandbox computer's CLIs and offers its newer image", async () => {
    serve({ enabled: true, running: true, image_update: true, clis: [
      { key: 'claude-code', label: 'Claude Code', version: '2.1.200', latest: '2.1.335', update_available: true },
    ] });
    post.mockResolvedValue({ data: {} });
    render(<CodingAgents />);
    expect(await screen.findByText("In the agents' sandbox computer")).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Update the sandbox computer' }));
    await waitFor(() => expect(post).toHaveBeenCalledWith('/computer/sandbox/update'));
  });

  it('falls back to the installed list where CLIs can not run (a shared server)', async () => {
    get.mockImplementation((url: string) => (url.startsWith('/system/coding-clis')
      ? Promise.reject(new Error('403'))
      : Promise.resolve({ data: { version: '0.7.0', desktop: false, harnesses: [] } })));
    render(<CodingAgents />);
    expect(await screen.findByText('Check again')).toBeInTheDocument();
    expect(screen.queryByText('Check for updates')).not.toBeInTheDocument();
  });

  it('saves a Claude plan sign-in for the sandbox, on a shared server too', async () => {
    const none = { clis: { claude: { harness: 'claude-code', saved: false, hint: '', saved_at: null } } };
    get.mockImplementation((url: string) => (url === '/system/coding-clis'
      ? Promise.reject(new Error('403'))
      : Promise.resolve({ data: url === '/system/coding-clis/sandbox' ? { enabled: true, running: false, clis: [] }
        : url === '/computer/sandbox/plan-signins' ? none
          : { version: '0.7.0', desktop: false, harnesses: [] } })));
    put.mockResolvedValue({ data: { clis: { claude: { harness: 'claude-code', saved: true, hint: 'WXYZ', saved_at: 'x' } } } });
    del.mockResolvedValue({ data: none });
    render(<CodingAgents />);
    expect(await screen.findByText('Your plan in the sandbox')).toBeInTheDocument();
    expect(screen.getByText('claude setup-token')).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText('Claude Code sign-in token'), { target: { value: 'test-placeholder-value' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(put).toHaveBeenCalledWith('/computer/sandbox/plan-signins/claude', { token: 'test-placeholder-value' }));
    expect(await screen.findByText(/token ending WXYZ/)).toBeInTheDocument();
    expect(screen.queryByLabelText('Claude Code sign-in token')).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Remove' }));
    await waitFor(() => expect(del).toHaveBeenCalledWith('/computer/sandbox/plan-signins/claude'));
    expect(await screen.findByLabelText('Claude Code sign-in token')).toBeInTheDocument();
  });

  it('keeps Remove for a saved sign-in with the sandbox off, and flags an unreadable one', async () => {
    get.mockImplementation((url: string) => (url === '/system/coding-clis'
      ? Promise.reject(new Error('403'))
      : Promise.resolve({ data: url === '/system/coding-clis/sandbox' ? { enabled: false, running: false, clis: [] }
        : url === '/computer/sandbox/plan-signins'
          ? { clis: { claude: { harness: 'claude-code', saved: true, unreadable: true, hint: 'WXYZ', saved_at: 'x' } } }
          : { version: '0.7.0', desktop: false, harnesses: [] } })));
    del.mockResolvedValue({ data: { clis: { claude: { harness: 'claude-code', saved: false, hint: '', saved_at: null } } } });
    render(<CodingAgents />);
    expect(await screen.findByText(/can't be read any more/)).toBeInTheDocument();
    expect(screen.getByLabelText('Claude Code sign-in token')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Remove' }));
    await waitFor(() => expect(del).toHaveBeenCalledWith('/computer/sandbox/plan-signins/claude'));
    // Removed, and the sandbox is off: nothing left to show.
    await waitFor(() => expect(screen.queryByText('Your plan in the sandbox')).not.toBeInTheDocument());
  });

  it('signs Codex in with a ChatGPT device code', async () => {
    const off = { saved: false, hint: '', saved_at: null, login: null };
    let codex: object = { harness: 'codex', kind: 'codex', ...off };
    const state = () => ({ data: { clis: { codex } } });
    get.mockImplementation((url: string) => (url === '/system/coding-clis'
      ? Promise.reject(new Error('403'))
      : Promise.resolve(url === '/computer/sandbox/plan-signins' || url.endsWith('/login') ? state()
        : { data: url === '/system/coding-clis/sandbox' ? { enabled: true, running: false, clis: [] }
          : { version: '0.7.0', desktop: false, harnesses: [] } })));
    const waiting = { state: 'waiting', error: '', expires_at: 'x' };
    post.mockImplementation((url: string) => {
      if (url.endsWith('/codex/login')) {
        codex = { ...codex, login: { ...waiting, url: 'https://auth.openai.com/codex/device', code: 'ABCD-1234' } };
        return Promise.resolve(state());
      }
      return Promise.resolve(state());
    });
    render(<CodingAgents />);
    fireEvent.click(await screen.findByRole('button', { name: 'Sign in with ChatGPT' }));
    // What agents get is said before anyone signs in.
    expect(screen.getAllByText(/Agents never get this sign-in/)).toHaveLength(1);
    expect(await screen.findByText('ABCD-1234')).toBeInTheDocument();
    expect(screen.getByRole('link', { name: 'https://auth.openai.com/codex/device' })).toBeInTheDocument();
    expect(screen.getByText(/Waiting for you to finish/)).toBeInTheDocument();
    // The sandbox finishes it: Settings looks in until it's saved.
    codex = { harness: 'codex', kind: 'codex', saved: true, hint: 'me@example.com', plan: 'ChatGPT Plus', saved_at: 'x', login: null };
    expect(await screen.findByText(/signed in as me@example.com \(ChatGPT Plus\)/, {}, { timeout: 5000 })).toBeInTheDocument();

    expect(screen.queryByRole('button', { name: 'Sign in with Google' })).not.toBeInTheDocument();
  }, 10000);
});

describe('custom and registry ACP harnesses', () => {
  const kiroHarness = {
    id: 'kiro',
    provider_key: 'acp:kiro',
    label: 'Kiro CLI',
    command: 'kiro-cli',
    args: ['acp', '--stdio'],
    env_keys: [],
    models: ['kiro-default'],
    enabled: true,
    installed: true,
    path: '/usr/local/bin/kiro-cli',
  };
  const missingHarness = {
    id: 'fx',
    provider_key: 'acp:fx',
    label: 'FX Agent',
    command: 'fx-agent',
    args: ['serve'],
    env_keys: [],
    models: [],
    enabled: true,
    installed: false,
    path: null,
  };

  function serveWithAcp(
    customHarnesses: unknown[] | '404' = [kiroHarness, missingHarness],
    registryPayload: AcpRegistryResponse = {
      agents: [
        {
          id: 'kiro',
          name: 'Kiro CLI',
          description: 'Kiro ACP agent',
          version: '1.2.0',
          homepage: 'https://kiro.dev',
          command: 'kiro-cli',
          args: ['acp'],
          installed: true,
        },
        {
          id: 'goose',
          name: 'Goose ACP',
          description: 'Open-source coding agent',
          version: '0.9.1',
          homepage: 'https://block.github.io/goose',
          command: 'goose',
          args: ['acp'],
          installed: false,
        },
        {
          id: 'manual-acp',
          name: 'Manual ACP',
          description: 'Requires manual command',
        },
      ],
      cached_at: 1700000000,
      source: 'cache' as const,
    },
  ) {
    get.mockImplementation((url: string) => {
      if (url === '/system/coding-clis') return Promise.resolve({ data: { clis, checked_at: Date.now() / 1000 } });
      if (url === '/system/coding-clis/sandbox') return Promise.resolve({ data: { enabled: false, running: false, clis: [] } });
      if (url === '/system/coding-agents/acp/custom') {
        if (customHarnesses === '404') return Promise.reject({ response: { status: 404 }, isAxiosError: true });
        return Promise.resolve({ data: { harnesses: customHarnesses } });
      }
      if (url === '/system/coding-agents/acp/registry') {
        return Promise.resolve({ data: registryPayload });
      }
      return Promise.resolve({ data: { version: '0.7.0', desktop: true, harnesses: ['claude-code', 'codex', 'opencode'] } });
    });
  }

  it('hides the custom ACP section gracefully when the backend route returns 404', async () => {
    serveWithAcp('404');
    render(<CodingAgents />);
    expect(await screen.findByText(/v2\.1\.300/)).toBeInTheDocument();
    expect(screen.queryByText('Custom & Registry ACP Agents')).not.toBeInTheDocument();
  });

  it('lists configured custom ACP harnesses, registers labels, and removes an entry', async () => {
    serveWithAcp();
    del.mockResolvedValue({ data: { deleted: true } });
    render(<CodingAgents />);

    expect(await screen.findByText('Custom & Registry ACP Agents')).toBeInTheDocument();
    expect(screen.getByText('Kiro CLI')).toBeInTheDocument();
    expect(screen.getByText('acp:kiro')).toBeInTheDocument();
    expect(screen.getByText('kiro-cli acp --stdio')).toBeInTheDocument();
    expect(screen.getByText('Models: kiro-default')).toBeInTheDocument();
    expect(screen.getByText('INSTALLED')).toBeInTheDocument();

    expect(screen.getByText('FX Agent')).toBeInTheDocument();
    expect(screen.getByText('acp:fx')).toBeInTheDocument();
    expect(screen.getByText('MISSING')).toBeInTheDocument();
    expect(providerLabel('acp:kiro')).toBe('Kiro CLI');

    fireEvent.click(screen.getByRole('button', { name: 'Remove FX Agent' }));
    await waitFor(() => expect(del).toHaveBeenCalledWith('/system/coding-agents/acp/custom/fx'));
    await waitFor(() => expect(screen.queryByText('FX Agent')).not.toBeInTheDocument());
  });

  it('adds a custom ACP CLI via the form with parsed args and default models', async () => {
    serveWithAcp([]);
    post.mockResolvedValue({
      data: {
        harness: {
          id: 'my-agent',
          provider_key: 'acp:my-agent',
          label: 'My Agent',
          command: 'my-agent-cli',
          args: ['acp', '--profile', 'fast mode'],
          env_keys: [],
          models: ['alpha-1', 'beta-2'],
          enabled: true,
          installed: true,
        },
      },
    });
    render(<CodingAgents />);

    expect(await screen.findByText('No custom ACP agents added yet.')).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText('Label'), { target: { value: 'My Agent' } });
    fireEvent.change(screen.getByLabelText('Command'), { target: { value: 'my-agent-cli' } });
    fireEvent.change(screen.getByLabelText('Args (optional)'), { target: { value: 'acp --profile "fast mode"' } });
    fireEvent.change(screen.getByLabelText('Default models (optional)'), { target: { value: 'alpha-1, beta-2' } });
    fireEvent.click(screen.getByRole('button', { name: 'Add ACP CLI' }));

    await waitFor(() => expect(post).toHaveBeenCalledWith('/system/coding-agents/acp/custom', {
      label: 'My Agent',
      command: 'my-agent-cli',
      args: ['acp', '--profile', 'fast mode'],
      models: ['alpha-1', 'beta-2'],
    }));
    expect(await screen.findByText('acp:my-agent')).toBeInTheDocument();
    expect(screen.getByText('my-agent-cli acp --profile fast mode')).toBeInTheDocument();
    expect(providerLabel('acp:my-agent')).toBe('My Agent');
  });

  it('lazy-loads the ACP registry, filters, refreshes, adds with one click, and prefills missing commands', async () => {
    serveWithAcp([kiroHarness]);
    post.mockResolvedValue({
      data: {
        harness: {
          id: 'goose',
          provider_key: 'acp:goose',
          label: 'Goose ACP',
          command: 'goose',
          args: ['acp'],
          env_keys: [],
          models: [],
          enabled: true,
          registry_id: 'goose',
          installed: false,
        },
      },
    });
    render(<CodingAgents />);

    expect(await screen.findByText('Custom & Registry ACP Agents')).toBeInTheDocument();
    expect(get).not.toHaveBeenCalledWith('/system/coding-agents/acp/registry', expect.anything());

    fireEvent.click(screen.getByRole('button', { name: 'Browse ACP Registry' }));
    await waitFor(() => expect(get).toHaveBeenCalledWith('/system/coding-agents/acp/registry', { params: {} }));
    expect(await screen.findByText('Goose ACP')).toBeInTheDocument();
    expect(screen.getByText('Source: cache')).toBeInTheDocument();
    expect(screen.getByText('ADDED')).toBeInTheDocument();

    // Filter registry list
    fireEvent.change(screen.getByLabelText('Filter registry agents'), { target: { value: 'goose' } });
    expect(screen.getByText('Goose ACP')).toBeInTheDocument();
    expect(screen.queryByText('Manual ACP')).not.toBeInTheDocument();

    // One-click add saves immediately when command is provided
    fireEvent.click(screen.getByRole('button', { name: 'Add Goose ACP from ACP registry' }));
    await waitFor(() => expect(post).toHaveBeenCalledWith('/system/coding-agents/acp/custom', {
      id: 'goose',
      label: 'Goose ACP',
      command: 'goose',
      args: ['acp'],
      registry_id: 'goose',
    }));
    expect(await screen.findByText('acp:goose')).toBeInTheDocument();

    // Clear filter and click Add on entry without command: prefills form instead of posting
    fireEvent.change(screen.getByLabelText('Filter registry agents'), { target: { value: '' } });
    fireEvent.click(screen.getByRole('button', { name: 'Add Manual ACP from ACP registry' }));
    expect(screen.getByLabelText('Label')).toHaveValue('Manual ACP');

    // Refresh passes ?refresh=1
    fireEvent.click(screen.getByRole('button', { name: 'Refresh' }));
    await waitFor(() => expect(get).toHaveBeenCalledWith('/system/coding-agents/acp/registry', { params: { refresh: 1 } }));
  });

  it('parses and formats shell-style CLI args including embedded quotes and escapes', () => {
    expect(parseCliArgs('acp --flag="value with spaces" --msg="say \\"hi\\" \\\\ ok"')).toEqual([
      'acp',
      '--flag=value with spaces',
      '--msg=say "hi" \\ ok',
    ]);
    expect(parseCliArgs("--single='a b' escaped\\ space \"\"")).toEqual([
      '--single=a b',
      'escaped space',
      '',
    ]);
    expect(formatCliArgs(['acp', '--profile', 'fast mode', 'say "hi"'])).toBe(
      'acp --profile "fast mode" "say \\"hi\\""',
    );
    expect(parseCliArgs(formatCliArgs(['--flag=two words', 'plain', 'a\\b']))).toEqual([
      '--flag=two words',
      'plain',
      'a\\b',
    ]);
  });

  it('sanitizes dotted and >64-char registry IDs and omits unsanitizable IDs', async () => {
    expect(sanitizeCustomAcpId('com.acme.agent.v2')).toBe('com-acme-agent-v2');
    expect(sanitizeCustomAcpId('a'.repeat(80))).toHaveLength(64);
    expect(sanitizeCustomAcpId('---!!!---')).toBeUndefined();

    const longId = `com.acme.${'x'.repeat(70)}`;
    const expectedId = sanitizeCustomAcpId(longId)!;
    serveWithAcp([], {
      agents: [
        {
          id: longId,
          name: 'Acme Long Agent',
          command: 'acme-cli',
          args: ['acp', '--stdio-v2'],
          homepage: 'javascript:alert(1)',
        },
        {
          id: '!!!',
          name: 'Bang Agent',
          command: 'bang-cli',
          args: ['serve'],
          homepage: 'https://example.com/bang',
        },
      ],
      cached_at: 1700000000,
      source: 'remote' as const,
    });
    post
      .mockResolvedValueOnce({
        data: {
          harness: {
            id: expectedId,
            provider_key: `acp:${expectedId}`,
            label: 'Acme Long Agent',
            command: 'acme-cli',
            args: ['acp', '--stdio-v2'],
            env_keys: [],
            models: [],
            enabled: true,
            registry_id: longId,
          },
        },
      })
      .mockResolvedValueOnce({
        data: {
          harness: {
            id: 'bang-agent',
            provider_key: 'acp:bang-agent',
            label: 'Bang Agent',
            command: 'bang-cli',
            args: ['serve'],
            env_keys: [],
            models: [],
            enabled: true,
            registry_id: '!!!',
          },
        },
      });

    render(<CodingAgents />);
    fireEvent.click(await screen.findByRole('button', { name: 'Browse ACP Registry' }));
    expect(await screen.findByText('Acme Long Agent')).toBeInTheDocument();

    // javascript: homepage is blocked; https: homepage is rendered
    const links = screen.getAllByRole('link', { name: 'Homepage' });
    expect(links).toHaveLength(1);
    expect(links[0]).toHaveAttribute('href', 'https://example.com/bang');

    // Registry search matches agent.args and uses responsive wrapping classes
    const search = screen.getByLabelText('Filter registry agents');
    expect(search.className).toContain('min-w-[160px]');
    expect(search.className).toContain('basis-full');
    expect(search.className).toContain('sm:basis-auto');
    fireEvent.change(search, { target: { value: '--stdio-v2' } });
    expect(screen.getByText('Acme Long Agent')).toBeInTheDocument();
    expect(screen.queryByText('Bang Agent')).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: 'Add Acme Long Agent from ACP registry' }));
    await waitFor(() => expect(post).toHaveBeenCalledWith('/system/coding-agents/acp/custom', {
      id: expectedId,
      label: 'Acme Long Agent',
      command: 'acme-cli',
      args: ['acp', '--stdio-v2'],
      registry_id: longId,
    }));

    // Unsanitizable ID omits `id` while preserving `registry_id`
    fireEvent.change(search, { target: { value: '' } });
    fireEvent.click(screen.getByRole('button', { name: 'Add Bang Agent from ACP registry' }));
    await waitFor(() => expect(post).toHaveBeenCalledWith('/system/coding-agents/acp/custom', {
      label: 'Bang Agent',
      command: 'bang-cli',
      args: ['serve'],
      registry_id: '!!!',
    }));
  });

  it('clears stale fields on prefill, quotes spaced args, shows linked registry pill, and resets link on clear or label edit', async () => {
    serveWithAcp([], {
      agents: [
        {
          id: 'manual.acp',
          name: 'Manual ACP',
          args: ['acp', '--dir', 'my folder'],
        },
      ],
      cached_at: 1700000000,
      source: 'bundled' as const,
    });
    post.mockResolvedValue({
      data: {
        harness: {
          id: 'custom-other',
          provider_key: 'acp:custom-other',
          label: 'Different CLI',
          command: 'other-cli',
          args: ['acp', '--dir', 'my folder'],
          env_keys: [],
          models: [],
          enabled: true,
        },
      },
    });

    render(<CodingAgents />);
    expect(await screen.findByText('Custom & Registry ACP Agents')).toBeInTheDocument();

    // Seed stale command and models before prefilling from registry
    fireEvent.change(screen.getByLabelText('Command'), { target: { value: 'stale-cmd' } });
    fireEvent.change(screen.getByLabelText('Default models (optional)'), { target: { value: 'stale-model' } });

    fireEvent.click(screen.getByRole('button', { name: 'Browse ACP Registry' }));
    fireEvent.click(await screen.findByRole('button', { name: 'Add Manual ACP from ACP registry' }));

    expect(screen.getByLabelText('Label')).toHaveValue('Manual ACP');
    expect(screen.getByLabelText('Command')).toHaveValue('');
    expect(screen.getByLabelText('Default models (optional)')).toHaveValue('');
    expect(screen.getByLabelText('Args (optional)')).toHaveValue('acp --dir "my folder"');
    expect(screen.getByText('Linked to registry:')).toBeInTheDocument();
    expect(screen.getByText('manual.acp')).toBeInTheDocument();

    // Clear button clears the registry link
    fireEvent.click(screen.getByRole('button', { name: 'Clear' }));
    expect(screen.queryByText('Linked to registry:')).not.toBeInTheDocument();

    // Re-prefill, then edit label for a different CLI -> resets registry link so registry_id is not sent
    fireEvent.click(screen.getByRole('button', { name: 'Add Manual ACP from ACP registry' }));
    expect(screen.getByText('Linked to registry:')).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText('Label'), { target: { value: 'Different CLI' } });
    expect(screen.queryByText('Linked to registry:')).not.toBeInTheDocument();

    fireEvent.change(screen.getByLabelText('Command'), { target: { value: 'other-cli' } });
    fireEvent.click(screen.getByRole('button', { name: 'Add ACP CLI' }));
    await waitFor(() => expect(post).toHaveBeenCalledWith('/system/coding-agents/acp/custom', {
      label: 'Different CLI',
      command: 'other-cli',
      args: ['acp', '--dir', 'my folder'],
    }));
  });

  it('shows inline retryable alert on 5xx load failure and omits empty registry message on initial registry fetch error', async () => {
    let failCustom = true;
    get.mockImplementation((url: string) => {
      if (url === '/system/coding-clis') return Promise.resolve({ data: { clis, checked_at: Date.now() / 1000 } });
      if (url === '/system/coding-clis/sandbox') return Promise.resolve({ data: { enabled: false, running: false, clis: [] } });
      if (url === '/system/coding-agents/acp/custom') {
        if (failCustom) {
          return Promise.reject({ response: { status: 500, data: { detail: 'ACP store down' } }, isAxiosError: true });
        }
        return Promise.resolve({ data: { harnesses: [kiroHarness] } });
      }
      if (url === '/system/coding-agents/acp/registry') {
        return Promise.reject({ response: { status: 503, data: { detail: 'Registry unreachable' } }, isAxiosError: true });
      }
      return Promise.resolve({ data: { version: '0.7.0', desktop: true, harnesses: ['claude-code'] } });
    });

    render(<CodingAgents />);
    const alert = await screen.findByRole('alert');
    expect(alert).toHaveTextContent('ACP store down');

    failCustom = false;
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    expect(await screen.findByText('Kiro CLI')).toBeInTheDocument();

    // Registry initial fetch failure shows alert without misleading "No registry agents match your filter."
    fireEvent.click(screen.getByRole('button', { name: 'Browse ACP Registry' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('Registry unreachable');
    expect(screen.queryByText('No registry agents match your filter.')).not.toBeInTheDocument();
  });

  it('invalidates model cache when adding or removing a custom ACP harness', async () => {
    serveWithAcp([kiroHarness]);
    post.mockResolvedValue({
      data: {
        harness: {
          id: 'nova',
          provider_key: 'acp:nova',
          label: 'Nova ACP',
          command: 'nova-cli',
          args: [],
          env_keys: [],
          models: [],
          enabled: true,
        },
      },
    });
    del.mockResolvedValue({ data: { deleted: true } });

    const invalidated: string[] = [];
    const onModelsChanged = (e: Event) => {
      const key = (e as CustomEvent<{ key?: string }>).detail?.key;
      if (key) invalidated.push(key);
    };
    window.addEventListener(MODELS_CHANGED_EVENT, onModelsChanged);

    try {
      render(<CodingAgents />);
      expect(await screen.findByText('Kiro CLI')).toBeInTheDocument();

      fireEvent.change(screen.getByLabelText('Label'), { target: { value: 'Nova ACP' } });
      fireEvent.change(screen.getByLabelText('Command'), { target: { value: 'nova-cli' } });
      fireEvent.click(screen.getByRole('button', { name: 'Add ACP CLI' }));
      await waitFor(() => expect(invalidated).toEqual(['*']));

      fireEvent.click(screen.getByRole('button', { name: 'Remove Kiro CLI' }));
      await waitFor(() => expect(invalidated).toEqual(['*', '*']));
    } finally {
      window.removeEventListener(MODELS_CHANGED_EVENT, onModelsChanged);
    }
  });
});
