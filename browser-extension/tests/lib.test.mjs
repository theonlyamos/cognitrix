import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';

import { agentChats, call, errorOf, renew, unlink } from '../src/lib/api.js';
import { clickNeedsOk, enterNeedsOk, secretField, typeNeedsOk, keyNeedsOk } from '../src/lib/commit.js';
import { isEnter, parseKeys, activates } from '../src/lib/keys.js';
import { codeProblem } from '../src/lib/link.js';
import { escapeHtml, renderMarkdown, withoutThinking } from '../src/lib/markdown.js';
import { doneText, sendBody, targetOf, webLink, whatIsSent } from '../src/lib/send.js';
import { browserName, hostOf, isPlain, normalizeServer, originPattern, readable } from '../src/lib/server.js';
import { chunkPath, fromBase64, privateFields, privateInput, shouldPause, startBody, toBase64, uploadPath } from '../src/lib/screenrec.js';
import { fitSize } from '../src/lib/shot.js';
import { cleanSite, cleanSites, neverAllowed, siteOf, siteOk } from '../src/lib/sites.js';
import { hello, socketUrl, stateOf } from '../src/lib/socket.js';
import { takeEvents } from '../src/lib/sse.js';
import { forgetLink, linked, load, powers, takeIntent } from '../src/lib/store.js';

