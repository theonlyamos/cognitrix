import { act, render, screen } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { AppNotification } from '@/context/NotificationsContext';
import AppAlerts from './AppAlerts';

const ctx = vi.hoisted(() => ({ toasts: [] as AppNotification[], dismissToast: vi.fn() }));
vi.mock('@/context/NotificationsContext', () => ({
  useOptionalNotifications: () => ({
    toasts: ctx.toasts, dismissToast: ctx.dismissToast, engine: null,
    pushOffer: false, acceptPushOffer: vi.fn(), declinePushOffer: vi.fn(),
  }),
}));

function toast(over: Partial<AppNotification>): AppNotification {
  return { id: 'n1', event: 'agent_alert', title: 'Heads up', body: 'b', createdAt: 0, read: false, ...over };
}

beforeEach(() => {
  vi.useFakeTimers();
  ctx.dismissToast.mockReset();
});
afterEach(() => vi.useRealTimers());

describe('in-app toasts', () => {
  it('fades a plain alert after a while', () => {
    ctx.toasts = [toast({})];
    render(<MemoryRouter><AppAlerts /></MemoryRouter>);
    act(() => { vi.advanceTimersByTime(7000); });
    expect(ctx.dismissToast).toHaveBeenCalledWith('n1');
  });

  it('keeps an urgent alert until the person acts', () => {
    ctx.toasts = [toast({ urgent: true, href: '/inbox' })];
    render(<MemoryRouter><AppAlerts /></MemoryRouter>);
    act(() => { vi.advanceTimersByTime(60_000); });
    expect(ctx.dismissToast).not.toHaveBeenCalled();
    expect(screen.getByRole('button', { name: 'Review' })).toBeTruthy();
  });
});
