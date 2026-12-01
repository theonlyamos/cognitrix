"""Chats from ChatGPT, Claude and Gemini exports, and restoring a Cognitrix export."""
import io
import json
import zipfile
from types import SimpleNamespace

import pytest

from cognitrix.sessions import chat_import as ci
from tests.test_session_ownership_routes import _initialize_routes_db

CHATGPT = [{
    'conversation_id': 'c1', 'title': 'Trip plan', 'create_time': 1750000000.0, 'current_node': 'n4',
    'mapping': {
        'root': {'message': None, 'parent': None, 'children': ['n0']},
        'n0': {'parent': 'root', 'children': ['n1'], 'message': {
            'author': {'role': 'system'}, 'content': {'content_type': 'text', 'parts': ['hidden']}}},
        'n1': {'parent': 'n0', 'children': ['n2', 'n3'], 'message': {
            'author': {'role': 'user'}, 'create_time': 1750000001.0,
            'content': {'content_type': 'text', 'parts': ['Plan a trip to Accra']}}},
        'n2': {'parent': 'n1', 'children': [], 'message': {
            'author': {'role': 'assistant'}, 'content': {'content_type': 'text', 'parts': ['An answer I regenerated away']}}},
        'n3': {'parent': 'n1', 'children': ['n4'], 'message': {
            'author': {'role': 'assistant'}, 'content': {'content_type': 'code', 'text': 'search("accra")'}}},
        'n4': {'parent': 'n3', 'children': [], 'message': {
            'author': {'role': 'assistant'}, 'content': {'content_type': 'text', 'parts': ['Three days: ...']}}},
    },
}]

CLAUDE = [{
    'uuid': 'u1', 'name': 'Cover letter', 'created_at': '2026-03-01T10:00:00Z',
    'chat_messages': [
        {'sender': 'human', 'text': 'Write a cover letter', 'created_at': '2026-03-01T10:00:00Z'},
        {'sender': 'assistant', 'text': '', 'content': [{'type': 'text', 'text': 'Dear hiring manager'}]},
    ],
}, {'uuid': 'u2', 'name': 'Empty', 'chat_messages': []}]

GEMINI = [
    {'header': 'Gemini Apps', 'title': 'Prompted What is RSS?', 'time': '2026-05-02T09:00:00.000Z',
     'safeHtmlItem': [{'html': '<p>RSS is a <b>feed</b> format.</p>'}]},
    {'header': 'Gemini Apps', 'title': 'Prompted And Atom?', 'time': '2026-05-02T09:05:00.000Z',
     'safeHtmlItem': [{'html': '<p>Similar &amp; newer.</p>'}]},
    {'header': 'Gemini Apps', 'title': 'Prompted Next day', 'time': '2026-05-03T09:05:00.000Z'},
]


def _zip(name, data):
    out = io.BytesIO()
    with zipfile.ZipFile(out, 'w') as archive:
        archive.writestr(name, json.dumps(data))
        archive.writestr('user.json', '{}')
    return out.getvalue()


def test_chatgpt_follows_the_branch_the_person_saw():
    parsed = ci.parse_export(_zip('conversations.json', CHATGPT))
    assert parsed.source == 'chatgpt'
    (chat,) = parsed.chats
    assert chat.title == 'Trip plan' and chat.key == 'c1'
    assert [(m['role'], m['content']) for m in chat.messages] == [
        ('user', 'Plan a trip to Accra'), ('assistant', 'Three days: ...')]


def test_claude_and_gemini():
    parsed = ci.parse_export(json.dumps(CLAUDE).encode())
    assert parsed.source == 'claude' and len(parsed.chats) == 1
    assert parsed.chats[0].messages[1]['content'] == 'Dear hiring manager'

    parsed = ci.parse_export(_zip('Takeout/My Activity/Gemini Apps/MyActivity.json', GEMINI))
    assert parsed.source == 'gemini' and [c.title for c in parsed.chats] == ['Gemini, 2026-05-02', 'Gemini, 2026-05-03']
    assert [m['content'] for m in parsed.chats[0].messages] == [
        'What is RSS?', 'RSS is a feed format.', 'And Atom?', 'Similar & newer.']


def test_other_files_are_refused_in_words():
    for raw in (b'', b'not json', json.dumps({'a': 1}).encode(), json.dumps([{'x': 1}]).encode(), _zip('notes.txt', 'x')):
        with pytest.raises(ci.ImportFailed):
            ci.parse_export(raw)