test('a typed server address becomes an origin', () => {
  assert.equal(normalizeServer('cognitrix.example.com'), 'https://cognitrix.example.com');
  assert.equal(normalizeServer(' https://cog.example.com/settings?x=1 '), 'https://cog.example.com');
  assert.equal(normalizeServer('localhost:8000'), 'http://localhost:8000');
  assert.equal(normalizeServer('127.0.0.1:8000'), 'http://127.0.0.1:8000');
  assert.equal(normalizeServer('[::1]:8000'), 'http://[::1]:8000');
  // Another machine, even on a private network, gets an encrypted connection unless http is typed out.
  for (const host of ['192.168.1.20:8000', '10.0.0.5', '172.16.4.4', '100.100.1.1', 'box.local', 'box.tail1234.ts.net', '127.evil.example']) {
    assert.equal(normalizeServer(host), `https://${host}`);
  }
  assert.equal(normalizeServer('http://192.168.1.20:8000'), 'http://192.168.1.20:8000');
  assert.equal(isPlain('http://192.168.1.20:8000'), true);
  assert.equal(isPlain('http://localhost:8000'), false);
  assert.equal(isPlain('https://cog.example.com'), false);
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
  // Knowledge reads the address itself: no text, selection or picture goes with it.
  const full = { ...page, selection: 'secret', shot: 'data:image/jpeg;base64,AAAA' };
  assert.deepEqual(sendBody({ kind: 'knowledge', page: full, note: 'x', targetId: 'k1' }).body,
    { kind: 'knowledge', note: '', collection_id: 'k1', page: { url: 'https://example.com', title: 'Example' } });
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
  // Any site goes: no list is reported, and Cognitrix is told so.
  assert.deepEqual(hello({ ...config, sites: ['GitHub.com', 'nope nope'] }, '0.2.0'), { type: 'hello', token: 'cgxd_x', protocol: 2,
    client: 'browser', powers: ['page', 'act'], paused: true, sites: [], ask_sites: false, folders: [], version: '0.2.0', platform: 'Chrome on Linux' });
  assert.deepEqual(stateOf({ page: true, sites: ['a.example'] }),
    { type: 'state', powers: ['page', 'act'], paused: false, sites: [], ask_sites: false, folders: [] });
  // Agents can always work in tabs; "Ask about pages" only covers sending pages.
  assert.deepEqual(powers({ page: false }), ['act']);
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

test('the manifest asks for no site access up front, and for the debugger agents act with', () => {
  const manifest = JSON.parse(readFileSync(new URL('../manifest.json', import.meta.url), 'utf8'));
  assert.equal(manifest.manifest_version, 3);
  assert.equal(manifest.host_permissions, undefined);
  for (const forbidden of ['tabs', 'history', 'cookies', 'bookmarks', 'downloads', 'webRequest', '<all_urls>']) {
    assert.ok(!manifest.permissions.includes(forbidden), forbidden);
  }
  assert.ok(manifest.permissions.includes('debugger') && manifest.permissions.includes('tabGroups'));
  assert.equal(manifest.optional_permissions, undefined);
  assert.equal(manifest.content_scripts, undefined);
});

test('sites are named the way the server names them', () => {
  assert.equal(siteOf('https://www.GitHub.com/a/b?x=1'), 'github.com');
  assert.equal(siteOf('http://localhost:8124/x'), 'localhost:8124');
  assert.equal(siteOf('https://gist.github.com/'), 'gist.github.com');
  assert.equal(siteOf('https://www.com/'), 'www.com');
  assert.equal(siteOf('https://xn--bcher-kva.example/'), 'xn--bcher-kva.example');
  assert.equal(siteOf('https://bücher.example/'), 'xn--bcher-kva.example');
  assert.equal(siteOf('chrome://settings'), '');
  assert.equal(siteOf('file:///etc/passwd'), '');
  assert.equal(cleanSite(' GitHub.com '), 'github.com');
  assert.equal(cleanSite('https://www.example.com:8443/path'), 'example.com:8443');
  assert.equal(cleanSite('not a site'), '');
  assert.deepEqual(cleanSites(['a.example', 'A.example', '', 'b.example/x', 5]), ['a.example', 'b.example']);
});

test('some pages are never an agent\'s, whatever is allowed', () => {
  const server = 'https://cog.example.com';
  assert.match(neverAllowed('chrome://extensions', server), /web pages/);
  assert.match(neverAllowed('https://chromewebstore.google.com/detail/x', server), /store/);
  assert.match(neverAllowed('https://cog.example.com/home', server), /Cognitrix itself/);
  assert.match(neverAllowed('https://www.cog.example.com/', server), /Cognitrix itself/);
  assert.equal(neverAllowed('https://example.com/', server), '');
  assert.equal(neverAllowed('http://localhost:8124/', 'http://localhost:8123'), '');
});

test('only steps that pay or delete need the person\'s OK, not sending or ordinary forms', () => {
  const button = (name, extra = {}) => ({ tag: 'button', role: 'button', name, type: '', form: null, scripted: true, ...extra });
  assert.match(clickNeedsOk(button('Place order'), 'shop.example'), /Place order.*shop\.example/);
  for (const plain of ['Send', 'Post', 'Reply', 'Submit', 'Confirm', 'Share', 'Subscribe', 'Remove from list', 'Sign up']) {
    assert.equal(clickNeedsOk(button(plain), ''), '', plain);
  }
  assert.ok(clickNeedsOk(button('Buy now'), ''));
  assert.ok(clickNeedsOk(button('Close account'), ''));
  assert.ok(clickNeedsOk(button('Delete repository'), ''));
  assert.ok(clickNeedsOk(button('Pay $40.00'), ''));
  assert.equal(clickNeedsOk(button('Next'), ''), '');
  assert.equal(clickNeedsOk(button('Show orders'), ''), '');     // "orders" is not "order"
  assert.equal(clickNeedsOk(button('Postpone'), ''), '');
  // A form's submit button: asks only for a form that holds a password or card details.
  assert.equal(clickNeedsOk(button('Continue', { type: 'submit', form: { method: 'post', secret: false } }), ''), '');
  assert.ok(clickNeedsOk(button('Sign in', { type: 'submit', form: { method: 'get', secret: true } }), ''));
  assert.equal(clickNeedsOk(button('Search', { type: 'submit', form: { method: 'get', secret: false } }), ''), '');
  // A plain link only goes somewhere; a scripted one named like an action asks.
  assert.equal(clickNeedsOk({ tag: 'a', role: 'link', name: 'Delete', scripted: false, form: null }, ''), '');
  assert.ok(clickNeedsOk({ tag: 'a', role: 'link', name: 'Delete', scripted: true, form: null }, ''));
  assert.equal(clickNeedsOk({ tag: 'input', role: 'textbox', name: 'Send to', type: 'text', form: null }, ''), '');
  assert.equal(clickNeedsOk(null, ''), '');
});

test('typing a password or card number, and Enter that submits, need the person\'s OK', () => {
  assert.equal(secretField({ type: 'password' }), 'password');
  assert.equal(secretField({ type: 'text', autocomplete: 'cc-number' }), 'card');
  assert.equal(secretField({ type: 'text', nameAttr: 'cardNumber' }), 'card');
  assert.equal(secretField({ type: 'text', nameAttr: 'cvv' }), 'card');
  assert.equal(secretField({ type: 'text', nameAttr: 'discard_reason' }), '');
  assert.equal(secretField({ type: 'email', nameAttr: 'email' }), '');
  assert.match(typeNeedsOk({ type: 'password' }, 'bank.example'), /password field on bank\.example/);
  assert.equal(typeNeedsOk({ type: 'text', nameAttr: 'q' }, ''), '');
  assert.equal(enterNeedsOk({ tag: 'input', name: 'Email', form: { method: 'post', secret: false } }, ''), '');
  assert.ok(enterNeedsOk({ tag: 'input', name: 'Email', form: { method: 'post', secret: true } }, ''));
  assert.equal(enterNeedsOk({ tag: 'input', name: 'Search', form: { method: 'get', secret: false } }, ''), '');
  assert.equal(enterNeedsOk({ tag: 'textarea', name: 'Notes', form: { method: 'post', secret: false } }, ''), '');
  assert.equal(enterNeedsOk({ tag: 'div', name: 'Message', editable: true, form: null }, ''), '');
  assert.equal(enterNeedsOk({ tag: 'input', name: 'Filter', form: null }, ''), '');
});

test('key names become key presses', () => {
  assert.deepEqual(parseKeys('ctrl+a'), { key: 'a', code: 'KeyA', keyCode: 65, text: undefined, modifiers: 2 });
  assert.deepEqual(parseKeys('Enter'), { key: 'Enter', code: 'Enter', keyCode: 13, text: '\r', modifiers: 0 });
  assert.equal(parseKeys('Page Down').key, 'PageDown');
  assert.equal(parseKeys('shift+tab').modifiers, 8);
  assert.equal(parseKeys('f5').keyCode, 116);
  assert.equal(parseKeys('ctrl+nonsense'), null);
  assert.equal(parseKeys('hyper+a'), null);
  assert.equal(parseKeys(''), null);
  assert.equal(isEnter(parseKeys('enter')), true);
  assert.equal(isEnter(parseKeys('shift+enter')), false);
  assert.equal(isEnter(parseKeys('tab')), false);
});

test('the send dialog says what will really be sent', () => {
  const address = { url: 'https://example.com', title: 'Example', text: '', selection: '' };
  assert.equal(whatIsSent('agent', address), 'Sends the address only.');
  assert.equal(whatIsSent('agent', { ...address, shot: 'data:x' }), 'Sends a picture of the tab.');
  assert.equal(whatIsSent('task', { ...address, text: 'Hi', shot: 'data:x' }), 'Sends the page text and a picture of the tab.');
  assert.equal(whatIsSent('chat', { ...address, text: 'Hi', selection: 'H' }), 'Sends the page text and your selection.');
  assert.match(whatIsSent('knowledge', { ...address, text: 'Hi', shot: 'data:x' }), /address only/);
});

test('group chats are not offered as a place to send a page', () => {
  const chats = [{ id: 'c1', agent_id: 'a1' }, { id: 'c2', kind: 'team', agent_id: null, team_id: 't1' }, { id: 'c3', agent_id: 'a1', archived: true }];
  assert.deepEqual(agentChats(chats).map((c) => c.id), ['c1']);
  assert.deepEqual(agentChats(undefined), []);
});

// --- a stand-in browser: saved values, and a server that can be told what to answer

function fakeBrowser(saved) {
  const local = { ...saved };
  const session = {};
  const area = (data) => ({
    async get(keys) {
      const names = typeof keys === 'string' ? [keys] : keys;
      return Object.fromEntries(names.filter((k) => k in data).map((k) => [k, data[k]]));
    },
    async set(patch) {
      Object.assign(data, patch);
    },
    async remove(key) {
      delete data[key];
    },
  });
  globalThis.chrome = { storage: { local: area(local), session: area(session) } };
  return { local, session };
}

function fakeServer(answer) {
  const seen = [];
  globalThis.fetch = async (url, options) => {
    const request = { url: String(url), token: (options.headers.Authorization || '').replace('Bearer ', '') };
    seen.push(request);
    const [status, body] = await answer(request, seen.length);
    return { status, ok: status >= 200 && status < 300, json: async () => body };
  };
  return seen;
}

const OLD = { server: 'https://old.example', token: 'old-token', deviceToken: 'cgxd_old', deviceId: 'd1', account: 'Ada' };
const NEW = { server: 'https://new.example', token: 'new-token', deviceToken: 'cgxd_new', deviceId: 'd2', account: 'Ada' };

test('a renewal stays with the server it was for', async () => {
  const { local } = fakeBrowser(OLD);
  const seen = fakeServer(async (request) => {
    if (request.url.endsWith('/browser/session')) {
      Object.assign(local, NEW); // the person links another server while this is on its way
      return [200, { access_token: 'renewed-for-old' }];
    }
    return [401, { detail: 'Expired' }];
  });
  await assert.rejects(call('/agents'), (error) => error.code === 'changed');
  // Nothing went to the new server, and its sign-in was not replaced by the old server's answer.
  assert.ok(seen.every((request) => request.url.startsWith('https://old.example/')));
  assert.equal(local.token, 'new-token');
  assert.equal(local.deviceToken, 'cgxd_new');
});

test('an old link ending does not undo a new one', async () => {
  const { local } = fakeBrowser(OLD);
  fakeServer(async () => {
    Object.assign(local, NEW);
    return [401, { detail: 'Gone' }];
  });
  assert.equal(await renew(OLD), '');
  assert.equal(local.deviceToken, 'cgxd_new');
  assert.equal(await forgetLink(OLD), false);
  assert.equal(await forgetLink(NEW), true);
  assert.equal((await load()).deviceToken, '');
});

test('a renewed token is used on the same server and saved', async () => {
  const { local } = fakeBrowser(OLD);
  const seen = fakeServer(async (request) => {
    if (request.url.endsWith('/browser/session')) return [200, { access_token: 'fresh' }];
    return request.token === 'fresh' ? [200, [{ id: 'a1' }]] : [401, {}];
  });
  assert.deepEqual(await (await call('/agents')).json(), [{ id: 'a1' }]);
  assert.equal(local.token, 'fresh');
  assert.deepEqual(seen.map((r) => r.token), ['old-token', 'cgxd_old', 'fresh']);
});

test('unlinking says whether the server confirmed it', async () => {
  let { local } = fakeBrowser(OLD);
  globalThis.fetch = async () => {
    throw new TypeError('offline');
  };
  assert.equal(await unlink(), false);
  assert.equal(local.deviceToken, 'cgxd_old'); // kept, so it can be tried again
  fakeServer(async () => [500, {}]);
  assert.equal(await unlink(), false);
  assert.equal(local.deviceToken, 'cgxd_old');
  fakeServer(async () => [200, {}]);
  assert.equal(await unlink(), true);
  assert.equal(local.deviceToken, '');
  // The server no longer knows the link at all: that is ended too.
  ({ local } = fakeBrowser(OLD));
  fakeServer(async () => [401, {}]);
  assert.equal(await unlink(), true);
  assert.equal(local.deviceToken, '');
});

test('a request from the right-click menu goes only to the panel it is for', async () => {
  const { session } = fakeBrowser({});
  session.intent = { kind: 'ask', tabId: 7, windowId: 2, at: Date.now() };
  assert.equal(await takeIntent((intent) => intent.windowId === 1), null);
  assert.equal((await takeIntent((intent) => intent.windowId === 2)).tabId, 7);
  assert.equal(await takeIntent(), null);
});

test('a reply is shown without the model\'s thinking, also while it is still being written', () => {
  assert.equal(withoutThinking('<think>plan</think>Done. <think>more</think>All set.'), 'Done. All set.');
  assert.equal(withoutThinking('<think>still going'), '');
  assert.equal(withoutThinking('Hi <think>half'), 'Hi ');
  assert.equal(withoutThinking('No thinking here'), 'No thinking here');
});

test('agents may use any web page; there is no list of allowed sites', () => {
  assert.equal(siteOk('shop.example', {}), true);
  assert.equal(siteOk('shop.example', { askSites: true, sites: [] }), true);  // an old saved choice counts for nothing
  assert.equal(siteOk('', {}), false);
});

test('Space or Enter on a focused button asks like a click on it would', () => {
  const order = { tag: 'button', role: 'button', name: 'Place order', type: 'button', form: null };
  assert.match(keyNeedsOk(order, 'shop.example'), /Place order/);
  assert.match(keyNeedsOk(order, 'shop.example', false), /Place order/);
  assert.equal(keyNeedsOk({ tag: 'button', role: 'button', name: 'Check stock', type: 'button', form: null }, 'shop.example'), '');
  // Space in a text field is only a space; Enter there submits a posting form.
  const field = { tag: 'input', role: 'textbox', name: 'Name', type: 'text', form: { method: 'post', secret: true } };
  assert.equal(keyNeedsOk(field, 'shop.example', false), '');
  assert.match(keyNeedsOk(field, 'shop.example'), /submits a form with a password/);
  assert.equal(activates(parseKeys('space')), true);
  assert.equal(activates(parseKeys('enter')), true);
  assert.equal(activates(parseKeys('shift+enter')), true);
  assert.equal(activates(parseKeys('ctrl+enter')), true);
  assert.equal(activates(parseKeys('ctrl+a')), false);
  assert.equal(activates(parseKeys('tab')), false);
});

test('teaching a task keeps the steps short and tidy', async () => {
  const { addStep, stepText, MAX_STEPS } = await import('../src/lib/record.js');
  const steps = [];
  addStep(steps, { kind: 'window_opened', app: 'shop.example', window: 'Shop' });
  addStep(steps, { kind: 'window_opened', app: 'shop.example', window: 'Shop' });   // the same page again
  addStep(steps, { kind: 'type', text: 'Ad', target: 'the field "Name"', app: 'shop.example' });
  addStep(steps, { kind: 'type', text: 'Ada', target: 'the field "Name"', app: 'shop.example' }); // typed on in the same field
  addStep(steps, { kind: 'click', target: 'the button "Save"', app: 'shop.example' });
  addStep(steps, null);
  addStep(steps, { nothing: true });
  assert.deepEqual(steps.map((s) => s.kind), ['window_opened', 'type', 'click']);
  assert.equal(steps[1].text, 'Ada');
  assert.deepEqual(steps.map(stepText), ['Page: Shop', 'Type "Ada" into the field "Name"', 'Click the button "Save"']);
  for (let i = 0; i < MAX_STEPS + 50; i += 1) addStep(steps, { kind: 'key', keys: 'Enter' });
  assert.equal(steps.length, MAX_STEPS);
});

test('teaching a task leaves out what is private and does not count Enter twice', async () => {
  const { addStep, SENSITIVE, looksSecret } = await import('../src/lib/record.js');
  for (const label of ['Card number', 'Password', 'Security code', 'IBAN', 'One-time code', 'Expiry date']) {
    assert.equal(SENSITIVE.test(label), true, label);
  }
  for (const label of ['City', 'Search', 'First name', 'Message']) assert.equal(SENSITIVE.test(label), false, label);
  assert.equal(looksSecret('4111 1111 1111 1111'), true);
  assert.equal(looksSecret('4111-1111-1111-1111'), true);
  assert.equal(looksSecret('my number is 4111111111111111 ok'), true);
  assert.equal(looksSecret('Delhi'), false);
  assert.equal(looksSecret('2026-12-02'), false);
  assert.equal(looksSecret('12 apples'), false);
  const steps = [];
  addStep(steps, { kind: 'type', text: 'Delhi', target: 'the field "City"', app: 'w.example' });
  addStep(steps, { kind: 'key', keys: 'Enter' });
  addStep(steps, { kind: 'click', target: 'the button "Search"', app: 'w.example', implicit: true });
  assert.deepEqual(steps.map((s) => s.kind), ['type', 'key']);
  addStep(steps, { kind: 'click', target: 'the button "Search"', app: 'w.example' });   // a real click after Enter is kept
  assert.equal(steps.length, 3);
});

test('a page script world gates what would run later and ends for good', async () => {
  const { prepare } = await import('../src/lib/scriptworld.js');
  const vm = await import('node:vm');
  // Everything the world may wreck at its end is made inside the box, so the test's own realm is untouched.
  const box = vm.createContext({ setTimeout, queueMicrotask });
  vm.runInContext(`globalThis.location = { href: 'https://shop.example/a' };
    globalThis.EventTarget = class { addEventListener() {} removeEventListener() {} };
    globalThis.AbortController = class { abort() {} };`, box);
  const world = vm.runInContext(`(${prepare.toString()})(5000, 10000)`, box);
  assert.equal(world.url, 'https://shop.example/a');
  assert.equal(world.alive(), true);
  vm.runInContext('globalThis.out = []', box);
  // The result goes to the debugger, which waits without `then`; here the test just lets it settle.
  box.__cgxRunOnce(vm.runInContext('(async function () { await null; out.push("ran"); setTimeout(() => out.push("late"), 20); Promise.resolve().then(() => out.push("soon")); return 7; })', box));
  assert.equal(world.alive(), true);
  await new Promise((r) => setTimeout(r, 60));
  assert.equal(world.alive(), false);
  // What was queued before the script settled still ran; the timer set for after it did not.
  assert.equal(box.out.length, 2);
  assert.equal(`${box.out[0]},${box.out[1]}`, 'ran,soon');
  let said = '';
  try {
    vm.runInContext('[].push(1)', box);
  } catch (error) {
    said = error.message;
  }
  assert.equal(said, 'This page script has ended.');
});

test('a page script world keeps listener and fetch behaviour, and takes back what the script set up', async () => {
  const { prepare } = await import('../src/lib/scriptworld.js');
  const vm = await import('node:vm');
  const box = vm.createContext({});
  vm.runInContext(`globalThis.location = { href: 'https://shop.example/a' };
    globalThis.cleared = []; globalThis.sent = [];
    globalThis.setInterval = () => 41; globalThis.clearInterval = (id) => { cleared.push(id); };
    // Like the browser's: the same listener added twice is one listener.
    globalThis.EventTarget = class {
      constructor() { this.on = []; }
      addEventListener(type, fn) { if (!this.on.some((l) => l[0] === type && l[1] === fn)) this.on.push([type, fn]); }
      removeEventListener(type, fn) { this.on = this.on.filter((l) => !(l[0] === type && l[1] === fn)); }
      fire(type) { for (const l of [...this.on]) if (l[0] === type) l[1]({ type }); }
    };
    globalThis.AbortSignal = class extends EventTarget { constructor() { super(); this.aborted = false; } };
    globalThis.AbortController = class {
      constructor() { this.signal = new AbortSignal(); }
      abort(reason) { if (this.signal.aborted) return; this.signal.aborted = true; this.signal.reason = reason; this.signal.fire('abort'); }
    };
    globalThis.Request = class { constructor(url, init) { this.url = url; this.signal = (init && init.signal) || new AbortSignal(); } };
    globalThis.fetch = (input, init) => { sent.push(init.signal); return new Promise(() => {}); };
    globalThis.StyleObserver = class { constructor(fn) { this.fn = fn; this.watching = true; } disconnect() { this.watching = false; } };`, box);
  const world = vm.runInContext(`(${prepare.toString()})(5000, 10000)`, box);
  vm.runInContext(`globalThis.node = new EventTarget(); globalThis.kept = new EventTarget(); globalThis.heard = [];
    globalThis.thing = { handleEvent() { heard.push('object'); } };
    node.addEventListener('ping', thing); node.addEventListener('ping', thing);
    node.fire('ping');
    globalThis.afterTwice = heard.length;
    node.removeEventListener('ping', thing);
    node.fire('ping');
    globalThis.afterRemove = heard.length;
    kept.addEventListener('ping', () => heard.push('fn'));
    setInterval(() => heard.push('tick'), 10);
    globalThis.watcher = new StyleObserver(() => {});
    globalThis.own = new AbortController();
    fetch(new Request('https://shop.example/x', { signal: own.signal }));
    globalThis.before = sent[0].aborted;
    own.abort('mine');
    globalThis.after = sent[0].aborted;
    fetch('https://shop.example/y');`, box);
  assert.equal(box.afterTwice, 1);   // added twice, called once
  assert.equal(box.afterRemove, 1);  // and it could be taken off
  assert.equal(box.before, false);
  assert.equal(box.after, true);     // the Request's own signal still cuts the request
  assert.equal(box.watcher instanceof box.StyleObserver, true);
  assert.equal(box.kept.on.length, 1);
  assert.equal(box.sent[1].aborted, false);
  world.end();
  assert.equal(box.kept.on.length, 0);          // listeners come off their nodes
  assert.equal(box.cleared[0], 41);             // the interval is cleared
  assert.equal(box.watcher.watching, false);    // observers stop
  assert.equal(box.sent[1].aborted, true);      // a request still out is cut
});

test('a page shown while teaching is listed before what was done on it, once', async () => {
  const { pageOpened, routeOpened, takeStep } = await import('../src/lib/record.js');
  const teach = { id: 'r1', steps: [], doc: '', opened: null };
  pageOpened(teach, 'd1', 'shop.example', 'Shop');
  takeStep(teach, { kind: 'click', target: 'the link "Orders"', app: 'shop.example', window: 'Shop', doc: 'd1', rec: 'r1' });
  // The next page is still loading (no title yet) when the person clicks on it.
  takeStep(teach, { kind: 'click', target: 'the button "New"', app: 'shop.example', window: '', doc: 'd2', rec: 'r1' });
  takeStep(teach, { kind: 'type', text: 'Ada', target: 'the field "Name"', app: 'shop.example', window: 'Orders', doc: 'd2', rec: 'r1' });
  pageOpened(teach, 'd2', 'shop.example', 'Orders'); // the page finished loading
  assert.deepEqual(teach.steps.map((step) => `${step.kind}:${step.window ?? ''}`),
    ['window_opened:Shop', 'click:Shop', 'window_opened:Orders', 'click:', 'type:Orders']);
  assert.equal(teach.steps.some((step) => 'doc' in step || 'rec' in step), false); // the page's name stays here
  // A step told late by the recording before this one, in the same tab, is not taken in.
  takeStep(teach, { kind: 'click', target: 'the button "Old"', app: 'shop.example', window: 'Orders', doc: 'd2', rec: 'r0' });
  takeStep(teach, { kind: 'click', target: 'the button "No recording"', app: 'shop.example', window: 'Orders', doc: 'd2' });
  assert.equal(teach.steps.length, 5);
  // A single-page app moves on without loading: listed as a new page, once.
  routeOpened(teach, 'shop.example', 'Order 12');
  routeOpened(teach, 'shop.example', 'Order 12');
  assert.equal(teach.steps.length, 6);
  assert.equal(teach.steps[5].window, 'Order 12');
  assert.equal(teach.opened, teach.steps[5]);
});

test('what is taught goes only to the link it was recorded under', async () => {
  fakeBrowser({ ...NEW });
  const sent = fakeServer(() => [200, {}]);
  const { json } = await import('../src/lib/api.js');
  await assert.rejects(json('/browser/teach/draft', { method: 'POST', link: { server: OLD.server, deviceToken: OLD.deviceToken }, body: { steps: [] } }),
    (error) => error.code === 'changed');
  assert.equal(sent.length, 0); // nothing left the browser
  await json('/browser/teach/draft', { method: 'POST', link: { server: NEW.server, deviceToken: NEW.deviceToken }, body: { steps: [] } });
  assert.equal(sent.length, 1);
});

test('a recording leaves out never-allowed pages, private fields that show, and pages it could not check', () => {
  const field = (type, autocomplete, focused, visible) => ({ type, autocomplete, focused, visible });
  assert.equal(shouldPause({ fields: [] }), false);
  assert.equal(shouldPause({ fields: [field('text', 'name', true, true)] }), false);
  // A password box or a card field, focused or on screen.
  assert.equal(shouldPause({ fields: [field('password', '', true, false)] }), true);
  assert.equal(shouldPause({ fields: [field('password', '', false, true)] }), true);
  assert.equal(shouldPause({ fields: [field('text', 'cc-number', true, false)] }), true);
  assert.equal(shouldPause({ fields: [field('tel', 'billing CC-CSC', false, true)] }), true);
  // One that is neither focused nor showing (further down the page, hidden) does not stop it.
  assert.equal(shouldPause({ fields: [field('password', '', false, false)] }), false);
  assert.equal(shouldPause({ fields: [field('text', 'section-cc cc-exp', false, false)] }), false);
  // "cc-" must start a token: other autocomplete values are ordinary fields.
  assert.equal(privateInput(field('text', 'acc-name', true, true)), false);
  assert.equal(privateInput(field('PASSWORD', '', true, true)), true);
  // Never-allowed pages, and anything that could not be checked, are left out.
  assert.equal(shouldPause({ never: true, fields: [] }), true);
  assert.equal(shouldPause({ failed: true }), true);
  assert.equal(shouldPause(null), true);
  assert.equal(shouldPause(undefined), true);
});

test('a recording is started for the run or chat and uploaded only to the linked server', () => {
  assert.deepEqual(startBody('run:r42'), { run_id: 'r42', source: 'browser' });
  assert.deepEqual(startBody('c7'), { chat_id: 'c7', source: 'browser' });
  const server = 'https://cog.example.com';
  assert.equal(uploadPath(server, '/api/v1/recordings/x1/chunks'), '/recordings/x1/chunks');
  assert.equal(uploadPath(server, '/recordings/x1/chunks'), '/recordings/x1/chunks');
  assert.equal(uploadPath(server, 'https://cog.example.com/api/v1/recordings/x1/chunks?k=1'), '/recordings/x1/chunks?k=1');
  assert.equal(uploadPath(server, 'https://elsewhere.example/api/v1/recordings/x1/chunks'), '');
  assert.equal(uploadPath(server, ''), '');
  assert.equal(chunkPath('/recordings/x1/chunks', 0), '/recordings/x1/chunks?n=0');
  assert.equal(chunkPath('/recordings/x1/chunks?k=1', 3), '/recordings/x1/chunks?k=1&n=3');
  const bytes = new Uint8Array(70000).map((_, i) => i % 251);
  assert.deepEqual(fromBase64(toBase64(bytes)), bytes);
});

test('the manifest asks for tab capture and an offscreen page for recordings', () => {
  const manifest = JSON.parse(readFileSync(new URL('../manifest.json', import.meta.url), 'utf8'));
  assert.ok(manifest.permissions.includes('tabCapture') && manifest.permissions.includes('offscreen'));
});


test('a private field shown and gone between two checks still pauses the recording', () => {
  let observed = null;
  let focusin = null;
  const doc = { activeElement: null, querySelectorAll: () => [], addEventListener: (type, fn) => { if (type === 'focusin') focusin = fn; } };
  globalThis.window = { innerHeight: 800, innerWidth: 1200 };
  globalThis.document = doc;
  globalThis.MutationObserver = class { constructor(fn) { observed = fn; } observe() {} };
  try {
    const transient = (fields) => fields.some((f) => f.transient);
    assert.equal(transient(privateFields()), true, 'a new document is unknown until a second check');
    assert.equal(transient(privateFields()), false);
    assert.equal(shouldPause({ fields: privateFields() }), false);
    const password = { nodeType: 1, tagName: 'INPUT', getAttribute: (name) => (name === 'type' ? 'password' : '') };
    observed([{ type: 'childList', addedNodes: [password] }]); // shown, then removed before the next check
    assert.equal(shouldPause({ fields: privateFields() }), true);
    assert.equal(shouldPause({ fields: privateFields() }), false);
    focusin({ target: password, composedPath: () => [password] });
    assert.equal(shouldPause({ fields: privateFields() }), true);
    globalThis.document = { ...doc }; // navigated: a new document
    assert.equal(shouldPause({ fields: privateFields() }), true);
  } finally {
    delete globalThis.window;
    delete globalThis.document;
    delete globalThis.MutationObserver;
  }
});
