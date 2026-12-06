import { describe, expect, it, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { ComputersSettings } from './Computers';
import { listBrowsers, listDevices } from '@/lib/devices';

const { get, post, del, patch } = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn(), del: vi.fn(), patch: vi.fn() }));
vi.mock('@/lib/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/api')>()),
  api: { get, post, delete: del, patch },
}));

const pc = { id: 'p1', name: 'Work laptop', platform: 'Windows 11', online: true, paused: false, folders: [], powers: ['files'], client: 'pc' };
const chrome = { id: 'b1', name: 'Chrome on Windows', platform: 'Chrome on Windows', online: true, paused: false, folders: [], powers: ['page'], client: 'browser' };

beforeEach(() => {
  [get, post, del, patch].forEach((fn) => fn.mockReset());
  get.mockImplementation((url: string) => Promise.resolve({
    data: url === '/computer/devices/pair-requests' ? { requests: [] } : { devices: [pc, chrome] },
  }));
});

describe('linked browsers', () => {
  it('are kept apart from the PCs a chat can work on', async () => {
    expect((await listDevices()).map((d) => d.id)).toEqual(['p1']);
    expect((await listBrowsers()).map((d) => d.id)).toEqual(['b1']);
  });

  it('show under Your browsers in Settings, and can be unlinked', async () => {
    del.mockResolvedValue({ data: { ok: true } });
    render(<MemoryRouter><ComputersSettings /></MemoryRouter>);
    expect(await screen.findByText('Chrome on Windows')).toBeInTheDocument();
    expect(screen.getByText(/Shares the pages you ask about or send · Agents cannot act there \(update the extension\)/)).toBeInTheDocument();
    expect(screen.getAllByText('Work laptop')).toHaveLength(1);
    fireEvent.click(screen.getByRole('button', { name: 'Unlink' }));
    expect(screen.getByText(/Unlink Chrome on Windows\? Its extension is signed out/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Unlink' }));
    await waitFor(() => expect(del).toHaveBeenCalledWith('/computer/devices/b1'));
    expect(await screen.findByText('No browsers linked yet')).toBeInTheDocument();
  });

  it('show the sites agents may always act on, and take one off', async () => {
    const acting = { ...chrome, powers: ['page', 'act'], sites: ['shop.example', 'mail.example'] };
    get.mockImplementation((url: string) => Promise.resolve({
      data: url === '/computer/devices/pair-requests' ? { requests: [] } : { devices: [acting] },
    }));
    post.mockResolvedValue({ data: { device: { ...acting, sites: ['mail.example'] } } });
    render(<MemoryRouter><ComputersSettings /></MemoryRouter>);
    expect(await screen.findByText('shop.example')).toBeInTheDocument();
    expect(screen.getByText(/Agents work in tabs you open the side panel on/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Remove shop.example' }));
    await waitFor(() => expect(post).toHaveBeenCalledWith('/browser/devices/b1/sites/remove', { host: 'shop.example' }));
    await waitFor(() => expect(screen.queryByText('shop.example')).not.toBeInTheDocument());
    expect(screen.getByText('mail.example')).toBeInTheDocument();
  });
});

describe('one of your own devices lending itself', () => {
  it('shows with what it shares, without the rename and unpair of a paired PC', async () => {
    const vps = { id: 'dev:abc', name: 'VPS', platform: 'Linux', online: true, paused: false, client: 'pc', group: true,
      folders: [{ path: '/srv/work', writable: true }], powers: ['files'] };
    get.mockImplementation((url: string) => Promise.resolve({
      data: url === '/computer/devices/pair-requests' ? { requests: [] } : { devices: [pc, vps] },
    }));
    render(<MemoryRouter><ComputersSettings /></MemoryRouter>);
    expect(await screen.findByText('VPS')).toBeInTheDocument();
    const manage = screen.getAllByRole('button', { name: 'Manage' });
    fireEvent.click(manage[1]);
    expect(screen.getByText('/srv/work')).toBeInTheDocument();
    expect(screen.getByText(/This is one of your own devices/)).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Unpair this PC' })).not.toBeInTheDocument();
    expect(screen.queryByLabelText('Name')).not.toBeInTheDocument();
    // A paired PC keeps both.
    fireEvent.click(manage[0]);
    expect(screen.getByRole('button', { name: 'Unpair this PC' })).toBeInTheDocument();
    expect(screen.getByLabelText('Name')).toBeInTheDocument();
  });
});
