"""Custom themes (Settings > Appearance) and the Set Theme agent tool.

- Theme files are validated the same way the frontend does.
- Built-in ids match frontend/src/lib/theme/presets.json.
- Each person's themes and picks are kept on the account.
- Set Theme lists, applies, switches mode and creates themes, and its result
  carries the previous picks so the chat can offer Undo.
"""
import json
from contextlib import contextmanager
from pathlib import Path

import pytest

PRESETS = Path(__file__).resolve().parents[1] / 'frontend' / 'src' / 'lib' / 'theme' / 'presets.json'
THEMES_TS = Path(__file__).resolve().parents[1] / 'frontend' / 'src' / 'lib' / 'theme' / 'themes.ts'


@pytest.fixture
async def db(tmp_path):
    from odbms import DBMS

    from cognitrix.config import _ensure_schema

    db_file = str(tmp_path / 'themes.db')
    await DBMS.initialize_async('sqlite', database=db_file)
    await _ensure_schema()
    yield


async def _user(name, email):
    from cognitrix.models import User

    await User(name=name, email=email, password='x' * 20).save()
    return await User.find_one({'email': email})


@contextmanager
def _as(user=None, **kw):
    from cognitrix.tools.utils import ToolExecutionContext, reset_execution_context, set_execution_context

    token = set_execution_context(ToolExecutionContext(user_id=str(user.id) if user else None, **kw))
    try:
        yield
    finally:
        reset_execution_context(token)


async def _tool(**params):
    from cognitrix.tools.base import ToolManager

    tool = ToolManager.get_by_name('set_theme')
    return await tool.run(**params)


def _text(result) -> str:
    return getattr(result, 'text', None) or str(result)


# --- format -------------------------------------------------------------------

def test_built_in_ids_match_the_frontend_presets():
    from cognitrix import themes

    presets = json.loads(PRESETS.read_text())
    assert {p['id']: p['name'] for p in presets} == {k: v['name'] for k, v in themes.BUILT_IN_THEMES.items()}
    for preset in presets:
        assert tuple(m for m in ('light', 'dark') if preset.get(m)) == themes.BUILT_IN_THEMES[preset['id']]['modes']
        themes.clean_theme(preset)  # every preset is a valid theme file


def test_tokens_match_the_frontend():
    import re

    from cognitrix import themes

    match = re.search(r'export const TOKENS = \[([^\]]+)\]', THEMES_TS.read_text())
    assert match is not None
    frontend_tokens = tuple(re.findall(r"'([a-z0-9-]+)'", match.group(1)))
    assert frontend_tokens == themes.TOKENS
    assert 'ok-ink' in themes.TOKENS
    cleaned = themes.clean_theme({
        'name': 'Check',
        'light': {'background': '#ffffff', 'text': '#111111', 'accent': '#0047ff', 'colors': {'ok-ink': '#2f6814'}},
    })
    assert cleaned['light']['colors'] == {'ok-ink': '#2f6814'}


def test_clean_theme_tidies_and_checks():
    from cognitrix import themes

    out = themes.clean_theme({
        'name': '  Night Fall ', 'dark': {'background': '#1A1B26', 'text': 'c0caf5', 'accent': '#7af',
                                         'colors': {'danger': '#f7768e', 'line': 'rgba(255,255,255,.1)', 'nope': '#000'}},
        'contrast': 140, 'fonts': {'code': 'Fira Code', 'ui': ''},
    })
    assert out['id'] == 'night-fall'
    assert out['dark'] == {'background': '#1a1b26', 'text': '#c0caf5', 'accent': '#77aaff',
                           'colors': {'danger': '#f7768e', 'line': 'rgba(255,255,255,.1)'}}
    assert out['contrast'] == 100
    assert out['fonts'] == {'ui': None, 'code': 'Fira Code'}


@pytest.mark.parametrize('raw, reason', [
    ({'name': 'x'}, 'variant'),
    ({'name': 'x', 'dark': {'background': 'red', 'text': '#fff', 'accent': '#fff'}}, 'hex'),
    ({'name': 'x', 'dark': {'background': '#000', 'text': '#fff', 'accent': '#fff', 'colors': {'fg': 'url(x)'}}}, 'colour'),
    ({'name': 'x', 'light': {'background': '#000', 'text': '#fff', 'accent': '#fff'}, 'fonts': {'ui': "x'; } body{"}}, 'font'),
    ({'dark': {'background': '#000', 'text': '#fff', 'accent': '#fff'}}, 'name'),
    ({'format': 'other', 'name': 'x'}, 'Cognitrix'),
])
def test_bad_themes_are_refused(raw, reason):
    from cognitrix import themes

    with pytest.raises(themes.ThemeError) as err:
        themes.clean_theme(raw)
    assert reason in str(err.value)


