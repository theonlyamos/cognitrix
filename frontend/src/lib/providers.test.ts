import { describe, expect, it } from 'vitest';
import { MODELS, ignoresTemperature } from './providers';

describe('providers', () => {
  it('lists updated Vertex, Google, OpenRouter, Anthropic, and CLI models', () => {
    expect(MODELS.vertex).toEqual([
      'google/gemini-4-hydrogen',
      'google/gemini-helium',
      'google/gemini-4-neon',
      'google/gemini-4-carbon',
      'google/gemini-4-argon',
      'google/gemini-3.8-flash',
      'google/gemini-3.5-flash-lite',
      'deepseek-ai/deepseek-v4.1-flash-maas',
      'zai-org/glm-5.2-maas',
      'openai/gpt-oss-120b-maas',
      'google/gemma-4-26b-a4b-it-maas',
      'xai/grok-4.7',
      'xai/grok-4.6',
    ]);
    expect(MODELS.google).toEqual([
      'gemini-4-hydrogen',
      'gemini-helium',
      'gemini-4-neon',
      'gemini-4-carbon',
      'gemini-4-argon',
      'gemini-3.8-flash',
      'gemini-3.5-flash-lite',
      'gemini-3.1-pro-preview',
    ]);
    expect(MODELS.openrouter[0]).toBe('google/gemini-4-hydrogen');
    expect(new Set(MODELS.openrouter).size).toBe(MODELS.openrouter.length);
    expect(MODELS.openrouter).toContain('google/gemini-helium');
    expect(MODELS.openrouter).toContain('anthropic/claude-sonnet-5.6');
    expect(MODELS.openrouter).toContain('anthropic/claude-opus-5.6');
    expect(MODELS.openrouter).toContain('anthropic/claude-fable-5.2');
    expect(MODELS.openrouter).not.toContain('google/gemini-3.6-flash');

    expect(MODELS.anthropic).toEqual([
      'claude-sonnet-5-6',
      'claude-opus-5-6',
      'claude-fable-5-2',
      'claude-haiku-5-5',
      'claude-sonnet-5-5',
      'claude-opus-5-5',
      'claude-fable-5-1',
      'claude-opus-5',
      'claude-sonnet-5',
      'claude-opus-4-8',
      'claude-sonnet-4-6',
    ]);
    expect(MODELS['claude-code']).toEqual([
      'claude-opus-5-6',
      'claude-sonnet-5-6',
      'claude-haiku-5-5',
      'claude-fable-5-2',
    ]);
    expect(MODELS['copilot-cli']).toEqual([
      'auto',
      'claude-sonnet-5.6',
      'claude-opus-5.6',
      'gpt-6.2-sol',
    ]);
    expect(MODELS.opencode).toEqual([
      'openai/gpt-6.2-sol',
      'anthropic/claude-sonnet-5-6',
      'anthropic/claude-opus-5-6',
      'github-copilot/gpt-5.5',
    ]);
  });

  it('ignores temperature for Claude 4.7+, dotted slugs, and mythos models', () => {
    expect(ignoresTemperature('anthropic', 'claude-mythos-5-2')).toBe(true);
    expect(ignoresTemperature('anthropic', 'claude-sonnet-5-6')).toBe(true);
    expect(ignoresTemperature('anthropic', 'claude-sonnet-5.6')).toBe(true);
    expect(ignoresTemperature('anthropic', 'claude-opus-5-6')).toBe(true);
    expect(ignoresTemperature('anthropic', 'claude-opus-5.6')).toBe(true);
    expect(ignoresTemperature('anthropic', 'anthropic/claude-sonnet-5.6')).toBe(true);
    expect(ignoresTemperature('anthropic', 'claude-opus-4.7')).toBe(true);
    expect(ignoresTemperature('anthropic', 'claude-opus-4-7')).toBe(true);

    expect(ignoresTemperature('anthropic', 'claude-sonnet-4.6')).toBe(false);
    expect(ignoresTemperature('anthropic', 'claude-sonnet-4-6')).toBe(false);
    expect(ignoresTemperature('anthropic', 'claude-haiku-4-5')).toBe(false);
    expect(ignoresTemperature('google', 'claude-sonnet-5-6')).toBe(false);
    expect(ignoresTemperature('chatgpt', 'gpt-6.2-sol')).toBe(true);
    expect(ignoresTemperature('claude-code', 'claude-haiku-4-5')).toBe(true);
  });
});
