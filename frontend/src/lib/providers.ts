// Model providers offered in the agent editor and the first-run assistant
// setup. Keep PROVIDERS in step with SETUP_PROVIDERS in
// cognitrix/api/routes/onboarding.py, and BASE_URLS with the backend's
// _DEFAULT_BASE_URLS in cognitrix/providers/base.py.
export const PROVIDERS = ['openrouter', 'openai', 'chatgpt', 'anthropic', 'google', 'vertex', 'bedrock', 'groq', 'cerebras', 'ollama'];

/** Prefix for user-configured or registry ACP CLI harnesses (`acp:<id>`). */
export const CUSTOM_ACP_PREFIX = 'acp:';

export function isCustomAcpHarness(provider: string | null | undefined): boolean {
  const p = (provider || '').trim().toLowerCase();
  return p.startsWith(CUSTOM_ACP_PREFIX) && p.slice(CUSTOM_ACP_PREFIX.length).trim().length > 0;
}

/** Coding agent CLIs an agent can run on, signed in on this computer with the
 *  person's own plan or key (cognitrix/providers/harness.py HARNESSES). */
export const HARNESS_PROVIDERS = ['claude-code', 'codex', 'copilot-cli', 'opencode', 'antigravity-cli'];

export function isHarness(provider: string | null | undefined): boolean {
  if (!provider) return false;
  return HARNESS_PROVIDERS.includes(provider) || isCustomAcpHarness(provider);
}

/** How to install and sign in to each CLI (keep in step with HARNESSES). */
export const HARNESS_INSTALL: Record<string, string> = {
  'claude-code': 'npm install -g @anthropic-ai/claude-code, then run `claude` once and sign in',
  codex: 'npm install -g @openai/codex, then run `codex login` (Sign in with ChatGPT)',
  'copilot-cli': 'npm install -g @github/copilot, then run `copilot login` (needs a Copilot plan)',
  opencode: 'npm install -g opencode-ai, then run `opencode auth login`',
  'antigravity-cli':
    'curl -fsSL https://antigravity.google/cli/install.sh | bash (Windows PowerShell: irm https://antigravity.google/cli/install.ps1 | iex), then run `agy` once and sign in',
};

/** What a CLI agent may do to the files in its working folder. */
export const HARNESS_MODES = [
  { value: 'read_only', label: 'Read only', detail: 'Reads files and answers. Changes nothing.' },
  {
    value: 'ask', label: 'Ask first',
    detail: 'Changes files in the working folder, and shows you an Approve/Deny card before it runs a command or touches anything outside it.',
  },
  { value: 'edit', label: 'Edit files', detail: 'Can change files in the working folder.' },
  { value: 'full', label: 'Full access', detail: 'Can also run any command without asking. Use with care.' },
];

/** CLIs that can send their permission prompts to Cognitrix (ASK_HARNESSES in harness.py). */
export const ASK_HARNESSES = ['claude-code', 'codex', 'copilot-cli', 'opencode', 'antigravity-cli'];

export function isAskHarness(provider: string | null | undefined): boolean {
  if (!provider) return false;
  return ASK_HARNESSES.includes(provider) || isCustomAcpHarness(provider);
}

/** CLIs with a fast mode Cognitrix can turn on (FAST_HARNESSES in harness.py):
 *  Claude Code's fastMode setting and Codex's fast service tier. */
export const FAST_HARNESSES = ['claude-code', 'codex'];

export function hasFastMode(provider: string | null | undefined): boolean {
  return FAST_HARNESSES.includes((provider || '').toLowerCase());
}

/** CLIs that can't be lent the agent's Cognitrix tools (NO_TOOL_HARNESSES in harness.py). */
export const NO_TOOL_HARNESSES: string[] = [];

/** Providers that run on a signed-in plan instead of an API key
 *  (Settings › Models and keys › Use your ChatGPT plan). */
export const PLAN_PROVIDERS = new Set(['chatgpt']);

