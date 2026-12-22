import type { ChatMessage } from '@/context/SessionContext';

export type ServiceTier = '' | 'standard' | 'fast' | 'ultrafast';
export type ActionPacing = '' | 'deliberate' | 'balanced' | 'fast';

export interface SpeedOption<T extends string = string> {
  value: T;
  label: string;
  short: string;
  detail: string;
}

/** Speed tiers for direct API routes (standard / fast / ultrafast). */
export const SERVICE_TIERS: readonly SpeedOption<'standard' | 'fast' | 'ultrafast'>[] = [
  { value: 'standard', label: 'Standard', short: 'Std', detail: 'Normal speed and cost.' },
  { value: 'fast', label: 'Fast', short: 'Fast', detail: 'Priority speed tier when supported (higher cost).' },
  { value: 'ultrafast', label: 'Ultrafast', short: 'Ultra', detail: 'Fastest available tier when supported.' },
];

/** Computer-use action pacing levels (tunes settle waits and batch size). */
export const ACTION_PACING_LEVELS: readonly SpeedOption<'deliberate' | 'balanced' | 'fast'>[] = [
  { value: 'deliberate', label: 'Deliberate', short: 'Delib', detail: 'Longer settle waits and smaller action batches.' },
  { value: 'balanced', label: 'Balanced', short: 'Bal', detail: 'Default settle waits and batch size for computer use.' },
  { value: 'fast', label: 'Fast', short: 'Fast', detail: 'Shorter settle waits and larger action batches.' },
];

/** Direct API providers that support a service_tier / speed tier request parameter. */
export const SERVICE_TIER_PROVIDERS = ['openai', 'anthropic', 'chatgpt', 'groq'] as const;

const VALID_SERVICE_TIERS = new Set<string>(SERVICE_TIERS.map((t) => t.value));
const VALID_ACTION_PACING = new Set<string>(ACTION_PACING_LEVELS.map((p) => p.value));

export function supportsServiceTier(provider: string | null | undefined): boolean {
  const normalized = (provider || '').trim().toLowerCase();
  return (SERVICE_TIER_PROVIDERS as readonly string[]).includes(normalized);
}

export function normalizeServiceTier(value: unknown): ServiceTier {
  if (typeof value !== 'string') return '';
  const normalized = value.trim().toLowerCase();
  return VALID_SERVICE_TIERS.has(normalized) ? (normalized as ServiceTier) : '';
}

export function normalizeActionPacing(value: unknown): ActionPacing {
  if (typeof value !== 'string') return '';
  const normalized = value.trim().toLowerCase();
  return VALID_ACTION_PACING.has(normalized) ? (normalized as ActionPacing) : '';
}

export function serviceTierLabel(value: string | null | undefined): string {
  const normalized = normalizeServiceTier(value);
  return SERVICE_TIERS.find((t) => t.value === normalized)?.label ?? 'Default';
}

export function serviceTierShort(value: string | null | undefined): string {
  const normalized = normalizeServiceTier(value);
  return SERVICE_TIERS.find((t) => t.value === normalized)?.short ?? '';
}

export function actionPacingLabel(value: string | null | undefined): string {
  const normalized = normalizeActionPacing(value);
  return ACTION_PACING_LEVELS.find((p) => p.value === normalized)?.label ?? 'Default';
}

export function actionPacingShort(value: string | null | undefined): string {
  const normalized = normalizeActionPacing(value);
  return ACTION_PACING_LEVELS.find((p) => p.value === normalized)?.short ?? '';
}

const DEFAULT_RETURNED_TIERS = new Set(['default', 'standard', 'standard_only', 'auto', 'on_demand']);

const RETURNED_TIER_LABELS: Record<string, string> = {
  priority: 'Priority',
  fast: 'Fast',
  ultrafast: 'Ultrafast',
  flex: 'Flex',
  scale: 'Scale',
  performance: 'Performance',
};

/** Format a provider-returned service_tier for a subtle UI badge, or null when default/unset. */
export function formatReturnedTier(tier: string | null | undefined): string | null {
  if (typeof tier !== 'string') return null;
  const normalized = tier.trim().toLowerCase();
  if (!normalized || DEFAULT_RETURNED_TIERS.has(normalized)) return null;
  if (RETURNED_TIER_LABELS[normalized]) return RETURNED_TIER_LABELS[normalized];
  const pretty = normalized.replace(/[_-]+/g, ' ').trim();
  if (!pretty) return null;
  return pretty[0].toUpperCase() + pretty.slice(1);
}

/** Extract a provider-returned service_tier from an SSE event or saved history entry. */
export function extractReturnedTier(payload: Record<string, unknown> | null | undefined): string | null {
  if (!payload || typeof payload !== 'object') return null;
  const timing = payload.timing && typeof payload.timing === 'object'
    ? (payload.timing as Record<string, unknown>)
    : null;
  const usage = payload.usage && typeof payload.usage === 'object'
    ? (payload.usage as Record<string, unknown>)
    : null;
  for (const candidate of [payload.service_tier, timing?.service_tier, usage?.service_tier]) {
    if (typeof candidate === 'string' && candidate.trim()) return candidate.trim();
  }
  return null;
}

const UPLOAD_NOTE_PREFIX = '[User uploaded files, readable with your file tools:]';

/** Pair returned service_tier values on saved history rows to the rendered assistant message IDs. */
export function extractHistoryServiceTiers(
  rawEntries: ReadonlyArray<object> | null | undefined,
  messages: ReadonlyArray<ChatMessage>,
): Record<string, string> {
  if (!rawEntries?.length || !messages.length) return {};
  const tierByTurn = new Map<number, string>();
  let rawTurn = 0;
  for (const raw of rawEntries) {
    if (!raw || typeof raw !== 'object') continue;
    const entry = raw as Record<string, unknown>;
    const role = String(entry.role || '').toLowerCase();
    const type = String(entry.type || '');
    const content = typeof entry.content === 'string' ? entry.content : '';
    if (role === 'user' && (type === 'text' || type === '') && content.trim() && !content.startsWith(UPLOAD_NOTE_PREFIX)) {
      rawTurn += 1;
      continue;
    }
    const tier = extractReturnedTier(entry);
    if (tier && (role === 'assistant' || (role === 'system' && type === 'turn_timing'))) {
      tierByTurn.set(rawTurn, tier);
    }
  }
  if (tierByTurn.size === 0) return {};

  const lastAssistantByTurn = new Map<number, string>();
  let msgTurn = 0;
  for (const message of messages) {
    if (message.role === 'user' && !message.steered && message.content.trim() && !message.content.startsWith(UPLOAD_NOTE_PREFIX)) {
      msgTurn += 1;
      continue;
    }
    if (message.role === 'assistant') {
      lastAssistantByTurn.set(msgTurn, message.id);
    }
  }

  const out: Record<string, string> = {};
  for (const [turn, tier] of tierByTurn.entries()) {
    const id = lastAssistantByTurn.get(turn);
    if (id) out[id] = tier;
  }
  return out;
}
