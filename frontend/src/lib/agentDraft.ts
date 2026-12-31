import { folderName, type WorkFolder } from '@/lib/folders';
import { BASE_URLS, MODELS, hasFastMode, isHarness } from '@/lib/providers';
import { normalizeServiceTier, supportsServiceTier, type ServiceTier } from '@/lib/speed';

import { dateLocale, tr } from '@/lib/i18n';
export type AgentLevel = 'auto' | 'ask' | 'allow';
export type ToolLevel = 'auto' | 'allow' | 'ask' | 'told' | 'handoff' | 'deny';
export type ReviewerMode = '' | 'off' | 'unattended' | 'always';
export type CodingMode = '' | 'read_only' | 'edit' | 'full';

export interface ToolInfo {
  name: string;
  description?: string;
  category?: string;
  default_permission?: 'asks' | 'runs' | 'depends';
  [key: string]: unknown;
}

/** The agent as the API returns it. */
export interface AgentRecord {
  id: string;
  name: string;
  /** What the signed-in person may do with this agent. */
  my_role?: AgentRole;
  /** True when its owner shared it with someone. */
  shared?: boolean;
  owner_id?: string | null;
  description?: string;
  avatar?: { emoji?: string; hue?: number | null } | null;
  system_prompt?: string;
  llm?: {
    provider?: string;
    model?: string;
    temperature?: number;
    max_tokens?: number | null;
    base_url?: string | null;
    reasoning_effort?: string | null;
    harness_mode?: string | null;
    fast_mode?: boolean | null;
    service_tier?: string | null;
    backup_provider?: string | null;
    backup_model?: string | null;
  };
  tools?: ToolInfo[];
  mcp_servers?: string[];
  folders?: WorkFolder[] | null;
  can_request_folders?: boolean;
  can_request_access?: boolean;
  run_in_sandbox?: boolean;
  code_on_my_computer?: boolean;
  permission_level?: AgentLevel;
  tool_permissions?: Record<string, ToolLevel>;
  reviewer?: { mode?: string; provider?: string; model?: string; max_allow?: string };
  coding_agents?: { clis?: string[]; max_mode?: string };
  credentials?: string[] | null;
  knowledge?: string[] | null;
  can_create_sub_agents?: boolean;
  sub_agent_model?: string;
  automation?: { self_checkins?: boolean; max_runs_per_day?: number | null; standing?: { enabled?: boolean; primary?: boolean } };
  memory?: { read_global?: boolean; save_global?: boolean };
  /** Code mode (Run Code) and tools loaded on demand (Find Tools). */
  tool_mode?: { code?: boolean; on_demand?: boolean };
  /** Every tool in the app, kept current (null: never decided). */
  all_tools?: boolean | null;
  /** Where this agent's saves go when the page never set it (the server decides). */
  memory_saves_global?: boolean;
}

/** Everything the tabs can edit. Saved together with one button. */
export interface AgentDraft {
  name: string;
  description: string;
  /** Thumbnail: an emoji instead of the first letter ('' = letter). */
  avatarEmoji: string;
  /** Thumbnail colour, 0-359; null = made from the name. */
  avatarHue: number | null;
  provider: string;
  model: string;
  reasoning: string;
  /** For agents on a coding agent CLI: read_only, edit or full. */
  harnessMode: string;
  /** For CLIs with a fast mode (FAST_HARNESSES): run in it. */
  fastMode: boolean;
  /** Speed tier for direct API providers ('' = app default, standard, fast, ultrafast). */
  serviceTier: ServiceTier;
  temperature: number;
  maxTokens: string;
  baseUrl: string;
  /** '' = the app's choice, 'none' = never switch, else a provider id. */
  backupProvider: string;
  backupModel: string;
  systemPrompt: string;
  tools: string[];
  /** Every tool in the app, kept current as the app gains tools. */
  allTools: boolean | null;
  toolPermissions: Record<string, ToolLevel>;
  permissionLevel: AgentLevel;
  reviewerMode: ReviewerMode;
  reviewerProvider: string;
  reviewerModel: string;
  reviewerMaxAllow: '' | 'medium' | 'high';
  codingClis: string[] | null;
  codingMaxMode: CodingMode;
  folders: WorkFolder[] | null;
  canRequestFolders: boolean;
  /** Request Access: the agent may ask for tools and connected apps it doesn't have. */
  canRequestAccess: boolean;
  /** Code runs in the sandbox (the default whenever the sandboxed computer is on). */
  runInSandbox: boolean;
  /** The agent was set to run code in the sandbox before it became the default; it also gets the shell tools there. */
  sandboxGivesTools: boolean;
  mcpServers: string[];
  credentials: string[] | null;
  knowledge: string[];
  canCreateSubAgents: boolean;
  subAgentModel: string;
  selfCheckins: boolean;
  maxRunsPerDay: string;
  memoryReadGlobal: boolean;
  memorySaveGlobal: boolean;
  codeMode: boolean;
  toolsOnDemand: boolean;
}

