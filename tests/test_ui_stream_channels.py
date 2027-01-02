"""Phase 2 Wave 2: deterministic Markdown lowering across non-web delivery paths.

Verifies Telegram, Slack, Discord, Teams, WhatsApp, SMS, Agent Email,
OpenAI-compatible ``/v1/chat/completions`` (non-streaming and SSE streaming),
Slack board mirror, task notifications, and CLI output channels lower
````cognitrix-ui```` blocks into clean Markdown and never leak raw JSX or
``<Embed html>`` payloads while preserving ``Show_Card`` ``to_markdown``.
"""
from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest

from cognitrix.agent_email.models import EmailAccount
from cognitrix.agent_email.service import EmailService, _Thread
from cognitrix.api.routes import openai_compat as shim
from cognitrix.board import mirror as board_mirror
from cognitrix.board.models import BoardMirror, BoardPost
from cognitrix.cards import normalize as normalize_card
from cognitrix.cards import to_markdown as card_to_markdown
from cognitrix.channels.base import Incoming
from cognitrix.channels.discord import DiscordTransport
from cognitrix.channels.formatting import UiStreamMarkdownFilter
from cognitrix.channels.service import ChannelService
from cognitrix.channels.slack import SlackTransport
from cognitrix.channels.sms import SmsTransport
from cognitrix.channels.teams import TeamsTransport
from cognitrix.channels.telegram import TelegramTransport
from cognitrix.channels.whatsapp import WhatsAppTransport
from cognitrix.cli import app_turn, headless
from cognitrix.common.security import AuthContext
from cognitrix.models.chat_channel import ChatChannel
from cognitrix.tasks import automation

SAMPLE_UI_REPLY = (
    'Here is the Q4 overview.\n\n'
    '```cognitrix-ui id="q4-dash" title="Q4 Dashboard"\n'
    'const [rate, setRate] = useState(12);\n'
    'return (\n'
    '  <Stack gap="md">\n'
    '    <Metric label="ARR" value="$1.2M" delta="+18%" />\n'
    '    <Slider label="Target Rate" min={0} max={25} value={12} onChange={setRate} />\n'
    '    <Table title="Top Accounts" columns={[{key: "name", label: "Name"}]} rows={[]} />\n'
    '    <Diff title="Config Diff" before="old=1" after="new=2" />\n'
    '    <Embed title="3D Globe" html="<iframe src=\'javascript:alert(1)\'><script>evil()</script></iframe>" '
    'fallback="Interactive 3D globe summary" />\n'
    '  </Stack>\n'
    ');\n'
    '```\n\n'
    'Let me know if you want changes.'
)

FORBIDDEN_JSX_MARKERS = (
    '```cognitrix-ui',
    '<Stack',
    '</Stack>',
    '<Metric',
    '<Slider',
    '<Table',
    '<Diff',
    '<Embed',
    '<iframe',
    '<script',
    'javascript:alert',
    'useState(',
    'onChange=',
)


def _assert_clean_lowered(text: str, *, expect_fallback_phrase: str = 'Interactive 3D globe summary') -> None:
    for marker in FORBIDDEN_JSX_MARKERS:
        assert marker not in text, f'Leaked raw JSX/HTML marker {marker!r} in:\n{text}'
    assert 'Q4 Dashboard' in text
    assert 'ARR' in text and '$1.2M' in text
    assert 'Target Rate' in text
    assert 'Top Accounts' in text
    assert 'Config Diff' in text
    assert expect_fallback_phrase in text


@pytest.fixture
async def db(tmp_path):
    from odbms import DBMS

    from cognitrix.config import _ensure_schema

    db_file = str(tmp_path / 'ui_stream_channels.db')
    await DBMS.initialize_async('sqlite', database=db_file)
    await _ensure_schema()
    yield


async def _async(value: Any) -> Any:
    return value


def _msg(text: str, *, chat: str = 'c1', sender: str = 'p1', private: bool = True) -> Incoming:
    return Incoming(chat_id=chat, sender_id=sender, sender_name='Ada', text=text, private=private)


