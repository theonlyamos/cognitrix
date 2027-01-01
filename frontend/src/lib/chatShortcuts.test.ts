import { describe, expect, it } from 'vitest';
import { stripThinking } from '@/lib/chatShortcuts';

describe('stripThinking (code-aware)', () => {
  it('strips inline reasoning while preserving literal <think> inside code spans and fences', () => {
    expect(stripThinking('<think>internal plan</think>\nUse `<think>` tags.')).toBe('Use `<think>` tags.');
    expect(stripThinking('```xml\n<think>sample</think>\n```\nDone.')).toBe('```xml\n<think>sample</think>\n```\nDone.');
    expect(stripThinking('<think>\n```python\nunclosed\n</think>\nVisible reply')).toBe('Visible reply');
  });
});
