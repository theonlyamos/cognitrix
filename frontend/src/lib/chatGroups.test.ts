import { beforeEach, describe, expect, it } from 'vitest';
import {
  OLDER_DEVICE_KEY, deviceIconName, deviceKey, deviceLabel, deviceNameWithOs, groupChatsByDevice, isSectionOpen,
  platformName,
  ARCHIVED_KEY, PANEL_DEFAULT, PANEL_MAX, PANEL_MIN, clampPanelWidth, formatSnoozeUntil, groupChats,
  isSnoozedChat, loadClosedSections, loadPanelWidth, nextSnoozeWakeMs, saveClosedSections, savePanelWidth,
} from './chatGroups';

const NOW = Date.parse('2026-11-13T12:00:00Z');

const chats = [
  { id: 'a1', kind: 'agent' as const, agent_id: 'a', updated_at: '2026-11-13T10:00:00Z' },
  { id: 't1', kind: 'team' as const, team_id: 't', updated_at: '2026-11-13T09:00:00Z' },
  { id: 'b1', kind: 'agent' as const, agent_id: 'b', updated_at: '2026-11-13T08:00:00Z', pinned: true },
  { id: 'a2', kind: 'agent' as const, agent_id: 'a', updated_at: '2026-11-12T10:00:00Z' },
  { id: 'b2', kind: 'agent' as const, agent_id: 'b', updated_at: '2026-11-11T10:00:00Z' },
  { id: 'a3', kind: 'agent' as const, agent_id: 'a', updated_at: '2026-11-01T10:00:00Z', archived: true },
];

describe('groupChats', () => {
  it('puts pinned on top, archived last and sections by newest chat', () => {
    const g = groupChats(chats, { nowMs: NOW });
    expect(g.pinned.map((c) => c.id)).toEqual(['b1']);
    expect(g.active.map((c) => c.id)).toEqual(['a1', 't1', 'a2', 'b2']);
    expect(g.snoozed).toEqual([]);
    expect(g.settled).toEqual([]);
    expect(g.archived.map((c) => c.id)).toEqual(['a3']);
    expect(g.groups.map((s) => s.key)).toEqual(['agent:a', 'team:t', 'agent:b']);
    expect(g.groups[0].chats.map((c) => c.id)).toEqual(['a1', 'a2']);
    expect(g.groups[1]).toMatchObject({ kind: 'team', id: 't' });
    // b's newest chat is pinned, which still counts for ordering.
    expect(g.groups[2].latest).toBe('2026-11-13T08:00:00Z');
  });

  it('separates snoozed (soonest wake first) and settled (newest settled first) and resurfaces expired snoozes', () => {
    const extended = [
      ...chats,
      { id: 'sn-later', kind: 'agent' as const, agent_id: 'a', updated_at: '2026-11-13T11:30:00Z', snoozed_until: '2026-11-14T09:00:00Z' },
      { id: 'sn-soon', kind: 'agent' as const, agent_id: 'a', updated_at: '2026-11-13T11:00:00Z', pinned: true, snoozed_until: '2026-11-13T13:00:00Z' },
      { id: 'sn-expired', kind: 'agent' as const, agent_id: 'a', updated_at: '2026-11-13T10:30:00Z', snoozed_until: '2026-11-13T11:59:00Z' },
      { id: 'st-old', kind: 'agent' as const, agent_id: 'a', updated_at: '2026-11-10T10:00:00Z', settled: true, settled_at: '2026-11-12T08:00:00Z' },
      { id: 'st-new', kind: 'agent' as const, agent_id: 'b', updated_at: '2026-11-10T09:00:00Z', pinned: true, settled: true, settled_at: '2026-11-13T11:00:00Z' },
    ];
    const g = groupChats(extended, { nowMs: NOW });
    expect(g.snoozed.map((c) => c.id)).toEqual(['sn-soon', 'sn-later']);
    expect(g.settled.map((c) => c.id)).toEqual(['st-new', 'st-old']);
    // Expired snooze automatically resurfaces in active.
    expect(g.active.map((c) => c.id)).toContain('sn-expired');
    expect(g.pinned.map((c) => c.id)).toEqual(['b1']);

    // Once sn-soon's wake-up passes, it resurfaces into pinned (preserving its pin).
    const later = groupChats(extended, { nowMs: Date.parse('2026-11-13T13:01:00Z') });
    expect(later.snoozed.map((c) => c.id)).toEqual(['sn-later']);
    expect(later.pinned.map((c) => c.id)).toContain('sn-soon');
  });

  it('tracks snooze status, next wake-up ms, and formats wake-up labels', () => {
    expect(isSnoozedChat({ snoozed_until: '2026-11-13T13:00:00Z' }, NOW)).toBe(true);
    expect(isSnoozedChat({ snoozed_until: '2026-11-13T12:00:00Z' }, NOW)).toBe(false);
    expect(isSnoozedChat({ snoozed_until: null }, NOW)).toBe(false);

    expect(nextSnoozeWakeMs([
      { snoozed_until: '2026-11-14T09:00:00Z' },
      { snoozed_until: '2026-11-13T13:00:00Z' },
      { snoozed_until: '2026-11-13T12:30:00Z', settled: true },
      { snoozed_until: '2026-11-13T11:00:00Z' },
    ], NOW)).toBe(Date.parse('2026-11-13T13:00:00Z'));

    expect(formatSnoozeUntil('2026-11-13T15:30:00Z', NOW, 'en-US')).not.toBe('');
    expect(formatSnoozeUntil('2026-11-16T09:00:00Z', NOW, 'en-US')).not.toBe('');
    expect(formatSnoozeUntil('2026-12-24T09:00:00Z', NOW, 'en-US')).not.toBe('');
    expect(formatSnoozeUntil('not-a-date', NOW, 'en-US')).toBe('');
  });

  it('mixes pinned, snoozed, settled, and archived chats into their sections while searching', () => {
    const g = groupChats(chats, { searching: true, nowMs: NOW });
    expect(g.pinned).toEqual([]);
    expect(g.snoozed).toEqual([]);
    expect(g.settled).toEqual([]);
    expect(g.archived).toEqual([]);
    expect(g.groups.find((s) => s.key === 'agent:a')?.chats.map((c) => c.id)).toEqual(['a1', 'a2', 'a3']);
    expect(g.groups.find((s) => s.key === 'agent:b')?.chats.map((c) => c.id)).toEqual(['b1', 'b2']);
  });
});

