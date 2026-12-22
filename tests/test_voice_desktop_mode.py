"""Tests for Part 2 Skydive #5: Voice-first desktop mode
(cognitrix/sessions/voice_desktop.py, live_voice.py, api/routes/live_voice.py)."""
from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from cognitrix.computer import overlay
from cognitrix.sessions import live_voice, voice_desktop
from cognitrix.sessions.voice_desktop import (
    PREP_KNOWLEDGE,
    PREP_MEMORY,
    PREP_WINDOWS,
    READ_ONLY_PREP_KINDS,
    VoiceDesktopSpeculator,
    VoiceProgressNarrator,
    classify_readonly_prep,
    emit_overlay_note,
    format_progress_cue,
    is_mutating_intent,
)


# ---------------------------------------------------------------- mutating intent & classifier


@pytest.mark.parametrize(
    'phrase',
    [
        'send an email to Alice',
        'delete old files in the folder',
        'remove the calendar entry',
        'pay the utility invoice now',
        'buy two tickets for Friday',
        'purchase the annual plan',
        'transfer money to savings',
        'submit the expense form',
        'post an update to Slack',
        'publish the release notes',
        'click the confirm button',
        'type my address into the form',
        'write a quick reply to Bob',
        'edit the budget spreadsheet',
        'close the Chrome window',
        'quit Slack right now',
        'kill the stuck process',
        'reset all settings to default',
        'cancel tomorrow meeting',
        'approve the pull request',
        'book a flight to Berlin',
        'order lunch for the team',
        'email Sarah the latest deck',
        'reply to the top thread',
        'forward this message to ops',
        'she is clicking the save button',
        'I sent the document earlier',
    ],
)
def test_is_mutating_intent_catches_mutating_verbs(phrase):
    assert is_mutating_intent(phrase) is True


@pytest.mark.parametrize(
    'phrase',
    [
        '',
        '   ',
        'what windows are currently open on my screen',
        'do you remember what I prefer from last time',
        'check the onboarding handbook and policy docs',
        'look at the postgres manual guide',
        'which browser tabs are open right now',
    ],
)
def test_is_mutating_intent_allows_readonly_phrases(phrase):
    assert is_mutating_intent(phrase) is False


def test_classify_readonly_prep_gating_and_kinds():
    # Fewer than 3 non-trivial words -> empty.
    assert classify_readonly_prep('') == []
    assert classify_readonly_prep('screen') == []
    assert classify_readonly_prep('open browser') == []
    assert classify_readonly_prep('um uh window') == []
    assert classify_readonly_prep('hi ok screen') == []
    assert classify_readonly_prep('a the policy') == []

    # Mutating intent -> always empty, even when mentioning read-only topics.
    assert classify_readonly_prep('close the browser window right now') == []
    assert classify_readonly_prep('delete my notes from last time') == []
    assert classify_readonly_prep('email the policy manual to finance') == []
    assert classify_readonly_prep('click the open tab in chrome') == []

    # Read-only classifications.
    assert classify_readonly_prep('what windows are open on my screen') == [PREP_WINDOWS]
    assert classify_readonly_prep('do you remember my notes from earlier') == [PREP_MEMORY]
    assert classify_readonly_prep('check the company policy manual guide') == [PREP_KNOWLEDGE]

    combined = classify_readonly_prep('check my open browser tabs notes and policy docs')
    assert combined == [PREP_WINDOWS, PREP_MEMORY, PREP_KNOWLEDGE]
    assert set(combined) <= READ_ONLY_PREP_KINDS


# ---------------------------------------------------------------- VoiceDesktopSpeculator


