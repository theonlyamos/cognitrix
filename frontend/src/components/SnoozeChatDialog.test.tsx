import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, expect, it, vi } from 'vitest';
import { SnoozeChatDialog } from './SnoozeChatDialog';

describe('SnoozeChatDialog', () => {
  it('focuses the first preset on mount and keeps focus in the custom datetime input across re-renders with a fresh onClose', async () => {
    const user = userEvent.setup();
    const onSnooze = vi.fn().mockResolvedValue(undefined);
    const onClose1 = vi.fn();

    const { rerender } = render(
      <SnoozeChatDialog title="Trip to Accra" onSnooze={onSnooze} onClose={onClose1} />,
    );

    expect(screen.getByRole('button', { name: 'In 1 hour' })).toHaveFocus();

    const customInput = screen.getByLabelText('Or pick a date and time');
    await user.click(customInput);
    expect(customInput).toHaveFocus();

    // Parent re-renders (e.g. sidebar poll) with a brand-new onClose closure.
    const onClose2 = vi.fn();
    rerender(
      <SnoozeChatDialog title="Trip to Accra" onSnooze={onSnooze} onClose={onClose2} />,
    );

    expect(customInput).toHaveFocus();

    // Escape invokes the latest onClose callback stored in the ref.
    await user.keyboard('{Escape}');
    expect(onClose1).not.toHaveBeenCalled();
    expect(onClose2).toHaveBeenCalledTimes(1);
  });
});
