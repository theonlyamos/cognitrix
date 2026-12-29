"""Tests for cognitrix.providers.harness_questions: Codex MCP elicitation,
ACP elicitation/create (form & URL), and Claude Code AskUserQuestion bridging.
"""
from __future__ import annotations

import asyncio

import pytest

import cognitrix.questions.broker as broker
from cognitrix.providers.harness_questions import (
    ElicitationAnswerError,
    ElicitationDeclinedError,
    UnsupportedElicitationError,
    answer_to_elicitation_content,
    claude_ask_user_to_spec,
    elicitation_to_question_spec,
    format_claude_ask_user_answer,
    handle_acp_elicitation,
    handle_claude_ask_user,
    handle_codex_elicitation,
)
from cognitrix.questions.broker import (
    QuestionChannelUnavailable,
    QuestionTurnCancelled,
    QuestionTurnContext,
    cancel_questions_for_stream,
    question_turn_ctx,
    resolve_question,
)
from cognitrix.questions.models import (
    MAX_OPTIONS,
    MAX_QUESTIONS,
    ItemAnswer,
    QuestionAction,
    QuestionAnswer,
    QuestionSpec,
    QuestionValidationError,
)


@pytest.fixture(autouse=True)
def clean_broker():
    broker._PENDING.clear()
    broker._PENDING_BY_STREAM.clear()
    yield
    broker._PENDING.clear()
    broker._PENDING_BY_STREAM.clear()


async def _run_with_broker(coro):
    """Run a handler against the real question broker and return ``(task, events)``."""
    events: list[dict] = []

    async def emit(event: dict) -> None:
        events.append(event)

    token = question_turn_ctx.set(QuestionTurnContext(
        emit=emit,
        session_id='session-hq',
        stream_id='stream-hq',
        user_key='user-hq',
    ))
    task = asyncio.create_task(coro)
    try:
        for _ in range(100):
            if events:
                break
            await asyncio.sleep(0)
        assert events, 'Expected a question_request event to be emitted'
        return task, events
    finally:
        question_turn_ctx.reset(token)


# ---------------------------------------------------------------------------
# JSON Schema elicitation -> QuestionSpec
# ---------------------------------------------------------------------------

def test_elicitation_schema_maps_all_supported_field_types():
    params = {
        'serverName': 'github',
        'message': 'Configure release',
        'requestedSchema': {
            'type': 'object',
            'properties': {
                'env': {
                    'type': 'string',
                    'title': 'Environment',
                    'oneOf': [
                        {'const': 'dev', 'title': 'Development', 'description': 'Sandbox cluster'},
                        {'const': 'prod', 'title': 'Production', 'description': 'Live traffic'},
                    ],
                    'default': 'dev',
                },
                'dry_run': {
                    'type': 'boolean',
                    'title': 'Dry Run',
                    'default': True,
                },
                'targets': {
                    'type': 'array',
                    'title': 'Targets',
                    'items': {
                        'type': 'string',
                        'enum': ['web', 'api', 'worker'],
                    },
                    'default': ['web', 'api'],
                },
                'retries': {
                    'type': 'integer',
                    'title': 'Max Retries',
                    'description': 'Number of retry attempts',
                    'minimum': 0,
                    'maximum': 5,
                    'default': 2,
                },
            },
            'required': ['env', 'dry_run'],
        },
    }

    spec, fields = elicitation_to_question_spec(params, source_label='Codex')

    assert len(spec.items) == 4
    assert len(fields) == 4
    assert spec.auto_submit_recommended is False

    # 1. oneOf enum with const/title/description + default recommendation
    q_env = spec.items[0]
    assert q_env.id == 'env'
    assert [(o.id, o.label, o.description) for o in q_env.options] == [
        ('dev', 'Development', 'Sandbox cluster'),
        ('prod', 'Production', 'Live traffic'),
    ]
    assert q_env.recommended_option_id == 'dev'
    assert q_env.multiple is False
    assert 'Codex (github): Configure release' in (q_env.details or '')

    # 2. boolean -> yes/no with Yes/No labels and default recommended
    q_dry = spec.items[1]
    assert [(o.id, o.label) for o in q_dry.options] == [('yes', 'Yes'), ('no', 'No')]
    assert q_dry.recommended_option_id == 'yes'
    assert fields[1].kind == 'boolean'

    # 3. array with items.enum -> multiple=True + multi defaults
    q_targets = spec.items[2]
    assert q_targets.multiple is True
    assert [o.id for o in q_targets.options] == ['web', 'api', 'worker']
    assert q_targets.recommended_option_ids == ('web', 'api')
    assert fields[2].kind == 'multi_enum'

    # 4. integer -> free-text with description/min/max/default in details
    q_retries = spec.items[3]
    assert q_retries.options == ()
    assert q_retries.allow_free_text is True
    assert 'Number of retry attempts' in (q_retries.details or '')
    assert 'type: integer' in (q_retries.details or '')
    assert 'min: 0' in (q_retries.details or '')
    assert 'max: 5' in (q_retries.details or '')
    assert 'default: 2' in (q_retries.details or '')
    assert 'optional' in (q_retries.details or '')


def test_elicitation_enum_over_max_options_falls_back_to_free_text():
    regions = ['us-east-1', 'us-west-2', 'eu-west-1', 'eu-central-1', 'ap-south-1', 'ap-northeast-1']
    params = {
        'message': 'Pick a region',
        'requestedSchema': {
            'type': 'object',
            'properties': {
                'region': {
                    'type': 'string',
                    'enum': regions,
                },
            },
            'required': ['region'],
        },
    }

    spec, fields = elicitation_to_question_spec(params)
    item = spec.items[0]
    assert item.options == ()
    assert item.allow_free_text is True
    for r in regions:
        assert r in (item.details or '')

    # Valid free-text answer resolves back to the exact enum value.
    content = answer_to_elicitation_content(QuestionAnswer.free_text('ap-northeast-1'), fields)
    assert content == {'region': 'ap-northeast-1'}

    # Case-insensitive unique match also works.
    content_ci = answer_to_elicitation_content(QuestionAnswer.free_text('EU-WEST-1'), fields)
    assert content_ci == {'region': 'eu-west-1'}

    # Unknown value is rejected.
    with pytest.raises(ElicitationAnswerError, match='not an allowed option'):
        answer_to_elicitation_content(QuestionAnswer.free_text('mars-1'), fields)


