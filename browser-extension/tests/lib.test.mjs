import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';

import { errorOf } from '../src/lib/api.js';
import { codeProblem } from '../src/lib/link.js';
import { escapeHtml, renderMarkdown } from '../src/lib/markdown.js';
import { doneText, sendBody, targetOf, webLink } from '../src/lib/send.js';
import { browserName, hostOf, normalizeServer, originPattern, readable } from '../src/lib/server.js';
import { fitSize } from '../src/lib/shot.js';
import { hello, socketUrl } from '../src/lib/socket.js';
import { takeEvents } from '../src/lib/sse.js';
import { linked, powers } from '../src/lib/store.js';

test('a typed server address becomes an origin', () => {
  assert.equal(normalizeServer('cognitrix.example.com'), 'https://cognitrix.example.com');
  assert.equal(normalizeServer(' https://cog.example.com/settings?x=1 '), 'https://cog.example.com');
  assert.equal(normalizeServer('localhost:8000'), 'http://localhost:8000');
  assert.equal(normalizeServer('192.168.1.20:8000'), 'http://192.168.1.20:8000');
  assert.equal(normalizeServer('http://cog.example.com'), 'http://cog.example.com');
  assert.equal(normalizeServer('ftp://cog.example.com'), '');
  assert.equal(normalizeServer('https://me:pw@cog.example.com'), '');
  assert.equal(normalizeServer(''), '');
  assert.equal(originPattern('https://cog.example.com'), 'https://cog.example.com/*');
});

test('pages the browser keeps to itself are not readable', () => {
  assert.equal(readable('https://example.com/a'), true);
  assert.equal(readable('chrome://settings'), false);
  assert.equal(readable('https://chromewebstore.google.com/detail/x'), false);
  assert.equal(readable('file:///C:/notes.txt'), false);
  assert.equal(hostOf('https://example.com:8443/a'), 'example.com:8443');
  assert.equal(hostOf('about:blank'), '');
});

