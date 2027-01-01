import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, expect, it } from 'vitest';
import {
  answerWords,
  stripInlineThinking,
  ThinkingBlock,
  thinkingHeadline,
  thinkingText,
} from '@/components/ThinkingBlock';

describe('code-aware <think> tag parsing', () => {
  it('ignores <think> and </think> inside inline code spans', () => {
    const content = 'Use `<think>` and `</think>` or `` `<think>` `` in Markdown.\nSecond paragraph stays intact.';
    expect(thinkingText(content)).toBe('');
    expect(stripInlineThinking(content)).toBe(content);
    expect(answerWords(content)).toBe(content);
  });

  it('ignores <think> and </think> inside fenced code blocks (backtick and tilde)', () => {
    const backtickFence = [
      'Example:',
      '```xml',
      '<think>',
      'not reasoning',
      '</think>',
      '```',
      'Trailing explanation.',
    ].join('\n');
    expect(thinkingText(backtickFence)).toBe('');
    expect(stripInlineThinking(backtickFence)).toBe(backtickFence);
    expect(answerWords(backtickFence)).toBe(backtickFence);

    const tildeFence = [
      '~~~html',
      '<think>unclosed inside fence',
      '~~~',
      'After tilde fence.',
    ].join('\n');
    expect(thinkingText(tildeFence)).toBe('');
    expect(answerWords(tildeFence)).toBe(tildeFence);
  });

  it('ignores unclosed <think> inside an unclosed streaming fenced code block', () => {
    const streamingFence = 'Here is an example:\n```xml\n<think>inside code';
    expect(thinkingText(streamingFence)).toBe('');
    expect(stripInlineThinking(streamingFence)).toBe(streamingFence);
  });

  it('extracts real thinking even when both reasoning and reply mention `<think>`', () => {
    const content = '<think>Explain `<think>` and `</think>` safely.</think>\n\nUse `<think>` in your prompt.';
    expect(thinkingText(content)).toBe('Explain `<think>` and `</think>` safely.');
    expect(stripInlineThinking(content)).toBe('Use `<think>` in your prompt.');
    expect(answerWords(content)).toBe('Use `<think>` in your prompt.');
  });

  it('keeps plain saved replies untouched even with bare <think>', () => {
    const content = 'Wrap it in <think> tags.';
    expect(answerWords(content, true)).toBe(content);
  });
});

describe('thinkingHeadline (Option 2A)', () => {
  it('extracts the latest bold Markdown heading inside reasoning', () => {
    const reasoning = [
      '**Reading config files**',
      'Looking at `settings.py` first.',
      '',
      '**Checking the login redirect**',
      'Inspecting **cookie** handling in `auth.ts`.',
    ].join('\n');
    expect(thinkingHeadline(reasoning)).toBe('Checking the login redirect');
  });

  it('strips inline markdown and trailing colons from bold headings', () => {
    expect(thinkingHeadline('### **Inspecting `auth.ts` flow:**\nDetails')).toBe('Inspecting auth.ts flow');
  });

  it('ignores bold markers inside fenced code blocks', () => {
    const reasoning = [
      '**Real step**',
      '```md',
      '**Fake heading inside code**',
      '```',
    ].join('\n');
    expect(thinkingHeadline(reasoning)).toBe('Real step');
  });

  it('falls back to the first clean sentence capped at 72 chars with markdown stripped', () => {
    expect(thinkingHeadline('Check [the docs](https://example.com) and `auth.ts`. Then run tests.')).toBe(
      'Check the docs and auth.ts.',
    );
    const longSentence = 'Investigate the authentication middleware redirect loop across all protected routes and check cookies.';
    const headline = thinkingHeadline(longSentence);
    expect(headline.length).toBeLessThanOrEqual(72);
    expect(headline.endsWith('…')).toBe(true);
  });

  it('returns empty string for empty reasoning', () => {
    expect(thinkingHeadline('   \n  ')).toBe('');
  });
});

describe('ThinkingBlock collapsed headline display', () => {
  it('shows the headline inline beside the label when collapsed and finished, while preserving label queries', async () => {
    const reasoning = '**Checking the login redirect**\nLet me inspect the route.';
    render(<ThinkingBlock text={reasoning} live={false} ms={14_000} />);

    const btn = screen.getByRole('button', { name: /Thought for 14s/ });
    expect(btn.textContent).toContain('Checking the login redirect');

    await userEvent.click(btn);
    expect(btn.getAttribute('aria-expanded')).toBe('true');
    expect(btn.textContent).not.toContain('Checking the login redirect');
    expect(screen.getByText(/Let me inspect the route\./)).toBeTruthy();
  });

  it('preserves exact accessible button name when finished without a time', () => {
    render(<ThinkingBlock text="Plan" live={false} />);
    const btn = screen.getByRole('button', { name: /^Thought it through$/ });
    expect(btn.textContent).toContain('Plan');
  });
});
