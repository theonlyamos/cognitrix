"""Bring chats in from another assistant, or back from a Cognitrix export.

Reads the file each product hands out when someone asks for their data:

* ChatGPT: the export zip (or its ``conversations.json``), where every
  conversation is a tree of messages; the branch that ends at
  ``current_node`` is the one the person saw last.
* Claude: the export zip (or its ``conversations.json``), a list of
  conversations with ``chat_messages``.
* Gemini: Google Takeout's ``MyActivity.json`` for Gemini Apps. Takeout keeps
  one record per prompt, not whole conversations, so the prompts of one day
  become one chat.
* Cognitrix: the file from Settings, Account, Download my data. Its chats,
  memories, skills and agents are put back (agents and skills only when
  none with that name exists; keys are never in an export).

Imported chats are ordinary chats of the person, marked with where they came
from. They arrive archived unless asked otherwise, so a few thousand old
conversations don't bury the chat list; search finds them either way. The
nightly chat review reads them like any finished chat, and whatever it
learns from one is only ever proposed for the person to approve.
"""
from __future__ import annotations

import html
import io
import json
import logging
import re
import zipfile
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

logger = logging.getLogger('cognitrix.log')

MAX_FILE_BYTES = 300 * 1024 * 1024
MAX_JSON_BYTES = 600 * 1024 * 1024
MAX_CHATS = 20_000
MAX_MESSAGE_CHARS = 60_000
MAX_MESSAGES = 2_000
SOURCES = {'chatgpt': 'ChatGPT', 'claude': 'Claude', 'gemini': 'Gemini', 'cognitrix': 'Cognitrix'}


class ImportFailed(ValueError):
    """The file can't be imported; the message is safe to show."""


@dataclass
class ImportedChat:
    key: str
    title: str
    messages: list[dict[str, Any]]
    started: datetime | None = None
    agent_id: str = ''
    """A Cognitrix export says which agent the chat was with."""


@dataclass
class Parsed:
    source: str
    chats: list[ImportedChat] = field(default_factory=list)
    extras: dict[str, Any] = field(default_factory=dict)
    """A Cognitrix export's memories, skills and agents."""


# ------------------------------------------------------------------- reading

def _when(value: Any) -> datetime | None:
    if isinstance(value, int | float) and value > 0:
        try:
            return datetime.fromtimestamp(float(value), UTC)
        except (OverflowError, OSError, ValueError):
            return None
    if isinstance(value, str) and value.strip():
        text = value.strip().replace('Z', '+00:00')
        for attempt in (text, text.replace(' UTC', '+00:00')):
            try:
                stamp = datetime.fromisoformat(attempt)
                return stamp if stamp.tzinfo else stamp.replace(tzinfo=UTC)
            except ValueError:
                continue
        for fmt in ('%a %b %d %Y %H:%M:%S', '%Y-%m-%d %H:%M:%S'):
            try:
                return datetime.strptime(text, fmt).replace(tzinfo=UTC)
            except ValueError:
                continue
    return None


def _message(role: str, text: str, stamp: datetime | None = None) -> dict[str, Any] | None:
    text = str(text or '').strip()
    if not text:
        return None
    entry: dict[str, Any] = {'role': role, 'type': 'text', 'content': text[:MAX_MESSAGE_CHARS]}
    if stamp is not None:
        entry['timestamp'] = stamp.strftime('%Y-%m-%dT%H:%M:%SZ')
    return entry


def _chatgpt_text(content: Any) -> str:
    if not isinstance(content, dict):
        return ''
    kind = content.get('content_type')
    if kind in ('text', 'multimodal_text'):
        parts = []
        for part in content.get('parts') or []:
            if isinstance(part, str):
                parts.append(part)
            elif isinstance(part, dict) and isinstance(part.get('text'), str):
                parts.append(part['text'])
        return '\n'.join(p for p in parts if p.strip())
    if kind == 'code' and isinstance(content.get('text'), str):
        return ''  # the model's own tool call, not something said
    return ''


