import { describe, expect, it, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import { CodingAgents } from './CodingAgents';

const { get, post, put, del } = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn(), put: vi.fn(), del: vi.fn() }));
vi.mock('@/lib/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/api')>()),
  api: { get, post, put, delete: del },
}));

const base = { path: '/x', busy: 0, job: null, manual: '', can_update: true, update_available: false };
const clis = [
  { ...base, key: 'claude-code', label: 'Claude Code', installed: true, version: '2.1.300', latest: '2.1.335', method: 'native', update_available: true, manual: 'claude update' },
  { ...base, key: 'codex', label: 'Codex', installed: true, version: '0.173.0', latest: '0.173.0', method: 'npm' },
  { ...base, key: 'gemini-cli', label: 'Gemini CLI', installed: true, version: '0.70.0', latest: '0.72.0', method: 'winget', can_update: false, update_available: true, manual: 'winget upgrade gemini-cli' },
  { ...base, key: 'copilot-cli', label: 'GitHub Copilot CLI', installed: false, version: null, latest: '1.0.120', method: null, path: null, can_update: false },
];

function serve(sandbox: object = { enabled: false, running: false, clis: [] }) {
  get.mockImplementation((url: string) => Promise.resolve({
    data: url === '/system/coding-clis' ? { clis, checked_at: Date.now() / 1000 }
      : url === '/system/coding-clis/sandbox' ? sandbox
        : { version: '0.7.0', desktop: true, harnesses: ['claude-code', 'codex', 'gemini-cli'] },
  }));
}

beforeEach(() => {
  get.mockReset();
  post.mockReset();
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
    expect(screen.getByText('winget upgrade gemini-cli')).toBeInTheDocument();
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

  it('signs Codex in with a ChatGPT device code and Gemini CLI with a pasted Google code', async () => {
    const off = { saved: false, hint: '', saved_at: null, login: null };
    let codex: object = { harness: 'codex', kind: 'codex', ...off };
    const gemini = { harness: 'gemini-cli', kind: 'google', ...off };
    const state = () => ({ data: { clis: { codex, gemini } } });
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
      if (url.endsWith('/gemini/login')) {
        // An answer about Gemini carrying an older Codex row: only Gemini's row is taken from it.
        return Promise.resolve({ data: { clis: { codex: { harness: 'codex', kind: 'codex', ...off },
          gemini: { ...gemini, login: { ...waiting, url: 'https://accounts.google.com/x', code: '' } } } } });
      }
      return Promise.resolve({ data: { clis: { codex, gemini: { ...gemini, saved: true, hint: 'me@example.com', plan: 'Gemini Code Assist' } } } });
    });
    render(<CodingAgents />);
    fireEvent.click(await screen.findByRole('button', { name: 'Sign in with ChatGPT' }));
    // What agents get is said before anyone signs in.
    expect(screen.getAllByText(/Agents never get this sign-in/)).toHaveLength(2);
    expect(await screen.findByText('ABCD-1234')).toBeInTheDocument();
    expect(screen.getByRole('link', { name: 'https://auth.openai.com/codex/device' })).toBeInTheDocument();
    expect(screen.getByText(/Waiting for you to finish/)).toBeInTheDocument();
    // The sandbox finishes it: Settings looks in until it's saved.
    codex = { harness: 'codex', kind: 'codex', saved: true, hint: 'me@example.com', plan: 'ChatGPT Plus', saved_at: 'x', login: null };
    expect(await screen.findByText(/signed in as me@example.com \(ChatGPT Plus\)/, {}, { timeout: 5000 })).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: 'Sign in with Google' }));
    expect(await screen.findByRole('link', { name: "Open Google's sign-in page" })).toHaveAttribute('href', 'https://accounts.google.com/x');
    expect(screen.getByText(/signed in as me@example.com \(ChatGPT Plus\)/)).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText('Code from Google'), { target: { value: ' 4/abc ' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(post).toHaveBeenCalledWith('/computer/sandbox/plan-signins/gemini/code', { code: ' 4/abc ' }));
    expect(await screen.findByText(/Gemini CLI in your sandbox runs on your plan, signed in as me@example.com/)).toBeInTheDocument();
  }, 10000);
});
