import { describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen } from '@testing-library/react';
import RunsOnChip from '@/components/RunsOnChip';
import type { SyncDevice } from '@/lib/syncDevices';

const device = (over: Partial<SyncDevice> = {}): SyncDevice => ({
  id: 'here', name: 'Laptop', platform: 'Linux', version: '0.7', added_at: null, removed_at: null,
  this: true, online: true, synced_at: null, route: '', error: '', to_send: null, ...over,
});

describe('RunsOnChip', () => {
  it('stays hidden with no other device in the group', () => {
    const { container } = render(<RunsOnChip devices={[device()]} value={null} onChange={() => {}} />);
    expect(container).toBeEmptyDOMElement();
  });

  it('runs on this device until another is picked, and picks one', () => {
    const onChange = vi.fn();
    render(<RunsOnChip devices={[device(), device({ id: 'vps', name: 'VPS', this: false }),
      device({ id: 'pc', name: 'Home PC', this: false, online: false })]} value={null} onChange={onChange} />);
    fireEvent.click(screen.getByRole('button', { name: 'Runs on: This device' }));
    expect(screen.getByRole('menuitemradio', { name: /Laptop/ })).toHaveAttribute('aria-checked', 'true');
    expect(screen.getByRole('menuitemradio', { name: /Home PC.*Offline/ })).toBeInTheDocument();
    fireEvent.click(screen.getByRole('menuitemradio', { name: /VPS/ }));
    expect(onChange).toHaveBeenCalledWith('vps');
  });

  it('names the picked device and goes back to this one', () => {
    const onChange = vi.fn();
    render(<RunsOnChip devices={[device(), device({ id: 'vps', name: 'VPS', this: false })]} value="vps" onChange={onChange} />);
    fireEvent.click(screen.getByRole('button', { name: 'Runs on: VPS' }));
    fireEvent.click(screen.getByRole('menuitemradio', { name: /Laptop/ }));
    expect(onChange).toHaveBeenCalledWith(null);
  });
});