def parse_chatgpt(data: list[Any]) -> list[ImportedChat]:
    chats: list[ImportedChat] = []
    for conversation in data:
        if not isinstance(conversation, dict) or not isinstance(conversation.get('mapping'), dict):
            continue
        mapping = conversation['mapping']
        node_id = conversation.get('current_node')
        if node_id not in mapping:
            # No marker: take the newest leaf.
            leaves = [k for k, v in mapping.items() if isinstance(v, dict) and not v.get('children')]
            node_id = max(leaves, key=lambda k: ((mapping[k].get('message') or {}).get('create_time') or 0),
                          default=None)
        path: list[dict[str, Any]] = []
        seen: set[str] = set()
        while node_id and node_id in mapping and node_id not in seen:
            seen.add(node_id)
            node = mapping[node_id]
            if isinstance(node, dict) and isinstance(node.get('message'), dict):
                path.append(node['message'])
            node_id = node.get('parent') if isinstance(node, dict) else None
        messages: list[dict[str, Any]] = []
        for raw in reversed(path):
            role = str((raw.get('author') or {}).get('role') or '')
            if role not in ('user', 'assistant'):
                continue
            if (raw.get('metadata') or {}).get('is_visually_hidden_from_conversation'):
                continue
            entry = _message(role, _chatgpt_text(raw.get('content')), _when(raw.get('create_time')))
            if entry is None:
                continue
            if messages and messages[-1]['role'] == role == 'assistant':
                messages[-1]['content'] = (messages[-1]['content'] + '\n\n' + entry['content'])[:MAX_MESSAGE_CHARS]
            else:
                messages.append(entry)
        if messages:
            key = str(conversation.get('conversation_id') or conversation.get('id') or '')
            chats.append(ImportedChat(key, str(conversation.get('title') or '').strip(), messages[:MAX_MESSAGES],
                                      _when(conversation.get('create_time'))))
    return chats


def parse_claude(data: list[Any]) -> list[ImportedChat]:
    chats: list[ImportedChat] = []
    for conversation in data:
        if not isinstance(conversation, dict) or not isinstance(conversation.get('chat_messages'), list):
            continue
        messages: list[dict[str, Any]] = []
        for raw in conversation['chat_messages']:
            if not isinstance(raw, dict):
                continue
            role = {'human': 'user', 'assistant': 'assistant'}.get(str(raw.get('sender') or ''))
            if role is None:
                continue
            text = raw.get('text') if isinstance(raw.get('text'), str) else ''
            if not text.strip() and isinstance(raw.get('content'), list):
                text = '\n'.join(str(part.get('text') or '') for part in raw['content']
                                 if isinstance(part, dict) and part.get('type') == 'text')
            entry = _message(role, text, _when(raw.get('created_at')))
            if entry is not None:
                messages.append(entry)
        if messages:
            chats.append(ImportedChat(str(conversation.get('uuid') or ''), str(conversation.get('name') or '').strip(),
                                      messages[:MAX_MESSAGES], _when(conversation.get('created_at'))))
    return chats


_TAGS = re.compile(r'<(br|/p|/div|/li|/h\d)\s*/?>', re.I)


def _plain(markup: str) -> str:
    text = _TAGS.sub('\n', str(markup or ''))
    text = re.sub(r'<[^>]+>', '', text)
    return re.sub(r'\n{3,}', '\n\n', html.unescape(text)).strip()


def is_gemini(record: Any) -> bool:
    """A Google "My Activity" record that is a Gemini conversation. The same
    file layout holds Search, YouTube and every other Google product."""
    if not isinstance(record, dict):
        return False
    products = record.get('products') if isinstance(record.get('products'), list) else []
    marks = ' '.join(str(x) for x in [record.get('header'), *products]).lower()
    return 'gemini' in marks or 'bard' in marks


