import { beforeEach, describe, expect, it, vi } from 'vitest';
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import Login from './Login';

const { get, post, del, login, onDesktop, terminalToken, openExternal } = vi.hoisted(() => ({
  get: vi.fn(), post: vi.fn(), del: vi.fn(), login: vi.fn(), onDesktop: { value: false },
  terminalToken: vi.fn(), openExternal: vi.fn(),
}));
vi.mock('@/lib/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/api')>()),
  api: { get, post, delete: del },
}));
vi.mock('@/lib/desktop', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/desktop')>()),
  isDesktop: () => onDesktop.value,
  desktop: { openExternal, terminalToken },
}));
vi.mock('@/context/AppContext', () => ({ useUser: () => ({ login }) }));
vi.mock('@/components/OAuthButtons', () => ({ default: ({ first }: { first?: React.ReactNode }) => <div>{first}</div> }));
vi.mock('@/components/ThemeToggle', () => ({ ThemeToggle: () => null }));

const OWNER = { user: { name: 'Ama', email: 'me@this-device.local' }, access_token: 'tok' };

beforeEach(() => {
  [get, post, del, login, terminalToken, openExternal].forEach((fn) => fn.mockReset());
  onDesktop.value = false;
  localStorage.clear();
  sessionStorage.clear();
  terminalToken.mockResolvedValue('app-token');
  del.mockResolvedValue({ data: {} });
  get.mockResolvedValue({ data: { first_run: true, this_device: 'DESKTOP-7Q2', code_sign_in: true } });
  post.mockImplementation(async (url: string) => {
    if (url === '/auth/nearby') return { data: { found: [{ device: 'd1', name: 'Studio PC', address: '192.168.1.20:48215', via: 'network', pairing: true }] } };
    if (url === '/auth/start-here') return { data: OWNER };
    if (url === '/devices/join') return { data: { state: 'connecting', address: '192.168.1.20:48215' } };
    return { data: {} };
  });
});

const show = () => render(
  <MemoryRouter initialEntries={['/']}>
    <Routes>
      <Route path="/" element={<Login />} />
      <Route path="/signup" element={<p>sign up page</p>} />
      <Route path="/dashboard" element={<p>dashboard</p>} />
    </Routes>
  </MemoryRouter>,
);

