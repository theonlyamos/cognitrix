"""Fixes from the review of temporary swarm workers: limits that hold for every
worker turn (tools, apps, providers, backups), cap states, whole-file result
search, the model menu and the shared fetch cache."""
import json
import time
from types import SimpleNamespace

import pytest


def _tool(name, category='system'):
    return SimpleNamespace(name=name, category=category)


# --- tools, apps and permissions ----------------------------------------------

def test_a_limited_worker_is_offered_only_its_tools_and_named_apps():
    from cognitrix.swarms import tool_sets

    reader = tool_sets.scope(['web'], kind='research', temporary=True, held=[_tool('Webfetch')])
    assert reader.allows('Webfetch')
    assert not reader.allows('Make Artifact') and not reader.allows('Edit')
    # No app named: the generic app tools are not offered either.
    assert not reader.allows('list mcp tools') and not reader.allows('run mcp tool')
    with_app = tool_sets.scope(['web', 'app:notion'], held=[])
    assert with_app.allows('run mcp tool') and with_app.apps == ('notion',)
    assert tool_sets.scope([]).names is None  # no selection: no limit


def test_a_saved_agent_working_for_the_lead_gets_no_more_than_the_lead():
    from cognitrix.swarms import tool_sets

    lead = SimpleNamespace(id='lead', tools=[_tool('Read'), _tool('Bash')],
                           tool_permissions={'Bash': 'ask'}, permission_level='ask')
    agent = SimpleNamespace(id='helper', tools=[_tool('Read'), _tool('Bash'), _tool('Send Email')],
                            tool_permissions={}, permission_level='auto')
    update = tool_sets.under_lead(agent, lead)
    assert [t.name for t in update['tools']] == ['Read', 'Bash']  # the lead has no Send Email
    assert update['tool_permissions'] == {'Bash': 'ask'}  # the lead's stricter setting
    assert update['permission_level'] == 'ask'
    assert tool_sets.under_lead(lead, lead) == {}


async def test_app_tools_reach_only_the_workers_apps(monkeypatch):
    from cognitrix.mcp import registry
    from cognitrix.tools import mcp

    servers = [SimpleNamespace(id='1', name='Notion', key='notion'), SimpleNamespace(id='2', name='Gmail', key='gmail')]

    async def agent_servers(parent):
        return servers

    monkeypatch.setattr(registry, 'agent_servers', agent_servers)
    assert len(await mcp._permitted(SimpleNamespace())) == 2
    token = mcp.allowed_apps.set(('notion',))
    try:
        assert [s.name for s in await mcp._permitted(SimpleNamespace())] == ['Notion']
    finally:
        mcp.allowed_apps.reset(token)


def test_backups_keep_to_the_workers_provider_rules(monkeypatch):
    from cognitrix import app_settings
    from cognitrix.config import settings
    from cognitrix.providers import backup

    from cognitrix.providers import base

    monkeypatch.setattr(base, 'LLM', lambda **kw: SimpleNamespace(response_format=None, **kw))
    monkeypatch.setattr(backup, 'enabled', lambda: True)
    monkeypatch.setattr(backup, '_usable', lambda provider, model='': provider in {'anthropic', 'google'})
    monkeypatch.setattr(backup, 'known_down', lambda llm: False)
    monkeypatch.setattr(backup, 'AUTO_ORDER', ['google', 'anthropic'])
    monkeypatch.setattr(app_settings, 'get', lambda key, default='': '')
    monkeypatch.setattr(type(settings), 'get_default_model', lambda self, provider: {'google': 'gemini-3.6-flash',
                                                                                     'anthropic': 'claude-haiku-5-5'}[provider])
    llm = SimpleNamespace(provider='openai', model='gpt-6.2-sol', temperature=0.2, max_tokens=1000,
                          reasoning_effort=None, response_format=None)
    assert backup.backup_for(llm).provider == 'google'
    token = backup.worker_rules.set({'blocked': ['google'], 'only': []})
    try:
        assert backup.backup_for(llm).provider == 'anthropic'
    finally:
        backup.worker_rules.reset(token)


# --- models and effort ----------------------------------------------------------

def test_a_signed_in_chatgpt_plan_counts_as_usable(monkeypatch):
    from cognitrix.providers import catalog, chatgpt_plan

    monkeypatch.setattr(chatgpt_plan, 'status', lambda: {'signed_in': True})
    assert catalog._signed_in('chatgpt')
    monkeypatch.setattr(chatgpt_plan, 'status', lambda: {'signed_in': False})
    assert not catalog._signed_in('chatgpt') and not catalog._signed_in('openai')


def test_effort_is_held_to_what_the_model_takes(monkeypatch):
    from cognitrix.providers import catalog
    from cognitrix.swarms import service

    notes = {('p', 'two'): SimpleNamespace(efforts=['low', 'medium']),
             ('p', 'none'): SimpleNamespace(efforts=[])}
    monkeypatch.setattr(catalog, 'note_for', lambda provider, model: notes.get((provider, model)))
    assert service.clamp_effort('high', {'provider': 'p', 'model': 'two'}) == 'medium'
    assert service.clamp_effort('low', {'provider': 'p', 'model': 'two'}) == 'low'
    assert service.clamp_effort('high', {'provider': 'p', 'model': 'none'}) == ''
    # No override: the agent's own model decides.
    agent = SimpleNamespace(llm=SimpleNamespace(provider='p', model='two'))
    assert service.clamp_effort('high', None, agent) == 'medium'
    assert service.clamp_effort('bogus', None, agent) == ''