export interface NewAgentLlmDefaults {
  provider: string;
  model: string;
  baseUrl: string;
  harnessMode: string;
  fastMode: boolean;
  fromName: string;
}

/** Resolve initial LLM settings for a new agent: inherit provider, model,
 *  harness_mode and fast_mode from the main assistant (or first agent); when
 *  no agent exists yet and the environment is CLI-only, default to the first
 *  available CLI harness. */
export function defaultNewAgentLlm(
  agents: { name?: string; llm?: AgentRecord['llm']; automation?: { standing?: { primary?: boolean } } }[] | null | undefined,
  options?: {
    harnesses?: string[] | null;
    chatProviders?: { id: string; default_model?: string }[] | null;
  },
): NewAgentLlmDefaults | null {
  const usual = agents?.find((a) => a.automation?.standing?.primary) ?? agents?.[0];
  if (usual?.llm?.provider && usual.llm.model) {
    const prov = usual.llm.provider;
    return {
      provider: prov,
      model: usual.llm.model,
      baseUrl: isHarness(prov) ? '' : (usual.llm.base_url || BASE_URLS[prov] || ''),
      harnessMode: usual.llm.harness_mode || 'edit',
      fastMode: usual.llm.fast_mode === true,
      fromName: usual.name || '',
    };
  }
  const chatProviders = options?.chatProviders ?? [];
  const hasApiProvider = chatProviders.some((p) => !isHarness(p.id));
  if (!hasApiProvider) {
    const cliFromOptions = chatProviders.find((p) => isHarness(p.id));
    if (cliFromOptions) {
      return {
        provider: cliFromOptions.id,
        model: cliFromOptions.default_model || MODELS[cliFromOptions.id]?.[0] || '',
        baseUrl: '',
        harnessMode: 'edit',
        fastMode: false,
        fromName: '',
      };
    }
    const firstHarness = options?.harnesses?.[0];
    if (firstHarness) {
      return {
        provider: firstHarness,
        model: MODELS[firstHarness]?.[0] || '',
        baseUrl: '',
        harnessMode: 'edit',
        fastMode: false,
        fromName: '',
      };
    }
  }
  return null;
}

