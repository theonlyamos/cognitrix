import { describe, expect, it, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import { AddServerModal } from './AddServerModal';
import type { McpServer } from '@/lib/mcp';

const mcp = vi.hoisted(() => ({
  addMcpServer: vi.fn(),
  updateMcpServer: vi.fn(),
  checkMcpServer: vi.fn(),
}));
const apps = vi.hoisted(() => ({
  addCustomApp: vi.fn(),
  signInWithBrowser: vi.fn(),
}));

vi.mock('@/lib/mcp', async (importOriginal) => ({ ...(await importOriginal<typeof import('@/lib/mcp')>()), ...mcp }));
vi.mock('@/lib/apps', async (importOriginal) => ({ ...(await importOriginal<typeof import('@/lib/apps')>()), ...apps }));

const reachable = {
  connected: true, error: null, needs_sign_in: false, ms: 210,
  tools: [
    { name: 'list_tickets', description: '', read_only: true, asks_first: false },
    { name: 'delete_ticket', description: '', read_only: false, asks_first: true },
  ],
};

const onSaved = vi.fn();

function open(props: Partial<Parameters<typeof AddServerModal>[0]> = {}) {
  return render(<AddServerModal open canAddLocal canAddShared={false} onClose={vi.fn()} onSaved={onSaved} {...props} />);
}

const paste = (text: string) =>
  fireEvent.change(screen.getByLabelText('Paste an address, a command or a JSON config'), { target: { value: text } });

beforeEach(() => {
  [...Object.values(mcp), ...Object.values(apps), onSaved].forEach((fn) => fn.mockReset());
  mcp.addMcpServer.mockResolvedValue({});
  mcp.updateMcpServer.mockResolvedValue({});
  apps.signInWithBrowser.mockImplementation(async (start: () => Promise<unknown>) => {
    await start();
    return { status: 'done', error: null };
  });
});

describe('AddServerModal', () => {
  it('fills the form from a pasted address and keeps Advanced settings folded away', () => {
    open();
    expect(screen.getByRole('button', { name: /Advanced settings/ })).toHaveAttribute('aria-expanded', 'false');
    expect(screen.queryByLabelText('Connection type')).not.toBeInTheDocument();
    paste('https://mcp.tracker.dev/mcp');
    expect(screen.getByRole('status')).toHaveTextContent('Web address');
    expect(screen.getByLabelText(/^Address/)).toHaveValue('https://mcp.tracker.dev/mcp');
    expect(screen.getByLabelText(/^Name/)).toHaveValue('tracker');
    fireEvent.click(screen.getByRole('button', { name: /Advanced settings/ }));
    expect(screen.getByLabelText('Connection type')).toHaveValue('auto');
    expect(screen.getByLabelText('Sign-in')).toHaveValue('auto');
    expect(screen.getByLabelText('Headers name 1')).toBeInTheDocument();
  });

  it('tests the connection, shows what the tools may do, then adds without a sign-in window', async () => {
    mcp.checkMcpServer.mockResolvedValue(reachable);
    open();
    paste('https://mcp.tracker.dev/mcp');
    fireEvent.click(screen.getByRole('button', { name: 'Test connection' }));
    expect(await screen.findByText('tracker is reachable')).toBeInTheDocument();
    expect(screen.getByText('Answered in 210 ms')).toBeInTheDocument();
    expect(screen.getByText('1 tool runs without asking')).toBeInTheDocument();
    expect(screen.getByText('1 tool asks you first')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Test again' })).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: 'Add server' }));
    await waitFor(() => expect(mcp.addMcpServer).toHaveBeenCalledWith(expect.objectContaining({
      name: 'tracker', transport: 'auto', url: 'https://mcp.tracker.dev/mcp', timeout: 30, tool_timeout: null, shared: false,
    })));
    expect(apps.signInWithBrowser).not.toHaveBeenCalled();
    expect(onSaved).toHaveBeenCalledWith();
  });

  it('signs in through the browser when the server asks for it', async () => {
    mcp.checkMcpServer.mockResolvedValue({ connected: false, tools: [], error: null, needs_sign_in: true, ms: null });
    apps.addCustomApp.mockResolvedValue({ connection: { server_id: 's1' }, flow: { flow_id: 'f', authorize_url: 'https://auth.example.com' } });
    open();
    paste('https://mcp.tracker.dev/mcp');
    fireEvent.click(screen.getByRole('button', { name: 'Add server' }));
    await waitFor(() => expect(apps.addCustomApp).toHaveBeenCalledWith('tracker', 'https://mcp.tracker.dev/mcp', expect.objectContaining({ timeout: 30 })));
    expect(mcp.addMcpServer).not.toHaveBeenCalled();
    await waitFor(() => expect(onSaved).toHaveBeenCalledWith());
  });

  it('reads a pasted command and saves its arguments, folder and time limits', async () => {
    open();
    paste('DATABASE_URL=postgres://x npx -y @modelcontextprotocol/server-postgres --read-only');
    expect(screen.getByRole('status')).toHaveTextContent('Command on this computer');
    expect(screen.getByLabelText(/^Command/)).toHaveValue('npx');
    expect(screen.getByRole('button', { name: /Advanced settings/ })).toHaveTextContent('3 arguments');
    fireEvent.click(screen.getByRole('button', { name: /Advanced settings/ }));
    expect(screen.getByLabelText('Environment variables name 1')).toHaveValue('DATABASE_URL');
    fireEvent.click(screen.getByRole('button', { name: 'Remove argument --read-only' }));
    fireEvent.change(screen.getByLabelText(/^Working folder/), { target: { value: '~/shop' } });
    fireEvent.change(screen.getByLabelText('Let a tool run for'), { target: { value: '2' } });
    fireEvent.click(screen.getByRole('switch', { name: 'Start it again if it stops' }));
    fireEvent.click(screen.getByRole('button', { name: 'Add server' }));
    await waitFor(() => expect(mcp.addMcpServer).toHaveBeenCalledWith(expect.objectContaining({
      name: 'postgres', transport: 'stdio', command: 'npx', args: ['-y', '@modelcontextprotocol/server-postgres'],
      env: { DATABASE_URL: 'postgres://x' }, cwd: '~/shop', tool_timeout: 120, restart: false,
    })));
  });

  it('tells someone who is not an admin that commands are not for them', () => {
    open({ canAddLocal: false });
    expect(screen.queryByRole('radiogroup', { name: 'Kind of server' })).not.toBeInTheDocument();
    paste('npx -y some-mcp');
    expect(screen.getByRole('alert')).toHaveTextContent('Only an admin can add servers that run a command');
    expect(screen.getByRole('button', { name: 'Add server' })).toBeDisabled();
  });

  it('reads a JSON config and says when it holds more than one server', () => {
    open();
    paste(JSON.stringify({ mcpServers: { memory: { command: 'npx', args: ['-y', 'server-memory'] }, other: { url: 'https://x.example.com/mcp' } } }));
    expect(screen.getByRole('status')).toHaveTextContent('The config has 2 servers. We filled in the first one, memory.');
    paste('{ nope');
    expect(screen.getByText(/We couldn’t read that/)).toBeInTheDocument();
  });

  it('keeps saved header values when editing unless a new one is typed', async () => {
    const server: McpServer = {
      id: 'srv-1', ref: 'srv-1', name: 'notion', description: 'Docs', transport: 'http', url: 'https://mcp.example.com/mcp',
      command: null, args: [], header_names: ['Authorization'], env_names: [], timeout: 45, tool_timeout: 300, enabled: true,
      shared: false, source: 'database', can_edit: true, connected: false,
    };
    open({ server });
    expect(screen.getByRole('dialog', { name: 'Edit notion' })).toBeInTheDocument();
    expect(screen.queryByLabelText('Paste an address, a command or a JSON config')).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: /Advanced settings/ }));
    expect(screen.getByLabelText('Headers value 1')).toHaveAttribute('placeholder', 'Saved. Leave blank to keep');
    expect(screen.getByLabelText('Let a tool run for')).toHaveValue('5');
    fireEvent.click(screen.getByRole('button', { name: '+ Add header' }));
    fireEvent.change(screen.getByLabelText('Headers name 2'), { target: { value: 'X-Team' } });
    fireEvent.change(screen.getByLabelText('Headers value 2'), { target: { value: 'acme' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(mcp.updateMcpServer).toHaveBeenCalledWith('srv-1', expect.objectContaining({
      headers: { Authorization: '***', 'X-Team': 'acme' }, timeout: 45, tool_timeout: 300,
    })));
  });

  it('drops a test answer that belongs to an address changed while it ran', async () => {
    let answer: (value: unknown) => void = () => {};
    mcp.checkMcpServer.mockReturnValueOnce(new Promise((resolve) => { answer = resolve; }));
    mcp.checkMcpServer.mockResolvedValue({ connected: false, tools: [], error: null, needs_sign_in: true, ms: null });
    apps.addCustomApp.mockResolvedValue({ connection: { server_id: 's1' }, flow: null });
    open();
    paste('https://mcp.tracker.dev/mcp');
    fireEvent.click(screen.getByRole('button', { name: 'Test connection' }));
    fireEvent.change(screen.getByLabelText(/^Address/), { target: { value: 'https://mcp.other.dev/mcp' } });
    answer(reachable);
    await waitFor(() => expect(screen.getByRole('button', { name: 'Test connection' })).toBeEnabled());
    expect(screen.queryByText(/is reachable/)).not.toBeInTheDocument();
    // Adding asks the second server whether it wants a sign-in, instead of trusting the first answer.
    fireEvent.click(screen.getByRole('button', { name: 'Add server' }));
    await waitFor(() => expect(apps.addCustomApp).toHaveBeenCalled());
    expect(mcp.addMcpServer).not.toHaveBeenCalled();
  });

  it('empties the form when a second paste cannot be read, so the first is not added', () => {
    open();
    paste('npx -y @acme/server-billing');
    expect(screen.getByRole('button', { name: 'Add server' })).toBeEnabled();
    paste('npx "unfinished\nsecond line');
    expect(screen.getByText(/We couldn’t read that/)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Add server' })).toBeDisabled();
  });

  it('keeps the chosen connection type and sign-in when adding with an OAuth app', async () => {
    apps.addCustomApp.mockResolvedValue({ connection: { server_id: 's1' }, flow: null });
    open();
    paste('https://mcp.tracker.dev/events');
    fireEvent.click(screen.getByRole('button', { name: /Advanced settings/ }));
    fireEvent.change(screen.getByLabelText('Connection type'), { target: { value: 'sse' } });
    fireEvent.change(screen.getByLabelText('Sign-in'), { target: { value: 'own' } });
    fireEvent.change(screen.getByLabelText(/^Client ID/), { target: { value: 'abc' } });
    fireEvent.click(screen.getByRole('button', { name: 'Add server' }));
    await waitFor(() => expect(apps.addCustomApp).toHaveBeenCalledWith('tracker', 'https://mcp.tracker.dev/events',
      expect.objectContaining({ transport: 'sse', sign_in: true, client_id: 'abc' })));
    expect(mcp.checkMcpServer).not.toHaveBeenCalled();
  });

  it('adds nothing when Cancel is pressed while it checks for a sign-in', async () => {
    let answer: (value: unknown) => void = () => {};
    mcp.checkMcpServer.mockReturnValueOnce(new Promise((resolve) => { answer = resolve; }));
    const props = { canAddLocal: true, canAddShared: false, onClose: vi.fn(), onSaved };
    const view = render(<AddServerModal open {...props} />);
    paste('https://mcp.tracker.dev/mcp');
    fireEvent.click(screen.getByRole('button', { name: 'Add server' }));
    await waitFor(() => expect(mcp.checkMcpServer).toHaveBeenCalled());
    // Cancel, then open the dialog again for another server.
    view.rerender(<AddServerModal open={false} {...props} />);
    view.rerender(<AddServerModal open {...props} />);
    paste('https://mcp.other.dev/mcp');
    answer({ connected: true, tools: [], error: null, needs_sign_in: false, ms: 5 });
    await new Promise((r) => setTimeout(r, 20));
    expect(mcp.addMcpServer).not.toHaveBeenCalled();
    expect(apps.addCustomApp).not.toHaveBeenCalled();
    expect(onSaved).not.toHaveBeenCalled();
    // The dialog open now is untouched and ready.
    expect(screen.getByLabelText(/^Address/)).toHaveValue('https://mcp.other.dev/mcp');
    expect(screen.getByRole('button', { name: 'Add server' })).toBeEnabled();
  });

  it('checks a shared server as shared when Add looks for a sign-in', async () => {
    mcp.checkMcpServer.mockResolvedValue({ connected: true, tools: [], error: null, needs_sign_in: false, ms: 5 });
    open({ canAddShared: true });
    paste('https://mcp.tracker.dev/mcp');
    fireEvent.click(screen.getByRole('button', { name: /Advanced settings/ }));
    fireEvent.click(screen.getByRole('switch', { name: /Share with everyone/ }));
    fireEvent.click(screen.getByRole('button', { name: 'Add server' }));
    await waitFor(() => expect(mcp.addMcpServer).toHaveBeenCalledWith(expect.objectContaining({ shared: true })));
    expect(mcp.checkMcpServer).toHaveBeenCalledWith(expect.objectContaining({ shared: true }));
  });

  it('signs in with an OAuth app even when an Authorization header was typed', async () => {
    apps.addCustomApp.mockResolvedValue({ connection: { server_id: 's1' }, flow: null });
    open();
    paste('{"url":"https://mcp.tracker.dev/mcp","headers":{"Authorization":"Bearer old","X-Team":"acme"}}');
    fireEvent.click(screen.getByRole('button', { name: /Advanced settings/ }));
    fireEvent.change(screen.getByLabelText('Sign-in'), { target: { value: 'own' } });
    fireEvent.change(screen.getByLabelText(/^Client ID/), { target: { value: 'abc' } });
    fireEvent.click(screen.getByRole('button', { name: 'Add server' }));
    await waitFor(() => expect(apps.addCustomApp).toHaveBeenCalledWith('tracker', 'https://mcp.tracker.dev/mcp', expect.objectContaining({ sign_in: true })));
    expect(mcp.addMcpServer).not.toHaveBeenCalled();
    // The sign-in takes the place of the typed token; other headers are kept.
    await waitFor(() => expect(mcp.updateMcpServer).toHaveBeenCalledWith('s1', { headers: { 'X-Team': 'acme' } }));
  });

  it('keeps time limits and "start again" from a pasted Cognitrix config', async () => {
    open();
    paste(JSON.stringify({ servers: [{ name: 'files', transport: 'stdio', command: 'npx', args: ['server-files'], timeout: 75, tool_timeout: 15, restart: false }] }));
    fireEvent.click(screen.getByRole('button', { name: 'Add server' }));
    await waitFor(() => expect(mcp.addMcpServer).toHaveBeenCalledWith(expect.objectContaining({
      name: 'files', timeout: 75, tool_timeout: 15, restart: false,
    })));
  });

  it('saves a short tool time limit back unchanged when it was not touched', async () => {
    const server: McpServer = {
      id: 'srv-2', ref: 'srv-2', name: 'quick', description: '', transport: 'http', url: 'https://mcp.example.com/mcp',
      command: null, args: [], header_names: [], env_names: [], timeout: 30, tool_timeout: 10, enabled: true,
      shared: false, source: 'database', can_edit: true, connected: false,
    };
    open({ server });
    fireEvent.change(screen.getByLabelText('Description'), { target: { value: 'Fast lookups' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(mcp.updateMcpServer).toHaveBeenCalledWith('srv-2', expect.objectContaining({ description: 'Fast lookups', tool_timeout: 10 })));
  });
});
