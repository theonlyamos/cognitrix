"""Arena: contenders answer side by side, votes and verdicts make a leaderboard."""
import json
import subprocess
from types import SimpleNamespace

import pytest

from cognitrix.arena import code as code_mod
from cognitrix.arena import ratings, service
from cognitrix.arena.models import MODELS, ArenaMatch
from tests.test_session_ownership_routes import _initialize_routes_db


def _match(category='general', contenders=None, rounds=None, created='2026-12-10T00:00:00+00:00'):
    return ArenaMatch(user_id='u1', category=category, created=created, blind=False,
                      contenders=json.dumps(contenders or []), rounds=json.dumps(rounds or []))


def _c(label, key, name=None):
    return {'label': label, 'key': key, 'name': name or key, 'detail': '', 'kind': 'model'}


def _round(vote='', judge='', labels=('A', 'B'), when='2026-12-10T01:00:00+00:00'):
    return {'replies': {lab: {'status': 'done'} for lab in labels}, 'vote': vote,
            'judge': {'winner': judge} if judge else {}, 'finished': when}


def test_votes_count_double_and_ties_draw():
    a, b = _c('A', 'model:x/a', 'Alpha'), _c('B', 'model:y/b', 'Beta')
    m1 = _match(contenders=[a, b], rounds=[_round(vote='A')])
    m2 = _match(contenders=[{**b, 'label': 'A'}, {**a, 'label': 'B'}], rounds=[_round(judge='A')])
    rows = ratings.board([m1, m2])
    by = {r['name']: r for r in rows}
    # Alpha won a vote (K 32) and lost a verdict (K 16): it comes out ahead.
    assert rows[0]['name'] == 'Alpha'
    assert (by['Alpha']['wins'], by['Alpha']['losses'], by['Alpha']['votes'], by['Alpha']['verdicts']) == (1, 1, 1, 1)
    assert by['Alpha']['rating'] > 1200 > by['Beta']['rating']
    tie = ratings.board([_match(contenders=[a, b], rounds=[_round(vote='bad')])])
    assert {r['rating'] for r in tie} == {1200} and all(r['ties'] == 1 for r in tie)


def test_board_filters_by_category_and_skips_undecided_rounds():
    a, b = _c('A', 'k1'), _c('B', 'k2')
    code = _match('code', [a, b], [_round(vote='B')])
    writing = _match('writing', [a, b], [_round(), _round(vote='A')])
    assert [r['key'] for r in ratings.board([code, writing], 'code')] == ['k2', 'k1']
    assert ratings.board([code, writing], 'writing')[0]['games'] == 1


def test_three_way_winner_plays_no_game_between_the_losers():
    a, b, c = _c('A', 'k1'), _c('B', 'k2'), _c('C', 'k3')
    rows = {r['key']: r for r in ratings.board([_match(contenders=[a, b, c], rounds=[_round('A', labels='ABC')])])}
    assert rows['k2']['rating'] == rows['k3']['rating'] < 1200 < rows['k1']['rating']


def test_parse_verdict():
    got = service.parse_verdict('WINNER: b\nSCORES: A=6, B=8.5, C=11\nB is right.\nA misses a case.', ['A', 'B'])
    assert got == {'winner': 'B', 'scores': {'A': 6.0, 'B': 8.5}, 'verdict': 'B is right.\nA misses a case.'}
    assert service.parse_verdict('WINNER: TIE\nSCORES: A=7, B=7', ['A', 'B'])['winner'] == 'tie'
    assert service.parse_verdict('I like A', ['A', 'B'])['winner'] == ''


def test_test_counts_from_runner_summaries():
    assert code_mod.parse_counts('=== 3 failed, 45 passed, 1 error in 2.1s ===') == {
        'passed': 45, 'failed': 4, 'total': 49}
    assert code_mod.parse_counts('Tests:       2 failed, 46 passed, 48 total') == {
        'passed': 46, 'failed': 2, 'total': 48}
    assert code_mod.parse_counts('ok  \tpkg/a\t0.1s\nFAIL\tpkg/b\n') == {'passed': 1, 'failed': 1, 'total': 2}
    assert code_mod.parse_counts('nothing here') == {}


