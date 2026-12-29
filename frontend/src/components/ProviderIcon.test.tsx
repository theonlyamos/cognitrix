import { render } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import ProviderIcon, { hasProviderIcon } from './ProviderIcon';
import { HARNESS_PROVIDERS, PROVIDERS } from '@/lib/providers';

describe('ProviderIcon', () => {
  it('has a logo for every provider and coding agent CLI', () => {
    for (const p of [...PROVIDERS, ...HARNESS_PROVIDERS]) expect(hasProviderIcon(p), p).toBe(true);
  });

  it('gives each icon its own gradient ids', () => {
    const { container } = render(<><ProviderIcon provider="bedrock" /><ProviderIcon provider="bedrock" /></>);
    const ids = [...container.querySelectorAll('[id]')].map((el) => el.id);
    expect(ids.length).toBeGreaterThan(1);
    expect(new Set(ids).size).toBe(ids.length);
    const fills = [...container.querySelectorAll('[fill^="url(#"]')].map((el) => el.getAttribute('fill')!.slice(5, -1));
    for (const f of fills) expect(ids).toContain(f);
  });

  it('falls back to a letter for an unknown provider', () => {
    const { container } = render(<ProviderIcon provider="mystery" />);
    expect(container.textContent).toBe('m');
  });

  it('uses the slug initial for a custom ACP harness', () => {
    const { container } = render(<ProviderIcon provider="acp:kiro" />);
    expect(container.textContent).toBe('k');
  });
});