class _UiFakeSession:
    def __init__(
        self,
        chunks: list[str] | None = None,
        *,
        events: list[dict[str, Any]] | None = None,
        chat_ui_blocks: list[dict[str, Any]] | None = None,
        card: dict[str, Any] | None = None,
    ) -> None:
        self.id = 'sess-ui-1'
        self.chat: list[dict[str, Any]] = []
        self._chunks = chunks if chunks is not None else [SAMPLE_UI_REPLY]
        self._events = events or []
        self._chat_ui_blocks = chat_ui_blocks
        self._card = card
        self.last_turn_error = None
        self.token_usage: dict[str, Any] = {}

    async def __call__(self, *_args, output=None, **_kwargs) -> None:
        for ev in self._events:
            await output(ev)
        for chunk in self._chunks:
            await output({'type': 'generate', 'content': chunk})
        if self._card is not None:
            await output({
                'type': 'tool',
                'status': 'completed',
                'outcome': {'status': 'success', 'card': self._card},
            })
        if self._chat_ui_blocks:
            self.chat.append({
                'role': 'assistant',
                'type': 'text',
                'content': ''.join(self._chunks),
                'ui_blocks': self._chat_ui_blocks,
            })

    async def save(self) -> None:
        return None


# ---------------------------------------------------------------------------
# 1. Chat Channels (Telegram, Slack, Discord, Teams, WhatsApp, SMS)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize('kind', ['telegram', 'slack', 'discord', 'teams', 'whatsapp', 'sms'])
async def test_channel_turn_lowers_ui_blocks_across_all_transports(db, monkeypatch, kind: str):
    captured: list[str] = []

    if kind == 'telegram':
        transport = TelegramTransport('123:abc')

        async def tg_call(method: str, **params: Any):
            if method == 'sendMessage':
                captured.append(str(params.get('text') or ''))
            return {'message_id': len(captured)}

        monkeypatch.setattr(transport, '_call', tg_call)
    elif kind == 'slack':
        transport = SlackTransport('xoxb-1', 'xapp-1')

        async def sl_call(method: str, **_params: Any):
            if method == 'chat.postMessage':
                captured.append(str(_params.get('text') or ''))
            return {'ts': str(len(captured))}

        monkeypatch.setattr(transport, '_call', sl_call)
    elif kind == 'discord':
        transport = DiscordTransport('disc-tok')

        async def dc_call(method: str, _path: str, **_body: Any):
            if method == 'POST':
                captured.append(str(_body.get('content') or ''))
            return {'id': str(len(captured))}

        monkeypatch.setattr(transport, '_call', dc_call)
    elif kind == 'teams':
        transport = TeamsTransport('app-1', 'sec-1', 'tenant-1', service_url='https://smba.trafficmanager.net/uk/')

        async def tm_call(_method: str, _chat: str, _path: str, activity: dict[str, Any]):
            captured.append(str(activity.get('text') or ''))
            return {'id': str(len(captured))}

        monkeypatch.setattr(transport, '_call', tm_call)
    elif kind == 'whatsapp':
        transport = WhatsAppTransport('wa-tok', '1234567890', 'wa-sec')

        async def wa_call(_method: str, _path: str, body: dict[str, Any]):
            captured.append(str((body.get('text') or {}).get('body') or ''))
            return {'messages': [{'id': str(len(captured))}]}

        monkeypatch.setattr(transport, '_call', wa_call)
    else:
        transport = SmsTransport('auth-tok-000', 'AC' + '0' * 32, '+15550101000')

        async def sms_post(_chat_id: str, body: str) -> str:
            captured.append(body)
            return str(len(captured))

        monkeypatch.setattr(transport, '_post', sms_post)

    channel = ChatChannel(
        user_id='u1',
        kind=kind,
        bot_token='tok',
        chat_id='c1',
        peer_id='p1',
        link_code='',
    )
    await channel.save()
    channel = await ChatChannel.get(channel.id)

    service = ChannelService(transport_factory=lambda _c: transport)
    service._transports[channel.id] = transport
    service._connected.add(channel.id)

    session = _UiFakeSession([SAMPLE_UI_REPLY])
    service._agent = lambda _c: _async(SimpleNamespace(name='Helper', id='a1'))
    service._session = lambda _c, _a: _async(session)

    await service._on_message(channel.id, _msg('show dashboard'))
    await service._turns[channel.id]

    assert captured
    combined = '\n'.join(captured)
    _assert_clean_lowered(combined)