def parse_gemini(data: list[Any]) -> list[ImportedChat]:
    days: dict[str, list[tuple[datetime, str, str]]] = {}
    for record in data:
        if not is_gemini(record):
            continue
        title = str(record.get('title') or '')
        stamp = _when(record.get('time'))
        if stamp is None or not title:
            continue
        prompt = re.sub(r'^(Prompted|Asked|Said)\s+', '', title).strip()
        answer = '\n\n'.join(_plain(item.get('html')) for item in record.get('safeHtmlItem') or []
                             if isinstance(item, dict) and item.get('html'))
        if prompt:
            days.setdefault(stamp.strftime('%Y-%m-%d'), []).append((stamp, prompt, answer))
    chats: list[ImportedChat] = []
    for day, rows in sorted(days.items()):
        rows.sort(key=lambda row: row[0])
        messages: list[dict[str, Any]] = []
        for stamp, prompt, answer in rows:
            for entry in (_message('user', prompt, stamp), _message('assistant', answer, stamp)):
                if entry is not None:
                    messages.append(entry)
        if messages:
            chats.append(ImportedChat(day, f'Gemini, {day}', messages[:MAX_MESSAGES], rows[0][0]))
    return chats


def parse_cognitrix(data: dict[str, Any]) -> Parsed:
    chats: list[ImportedChat] = []
    for chat in data.get('chats') or []:
        if not isinstance(chat, dict) or chat.get('task_id'):
            continue
        messages = []
        for raw in chat.get('messages') or []:
            if not isinstance(raw, dict):
                continue
            role = str(raw.get('role') or '').lower()
            if role not in ('user', 'assistant'):
                continue
            entry = _message(role, raw.get('content') if isinstance(raw.get('content'), str) else '')
            if entry is None:
                continue
            for key in ('name', 'timestamp'):
                if isinstance(raw.get(key), str) and raw[key]:
                    entry[key] = raw[key][:200]
            messages.append(entry)
        if messages:
            chats.append(ImportedChat(str(chat.get('id') or ''), str(chat.get('title') or '').strip(),
                                      messages[:MAX_MESSAGES], _when(chat.get('started')),
                                      agent_id=str(chat.get('agent_id') or '')))
    extras = {key: [row for row in data.get(key) or [] if isinstance(row, dict)]
              for key in ('memories', 'skills', 'agents')}
    return Parsed('cognitrix', chats, extras)


def _load_json(raw: bytes) -> Any:
    if len(raw) > MAX_JSON_BYTES:
        raise ImportFailed('That export is too large to read here.')
    try:
        return json.loads(raw.decode('utf-8-sig'))
    except (ValueError, UnicodeDecodeError):
        raise ImportFailed("That file isn't a readable export.") from None


def _from_zip(raw: bytes) -> Any:
    try:
        archive = zipfile.ZipFile(io.BytesIO(raw))
    except zipfile.BadZipFile:
        raise ImportFailed("That file isn't a readable export.") from None
    with archive:
        names = [info for info in archive.infolist() if not info.is_dir()]
        wanted = (
            [i for i in names if i.filename.rsplit('/', 1)[-1] == 'conversations.json']
            or [i for i in names if i.filename.rsplit('/', 1)[-1] == 'MyActivity.json' and 'gemini' in i.filename.lower()]
            or [i for i in names if i.filename.rsplit('/', 1)[-1] == 'MyActivity.json']
            or [i for i in names if i.filename.lower().endswith('.json') and 'cognitrix-export' in i.filename.lower()]
        )
        if not wanted:
            raise ImportFailed('No conversations were found in that zip. Upload the export exactly as it was sent to you.')
        info = wanted[0]
        if info.file_size > MAX_JSON_BYTES:
            raise ImportFailed('That export is too large to read here.')
        return _load_json(archive.read(info))