def test_elicitation_array_enum_over_max_options_falls_back_to_comma_free_text():
    tags = ['alpha', 'beta', 'gamma', 'delta', 'epsilon', 'zeta']
    params = {
        'message': 'Choose tags',
        'requestedSchema': {
            'type': 'object',
            'properties': {
                'tags': {
                    'type': 'array',
                    'items': {'type': 'string', 'enum': tags},
                    'minItems': 1,
                    'maxItems': 3,
                },
            },
            'required': ['tags'],
        },
    }

    spec, fields = elicitation_to_question_spec(params)
    item = spec.items[0]
    assert item.options == ()
    assert item.allow_free_text is True
    assert 'Allowed values:' in (item.details or '')
    assert 'zeta' in (item.details or '')

    content = answer_to_elicitation_content(QuestionAnswer.free_text('alpha, zeta'), fields)
    assert content == {'tags': ['alpha', 'zeta']}

    with pytest.raises(ElicitationAnswerError, match='at most 3'):
        answer_to_elicitation_content(QuestionAnswer.free_text('alpha, beta, gamma, delta'), fields)


def test_elicitation_over_max_questions_raises_unsupported():
    props = {f'field_{i}': {'type': 'string'} for i in range(MAX_QUESTIONS + 1)}
    params = {
        'message': 'Too many fields',
        'requestedSchema': {'type': 'object', 'properties': props},
    }
    with pytest.raises(UnsupportedElicitationError, match=str(MAX_QUESTIONS)):
        elicitation_to_question_spec(params)


def test_elicitation_empty_or_missing_schema_builds_confirmation_card():
    for params in (
        {'message': 'Proceed with deployment?'},
        {'message': 'Proceed with deployment?', 'requestedSchema': {}},
        {'message': 'Proceed with deployment?', 'requestedSchema': {'type': 'object', 'properties': {}}},
    ):
        spec, fields = elicitation_to_question_spec(params, source_label='Codex')
        assert len(spec.items) == 1
        assert [(o.id, o.label) for o in spec.items[0].options] == [
            ('allow', 'Allow'),
            ('decline', 'Decline'),
        ]
        assert fields[0].kind == 'confirm'
        assert answer_to_elicitation_content(QuestionAnswer.option('allow', 'Allow'), fields) == {}
        with pytest.raises(ElicitationDeclinedError):
            answer_to_elicitation_content(QuestionAnswer.option('decline', 'Decline'), fields)


def test_elicitation_string_number_format_and_validation():
    params = {
        'message': 'Server config',
        'requestedSchema': {
            'type': 'object',
            'properties': {
                'email': {'type': 'string', 'format': 'email', 'minLength': 5, 'pattern': r'@'},
                'ratio': {'type': 'number', 'minimum': 0.0, 'maximum': 1.0},
                'port': {'type': 'integer', 'minimum': 1, 'maximum': 65535},
                'note': {'type': 'string'},
            },
            'required': ['email', 'ratio', 'port'],
        },
    }
    spec, fields = elicitation_to_question_spec(params)
    assert 'format: email' in (spec.items[0].details or '')

    # Valid structured answer (optional 'note' skipped).
    ans = QuestionAnswer.of_items((
        ItemAnswer(spec.items[0], text='dev@example.com'),
        ItemAnswer(spec.items[1], text='0.75'),
        ItemAnswer(spec.items[2], text='8080'),
        ItemAnswer(spec.items[3], skipped=True),
    ))
    content = answer_to_elicitation_content(ans, fields)
    assert content == {'email': 'dev@example.com', 'ratio': 0.75, 'port': 8080}
    assert isinstance(content['ratio'], float)
    assert isinstance(content['port'], int)

    # Missing required field fails.
    missing = QuestionAnswer.of_items((
        ItemAnswer(spec.items[0], skipped=True),
        ItemAnswer(spec.items[1], text='0.5'),
        ItemAnswer(spec.items[2], text='8080'),
        ItemAnswer(spec.items[3], skipped=True),
    ))
    with pytest.raises(ElicitationAnswerError, match='Missing required field: email'):
        answer_to_elicitation_content(missing, fields)

    # Float passed to integer fails.
    bad_int = QuestionAnswer.of_items((
        ItemAnswer(spec.items[0], text='dev@example.com'),
        ItemAnswer(spec.items[1], text='0.5'),
        ItemAnswer(spec.items[2], text='80.5'),
        ItemAnswer(spec.items[3], skipped=True),
    ))
    with pytest.raises(ElicitationAnswerError, match='integer'):
        answer_to_elicitation_content(bad_int, fields)

    # Out of bounds number fails.
    bad_range = QuestionAnswer.of_items((
        ItemAnswer(spec.items[0], text='dev@example.com'),
        ItemAnswer(spec.items[1], text='1.5'),
        ItemAnswer(spec.items[2], text='8080'),
        ItemAnswer(spec.items[3], skipped=True),
    ))
    with pytest.raises(ElicitationAnswerError, match='exceeds maximum'):
        answer_to_elicitation_content(bad_range, fields)

    # Non-finite number fails.
    nan_ans = QuestionAnswer.of_items((
        ItemAnswer(spec.items[0], text='dev@example.com'),
        ItemAnswer(spec.items[1], text='nan'),
        ItemAnswer(spec.items[2], text='8080'),
        ItemAnswer(spec.items[3], skipped=True),
    ))
    with pytest.raises(ElicitationAnswerError, match='finite'):
        answer_to_elicitation_content(nan_ans, fields)

    # Pattern mismatch fails.
    bad_pat = QuestionAnswer.of_items((
        ItemAnswer(spec.items[0], text='not-an-email'),
        ItemAnswer(spec.items[1], text='0.5'),
        ItemAnswer(spec.items[2], text='8080'),
        ItemAnswer(spec.items[3], skipped=True),
    ))
    with pytest.raises(ElicitationAnswerError, match='pattern'):
        answer_to_elicitation_content(bad_pat, fields)


