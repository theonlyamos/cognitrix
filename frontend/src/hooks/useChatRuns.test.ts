import { describe, expect, it } from 'vitest';
import { replayBoundary } from './useChatRuns';

const entry = (content: string, type = 'text') => ({ role: 'user', type, content });

describe('replayBoundary', () => {
  const unfolded = Array.from({ length: 20 }, (_, i) => entry(`m${i}`));
  const summary = entry('[Summary of the earlier conversation]\nolder things', 'summary');
  const folded = [summary, ...unfolded.slice(12)];
  const run = { history_len: 9, history_fold: { before: 20, head: summary.content.slice(0, 200) } };

  it('keeps the unfolded boundary until the folded history is saved', () => {
    expect(replayBoundary(unfolded, run)).toBe(20);
  });

  it('uses the folded boundary once it is saved', () => {
    expect(replayBoundary(folded, run)).toBe(9);
  });

  it('is the plain boundary when nothing was folded', () => {
    expect(replayBoundary(unfolded, { history_len: 7 })).toBe(7);
  });
});
