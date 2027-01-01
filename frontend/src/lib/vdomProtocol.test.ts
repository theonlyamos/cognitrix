import { describe, expect, it } from 'vitest';
import {
  ALLOWED_UI_PRIMITIVES,
  EVENT_CPU_MS,
  FORBIDDEN_PROPS,
  MAX_DEPTH,
  MAX_TEXT_BYTES,
  MAX_VNODES,
  MOUNT_CPU_MS,
  RPC_WATCHDOG_MS,
  UPDATE_CPU_MS,
  WORKER_MEMORY_LIMIT_BYTES,
  WORKER_STACK_SIZE_BYTES,
  applyVdomPatch,
  clonePrototypeFreeRecord,
  diffVNodes,
  isSafeUiLinkUrl,
  isSafeUiMediaUrl,
  validateUiIntents,
  validateVNodeTree,
  type VElementNode,
  type VNode,
} from './vdomProtocol';

function plainify<T>(val: T): T {
  return JSON.parse(JSON.stringify(val)) as T;
}

describe('vdomProtocol constants and allowlist', () => {
  it('exports the exact canonical primitives and resource limits', () => {
    expect(ALLOWED_UI_PRIMITIVES).toEqual([
      'Stack',
      'Grid',
      'Tabs',
      'Metric',
      'Chart',
      'Table',
      'Diff',
      'Code',
      'Callout',
      'Progress',
      'Slider',
      'Toggle',
      'Select',
      'Input',
      'ActionBar',
      'Embed',
      'ArtifactImage',
      'FilePreview',
    ]);
    expect(MAX_VNODES).toBe(300);
    expect(MAX_DEPTH).toBe(12);
    expect(MAX_TEXT_BYTES).toBe(64_000);
    expect(WORKER_MEMORY_LIMIT_BYTES).toBe(16 * 1024 * 1024);
    expect(WORKER_STACK_SIZE_BYTES).toBe(512 * 1024);
    expect(MOUNT_CPU_MS).toBe(150);
    expect(EVENT_CPU_MS).toBe(50);
    expect(UPDATE_CPU_MS).toBe(40);
    expect(RPC_WATCHDOG_MS).toBe(500);
    for (const prop of [
      'style',
      'className',
      'class',
      'dangerouslySetInnerHTML',
      'innerHTML',
      'outerHTML',
      'id',
      'name',
      'form',
      'srcDoc',
      'srcdoc',
      '__proto__',
      'constructor',
      'prototype',
    ]) {
      expect(FORBIDDEN_PROPS.has(prop)).toBe(true);
    }
  });
});

