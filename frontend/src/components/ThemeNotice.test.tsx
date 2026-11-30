import { describe, expect, it } from 'vitest';
import { themeChange, themeChanges } from './ThemeNotice';

describe('themeChange', () => {
  it('reads a Set Theme result', () => {
    expect(themeChange('Set Theme', 'Theme changed: Tokyo Night (light: Tokyo Night, dark: Tokyo Night, mode: dark). Previous: {"mode": "", "light": "signal", "dark": "signal"}'))
      .toEqual({ name: 'Tokyo Night', previous: { mode: '', light: 'signal', dark: 'signal' } });
  });

  it('reads a result that carries a note for the agent on later lines', () => {
    expect(themeChange('set_theme', 'Theme changed: Dusk (light: Signal, dark: Dusk, mode: dark). Previous: {"mode": "", "light": "signal", "dark": "signal", "created": "dusk"}\nThe theme has the built-in Dunes artwork for now. Next, draw artwork.'))
      .toEqual({ name: 'Dusk', previous: { mode: '', light: 'signal', dark: 'signal', created: 'dusk' } });
  });

  it('ignores other tools and failures', () => {
    expect(themeChange('Memory', 'Theme changed: x (y). Previous: {}')).toBeNull();
    expect(themeChange('set_theme', 'There is no theme called "Barbie".')).toBeNull();
    expect(themeChange('set_theme', null)).toBeNull();
  });
});

describe('themeChanges', () => {
  const line = (name: string, prev: string) =>
    `Theme changed: ${name} (light: Signal, dark: ${name}, mode: dark). Previous: {"mode": "", "light": "signal", "dark": "${prev}"}`;

  it('reads theme changes a Run Code script made, once each', () => {
    const result = [
      'Ran 2 tool calls (2 succeeded)',
      'Result:\n' + line('Christmas', 'signal'),
      'Shown in the chat:\n' + line('Christmas', 'signal') + '\n' + line('Christmas in the pines artwork on Christmas', 'christmas'),
    ].join('\n\n');
    expect(themeChanges('Run Code', result).map((c) => c.name))
      .toEqual(['Christmas', 'Christmas in the pines artwork on Christmas']);
  });

  it('still reads a direct Set Theme call and ignores other tools', () => {
    expect(themeChanges('set_theme', line('Nord', 'signal'))).toHaveLength(1);
    expect(themeChanges('Memory', line('Nord', 'signal'))).toEqual([]);
    expect(themeChanges('Run Code', 'Result:\ndone')).toEqual([]);
  });
});
