"""Check Inbox and Manage Inbox: agents look at and tidy the person's Inbox.

Check Inbox lists what waits on the person, as the Inbox page shows it
(cognitrix/assistant/inbox.py). Manage Inbox dismisses alerts and offers,
accepts an offer (a chat starts in which the agent that offered does it) and
approves or rejects skill drafts.

Approvals and questions are never answered here: a tool call waiting for a
yes, or a question an agent asked, is the person's to answer, so the tool
points to where it waits instead.

Who may call them: the person's own chats and task runs. API keys, chat apps,
email, shared chats and public links are refused. Check Inbox only looks, so
read-only check-ins may use it. Dismissing named alerts and offers runs, as
on the Inbox page; dismissing every offer at once, accepting an offer and
approving or rejecting a skill draft ask the person first
(safety/destructive_ops.py, ``risk_details``). The main assistant gets both
tools (agents/templates.py grant_default_tools).
"""
from __future__ import annotations

import logging
from typing import Any

from cognitrix.tools.tool import tool
from cognitrix.tools.utils import ToolOutcome, current_execution_context

logger = logging.getLogger('cognitrix.log')

CATEGORY = 'system'
TOOL_NAMES = ('check_inbox', 'manage_inbox')
"""Every Inbox tool. The main assistant gets them (agents/templates.py grant_default_tools)."""
RISK_CATEGORY = 'inbox'

ACTIONS = ('dismiss', 'dismiss_all', 'accept_offer', 'approve_skill_draft', 'reject_skill_draft')
# What each kind is called in a tool call, and what the agent reads back.
_KIND_WORDS = {
    'approval': 'approval', 'approvals': 'approval',
    'question': 'question', 'questions': 'question',
    'alert': 'notification', 'alerts': 'notification', 'notification': 'notification',
    'notifications': 'notification',
    'offer': 'offer', 'offers': 'offer',
    'skill': 'skill_draft', 'skills': 'skill_draft', 'skill_draft': 'skill_draft', 'skill_drafts': 'skill_draft',
    'draft': 'skill_draft', 'drafts': 'skill_draft',
}
_LABELS = {'approval': 'approval', 'question': 'question', 'notification': 'alert', 'offer': 'offer',
           'skill_draft': 'skill draft'}
MAX_PER_KIND = 40
TEXT_MAX = 300
PERSON_ONLY = ('Only the person answers approvals and questions. Tell them it is waiting '
               '(open it in their Inbox{where}); never answer it for them.')


def _key(value: Any) -> str:
    return str(value or '').strip().lower().replace(' ', '_').replace('-', '_')


def kind_of(value: Any) -> str:
    """A kind as the tool takes it ('alerts', 'offer', ...) as the Inbox names it, or ''."""
    return _KIND_WORDS.get(_key(value), '')


def _ids(value: Any) -> list[str]:
    """``item_ids``; a model may send one id or a comma-separated string."""
    if value in (None, ''):
        return []
    if isinstance(value, str):
        return [v.strip() for v in value.split(',') if v.strip()]
    if isinstance(value, list | tuple):
        return [str(v).strip() for v in value if str(v or '').strip()]
    return [str(value).strip()]


def refusal() -> str:
    """Why this turn may not look at or change the Inbox, or ''."""
    ctx = current_execution_context()
    if ctx.restricted:
        return "The Inbox can't be read or changed with an API key. The person can open it in the app."
    try:
        from cognitrix.safety.caller_limits import of_turn

        if of_turn(ctx):
            return ("The Inbox can only be used from the person's own chats and tasks in the Cognitrix app or "
                    'website, not from a chat app, email, a shared chat or a public link.')
    except Exception:  # noqa: BLE001 - no caller limit known: the person's own turn
        pass
    if not ctx.user_id:
        return 'The Inbox belongs to a signed-in person, and nobody is signed in here.'
    return ''


def _short(text: Any, limit: int = TEXT_MAX) -> str:
    text = ' '.join(str(text or '').split())
    return text if len(text) <= limit else text[:limit - 1].rstrip() + '…'


