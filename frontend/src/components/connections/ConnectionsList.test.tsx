import { describe, expect, it, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { ConnectionsList } from './ConnectionsList';
import { signInNeeded } from '@/components/SafetyNotices';
import type { AppList, CatalogApp, ProviderSetup } from '@/lib/apps';
import type { McpServer } from '@/lib/mcp';

const apps = vi.hoisted(() => ({
  listApps: vi.fn(),
  startAppSignIn: vi.fn(),
  startServerSignIn: vi.fn(),
  connectWithToken: vi.fn(),
  disconnectApp: vi.fn(),
  signOutServer: vi.fn(),
  addCustomApp: vi.fn(),
  signInWithBrowser: vi.fn(),
  setAppOptions: vi.fn(),
  testApp: vi.fn(),
  getSetupGuide: vi.fn(),
  saveProviderClient: vi.fn(),
  removeProviderClient: vi.fn(),
  testProviderClient: vi.fn(),
  saveComposioKey: vi.fn(),
  removeComposioKey: vi.fn(),
  searchComposioApps: vi.fn(),
  startComposioSignIn: vi.fn(),
  disconnectComposioApp: vi.fn(),
  testComposioApp: vi.fn(),
}));

vi.mock('@/lib/apps', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/apps')>()),
  ...apps,
}));

const mcp = vi.hoisted(() => ({
  listMcpServers: vi.fn(),
  listMcpServerTools: vi.fn(),
  addMcpServer: vi.fn(),
  updateMcpServer: vi.fn(),
  deleteMcpServer: vi.fn(),
  testMcpServer: vi.fn(),
  checkMcpServer: vi.fn(),
}));

vi.mock('@/lib/mcp', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/mcp')>()),
  ...mcp,
}));

const own: McpServer = {
  id: 'srv-1', ref: 'srv-1', name: 'notion', description: '', transport: 'http',
  url: 'https://mcp.example.com/mcp', command: null, args: [], header_names: ['Authorization'], env_names: [],
  timeout: 30, enabled: true, shared: false, source: 'database', can_edit: true, connected: false,
};
const shared: McpServer = {
  ...own, id: null, ref: 'files', name: 'files', transport: 'stdio', url: null, command: 'npx',
  header_names: [], shared: true, source: 'config_file', can_edit: false,
};
const noServers = { servers: [], can_add_local: false, can_add_shared: false };

const base: CatalogApp = {
  id: 'gmail', name: 'Gmail', description: 'Search and read mail.', category: 'Google', auth: 'provider',
  provider: 'google', available: true, setup: '', token_help: null, connection: null,
};

function listing(overrides: Partial<AppList> = {}): AppList {
  return {
    apps: [
      base,
      {
        ...base, id: 'google-calendar', name: 'Google Calendar',
        connection: { server_id: 's-cal', name: 'google_calendar', url: null, auth_type: 'oauth', status: 'needs_reauth', account: 'bob@gmail.com', enabled: true },
      },
      {
        ...base, id: 'github', name: 'GitHub', category: 'Developer', provider: 'github',
        token_help: 'Or paste a personal access token.',
        connection: { server_id: 's-gh', name: 'github', url: null, auth_type: 'oauth', status: 'connected', account: 'bob', enabled: true },
      },
      { ...base, id: 'google-docs', name: 'Google Docs', available: false, setup: 'Set GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET.' },
    ],
    custom: [],
    is_admin: true,
    callback_urls: { google: 'http://127.0.0.1:48210/api/v1/auth/oauth/google/callback' },
    ...overrides,
  };
}

const slackSetup: ProviderSetup = {
  id: 'slack', label: 'Slack', source: 'none', can_edit: true, client_id: '', env_vars: ['SLACK_CLIENT_ID', 'SLACK_CLIENT_SECRET'],
  redirect_uri: 'https://cog.example.com/api/v1/auth/oauth/slack/callback', redirect_problem: null, apps: ['Slack'],
  steps: [
    { title: 'Create a Slack app from this manifest', body: 'Paste this.', copy: { label: 'App manifest', text: '{"display_information":{}}' } },
    { title: 'Save the client ID and secret', body: 'Paste both below.' },
  ],
};

const gmailOn: CatalogApp = {
  ...base,
  options: [{ id: 'send', label: 'Send email', description: 'Agents can send mail. Each send asks you first.', needs_sign_in: false }],
  connection: { server_id: 's-gm', name: 'gmail', url: null, auth_type: 'oauth', status: 'connected', account: 'bob@gmail.com', enabled: true, options: [], pending_options: [] },
};