def test_elicitation_numeric_enum_preserves_original_type():
    params = {
        'message': 'Pick priority',
        'requestedSchema': {
            'type': 'object',
            'properties': {
                'priority': {
                    'type': 'integer',
                    'oneOf': [
                        {'const': 1, 'title': 'Low'},
                        {'const': 2, 'title': 'Medium'},
                        {'const': 3, 'title': 'High'},
                    ],
                },
            },
            'required': ['priority'],
        },
    }
    spec, fields = elicitation_to_question_spec(params)
    assert answer_to_elicitation_content(QuestionAnswer.option('3', 'High'), fields) == {'priority': 3}
    assert answer_to_elicitation_content(QuestionAnswer.free_text('High'), fields) == {'priority': 3}


def test_elicitation_rejects_nested_object_and_bad_url_scheme():
    with pytest.raises(UnsupportedElicitationError, match='Unsupported JSON Schema type'):
        elicitation_to_question_spec({
            'message': 'Nested',
            'requestedSchema': {
                'type': 'object',
                'properties': {'nested': {'type': 'object', 'properties': {}}},
            },
        })

    with pytest.raises(UnsupportedElicitationError, match='Unsupported elicitation URL'):
        elicitation_to_question_spec({
            'mode': 'url',
            'message': 'Click',
            'url': 'javascript:alert(1)',
        })


# ---------------------------------------------------------------------------
# Codex handler (handle_codex_elicitation)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_handle_codex_elicitation_accept_cancel_decline_and_errors():
    params = {
        'serverName': 'linear',
        'message': 'Create issue',
        'requestedSchema': {
            'type': 'object',
            'properties': {
                'title': {'type': 'string'},
                'urgent': {'type': 'boolean', 'default': False},
            },
            'required': ['title'],
        },
    }

    async def ask_accept(spec: QuestionSpec) -> QuestionAnswer:
        return QuestionAnswer.of_items((
            ItemAnswer(spec.items[0], text='Fix login bug'),
            ItemAnswer(spec.items[1], option_ids=('yes',)),
        ))

    res = await handle_codex_elicitation(params, ask=ask_accept)
    assert res == {'action': 'accept', 'content': {'title': 'Fix login bug', 'urgent': True}}

    async def ask_cancel(_spec: QuestionSpec) -> QuestionAnswer:
        raise QuestionTurnCancelled('user cancelled')

    assert await handle_codex_elicitation(params, ask=ask_cancel) == {'action': 'cancel', 'content': None}

    async def ask_unavailable(_spec: QuestionSpec) -> QuestionAnswer:
        raise QuestionChannelUnavailable('no interactive channel')

    assert await handle_codex_elicitation(params, ask=ask_unavailable) == {'action': 'decline', 'content': None}

    # Validation failure (missing required title) declines cleanly instead of raising.
    async def ask_missing(spec: QuestionSpec) -> QuestionAnswer:
        return QuestionAnswer.of_items((
            ItemAnswer(spec.items[0], skipped=True),
            ItemAnswer(spec.items[1], option_ids=('no',)),
        ))

    assert await handle_codex_elicitation(params, ask=ask_missing) == {'action': 'decline', 'content': None}

    # Unexpected runtime exception never leaks into the JSON-RPC loop.
    async def ask_boom(_spec: QuestionSpec) -> QuestionAnswer:
        raise RuntimeError('boom')

    assert await handle_codex_elicitation(params, ask=ask_boom) == {'action': 'decline', 'content': None}

    # Too many fields (> MAX_QUESTIONS) declines without invoking ask.
    called = False

    async def ask_should_not_run(_spec: QuestionSpec) -> QuestionAnswer:
        nonlocal called
        called = True
        return QuestionAnswer.free_text('x')

    too_many = {
        'message': 'Big form',
        'requestedSchema': {
            'type': 'object',
            'properties': {f'p{i}': {'type': 'string'} for i in range(6)},
        },
    }
    assert await handle_codex_elicitation(too_many, ask=ask_should_not_run) == {
        'action': 'decline',
        'content': None,
    }
    assert called is False


@pytest.mark.asyncio
async def test_handle_codex_elicitation_end_to_end_with_broker():
    params = {
        'message': 'Pick deployment target',
        'requestedSchema': {
            'type': 'object',
            'properties': {
                'target': {'type': 'string', 'enum': ['staging', 'prod']},
                'confirm': {'type': 'boolean', 'default': False},
            },
            'required': ['target', 'confirm'],
        },
    }
    task, events = await _run_with_broker(handle_codex_elicitation(params))
    req = events[0]
    assert req['type'] == 'question_request'
    assert len(req['questions']) == 2

    ok = await resolve_question(
        req['request_id'],
        'user-hq',
        QuestionAction.ANSWER,
        answers=[
            {'question_id': 'target', 'option_ids': ['prod']},
            {'question_id': 'confirm', 'option_ids': ['yes']},
        ],
    )
    assert ok is True
    assert await task == {'action': 'accept', 'content': {'target': 'prod', 'confirm': True}}