async def _db(tmp_path):
    await _initialize_routes_db(tmp_path)
    for model in MODELS:
        await model.create_table_async()


def _fake_setup(monkeypatch, replies):
    """Contenders resolve without real agents; each turn ends at once with its reply."""
    async def resolve(user_key, spec, rules=None):
        model = spec.get('model') or 'p/m'
        return SimpleNamespace(id='a1', name='Agent'), {
            'key': f'model:{model}', 'name': model, 'detail': 'p', 'kind': 'model', 'agent_id': 'a1',
            'model': {'provider': 'p', 'model': model}, 'provider': 'p', 'pick': dict(spec)}

    async def new_chat(user_key, match, agent, record, folders):
        return f'chat-{record["label"]}'

    async def launch(match, contender, index, text, rules):
        await service._turn_ended(str(match.id), contender['label'], index, 'complete',
                                  replies(contender, index, text))

    async def drop_chats(user_key, chat_ids):
        dropped.extend(c for c in chat_ids if c)

    dropped: list[str] = []
    monkeypatch.setattr(service, 'resolve', resolve)
    monkeypatch.setattr(service, '_new_chat', new_chat)
    monkeypatch.setattr(service, '_launch', launch)
    monkeypatch.setattr(service, '_drop_chats', drop_chats)
    # Blind letters are dealt at random; tests keep the picked order unless they check the dealing.
    monkeypatch.setattr(service.random, 'SystemRandom', lambda: SimpleNamespace(shuffle=lambda items: None))
    async def rules(user_key):
        return {}

    monkeypatch.setattr(service, '_rules', rules)

    async def no_caps(user_key):
        return None

    monkeypatch.setattr(service, '_check_caps', no_caps)
    return dropped


async def test_blind_match_vote_reveals_follow_up_and_leaderboard(tmp_path, monkeypatch):
    await _db(tmp_path)
    _fake_setup(monkeypatch, lambda c, i, text: f'{c["label"]} says {text}')
    match = await service.start_match('u1', prompt='Hi there', contenders=[{'model': 'p/one'}, {'model': 'p/two'}])
    view = service.public_match(await service.get_match('u1', str(match.id)))
    assert view['status'] == 'ready' and not view['revealed']
    assert [c['name'] for c in view['contenders']] == ['Contender A', 'Contender B']
    assert all(not c['chat_id'] and 'key' not in c for c in view['contenders'])
    assert view['rounds'][0]['replies']['A']['reply'] == 'A says Hi there'

    with pytest.raises(service.ArenaError):
        await service.vote('u1', str(match.id), 0, 'Z')
    await service.vote('u1', str(match.id), 0, 'b')
    view = service.public_match(await service.get_match('u1', str(match.id)))
    assert view['revealed'] and [c['name'] for c in view['contenders']] == ['p/one', 'p/two']
    assert view['rounds'][0]['vote'] == 'B'

    await service.follow_up('u1', str(match.id), 'And again?')
    view = service.public_match(await service.get_match('u1', str(match.id)))
    assert len(view['rounds']) == 2 and view['rounds'][1]['replies']['B']['reply'] == 'B says And again?'

    board = await service.leaderboard('u1')
    assert [r['name'] for r in board['rows']] == ['p/two', 'p/one'] and board['votes'] == 1
    assert await service.get_match('someone else', str(match.id)) is None


async def test_contender_count_and_prompt_are_checked(tmp_path, monkeypatch):
    await _db(tmp_path)
    _fake_setup(monkeypatch, lambda c, i, t: 'x')
    with pytest.raises(service.ArenaError, match='2 to 4'):
        await service.start_match('u1', prompt='Hi', contenders=[{'model': 'p/one'}])
    with pytest.raises(service.ArenaError, match='Write what'):
        await service.start_match('u1', prompt='  ', contenders=[{}, {}])


