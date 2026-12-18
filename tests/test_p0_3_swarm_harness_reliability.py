"""P0-3 regressions: swarm silent failures, CLI Read file permissions & blank errors,
and swarm_runs status / capped=1 visibility."""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from cognitrix.common import folders as folder_paths
from cognitrix.errors import ProviderExecutionError
from cognitrix.providers import harness, harness_rpc, harness_tools
from cognitrix.sessions import agent_chats
from cognitrix.sessions.base import Session
from cognitrix.swarms import service as swarm_service
from cognitrix.swarms.models import SwarmRun, SwarmWorker
from cognitrix.tools.utils import ToolExecutionContext, reset_execution_context, set_execution_context
from cognitrix.utils.llm_response import LLMResponse


@pytest.fixture(autouse=True)
def _isolated_workdir(tmp_path, monkeypatch):
    from cognitrix.config import settings

    data_dir = tmp_path / 'data'
    data_dir.mkdir(exist_ok=True)
    monkeypatch.setattr(settings, 'workdir', data_dir)
    yield data_dir


@pytest.fixture
async def swarm_db(tmp_path, _isolated_workdir):
    from odbms import DBMS

    from cognitrix.config import _ensure_schema

    await DBMS.initialize_async('sqlite', database=str(tmp_path / 'p0_3_swarms.db'))
    await _ensure_schema()
    yield tmp_path
    for live in list(swarm_service._LIVE.values()):
        if live.watchdog is not None:
            live.watchdog.cancel()
    swarm_service._LIVE.clear()
    set_execution_context(ToolExecutionContext())


# ---------------------------------------------------------------------------
# 1. Read file PascalCase path extraction & dynamic repo/worktree scoping
# ---------------------------------------------------------------------------

def test_acp_permission_call_pascal_case_and_json_string_raw_input():
    name, shown, own = harness_rpc.acp_permission_call({
        'toolCall': {
            'kind': 'read',
            'title': 'read_file',
            'rawInput': {'Path': '/repo/.worktrees/w1/app.py'},
        },
    })
    assert (name, own) == ('Read', False)
    assert shown == {'paths': ['/repo/.worktrees/w1/app.py']}

    name, shown, own = harness_rpc.acp_permission_call({
        'toolCall': {
            'kind': 'other',
            'name': 'view_file',
            'rawInput': '{"AbsolutePath": "/repo/.worktrees/w1/main.py", "Paths": ["/repo/b.py"]}',
        },
    })
    assert (name, own) == ('Read', False)
    assert shown == {'paths': ['/repo/.worktrees/w1/main.py', '/repo/b.py']}

    name, shown, own = harness_rpc.acp_permission_call({
        'toolCall': {
            'kind': 'search',
            'title': 'grep_search',
            'rawInput': {'SearchPath': '/repo/.worktrees/w1'},
        },
    })
    assert (name, own) == ('Grep', False)
    assert shown == {'paths': ['/repo/.worktrees/w1']}

    name, shown, own = harness_rpc.acp_permission_call({
        'toolCall': {
            'kind': 'edit',
            'title': 'edit_file',
            'rawInput': {'TargetFile': '/repo/.worktrees/w1/out.py'},
        },
    })
    assert (name, own) == ('Write', False)
    assert shown == {'file_path': '/repo/.worktrees/w1/out.py'}


def test_cli_read_targets_handles_pascal_case_keys():
    from cognitrix.agents.base import cli_read_targets

    targets, named = cli_read_targets({
        'Path': '/repo/.worktrees/w1/a.py',
        'TargetFile': '/repo/.worktrees/w1/b.py',
        'Paths': ['/repo/c.py', {'Path': '/repo/d.py'}],
    })
    assert named is True
    assert targets == [
        '/repo/.worktrees/w1/a.py',
        '/repo/.worktrees/w1/b.py',
        '/repo/c.py',
        '/repo/d.py',
    ]


