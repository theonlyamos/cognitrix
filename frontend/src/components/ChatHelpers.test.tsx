import { describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen } from '@testing-library/react';
import { ChatHelpersList, helperSummary, type ChatHelper } from './ChatHelpers';

const helper = (patch: Partial<ChatHelper> = {}): ChatHelper => ({
  id: 'c1', title: 'Fix the failing tests', agent_id: 'a1', agent_name: 'Coder', running: true, ...patch,
});

describe('ChatHelpersList', () => {
  it('lists each helper with Open, and Stop while it works', () => {
    const onOpen = vi.fn();
    const onStop = vi.fn();
    render(<ChatHelpersList helpers={[helper(), helper({ id: 'c2', agent_name: 'Researcher', running: false })]} onOpen={onOpen} onStop={onStop} />);
    expect(screen.getByText('Coder')).toBeInTheDocument();
    expect(screen.getAllByText('Fix the failing tests')).toHaveLength(2);
    fireEvent.click(screen.getByRole('button', { name: 'Stop Coder' }));
    expect(onStop).toHaveBeenCalledWith('c1');
    expect(screen.queryByRole('button', { name: 'Stop Researcher' })).toBeNull();
    fireEvent.click(screen.getAllByRole('button', { name: 'Open' })[1]);
    expect(onOpen).toHaveBeenCalledWith('c2');
  });

  it('sums up how many are working', () => {
    expect(helperSummary([helper(), helper({ id: 'c2', running: false })])).toBe('1 working');
    expect(helperSummary([helper({ running: false })])).toBe('1');
    expect(helperSummary([])).toBe('');
  });
});