async def test_judge_verdict_is_saved(tmp_path, monkeypatch):
    await _db(tmp_path)
    _fake_setup(monkeypatch, lambda c, i, t: f'answer {c["label"]}')
    seen = {}

    async def judge_llm(user_key):
        return SimpleNamespace(provider='p', model='judge'), ''

    async def ask(llm, system, prompt, failed=None):
        seen['prompt'] = prompt
        return 'WINNER: A\nSCORES: A=9, B=4\nA is complete.'

    monkeypatch.setattr(service, '_judge_llm', judge_llm)
    import cognitrix.swarms.service as swarm_service
    monkeypatch.setattr(swarm_service, '_ask', ask)
    match = await service.start_match('u1', prompt='Sum 2+2', contenders=[{}, {'model': 'p/two'}], judge='ai',
                                      blind=False)
    await service.settle()
    rnd = (await service.get_match('u1', str(match.id))).round_list()[0]
    assert rnd['judge']['winner'] == 'A' and rnd['judge']['scores'] == {'A': 9.0, 'B': 4.0}
    assert '## Contender A\nanswer A' in seen['prompt'] and 'Sum 2+2' in seen['prompt']
    # A verdict counts on the board, at half a vote's weight.
    assert (await service.leaderboard('u1'))['rows'][0]['verdicts'] == 1


def _git(path, *args):
    subprocess.run(['git', '-C', str(path), *args], check=True, capture_output=True)


async def test_code_match_counts_changes_runs_tests_and_merges_the_winner(tmp_path, monkeypatch):
    await _db(tmp_path)
    repo = tmp_path / 'proj'
    repo.mkdir()
    _git(repo, 'init', '-q', '-b', 'main')
    _git(repo, 'config', 'user.email', 't@t')
    _git(repo, 'config', 'user.name', 't')
    (repo / 'app.py').write_text('x = 1\n')
    _git(repo, 'add', '.')
    _git(repo, 'commit', '-q', '-m', 'start')
    base = subprocess.run(['git', '-C', str(repo), 'rev-parse', 'HEAD'], capture_output=True, text=True).stdout.strip()
    monkeypatch.setenv('COGNITRIX_DESKTOP', '1')

    def reply(contender, index, text):
        tree = contender['worktree']
        assert len({tree['base']}) == 1 and tree['base'] == base
        assert 'your own copy of the project' in text and tree['path'] in text
        with open(f'{tree["path"]}/app.py', 'a') as f:
            f.write(f'y = "{contender["label"]}"\n' * (1 if contender['label'] == 'A' else 3))
        return f'{contender["label"]} done'

    _fake_setup(monkeypatch, reply)
    match = await service.start_match('u1', prompt='Add y', contenders=[{}, {'model': 'p/two'}], kind='code',
                                      folder=str(repo), test_command='echo "5 passed"')
    view = service.public_match(await service.get_match('u1', str(match.id)))
    a = view['contenders'][0]
    assert view['category'] == 'code' and a['stats']['files'] == 1 and a['stats']['added'] == 1
    assert view['contenders'][1]['stats']['added'] == 3
    assert a['tests']['ok'] is True and a['tests']['passed'] == 5
    assert view['rounds'][0]['replies']['A']['stats']['files'] == 1

    assert '+y = "B"' in await service.diff_of('u1', str(match.id), 'B')
    # Something written into A's copy after the person looked is not merged.
    copy_a = (await service.get_match('u1', str(match.id))).contender_list()[0]['worktree']['path']
    with open(f'{copy_a}/late.txt', 'w') as f:
        f.write('late')
    with pytest.raises(service.ArenaError, match='newer'):
        await service.merge('u1', str(match.id), 'A', 'not-the-commit')
    # Merged only into the branch the match started on.
    _git(repo, 'checkout', '-q', '-b', 'release')
    ok, summary = await service.merge('u1', str(match.id), 'A', a['commit'])
    assert not ok and 'main' in summary
    _git(repo, 'checkout', '-q', 'main')
    ok, summary = await service.merge('u1', str(match.id), 'A', a['commit'])
    assert ok, summary
    assert (repo / 'app.py').read_text() == 'x = 1\ny = "A"\n' and not (repo / 'late.txt').exists()
    view = service.public_match(await service.get_match('u1', str(match.id)))
    assert view['status'] == 'stopped' and view['contenders'][0]['merged']
    assert all(c['copy']['removed'] for c in view['contenders'])
    with pytest.raises(service.ArenaError):
        await service.follow_up('u1', str(match.id), 'more')