@pytest.mark.asyncio
async def test_full_approver_authorizes_mid_turn_open_project_repo_and_blocks_other_chats(tmp_path, _isolated_workdir):
    from cognitrix.projects import repos

    work = tmp_path / 'work'
    worktree = work / '.worktrees' / 'feature-a'
    worktree.mkdir(parents=True)
    (worktree / 'ok.py').write_text('x = 1\n', encoding='utf-8')

    project = SimpleNamespace(id='proj-1', user_id='u-1', repos=[{'repo': 'octo/app'}])
    proj_root = repos.project_root('proj-1')
    own_tree = proj_root / repos.work_key('chat-1') / 'octo__app'
    other_tree = proj_root / repos.work_key('chat-2') / 'octo__app'
    clone_tree = proj_root / '_clones' / 'octo__app'
    for tree in (other_tree, clone_tree):
        tree.mkdir(parents=True)
        (tree / '.git').write_text('gitdir: ../_clones/octo__app\n', encoding='utf-8')
    (other_tree / 'secret.py').write_text('s = 1\n', encoding='utf-8')
    (clone_tree / 'clone.py').write_text('c = 1\n', encoding='utf-8')

    sess = Session(id='chat-1', agent_id='a1', user_id='u-1')
    base_folder = folder_paths.Folder(str(work), folder_paths.WRITE, 'work', primary=True)
    ctx = ToolExecutionContext(user_id='u-1', session_id='chat-1', agent_id='a1')
    live_fn = sess._live_turn_folders_fn([base_folder], (), ctx, project)

    def _extra_roots():
        live = live_fn()
        return [f.root for f in live], [f.root for f in live if f.writable]

    approve = harness.full_approver(str(work), [work], [work], extra_roots=_extra_roots)

    # .worktrees/ inside the workspace is allowed.
    ok, why = await approve('Read', {'paths': [str(worktree / 'ok.py')]})
    assert ok is True and why == ''

    # Before Open Project Repo creates own_tree, reading it is denied.
    ok, _ = await approve('Read', {'paths': [str(own_tree / 'main.py')]})
    assert ok is False

    # Simulate Open Project Repo creating own_tree mid-turn.
    own_tree.mkdir(parents=True)
    (own_tree / '.git').write_text('gitdir: ../_clones/octo__app\n', encoding='utf-8')
    (own_tree / 'main.py').write_text('print(1)\n', encoding='utf-8')
    ok, why = await approve('Read', {'paths': [str(own_tree / 'main.py')]})
    assert ok is True and why == ''
    ok, why = await approve('Write', {'file_path': str(own_tree / 'main.py')})
    assert ok is True and why == ''

    # Unrelated chat checkouts and _clones/ remain strictly denied.
    ok, _ = await approve('Read', {'paths': [str(other_tree / 'secret.py')]})
    assert ok is False
    ok, _ = await approve('Read', {'paths': [str(clone_tree / 'clone.py')]})
    assert ok is False

    # Symlink escape outside workspace into protected /etc is denied.
    link = work / 'escape'
    link.symlink_to(Path('/etc/hosts'))
    ok, _ = await approve('Read', {'paths': [str(link)]})
    assert ok is False


def test_swarm_worker_can_read_lead_project_repo_checkout_read_only(tmp_path, _isolated_workdir):
    from cognitrix.projects import repos

    work = tmp_path / 'work'
    work.mkdir()
    project = SimpleNamespace(id='proj-1', user_id='u-1', repos=[{'repo': 'octo/app'}])
    proj_root = repos.project_root('proj-1')
    lead_tree = proj_root / repos.work_key('lead-chat') / 'octo__app'
    worker_tree = proj_root / repos.work_key('worker-chat') / 'octo__app'
    other_tree = proj_root / repos.work_key('other-chat') / 'octo__app'
    for tree in (lead_tree, worker_tree, other_tree):
        tree.mkdir(parents=True)
        (tree / '.git').write_text('gitdir: ../_clones/octo__app\n', encoding='utf-8')
        (tree / 'f.py').write_text('ok\n', encoding='utf-8')

    worker_sess = Session(
        id='worker-chat',
        agent_id='a1',
        user_id='u-1',
        started_by={'via': 'swarm', 'session_id': 'lead-chat', 'swarm_id': 'sw-1', 'worker': 'w1'},
    )
    base_folder = folder_paths.Folder(str(work), folder_paths.WRITE, 'work', primary=True)
    ctx = ToolExecutionContext(
        user_id='u-1',
        session_id='worker-chat',
        agent_id='a1',
        folders=(base_folder,),
        lead_session_id=worker_sess._swarm_lead_session_id(),
    )
    live = worker_sess._live_turn_folders_fn([base_folder], (), ctx, project)()
    by_path = {str(f.root): f for f in live}

    assert str(worker_tree) in by_path and by_path[str(worker_tree)].writable is True
    assert str(lead_tree) in by_path and by_path[str(lead_tree)].writable is False
    assert str(other_tree) not in by_path

    # Same boundaries hold through folders.with_repo_folders() for built-in Read/Write tools.
    token = set_execution_context(ctx)
    try:
        resolved_folders = folder_paths.with_repo_folders((base_folder,), project=project)
        resolved_by_path = {str(f.root): f for f in resolved_folders}
        assert str(lead_tree) in resolved_by_path and resolved_by_path[str(lead_tree)].writable is False
        assert str(worker_tree) in resolved_by_path and resolved_by_path[str(worker_tree)].writable is True
        assert str(other_tree) not in resolved_by_path
    finally:
        reset_execution_context(token)