# --- account state --------------------------------------------------------------

async def test_themes_are_per_person_and_picks_fall_back(db):
    from cognitrix import themes

    amy = await _user('Amy', 'amy@example.com')
    bob = await _user('Bob', 'bob@example.com')
    state = themes.project(await themes.get_settings(str(amy.id)))
    assert state == {'mode': '', 'light': 'signal', 'dark': 'signal', 'themes': [], 'artwork': {}, 'drawings': []}

    dusk = {'name': 'Dusk', 'dark': {'background': '#101018', 'text': '#eeeeee', 'accent': '#ff8800'}}
    theme, state = await themes.save_theme(str(amy.id), dusk)
    assert theme['id'] == 'dusk' and [t['id'] for t in state['themes']] == ['dusk']
    state = await themes.set_selection(str(amy.id), dark='dusk', mode='dark')
    assert (state['dark'], state['mode']) == ('dusk', 'dark')

    with pytest.raises(themes.ThemeError):
        await themes.set_selection(str(amy.id), light='dusk')  # no light version
    with pytest.raises(themes.ThemeError):
        await themes.save_theme(str(amy.id), {**dusk, 'id': 'nord'}, theme_id='nord')  # built-in id

    assert themes.project(await themes.get_settings(str(bob.id)))['themes'] == []

    state = await themes.delete_theme(str(amy.id), 'dusk')
    assert state['dark'] == 'signal' and state['themes'] == []


async def test_theme_api_round_trip(db):
    from fastapi import HTTPException

    from cognitrix.api.routes import themes as routes
    from cognitrix.common.security import AuthContext

    amy = await _user('Amy', 'amy@example.com')
    ctx = AuthContext(user=amy)
    out = await routes.put_custom_theme('sea', {'name': 'Sea', 'light': {'background': '#f0f8ff', 'text': '#102030', 'accent': '#0077cc'}}, ctx)
    assert out['theme']['id'] == 'sea'
    out = await routes.put_theme(routes.Selection(light='sea', mode='system'), ctx)
    assert out['light'] == 'sea' and out['mode'] == 'system'
    with pytest.raises(HTTPException) as err:
        await routes.put_theme(routes.Selection(mode='purple'), ctx)
    assert err.value.status_code == 400
    assert (await routes.get_theme(ctx))['light'] == 'sea'


# --- Set Theme tool --------------------------------------------------------------

async def test_set_theme_tool_applies_lists_and_creates(db):
    from cognitrix import themes

    amy = await _user('Amy', 'amy@example.com')
    with _as(amy):
        listed = _text(await _tool(action='list'))
        assert 'Tokyo Night' in listed and 'light: Signal' in listed

        done = _text(await _tool(action='apply', theme='tokyo night', mode='dark'))
        assert done.startswith('Theme changed: Tokyo Night')
        previous = json.loads(done.split('Previous: ', 1)[1].split('\n', 1)[0])
        assert previous == {'mode': '', 'light': 'signal', 'dark': 'signal'}
        state = themes.project(await themes.get_settings(str(amy.id)))
        assert (state['light'], state['dark'], state['mode']) == ('tokyo-night', 'tokyo-night', 'dark')

        made = _text(await _tool(action='create', name='Forest', dark_background='#0f1a14',
                                 dark_text='#e0f0e6', dark_accent='#5ad17a'))
        assert made.startswith('Theme changed: Forest')
        assert json.loads(made.split('Previous: ', 1)[1].split('\n', 1)[0])['created'] == 'forest'
        state = themes.project(await themes.get_settings(str(amy.id)))
        assert state['dark'] == 'forest' and state['light'] == 'tokyo-night' and state['mode'] == 'dark'

        again = _text(await _tool(action='create', name='Forest', dark_background='#0f1a14',
                                  dark_text='#e0f0e6', dark_accent='#ff0000'))
        assert again.startswith('Theme changed: Forest')
        undo = json.loads(again.split('Previous: ', 1)[1].split('\n', 1)[0])
        assert undo['theme']['dark']['accent'] == '#5ad17a' and 'created' not in undo
        state = themes.project(await themes.get_settings(str(amy.id)))
        assert len(state['themes']) == 1 and state['themes'][0]['dark']['accent'] == '#ff0000'

        assert 'mode: light' in _text(await _tool(action='mode', mode='light'))
        assert 'no theme' in _text(await _tool(action='apply', theme='Barbie')).lower()
        assert 'all three' in _text(await _tool(action='create', name='Half', light_background='#ffffff'))


