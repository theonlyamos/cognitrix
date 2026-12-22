"""Tests for #8 Predicted Outputs (prediction.py + base.py integration)."""
from __future__ import annotations

import types

import httpx
import openai
import pytest

from cognitrix import app_settings
from cognitrix.providers import base, prediction
from cognitrix.providers.base import LLM, LLMManager
from cognitrix.providers.prediction import (
    MAX_PREDICTION_CHARS,
    MIN_PREDICTION_CHARS,
    build_prediction_param,
    extract_rewrite_source,
    supports_predicted_outputs,
    turn_prediction_content,
    with_predicted_output,
)

TOOLS = [{
    'type': 'function',
    'function': {
        'name': 'read_file',
        'description': 'Read a file',
        'parameters': {'type': 'object', 'properties': {'path': {'type': 'string'}}},
    },
}]


@pytest.mark.parametrize('provider,model,has_tools,expected', [
    ('openai', 'gpt-4o', False, True),
    ('openai', 'gpt-4o-2024-11-20', False, True),
    ('openai', 'gpt-4o-mini', False, True),
    ('openai', 'gpt-4o-mini-2024-07-18', False, True),
    ('openai', 'gpt-4.1', False, True),
    ('openai', 'gpt-4.1-mini', False, True),
    ('openai', 'gpt-4.1-nano', False, True),
    ('openai', 'gpt-4.1-2025-04-14', False, True),
    # Tools disable predicted outputs
    ('openai', 'gpt-4o', True, False),
    ('openai', 'gpt-4.1', True, False),
    # Unsupported OpenAI models
    ('openai', 'gpt-5.4', False, False),
    ('openai', 'gpt-6.1-sol', False, False),
    ('openai', 'o3', False, False),
    ('openai', 'gpt-4o-audio-preview', False, False),
    ('openai', 'gpt-4o-realtime-preview', False, False),
    ('openai', 'gpt-4o-search-preview', False, False),
    # Non-OpenAI providers
    ('chatgpt', 'gpt-4o', False, False),
    ('anthropic', 'claude-sonnet-5-6', False, False),
    ('openrouter', 'openai/gpt-4o', False, False),
    ('google', 'gemini-3.5-flash', False, False),
])
def test_supports_predicted_outputs(provider, model, has_tools, expected):
    assert supports_predicted_outputs(provider, model, has_tools=has_tools) is expected


def test_build_prediction_param_bounds_and_shape():
    assert build_prediction_param('hello world') == {'type': 'content', 'content': 'hello world'}
    assert build_prediction_param('') is None
    assert build_prediction_param('   \n  ') is None
    assert build_prediction_param(None) is None

    exact = 'a' * MAX_PREDICTION_CHARS
    assert build_prediction_param(exact) == {'type': 'content', 'content': exact}
    assert build_prediction_param('a' * (MAX_PREDICTION_CHARS + 1)) is None


def test_with_predicted_output_context_manager_restores_on_exit_and_error():
    assert turn_prediction_content.get() is None
    with with_predicted_output('v1'):
        assert turn_prediction_content.get() == 'v1'
        with with_predicted_output('v2'):
            assert turn_prediction_content.get() == 'v2'
        assert turn_prediction_content.get() == 'v1'
    assert turn_prediction_content.get() is None

    with pytest.raises(RuntimeError):
        with with_predicted_output('boom'):
            assert turn_prediction_content.get() == 'boom'
            raise RuntimeError('fail')
    assert turn_prediction_content.get() is None


