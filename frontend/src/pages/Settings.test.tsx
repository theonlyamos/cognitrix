import { render, screen, fireEvent, waitFor, within } from '@testing-library/react';
import { MemoryRouter, Route, Routes, useLocation } from 'react-router-dom';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { ThemeProvider } from '@/context/ThemeContext';
import Settings from './Settings';
import { isSendKey } from '@/lib/preferences';

const keys = vi.hoisted(() => ({
  listProviderKeys: vi.fn(),
  saveProviderKey: vi.fn(),
  removeProviderKey: vi.fn(),
  testProviderKey: vi.fn(),
}));

vi.mock('@/lib/providerKeys', () => keys);

const appSettings = vi.hoisted(() => ({
  getAppSettings: vi.fn(),
  saveAppSettings: vi.fn(),
}));

vi.mock('@/lib/appSettings', () => appSettings);

const setting = (name: string, label: string, extra = {}) => ({
  name, label, help: '', kind: 'text', value: '', default: '', placeholder: '', restart: false, multiline: false, options: [], ...extra,
});

vi.mock('@/context/AppContext', () => ({
  useUser: () => ({ user: { id: 'u1', name: 'Ada', email: 'ada@example.com' }, logout: vi.fn() }),
}));

vi.mock('@/hooks/useSystemInfo', () => ({
  useSystemInfo: () => ({
    info: { version: '0.4.0', database: 'sqlite', task_queue: 'filesystem', worker_running: false, data_folder: '/data', working_folder: '/work' },
    reload: vi.fn(),
  }),
}));

// Heavy cards are covered by their own tests.
vi.mock('@/components/connections/ConnectionsList', () => ({ ConnectionsList: () => <p>Connections list</p> }));
vi.mock('@/components/CredentialsCard', () => ({ CredentialsCard: () => <p>Credentials card</p> }));
vi.mock('@/components/ChatChannelsCard', () => ({ ChatChannelsCard: () => <p>Chat apps card</p> }));
vi.mock('@/components/VoiceSettingsCard', () => ({ VoiceSettingsCard: () => <p>Voice card</p> }));

function Where() {
  const loc = useLocation();
  return <span data-testid="where">{loc.pathname + loc.hash}</span>;
}

function renderAt(path: string) {
  return render(
    <ThemeProvider>
      <MemoryRouter initialEntries={[path]}>
        <Routes>
          <Route path="/settings" element={<><Settings /><Where /></>} />
          <Route path="/settings/:section" element={<><Settings /><Where /></>} />
        </Routes>
      </MemoryRouter>
    </ThemeProvider>,
  );
}

const row = (id: string, source: string, extra = {}) => ({ id, source, env_var: `${id.toUpperCase()}_API_KEY`, hint: null, base_url: '', ...extra });

beforeEach(() => {
  Object.values(keys).forEach((fn) => fn.mockReset());
  Object.values(appSettings).forEach((fn) => fn.mockReset());
  appSettings.getAppSettings.mockResolvedValue({ can_edit: true, groups: [] });
  keys.listProviderKeys.mockResolvedValue({
    can_edit: true,
    providers: [row('openai', 'saved', { hint: '…1111' }), row('groq', 'none'), row('openrouter', 'saved', { hint: '…3f2a' })],
  });
  localStorage.clear();
});

