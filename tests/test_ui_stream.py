"""Unit and integration tests for Phase 2 streaming ``cognitrix-ui`` backend."""
from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from fastapi.testclient import TestClient

from cognitrix import app_settings
from cognitrix.api import main as api_main
from cognitrix.providers.catalog import supports_streaming_ui
from cognitrix.sessions import runs as chat_runs
from cognitrix.ui_stream import (
    ALLOWED_COMPONENTS,
    ALLOWED_PRIMITIVES,
    HYDRATION_COMPONENTS,
    HydrationRef,
    UiCircuitBreaker,
    UiHydrator,
    UiStreamProcessor,
    auto_close_jsx,
    default_circuit_breaker,
    generate_markdown_fallback,
    lower_ui_blocks_to_markdown,
    phase2_ui_enabled,
    ui_stream_prompt_note,
    validate_ui_source,
)
from cognitrix.utils.llm_response import DISPLAY_ONLY_KEYS, LLMResponse

# ---------------------------------------------------------------------------
# 1. Validator basics & allowlist
# ---------------------------------------------------------------------------


def test_validator_allows_all_16_primitives_hydration_nodes_and_fragment():
    assert len(ALLOWED_PRIMITIVES) == 16
    assert HYDRATION_COMPONENTS == frozenset({'ArtifactImage', 'FilePreview'})
    assert 'Fragment' in ALLOWED_COMPONENTS

    src = """
    const [rate, setRate] = useState(5);
    const [ok, setOk] = useState(true);
    const label = rate < 10 ? "Low" : "High";
    return (
      <>
        <Stack gap="md">
          <Grid cols={2}>
            <Metric label="Self-service rate" value={rate} unit="%" delta="+2%" />
            <Progress label="Goal" value={rate * 10} />
          </Grid>
          <Tabs>
            <Chart title="Revenue" kind="line" source="call_rev_1" />
            <Table title="Breakdown" />
            <Diff title="Config diff" />
            <Code filename="calc.py" language="python">x = 1</Code>
            <Callout title="Window summary" tone="info">Check document metrics.</Callout>
          </Tabs>
          <Slider label="Rate" min={0} max={20} value={rate} onChange={setRate} />
          <Toggle label="Include tax" checked={ok} onChange={setOk} />
          <Select label="Region" value="US" />
          <Input label="Note" value={label} />
          <ActionBar />
          <Embed title="Plot" fallback="Static plot summary" />
          <ArtifactImage artifactId="art_img_1" alt="Chart screenshot" />
          <FilePreview fileId="doc_file_1" label="report.csv" />
        </Stack>
      </>
    );
    """
    res = validate_ui_source(src)
    assert res.ok is True, res.errors
    assert res.errors == []
    assert res.tag_count >= 19
    assert res.max_depth <= 12
    assert [(r.kind, r.node_id, r.ref_id) for r in res.hydration_refs] == [
        ('tool_data', 'call_rev_1', 'call_rev_1'),
        ('artifact_image', 'art_img_1', 'art_img_1'),
        ('file_preview', 'doc_file_1', 'doc_file_1'),
    ]
    assert 'components=' in res.summary
    assert 'hydrations=3' in res.summary


def test_validator_hydration_prop_contract_precedence_and_fallbacks():
    src = """
    <Stack>
      <ArtifactImage artifactId="art_canonical" nodeId="art_node_ignored" id="art_id_ignored" />
      <ArtifactImage nodeId="art_from_node" id="art_id_ignored_2" />
      <ArtifactImage id="art_legacy" />
      <FilePreview fileId="file_canonical" artifactId="f_art_ignored" nodeId="f_node_ignored" id="f_id_ignored" />
      <FilePreview artifactId="file_from_artifact" nodeId="f_node_ignored_2" />
      <FilePreview nodeId="file_from_node" id="f_id_ignored_2" />
      <FilePreview id="file_legacy" />
      <Chart source="tc_chart_1" />
    </Stack>
    """
    res = validate_ui_source(src)
    assert res.ok is True, res.errors
    assert [(r.kind, r.node_id, r.ref_id) for r in res.hydration_refs] == [
        ('artifact_image', 'art_canonical', 'art_canonical'),
        ('artifact_image', 'art_from_node', 'art_from_node'),
        ('artifact_image', 'art_legacy', 'art_legacy'),
        ('file_preview', 'file_canonical', 'file_canonical'),
        ('file_preview', 'file_from_artifact', 'file_from_artifact'),
        ('file_preview', 'file_from_node', 'file_from_node'),
        ('file_preview', 'file_legacy', 'file_legacy'),
        ('tool_data', 'tc_chart_1', 'tc_chart_1'),
    ]

    md = generate_markdown_fallback(
        '<Stack><ArtifactImage artifactId="art_canonical" alt="Plot" /><FilePreview fileId="file_canonical" /></Stack>',
        hydrated={
            'art_canonical': {'status': 'ready', 'data': {'url': '/api/v1/artifacts/art_canonical'}},
            'file_canonical': {'status': 'ready', 'data': {'filename': 'summary.csv'}},
        },
    )
    assert '![Plot](/api/v1/artifacts/art_canonical)' in md
    assert '`summary.csv`' in md


def test_phase2_ui_prompt_lists_use_hydration_and_canonical_props():
    prompt = ui_stream_prompt_note()
    assert 'useState, useMemo, useReducer, dispatch, useHydration' in prompt
    assert '<ArtifactImage artifactId="..." />' in prompt
    assert '<FilePreview fileId="..." />' in prompt
    assert '<Chart source="tool_call_id" />' in prompt


# ---------------------------------------------------------------------------
# 2. auto_close_jsx
# ---------------------------------------------------------------------------


def test_auto_close_jsx_closes_strings_braces_and_tags_and_strips_incomplete_leaves():
    # Unclosed nested tags + incomplete leaf opening tag
    partial = '<Stack gap="md"><Metric label="Rev" value="$12k" /><Metric label="Cos'
    closed = auto_close_jsx(partial)
    assert closed == '<Stack gap="md"><Metric label="Rev" value="$12k" /></Stack>'
    assert validate_ui_source(closed).ok is True

    # Unclosed closing tag fragment
    partial_close = '<Stack><Callout title="Hi">All good</Callout></St'
    closed_close = auto_close_jsx(partial_close)
    assert closed_close == '<Stack><Callout title="Hi">All good</Callout></Stack>'
    assert validate_ui_source(closed_close).ok is True

    # Unclosed JSX text + nested tags
    text_open = '<Stack><Callout title="Update">Revenue grew 14%'
    assert auto_close_jsx(text_open) == '<Stack><Callout title="Update">Revenue grew 14%</Callout></Stack>'

    # Unclosed string and parens inside JS expression before JSX
    js_str = 'const [x, setX] = useState("hel\\'
    assert auto_close_jsx(js_str) == 'const [x, setX] = useState("hel")'

    # Dangling operator inside JSX expression container
    expr_dangling = '<Stack><Callout title="Calc">{1 + 2 +'
    closed_expr = auto_close_jsx(expr_dangling)
    assert closed_expr == '<Stack><Callout title="Calc">{1 + 2}</Callout></Stack>'
    assert validate_ui_source(closed_expr).ok is True

    # Empty trailing JSX expression '{' stripped cleanly
    empty_expr = '<Stack><Callout title="Calc">{   '
    assert auto_close_jsx(empty_expr) == '<Stack><Callout title="Calc"></Callout></Stack>'

    # Fragment shorthand
    frag = '<><Metric label="A" value="1" />'
    assert auto_close_jsx(frag) == '<><Metric label="A" value="1" /></>'
    assert validate_ui_source(auto_close_jsx(frag)).ok is True