async def test_code_match_needs_a_git_folder(tmp_path, monkeypatch):
    await _db(tmp_path)
    _fake_setup(monkeypatch, lambda c, i, t: 'x')
    monkeypatch.setenv('COGNITRIX_DESKTOP', '1')  # folders anywhere on the machine
    plain = tmp_path / 'plain'
    plain.mkdir()
    with pytest.raises(service.ArenaError, match='git repository'):
        await service.start_match('u1', prompt='Do it', contenders=[{}, {}], kind='code', folder=str(plain))
    assert await ArenaMatch.find({'user_id': 'u1'}) in ([], None)


async def test_tests_are_skipped_where_commands_cannot_run(tmp_path, monkeypatch):
    monkeypatch.delenv('COGNITRIX_DESKTOP', raising=False)
    got = await code_mod.run_tests({'path': str(tmp_path)}, 'echo hi')
    assert 'desktop app' in got['skipped']


async def test_restart_ends_running_rounds(tmp_path):
    await _db(tmp_path)
    row = ArenaMatch(user_id='u1', status='running', created='x', contenders='[]', rounds=json.dumps([
        {'index': 0, 'prompt': 'p', 'replies': {'A': {'status': 'running'}, 'B': {'status': 'done'}},
         'judge': {}, 'finished': ''}]))
    await row.save()
    assert await service.recover() == 1
    fixed = await service.get_match('u1', str(row.id))
    assert fixed.status == 'ready'
    assert fixed.round_list()[0]['replies']['A']['status'] == 'stopped'


async def test_prompt_sets_run_each_prompt_as_a_judged_match(tmp_path, monkeypatch):
    await _db(tmp_path)
    _fake_setup(monkeypatch, lambda c, i, t: f'{c["label"]}: {t}')

    async def judge_round(user_key, match_id, index):
        service._settled(match_id).set()
        return {}

    monkeypatch.setattr(service, 'judge_round', judge_round)
    with pytest.raises(service.ArenaError):
        await service.save_set('u1', name='Evals', prompts='\n \n')
    row = await service.save_set('u1', name='Evals', prompts='One?\nTwo?\n', category='writing')
    assert service.public_set(row)['prompts'] == ['One?', 'Two?']
    await service.run_set('u1', str(row.id), [{}, {'model': 'p/two'}])
    with pytest.raises(service.ArenaError, match='already running'):
        await service.run_set('u1', str(row.id), [{}, {'model': 'p/two'}])
    await service.settle()
    state = service.public_set((await service.sets_of('u1'))[0])['last_run']
    assert state['status'] == 'done' and len(state['matches']) == 2
    assert state['judge_failed'] == 2  # the stand-in judge never answered
    matches = await service.matches_of('u1')
    assert {m.set_id for m in matches} == {str(row.id)} and {m.judge for m in matches} == {'ai'}
    assert {m.category for m in matches} == {'writing'} and not any(m.blind for m in matches)


