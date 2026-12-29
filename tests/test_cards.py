"""Agent cards: the Show Card tool, its checks, and cards in chat apps."""
import asyncio
from types import SimpleNamespace

import pytest

from cognitrix.cards import CardError, button_message, buttons_of, normalize, to_markdown

WEEKLY = {
    'type': 'Card', 'props': {'title': 'Weekly sales', 'subtitle': 'Nov 7-13'},
    'children': [
        {'type': 'Fields', 'children': [
            {'type': 'Field', 'props': {'label': 'Revenue', 'value': '$48,210', 'change': '+12%', 'tone': 'good'}},
            {'type': 'Field', 'props': {'label': 'Refund rate', 'value': '1.8%', 'change': '+0.6 pt', 'tone': 'bad'}},
        ]},
        {'type': 'Chart', 'props': {'kind': 'bar', 'title': 'Revenue by day', 'unit': '$k',
                                    'labels': ['Mon', 'Tue', 'Wed'], 'series': [{'name': 'Revenue', 'values': [5.1, 6.2, 7.4]}]}},
        {'type': 'Table', 'props': {'title': 'Top products', 'columns': ['Product', 'Units', 'Revenue'],
                                    'rows': [['Linen shirt', 212, '$9,540'], ['Canvas tote', 340, '$6,120']]}},
        {'type': 'Actions', 'children': [
            {'type': 'Button', 'props': {'label': 'Email to team', 'action': 'email_team', 'style': 'primary'}},
            {'type': 'Button', 'props': {'label': 'Look into refunds', 'value': 'linen'}},
            {'type': 'LinkButton', 'props': {'label': 'Open report', 'url': 'https://example.com/r'}},
        ]},
    ],
}


def test_a_card_comes_out_in_one_clean_shape():
    card = normalize(WEEKLY)
    assert card['id'].startswith('card_') and card['title'] == 'Weekly sales'
    kinds = [b['type'] for b in card['blocks']]
    assert kinds == ['fields', 'chart', 'table', 'actions']
    assert card['blocks'][0]['items'][1] == {'label': 'Refund rate', 'value': '1.8%', 'tone': 'bad', 'change': '+0.6 pt'}
    table = card['blocks'][2]
    assert table['rows'][0] == ['Linen shirt', '212', '$9,540'] and table['numeric'] == [False, True, True]
    buttons = buttons_of(card)
    assert [b['action'] for b in buttons] == ['email_team', 'look_into_refunds']
    assert button_message(card, buttons[1]) == (
        '[Pressed "Look into refunds" on card "Weekly sales" (action: look_into_refunds, value: linen)]')


def test_json_render_flat_specs_and_loose_shapes_work():
    flat = {'root': 'c', 'elements': {
        'c': {'type': 'Card', 'props': {'title': 'Flat'}, 'children': ['t', 'p']},
        't': {'type': 'CardText', 'props': {'text': 'Hello **there**'}},
        'p': {'type': 'Chart', 'props': {'type': 'pie', 'data': [{'label': 'A', 'value': 3}, {'label': 'B', 'value': 1}]}},
    }}
    card = normalize(flat)
    assert card['blocks'][0] == {'type': 'text', 'text': 'Hello **there**'}
    assert card['blocks'][1]['kind'] == 'pie' and card['blocks'][1]['series'][0]['values'] == [3.0, 1.0]
    # Props straight on the element, and a lone element without a Card around it.
    loose = normalize({'type': 'Table', 'columns': ['a'], 'rows': [{'a': 1}]})
    assert loose['blocks'][0]['rows'] == [['1']]


def test_problems_come_back_as_readable_issues():
    with pytest.raises(CardError) as err:
        normalize({'type': 'Card', 'children': [
            {'type': 'Table', 'props': {'columns': ['a', 'b'], 'rows': [[1]]}},
            {'type': 'Chart', 'props': {'kind': 'radar', 'labels': ['x'], 'values': [1]}},
            {'type': 'Chart', 'props': {'kind': 'line', 'labels': ['x', 'y'], 'values': [1, 'lots']}},
            {'type': 'Gizmo'},
            {'type': 'LinkButton', 'props': {'label': 'Bad', 'url': 'javascript:alert(1)'}},
            {'type': 'Image', 'props': {'url': 'http://insecure.example/x.png'}},
        ]})
    issues = err.value.issues
    assert 'children[0].rows[0]: has 1 cells but there are 2 columns' in issues
    assert any('radar' in i for i in issues)
    assert any('must all be numbers' in i for i in issues)
    assert any('unknown element type "Gizmo"' in i for i in issues)
    assert any('http(s) url' in i for i in issues)
    assert any('an Image needs an https url' in i for i in issues)
    with pytest.raises(CardError):
        normalize({'type': 'Card'})
    with pytest.raises(CardError):
        normalize({'type': 'Card', 'children': [{'type': 'Text', 'text': 'x'}] * 200})


def test_markdown_version_for_chat_apps():
    card = normalize(WEEKLY)
    md = to_markdown(card)
    assert md.startswith('**Weekly sales**\n_Nov 7-13_')
    assert '**Revenue:** $48,210 (+12%)' in md
    assert 'Wed ████████████ 7.4 $k' in md
    assert 'Linen shirt    212   $9,540' in md
    assert '[Open report](https://example.com/r)' in md
    assert 'Email to team' not in md  # sent as a real button
    assert 'Reply with: "Email to team" · "Look into refunds"' in to_markdown(card, numbered_buttons=True)


