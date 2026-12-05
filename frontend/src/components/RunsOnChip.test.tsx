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
    expect(screen.getByRole('menuitemradio', { name: /Home PC.*Offline/ })).toBeEnabled();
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

  it('explains a saved pin that needs an update and allows clearing or replacing it', () => {
    const onChange = vi.fn();
    render(<RunsOnChip devices={[device(), device({ id: 'old', name: 'Studio', this: false, supports_calls: false }),
      device({ id: 'new', name: 'Office', this: false, supports_calls: true })]} value="old" onChange={onChange} />);
    const picker = screen.getByRole('button', { name: /Runs on: Studio.*Update required/ });
    expect(picker).toHaveAttribute('title', 'Update Cognitrix on Studio to run this chat there.');
    fireEvent.click(picker);
    const legacy = screen.getByRole('menuitemradio', { name: /Studio.*Update required/ });
    expect(legacy).toBeDisabled();
    expect(legacy).toHaveAttribute('aria-checked', 'true');
    fireEvent.click(legacy);
    expect(onChange).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('menuitemradio', { name: /Office.*Online/ }));
    expect(onChange).toHaveBeenCalledWith('new');
    fireEvent.click(picker);
    fireEvent.click(screen.getByRole('menuitemradio', { name: /Laptop/ }));
    expect(onChange).toHaveBeenCalledWith(null);
  });

  it('shows an explicitly pinned local device as available without a peer connection', () => {
    render(<RunsOnChip devices={[device({ online: false })]} value="here" onChange={vi.fn()} />);
    const picker = screen.getByRole('button', { name: 'Runs on: Laptop' });
    expect(picker).toHaveAttribute('title', "This chat's turns run on Laptop. Click to change.");
    fireEvent.click(picker);
    expect(screen.getByRole('menuitemradio', { name: /Laptop.*Online/ })).toBeEnabled();
  });
});