async def test_restart_fails_a_reading_judge_and_drops_a_half_made_match(tmp_path, monkeypatch):
    await _db(tmp_path)
    _fake_setup(monkeypatch, lambda c, i, t: 'x')
    judged = ArenaMatch(user_id='u1', status='ready', created='x', contenders='[]', rounds=json.dumps([
        {'index': 0, 'prompt': 'p', 'replies': {'A': {'status': 'done'}}, 'judge': {'status': 'running'},
         'finished': 'y'}]))
    await judged.save()
    half = ArenaMatch(user_id='u1', status='starting', created='x', rounds='[]',
                      contenders=json.dumps([{'label': 'A', 'chat_id': 'c1'}]))
    await half.save()
    assert await service.recover() == 2
    fixed = await service.get_match('u1', str(judged.id))
    assert fixed.round_list()[0]['judge']['status'] == 'failed'
    assert await service.get_match('u1', str(half.id)) is None


async def test_blind_dealing_sealed_judge_and_hidden_lineup(tmp_path, monkeypatch):
    await _db(tmp_path)
    _fake_setup(monkeypatch, lambda c, i, t: f'answer {c["label"]}')
    monkeypatch.setattr(service.random, 'SystemRandom', lambda: SimpleNamespace(shuffle=lambda items: items.reverse()))

    async def judge_llm(user_key):
        return SimpleNamespace(provider='p', model='judge'), ''

    async def ask(llm, system, prompt, failed=None):
        return 'WINNER: A\nSCORES: A=9, B=1\nA wins.'

    monkeypatch.setattr(service, '_judge_llm', judge_llm)
    import cognitrix.swarms.service as swarm_service
    monkeypatch.setattr(swarm_service, '_ask', ask)
    match = await service.start_match('u1', prompt='Q', contenders=[{'model': 'p/one'}, {'model': 'p/two'}],
                                      judge='ai')
    await service.settle()
    row = await service.get_match('u1', str(match.id))
    assert [c['name'] for c in row.contender_list()] == ['p/two', 'p/one']  # dealt, not in picked order
    view = service.public_match(row)
    assert view['rounds'][0]['judge'] == {'status': 'done', 'sealed': True}
    assert service.match_summary(row)['winner'] == ''
    assert (await service.leaderboard('u1'))['rows'] == []  # the verdict waits for the vote
    rematched = await service.rematch('u1', str(match.id))
    assert sorted(c['name'] for c in rematched.contender_list()) == ['p/one', 'p/two']
    await service.vote('u1', str(match.id), 0, 'B')
    view = service.public_match(await service.get_match('u1', str(match.id)))
    assert view['rounds'][0]['judge']['winner'] == 'A'


async def test_follow_ups_are_claimed_once_and_never_reuse_an_old_answer(tmp_path, monkeypatch):
    await _db(tmp_path)
    _fake_setup(monkeypatch, lambda c, i, t: '' if i == 1 else f'first {c["label"]}')
    match = await service.start_match('u1', prompt='Q', contenders=[{}, {'model': 'p/two'}])
    await service.follow_up('u1', str(match.id), 'Again')
    rnd = (await service.get_match('u1', str(match.id))).round_list()[1]
    assert {r['status'] for r in rnd['replies'].values()} == {'failed'}
    assert not any(r['reply'] for r in rnd['replies'].values())

    # A second follow-up while one is running is refused.
    row = await service.get_match('u1', str(match.id))
    await service._save(row, status='running')
    with pytest.raises(service.ArenaError, match='Wait'):
        await service.follow_up('u1', str(match.id), 'Third')


async def test_judge_is_claimed_once_and_needs_a_finished_round(tmp_path, monkeypatch):
    await _db(tmp_path)
    _fake_setup(monkeypatch, lambda c, i, t: 'x')
    row = ArenaMatch(user_id='u1', status='running', created='x', contenders='[]', rounds=json.dumps([
        {'index': 0, 'prompt': 'p', 'replies': {'A': {'status': 'running'}, 'B': {'status': 'done'}},
         'judge': {}, 'finished': ''}]))
    await row.save()
    with pytest.raises(service.ArenaError, match='once every contender'):
        await service.request_judge('u1', str(row.id), 0)
    rounds = row.round_list()
    rounds[0]['finished'] = 'y'
    rounds[0]['judge'] = {'status': 'running'}
    await service._save(row, rounds=rounds, status='ready')
    with pytest.raises(service.ArenaError, match='already reading'):
        await service.request_judge('u1', str(row.id), 0)