# ---------------------------------------------------------------------------
# 2. Blank tool error prevention (ACP, harness_tools, one-shot agy, Session)
# ---------------------------------------------------------------------------

def test_harness_tools_result_text_extracts_error_fields_and_empty_dict():
    assert harness_tools.result_text({'error': 'permission check failed'}) == 'permission check failed'
    assert harness_tools.result_text({'stderr': 'ENOENT: no such file'}) == 'ENOENT: no such file'
    assert harness_tools.result_text({'message': 'blocked'}) == 'blocked'
    assert harness_tools.result_text({}) == ''


@pytest.mark.asyncio
async def test_acp_card_preserves_denial_reason_and_never_emits_blank_error():
    got: list = []

    async def deny(name, params):
        return False, "That is outside this chat's folders."

    turn = harness_rpc.AcpTurn(
        key='antigravity-cli', label='Antigravity CLI', emit=got.extend, approve=deny, event_type=harness.Event,
    )
    ans = await turn.on_request('session/request_permission', {
        'toolCall': {'toolCallId': 'r1', 'kind': 'read', 'rawInput': {'Path': '/nope/secret.txt'}},
        'options': [{'optionId': 'n', 'kind': 'reject_once'}],
    })
    assert ans['outcome']['optionId'] == 'n'

    def update(**u):
        turn.on_notification('session/update', {'sessionId': 'S', 'update': u})

    # Denied call fails with empty body -> carries denial reason.
    update(sessionUpdate='tool_call', toolCallId='r1', kind='read', status='pending',
           rawInput={'Path': '/nope/secret.txt'})
    update(sessionUpdate='tool_call_update', toolCallId='r1', status='failed')

    # Denied call fails with agy's terse message -> appends Cognitrix denial reason.
    await turn.on_request('session/request_permission', {
        'toolCall': {'toolCallId': 'r1b', 'kind': 'read', 'rawInput': {'Path': '/nope/b.txt'}},
        'options': [{'optionId': 'n', 'kind': 'reject_once'}],
    })
    update(sessionUpdate='tool_call', toolCallId='r1b', kind='read', status='pending',
           rawInput={'Path': '/nope/b.txt'})
    update(sessionUpdate='tool_call_update', toolCallId='r1b', status='failed',
           content=[{'type': 'content', 'content': {'type': 'text', 'text': 'permission check failed'}}])

    # Sibling read cancelled with empty body -> concrete fallback referencing denial.
    update(sessionUpdate='tool_call', toolCallId='r2', kind='read', status='pending',
           rawInput={'Path': '/repo/a.py'})
    update(sessionUpdate='tool_call_update', toolCallId='r2', status='failed')

    err_cards = {e.tool['id']: e.tool['result'] for e in got if e.tool and e.tool['status'] == 'error'}
    assert "outside this chat's folders" in err_cards['r1']
    assert 'permission check failed' in err_cards['r1b'] and "outside this chat's folders" in err_cards['r1b']
    assert err_cards['r2'].startswith('Cancelled after permission denial:')


def test_antigravity_oneshot_tool_error_never_blank():
    ev_str = harness.parse_line('antigravity-cli', json.dumps({
        'event': 'step_update',
        'step_update': {
            'step_type': 'tool',
            'state': 'DONE',
            'step_id': 's1',
            'tool_info': {'name': 'read_file', 'parameters': {'Path': '/x'}, 'error': 'permission check failed'},
        },
    }))
    assert ev_str[-1].tool['status'] == 'error'
    assert ev_str[-1].tool['result'] == 'permission check failed'

    ev_empty = harness.parse_line('antigravity-cli', json.dumps({
        'event': 'step_update',
        'step_update': {
            'step_type': 'tool',
            'state': 'ERROR',
            'step_id': 's2',
            'tool_info': {'name': 'read_file', 'parameters': {'Path': '/x'}},
        },
    }))
    assert ev_empty[-1].tool['status'] == 'error'
    assert ev_empty[-1].tool['result'].strip() != ''


