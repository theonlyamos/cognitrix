"""P4 web approval bridge: prompt→resolve, bypass, and cross-user isolation."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from cognitrix.safety.approval_gate import (
    _WEB_PENDING,
    ApprovalGate,
    ToolCall,
    resolve_web_approval,
    web_turn_ctx,
)
from cognitrix.safety.destructive_ops import RiskAssessment, RiskLevel


def _high_risk():
    return RiskAssessment(risk_level=RiskLevel.HIGH, categories=['code_execution'], details='rm -rf')


def test_web_approval_emits_and_resolves():
    async def run():
        gate = ApprovalGate()
        emitted = []

        async def emit(payload):
            emitted.append(payload)
            # Browser "approves" — resolve the pending future.
            resolve_web_approval(payload['request_id'], approved=True, user_key='u1')

        token = web_turn_ctx.set({'emit': emit, 'session_id': 's1', 'bypass': False, 'user_key': 'u1'})
        try:
            result = await gate.check_approval(
                ToolCall('Bash', {'command': 'rm x'}), _high_risk(),
                interface='web', timeout=5, scope='u1',
            )
        finally:
            web_turn_ctx.reset(token)
        return result, emitted

    result, emitted = asyncio.run(run())
    assert result.approved is True
    assert emitted and emitted[0]['type'] == 'approval_request'
    assert emitted[0]['risk_level'] == 'high'
    assert emitted[0]['tool_name'] == 'Bash'


def test_web_bypass_auto_approves_without_channel():
    async def run():
        gate = ApprovalGate()
        # bypass on, no emit channel — must still auto-approve (approvals only).
        token = web_turn_ctx.set({'emit': None, 'session_id': 's', 'bypass': True, 'user_key': 'u'})
        try:
            return await gate.check_approval(
                ToolCall('Bash', {'command': 'rm x'}), _high_risk(), interface='web', timeout=5,
            )
        finally:
            web_turn_ctx.reset(token)

    result = asyncio.run(run())
    assert result.approved is True and result.auto is True


def test_web_no_channel_denies():
    async def run():
        gate = ApprovalGate()
        # No web_turn_ctx bound (e.g. programmatic generate) → deny risky tool.
        return await gate.check_approval(
            ToolCall('Bash', {'command': 'rm x'}), _high_risk(), interface='web', timeout=1,
        )

    result = asyncio.run(run())
    assert result.approved is False and result.error


def test_resolve_is_user_scoped():
    async def run():
        fut = asyncio.get_event_loop().create_future()
        _WEB_PENDING['rid-x'] = {'future': fut, 'user_key': 'owner'}
        # A different user cannot answer someone else's prompt.
        assert resolve_web_approval('rid-x', approved=True, user_key='intruder') is False
        assert not fut.done()
        # The owner can.
        assert resolve_web_approval('rid-x', approved=True, user_key='owner') is True
        assert fut.done() and fut.result().approved is True
        _WEB_PENDING.pop('rid-x', None)
        # Unknown id → False.
        assert resolve_web_approval('nope', approved=True, user_key='owner') is False

    asyncio.run(run())


async def test_pairing_card_sign_in_guidance_is_for_its_pending_owner(monkeypatch):
    from cognitrix.api.routes.agents import approval_endpoint

    future = asyncio.get_running_loop().create_future()
    monkeypatch.setitem(_WEB_PENDING, 'pairing-card', {
        'future': future, 'user_key': 'owner', 'needs_device': True,
    })
    request = AsyncMock()
    request.json.return_value = {'request_id': 'pairing-card', 'approved': True}
    legacy_sign_in = SimpleNamespace(sid='')
    owner = SimpleNamespace(id='owner')

    with pytest.raises(HTTPException) as other_account:
        await approval_endpoint(request, SimpleNamespace(id='other'), legacy_sign_in)
    assert other_account.value.status_code == 404
    with pytest.raises(HTTPException) as needs_sign_in:
        await approval_endpoint(request, owner, legacy_sign_in)
    assert needs_sign_in.value.status_code == 409
    assert 'Sign out and in again' in needs_sign_in.value.detail
    assert not future.done()

    assert await approval_endpoint(request, owner, SimpleNamespace(sid='device')) == {'status': 'resolved'}
    assert future.result().sid == 'device'
    with pytest.raises(HTTPException) as already_answered:
        await approval_endpoint(request, owner, legacy_sign_in)
    assert already_answered.value.status_code == 404