async def test_a_verdict_without_a_winner_can_be_asked_again(tmp_path, monkeypatch):
    await _db(tmp_path)
    _fake_setup(monkeypatch, lambda c, i, t: 'x')

    async def judge_llm(user_key):
        return SimpleNamespace(provider='p', model='judge'), ''

    async def ask(llm, system, prompt, failed=None):
        return 'Both are fine I guess.'

    monkeypatch.setattr(service, '_judge_llm', judge_llm)
    import cognitrix.swarms.service as swarm_service
    monkeypatch.setattr(swarm_service, '_ask', ask)
    match = await service.start_match('u1', prompt='Q', contenders=[{}, {}], judge='ai', blind=False)
    await service.settle()
    judge = (await service.get_match('u1', str(match.id))).round_list()[0]['judge']
    assert judge['status'] == 'failed' and 'winner' in judge['verdict']


def test_same_model_twice_counts_no_game_against_itself():
    a, b = _c('A', 'k1'), _c('B', 'k1')
    assert ratings.board([_match(contenders=[a, b], rounds=[_round(vote='A')])]) == []
    c = _c('C', 'k2')
    rows = {r['key']: r for r in ratings.board([_match(contenders=[a, b, c], rounds=[_round('A', labels='ABC')])])}
    assert (rows['k1']['games'], rows['k1']['wins'], rows['k1']['votes']) == (1, 1, 1)
    assert (rows['k2']['games'], rows['k2']['losses']) == (1, 1)


def test_tool_calls_count_once_and_unfinished_reasoning_is_hidden():
    run = SimpleNamespace(events=[
        {'type': 'tool', 'status': 'started', 'tool_call_id': 't1'},
        {'type': 'tool', 'status': 'completed', 'tool_call_id': 't1'},
        {'type': 'generate', 'content': 'Answer <think>still thinking about'},
    ])
    assert service._tool_calls(run) == 1
    assert service._partial(run) == 'Answer'


def test_copies_of_matches_with_the_same_id_start_do_not_collide(tmp_path, monkeypatch):
    monkeypatch.setenv('COGNITRIX_DESKTOP', '1')
    repo = tmp_path / 'proj'
    repo.mkdir()
    _git(repo, 'init', '-q', '-b', 'main')
    _git(repo, 'config', 'user.email', 't@t')
    _git(repo, 'config', 'user.name', 't')
    (repo / 'a.txt').write_text('a')
    _git(repo, 'add', '.')
    _git(repo, 'commit', '-q', '-m', 'start')
    base = code_mod.head(str(repo))
    one = code_mod.copy_for(str(repo), 'abcdef12-0001', 'A', base)
    two = code_mod.copy_for(str(repo), 'abcdef12-0002', 'A', base)
    assert one['path'] != two['path'] and one['branch'] != two['branch']
    assert code_mod.remove(one) and code_mod.remove(two)


async def test_tests_run_without_the_engine_keys(tmp_path, monkeypatch):
    monkeypatch.setenv('COGNITRIX_DESKTOP', '1')
    monkeypatch.setenv('OPENAI_API_KEY', 'sk-secret')
    got = await code_mod.run_tests({'path': str(tmp_path)}, 'echo "key=[$OPENAI_API_KEY]"')
    assert got['ok'] and 'key=[]' in got['output']


async def test_deleting_a_match_deletes_its_chats(tmp_path, monkeypatch):
    await _db(tmp_path)
    dropped = _fake_setup(monkeypatch, lambda c, i, t: 'x')
    match = await service.start_match('u1', prompt='Q', contenders=[{}, {}])
    await service.delete('u1', str(match.id))
    assert sorted(dropped) == ['chat-A', 'chat-B'] and await service.get_match('u1', str(match.id)) is None