@pytest.mark.asyncio
async def test_cli_tool_cards_fills_blank_error_result():
    emitted: list[dict] = []

    async def output(payload):
        emitted.append(payload)

    sess = Session(id='s-cards', agent_id='a1', user_id='u1')
    agent = SimpleNamespace(name='Coder')
    ran = [False]
    show = sess._cli_tool_cards(agent, 'web', output, True, cli_tools_ran=ran)
    await show({'id': 'c1', 'name': 'Read file', 'params': {'Path': '/a'}, 'status': 'started', 'result': ''})
    await show({'id': 'c1', 'name': 'Read file', 'params': {'Path': '/a'}, 'status': 'error', 'result': ''})

    assert ran[0] is True
    assert emitted[-1]['status'] == 'error'
    assert emitted[-1]['result'].strip() != ''
    tool_entry = [m for m in sess.chat if m.get('role') == 'tool'][-1]
    assert tool_entry['outcome']['status'] == 'error'
    assert tool_entry['outcome']['text'].strip() != ''
    assert tool_entry['content'].strip() != ''


# ---------------------------------------------------------------------------
# 3. ACP empty-reply recovery & concrete error surfacing
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_acp_turn_recovers_once_after_permission_denial_empty_exit():
    got: list = []
    prompts_seen: list[list[dict]] = []

    async def deny(name, params):
        return False, "That is outside this chat's folders."

    turn = harness_rpc.AcpTurn(
        key='antigravity-cli', label='Antigravity CLI', emit=got.extend, approve=deny, event_type=harness.Event,
    )

    class FakePeer:
        closed = False

        async def request(self, method, params, timeout=None):
            if method == 'initialize':
                return {'agentCapabilities': {}}
            if method == 'session/new':
                return {'sessionId': 'S1'}
            if method == 'session/prompt':
                prompts_seen.append(params['prompt'])
                if len(prompts_seen) == 1:
                    await turn.on_request('session/request_permission', {
                        'toolCall': {'toolCallId': 'r1', 'kind': 'read', 'rawInput': {'Path': '/bad/file.py'}},
                        'options': [{'optionId': 'n', 'kind': 'reject_once'}],
                    })
                    turn.on_notification('session/update', {'sessionId': 'S1', 'update': {
                        'sessionUpdate': 'tool_call_update', 'toolCallId': 'r1', 'kind': 'read', 'status': 'failed',
                    }})
                    return {'stopReason': 'cancelled'}
                turn.on_notification('session/update', {'sessionId': 'S1', 'update': {
                    'sessionUpdate': 'agent_message_chunk',
                    'content': {'type': 'text', 'text': 'Summary: recovered after blocked read.'},
                }})
                return {'stopReason': 'end_turn'}
            return {}

    await turn.run(FakePeer(), cwd='/tmp', extra_dirs=[], model='', resume=None,
                   text='check repo', full_text='check repo', mcp_servers=[])
    assert len(prompts_seen) == 2
    assert 'outside this chat' in prompts_seen[1][0]['text']
    assert not [e for e in got if e.error]
    assert ''.join(e.text for e in got if e.text) == 'Summary: recovered after blocked read.'


@pytest.mark.asyncio
async def test_acp_turn_emits_concrete_error_if_recovery_still_empty():
    got: list = []
    prompt_count = 0
    turn = harness_rpc.AcpTurn(
        key='antigravity-cli', label='Antigravity CLI', emit=got.extend, approve=None, event_type=harness.Event,
    )

    class FakePeer:
        closed = False

        async def request(self, method, params, timeout=None):
            nonlocal prompt_count
            if method == 'initialize':
                return {'agentCapabilities': {}}
            if method == 'session/new':
                return {'sessionId': 'S2'}
            if method == 'session/prompt':
                prompt_count += 1
                if prompt_count == 1:
                    turn.on_notification('session/update', {'sessionId': 'S2', 'update': {
                        'sessionUpdate': 'tool_call', 'toolCallId': 'r1', 'kind': 'read', 'status': 'pending',
                    }})
                    turn.on_notification('session/update', {'sessionId': 'S2', 'update': {
                        'sessionUpdate': 'tool_call_update', 'toolCallId': 'r1', 'status': 'failed',
                        'content': [{'type': 'content', 'content': {'type': 'text', 'text': 'permission check failed'}}],
                    }})
                return {'stopReason': 'end_turn'}
            return {}

    await turn.run(FakePeer(), cwd='/tmp', extra_dirs=[], model='', resume=None,
                   text='check repo', full_text='check repo', mcp_servers=[])
    assert prompt_count == 2
    errs = [e.error for e in got if e.error]
    assert len(errs) == 1
    assert 'Read file' in errs[0] and 'permission check failed' in errs[0]