describe('First run on a new device', () => {
  it('offers the three ways in and names a device it found nearby', async () => {
    show();
    expect(await screen.findByText('Every device is a whole Cognitrix.')).toBeInTheDocument();
    expect(screen.getByRole('radio', { name: /Start fresh here/ })).toHaveAttribute('aria-checked', 'true');
    expect(screen.getByRole('radio', { name: /Pair with my devices/ })).toBeInTheDocument();
    expect(screen.getByRole('radio', { name: /Join a team install/ })).toBeInTheDocument();
    expect(await screen.findByText('Studio PC is on this network')).toBeInTheDocument();
  });

  it('in the desktop app a name is enough to start fresh', async () => {
    onDesktop.value = true;
    show();
    fireEvent.click(await screen.findByRole('button', { name: 'Continue' }));
    expect(screen.queryByLabelText('Email')).toBeNull();
    fireEvent.change(screen.getByLabelText('Your name'), { target: { value: 'Ama' } });
    fireEvent.click(screen.getByRole('button', { name: 'Start using Cognitrix' }));
    await waitFor(() => expect(post).toHaveBeenCalledWith('/auth/start-here', { name: 'Ama' },
      { headers: { 'X-Cognitrix-Desktop-Token': 'app-token' } }));
    expect(login).toHaveBeenCalledWith(OWNER.user, 'tok');
  });

  it('in a browser it also asks for an email and password', async () => {
    show();
    fireEvent.click(await screen.findByRole('button', { name: 'Continue' }));
    fireEvent.change(screen.getByLabelText('Your name'), { target: { value: 'Ama' } });
    fireEvent.change(screen.getByLabelText('Email'), { target: { value: 'ama@example.com' } });
    fireEvent.change(screen.getByLabelText(/^Password/), { target: { value: 'long-enough-1' } });
    fireEvent.click(screen.getByRole('button', { name: 'Start using Cognitrix' }));
    await waitFor(() => expect(post).toHaveBeenCalledWith('/auth/start-here',
      { name: 'Ama', email: 'ama@example.com', password: 'long-enough-1' }, { headers: {} }));
  });

  it('pairs with a code, shows the check number, and opens once joined', async () => {
    onDesktop.value = true;
    get.mockImplementation(async (url: string) => {
      if (url === '/devices/join') return { data: { state: 'waiting', check: '4192', name: 'Studio PC' } };
      return { data: { first_run: true, this_device: 'DESKTOP-7Q2', code_sign_in: true } };
    });
    show();
    fireEvent.click(await screen.findByRole('radio', { name: /Pair with my devices/ }));
    fireEvent.click(screen.getByRole('button', { name: 'Continue' }));
    fireEvent.change(screen.getByLabelText('Your name'), { target: { value: 'Ama' } });
    await waitFor(() => expect(screen.getByLabelText('Device address')).toHaveValue('192.168.1.20:48215'));
    fireEvent.change(screen.getByLabelText('Pairing code'), { target: { value: 'k7q4mx2p' } });
    fireEvent.click(screen.getByRole('button', { name: 'Pair' }));
    await waitFor(() => expect(post).toHaveBeenCalledWith('/devices/join',
      { address: '192.168.1.20:48215', code: 'K7Q4-MX2P', fresh: false }, { headers: { Authorization: 'Bearer tok' } }));
    expect(login).not.toHaveBeenCalled(); // not until the pairing is done
    expect(await screen.findByLabelText('Check number 4192', {}, { timeout: 4000 })).toBeInTheDocument();

    get.mockImplementation(async () => ({ data: { state: 'joined', name: 'Studio PC' } }));
    await waitFor(() => expect(login).toHaveBeenCalledWith(OWNER.user, 'tok'), { timeout: 4000 });
  });

  it('stops pairing when the numbers do not match', async () => {
    get.mockImplementation(async (url: string) => {
      if (url === '/devices/join') return { data: { state: 'waiting', check: '4192', name: 'Studio PC' } };
      return { data: { first_run: true, code_sign_in: true } };
    });
    onDesktop.value = true;
    show();
    fireEvent.click(await screen.findByRole('radio', { name: /Pair with my devices/ }));
    fireEvent.click(screen.getByRole('button', { name: 'Continue' }));
    fireEvent.change(screen.getByLabelText('Your name'), { target: { value: 'Ama' } });
    fireEvent.change(screen.getByLabelText('Device address'), { target: { value: '10.0.0.4' } });
    fireEvent.change(screen.getByLabelText('Pairing code'), { target: { value: 'K7Q4MX2P' } });
    fireEvent.click(screen.getByRole('button', { name: 'Pair' }));
    fireEvent.click(await screen.findByRole('button', { name: /They don't match/ }, { timeout: 4000 }));
    await waitFor(() => expect(del).toHaveBeenCalledWith('/devices/join', { headers: { Authorization: 'Bearer tok' } }));
    expect(await screen.findByText(/Stopped/)).toBeInTheDocument();
  });

  it('keeps the account made for a failed pairing, so starting fresh after Back still works', async () => {
    onDesktop.value = true;
    get.mockImplementation(async (url: string) => {
      if (url === '/devices/join') return { data: { state: 'failed', message: 'That code has expired.' } };
      return { data: { first_run: true, code_sign_in: true } };
    });
    show();
    fireEvent.click(await screen.findByRole('radio', { name: /Pair with my devices/ }));
    fireEvent.click(screen.getByRole('button', { name: 'Continue' }));
    fireEvent.change(screen.getByLabelText('Your name'), { target: { value: 'Ama' } });
    fireEvent.change(screen.getByLabelText('Device address'), { target: { value: '10.0.0.4' } });
    fireEvent.change(screen.getByLabelText('Pairing code'), { target: { value: 'K7Q4MX2P' } });
    fireEvent.click(screen.getByRole('button', { name: 'Pair' }));
    expect(await screen.findByText('That code has expired.', {}, { timeout: 4000 })).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: /Back/ }));
    fireEvent.click(screen.getByRole('radio', { name: /Start fresh here/ }));
    fireEvent.click(screen.getByRole('button', { name: 'Continue' }));
    expect(screen.queryByLabelText('Your name')).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'Start using Cognitrix' }));
    await waitFor(() => expect(login).toHaveBeenCalledWith(OWNER.user, 'tok'));
    expect(post.mock.calls.filter(([url]) => url === '/auth/start-here')).toHaveLength(1);
  });

  it('says so when pairing can no longer be stopped', async () => {
    onDesktop.value = true;
    get.mockImplementation(async (url: string) => {
      if (url === '/devices/join') return { data: { state: 'waiting', check: '4192', name: 'Studio PC' } };
      return { data: { first_run: true, code_sign_in: true } };
    });
    del.mockRejectedValue(Object.assign(new Error('no'), { isAxiosError: true, response: { status: 409, data: { detail: 'Too late to cancel.' } } }));
    show();
    fireEvent.click(await screen.findByRole('radio', { name: /Pair with my devices/ }));
    fireEvent.click(screen.getByRole('button', { name: 'Continue' }));
    fireEvent.change(screen.getByLabelText('Your name'), { target: { value: 'Ama' } });
    fireEvent.change(screen.getByLabelText('Device address'), { target: { value: '10.0.0.4' } });
    fireEvent.change(screen.getByLabelText('Pairing code'), { target: { value: 'K7Q4MX2P' } });
    fireEvent.click(screen.getByRole('button', { name: 'Pair' }));
    fireEvent.click(await screen.findByRole('button', { name: /They don't match/ }, { timeout: 4000 }));
    expect(await screen.findByText('Too late to cancel.')).toBeInTheDocument();
    expect(screen.queryByText(/Stopped/)).toBeNull();
  });

  it('a team invite link for this install opens its sign-up', async () => {
    show();
    fireEvent.click(await screen.findByRole('radio', { name: /Join a team install/ }));
    fireEvent.click(screen.getByRole('button', { name: 'Continue' }));
    fireEvent.change(screen.getByLabelText('Invite link'), { target: { value: `${window.location.origin}/signup?invite=abc` } });
    fireEvent.click(screen.getByRole('button', { name: 'Open the invite' }));
    expect(await screen.findByText('sign up page')).toBeInTheDocument();
  });
});

describe('Signing in again', () => {
  it('a browser on the desktop engine keeps the ordinary sign-in', async () => {
    get.mockResolvedValue({ data: { open_here: true, this_device: 'DESKTOP-7Q2', code_sign_in: true } });
    show();
    expect(await screen.findByLabelText('Email')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Open Cognitrix' })).toBeNull();
    expect(post).not.toHaveBeenCalledWith('/auth/this-device', expect.anything(), expect.anything());
  });

  it('the desktop app opens straight in for the one person here', async () => {
    onDesktop.value = true;
    get.mockResolvedValue({ data: { open_here: true, this_device: 'DESKTOP-7Q2' } });
    post.mockResolvedValue({ data: OWNER });
    show();
    await waitFor(() => expect(post).toHaveBeenCalledWith('/auth/this-device', {}, { headers: { 'X-Cognitrix-Desktop-Token': 'app-token' } }));
    expect(login).toHaveBeenCalledWith(OWNER.user, 'tok');
  });

  it('waits for a click after someone signed out', async () => {
    onDesktop.value = true;
    localStorage.setItem('cognitrix.signedOut', '1');
    get.mockResolvedValue({ data: { open_here: true, this_device: 'DESKTOP-7Q2' } });
    post.mockResolvedValue({ data: OWNER });
    show();
    const open = await screen.findByRole('button', { name: 'Open Cognitrix' });
    expect(post).not.toHaveBeenCalledWith('/auth/this-device', expect.anything(), expect.anything());
    await act(async () => { fireEvent.click(open); });
    await waitFor(() => expect(login).toHaveBeenCalled());
  });

  it("shows who signed in on this browser before and fills in their email", async () => {
    localStorage.setItem('cognitrix.knownPeople', JSON.stringify([{ name: 'Ama Mensah', email: 'ama@example.com' }, { name: 'Kofi', email: 'kofi@example.com' }]));
    get.mockResolvedValue({ data: { this_device: 'home-vm', devices: 3, code_sign_in: true } });
    show();
    expect(await screen.findByText("Who's here?")).toBeInTheDocument();
    expect(screen.getByText('AM')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('radio', { name: /Kofi/ }));
    expect(screen.getByLabelText('Email')).toHaveValue('kofi@example.com');
  });
});
