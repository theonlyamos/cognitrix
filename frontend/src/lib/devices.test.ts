import { expect, it, vi } from 'vitest';
import { getChatComputer, pendingChatComputerSave, setChatComputer } from './devices';
import { api } from './api';

vi.mock('./api', () => ({ api: { get: vi.fn(), put: vi.fn() } }));

it('saves concurrent computer choices in order and reads the last choice before a turn', async () => {
  let finishFirst!: () => void;
  const firstPending = new Promise<void>((resolve) => { finishFirst = resolve; });
  let saved = 'original';
  const put = vi.mocked(api.put).mockImplementation(async (_url, body) => {
    const { computer } = body as { computer: string };
    if (computer === 'first') await firstPending;
    saved = computer;
    return { data: { computer, device: null } };
  });
  const get = vi.mocked(api.get).mockImplementation(async () => ({ data: { computer: saved, device: null } }));

  const first = setChatComputer('chat', 'first');
  const second = setChatComputer('chat', 'second');
  const refresh = getChatComputer('chat');
  const beforeTurn = pendingChatComputerSave('chat');
  expect(put).toHaveBeenCalledTimes(1);
  expect(get).not.toHaveBeenCalled();
  // Opening a different chat never waits for this one's save.
  await getChatComputer('other');
  expect(get).toHaveBeenCalledWith('/computer/devices/chats/other');
  expect(get).not.toHaveBeenCalledWith('/computer/devices/chats/chat');

  finishFirst();
  await Promise.all([first, second]);
  expect(await refresh).toMatchObject({ computer: 'second' });
  expect(await beforeTurn).toMatchObject({ computer: 'second' });
  expect(saved).toBe('second');
  expect(pendingChatComputerSave('chat')).toBeUndefined();
});

it('continues saving the next pick after a failed save', async () => {
  vi.mocked(api.put)
    .mockRejectedValueOnce(new Error('device unpaired'))
    .mockResolvedValueOnce({ data: { computer: null, device: null } });
  const failed = setChatComputer('chat', 'removed');
  const next = setChatComputer('chat', null);
  await expect(failed).rejects.toThrow('device unpaired');
  await expect(next).resolves.toMatchObject({ computer: null });
});
