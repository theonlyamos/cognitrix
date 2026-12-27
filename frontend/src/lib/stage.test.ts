import { describe, expect, it } from 'vitest';
import {
  SETTINGS_SECTIONS,
  STAGE_KINDS,
  normalizeSettingsSection,
  normalizeStageTarget,
  parseStageFromSearch,
  routeToStageTarget,
  serializeStageToQuery,
  stageTargetKey,
  stageTargetLabel,
  stageTargetToCanonicalRoute,
  type StageTarget,
} from '@/lib/stage';

describe('stage constants', () => {
  it('exposes the canonical 16 StageKind values and 17 SettingsSectionId values', () => {
    expect(STAGE_KINDS).toHaveLength(16);
    expect(STAGE_KINDS).toContain('interactive');
    expect(SETTINGS_SECTIONS).toHaveLength(17);
  });
});

describe('normalizeSettingsSection', () => {
  it('normalizes all documented settings aliases and anchors', () => {
    expect(normalizeSettingsSection('proactivity')).toEqual({ section: 'assistant' });
    expect(normalizeSettingsSection('quiet-hours')).toEqual({ section: 'assistant' });
    expect(normalizeSettingsSection('brief')).toEqual({ section: 'assistant' });
    expect(normalizeSettingsSection('skills')).toEqual({ section: 'memory', anchor: 'skills' });
    expect(normalizeSettingsSection('audit')).toEqual({ section: 'people', anchor: 'activity' });
    expect(normalizeSettingsSection('swarms')).toEqual({ section: 'usage', anchor: 'helpers' });
    expect(normalizeSettingsSection('chat-apps')).toEqual({ section: 'apps', anchor: 'chat-apps' });
    expect(normalizeSettingsSection('email')).toEqual({ section: 'apps', anchor: 'agent-email' });
    expect(normalizeSettingsSection('sign-ins')).toEqual({ section: 'account', anchor: 'devices' });
    expect(normalizeSettingsSection('access')).toEqual({ section: 'computers' });
  });

  it('preserves explicit rawAnchor over alias defaults and falls back unknown sections to account', () => {
    expect(normalizeSettingsSection('skills', 'custom-anchor')).toEqual({
      section: 'memory',
      anchor: 'custom-anchor',
    });
    expect(normalizeSettingsSection('skills', '#explicit')).toEqual({
      section: 'memory',
      anchor: 'explicit',
    });
    expect(normalizeSettingsSection('not-a-section')).toEqual({ section: 'account' });
    expect(normalizeSettingsSection('not-a-section', 'devices')).toEqual({
      section: 'account',
      anchor: 'devices',
    });
    expect(normalizeSettingsSection('memory#skills')).toEqual({
      section: 'memory',
      anchor: 'skills',
    });
  });
});