# ---------------------------------------------------------------------------
# 4. last_reply & Session task error / CLI empty-reply nudge
# ---------------------------------------------------------------------------

def test_last_reply_skips_turn_error_and_stops_at_user_boundary():
    sess = SimpleNamespace(chat=[
        {'role': 'user', 'content': 'first'},
        {'role': 'assistant', 'content': 'old reply'},
        {'role': 'user', 'content': 'second'},
        {'role': 'assistant', 'content': '[No answer: this request failed. 402 credits]', 'turn_error': True},
    ])
    assert agent_chats.last_reply(sess) == ''

    sess_empty = SimpleNamespace(chat=[
        {'role': 'user', 'content': 'first'},
        {'role': 'assistant', 'content': 'old reply'},
        {'role': 'user', 'content': 'second'},
        {'role': 'assistant', 'content': ''},
    ])
    assert agent_chats.last_reply(sess_empty) == ''

    sess_ok = SimpleNamespace(chat=[
        {'role': 'user', 'content': 'first'},
        {'role': 'assistant', 'content': 'real reply'},
        {'role': 'system', 'type': 'turn_timing', 'content': 'Took 1s'},
    ])
    assert agent_chats.last_reply(sess_ok) == 'real reply'


@pytest.mark.asyncio
async def test_task_provider_error_preserves_real_error_message():
    class FakeLLM:
        id = 'llm-1'
        provider = 'openrouter'
        model = 'x'
        supports_tool_use = False

        async def __call__(self, prompt, stream=False, tools=None):
            return LLMResponse(llm_response='', error='OpenRouter 402 insufficient credits')

    class FakeContextMgr:
        async def build_prompt(self, agent, session):
            return list(session.chat)

    class FakeAgent(SimpleNamespace):
        def model_copy(self, update=None):
            return FakeAgent(**{**self.__dict__, **(update or {})})

        def process_prompt(self, msg):
            return {'role': 'user', 'type': 'text', 'content': msg}

    agent = FakeAgent(
        id='a1', name='Worker', llm=FakeLLM(), tools=[], folders=[],
        get_context_manager=lambda: FakeContextMgr(),
    )
    sess = Session(id='s-task-err', agent_id='a1', user_id='u1')

    async def out(_payload):
        return None

    with pytest.raises(ProviderExecutionError, match='provider request failed: OpenRouter 402 insufficient credits'):
        await sess('do work', agent, interface='task', stream=False, output=out,
                   save_history=False, record_history=True, persist_history=False, compact_history=False)