async def test_show_card_tool_returns_the_card_or_the_issues():
    from cognitrix.tools.base import ToolManager

    tool = ToolManager.get_by_name('show_card')
    assert tool is not None and tool.name == 'Show Card'
    ok = (await tool.run(card=WEEKLY, parent=None)).outcome
    assert ok.status == 'success' and ok.card['title'] == 'Weekly sales'
    assert 'card_id card_' in ok.text and '2 button(s)' in ok.text
    assert '"blocks"' not in ok.model_content()  # the model gets text, not the whole card again
    as_text = (await tool.run(card='{"type": "Card", "props": {"title": "From text"}}', parent=None)).outcome
    assert as_text.card['title'] == 'From text'
    bad = (await tool.run(card={'type': 'Card', 'children': [{'type': 'Gizmo'}]}, parent=None)).outcome
    assert bad.status == 'error' and 'Fix these and call Show Card again' in bad.text and 'Gizmo' in bad.text
    assert bad.card is None


def test_show_card_never_asks_for_approval():
    from cognitrix.safety.destructive_ops import DestructiveOpDetector, RiskLevel

    assert DestructiveOpDetector().analyze('show_card', {'card': WEEKLY}).risk_level is RiskLevel.LOW


# --- chat apps ----------------------------------------------------------------


@pytest.fixture
async def db(tmp_path):
    from odbms import DBMS

    from cognitrix.config import _ensure_schema

    db_file = str(tmp_path / 'cards.db')
    await DBMS.initialize_async('sqlite', database=db_file)
    await _ensure_schema()
    yield


async def _async(value):
    return value


class CardSession:
    id = 's1'
    chat: list = []

    def __init__(self):
        self.prompts: list[str] = []

    async def __call__(self, text, agent, *, output, **kwargs):
        self.prompts.append(text)
        await output({'type': 'generate', 'content': 'Here is the week.'})
        await output({'type': 'tool', 'status': 'completed', 'tool_name': 'Show Card',
                      'outcome': {'status': 'success', 'text': 'Showed', 'card': normalize(WEEKLY)}})
        await output({'type': 'generate', 'content': 'Refunds are up.'})

    async def save(self):
        pass


async def test_a_card_reaches_a_chat_app_with_buttons_and_a_press_goes_to_the_agent(db):
    from tests.test_chat_channels import _channel, _msg, _service

    channel = await _channel(chat_id='c1', peer_id='p1', link_code='', session_id='s1')
    service, transport = await _service(channel)
    session = CardSession()
    service._agent = lambda _c: _async(SimpleNamespace(name='Analyst', id='a1'))
    service._session = lambda _c, _a: _async(session)

    await service._on_message(channel.id, _msg('how did sales go?'))
    await service._turns[channel.id]
    texts = [t for _, t, _ in transport.sent]
    assert texts[0] == 'Here is the week.'  # text before the card goes first
    card_msg = next(item for item in transport.sent if item[2])
    assert any('Weekly sales' in t for t in texts) and any('$48,210' in t for t in texts)
    assert [b.label for b in card_msg[2]] == ['Email to team', 'Look into refunds']
    assert card_msg[2][0].style == 'primary'
    assert texts[-1] == 'Refunds are up.'

    from cognitrix.channels.base import ButtonPress

    ref = str(transport.sent.index(card_msg) + 1)
    await service._on_button(channel.id, ButtonPress('c1', 'p1', card_msg[2][0].data, ref))
    await service._turns[channel.id]
    assert session.prompts[-1] == '[Pressed "Email to team" on card "Weekly sales" (action: email_team)]'
    assert transport.acks[-1] == 'You pressed Email to team.'

    await service._on_button(channel.id, ButtonPress('c1', 'p1', 'cd:card_gone:0', ref))
    assert transport.acks[-1].startswith('This card has expired')
    await asyncio.sleep(0)


def test_the_short_form_models_tend_to_write():
    card = normalize({
        'title': 'Weekly store summary',
        'metrics': [{'label': 'Revenue', 'value': '$48,210', 'delta': '+12%'},
                    {'label': 'Refund rate', 'value': '1.8%', 'delta': '+0.6 pts', 'trend': 'bad'}],
        'chart': {'type': 'bar', 'title': 'Daily revenue', 'data': [{'label': 'Mon', 'value': 5.1}, {'label': 'Tue', 'value': 6.2}]},
        'table': {'columns': ['Product', 'Units'], 'rows': [['Linen shirt', '212']]},
        'buttons': [{'label': 'Dig into the refunds', 'message': "What's driving refunds?"}],
    })
    assert [b['type'] for b in card['blocks']] == ['fields', 'chart', 'table', 'actions']
    assert card['blocks'][0]['items'][1]['tone'] == 'bad'
    assert card['blocks'][3]['buttons'][0] == {
        'label': 'Dig into the refunds', 'action': 'dig_into_the_refunds', 'style': 'default',
        'value': "What's driving refunds?"}
    with pytest.raises(CardError) as err:
        normalize({'title': 'x', 'widgets': [{'a': 1}]})
    assert 'unknown part "widgets"' in err.value.issues[0]


