import { act, render } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { useReducedMotion } from '@/hooks/useReducedMotion';

function Probe() {
  return <span data-testid="m">{useReducedMotion() ? 'still' : 'moving'}</span>;
}

describe('useReducedMotion', () => {
  afterEach(() => vi.unstubAllGlobals());

  it('follows the computer setting while the app is open', () => {
    let matches = false;
    const listeners = new Set<() => void>();
    vi.stubGlobal('matchMedia', (q: string) => ({
      media: q,
      get matches() { return matches; },
      addEventListener: (_: string, fn: () => void) => listeners.add(fn),
      removeEventListener: (_: string, fn: () => void) => listeners.delete(fn),
    }));
    const { getByTestId, unmount } = render(<Probe />);
    expect(getByTestId('m').textContent).toBe('moving');
    act(() => { matches = true; listeners.forEach((fn) => fn()); });
    expect(getByTestId('m').textContent).toBe('still');
    unmount();
    expect(listeners.size).toBe(0);
  });
});
