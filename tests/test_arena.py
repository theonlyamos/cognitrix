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
    return ArenaMatch(user_id='u1', category=category, created=created,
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
            'model': {'provider': 'p', 'model': model}, 'provider': 'p'}

    async def new_chat(user_key, match, agent, record, folders):
        return f'chat-{record["label"]}'

    async def launch(match, contender, index, text):
        await service._turn_ended(str(match.id), contender['label'], index, 'complete',
                                  replies(contender, index, text))

    monkeypatch.setattr(service, 'resolve', resolve)
    monkeypatch.setattr(service, '_new_chat', new_chat)
    monkeypatch.setattr(service, '_launch', launch)
    async def rules(user_key):
        return {}

    monkeypatch.setattr(service, '_rules', rules)

    async def no_caps(user_key):
        return None

    monkeypatch.setattr(service, '_check_caps', no_caps)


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
    match = await service.start_match('u1', prompt='Sum 2+2', contenders=[{}, {'model': 'p/two'}], judge='ai')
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
    monkeypatch.setenv('COGNITRIX_DESKTOP', '1')

    def reply(contender, index, text):
        tree = contender['worktree']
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

    assert "+" in await service.diff_of("u1", str(match.id), "B")
    ok, summary = await service.merge('u1', str(match.id), 'A')
    assert ok, summary
    assert (repo / 'app.py').read_text() == 'x = 1\ny = "A"\n'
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
    await service.settle()
    state = service.public_set((await service.sets_of('u1'))[0])['last_run']
    assert state['status'] == 'done' and len(state['matches']) == 2
    matches = await service.matches_of('u1')
    assert {m.set_id for m in matches} == {str(row.id)} and {m.judge for m in matches} == {'ai'}
    assert {m.category for m in matches} == {'writing'}