# ---------------------------------------------------------------------------
# ACP handler (handle_acp_elicitation: form & url modes)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_handle_acp_elicitation_url_mode_names_host_and_never_opens():
    params = {
        'mode': 'url',
        'message': 'Authorize OAuth connection',
        'url': 'https://auth.example.com/oauth/authorize?client=123',
    }
    captured: list[QuestionSpec] = []

    async def ask_allow(spec: QuestionSpec) -> QuestionAnswer:
        captured.append(spec)
        return QuestionAnswer.option('allow', 'Allow')

    res = await handle_acp_elicitation(params, ask=ask_allow, label='Copilot CLI')
    assert res == {'action': 'accept'}
    assert len(captured) == 1
    item = captured[0].items[0]
    detail_lines = (item.details or '').splitlines()
    assert detail_lines[0] == 'Host: auth.example.com'
    assert detail_lines[1] == 'URL: https://auth.example.com/oauth/authorize?client=123'
    assert 'not open' in (item.details or '').lower()
    assert [o.id for o in item.options] == ['allow', 'decline']

    async def ask_decline(_spec: QuestionSpec) -> QuestionAnswer:
        return QuestionAnswer.option('decline', 'Decline')

    assert await handle_acp_elicitation(params, ask=ask_decline) == {'action': 'decline'}

    async def ask_cancel(_spec: QuestionSpec) -> QuestionAnswer:
        raise QuestionTurnCancelled('cancelled')

    assert await handle_acp_elicitation(params, ask=ask_cancel) == {'action': 'cancel'}


@pytest.mark.asyncio
async def test_handle_acp_elicitation_form_mode_and_broker_cancel():
    params = {
        'mode': 'form',
        'message': 'Database connection',
        'requestedSchema': {
            'type': 'object',
            'properties': {
                'host': {'type': 'string', 'default': 'localhost'},
                'ssl': {'type': 'boolean', 'default': True},
            },
            'required': ['host'],
        },
    }

    async def ask_ok(spec: QuestionSpec) -> QuestionAnswer:
        return QuestionAnswer.of_items((
            ItemAnswer(spec.items[0], text='db.internal'),
            ItemAnswer(spec.items[1], option_ids=('no',)),
        ))

    assert await handle_acp_elicitation(params, ask=ask_ok) == {
        'action': 'accept',
        'content': {'host': 'db.internal', 'ssl': False},
    }

    # End-to-end stream cancellation via broker returns {'action': 'cancel'}.
    task, _events = await _run_with_broker(handle_acp_elicitation(params))
    cancel_questions_for_stream('user-hq', 'stream-hq')
    assert await task == {'action': 'cancel'}


@pytest.mark.asyncio
async def test_handle_acp_elicitation_unknown_mode_and_unavailable_channel():
    assert await handle_acp_elicitation({'mode': 'magic', 'message': 'x'}) == {'action': 'decline'}
    # No active question_turn_ctx -> QuestionChannelUnavailable -> decline cleanly.
    assert await handle_acp_elicitation({'mode': 'url', 'url': 'https://example.com'}) == {'action': 'decline'}


# ---------------------------------------------------------------------------
# Claude Code AskUserQuestion bridge
# ---------------------------------------------------------------------------

def test_claude_ask_user_to_spec_and_format_answers():
    tool_input = {
        'questions': [
            {
                'question': 'Which database should we use?',
                'header': 'Database',
                'options': [
                    {'label': 'SQLite', 'description': 'Zero-config file database'},
                    {'label': 'PostgreSQL', 'description': 'Production relational DB'},
                ],
                'multiSelect': False,
            },
            {
                'question': 'Which auth providers do you want?',
                'header': 'Auth',
                'options': [
                    {'label': 'Google', 'description': 'Google OAuth'},
                    {'label': 'GitHub', 'description': 'GitHub OAuth'},
                    {'label': 'Email', 'description': 'Magic links'},
                ],
                'multiSelect': True,
            },
        ],
    }

    spec, keys = claude_ask_user_to_spec(tool_input)
    assert keys == [
        'Which database should we use?',
        'Which auth providers do you want?',
    ]
    assert len(spec.items) == 2
    assert spec.items[0].short == 'Database'
    assert spec.items[0].multiple is False
    assert spec.items[0].allow_free_text is True
    assert [o.label for o in spec.items[0].options] == ['SQLite', 'PostgreSQL']
    assert spec.items[1].short == 'Auth'
    assert spec.items[1].multiple is True
    assert spec.items[1].allow_free_text is True

    # Multi-question answer: single option + multi-select options + custom text.
    ans = QuestionAnswer.of_items((
        ItemAnswer(spec.items[0], option_ids=('opt_2',)),
        ItemAnswer(spec.items[1], option_ids=('opt_1', 'opt_3'), text='SAML'),
    ))
    formatted = format_claude_ask_user_answer(ans, tool_input['questions'])
    assert formatted['answers'] == {
        'Which database should we use?': 'PostgreSQL',
        'Which auth providers do you want?': 'Google, Email, SAML',
    }
    assert 'Which database should we use?: PostgreSQL' in formatted['summary']
    assert 'Which auth providers do you want?: Google, Email, SAML' in formatted['summary']


def test_claude_ask_user_truncates_excess_questions_and_options_safely():
    tool_input = {
        'questions': [
            {
                'question': f'Question {i}',
                'header': f'Header {i} ' + ('x' * 50),
                'options': [
                    {'label': f'Option {j}', 'description': f'Desc {j}'}
                    for j in range(1, 8)
                ],
                'multiSelect': False,
            }
            for i in range(1, 7)
        ],
    }

    spec, keys = claude_ask_user_to_spec(tool_input)
    assert len(spec.items) == MAX_QUESTIONS
    assert len(keys) == MAX_QUESTIONS
    for item in spec.items:
        assert len(item.options) == MAX_OPTIONS
        assert item.allow_free_text is True
        assert len(item.short or '') <= 40
        assert 'Option 6' in (item.details or '')
        assert 'Option 7' in (item.details or '')