/** Providers whose credential is only added under Settings › Models and keys:
 *  Google Vertex AI's service-account key file (JSON). Agents never carry it. */
export const SETTINGS_KEY_PROVIDERS = new Set(['vertex']);

export const PROVIDER_LABELS: Record<string, string> = {
  // No longer run; the name still shows on past usage and on agents saved on it.
  'gemini-cli': 'Gemini CLI',
  openrouter: 'OpenRouter',
  openai: 'OpenAI',
  chatgpt: 'ChatGPT plan',
  anthropic: 'Anthropic',
  google: 'Google Gemini',
  vertex: 'Google Vertex AI',
  bedrock: 'Amazon Bedrock',
  groq: 'Groq',
  cerebras: 'Cerebras',
  ollama: 'Ollama (local)',
  'claude-code': 'Claude Code',
  codex: 'Codex',
  'copilot-cli': 'GitHub Copilot CLI',
  opencode: 'OpenCode',
  'antigravity-cli': 'Antigravity CLI',
};

const customAcpLabels = new Map<string, string>();
let customAcpLabelsVersion = 0;
const customAcpLabelListeners = new Set<() => void>();

function notifyCustomAcpLabels(): void {
  customAcpLabelsVersion += 1;
  for (const listener of customAcpLabelListeners) listener();
}

/** Subscribe to changes in registered custom ACP harness labels (for useSyncExternalStore). */
export function subscribeCustomAcpLabels(listener: () => void): () => void {
  customAcpLabelListeners.add(listener);
  return () => {
    customAcpLabelListeners.delete(listener);
  };
}

/** Monotonic version snapshot of registered custom ACP labels (for useSyncExternalStore). */
export function getCustomAcpLabelsVersion(): number {
  return customAcpLabelsVersion;
}

function normalizeCustomAcpKey(h: { id?: string; provider_key?: string }): string {
  const raw = (h.provider_key || '').trim();
  if (raw) return raw.toLowerCase();
  const id = (h.id || '').trim();
  if (!id) return '';
  return isCustomAcpHarness(id) ? id.toLowerCase() : `${CUSTOM_ACP_PREFIX}${id.toLowerCase()}`;
}

/** Register display labels for configured custom/registry ACP harnesses so
 *  `providerLabel('acp:<id>')` shows the saved label instead of a prettified fallback.
 *  Pass `{ merge: true }` when registering a partial subset (e.g. from chat-options)
 *  so other known labels are preserved. */
export function setCustomAcpLabels(
  harnesses: Array<{ id?: string; provider_key?: string; label?: string | null }>,
  options?: { merge?: boolean },
): void {
  if (options?.merge) {
    let changed = false;
    for (const h of harnesses) {
      const key = normalizeCustomAcpKey(h);
      const label = (h.label || '').trim();
      if (isCustomAcpHarness(key) && label && customAcpLabels.get(key) !== label) {
        customAcpLabels.set(key, label);
        changed = true;
      }
    }
    if (changed) notifyCustomAcpLabels();
    return;
  }

  const next = new Map<string, string>();
  for (const h of harnesses) {
    const key = normalizeCustomAcpKey(h);
    const label = (h.label || '').trim();
    if (isCustomAcpHarness(key) && label) next.set(key, label);
  }
  let changed = next.size !== customAcpLabels.size;
  if (!changed) {
    for (const [k, v] of next) {
      if (customAcpLabels.get(k) !== v) {
        changed = true;
        break;
      }
    }
  }
  if (!changed) return;
  customAcpLabels.clear();
  for (const [k, v] of next) customAcpLabels.set(k, v);
  notifyCustomAcpLabels();
}

export function clearCustomAcpLabels(): void {
  if (customAcpLabels.size === 0) return;
  customAcpLabels.clear();
  notifyCustomAcpLabels();
}