async def test_channel_uses_persisted_ui_blocks_and_preserves_show_card(db):
    from cognitrix.channels.base import Transport

    class RecordingTransport(Transport):
        kind = 'discord'
        text_limit = 90  # Force splitting so we verify lowering happens BEFORE split_text

        def __init__(self) -> None:
            self.sent: list[tuple[str, list[Any]]] = []

        async def check(self):
            raise NotImplementedError

        async def run(self, handlers):
            raise NotImplementedError

        async def send(self, chat_id, text, buttons=None, thread_id=''):
            self.sent.append((text, list(buttons or [])))
            return str(len(self.sent))

        async def edit(self, chat_id, message_ref, text):
            return None

    card = normalize_card({
        'title': 'Weekly Sales',
        'fields': [{'label': 'Revenue', 'value': '$48,210', 'change': '+12%', 'tone': 'good'}],
        'buttons': [{'label': 'Export CSV', 'action': 'export', 'style': 'primary'}],
    })
    channel = ChatChannel(
        user_id='u1',
        kind='discord',
        bot_token='tok',
        chat_id='c1',
        peer_id='p1',
        link_code='',
    )
    await channel.save()
    channel = await ChatChannel.get(channel.id)

    transport = RecordingTransport()
    service = ChannelService(transport_factory=lambda _c: transport)
    service._transports[channel.id] = transport
    service._connected.add(channel.id)

    events = [{
        'type': 'ui_block_patch',
        'block_id': 'q4-dash',
        'complete': True,
        'markdown_fallback': '### Q4 Dashboard\n- **ARR**: $1.2M (+18%)\n- Target Rate: 12\n- **Top Accounts**\n- **Config Diff**\nInteractive 3D globe summary (persisted)',
    }]
    session = _UiFakeSession([SAMPLE_UI_REPLY], events=events, card=card)
    service._agent = lambda _c: _async(SimpleNamespace(name='Helper', id='a1'))
    service._session = lambda _c, _a: _async(session)

    await service._on_message(channel.id, _msg('show dashboard and card'))
    await service._turns[channel.id]

    assert len(transport.sent) >= 2
    card_msg, card_buttons = transport.sent[-1]
    assert card_msg == card_to_markdown(card, numbered_buttons=False)
    assert [b.label for b in card_buttons] == ['Export CSV']

    text_body = '\n'.join(msg for msg, _ in transport.sent[:-1])
    _assert_clean_lowered(text_body, expect_fallback_phrase='Interactive 3D globe summary (persisted)')


async def test_channel_preserves_unnamed_ui_block_correspondence_across_flushes(db):
    from cognitrix.channels.base import Transport

    class RecordingTransport(Transport):
        kind = 'telegram'
        text_limit = 3800

        def __init__(self) -> None:
            self.sent: list[tuple[str, list[Any]]] = []

        async def check(self):
            raise NotImplementedError

        async def run(self, handlers):
            raise NotImplementedError

        async def send(self, chat_id, text, buttons=None, thread_id=''):
            self.sent.append((text, list(buttons or [])))
            return str(len(self.sent))

        async def edit(self, chat_id, message_ref, text):
            return None

    card = normalize_card({
        'title': 'Checkpoint',
        'fields': [{'label': 'Status', 'value': 'Ready'}],
    })

    class MultiFlushSession:
        def __init__(self) -> None:
            self.id = 'sess-multi-flush'
            self.chat: list[dict[str, Any]] = []
            self.last_turn_error = None
            self.token_usage: dict[str, Any] = {}

        async def __call__(self, *_args, output=None, **_kwargs):
            if output is None:
                return
            # Fragment 1: unnamed block A -> ui-block-1, followed by show_card flush.
            await output({
                'type': 'generate',
                'content': '```cognitrix-ui\n<Metric label="A" value="1" />\n```\n',
            })
            await output({
                'type': 'ui_block_patch',
                'block_id': 'ui-block-1',
                'complete': True,
                'markdown_fallback': 'A fallback',
            })
            await output({'type': 'tool', 'status': 'completed', 'outcome': {'card': card}})
            # Fragment 2: two more unnamed blocks -> ui-block-2 and ui-block-3.
            await output({
                'type': 'generate',
                'content': (
                    '```cognitrix-ui\n<Metric label="B" value="2" />\n```\n\n'
                    '```cognitrix-ui\n<Metric label="C" value="3" />\n```\n'
                ),
            })
            await output({
                'type': 'ui_block_patch',
                'block_id': 'ui-block-2',
                'complete': True,
                'markdown_fallback': 'B fallback',
            })
            await output({
                'type': 'ui_block_patch',
                'block_id': 'ui-block-3',
                'complete': True,
                'markdown_fallback': 'C fallback',
            })

        async def save(self) -> None:
            return None

    channel = ChatChannel(
        user_id='u1',
        kind='telegram',
        bot_token='tok',
        chat_id='c1',
        peer_id='p1',
        link_code='',
    )
    await channel.save()
    channel = await ChatChannel.get(channel.id)

    transport = RecordingTransport()
    service = ChannelService(transport_factory=lambda _c: transport)
    service._transports[channel.id] = transport
    service._connected.add(channel.id)
    service._agent = lambda _c: _async(SimpleNamespace(name='Helper', id='a1'))
    service._session = lambda _c, _a: _async(MultiFlushSession())

    await service._on_message(channel.id, _msg('show multi-flush blocks'))
    await service._turns[channel.id]

    assert len(transport.sent) == 3
    assert transport.sent[0][0].strip() == 'A fallback'
    assert transport.sent[1][0] == card_to_markdown(card, numbered_buttons=False)
    assert transport.sent[2][0].strip() == 'B fallback\n\nC fallback'

    # Also verify direct fragment lowering without an explicit offset never duplicates block 2.
    from cognitrix.ui_stream.prompt import lower_ui_blocks_to_markdown
    fragment = (
        '```cognitrix-ui\n<Metric label="B" value="2" />\n```\n'
        '```cognitrix-ui\n<Metric label="C" value="3" />\n```\n'
    )
    lowered = lower_ui_blocks_to_markdown(
        fragment,
        ui_blocks=[
            {'block_id': 'ui-block-2', 'markdown_fallback': 'B fallback'},
            {'block_id': 'ui-block-3', 'markdown_fallback': 'C fallback'},
        ],
    )
    assert lowered.strip() == 'B fallback\nC fallback'