def test_auto_close_jsx_preserves_interleaved_js_and_jsx_delimiter_nesting():
    # JSX nested inside a JSX expression container `{ ... }`
    jsx_in_expr = '<Stack>{true && <Callout>hello'
    closed_expr = auto_close_jsx(jsx_in_expr)
    assert closed_expr == '<Stack>{true && <Callout>hello</Callout>}</Stack>'
    assert validate_ui_source(closed_expr).ok is True

    # JSX nested inside function body `{ return (...`
    jsx_in_fn = 'function App() { return (<Stack><Metric value={42} />'
    closed_fn = auto_close_jsx(jsx_in_fn)
    assert closed_fn == 'function App() { return (<Stack><Metric value={42} /></Stack>)}'
    assert validate_ui_source(closed_fn).ok is True

    # Incomplete tag inside JSX expression container strips tag + dangling operator
    incomplete_in_expr = '<Stack>{true && <Callout'
    closed_incomplete = auto_close_jsx(incomplete_in_expr)
    assert closed_incomplete == '<Stack>{true}</Stack>'
    assert validate_ui_source(closed_incomplete).ok is True

    # Nested Fragment inside JSX expression container
    frag_in_expr = '<Stack>{show && <><Metric label="A" value="1" />'
    closed_frag = auto_close_jsx(frag_in_expr)
    assert closed_frag == '<Stack>{show && <><Metric label="A" value="1" /></>}</Stack>'
    assert validate_ui_source(closed_frag).ok is True

    # UiStreamProcessor emits a valid, properly nested auto-closed patch mid-stream
    now = [0.0]
    proc = UiStreamProcessor(session_id='sess-nest', min_interval_s=0.0, clock=lambda: now[0])
    events = proc.feed('```cognitrix-ui id="nested-1"\n<Stack>{true && <Callout>hello')
    patches = [e for e in events if e['type'] == 'ui_block_patch']
    assert len(patches) == 1
    assert patches[0]['complete'] is False
    assert patches[0]['source'] == '<Stack>{true && <Callout>hello</Callout>}</Stack>'
    assert validate_ui_source(patches[0]['source']).ok is True


# ---------------------------------------------------------------------------
# 3. Incremental UiStreamProcessor (fences, throttling, hydration, fallback)
# ---------------------------------------------------------------------------


def test_ui_stream_processor_ignores_code_fences_and_think_blocks():
    now = [0.0]
    proc = UiStreamProcessor(session_id='sess-1', min_interval_s=0.0, clock=lambda: now[0])

    stream_text = (
        '<think>\n'
        'Let me plan this UI:\n'
        '```cognitrix-ui id="inside-think"\n'
        '<Stack><Metric label="Secret" value="99" /></Stack>\n'
        '```\n'
        '</think>\n'
        'Here is a code example:\n'
        '````markdown\n'
        '```cognitrix-ui id="inside-code"\n'
        '<Stack><Metric label="Example" value="1" /></Stack>\n'
        '```\n'
        '````\n'
        'And here is the real UI:\n'
        '```cognitrix-ui id="budget-calc" title="Budget Calculator"\n'
        '<Stack gap="sm">\n'
        '  <Metric label="Monthly" value="$4,200" delta="+5%" />\n'
        '</Stack>\n'
        '```\n'
        'Done!\n'
    )

    events: list[dict[str, Any]] = []
    # Stream 7 chars at a time to test chunk boundaries across fences and <think>
    for idx in range(0, len(stream_text), 7):
        now[0] += 0.1
        events.extend(proc.feed(stream_text[idx:idx + 7]))
    events.extend(proc.finish())

    patches = [e for e in events if e['type'] == 'ui_block_patch']
    assert patches, 'Expected at least one ui_block_patch'
    assert all(p['block_id'] == 'budget-calc' for p in patches)
    final = patches[-1]
    assert final['complete'] is True
    assert final['title'] == 'Budget Calculator'
    assert final['session_id'] == 'sess-1'
    assert final['rev'] == len(patches)
    assert '### Budget Calculator' in final['markdown_fallback']
    assert '**Monthly**' in final['markdown_fallback']
    assert '<Stack' not in final['markdown_fallback']

    assert len(proc.ui_blocks) == 1
    persisted = proc.ui_blocks[0]
    assert persisted['block_id'] == 'budget-calc'
    assert persisted['title'] == 'Budget Calculator'
    assert persisted['status'] == 'ready'
    assert persisted['hydrated'] == {}
    assert 'components=' in persisted['summary']
    assert proc.unrecoverable_blocks == []


def test_ui_stream_processor_throttles_to_15hz_and_always_emits_on_close_and_immediate_hydration():
    now = [0.0]
    hydrated_seen: list[tuple[str, str, str]] = []
    proc = UiStreamProcessor(
        session_id='sess-throttle',
        min_interval_s=1.0 / 15.0,
        clock=lambda: now[0],
        on_hydration_ref=lambda bid, ref: hydrated_seen.append((bid, ref.kind, ref.node_id)),
    )

    events: list[dict[str, Any]] = []
    events.extend(proc.feed('```cognitrix-ui id="dash" title="Live"\n<Stack>\n'))
    assert len(events) == 1
    assert events[0]['type'] == 'ui_block_patch'
    assert events[0]['rev'] == 1
    assert events[0]['complete'] is False

    # Within 67ms: patch is throttled, BUT complete hydration tag fires callback IMMEDIATELY!
    now[0] = 0.02
    ev2 = proc.feed('  <ArtifactImage artifactId="art_42" alt="Plot" />\n')
    assert ev2 == []
    assert hydrated_seen == [('dash', 'artifact_image', 'art_42')]

    now[0] = 0.04
    ev3 = proc.feed('  <Chart source="tc_chart_9" kind="bar" />\n')
    assert ev3 == []
    assert hydrated_seen == [
        ('dash', 'artifact_image', 'art_42'),
        ('dash', 'tool_data', 'tc_chart_9'),
    ]

    # Past 67ms (~15 Hz): next patch emits
    now[0] = 0.08
    ev4 = proc.feed('  <Metric label="Total" value="100" />\n')
    assert len(ev4) == 1
    assert ev4[0]['rev'] == 2
    assert ev4[0]['complete'] is False

    # Block close within 10ms of previous emit MUST still emit immediately with complete=True
    now[0] = 0.09
    ev5 = proc.feed('</Stack>\n```\n')
    assert len(ev5) == 1
    assert ev5[0]['rev'] == 3
    assert ev5[0]['complete'] is True
    assert proc.finish() == []


def test_ui_stream_processor_emits_fallback_on_unrecoverable_block_with_clean_markdown():
    proc = UiStreamProcessor(session_id='sess-bad', min_interval_s=0.0)
    events = proc.feed(
        '```cognitrix-ui id="broken" title="Broken"\n'
        '<Stack><Grid></Stack>\n'
        '```\n'
    )
    events.extend(proc.finish())

    fallbacks = [e for e in events if e['type'] == 'ui_block_fallback']
    assert len(fallbacks) == 1
    fb = fallbacks[0]
    assert fb['block_id'] == 'broken'
    assert fb['session_id'] == 'sess-bad'
    assert fb['reason']
    assert '<Stack' not in fb['markdown_fallback']
    assert '<Grid' not in fb['markdown_fallback']
    assert proc.unrecoverable_blocks == ['broken']
    assert proc.ui_blocks[0]['status'] == 'fallback'
    assert proc.ui_blocks[0]['source'] == ''