def test_series_written_as_points():
    card = normalize({'title': 'W', 'chart': {'type': 'bar', 'series': [
        {'name': 'Last', 'data': [{'label': 'Mon', 'value': 1}, {'label': 'Tue', 'value': 2}]},
        {'name': 'This', 'data': [{'label': 'Mon', 'value': 3}, {'label': 'Tue', 'value': 4}]}]}})
    chart = card['blocks'][0]
    assert chart['labels'] == ['Mon', 'Tue']
    assert [s['values'] for s in chart['series']] == [[1, 2], [3, 4]]


def test_task_step_tool_calls_keep_the_card():
    from cognitrix.tasks.events import TaskRunEvent, project_step_tool_calls

    card = normalize({'title': 'Done', 'fields': [{'label': 'Rows', 'value': '12'}]})
    events = [
        TaskRunEvent(run_id='r', step_index=0, sequence=1, kind='tool_started',
                     data={'tool_call_id': 'c1', 'tool_name': 'Show Card', 'params': '{}'}),
        TaskRunEvent(run_id='r', step_index=0, sequence=2, kind='tool_completed',
                     data={'tool_call_id': 'c1', 'tool_name': 'Show Card', 'result': 'ok',
                           'status': 'done', 'card': card}),
    ]
    [call] = project_step_tool_calls(events, 0)
    assert call['status'] == 'done' and call['card'] == card


# --- Phase 1 Card v2: exports, security, reactive schema, streaming, markdown ---


def test_cards_package_exports_v2_and_expr_api():
    import cognitrix.cards as cards_pkg

    for name in (
        'CardError', 'ExprError', 'normalize', 'to_markdown', 'buttons_of',
        'button_message', 'evaluate_expr', 'evaluate_derived', 'validate_expr',
    ):
        assert hasattr(cards_pkg, name), f'missing export {name}'
    assert cards_pkg.evaluate_expr('a + b', {'a': 2, 'b': 3}) == 5
    assert cards_pkg.evaluate_derived({'x': 4}, {'y': 'x * 2'}) == {'x': 4, 'y': 8}


def test_security_link_urls_reject_protocol_relative_and_bad_schemes():
    # Valid links: https, http, single-slash internal paths
    ok = normalize({
        'title': 'Links',
        'children': [
            {'type': 'LinkButton', 'props': {'label': 'HTTPS', 'url': 'https://example.com/a?b=1'}},
            {'type': 'LinkButton', 'props': {'label': 'HTTP', 'url': 'http://localhost:8000/test'}},
            {'type': 'LinkButton', 'props': {'label': 'Internal', 'url': '/board?board=x&post=1'}},
            {'type': 'LinkButton', 'props': {'label': 'Root', 'url': '/'}},
        ],
    })
    assert len(ok['blocks'][0]['buttons']) == 4

    for bad_url in (
        '//evil.tld/phish',
        '///evil.tld/phish',
        '/\\evil.tld/phish',
        'javascript:alert(1)',
        'data:text/html,<script>alert(1)</script>',
        'https:///no-host',
    ):
        with pytest.raises(CardError) as err:
            normalize({'title': 'Bad link', 'children': [
                {'type': 'LinkButton', 'props': {'label': 'Click', 'url': bad_url}},
            ]})
        assert any('http(s) url' in i for i in err.value.issues), f'failed to reject {bad_url}'


def test_security_image_hardening_external_flag_and_rejections():
    png_data = 'data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII='
    ok = normalize({
        'title': 'Images',
        'children': [
            {'type': 'Image', 'props': {'url': png_data, 'alt': 'Pixel'}},
            {'type': 'Image', 'props': {'url': '/api/v1/artifacts/a1/preview.png', 'alt': 'Local'}},
            {'type': 'Image', 'props': {'url': 'https://cdn.example.com/chart.png', 'alt': 'Remote'}},
        ],
    })
    blocks = ok['blocks']
    assert blocks[0] == {'type': 'image', 'url': png_data, 'alt': 'Pixel', 'external': False}
    assert blocks[1] == {'type': 'image', 'url': '/api/v1/artifacts/a1/preview.png', 'alt': 'Local', 'external': False}
    assert blocks[2] == {'type': 'image', 'url': 'https://cdn.example.com/chart.png', 'alt': 'Remote', 'external': True}

    for bad_img in (
        'http://insecure.example/x.png',
        '//evil.tld/x.png',
        'javascript:alert(1)',
        'data:image/svg+xml;base64,PHN2Zy8+',
        'data:image/svg+xml,<svg onload=alert(1)>',
        'data:text/html;base64,PHNjcmlwdD4=',
        '/api/v1/../secret.png',
        '/api/v1/%2e%2e/secret.png',
        '/other/path.png',
        'data:image/png;base64,' + ('A' * 1_000_050),
    ):
        with pytest.raises(CardError) as err:
            normalize({'title': 'Bad img', 'children': [{'type': 'Image', 'props': {'url': bad_img}}]})
        assert any('an Image needs an https url' in i for i in err.value.issues), f'failed to reject {bad_img}'