async def test_channel_falls_back_to_session_chat_ui_blocks(db):
    from cognitrix.channels.base import Transport

    class RecordingTransport(Transport):
        kind = 'telegram'
        text_limit = 3800

        def __init__(self) -> None:
            self.sent: list[str] = []

        async def check(self):
            raise NotImplementedError

        async def run(self, handlers):
            raise NotImplementedError

        async def send(self, chat_id, text, buttons=None, thread_id=''):
            self.sent.append(text)
            return str(len(self.sent))

        async def edit(self, chat_id, message_ref, text):
            return None

    channel = ChatChannel(
        user_id='u1',
        kind='telegram',
        bot_token='tok',
        chat_id='c1',
        peer_id='p1',
        link_code='',
    )
    await channel.save()
    channel = await ChatChannel.get(channel.id)

    transport = RecordingTransport()
    service = ChannelService(transport_factory=lambda _c: transport)
    service._transports[channel.id] = transport
    service._connected.add(channel.id)

    session = _UiFakeSession(
        [SAMPLE_UI_REPLY],
        chat_ui_blocks=[{
            'block_id': 'q4-dash',
            'markdown_fallback': '### Q4 Dashboard\n- **ARR**: $1.2M\n- Target Rate\n- **Top Accounts**\n- **Config Diff**\nSession persisted globe',
        }],
    )
    service._agent = lambda _c: _async(SimpleNamespace(name='Helper', id='a1'))
    service._session = lambda _c, _a: _async(session)

    await service._on_message(channel.id, _msg('report'))
    await service._turns[channel.id]

    assert len(transport.sent) == 1
    _assert_clean_lowered(transport.sent[0], expect_fallback_phrase='Session persisted globe')


# ---------------------------------------------------------------------------
# 2. Agent Email delivery
# ---------------------------------------------------------------------------