def test_a_reused_result_needs_the_same_whole_job():
    from cognitrix.swarms import service
    from cognitrix.swarms.models import SwarmWorker

    base = dict(swarm_id='s', user_id='u', name='w', brief='Find prices.', agent_id='a')
    key = service._brief_key(SwarmWorker(**base))
    assert key == service._brief_key(SwarmWorker(**base))
    for change in ({'instructions': 'Be brief.'}, {'tools': ['web']}, {'effort': 'high'}, {'max_tokens': 5},
                   {'model': {'provider': 'google', 'model': 'gemini-3.6-flash'}}, {'may_edit': True}):
        assert service._brief_key(SwarmWorker(**base, **change)) != key, change


def test_the_card_tells_a_warning_from_a_stop():
    from cognitrix.swarms import service
    from cognitrix.swarms.models import SwarmWorker

    worker = SwarmWorker(swarm_id='s', user_id='u', name='w', max_tokens=1000)
    live = service._Live(swarm_id='s', user_key='u')
    live.capped['w'] = 1
    shown = service.public_worker(worker, live)
    assert shown['cap_warned'] and not shown['cut_short']
    live.capped['w'] = 2
    assert service.public_worker(worker, live)['cut_short']
    # Kept on the row: still known after a restart.
    worker.capped = 2
    assert service.public_worker(worker)['cut_short']


# --- reading results ------------------------------------------------------------

def test_find_covers_the_whole_result_a_page_at_a_time(tmp_path, monkeypatch):
    from cognitrix.swarms import service

    monkeypatch.setattr(service, 'FIND_CHUNK', 1000)
    path = tmp_path / 'result.md'
    path.write_text(''.join(f'line {i} filler. ' + ('NEEDLE ' if i % 50 == 0 else '') for i in range(2000)))
    found, offset, rounds = 0, 0, 0
    while True:
        part, more = service._find_in_file(str(path), 'needle', offset, around=20, most=3)
        found += part.count('NEEDLE')
        rounds += 1
        if more is None:
            break
        offset = more
    assert found == 40 and rounds > 1


def test_a_section_is_found_anywhere_and_read_in_pages(tmp_path):
    from cognitrix.swarms import service

    path = tmp_path / 'result.md'
    path.write_text('# Start\n' + 'x' * 3_000_000 + '\n## Prices\n' + 'p' * 30_000 + '\n# End\nbye\n')
    at = service._heading_at(str(path), 'prices')
    assert at is not None and at > 3_000_000
    assert service._all_headings(str(path)) == ['Start', 'Prices', 'End']


# --- the shared fetch cache -------------------------------------------------------

class _Page:
    is_redirect = False
    headers: dict = {}

    def __init__(self, text):
        self.text = text

    def raise_for_status(self):
        return None


async def _fetch(url):
    from cognitrix.tools.misc import WebFetch

    return str((await WebFetch.run(url)).content)


async def test_a_page_from_a_private_address_is_never_shared(tmp_path, monkeypatch):
    import requests

    from cognitrix.swarms import fetch_cache
    from cognitrix.tools import misc

    calls = []
    monkeypatch.setattr(requests, 'get', lambda url, **kw: calls.append(url) or _Page('<p>inside</p>'))
    monkeypatch.setattr(misc, 'app_setting', lambda key, default='': 'true'
                        if key == 'COGNITRIX_WEBFETCH_ALLOW_PRIVATE' else default)
    # Allowed by the setting, but not public.
    monkeypatch.setattr('cognitrix.utils.webhooks.check_public_url',
                        lambda url, allow_private=False, **k: None if allow_private else 'private')
    token = fetch_cache.current.set(str(tmp_path))
    try:
        await _fetch('http://10.0.0.5/admin')
        await _fetch('http://10.0.0.5/admin')
    finally:
        fetch_cache.current.reset(token)
    assert len(calls) == 2 and fetch_cache.seen(str(tmp_path)) == []


async def test_a_page_too_long_to_keep_whole_is_not_kept(tmp_path, monkeypatch):
    import requests

    from cognitrix.swarms import fetch_cache

    long = '<p>' + 'word ' * (fetch_cache.MAX_TEXT // 3) + '</p>'
    monkeypatch.setattr(requests, 'get', lambda url, **kw: _Page(long))
    monkeypatch.setattr('cognitrix.utils.webhooks.check_public_url', lambda *a, **k: None)
    token = fetch_cache.current.set(str(tmp_path))
    try:
        await _fetch('https://acme.example/long')
    finally:
        fetch_cache.current.reset(token)
    assert fetch_cache.seen(str(tmp_path)) == []


def test_seen_reads_the_index_and_skips_old_entries(tmp_path, monkeypatch):
    from cognitrix.swarms import fetch_cache

    token = fetch_cache.current.set(str(tmp_path))
    try:
        fetch_cache.put('page', 'https://a.example|False', json.dumps({'text': 'a', 'tail': ''}), title='A')
        fetch_cache.put('search', 'brave|5|seats', 'results')
        fetch_cache.put('page', 'https://a.example|False', json.dumps({'text': 'a2', 'tail': ''}), title='A')
    finally:
        fetch_cache.current.reset(token)
    assert fetch_cache.seen(str(tmp_path)) == ['- page: https://a.example|False (A)', '- search: brave|5|seats']
    later = time.time() + fetch_cache.MAX_AGE + 60
    monkeypatch.setattr(fetch_cache.time, 'time', lambda: later)
    assert fetch_cache.seen(str(tmp_path)) == []


@pytest.mark.parametrize('limit', [1])
def test_seen_stops_at_its_limit(tmp_path, limit):
    from cognitrix.swarms import fetch_cache

    token = fetch_cache.current.set(str(tmp_path))
    try:
        for i in range(3):
            fetch_cache.put('search', f'q{i}', 'r')
    finally:
        fetch_cache.current.reset(token)
    assert fetch_cache.seen(str(tmp_path), limit=limit) == ['- search: q2']