async def test_set_theme_needs_a_person(db):
    with _as():
        assert 'signed-in' in _text(await _tool(action='list'))


def test_set_theme_does_not_ask_first():
    from cognitrix.safety.destructive_ops import _KNOWN_LOW

    assert 'set_theme' in _KNOWN_LOW


# --- artwork ----------------------------------------------------------------------

ARTWORK_TS = Path(__file__).resolve().parents[1] / 'frontend' / 'src' / 'lib' / 'theme' / 'artwork.ts'


def test_artwork_names_match_the_frontend():
    import re

    from cognitrix import themes

    block = re.search(r'ARTWORK_NAMES: Record<string, string> = \{([^}]*)\}', ARTWORK_TS.read_text()).group(1)
    names = dict(re.findall(r"'?([\w-]+)'?: '([^']+)'", block))
    assert names == themes.ARTWORK_NAMES
    presets = {p['id']: p['artwork']['id'] for p in json.loads(PRESETS.read_text())}
    assert presets == {k: v['artwork'] for k, v in themes.BUILT_IN_THEMES.items()}


def test_artwork_svg_is_cleaned_to_plain_shapes():
    from cognitrix import themes

    dirty = (
        '<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink" viewBox="0 0 400 160" onload="x()">'
        '<script>alert(1)</script><style>*{}</style><foreignObject><div/></foreignObject>'
        '<image href="https://evil.example/a.png"/><use xlink:href="#a"/><text>hi</text>'
        '<a href="javascript:x"><rect width="9" height="9"/></a>'
        '<circle cx="10" cy="10" r="5" fill="text" onclick="x()" style="stroke:accent; opacity:.5"/>'
        '<rect x="1" y="1" width="2" height="2" fill="url(https://evil)" stroke="red" transform="rotate(4) url(x)"/>'
        '<path d="M0 0 L10 10 Z" fill="#ABC" mask="url(#m)" filter="url(http://x)"/>'
        '</svg>')
    clean = themes.clean_artwork_svg(dirty)
    assert clean == ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 400 160">'
                     '<circle cx="10" cy="10" r="5" fill="fg" stroke="accent" opacity=".5"/>'
                     '<rect x="1" y="1" width="2" height="2"/>'
                     '<path d="M0 0 L10 10 Z" fill="#abc" mask="url(#m)"/></svg>')
    # Cleaning is stable, so the frontend can clean what the server sends again.
    assert themes.clean_artwork_svg(clean) == clean


@pytest.mark.parametrize('svg, reason', [
    ('', 'empty'),
    ('<svg viewBox="0 0 4 4"><circle r="1"/>' + ' ' * 30000 + '</svg>', 'too large'),
    ('<!DOCTYPE svg [<!ENTITY a "aaaa">]><svg viewBox="0 0 4 4">&a;</svg>', 'DOCTYPE'),
    ('<html><body/></html>', '<svg>'),
    ('<svg><circle r="1"/></svg>', 'viewBox'),
    ('<svg viewBox="0 0 4 4"><script>x</script></svg>', 'Nothing'),
    ('not xml', 'not valid'),
])
def test_bad_artwork_is_refused(svg, reason):
    from cognitrix import themes

    with pytest.raises(themes.ThemeError, match=reason):
        themes.clean_artwork_svg(svg)