async def test_agent_email_turn_and_direct_send_lower_ui_blocks(db, monkeypatch):
    from cognitrix.models import User

    person = User(name='Me', email='me@example.com', password='x' * 12)
    await person.save()
    person = await User.find_one({'email': 'me@example.com'})

    account = EmailAccount(
        user_id=str(person.id),
        address='agents@example.com',
        imap_host='imap.example.com',
        smtp_host='smtp.example.com',
    )
    await account.save()
    account = await EmailAccount.find_one({'user_id': str(person.id)})

    sent_messages: list[Any] = []
    service = EmailService(sender=lambda message, **_kw: sent_messages.append(message))
    agent = SimpleNamespace(id='a1', name='Researcher')
    thread = _Thread(
        account=account,
        agent=agent,
        session_id='sess-email-1',
        peer='me@example.com',
        subject='Q4 Report',
        reply_to='<m1@example.com>',
        references=[],
        guest=False,
    )

    card = normalize_card({
        'title': 'Cash Flow',
        'fields': [{'label': 'Net', 'value': '$12,000'}],
        'buttons': [{'label': 'Approve', 'action': 'approve'}],
    })
    session = _UiFakeSession(
        [SAMPLE_UI_REPLY],
        events=[{
            'type': 'reply_saved',
            'words': SAMPLE_UI_REPLY,
            'ui_blocks': [{
                'block_id': 'q4-dash',
                'markdown_fallback': '### Q4 Dashboard\n- **ARR**: $1.2M\n- Target Rate\n- **Top Accounts**\n- **Config Diff**\nEmail persisted globe',
            }],
        }],
        card=card,
    )

    await service._turn(thread, session, 'send me the Q4 report')
    assert len(sent_messages) == 1
    body_text = sent_messages[0].get_content()
    _assert_clean_lowered(body_text, expect_fallback_phrase='Email persisted globe')
    assert card_to_markdown(card, numbered_buttons=True) in body_text

    # Direct send_mail / reply call without running _turn also lowers raw fences.
    await service.reply(thread, SAMPLE_UI_REPLY)
    assert len(sent_messages) == 2
    _assert_clean_lowered(sent_messages[1].get_content())


# ---------------------------------------------------------------------------
# 3. OpenAI-compatible /v1/chat/completions (non-streaming and streaming)
# ---------------------------------------------------------------------------


async def test_openai_compat_non_streaming_lowers_ui_blocks(monkeypatch):
    agent = SimpleNamespace(id='a1', name='bot', owner_id=None)

    async def resolve(_model, _ctx):
        return agent

    payload_text = (
        '<think>internal reasoning</think>\n'
        + SAMPLE_UI_REPLY
        + '\n\n```python\nexample = "```cognitrix-ui\\n<Metric label=\\"raw\\" value=\\"1\\"/>\\n```"\n```'
    )

    class _CompatSession:
        def __init__(self, agent_id=None, **_kw):
            self.agent_id = agent_id
            self.chat: list[dict[str, Any]] = []
            self.id = None
            self.last_turn_error = None

        async def __call__(self, *_a, output=None, **_k):
            await output({'type': 'generate', 'content': payload_text})

    monkeypatch.setattr(shim, '_resolve_agent', resolve)
    monkeypatch.setattr(shim, 'Session', _CompatSession)

    body = shim.ChatCompletionRequest(
        model='bot',
        messages=[shim.ChatMessage(role='user', content='hi')],
        stream=False,
    )
    ctx = AuthContext(user=SimpleNamespace(id='u1'), api_key=None)
    resp = await shim.chat_completions(body, ctx)

    content = resp['choices'][0]['message']['content']
    before_code, sep, code_part = content.partition('```python')
    assert sep == '```python'
    _assert_clean_lowered(before_code)
    assert '<think>internal reasoning</think>' in before_code
    assert 'example = "```cognitrix-ui' in code_part


