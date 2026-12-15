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

It is the one way to hand work over. The older tools are its engines and stay
as other names for one release: a saved agent runs through Call Agent (wait or
handoff), a temporary worker or a list of ``parts`` through Spawn Workers, mode
"chat" through Start Chat, ``device`` through Run On Device and ``project``
through Start Project Chat. Either way the helper works in the
caller's folders, project and computer, with the caller's access. Stop, token caps,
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

MODES = ('wait', 'handoff', 'chat')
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
    given), else None and a temporary worker is made instead. A computer or
    browser need counts as words of the job: "Book a table for seven" says
    nothing about a screen, and few agents can use one."""
    if set(needs) & {'computer', 'browser'}:
        job = f'{job} computer browser'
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


async def _start_chat(**kw: Any) -> Any:
    from cognitrix.tools.chats import start_chat

    return await start_chat.run(**kw)


async def _run_on_device(**kw: Any) -> Any:
    from cognitrix.tools.chats import run_on_device

    return await run_on_device.run(**kw)


async def _start_project_chat(**kw: Any) -> Any:
    from cognitrix.tools.projects import start_project_chat

    return await start_project_chat.run(**kw)


def clean_parts(parts: list[Any] | str | None, needs: list[str], kind: str, model: str, effort: str,
                agent: str = '') -> list[dict]:
    """``parts`` as Spawn Workers' worker list: a part is a brief (text) or a
    worker object; the call's needs, kind, model and effort fill what a part
    leaves out."""
    if isinstance(parts, str):
        parts = [p.strip() for p in parts.split('\n') if p.strip()]
    out: list[dict] = []
    for index, part in enumerate(parts or [], start=1):
        worker = dict(part) if isinstance(part, dict) else {'brief': str(part or '').strip()}
        worker['brief'] = str(worker.get('brief') or worker.get('job') or '').strip()
        worker.pop('job', None)
        if not worker['brief']:
            continue
        worker.setdefault('name', f'part {index}')
        own = clean_needs(worker.get('needs') or worker.get('tools'))
        worker.pop('needs', None)
        tools = own or needs
        if tools:
            worker['tools'] = tools
        if str(worker.get('agent') or '').strip():
            worker['role'] = str(worker.pop('agent')).strip()
        elif agent and not worker.get('role'):
            worker['role'] = agent  # the call's agent does every part that names none
        worker.pop('agent', None)
        worker.setdefault('kind', kind_for(tools, kind))
        worker.setdefault('may_edit', any(n in ('edit', 'code') for n in tools))
        if model:
            worker.setdefault('model', model)
        if effort:
            worker.setdefault('effort', effort)
        out.append(worker)
    return out


def _text(result: Any) -> Any:
    return result.text if isinstance(result, ToolOutcome) else getattr(result, 'content', result)


def _failed(result: Any) -> ToolOutcome | None:
    """The engine's failure, to hand back as it is."""
    outcome = result if isinstance(result, ToolOutcome) else getattr(result, 'outcome', None)
    if isinstance(outcome, ToolOutcome) and outcome.status != 'success':
        return outcome
    return None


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
async def delegate(job: str = '', needs: list[str] | None = None, agent: str = '', mode: str = 'handoff',
                   share_folders: list[str] | None = None, kind: str = '', model: str = '', effort: str = '',
                   parts: list[Any] | None = None, device: str = '', project: str = '',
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
    Delegate a quick look-up you need before you can go on with mode "wait". Inside a task run there are no helpers:
    do the job yourself.

    Every helper works where you work (your folders, your sandbox computer or the person's paired computer, your
    project) and can change files and run commands there, exactly as you can. Nothing needs sharing first. When you
    work in the person's own linked browser, the helper browses there too, in tabs of its own: it can't see yours, so
    put the page's address in the job. When the person asks for their own browser and you aren't in it, say so in the
    job ("in my own browser").

    Delegate is the one way to hand work over:
    - one job: `job` (and `agent` to name who does it).
    - a job with several parts that can run at the same time: `parts`, a list of briefs (or objects with brief,
      name, agent, needs, kind, model, depends_on). You get one combined report. `job` is then the short name of
      the whole thing.
    - a separate conversation the person can open, that you can keep talking to with Message Chat: mode "chat".
    - work on another of the person's devices: `device` (its name). Call with only device="?" to list them.
    - work inside a project, with its folders, instructions and memory: `project` (its name).

    Args:
        job (str): The whole brief: goal, folders and files, what is known, what to send back, what not to do
        needs (list[str]): What the job needs: tool sets (read, web, edit, code, computer, browser, knowledge, artifacts, media), "app:<connected app>", or tool names
        agent (str): A saved agent's name to give the job to; leave empty to let Delegate pick
        mode (str): 'handoff' (default: the answer comes back into this chat later), 'wait' (the answer is this tool's result; for a quick job you need before going on) or 'chat' (a chat of its own in the person's chat list; its reply comes back here and you can answer it with Message Chat)
        share_folders (list[str]): No longer needed: the helper always works in your folders, with your access
        kind (str): For a temporary worker: research, extract, code, review, write, vision or reason (picks its model); worked out from needs when empty
        model (str): For a temporary worker: "auto", "small", "medium", "large" or "provider/model"; empty picks from kind
        effort (str): For a temporary worker: auto, low, medium, high or xhigh
        parts (list): Several parts to run at the same time, each a brief or an object; one combined report comes back
        device (str): Another of the person's devices to do the job on (name or id); "?" lists them
        project (str): A project (name or id) to do the job in

    Returns:
        str: Who got the job and the answer (wait), or that it was handed off
    """
    authority = current_execution_context()
    job = str(job or '').strip()
    device = str(device or '').strip()
    project = str(project or '').strip()
    if device == '?' or (device and not job):
        listed = await _run_on_device(task='', device='', parent=parent)
        return _failed(listed) or _text(listed)
    part_list = clean_parts(parts, clean_needs(needs), kind, model, effort, str(agent or '').strip())
    if not job and not part_list:
        return ToolOutcome.failure('job_required', 'Write the job the helper should do: it sees nothing else.')
    if authority.run_id is not None:
        return ToolOutcome.failure(
            'no_helpers_in_task_runs', 'There are no helpers inside a task run: do this part yourself.')
    mode = str(mode or 'handoff').strip().lower().replace('-', '').replace('_', '')
    if mode == 'handover':
        mode = 'handoff'
    if mode not in MODES:
        return ToolOutcome.failure('invalid_mode', "mode must be 'handoff', 'wait' or 'chat'")
    needs_list = clean_needs(needs)
    if project:
        result = await _start_project_chat(project=project, message=job, agent=str(agent or '').strip(),
                                           parent=parent)
        return _failed(result) or f'Delegated into the project.\n\n{_text(result)}'
    if device:
        result = await _run_on_device(task=job, device=device, agent=str(agent or '').strip(), parent=parent)
        return _failed(result) or f'Delegated to that device.\n\n{_text(result)}'
    if part_list:
        result = await _spawn_workers(workers=part_list, title=_title(job or part_list[0]['brief']), parent=parent)
        if _failed(result):
            return _failed(result)
        waits = (' (mode "wait" does not apply to parts: they run in the background.)' if mode == 'wait' else '')
        return (f'Delegated: {len(part_list)} parts are running at the same time. One combined report arrives in '
                f'this chat when they finish.{waits}\n\n{_text(result)}')
    if mode == 'chat':
        result = await _start_chat(message=job, agent=str(agent or '').strip(), parent=parent)
        return _failed(result) or f'Delegated to a chat of its own.\n\n{_text(result)}'
    # A job that changes files gets a medium coding model and a copy of its
    # own when it shares a repository with other workers. Every helper may
    # change files either way.
    changes = bool(share_folders) or any(n in ('edit', 'code') for n in needs_list)
    me = str(getattr(parent, 'id', '') or '')

    helper = None
    if str(agent or '').strip():
        helper_name = str(agent).strip()
    else:
        helper = pick_agent(await _visible_agents(authority.user_id), job, needs_list, exclude={me})
        helper_name = str(helper.name) if helper is not None else ''

    if helper_name:
        result = await _call_agent(name=helper_name, task=job, mode=mode, interface=interface, parent=parent)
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
    result = await _spawn_workers(workers=[worker], title=_title(job), parent=parent)
    if mode == 'wait':
        note = ('Delegated to a temporary worker. It works in the background, so its answer arrives in this chat '
                'when it is done, not as this result.')
    else:
        note = 'Delegated: handed off to a temporary worker. Its answer arrives in this chat when it is done.'
    content = getattr(result, 'content', result)
    if isinstance(result, ToolOutcome):
        content = result.text
    return f'{note}\n\n{content}'