describe('normalizeStageTarget', () => {
  it('rejects non-objects, unknown kinds, missing required IDs, and bad IDs', () => {
    expect(normalizeStageTarget(null)).toBeNull();
    expect(normalizeStageTarget('settings')).toBeNull();
    expect(normalizeStageTarget({ kind: 'unknown' })).toBeNull();
    expect(normalizeStageTarget({ kind: 'artifact' })).toBeNull();
    expect(normalizeStageTarget({ kind: 'artifact', id: '   ' })).toBeNull();
    expect(normalizeStageTarget({ kind: 'artifact', id: '../escape' })).toBeNull();
    expect(normalizeStageTarget({ kind: 'hosted_app', source: 'mcp_view' })).toBeNull();
    expect(normalizeStageTarget({ kind: 'hosted_app', id: 'bad/id' })).toBeNull();
    expect(normalizeStageTarget({ kind: 'hosted_app' })).toEqual({ kind: 'hosted_app' });
    expect(normalizeStageTarget({ kind: 'hosted_app', tab: 'pages' })).toEqual({
      kind: 'hosted_app',
      tab: 'pages',
    });
    expect(normalizeStageTarget({ kind: 'hosted_app', tab: 'media' })).toEqual({
      kind: 'hosted_app',
      tab: 'media',
    });
    expect(normalizeStageTarget({ kind: 'hosted_app', tab: 'images' })).toEqual({
      kind: 'hosted_app',
      tab: 'media',
    });
    expect(normalizeStageTarget({ kind: 'hosted_app', tab: 'all' })).toEqual({ kind: 'hosted_app' });
  });

  it('normalizes valid targets across kinds, settings aliases, and files default mode', () => {
    expect(
      normalizeStageTarget({ kind: 'artifact', id: 'art-1', threadId: 't-1', version: 2, label: 'Spec' }),
    ).toEqual({ kind: 'artifact', id: 'art-1', threadId: 't-1', version: 2, label: 'Spec' });

    expect(
      normalizeStageTarget({ kind: 'hosted_app', id: 'app-1', source: 'mcp_view', at: '/view' }),
    ).toEqual({ kind: 'hosted_app', id: 'app-1', source: 'mcp_view', at: '/view' });

    expect(
      normalizeStageTarget({ kind: 'settings', section: 'proactivity', highlightKeys: ['a', '../bad', 'a'] }),
    ).toEqual({ kind: 'settings', section: 'assistant', highlightKeys: ['a'] });

    expect(normalizeStageTarget({ kind: 'files', fileId: 'file-1' })).toEqual({
      kind: 'files',
      mode: 'file',
      fileId: 'file-1',
    });
    expect(normalizeStageTarget({ kind: 'files' })).toEqual({
      kind: 'files',
      mode: 'inspector',
    });
    expect(normalizeStageTarget({ kind: 'files', mode: 'changes', path: 'src/app.ts' })).toEqual({
      kind: 'files',
      mode: 'changes',
      path: 'src/app.ts',
    });
    // Reject path traversal in files.path.
    expect(normalizeStageTarget({ kind: 'files', mode: 'file', path: '../../etc/passwd' })).toEqual({
      kind: 'files',
      mode: 'file',
    });
    // Reject URL schemes (javascript:, vbscript:, data:, https:) and protocol-relative paths in hosted_app.at.
    expect(normalizeStageTarget({ kind: 'hosted_app', id: 'app-1', at: 'javascript:alert(1)' })).toEqual({
      kind: 'hosted_app',
      id: 'app-1',
    });
    expect(normalizeStageTarget({ kind: 'hosted_app', id: 'app-1', at: 'vbscript:msgbox(1)' })).toEqual({
      kind: 'hosted_app',
      id: 'app-1',
    });
    expect(normalizeStageTarget({ kind: 'hosted_app', id: 'app-1', at: 'data:text/html,<script>' })).toEqual({
      kind: 'hosted_app',
      id: 'app-1',
    });
    expect(normalizeStageTarget({ kind: 'hosted_app', id: 'app-1', at: 'https://evil.example/x' })).toEqual({
      kind: 'hosted_app',
      id: 'app-1',
    });
  });
});

describe('stageTargetKey and stageTargetLabel', () => {
  it('produces deterministic dedup keys and sensible labels', () => {
    expect(stageTargetKey({ kind: 'artifact', id: 'a1' })).toBe('artifact:a1');
    expect(stageTargetKey({ kind: 'settings', section: 'models', anchor: 'keys' })).toBe('settings:models');
    expect(stageTargetKey({ kind: 'project', id: 'p1', tab: 'tasks' })).toBe('project:p1');
    expect(stageTargetKey({ kind: 'project', id: 'p1', tab: 'overview' })).toBe('project:p1');
    expect(stageTargetKey({ kind: 'files', mode: 'inspector' })).toBe('files:inspector');
    expect(stageTargetKey({ kind: 'files', mode: 'file', fileId: 'f1' })).toBe('files:file:f1');
    expect(stageTargetKey({ kind: 'computer', desktop: 'desk-1' })).toBe('computer:desktop:desk-1');
    expect(stageTargetKey({ kind: 'computer', deviceId: 'dev-1' })).toBe('computer:device:dev-1');
    expect(stageTargetKey({ kind: 'computer' })).toBe('computer:default');

    expect(stageTargetLabel({ kind: 'settings', section: 'models' })).toBe('Settings · Models & Keys');
    expect(stageTargetLabel({ kind: 'settings', section: 'models', label: 'Custom' })).toBe('Custom');
    expect(stageTargetLabel({ kind: 'files', mode: 'file', path: 'src/lib/stage.ts' })).toBe('stage.ts');
    expect(stageTargetLabel({ kind: 'files', mode: 'inspector' })).toBe('Inspector');
    expect(stageTargetLabel({ kind: 'task', filter: 'scheduled' })).toBe('Scheduled Tasks');
  });
});

