// "Send to": where a page can go, and what the server is told.

export const KINDS = [
  { id: 'agent', label: 'An agent (new chat)' },
  { id: 'chat', label: 'An open chat' },
  { id: 'project', label: 'A project' },
  { id: 'task', label: 'A new task' },
  { id: 'knowledge', label: 'Knowledge' },
];

/** The picker a kind needs besides the agent: its list name and label, or null. */
export function targetOf(kind) {
  if (kind === 'chat') return { list: 'chats', label: 'Chat' };
  if (kind === 'project') return { list: 'projects', label: 'Project' };
  if (kind === 'knowledge') return { list: 'collections', label: 'Collection' };
  return null;
}

export function nameOf(item) {
  return String(item?.title || item?.name || 'Untitled');
}

/** The body for POST /browser/send, or a message saying what is missing. */
export function sendBody({ kind, page, note = '', agentId = '', targetId = '', chats = [] }) {
  const body = { kind, page, note: String(note).trim() };
  if (kind === 'knowledge') {
    if (!targetId) return { error: 'Pick a knowledge collection.' };
    if (!/^https?:\/\//i.test(page?.url || '')) return { error: 'Only web pages can be added to knowledge.' };
    return { body: { ...body, collection_id: targetId } };
  }
  if (kind === 'chat') {
    const chat = chats.find((c) => String(c.id) === String(targetId));
    if (!chat) return { error: 'Pick a chat.' };
    const agent = String(chat.agent_id || agentId || '');
    if (!agent) return { error: 'Pick an agent.' };
    return { body: { ...body, agent_id: agent, session_id: String(chat.id) } };
  }
  if (!agentId) return { error: 'Pick an agent.' };
  if (kind === 'project') {
    if (!targetId) return { error: 'Pick a project.' };
    return { body: { ...body, agent_id: agentId, project_id: targetId } };
  }
  return { body: { ...body, agent_id: agentId } };
}

/** Where in the web app the result of a send (or a chat) can be opened. */
export function webLink(server, result) {
  if (!server || !result) return '';
  if (result.task_id) return `${server}/tasks/${encodeURIComponent(result.task_id)}`;
  if (result.session_id) return `${server}/home?chat=${encodeURIComponent(result.session_id)}`;
  if (result.kind === 'knowledge') return `${server}/knowledge`;
  return server;
}

export function doneText(kind) {
  if (kind === 'task') return 'Task started.';
  if (kind === 'knowledge') return 'Added to knowledge.';
  return 'Sent. The reply will be in the chat.';
}