async def test_openai_compat_streaming_lowers_split_and_unclosed_fences(monkeypatch):
    agent = SimpleNamespace(id='a1', name='bot', owner_id=None)

    async def resolve(_model, _ctx):
        return agent

    # Intentionally split across fence markers, attributes, JSX tags, closing fence,
    # ordinary code block, and an unclosed trailing cognitrix-ui block.
    stream_chunks = [
        'Intro prose. ',
        'Line two.\n',
        '``',
        '`cognitrix-ui id="q4-dash" title="Q4 ',
        'Dashboard"\n',
        '<Stack>\n',
        '  <Metric label="ARR" value="$1.2M" delta="+18%" />\n',
        '  <Slider label="Target Rate" value={12} />\n',
        '  <Table title="Top Accounts" />\n',
        '  <Diff title="Config Diff" />\n',
        '  <Embed html="<script>evil()</script>" fallback="Interactive 3D globe summary" />\n',
        '</Stack>\n',
        '``',
        '`\n\n',
        '```python\n',
        '# Keep literal fence inside code block\n',
        'sample = """```cognitrix-ui\n<Metric label="Keep" value="ok"/>\n```"""\n',
        '```\n\n',
        '```cognitrix-ui title="Trailing"\n',
        '<Metric label="Unclosed" value="99%" />',
    ]

    class _StreamingSession:
        def __init__(self, agent_id=None, **_kw):
            self.agent_id = agent_id
            self.chat: list[dict[str, Any]] = []
            self.id = None
            self.last_turn_error = None

        async def __call__(self, *_a, output=None, **_k):
            for chunk in stream_chunks:
                await output({'type': 'generate', 'content': chunk})

    monkeypatch.setattr(shim, '_resolve_agent', resolve)
    monkeypatch.setattr(shim, 'Session', _StreamingSession)

    body = shim.ChatCompletionRequest(
        model='bot',
        messages=[shim.ChatMessage(role='user', content='hi')],
        stream=True,
    )
    ctx = AuthContext(user=SimpleNamespace(id='u1'), api_key=None)
    response = await shim.chat_completions(body, ctx)

    events: list[str] = []
    async for raw_ev in response.body_iterator:
        events.append(raw_ev.decode() if isinstance(raw_ev, bytes) else str(raw_ev))

    assert events[-1] == 'data: [DONE]\n\n'
    parsed_chunks = [
        json.loads(ev.removeprefix('data: ').strip())
        for ev in events[:-1]
    ]
    assert parsed_chunks[0]['choices'][0]['delta'] == {'role': 'assistant'}
    assert parsed_chunks[-1]['choices'][0]['finish_reason'] == 'stop'

    assembled = ''.join(
        c['choices'][0]['delta'].get('content', '')
        for c in parsed_chunks
    )
    before_code, sep, rest = assembled.partition('```python')
    assert sep == '```python'
    _assert_clean_lowered(before_code)
    assert 'sample = """```cognitrix-ui' in rest
    assert '### Trailing' in rest
    assert '**Unclosed**: 99%' in rest
    assert '<Metric label="Unclosed"' not in rest


def test_stream_markdown_filter_streams_prose_without_buffering():
    flt = UiStreamMarkdownFilter()
    assert flt.feed('Hello ') == 'Hello '
    assert flt.feed('world!') == 'world!'
    assert flt.flush() == ''


def _feed_all(chunks: list[str]) -> str:
    flt = UiStreamMarkdownFilter()
    return ''.join(flt.feed(chunk) for chunk in chunks) + flt.flush()


def test_stream_markdown_filter_buffers_closing_fence_with_trailing_whitespace():
    out = _feed_all([
        '```python\n',
        'print(1)\n``` ',
        '\n```cognitrix-ui id="a"\n<Metric label="Total" value="42" />\n```\n',
    ])
    assert '```python\nprint(1)\n``` \n' in out
    assert 'cognitrix-ui' not in out
    assert '<Metric' not in out
    assert '**Total**: 42' in out


def test_stream_markdown_filter_preserves_closing_fence_split_across_crlf():
    out = _feed_all([
        '```python\r\n',
        'print(1)\r\n```\r',
        '\n```cognitrix-ui\r\n<Metric label="Total" value="42" />\r\n```\r\n',
    ])
    assert '```python\r\nprint(1)\r\n```\r\n' in out
    assert 'cognitrix-ui' not in out
    assert '<Metric' not in out
    assert '**Total**: 42' in out


def test_stream_markdown_filter_ignores_fence_markers_mid_line():
    out = _feed_all([
        'Wrap code in ',
        '```js fences when you quote it.\n',
        'Then keep going.\n',
        '```cognitrix-ui id="c"\n<Metric label="Score" value="7" />\n```\n',
    ])
    assert out.startswith('Wrap code in ```js fences when you quote it.\nThen keep going.\n')
    assert 'cognitrix-ui' not in out
    assert '<Metric' not in out
    assert '**Score**: 7' in out


def test_stream_markdown_filter_does_not_open_ui_block_mid_line():
    flt = UiStreamMarkdownFilter()
    out = [flt.feed('You can emit ')]
    out.append(flt.feed('```cognitrix-ui blocks in chat.\n'))
    out.append(flt.feed('Next paragraph one.\n'))
    # Prose after a mid-line marker streams immediately (nothing held open).
    assert out[1] == '```cognitrix-ui blocks in chat.\n'
    assert out[2] == 'Next paragraph one.\n'
    assert flt.flush() == ''