/** A provider's name as people know it ("Claude Code", not "claude-code"). */
export function providerLabel(provider: string | null | undefined): string {
  const raw = provider || '';
  if (!raw) return '';
  if (PROVIDER_LABELS[raw]) return PROVIDER_LABELS[raw];
  if (isCustomAcpHarness(raw)) {
    const normalized = raw.trim().toLowerCase();
    const registered = customAcpLabels.get(normalized);
    if (registered) return registered;
    const slug = normalized.slice(CUSTOM_ACP_PREFIX.length).trim();
    const pretty = slug
      .split(/[-_\s]+/)
      .filter(Boolean)
      .map((part) => part.charAt(0).toUpperCase() + part.slice(1))
      .join(' ');
    return pretty ? `${pretty} (ACP)` : raw;
  }
  return raw;
}

// Recent models per provider, newest and most useful first. The first one is
// the default for a new agent. The model pickers also add whatever the
// provider lists for your key (GET /providers/{id}/models, newest first),
// hide any of these the provider has retired or no longer lists
// (providers/live_models.py), and "Custom…" takes any other name. Keep the first entry in step with
// Settings.get_default_model in cognitrix/config.py.
export const MODELS: Record<string, string[]> = {
  openrouter: [
    'google/gemini-4-hydrogen', 'anthropic/claude-sonnet-5.6', 'openai/gpt-6.2-sol',
    'anthropic/claude-opus-5.6', 'anthropic/claude-fable-5.2', 'google/gemini-helium',
    'google/gemini-4-neon', 'google/gemini-4-carbon', 'openai/gpt-6.2-astra', 'x-ai/grok-4.7',
    'openai/gpt-6.1-terra', 'qwen/qwen4-max', 'deepseek/deepseek-v4.1-flash', 'moonshotai/kimi-k3.1-pro',
    'amazon/ergo-1.0', 'nvidia/nemotron-3.5-super-vl', 'nvidia/nemotron-3.5-lightning',
    'nvidia/nemotron-3-ultra-550b-a55b', 'openai/gpt-oss-120b',
  ],
  openai: [
    'gpt-6.2-sol', 'gpt-6.2-astra', 'gpt-6.1-sol', 'gpt-6.1-terra', 'gpt-6-astra', 'gpt-6-luna', 'gpt-6-sol',
    'gpt-5.6-sol', 'gpt-5.6-terra', 'gpt-5.6-luna', 'gpt-5.5', 'gpt-5.5-pro', 'gpt-5.4-mini',
  ],
  // The live list (your plan's models) is added by the model picker.
  chatgpt: ['gpt-6.2-sol', 'gpt-6.2-astra', 'gpt-6.1-sol', 'gpt-6.1-terra', 'gpt-6-luna', 'gpt-5.6-sol', 'gpt-5.5'],
  anthropic: [
    'claude-sonnet-5-6', 'claude-opus-5-6', 'claude-fable-5-2', 'claude-haiku-5-5', 'claude-sonnet-5-5',
    'claude-opus-5-5', 'claude-fable-5-1', 'claude-opus-5', 'claude-sonnet-5', 'claude-opus-4-8', 'claude-sonnet-4-6',
  ],
  google: [
    'gemini-4-hydrogen', 'gemini-helium', 'gemini-4-neon', 'gemini-4-carbon', 'gemini-4-argon',
    'gemini-3.8-flash', 'gemini-3.5-flash-lite', 'gemini-3.1-pro-preview',
  ],
  // Gemini and partner/MaaS models on Google Vertex AI, named publisher/model.
  vertex: [
    'google/gemini-4-hydrogen', 'google/gemini-helium', 'google/gemini-4-neon', 'google/gemini-4-carbon',
    'google/gemini-4-argon', 'google/gemini-3.8-flash', 'google/gemini-3.5-flash-lite',
    'deepseek-ai/deepseek-v4.1-flash-maas', 'zai-org/glm-5.2-maas', 'openai/gpt-oss-120b-maas',
    'google/gemma-4-26b-a4b-it-maas', 'xai/grok-4.7', 'xai/grok-4.6',
  ],
  // Amazon Ergo through Bedrock's inference profiles: global routes to any
  // region, us. keeps requests in the US (10% dearer).
  bedrock: ['global.amazon.ergo-1.0', 'us.amazon.ergo-1.0'],
  groq: ['openai/gpt-oss-120b', 'qwen/qwen3.8-27b', 'openai/gpt-oss-20b'],
  cerebras: ['gpt-oss-120b', 'qwen-3.8-27b'],
  ollama: ['llama3.2', 'gpt-oss:20b', 'qwen3', 'mistral'],
  // Coding agent CLIs: an empty model uses the CLI's own default.
  // Full names, so the picker matches HARNESSES in harness.py. Fast mode
  // works on Opus and Fable only.
  'claude-code': ['claude-opus-5-6', 'claude-sonnet-5-6', 'claude-haiku-5-5', 'claude-fable-5-2'],
  codex: ['gpt-6.3-astra', 'gpt-6.2-sol', 'gpt-6.2-astra', 'gpt-6.1-sol', 'gpt-6.1-terra', 'gpt-5.5'],
  'copilot-cli': ['auto', 'claude-sonnet-5.6', 'claude-opus-5.6', 'gpt-6.2-sol'],
  opencode: ['openai/gpt-6.2-sol', 'anthropic/claude-sonnet-5-6', 'anthropic/claude-opus-5-6', 'github-copilot/gpt-5.5'],
  // `agy models` lists what a signed-in account can use; the slug carries the effort.
  'antigravity-cli': ['gemini-3.8-flash-medium', 'gemini-4-carbon-high', 'gemini-4-hydrogen-high', 'gemini-3.1-pro-high'],
};