async def test_generate_response_attaches_prediction_and_bypasses_responses_ws(monkeypatch):
    captured: list[dict] = []

    async def fake_non_stream(_client, params):
        captured.append(dict(params))
        return types.SimpleNamespace(llm_response='ok', error=None)

    monkeypatch.setattr(base, 'assert_key_destination_allowed', lambda *a, **k: None)
    monkeypatch.setattr(base, '_get_or_create_client', lambda *a, **k: object())
    monkeypatch.setattr(LLMManager, '_handle_non_streaming_response', staticmethod(fake_non_stream))

    from cognitrix.providers import openai_responses

    llm = LLM(provider='openai', model='gpt-4.1', api_key='sk-test', base_url='https://api.openai.com/v1')
    # Even with an active Responses session key, Predicted Outputs routes to Chat Completions.
    tok = openai_responses.turn_responses_session_key.set('sess-pred-1')
    try:
        with with_predicted_output('original file contents'):
            await LLMManager.generate_response(llm, [{'role': 'user', 'content': 'update line 2'}], stream=False)
    finally:
        openai_responses.turn_responses_session_key.reset(tok)

    assert len(captured) == 1
    assert captured[0]['prediction'] == {'type': 'content', 'content': 'original file contents'}

    # Disabled via COGNITRIX_PREDICTED_OUTPUTS='false'
    captured.clear()
    app_settings.override('COGNITRIX_PREDICTED_OUTPUTS', 'false')
    try:
        with with_predicted_output('original file contents'):
            await LLMManager.generate_response(llm, [{'role': 'user', 'content': 'update'}], stream=False)
    finally:
        app_settings.override('COGNITRIX_PREDICTED_OUTPUTS', None)
    assert len(captured) == 1
    assert 'prediction' not in captured[0]

    # Tools present: prediction is not attached
    captured.clear()
    with with_predicted_output('original file contents'):
        await LLMManager.generate_response(llm, [{'role': 'user', 'content': 'update'}], stream=False, tools=TOOLS)
    assert len(captured) == 1
    assert 'prediction' not in captured[0]


async def test_create_with_retry_strips_rejected_prediction_and_retries_once():
    seen_params: list[dict] = []

    async def fake_create(**params):
        seen_params.append(dict(params))
        if 'prediction' in params:
            req = httpx.Request('POST', 'https://api.openai.com/v1/chat/completions')
            raise openai.BadRequestError(
                "Unsupported parameter: 'prediction' is not supported for this request",
                response=httpx.Response(400, request=req),
                body={'error': {'param': 'prediction', 'message': 'prediction not supported'}},
            )
        return types.SimpleNamespace(
            service_tier='default',
            choices=[types.SimpleNamespace(finish_reason='stop', message=types.SimpleNamespace(content='updated', tool_calls=None))],
            usage=types.SimpleNamespace(prompt_tokens=10, completion_tokens=5),
        )

    client = types.SimpleNamespace(chat=types.SimpleNamespace(completions=types.SimpleNamespace(create=fake_create)))
    params = {
        'model': 'gpt-4o',
        'messages': [{'role': 'user', 'content': 'edit'}],
        'prediction': prediction.build_prediction_param('old content'),
    }
    resp = await LLMManager._handle_non_streaming_response(client, params)
    assert resp.error is None
    assert resp.llm_response == 'updated'
    assert len(seen_params) == 2
    assert 'prediction' in seen_params[0]
    assert 'prediction' not in seen_params[1]


# --- M1: extract_rewrite_source helper ----------------------------------------


_LONG_CODE = (
    'def compute_invoice_total(line_items, tax_rate=0.08):\n'
    '    subtotal = sum(item["qty"] * item["price"] for item in line_items)\n'
    '    tax = round(subtotal * tax_rate, 2)\n'
    '    return {"subtotal": subtotal, "tax": tax, "total": round(subtotal + tax, 2)}\n'
)
assert len(_LONG_CODE) >= MIN_PREDICTION_CHARS

_LONG_DOC = (
    'Hi team,\n\n'
    'Thanks for joining the Q3 roadmap review earlier today. '
    'We agreed to ship the new indexing pipeline by Friday and complete the security audit early next week.'
)
assert len(_LONG_DOC) >= MIN_PREDICTION_CHARS


def test_extract_rewrite_source_prefers_valid_prior_reply():
    assert extract_rewrite_source([], prior_reply='Previous draft reply') == 'Previous draft reply'
    assert extract_rewrite_source(None, prior_reply='<think>internal thoughts</think>\nFinal draft') == 'Final draft'

    # Invalid/empty/thinking-only/oversized prior_reply falls through to messages.
    prompt = [{'role': 'user', 'content': f'Please refactor this function:\n```python\n{_LONG_CODE}\n```'}]
    assert extract_rewrite_source(prompt, prior_reply='') == _LONG_CODE
    assert extract_rewrite_source(prompt, prior_reply='   \n ') == _LONG_CODE
    assert extract_rewrite_source(prompt, prior_reply='<think>only thoughts</think>') == _LONG_CODE
    assert extract_rewrite_source(prompt, prior_reply='x' * (MAX_PREDICTION_CHARS + 1)) == _LONG_CODE