def test_claude_ask_user_single_option_and_free_text_answers():
    tool_input = {
        'questions': [
            {
                'question': 'Deploy now?',
                'header': 'Deploy',
                'options': [
                    {'label': 'Yes, deploy now', 'description': 'Run release'},
                    {'label': 'Wait', 'description': 'Hold off'},
                ],
                'multiSelect': False,
            },
        ],
    }

    spec, _keys = claude_ask_user_to_spec(tool_input)
    assert len(spec.items) == 1

    opt_formatted = format_claude_ask_user_answer(
        QuestionAnswer.option('opt_1', 'Yes, deploy now'),
        tool_input['questions'],
    )
    assert opt_formatted['answers'] == {'Deploy now?': 'Yes, deploy now'}

    free_formatted = format_claude_ask_user_answer(
        QuestionAnswer.free_text('Deploy after 5pm UTC'),
        tool_input['questions'],
    )
    assert free_formatted['answers'] == {'Deploy now?': 'Deploy after 5pm UTC'}


def test_claude_ask_user_rejects_empty_or_invalid_input():
    with pytest.raises(QuestionValidationError):
        claude_ask_user_to_spec({'questions': []})
    with pytest.raises(QuestionValidationError):
        claude_ask_user_to_spec({})


@pytest.mark.asyncio
async def test_handle_claude_ask_user_success_cancel_unavailable_and_immutability():
    tool_input = {
        'questions': [
            {
                'question': 'Pick a framework',
                'header': 'Framework',
                'options': [
                    {'label': 'FastAPI', 'description': 'Async Python'},
                    {'label': 'Django', 'description': 'Batteries included'},
                ],
                'multiSelect': False,
            },
        ],
        'metadata': {'source': 'plan'},
    }

    async def ask_ok(_spec: QuestionSpec) -> QuestionAnswer:
        return QuestionAnswer.option('opt_1', 'FastAPI')

    ok, payload = await handle_claude_ask_user(tool_input, ask=ask_ok)
    assert ok is True
    assert payload == {
        'updatedInput': {
            **tool_input,
            'answers': {'Pick a framework': 'FastAPI'},
        },
    }
    # Original input dict is never mutated.
    assert 'answers' not in tool_input

    async def ask_cancel(_spec: QuestionSpec) -> QuestionAnswer:
        raise QuestionTurnCancelled('cancelled')

    ok_c, reason_c = await handle_claude_ask_user(tool_input, ask=ask_cancel)
    assert ok_c is False
    assert isinstance(reason_c, str) and 'cancelled' in reason_c.lower()

    # No broker context -> QuestionChannelUnavailable -> clean (False, reason).
    ok_u, reason_u = await handle_claude_ask_user(tool_input)
    assert ok_u is False
    assert isinstance(reason_u, str) and 'interactive' in reason_u.lower()

    # Invalid input -> clean (False, reason).
    ok_bad, reason_bad = await handle_claude_ask_user({'questions': []})
    assert ok_bad is False
    assert isinstance(reason_bad, str) and 'invalid' in reason_bad.lower()


@pytest.mark.asyncio
async def test_handle_claude_ask_user_end_to_end_with_broker():
    tool_input = {
        'questions': [
            {
                'question': 'Preferred package manager?',
                'header': 'Packages',
                'options': [
                    {'label': 'uv', 'description': 'Fast Python manager'},
                    {'label': 'pip', 'description': 'Standard pip'},
                ],
                'multiSelect': False,
            },
            {
                'question': 'Include linters?',
                'header': 'Linters',
                'options': [
                    {'label': 'ruff', 'description': 'Linter & formatter'},
                    {'label': 'mypy', 'description': 'Type checker'},
                ],
                'multiSelect': True,
            },
        ],
    }

    task, events = await _run_with_broker(handle_claude_ask_user(tool_input))
    req = events[0]
    assert req['type'] == 'question_request'
    assert [q['id'] for q in req['questions']] == ['q1', 'q2']

    resolved = await resolve_question(
        req['request_id'],
        'user-hq',
        QuestionAction.ANSWER,
        answers=[
            {'question_id': 'q1', 'option_ids': ['opt_1']},
            {'question_id': 'q2', 'option_ids': ['opt_1', 'opt_2']},
        ],
    )
    assert resolved is True

    ok, payload = await task
    assert ok is True
    assert payload == {
        'updatedInput': {
            **tool_input,
            'answers': {
                'Preferred package manager?': 'uv',
                'Include linters?': 'ruff, mypy',
            },
        },
    }


def test_elicitation_legacy_enum_names_and_mcp_2025_11_anyof_array():
    params = {
        'message': 'Region and scopes',
        'requestedSchema': {
            'type': 'object',
            'properties': {
                'region': {
                    'type': 'string',
                    'enum': ['us', 'eu'],
                    'enumNames': ['United States', 'Europe'],
                    'default': 'eu',
                },
                'scopes': {
                    'type': 'array',
                    'items': {
                        'anyOf': [
                            {'const': 'read', 'title': 'Read access'},
                            {'const': 'write', 'title': 'Write access'},
                        ],
                    },
                },
                'ports': {
                    'type': 'array',
                    'items': {'type': 'integer'},
                },
            },
            'required': ['region', 'scopes'],
        },
    }

    spec, fields = elicitation_to_question_spec(params)
    assert [(o.id, o.label) for o in spec.items[0].options] == [('us', 'United States'), ('eu', 'Europe')]
    assert spec.items[0].recommended_option_id == 'eu'
    assert spec.items[1].multiple is True
    assert [(o.id, o.label) for o in spec.items[1].options] == [('read', 'Read access'), ('write', 'Write access')]

    ans = QuestionAnswer.of_items((
        ItemAnswer(spec.items[0], option_ids=('us',)),
        ItemAnswer(spec.items[1], option_ids=('read', 'write')),
        ItemAnswer(spec.items[2], text='80, 443'),
    ))
    assert answer_to_elicitation_content(ans, fields) == {
        'region': 'us',
        'scopes': ['read', 'write'],
        'ports': [80, 443],
    }


