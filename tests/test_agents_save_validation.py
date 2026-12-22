"""Regression tests for POST /agents validation (PR #363 findings #1, #3, #4)."""
import asyncio
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from odbms import DBMS

from cognitrix.agents import Agent
from cognitrix.api.routes import agents as agent_routes
from cognitrix.common.security import AuthContext, get_auth_context
from cognitrix.config import _ensure_schema
from cognitrix.providers.base import LLM


def _ctx(user_id: str = 'u1', role: str = 'admin') -> AuthContext:
    return AuthContext(
        user=SimpleNamespace(id=user_id, email=f'{user_id}@example.com', role=role),
        api_key=None,
    )


def _llm(**overrides) -> dict:
    return {
        'provider': 'openai',
        'model': 'gpt-5.4-mini',
        'base_url': 'http://x',
        'api_key': 'sk-test-key',
        **overrides,
    }


def _agent_payload(**overrides) -> dict:
    return {
        'name': 'Helper',
        'system_prompt': 'Be concise.',
        'llm': _llm(),
        **overrides,
    }


@pytest.fixture
def agents_client(tmp_path):
    async def init_db():
        await DBMS.initialize_async('sqlite', database=str(tmp_path / 'agents_validation.db'))
        await _ensure_schema()

    asyncio.run(init_db())
    app = FastAPI()
    app.include_router(agent_routes.agents_api)
    ctx = _ctx()
    app.dependency_overrides[get_auth_context] = lambda: ctx
    return TestClient(app)


# ── Finding #1: id query-operator injection & empty-string handling ─────────


@pytest.mark.parametrize('bad_id', [
    {'$ne': 'nonexistent'},
    {'$badop': 'x'},
    {'$regex': '.*'},
    123,
    ['agent-1'],
    True,
])
def test_save_agent_rejects_non_string_id_before_querying(agents_client, monkeypatch, bad_id):
    find_calls: list[dict] = []
    original_find_one = Agent.find_one

    async def spy_find_one(query, *args, **kwargs):
        find_calls.append(query)
        return await original_find_one(query, *args, **kwargs)

    monkeypatch.setattr(Agent, 'find_one', spy_find_one)

    response = agents_client.post('/agents', json=_agent_payload(id=bad_id))
    assert response.status_code == 400
    assert response.json() == {'detail': 'Invalid agent id'}
    assert find_calls == []


def test_save_agent_operator_id_cannot_match_existing_row(agents_client):
    created = agents_client.post('/agents', json=_agent_payload(name='Existing'))
    assert created.status_code == 200, created.text
    existing_id = created.json()['id']

    for injected_id in ({'$ne': 'nonexistent'}, {'$badop': 'x'}):
        response = agents_client.post('/agents', json=_agent_payload(id=injected_id, name='Hijacked'))
        assert response.status_code == 400
        assert response.json() == {'detail': 'Invalid agent id'}

    # Existing row must be untouched.
    stored = asyncio.run(Agent.find_one({'id': existing_id}))
    assert stored is not None
    assert stored.name == 'Existing'


@pytest.mark.parametrize('empty_id', [None, '', '   '])
def test_save_agent_empty_or_null_id_creates_new_agent_with_generated_uuid(agents_client, empty_id):
    first = agents_client.post('/agents', json=_agent_payload(name='First'))
    assert first.status_code == 200, first.text
    first_id = first.json()['id']

    second = agents_client.post('/agents', json=_agent_payload(id=empty_id, name='Second'))
    assert second.status_code == 200, second.text
    second_id = second.json()['id']
    assert isinstance(second_id, str)
    assert second_id.strip() != ''
    assert second_id != first_id


def test_save_agent_trims_valid_string_id_and_updates_existing_agent(agents_client):
    created = agents_client.post('/agents', json=_agent_payload(name='Original'))
    assert created.status_code == 200, created.text
    agent_id = created.json()['id']

    updated = agents_client.post('/agents', json=_agent_payload(id=f'  {agent_id}  ', name='Updated'))
    assert updated.status_code == 200, updated.text
    assert updated.json()['id'] == agent_id
    assert updated.json()['name'] == 'Updated'


# ── Finding #3: empty body, invalid JSON, non-object JSON, direct calls ───


def test_save_agent_empty_body_returns_400(agents_client):
    for response in (
        agents_client.post('/agents'),
        agents_client.post('/agents', content=b'', headers={'content-type': 'application/json'}),
    ):
        assert response.status_code == 400
        assert response.json() == {'detail': 'Request body must be a JSON object'}


