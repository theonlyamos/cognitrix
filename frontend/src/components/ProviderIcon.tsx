import { useId, useMemo } from 'react';
import { CUSTOM_ACP_PREFIX, isCustomAcpHarness } from '@/lib/providers';
import { cn } from '@/lib/utils';
import { Select, type SelectProps } from '@/lib/components/ui/select';

// Each provider's logo (assets/provider-icons, from Lobe Icons, MIT: see the
// LICENSE.md there). The plain ones draw in the text colour, so they read in
// light and dark; the coloured ones keep their own colours.
const RAW = import.meta.glob('../assets/provider-icons/*.svg', { query: '?raw', import: 'default', eager: true }) as Record<string, string>;
const ICONS: Record<string, string> = Object.fromEntries(
  Object.entries(RAW).map(([path, svg]) => [path.split('/').pop()!.replace(/\.svg$/, ''), svg]),
);
/** Providers that share another one's logo. */
const SAME_AS: Record<string, string> = { chatgpt: 'openai', gemini: 'google', 'gemini-cli': 'google', vertex: 'google' };

export function hasProviderIcon(provider: string | null | undefined): boolean {
  const id = (provider || '').toLowerCase();
  return Boolean(ICONS[SAME_AS[id] || id]);
}

/** A provider's logo, or a plain chip when there is none. Decorative: the
 *  provider's name is always written beside it. */
export default function ProviderIcon({ provider, size = 16, className }: {
  provider: string | null | undefined;
  size?: number;
  className?: string;
}) {
  const id = (provider || '').toLowerCase();
  const raw = ICONS[SAME_AS[id] || id];
  // Gradients and masks carry ids: one per icon on the page, so two icons of
  // the same provider (one maybe hidden) never borrow each other's.
  const own = useId().replace(/[^a-zA-Z0-9_-]/g, '');
  const svg = useMemo(() => {
    if (!raw) return '';
    return raw
      .replace(/id="([^"]+)"/g, (_m, name) => `id="${name}-${own}"`)
      .replace(/url\(#([^)]+)\)/g, (_m, name) => `url(#${name}-${own})`)
      .replace('<svg ', `<svg width="${size}" height="${size}" aria-hidden="true" focusable="false" `);
  }, [raw, own, size]);
  if (!svg) {
    const initial = (isCustomAcpHarness(id) ? id.slice(CUSTOM_ACP_PREFIX.length).trim() : id).slice(0, 1);
    return (
      <span aria-hidden className={cn('inline-grid flex-none place-items-center rounded-[4px] bg-panel-2 font-mono text-[9px] uppercase text-fg-dim', className)}
        style={{ width: size, height: size }}>
        {initial}
      </span>
    );
  }
  // The markup is our own bundled file, never user input.
  return <span aria-hidden className={cn('inline-flex flex-none', className)} style={{ width: size, height: size }} dangerouslySetInnerHTML={{ __html: svg }} />;
}

/** A provider <Select> with the picked provider's logo at its start. Takes
 *  the same props as Select (an ``id`` from a Field reaches the select). */
export function ProviderSelect({ provider, className, ...props }: SelectProps & { provider: string }) {
  return (
    <span className="relative block">
      <ProviderIcon provider={provider} size={16} className="pointer-events-none absolute left-3 top-1/2 -translate-y-1/2" />
      <Select {...props} className={cn('pl-9', className)} />
    </span>
  );
}