def test_stream_markdown_filter_flush_resolves_buffered_closing_fence_and_think():
    flt = UiStreamMarkdownFilter()
    first = flt.feed('```python\nprint(1)\n```') + flt.flush()
    assert first == '```python\nprint(1)\n```'

    second = (
        flt.feed('\n```cognitrix-ui id="after-flush"\n<Metric label="After" value="100" />\n```\n')
        + flt.flush()
    )
    assert 'cognitrix-ui' not in second
    assert '<Metric' not in second
    assert '**After**: 100' in second

    # Buffered closing </think> without trailing newline also clears think depth on flush.
    flt2 = UiStreamMarkdownFilter()
    t1 = flt2.feed('<think>internal\n</think>') + flt2.flush()
    assert t1 == '<think>internal\n</think>'
    t2 = (
        flt2.feed('\n```cognitrix-ui id="after-think"\n<Metric label="Clear" value="ok" />\n```\n')
        + flt2.flush()
    )
    assert 'cognitrix-ui' not in t2
    assert '<Metric' not in t2
    assert '**Clear**: ok' in t2


# ---------------------------------------------------------------------------
# 4. Secondary non-web formatters: board mirror, notifications, CLI
# ---------------------------------------------------------------------------


async def test_board_mirror_and_notifications_and_cli_lower_ui_blocks(db, monkeypatch):
    # Board mirror post_text & reply
    post = BoardPost(
        user_id='u1',
        board='agents',
        kind='finding',
        text=SAMPLE_UI_REPLY,
        author_kind='agent',
        author_id='a1',
        author_name='Analyst',
    )
    rendered_post = board_mirror.post_text(post)
    _assert_clean_lowered(rendered_post)

    # Notification creation lowers before clipping
    from cognitrix.common import webpush

    monkeypatch.setattr(webpush, 'send_soon', lambda *_a, **_k: None)
    note = await automation.create_notification('u1', 'Task finished', SAMPLE_UI_REPLY)
    _assert_clean_lowered(note.message)

    # CLI TerminalChannel + HeadlessChannel
    out_buf: list[str] = []
    term = app_turn.TerminalChannel('u1', write=lambda t, end='': out_buf.append(t + end))

    class _CliSession:
        id = 'cli-s1'
        chat: list[dict[str, Any]] = []

        async def __call__(self, *_a, output=None, **_k):
            for part in (SAMPLE_UI_REPLY[:40], SAMPLE_UI_REPLY[40:120], SAMPLE_UI_REPLY[120:]):
                await output({'type': 'generate', 'content': part})

    await app_turn.run_turn(
        _CliSession(),
        SimpleNamespace(id='a1', name='Coder'),
        'status',
        owner='u1',
        channel=term,
    )
    cli_text = ''.join(out_buf)
    _assert_clean_lowered(cli_text)

    # HeadlessChannel JSON/stream-json
    written: list[str] = []
    fake_out = SimpleNamespace(write=written.append)
    hchan = headless.HeadlessChannel('u1', 'json', fake_out)
    await hchan.emit({'type': 'generate', 'content': SAMPLE_UI_REPLY})
    hchan.flush_ui()
    _assert_clean_lowered(hchan.final_text)
    _assert_clean_lowered(hchan.full_text)


async def test_board_mirror_push_lowers_reply_entry(db, monkeypatch):
    sent_to_slack: list[str] = []

    class _FakeSlackTransport:
        async def send(self, _channel: str, text: str, thread_id: str = ''):
            sent_to_slack.append(text)
            return '1700000000.000100'

    mirror = BoardMirror(user_id='u1', board='agents', channel_id='ch1', slack_channel='C1234567')
    await mirror.save()
    post = BoardPost(
        user_id='u1',
        board='agents',
        kind='finding',
        text='Initial post',
        author_kind='agent',
        author_id='a1',
        author_name='Analyst',
        mirror={str(mirror.id): '1700000000.000050'},
    )
    await post.save()

    monkeypatch.setattr(board_mirror, '_transport', lambda _cid: _FakeSlackTransport())
    sent_count = await board_mirror.push('u1', str(post.id), entry={'author_name': 'Coder', 'text': SAMPLE_UI_REPLY})
    assert sent_count == 1
    _assert_clean_lowered(sent_to_slack[0])