# ---------------------------------------------------------------------------
# 5. Swarm worker error propagation, swarm_runs.status, revive & capped=1
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_swarm_turn_ended_preserves_turn_error_and_failed_tool_reason(swarm_db):
    lead = SimpleNamespace(id='a-lead', name='Lead', llm=SimpleNamespace(id='l1', provider='anthropic', model='m'))
    swarm = SwarmRun(user_id='u1', session_id='lead-s', agent_id='a-lead', agent_name='Lead',
                     title='Audit', status='running')
    await swarm.save()

    # Worker 1: chat has a turn_error=True message, _turn_ended receives status='complete', reply=''.
    s1 = Session(id='w1-chat', agent_id='a-lead', user_id='u1', chat=[
        {'role': 'user', 'content': 'go'},
        {'role': 'assistant', 'content': '[No answer: this request failed. OpenRouter 402 insufficient credits]',
         'turn_error': True},
    ])
    await s1.save()
    w1 = SwarmWorker(user_id='u1', swarm_id=str(swarm.id), name='w1', agent_id='a-lead', agent_name='Lead',
                     brief='part 1', status='running', chat_id='w1-chat')
    await w1.save()

    # Worker 2: chat ended empty right after a Read file error.
    s2 = Session(id='w2-chat', agent_id='a-lead', user_id='u1', chat=[
        {'role': 'user', 'content': 'go'},
        {'role': 'assistant', 'type': 'tool_calls', 'content': '',
         'tool_calls': [{'name': 'Read file', 'tool_call_id': 'tc1', 'arguments': {'Path': '/x'}}]},
        {'role': 'tool', 'tool_call_id': 'tc1', 'content': 'permission check failed',
         'outcome': {'status': 'error', 'text': 'permission check failed'}},
        {'role': 'assistant', 'type': 'text', 'content': ''},
    ])
    await s2.save()
    w2 = SwarmWorker(user_id='u1', swarm_id=str(swarm.id), name='w2', agent_id='a-lead', agent_name='Lead',
                     brief='part 2', status='running', chat_id='w2-chat')
    await w2.save()

    # Worker 3: fell back after a Turn 1 400 error, then Turn 2 exited empty with no tools.
    s3 = Session(id='w3-chat', agent_id='a-lead', user_id='u1', chat=[
        {'role': 'user', 'content': 'retry'},
        {'role': 'assistant', 'type': 'text', 'content': ''},
    ])
    await s3.save()
    w3 = SwarmWorker(user_id='u1', swarm_id=str(swarm.id), name='w3', agent_id='a-lead', agent_name='Lead',
                     brief='part 3', status='running', chat_id='w3-chat',
                     model={'fallback': 'anthropic/x failed (400 credit balance too low)'})
    await w3.save()

    live = swarm_service._Live(swarm_id=str(swarm.id), user_key='u1', lead=lead)
    live.turn_start['w1'] = 0
    live.turn_start['w2'] = 0
    live.turn_start['w3'] = 0
    swarm_service._LIVE[str(swarm.id)] = live

    await swarm_service._worker_turn_ended(str(swarm.id), 'w1', 'complete', '')
    await swarm_service._worker_turn_ended(str(swarm.id), 'w2', 'complete', '')
    await swarm_service._worker_turn_ended(str(swarm.id), 'w3', 'complete', '')

    row1 = await SwarmWorker.get(w1.id)
    row2 = await SwarmWorker.get(w2.id)
    row3 = await SwarmWorker.get(w3.id)
    assert row1.status == 'failed' and 'OpenRouter 402 insufficient credits' in row1.error
    assert row2.status == 'failed' and 'Read file' in row2.error and 'permission check failed' in row2.error
    assert row3.status == 'failed' and '400 credit balance too low' in row3.error

    # All 3 workers failed -> swarm_runs.status must be 'failed', never 'done'.
    finished_swarm = await SwarmRun.get(swarm.id)
    assert finished_swarm.status == 'failed'


@pytest.mark.asyncio
async def test_swarm_terminal_status_partial_failed_done_and_revive(swarm_db, monkeypatch):
    lead = SimpleNamespace(id='a-lead', name='Lead', llm=SimpleNamespace(id='l1', provider='anthropic', model='m'))

    # Case 1: 1 done + 1 failed -> 'partial_failed', and revivable via _revive.
    sw_partial = SwarmRun(user_id='u1', session_id='lead-s', agent_id='a-lead', agent_name='Lead',
                          title='Mixed', status='running')
    await sw_partial.save()
    w_ok = SwarmWorker(user_id='u1', swarm_id=str(sw_partial.id), name='ok', agent_id='a-lead', agent_name='Lead',
                       brief='ok', status='done')
    w_bad = SwarmWorker(user_id='u1', swarm_id=str(sw_partial.id), name='bad', agent_id='a-lead', agent_name='Lead',
                        brief='bad', status='failed', error='boom')
    await w_ok.save()
    await w_bad.save()
    swarm_service._LIVE[str(sw_partial.id)] = swarm_service._Live(
        swarm_id=str(sw_partial.id), user_key='u1', lead=lead,
    )
    await swarm_service._advance(str(sw_partial.id))
    reloaded = await SwarmRun.get(sw_partial.id)
    assert reloaded.status == 'partial_failed'

    async def _fake_lead(_swarm):
        return lead

    monkeypatch.setattr(swarm_service, '_lead_agent', _fake_lead)
    revived = await swarm_service._revive(reloaded)
    assert revived is not None
    assert reloaded.status == 'running'
    if revived.watchdog is not None:
        revived.watchdog.cancel()

    # Case 2: all done -> 'done'.
    sw_done = SwarmRun(user_id='u1', session_id='lead-s', agent_id='a-lead', agent_name='Lead',
                       title='Clean', status='running')
    await sw_done.save()
    w_clean = SwarmWorker(user_id='u1', swarm_id=str(sw_done.id), name='clean', agent_id='a-lead', agent_name='Lead',
                          brief='clean', status='done')
    await w_clean.save()
    swarm_service._LIVE[str(sw_done.id)] = swarm_service._Live(
        swarm_id=str(sw_done.id), user_key='u1', lead=lead,
    )
    await swarm_service._advance(str(sw_done.id))
    assert (await SwarmRun.get(sw_done.id)).status == 'done'