async def test_speculator_launches_deduplicates_debounces_and_consumes():
    calls: dict[str, int] = {'windows': 0, 'memory': 0, 'knowledge': 0}

    async def load_windows(_q: str) -> list[str]:
        calls['windows'] += 1
        return ['Gmail - Chrome', 'Notes']

    async def load_memory(q: str) -> list[str]:
        calls['memory'] += 1
        return [f'mem:{q}']

    async def load_knowledge(q: str) -> list[str]:
        calls['knowledge'] += 1
        return [f'kb:{q}']

    now = [100.0]
    spec = VoiceDesktopSpeculator(
        'u1',
        session_id='s1',
        agent_id='a1',
        debounce_ms=250,
        window_loader=load_windows,
        memory_loader=load_memory,
        knowledge_loader=load_knowledge,
        clock=lambda: now[0],
    )

    # First qualifying partial launches immediately.
    launched1 = spec.on_partial_transcript('what windows are open right now')
    assert launched1 == [PREP_WINDOWS]

    # Within debounce window (100ms < 250ms), new kinds wait.
    now[0] += 0.1
    launched2 = spec.on_partial_transcript('what windows are open and check my notes')
    assert launched2 == []

    # After debounce window (300ms >= 250ms), new kind launches, existing kind deduplicated.
    now[0] += 0.3
    launched3 = spec.on_partial_transcript('what windows are open and check my notes')
    assert launched3 == [PREP_MEMORY]

    # Repeating the same partial deduplicates completely.
    now[0] += 1.0
    assert spec.on_partial_transcript('what windows are open and check my notes') == []

    # Matching final transcript (high Jaccard overlap) consumes both results.
    results = await spec.consume_or_discard('what windows are open and check my notes please')
    assert results['windows'] == ['Gmail - Chrome', 'Notes']
    assert results['memory'] == ['mem:what windows are open and check my notes']
    assert calls == {'windows': 1, 'memory': 1, 'knowledge': 0}
    assert spec.stats() == {'launched': 2, 'consumed': 2, 'discarded': 0, 'blocked_mutating': 0}


async def test_speculator_discards_and_cancels_on_divergence_or_mutation():
    cancelled = asyncio.Event()

    async def slow_windows(_q: str) -> list[str]:
        try:
            await asyncio.sleep(10)
            return ['never']
        except asyncio.CancelledError:
            cancelled.set()
            raise

    spec = VoiceDesktopSpeculator('u1', debounce_ms=0, window_loader=slow_windows)
    assert spec.on_partial_transcript('show me the open browser windows') == [PREP_WINDOWS]
    await asyncio.sleep(0)

    # Final transcript diverges (Jaccard < 0.5) -> cancelled & discarded.
    out = await spec.consume_or_discard('tell me a short bedtime story about stars')
    assert out == {}
    assert cancelled.is_set()
    assert spec.stats() == {'launched': 1, 'consumed': 0, 'discarded': 1, 'blocked_mutating': 0}

    # Mutating partial transcript is blocked immediately.
    assert spec.on_partial_transcript('click submit and email the report') == []
    assert spec.stats()['blocked_mutating'] == 1

    # Partial starts benign then turns mutating -> cancels pending task & increments blocked_mutating.
    cancelled2 = asyncio.Event()

    async def slow_windows2(_q: str) -> list[str]:
        try:
            await asyncio.sleep(10)
            return ['never']
        except asyncio.CancelledError:
            cancelled2.set()
            raise

    spec2 = VoiceDesktopSpeculator('u1', debounce_ms=0, window_loader=slow_windows2)
    assert spec2.on_partial_transcript('check the browser window on screen') == [PREP_WINDOWS]
    await asyncio.sleep(0)
    assert spec2.on_partial_transcript('check the browser window and close it') == []
    await asyncio.sleep(0)
    assert cancelled2.is_set()
    assert spec2.stats() == {'launched': 1, 'consumed': 0, 'discarded': 1, 'blocked_mutating': 1}


async def test_speculator_caps_concurrency_bounds_timeout_and_cancels_all():
    cancelled_tasks = 0

    async def fast_loader(_q: str) -> str:
        return 'fast-ok'

    async def hanging_loader(_q: str) -> str:
        nonlocal cancelled_tasks
        try:
            await asyncio.sleep(10)
            return 'too-late'
        except asyncio.CancelledError:
            cancelled_tasks += 1
            raise

    # Max concurrent cap <= 3 even if caller passes higher value.
    spec = VoiceDesktopSpeculator(
        'u1',
        debounce_ms=0,
        max_concurrent=10,
        window_loader=fast_loader,
        memory_loader=hanging_loader,
        knowledge_loader=hanging_loader,
    )
    assert spec.max_concurrent == 3
    launched = spec.on_partial_transcript('check my open browser windows notes and policy docs')
    assert launched == [PREP_WINDOWS, PREP_MEMORY, PREP_KNOWLEDGE]

    # Bounded consume returns fast result and cancels hanging tasks past timeout.
    results = await spec.consume_or_discard(
        'check my open browser windows notes and policy docs',
        timeout=0.05,
    )
    assert results == {PREP_WINDOWS: 'fast-ok'}
    assert cancelled_tasks == 2
    assert spec.stats() == {'launched': 3, 'consumed': 1, 'discarded': 2, 'blocked_mutating': 0}

    # Explicit cancel_all cancels in-flight tasks safely and is idempotent.
    spec_cancel = VoiceDesktopSpeculator('u1', debounce_ms=0, window_loader=hanging_loader)
    assert spec_cancel.on_partial_transcript('which browser windows are open') == [PREP_WINDOWS]
    await asyncio.sleep(0)
    spec_cancel.cancel_all()
    spec_cancel.cancel_all()
    await asyncio.sleep(0)
    assert cancelled_tasks == 3
    assert spec_cancel.stats() == {'launched': 1, 'consumed': 0, 'discarded': 1, 'blocked_mutating': 0}


