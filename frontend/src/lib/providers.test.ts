import { afterEach, describe, expect, it } from 'vitest';
import {
  ASK_HARNESSES,
  CUSTOM_ACP_PREFIX,
  HARNESS_PROVIDERS,
  MODELS,
  PROVIDER_LABELS,
  clearCustomAcpLabels,
  getCustomAcpLabelsVersion,
  ignoresTemperature,
  isAskHarness,
  isCustomAcpHarness,
  isHarness,
  providerLabel,
  setCustomAcpLabels,
  subscribeCustomAcpLabels,
} from './providers';

describe('providers', () => {
  afterEach(() => {
    clearCustomAcpLabels();
  });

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

  it('ignores temperature for Claude 4.7+, dotted slugs, mythos models, and harnesses', () => {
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
    expect(ignoresTemperature('acp:kiro', 'default')).toBe(true);
  });

  it('identifies custom ACP harnesses and includes them in harness and ask helpers', () => {
    expect(CUSTOM_ACP_PREFIX).toBe('acp:');

    expect(isCustomAcpHarness('acp:kiro')).toBe(true);
    expect(isCustomAcpHarness('ACP:My-Agent')).toBe(true);
    expect(isCustomAcpHarness('  acp:fx  ')).toBe(true);
    expect(isCustomAcpHarness('acp:')).toBe(false);
    expect(isCustomAcpHarness('acp:   ')).toBe(false);
    expect(isCustomAcpHarness('claude-code')).toBe(false);
    expect(isCustomAcpHarness('openai')).toBe(false);
    expect(isCustomAcpHarness('')).toBe(false);
    expect(isCustomAcpHarness(null)).toBe(false);
    expect(isCustomAcpHarness(undefined)).toBe(false);

    for (const h of HARNESS_PROVIDERS) {
      expect(isHarness(h), h).toBe(true);
    }
    expect(HARNESS_PROVIDERS).toContain('opencode');
    expect(isHarness('acp:kiro')).toBe(true);
    expect(isHarness('ACP:custom_cli')).toBe(true);
    expect(isHarness('acp:')).toBe(false);
    expect(isHarness('openai')).toBe(false);
    expect(isHarness(null)).toBe(false);

    for (const h of ASK_HARNESSES) {
      expect(isAskHarness(h), h).toBe(true);
    }
    expect(ASK_HARNESSES).toContain('opencode');
    expect(isAskHarness('acp:kiro')).toBe(true);
    expect(isAskHarness('acp:')).toBe(false);
    expect(isAskHarness('openai')).toBe(false);
    expect(isAskHarness(undefined)).toBe(false);
  });

  it('formats labels for built-in providers and custom ACP harnesses', () => {
    for (const [id, label] of Object.entries(PROVIDER_LABELS)) {
      expect(providerLabel(id), id).toBe(label);
    }
    expect(providerLabel('unknown-provider')).toBe('unknown-provider');
    expect(providerLabel('')).toBe('');
    expect(providerLabel(null)).toBe('');

    expect(providerLabel('acp:kiro')).toBe('Kiro (ACP)');
    expect(providerLabel('acp:fx')).toBe('Fx (ACP)');
    expect(providerLabel('acp:my-agent')).toBe('My Agent (ACP)');
    expect(providerLabel('ACP:code_bot')).toBe('Code Bot (ACP)');

    setCustomAcpLabels([
      { id: 'kiro', provider_key: 'acp:kiro', label: 'Kiro CLI' },
      { id: 'fx', label: 'FX Agent' },
    ]);
    expect(providerLabel('acp:kiro')).toBe('Kiro CLI');
    expect(providerLabel('ACP:KIRO')).toBe('Kiro CLI');
    expect(providerLabel('acp:fx')).toBe('FX Agent');
    expect(providerLabel('acp:other')).toBe('Other (ACP)');

    clearCustomAcpLabels();
    expect(providerLabel('acp:kiro')).toBe('Kiro (ACP)');
  });

  it('notifies reactive subscribers on custom ACP label changes and supports merge mode', () => {
    let notifications = 0;
    const unsub = subscribeCustomAcpLabels(() => { notifications += 1; });
    const v0 = getCustomAcpLabelsVersion();

    // Clearing when already empty is a no-op
    clearCustomAcpLabels();
    expect(notifications).toBe(0);
    expect(getCustomAcpLabelsVersion()).toBe(v0);

    setCustomAcpLabels([{ id: 'kiro', label: 'Kiro CLI' }]);
    const v1 = getCustomAcpLabelsVersion();
    expect(v1).toBe(v0 + 1);
    expect(notifications).toBe(1);
    expect(providerLabel('acp:kiro')).toBe('Kiro CLI');

    // Setting identical labels does not spuriously notify
    setCustomAcpLabels([{ provider_key: 'acp:kiro', label: 'Kiro CLI' }]);
    expect(notifications).toBe(1);
    expect(getCustomAcpLabelsVersion()).toBe(v1);

    // Merge preserves existing labels and accepts already-prefixed acp:* ids
    setCustomAcpLabels([{ id: 'acp:goose', label: 'Goose ACP' }], { merge: true });
    expect(notifications).toBe(2);
    expect(providerLabel('acp:kiro')).toBe('Kiro CLI');
    expect(providerLabel('acp:goose')).toBe('Goose ACP');

    unsub();
    clearCustomAcpLabels();
    expect(notifications).toBe(2);
    expect(providerLabel('acp:kiro')).toBe('Kiro (ACP)');
    expect(providerLabel('acp:goose')).toBe('Goose (ACP)');
  });
});
