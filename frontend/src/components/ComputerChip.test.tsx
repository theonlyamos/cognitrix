import { describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen } from '@testing-library/react';
import ComputerChip from '@/components/ComputerChip';
import type { PairedDevice } from '@/lib/devices';
import type { SyncDevice } from '@/lib/syncDevices';
import type { RunsOnChoice } from '@/lib/runsOn';

const pc = (over: Partial<PairedDevice> = {}): PairedDevice => ({
  id: 'd1', name: 'Work laptop', platform: 'Windows-11', online: true, paused: false,
  folders: [{ path: 'C:\\code', writable: true }], powers: ['files', 'commands'], ...over,
});

describe('ComputerChip', () => {
  it('shows the sandbox until a PC is picked, and picks one', () => {
    const onChange = vi.fn();
    render(<ComputerChip devices={[pc(), pc({ id: 'd2', name: 'Home PC', online: false })]} value={null} onChange={onChange} usualIsSandbox onPair={() => {}} />);
    const chip = screen.getByRole('button', { name: 'Computer: Sandbox' });
    fireEvent.click(chip);
    expect(screen.getByRole('menuitemradio', { name: /Sandbox/ })).toHaveAttribute('aria-checked', 'true');
    expect(screen.getByRole('menuitemradio', { name: /Home PC.*Offline/ })).toBeInTheDocument();
    fireEvent.click(screen.getByRole('menuitemradio', { name: /Work laptop/ }));
    expect(onChange).toHaveBeenCalledWith('d1');
  });

  it('names the picked PC and goes back to This Computer', () => {
    const onChange = vi.fn();
    render(<ComputerChip devices={[pc()]} value="d1" onChange={onChange} usualIsSandbox onPair={() => {}} />);
    fireEvent.click(screen.getByRole('button', { name: 'Computer: Work laptop' }));
    fireEvent.click(screen.getByRole('menuitemradio', { name: /Sandbox/ }));
    expect(onChange).toHaveBeenCalledWith(null);
  });

  it('sends an explicit choice even when a pending read or save could change the displayed value', () => {
    const onChange = vi.fn();
    render(<ComputerChip devices={[pc()]} value={null} onChange={onChange} usualIsSandbox onPair={() => {}} />);
    fireEvent.click(screen.getByRole('button', { name: 'Computer: Sandbox' }));
    fireEvent.click(screen.getByRole('menuitemradio', { name: /Sandbox/ }));
    expect(onChange).toHaveBeenCalledWith(null);
  });

  it('offers adding a computer', () => {
    const onPair = vi.fn();
    render(<ComputerChip devices={[pc()]} value={null} onChange={() => {}} usualIsSandbox={false} onPair={onPair} />);
    fireEvent.click(screen.getByRole('button', { name: 'Computer: This Computer' }));
    fireEvent.click(screen.getByRole('menuitem', { name: /Add a computer/ }));
    expect(onPair).toHaveBeenCalled();
  });

  it('lists linked browsers that let agents act, under Your browsers', () => {
    const onChange = vi.fn();
    const chrome = pc({ id: 'b1', name: 'Chrome on Windows', platform: 'Chrome on Windows', folders: [], powers: ['page', 'act'], client: 'browser' });
    render(<ComputerChip devices={[pc()]} browsers={[chrome]} value={null} onChange={onChange} usualIsSandbox onPair={() => {}} />);
    fireEvent.click(screen.getByRole('button', { name: 'Computer: Sandbox' }));
    expect(screen.getByText('Your browsers')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('menuitemradio', { name: /Chrome on Windows.*Your own tabs/ }));
    expect(onChange).toHaveBeenCalledWith('b1');
  });
});

const device = (over: Partial<SyncDevice> = {}): SyncDevice => ({
  id: 'here', name: 'Laptop', platform: 'Linux', version: '0.7', added_at: null, removed_at: null,
  this: true, online: true, synced_at: null, route: '', error: '', to_send: null, ...over,
});
const chip = (runsOn: RunsOnChoice) => render(
  <ComputerChip devices={[]} value={null} onChange={() => {}} usualIsSandbox={false} onPair={() => {}} runsOn={runsOn} />,
);

describe('ComputerChip, Runs on', () => {
  it('leaves Runs on out with no other device in the group', () => {
    chip({ devices: [device()], value: null, onChange: () => {} });
    fireEvent.click(screen.getByRole('button', { name: 'Computer: This Computer' }));
    expect(screen.queryByText('Runs on')).not.toBeInTheDocument();
  });

  it('runs on this device until another is picked, and picks one in the same menu', () => {
    const onChange = vi.fn();
    chip({ devices: [device(), device({ id: 'vps', name: 'VPS', this: false }),
      device({ id: 'pc', name: 'Home PC', this: false, online: false })], value: null, onChange });
    fireEvent.click(screen.getByRole('button', { name: 'Computer: This Computer' }));
    expect(screen.getByText('Runs on')).toBeInTheDocument();
    expect(screen.getByRole('menuitemradio', { name: /Laptop/ })).toHaveAttribute('aria-checked', 'true');
    expect(screen.getByRole('menuitemradio', { name: /This Computer/ })).toHaveAttribute('aria-checked', 'true');
    expect(screen.getByRole('menuitemradio', { name: /Home PC.*Offline/ })).toBeEnabled();
    fireEvent.click(screen.getByRole('menuitemradio', { name: /VPS/ }));
    expect(onChange).toHaveBeenCalledWith('vps');
  });

  it('names the device running the chat before the computer, and goes back to this one', () => {
    const onChange = vi.fn();
    chip({ devices: [device(), device({ id: 'vps', name: 'VPS', this: false })], value: 'vps', onChange });
    const picker = screen.getByRole('button', { name: 'Computer: VPS · This Computer' });
    expect(picker).toHaveAttribute('title', "This chat's turns run on VPS. Click to change.");
    fireEvent.click(picker);
    fireEvent.click(screen.getByRole('menuitemradio', { name: /Laptop/ }));
    expect(onChange).toHaveBeenCalledWith(null);
  });

  it('explains a saved pin that needs an update and allows clearing or replacing it', () => {
    const onChange = vi.fn();
    chip({ devices: [device(), device({ id: 'old', name: 'Studio', this: false, supports_calls: false }),
      device({ id: 'new', name: 'Office', this: false, supports_calls: true })], value: 'old', onChange });
    const picker = screen.getByRole('button', { name: /Computer: Studio.*Update required/ });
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

  it('shows an explicitly pinned local device as this one, without naming it on the chip', () => {
    chip({ devices: [device({ online: false }), device({ id: 'vps', name: 'VPS', this: false })], value: 'here', onChange: vi.fn() });
    fireEvent.click(screen.getByRole('button', { name: 'Computer: This Computer' }));
    expect(screen.getByRole('menuitemradio', { name: /Laptop.*Online/ })).toBeEnabled();
  });

  it('keeps Runs on choices disabled while a choice saves', () => {
    chip({ devices: [device(), device({ id: 'vps', name: 'VPS', this: false })], value: null, onChange: vi.fn(), disabled: true });
    fireEvent.click(screen.getByRole('button', { name: 'Computer: This Computer' }));
    expect(screen.getByRole('menuitemradio', { name: /VPS/ })).toBeDisabled();
    expect(screen.getByRole('menuitemradio', { name: /This Computer/ })).toBeEnabled();
  });
});