# ---------------------------------------------------------------- VoiceProgressNarrator


def test_format_progress_cue_variants():
    assert format_progress_cue('open_app', 'Gmail') == 'Opening Gmail…'
    assert format_progress_cue('look_at_window', 'Chrome') == 'Looking at Chrome…'
    assert format_progress_cue('click_element', 'Submit') == 'Clicking Submit…'
    assert format_progress_cue('run_action_plan', details={'steps': ['a', 'b', 'c']}) == 'Running 3 steps…'
    assert format_progress_cue('run_action_plan', details={'n': 1}) == 'Running 1 step…'
    assert format_progress_cue('do_in_window', 'fill the invoice') == 'Working on fill the invoice…'
    assert format_progress_cue('show_on_screen', 'Save button') == 'Pointing to Save button…'
    assert (
        format_progress_cue('countdown', 'sending the email', {'seconds': 3})
        == 'Pausing 3 seconds before sending the email. Say stop to cancel.'
    )
    assert format_progress_cue('', '') == ''


def test_narrator_rate_limits_deduplicates_and_respects_user_speaking():
    narrator = VoiceProgressNarrator(min_interval_s=2.0)

    # Suppressed while user is speaking (never queued).
    assert narrator.should_narrate('open_app', 'Gmail', now=10.0, user_speaking=True) is None

    # First cue when user is silent goes through immediately.
    assert narrator.should_narrate('open_app', 'Gmail', now=10.1, user_speaking=False) == 'Opening Gmail…'

    # Too soon (< 2.0s) for a different tool -> suppressed.
    assert narrator.should_narrate('click_element', 'Submit', now=11.0, user_speaking=False) is None

    # Exact duplicate suppressed even after min_interval_s.
    assert narrator.should_narrate('open_app', 'Gmail', now=13.5, user_speaking=False) is None

    # New cue after min_interval_s passes.
    assert narrator.should_narrate('click_element', 'Submit', now=13.5, user_speaking=False) == 'Clicking Submit…'

    # Suppressed when user starts speaking again, and does not emit stale cue afterward.
    assert narrator.should_narrate('look_at_window', 'Inbox', now=16.0, user_speaking=True) is None
    assert narrator.should_narrate('do_in_window', 'check drafts', now=16.1, user_speaking=False) == 'Working on check drafts…'


async def test_emit_overlay_note_mirrors_and_swallows_errors(monkeypatch):
    queue = overlay.hub.subscribe()
    try:
        narrator = VoiceProgressNarrator(min_interval_s=0.0, mirror_overlay=True, agent_name='Ada', agent_id='a1')
        cue = narrator.should_narrate('open_app', 'Gmail', now=1.0)
        assert cue == 'Opening Gmail…'
        event = await asyncio.wait_for(queue.get(), timeout=1.0)
        assert event['kind'] == 'note'
        assert event['label'] == 'Opening Gmail…'
        assert event['agent'] == 'Ada' and event['agent_id'] == 'a1'
    finally:
        overlay.hub.unsubscribe(queue)

    # Swallows errors if overlay.show_note raises.
    def broken_show_note(*_args, **_kwargs):
        raise RuntimeError('overlay inactive')

    monkeypatch.setattr(overlay, 'show_note', broken_show_note)
    assert emit_overlay_note('Opening Gmail…') is None


# ---------------------------------------------------------------- live_voice + routes integration