def test_elicitation_boolean_and_batch_multiline_free_text_and_long_names():
    long_prop = 'very_long_property_name_' + ('x' * 90)
    params = {
        'message': 'Confirm settings',
        'requestedSchema': {
            'type': 'object',
            'properties': {
                long_prop: {'type': 'boolean'},
                'comment': {'type': 'string'},
            },
            'required': [long_prop, 'comment'],
        },
    }
    spec, fields = elicitation_to_question_spec(params)
    assert len(spec.items[0].id) <= 80
    assert fields[0].name == long_prop

    # Multi-line batch free-text reply (e.g., from a chat app).
    content = answer_to_elicitation_content(
        QuestionAnswer.free_text('1. yes\n2. looks good'),
        fields,
    )
    assert content == {long_prop: True, 'comment': 'looks good'}

    # Ambiguous boolean text fails cleanly.
    with pytest.raises(ElicitationAnswerError, match='boolean'):
        answer_to_elicitation_content(
            QuestionAnswer.free_text('maybe\nfine'),
            fields,
        )

    # Misaligned multi-line reply fails even when all fields are optional
    # instead of silently discarding user input.
    optional_spec = {
        'message': 'Optional settings',
        'requestedSchema': {
            'type': 'object',
            'properties': {
                'a': {'type': 'string'},
                'b': {'type': 'string'},
            },
        },
    }
    _opt_spec, opt_fields = elicitation_to_question_spec(optional_spec)
    with pytest.raises(ElicitationAnswerError, match='Expected 2 answers'):
        answer_to_elicitation_content(QuestionAnswer.free_text('only one line'), opt_fields)


@pytest.mark.asyncio
async def test_handle_codex_elicitation_url_mode_and_outer_task_cancellation():
    url_params = {
        'mode': 'url',
        'message': 'Sign in via browser',
        'url': 'https://login.example.org/device',
    }

    async def ask_allow(_spec: QuestionSpec) -> QuestionAnswer:
        return QuestionAnswer.option('allow', 'Allow')

    async def ask_decline(_spec: QuestionSpec) -> QuestionAnswer:
        return QuestionAnswer.option('decline', 'Decline')

    assert await handle_codex_elicitation(url_params, ask=ask_allow) == {
        'action': 'accept',
        'content': None,
    }
    assert await handle_codex_elicitation(url_params, ask=ask_decline) == {
        'action': 'decline',
        'content': None,
    }

    # Outer asyncio.CancelledError (not QuestionTurnCancelled) propagates cleanly.
    async def ask_outer_cancel(_spec: QuestionSpec) -> QuestionAnswer:
        raise asyncio.CancelledError('task shutdown')

    with pytest.raises(asyncio.CancelledError):
        await handle_codex_elicitation(url_params, ask=ask_outer_cancel)
    with pytest.raises(asyncio.CancelledError):
        await handle_acp_elicitation(url_params, ask=ask_outer_cancel)
    with pytest.raises(asyncio.CancelledError):
        await handle_claude_ask_user({'questions': [{'question': 'Continue?'}]}, ask=ask_outer_cancel)


def test_claude_ask_user_preserves_long_labels_and_accepts_question_keys():
    long_label = 'Long option label ' + ('L' * 220)
    long_question = 'Long question text ' + ('Q' * 2050)
    tool_input = {
        'questions': [
            {
                'question': long_question,
                'header': 'Long',
                'options': [{'label': long_label, 'description': 'D' * 600}],
                'multiSelect': False,
            },
            {
                'question': 'Optional follow-up?',
                'header': 'Follow-up',
                'options': [{'label': 'Yes'}, {'label': 'No'}],
                'multiSelect': False,
            },
        ],
    }

    spec, keys = claude_ask_user_to_spec(tool_input)
    assert keys[0] == long_question
    assert len(spec.items[0].prompt) <= 2000
    assert len(spec.items[0].options[0].label) <= 200
    assert len(spec.items[0].options[0].description or '') <= 500

    # First answered, second skipped -> full original label & question key preserved.
    ans = QuestionAnswer.of_items((
        ItemAnswer(spec.items[0], option_ids=('opt_1',)),
        ItemAnswer(spec.items[1], skipped=True),
    ))
    formatted = format_claude_ask_user_answer(ans, tool_input['questions'])
    assert formatted['answers'] == {long_question: long_label}

    # Passing question_keys (list[str]) works too.
    formatted_from_keys = format_claude_ask_user_answer(
        QuestionAnswer.free_text('1. First reply\n2. Second reply'),
        keys,
    )
    assert formatted_from_keys['answers'] == {
        long_question: 'First reply',
        'Optional follow-up?': 'Second reply',
    }


# ---------------------------------------------------------------------------
# Audit regressions: H5 (ReDoS), M4 (URL spoofing), M13c (array items),
# L5 (partial ItemAnswer IDs), concurrency, auto-submit safety, all-skipped.
# ---------------------------------------------------------------------------

def test_elicitation_pattern_length_cap_invalid_and_redos_timeout():
    # Overlong pattern (> 256 chars) rejected at spec build time.
    with pytest.raises(UnsupportedElicitationError, match='maximum length'):
        elicitation_to_question_spec({
            'message': 'Token',
            'requestedSchema': {
                'type': 'object',
                'properties': {'token': {'type': 'string', 'pattern': 'a' * 257}},
                'required': ['token'],
            },
        })

    # Syntactically invalid regex rejected at spec build time.
    with pytest.raises(UnsupportedElicitationError, match='Invalid pattern'):
        elicitation_to_question_spec({
            'message': 'Token',
            'requestedSchema': {
                'type': 'object',
                'properties': {'token': {'type': 'string', 'pattern': '[unclosed'}},
                'required': ['token'],
            },
        })

    # Catastrophic backtracking pattern times out cleanly without freezing.
    spec, fields = elicitation_to_question_spec({
        'message': 'Slow pattern',
        'requestedSchema': {
            'type': 'object',
            'properties': {'code': {'type': 'string', 'pattern': r'^(a|aa)+$'}},
            'required': ['code'],
        },
    })
    assert len(spec.items) == 1
    with pytest.raises(ElicitationAnswerError, match='timed out'):
        answer_to_elicitation_content(QuestionAnswer.free_text('a' * 50 + 'b'), fields)


