import { describe, expect, it, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import { DevicesSettings } from './Devices';

const { get, post, patch, put, del } = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn(), patch: vi.fn(), put: vi.fn(), del: vi.fn() }));
vi.mock('@/lib/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/api')>()),
  api: { get, post, patch, put, delete: del },
}));

const nothingLent = { folders: [], powers: [], paused: false };

const base = {
  this: { id: 'aaa', name: 'Studio PC', addresses: ['192.168.1.20:48215'], port: 48215, public_address: '' },
  unavailable: '', listen_error: '', grouped: true, removed: false, mine: true, join: {}, code_open: true, to_collect: 0,
  devices: [
    { id: 'aaa', name: 'Studio PC', platform: 'Windows', version: '0.7.1', added_at: null, removed_at: null, this: true, online: false, synced_at: null, route: '', error: '', to_send: null },
    { id: 'bbb', name: 'Laptop', platform: 'macOS', version: '0.7.1', added_at: null, removed_at: null, this: false, online: true, synced_at: Date.now() / 1000 - 30, route: '192.168.1.30:48215', error: '', to_send: 2 },
  ],
  requests: [{ id: 'r1', device: 'ccc', name: 'Cloud VM', platform: 'Linux', version: '0.7.1', check: '4821', at: 0, address: '100.64.0.9' }],
};

beforeEach(() => {
  [get, post, patch, put, del].forEach((fn) => fn.mockReset());
  get.mockImplementation(async (url: string) => ({ data: url === '/devices/computer' ? nothingLent : base }));
});

describe('DevicesSettings', () => {
  it('lists devices with their sync state and shows a join request with its check number', async () => {
    render(<DevicesSettings />);
    expect(await screen.findByText('Laptop')).toBeInTheDocument();
    expect(screen.getByText('Online')).toBeInTheDocument();
    expect(screen.getByText(/2 changes to send/)).toBeInTheDocument();
    expect(screen.getByText('Cloud VM wants to join')).toBeInTheDocument();
    expect(screen.getByText('4821')).toBeInTheDocument();

    post.mockResolvedValue({ data: { ...base, requests: [] } });
    fireEvent.click(screen.getByRole('button', { name: 'Allow' }));
    await waitFor(() => expect(post).toHaveBeenCalledWith('/devices/requests/r1/allow'));
  });

  it('asks before removing a device', async () => {
    del.mockResolvedValue({ data: { ...base, devices: [base.devices[0]] } });
    render(<DevicesSettings />);
    fireEvent.click(await screen.findByRole('button', { name: 'Remove' }));
    expect(del).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('button', { name: 'Remove it' }));
    await waitFor(() => expect(del).toHaveBeenCalledWith('/devices/bbb'));
  });

  it('joins a group with an address and a code', async () => {
    get.mockResolvedValue({ data: { ...base, grouped: false, devices: [], requests: [], code_open: false } });
    post.mockResolvedValue({ data: { state: 'connecting' } });
    render(<DevicesSettings />);
    fireEvent.change(await screen.findByLabelText('Address'), { target: { value: '192.168.1.30' } });
    fireEvent.change(screen.getByLabelText('Pairing code'), { target: { value: 'ABCD-1234' } });
    fireEvent.click(screen.getByRole('button', { name: 'Join' }));
    await waitFor(() => expect(post).toHaveBeenCalledWith('/devices/join', { address: '192.168.1.30', code: 'ABCD-1234', fresh: false }));
  });
});