def test_arena_chats_keep_their_marker_in_the_chat_index():
    from cognitrix.api.routes.sessions import _started_by, is_arena_chat

    chat = SimpleNamespace(started_by={'agent_id': '', 'arena_id': 'm1', 'contender': 'A'})
    assert _started_by(chat)['arena_id'] == 'm1' and is_arena_chat(chat)
    assert not is_arena_chat(SimpleNamespace(started_by=None))


def test_waiting_approval_shows_on_the_match_and_links_the_inbox_there():
    from types import SimpleNamespace

    from cognitrix.safety import approval_gate

    rid = 'web-approval-test'
    approval_gate._WEB_PENDING[rid] = {'future': None, 'user_key': 'u', 'tool_name': 'run_tests',
                                       'href': '/home?chat=c1', 'needs_device': False}
    try:
        run = SimpleNamespace(events=[{'type': 'approval_request', 'request_id': rid, 'tool_name': 'run_tests',
                                       'params': {'command': 'pytest -q'}, 'risk_level': 'medium'}])
        waiting = service._waiting_approval(run, 'm1')
        assert waiting and waiting['id'] == rid and waiting['tool'] == 'run tests'
        assert 'pytest -q' in waiting['preview']
        assert approval_gate._WEB_PENDING[rid]['href'] == '/arena/m1'
    finally:
        approval_gate._WEB_PENDING.pop(rid, None)
    assert service._waiting_approval(run, 'm1') is None


def test_contenders_cannot_hand_the_job_to_another_agent(monkeypatch):
    names = ['Read', 'Edit', 'Bash', 'Delegate', 'Swarm', 'Call Agent', 'Coding Agent', 'Create Task']
    agent = SimpleNamespace(llm=None, tools=[SimpleNamespace(name=n) for n in names])
    agent.model_copy = lambda update: SimpleNamespace(**{**vars(agent), **update})

    async def find(user_key, agent_id=''):
        return agent

    import cognitrix.agents.access as access
    monkeypatch.setattr(access, 'find_visible_agent', find)
    monkeypatch.setattr(service, '_check_runnable', lambda provider, rules: None)
    import asyncio
    picked = asyncio.run(service._agent_for('u', {'agent_id': 'a'}, None))
    assert [t.name for t in picked.tools] == ['Read', 'Edit', 'Bash']


def test_snapshot_leaves_out_caches_the_tests_made(tmp_path):
    repo = tmp_path / 'r'
    repo.mkdir()
    subprocess.run(['git', 'init', '-q', str(repo)], check=True)
    (repo / 'a.py').write_text('x')
    subprocess.run(['git', '-C', str(repo), 'add', '-A'], check=True)
    subprocess.run(['git', '-C', str(repo), '-c', 'user.name=t', '-c', 'user.email=t@t', 'commit', '-qm', 'i'],
                   check=True)
    (repo / 'a.py').write_text('y')
    (repo / '__pycache__').mkdir()
    (repo / '__pycache__' / 'a.cpython-313.pyc').write_text('z')
    (repo / '.pytest_cache').mkdir()
    (repo / '.pytest_cache' / 'v').write_text('1')
    sha = code_mod.snapshot({'path': str(repo)})
    files = subprocess.run(['git', '-C', str(repo), 'show', '--name-only', '--format=', sha],
                           capture_output=True, text=True, check=True).stdout.split()
    assert files == ['a.py']