def test_markdown_fallback_embed_never_leaks_html():
    md = generate_markdown_fallback(
        '<Stack><Embed title="Canvas" html="<b>raw</b>" fallback="Chart shows upward trend." /></Stack>',
        title='Demo',
    )
    assert 'Chart shows upward trend.' in md
    assert '<b>raw</b>' not in md
    assert '<Embed' not in md


# ---------------------------------------------------------------------------
# 4. Bounded async UiHydrator (semaphore=4, resolvers, drain, cancel)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ui_hydrator_enforces_semaphore_4_and_resolves_all_kinds(tmp_path: Path):
    in_flight = 0
    max_in_flight = 0
    emitted: list[dict[str, Any]] = []

    async def slow_artifact(ref_id: str, owner: str, sid: str, agent_id: str) -> dict[str, Any] | None:
        nonlocal in_flight, max_in_flight
        in_flight += 1
        max_in_flight = max(max_in_flight, in_flight)
        try:
            await asyncio.sleep(0.02)
            if owner == 'user-1' and sid == 'sess-1':
                return {'id': ref_id, 'url': f'/api/v1/artifacts/{ref_id}', 'mime_type': 'image/png'}
            return None
        finally:
            in_flight -= 1

    ws_file = tmp_path / 'notes.md'
    ws_file.write_text('# Quarterly Notes\nRevenue up 12%', encoding='utf-8')

    hydrator = UiHydrator(
        session_id='sess-1',
        owner_user_id='user-1',
        agent_id='agent-1',
        workspace_roots=(tmp_path,),
        tool_results={
            'tc_sales': {
                'role': 'tool',
                'tool_call_id': 'tc_sales',
                'content': '{"labels": ["Q1", "Q2"], "values": [10, 25]}',
                'outcome': {'status': 'success', 'text': 'Loaded Q1-Q2 sales'},
            },
        },
        emit=emitted.append,
        artifact_resolver=slow_artifact,
    )

    for idx in range(10):
        hydrator.schedule('blk-1', HydrationRef(node_id=f'art_{idx}', kind='artifact_image', ref_id=f'art_{idx}'))
    hydrator.schedule('blk-1', HydrationRef(node_id='notes.md', kind='file_preview', ref_id='notes.md'))
    hydrator.schedule('blk-1', HydrationRef(node_id='tc_sales', kind='tool_data', ref_id='tc_sales'))
    hydrator.schedule('blk-1', HydrationRef(node_id='tc_missing', kind='tool_data', ref_id='tc_missing'))
    # Duplicate schedule for same (block_id, node_id) is ignored
    assert hydrator.schedule('blk-1', HydrationRef(node_id='tc_sales', kind='tool_data', ref_id='tc_sales')) is None

    await hydrator.drain(timeout=5.0)

    assert max_in_flight <= 4
    assert max_in_flight == 4
    assert len(emitted) == 13

    by_node = {e['node_id']: e for e in emitted}
    assert by_node['art_0']['type'] == 'ui_hydrate'
    assert by_node['art_0']['block_id'] == 'blk-1'
    assert by_node['art_0']['kind'] == 'artifact_image'
    assert by_node['art_0']['status'] == 'ready'
    assert by_node['art_0']['data']['url'] == '/api/v1/artifacts/art_0'
    assert by_node['art_0']['session_id'] == 'sess-1'

    assert by_node['notes.md']['status'] == 'ready'
    assert by_node['notes.md']['data']['filename'] == 'notes.md'
    assert 'Revenue up 12%' in by_node['notes.md']['data']['preview']

    assert by_node['tc_sales']['status'] == 'ready'
    assert by_node['tc_sales']['data']['data'] == {'labels': ['Q1', 'Q2'], 'values': [10, 25]}

    assert by_node['tc_missing']['status'] == 'error'
    assert 'error' in by_node['tc_missing']['data']


@pytest.mark.asyncio
async def test_ui_hydrator_cancel_stops_pending_tasks():
    started = asyncio.Event()
    cancelled = False

    async def blocking_resolver(ref_id: str, owner: str, sid: str, agent_id: str) -> dict[str, Any] | None:
        nonlocal cancelled
        started.set()
        try:
            await asyncio.sleep(30)
            return {'id': ref_id}
        except asyncio.CancelledError:
            cancelled = True
            raise

    emitted: list[dict[str, Any]] = []
    hydrator = UiHydrator(
        session_id='sess-cancel',
        owner_user_id='user-1',
        emit=emitted.append,
        artifact_resolver=blocking_resolver,
    )
    hydrator.schedule('blk-c', HydrationRef(node_id='art_slow', kind='artifact_image', ref_id='art_slow'))
    await asyncio.wait_for(started.wait(), timeout=2.0)

    await asyncio.wait_for(hydrator.cancel(), timeout=2.0)
    assert cancelled is True
    assert emitted == []
    # Post-cancel schedules are rejected
    assert hydrator.schedule('blk-c', HydrationRef(node_id='art_after', kind='artifact_image', ref_id='art_after')) is None


# ---------------------------------------------------------------------------
# 5. ChatRun coalescing & DISPLAY_ONLY_KEYS
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_chat_run_coalesces_ui_block_patch_dedupes_ui_hydrate_and_preserves_fallback():
    chat_runs._RUNS.clear()
    try:
        run = chat_runs.start_run('u1', 'a1', 's-ui')
        run.record({'type': 'generate', 'content': 'Intro ', 'session_id': 's-ui'})

        for rev in range(1, 25):
            run.record({
                'type': 'ui_block_patch',
                'block_id': 'b1',
                'rev': rev,
                'source': f'<Stack><Metric label="Step" value="{rev}" /></Stack>',
                'complete': rev == 24,
                'markdown_fallback': f'- **Step**: {rev}',
                'title': 'Counter',
                'session_id': 's-ui',
            })

        # Duplicate ui_hydrate for same (block_id, node_id) deduplicated
        run.record({
            'type': 'ui_hydrate',
            'block_id': 'b1',
            'node_id': 'art_1',
            'kind': 'artifact_image',
            'status': 'ready',
            'data': {'id': 'art_1', 'v': 1},
            'session_id': 's-ui',
        })
        run.record({
            'type': 'ui_hydrate',
            'block_id': 'b1',
            'node_id': 'art_1',
            'kind': 'artifact_image',
            'status': 'ready',
            'data': {'id': 'art_1', 'v': 2},
            'session_id': 's-ui',
        })
        # Different node_id kept separately
        run.record({
            'type': 'ui_hydrate',
            'block_id': 'b1',
            'node_id': 'doc_2',
            'kind': 'file_preview',
            'status': 'ready',
            'data': {'id': 'doc_2'},
            'session_id': 's-ui',
        })

        # Patch then fallback for b2: fallback preserved and supersedes stale patch
        run.record({
            'type': 'ui_block_patch',
            'block_id': 'b2',
            'rev': 1,
            'source': '<Stack></Stack>',
            'complete': False,
            'markdown_fallback': '*[Interactive view]*',
            'title': None,
            'session_id': 's-ui',
        })
        run.record({
            'type': 'ui_block_fallback',
            'block_id': 'b2',
            'reason': 'Forbidden HTML tag: <script>',
            'markdown_fallback': '*[Interactive view unavailable]*',
            'session_id': 's-ui',
        })
        run.finish({'type': 'turn_complete', 'content': '', 'session_id': 's-ui'})

        assert run._event_seqs == sorted(run._event_seqs)
        assert len(set(run._event_seqs)) == len(run._event_seqs)

        patches = [e for e in run.events if e['type'] == 'ui_block_patch']
        hydrates = [e for e in run.events if e['type'] == 'ui_hydrate']
        fallbacks = [e for e in run.events if e['type'] == 'ui_block_fallback']

        assert len(patches) == 1
        assert patches[0]['block_id'] == 'b1'
        assert patches[0]['rev'] == 24
        assert patches[0]['complete'] is True

        assert len(hydrates) == 2
        by_node = {h['node_id']: h for h in hydrates}
        assert by_node['art_1']['data']['v'] == 2
        assert by_node['doc_2']['data']['id'] == 'doc_2'

        assert len(fallbacks) == 1
        assert fallbacks[0]['block_id'] == 'b2'

        replayed = [ev async for ev in run.follow(idle_timeout=0.05) if ev is not chat_runs.IDLE]
        assert [e['type'] for e in replayed] == [
            'generate',
            'ui_block_patch',
            'ui_hydrate',
            'ui_hydrate',
            'ui_block_fallback',
            'turn_complete',
        ]
    finally:
        chat_runs._RUNS.clear()