def test_swarm_capped_one_visibility_across_ledger_notes_public_and_board():
    swarm = SwarmRun(id='sw-cap', user_id='u1', session_id='s1', agent_id='a1', agent_name='Lead',
                     title='CapCheck', status='done')
    w_cap = SwarmWorker(id='w1', user_id='u1', swarm_id='sw-cap', name='worker-a', agent_id='a1', agent_name='Lead',
                        brief='inspect logs', status='done', capped=1, max_tokens=1_000_000, tokens=1_050_000)
    w_ok = SwarmWorker(id='w2', user_id='u1', swarm_id='sw-cap', name='worker-b', agent_id='a1', agent_name='Lead',
                       brief='inspect db', status='done', capped=0, max_tokens=1_000_000, tokens=200_000)

    state = swarm_service.ledger(swarm, [w_cap, w_ok])
    assert state['capped'] == 1
    assert state['cut_short'] == 0
    line = swarm_service._ledger_line(state)
    assert '1 hit token cap' in line

    notes = swarm_service._report_notes(w_cap)
    assert any('soft token cap' in n for n in notes)

    pub = swarm_service.public_worker(w_cap, None)
    assert pub['capped'] == 1
    assert pub['cap_warned'] is True
    assert pub['cut_short'] is False

    board = swarm_service.board_text(swarm, [w_cap, w_ok])
    assert 'hit soft token cap' in board


@pytest.mark.asyncio
async def test_acp_turn_bare_end_turn_without_errors_does_not_nudge():
    got: list = []
    prompts = 0
    turn = harness_rpc.AcpTurn(
        key='antigravity-cli', label='Antigravity CLI', emit=got.extend, approve=None, event_type=harness.Event,
    )

    class FakePeer:
        closed = False

        async def request(self, method, params, timeout=None):
            nonlocal prompts
            if method == 'initialize':
                return {'agentCapabilities': {}}
            if method == 'session/new':
                return {'sessionId': 'S3'}
            if method == 'session/prompt':
                prompts += 1
                return {'stopReason': 'end_turn'}
            return {}

    await turn.run(FakePeer(), cwd='/tmp', extra_dirs=[], model='', resume=None,
                   text='hi', full_text='hi', mcp_servers=[])
    assert prompts == 1
    assert not [e for e in got if e.error]


@pytest.mark.asyncio
async def test_session_nudges_once_when_cli_tools_ran_and_reply_empty():
    calls = 0

    class FakeCliLLM:
        id = 'llm-cli'
        provider = 'antigravity-cli'
        model = 'gemini-3.8-flash-medium'
        supports_tool_use = False

        async def __call__(self, prompt, stream=False, tools=None):
            nonlocal calls
            calls += 1
            info = harness.turn.get()
            if calls == 1:
                assert info is not None and info.show_tool is not None
                await info.show_tool({'id': 't1', 'name': 'Read file', 'params': {'Path': '/a'},
                                      'status': 'started', 'result': ''})
                await info.show_tool({'id': 't1', 'name': 'Read file', 'params': {'Path': '/a'},
                                      'status': 'error', 'result': ''})
                return LLMResponse(chunks=[''])
            return LLMResponse(chunks=['Recovered final answer.'])

    class FakeContextMgr:
        async def build_prompt(self, agent, session):
            return list(session.chat)

    class FakeAgent(SimpleNamespace):
        def model_copy(self, update=None):
            return FakeAgent(**{**self.__dict__, **(update or {})})

        def process_prompt(self, msg):
            return {'role': 'user', 'type': 'text', 'content': msg}

    agent = FakeAgent(
        id='a-cli', name='Coder', llm=FakeCliLLM(), tools=[], folders=[],
        get_context_manager=lambda: FakeContextMgr(),
    )
    sess = Session(id='s-cli-nudge', agent_id='a-cli', user_id='u1')

    async def out(_payload):
        return None

    await sess('check files', agent, interface='web', stream=False, output=out,
               save_history=False, record_history=True, persist_history=False, compact_history=False)
    assert calls == 2
    assert agent_chats.last_reply(sess) == 'Recovered final answer.'
    tool_entries = [m for m in sess.chat if m.get('role') == 'tool']
    assert tool_entries and tool_entries[0]['outcome']['text'].strip() != ''