test('the browser names itself', () => {
  assert.equal(browserName({ userAgent: 'Mozilla/5.0 (Windows NT 10.0) Chrome/130 Edg/130' }), 'Edge on Windows');
  assert.equal(browserName({ userAgent: 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15) Chrome/130' }), 'Chrome on macOS');
  assert.equal(browserName({ userAgentData: { brands: [{ brand: 'Brave' }], platform: 'Linux' } }), 'Brave on Linux');
});

test('markdown is escaped before it is rendered', () => {
  assert.equal(escapeHtml('<b>"x"</b>'), '&lt;b&gt;&quot;x&quot;&lt;/b&gt;');
  const html = renderMarkdown('**bold** <script>alert(1)</script> [x](javascript:alert(1)) [ok](https://example.com)');
  assert.ok(html.includes('<strong>bold</strong>'));
  assert.ok(!html.includes('<script>'));
  assert.ok(!/href="javascript:/i.test(html));
  assert.ok(html.includes('href="https://example.com"'));
  assert.ok(renderMarkdown('```\n<img onerror=x>\n```').includes('&lt;img'));
  assert.ok(renderMarkdown('- one\n- two').includes('<li>one</li>'));
});

test('streamed events are split when whole', () => {
  const first = takeEvents('event: chunk\ndata: {"content":"Hi"}\n\nevent: chu');
  assert.deepEqual(first.events, [{ event: 'chunk', data: '{"content":"Hi"}' }]);
  assert.equal(first.rest, 'event: chu');
  const second = takeEvents(`${first.rest}nk\r\ndata: {"content":"!"}\r\n\r\n: ping\n\n`);
  assert.deepEqual(second.events, [{ event: 'chunk', data: '{"content":"!"}' }]);
  assert.equal(second.rest, '');
});

test('server refusals keep their message and code', () => {
  const linkedGone = errorOf(403, { detail: { code: 'not_linked', message: 'Link it again.' } });
  assert.equal(linkedGone.code, 'not_linked');
  assert.equal(linkedGone.message, 'Link it again.');
  assert.equal(errorOf(400, { detail: 'message is required' }).message, 'message is required');
  assert.equal(errorOf(500, null).message, 'The server said no (500).');
  assert.equal(errorOf(422, { detail: [{ msg: 'bad' }] }).status, 422);
});

test('send bodies name the right target', () => {
  const page = { url: 'https://example.com', title: 'Example', text: 'Hello', selection: '' };
  assert.deepEqual(sendBody({ kind: 'agent', page, note: ' read ', agentId: 'a1' }).body,
    { kind: 'agent', page, note: 'read', agent_id: 'a1' });
  assert.equal(sendBody({ kind: 'agent', page }).error, 'Pick an agent.');
  assert.deepEqual(sendBody({ kind: 'chat', page, targetId: 'c1', chats: [{ id: 'c1', agent_id: 'a9' }] }).body,
    { kind: 'chat', page, note: '', agent_id: 'a9', session_id: 'c1' });
  assert.equal(sendBody({ kind: 'chat', page, targetId: 'nope', chats: [] }).error, 'Pick a chat.');
  assert.equal(sendBody({ kind: 'project', page, agentId: 'a1', targetId: 'p1' }).body.project_id, 'p1');
  assert.equal(sendBody({ kind: 'knowledge', page, targetId: 'k1' }).body.collection_id, 'k1');
  assert.ok(sendBody({ kind: 'knowledge', page: { url: 'chrome://x' }, targetId: 'k1' }).error);
  assert.equal(sendBody({ kind: 'task', page, agentId: 'a1' }).body.kind, 'task');
  assert.equal(targetOf('agent'), null);
  assert.equal(targetOf('knowledge').list, 'collections');
});

test('results link back into the web app', () => {
  assert.equal(webLink('https://cog.example.com', { session_id: 'c 1' }), 'https://cog.example.com/home?chat=c%201');
  assert.equal(webLink('https://cog.example.com', { task_id: 't1', run_id: 'r' }), 'https://cog.example.com/tasks/t1');
  assert.equal(webLink('https://cog.example.com', { kind: 'knowledge' }), 'https://cog.example.com/knowledge');
  assert.equal(webLink('', { session_id: 'c1' }), '');
  assert.equal(doneText('task'), 'Task started.');
});

test('the connection says what this browser shares', () => {
  assert.equal(socketUrl('https://cog.example.com'), 'wss://cog.example.com/api/v1/computer/devices/connect');
  assert.equal(socketUrl('http://localhost:8000'), 'ws://localhost:8000/api/v1/computer/devices/connect');
  const config = { deviceToken: 'cgxd_x', page: true, paused: true, name: 'Chrome on Linux', server: 'https://c' };
  assert.deepEqual(hello(config, '0.1.0'), { type: 'hello', token: 'cgxd_x', powers: ['page'], paused: true,
    folders: [], version: '0.1.0', platform: 'Chrome on Linux' });
  assert.deepEqual(powers({ page: false }), []);
  assert.equal(linked(config), true);
  assert.equal(linked({ server: 'https://c', deviceToken: '' }), false);
});

test('a page picture is shrunk to fit and never enlarged', () => {
  assert.deepEqual(fitSize(1920, 1080), { width: 640, height: 360 });
  assert.deepEqual(fitSize(1000, 4000), { width: 200, height: 800 });
  assert.deepEqual(fitSize(320, 200), { width: 320, height: 200 });
  assert.deepEqual(fitSize(0, 0), { width: 1, height: 1 });
});

test('one-click linking explains what went wrong', () => {
  assert.equal(codeProblem({ code: 'ABCD-1234' }), '');
  assert.match(codeProblem({ error: 'signed_out' }), /Sign in/);
  assert.equal(codeProblem({ error: 'refused', message: 'Too new.' }), 'Too new.');
  assert.match(codeProblem(null), /type a code/);
});

test('the manifest asks for no site access up front and never for acting', () => {
  const manifest = JSON.parse(readFileSync(new URL('../manifest.json', import.meta.url), 'utf8'));
  assert.equal(manifest.manifest_version, 3);
  assert.equal(manifest.host_permissions, undefined);
  for (const forbidden of ['debugger', 'tabs', 'history', 'cookies', 'webRequest', '<all_urls>']) {
    assert.ok(!manifest.permissions.includes(forbidden), forbidden);
  }
  assert.equal(manifest.content_scripts, undefined);
});
