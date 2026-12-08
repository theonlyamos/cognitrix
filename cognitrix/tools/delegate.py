"""Delegate: one step for handing a job to the right helper.

The main assistant coordinates: it looks things up itself and hands every
doing job (changing files, running code, browsing, building, writing a
document) to a helper. Delegate picks the helper so the assistant doesn't have
to choose between five tools and every saved agent each time:

1. the agent it names, else
2. the person's saved agent whose tools cover the job's ``needs`` and whose
   name or description fits the job best, else
3. a temporary worker made for this job (a swarm of one, PR #284 worker
   spec): its model is picked from the job's kind, its tools from ``needs``.

No new engine: a saved agent runs through Call Agent (wait or handoff, with
share_folders), a temporary worker through Spawn Workers. Stop, token caps,
report-back and the chat cards work as they do there. Helpers never get
Delegate themselves (swarms/tool_sets.LEAD_ONLY), so work never fans out more
than one level from the person's assistant.
"""
from __future__ import annotations

import re
from typing import Any

from cognitrix.swarms.tool_sets import BUNDLES
from cognitrix.tools.tool import tool
from cognitrix.tools.utils import ToolOutcome, current_execution_context

MODES = ('wait', 'handoff')
KINDS = ('research', 'extract', 'code', 'review', 'write', 'vision', 'reason')
# Tool sets a job may need (swarms/tool_sets.BUNDLES); "edit" means it changes files.
NEED_WORDS = tuple(sorted(BUNDLES))
_STOP = frozenset({'the', 'and', 'for', 'with', 'that', 'this', 'from', 'into', 'your', 'you', 'are', 'all',
                   'any', 'each', 'what', 'when', 'then', 'them', 'they', 'have', 'will', 'should', 'about',
                   'agent', 'agents', 'job', 'work', 'make', 'need', 'needs', 'also', 'more', 'some', 'only'})
# Kind of job implied by its needs, for a temporary worker's model pick.
_KIND_OF_NEED = (('code', 'code'), ('edit', 'code'), ('computer', 'vision'), ('browser', 'vision'),
                 ('web', 'research'), ('artifacts', 'write'))


def _words(text: str) -> set[str]:
    return {w for w in re.findall(r'[a-z][a-z0-9]+', str(text or '').lower()) if len(w) > 3 and w not in _STOP}


def _tool_names(agent: Any) -> set[str]:
    return {str(getattr(t, 'name', '') or '').strip().lower() for t in getattr(agent, 'tools', None) or []}


def clean_needs(needs: list[str] | str | None) -> list[str]:
    """``needs`` as a clean list of tool-set words and tool names (lower case)."""
    if isinstance(needs, str):
        needs = [n for n in re.split(r'[,\s]+', needs) if n]
    out: list[str] = []
    for item in needs or []:
        word = str(item or '').strip().lower()
        if word and word not in out:
            out.append(word)
    return out


def covers(agent: Any, needs: list[str]) -> bool:
    """Whether ``agent`` holds at least one tool of every needed set (and every
    named tool). "edit" counts as covered by any file-changing tool."""
    held = _tool_names(agent)
    for need in needs:
        if need == 'all':
            continue
        wanted = BUNDLES.get(need)
        if wanted is not None:
            if not (wanted - {'done with files'}) & held:
                return False
        elif need.startswith('app:'):
            continue  # connected apps are checked when the tool runs
        elif need not in held:
            return False
    return True


def fit(agent: Any, job: str) -> int:
    """How well ``agent``'s name and description match ``job``: shared words,
    the name counting double."""
    job_words = _words(job)
    name = _words(getattr(agent, 'name', ''))
    about = _words(getattr(agent, 'description', '') or '')
    return 2 * len(job_words & name) + len(job_words & about)


def pick_agent(agents: list[Any], job: str, needs: list[str], *, exclude: set[str]) -> Any | None:
    """The saved agent that best fits ``job``: it must cover ``needs`` (when
    given) and share at least one word with the job (two when no needs were
    given), else None and a temporary worker is made instead."""
    best, best_score = None, 0
    for agent in agents:
        if str(getattr(agent, 'id', '')) in exclude or getattr(agent, 'is_sub_agent', False):
            continue
        if needs and not covers(agent, needs):
            continue
        score = fit(agent, job)
        if score > best_score:
            best, best_score = agent, score
    if best is None or best_score < (1 if needs else 2):
        return None
    return best


def kind_for(needs: list[str], kind: str) -> str:
    kind = str(kind or '').strip().lower()
    if kind in KINDS:
        return kind
    for need, implied in _KIND_OF_NEED:
        if need in needs:
            return implied
    return 'research'


def _title(job: str) -> str:
    first = re.split(r'(?<=[.!?])\s|\n', str(job or '').strip(), maxsplit=1)[0]
    return first[:80] or 'Delegated job'


async def _call_agent(**kw: Any) -> Any:
    from cognitrix.tools.misc import call_agent

    return await call_agent.run(**kw)


async def _spawn_workers(**kw: Any) -> Any:
    import importlib

    swarm = importlib.import_module('cognitrix.tools.swarm')
    return await swarm.spawn_workers.run(**kw)


async def _visible_agents(user_id: str | None) -> list[Any]:
    from cognitrix.agents import access as agent_access

    authority = current_execution_context()
    agents = await agent_access.visible_agents(user_id)
    return [a for a in agents if authority.agent_allowed(str(getattr(a, 'id', '')))]


