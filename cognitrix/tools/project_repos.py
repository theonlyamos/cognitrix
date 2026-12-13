"""Open Project Repo and Push Project Repo: agents in a project's chats work
on the GitHub repositories connected to the project (cognitrix/projects/repos.py).

They are given to every turn of a project that has repositories (sessions/
base.py), whatever tools the agent has. Each chat works in its own git
worktree on its own branch, in the sandbox when the turn's code runs there,
else on this computer. The person's GitHub connection signs git in; the
agent never sees the token.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any

from cognitrix.tools.tool import tool
from cognitrix.tools.utils import ToolOutcome, current_execution_context

logger = logging.getLogger('cognitrix.projects')

TOOL_NAMES = ('open_project_repo', 'push_project_repo')


class _Stop(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def _turn() -> tuple[Any, Any, str]:
    """(project, context, work key) for a turn that may work on the project's
    repositories. A chat works under its own id, a task run under its run's id
    (the same for all its steps and retries). Only the project's owner's own
    turns get here: the GitHub sign-in used is theirs."""
    from cognitrix.projects.context import get as turn_project
    from cognitrix.projects.repos import context_key

    ctx = current_execution_context()
    project = turn_project()
    if project is None:
        raise _Stop('not_in_project', 'This chat is not in a project, so it has no project repositories.')
    if not project.repos:
        raise _Stop('no_repos', 'This project has no GitHub repositories. The person adds them in the project\'s '
                                'Settings, GitHub repositories section (or Update Project with repos=[...]).')
    if ctx.restricted:
        raise _Stop('not_allowed', "Project repositories can't be used with an API key.")
    if not ctx.user_id or str(ctx.user_id) != str(project.user_id):
        raise _Stop('not_allowed', "Project repositories are used only in the project owner's own chats and task "
                                   'runs (this run has no owner, like a scheduled system job).')
    key = context_key(ctx)
    if not key:
        raise _Stop('no_chat', 'Project repositories are opened for a chat or a task run.')
    return project, ctx, key


def _entry(project: Any, repo: str) -> dict[str, Any]:
    from cognitrix.projects.repos import find

    entry = find(project.repos, repo)
    if entry is None:
        names = ', '.join(r['repo'] for r in project.repos)
        if not str(repo or '').strip():
            raise _Stop('repo_required', f'This project has several repositories ({names}). Name one.')
        raise _Stop('repo_not_found', f'"{repo}" is not one of this project\'s repositories ({names}).')
    return entry


def _where(project: Any) -> Any:
    """The sandbox to work in, None for this computer; raises for a paired PC."""
    if project.computer and project.computer != 'sandbox':
        raise _Stop('paired_pc', 'This project works on a paired computer. Clone the repository there with Bash '
                                 '(git clone https://github.com/<owner>/<name>.git in one of its shared folders); its '
                                 'own git sign-in is used.')
    from cognitrix.common import sandbox_work as sw

    try:
        return sw.for_turn()
    except sw.SandboxWorkError as exc:
        raise _Stop(exc.code, exc.message) from None


def _host_allowed(ctx: Any) -> None:
    """Running git on this computer needs the same right as any host process."""
    from cognitrix.common.process_security import HostProcessAccessError, require_host_process_authority

    try:
        require_host_process_authority(ctx.host_process_mode)
    except HostProcessAccessError as exc:
        raise _Stop('not_allowed', str(exc)) from None


def _fail(exc: Exception) -> ToolOutcome:
    from cognitrix.projects.repos import RepoError

    if isinstance(exc, _Stop | RepoError):
        return ToolOutcome.failure(exc.code, exc.message)
    code, message = getattr(exc, 'code', None), getattr(exc, 'message', None)
    if isinstance(code, str) and isinstance(message, str):
        return ToolOutcome.failure(code, message)
    logger.exception('A project repository tool failed')
    return ToolOutcome.failure('failed', f'That did not work ({type(exc).__name__}: {exc}).')


@tool(category='system', retryable=False, max_attempts=1, supported_interfaces=['web', 'ws', 'task'])
async def open_project_repo(repo: str = '') -> ToolOutcome:
    """Get your own checkout of one of this project's GitHub repositories, ready to work in.

    The first call clones it (or reuses the project's clone) and makes a git worktree for this chat (or task
    run) on its own branch (cognitrix/c-<chat> or cognitrix/r-<run>), from the latest base branch. Later calls return the same checkout with
    its git status. Work in the returned path (as working_dir for Bash, or full paths in file tools).
    When you are done, call Push Project Repo.

    Args:
        repo (str): The repository, as owner/name or just its name. May be empty when the project has one.

    Returns:
        The checkout's path, branch and base branch.
    """
    from cognitrix.projects import repos

    try:
        project, ctx, key = _turn()
        entry = _entry(project, repo)
        if ctx.read_only:
            raise _Stop('read_only', 'You are here to look only, so you cannot open a checkout to work in.')
        sandbox = _where(project)
        if sandbox is None:
            _host_allowed(ctx)
        token = await repos.prime_token(project.user_id)
        folder = repos.folder_name(entry['repo'])
        if sandbox is not None:
            checkout = await asyncio.to_thread(repos.sandbox_checkout, sandbox, entry, folder, key, token)
        else:
            checkout = await asyncio.to_thread(repos.host_checkout, project.id, key, entry, folder, token)
    except Exception as exc:
        return _fail(exc)
    where = 'in the sandbox' if checkout.where == 'sandbox' else 'on this computer'
    lines = [f"{checkout.repo} is checked out {where} at {checkout.path}",
             f"Branch: {checkout.branch} (from {checkout.base}). It is this chat's own worktree: other chats in the "
             'project have their own.']
    if checkout.new:
        lines.append('Fresh from the latest base branch.')
    elif checkout.status:
        lines.append(f'git status:\n{checkout.status}')
    if not token:
        lines.append('GitHub is not connected, so pushing may fail; ask the person to connect GitHub in Settings > '
                     'Connected apps.')
    elif not entry.get('can_push', True):
        lines.append("The person's GitHub account can't push to this repository.")
    lines.append(f'Use working_dir="{checkout.path}" in Bash. When finished, call Push Project Repo.')
    return ToolOutcome.success('\n'.join(lines))


@tool(category='system', retryable=False, max_attempts=1, supported_interfaces=['web', 'ws', 'task'])
async def push_project_repo(repo: str = '', commit_message: str = '', open_pull_request: bool = True,
                            title: str = '', body: str = '', draft: bool = False) -> ToolOutcome:
    """Push your checkout of a project repository to GitHub and open a pull request for it.

    Commits anything not committed yet (with commit_message), pushes this chat's own branch to the project's
    repository, and opens a pull request into the base branch the checkout was made from (or finds the one
    already open). Pull requests opened here are watched:
    reviews, comments and checks come back to this chat.

    Args:
        repo (str): The repository, as owner/name or just its name. May be empty when the project has one.
        commit_message (str): Message for a commit of the changes not committed yet. Needed only if there are some.
        open_pull_request (bool): Open (or find) the pull request after pushing. Default true.
        title (str): The pull request's title. Defaults to the last commit's subject.
        body (str): The pull request's description (Markdown): what changed and how it was checked.
        draft (bool): Open it as a draft.

    Returns:
        What was pushed and the pull request's link.
    """
    from cognitrix.projects import repos

    try:
        project, ctx, key = _turn()
        entry = _entry(project, repo)
        if ctx.read_only:
            raise _Stop('read_only', 'You are here to look only, so you cannot push.')
        sandbox = _where(project)
        if sandbox is None:
            _host_allowed(ctx)
        token = await repos.prime_token(project.user_id)
        if not token:
            raise _Stop('github_not_connected', 'GitHub is not connected, so nothing can be pushed. Ask the person '
                                                'to connect GitHub in Settings > Connected apps.')
        folder = repos.folder_name(entry['repo'])
        # Always this chat's (or run's) own branch of the project's own
        # repository, whatever the checkout has switched to or origin is set
        # to: this tool never updates the base branch or any other branch.
        branch = repos.work_branch(key)
        if sandbox is not None:
            checkout = await asyncio.to_thread(repos.sandbox_checkout, sandbox, entry, folder, key, token)
            state = await asyncio.to_thread(repos.sandbox_state, sandbox, checkout.path)
            if state.get('dirty') and not commit_message.strip():
                raise _Stop('commit_message_required', 'There are changes not committed yet. Pass commit_message '
                                                       '(or commit them yourself) and call again.')
            pushed = await asyncio.to_thread(repos.sandbox_push, sandbox, checkout.path, entry['repo'], branch,
                                             token, commit_message.strip())
            subject = '' if title.strip() else await asyncio.to_thread(repos.sandbox_subject, sandbox, checkout.path)
            base = checkout.base
        else:
            trees = {p.name: p for p in repos.host_folders(project.id, key, [folder])}
            tree = trees.get(folder)
            if tree is None:
                raise _Stop('not_open', f"{entry['repo']} isn't open in this chat yet. Call Open Project Repo first.")
            state = await asyncio.to_thread(repos.host_state, str(tree), token)
            if state['dirty']:
                if not commit_message.strip():
                    raise _Stop('commit_message_required', 'There are changes not committed yet. Pass '
                                                           'commit_message (or commit them yourself) and call again.')
                await asyncio.to_thread(repos.host_commit_all, str(tree), commit_message.strip(), token)
            pushed = await asyncio.to_thread(repos.host_push, str(tree), entry['repo'], branch, token)
            subject = '' if title.strip() else await asyncio.to_thread(repos.host_subject, str(tree), token)
            clone = repos.project_root(project.id) / '_clones' / folder
            base = await asyncio.to_thread(repos.recorded_base, clone, branch, entry, token)
        lines = [f"Pushed {branch} to {entry['repo']}."]
        if pushed and 'Everything up-to-date' in pushed:
            lines = [f"{branch} on {entry['repo']} was already up to date."]
        if open_pull_request:
            pr = await repos.open_pull_request(token, entry['repo'], branch, base,
                                               title.strip() or subject or f'Changes from {branch}', body, draft)
            url = str(pr.get('html_url') or '')
            if pr.get('existing'):
                lines.append(f"The pull request was already open: {url}")
            else:
                lines.append(f"Opened pull request #{pr.get('number')}: {url}")
    except Exception as exc:
        return _fail(exc)
    return ToolOutcome.success('\n'.join(lines))