@pytest.mark.asyncio
async def test_handle_codex_elicitation_declines_on_redos_and_overlong_pattern():
    async def ask_evil(_spec: QuestionSpec) -> QuestionAnswer:
        return QuestionAnswer.free_text('a' * 50 + 'b')

    res = await handle_codex_elicitation(
        {
            'message': 'Check',
            'requestedSchema': {
                'type': 'object',
                'properties': {'code': {'type': 'string', 'pattern': r'^(a|aa)+$'}},
                'required': ['code'],
            },
        },
        ask=ask_evil,
    )
    assert res == {'action': 'decline', 'content': None}

    overlong_res = await handle_codex_elicitation(
        {
            'message': 'Check',
            'requestedSchema': {
                'type': 'object',
                'properties': {'code': {'type': 'string', 'pattern': 'x' * 300}},
            },
        },
        ask=ask_evil,
    )
    assert overlong_res == {'action': 'decline', 'content': None}


@pytest.mark.parametrize('bad_url', [
    'https://trusted.com@',
    'https://:8080/x',
    'https://trusted.com@evil.example/login',
    'https://user:pass@example.com/auth',
    'https://@example.com/auth',
    'https://example.com/ok\r\nHost: trusted.com',
    'https://example.com/ok\nNext: line',
    'https://example.com/ok\tfoo',
    'https://example.com/has space',
    'https://example.com/\x00null',
    'https://example.com/\x1fctrl',
    'https://example.com/\x7fdel',
    'https:///no-host',
    'https://example.com:notaport/x',
    'ftp://example.com/file',
])
def test_url_elicitation_rejects_hostile_hostless_userinfo_and_control_urls(bad_url: str):
    with pytest.raises(UnsupportedElicitationError, match='Unsupported elicitation URL'):
        elicitation_to_question_spec({
            'mode': 'url',
            'message': 'Authorize',
            'url': bad_url,
        })


@pytest.mark.parametrize('bad_items', [
    [{'type': 'string'}, {'type': 'integer'}],  # JSON Schema tuple items list
    {'type': 'array', 'items': {'type': 'string'}},  # nested array
    {'type': 'object', 'properties': {'a': {'type': 'string'}}},  # nested object
    {'type': 'null'},
    {'type': ['null']},
    {'properties': {'a': {'type': 'string'}}},  # implicit object
    {'items': {'type': 'string'}},  # implicit nested array
    False,
])
def test_elicitation_rejects_unsupported_array_items(bad_items):
    with pytest.raises(UnsupportedElicitationError):
        elicitation_to_question_spec({
            'message': 'Array test',
            'requestedSchema': {
                'type': 'object',
                'properties': {'vals': {'type': 'array', 'items': bad_items}},
            },
        })


def test_elicitation_accepts_primitive_array_item_types_and_guards_meta():
    spec, fields = elicitation_to_question_spec({
        'message': 'Primitive arrays',
        'requestedSchema': {
            'type': 'object',
            'properties': {
                's': {'type': 'array', 'items': {'type': 'string'}},
                'i': {'type': 'array', 'items': {'type': 'integer'}},
                'n': {'type': 'array', 'items': {'type': 'number'}},
                'b': {'type': 'array', 'items': {'type': 'boolean'}},
            },
        },
    })
    ans = QuestionAnswer.of_items((
        ItemAnswer(spec.items[0], text='a, b'),
        ItemAnswer(spec.items[1], text='1, 2'),
        ItemAnswer(spec.items[2], text='1.5, 2.5'),
        ItemAnswer(spec.items[3], text='yes, no'),
    ))
    assert answer_to_elicitation_content(ans, fields) == {
        's': ['a', 'b'],
        'i': [1, 2],
        'n': [1.5, 2.5],
        'b': [True, False],
    }

    from cognitrix.providers.harness_questions import FieldMeta

    bad_meta = [FieldMeta(name='nested', question_id='nested', kind='array', item_type='array')]
    with pytest.raises(ElicitationAnswerError, match='Unsupported array item type'):
        answer_to_elicitation_content(QuestionAnswer.free_text('a, b'), bad_meta)


