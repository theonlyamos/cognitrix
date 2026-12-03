import { render, screen } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import { Toggle } from './Notifications';

describe('Toggle', () => {
  // The hidden checkbox is position:absolute (sr-only). Without a positioned
  // label it anchors to <body>, makes the page taller than the window, and
  // focusing it scrolls the whole app up, leaving a blank screen.
  it('keeps its hidden checkbox inside a positioned label', () => {
    render(<Toggle checked={false} onChange={() => {}} label="Reduce motion" />);
    const input = screen.getByLabelText('Reduce motion');
    expect(input).toHaveClass('sr-only');
    expect(input.closest('label')).toHaveClass('relative');
  });
});
