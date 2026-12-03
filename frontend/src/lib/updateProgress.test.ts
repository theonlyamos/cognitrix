import { describe, expect, it } from 'vitest';
import { describeUpdateProgress } from './updateProgress';

const MB = 1024 * 1024;

describe('describeUpdateProgress', () => {
  it('shows megabytes and percent when the size is known', () => {
    const { text, percent } = describeUpdateProgress({ phase: 'downloading', version: '0.7.1', downloaded: 12.4 * MB, total: 85 * MB });
    expect(percent).toBe(14);
    expect(text).toContain('12.4 MB of 85.0 MB (14%)');
  });

  it('shows only what has arrived when the size is unknown', () => {
    const { text, percent } = describeUpdateProgress({ phase: 'downloading', version: '0.7.1', downloaded: 3 * MB, total: null });
    expect(percent).toBeNull();
    expect(text).toContain('3.0 MB so far');
  });

  it('never goes past 100%', () => {
    expect(describeUpdateProgress({ phase: 'downloading', version: '1', downloaded: 2 * MB, total: MB }).percent).toBe(100);
  });

  it('says it is installing once the download is done', () => {
    const { text, percent } = describeUpdateProgress({ phase: 'installing', version: '0.7.1', downloaded: MB, total: MB });
    expect(percent).toBe(100);
    expect(text).toContain('0.7.1');
  });
});