@tool(category='system', retryable=False, max_attempts=1, occupies_execution_slot=False,
      supported_interfaces=['web', 'ws', 'task', 'cli'])
async def delegate(job: str, needs: list[str] | None = None, agent: str = '', mode: str = 'handoff',
                   share_folders: list[str] | None = None, kind: str = '', model: str = '', effort: str = '',
                   *, interface: str = 'task', parent=None):
    """Hand a job to the helper with the right tools, instead of doing it yourself. Use it for every doing job:
    changing files or code, running commands or tests, browsing or using a computer, building something, writing a
    document, sending or posting, research across many sources. Look things up yourself (read, search, list, check
    memory); hand the doing over. You pick nothing else: Delegate gives the job to the agent you name, else the
    person's saved agent whose tools and description fit the job, else a temporary worker made for this job with a
    model picked for its kind.

    Brief the helper as if it knows nothing, because it sees only `job`: the goal, the folders and files, what is
    known so far, exactly what to send back, and what it must not do. Run independent jobs at the same time (several
    Delegate calls in one turn); order dependent ones. After handing jobs off, tell the person what is running and end
    your turn: each answer arrives in this chat as a new message. Check what comes back before passing it on.
    Delegate a quick look-up you need before you can go on with mode "wait". For three or more similar parts, Spawn
    Workers is cheaper than one Delegate per part. Inside a task run there are no helpers: do the job yourself.

    Args:
        job (str): The whole brief: goal, folders and files, what is known, what to send back, what not to do
        needs (list[str]): What the job needs: tool sets (read, web, edit, code, computer, browser, knowledge, artifacts, media), "app:<connected app>", or tool names
        agent (str): A saved agent's name to give the job to; leave empty to let Delegate pick
        mode (str): 'handoff' (default: the answer comes back into this chat later) or 'wait' (the answer is this tool's result; for a quick job you need before going on)
        share_folders (list[str]): Folders the helper may change and run commands in: paths or names of your read & write folders, 'primary' or 'all'. Needed for any job that changes files
        kind (str): For a temporary worker: research, extract, code, review, write, vision or reason (picks its model); worked out from needs when empty
        model (str): For a temporary worker: "auto", "small", "medium", "large" or "provider/model"; empty picks from kind
        effort (str): For a temporary worker: auto, low, medium, high or xhigh

    Returns:
        str: Who got the job and the answer (wait), or that it was handed off
    """
    authority = current_execution_context()
    job = str(job or '').strip()
    if not job:
        return ToolOutcome.failure('job_required', 'Write the job the helper should do: it sees nothing else.')
    if authority.run_id is not None:
        return ToolOutcome.failure(
            'no_helpers_in_task_runs', 'There are no helpers inside a task run: do this part yourself.')
    mode = str(mode or 'handoff').strip().lower().replace('-', '').replace('_', '')
    if mode == 'handover':
        mode = 'handoff'
    if mode not in MODES:
        return ToolOutcome.failure('invalid_mode', "mode must be 'handoff' or 'wait'")
    needs_list = clean_needs(needs)
    folders = [str(f) for f in share_folders or [] if str(f or '').strip()]
    changes = bool(folders) or any(n in ('edit', 'code') for n in needs_list)
    me = str(getattr(parent, 'id', '') or '')

    helper = None
    if str(agent or '').strip():
        helper_name = str(agent).strip()
    else:
        helper = pick_agent(await _visible_agents(authority.user_id), job, needs_list, exclude={me})
        helper_name = str(helper.name) if helper is not None else ''

    if helper_name:
        result = await _call_agent(name=helper_name, task=job, mode=mode, share_folders=folders or None,
                                      interface=interface, parent=parent)
        content = getattr(result, 'content', result)
        how = 'handed off to' if mode == 'handoff' else 'done by'
        return f'Delegated: {how} {helper_name}.\n\n{content}'

    worker: dict[str, Any] = {'brief': job, 'name': 'helper', 'kind': kind_for(needs_list, kind),
                              'may_edit': changes}
    if needs_list:
        worker['tools'] = needs_list
    if model:
        worker['model'] = model
    if effort:
        worker['effort'] = effort
    token = None
    if folders:
        # The same sharing rule as Call Agent: the worker may change the
        # folders named here, and only read the caller's others.
        import dataclasses

        from cognitrix.tools.misc import _shared_folders
        from cognitrix.tools.utils import reset_execution_context, set_execution_context

        share, why_not = _shared_folders(authority, folders)
        if share is None:
            return ToolOutcome.failure('cannot_share', f"Can't share those folders: {why_not or 'none of them are yours to change'}.")
        if share.folders and not share.device:
            token = set_execution_context(dataclasses.replace(authority, folders=tuple(share.folders)))
    try:
        result = await _spawn_workers(workers=[worker], title=_title(job), parent=parent)
    finally:
        if token is not None:
            reset_execution_context(token)
    if mode == 'wait':
        note = ('Delegated to a temporary worker. It works in the background, so its answer arrives in this chat '
                'when it is done, not as this result.')
    else:
        note = 'Delegated: handed off to a temporary worker. Its answer arrives in this chat when it is done.'
    content = getattr(result, 'content', result)
    if isinstance(result, ToolOutcome):
        content = result.text
    return f'{note}\n\n{content}'