def test_theme_files_carry_artwork():
    from cognitrix import themes

    base = {'name': 'Dusk', 'dark': {'background': '#101018', 'text': '#eeeeee', 'accent': '#ff8800'}}
    assert themes.clean_theme({**base, 'artwork': {'id': 'aurora', 'strength': 140}})['artwork'] == {'id': 'aurora', 'strength': 100}
    drawn = themes.clean_theme({**base, 'artwork': {'svg': '<svg viewBox="0 0 4 4"><circle r="1" fill="accent"/></svg>'}})
    assert drawn['artwork']['name'] == 'Your drawing' and 'fill="accent"' in drawn['artwork']['svg']
    with pytest.raises(themes.ThemeError, match='Unknown artwork'):
        themes.clean_theme({**base, 'artwork': {'id': 'mona-lisa'}})


async def test_artwork_choices_are_per_person(db):
    from cognitrix import themes

    amy = await _user('Amy', 'amy@example.com')
    bob = await _user('Bob', 'bob@example.com')
    state = await themes.set_artwork(str(amy.id), 'nord', {'id': 'skyline'})
    assert state['artwork'] == {'nord': {'id': 'skyline'}}
    assert themes.project(await themes.get_settings(str(bob.id)))['artwork'] == {}
    row = await themes.get_settings(str(amy.id))
    assert themes.theme_artwork('nord', row) == {'id': 'skyline'}
    assert themes.theme_artwork('solarized', row) == {'id': 'dunes'}
    assert (await themes.set_artwork(str(amy.id), 'nord', None))['artwork'] == {}
    with pytest.raises(themes.ThemeError, match='no theme'):
        await themes.set_artwork(str(amy.id), 'barbie', {'id': 'none'})

    # Deleting a theme drops its artwork choice too.
    await themes.save_theme(str(amy.id), {'name': 'Dusk', 'dark': {'background': '#101018', 'text': '#eeeeee', 'accent': '#ff8800'}})
    await themes.set_artwork(str(amy.id), 'dusk', {'id': 'blueprint'})
    assert 'dusk' not in (await themes.delete_theme(str(amy.id), 'dusk'))['artwork']


async def test_theme_artwork_api(db):
    from httpx import ASGITransport, AsyncClient

    from cognitrix.api.main import app
    from cognitrix.common.security import AuthContext, jwt_only

    amy = await _user('Amy', 'amy@example.com')
    app.dependency_overrides[jwt_only] = lambda: AuthContext(user=amy)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url='http://test') as client:
            res = await client.put('/api/v1/theme/artwork/signal', json={'svg': '<svg viewBox="0 0 4 4"><rect width="4" height="2" fill="warn"/><script/></svg>', 'name': 'Bar'})
            assert res.status_code == 200, res.text
            assert res.json()['artwork']['signal']['name'] == 'Bar'
            assert '<script' not in res.json()['artwork']['signal']['svg']
            assert (await client.put('/api/v1/theme/artwork/signal', json={'id': 'nope'})).status_code == 400
            assert (await client.delete('/api/v1/theme/artwork/signal')).json()['artwork'] == {}
    finally:
        app.dependency_overrides.pop(jwt_only, None)


async def test_fitting_artwork_follows_the_name_then_the_accent():
    from cognitrix.tools.theme import fitting_artwork

    assert fitting_artwork('Desert Sunset') == 'dunes'
    assert fitting_artwork('Tokyo Night') == 'skyline'
    assert fitting_artwork('Arctic') == 'aurora'
    assert fitting_artwork('Cozy cat') == 'moon-cat'
    assert fitting_artwork('Hacker terminal') == 'blueprint'
    assert fitting_artwork('Mine', '#ff9b40') == 'dunes'
    assert fitting_artwork('Mine', '#2fb3a0') == 'aurora'
    assert fitting_artwork('Mine', '#3060ff') == 'skyline'
    assert fitting_artwork('Mine', '#c060ff') == 'moon-cat'
    assert fitting_artwork('Mine', '#808080') == 'halftone'