describe('remembered list settings', () => {
  beforeEach(() => localStorage.clear());

  it('starts with only the archive closed and remembers changes', () => {
    expect([...loadClosedSections()]).toEqual([ARCHIVED_KEY]);
    saveClosedSections(new Set(['agent:a']));
    expect([...loadClosedSections()]).toEqual(['agent:a']);
  });

  it('keeps the panel width within limits', () => {
    expect(loadPanelWidth()).toBe(PANEL_DEFAULT);
    savePanelWidth(9999);
    expect(loadPanelWidth()).toBe(PANEL_MAX);
    expect(clampPanelWidth(10)).toBe(PANEL_MIN);
  });
});

describe('groupChatsByDevice', () => {
  const pc = { kind: 'paired' as const, id: 'pc-1', name: 'DESKTOP-97FVSRU' };
  const pc2 = { kind: 'paired' as const, id: 'pc-2', name: 'Laptop' };
  const mac = { kind: 'device' as const, id: 'mac-1', name: 'Mac mini' };
  const server = { kind: 'server' as const };
  const sandbox = { kind: 'sandbox' as const, id: 'sandbox', name: 'Sandbox' };
  const rows = [
    { id: 's1', kind: 'agent' as const, agent_id: 'a', updated_at: '2026-11-13T11:00:00Z', ran_on: sandbox },
    { id: 'o1', kind: 'agent' as const, agent_id: 'a', updated_at: '2026-11-13T10:30:00Z', ran_on: null },
    { id: 'm1', kind: 'agent' as const, agent_id: 'b', updated_at: '2026-11-13T10:00:00Z', ran_on: mac },
    { id: 'p2', kind: 'agent' as const, agent_id: 'a', updated_at: '2026-11-13T09:30:00Z', ran_on: pc2 },
    { id: 'p1', kind: 'team' as const, team_id: 't', updated_at: '2026-11-13T09:00:00Z', ran_on: pc },
    { id: 'v1', kind: 'agent' as const, agent_id: 'a', updated_at: '2026-11-01T10:00:00Z', ran_on: server },
    { id: 'pin', kind: 'agent' as const, agent_id: 'a', updated_at: '2026-11-13T12:00:00Z', ran_on: pc, pinned: true },
    { id: 'arc', kind: 'agent' as const, agent_id: 'a', updated_at: '2026-11-13T12:00:00Z', ran_on: mac, archived: true },
    { id: 'odd', kind: 'agent' as const, agent_id: 'a', updated_at: '2026-11-02T10:00:00Z', ran_on: { kind: 'moon' } as never },
  ];

  it('orders server, paired PCs, other devices, Sandbox, then Older chats', () => {
    const g = groupChatsByDevice(rows, { nowMs: NOW });
    expect(g.groups.map((s) => s.key)).toEqual([
      'device:server', 'device:paired:pc-1', 'device:paired:pc-2', 'device:device:mac-1', 'device:sandbox', OLDER_DEVICE_KEY,
    ]);
    expect(g.groups.map((s) => s.name)).toEqual(['This server', 'DESKTOP-97FVSRU', 'Laptop', 'Mac mini', 'Sandbox', 'Older chats']);
    expect(g.groups.map((s) => s.kind)).toEqual(['server', 'paired', 'paired', 'device', 'sandbox', 'older']);
    // Within a kind, the device used most recently comes first; a pinned chat counts.
    expect(g.groups[1].latest).toBe('2026-11-13T12:00:00Z');
    // An unknown kind is treated as not recorded.
    expect(g.groups[5].chats.map((c) => c.id)).toEqual(['o1', 'odd']);
  });

  it('splits pinned, snoozed, settled and archived exactly as By agent does', () => {
    const byAgent = groupChats(rows, { nowMs: NOW });
    const byDevice = groupChatsByDevice(rows, { nowMs: NOW });
    expect(byDevice.pinned).toEqual(byAgent.pinned);
    expect(byDevice.archived).toEqual(byAgent.archived);
    expect(byDevice.snoozed).toEqual(byAgent.snoozed);
    expect(byDevice.settled).toEqual(byAgent.settled);
    expect(byDevice.groups.flatMap((s) => s.chats.map((c) => c.id))).not.toContain('pin');
  });

  it('still makes a section when every chat ran on one device', () => {
    const g = groupChatsByDevice([rows[0]], { nowMs: NOW });
    expect(g.groups.map((s) => s.key)).toEqual(['device:sandbox']);
  });

  it('keys and labels devices', () => {
    expect(deviceKey({ ran_on: null })).toBe(OLDER_DEVICE_KEY);
    expect(deviceKey({ ran_on: server })).toBe('device:server');
    expect(deviceKey({ ran_on: pc })).toBe('device:paired:pc-1');
    expect(deviceLabel({ kind: 'paired', id: 'x' })).toBe('Paired computer');
    expect(deviceLabel({ kind: 'device', id: 'x' })).toBe('Another device');
    expect(deviceLabel(null)).toBe('Older chats');
  });

  it('picks the icon from the kind and, for a group device, its form', () => {
    expect(deviceIconName('server')).toBe('server');
    expect(deviceIconName('device', 'laptop')).toBe('laptop');
    expect(deviceIconName('device', 'desktop')).toBe('monitor');
    expect(deviceIconName('device', 'unknown')).toBe('monitor');
    expect(deviceIconName('device')).toBe('monitor');
    expect(deviceIconName('paired')).toBe('monitor');
    expect(deviceIconName('sandbox')).toBe('cloud');
    expect(deviceIconName('older')).toBe('history');
  });

  it('names the OS for tooltips, and only the three it knows', () => {
    expect(platformName('Windows')).toBe('Windows');
    expect(platformName('Darwin')).toBe('macOS');
    expect(platformName('Linux')).toBe('Linux');
    expect(platformName('FreeBSD')).toBe('');
    expect(platformName(null)).toBe('');
    expect(deviceNameWithOs('Mac mini', 'Darwin')).toBe('Mac mini (macOS)');
    expect(deviceNameWithOs('Mac mini', '')).toBe('Mac mini');
  });

  it("gives a device section the newest chat's form and platform", () => {
    const laptop = { kind: 'device' as const, id: 'mac-1', name: 'MacBook', platform: 'Darwin', role: 'desktop' as const, form: 'laptop' as const };
    const g = groupChatsByDevice([
      { id: 'n', kind: 'agent' as const, agent_id: 'a', updated_at: '2026-11-13T11:00:00Z', ran_on: laptop },
      { id: 'o', kind: 'agent' as const, agent_id: 'a', updated_at: '2026-11-13T10:00:00Z', ran_on: mac },
    ], { nowMs: NOW });
    expect(g.groups.map((s) => [s.key, s.form, s.platform])).toEqual([['device:device:mac-1', 'laptop', 'Darwin']]);
  });

  it('keeps Older chats closed until opened', () => {
    expect(isSectionOpen(new Set(), OLDER_DEVICE_KEY)).toBe(false);
    expect(isSectionOpen(new Set([OLDER_DEVICE_KEY]), OLDER_DEVICE_KEY)).toBe(true);
    expect(isSectionOpen(new Set(), 'device:server')).toBe(true);
    expect(isSectionOpen(new Set(['device:server']), 'device:server')).toBe(false);
  });
});
