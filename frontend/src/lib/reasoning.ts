/** Reasoning levels sent as the OpenAI-compatible `reasoning_effort` param.
 *  '' means "don't send it": the agent's setting, or the provider's default. */
export const REASONING_LEVELS: { value: string; label: string; short: string }[] = [
  { value: 'none', label: 'None', short: 'N' },
  { value: 'minimal', label: 'Minimal', short: 'Mn' },
  { value: 'low', label: 'Low', short: 'L' },
  { value: 'medium', label: 'Medium', short: 'M' },
  { value: 'high', label: 'High', short: 'H' },
  { value: 'xhigh', label: 'Extra high', short: 'XH' },
  { value: 'max', label: 'Max', short: 'Mx' },
];

/** One or two letters for the compact effort chip in the chat box (M, H, XH). */
export function reasoningShort(value: string | undefined | null): string {
  return REASONING_LEVELS.find((l) => l.value === value)?.short ?? '';
}

export function reasoningLabel(value: string | undefined | null): string {
  return REASONING_LEVELS.find((l) => l.value === value)?.label ?? 'Default';
}