def _line(item: dict[str, Any]) -> str:
    kind = item.get('kind')
    when = str(item.get('created_at') or '')[:16].replace('T', ' ')
    tail = [f"id {item.get('id')}"]
    if when:
        tail.append(when + ' UTC')
    if kind == 'approval':
        what = item.get('tool_name') or 'a tool'
        chat = f"a chat with {item['agent_name']}" if item.get('agent_name') else 'a chat'
        where = item.get('task_title') or (chat if item.get('source') == 'chat' else 'a task')
        head = f'{what} waits for a yes in {where}'
        detail = item.get('details') or ''
        if item.get('href'):
            tail.append(f"at {item['href']}")
    elif kind == 'question':
        question = item.get('question') or {}
        prompt = ''
        if isinstance(question, dict):
            prompt = question.get('prompt') or question.get('question') or ''
            asked = question.get('questions')
            if not prompt and isinstance(asked, list) and asked and isinstance(asked[0], dict):
                prompt = asked[0].get('question') or asked[0].get('prompt') or ''
        who = item.get('agent_name') or 'An agent'
        head = f'{who} asks: {_short(prompt, 160) or "(a question)"}'
        detail = ''
        if item.get('href'):
            tail.append(f"at {item['href']}")
    elif kind == 'notification':
        head = item.get('title') or '(no title)'
        detail = item.get('message') or ''
        if item.get('task_title'):
            tail.append(f"from task {item['task_title']}")
    elif kind == 'offer':
        head = f"{item.get('agent_name') or 'An agent'} offers: {item.get('title') or ''}"
        detail = item.get('details') or ''
    else:  # skill_draft
        head = f"Skill \"{item.get('name') or ''}\" from {item.get('agent_name') or 'an agent'}"
        detail = item.get('description') or ''
    detail = _short(detail)
    return f"- {head}{': ' + detail if detail else ''} ({', '.join(tail)})"


def describe(items: list[dict[str, Any]], kind: str = '') -> str:
    """The Inbox as lines an agent can read and act on, grouped by kind."""
    if kind:
        items = [i for i in items if i.get('kind') == kind]
    if not items:
        return f'No {_LABELS[kind]}s wait in the Inbox.' if kind else 'The Inbox is empty: nothing waits on the person.'
    counts: dict[str, int] = {}
    for item in items:
        counts[item.get('kind') or ''] = counts.get(item.get('kind') or '', 0) + 1
    summary = ', '.join(f'{n} {_LABELS.get(k, k)}{"" if n == 1 else "s"}' for k, n in counts.items())
    out = [f'{len(items)} item{"" if len(items) == 1 else "s"} in the Inbox: {summary}.']
    order = ('approval', 'question', 'notification', 'offer', 'skill_draft')
    for k in order:
        rows = [i for i in items if i.get('kind') == k]
        if not rows:
            continue
        out.append('')
        out.append({'approval': 'Approvals (only the person answers these):',
                    'question': 'Questions (only the person answers these):',
                    'notification': 'Alerts:', 'offer': 'Offers of help:',
                    'skill_draft': 'Skill drafts waiting for review:'}[k])
        out.extend(_line(i) for i in rows[:MAX_PER_KIND])
        if len(rows) > MAX_PER_KIND:
            out.append(f'- …and {len(rows) - MAX_PER_KIND} more (Check Inbox with kind="{k}" shows them).')
    return '\n'.join(out)


async def _items(user_key: str) -> list[dict[str, Any]]:
    from cognitrix.assistant.inbox import items_for

    return await items_for(user_key)


# ---------------------------------------------------------------- tools

@tool(category=CATEGORY, retryable=False, max_attempts=1)
async def check_inbox(kind: str = '') -> ToolOutcome:
    """See what waits in the person's Inbox, as the Inbox page shows it: approvals and questions
    agents are waiting on, alerts from agents and tasks, offers of help from standing assistants,
    and skill drafts waiting for review. Each item has its id, for Manage Inbox.

    :param kind: Only this kind: "approvals", "questions", "alerts", "offers" or "skill drafts".
        Empty lists everything.
    """
    why = refusal()
    if why:
        return ToolOutcome.failure('not_allowed', why)
    wanted = kind_of(kind) if str(kind or '').strip() else ''
    if str(kind or '').strip() and not wanted:
        return ToolOutcome.failure('unknown_kind', 'kind is one of: approvals, questions, alerts, offers, skill drafts.')
    try:
        items = await _items(str(current_execution_context().user_id))
    except Exception:  # noqa: BLE001
        logger.exception('Check Inbox could not read the Inbox')
        return ToolOutcome.failure('failed', "Couldn't read the Inbox. Try again in a moment.")
    return ToolOutcome.success(describe(items, wanted))