export function draftFrom(agent: AgentRecord, fallbackProvider = 'openai'): AgentDraft {
  const reviewer = agent.reviewer || {};
  const coding = agent.coding_agents || {};
  const auto = agent.automation || {};
  return {
    name: agent.name || '',
    description: agent.description || '',
    avatarEmoji: agent.avatar?.emoji || '',
    avatarHue: typeof agent.avatar?.hue === 'number' ? agent.avatar.hue : null,
    provider: agent.llm?.provider || fallbackProvider,
    model: agent.llm?.model || '',
    reasoning: agent.llm?.reasoning_effort || '',
    harnessMode: agent.llm?.harness_mode || 'edit',
    fastMode: agent.llm?.fast_mode === true,
    serviceTier: normalizeServiceTier(agent.llm?.service_tier),
    temperature: agent.llm?.temperature ?? 0.4,
    maxTokens: agent.llm?.max_tokens ? String(agent.llm.max_tokens) : '',
    baseUrl: agent.llm?.base_url || '',
    backupProvider: agent.llm?.backup_provider || '',
    backupModel: agent.llm?.backup_model || '',
    systemPrompt: agent.system_prompt || '',
    tools: (agent.tools || []).map((t) => t.name),
    allTools: agent.all_tools ?? null,
    toolPermissions: { ...(agent.tool_permissions || {}) },
    permissionLevel: agent.permission_level || 'auto',
    reviewerMode: (['off', 'unattended', 'always'].includes(reviewer.mode || '') ? reviewer.mode : '') as ReviewerMode,
    reviewerProvider: reviewer.provider || '',
    reviewerModel: reviewer.model || '',
    reviewerMaxAllow: (reviewer.max_allow === 'medium' || reviewer.max_allow === 'high') ? reviewer.max_allow : '',
    codingClis: Array.isArray(coding.clis) ? [...coding.clis] : null,
    codingMaxMode: (['read_only', 'edit', 'full'].includes(coding.max_mode || '') ? coding.max_mode : '') as CodingMode,
    folders: agent.folders ?? null,
    canRequestFolders: agent.can_request_folders ?? true,
    canRequestAccess: agent.can_request_access ?? true,
    runInSandbox: !agent.code_on_my_computer,
    sandboxGivesTools: !!agent.run_in_sandbox,
    mcpServers: [...(agent.mcp_servers || [])],
    credentials: Array.isArray(agent.credentials) ? [...agent.credentials] : null,
    knowledge: Array.isArray(agent.knowledge) ? [...agent.knowledge] : [],
    canCreateSubAgents: agent.can_create_sub_agents ?? true,
    subAgentModel: agent.sub_agent_model || '',
    selfCheckins: auto.self_checkins ?? true,
    maxRunsPerDay: auto.max_runs_per_day ? String(auto.max_runs_per_day) : '',
    memoryReadGlobal: agent.memory?.read_global ?? true,
    memorySaveGlobal: agent.memory?.save_global ?? agent.memory_saves_global ?? false,
    // Both are on unless the agent turned them off (a missing key means on).
    codeMode: agent.tool_mode?.code ?? true,
    toolsOnDemand: agent.tool_mode?.on_demand ?? true,
  };
}

/** The save request for POST /agents. */
export function payloadFrom(id: string, draft: AgentDraft, catalog: ToolInfo[], current: ToolInfo[]): Record<string, unknown> {
  const byName = new Map<string, ToolInfo>();
  for (const t of current) byName.set(t.name, t);
  for (const t of catalog) byName.set(t.name, t);
  const tools = draft.tools
    .map((name) => byName.get(name))
    .filter((t): t is ToolInfo => Boolean(t))
    .map((t) => {
      const rest = { ...t };
      delete rest.default_permission;
      return rest;
    });
  const reviewer: Record<string, string> = {};
  if (draft.reviewerMode) reviewer.mode = draft.reviewerMode;
  if (draft.reviewerProvider) {
    reviewer.provider = draft.reviewerProvider;
    if (draft.reviewerModel.trim()) reviewer.model = draft.reviewerModel.trim();
  }
  if (draft.reviewerMaxAllow) reviewer.max_allow = draft.reviewerMaxAllow;
  const coding: Record<string, unknown> = {};
  if (draft.codingClis !== null) coding.clis = draft.codingClis;
  if (draft.codingMaxMode) coding.max_mode = draft.codingMaxMode;
  const automation: Record<string, unknown> = {};
  if (!draft.selfCheckins) automation.self_checkins = false;
  if (draft.maxRunsPerDay.trim()) automation.max_runs_per_day = Number(draft.maxRunsPerDay);
  return {
    id,
    name: draft.name.trim(),
    description: draft.description.trim(),
    avatar: {
      ...(draft.avatarEmoji.trim() ? { emoji: draft.avatarEmoji.trim() } : {}),
      ...(draft.avatarHue !== null ? { hue: draft.avatarHue } : {}),
    },
    system_prompt: draft.systemPrompt,
    // api_key is left out: the server keeps the stored one or uses the engine's.
    llm: {
      provider: draft.provider,
      model: draft.model.trim(),
      temperature: draft.temperature,
      reasoning_effort: draft.reasoning,
      ...(isHarness(draft.provider) ? { harness_mode: draft.harnessMode } : {}),
      fast_mode: hasFastMode(draft.provider) && draft.fastMode,
      service_tier: supportsServiceTier(draft.provider) ? normalizeServiceTier(draft.serviceTier) : '',
      ...(draft.baseUrl ? { base_url: draft.baseUrl } : {}),
      backup_provider: draft.backupProvider,
      backup_model: draft.backupProvider && draft.backupProvider !== 'none' ? draft.backupModel.trim() : '',
      ...(draft.maxTokens ? { max_tokens: Number(draft.maxTokens) } : {}),
    },
    tools,
    all_tools: draft.allTools,
    // Levels for tools the agent no longer has are dropped, except MCP tools,
    // which aren't in the catalog but can still be set by name.
    tool_permissions: Object.fromEntries(
      Object.entries(draft.toolPermissions).filter(([n]) => draft.tools.includes(n) || !catalog.some((t) => t.name === n)),
    ),
    permission_level: draft.permissionLevel,
    reviewer,
    coding_agents: coding,
    folders: draft.folders,
    can_request_folders: draft.canRequestFolders,
    can_request_access: draft.canRequestAccess,
    run_in_sandbox: draft.runInSandbox && draft.sandboxGivesTools,
    code_on_my_computer: !draft.runInSandbox,
    mcp_servers: draft.mcpServers,
    credentials: draft.credentials,
    knowledge: draft.knowledge,
    can_create_sub_agents: draft.canCreateSubAgents,
    sub_agent_model: draft.subAgentModel.trim(),
    automation,
    memory: { read_global: draft.memoryReadGlobal, save_global: draft.memoryReadGlobal && draft.memorySaveGlobal },
    tool_mode: { code: draft.codeMode, on_demand: draft.toolsOnDemand },
  };
}