async def test_set_theme_tool_draws_and_picks_artwork(db):
    from cognitrix import themes

    amy = await _user('Amy', 'amy@example.com')
    lighthouse = ('<svg viewBox="0 0 400 160"><path d="M216 128L222 70H242L248 128Z" fill="text"/>'
                  '<rect x="224" y="52" width="16" height="12" fill="warn"/></svg>')
    with _as(amy):
        await _tool(action='apply', theme='nord', mode='dark')
        assert 'Artwork: Nord: Aurora' in _text(await _tool(action='list'))

        drawn = _text(await _tool(action='artwork', svg=lighthouse, name='Lighthouse'))
        assert drawn.startswith('Theme changed: Lighthouse artwork on Nord')
        assert json.loads(drawn.split('Previous: ', 1)[1].split('\n', 1)[0])['artwork'] == {'nord': None}
        state = themes.project(await themes.get_settings(str(amy.id)))
        assert state['artwork']['nord']['name'] == 'Lighthouse' and state['dark'] == 'nord'

        picked = _text(await _tool(action='artwork', artwork='Moon cat', theme='solarized'))
        assert picked.startswith('Theme changed: Moon cat artwork on Solarized')
        hidden = _text(await _tool(action='artwork', artwork='none'))
        assert json.loads(hidden.split('Previous: ', 1)[1].split('\n', 1)[0])['artwork']['nord']['name'] == 'Lighthouse'
        assert 'no artwork' in _text(await _tool(action='artwork', artwork='Mona Lisa')).lower()
        assert 'not valid' in _text(await _tool(action='artwork', svg='<svg nope')).lower()


async def test_drawings_survive_picking_other_artwork(db):
    """A drawing is never lost: picking other artwork, replacing or deleting its theme keeps it saved."""
    from cognitrix import themes

    amy = await _user('Amy', 'amy@example.com')
    uid = str(amy.id)
    pumpkin = '<svg viewBox="0 0 400 160"><circle cx="200" cy="120" r="30" fill="warn"/></svg>'
    bat = '<svg viewBox="0 0 400 160"><path d="M10 10L20 20Z" fill="violet"/></svg>'

    await themes.set_artwork(uid, 'nord', {'svg': pumpkin, 'name': 'Pumpkin'})
    state = await themes.set_artwork(uid, 'nord', {'id': 'blueprint'})
    assert state['artwork']['nord'] == {'id': 'blueprint'}
    assert [d['name'] for d in state['drawings']] == ['Pumpkin']
    # Picking it again from the library brings it back.
    key = state['drawings'][0]['key']
    state = await themes.set_artwork(uid, 'nord', {'svg': state['drawings'][0]['svg'], 'name': 'Pumpkin'})
    assert state['artwork']['nord']['name'] == 'Pumpkin' and len(state['drawings']) == 1

    # A theme's own drawing is kept too, even after the theme is deleted.
    dusk = {'name': 'Dusk', 'dark': {'background': '#101018', 'text': '#eeeeee', 'accent': '#ff8800'},
            'artwork': {'svg': bat, 'name': 'Bat'}}
    _, state = await themes.save_theme(uid, dusk)
    assert [d['name'] for d in state['drawings']] == ['Bat', 'Pumpkin']
    state = await themes.delete_theme(uid, 'dusk')
    assert [d['name'] for d in state['drawings']] == ['Bat', 'Pumpkin']
    assert themes.find_drawing('bat', await themes.get_settings(uid))['name'] == 'Bat'

    # Removing from the library; one still in use stays listed.
    bat_key = state['drawings'][0]['key']
    assert [d['name'] for d in (await themes.delete_drawing(uid, bat_key))['drawings']] == ['Pumpkin']
    assert [d['name'] for d in (await themes.delete_drawing(uid, key))['drawings']] == ['Pumpkin']


async def test_drawings_in_use_before_the_library_are_kept(db):
    """Rows saved before drawings were kept: the drawing in use joins the library on the next change."""
    from cognitrix import themes

    amy = await _user('Amy', 'amy@example.com')
    uid = str(amy.id)
    art = themes.clean_artwork({'svg': '<svg viewBox="0 0 4 4"><circle r="1" fill="accent"/></svg>', 'name': 'Old'})
    await themes._save(uid, {'artwork': json.dumps({'nord': art})})
    state = await themes.set_artwork(uid, 'nord', {'id': 'skyline'})
    assert [d['name'] for d in state['drawings']] == ['Old']


