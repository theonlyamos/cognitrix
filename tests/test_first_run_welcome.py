"""First run (start fresh here) and the desktop app opening straight in (cognitrix/api/routes/auth.py)."""
import json
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from tests.test_session_ownership_routes import _initialize_routes_db

TOKEN = 'app-window-token'


@pytest.fixture
async def fresh(tmp_path, monkeypatch):
    from cognitrix import signins
    from cognitrix.models import User
    from cognitrix.models.sign_in import SignIn, SignInCode

    for name in ('COGNITRIX_ALLOW_SIGNUP', 'COGNITRIX_OPEN_THIS_DEVICE', 'COGNITRIX_DESKTOP', 'COGNITRIX_DESKTOP_TOKEN'):
        monkeypatch.delenv(name, raising=False)
    await _initialize_routes_db(tmp_path)
    for model in (User, SignIn, SignInCode):
        await model.create_table_async()
    signins._checks.clear()

    async def no_setup():
        return False
    from cognitrix.api.routes import auth
    monkeypatch.setattr(auth, '_server_setup_pending', no_setup)
    return monkeypatch


def _desktop(monkeypatch):
    monkeypatch.setenv('COGNITRIX_DESKTOP', '1')
    monkeypatch.setenv('COGNITRIX_DESKTOP_TOKEN', TOKEN)


def _request(token=None, ip='127.0.0.1'):
    headers = {'user-agent': 'Tauri'}
    if token:
        headers['X-Cognitrix-Desktop-Token'] = token
    return SimpleNamespace(headers=headers, client=SimpleNamespace(host=ip), query_params={},
                           base_url='http://127.0.0.1:8000/', url=SimpleNamespace(hostname='127.0.0.1'))


def _body(res):
    return json.loads(res.body)


async def test_app_window_needs_only_a_name_and_then_opens_straight_in(fresh):
    from cognitrix.api.routes import auth
    _desktop(fresh)

    opts = await auth.auth_options(request=_request(TOKEN))
    assert opts['first_run'] is True and opts['open_here'] is False

    made = _body(await auth.start_here(auth.StartHere(name='Ama'), _request(TOKEN)))
    assert made['user']['name'] == 'Ama' and made['user']['is_admin'] is True
    assert made['access_token']

    opts = await auth.auth_options(request=_request(TOKEN))
    assert opts['first_run'] is False and opts['open_here'] is True
    opened = _body(await auth.open_this_device(_request(TOKEN)))
    assert opened['user']['email'] == auth.LOCAL_EMAIL

    with pytest.raises(HTTPException) as again:  # only once
        await auth.start_here(auth.StartHere(name='Kofi'), _request(TOKEN))
    assert again.value.status_code == 409


async def test_a_browser_must_choose_an_email_and_password(fresh):
    from cognitrix.api.routes import auth
    _desktop(fresh)

    for req in (_request(), _request('wrong-token'), _request(TOKEN, ip='192.168.1.9')):
        with pytest.raises(HTTPException) as no:
            await auth.start_here(auth.StartHere(name='Ama'), req)
        assert no.value.status_code == 400
    with pytest.raises(HTTPException):
        await auth.start_here(auth.StartHere(name='Ama', email='ama@example.com', password='short'), _request())
    made = _body(await auth.start_here(
        auth.StartHere(name='Ama', email='Ama@Example.com', password='long-enough-1'), _request()))
    assert made['user']['email'] == 'ama@example.com'


async def test_only_the_app_window_opens_without_signing_in(fresh):
    from cognitrix.api.routes import auth
    _desktop(fresh)
    await auth.start_here(auth.StartHere(name='Ama'), _request(TOKEN))

    for req in (_request(), _request('nope'), _request(TOKEN, ip='100.64.0.7')):
        with pytest.raises(HTTPException) as no:
            await auth.open_this_device(req)
        assert no.value.status_code == 403

    fresh.setenv('COGNITRIX_OPEN_THIS_DEVICE', '0')
    assert (await auth.auth_options(request=_request(TOKEN)))['open_here'] is False
    with pytest.raises(HTTPException):
        await auth.open_this_device(_request(TOKEN))


async def test_not_on_a_server_or_with_several_people(fresh):
    from cognitrix.api.routes import auth
    from cognitrix.common.utils import Utils
    from cognitrix.models import User

    # Not the desktop app: never.
    await User(name='Ama', email='ama@example.com', password=Utils.hash_password('long-enough-1')).save()
    with pytest.raises(HTTPException):
        await auth.open_this_device(_request(TOKEN))

    _desktop(fresh)
    await User(name='Kofi', email='kofi@example.com', password=Utils.hash_password('long-enough-1')).save()
    assert (await auth.auth_options(request=_request(TOKEN)))['open_here'] is False
    with pytest.raises(HTTPException) as several:
        await auth.open_this_device(_request(TOKEN))
    assert several.value.status_code == 409


async def test_nearby_is_first_run_only(fresh):
    from cognitrix.api.routes import auth
    from cognitrix.devices import service as service_mod

    class Fake:
        async def find(self):
            return [{'device': 'd1', 'name': 'Studio PC', 'address': '192.168.1.20:48215', 'via': 'network',
                     'pairing': True, 'version': '0.7.1'}]
    fresh.setattr(service_mod, 'service', lambda: Fake())
    found = (await auth.nearby_devices())['found']
    assert found == [{'device': 'd1', 'name': 'Studio PC', 'address': '192.168.1.20:48215', 'via': 'network',
                      'pairing': True}]

    _desktop(fresh)
    await auth.start_here(auth.StartHere(name='Ama'), _request(TOKEN))
    with pytest.raises(HTTPException):
        await auth.nearby_devices()


async def test_closed_sign_up_blocks_first_run(fresh):
    from cognitrix.api.routes import auth
    _desktop(fresh)
    fresh.setenv('COGNITRIX_ALLOW_SIGNUP', '0')
    with pytest.raises(HTTPException) as closed:
        await auth.start_here(auth.StartHere(name='Ama'), _request(TOKEN))
    assert closed.value.status_code == 403