describe('stageTargetToCanonicalRoute and routeToStageTarget', () => {
  it('returns null for computer and files, and safe canonical routes for all other kinds', () => {
    expect(stageTargetToCanonicalRoute({ kind: 'computer' })).toBeNull();
    expect(stageTargetToCanonicalRoute({ kind: 'files', mode: 'inspector' })).toBeNull();

    expect(stageTargetToCanonicalRoute({ kind: 'artifact', id: 'a1', threadId: 't1' })).toBe(
      '/artifacts/a1?thread=t1',
    );
    expect(stageTargetToCanonicalRoute({ kind: 'hosted_app', id: 'app1' })).toBe('/apps/app1');
    expect(stageTargetToCanonicalRoute({ kind: 'hosted_app', id: 'view1', source: 'mcp_view' })).toBeNull();
    expect(stageTargetToCanonicalRoute({ kind: 'settings', section: 'memory', anchor: 'skills' })).toBe(
      '/settings/memory#skills',
    );
    expect(stageTargetToCanonicalRoute({ kind: 'task', id: 't1', runId: 'r2' })).toBe('/tasks/t1?run=r2');
    expect(stageTargetToCanonicalRoute({ kind: 'task', filter: 'scheduled' })).toBe('/tasks?show=scheduled');
    expect(stageTargetToCanonicalRoute({ kind: 'swarm', id: 'sw1' })).toBe('/swarms?open=sw1');
    expect(stageTargetToCanonicalRoute({ kind: 'project', id: 'p1', tab: 'pulls' })).toBe('/projects/p1/pulls');
    expect(stageTargetToCanonicalRoute({ kind: 'inbox', tab: 'recent', itemId: 'i1' })).toBe(
      '/inbox?tab=recent&item=i1',
    );
    expect(stageTargetToCanonicalRoute({ kind: 'usage', focus: 'helpers' })).toBe('/settings/usage#helpers');
    expect(stageTargetToCanonicalRoute({ kind: 'connections', subtab: 'channels' })).toBe(
      '/settings/apps#chat-apps',
    );
    expect(stageTargetToCanonicalRoute({ kind: 'agent', id: 'ag1', tab: 'tools' })).toBe('/agents/ag1/tools');
    expect(stageTargetToCanonicalRoute({ kind: 'meeting', id: 'm1' })).toBe('/meetings?open=m1');
    expect(stageTargetToCanonicalRoute({ kind: 'meeting', callId: 'call-9' })).toBe('/meetings?call=call-9');
    expect(stageTargetToCanonicalRoute({ kind: 'board', boardKey: 'project', postId: 'p9' })).toBe(
      '/board?board=project&post=p9',
    );
    expect(stageTargetToCanonicalRoute({ kind: 'arena', id: 'm42' })).toBe('/arena/m42');
  });

  it('maps canonical routes back to StageTarget via routeToStageTarget', () => {
    expect(routeToStageTarget('/artifacts/a1', '?thread=t1')).toEqual({
      kind: 'artifact',
      id: 'a1',
      threadId: 't1',
    });
    expect(routeToStageTarget('/apps')).toEqual({ kind: 'hosted_app' });
    expect(routeToStageTarget('/apps', '?tab=pages')).toEqual({ kind: 'hosted_app', tab: 'pages' });
    expect(routeToStageTarget('/apps', '?tab=media')).toEqual({ kind: 'hosted_app', tab: 'media' });
    expect(routeToStageTarget('/apps', '?tab=images')).toEqual({ kind: 'hosted_app', tab: 'media' });
    expect(routeToStageTarget('/apps/app1')).toEqual({ kind: 'hosted_app', id: 'app1' });
    expect(routeToStageTarget('/apps/new')).toBeNull();
    expect(routeToStageTarget('/settings/skills')).toEqual({
      kind: 'settings',
      section: 'memory',
      anchor: 'skills',
    });
    expect(routeToStageTarget('/settings', '', '#chat-apps')).toEqual({
      kind: 'settings',
      section: 'apps',
      anchor: 'chat-apps',
    });
    expect(routeToStageTarget('/settings/access', '', '#mcp-servers')).toEqual({
      kind: 'settings',
      section: 'apps',
      anchor: 'mcp-servers',
    });
    expect(routeToStageTarget('/projects/p1/tasks')).toEqual({
      kind: 'project',
      id: 'p1',
      tab: 'tasks',
    });
    expect(routeToStageTarget('/automations')).toEqual({ kind: 'task', filter: 'scheduled' });
    expect(routeToStageTarget('/notifications')).toEqual({ kind: 'inbox', tab: 'recent' });
    expect(routeToStageTarget('/inbox?tab=recent&item=i1')).toEqual({
      kind: 'inbox',
      tab: 'recent',
      itemId: 'i1',
    });
    expect(routeToStageTarget('/swarms', '?open=sw1')).toEqual({ kind: 'swarm', id: 'sw1' });
    expect(routeToStageTarget('/agents/ag1/tools')).toEqual({ kind: 'agent', id: 'ag1', tab: 'tools' });
    expect(routeToStageTarget('/meetings', '?open=m1')).toEqual({ kind: 'meeting', id: 'm1' });
    expect(routeToStageTarget('/meetings', '?call=call-9')).toEqual({ kind: 'meeting', callId: 'call-9' });
    expect(routeToStageTarget('/meetings', '?call=../bad')).toBeNull();
    expect(routeToStageTarget('/board', '?board=project&post=p9')).toEqual({
      kind: 'board',
      boardKey: 'project',
      postId: 'p9',
    });
    expect(routeToStageTarget('/arena/m42')).toEqual({ kind: 'arena', id: 'm42' });
    expect(routeToStageTarget('/home')).toBeNull();
    expect(routeToStageTarget('/dashboard')).toBeNull();
  });
});