def test_v2_reactive_state_derived_and_expr_validation():
    spec = {
        'title': 'Q4 Scenario Explorer',
        'state': {
            'price': 100,
            'discountPct': 15,
            'region': 'EMEA',
            'pro': True,
            'items': [
                {'id': 'a', 'name': 'Shirt', 'rev': 400},
                {'id': 'b', 'name': 'Hat', 'rev': 120},
            ],
        },
        'derived': {
            'netPrice': 'round(price * (1 - discountPct / 100), 2)',
            'netLabel': 'fmtCurrency(netPrice, "USD")',
            'highItems': 'filter(items, "rev", ">=", 200)',
            'topTotal': 'sum(pluck(highItems, "rev"))',
        },
        'children': [
            {'type': 'Fields', 'children': [
                {'type': 'Metric', 'props': {
                    'label': 'Net price',
                    'value': {'$expr': 'netLabel'},
                    'unit': 'USD',
                    'tone': {'$expr': 'discountPct <= 20 ? "good" : "bad"'},
                    'sparkline': [100, 95, 90, 85],
                }},
            ]},
            {'type': 'Text', 'props': {
                'text': {'$expr': 'concat("Pro tier active in ", region)'},
                'visibleWhen': 'pro && discountPct > 0',
            }},
            {'type': 'Repeat', 'props': {
                'items': 'highItems',
                'keyExpr': 'item.id',
                'template': {
                    'type': 'Text',
                    'props': {'text': {'$expr': 'concat(index + 1, ". ", item.name, ": ", fmtCurrency(item.rev))'}},
                },
            }},
        ],
    }
    card = normalize(spec)
    assert card['version'] == 2
    assert card['state']['discountPct'] == 15
    assert 'topTotal' in card['derived']
    assert card['blocks'][0]['items'][0]['sparkline'] == [100.0, 95.0, 90.0, 85.0]
    assert card['blocks'][1]['visibleWhen'] == 'pro && discountPct > 0'
    assert card['blocks'][2]['type'] == 'repeat'

    md = to_markdown(card)
    assert '**Net price:** $85.00 USD' in md
    assert 'Pro tier active in EMEA' in md
    assert '1. Shirt: $400.00' in md
    assert 'Hat' not in md  # filtered out by rev >= 200


def test_v2_state_and_derived_validation_errors_for_llm_self_repair():
    # Blocked keys & dunders in state
    with pytest.raises(CardError) as err:
        normalize({'title': 'T', 'state': {'__proto__': {'admin': True}, 'ok': 1}, 'children': [{'type': 'Text', 'text': 'hi'}]})
    assert any('blocked key "__proto__"' in i for i in err.value.issues)

    with pytest.raises(CardError) as err:
        normalize({'title': 'T', 'state': {'nested': {'constructor': 'bad'}}, 'children': [{'type': 'Text', 'text': 'hi'}]})
    assert any('blocked key "constructor"' in i for i in err.value.issues)

    # State depth > 3 rejected
    with pytest.raises(CardError) as err:
        normalize({'title': 'T', 'state': {'a': {'b': {'c': {'d': 1}}}}, 'children': [{'type': 'Text', 'text': 'hi'}]})
    assert any('maximum nesting depth (3)' in i for i in err.value.issues)

    # State key count > 64 rejected
    with pytest.raises(CardError) as err:
        normalize({'title': 'T', 'state': {f'k{i}': i for i in range(65)}, 'children': [{'type': 'Text', 'text': 'hi'}]})
    assert any('at most 64 keys' in i for i in err.value.issues)

    # State size > 32 KB rejected
    with pytest.raises(CardError) as err:
        normalize({'title': 'T', 'state': {'blob': 'x' * 35_000}, 'children': [{'type': 'Text', 'text': 'hi'}]})
    assert any('32768 bytes' in i for i in err.value.issues)

    # Non-finite float rejected
    with pytest.raises(CardError) as err:
        normalize({'title': 'T', 'state': {'x': float('nan')}, 'children': [{'type': 'Text', 'text': 'hi'}]})
    assert any('non-finite' in i for i in err.value.issues)

    # Derived: state collision, cycle, unknown key, bad syntax, unknown fn, item outside repeat
    with pytest.raises(CardError) as err:
        normalize({
            'title': 'Bad exprs',
            'state': {'a': 1},
            'derived': {
                'a': '2',
                'cyc1': 'cyc2 + 1',
                'cyc2': 'cyc1 + 1',
                'broken': 'a === 1',
                'unknownFn': 'eval("1+1")',
            },
            'children': [
                {'type': 'Text', 'props': {'text': {'$expr': 'item.name'}}},
                {'type': 'Text', 'props': {'text': 'hi', 'visibleWhen': 'nonexistent > 0'}},
            ],
        })
    issues = err.value.issues
    assert any('derived.a' in i and 'collides with state key' in i for i in issues)
    assert any('cyclic derived' in i and 'cyc1' in i for i in issues)
    assert any('derived.broken' in i and '===' in i for i in issues)
    assert any('derived.unknownFn' in i and 'unknown function "eval"' in i for i in issues)
    assert any('only allowed inside repeat' in i for i in issues)
    assert any('nonexistent' in i for i in issues)

    # > 32 derived keys rejected
    with pytest.raises(CardError) as err:
        normalize({
            'title': 'Too many derived',
            'state': {'a': 1},
            'derived': {f'd{i}': 'a + 1' for i in range(33)},
            'children': [{'type': 'Text', 'text': 'hi'}],
        })
    assert any('at most 32 derived keys' in i for i in err.value.issues)