def test_display_only_keys_includes_ui_blocks():
    assert 'ui_blocks' in DISPLAY_ONLY_KEYS


# ---------------------------------------------------------------------------
# 6. Capability gate, circuit breaker, feature flag & non-web lowering
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(('provider', 'model', 'expected'), [
    ('anthropic', 'claude-sonnet-5-6', True),
    ('anthropic', 'claude-opus-5-6', True),
    ('anthropic', 'claude-fable-5-2', True),
    ('anthropic', 'claude-haiku-5-5', False),
    ('openai', 'gpt-6.2-sol', True),
    ('openai', 'gpt-6.2-astra', True),
    ('openai', 'gpt-5.4', True),
    ('openai', 'gpt-5.4-mini', False),
    ('google', 'gemini-4-neon', True),
    ('google', 'gemini-4-carbon', True),
    ('google', 'gemini-helium', True),
    ('google', 'gemini-4-argon', True),
    ('google', 'gemini-4-hydrogen', True),
    ('google', 'gemini-3.5-flash-lite', False),
    ('google', 'gemini-3.8-flash', False),
    ('vertex', 'google/gemini-4-neon', True),
    ('vertex', 'google/gemini-4-carbon', True),
    ('vertex', 'google/gemini-helium', True),
    ('vertex', 'google/gemini-4-argon', True),
    ('vertex', 'google/gemini-4-hydrogen', True),
    ('vertex', 'google/gemini-3.5-flash-lite', False),
    ('openrouter', 'qwen/qwen4-max', True),
    ('openrouter', 'x-ai/grok-4.7', True),
    ('openrouter', 'moonshotai/kimi-k3.1-pro', True),
    ('openrouter', 'anthropic/claude-sonnet-5.6', True),
    ('openrouter', 'deepseek/deepseek-v4.1-flash', False),
    ('ollama', 'llama3.2:3b', False),
    ('ollama', 'qwen4-max', False),
    ('groq', 'openai/gpt-oss-20b', False),
    ('unknown', 'tiny-1b', False),
    ('anthropic', '', False),
])
def test_supports_streaming_ui_capability_gate(provider: str, model: str, expected: bool):
    assert supports_streaming_ui(provider, model) is expected


def test_circuit_breaker_trips_at_2_failures_and_evicts_lru():
    cb = UiCircuitBreaker(max_sessions=3, failure_threshold=2)
    assert cb.is_tripped('s1') is False
    assert cb.record_failure('s1') is False
    assert cb.is_tripped('s1') is False
    assert cb.record_failure('s1') is True
    assert cb.is_tripped('s1') is True
    assert cb.is_tripped('s2') is False

    # LRU bound: touch s1, add s2, s3, s4 -> s2 evicted, s1 remains
    cb.record_failure('s2')
    cb.record_failure('s3')
    assert cb.is_tripped('s1') is True  # refreshes s1
    cb.record_failure('s4')
    assert len(cb) == 3
    assert cb.is_tripped('s1') is True
    assert cb.failures('s2') == 0

    cb.reset('s1')
    assert cb.is_tripped('s1') is False


def test_phase2_feature_flag_env_and_app_setting(monkeypatch):
    monkeypatch.delenv('COGNITRIX_INTELLIGENT_UI_PHASE2', raising=False)
    app_settings.override('COGNITRIX_INTELLIGENT_UI_PHASE2', None)
    # Enabled by default once Wave 2 chat frontend consumes Phase 2 events.
    assert phase2_ui_enabled() is True

    for off in ('0', 'false', 'FALSE', 'off', 'OFF', 'no', 'NO'):
        monkeypatch.setenv('COGNITRIX_INTELLIGENT_UI_PHASE2', off)
        assert phase2_ui_enabled() is False

    for on in ('1', 'true', 'TRUE', 'on', 'ON', 'yes', 'YES', 'invalid'):
        monkeypatch.setenv('COGNITRIX_INTELLIGENT_UI_PHASE2', on)
        assert phase2_ui_enabled() is True

    # app_settings.override takes precedence over env for both off and on.
    monkeypatch.setenv('COGNITRIX_INTELLIGENT_UI_PHASE2', '1')
    app_settings.override('COGNITRIX_INTELLIGENT_UI_PHASE2', '0')
    try:
        assert phase2_ui_enabled() is False
        monkeypatch.setenv('COGNITRIX_INTELLIGENT_UI_PHASE2', '0')
        app_settings.override('COGNITRIX_INTELLIGENT_UI_PHASE2', 'true')
        assert phase2_ui_enabled() is True
    finally:
        app_settings.override('COGNITRIX_INTELLIGENT_UI_PHASE2', None)


def test_lower_ui_blocks_to_markdown_for_non_web_channels():
    raw = (
        'Intro text.\n\n'
        '```cognitrix-ui id="kpi" title="Q4 KPIs"\n'
        '<Stack>\n'
        '  <Metric label="ARR" value="$1.2M" delta="+18%" />\n'
        '  <Embed title="3D" html="<canvas/>" fallback="3D chart summary" />\n'
        '</Stack>\n'
        '```\n\n'
        '```python\n'
        '# Keep ordinary code blocks intact\n'
        'example = """```cognitrix-ui id="literal"\n<Stack/>\n```"""\n'
        '```\n'
    )
    lowered = lower_ui_blocks_to_markdown(raw)
    assert 'Intro text.' in lowered
    assert '### Q4 KPIs' in lowered
    assert '**ARR**: $1.2M (+18%)' in lowered
    assert '3D chart summary' in lowered
    assert '<canvas/>' not in lowered
    assert '<Metric' not in lowered
    assert '```python' in lowered
    assert 'example = """```cognitrix-ui id="literal"' in lowered

    # Uses persisted ui_blocks fallback when supplied
    lowered_persisted = lower_ui_blocks_to_markdown(
        raw,
        ui_blocks=[{'block_id': 'kpi', 'markdown_fallback': 'Persisted KPI Markdown'}],
    )
    assert 'Persisted KPI Markdown' in lowered_persisted
    assert '<Metric' not in lowered_persisted