@tool(category=CATEGORY, retryable=False, max_attempts=1)
async def manage_inbox(action: str, item_ids: list[str] | None = None, kind: str = '') -> ToolOutcome:
    """Tidy the person's Inbox or act on what waits there. Check Inbox gives the ids.

    action:
      "dismiss": dismiss the alerts and offers in item_ids (an alert is marked read; a dismissed
          offer is turned down and its assistant learns from that).
      "dismiss_all": dismiss every alert (kind "alerts"), every offer (kind "offers") or both
          (kind "all", the default, like the Inbox page's Dismiss all).
      "accept_offer": accept the offer in item_ids: a chat starts in which the agent that offered
          does what it offered.
      "approve_skill_draft" / "reject_skill_draft": save the skill draft in item_ids as one of the
          person's skills, or turn it down.
    Approvals and questions are only ever answered by the person: tell them what waits instead.
    Use this when the person asks, or to clear alerts you have already dealt with for them.

    :param action: dismiss, dismiss_all, accept_offer, approve_skill_draft or reject_skill_draft.
    :param item_ids: The ids of the items, from Check Inbox.
    :param kind: For dismiss_all: "alerts", "offers" or "all".
    """
    why = refusal()
    if why:
        return ToolOutcome.failure('not_allowed', why)
    ctx = current_execution_context()
    if ctx.read_only or ctx.device_read_only:
        return ToolOutcome.failure('read_only', 'You are here to look only, so you cannot change the Inbox. '
                                                'Check Inbox shows what waits there.')
    user_key = str(ctx.user_id)
    action = _key(action)
    if action not in ACTIONS:
        return ToolOutcome.failure('unknown_action', f'action is one of: {", ".join(ACTIONS)}.')
    ids = _ids(item_ids)
    try:
        if action == 'dismiss_all':
            return await _dismiss_all(user_key, kind)
        if not ids:
            return ToolOutcome.failure('ids_required', 'Give item_ids (Check Inbox shows each item\'s id).')
        if action == 'dismiss':
            return await _dismiss(user_key, ids)
        if len(ids) > 1:
            return ToolOutcome.failure('one_at_a_time', f'{action} takes one item at a time.')
        if action == 'accept_offer':
            return await _accept(user_key, ids[0])
        return await _review_draft(user_key, ids[0], approve=action == 'approve_skill_draft')
    except Exception:  # noqa: BLE001
        logger.exception('Manage Inbox failed (%s)', action)
        return ToolOutcome.failure('failed', "That didn't work. Check Inbox shows what changed.")


async def _person_only(user_key: str, item_id: str) -> str:
    """The refusal for an approval or question with this id, or ''."""
    for item in await _items(user_key):
        if str(item.get('id')) == item_id and item.get('kind') in ('approval', 'question'):
            where = f" at {item['href']}" if item.get('href') else ''
            return PERSON_ONLY.format(where=where)
    return ''


async def _dismiss(user_key: str, ids: list[str]) -> ToolOutcome:
    from cognitrix.assistant import inbox
    from cognitrix.skills import drafts
    from cognitrix.tasks import standing
    from cognitrix.tasks.automation import AgentNotification

    done: list[str] = []
    problems: list[str] = []
    for item_id in ids[:100]:
        try:
            alert = await AgentNotification.get(item_id)
            if alert is not None and str(alert.user_id) == user_key:
                await inbox.dismiss_alert(user_key, item_id)
                done.append(f'alert "{alert.title}"')
                continue
            offer = await standing.AgentOffer.get(item_id)
            if offer is not None and str(offer.user_id) == user_key:
                await inbox.dismiss_offer(user_key, item_id)
                done.append(f'offer "{offer.title}"')
                continue
            draft = await drafts.SkillDraft.get(item_id)
            if draft is not None and str(draft.user_id) == user_key:
                problems.append(f'{item_id} is a skill draft: use approve_skill_draft or reject_skill_draft.')
                continue
            refusal_text = await _person_only(user_key, item_id)
            problems.append(f'{item_id}: {refusal_text}' if refusal_text else f'{item_id}: not in the Inbox.')
        except inbox.InboxError as exc:
            problems.append(f'{item_id}: {exc.message}.')
    if len(ids) > 100:
        problems.append(f'Only the first 100 ids were handled; {len(ids) - 100} were left.')
    if not done:
        return ToolOutcome.failure('nothing_dismissed', 'Nothing was dismissed. ' + ' '.join(problems))
    text = f'Dismissed {len(done)}: ' + '; '.join(done) + '.'
    return ToolOutcome.success(text, warnings=problems)