def test_instructions_and_provider_partial_events():
    base = live_voice.instructions('Ada', 'person: hi', 'Helps out.')
    desktop = live_voice.instructions('Ada', 'person: hi', 'Helps out.', desktop_mode=True)
    assert 'Desktop mode' not in base
    assert 'Desktop mode' in desktop and 'progress' in desktop.lower()
    assert desktop.endswith('person: hi')

    # OpenAI partial transcript delta.
    assert live_voice.openai_to_browser({
        'type': 'conversation.item.input_audio_transcription.delta',
        'delta': 'check open windows',
    }) == [{'type': 'partial_user_text', 'text': 'check open windows'}]
    assert live_voice.openai_to_browser({
        'type': 'conversation.item.input_audio_transcription.delta',
        'delta': '',
    }) == []

    # Gemini incremental inputTranscription emits both user_text and partial_user_text.
    state = live_voice.GeminiState()
    out1 = live_voice.gemini_to_browser(
        {'serverContent': {'inputTranscription': {'text': 'what windows '}}}, state,
    )
    assert out1 == [
        {'type': 'user_text', 'text': 'what windows ', 'partial': True},
        {'type': 'partial_user_text', 'text': 'what windows'},
    ]
    out2 = live_voice.gemini_to_browser(
        {'serverContent': {'inputTranscription': {'text': 'are open'}}}, state,
    )
    assert out2 == [
        {'type': 'user_text', 'text': 'are open', 'partial': True},
        {'type': 'partial_user_text', 'text': 'what windows are open'},
    ]
    # Model turn resets partial transcript accumulation.
    live_voice.gemini_to_browser(
        {'serverContent': {'outputTranscription': {'text': 'Checking'}, 'turnComplete': True}}, state,
    )
    assert state.partial_transcript == ''


class FakeUpstreamSocket:
    def __init__(self, messages: list[str] | None = None):
        self.sent: list[dict[str, Any]] = []
        self.queue: asyncio.Queue[str] = asyncio.Queue()
        for m in messages or []:
            self.queue.put_nowait(m)
        self.closed = False

    async def send(self, raw: str) -> None:
        self.sent.append(json.loads(raw))

    async def close(self) -> None:
        self.closed = True

    def __aiter__(self):
        return self

    async def __anext__(self) -> str:
        return await self.queue.get()


def _make_client(monkeypatch, provider='openai', key='o-key'):
    from cognitrix.api.routes import live_voice as routes
    from cognitrix.common.security import AuthContext, get_auth_context, jwt_only
    from cognitrix.meetings import voice

    async def voices_for(user_id, settings):
        talker = voice.Voice(provider, key, 'marin', settings.realtime_model or 'gpt-realtime')
        return voice.Voice(), talker

    monkeypatch.setattr(voice, 'voices_for', voices_for)
    app = FastAPI()
    app.include_router(routes.live_voice_api)
    ctx = AuthContext(user=SimpleNamespace(id='u1', name='Amos'))
    app.dependency_overrides[jwt_only] = lambda: ctx
    app.dependency_overrides[get_auth_context] = lambda: ctx
    return TestClient(app)


def test_post_audio_live_returns_desktop_mode_flag_and_sets_ticket(monkeypatch):
    client = _make_client(monkeypatch)
    res_off = client.post('/audio/live', json={})
    assert res_off.status_code == 200
    data_off = res_off.json()
    assert data_off['desktop_mode'] is False
    token_off = data_off['path'].split('ticket=')[-1]
    ticket_off = live_voice.redeem(token_off)
    assert ticket_off is not None and ticket_off.desktop_mode is False

    res_on = client.post('/audio/live', json={'desktop_mode': True, 'agent_id': 'agent-42'})
    assert res_on.status_code == 200
    data_on = res_on.json()
    assert data_on['desktop_mode'] is True
    token_on = data_on['path'].split('ticket=')[-1]
    ticket_on = live_voice.redeem(token_on)
    assert ticket_on is not None
    assert ticket_on.desktop_mode is True
    assert ticket_on.agent_id == 'agent-42'
    assert 'Desktop mode' in ticket_on.instructions