@pytest.mark.asyncio
async def test_a_contender_turn_stays_on_its_model_through_tool_steps_and_follow_ups(monkeypatch):
    """Two fake providers: the contender runs on one, the chat's model (as if picked
    in its chat box) and Switch Model point at the other. Every call stays put."""
    import cognitrix.agents  # noqa: F401  (attaches call_tools to Agent)
    from cognitrix.models.agent import Agent
    from cognitrix.providers import base, catalog, chat_model, harness
    from cognitrix.sessions.base import Session
    from cognitrix.utils.llm_response import LLMResponse

    monkeypatch.setenv('ANTHROPIC_API_KEY', 'sk-ant-test')
    monkeypatch.setenv('OPENAI_API_KEY', 'sk-test')
    monkeypatch.setattr(catalog, '_usable', lambda provider, model='': provider in ('openai', 'anthropic'))
    monkeypatch.setattr(harness, 'installed', lambda: {})

    agent = Agent(name='Contender', system_prompt='Test', tools=[], tool_mode={'on_demand': False, 'code': False},
                  llm=base.LLM(provider='openai', base_url='http://example.invalid', api_key='k', model='gpt-6.2-sol'))
    session = Session(agent_id=str(agent.id))
    # The other fake provider, set as the chat's model.
    session.chat_model = {'provider': 'anthropic', 'model': 'claude-opus-5-5', 'agent_id': ''}
    seen: list[tuple[str, str]] = []
    offered: list[bool] = []
    results: list[str] = []

    async def fake_generate(llm, prompt, stream=False, tools=None, **kwargs):
        seen.append((llm.provider, llm.model))
        offered.append(any(t['function']['name'] == 'Switch_Model' for t in tools or []))
        for message in prompt if isinstance(prompt, list) else []:
            if isinstance(message, dict) and message.get('role') == 'tool':
                results.append(str(message.get('content') or ''))
        response = LLMResponse()
        step = len(seen) % 3
        if step == 1:
            # Tries to move up anyway (a tool it isn't offered).
            response.tool_calls = [{'name': 'switch_model', 'tool_call_id': f'c{len(seen)}',
                                    'arguments': {'model': 'anthropic/claude-opus-5-5', 'reason': 'hard'}}]
        elif step == 2:
            response.tool_calls = [{'name': 'switch_model', 'tool_call_id': f'd{len(seen)}',
                                    'arguments': {'model': 'stronger'}}]
        else:
            response.add_chunk('done')
        return response

    async def fake_save(self):
        return None

    async def fake_compact(self, agent):
        return False

    monkeypatch.setattr('cognitrix.providers.base.LLMManager.generate_response', staticmethod(fake_generate))
    monkeypatch.setattr(Session, 'save', fake_save)
    monkeypatch.setattr(Session, '_maybe_compact_turn', fake_compact)

    token = chat_model.fixed.set(True)
    try:
        await session('first round', agent, 'cli', False, lambda *a, **k: None, None, True)
        await session('follow-up round', agent, 'cli', False, lambda *a, **k: None, None, True)
    finally:
        chat_model.fixed.reset(token)
    assert len(seen) == 6
    assert set(seen) == {('openai', 'gpt-6.2-sol')}
    assert not any(offered)
    assert session.chat_model['model'] == 'claude-opus-5-5'  # the chat's pick is left as it was, just not followed

    # Outside an Arena turn the same chat follows its model again (control).
    await session('normal chat', agent, 'cli', False, lambda *a, **k: None, None, True)
    assert seen[6:] and set(seen[6:]) == {('anthropic', 'claude-opus-5-5')}


@pytest.mark.asyncio
async def test_switch_model_refuses_in_a_fixed_turn():
    from cognitrix.providers import base, chat_model
    from cognitrix.tools.switch_model import switch_model

    agent = SimpleNamespace(id='a1', llm=base.LLM(provider='openai', model='gpt-6.2-sol', api_key='k',
                                                  base_url='http://example.invalid'), tools=[])
    token = chat_model.fixed.set(True)
    try:
        outcome = await switch_model.run(model='anthropic/claude-opus-5-5', parent=agent)
    finally:
        chat_model.fixed.reset(token)
    assert 'stay on the model' in str(getattr(outcome, 'error', '') or outcome)