/** What the draft would fail to save with, or ''. */
export function draftProblem(draft: AgentDraft): string {
  if (!draft.name.trim()) return 'Give the agent a name (General tab).';
  if (!draft.model.trim()) return 'Choose a model (General tab).';
  if (draft.maxTokens && !(Number(draft.maxTokens) > 0)) return 'Max tokens must be a positive number (General tab).';
  if (draft.maxRunsPerDay.trim()) {
    const n = Number(draft.maxRunsPerDay);
    if (!Number.isInteger(n) || n < 1 || n > 1440) return 'Most runs per day must be a whole number from 1 to 1440 (Tasks tab).';
  }
  return '';
}

/** A readable summary of what this agent's settings add to its prompt. */
export function promptSummary(draft: AgentDraft, teamLine: string): string {
  const lines = [`You are ${draft.name || 'this agent'} (${handleFor(draft.name || 'agent')}).`];
  if (draft.description.trim()) lines.push(draft.description.trim());
  lines.push('', '[your instructions]', '');
  if (draft.folders === null) lines.push("Folders: the app's working folder.");
  else if (draft.folders.length === 0) lines.push('Folders: a private scratch folder for each chat.');
  else lines.push(`Folders: ${draft.folders.map((f) => `${folderName(f)}${f.primary ? ' (primary)' : ''}`).join(', ')}.`);
  const asks = draft.tools.filter((t) => draft.toolPermissions[t] === 'ask');
  const never = draft.tools.filter((t) => draft.toolPermissions[t] === 'deny');
  let tools = `Tools: ${draft.tools.length - never.length} available.`;
  if (asks.length) tools += ` Ask first: ${asks.join(', ')}.`;
  if (never.length) tools += ` Never: ${never.join(', ')} (hidden from the model).`;
  lines.push(tools);
  if (draft.knowledge.length) lines.push(`Knowledge: search ${draft.knowledge.length} document collection${draft.knowledge.length === 1 ? '' : 's'} before answering what they cover.`);
  if (draft.mcpServers.length) lines.push(`MCP servers: ${draft.mcpServers.length} connected.`);
  if (teamLine) lines.push(teamLine);
  return lines.join('\n');
}