def test_partial_item_answers_do_not_misattribute_by_position():
    # Form elicitation: only second field ('second') is present in answer.answers.
    spec, fields = elicitation_to_question_spec({
        'message': 'Two fields',
        'requestedSchema': {
            'type': 'object',
            'properties': {
                'first': {'type': 'string'},
                'second': {'type': 'string'},
            },
        },
    })
    partial_form = QuestionAnswer.of_items((
        ItemAnswer(spec.items[1], text='for-second-only'),
    ))
    assert answer_to_elicitation_content(partial_form, fields) == {'second': 'for-second-only'}

    # When NO answer IDs match expected IDs, positional fallback still works.
    custom_spec = QuestionSpec.from_tool_args(questions=[
        {'id': 'other_a', 'prompt': 'A', 'allow_free_text': True},
        {'id': 'other_b', 'prompt': 'B', 'allow_free_text': True},
    ])
    positional_form = QuestionAnswer.of_items((
        ItemAnswer(custom_spec.items[0], text='val-a'),
        ItemAnswer(custom_spec.items[1], text='val-b'),
    ))
    assert answer_to_elicitation_content(positional_form, fields) == {
        'first': 'val-a',
        'second': 'val-b',
    }

    # Claude AskUserQuestion: only q2 present in answer.answers -> q1 stays unanswered.
    tool_input = {
        'questions': [
            {'question': 'First question?', 'options': [{'label': 'A'}, {'label': 'B'}]},
            {'question': 'Second question?', 'options': [{'label': 'C'}, {'label': 'D'}]},
        ],
    }
    c_spec, _keys = claude_ask_user_to_spec(tool_input)
    partial_claude = QuestionAnswer.of_items((
        ItemAnswer(c_spec.items[1], option_ids=('opt_2',)),
    ))
    formatted = format_claude_ask_user_answer(partial_claude, tool_input['questions'])
    assert formatted['answers'] == {'Second question?': 'D'}

    # When NO answer IDs match q1/q2, positional fallback still maps in order.
    positional_claude = QuestionAnswer.of_items((
        ItemAnswer(custom_spec.items[0], text='Answer 1'),
        ItemAnswer(custom_spec.items[1], text='Answer 2'),
    ))
    formatted_pos = format_claude_ask_user_answer(positional_claude, tool_input['questions'])
    assert formatted_pos['answers'] == {
        'First question?': 'Answer 1',
        'Second question?': 'Answer 2',
    }


@pytest.mark.asyncio
async def test_concurrent_elicitation_on_same_stream_declines_without_corrupting_first():
    params1 = {
        'message': 'First prompt',
        'requestedSchema': {
            'type': 'object',
            'properties': {'name': {'type': 'string'}},
            'required': ['name'],
        },
    }
    params2 = {
        'message': 'Second prompt',
        'requestedSchema': {
            'type': 'object',
            'properties': {'other': {'type': 'string'}},
            'required': ['other'],
        },
    }

    events: list[dict] = []

    async def emit(event: dict) -> None:
        events.append(event)

    ctx = QuestionTurnContext(
        emit=emit,
        session_id='session-conc',
        stream_id='stream-conc',
        user_key='user-conc',
    )
    token = question_turn_ctx.set(ctx)
    try:
        first_task = asyncio.create_task(handle_codex_elicitation(params1))
        for _ in range(100):
            if events:
                break
            await asyncio.sleep(0)
        assert len(events) == 1
        first_req_id = events[0]['request_id']
        assert ('user-conc', 'stream-conc') in broker._PENDING_BY_STREAM

        # Second elicitation on the same stream hits _PENDING_BY_STREAM and declines cleanly.
        second_res = await handle_acp_elicitation(params2)
        assert second_res == {'action': 'decline'}
        # First elicitation is still intact and pending.
        assert broker._PENDING_BY_STREAM.get(('user-conc', 'stream-conc')) == first_req_id

        ok = await resolve_question(
            first_req_id,
            'user-conc',
            QuestionAction.ANSWER,
            answers=[{'question_id': 'name', 'text': 'alice'}],
        )
        assert ok is True
        assert await first_task == {'action': 'accept', 'content': {'name': 'alice'}}
    finally:
        question_turn_ctx.reset(token)


@pytest.mark.asyncio
async def test_elicitation_never_auto_submits_even_when_allow_auto_submit_true():
    params = {
        'message': 'Confirm with default',
        'requestedSchema': {
            'type': 'object',
            'properties': {
                'env': {
                    'type': 'string',
                    'enum': ['dev', 'prod'],
                    'default': 'dev',
                },
            },
            'required': ['env'],
        },
    }
    events: list[dict] = []

    async def emit(event: dict) -> None:
        events.append(event)

    ctx = QuestionTurnContext(
        emit=emit,
        session_id='session-auto',
        stream_id='stream-auto',
        user_key='user-auto',
        allow_auto_submit=True,
    )
    token = question_turn_ctx.set(ctx)
    try:
        task = asyncio.create_task(handle_acp_elicitation(params))
        for _ in range(100):
            if events:
                break
            await asyncio.sleep(0)
        assert len(events) == 1
        req_id = events[0]['request_id']
        pending = broker._PENDING[req_id]
        assert pending.spec.auto_submit_recommended is False
        assert pending.auto_submit_at is None
        assert events[0].get('auto_submit_at') is None

        ok = await resolve_question(
            req_id,
            'user-auto',
            QuestionAction.ANSWER,
            answers=[{'question_id': 'env', 'option_ids': ['prod']}],
        )
        assert ok is True
        assert await task == {'action': 'accept', 'content': {'env': 'prod'}}
    finally:
        question_turn_ctx.reset(token)


@pytest.mark.asyncio
async def test_claude_ask_user_all_skipped():
    tool_input = {
        'questions': [
            {
                'question': 'Database?',
                'header': 'DB',
                'options': [{'label': 'SQLite'}, {'label': 'Postgres'}],
            },
            {
                'question': 'Cache?',
                'header': 'Cache',
                'options': [{'label': 'Redis'}, {'label': 'None'}],
            },
        ],
    }
    spec, _keys = claude_ask_user_to_spec(tool_input)
    all_skipped = QuestionAnswer.of_items((
        ItemAnswer(spec.items[0], skipped=True),
        ItemAnswer(spec.items[1], skipped=True),
    ))
    formatted = format_claude_ask_user_answer(all_skipped, tool_input['questions'])
    assert formatted['answers'] == {}
    assert '(skipped)' in formatted['summary']

    # Also verify empty answer with blank text falls back to 'No answer provided.'.
    empty_formatted = format_claude_ask_user_answer(QuestionAnswer.free_text(''), tool_input['questions'])
    assert empty_formatted == {'answers': {}, 'summary': 'No answer provided.'}

    async def ask_skip(_spec: QuestionSpec) -> QuestionAnswer:
        return all_skipped

    ok, payload = await handle_claude_ask_user(tool_input, ask=ask_skip)
    assert ok is True
    assert payload == {'updatedInput': {**tool_input, 'answers': {}}}

