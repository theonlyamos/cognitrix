"""Manage Paired Computers agent tool (cognitrix/tools/paired.py)."""
from __future__ import annotations

import pytest

from cognitrix.computer.paired import store
from cognitrix.computer.paired.hub import hub
from cognitrix.tools.paired import manage_paired_computers
from cognitrix.tools.utils import ToolExecutionContext, set_execution_context
from tests.test_paired_pc import _paired_pc, _wait, db, server  # noqa: F401  (fixtures)


async def _run(**kw):
    fn = getattr(manage_paired_computers, 'run', None) or getattr(manage_paired_computers, 'func', None) \
        or manage_paired_computers
    return await fn(**kw)


def _text(out):
    return str(getattr(out, 'text', None) or getattr(out, 'content', None) or out)


@pytest.fixture
def as_u1(monkeypatch):
    from cognitrix.tools import access

    monkeypatch.setattr(access, '_person', lambda parent: 'u1')
    monkeypatch.setattr(hub, 'serving', True)
    yield
    set_execution_context(ToolExecutionContext())


async def test_list_rename_and_unpair(server, tmp_path, as_u1, monkeypatch):  # noqa: F811
    from cognitrix.common import addresses
    from cognitrix.computer.paired.connector import load_config

    monkeypatch.setattr(addresses, 'private_url', lambda: 'https://studio.tail1234.ts.net')
    view, connector, shared = await _paired_pc(server, tmp_path)
    try:
        listed = _text(await _run(action='list'))
        assert 'Kofi desktop' in listed and 'online' in listed and str(shared) in listed
        assert 'Tailscale private address' in listed and 'https://studio.tail1234.ts.net' in listed

        assert 'Renamed' in _text(await _run(action='rename', computer='kofi desktop', name='Studio PC'))
        assert 'Studio PC' in _text(await _run(action='list'))

        missing = await _run(action='unpair', computer='Nope')
        assert 'No paired computer called Nope' in _text(missing)
        assert 'Unpaired Studio PC' in _text(await _run(action='unpair', computer=view['device_id']))
        assert await store.devices_of('u1') == []
        assert await _wait(lambda: connector.status == 'unpaired')
        assert not load_config().get('token')
    finally:
        await connector.stop()


async def test_pair_code_gives_the_command_with_the_tailnet_address(db, as_u1, monkeypatch):  # noqa: F811
    from cognitrix.common import addresses

    monkeypatch.setattr(addresses, 'private_url', lambda: 'https://studio.tail1234.ts.net')
    monkeypatch.setattr(addresses, 'configured', lambda: '')
    text = _text(await _run(action='pair_code'))
    code = next(c for c in store._codes.values() if c.user_id == 'u1').code
    assert f'cognitrix connect https://studio.tail1234.ts.net --code {code} --folder' in text
    assert store.code_status('u1', code)['status'] == 'waiting'


async def test_someone_elses_computer_is_not_found(server, tmp_path, as_u1, monkeypatch):  # noqa: F811
    from cognitrix.tools import access

    view, connector, _shared = await _paired_pc(server, tmp_path)
    try:
        monkeypatch.setattr(access, '_person', lambda parent: 'u2')
        assert 'No paired computer' in _text(await _run(action='unpair', computer=view['device_id']))
        assert len(await store.devices_of('u1')) == 1
    finally:
        await connector.stop()


async def test_a_task_worker_goes_through_the_web_process(server, tmp_path, as_u1, monkeypatch):  # noqa: F811
    view, connector, _shared = await _paired_pc(server, tmp_path)
    try:
        monkeypatch.setenv('COGNITRIX_INTERNAL_URL', server.url)
        monkeypatch.setattr(hub, 'serving', False)
        assert 'Kofi desktop' in _text(await _run(action='list'))
    finally:
        await connector.stop()


async def test_unknown_action(db, as_u1):  # noqa: F811
    assert 'Unknown action' in _text(await _run(action='approve_request'))


def test_only_unpair_asks():
    from cognitrix.safety.destructive_ops import DestructiveOpDetector, RiskLevel

    detector = DestructiveOpDetector()
    assert detector.analyze('manage_paired_computers', {'action': 'unpair', 'computer': 'Studio'}).risk_level \
        == RiskLevel.MEDIUM
    for action in ('list', 'pair_code', 'rename', 'deny_request'):
        assert detector.analyze('manage_paired_computers', {'action': action}).risk_level == RiskLevel.LOW