# ---------------------------------------------------------------------------
# 7. CSP headers for pages and QuickJS worker JS assets
# ---------------------------------------------------------------------------


def test_csp_allows_wasm_unsafe_eval_and_worker_assets_get_strict_worker_csp(tmp_path: Path, monkeypatch):
    monkeypatch.delenv('COGNITRIX_CSP', raising=False)
    monkeypatch.delenv('COGNITRIX_DESKTOP', raising=False)
    monkeypatch.delenv('COGNITRIX_IMAGE_ALLOWLIST', raising=False)

    assert "script-src 'self' 'wasm-unsafe-eval';" in api_main._DEFAULT_CSP
    assert "'unsafe-eval'" not in api_main._DEFAULT_CSP
    assert "script-src 'self' 'wasm-unsafe-eval';" in api_main._DESKTOP_CSP
    assert "'unsafe-eval'" not in api_main._DESKTOP_CSP

    # Build a minimal FastAPI app mounting /assets with SecurityHeaders middleware
    assets_dir = tmp_path / 'assets'
    assets_dir.mkdir()
    (assets_dir / 'quickjsUiWorker-A1B2C3.js').write_text('self.onmessage = () => {};', encoding='utf-8')
    (assets_dir / 'sandbox.worker-99aa.js').write_text('self.onmessage = () => {};', encoding='utf-8')
    (assets_dir / 'index-deadbeef.js').write_text('console.log("app");', encoding='utf-8')

    sub_app = FastAPI()
    sub_app.add_middleware(api_main.SecurityHeaders)
    sub_app.mount('/assets', StaticFiles(directory=assets_dir), name='assets')

    client = TestClient(sub_app)
    expected_worker_csp = "default-src 'none'; script-src 'self' 'wasm-unsafe-eval'; connect-src 'none'"

    r1 = client.get('/assets/quickjsUiWorker-A1B2C3.js')
    assert r1.status_code == 200
    assert r1.headers['content-security-policy'] == expected_worker_csp

    r2 = client.get('/assets/sandbox.worker-99aa.js')
    assert r2.status_code == 200
    assert r2.headers['content-security-policy'] == expected_worker_csp

    r3 = client.get('/assets/index-deadbeef.js')
    assert r3.status_code == 200
    assert 'content-security-policy' not in r3.headers


# ---------------------------------------------------------------------------
# 8. Session._run_turn Phase 2 integration (gating, streaming, persistence, breaker)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_session_run_turn_injects_hint_streams_ui_and_persists_ui_blocks(monkeypatch):
    from cognitrix.sessions.base import Session

    default_circuit_breaker.clear()
    monkeypatch.delenv('COGNITRIX_INTELLIGENT_UI_PHASE2', raising=False)
    app_settings.override('COGNITRIX_INTELLIGENT_UI_PHASE2', None)

    captured_prompts: list[Any] = []
    stream_chunks = [
        'Here is your calculator:\n',
        '```cognitrix-ui id="calc-1" title="Tip Calculator"\n',
        '<Stack gap="sm">\n',
        '  <Metric label="Total" value="$54.00" />\n',
        '  <Chart source="tc_prev" kind="bar" />\n',
        '</Stack>\n',
        '```\n',
    ]

    class _FakeLLM:
        id = 'llm-1'
        provider = 'anthropic'
        model = 'claude-sonnet-5-6'
        supports_tool_use = False
        reasoning_effort = None

        async def __call__(self, prompt, stream=False, tools=None):
            captured_prompts.append(prompt)

            async def _gen():
                resp = LLMResponse()
                for ch in stream_chunks:
                    resp.add_chunk(ch)
                    yield resp

            return _gen()

    class _FakeCtxMgr:
        async def build_prompt(self, agent, session):
            return [{'role': 'system', 'type': 'text', 'content': 'You are helpful.'}]

    agent = SimpleNamespace(
        id='agent-1',
        name='Assistant',
        tools=[],
        llm=_FakeLLM(),
        can_request_folders=False,
        can_request_access=False,
        owner_id='user-1',
        knowledge=[],
        process_prompt=lambda msg: {'role': 'User', 'type': 'text', 'content': msg},
        get_context_manager=lambda: _FakeCtxMgr(),
    )

    session = Session(id='sess-p2-1', user_id='user-1', agent_id='agent-1')
    session.chat = [
        {
            'role': 'tool',
            'tool_call_id': 'tc_prev',
            'content': '{"labels": ["A", "B"], "values": [1, 2]}',
            'outcome': {'status': 'success', 'text': 'Loaded chart data'},
        }
    ]
    async def _noop(*_a, **_kw):
        return None

    monkeypatch.setattr(Session, 'save', _noop)
    monkeypatch.setattr(Session, '_checkpoint', _noop)

    emitted: list[dict[str, Any]] = []

    async def _out(ev: dict[str, Any]) -> None:
        emitted.append(ev)

    # 0. Explicit opt-out (COGNITRIX_INTELLIGENT_UI_PHASE2='0') skips prompt
    #    hint injection and ui_block_patch emission.
    monkeypatch.setenv('COGNITRIX_INTELLIGENT_UI_PHASE2', '0')
    await session._run_turn(
        'Build a tip calculator',
        agent,
        interface='web',
        ui_stream=True,
        stream=True,
        output=_out,
        wsquery={'type': 'generate', 'action': 'chat'},
        save_history=False,
        persist_history=False,
        compact_history=False,
    )
    assert captured_prompts
    opted_out_sys = [
        str(m.get('content', ''))
        for m in captured_prompts[0]
        if isinstance(m, dict) and str(m.get('role', '')).lower() == 'system'
    ]
    assert not any(ui_stream_prompt_note() in t for t in opted_out_sys)
    assert not [e for e in emitted if isinstance(e, dict) and e.get('type') == 'ui_block_patch']

    # With COGNITRIX_INTELLIGENT_UI_PHASE2 unset (default), verify full Phase 2
    # prompt injection, streaming, hydration, and persistence automatically.
    captured_prompts.clear()
    emitted.clear()
    monkeypatch.delenv('COGNITRIX_INTELLIGENT_UI_PHASE2', raising=False)

    await session._run_turn(
        'Build a tip calculator',
        agent,
        interface='web',
        ui_stream=True,
        stream=True,
        output=_out,
        wsquery={'type': 'generate', 'action': 'chat'},
        save_history=True,
        persist_history=False,
        compact_history=False,
    )

    # 1. Prompt hint was injected for capable model on web interface
    assert captured_prompts
    sys_texts = [
        str(m.get('content', ''))
        for m in captured_prompts[0]
        if isinstance(m, dict) and str(m.get('role', '')).lower() == 'system'
    ]
    assert any(ui_stream_prompt_note() in t for t in sys_texts)

    # 1b. A plain interface='web' caller (public agents, Quick Ask, channels,
    #     email, tasks...) that did not opt into ui_stream never gets the hint,
    #     even with Phase 2 enabled by default.
    prompts_before = len(captured_prompts)
    await session._run_turn(
        'Build a tip calculator',
        agent,
        interface='web',
        stream=True,
        output=lambda *_a, **_kw: None,
        wsquery={'type': 'generate', 'action': 'chat'},
        save_history=False,
        persist_history=False,
        compact_history=False,
    )
    plain_web_sys = [
        str(m.get('content', ''))
        for m in captured_prompts[prompts_before]
        if isinstance(m, dict) and str(m.get('role', '')).lower() == 'system'
    ]
    assert not any(ui_stream_prompt_note() in t for t in plain_web_sys)
    assert not any('```cognitrix-ui' in t for t in plain_web_sys)

    # 2. SSE events include ui_block_patch (complete=True) and ui_hydrate (ready)
    patches = [e for e in emitted if isinstance(e, dict) and e.get('type') == 'ui_block_patch']
    hydrates = [e for e in emitted if isinstance(e, dict) and e.get('type') == 'ui_hydrate']
    assert patches and patches[-1]['complete'] is True
    assert patches[-1]['block_id'] == 'calc-1'
    assert len(hydrates) == 1
    assert hydrates[0]['node_id'] == 'tc_prev'
    assert hydrates[0]['status'] == 'ready'
    assert hydrates[0]['data']['data'] == {'labels': ['A', 'B'], 'values': [1, 2]}

    # 3. Persisted assistant message includes finalized ui_blocks with hydrated data
    assistant_msgs = [
        m for m in session.chat
        if isinstance(m, dict) and m.get('role') == 'assistant' and m.get('type') == 'text'
    ]
    assert assistant_msgs
    ui_blocks = assistant_msgs[-1].get('ui_blocks')
    assert isinstance(ui_blocks, list) and len(ui_blocks) == 1
    assert ui_blocks[0]['block_id'] == 'calc-1'
    assert ui_blocks[0]['status'] == 'ready'
    # Blocks carry the turn's id (block ids restart per turn): live patches and
    # the persisted entry share it so the client scopes state consistently.
    assert isinstance(patches[-1].get('turn_id'), str) and patches[-1]['turn_id']
    assert ui_blocks[0]['turn_id'] == patches[-1]['turn_id']
    assert 'tc_prev' in ui_blocks[0]['hydrated']

    # 4. Non-web interface ('cli') and incapable model ('ollama') do NOT get prompt hint
    captured_prompts.clear()
    await session._run_turn(
        'Plain reply',
        agent,
        interface='cli',
        stream=False,
        output=lambda *_a, **_kw: None,
        save_history=False,
    )
    cli_sys = [
        str(m.get('content', ''))
        for m in captured_prompts[0]
        if isinstance(m, dict) and str(m.get('role', '')).lower() == 'system'
    ]
    assert not any('```cognitrix-ui' in t for t in cli_sys)

    # 5. Circuit breaker trips after 2 unrecoverable blocks and suppresses hint on next turn
    bad_chunks = [
        '```cognitrix-ui id="b1"\n<script>alert(1)</script>\n```\n',
        '```cognitrix-ui id="b2"\n<Stack><Grid></Stack>\n```\n',
    ]

    class _BadLLM(_FakeLLM):
        async def __call__(self, prompt, stream=False, tools=None):
            captured_prompts.append(prompt)

            async def _gen():
                resp = LLMResponse()
                for ch in bad_chunks:
                    resp.add_chunk(ch)
                    yield resp

            return _gen()

    agent.llm = _BadLLM()
    emitted.clear()
    await session._run_turn(
        'Try again',
        agent,
        interface='web',
        ui_stream=True,
        stream=True,
        output=_out,
        wsquery={'type': 'generate', 'action': 'chat'},
        save_history=True,
        persist_history=False,
        compact_history=False,
    )
    assert default_circuit_breaker.is_tripped('sess-p2-1') is True

    # Subsequent turn on the tripped session must NOT receive the Phase 2 prompt hint
    captured_prompts.clear()
    await session._run_turn(
        'Next turn',
        agent,
        interface='web',
        ui_stream=True,
        stream=True,
        output=_out,
        wsquery={'type': 'generate', 'action': 'chat'},
        save_history=False,
    )
    tripped_sys = [
        str(m.get('content', ''))
        for m in captured_prompts[0]
        if isinstance(m, dict) and str(m.get('role', '')).lower() == 'system'
    ]
    assert not any(ui_stream_prompt_note() in t for t in tripped_sys)
    default_circuit_breaker.clear()


