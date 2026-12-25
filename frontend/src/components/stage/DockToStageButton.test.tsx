import { describe, expect, it, beforeEach } from 'vitest';
import { fireEvent, render, screen } from '@testing-library/react';
import { MemoryRouter, useLocation } from 'react-router-dom';
import { DockToStageButton } from './DockToStageButton';
import { getShellMode, setShellMode } from '@/lib/uiMode';

function LocationProbe() {
  const loc = useLocation();
  return <div data-testid="loc">{`${loc.pathname}${loc.search}`}</div>;
}

describe('DockToStageButton', () => {
  beforeEach(() => {
    localStorage.clear();
  });

  it('activates Stage shell mode before navigating when clicked in Classic mode', () => {
    setShellMode('classic');
    expect(getShellMode()).toBe('classic');

    render(
      <MemoryRouter initialEntries={['/tasks']}>
        <DockToStageButton kind="task" sub="scheduled" />
        <LocationProbe />
      </MemoryRouter>,
    );

    fireEvent.click(screen.getByRole('button', { name: 'Dock to Stage' }));
    expect(getShellMode()).toBe('stage');
    expect(screen.getByTestId('loc')).toHaveTextContent('/home?stage=task&stage_sub=scheduled');
  });
});