describe('DevicesSettings while joining', () => {
  it('shows the mode that was sent, read-only, until the join is canceled', async () => {
    get.mockResolvedValue({ data: { ...base, grouped: false, devices: [], requests: [], code_open: false,
      join: { state: 'waiting', check: '4821', name: 'Laptop', address: '192.168.1.30', fresh: true } } });
    render(<DevicesSettings />);
    expect(await screen.findByText('Start fresh from the group')).toBeInTheDocument();
    expect(screen.queryByRole('radio', { name: 'Keep and merge what is here' })).not.toBeInTheDocument();
    expect(screen.getByText(/chats, memory, tasks, task triggers and saved sign-ins on this device are deleted/)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Cancel' })).toBeInTheDocument();
  });

  it('explains when a fresh join is waiting for an admitted local task run', async () => {
    get.mockResolvedValue({ data: { ...base, grouped: true, devices: [], requests: [], code_open: false,
      join: { state: 'finalizing', fresh: true, waiting_for_runs: true } } });
    render(<DevicesSettings />);
    expect(await screen.findByText(/Finish or cancel the active task runs/)).toBeVisible();
    expect(screen.queryByRole('button', { name: 'Leave group' })).not.toBeInTheDocument();
  });

  it('offers no Cancel once the other device has allowed the join', async () => {
    get.mockResolvedValue({ data: { ...base, grouped: false, devices: [], requests: [], code_open: false,
      join: { state: 'finalizing', address: '192.168.1.30', fresh: true } } });
    render(<DevicesSettings />);
    expect(await screen.findByText(/can’t be canceled now/)).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Cancel' })).not.toBeInTheDocument();
  });

  it('offers Leave for a group with only this device in it', async () => {
    get.mockResolvedValue({ data: { ...base, devices: [base.devices[0]], requests: [], code_open: false } });
    render(<DevicesSettings />);
    expect(await screen.findByRole('button', { name: 'Leave group' })).toBeInTheDocument();
  });
});

describe('Use this device as a computer', () => {
  it('lends nothing until a folder is shared, then switches its powers', async () => {
    render(<DevicesSettings />);
    expect(await screen.findByText('Use this device as a computer')).toBeInTheDocument();
    const files = await screen.findByRole('switch', { name: 'Files' });
    expect(files).toBeDisabled();

    put.mockResolvedValueOnce({ data: { folders: [{ path: '/srv/work', writable: true }], powers: [], paused: false } });
    fireEvent.change(screen.getByLabelText('A folder on this device'), { target: { value: '/srv/work' } });
    fireEvent.click(screen.getByRole('button', { name: 'Share' }));
    await waitFor(() => expect(put).toHaveBeenCalledWith('/devices/computer', { folders: [{ path: '/srv/work', writable: true }] }));
    expect(await screen.findByText('/srv/work')).toBeInTheDocument();

    put.mockResolvedValueOnce({ data: { folders: [{ path: '/srv/work', writable: true }], powers: ['files'], paused: false } });
    fireEvent.click(screen.getByRole('switch', { name: 'Files' }));
    await waitFor(() => expect(put).toHaveBeenLastCalledWith('/devices/computer', { powers: ['files'] }));
    await waitFor(() => expect(screen.getByRole('switch', { name: 'Files' })).toHaveAttribute('aria-checked', 'true'));
  });
});

describe('Always-on artifact mirror', () => {
  it('shows a subtle Mirror badge for peers advertising mirror mode', async () => {
    const withMirrorPeer = {
      ...base,
      devices: [
        base.devices[0],
        { ...base.devices[1], mirror: true, mirror_budget_mb: 20480 },
      ],
    };
    get.mockImplementation(async (url: string) => ({ data: url === '/devices/computer' ? nothingLent : withMirrorPeer }));
    render(<DevicesSettings />);
    expect(await screen.findByText('Laptop')).toBeInTheDocument();
    expect(screen.getByText('Mirror')).toBeInTheDocument();
  });

  it('toggles always-on artifact mirror and saves cache budget in GB as mirror_budget_mb', async () => {
    const mirrorOn = {
      ...base,
      this: { ...base.this, mirror: true, mirror_budget_mb: 10240 },
    };
    let current = { ...base, this: { ...base.this, mirror: false, mirror_budget_mb: 10240 } };
    get.mockImplementation(async (url: string) => ({ data: url === '/devices/computer' ? nothingLent : current }));
    patch.mockImplementation(async (_url: string, body: Record<string, unknown>) => {
      current = { ...current, this: { ...current.this, ...body } };
      return { data: current };
    });

    render(<DevicesSettings />);
    const toggle = await screen.findByRole('switch', { name: 'Always-on artifact mirror' });
    expect(toggle).toHaveAttribute('aria-checked', 'false');
    expect(screen.queryByLabelText('Cache budget (GB)')).not.toBeInTheDocument();

    fireEvent.click(toggle);
    await waitFor(() => expect(patch).toHaveBeenCalledWith('/devices/this', { mirror: true }));
    expect(await screen.findByLabelText('Cache budget (GB)')).toHaveValue(10);

    // Invalid budget is rejected client-side without patching
    fireEvent.change(screen.getByLabelText('Cache budget (GB)'), { target: { value: '0.1' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    expect(await screen.findByText(/between 0\.25 and 1024 GB/)).toBeInTheDocument();
    expect(patch).toHaveBeenCalledTimes(1);

    // Valid budget converts GB -> MB (20 GB = 20480 MB)
    current = mirrorOn;
    fireEvent.change(screen.getByLabelText('Cache budget (GB)'), { target: { value: '20' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(patch).toHaveBeenLastCalledWith('/devices/this', {
      name: 'Studio PC',
      public_address: '',
      mirror_budget_mb: 20480,
    }));
  });

  it('hides mirror settings when device is ungrouped or not owned by this user, and keeps Save clean', async () => {
    const ungrouped = {
      ...base,
      grouped: false,
      mine: true,
      devices: [],
      requests: [],
      this: { ...base.this, mirror: true, mirror_budget_mb: 10240 },
    };
    get.mockImplementation(async (url: string) => ({ data: url === '/devices/computer' ? nothingLent : ungrouped }));
    patch.mockResolvedValueOnce({ data: { ...ungrouped, this: { ...ungrouped.this, name: 'Workstation' } } });

    const { unmount } = render(<DevicesSettings />);
    const nameInput = await screen.findByLabelText('Name');
    expect(screen.queryByRole('switch', { name: 'Always-on artifact mirror' })).toBeNull();
    expect(screen.queryByLabelText('Cache budget (GB)')).toBeNull();

    fireEvent.change(nameInput, { target: { value: 'Workstation' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(patch).toHaveBeenCalledWith('/devices/this', {
      name: 'Workstation',
      public_address: '',
    }));
    unmount();

    const notMine = {
      ...base,
      grouped: true,
      mine: false,
      this: { ...base.this, mirror: true, mirror_budget_mb: 10240 },
    };
    get.mockImplementation(async (url: string) => ({ data: url === '/devices/computer' ? nothingLent : notMine }));

    render(<DevicesSettings />);
    expect(await screen.findByLabelText('Name')).toBeInTheDocument();
    expect(screen.queryByRole('switch', { name: 'Always-on artifact mirror' })).toBeNull();
    expect(screen.queryByLabelText('Cache budget (GB)')).toBeNull();
  });

  it('rolls back the mirror switch and shows an error when PATCH /devices/this fails', async () => {
    const initial = { ...base, this: { ...base.this, mirror: false, mirror_budget_mb: 10240 } };
    get.mockImplementation(async (url: string) => ({ data: url === '/devices/computer' ? nothingLent : initial }));
    patch.mockRejectedValueOnce({
      isAxiosError: true,
      response: { status: 500, data: { detail: 'Mirror toggle failed' } },
    });

    render(<DevicesSettings />);
    const toggle = await screen.findByRole('switch', { name: 'Always-on artifact mirror' });
    expect(toggle).toHaveAttribute('aria-checked', 'false');

    fireEvent.click(toggle);
    await waitFor(() => expect(patch).toHaveBeenCalledWith('/devices/this', { mirror: true }));
    expect(await screen.findByText('Mirror toggle failed')).toBeInTheDocument();
    expect(toggle).toHaveAttribute('aria-checked', 'false');
    expect(screen.queryByLabelText('Cache budget (GB)')).toBeNull();
  });
});