def test_ui_stream_processor_shared_used_block_ids_keeps_ids_unique_across_rounds():
    from cognitrix.sessions.runs import ChatRun

    shared_ids: set[str] = set()

    # Round 1: emits one unnamed block and one explicit id="metrics" block
    p1 = UiStreamProcessor(session_id='sess-rounds', min_interval_s=0.0, used_block_ids=shared_ids)
    r1_events = p1.feed(
        '```cognitrix-ui title="Round 1 Unnamed"\n'
        '<Metric label="R1" value="1" />\n'
        '```\n'
        '```cognitrix-ui id="metrics" title="Round 1 Metrics"\n'
        '<Metric label="M1" value="10" />\n'
        '```\n'
    )
    r1_events.extend(p1.finish())

    # Round 2: fresh processor sharing used_block_ids emits another unnamed block and another id="metrics"
    p2 = UiStreamProcessor(session_id='sess-rounds', min_interval_s=0.0, used_block_ids=shared_ids)
    r2_events = p2.feed(
        '```cognitrix-ui title="Round 2 Unnamed"\n'
        '<Metric label="R2" value="2" />\n'
        '```\n'
        '```cognitrix-ui id="metrics" title="Round 2 Metrics"\n'
        '<Metric label="M2" value="20" />\n'
        '```\n'
    )
    r2_events.extend(p2.finish())

    r1_ids = [b['block_id'] for b in p1.ui_blocks]
    r2_ids = [b['block_id'] for b in p2.ui_blocks]
    assert r1_ids == ['ui-block-1', 'metrics']
    assert r2_ids == ['ui-block-2', 'metrics-2']

    # Feeding both rounds' events into one ChatRun must preserve all 4 completed blocks
    # without coalescing/clobbering round 1's blocks.
    run = ChatRun(user_key='u1', agent_id='a1', session_id='sess-rounds')
    for ev in [*r1_events, *r2_events]:
        run.record(ev)

    recorded_patches = [e for e in run.events if e.get('type') == 'ui_block_patch']
    assert [e['block_id'] for e in recorded_patches] == [
        'ui-block-1',
        'metrics',
        'ui-block-2',
        'metrics-2',
    ]
    assert all(e['complete'] is True for e in recorded_patches)


def test_validate_ui_source_defers_unbounded_eof_identifier_prefixes_until_boundary_or_strict():
    # Non-strict incremental scan defers EOF prefixes without a real lexical boundary
    eof_ident = validate_ui_source('const window', strict=False)
    assert eof_ident.ok is True
    assert eof_ident.security_violation is False

    eof_dom = validate_ui_source('const innerHTML', strict=False)
    assert eof_dom.ok is True
    assert eof_dom.security_violation is False

    eof_style = validate_ui_source('<Metric style', strict=False)
    assert eof_style.ok is True
    assert eof_style.security_violation is False

    for partial_escape in ('const window\\', 'const window\\u', 'const window\\u00', 'const window\\u{53'):
        res = validate_ui_source(partial_escape, strict=False)
        assert res.ok is True, f'Expected deferral for {partial_escape!r}, got {res.errors}'
        assert res.security_violation is False

    # Real lexical boundaries reject immediately even in strict=False
    for bounded in ('const window.', 'const window ', 'const innerHTML ', '<Metric style='):
        res = validate_ui_source(bounded, strict=False)
        assert res.ok is False, f'Expected rejection for {bounded!r}'
        assert res.security_violation is True

    # Strict validation rejects EOF forbidden identifiers/props unconditionally
    for strict_bad in ('const window', 'const innerHTML', '<Metric style'):
        res = validate_ui_source(strict_bad, strict=True)
        assert res.ok is False, f'Expected strict rejection for {strict_bad!r}'
        assert res.security_violation is True