def test_v2_all_16_primitives_and_nesting_and_caps():
    spec = {
        'title': 'All 16 Primitives',
        'state': {
            'rate': 12.5,
            'active': True,
            'tier': 'pro',
            'query': 'linen',
            'tab': 'overview',
            'selectedRow': None,
            'selectedPoint': None,
            'pct': 75,
            'rows': [{'name': 'Shirt', 'units': 20}, {'name': 'Cap', 'units': 5}],
        },
        'derived': {'doubleRate': 'rate * 2'},
        'children': [
            # 1. Stack, 2. Grid, 3. Tabs, 4. Fields/Metric, 5. Chart (scatter + refLine + selectStateKey)
            {'type': 'Stack', 'props': {'direction': 'vertical', 'gap': 'md', 'surface': 'subtle', 'divider': True}, 'children': [
                {'type': 'Grid', 'props': {'cols': 2, 'gap': 'sm', 'minColWidth': 160}, 'children': [
                    {'type': 'Metric', 'props': {'label': 'Rate', 'value': {'$expr': 'fmtPercent(rate / 100)'}, 'unit': 'APR', 'sparkline': [10, 11, 12.5]}},
                    {'type': 'Callout', 'props': {'tone': 'warn', 'title': 'Heads up', 'text': 'Rates vary by tier.', 'collapsible': True, 'defaultCollapsed': False}},
                ]},
                {'type': 'Tabs', 'props': {'variant': 'pill', 'stateKey': 'tab', 'defaultTab': 'overview'}, 'children': [
                    {'type': 'Tab', 'props': {'id': 'overview', 'label': 'Overview'}, 'children': [
                        {'type': 'Chart', 'props': {
                            'kind': 'scatter', 'title': 'Scatter', 'unit': 'ms',
                            'labels': ['A', 'B'], 'series': [{'name': 'Latency', 'values': [12, 24]}],
                            'referenceLine': {'value': 20, 'label': 'SLA'},
                            'selectStateKey': 'selectedPoint',
                        }},
                        {'type': 'Table', 'props': {
                            'title': 'Items',
                            'columns': [{'key': 'name', 'label': 'Item'}, {'key': 'units', 'label': 'Units'}],
                            'rows': {'$expr': 'rows'},
                            'searchable': True, 'sortable': True, 'maxVisibleRows': 10,
                            'selectStateKey': 'selectedRow',
                        }},
                    ]},
                    {'type': 'Tab', 'props': {'id': 'code', 'label': 'Code & Diff'}, 'children': [
                        {'type': 'Diff', 'props': {'filename': 'app.py', 'old': 'a = 1\nb = 2\n', 'new': 'a = 1\nb = 3\n', 'layout': 'split', 'collapseUnchanged': True}},
                        {'type': 'Code', 'props': {'code': 'print("hi")', 'language': 'python', 'filename': 'run.py', 'highlightLines': [1], 'showLineNumbers': True, 'copyable': True}},
                    ]},
                ]},
            ]},
            # 10. Progress (bar + steps)
            {'type': 'Progress', 'props': {'mode': 'bar', 'label': 'Quota', 'value': {'$expr': 'pct'}, 'max': 100, 'tone': 'ok'}},
            {'type': 'Progress', 'props': {'mode': 'steps', 'label': 'Deploy', 'steps': [
                {'label': 'Build', 'status': 'done', 'detail': '12s'},
                {'label': 'Verify', 'status': 'active'},
                {'label': 'Release', 'status': 'pending'},
            ]}},
            # 11-14. Controls: Slider, Toggle, Select, Input
            {'type': 'Slider', 'props': {'stateKey': 'rate', 'label': 'Interest rate', 'min': 0, 'max': 30, 'step': 0.5, 'format': 'percent'}},
            {'type': 'Toggle', 'props': {'stateKey': 'active', 'label': 'Auto-renew', 'description': 'Renew monthly'}},
            {'type': 'Select', 'props': {'stateKey': 'tier', 'label': 'Plan', 'variant': 'segmented',
                                         'options': [{'value': 'free', 'label': 'Free'}, {'value': 'pro', 'label': 'Pro'}]}},
            {'type': 'Input', 'props': {'stateKey': 'query', 'label': 'Filter', 'inputType': 'search', 'placeholder': 'Search...'}},
            # 15. Actions (all 5 kinds)
            {'type': 'ActionBar', 'children': [
                {'type': 'Button', 'props': {'label': 'Apply', 'kind': 'agent_message', 'action': 'apply_plan', 'style': 'primary', 'includeState': ['rate', 'tier'], 'repeatable': True}},
                {'type': 'Button', 'props': {'label': '+1%', 'kind': 'local', 'ops': [
                    {'op': 'inc', 'key': 'rate', 'delta': 1, 'min': 0, 'max': 30},
                    {'op': 'toggle', 'key': 'active'},
                    {'op': 'set', 'key': 'tier', 'value': 'pro'},
                ]}},
                {'type': 'Button', 'props': {'label': 'Reset', 'kind': 'local', 'ops': [{'op': 'reset'}]}},
                {'type': 'Button', 'props': {'label': 'Open Stage', 'kind': 'stage'}},
                {'type': 'Button', 'props': {'label': 'Copy', 'kind': 'copy', 'copyText': {'$expr': 'query'}}},
                {'type': 'Button', 'props': {'label': 'Docs', 'kind': 'link', 'url': 'https://example.com/docs'}},
            ]},
            # 16. Embed (height clamped 900 -> 560)
            {'type': 'Embed', 'props': {
                'title': '3D Mesh',
                'html': '<canvas id="c"></canvas><script>window.SECRET_HTML_MARKER = 1;</script>',
                'fallback': 'Interactive 3D mesh summary (1,024 vertices).',
                'height': 900,
            }},
        ],
    }

    card = normalize(spec)
    assert card['version'] == 2

    # Check embed height clamped to 560
    embed_block = card['blocks'][-1]
    assert embed_block['type'] == 'embed' and embed_block['height'] == 560

    # Check buttons_of only returns agent_message buttons (not local/stage/copy/link)
    agent_btns = buttons_of(card)
    assert len(agent_btns) == 1
    assert agent_btns[0]['action'] == 'apply_plan'
    assert agent_btns[0]['includeState'] == ['rate', 'tier']
    assert agent_btns[0]['repeatable'] is True

    # Check to_markdown lowering of every primitive & embed fallback-only guarantee
    md = to_markdown(card, numbered_buttons=True)
    assert '**Rate:** 12.5% APR' in md
    assert '> **Heads up**\n> Rates vary by tier.' in md
    assert '**Overview**' in md and '**Code & Diff**' in md
    assert 'SLA: 20 ms' in md
    assert 'Shirt' in md and '20' in md
    assert '```diff\n' in md and '-b = 2' in md and '+b = 3' in md
    assert '```python\nprint("hi")\n```' in md
    assert '**Quota:** █████████░░░ 75%' in md
    assert '- [x] Build — 12s' in md
    assert '- [ ] Verify *(in progress)*' in md
    assert '**Interest rate:** 12.5%' in md
    assert '**Auto-renew:** On' in md
    assert '**Plan:** Pro' in md
    assert '**Filter:** linen' in md
    assert '[Docs](https://example.com/docs)' in md
    assert 'Reply with: "Apply"' in md
    # Embed MUST emit ONLY fallback, NEVER raw HTML!
    assert 'Interactive 3D mesh summary (1,024 vertices).' in md
    assert '<canvas' not in md and '<script>' not in md and 'SECRET_HTML_MARKER' not in md

    # Nesting depth 4 works; depth 5 fails
    def nest(levels: int) -> dict:
        node: dict = {'type': 'Text', 'text': 'leaf'}
        for _ in range(levels):
            node = {'type': 'Stack', 'children': [node]}
        return {'title': 'Nest', 'children': [node]}

    assert normalize(nest(4))['version'] == 2
    with pytest.raises(CardError) as err:
        normalize(nest(5))
    assert any('nesting depth exceeds maximum (4)' in i for i in err.value.issues)

    # Embed missing fallback or > 128 KB html fails
    with pytest.raises(CardError) as err:
        normalize({'title': 'E', 'children': [{'type': 'Embed', 'props': {'title': 'X', 'html': '<div>hi</div>'}}]})
    assert any('fallback' in i for i in err.value.issues)

    with pytest.raises(CardError) as err:
        normalize({'title': 'E', 'children': [{'type': 'Embed', 'props': {'title': 'X', 'html': 'a' * (128 * 1024 + 1), 'fallback': 'ok'}}]})
    assert any('131072 bytes' in i for i in err.value.issues)

    # Embed min height clamped 40 -> 120
    small_embed = normalize({'title': 'E', 'children': [
        {'type': 'Embed', 'props': {'title': 'X', 'html': '<div>hi</div>', 'fallback': 'summary', 'height': 40}},
    ]})
    assert small_embed['blocks'][0]['height'] == 120

    # MAX_ELEMENTS is now 120 (100 allowed, 125 rejected)
    assert len(normalize({'title': 'Many', 'children': [{'type': 'Text', 'text': 'x'}] * 100})['blocks']) == 100
    with pytest.raises(CardError):
        normalize({'title': 'Too many', 'children': [{'type': 'Text', 'text': 'x'}] * 125})