def parse_export(raw: bytes) -> Parsed:
    """Work out whose export this is and read its chats."""
    if not raw:
        raise ImportFailed('That file is empty.')
    if len(raw) > MAX_FILE_BYTES:
        raise ImportFailed('That file is too large (at most 300 MB).')
    data = _from_zip(raw) if raw[:2] == b'PK' else _load_json(raw)
    if isinstance(data, dict) and data.get('cognitrix_export'):
        return parse_cognitrix(data)
    if isinstance(data, dict) and isinstance(data.get('conversations'), list):
        data = data['conversations']
    if not isinstance(data, list):
        raise ImportFailed("That file isn't an export from ChatGPT, Claude, Gemini or Cognitrix.")
    first = next((row for row in data if isinstance(row, dict)), None)
    if first is None:
        return Parsed('chatgpt', [])
    if 'mapping' in first:
        return Parsed('chatgpt', parse_chatgpt(data))
    if 'chat_messages' in first:
        return Parsed('claude', parse_claude(data))
    if 'safeHtmlItem' in first or ('header' in first and 'time' in first):
        if not any(is_gemini(row) for row in data):
            raise ImportFailed("That Google export has no Gemini conversations in it. In Google Takeout, "
                               "choose My Activity, then Gemini Apps.")
        return Parsed('gemini', parse_gemini(data))
    raise ImportFailed("That file isn't an export from ChatGPT, Claude, Gemini or Cognitrix.")


# -------------------------------------------------------------------- saving

async def _existing_keys(user_id: str) -> set[str]:
    """Chats already here: by what they were imported as, and (for putting a
    Cognitrix export back into the account it came from) by their own id."""
    from cognitrix.sessions.base import Session

    keys: set[str] = set()
    for row in await Session.find({'user_id': user_id}) or []:
        key = getattr(row, 'imported_key', None)
        if key:
            keys.add(str(key))
        keys.add(f'cognitrix:{row.id}')
    return keys


async def agent_map(user_id: str, exported: list[dict[str, Any]]) -> dict[str, str]:
    """Exported agent id -> the agent here that chat belongs to: the same
    agent when it is still in this account, else the one with its name
    (restored a moment ago, or already here)."""
    from cognitrix.agents import access as agent_access

    mine = await agent_access.visible_agents(user_id)
    by_id = {str(agent.id): str(agent.id) for agent in mine}
    by_name = {str(agent.name).strip().lower(): str(agent.id) for agent in mine}
    out: dict[str, str] = {}
    for data in exported:
        old = str(data.get('id') or data.get('_id') or '')
        if not old:
            continue
        found = by_id.get(old) or by_name.get(str(data.get('name') or '').strip().lower())
        if found:
            out[old] = found
    return out


async def save_chats(user_id: str, agent_id: str, parsed: Parsed, *, show: bool = False,
                     agents: dict[str, str] | None = None) -> dict[str, int]:
    """Store parsed chats as the person's own. A chat imported before (or, for a
    Cognitrix export, still here) is skipped. ``agents`` says which agent each
    exported agent's chats go to; the rest go to ``agent_id``."""
    from cognitrix.session_ownership import claim_new
    from cognitrix.sessions.base import Session

    have = await _existing_keys(user_id)
    added = skipped = 0
    for chat in parsed.chats[:MAX_CHATS]:
        key = f'{parsed.source}:{chat.key}' if chat.key else ''
        if key and key in have:
            skipped += 1
            continue
        if parsed.source == 'cognitrix' and chat.key:
            # Still here under its own id (an older chat may not carry its owner).
            try:
                if await Session.get(chat.key) is not None:
                    skipped += 1
                    continue
            except Exception:
                pass
        stamp = chat.started or datetime.now(UTC)
        stamp_utc = stamp.astimezone(UTC).replace(tzinfo=None) if stamp.tzinfo else stamp
        owner_agent = (agents or {}).get(chat.agent_id) or agent_id
        session = Session(
            agent_id=owner_agent, user_id=user_id, chat=chat.messages,
            title=(chat.title or '')[:200] or None,
            datetime=stamp_utc.strftime('%a %b %d %Y %H:%M:%S'),
            updated_at=stamp_utc,
            imported_from=parsed.source, imported_key=key or None,
            archived=None if show else True,
        )
        await session.save()
        try:
            await claim_new(str(session.id), user_id, owner_agent)
        except Exception:
            await Session.delete_many({'id': str(session.id)})
            raise
        if key:
            have.add(key)
        added += 1
    return {'chats': added, 'already_here': skipped, 'left_out': max(0, len(parsed.chats) - MAX_CHATS)}


