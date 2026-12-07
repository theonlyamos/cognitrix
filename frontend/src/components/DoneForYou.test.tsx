import { describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { DoneForYou } from './DoneForYou';

const api = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }));
const nav = vi.hoisted(() => vi.fn());

vi.mock('@/lib/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/api')>()),
  api,
}));
vi.mock('react-router-dom', async (importOriginal) => ({
  ...(await importOriginal<typeof import('react-router-dom')>()),
  useNavigate: () => nav,
}));

describe('DoneForYou', () => {
  it('lists what check-ins did and opens the undo chat', async () => {
    api.get.mockResolvedValue({ data: [
      { id: 'd1', agent_id: 'a', agent_name: 'Ada', title: 'Filed receipts', details: 'Moved 12 receipts', undo: 'Move back', status: 'done' },
      { id: 'd2', agent_id: 'a', agent_name: 'Ada', title: 'Drafted a reply', details: '', undo: '', status: 'undone' },
    ] });
    api.post.mockResolvedValue({ data: { session_id: 's9' } });
    render(<MemoryRouter><DoneForYou /></MemoryRouter>);
    expect(await screen.findByText('Filed receipts')).toBeInTheDocument();
    expect(screen.getByText('Undone')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Undo Filed receipts' }));
    await waitFor(() => expect(nav).toHaveBeenCalledWith('/home?chat=s9'));
    expect(api.post).toHaveBeenCalledWith('/done-for-you/d1/undo');
  });

  it('stays hidden while nothing was done', async () => {
    api.get.mockResolvedValue({ data: [] });
    const { container } = render(<MemoryRouter><DoneForYou /></MemoryRouter>);
    await waitFor(() => expect(api.get).toHaveBeenCalled());
    expect(container).toBeEmptyDOMElement();
  });
});