/** @handle used for mentions in team chats (spaces become dashes). */
export const handleFor = (name: string) => `@${name.trim().replace(/\s+/g, '-')}`;

export function initials(name: string): string {
  const words = name.trim().split(/\s+/).filter(Boolean);
  if (!words.length) return '?';
  return (words.length === 1 ? words[0].slice(0, 2) : words[0][0] + words[1][0]).toUpperCase();
}

/** "2 h ago" for a UTC 'YYYY-MM-DD HH:MM:SS' (or ISO) time. */
export function timeAgo(value: string | null | undefined, now = Date.now()): string {
  const t = parseUtc(value);
  if (t === null) return '';
  const diff = Math.round((now - t) / 1000);
  if (diff < 0) return timeUntil(value, now);
  if (diff < 60) return tr('ui.time.justNow');
  if (diff < 3600) return tr('ui.time.minAgo', { n: Math.floor(diff / 60) });
  if (diff < 86400) return tr('ui.time.hAgo', { n: Math.floor(diff / 3600) });
  if (diff < 86400 * 2) return 'yesterday';
  if (diff < 86400 * 7) return tr('ui.time.daysAgo', { n: Math.floor(diff / 86400) });
  return new Date(t).toLocaleDateString(dateLocale(), { month: 'short', day: 'numeric' });
}

export function timeUntil(value: string | null | undefined, now = Date.now()): string {
  const t = parseUtc(value);
  if (t === null) return '';
  const diff = Math.round((t - now) / 1000);
  if (diff <= 60) return 'any moment';
  if (diff < 3600) return `in ${Math.round(diff / 60)} min`;
  if (diff < 86400) {
    const minutes = Math.round(diff / 60);
    const h = Math.floor(minutes / 60);
    const m = minutes % 60;
    return m ? `in ${h} h ${m} min` : `in ${h} h`;
  }
  return new Date(t).toLocaleString(dateLocale(), { weekday: 'short', hour: '2-digit', minute: '2-digit' });
}

export function parseUtc(value: string | null | undefined): number | null {
  if (!value) return null;
  let text = String(value).trim();
  if (/^\d{4}-\d{2}-\d{2} \d{2}:\d{2}/.test(text)) text = text.replace(' ', 'T');
  if (!/[zZ]|[+-]\d{2}:?\d{2}$/.test(text)) text += 'Z';
  const t = Date.parse(text);
  return Number.isNaN(t) ? null : t;
}

/** A plain description of a task's schedule. */
export function scheduleText(task: {
  schedule_enabled?: boolean; schedule_at?: string | null; schedule_interval?: number | null; schedule_cron?: string | null;
}): string {
  if (!task.schedule_enabled) return 'when you run it';
  if (task.schedule_cron) return `cron ${task.schedule_cron}`;
  if (task.schedule_interval) {
    const s = task.schedule_interval;
    if (s === 604800) return 'every week';
    if (s % 86400 === 0) return s === 86400 ? 'every day' : `every ${s / 86400} days`;
    if (s % 3600 === 0) return s === 3600 ? 'every hour' : `every ${s / 3600} hours`;
    return `every ${Math.round(s / 60)} min`;
  }
  if (task.schedule_at) return 'once';
  return 'scheduled';
}

export interface Overview {
  stats: { chats_week: number; running_chats: number; task_runs_week: number; failed_runs_week: number; pending_approvals: number };
  recent_chats: { id: string; title: string; last_active: string; running: boolean }[];
  tasks: OverviewTask[];
  approvals: OverviewApproval[];
  teams: { id: string; name: string; description?: string; leader_id?: string | null; members: { id: string; name: string }[] }[];
}

export interface OverviewTask {
  id: string;
  title: string;
  status: string;
  schedule_enabled: boolean;
  schedule_at?: string | null;
  schedule_interval?: number | null;
  schedule_cron?: string | null;
  next_run_at?: string | null;
  wake_at?: string | null;
  wake_reason?: string | null;
  max_runs_per_day?: number | null;
  last_run_at?: string | null;
  last_run_status?: string | null;
}