async def _dismiss_all(user_key: str, kind: str) -> ToolOutcome:
    from cognitrix.assistant import inbox

    wanted = _key(kind) or 'all'
    if wanted not in ('all', 'both'):
        wanted = kind_of(wanted)
        if wanted not in ('notification', 'offer'):
            return ToolOutcome.failure(
                'unknown_kind', 'dismiss_all clears "alerts", "offers" or "all". Approvals, questions and skill '
                                'drafts need an answer, so they are never dismissed in bulk.')
    kinds = ('notification', 'offer') if wanted in ('all', 'both') else (wanted,)
    items = [i for i in await _items(user_key) if i.get('kind') in kinds]
    if not items:
        return ToolOutcome.success('There was nothing to dismiss.')
    alerts = offers = 0
    failed = 0
    for item in items:
        try:
            if item['kind'] == 'notification':
                await inbox.dismiss_alert(user_key, str(item['id']))
                alerts += 1
            else:
                # One at a time: each dismissal rewrites the assistant's feedback settings.
                await inbox.dismiss_offer(user_key, str(item['id']))
                offers += 1
        except inbox.InboxError:
            failed += 1  # answered meanwhile
    parts = [f'{alerts} alert{"" if alerts == 1 else "s"}'] if 'notification' in kinds else []
    if 'offer' in kinds:
        parts.append(f'{offers} offer{"" if offers == 1 else "s"}')
    warnings = [f'{failed} were already answered elsewhere.'] if failed else []
    return ToolOutcome.success('Dismissed ' + ' and '.join(parts) + '.', warnings=warnings)


async def _accept(user_key: str, offer_id: str) -> ToolOutcome:
    from cognitrix.assistant import inbox

    try:
        result = await inbox.accept_offer(user_key, offer_id)
    except inbox.InboxError as exc:
        if exc.code == 'not_found':
            refusal_text = await _person_only(user_key, offer_id)
            return ToolOutcome.failure('not_an_offer', refusal_text or 'No offer with that id in the Inbox.')
        return ToolOutcome.failure(exc.code, exc.message)
    return ToolOutcome.success(
        f"Accepted \"{result['title']}\". {result['agent_name'] or 'The agent'} is doing it in a new chat "
        f"(chat id {result['session_id']}); Check Chat shows how it goes.")


async def _review_draft(user_key: str, draft_id: str, *, approve: bool) -> ToolOutcome:
    from cognitrix.assistant import inbox
    from cognitrix.skills import drafts

    try:
        row = await inbox.draft_of(user_key, draft_id)
    except inbox.InboxError as exc:
        if exc.code == 'not_found':
            refusal_text = await _person_only(user_key, draft_id)
            return ToolOutcome.failure('not_a_draft', refusal_text or 'No skill draft with that id in the Inbox.')
        return ToolOutcome.failure(exc.code, exc.message)
    if not approve:
        if not await drafts.reject(row, user_key):
            return ToolOutcome.failure('already_reviewed', 'This draft was already reviewed.')
        return ToolOutcome.success(f'Rejected the skill draft "{row.name}".')
    try:
        saved = await drafts.approve(row, user_key)
    except drafts.DraftError as exc:
        return ToolOutcome.failure('draft_refused', str(exc))
    return ToolOutcome.success(
        f'Saved "{saved.name}" as one of the person\'s skills; Load Skill loads it. '
        '(Only an admin can share a skill with everyone, from the Inbox page.)')


def risk_details(params: dict[str, Any]) -> tuple[bool, str]:
    """(asks the person, what the approval card says) for a Manage Inbox call.

    As on the Inbox page: dismissing named alerts and offers runs (an alert
    stays on the Notifications page), dismissing every offer at once asks,
    and starting the job an offer describes or saving or rejecting a skill
    decide something for the person, so those ask too."""
    params = params if isinstance(params, dict) else {}
    action = _key(params.get('action'))
    if action == 'dismiss_all':
        wanted = _key(params.get('kind')) or 'all'
        if kind_of(wanted) == 'notification':
            return False, ''
        return True, ('Dismisses every alert and offer of help in your Inbox' if wanted in ('all', 'both')
                      else 'Turns down every offer of help in your Inbox')
    if action == 'accept_offer':
        return True, 'Accepts an offer of help: the agent that offered starts doing it in a new chat'
    if action == 'approve_skill_draft':
        return True, 'Saves a skill draft from your Inbox as one of your skills'
    if action == 'reject_skill_draft':
        return True, 'Turns down a skill draft in your Inbox'
    return False, ''  # refused by the tool, no card