describe('Settings', () => {
  it('has a section menu and opens each section at its own address', async () => {
    renderAt('/settings/appearance');
    const nav = screen.getByRole('navigation', { name: 'Settings sections' });
    expect(within(nav).getByRole('link', { name: /Appearance/ })).toHaveAttribute('aria-current', 'page');
    expect(screen.getByRole('heading', { name: 'Appearance' })).toBeInTheDocument();

    fireEvent.click(within(nav).getByRole('link', { name: /Connections/ }));
    expect(screen.getByTestId('where')).toHaveTextContent('/settings/apps');
    expect(await screen.findByText('Connections list')).toBeInTheDocument();
    // The rest of the page is one tab away, and each tab has its own address.
    expect(screen.getByRole('tab', { name: 'Apps and servers' })).toHaveAttribute('aria-selected', 'true');
    fireEvent.click(screen.getByRole('tab', { name: 'Saved sign-ins' }));
    expect(screen.getByTestId('where')).toHaveTextContent('/settings/apps#saved-sign-ins');
    expect(await screen.findByText('Credentials card')).toBeInTheDocument();
    expect(screen.queryByText('Connections list')).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('tab', { name: 'Chat apps' }));
    expect(await screen.findByText('Chat apps card')).toBeInTheDocument();

    fireEvent.click(within(nav).getByRole('link', { name: /Computers/ }));
    expect(screen.getByTestId('where')).toHaveTextContent('/settings/computers');
    expect(await screen.findByText('/work')).toBeInTheDocument();
  });

  it('hides desktop-only sections on the web and calls the engine a server', () => {
    renderAt('/settings/account');
    const nav = screen.getByRole('navigation', { name: 'Settings sections' });
    expect(within(nav).queryByRole('link', { name: /Desktop app/ })).not.toBeInTheDocument();
    expect(within(nav).getByRole('link', { name: /Server/ })).toHaveAttribute('href', '/settings/engine');
  });

  it('sends old #anchor links to the right section', async () => {
    renderAt('/settings#mcp-servers');
    await waitFor(() => expect(screen.getByTestId('where')).toHaveTextContent('/settings/apps#mcp-servers'));
  });

  it('redirects unknown sections to the menu', async () => {
    renderAt('/settings/nope');
    await waitFor(() => expect(screen.getByTestId('where')).toHaveTextContent(/^\/settings$/));
  });

  it('filters the menu with search, including words not in the titles', () => {
    renderAt('/settings/account');
    fireEvent.change(screen.getByLabelText('Search settings'), { target: { value: 'telegram' } });
    const nav = screen.getByRole('navigation', { name: 'Settings sections' });
    expect(within(nav).getAllByRole('link').map((a) => a.textContent)).toEqual(['Connections›']);
    fireEvent.change(screen.getByLabelText('Search settings'), { target: { value: 'zzz' } });
    expect(screen.getByText(/No settings match/)).toBeInTheDocument();
  });

  it('shows where each provider key comes from and saves a new one', async () => {
    keys.saveProviderKey.mockResolvedValue(row('groq', 'saved', { hint: '…9876' }));
    keys.testProviderKey.mockResolvedValue({ ok: true, message: 'Works. 12 models available.' });
    renderAt('/settings/models');

    expect(await screen.findByText('…1111')).toBeInTheDocument();
    expect(screen.getByText('…3f2a')).toBeInTheDocument();
    expect(screen.queryByText(/\.env/)).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: 'Add key' }));
    fireEvent.change(screen.getByLabelText('Groq API key'), { target: { value: 'gsk-new-9876' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save key' }));

    await waitFor(() => expect(keys.saveProviderKey).toHaveBeenCalledWith('groq', 'gsk-new-9876'));
    expect(await screen.findByText('Works. 12 models available.')).toBeInTheDocument();
    expect(screen.getByText('…9876')).toBeInTheDocument();
  });

  it('saves app-wide settings that used to be environment variables', async () => {
    appSettings.getAppSettings.mockResolvedValue({
      can_edit: true,
      groups: [{
        title: 'Web address',
        settings: [setting('COGNITRIX_PUBLIC_URL', 'Public address', { placeholder: 'https://cognitrix.example.com' })],
      }, {
        title: 'Safety',
        settings: [
          setting('COGNITRIX_AUTO_APPROVE', 'Approve every tool call', { kind: 'toggle', default: '0' }),
          setting('COGNITRIX_SMTP_PASSWORD', 'Password', { kind: 'secret', is_set: true, hint: '' }),
        ],
      }],
    });
    appSettings.saveAppSettings.mockImplementation(async () => ({ can_edit: true, groups: [] }));
    renderAt('/settings/advanced');

    expect(await screen.findByRole('heading', { name: 'Advanced' })).toBeInTheDocument();
    fireEvent.change(await screen.findByLabelText('Public address'), { target: { value: 'https://ai.example.com' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(appSettings.saveAppSettings).toHaveBeenCalledWith('advanced', { COGNITRIX_PUBLIC_URL: 'https://ai.example.com' }));
  });

  it('suggests model names for a text setting with options but still takes any name', async () => {
    appSettings.getAppSettings.mockResolvedValue({
      can_edit: true,
      groups: [{
        title: 'Tools and services',
        settings: [setting('COGNITRIX_GEMINI_IMAGE_MODEL', 'Gemini image model', {
          placeholder: 'gemini-nano-banana-2.1',
          options: [{ value: 'gemini-nano-banana-2.1', label: 'Nano Banana 2.1' }, { value: 'gemini-3-pro-image', label: 'Nano Banana Pro' }],
        })],
      }],
    });
    appSettings.saveAppSettings.mockResolvedValue({ can_edit: true, groups: [] });
    renderAt('/settings/advanced');

    const field = await screen.findByLabelText('Gemini image model');
    const list = document.getElementById(field.getAttribute('list') ?? '');
    expect([...(list?.querySelectorAll('option') ?? [])].map((o) => o.getAttribute('value')))
      .toEqual(['gemini-nano-banana-2.1', 'gemini-3-pro-image']);
    fireEvent.change(field, { target: { value: 'gemini-some-new-image' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(appSettings.saveAppSettings).toHaveBeenCalledWith('advanced', { COGNITRIX_GEMINI_IMAGE_MODEL: 'gemini-some-new-image' }));
  });

  it('never shows a saved secret, and removes one only on save', async () => {
    appSettings.getAppSettings.mockResolvedValue({
      can_edit: true,
      groups: [{ title: 'Email sending', settings: [setting('COGNITRIX_SMTP_PASSWORD', 'Password', { kind: 'secret', is_set: true, hint: '' })] }],
    });
    appSettings.saveAppSettings.mockResolvedValue({ can_edit: true, groups: [] });
    renderAt('/settings/advanced');

    expect(await screen.findByText('SET')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Remove' }));
    expect(screen.getByText('Removed when you save.')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(appSettings.saveAppSettings).toHaveBeenCalledWith('advanced', { COGNITRIX_SMTP_PASSWORD: '' }));
  });

  it('hides key editing from people who are not the admin', async () => {
    keys.listProviderKeys.mockResolvedValue({ can_edit: false, providers: [row('groq', 'none'), row('openrouter', 'saved', { hint: '…3f2a' })] });
    renderAt('/settings/models');
    expect(await screen.findByText(/Only the admin can change these keys/)).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Add key' })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Remove' })).not.toBeInTheDocument();
  });

  it('lets you pick system, light or dark theme and the send key', () => {
    renderAt('/settings/appearance');
    fireEvent.click(screen.getByRole('radio', { name: 'Dark' }));
    expect(document.documentElement).toHaveClass('dark');
    expect(localStorage.getItem('darkMode')).toBe('true');
    fireEvent.click(screen.getByRole('radio', { name: 'System' }));
    expect(localStorage.getItem('darkMode')).toBeNull();

    fireEvent.click(screen.getByRole('radio', { name: 'Ctrl+Enter' }));
    expect(localStorage.getItem('sendKey')).toBe('ctrl-enter');
    expect(screen.getByRole('radio', { name: 'Ctrl+Enter' })).toHaveAttribute('aria-checked', 'true');
  });
});

describe('isSendKey', () => {
  const press = (over: Partial<{ key: string; shiftKey: boolean; ctrlKey: boolean; metaKey: boolean }>) =>
    ({ key: 'Enter', shiftKey: false, ctrlKey: false, metaKey: false, ...over });

  it('sends on Enter by default and on Ctrl/Cmd+Enter when chosen', () => {
    expect(isSendKey(press({}), 'enter')).toBe(true);
    expect(isSendKey(press({ shiftKey: true }), 'enter')).toBe(false);
    expect(isSendKey(press({}), 'ctrl-enter')).toBe(false);
    expect(isSendKey(press({ ctrlKey: true }), 'ctrl-enter')).toBe(true);
    expect(isSendKey(press({ metaKey: true }), 'ctrl-enter')).toBe(true);
    expect(isSendKey(press({ key: 'a' }), 'enter')).toBe(false);
  });

  it('changes the password and keeps this device signed in', async () => {
    const { api } = await import('@/lib/api');
    const post = vi.spyOn(api, 'post').mockResolvedValue({ data: { access_token: 'fresh-token' } });
    renderAt('/settings/account');
    fireEvent.click(screen.getByRole('button', { name: 'Change' }));
    fireEvent.change(screen.getByLabelText('Current password'), { target: { value: 'old-password' } });
    fireEvent.change(screen.getByLabelText('New password'), { target: { value: 'new-password-1' } });
    fireEvent.change(screen.getByLabelText('Repeat new password'), { target: { value: 'different' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save password' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('different');
    expect(post).not.toHaveBeenCalled();

    fireEvent.change(screen.getByLabelText('Repeat new password'), { target: { value: 'new-password-1' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save password' }));
    expect(await screen.findByText(/Password changed/)).toBeInTheDocument();
    expect(post).toHaveBeenCalledWith('/auth/password', { current_password: 'old-password', new_password: 'new-password-1' });
    expect(localStorage.getItem('token')).toBe('fresh-token');
    post.mockRestore();
  });
});
