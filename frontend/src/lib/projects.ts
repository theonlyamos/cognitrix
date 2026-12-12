import { api } from '@/lib/api';
import type { WorkFolder } from '@/lib/folders';
import type { ChangeSource } from '@/lib/fileChanges';
import type { PairedDevice } from '@/lib/devices';
import { tr } from '@/lib/i18n';

/** '' each agent's own computer, 'sandbox' one shared sandbox, else a paired PC's id. */
export type ProjectComputer = string | null;

export interface ProjectChat {
  id: string;
  title: string;
  agent_id: string | null;
  team_id: string | null;
  kind: string;
  pinned: boolean;
  archived: boolean;
  message_count: number;
  updated_at: string;
  /** 'running' while a turn runs, 'waiting' while it waits on the person (approval or question). */
  state?: '' | 'running' | 'waiting';
}

/** An approval or question one of the project's chats is waiting on the person for. */
export interface ProjectWaiting {
  id: string;
  kind: 'approval' | 'question';
  session_id: string;
  chat_title: string;
  tool_name: string;
  agent_name: string;
  risk_level: string;
  created_at: string | null;
  /** On the projects list: whose chat it is. */
  project_id?: string;
}

/** A GitHub repository connected to a project (cognitrix/projects/repos.py). */
export interface ProjectRepo {
  /** owner/name */
  repo: string;
  /** Base branch for new work; '' = the repository's default branch. */
  branch: string;
  default_branch?: string;
  private?: boolean;
  can_push?: boolean;
}

/** One of the person's GitHub repositories, for the picker. */
export interface GithubRepoChoice {
  repo: string;
  description: string;
  default_branch: string;
  private: boolean;
  can_push: boolean;
  pushed_at: string;
}

export interface ProjectTask {
  id: string;
  title: string;
  status: string;
}

export interface Project {
  id: string;
  name: string;
  description: string;
  instructions: string;
  color: string | null;
  agents: string[];
  folders: WorkFolder[];
  /** GitHub repositories agents in the project work on. */
  repos?: ProjectRepo[];
  knowledge: string[];
  computer: ProjectComputer;
  pc_folders: string[];
  use_account_memory: boolean;
  /** Pull requests agents open here are watched for reviews and checks. */
  watch_prs?: boolean;
  pinned: boolean;
  archived: boolean;
  created: string;
  updated: string;
  /** On the list: how many chats, and when one last changed. */
  chats?: number | ProjectChat[];
  last_active?: string;
  /** On the list: chats running now. */
  running?: number;
  /** On the list: how many chats wait on the person; on one project: what they wait for. */
  waiting?: number | ProjectWaiting[];
  /** On one project. */
  tasks?: ProjectTask[];
}

export interface ProjectChanges {
  chats: {
    session_id: string;
    title: string;
    agent_id: string | null;
    updated_at: string;
    files: number;
    added: number;
    removed: number;
    pending: number;
    sources: ChangeSource[];
  }[];
  files: number;
  added: number;
  removed: number;
  pending: number;
}

export type ProjectInput = Partial<Pick<Project,
  'name' | 'description' | 'instructions' | 'color' | 'agents' | 'folders' | 'repos' | 'knowledge' | 'computer' |
  'pc_folders' | 'use_account_memory' | 'watch_prs' | 'pinned' | 'archived'>>;

export const PROJECT_COLORS = ['blue', 'green', 'amber', 'red', 'violet', 'teal', 'pink', 'slate'] as const;

/** A swatch for each project colour (works on light and dark themes). */
export const COLOR_SWATCH: Record<string, string> = {
  blue: '#3b82f6', green: '#22a06b', amber: '#d97706', red: '#e5484d',
  violet: '#8b5cf6', teal: '#14b8a6', pink: '#e93d82', slate: '#64748b',
};

export function projectSwatch(project: Pick<Project, 'color'>): string {
  return COLOR_SWATCH[project.color || ''] || 'var(--accent, #3b82f6)';
}

export async function listProjects(archived = false): Promise<Project[]> {
  const { data } = await api.get<{ projects: Project[] }>(`/projects${archived ? '?archived=true' : ''}`);
  return data?.projects ?? [];
}