const calendarOn: CatalogApp = {
  ...base, id: 'google-calendar', name: 'Google Calendar',
  options: [{ id: 'edit', label: 'Create and change events', description: 'Each change asks you first.', needs_sign_in: true }],
  connection: { server_id: 's-cal', name: 'google_calendar', url: null, auth_type: 'oauth', status: 'connected', account: 'bob@gmail.com', enabled: true, options: ['edit'], pending_options: ['edit'] },
};

beforeEach(() => {
  Object.values(apps).forEach((fn) => fn.mockReset());
  Object.values(mcp).forEach((fn) => fn.mockReset());
  mcp.listMcpServers.mockResolvedValue(noServers);
  mcp.listMcpServerTools.mockResolvedValue({ connected: true, tools: [], error: null });
  apps.listApps.mockResolvedValue(listing());
  apps.getSetupGuide.mockResolvedValue([slackSetup]);
  apps.signInWithBrowser.mockImplementation(async (start: () => Promise<unknown>) => {
    await start();
    return { status: 'done', error: null };
  });
});

describe('ConnectionsList', () => {
  it('lists signed-in apps first, with the ones that need a new sign-in on top', async () => {
    render(<ConnectionsList />);
    expect(await screen.findByText('Gmail')).toBeInTheDocument();
    const rows = screen.getAllByRole('button', { name: / details$/ }).map((b) => b.getAttribute('aria-label'));
    expect(rows).toEqual(['Google Calendar details', 'GitHub details']);
    expect(screen.getByText('Needs reconnect')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Reconnect Google Calendar' })).toBeInTheDocument();
    expect(screen.getByText('Signed in as bob')).toBeInTheDocument();
    // Apps still to connect sit under "More apps".
    expect(screen.getByRole('button', { name: 'Connect Gmail' })).toBeInTheDocument();
    expect(screen.getByText('Not set up on this server')).toBeInTheDocument();
    // Admins get a way into the setup steps.
    expect(screen.getByRole('button', { name: 'Set up Google sign-in' })).toBeInTheDocument();
  });

  it('connects through the browser sign-in and reloads', async () => {
    apps.startAppSignIn.mockResolvedValue({ flow_id: 'f', authorize_url: 'https://accounts.google.com/o' });
    render(<ConnectionsList />);
    fireEvent.click(await screen.findByRole('button', { name: 'Connect Gmail' }));
    await waitFor(() => expect(apps.startAppSignIn).toHaveBeenCalledWith('gmail'));
    await waitFor(() => expect(apps.listApps).toHaveBeenCalledTimes(2));
  });

  it('shows a sign-in failure next to the app', async () => {
    apps.signInWithBrowser.mockResolvedValue({ status: 'error', error: 'Sign-in was cancelled.' });
    render(<ConnectionsList />);
    fireEvent.click(await screen.findByRole('button', { name: 'Reconnect Google Calendar' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('Sign-in was cancelled.');
  });

  it('searches and filters the list', async () => {
    mcp.listMcpServers.mockResolvedValue({ ...noServers, servers: [own] });
    render(<ConnectionsList />);
    await screen.findByText('notion');
    fireEvent.change(screen.getByRole('searchbox', { name: 'Search apps and servers' }), { target: { value: 'git' } });
    expect(screen.queryByText('notion')).not.toBeInTheDocument();
    expect(screen.getByText('GitHub')).toBeInTheDocument();
    fireEvent.change(screen.getByRole('searchbox', { name: 'Search apps and servers' }), { target: { value: '' } });
    fireEvent.click(screen.getByRole('radio', { name: 'Custom servers' }));
    expect(screen.getByText('notion')).toBeInTheDocument();
    expect(screen.queryByText('GitHub')).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Connect Gmail' })).not.toBeInTheDocument();
  });

  it('opens a server row to show its tools, and only lets you change your own', async () => {
    mcp.listMcpServers.mockResolvedValue({ ...noServers, servers: [own, shared] });
    mcp.listMcpServerTools.mockResolvedValue({
      connected: true, error: null,
      tools: [
        { name: 'search', description: '', read_only: true, asks_first: false },
        { name: 'delete_page', description: '', read_only: false, asks_first: true },
      ],
    });
    render(<ConnectionsList />);
    expect(await screen.findByText('shared · mcp.json')).toBeInTheDocument();
    expect(screen.getAllByRole('switch')).toHaveLength(1);
    fireEvent.click(screen.getByRole('button', { name: 'notion details' }));
    await waitFor(() => expect(mcp.listMcpServerTools).toHaveBeenCalledWith('srv-1'));
    const tools = await screen.findByRole('status', { name: 'notion tools' });
    expect(tools).toHaveTextContent('2 tools · 1 run without asking, 1 ask first');
    expect(tools).toHaveTextContent('delete_page (asks first)');
    expect(screen.getByRole('button', { name: 'Edit' })).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: 'files details' }));
    expect(screen.queryByRole('button', { name: 'Edit' })).not.toBeInTheDocument();
    expect(screen.getByText('Set up in mcp.json on this machine.')).toBeInTheDocument();
  });

  it('turns a server off, and asks before removing it', async () => {
    mcp.listMcpServers.mockResolvedValue({ ...noServers, servers: [own] });
    mcp.updateMcpServer.mockResolvedValue(own);
    mcp.deleteMcpServer.mockResolvedValue(undefined);
    render(<ConnectionsList />);
    fireEvent.click(await screen.findByRole('switch', { name: 'notion on' }));
    await waitFor(() => expect(mcp.updateMcpServer).toHaveBeenCalledWith('srv-1', { enabled: false }));
    fireEvent.click(screen.getByRole('button', { name: 'notion details' }));
    fireEvent.click(screen.getByRole('button', { name: 'Remove' }));
    expect(mcp.deleteMcpServer).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('button', { name: 'Yes, remove' }));
    await waitFor(() => expect(mcp.deleteMcpServer).toHaveBeenCalledWith('srv-1'));
  });
});