def test_ui_stream_processor_defers_split_identifier_prefixes_and_still_rejects_confirmed_violations():
    # 1. Exact Codex chunked repro: `const window` + `Size = 10; return <Metric value={windowSize} />;`
    proc = UiStreamProcessor(session_id='sess-codex-repro', min_interval_s=0.0)
    ev1 = proc.feed('```cognitrix-ui id="win-size"\nconst window')
    ev2 = proc.feed('Size = 10; return <Metric value={windowSize} />;\n```\n')
    ev3 = proc.finish()
    all_ev = [*ev1, *ev2, *ev3]
    assert not [e for e in all_ev if e['type'] == 'ui_block_fallback']
    patches = [e for e in all_ev if e['type'] == 'ui_block_patch']
    assert patches and patches[-1]['complete'] is True
    assert proc.unrecoverable_blocks == []
    assert len(proc.ui_blocks) == 1
    assert proc.ui_blocks[0]['status'] == 'ready'
    assert 'windowSize' in proc.ui_blocks[0]['source']

    # 2. Mid-stream JSX expression split after an earlier patch must not emit bare `window` or reject
    proc_mid = UiStreamProcessor(session_id='sess-mid-expr', min_interval_s=0.0)
    mid_ev1 = proc_mid.feed(
        '```cognitrix-ui id="mid-expr"\nconst windowSize = 42;\nreturn <Stack><Metric value={1} />'
    )
    mid_ev2 = proc_mid.feed('{window')
    mid_ev3 = proc_mid.feed('Size}</Stack>\n```\n')
    mid_ev4 = proc_mid.finish()
    # First chunk emits a valid partial patch; second chunk with bare `{window` emits nothing and no fallback
    assert any(e['type'] == 'ui_block_patch' for e in mid_ev1)
    assert mid_ev2 == []
    mid_all = [*mid_ev1, *mid_ev2, *mid_ev3, *mid_ev4]
    assert not [e for e in mid_all if e['type'] == 'ui_block_fallback']
    mid_patches = [e for e in mid_all if e['type'] == 'ui_block_patch']
    assert all('{window}' not in p['source'] for p in mid_patches)
    assert mid_patches[-1]['complete'] is True
    assert '{windowSize}' in mid_patches[-1]['source']
    assert proc_mid.ui_blocks[0]['status'] == 'ready'
    assert proc_mid.unrecoverable_blocks == []

    # 3. Split prefixes for innerHTMLSafe, styleVariant, unicode escape window\u0053ize, and m["__proto___x"]
    split_cases = [
        (
            'inner-html-safe',
            [
                '```cognitrix-ui id="inner-html-safe"\nconst innerHTML',
                'Safe = true; return <Metric value={innerHTMLSafe ? 1 : 0} />;\n```\n',
            ],
        ),
        (
            'style-variant',
            [
                '```cognitrix-ui id="style-variant"\n<Metric style',
                'Variant="compact" value={1} />\n```\n',
            ],
        ),
        (
            'unicode-escape-ident',
            [
                '```cognitrix-ui id="unicode-escape-ident"\nconst window\\u00',
                '53ize = 10; return <Metric value={windowSize} />;\n```\n',
            ],
        ),
        (
            'unicode-brace-escape-ident',
            [
                '```cognitrix-ui id="unicode-brace-escape-ident"\nconst window\\u{',
                '53}ize = 10; return <Metric value={windowSize} />;\n```\n',
            ],
        ),
        (
            'bracket-proto-prefix',
            [
                '```cognitrix-ui id="bracket-proto-prefix"\nconst m = { __proto___x: 7 };\nreturn <Stack><Metric value={1} />{m["__proto__',
                '_x"]}</Stack>\n```\n',
            ],
        ),
    ]
    for block_id, chunks in split_cases:
        p = UiStreamProcessor(session_id=f'sess-{block_id}', min_interval_s=0.0)
        evs: list[dict[str, Any]] = []
        for ch in chunks:
            evs.extend(p.feed(ch))
        evs.extend(p.finish())
        assert not [e for e in evs if e['type'] == 'ui_block_fallback'], f'Unexpected fallback for {block_id}: {evs}'
        assert p.unrecoverable_blocks == [], f'Unexpected unrecoverable block for {block_id}'
        assert len(p.ui_blocks) == 1 and p.ui_blocks[0]['status'] == 'ready', f'Failed ready status for {block_id}'

    # 4a. Confirmed forbidden identifier rejects immediately once a real lexical boundary arrives
    proc_bad_bound = UiStreamProcessor(session_id='sess-bad-bound', min_interval_s=0.0)
    b1 = proc_bad_bound.feed('```cognitrix-ui id="bad-bound"\n<Stack>{window')
    assert b1 == []
    b2 = proc_bad_bound.feed('.location}</Stack>\n```\n')
    fallbacks = [e for e in b2 if e['type'] == 'ui_block_fallback']
    assert len(fallbacks) == 1
    assert 'window' in fallbacks[0]['reason']
    proc_bad_bound.finish()
    assert proc_bad_bound.unrecoverable_blocks == ['bad-bound']
    assert proc_bad_bound.ui_blocks[0]['status'] == 'fallback'

    # 4b. Closing fence right after `const window` rejects cleanly
    proc_bad_fence = UiStreamProcessor(session_id='sess-bad-fence', min_interval_s=0.0)
    f1 = proc_bad_fence.feed('```cognitrix-ui id="bad-fence"\nconst window')
    assert f1 == []
    f2 = proc_bad_fence.feed('\n```\n')
    f_fallbacks = [e for e in f2 if e['type'] == 'ui_block_fallback']
    assert len(f_fallbacks) == 1
    assert 'window' in f_fallbacks[0]['reason']
    proc_bad_fence.finish()
    assert proc_bad_fence.unrecoverable_blocks == ['bad-fence']
    assert proc_bad_fence.ui_blocks[0]['status'] == 'fallback'

    # 4c. Truncated EOF after `<Stack>{window` rejects cleanly on finish()
    proc_bad_eof = UiStreamProcessor(session_id='sess-bad-eof', min_interval_s=0.0)
    e1 = proc_bad_eof.feed('```cognitrix-ui id="bad-eof"\n<Stack>{window')
    assert e1 == []
    e2 = proc_bad_eof.finish()
    e_fallbacks = [e for e in e2 if e['type'] == 'ui_block_fallback']
    assert len(e_fallbacks) == 1
    assert 'window' in e_fallbacks[0]['reason']
    assert proc_bad_eof.unrecoverable_blocks == ['bad-eof']
    assert proc_bad_eof.ui_blocks[0]['status'] == 'fallback'