/** The projects with everything their chats are waiting on the person for. */
export async function listProjectsWithWaiting(archived = false): Promise<{ projects: Project[]; waiting: ProjectWaiting[] }> {
  const { data } = await api.get<{ projects: Project[]; waiting?: ProjectWaiting[] }>(`/projects${archived ? '?archived=true' : ''}`);
  return { projects: data?.projects ?? [], waiting: data?.waiting ?? [] };
}

export async function getProject(id: string): Promise<Project> {
  const { data } = await api.get<Project>(`/projects/${id}`);
  return data;
}

export async function createProject(input: ProjectInput): Promise<Project> {
  const { data } = await api.post<Project>('/projects', input);
  return data;
}

export async function updateProject(id: string, input: ProjectInput): Promise<Project> {
  const { data } = await api.patch<Project>(`/projects/${id}`, input);
  return data;
}

/** The person's GitHub repositories (recently pushed first); connected=false when GitHub isn't connected. */
export async function listGithubRepos(): Promise<{ connected: boolean; repos: GithubRepoChoice[] }> {
  const { data } = await api.get<{ connected: boolean; repos: GithubRepoChoice[] }>('/projects/github/repos');
  return { connected: Boolean(data?.connected), repos: data?.repos ?? [] };
}

/** owner/name from owner/name, a github.com link or a git@ address; '' when it isn't one. */
export function parseRepo(text: string): string {
  const raw = text.trim();
  const m = raw.match(/^(?:https?:\/\/)?(?:www\.)?github\.com[/:]([\w.-]+)\/([\w.-]+?)(?:\.git)?(?:\/.*)?$/i)
    || raw.match(/^git@github\.com:([\w.-]+)\/([\w.-]+?)(?:\.git)?$/i)
    || raw.match(/^([\w.-]+)\/([\w.-]+?)(?:\.git)?$/);
  return m ? `${m[1]}/${m[2]}` : '';
}

export async function deleteProject(id: string, deleteChats = false): Promise<void> {
  await api.delete(`/projects/${id}${deleteChats ? '?delete_chats=true' : ''}`);
}

export async function moveChatToProject(sessionId: string, projectId: string | null): Promise<void> {
  await api.put(`/projects/chats/${sessionId}`, { project_id: projectId });
}

/** Project team: the chat's agent leads the project's agents (two or more). */
export interface ChatTeam {
  /** The chat's project, also for chats the chat list leaves out (swarm workers). */
  project_id?: string | null;
  on: boolean;
  available: boolean;
  team: { id: string; name: string }[];
}

export async function getChatTeam(sessionId: string): Promise<ChatTeam> {
  return (await api.get<ChatTeam>(`/projects/chats/${encodeURIComponent(sessionId)}/team`)).data;
}

export async function setChatTeam(sessionId: string, on: boolean): Promise<ChatTeam> {
  return (await api.put<ChatTeam>(`/projects/chats/${encodeURIComponent(sessionId)}/team`, { on })).data;
}

export async function projectChanges(id: string): Promise<ProjectChanges> {
  const { data } = await api.get<ProjectChanges>(`/projects/${id}/changes`);
  return data;
}

/** Where a new chat in the project goes. */
export function newProjectChatHref(project: Pick<Project, 'id' | 'agents'>, agentId?: string): string {
  const agent = agentId || project.agents[0];
  const start = agent ? `agent:${agent}` : '1';
  return `/home?new=${encodeURIComponent(start)}&project=${encodeURIComponent(project.id)}`;
}

/** Where the project's agents work, in a few words. */
export function computerLabel(project: Project, devices: PairedDevice[]): { label: string; pc: boolean } {
  if (project.computer === 'sandbox') return { label: tr('ui.projects.sharedSandbox'), pc: false };
  if (!project.computer) return { label: tr('ui.projects.eachAgentsOwn'), pc: false };
  const device = devices.find((d) => d.id === project.computer);
  return { label: device?.name || tr('ui.projects.pairedPc'), pc: true };
}


/** One line on what a chat waits for: "Coder wants to use Bash" or "A question for you in Fix the cart". */
export function waitingText(w: ProjectWaiting): string {
  if (w.kind === 'question') return tr('ui.projects.waitingQuestion', { chat: w.chat_title || tr('ui.projects.untitled') });
  if (w.agent_name && w.tool_name) return tr('ui.projects.waitingApproval', { agent: w.agent_name, tool: w.tool_name });
  return tr('ui.projects.waitingApprovalIn', { chat: w.chat_title || tr('ui.projects.untitled') });
}