describe('serializeStageToQuery and parseStageFromSearch', () => {
  it('round-trips representative targets across all 16 kinds', () => {
    const samples: StageTarget[] = [
      { kind: 'artifact', id: 'art-1', threadId: 'th-2' },
      { kind: 'hosted_app', id: 'app-1', source: 'hosted' },
      { kind: 'hosted_app' },
      { kind: 'hosted_app', tab: 'pages' },
      { kind: 'computer', deviceId: 'dev-1' },
      { kind: 'computer', desktop: 'desk-1' },
      { kind: 'computer' },
      { kind: 'settings', section: 'memory', anchor: 'skills' },
      { kind: 'task', id: 't-1', runId: 'r-1' },
      { kind: 'task', filter: 'scheduled' },
      { kind: 'swarm', id: 'sw-1', workerName: 'stage-core' },
      { kind: 'project', id: 'p-1', tab: 'pulls' },
      { kind: 'inbox', tab: 'recent', itemId: 'in-1' },
      { kind: 'usage', focus: 'helpers' },
      { kind: 'connections', subtab: 'channels', connectorId: 'c-1' },
      { kind: 'agent', id: 'ag-1', tab: 'tools' },
      { kind: 'meeting', id: 'm-1' },
      { kind: 'meeting', callId: 'call-9' },
      { kind: 'board', boardKey: 'project', postId: 'bp-1' },
      { kind: 'arena', id: 'ar-1' },
      { kind: 'files', mode: 'file', fileId: 'f-1' },
      { kind: 'files', mode: 'changes' },
      { kind: 'interactive', cardId: 'card-1' },
    ];

    for (const sample of samples) {
      const serialized = serializeStageToQuery(sample);
      const qs = new URLSearchParams();
      qs.set('stage', serialized.stage);
      if (serialized.stage_sub) qs.set('stage_sub', serialized.stage_sub);
      const parsed = parseStageFromSearch(`?${qs.toString()}`);
      expect(parsed.hasParam).toBe(true);
      expect(parsed.malformed).toBe(false);
      expect(parsed.target).toEqual(sample);
    }
  });

  it('distinguishes absent params from malformed params', () => {
    expect(parseStageFromSearch('')).toEqual({ target: null, hasParam: false, malformed: false });
    expect(parseStageFromSearch('?chat=c1')).toEqual({ target: null, hasParam: false, malformed: false });

    expect(parseStageFromSearch('?stage=')).toEqual({ target: null, hasParam: true, malformed: true });
    expect(parseStageFromSearch('?stage=unknown')).toEqual({ target: null, hasParam: true, malformed: true });
    expect(parseStageFromSearch('?stage=artifact')).toEqual({ target: null, hasParam: true, malformed: true });
    expect(parseStageFromSearch('?stage=artifact:')).toEqual({ target: null, hasParam: true, malformed: true });
    expect(parseStageFromSearch('?stage=artifact:../bad')).toEqual({
      target: null,
      hasParam: true,
      malformed: true,
    });
    expect(parseStageFromSearch('?stage_sub=models')).toEqual({
      target: null,
      hasParam: true,
      malformed: true,
    });
    expect(parseStageFromSearch('?stage=project:p1&stage_sub=bogus')).toEqual({
      target: null,
      hasParam: true,
      malformed: true,
    });
    expect(parseStageFromSearch('?stage=hosted_app&stage_sub=bogus')).toEqual({
      target: null,
      hasParam: true,
      malformed: true,
    });
    expect(parseStageFromSearch('?stage=hosted_app&stage_sub=media')).toEqual({
      target: { kind: 'hosted_app', tab: 'media' },
      hasParam: true,
      malformed: false,
    });
    expect(parseStageFromSearch('?stage=hosted_app&stage_sub=images')).toEqual({
      target: { kind: 'hosted_app', tab: 'media' },
      hasParam: true,
      malformed: false,
    });
    expect(parseStageFromSearch('?stage=computer:dev-1')).toEqual({
      target: { kind: 'computer', deviceId: 'dev-1' },
      hasParam: true,
      malformed: false,
    });
    expect(parseStageFromSearch('?stage=computer:desk-1&stage_sub=desktop')).toEqual({
      target: { kind: 'computer', desktop: 'desk-1' },
      hasParam: true,
      malformed: false,
    });
    expect(parseStageFromSearch('?stage=computer:desk-1&stage_sub=bogus')).toEqual({
      target: null,
      hasParam: true,
      malformed: true,
    });
    expect(parseStageFromSearch('?stage=computer&stage_sub=desktop')).toEqual({
      target: null,
      hasParam: true,
      malformed: true,
    });
    expect(parseStageFromSearch('?stage=meeting&stage_sub=../bad')).toEqual({
      target: null,
      hasParam: true,
      malformed: true,
    });
    expect(stageTargetToCanonicalRoute({ kind: 'hosted_app' })).toBe('/apps');
    expect(stageTargetToCanonicalRoute({ kind: 'hosted_app', tab: 'pages' })).toBe('/apps?tab=pages');
    expect(stageTargetToCanonicalRoute({ kind: 'hosted_app', tab: 'media' })).toBe('/apps?tab=media');
  });
});
