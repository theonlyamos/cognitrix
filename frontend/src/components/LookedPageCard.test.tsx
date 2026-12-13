import { render, screen, waitFor } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { ChatMessageRow } from '@/components/ChatMessageRow';
import type { ChatMessage } from '@/context/SessionContext';
import { parseLookedPage } from '@/lib/pageContent';
import { parseChatEntries, toChatMessages } from '@/lib/transcript';

const apiGet = vi.hoisted(() => vi.fn());
vi.mock('@/lib/api', () => ({ api: { get: apiGet } }));

const SHOT = '0123456789abcdef01234567';
const PAGE = { url: 'https://x.com/home', title: '(3) Home / X', shot: SHOT };

beforeEach(() => {
  apiGet.mockReset();
  apiGet.mockResolvedValue({ data: new Blob(['x'], { type: 'image/jpeg' }) });
  URL.createObjectURL = vi.fn(() => 'blob:shot');
  URL.revokeObjectURL = vi.fn();
});

describe('a page an agent looked at in the person\'s browser', () => {
  it('is read from the tool outcome, and odd values are dropped', () => {
    expect(parseLookedPage(PAGE)).toEqual({ ...PAGE, selection: false, addressOnly: false, looked: true });
    expect(parseLookedPage({ ...PAGE, shot: '../../etc' })?.shot).toBe('');
    expect(parseLookedPage({ ...PAGE, url: 'javascript:alert(1)' })).toBeUndefined();
    expect(parseLookedPage(null)).toBeUndefined();
    expect(parseLookedPage('https://x.com')).toBeUndefined();
  });

  it('comes back when the chat is opened again', () => {
    const messages = toChatMessages(parseChatEntries([
      { role: 'assistant', type: 'tool_calls', content: '', tool_calls: [{ name: 'Look_At_Window', tool_call_id: 'c1', arguments: { window_id: 4 } }] },
      { role: 'tool', tool_call_id: 'c1', content: 'Tab 4 "(3) Home / X" at https://x.com/home', outcome: { status: 'success', page: PAGE } },
    ]));
    const tool = messages.find((m) => m.role === 'tool')?.tools?.[0];
    expect(tool?.page?.url).toBe('https://x.com/home');
    expect(tool?.page?.shot).toBe(SHOT);
  });

  it('shows as a card with its title, address and picture under the call', async () => {
    const message: ChatMessage = {
      id: 't1', role: 'tool', content: '',
      tools: [{ id: 'c1', name: 'Look_At_Window', status: 'done', result: 'Tab 4', page: parseLookedPage(PAGE) }],
    };
    render(<ChatMessageRow message={message} isLast={false} streaming={false} />);
    expect(screen.getByText('(3) Home / X')).toBeTruthy();
    expect(screen.getByText('x.com · in your browser')).toBeTruthy();
    expect(screen.getByText('(3) Home / X').closest('a')?.getAttribute('href')).toBe('https://x.com/home');
    await waitFor(() => expect(apiGet).toHaveBeenCalledWith(`/browser/shots/${SHOT}`, { responseType: 'blob' }));
    expect(await screen.findByRole('button', { name: 'Show the picture of the page' })).toBeTruthy();
  });

  it('is left out when a later look at the same page in the turn replaces it', () => {
    const message: ChatMessage = {
      id: 't1', role: 'tool', content: '',
      tools: [{ id: 'c1', name: 'Look_At_Window', status: 'done', result: 'Tab 4', page: parseLookedPage(PAGE) }],
    };
    render(<ChatMessageRow message={message} isLast={false} streaming={false} supersededCards="c1" />);
    expect(screen.queryByText('(3) Home / X')).toBeNull();
  });
});