@pytest.mark.asyncio
async def test_saved_once_archived_and_owned(tmp_path):
    from cognitrix.api.routes import sessions as routes
    from cognitrix.sessions.base import Session
    from tests.test_session_ownership_routes import _ctx

    await _initialize_routes_db(tmp_path)
    parsed = ci.parse_export(json.dumps(CHATGPT).encode())
    assert await ci.save_chats('user-1', 'agent-1', parsed) == {'chats': 1, 'already_here': 0, 'left_out': 0}
    assert (await ci.save_chats('user-1', 'agent-1', parsed))['already_here'] == 1
    (row,) = await Session.find({'user_id': 'user-1'})
    assert row.imported_from == 'chatgpt' and row.archived is True and row.title == 'Trip plan'
    hits = await routes.search_chats('Accra', _ctx('user-1'))
    assert [h['id'] for h in hits] == [row.id], 'search finds archived imports'
    assert await routes.search_chats('Accra', _ctx('user-2')) == []


def test_cognitrix_export_round_trip():
    export = {
        'cognitrix_export': 1,
        'chats': [
            {'id': 's1', 'title': 'Hello', 'started': 'Mon Nov 30 2026 10:00:00',
             'messages': [{'role': 'user', 'content': 'Hi'}, {'role': 'assistant', 'content': 'Hello', 'name': 'Ada'},
                          {'role': 'tool', 'content': 'x'}]},
            {'id': 's2', 'title': 'A task step', 'task_id': 't1', 'messages': [{'role': 'user', 'content': 'x'}]},
        ],
        'memories': [{'content': 'Likes tea', 'scope': 'global'}],
        'skills': [{'name': 'weekly-report', 'description': 'd', 'body': 'b'}],
    }
    parsed = ci.parse_export(json.dumps(export).encode())
    assert parsed.source == 'cognitrix' and [c.key for c in parsed.chats] == ['s1']
    assert len(parsed.chats[0].messages) == 2 and parsed.chats[0].messages[1]['name'] == 'Ada'
    assert parsed.extras['memories'][0]['content'] == 'Likes tea' and parsed.extras['agents'] == []


def test_google_activity_that_is_not_gemini_is_left_out():
    search = [{'header': 'Search', 'title': 'Searched for train times', 'time': '2026-05-02T10:00:00Z',
               'products': ['Search']}]
    with pytest.raises(ci.ImportFailed):
        ci.parse_export(_zip('Takeout/My Activity/Search/MyActivity.json', search))
    mixed = search + [{'header': 'Gemini Apps', 'title': 'Prompted What is RSS?', 'time': '2026-05-02T11:00:00Z',
                       'products': ['Gemini Apps'], 'safeHtmlItem': [{'html': '<p>A feed format.</p>'}]}]
    parsed = ci.parse_export(json.dumps(mixed).encode())
    assert [m['content'] for m in parsed.chats[0].messages] == ['What is RSS?', 'A feed format.']


@pytest.mark.asyncio
async def test_putting_a_backup_back_keeps_chats_once_and_with_their_agent(tmp_path, monkeypatch):
    from cognitrix.agents import access
    from cognitrix.sessions.base import Session
    from tests.test_session_ownership_routes import _owned_session

    await _initialize_routes_db(tmp_path)
    here = await _owned_session('user-1', 'writer-1', chat=[{'role': 'user', 'type': 'text', 'content': 'Draft it'}])

    async def visible(user_id):
        return [SimpleNamespace(id='writer-1', name='Writer'), SimpleNamespace(id='coder-9', name='Coder')]

    monkeypatch.setattr(access, 'visible_agents', visible)
    export = {'cognitrix_export': 1, 'agents': [{'id': 'writer-1', 'name': 'Writer'}, {'id': 'old-coder', 'name': 'coder'}],
              'chats': [
                  {'id': str(here.id), 'agent_id': 'writer-1', 'messages': [{'role': 'user', 'content': 'Draft it'}]},
                  {'id': 'gone-1', 'agent_id': 'old-coder', 'messages': [{'role': 'user', 'content': 'Fix the bug'}]},
                  {'id': 'gone-2', 'agent_id': 'nobody', 'messages': [{'role': 'user', 'content': 'Hello'}]}]}
    parsed = ci.parse_export(json.dumps(export).encode())
    agents = await ci.agent_map('user-1', parsed.extras['agents'])
    assert agents == {'writer-1': 'writer-1', 'old-coder': 'coder-9'}
    counts = await ci.save_chats('user-1', 'main-1', parsed, agents=agents, show=True)
    assert counts == {'chats': 2, 'already_here': 1, 'left_out': 0}
    rows = {r.imported_key: r.agent_id for r in await Session.find({'user_id': 'user-1'}) if r.imported_key}
    assert rows == {'cognitrix:gone-1': 'coder-9', 'cognitrix:gone-2': 'main-1'}