async def restore_extras(user: Any, user_id: str, extras: dict[str, Any]) -> dict[str, int]:
    """Put back a Cognitrix export's memories, skills and agents."""
    counts = {'memories': 0, 'skills': 0, 'agents': 0}
    try:
        from cognitrix.memory import saved

        for row in extras.get('memories') or []:
            if row.get('scope') not in (None, '', 'global') or row.get('pending'):
                continue  # agent and project notes point at ids that may not exist here
            try:
                _row, created = await saved.add(user_id, row.get('content'), source='import',
                                                kind=str(row.get('kind') or ''), pinned=bool(row.get('pinned')),
                                                by='user')
            except Exception:
                continue
            counts['memories'] += 1 if created else 0
    except Exception:
        logger.exception('Restore: memories failed')
    try:
        from cognitrix.skills import personal

        for row in extras.get('skills') or []:
            name = str(row.get('name') or '').strip()
            if not name or not str(row.get('body') or '').strip() or await personal.name_taken(user_id, name):
                continue
            try:
                await personal.create(user_id, name, str(row.get('description') or ''), str(row['body']),
                                      author='Restored')
                counts['skills'] += 1
            except Exception:
                logger.debug('Restore: skill %s skipped', name, exc_info=True)
    except Exception:
        logger.exception('Restore: skills failed')
    try:
        counts['agents'] = await _restore_agents(user_id, extras.get('agents') or [])
    except Exception:
        logger.exception('Restore: agents failed')
    return counts


_AGENT_FIELDS = ('name', 'description', 'system_prompt', 'avatar', 'permission_level', 'tool_permissions',
                 'can_request_folders', 'can_request_access', 'run_in_sandbox')


async def _restore_agents(user_id: str, agents: list[dict[str, Any]]) -> int:
    from cognitrix.agents import access as agent_access
    from cognitrix.agents.base import Agent
    from cognitrix.providers.base import LLM
    from cognitrix.tools.base import ToolManager

    names = {str(agent.name).strip().lower() for agent in await agent_access.visible_agents(user_id)}
    made = 0
    for data in agents:
        name = str(data.get('name') or '').strip()
        llm_data = data.get('llm') if isinstance(data.get('llm'), dict) else {}
        if not name or name.lower() in names or not llm_data.get('provider'):
            continue
        try:
            llm = LLM(provider=str(llm_data['provider']), model=str(llm_data.get('model') or ''),
                      **{k: llm_data[k] for k in ('temperature', 'max_tokens', 'reasoning_effort', 'harness_mode',
                                                  'backup_provider', 'backup_model')
                         if llm_data.get(k) not in (None, '')})
            tools = []
            for tool in data.get('tools') or []:
                tool_name = tool.get('name') if isinstance(tool, dict) else tool
                found = ToolManager.get_by_name(str(tool_name)) if tool_name else None
                if found is not None:
                    tools.append(found)
            fields = {key: data[key] for key in _AGENT_FIELDS if data.get(key) is not None}
            agent = Agent(llm=llm, tools=tools, **fields)
            agent.owner_id = user_id
            agent.shared_with = {}
            await agent.save()
        except Exception:
            logger.debug('Restore: agent %s skipped', name, exc_info=True)
            continue
        names.add(name.lower())
        made += 1
    return made