def test_relay_desktop_mode_speculates_narrates_and_cleans_up(monkeypatch):
    created_speculators: list[VoiceDesktopSpeculator] = []
    cancel_calls = {'count': 0}

    class TrackingSpeculator(VoiceDesktopSpeculator):
        def __init__(self, user_key, **kwargs):
            kwargs.setdefault('debounce_ms', 0)
            kwargs['window_loader'] = self._fake_windows
            super().__init__(user_key, **kwargs)
            created_speculators.append(self)

        async def _fake_windows(self, _q: str) -> list[dict[str, str]]:
            return [{'title': 'Gmail - Chrome'}]

        def cancel_all(self) -> None:
            cancel_calls['count'] += 1
            super().cancel_all()

    monkeypatch.setattr(voice_desktop, 'VoiceDesktopSpeculator', TrackingSpeculator)

    upstream = FakeUpstreamSocket([
        json.dumps({'type': 'input_audio_buffer.speech_started'}),
        json.dumps({
            'type': 'conversation.item.input_audio_transcription.delta',
            'delta': 'what windows are ',
        }),
        json.dumps({
            'type': 'conversation.item.input_audio_transcription.delta',
            'delta': 'open on my screen',
        }),
        json.dumps({
            'type': 'conversation.item.input_audio_transcription.completed',
            'transcript': 'what windows are open on my screen',
        }),
    ])

    async def open_(self):
        self.ws = upstream

    monkeypatch.setattr(live_voice.Upstream, 'open', open_)
    client = _make_client(monkeypatch, provider='openai')
    start = client.post('/audio/live', json={'desktop_mode': True}).json()
    assert start['desktop_mode'] is True

    with client.websocket_connect('/' + start['path']) as ws:
        ready = json.loads(ws.receive_text())
        assert ready['type'] == 'ready' and ready['desktop_mode'] is True
        assert json.loads(ws.receive_text()) == {'type': 'speech_started'}
        assert json.loads(ws.receive_text()) == {'type': 'partial_user_text', 'text': 'what windows are'}
        assert json.loads(ws.receive_text()) == {'type': 'partial_user_text', 'text': 'what windows are open on my screen'}
        assert json.loads(ws.receive_text()) == {'type': 'user_text', 'text': 'what windows are open on my screen'}
        spec_ready = json.loads(ws.receive_text())
        assert spec_ready == {'type': 'speculative_ready', 'kinds': ['windows']}

        # Now user_speaking is False -> progress frame narrates via upstream 'say'.
        ws.send_text(json.dumps({'type': 'progress', 'tool': 'open_app', 'label': 'Gmail'}))
        # Duplicate immediately after -> rate-limited / deduplicated.
        ws.send_text(json.dumps({'type': 'progress', 'tool': 'open_app', 'label': 'Gmail'}))
        # Also test browser-originated partial_transcript frame.
        ws.send_text(json.dumps({'type': 'partial_transcript', 'text': 'check my open browser tabs'}))

        for _ in range(50):
            if len(upstream.sent) >= 2:
                break
            time.sleep(0.02)

    # OpenAI say sends [conversation.item.create, response.create] once (duplicate suppressed).
    assert len(upstream.sent) == 2
    assert upstream.sent[0]['type'] == 'conversation.item.create'
    assert upstream.sent[0]['item']['content'][0]['text'] == 'Opening Gmail…'
    assert upstream.sent[1] == {'type': 'response.create'}

    # Speculator was created and cancel_all() ran in finally:.
    assert len(created_speculators) == 1
    assert cancel_calls['count'] == 1
    assert created_speculators[0].stats()['consumed'] == 1


def test_relay_suppresses_progress_while_user_speaking(monkeypatch):
    upstream = FakeUpstreamSocket([
        json.dumps({'type': 'input_audio_buffer.speech_started'}),
    ])

    async def open_(self):
        self.ws = upstream

    monkeypatch.setattr(live_voice.Upstream, 'open', open_)
    client = _make_client(monkeypatch, provider='openai')
    start = client.post('/audio/live', json={'desktop_mode': True}).json()

    with client.websocket_connect('/' + start['path']) as ws:
        assert json.loads(ws.receive_text())['type'] == 'ready'
        assert json.loads(ws.receive_text())['type'] == 'speech_started'
        # User is currently speaking -> progress frame must be suppressed.
        ws.send_text(json.dumps({'type': 'progress', 'tool': 'click_element', 'label': 'Submit'}))
        time.sleep(0.08)

    assert upstream.sent == []