// Where to create an API key for each provider.
export const KEY_URLS: Record<string, string> = {
  openrouter: 'https://openrouter.ai/keys',
  openai: 'https://platform.openai.com/api-keys',
  anthropic: 'https://console.anthropic.com/settings/keys',
  google: 'https://aistudio.google.com/apikey',
  vertex: 'https://console.cloud.google.com/iam-admin/serviceaccounts',
  bedrock: 'https://console.aws.amazon.com/bedrock/home#/api-keys',
  groq: 'https://console.groq.com/keys',
  cerebras: 'https://cloud.cerebras.ai/',
};

// Default OpenAI-compatible endpoint per provider. Not Vertex AI: its address
// comes from the project and location in Settings and can't be changed.
export const BASE_URLS: Record<string, string> = {
  openrouter: 'https://openrouter.ai/api/v1',
  openai: 'https://api.openai.com/v1',
  chatgpt: 'https://api.openai.com/v1',
  anthropic: 'https://api.anthropic.com/v1',
  google: 'https://generativelanguage.googleapis.com/v1beta/openai/v1',
  bedrock: 'https://bedrock-runtime.us-east-1.amazonaws.com/openai/v1',
  groq: 'https://api.groq.com/openai/v1',
  cerebras: 'https://api.cerebras.ai/v1',
  ollama: 'http://localhost:11434/v1',
};

// Claude Opus 4.7 and every later Claude model reject `temperature`; the
// backend drops it for them (_anthropic_rejects_temperature in base.py).
export function ignoresTemperature(provider: string, model: string): boolean {
  // The ChatGPT plan route and the coding agent CLIs take no temperature.
  if (provider === 'chatgpt' || isHarness(provider)) return true;
  if (provider !== 'anthropic') return false;
  const m = /^claude-(?:opus|sonnet|haiku|fable|mythos)-(\d+)(?:[-.](\d{1,2}))?(?!\d)/.exec(
    model.trim().toLowerCase().split('/').pop() || '',
  );
  if (!m) return false;
  const major = Number(m[1]);
  const minor = Number(m[2] || 0);
  return major > 4 || (major === 4 && minor >= 7);
}

/** Fired on window after an agent is created outside the agent pages (the
 *  first-run setup), so open lists refresh. `detail` is the new agent's id. */
export const AGENTS_CHANGED_EVENT = 'cognitrix:agents-changed';