async def test_set_theme_create_keeps_its_drawing_and_reuses_saved_ones(db):
    from cognitrix import themes

    amy = await _user('Amy', 'amy@example.com')
    pumpkin = '<svg viewBox="0 0 400 160"><circle cx="200" cy="120" r="30" fill="warn"/></svg>'
    with _as(amy):
        made = _text(await _tool(action='create', name='Haunted Harvest', dark_background='#15111c',
                                 dark_text='#fff1dd', dark_accent='#ff9b40', svg=pumpkin))
        assert made.startswith('Theme changed: Haunted Harvest')
        state = themes.project(await themes.get_settings(str(amy.id)))
        own = next(t for t in state['themes'] if t['id'] == 'haunted-harvest')
        assert own['artwork']['name'] == 'Haunted Harvest' and 'fill="warn"' in own['artwork']['svg']
        assert [d['name'] for d in state['drawings']] == ['Haunted Harvest']

        await _tool(action='artwork', artwork='blueprint', theme='haunted-harvest')
        assert 'Saved drawings (name, key): Haunted Harvest (' in _text(await _tool(action='list'))
        key = themes.project(await themes.get_settings(str(amy.id)))['drawings'][0]['key']
        assert f'Haunted Harvest ({key})' in _text(await _tool(action='list'))
        back = _text(await _tool(action='artwork', artwork='Haunted Harvest', theme='haunted-harvest'))
        assert back.startswith('Theme changed: Haunted Harvest artwork on Haunted Harvest')


def test_artwork_transforms_do_not_backtrack():
    import time

    from cognitrix import themes

    assert themes.clean_artwork_attribute('transform', 'translate(10 20) rotate(45), scale(2)') == 'translate(10 20) rotate(45), scale(2)'
    start = time.monotonic()
    assert themes.clean_artwork_attribute('transform', 'scale()' + ' scale()' * 400 + '!') is None
    assert time.monotonic() - start < 0.5


async def test_themes_agents_make_always_get_artwork(db):
    """Asked to make or change a theme, the agent gives it artwork without being asked."""
    from cognitrix import themes

    amy = await _user('Amy', 'amy@example.com')
    uid = str(amy.id)
    hill = '<svg viewBox="0 0 400 160"><path d="M0 160 Q200 60 400 160Z" fill="accent"/></svg>'
    with _as(amy):
        # No drawing given: the closest built-in one, and the agent is told to draw one next.
        made = _text(await _tool(action='create', name='Desert Sunset', dark_background='#1a120c',
                                 dark_text='#fff1dd', dark_accent='#ff9b40'))
        first, note = made.split('\n', 1)
        assert first.startswith('Theme changed: Desert Sunset') and json.loads(first.split('Previous: ', 1)[1])
        assert 'Dunes' in note and 'action "artwork"' in note and 'theme "Desert Sunset"' in note
        state = themes.project(await themes.get_settings(uid))
        assert state['themes'][0]['artwork'] == {'id': 'dunes'}

        # Its drawing then goes on.
        drawn = _text(await _tool(action='artwork', svg=hill, name='Hill', theme='Desert Sunset'))
        assert drawn.startswith('Theme changed: Hill artwork') and '\n' not in drawn

        # With a drawing: no note, and changing the colours later keeps it.
        made = _text(await _tool(action='create', name='Hills', light_background='#ffffff',
                                 light_text='#111111', light_accent='#2a7', svg=hill))
        assert '\n' not in made
        again = _text(await _tool(action='create', name='Hills', light_background='#fafafa',
                                  light_text='#111111', light_accent='#2a7'))
        assert '\n' not in again
        hills = next(t for t in themes.project(await themes.get_settings(uid))['themes'] if t['id'] == 'hills')
        assert hills['artwork']['name'] == 'Hills'

        # A broken drawing keeps the theme, with a built-in drawing and a note to fix it.
        broken = _text(await _tool(action='create', name='Broken', dark_background='#000000',
                                   dark_text='#ffffff', dark_accent='#3060ff', svg='<svg nope'))
        assert broken.startswith('Theme changed: Broken') and 'was not used' in broken
        broken_theme = next(t for t in themes.project(await themes.get_settings(uid))['themes'] if t['id'] == 'broken')
        assert broken_theme['artwork'] == {'id': 'skyline'}

        # A new choice for a theme replaces artwork picked for it before (Undo brings that back).
        await _tool(action='artwork', artwork='blueprint', theme='hills')
        swapped = _text(await _tool(action='create', name='Hills', light_background='#fafafa',
                                    light_text='#111111', light_accent='#2a7', artwork='none'))
        assert json.loads(swapped.split('Previous: ', 1)[1])['artwork'] == {'hills': {'id': 'blueprint'}}
        row = await themes.get_settings(uid)
        assert themes.theme_artwork('hills', row) == {'id': 'none'}

        # Asked for no artwork: none, and no note.
        plain = _text(await _tool(action='create', name='Plain', dark_background='#000000',
                                  dark_text='#ffffff', dark_accent='#888888', artwork='none'))
        assert '\n' not in plain

        # Applying a theme with no artwork (made before this) asks for a drawing; built-ins have their own.
        row = await themes.get_settings(uid)
        custom = json.loads(row.themes)
        custom.append({'name': 'Old', 'id': 'old', 'contrast': 50,
                       'dark': {'background': '#000000', 'text': '#ffffff', 'accent': '#ff0000'}})
        await themes._save(uid, {'themes': json.dumps(custom)})
        assert 'no artwork yet' in _text(await _tool(action='apply', theme='Old'))
        assert '\n' not in _text(await _tool(action='apply', theme='Nord'))


