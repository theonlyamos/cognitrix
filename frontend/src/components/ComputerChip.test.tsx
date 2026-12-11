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
const chip = (runsOn: RunsOnChoice, props: { devices?: PairedDevice[]; value?: string | null; onChange?: (id: string | null) => void } = {}) => render(
  <ComputerChip devices={props.devices ?? []} value={props.value ?? null} onChange={props.onChange ?? (() => {})} usualIsSandbox={false} onPair={() => {}} runsOn={runsOn} />,
);
const vps = (over: Partial<SyncDevice> = {}) => device({ id: 'vps', name: 'VPS', this: false, ...over });

describe('ComputerChip, your Cognitrix devices', () => {
  it('lists no device of the group when there is no other one', () => {
    chip({ devices: [device()], value: null, onChange: () => {} });
    fireEvent.click(screen.getByRole('button', { name: 'Computer: This Computer' }));
    expect(screen.queryByText(/Chat runs there too/)).not.toBeInTheDocument();
    expect(screen.queryByText('Runs on')).not.toBeInTheDocument();
  });

  it('lists the other devices in the one list, and picking one runs the chat there and works on it', () => {
    const runsOnChange = vi.fn();
    const onChange = vi.fn();
    chip({ devices: [device(), vps(), device({ id: 'pc', name: 'Home PC', this: false, online: false })], value: null, onChange: runsOnChange }, { onChange });
    fireEvent.click(screen.getByRole('button', { name: 'Computer: This Computer' }));
    expect(screen.queryByText('Runs on')).not.toBeInTheDocument();
    expect(screen.getByRole('menuitemradio', { name: /This Computer/ })).toHaveAttribute('aria-checked', 'true');
    expect(screen.getByRole('menuitemradio', { name: /Home PC.*Offline.*Chat runs there too/ })).toBeEnabled();
    fireEvent.click(screen.getByRole('menuitemradio', { name: /VPS.*Online.*Chat runs there too/ }));
    expect(onChange).toHaveBeenCalledWith(null);
    expect(runsOnChange).toHaveBeenCalledWith('vps');
  });

  it('names only the device running the chat, and goes back to this one with the usual computer', () => {
    const runsOnChange = vi.fn();
    const onChange = vi.fn();
    chip({ devices: [device(), vps()], value: 'vps', onChange: runsOnChange }, { onChange });
    const picker = screen.getByRole('button', { name: 'Computer: VPS' });
    expect(picker).toHaveAttribute('title', "This chat's turns run on VPS. Click to change.");
    fireEvent.click(picker);
    expect(screen.getByRole('menuitemradio', { name: /VPS/ })).toHaveAttribute('aria-checked', 'true');
    expect(screen.getByRole('menuitemradio', { name: /This Computer/ })).toHaveAttribute('aria-checked', 'false');
    fireEvent.click(screen.getByRole('menuitemradio', { name: /This Computer/ }));
    expect(onChange).toHaveBeenCalledWith(null);
    expect(runsOnChange).toHaveBeenCalledWith(null);
  });

  it('runs the chat here again when a paired PC is picked', () => {
    const runsOnChange = vi.fn();
    const onChange = vi.fn();
    chip({ devices: [device(), vps()], value: 'vps', onChange: runsOnChange }, { devices: [pc()], onChange });
    fireEvent.click(screen.getByRole('button', { name: 'Computer: VPS' }));
    fireEvent.click(screen.getByRole('menuitemradio', { name: /Work laptop/ }));
    expect(onChange).toHaveBeenCalledWith('d1');
    expect(runsOnChange).toHaveBeenCalledWith(null);
  });

  it('does not ask to change where the chat runs when it already runs here', () => {
    const runsOnChange = vi.fn();
    chip({ devices: [device(), vps()], value: null, onChange: runsOnChange }, { devices: [pc()] });
    fireEvent.click(screen.getByRole('button', { name: 'Computer: This Computer' }));
    fireEvent.click(screen.getByRole('menuitemradio', { name: /Work laptop/ }));
    expect(runsOnChange).not.toHaveBeenCalled();
  });

  it('lists a device that lends itself once, as the device that runs the chat', () => {
    const lent = pc({ id: 'dev:vps', name: 'VPS', platform: 'Linux', group: true });
    chip({ devices: [device(), vps()], value: null, onChange: vi.fn() }, { devices: [lent], value: 'dev:vps' });
    const picker = screen.getByRole('button', { name: 'Computer: VPS' });
    fireEvent.click(picker);
    const rows = screen.getAllByRole('menuitemradio', { name: /VPS/ });
    expect(rows).toHaveLength(1);
    expect(rows[0]).toHaveAttribute('aria-checked', 'true');
  });

  it('still shows a chat that runs on one device and works on another', () => {
    chip({ devices: [device(), vps()], value: 'vps', onChange: vi.fn() }, { devices: [pc()], value: 'd1' });
    fireEvent.click(screen.getByRole('button', { name: 'Computer: VPS · Work laptop' }));
    expect(screen.getByRole('menuitemradio', { name: /VPS/ })).toHaveAttribute('aria-checked', 'true');
    expect(screen.getByRole('menuitemradio', { name: /Work laptop/ })).toHaveAttribute('aria-checked', 'true');
  });

  it('explains a saved device that needs an update and allows replacing it', () => {
    const runsOnChange = vi.fn();
    chip({ devices: [device(), device({ id: 'old', name: 'Studio', this: false, supports_calls: false }),
      device({ id: 'new', name: 'Office', this: false, supports_calls: true })], value: 'old', onChange: runsOnChange });
    const picker = screen.getByRole('button', { name: /Computer: Studio.*Update required/ });
    expect(picker).toHaveAttribute('title', 'Update Cognitrix on Studio to run this chat there.');
    fireEvent.click(picker);
    const legacy = screen.getByRole('menuitemradio', { name: /Studio.*Update required/ });
    expect(legacy).toBeDisabled();
    expect(legacy).toHaveAttribute('aria-checked', 'true');
    fireEvent.click(legacy);
    expect(runsOnChange).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('menuitemradio', { name: /Office.*Online/ }));
    expect(runsOnChange).toHaveBeenCalledWith('new');
  });

  it('shows a removed device the chat was set to run on', () => {
    chip({ devices: [device(), vps()], value: 'gone', onChange: vi.fn() });
    fireEvent.click(screen.getByRole('button', { name: 'Computer: Removed device' }));
    expect(screen.getByRole('menuitemradio', { name: /Removed device/ })).toHaveAttribute('aria-checked', 'true');
  });

  it('keeps the devices disabled while a choice saves', () => {
    chip({ devices: [device(), vps()], value: null, onChange: vi.fn(), disabled: true });
    fireEvent.click(screen.getByRole('button', { name: 'Computer: This Computer' }));
    expect(screen.getByRole('menuitemradio', { name: /VPS/ })).toBeDisabled();
    expect(screen.getByRole('menuitemradio', { name: /This Computer/ })).toBeEnabled();
  });
});