def test_relay_discards_speculation_when_final_transcript_diverges(monkeypatch):
    created: list[VoiceDesktopSpeculator] = []

    class TrackingSpeculator(VoiceDesktopSpeculator):
        def __init__(self, user_key, **kwargs):
            kwargs.setdefault('debounce_ms', 0)
            kwargs['window_loader'] = self._load_windows
            super().__init__(user_key, **kwargs)
            created.append(self)

        async def _load_windows(self, _q: str) -> list[str]:
            return ['Chrome']

    monkeypatch.setattr(voice_desktop, 'VoiceDesktopSpeculator', TrackingSpeculator)

    upstream = FakeUpstreamSocket([
        json.dumps({'type': 'input_audio_buffer.speech_started'}),
        json.dumps({
            'type': 'conversation.item.input_audio_transcription.delta',
            'delta': 'what windows are open on screen',
        }),
        json.dumps({
            'type': 'conversation.item.input_audio_transcription.completed',
            'transcript': 'actually tell me a funny riddle about penguins',
        }),
        json.dumps({'type': 'response.done', 'response': {'status': 'completed'}}),
    ])

    async def open_(self):
        self.ws = upstream

    monkeypatch.setattr(live_voice.Upstream, 'open', open_)
    client = _make_client(monkeypatch, provider='openai')
    start = client.post('/audio/live', json={'desktop_mode': True}).json()

    events: list[dict[str, Any]] = []
    with client.websocket_connect('/' + start['path']) as ws:
        for _ in range(5):
            events.append(json.loads(ws.receive_text()))

    assert [e['type'] for e in events] == [
        'ready',
        'speech_started',
        'partial_user_text',
        'user_text',
        'turn_done',
    ]
    assert len(created) == 1
    assert created[0].stats() == {'launched': 1, 'consumed': 0, 'discarded': 1, 'blocked_mutating': 0}


def test_relay_gemini_incremental_transcript_and_progress(monkeypatch):
    created: list[VoiceDesktopSpeculator] = []

    class TrackingSpeculator(VoiceDesktopSpeculator):
        def __init__(self, user_key, **kwargs):
            kwargs.setdefault('debounce_ms', 0)
            kwargs['knowledge_loader'] = self._load_kb
            super().__init__(user_key, **kwargs)
            created.append(self)

        async def _load_kb(self, _q: str) -> list[dict[str, str]]:
            return [{'title': 'PTO Policy'}]

    monkeypatch.setattr(voice_desktop, 'VoiceDesktopSpeculator', TrackingSpeculator)

    upstream = FakeUpstreamSocket([
        json.dumps({'serverContent': {'inputTranscription': {'text': 'check the policy '}}}),
        json.dumps({'serverContent': {'inputTranscription': {'text': 'manual guide'}}}),
        json.dumps({'serverContent': {'outputTranscription': {'text': 'Checking now.'}, 'turnComplete': True}}),
    ])

    async def open_(self):
        self.ws = upstream

    monkeypatch.setattr(live_voice.Upstream, 'open', open_)
    client = _make_client(monkeypatch, provider='google')
    start = client.post('/audio/live', json={'desktop_mode': True}).json()

    received: list[dict[str, Any]] = []
    with client.websocket_connect('/' + start['path']) as ws:
        for _ in range(8):
            received.append(json.loads(ws.receive_text()))
        ws.send_text(json.dumps({
            'type': 'progress',
            'tool': 'run_action_plan',
            'details': {'steps': ['open', 'search']},
        }))
        for _ in range(50):
            if upstream.sent:
                break
            time.sleep(0.02)

    assert any(e == {'type': 'speculative_ready', 'kinds': ['knowledge']} for e in received)
    assert upstream.sent[0]['clientContent']['turns'][0]['parts'][0]['text'] == 'Running 2 steps…'
    assert created[0].stats()['consumed'] == 1


def test_relay_non_desktop_mode_ignores_progress_and_skips_speculator(monkeypatch):
    instantiated = {'count': 0}

    class ShouldNotInstantiate(VoiceDesktopSpeculator):
        def __init__(self, *args, **kwargs):
            instantiated['count'] += 1
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(voice_desktop, 'VoiceDesktopSpeculator', ShouldNotInstantiate)

    upstream = FakeUpstreamSocket([])

    async def open_(self):
        self.ws = upstream

    monkeypatch.setattr(live_voice.Upstream, 'open', open_)
    client = _make_client(monkeypatch, provider='openai')
    start = client.post('/audio/live', json={'desktop_mode': False}).json()
    assert start['desktop_mode'] is False

    with client.websocket_connect('/' + start['path']) as ws:
        ready = json.loads(ws.receive_text())
        assert ready['type'] == 'ready' and ready['desktop_mode'] is False
        ws.send_text(json.dumps({'type': 'progress', 'tool': 'open_app', 'label': 'Gmail'}))
        time.sleep(0.05)

    assert instantiated['count'] == 0
    assert upstream.sent == []