ANIMATED_DIRTY = (
    '<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink" viewBox="0 0 400 160">'
    '<circle cx="10" cy="10" r="2" fill="text">'
    '<animate attributeName="opacity" values="0.2; 0.9;0.2" dur="6s" begin="0s;b.end+1s" repeatCount="indefinite"/>'
    '<animate attributeName="fill" values="accent;violet" dur="8s" fill="freeze"/>'
    '<animate attributeName="href" to="javascript:x" dur="1s"/>'
    '<set attributeName="fill" to="url(https://evil)" begin="click"/>'
    '<animate attributeName="r" from="1" to="javascript:x" dur="1s" onbegin="x()"/>'
    '<animate xlink:href="#other" attributeName="cx" to="20" dur="2s"><script>x</script></animate>'
    '</circle>'
    '<g><animateTransform attributeName="transform" type="rotate" values="0 200 80;360 200 80" dur="30s"'
    ' repeatCount="indefinite"/><animateTransform type="matrix" to="url(x)" dur="2s"/></g>'
    '<path d="M0 0L9 9"><animateMotion id="b" path="M0 0 L 10 10" dur="12s" rotate="auto" keyPoints="0;1"'
    ' keyTimes="0;1" calcMode="linear"/></path>'
    '</svg>')
ANIMATED_CLEAN = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 400 160">'
    '<circle cx="10" cy="10" r="2" fill="fg">'
    '<animate attributeName="opacity" values="0.2;0.9;0.2" dur="6s" begin="0s;b.end+1s" repeatCount="indefinite"/>'
    '<animate attributeName="fill" values="accent;violet" dur="8s" fill="freeze"/>'
    '<set attributeName="fill"/>'
    '<animate attributeName="r" from="1" dur="1s"/>'
    '<animate attributeName="cx" to="20" dur="2s"/>'
    '</circle>'
    '<g><animateTransform attributeName="transform" type="rotate" values="0 200 80;360 200 80" dur="30s"'
    ' repeatCount="indefinite"/><animateTransform dur="2s"/></g>'
    '<path d="M0 0L9 9"><animateMotion id="b" path="M0 0 L 10 10" dur="12s" rotate="auto" keyPoints="0;1"'
    ' keyTimes="0;1" calcMode="linear"/></path>'
    '</svg>')


def test_artwork_keeps_safe_animation():
    from cognitrix import themes

    clean = themes.clean_artwork_svg(ANIMATED_DIRTY)
    assert clean == ANIMATED_CLEAN
    assert themes.clean_artwork_svg(clean) == clean
    # Nothing that points outside, runs code, or animates an attribute a drawing can't set survives.
    for bad in ('href', 'javascript', 'evil', 'script', 'onbegin', 'click', 'matrix'):
        assert bad not in clean


