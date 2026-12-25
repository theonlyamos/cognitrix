import { describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen } from '@testing-library/react';
import { MemoryRouter, useLocation } from 'react-router-dom';
import { ConnectionsSettings } from './ConnectionsSettings';

vi.mock('@/components/connections/ConnectionsList', () => ({
  ConnectionsList: () => <div data-testid="mock-connections-list">connections-list</div>,
}));
vi.mock('@/components/CredentialsCard', () => ({
  CredentialsCard: () => <div data-testid="mock-credentials-card">credentials-card</div>,
}));
vi.mock('@/components/ChatChannelsCard', () => ({
  ChatChannelsCard: () => <div data-testid="mock-chat-channels-card">chat-channels-card</div>,
}));
vi.mock('@/components/AgentEmailCard', () => ({
  AgentEmailCard: () => <div data-testid="mock-agent-email-card">agent-email-card</div>,
}));
vi.mock('@/components/settings/AppSettings', () => ({
  AppSettings: () => <div data-testid="mock-app-settings">app-settings</div>,
}));

function LocationProbe() {
  const loc = useLocation();
  return <div data-testid="loc">{`${loc.pathname}${loc.search}${loc.hash}`}</div>;
}

describe('ConnectionsSettings embedded anchor selection', () => {
  it('selects tab from initialAnchor without relying on location.hash and updates when prop changes', () => {
    const { rerender } = render(
      <MemoryRouter initialEntries={['/home?stage=connections&stage_sub=channels']}>
        <ConnectionsSettings embedded initialAnchor="chat-apps" />
        <LocationProbe />
      </MemoryRouter>,
    );

    expect(screen.getByTestId('mock-chat-channels-card')).toBeInTheDocument();
    expect(screen.getByRole('tab', { selected: true })).toHaveAttribute('id', 'connections-tab-chat');

    rerender(
      <MemoryRouter initialEntries={['/home?stage=connections&stage_sub=email']}>
        <ConnectionsSettings embedded initialAnchor="agent-email" />
        <LocationProbe />
      </MemoryRouter>,
    );
    expect(screen.getByTestId('mock-agent-email-card')).toBeInTheDocument();
    expect(screen.getByRole('tab', { selected: true })).toHaveAttribute('id', 'connections-tab-email');

    rerender(
      <MemoryRouter initialEntries={['/home?stage=connections&stage_sub=signins']}>
        <ConnectionsSettings embedded initialAnchor="saved-sign-ins" />
        <LocationProbe />
      </MemoryRouter>,
    );
    expect(screen.getByTestId('mock-credentials-card')).toBeInTheDocument();
    expect(screen.getByRole('tab', { selected: true })).toHaveAttribute('id', 'connections-tab-sign-ins');

    // Clicking another tab in embedded mode switches locally without mutating URL hash.
    fireEvent.click(document.getElementById('connections-tab-apps')!);
    expect(screen.getByTestId('mock-connections-list')).toBeInTheDocument();
    expect(screen.getByTestId('loc')).not.toHaveTextContent('#');
  });
});