describe('validateVNodeTree', () => {
  it('accepts valid trees with all allowed primitives, fragments, and handlers', () => {
    const raw = {
      kind: 'element',
      tag: 'Stack',
      key: 'root-stack',
      props: { gap: 'md', surface: 'subtle' },
      children: [
        {
          kind: 'element',
          tag: 'Metric',
          props: { label: 'Revenue', value: '$12,400', delta: '+8%' },
          children: [],
        },
        {
          kind: 'fragment',
          key: 'frag-1',
          children: [
            { kind: 'text', text: 'Hello world' },
            {
              kind: 'element',
              tag: 'Slider',
              props: { min: 0, max: 100, value: 42 },
              handlers: { onChange: 'h_0' },
              children: [],
            },
          ],
        },
      ],
    };

    const res = validateVNodeTree(raw);
    expect(res.ok).toBe(true);
    if (!res.ok || !res.tree || res.tree.kind !== 'element') return;

    expect(res.stats.nodeCount).toBe(5);
    expect(res.stats.maxDepth).toBe(3);
    expect(Object.getPrototypeOf(res.tree.props)).toBeNull();
    const frag = res.tree.children[1];
    expect(frag.kind).toBe('fragment');
    if (frag.kind === 'fragment') {
      const slider = frag.children[1] as VElementNode;
      expect(Object.getPrototypeOf(slider.handlers)).toBeNull();
      expect(slider.handlers?.onChange).toBe('h_0');
    }
  });

  it('rejects disallowed tags including raw HTML tags', () => {
    for (const badTag of ['div', 'script', 'iframe', 'img', 'svg', 'CustomEvil']) {
      const res = validateVNodeTree({
        kind: 'element',
        tag: badTag,
        props: {},
        children: [],
      });
      expect(res.ok).toBe(false);
      if (!res.ok) expect(res.code).toBe('DISALLOWED_TAG');
    }
  });

  it('strips all forbidden props, data-* attrs, and inline string on* handlers while cloning prototype-free', () => {
    const poisonedProps = JSON.parse(
      JSON.stringify({
        label: 'Safe',
        style: { color: 'red' },
        className: 'fixed inset-0 z-[99999]',
        class: 'evil',
        dangerouslySetInnerHTML: { __html: '<img src=x onerror=alert(1)>' },
        innerHTML: '<b>bad</b>',
        outerHTML: '<b>bad</b>',
        id: 'document',
        name: 'location',
        form: 'hijack',
        srcDoc: '<script>alert(1)</script>',
        srcdoc: '<script>alert(1)</script>',
        'data-testid': 'clobber',
        'data-secret': 'leak',
        onClick: 'alert(1)',
        onMouseOver: 'alert(2)',
        constructor: 'bad',
        prototype: 'bad',
      }),
    );
    Object.defineProperty(poisonedProps, '__proto__', {
      value: { isAdmin: true },
      enumerable: true,
    });

    const res = validateVNodeTree({
      kind: 'element',
      tag: 'Callout',
      props: poisonedProps,
      handlers: {
        onClick: 'h_0',
        onChange: 'h_g1_0',
        onMalformedEmptyGen: 'h_g_0',
        onMalformedNegGen: 'h_g-1_0',
        badName: 'h_1',
        onHover: 'not-an-id',
      },
      children: [],
    });

    expect(res.ok).toBe(true);
    if (!res.ok || !res.tree || res.tree.kind !== 'element') return;

    expect(Object.getPrototypeOf(res.tree.props)).toBeNull();
    expect(Object.keys(res.tree.props)).toEqual(['label']);
    expect(res.tree.props.label).toBe('Safe');
    expect(res.tree.handlers).toBeDefined();
    expect(Object.keys(res.tree.handlers ?? {})).toEqual(['onClick', 'onChange']);
    expect(res.tree.handlers?.onClick).toBe('h_0');
    expect(res.tree.handlers?.onChange).toBe('h_g1_0');
  });

  it('preserves on-prefixed string fields in nested Table rows while stripping top-level inline on* props case-insensitively', () => {
    const res = validateVNodeTree({
      kind: 'element',
      tag: 'Table',
      props: {
        columns: ['name', 'online', 'onboarding'],
        rows: [{ name: 'alice', online: 'yes', onboarding: 'complete' }],
        onClick: 'alert(1)',
        ONMOUSEOVER: 'alert(2)',
      },
      children: [],
    });

    expect(res.ok).toBe(true);
    if (!res.ok || !res.tree || res.tree.kind !== 'element') return;

    expect('onClick' in res.tree.props).toBe(false);
    expect('ONMOUSEOVER' in res.tree.props).toBe(false);
    const rows = res.tree.props.rows as Array<Record<string, unknown>>;
    expect(rows).toHaveLength(1);
    expect(Object.getPrototypeOf(rows[0])).toBeNull();
    expect(rows[0].name).toBe('alice');
    expect(rows[0].online).toBe('yes');
    expect(rows[0].onboarding).toBe('complete');
  });

  it('preserves top-level and nested on-prefixed string fields in clonePrototypeFreeRecord while stripping prototype-pollution keys', () => {
    const nested: Record<string, unknown> = {
      name: 'alice',
      online: 'yes',
      onboarding: 'step1',
      constructor: 'bad-nested',
      prototype: 'bad-nested',
    };
    Object.defineProperty(nested, '__proto__', {
      value: { pollutedNested: true },
      enumerable: true,
    });

    const input: Record<string, unknown> = {
      'root#0': nested,
      online: 'top',
      constructor: 'bad-top',
      prototype: 'bad-top',
    };
    Object.defineProperty(input, '__proto__', {
      value: { pollutedTop: true },
      enumerable: true,
    });

    const cloned = clonePrototypeFreeRecord(input);
    expect(Object.getPrototypeOf(cloned)).toBeNull();
    expect(cloned.online).toBe('top');
    expect('__proto__' in cloned).toBe(false);
    expect('constructor' in cloned).toBe(false);
    expect('prototype' in cloned).toBe(false);

    const clonedNested = cloned['root#0'] as Record<string, unknown>;
    expect(Object.getPrototypeOf(clonedNested)).toBeNull();
    expect(clonedNested.name).toBe('alice');
    expect(clonedNested.online).toBe('yes');
    expect(clonedNested.onboarding).toBe('step1');
    expect('__proto__' in clonedNested).toBe(false);
    expect('constructor' in clonedNested).toBe(false);
    expect('prototype' in clonedNested).toBe(false);
  });

  it('preserves ordinary url/src/href/poster strings in clonePrototypeFreeRecord and Table rows while sanitizing VNode and intent URL boundaries', () => {
    const nestedState: Record<string, unknown> = {
      url: 'report.csv',
      src: 'draft',
      href: 'local',
      poster: 'alice',
      constructor: 'bad',
      prototype: 'bad',
    };
    Object.defineProperty(nestedState, '__proto__', {
      value: { polluted: true },
      enumerable: true,
    });

    const cloned = clonePrototypeFreeRecord({ 'root#0': nestedState });
    expect(Object.getPrototypeOf(cloned)).toBeNull();
    const restored = cloned['root#0'] as Record<string, unknown>;
    expect(Object.getPrototypeOf(restored)).toBeNull();
    expect(restored.url).toBe('report.csv');
    expect(restored.src).toBe('draft');
    expect(restored.href).toBe('local');
    expect(restored.poster).toBe('alice');
    expect('__proto__' in restored).toBe(false);
    expect('constructor' in restored).toBe(false);
    expect('prototype' in restored).toBe(false);

    const validated = validateVNodeTree({
      kind: 'element',
      tag: 'Stack',
      props: {},
      children: [
        {
          kind: 'element',
          tag: 'Table',
          props: {
            columns: ['name', 'url', 'src', 'href'],
            rows: [{ name: 'Report', url: 'report.csv', src: 'draft', href: 'local' }],
          },
          children: [],
        },
        {
          kind: 'element',
          tag: 'ActionBar',
          props: {
            actions: [
              { label: 'Good', url: 'https://cognitrix.app', downloadUrl: '/api/v1/files/1/download' },
              { label: 'Bad', url: 'javascript:alert(1)', actionUrl: '//evil.tld/x', downloadUrl: 'javascript:void(0)' },
            ],
            buttons: [
              { label: 'Docs', href: 'https://docs.cognitrix.app' },
              { label: 'Evil', href: 'javascript:alert(2)', URL: '//evil.tld/y' },
            ],
          },
          children: [],
        },
        {
          kind: 'element',
          tag: 'FilePreview',
          props: {
            url: '/api/v1/files/f1/content',
            downloadUrl: 'https://evil.tld/exfil',
            previewUrl: 'https://evil.tld/thumb.png',
          },
          children: [],
        },
      ],
    });

    expect(validated.ok).toBe(true);
    if (!validated.ok || !validated.tree || validated.tree.kind !== 'element') return;

    const table = validated.tree.children[0] as VElementNode;
    const rows = table.props.rows as Array<Record<string, unknown>>;
    expect(Object.getPrototypeOf(rows[0])).toBeNull();
    expect(rows[0].name).toBe('Report');
    expect(rows[0].url).toBe('report.csv');
    expect(rows[0].src).toBe('draft');
    expect(rows[0].href).toBe('local');

    const actionBar = validated.tree.children[1] as VElementNode;
    const actions = actionBar.props.actions as Array<Record<string, unknown>>;
    expect(actions[0].url).toBe('https://cognitrix.app');
    expect(actions[0].downloadUrl).toBe('/api/v1/files/1/download');
    expect(actions[1].url).toBeUndefined();
    expect(actions[1].actionUrl).toBeUndefined();
    expect(actions[1].downloadUrl).toBeUndefined();
    const buttons = actionBar.props.buttons as Array<Record<string, unknown>>;
    expect(buttons[0].href).toBe('https://docs.cognitrix.app');
    expect(buttons[1].href).toBeUndefined();
    expect(buttons[1].URL).toBeUndefined();

    const filePreview = validated.tree.children[2] as VElementNode;
    expect(filePreview.props.url).toBe('/api/v1/files/f1/content');
    expect(filePreview.props.downloadUrl).toBeUndefined();
    expect(filePreview.props.previewUrl).toBeUndefined();

    const intents = validateUiIntents([
      {
        kind: 'download',
        payload: {
          url: '/api/v1/files/f1/download',
          downloadUrl: 'javascript:alert(1)',
          ACTIONURL: '//evil.tld/pwn',
          HREF: 'data:text/html,evil',
          filename: 'report.csv',
        },
      },
    ]);
    expect(intents).toHaveLength(1);
    expect(intents[0].payload.url).toBe('/api/v1/files/f1/download');
    expect(intents[0].payload.downloadUrl).toBeUndefined();
    expect(intents[0].payload.ACTIONURL).toBeUndefined();
    expect(intents[0].payload.HREF).toBeUndefined();
    expect(intents[0].payload.filename).toBe('report.csv');
  });

  it('validates single-VNode and array-VNode Tabs tab.content via walk() enforcing props, URLs, tags, and tree budgets', () => {
    const validRes = validateVNodeTree({
      kind: 'element',
      tag: 'Tabs',
      props: {
        tabs: [
          'SimpleStringTab',
          {
            id: 'one',
            label: 'One',
            content: {
              kind: 'element',
              tag: 'ActionBar',
              props: {
                style: { color: 'red' },
                actions: [
                  { label: 'Good', url: 'https://cognitrix.app' },
                  { label: 'Bad', url: 'javascript:alert(1)' },
                ],
              },
              handlers: { onAction0: 'h_0', invalidName: 'h_1' },
              children: [],
            },
          },
          {
            id: 'two',
            label: 'Two',
            content: [
              {
                kind: 'element',
                tag: 'Metric',
                key: 'm1',
                props: { label: 'Score', value: 99, style: { background: 'red' } },
                children: [],
              },
              {
                kind: 'element',
                tag: 'ArtifactImage',
                key: 'img1',
                props: { id: 'a-tab', src: 'https://evil.tld/exfil.png' },
                children: [],
              },
            ],
          },
          {
            id: 'forged',
            label: 'Forged',
            content: { notAVNode: true },
          },
        ],
      },
      children: [],
    });

    expect(validRes.ok).toBe(true);
    if (!validRes.ok || !validRes.tree || validRes.tree.kind !== 'element') return;

    const tabs = validRes.tree.props.tabs as Array<unknown>;
    expect(tabs[0]).toBe('SimpleStringTab');

    const tabOne = tabs[1] as Record<string, unknown>;
    const actionBar = tabOne.content as VElementNode;
    expect(actionBar.kind).toBe('element');
    expect(actionBar.tag).toBe('ActionBar');
    expect('style' in actionBar.props).toBe(false);
    const actions = actionBar.props.actions as Array<Record<string, unknown>>;
    expect(actions[0].url).toBe('https://cognitrix.app');
    expect(actions[1].url).toBeUndefined();
    expect(Object.keys(actionBar.handlers ?? {})).toEqual(['onAction0']);
    expect(actionBar.handlers?.onAction0).toBe('h_0');

    const tabTwo = tabs[2] as Record<string, unknown>;
    const contentArr = tabTwo.content as VElementNode[];
    expect(contentArr).toHaveLength(2);
    expect('style' in contentArr[0].props).toBe(false);
    expect(contentArr[0].props.value).toBe(99);
    expect(contentArr[1].props.nodeId).toBe('a-tab');
    expect('id' in contentArr[1].props).toBe(false);
    expect(contentArr[1].props.src).toBeUndefined();

    const forgedTab = tabs[3] as Record<string, unknown>;
    expect(forgedTab.content).toBeUndefined();

    // Rejects disallowed tags inside tab.content
    const badTagRes = validateVNodeTree({
      kind: 'element',
      tag: 'Tabs',
      props: {
        tabs: [
          {
            id: 'evil',
            label: 'Evil',
            content: { kind: 'element', tag: 'script', props: {}, children: [] },
          },
        ],
      },
      children: [],
    });
    expect(badTagRes.ok).toBe(false);
    if (!badTagRes.ok) expect(badTagRes.code).toBe('DISALLOWED_TAG');

    // Enforces MAX_VNODES inside tab.content
    const manyTabNodes = Array.from({ length: MAX_VNODES }, (_, i) => ({
      kind: 'element',
      tag: 'Metric',
      props: { label: `M${i}`, value: i },
      children: [],
    }));
    const overflowNodesRes = validateVNodeTree({
      kind: 'element',
      tag: 'Tabs',
      props: {
        tabs: [{ id: 'many', label: 'Many', content: manyTabNodes }],
      },
      children: [],
    });
    expect(overflowNodesRes.ok).toBe(false);
    if (!overflowNodesRes.ok) expect(overflowNodesRes.code).toBe('MAX_VNODES_EXCEEDED');

    // Enforces MAX_DEPTH inside tab.content
    let deepNode: Record<string, unknown> = { kind: 'text', text: 'deep' };
    for (let i = 0; i < MAX_DEPTH - 1; i += 1) {
      deepNode = { kind: 'element', tag: 'Stack', props: {}, children: [deepNode] };
    }
    const overflowDepthRes = validateVNodeTree({
      kind: 'element',
      tag: 'Tabs',
      props: {
        tabs: [{ id: 'deep', label: 'Deep', content: deepNode }],
      },
      children: [],
    });
    expect(overflowDepthRes.ok).toBe(false);
    if (!overflowDepthRes.ok) expect(overflowDepthRes.code).toBe('MAX_DEPTH_EXCEEDED');
  });

  it('enforces URL safety on links and media primitives', () => {
    expect(isSafeUiLinkUrl('https://example.com/docs')).toBe(true);
    expect(isSafeUiLinkUrl('/sessions/123')).toBe(true);
    expect(isSafeUiLinkUrl('//evil.tld/steal')).toBe(false);
    expect(isSafeUiLinkUrl('/\\evil.tld')).toBe(false);
    expect(isSafeUiLinkUrl('javascript:alert(1)')).toBe(false);
    expect(isSafeUiLinkUrl('data:text/html,<script>alert(1)</script>')).toBe(false);

    expect(isSafeUiMediaUrl('data:image/png;base64,iVBORw0KGgo=')).toBe(true);
    expect(isSafeUiMediaUrl('/api/v1/artifacts/abc/raw')).toBe(true);
    expect(isSafeUiMediaUrl('/api/v1/files/xyz/content')).toBe(true);
    expect(isSafeUiMediaUrl('https://evil.tld/pixel.png?k=SECRET')).toBe(false);
    expect(isSafeUiMediaUrl('/api/v1/files/../../etc/passwd')).toBe(false);
    expect(isSafeUiMediaUrl('data:image/svg+xml;base64,PHN2Zz4=')).toBe(false);

    const res = validateVNodeTree({
      kind: 'element',
      tag: 'Stack',
      props: {},
      children: [
        {
          kind: 'element',
          tag: 'ActionBar',
          props: {
            actions: [
              { label: 'Good', url: 'https://cognitrix.app' },
              { label: 'Bad', url: 'javascript:alert(1)' },
              { label: 'ProtoRel', url: '//evil.tld' },
            ],
          },
          children: [],
        },
        {
          kind: 'element',
          tag: 'ArtifactImage',
          props: {
            alt: 'Chart',
            src: 'https://evil.tld/exfil?token=SECRET',
            url: '/api/v1/artifacts/a1/image',
          },
          children: [],
        },
      ],
    });

    expect(res.ok).toBe(true);
    if (!res.ok || !res.tree || res.tree.kind !== 'element') return;
    const actionBar = res.tree.children[0] as VElementNode;
    const actions = actionBar.props.actions as Array<Record<string, unknown>>;
    expect(actions[0].url).toBe('https://cognitrix.app');
    expect(actions[1].url).toBeUndefined();
    expect(actions[2].url).toBeUndefined();

    const img = res.tree.children[1] as VElementNode;
    expect(img.props.src).toBeUndefined();
    expect(img.props.url).toBe('/api/v1/artifacts/a1/image');
  });

  it('normalizes id -> nodeId ONLY for ArtifactImage and FilePreview while stripping id on all primitives', () => {
    const res = validateVNodeTree({
      kind: 'element',
      tag: 'Stack',
      props: { id: 'bad', gap: 'md' },
      children: [
        {
          kind: 'element',
          tag: 'ArtifactImage',
          props: { id: 'a1', alt: 'Diagram' },
          children: [],
        },
        {
          kind: 'element',
          tag: 'FilePreview',
          props: { id: '  f1  ' },
          children: [],
        },
        {
          kind: 'element',
          tag: 'ArtifactImage',
          props: { id: 'fallback-ignored', artifactId: 'art-42' },
          children: [],
        },
        {
          kind: 'element',
          tag: 'FilePreview',
          props: { id: 'fallback-ignored', fileId: 'file-7' },
          children: [],
        },
        {
          kind: 'element',
          tag: 'ArtifactImage',
          props: { id: 'fallback-ignored', nodeId: 'explicit-n1' },
          children: [],
        },
        {
          kind: 'element',
          tag: 'ArtifactImage',
          props: { id: '   ' },
          children: [],
        },
      ],
    });

    expect(res.ok).toBe(true);
    if (!res.ok || !res.tree || res.tree.kind !== 'element') return;

    // <Stack id="bad" /> -> id stripped with no nodeId
    expect(res.tree.props.id).toBeUndefined();
    expect('id' in res.tree.props).toBe(false);
    expect(res.tree.props.nodeId).toBeUndefined();
    expect(res.tree.props.gap).toBe('md');

    // <ArtifactImage id="a1" /> -> props.nodeId === 'a1' with no props.id
    const img1 = res.tree.children[0] as VElementNode;
    expect(img1.props.nodeId).toBe('a1');
    expect(img1.props.id).toBeUndefined();
    expect('id' in img1.props).toBe(false);
    expect(img1.props.alt).toBe('Diagram');

    // <FilePreview id="  f1  " /> -> props.nodeId === 'f1' with no props.id
    const file1 = res.tree.children[1] as VElementNode;
    expect(file1.props.nodeId).toBe('f1');
    expect('id' in file1.props).toBe(false);

    // Explicit artifactId / fileId / nodeId preserved and NOT overwritten by id
    const img2 = res.tree.children[2] as VElementNode;
    expect(img2.props.artifactId).toBe('art-42');
    expect(img2.props.nodeId).toBeUndefined();
    expect('id' in img2.props).toBe(false);

    const file2 = res.tree.children[3] as VElementNode;
    expect(file2.props.fileId).toBe('file-7');
    expect(file2.props.nodeId).toBeUndefined();
    expect('id' in file2.props).toBe(false);

    const img3 = res.tree.children[4] as VElementNode;
    expect(img3.props.nodeId).toBe('explicit-n1');
    expect('id' in img3.props).toBe(false);

    // Empty / whitespace-only id is ignored
    const imgBlank = res.tree.children[5] as VElementNode;
    expect(imgBlank.props.nodeId).toBeUndefined();
    expect('id' in imgBlank.props).toBe(false);
  });

  it('enforces MAX_VNODES, MAX_DEPTH, and MAX_TEXT_BYTES caps', () => {
    // Exceed MAX_VNODES (300)
    const manyChildren = Array.from({ length: MAX_VNODES }, (_, i) => ({
      kind: 'element',
      tag: 'Metric',
      props: { label: `M${i}`, value: i },
      children: [],
    }));
    const tooMany = validateVNodeTree({
      kind: 'element',
      tag: 'Stack',
      props: {},
      children: manyChildren,
    });
    expect(tooMany.ok).toBe(false);
    if (!tooMany.ok) expect(tooMany.code).toBe('MAX_VNODES_EXCEEDED');

    // Exceed MAX_DEPTH (12)
    let deep: Record<string, unknown> = { kind: 'text', text: 'leaf' };
    for (let i = 0; i < MAX_DEPTH; i += 1) {
      deep = { kind: 'element', tag: 'Stack', props: {}, children: [deep] };
    }
    const tooDeep = validateVNodeTree(deep);
    expect(tooDeep.ok).toBe(false);
    if (!tooDeep.ok) expect(tooDeep.code).toBe('MAX_DEPTH_EXCEEDED');

    // Exceed MAX_TEXT_BYTES (64_000)
    const tooBig = validateVNodeTree({
      kind: 'element',
      tag: 'Callout',
      props: {},
      children: [{ kind: 'text', text: 'x'.repeat(MAX_TEXT_BYTES + 1) }],
    });
    expect(tooBig.ok).toBe(false);
    if (!tooBig.ok) expect(tooBig.code).toBe('MAX_TEXT_BYTES_EXCEEDED');
  });

  it('validates UI intents and strips unsafe URLs or unknown kinds', () => {
    const intents = validateUiIntents([
      { kind: 'send_action', payload: { action: 'apply', value: 42 } },
      { kind: 'open_stage', payload: { url: 'javascript:alert(1)', title: 'Stage' } },
      { kind: 'exec_shell', payload: { cmd: 'rm -rf /' } },
    ]);
    expect(intents).toHaveLength(2);
    expect(intents[0].kind).toBe('send_action');
    expect(intents[0].payload.value).toBe(42);
    expect(intents[1].kind).toBe('open_stage');
    expect(intents[1].payload.url).toBeUndefined();
    expect(intents[1].payload.title).toBe('Stage');
  });
});