def test_v2_strict_false_streaming_drops_incomplete_nodes_and_keeps_security():
    partial = {
        'title': 'Streaming report',
        'state': {'price': 50, '__proto__': 'evil'},
        'derived': {'doubled': 'price * 2', 'partialExpr': 'price + '},
        'children': [
            {'type': 'Text', 'props': {'text': {'$expr': 'fmtCurrency(doubled)'}}},
            {'type': 'Table', 'props': {'columns': ['A', 'B'], 'rows': [['1', '2'], ['incomplete']]}},
            {'type': 'LinkButton', 'props': {'label': 'Bad', 'url': '//evil.tld/x'}},
            {'type': 'Image', 'props': {'url': 'data:image/svg+xml;base64,PHN2Zz4='}},
            {'type': 'Chart', 'props': {'kind': 'bar', 'labels': ['Mon', 'Tue'], 'series': [{'name': 'x', 'values': [1]}]}},
            {'type': 'Chart', 'props': {'kind': 'bar', 'labels': ['Mon', 'Tue'], 'series': [{'name': 'empty', 'values': []}]}},
            {'type': 'Emb'},
        ],
    }
    card = normalize(partial, strict=False)
    assert card['title'] == 'Streaming report'
    assert card['version'] == 2
    assert '__proto__' not in card['state']
    assert card['derived'] == {'doubled': 'price * 2'}
    # Valid text + table (incomplete trailing row dropped) + partial chart trimmed to streamed prefix;
    # bad link, svg image, empty chart, and unknown Emb dropped.
    assert [b['type'] for b in card['blocks']] == ['text', 'table', 'chart']
    assert card['blocks'][1]['rows'] == [['1', '2']]
    assert card['blocks'][2]['labels'] == ['Mon']
    assert card['blocks'][2]['series'][0]['values'] == [1.0]