def test_extract_rewrite_source_extracts_single_substantial_block_on_rewrite_intent():
    # Fenced backtick block (instruction before)
    msgs_fence = [{'role': 'user', 'content': f'Fix the rounding bug in this code:\n\n```python\n{_LONG_CODE}\n```'}]
    assert extract_rewrite_source(msgs_fence) == _LONG_CODE

    # Fenced tilde block (instruction after)
    msgs_tilde = [{'role': 'user', 'content': f'~~~python\n{_LONG_CODE}\n~~~\nPlease update this to handle discounts.'}]
    assert extract_rewrite_source(msgs_tilde) == _LONG_CODE

    # Tagged document block
    msgs_tag = [{'role': 'user', 'content': f'Rewrite this draft to sound more formal:\n<draft>\n{_LONG_DOC}\n</draft>'}]
    assert extract_rewrite_source(msgs_tag) == _LONG_DOC

    # Horizontal-rule separated document
    msgs_hr = [{'role': 'user', 'content': f'Edit and polish this email:\n---\n{_LONG_DOC}'}]
    assert extract_rewrite_source(msgs_hr) == _LONG_DOC

    # Colon-delimited header followed by document body
    msgs_colon = [{'role': 'user', 'content': f'Proofread and fix grammar in this message:\n\n{_LONG_DOC}'}]
    assert extract_rewrite_source(msgs_colon) == _LONG_DOC

    # Plain string messages and list-of-parts content
    assert extract_rewrite_source(f'Refactor this helper:\n```python\n{_LONG_CODE}\n```') == _LONG_CODE
    msgs_parts = [{'role': 'user', 'content': [{'type': 'text', 'text': f'Update this:\n```python\n{_LONG_CODE}\n```'}]}]
    assert extract_rewrite_source(msgs_parts) == _LONG_CODE

    # Trailing system note does not hide the latest user message
    msgs_with_sys = [
        {'role': 'user', 'content': f'Refactor this:\n```python\n{_LONG_CODE}\n```'},
        {'role': 'system', 'content': 'Keep output concise.'},
    ]
    assert extract_rewrite_source(msgs_with_sys) == _LONG_CODE


def test_extract_rewrite_source_rejects_ambiguous_short_or_non_rewrite_prompts():
    # Too short (< 120 chars)
    assert extract_rewrite_source([{'role': 'user', 'content': 'Fix this:\n```python\nx = 1\n```'}]) is None

    # Multiple blocks -> ambiguous
    two_blocks = f'Refactor both:\n```python\n{_LONG_CODE}\n```\n```python\n{_LONG_CODE}\n```'
    assert extract_rewrite_source([{'role': 'user', 'content': two_blocks}]) is None

    # Oversized block (> MAX_PREDICTION_CHARS)
    huge = 'x' * (MAX_PREDICTION_CHARS + 10)
    assert extract_rewrite_source([{'role': 'user', 'content': f'Rewrite this:\n```\n{huge}\n```'}]) is None

    # Non-rewrite intents (explain, summarize, review)
    for verb in ('Explain what this function does:', 'Summarize this code:', 'Review this for security bugs:'):
        assert extract_rewrite_source([{'role': 'user', 'content': f'{verb}\n```python\n{_LONG_CODE}\n```'}]) is None

    # Negated rewrite
    neg = f"Don't rewrite the whole file, just tell me which line is buggy:\n```python\n{_LONG_CODE}\n```"
    assert extract_rewrite_source([{'role': 'user', 'content': neg}]) is None

    # "update me" is a status request, not a document edit
    status_q = f'Can you update me on the deployment status:\n\n{_LONG_DOC}'
    assert extract_rewrite_source([{'role': 'user', 'content': status_q}]) is None

    # Latest non-system message is assistant or tool -> None
    assert extract_rewrite_source([
        {'role': 'user', 'content': f'Refactor this:\n```python\n{_LONG_CODE}\n```'},
        {'role': 'assistant', 'content': 'Working on it.'},
    ]) is None
    assert extract_rewrite_source([
        {'role': 'user', 'content': f'Refactor this:\n```python\n{_LONG_CODE}\n```'},
        {'role': 'tool', 'tool_call_id': 'c1', 'content': 'ok'},
    ]) is None