describe('ConnectionsList extras', () => {
  it('turns an extra permission on and offers to reconnect when it needs a new sign-in', async () => {
    apps.listApps.mockResolvedValue(listing({ apps: [gmailOn, calendarOn], is_admin: false }));
    apps.setAppOptions.mockResolvedValue({});
    apps.startAppSignIn.mockResolvedValue({ flow_id: 'f', authorize_url: 'https://accounts.google.com/o' });
    render(<ConnectionsList />);
    fireEvent.click(await screen.findByRole('button', { name: 'Gmail details' }));
    fireEvent.click(await screen.findByRole('checkbox', { name: /Send email/ }));
    await waitFor(() => expect(apps.setAppOptions).toHaveBeenCalledWith('gmail', ['send']));
    fireEvent.click(screen.getByRole('button', { name: 'Google Calendar details' }));
    expect(screen.getByRole('checkbox', { name: /Create and change events/ })).toBeChecked();
    fireEvent.click(await screen.findByRole('button', { name: 'Reconnect to allow' }));
    await waitFor(() => expect(apps.startAppSignIn).toHaveBeenCalledWith('google-calendar'));
    // People who aren't admins never see the setup steps.
    expect(apps.getSetupGuide).not.toHaveBeenCalled();
  });

  it('tests a connection and says what is wrong', async () => {
    apps.listApps.mockResolvedValue(listing({ apps: [gmailOn], is_admin: false }));
    apps.testApp.mockResolvedValue({
      ok: false, tools: 0,
      checks: [
        { label: 'Signed in', ok: true, detail: 'bob@gmail.com' },
        { label: "Gmail's server answers", ok: false, detail: "The Gmail MCP API isn't turned on." },
      ],
    });
    render(<ConnectionsList />);
    fireEvent.click(await screen.findByRole('button', { name: 'Gmail details' }));
    fireEvent.click(await screen.findByRole('button', { name: 'Test Gmail' }));
    const result = await screen.findByRole('status', { name: 'Gmail test' });
    expect(result).toHaveTextContent("Failed: Gmail's server answers");
    expect(result).toHaveTextContent("The Gmail MCP API isn't turned on.");
  });

  it('walks an admin through setting up a provider and checks it', async () => {
    apps.saveProviderClient.mockResolvedValue({ ...slackSetup, source: 'saved', client_id: '12.34' });
    apps.testProviderClient.mockResolvedValue({ ok: true, checks: [{ label: 'Slack accepts the client', ok: true, detail: '' }] });
    render(<ConnectionsList />);
    fireEvent.click(await screen.findByRole('button', { name: 'Set up Slack' }));
    expect(screen.getByText('Create a Slack app from this manifest')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Copy app manifest' })).toBeInTheDocument();
    const form = screen.getByRole('form', { name: 'Slack client' });
    const [clientId, secret] = Array.from(form.querySelectorAll('input'));
    fireEvent.change(clientId, { target: { value: '12.34' } });
    fireEvent.change(secret, { target: { value: 'shh' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(apps.saveProviderClient).toHaveBeenCalledWith('slack', '12.34', 'shh'));
    expect(await screen.findByRole('status', { name: 'Slack check' })).toHaveTextContent('Passed: Slack accepts the client');
    expect(screen.getByText('ready')).toBeInTheDocument();
  });

  it('keeps Composio off until a key is added, then finds and connects apps', async () => {
    apps.listApps.mockResolvedValue(listing({ is_admin: false, composio: { has_key: false, hint: null, connections: [] } }));
    apps.saveComposioKey.mockResolvedValue({ has_key: true, hint: '…good' });
    render(<ConnectionsList />);
    expect(await screen.findByText(/passes through its\s+servers/)).toBeInTheDocument();
    expect(screen.queryByRole('search')).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Add a Composio API key' }));
    apps.listApps.mockResolvedValue(listing({ is_admin: false, composio: { has_key: true, hint: '…good', connections: [] } }));
    fireEvent.change(screen.getByRole('form', { name: 'Composio API key' }).querySelector('input')!, { target: { value: 'ck_good' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save key' }));
    await waitFor(() => expect(apps.saveComposioKey).toHaveBeenCalledWith('ck_good'));

    apps.searchComposioApps.mockResolvedValue({
      toolkits: [
        { slug: 'hubspot', name: 'HubSpot', description: 'CRM', logo: '', categories: [], tools_count: 12, connectable: true, connection: null },
        { slug: 'acme', name: 'Acme', description: '', logo: '', categories: [], tools_count: 0, connectable: false, connection: null },
      ],
      next_cursor: null,
    });
    fireEvent.change(await screen.findByPlaceholderText('Find an app, e.g. HubSpot'), { target: { value: 'crm' } });
    fireEvent.click(screen.getByRole('button', { name: 'Search' }));
    await waitFor(() => expect(apps.searchComposioApps).toHaveBeenCalledWith('crm'));
    apps.startComposioSignIn.mockResolvedValue({ flow_id: 'f', authorize_url: 'https://connect.composio.dev/link/abc' });
    fireEvent.click(await screen.findByRole('button', { name: 'Connect HubSpot' }));
    await waitFor(() => expect(apps.startComposioSignIn).toHaveBeenCalledWith('hubspot', 'HubSpot'));
    expect(screen.getByText(/Needs its own sign-in/)).toBeInTheDocument();
  });
});

describe('signInNeeded', () => {
  it('finds the app name in a tool result', () => {
    expect(signInNeeded('App sign-in needed: Google Calendar. Right now the sign-in expired.')).toBe('Google Calendar');
    expect(signInNeeded('All good')).toBeNull();
  });

  it('does not reopen the add dialog when the list is shown again', async () => {
    const first = render(<ConnectionsList addSignal={0} />);
    await screen.findByText('Gmail');
    first.rerender(<ConnectionsList addSignal={1} />);
    expect(await screen.findByRole('dialog', { name: 'Add an MCP server' })).toBeInTheDocument();
    first.unmount();
    // Back from another tab: the same count, a new list.
    render(<ConnectionsList addSignal={1} />);
    await screen.findByText('Gmail');
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
  });

  it('lets the owner edit a signed-in custom server', async () => {
    const signedIn: McpServer = { ...own, id: 's-custom', ref: 's-custom', name: 'tracker', auth_type: 'oauth', header_names: [] };
    mcp.listMcpServers.mockResolvedValue({ ...noServers, servers: [signedIn] });
    apps.listApps.mockResolvedValue(listing({
      custom: [{ server_id: 's-custom', name: 'tracker', url: 'https://mcp.example.com/mcp', auth_type: 'oauth', status: 'connected', account: 'bob', enabled: true }],
    }));
    render(<ConnectionsList />);
    fireEvent.click(await screen.findByRole('button', { name: 'tracker details' }));
    fireEvent.click(screen.getByRole('button', { name: 'Edit' }));
    expect(await screen.findByRole('dialog', { name: 'Edit tracker' })).toBeInTheDocument();
  });

  it('offers a new token when an app needs a sign-in the browser cannot do here', async () => {
    const github: CatalogApp = {
      ...base, id: 'github', name: 'GitHub', provider: 'github', available: false, token_help: 'Or paste a personal access token.',
      connection: { server_id: 's-gh', name: 'github', url: null, auth_type: 'header', status: 'needs_reauth', account: 'bob', enabled: true },
    };
    apps.listApps.mockResolvedValue(listing({ apps: [github] }));
    apps.connectWithToken.mockResolvedValue({});
    render(<ConnectionsList />);
    fireEvent.click(await screen.findByRole('button', { name: 'Use a token' }));
    fireEvent.change(screen.getByLabelText(/^Access token/), { target: { value: 'ghp_new' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save token' }));
    await waitFor(() => expect(apps.connectWithToken).toHaveBeenCalledWith('github', 'ghp_new'));
  });

  it('lists the tools again after an app option changes', async () => {
    apps.listApps.mockResolvedValue(listing({ apps: [{ ...gmailOn, connection: { ...gmailOn.connection!, options: ['send'] } }] }));
    apps.setAppOptions.mockResolvedValue({});
    mcp.listMcpServerTools.mockResolvedValueOnce({ connected: true, error: null, tools: [{ name: 'send_email', description: '', read_only: false }] });
    mcp.listMcpServerTools.mockResolvedValue({ connected: true, error: null, tools: [{ name: 'search_mail', description: '', read_only: true }] });
    render(<ConnectionsList />);
    fireEvent.click(await screen.findByRole('button', { name: 'Gmail details' }));
    expect(await screen.findByText('send_email')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('checkbox', { name: /Send email/ }));
    await waitFor(() => expect(apps.setAppOptions).toHaveBeenCalledWith('gmail', []));
    expect(await screen.findByText('search_mail')).toBeInTheDocument();
    expect(screen.queryByText('send_email')).not.toBeInTheDocument();
  });

  it('does not let an older answer bring back a tool that was taken away', async () => {
    apps.listApps.mockResolvedValue(listing({ apps: [{ ...gmailOn, connection: { ...gmailOn.connection!, options: ['send'] } }] }));
    apps.setAppOptions.mockResolvedValue({});
    let slow: (value: unknown) => void = () => {};
    mcp.listMcpServerTools.mockReturnValueOnce(new Promise((resolve) => { slow = resolve; }));
    mcp.listMcpServerTools.mockResolvedValue({ connected: true, error: null, tools: [{ name: 'search_mail', description: '', read_only: true }] });
    render(<ConnectionsList />);
    fireEvent.click(await screen.findByRole('button', { name: 'Gmail details' }));
    // The first list is still on its way when the option is turned off.
    fireEvent.click(await screen.findByRole('checkbox', { name: /Send email/ }));
    expect(await screen.findByText('search_mail')).toBeInTheDocument();
    slow({ connected: true, error: null, tools: [{ name: 'send_email', description: '', read_only: false }] });
    await new Promise((r) => setTimeout(r, 20));
    expect(screen.queryByText('send_email')).not.toBeInTheDocument();
    expect(screen.getByText('search_mail')).toBeInTheDocument();
  });

  it('lists the tools again after a successful reconnect', async () => {
    apps.listApps.mockResolvedValue(listing({ apps: [calendarOn] }));
    apps.signInWithBrowser.mockResolvedValue({ status: 'done', error: null });
    mcp.listMcpServerTools.mockResolvedValueOnce({ connected: true, error: null, tools: [{ name: 'list_events', description: '', read_only: true }] });
    mcp.listMcpServerTools.mockResolvedValue({ connected: true, error: null, tools: [
      { name: 'list_events', description: '', read_only: true }, { name: 'create_event', description: '', read_only: false }] });
    render(<ConnectionsList />);
    fireEvent.click(await screen.findByRole('button', { name: 'Google Calendar details' }));
    expect(await screen.findByText('list_events')).toBeInTheDocument();
    fireEvent.click(await screen.findByRole('button', { name: 'Reconnect to allow' }));
    expect(await screen.findByText('create_event')).toBeInTheDocument();
  });

  it('offers an inline Disable action on a stale OAuth row and disables it', async () => {
    mcp.updateMcpServer.mockResolvedValue({ ...own, id: 's-cal', enabled: false });
    render(<ConnectionsList />);
    expect(await screen.findByRole('button', { name: 'Reconnect Google Calendar' })).toBeInTheDocument();
    const disableBtn = screen.getByRole('button', { name: 'Disable Google Calendar' });
    fireEvent.click(disableBtn);
    await waitFor(() => expect(mcp.updateMcpServer).toHaveBeenCalledWith('s-cal', { enabled: false }));
    await waitFor(() => expect(apps.listApps).toHaveBeenCalledTimes(2));
  });

  it('shows an Off pill and inline Enable action on a disabled OAuth row', async () => {
    const disabledCal: CatalogApp = {
      ...base,
      id: 'google-calendar',
      name: 'Google Calendar',
      connection: {
        server_id: 's-cal',
        name: 'google_calendar',
        url: null,
        auth_type: 'oauth',
        status: 'connected',
        account: 'bob@gmail.com',
        enabled: false,
      },
    };
    apps.listApps.mockResolvedValue(listing({ apps: [disabledCal] }));
    mcp.updateMcpServer.mockResolvedValue({ ...own, id: 's-cal', enabled: true });
    mcp.listMcpServerTools.mockResolvedValue({
      connected: true,
      error: null,
      tools: [{ name: 'list_events', description: '', read_only: true }],
    });

    render(<ConnectionsList />);
    expect(await screen.findByText('Off')).toBeInTheDocument();
    expect(screen.queryByText('Connected')).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /^Disable/ })).not.toBeInTheDocument();

    // Expand the row first so enabling a connected OAuth app refreshes its tools.
    fireEvent.click(screen.getByRole('button', { name: 'Google Calendar details' }));
    expect(mcp.listMcpServerTools).not.toHaveBeenCalled();

    apps.listApps.mockResolvedValue(listing({
      apps: [{ ...disabledCal, connection: { ...disabledCal.connection!, enabled: true } }],
    }));
    fireEvent.click(screen.getByRole('button', { name: 'Enable Google Calendar' }));
    await waitFor(() => expect(mcp.updateMcpServer).toHaveBeenCalledWith('s-cal', { enabled: true }));
    expect(await screen.findByText('list_events')).toBeInTheDocument();
  });

  it('highlights the row matching the ?server= query parameter', async () => {
    render(
      <MemoryRouter initialEntries={['/settings/apps?server=s-gh']}>
        <ConnectionsList />
      </MemoryRouter>,
    );
    const ghDetails = await screen.findByRole('button', { name: 'GitHub details' });
    const calDetails = screen.getByRole('button', { name: 'Google Calendar details' });
    expect(ghDetails.closest('[data-highlighted]')).toHaveAttribute('data-highlighted', 'true');
    expect(calDetails.closest('[data-highlighted]')).toBeNull();
  });
});


describe('ConnectionsList row actions', () => {
  const staleGithub: CatalogApp = {
    ...base, id: 'github', name: 'GitHub', provider: 'github',
    connection: { server_id: 's-gh', name: 'github', url: null, auth_type: 'oauth', status: 'needs_reauth', account: 'bob', enabled: true },
  };
  const serverError = (detail: string) => ({ isAxiosError: true, response: { status: 500, data: { detail } } });

  it('keeps each row busy on its own: one row in flight does not lock or unlock another', async () => {
    apps.listApps.mockResolvedValue(listing({ apps: [listing().apps[1], staleGithub] }));
    const pending: Record<string, (v: unknown) => void> = {};
    mcp.updateMcpServer.mockImplementation((id: string) => new Promise((r) => { pending[id] = r; }));
    render(<ConnectionsList />);

    const cal = await screen.findByRole('button', { name: 'Disable Google Calendar' });
    const gh = screen.getByRole('button', { name: 'Disable GitHub' });
    fireEvent.click(cal);
    await waitFor(() => expect(cal).toBeDisabled());
    expect(gh).toBeEnabled();
    fireEvent.click(gh);
    await waitFor(() => expect(gh).toBeDisabled());
    expect(mcp.updateMcpServer).toHaveBeenCalledWith('s-cal', { enabled: false });
    expect(mcp.updateMcpServer).toHaveBeenCalledWith('s-gh', { enabled: false });

    // The calendar finishing must not unlock GitHub, which is still waiting.
    pending['s-cal']({});
    await waitFor(() => expect(screen.getByRole('button', { name: 'Disable Google Calendar' })).toBeEnabled());
    expect(screen.getByRole('button', { name: 'Disable GitHub' })).toBeDisabled();
    pending['s-gh']({});
    await waitFor(() => expect(screen.getByRole('button', { name: 'Disable GitHub' })).toBeEnabled());
  });

  it('stays busy until the list has reloaded', async () => {
    mcp.updateMcpServer.mockResolvedValue({});
    render(<ConnectionsList />);
    const cal = await screen.findByRole('button', { name: 'Disable Google Calendar' });
    let reloaded: (v: unknown) => void = () => undefined;
    apps.listApps.mockReturnValueOnce(new Promise((r) => { reloaded = r; }));
    fireEvent.click(cal);
    await waitFor(() => expect(mcp.updateMcpServer).toHaveBeenCalled());
    await waitFor(() => expect(apps.listApps).toHaveBeenCalledTimes(2));
    expect(cal).toBeDisabled();
    reloaded(listing());
    await waitFor(() => expect(screen.getByRole('button', { name: 'Disable Google Calendar' })).toBeEnabled());
  });

  it('sends one request for a double click on Disable', async () => {
    mcp.updateMcpServer.mockResolvedValue({});
    render(<ConnectionsList />);
    const cal = await screen.findByRole('button', { name: 'Disable Google Calendar' });
    fireEvent.click(cal);
    fireEvent.click(cal);
    await waitFor(() => expect(apps.listApps).toHaveBeenCalledTimes(2));
    expect(mcp.updateMcpServer).toHaveBeenCalledTimes(1);
  });

  it('shows the error when Disable fails and frees the row again', async () => {
    mcp.updateMcpServer.mockRejectedValue(serverError('Server unreachable'));
    render(<ConnectionsList />);
    fireEvent.click(await screen.findByRole('button', { name: 'Disable Google Calendar' }));
    expect(await screen.findByText('Server unreachable')).toBeInTheDocument();
    await waitFor(() => expect(screen.getByRole('button', { name: 'Disable Google Calendar' })).toBeEnabled());
  });

  it('shows the error when Enable fails', async () => {
    const off: CatalogApp = { ...listing().apps[1], connection: { ...listing().apps[1].connection!, status: 'connected', enabled: false } };
    apps.listApps.mockResolvedValue(listing({ apps: [off] }));
    mcp.updateMcpServer.mockRejectedValue(serverError('Could not turn it on'));
    render(<ConnectionsList />);
    fireEvent.click(await screen.findByRole('button', { name: 'Enable Google Calendar' }));
    expect(await screen.findByText('Could not turn it on')).toBeInTheDocument();
    expect(mcp.listMcpServerTools).not.toHaveBeenCalled();
  });

  it('disables a stale custom OAuth server by its server id', async () => {
    const tracker: McpServer = { ...own, id: 's-custom', ref: 's-custom', name: 'tracker', auth_type: 'oauth', header_names: [] };
    mcp.listMcpServers.mockResolvedValue({ ...noServers, servers: [tracker] });
    apps.listApps.mockResolvedValue(listing({
      apps: [],
      custom: [{ server_id: 's-custom', name: 'tracker', url: 'https://mcp.example.com/mcp', auth_type: 'oauth', status: 'needs_reauth', account: 'bob', enabled: true }],
    }));
    mcp.updateMcpServer.mockResolvedValue({});
    render(<ConnectionsList />);
    expect(await screen.findByRole('button', { name: 'Reconnect tracker' })).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Disable tracker' }));
    await waitFor(() => expect(mcp.updateMcpServer).toHaveBeenCalledWith('s-custom', { enabled: false }));
  });

  it('scrolls the ?server= row into view once', async () => {
    const scrollIntoView = vi.fn();
    const orig = Element.prototype.scrollIntoView;
    Element.prototype.scrollIntoView = scrollIntoView;
    try {
      render(
        <MemoryRouter initialEntries={['/settings/apps?server=s-gh']}>
          <ConnectionsList />
        </MemoryRouter>,
      );
      const gh = await screen.findByRole('button', { name: 'GitHub details' });
      await waitFor(() => expect(scrollIntoView).toHaveBeenCalledTimes(1));
      expect((scrollIntoView.mock.contexts[0] as Element).contains(gh)).toBe(true);
    } finally {
      Element.prototype.scrollIntoView = orig;
    }
  });
});