def test_v2_button_message_with_allowlisted_include_state_and_1024_cap():
    card = normalize({
        'title': 'Pricing',
        'state': {'discount': 15, 'region': 'EMEA', 'internal': 'do-not-send'},
        'children': [
            {'type': 'Button', 'props': {
                'label': 'Apply Discount',
                'kind': 'agent_message',
                'action': 'apply_discount',
                'includeState': ['discount', 'region'],
            }},
        ],
    })
    btn = buttons_of(card)[0]

    # Without state -> exact v1 format
    assert button_message(card, btn) == '[Pressed "Apply Discount" on card "Pricing" (action: apply_discount)]'

    # With state -> allowlisted keys only
    msg = button_message(card, btn, {'discount': 20, 'region': 'APAC', 'internal': 'secret', '__proto__': 'bad'})
    assert msg == '[Pressed "Apply Discount" on card "Pricing" (action: apply_discount, state: {"discount":20,"region":"APAC"})]'
    assert 'internal' not in msg and '__proto__' not in msg

    # Cap serialized state JSON to <= 1024 chars
    big_card = normalize({
        'title': 'Big',
        'state': {'a': 'ok', 'b': 'x' * 2000},
        'children': [{'type': 'Button', 'props': {'label': 'Send', 'action': 'send', 'includeState': ['a', 'b']}}],
    })
    big_btn = buttons_of(big_card)[0]
    big_msg = button_message(big_card, big_btn, {'a': 'ok', 'b': 'x' * 2000})
    state_part = big_msg.split('state: ', 1)[1][:-2]
    assert len(state_part) <= 1024
    assert '"a":"ok"' in state_part


def test_v2_repeat_block_level_and_max_50_items():
    # Block-level repeat on Text
    card = normalize({
        'title': 'Todos',
        'state': {'todos': [{'id': '1', 'label': 'Ship'}, {'id': '2', 'label': 'Verify'}]},
        'children': [
            {'type': 'Text', 'props': {
                'repeat': {'items': 'todos', 'keyExpr': 'item.id'},
                'text': {'$expr': 'concat("- ", item.label)'},
                'visibleWhen': 'item.label != ""',
            }},
        ],
    })
    assert card['version'] == 2
    md = to_markdown(card)
    assert '- Ship' in md and '- Verify' in md

    # Inline repeat > 50 items rejected
    with pytest.raises(CardError) as err:
        normalize({'title': 'Too many', 'children': [
            {'type': 'Repeat', 'props': {'items': list(range(51)), 'template': {'type': 'Text', 'text': 'x'}}},
        ]})
    assert any('at most 50 items' in i for i in err.value.issues)


def test_v2_to_markdown_hides_blocks_when_visible_when_is_false():
    card = normalize({
        'title': 'Conditional',
        'state': {'showWarning': False, 'score': 95},
        'derived': {'passed': 'score >= 80'},
        'children': [
            {'type': 'Callout', 'props': {'tone': 'danger', 'text': 'Warning!', 'visibleWhen': 'showWarning'}},
            {'type': 'Callout', 'props': {'tone': 'ok', 'text': 'All checks passed!', 'visibleWhen': 'passed'}},
        ],
    })
    md = to_markdown(card)
    assert 'Warning!' not in md
    assert '> All checks passed!' in md


def test_be6_derived_forward_refs_accepted_and_collisions_and_cycles_rejected():
    # Valid topological forward references are accepted and rendered properly.
    card = normalize({
        'title': 'Invoice',
        'state': {'price': 50, 'qty': 4},
        'derived': {
            'total': 'subtotal + tax',
            'subtotal': 'price * qty',
            'tax': 'subtotal * 0.1',
        },
        'children': [
            {'type': 'Text', 'props': {'text': {'$expr': 'concat("Total: ", fmtCurrency(total))'}}},
        ],
    })
    assert set(card['derived'].keys()) == {'total', 'subtotal', 'tax'}
    assert 'Total: $220.00' in to_markdown(card)

    # Collision with state key is rejected with CardError.
    with pytest.raises(CardError) as err_collide:
        normalize({
            'title': 'Collide',
            'state': {'price': 10},
            'derived': {'price': 'price * 2'},
            'children': [{'type': 'Text', 'text': 'hi'}],
        })
    assert any('collides with state key' in i for i in err_collide.value.issues)

    # Self-cycle and mutual cycle are rejected immediately during normalize().
    with pytest.raises(CardError) as err_self:
        normalize({
            'title': 'Self cycle',
            'state': {'x': 1},
            'derived': {'loop': 'loop + x'},
            'children': [{'type': 'Text', 'text': 'hi'}],
        })
    assert any('cyclic derived' in i for i in err_self.value.issues)

    with pytest.raises(CardError) as err_mutual:
        normalize({
            'title': 'Mutual cycle',
            'state': {'x': 1},
            'derived': {'a': 'b + x', 'b': 'a + x'},
            'children': [{'type': 'Text', 'text': 'hi'}],
        })
    assert any('cyclic derived' in i for i in err_mutual.value.issues)

    # In strict=False streaming mode, cyclic keys are dropped while acyclic keys survive.
    lenient = normalize(
        {
            'title': 'Streaming cycle',
            'state': {'x': 2},
            'derived': {'ok': 'x * 3', 'a': 'b + 1', 'b': 'a + 1'},
            'children': [{'type': 'Text', 'text': 'hi'}],
        },
        strict=False,
    )
    assert lenient['derived'] == {'ok': 'x * 3'}


