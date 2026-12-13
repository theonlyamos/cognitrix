// @vitest-environment node
import { describe, expect, it } from 'vitest';
import postcss from 'postcss';
import tailwindcss from 'tailwindcss';
import loadConfig from 'tailwindcss/loadConfig';
import { fileURLToPath } from 'node:url';

const config = loadConfig(fileURLToPath(new URL('../../tailwind.config.js', import.meta.url)));

async function build(classes: string) {
  const result = await postcss([
    tailwindcss({ ...config, content: [{ raw: `<div class="${classes}"></div>`, extension: 'html' }] }),
  ]).process('@tailwind utilities;', { from: undefined });
  return result.css;
}

describe('tailwind phone variants', () => {
  // The raw `side` screen makes Tailwind drop its own max-* variants, so the
  // config adds them back. Without that, max-md:… classes build to nothing.
  it('builds max-sm, max-md and max-lg classes as below-the-breakpoint rules', async () => {
    const css = await build('max-sm:hidden max-md:px-4 max-lg:block');
    expect(css).toMatch(/not all and \(min-width: 640px\)[^}]*\{\s*\.max-sm\\:hidden/);
    expect(css).toMatch(/not all and \(min-width: 768px\)[^}]*\{\s*\.max-md\\:px-4/);
    expect(css).toMatch(/not all and \(min-width: 1024px\)[^}]*\{\s*\.max-lg\\:block/);
  });
});