export interface OverviewApproval {
  id: string;
  run_id: string;
  task_id: string;
  task_title: string;
  tool_name: string;
  params: Record<string, unknown>;
  risk_level: string;
  details: string;
}

export interface AgentOptions {
  reviewer: { mode: string; provider: string; model: string; max_allow: string };
  coding_clis: { key: string; label: string; command: string; installed: boolean }[];
  default_max_runs_per_day: number;
}

export type TabId = 'overview' | 'checkins' | 'general' | 'tools' | 'folders' | 'connections' | 'tasks' | 'teams' | 'sharing' | 'tests';

/** `needs` is the least a person must be on the agent to see the tab:
 *  'edit' for people it was shared with to edit, 'owner' for its owner only. */
export const TABS: { id: TabId; label: string; needs?: 'edit' | 'owner' }[] = [
  { id: 'overview', label: 'Overview' },
  { id: 'checkins', label: 'Check-ins', needs: 'owner' },
  { id: 'general', label: 'General', needs: 'edit' },
  { id: 'tests', label: 'Test bench', needs: 'edit' },
  { id: 'tools', label: 'Tools & approvals', needs: 'edit' },
  { id: 'folders', label: 'Working folders', needs: 'owner' },
  { id: 'connections', label: 'Connections', needs: 'owner' },
  { id: 'tasks', label: 'Tasks' },
  { id: 'teams', label: 'Teams' },
  { id: 'sharing', label: 'Sharing', needs: 'owner' },
];

export type AgentRole = 'owner' | 'edit' | 'use';

/** The five tabs a person sees; each holds one or more of the sections above.
 *  A group's id is its first section, so old links to any section still open. */
export const TAB_GROUPS: { id: TabId; label: string; parts: TabId[] }[] = [
  { id: 'overview', get label() { return tr('ui.agentTabs.overview'); }, parts: ['overview'] },
  { id: 'general', get label() { return tr('ui.agentTabs.setup'); }, parts: ['general', 'tests'] },
  { id: 'tools', get label() { return tr('ui.agentTabs.access'); }, parts: ['tools', 'folders', 'connections'] },
  { id: 'tasks', get label() { return tr('ui.agentTabs.work'); }, parts: ['tasks', 'checkins', 'teams'] },
  { id: 'sharing', get label() { return tr('ui.agentTabs.sharing'); }, parts: ['sharing'] },
];

/** The groups a role sees, each with only the sections that role may open. */
export function groupsFor(role: AgentRole | undefined) {
  const allowed = new Set(tabsFor(role).map((t) => t.id));
  return TAB_GROUPS
    .map((group) => ({ ...group, label: group.label, parts: group.parts.filter((part) => allowed.has(part)) }))
    .filter((group) => group.parts.length > 0)
    .map((group) => ({ ...group, id: group.parts[0] }));
}

/** What a section is called as a heading inside its tab. */
export function partLabel(id: TabId): string {
  const words: Record<TabId, string> = {
    overview: tr('ui.agentTabs.overview'), general: tr('ui.agentTabs.setup'), tools: tr('ui.agentTabs.toolsAndApprovals'),
    folders: tr('ui.agentTabs.workingFolders'), connections: tr('ui.agentTabs.connections'), tasks: tr('ui.agentTabs.tasks'),
    checkins: tr('ui.agentTabs.checkIns'), teams: tr('ui.agentTabs.teams'), sharing: tr('ui.agentTabs.sharing'), tests: tr('ui.agentTabs.testBench'),
  };
  return words[id];
}

export function tabsFor(role: AgentRole | undefined) {
  const mine = role || 'owner';
  return TABS.filter((t) => !t.needs || mine === 'owner' || (t.needs === 'edit' && mine === 'edit'));
}

export interface TabProps {
  agent: AgentRecord;
  draft: AgentDraft;
  update: (patch: Partial<AgentDraft>) => void;
  overview: Overview | null;
  overviewError: string | null;
  refreshOverview: () => void;
  options: AgentOptions | null;
  catalog: ToolInfo[];
  goTo: (tab: TabId) => void;
  /** Open the chat page on this agent, optionally on one chat. */
  openChat: (sessionId?: string) => void;
  remove: () => void;
}