def test_be5_expr_cross_language_parity():
    from cognitrix.cards.expr import ExprError, evaluate_expr, parse_expr

    # Lexer/parser parity rejections
    for bad in (
        '[1, 2,]',
        'max(1, 2,)',
        '$foo',
        'a$b',
        'café',
        '1.',
        '1. + 2',
        '"line1\nline2"',
        "'line1\rline2'",
    ):
        with pytest.raises(ExprError):
            parse_expr(bad)

    # Builtin parity
    assert evaluate_expr('contains("hello", null)') is False
    assert evaluate_expr('contains(obj, "k")', {'obj': {'k': 1}}) is True
    assert evaluate_expr('contains(obj, "missing")', {'obj': {'k': 1}}) is False
    assert evaluate_expr('concat(["a", "b"])') == 'ab'
    assert evaluate_expr('concat("x:", [1, 2], ":y")') == 'x:12:y'
    assert evaluate_expr('sum([1, 2, 3])') == 6
    assert evaluate_expr('sum(1, 2, 3)') == 6
    assert evaluate_expr('avg([2, 4, 6])') == 4.0
    assert evaluate_expr('avg(1, 2, 3)') == 2.0
    assert evaluate_expr('fmtCompact(1500)') == '1.5K'
    assert evaluate_expr('fmtCompact(1500000)') == '1.5M'
    assert evaluate_expr('fmtCompact(2000000000)') == '2B'
    assert evaluate_expr('fmtCompact(3000000000000)') == '3T'
    assert evaluate_expr('fmtNumber(1.123456)') == '1.1235'
    assert evaluate_expr('fmtNumber(1.1000)') == '1.1'
    assert evaluate_expr('round(2.5)') == 3
    assert evaluate_expr('round(-2.5)') == -3
    assert evaluate_expr('round(-0.4)') == 0


def test_be9_button_message_omits_oversized_first_key_and_collapses_newlines():
    # First allowlisted key alone > 1024 chars -> omit state: entirely (never emit '...')
    card = normalize({
        'title': 'Huge First',
        'state': {'huge': 'x' * 2000, 'small': 1},
        'children': [{'type': 'Button', 'props': {'label': 'Go', 'action': 'go', 'includeState': ['huge', 'small']}}],
    })
    btn = buttons_of(card)[0]
    msg = button_message(card, btn, {'huge': 'x' * 2000, 'small': 1})
    assert msg == '[Pressed "Go" on card "Huge First" (action: go)]'
    assert 'state:' not in msg
    assert '...' not in msg

    # Collapse \r and \n to spaces in title, label, and value
    raw_card = {'title': 'Line 1\r\nLine 2\nLine 3'}
    raw_btn = {'label': 'Run\nNow', 'action': 'run', 'value': 'part1\r\npart2'}
    collapsed = button_message(raw_card, raw_btn)
    assert '\n' not in collapsed and '\r' not in collapsed
    assert collapsed == '[Pressed "Run Now" on card "Line 1 Line 2 Line 3" (action: run, value: part1 part2)]'


def test_be12_block_level_repeat_visible_when_per_item_and_walk_template_buttons():
    # BE-12(3): block-level repeat + visibleWhen evaluated per item (not once before loop)
    card = normalize({
        'title': 'Active items',
        'state': {
            'items': [
                {'id': '1', 'label': 'Keep me', 'active': True},
                {'id': '2', 'label': 'Hide me', 'active': False},
                {'id': '3', 'label': 'Also keep', 'active': True},
            ],
        },
        'children': [
            {
                'type': 'Text',
                'props': {
                    'repeat': {'items': 'items', 'keyExpr': 'item.id'},
                    'text': {'$expr': 'item.label'},
                    'visibleWhen': 'item.active == true',
                },
            },
        ],
    })
    md = to_markdown(card)
    assert 'Keep me' in md
    assert 'Also keep' in md
    assert 'Hide me' not in md

    # BE-12(4): _walk descends into block.repeat.template so buttons_of discovers its buttons
    tpl_card = normalize({
        'title': 'Repeated Actions',
        'state': {'rows': [{'id': 'r1'}, {'id': 'r2'}]},
        'children': [
            {
                'type': 'Section',
                'props': {
                    'title': 'Row',
                    'repeat': {
                        'items': 'rows',
                        'template': {
                            'type': 'Actions',
                            'children': [
                                {'type': 'Button', 'props': {'label': 'Approve', 'action': 'approve_row'}},
                            ],
                        },
                    },
                },
            },
        ],
    })
    discovered = buttons_of(tpl_card)
    assert [b['action'] for b in discovered] == ['approve_row']