@pytest.mark.parametrize('raw_body', [
    b'{not valid json',
    b'not json at all',
    b'\xff\xfe',
])
def test_save_agent_invalid_json_returns_400(agents_client, raw_body):
    response = agents_client.post(
        '/agents',
        content=raw_body,
        headers={'content-type': 'application/json'},
    )
    assert response.status_code == 400
    assert response.json() == {'detail': 'Request body must be a JSON object'}


@pytest.mark.parametrize('payload', [
    [1, 2],
    None,
    123,
    'hello',
    True,
])
def test_save_agent_non_object_json_returns_400(agents_client, payload):
    response = agents_client.post('/agents', json=payload)
    assert response.status_code == 400
    assert response.json() == {'detail': 'Request body must be a JSON object'}


async def test_save_agent_direct_python_calls_still_work(tmp_path):
    await DBMS.initialize_async('sqlite', database=str(tmp_path / 'direct_save.db'))
    await _ensure_schema()

    class _Request:
        def __init__(self, data):
            self._data = data
            self.state = SimpleNamespace(agent=None)

        async def json(self):
            return self._data

    llm = LLM(provider='openai', model='gpt-5.4-mini', base_url='http://x', api_key='sk-test-key')
    agent_obj = Agent(name='Direct', system_prompt='Be direct.', llm=llm)
    data = {**agent_obj.json(), 'llm': _llm()}

    result = await agent_routes.save_agent(_Request(data), agent=agent_obj, ctx=_ctx())
    assert result['name'] == 'Direct'
    assert result['id']


def test_save_agent_route_name_and_operation_id_preserved():
    app = FastAPI()
    app.include_router(agent_routes.agents_api)
    operations = {op['operationId'] for path in app.openapi()['paths'].values() for op in path.values()}
    assert 'save_agent_agents_post' in operations
    assert app.url_path_for('save_agent') == '/agents'


# ── Finding #4: clean Pydantic ValidationError handling & provider checks ──


@pytest.mark.parametrize('bad_llm_override, secret_marker', [
    ({'temperature': 'not-a-float-secret-123'}, 'not-a-float-secret-123'),
    ({'max_tokens': 'bad-int-secret-456'}, 'bad-int-secret-456'),
    ({'context_window': 'bad-window-secret-321'}, 'bad-window-secret-321'),
    ({'extra_headers': ['not', 'a', 'dict', 'secret-789']}, 'secret-789'),
    ({'api_key': 987654321}, '987654321'),
    ({'api_key': {'$ne': 'secret-dict-key'}}, 'secret-dict-key'),
    ({'base_url': ['http://secret-list-url']}, 'secret-list-url'),
    ({'model': ['secret-list-model']}, 'secret-list-model'),
])
def test_save_agent_llm_validation_error_does_not_leak_pydantic_diagnostics(
    agents_client, bad_llm_override, secret_marker
):
    response = agents_client.post('/agents', json=_agent_payload(llm=_llm(**bad_llm_override)))
    assert response.status_code == 400
    detail = response.json()['detail']
    assert isinstance(detail, str) and detail
    assert '\n' not in detail
    assert 'input_value' not in detail
    assert 'errors.pydantic.dev' not in detail
    assert 'validation error for LLM' not in detail
    assert secret_marker not in detail


@pytest.mark.parametrize('bad_provider', [
    123,
    ['openai'],
    {'$ne': 'x'},
    True,
])
def test_save_agent_rejects_non_string_llm_provider(agents_client, bad_provider):
    response = agents_client.post('/agents', json=_agent_payload(llm=_llm(provider=bad_provider)))
    assert response.status_code == 400
    assert response.json() == {'detail': 'llm.provider must be a string'}


@pytest.mark.parametrize('empty_provider', [None, '', '   '])
def test_save_agent_rejects_missing_or_blank_llm_provider(agents_client, empty_provider):
    llm = _llm()
    if empty_provider is None:
        llm.pop('provider')
    else:
        llm['provider'] = empty_provider
    response = agents_client.post('/agents', json=_agent_payload(llm=llm))
    assert response.status_code == 400
    assert response.json() == {'detail': 'llm.provider is required'}


@pytest.mark.parametrize('bad_llm', ['openai', [1, 2], 42])
def test_save_agent_rejects_non_object_llm(agents_client, bad_llm):
    response = agents_client.post('/agents', json=_agent_payload(llm=bad_llm))
    assert response.status_code == 400
    assert response.json() == {'detail': 'llm must be a JSON object'}


def test_save_agent_model_validate_error_uses_clean_single_line_detail(agents_client):
    payload = _agent_payload()
    payload.pop('system_prompt')
    response = agents_client.post('/agents', json=payload)
    assert response.status_code == 400
    detail = response.json()['detail']
    assert isinstance(detail, str) and detail
    assert '\n' not in detail
    assert 'input_value' not in detail
    assert 'errors.pydantic.dev' not in detail
