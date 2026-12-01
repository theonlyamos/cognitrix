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
    // Knowledge reads the address itself: nothing of the page as this browser sees it is sent.
    return { body: { kind, note: '', collection_id: targetId, page: { url: page.url, title: String(page.title || '') } } };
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

/** What of a page would leave this browser for a kind of send, in words. */
export function whatIsSent(kind, page) {
  if (kind === 'knowledge') return 'Sends the address only. Cognitrix reads the page itself.';
  const parts = [];
  if (page?.selection && !page?.text) parts.push('your selection');
  else if (page?.text) parts.push(page.selection ? 'the page text and your selection' : 'the page text');
  if (page?.shot) parts.push('a picture of the tab');
  return parts.length ? `Sends ${parts.join(' and ')}.` : 'Sends the address only.';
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