# ---------------------------------------------------------------------------
# 6. Audit regressions: L3 (last_reply non-text User) & L5 (non-file search/list)
# ---------------------------------------------------------------------------


def test_last_reply_ignores_non_text_user_entries_like_screenshot_and_steer():
    sess = Session(
        id='s-l3',
        agent_id='a1',
        user_id='u1',
        chat=[
            {'role': 'User', 'type': 'text', 'content': 'first prompt'},
            {'role': 'assistant', 'type': 'text', 'content': 'Real assistant answer'},
            {'role': 'User', 'type': 'screenshot', 'content': 'blob:sha256:' + '0' * 64 + ':image/png'},
            {'role': 'User', 'type': 'steer', 'content': 'mid-turn steer'},
            {'role': 'User', 'type': 'image', 'content': 'data:image/png;base64,AAAA'},
        ],
    )
    assert agent_chats.last_reply(sess) == 'Real assistant answer'

    # An explicit user text message starts a new turn and stops the scan.
    sess.chat.append({'role': 'User', 'type': 'text', 'content': 'next turn'})
    assert agent_chats.last_reply(sess) == ''

    # A legacy user message without a 'type' field also stops the scan.
    sess.chat[-1] = {'role': 'user', 'content': 'legacy next turn'}
    assert agent_chats.last_reply(sess) == ''


@pytest.mark.asyncio
async def test_acp_permission_call_non_file_search_list_without_paths_reaches_approver():
    # Non-file search/list tools without path args reach the approver under their real name (NOT Grep with paths=[]).
    name, shown, own = harness_rpc.acp_permission_call({
        'toolCall': {'kind': 'other', 'name': 'search', 'rawInput': {'query': 'quarterly revenue'}},
    })
    assert (name, own) == ('search', False)
    assert shown == {'query': 'quarterly revenue'}

    name, shown, own = harness_rpc.acp_permission_call({
        'toolCall': {'kind': '', 'name': 'github__search', 'title': 'Search issues', 'rawInput': {'query': 'bug'}},
    })
    assert (name, own) == ('github__search', False)
    assert shown == {'query': 'bug'}

    name, shown, own = harness_rpc.acp_permission_call({
        'toolCall': {'kind': 'other', 'name': 'notion__list', 'title': 'List pages', 'rawInput': {'database': 'db1'}},
    })
    assert (name, own) == ('notion__list', False)
    assert shown == {'database': 'db1'}

    # Path-bearing search tools and unambiguous file tools remain path-scoped.
    name, shown, own = harness_rpc.acp_permission_call({
        'toolCall': {'kind': 'other', 'name': 'search', 'rawInput': {'search_path': '/etc'}},
    })
    assert (name, own) == ('Grep', False)
    assert shown == {'paths': ['/etc']}

    name, shown, own = harness_rpc.acp_permission_call({
        'toolCall': {'kind': 'other', 'name': 'read_file', 'rawInput': {}},
    })
    assert (name, own) == ('Read', False)
    assert shown == {'paths': []}

    # End-to-end through AcpTurn: the approver receives the non-file search tool by name and can approve it.
    seen: list[tuple[str, dict]] = []

    async def approve(tool_name: str, params: dict):
        seen.append((tool_name, params))
        return tool_name == 'github__search', ''

    turn = harness_rpc.AcpTurn(
        key='antigravity-cli', label='Antigravity CLI', emit=lambda _e: None,
        approve=approve, event_type=harness.Event,
    )
    ans = await turn.on_request('session/request_permission', {
        'toolCall': {
            'toolCallId': 'gh-1',
            'kind': 'other',
            'name': 'github__search',
            'title': 'Search issues',
            'rawInput': {'query': 'audit'},
        },
        'options': [
            {'optionId': 'allow', 'kind': 'allow_once'},
            {'optionId': 'deny', 'kind': 'reject_once'},
        ],
    })
    assert seen == [('github__search', {'query': 'audit'})]
    assert ans['outcome']['optionId'] == 'allow'

