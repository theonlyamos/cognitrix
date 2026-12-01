import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { ServerVoicesSettings } from './ServerVoices';

const apiGet = vi.hoisted(() => vi.fn());
const apiPut = vi.hoisted(() => vi.fn());
const apiDelete = vi.hoisted(() => vi.fn());

vi.mock('@/lib/api', () => ({
  api: { get: apiGet, put: apiPut, delete: apiDelete },
  errorMessage: (_e: unknown, fallback: string) => fallback,
}));

const OLD = 'a'.repeat(32);
const KEPT = 'b'.repeat(32);

describe('ServerVoicesSettings', () => {
  beforeEach(() => {
    apiGet.mockReset().mockImplementation(async (url: string) => (url === '/admin/users'
      ? { data: { users: [{ id: 'u1', name: 'Kofi', email: 'kofi@example.com' }] } }
      : { data: { voices: [
        { id: OLD, title: 'Old clone', state: 'trained', owner: '', owner_name: '' },
        { id: KEPT, title: 'Ama', state: 'trained', owner: 'u2', owner_name: 'ama@example.com' },
      ] } }));
    apiPut.mockReset().mockResolvedValue({ data: {} });
    apiDelete.mockReset().mockResolvedValue({ data: {} });
  });

  it('gives a voice nobody owns to its person, or deletes it', async () => {
    render(<ServerVoicesSettings />);
    expect(await screen.findByText('Nobody here owns it')).toBeInTheDocument();
    expect(screen.getByText('Belongs to ama@example.com')).toBeInTheDocument();
    fireEvent.change(screen.getByRole('combobox'), { target: { value: 'u1' } });
    fireEvent.click(screen.getByRole('button', { name: 'Give' }));
    await waitFor(() => expect(apiPut).toHaveBeenCalledWith(`/audio/fish/server-voices/${OLD}/owner`, { user_id: 'u1' }));
    fireEvent.click(screen.getAllByRole('button', { name: 'Delete' })[1]);
    fireEvent.click(screen.getByRole('button', { name: 'Delete for good' }));
    await waitFor(() => expect(apiDelete).toHaveBeenCalledWith(`/audio/fish/server-voices/${KEPT}`));
  });

  it('shows nothing without a server key', async () => {
    apiGet.mockRejectedValue(new Error('400'));
    const { container } = render(<ServerVoicesSettings heading={<h3>Heading</h3>} />);
    await waitFor(() => expect(apiGet).toHaveBeenCalled());
    expect(container).toBeEmptyDOMElement();
  });
});