async def test_restore_snapshot_is_single_write_and_checks_version(db, monkeypatch):
    from cognitrix import themes

    amy = await _user('Amy', 'amy@example.com')
    uid = str(amy.id)
    star = '<svg viewBox="0 0 400 160"><circle cx="200" cy="80" r="12" fill="accent"/></svg>'
    moon = '<svg viewBox="0 0 400 160"><circle cx="100" cy="60" r="18" fill="warn"/></svg>'

    # Establish initial custom theme, drawing, artwork override, and selection.
    orig_theme, _ = await themes.save_theme(uid, {
        'name': 'Forest',
        'dark': {'background': '#0f1a14', 'text': '#e0f0e6', 'accent': '#5ad17a'},
        'artwork': {'svg': star, 'name': 'Star'},
    })
    await themes.set_artwork(uid, 'forest', {'svg': moon, 'name': 'Moon'})
    await themes.set_selection(uid, dark='forest', mode='dark')

    # Simulate an overwrite + new theme + selection change.
    await themes.save_theme(uid, {
        'name': 'Forest',
        'dark': {'background': '#0f1a14', 'text': '#e0f0e6', 'accent': '#ff0000'},
        'artwork': {'id': 'none'},
    }, theme_id='forest')
    await themes.save_theme(uid, {
        'name': 'Extra',
        'light': {'background': '#ffffff', 'text': '#111111', 'accent': '#0066ff'},
    })
    await themes.set_artwork(uid, 'forest', None)
    await themes.set_selection(uid, light='extra', dark='nord', mode='light')

    row_before_restore = await themes.get_settings(uid)
    v_before = themes.row_version(row_before_restore)
    assert v_before >= 1

    # Stale expected_version fails without modifying the database.
    with pytest.raises(themes.ThemeVersionConflict):
        await themes.restore_snapshot(
            uid,
            {'mode': 'dark', 'light': 'signal', 'dark': 'forest', 'theme': orig_theme},
            expected_version=v_before - 1,
        )
    assert themes.row_version(await themes.get_settings(uid)) == v_before
    assert themes.project(await themes.get_settings(uid))['mode'] == 'light'

    # Single-write restore_snapshot restores theme, artwork override, selection, and removes created theme in ONE _save.
    save_calls = 0
    real_save = themes._save

    async def spy_save(*args, **kwargs):
        nonlocal save_calls
        save_calls += 1
        return await real_save(*args, **kwargs)

    monkeypatch.setattr(themes, '_save', spy_save)
    restored = await themes.restore_snapshot(
        uid,
        {
            'mode': 'dark',
            'light': 'signal',
            'dark': 'forest',
            'created': 'extra',
            'theme': orig_theme,
            'artwork': {'forest': {'svg': moon, 'name': 'Moon'}},
        },
        expected_version=v_before,
    )
    assert save_calls == 1
    assert themes.row_version(await themes.get_settings(uid)) == v_before + 1
    assert (restored['mode'], restored['light'], restored['dark']) == ('dark', 'signal', 'forest')
    assert [t['id'] for t in restored['themes']] == ['forest']
    assert restored['themes'][0]['dark']['accent'] == '#5ad17a'
    assert restored['artwork']['forest']['name'] == 'Moon'
    assert {'Star', 'Moon'} <= {d['name'] for d in restored['drawings']}


@pytest.mark.sqlite_only
async def test_theme_settings_legacy_table_migration_adds_version_column(tmp_path):
    from odbms import DBMS

    from cognitrix import themes
    from cognitrix.config import _ensure_schema
    from cognitrix.db import sql

    db_file = str(tmp_path / 'legacy_themes.db')
    await DBMS.initialize_async('sqlite', database=db_file)
    # Create an older theme_settings table without the `version` column and seed one row.
    await sql.run(
        "CREATE TABLE theme_settings ("
        "id TEXT PRIMARY KEY, user_id TEXT, mode TEXT, light_theme TEXT, dark_theme TEXT, "
        "themes TEXT, artwork TEXT, drawings TEXT, created_at TEXT, updated_at TEXT)"
    )
    await sql.run(
        "INSERT INTO theme_settings (id, user_id, mode, light_theme, dark_theme, themes, artwork, drawings) "
        "VALUES (:id, :user_id, :mode, :light, :dark, :themes, :artwork, :drawings)",
        {
            'id': 'ts-legacy-1',
            'user_id': 'u-legacy',
            'mode': 'dark',
            'light': 'signal',
            'dark': 'nord',
            'themes': '[]',
            'artwork': '{}',
            'drawings': '[]',
        },
    )

    await _ensure_schema()

    row = await themes.get_settings('u-legacy')
    assert themes.row_version(row) == 0
    # CAS write expecting version 0 succeeds and bumps to 1.
    updated = await themes._save('u-legacy', {'mode': 'light'}, expected_version=0)
    assert themes.row_version(updated) == 1
    assert updated.mode == 'light'

    # Coerces explicit None version to 0 defensively.
    none_row = themes.ThemeSettings(user_id='u-none', version=None)
    assert none_row.version == 0
    assert themes.row_version(none_row) == 0