describe('diffVNodes and applyVdomPatch', () => {
  it('computes minimal patches for text, props, handlers, insert, remove, and reorder', () => {
    const prev: VNode = {
      kind: 'element',
      tag: 'Stack',
      props: { gap: 'sm', surface: 'subtle' },
      children: [
        {
          kind: 'element',
          tag: 'Metric',
          key: 'a',
          props: { label: 'Count', value: 1 },
          handlers: { onClick: 'h_0' },
          children: [{ kind: 'text', text: 'One' }],
        },
        {
          kind: 'element',
          tag: 'Metric',
          key: 'b',
          props: { label: 'Total', value: 10 },
          children: [],
        },
      ],
    };

    const next: VNode = {
      kind: 'element',
      tag: 'Stack',
      props: { gap: 'md' },
      children: [
        {
          kind: 'element',
          tag: 'Metric',
          key: 'a',
          props: { label: 'Count', value: 2 },
          handlers: { onClick: 'h_1' },
          children: [{ kind: 'text', text: 'Two' }],
        },
        {
          kind: 'element',
          tag: 'Metric',
          key: 'b',
          props: { label: 'Total', value: 10 },
          children: [],
        },
        {
          kind: 'element',
          tag: 'Callout',
          key: 'c',
          props: { tone: 'info' },
          children: [{ kind: 'text', text: 'Added' }],
        },
      ],
    };

    const ops = diffVNodes(prev, next);
    expect(ops.some((op) => op.op === 'props')).toBe(true);
    expect(ops.some((op) => op.op === 'text')).toBe(true);
    expect(ops.some((op) => op.op === 'insert')).toBe(true);

    const patched = applyVdomPatch(prev, ops);
    expect(plainify(patched)).toEqual(plainify(next));
    // Verify original prev was not mutated
    expect((prev.props as Record<string, unknown>).gap).toBe('sm');
    expect(prev.children).toHaveLength(2);
  });

  it('handles keyed child reorder, child removals, and null root transitions', () => {
    const prev: VNode = {
      kind: 'element',
      tag: 'Stack',
      props: {},
      children: [
        { kind: 'element', tag: 'Metric', key: 'k1', props: { value: 1 }, children: [] },
        { kind: 'element', tag: 'Metric', key: 'k2', props: { value: 2 }, children: [] },
        { kind: 'element', tag: 'Metric', key: 'k3', props: { value: 3 }, children: [] },
      ],
    };
    const reordered: VNode = {
      kind: 'element',
      tag: 'Stack',
      props: {},
      children: [
        { kind: 'element', tag: 'Metric', key: 'k3', props: { value: 3 }, children: [] },
        { kind: 'element', tag: 'Metric', key: 'k1', props: { value: 1 }, children: [] },
      ],
    };

    const reorderOps = diffVNodes(prev, reordered);
    expect(reorderOps.some((o) => o.op === 'children')).toBe(true);
    expect(plainify(applyVdomPatch(prev, reorderOps))).toEqual(plainify(reordered));

    // Shrink without reorder emits `remove` ops
    const shrunk: VNode = {
      kind: 'element',
      tag: 'Stack',
      props: {},
      children: [{ kind: 'element', tag: 'Metric', key: 'k1', props: { value: 1 }, children: [] }],
    };
    const shrinkOps = diffVNodes(prev, shrunk);
    expect(shrinkOps.filter((o) => o.op === 'remove')).toHaveLength(2);
    expect(plainify(applyVdomPatch(prev, shrinkOps))).toEqual(plainify(shrunk));

    // Root null transitions
    const toNull = diffVNodes(prev, null);
    expect(applyVdomPatch(prev, toNull)).toBeNull();
    const fromNull = diffVNodes(null, prev);
    expect(plainify(applyVdomPatch(null, fromNull))).toEqual(plainify(prev));
  });
});