def test_validator_and_stream_processor_allow_valid_js_regex_literals():
    # Exact Codex repro: regex containing forbidden identifier name `window`
    repro = 'const ok = /window/i.test("window"); return <Metric value={ok ? 1 : 0} />;'
    res = validate_ui_source(repro, strict=True)
    assert res.ok is True, res.errors
    assert res.security_violation is False

    # Same repro streamed through UiStreamProcessor
    proc = UiStreamProcessor(session_id='sess-regex-repro', min_interval_s=0.0)
    evs = proc.feed(f'```cognitrix-ui id="regex-ok"\n{repro}\n```\n')
    evs.extend(proc.finish())
    assert not [e for e in evs if e['type'] == 'ui_block_fallback']
    patches = [e for e in evs if e['type'] == 'ui_block_patch']
    assert patches and patches[-1]['complete'] is True
    assert proc.unrecoverable_blocks == []
    assert proc.ui_blocks[0]['status'] == 'ready'

    # Valid URL regex with character class containing `/`, escaped `\]`, and nested `[`
    for valid_src in (
        'const re = /https?:\\/\\/[a-z/]+/i; return <Metric value={re.test("https://a") ? 1 : 0} />;',
        'const re = /[[]/; const re2 = /[\\]]/; return <Metric value={re.test("[") && re2.test("]") ? 1 : 0} />;',
        'if (ok) /window/.test(s); return <Metric value={1} />;',
        'if (ok) { x = 1; } /window/.test(s); return <Metric value={1} />;',
        'const x = a / /window/.source.length; return <Metric value={x} />;',
    ):
        vres = validate_ui_source(valid_src, strict=True)
        assert vres.ok is True, f'Expected valid regex source to pass: {valid_src!r} -> {vres.errors}'

    # Mid-stream split regex succeeds through UiStreamProcessor
    proc_split = UiStreamProcessor(session_id='sess-regex-split', min_interval_s=0.0)
    s1 = proc_split.feed('```cognitrix-ui id="regex-split"\nconst re = /win')
    s2 = proc_split.feed('dow/i; return <Metric value={1} />;\n```\n')
    s3 = proc_split.finish()
    all_split = [*s1, *s2, *s3]
    assert not [e for e in all_split if e['type'] == 'ui_block_fallback']
    split_patches = [e for e in all_split if e['type'] == 'ui_block_patch']
    assert split_patches and split_patches[-1]['complete'] is True
    assert proc_split.unrecoverable_blocks == []
    assert proc_split.ui_blocks[0]['status'] == 'ready'


def test_auto_close_jsx_handles_regex_literals_without_corrupting_comments_or_delimiters():
    # URL regex containing `//` must not swallow subsequent JSX as a line comment
    url_src = 'const re = /https?:\\/\\//; return <Stack><Metric value={1} />'
    closed_url = auto_close_jsx(url_src)
    assert closed_url == 'const re = /https?:\\/\\//; return <Stack><Metric value={1} /></Stack>'
    assert validate_ui_source(closed_url, strict=True).ok is True

    # Regex containing `[(<]` must not emit fake `)` / `]` / closing tags
    delim_src = 'const re = /[(<]/; return <Stack><Metric value={1} />'
    closed_delim = auto_close_jsx(delim_src)
    assert closed_delim == 'const re = /[(<]/; return <Stack><Metric value={1} /></Stack>'
    assert validate_ui_source(closed_delim, strict=True).ok is True

    # Character class containing `/*` must not open a block comment
    cls_src = 'const re = /a[/*]b/; return <Stack><Metric value={1} />'
    closed_cls = auto_close_jsx(cls_src)
    assert closed_cls == 'const re = /a[/*]b/; return <Stack><Metric value={1} /></Stack>'
    assert validate_ui_source(closed_cls, strict=True).ok is True

    # URL regex inside a JSX attribute expression `{...}` must not swallow the closing tag
    attr_src = '<Stack><Metric value={/https?:\\/\\//.test("https://a") ? 1 : 0} />'
    closed_attr = auto_close_jsx(attr_src)
    assert closed_attr == '<Stack><Metric value={/https?:\\/\\//.test("https://a") ? 1 : 0} /></Stack>'
    assert validate_ui_source(closed_attr, strict=True).ok is True

    # Unclosed regex at EOF closes safely without emitting `//`
    assert auto_close_jsx('const re = /') == 'const re = /(?:)/'
    assert auto_close_jsx('const re = /\\') == 'const re = /(?:)/'
    assert auto_close_jsx('const re = /[a-z') == 'const re = /[a-z]/'
    assert auto_close_jsx('const re = /win') == 'const re = /win/'
    assert auto_close_jsx('<Stack>{/win') == '<Stack>{/win/}</Stack>'


def test_ui_stream_processor_tags_patches_fallbacks_and_persisted_blocks_with_turn_id():
    proc = UiStreamProcessor(session_id='sess-turn', min_interval_s=0.0, turn_id='tabc123')
    events = proc.feed(
        '```cognitrix-ui\n'
        '<Metric label="A" value="1" />\n'
        '```\n'
        '```cognitrix-ui\n'
        '<script>alert(1)</script>\n'
        '```\n'
    )
    events.extend(proc.finish())
    ui_events = [e for e in events if e.get('type') in ('ui_block_patch', 'ui_block_fallback')]
    assert ui_events
    assert {e['type'] for e in ui_events} == {'ui_block_patch', 'ui_block_fallback'}
    assert all(e.get('turn_id') == 'tabc123' for e in ui_events)
    assert [b['block_id'] for b in proc.ui_blocks] == ['ui-block-1', 'ui-block-2']
    assert all(b.get('turn_id') == 'tabc123' for b in proc.ui_blocks)

    # Without a turn id the wire format is unchanged.
    plain = UiStreamProcessor(session_id='sess-turn', min_interval_s=0.0)
    plain_events = plain.feed('```cognitrix-ui\n<Metric label="B" value="2" />\n```\n')
    plain_events.extend(plain.finish())
    assert all('turn_id' not in e for e in plain_events)
    assert all('turn_id' not in b for b in plain.ui_blocks)


@pytest.mark.asyncio
async def test_team_chat_run_turn_enables_ui_stream(monkeypatch):
    from types import SimpleNamespace
    from cognitrix.api.routes import team_chat
    from cognitrix.teams import group_chat

    captured_kwargs: dict[str, Any] = {}

    class _FakeScratch:
        chat: list[dict[str, Any]] = []

        async def __call__(self, trigger, agent, **kwargs):
            captured_kwargs.update(kwargs)

    class _FakeRun:
        failed = False
        recorded: list[dict[str, Any]] = []
        finished: dict[str, Any] | None = None

        def record(self, payload):
            self.recorded.append(payload)

        def finish(self, terminal):
            self.finished = terminal

    async def _fake_run_group_turn(session, team, members, message, *, emit, run_agent):
        await run_agent(members[0], _FakeScratch(), message, emit)

    monkeypatch.setattr(group_chat, 'run_group_turn', _fake_run_group_turn)

    session = SimpleNamespace(id='tc-ui-1', user_id='user-1', chat=[])
    team = SimpleNamespace(id='team-1', name='Launch crew')
    member = SimpleNamespace(id='agent-1', name='Writer')
    run = _FakeRun()

    await team_chat._run_turn(
        session,
        team,
        [member],
        'Build a chart',
        run=run,
        run_key='user-1',
        effort=None,
    )

    assert captured_kwargs.get('interface') == 'web'
    assert captured_kwargs.get('ui_stream') is True
