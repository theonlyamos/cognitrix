// Cognitrix service worker: shows push notifications and opens the app when
// one is pressed. It caches nothing, so the app is never served stale: pages
// and API calls always go to the server, and only when a page can't be
// reached at all (no network, server down) is a small offline page drawn
// here instead of the browser's error screen.
//
// An approval arrives with Approve and Deny buttons (where the platform shows
// them) and a signed token: pressing one answers it without opening the app.
// The open app shows its own notices through this worker too (desktop.ts
// systemNotify), with the same tag as the push for that event, so one event
// is one notification.

self.addEventListener('install', () => self.skipWaiting());
self.addEventListener('activate', (event) => event.waitUntil((async () => {
  // No navigation preload: it sends every navigation in scope, /api/ ones
  // included, and the worker then makes its own request too. A one-use
  // address (a sign-in callback) would be spent by the first. An earlier
  // version of this worker turned it on, so it is turned off here.
  if (self.registration.navigationPreload) await self.registration.navigationPreload.disable().catch(() => {});
  await self.clients.claim();
})()));

// Windows showing the offline page. They can't show alerts themselves, so
// push messages are not held back for them. Kept in a cache entry because
// the browser stops an idle worker and its memory goes with it.
const OFFLINE_CACHE = 'cognitrix-offline';
const OFFLINE_KEY = '/__offline/clients';

async function offlineClientIds() {
  try {
    const cache = await caches.open(OFFLINE_CACHE);
    const kept = await cache.match(OFFLINE_KEY);
    return new Set(kept ? await kept.json() : []);
  } catch (err) {
    return new Set();
  }
}

async function setOfflineClient(id, offline) {
  if (!id) return;
  try {
    const ids = await offlineClientIds();
    if (offline === ids.has(id)) return;
    if (offline) ids.add(id); else ids.delete(id);
    // Only windows still open are worth keeping.
    const open = new Set((await self.clients.matchAll({ type: 'window', includeUncontrolled: true })).map((c) => c.id));
    const keep = [...ids].filter((kept) => kept === id || open.has(kept));
    const cache = await caches.open(OFFLINE_CACHE);
    await cache.put(OFFLINE_KEY, new Response(JSON.stringify(keep), { headers: { 'Content-Type': 'application/json' } }));
  } catch (err) {
    // Not kept: a push may be held back for that window, as before.
  }
}

// Only a page of this site: no other origin, no protocol-relative "//host",
// no backslashes or control characters some browsers read as "//".
function safeUrl(url) {
  if (typeof url !== 'string' || !url || /[\x00-\x1f\x7f\\]/.test(url) || url.startsWith('//')) return '/inbox';
  try {
    const parsed = new URL(url, self.location.origin);
    if (parsed.origin !== self.location.origin) return '/inbox';
    return `${parsed.pathname}${parsed.search}${parsed.hash}`;
  } catch (err) {
    return '/inbox';
  }
}

// One notification per item: a repeat for the same approval, question,
// alert, offer or skill is the same thing again and doesn't sound twice.
// Replies (reply-) and task results (task-) are new news each time.
const ONE_PER_ITEM = /^(approval|question|note|offer|skill)-/;
const BADGE = '/icons/badge-monochrome.png';

function pickActions(list, token) {
  if (!token || !Array.isArray(list)) return [];
  return list
    .filter((a) => a && (a.action === 'approve' || a.action === 'deny'))
    .map((a) => ({ action: a.action, title: String(a.title || a.action) }));
}

self.addEventListener('push', (event) => {
  let data = {};
  try {
    data = event.data ? event.data.json() : {};
  } catch (err) {
    data = { title: 'Cognitrix', body: event.data ? event.data.text() : '' };
  }
  if (!data || typeof data !== 'object') data = {};
  event.waitUntil((async () => {
    const windows = await self.clients.matchAll({ type: 'window', includeUncontrolled: true });
    const offline = windows.length ? await offlineClientIds() : new Set();
    // The open, focused app already shows its own notice (an offline page doesn't).
    if (data.tag !== 'test' && windows.some((client) => client.focused && !offline.has(client.id))) return;
    const tag = typeof data.tag === 'string' && data.tag ? data.tag : '';
    const title = String(data.title || 'Cognitrix');
    const body = String(data.body || '');
    let token = typeof data.action_token === 'string' ? data.action_token : '';
    let actions = pickActions(data.actions, token);
    if (!actions.length) token = '';
    let url = safeUrl(data.url);
    let renotify = Boolean(data.renotify);
    // The open app (or an earlier push) may have shown this already. It is
    // still shown again here, since every push must show a notification, but
    // quietly, and the richer of the two (Approve and Deny buttons) is kept.
    if (tag && tag !== 'test') {
      const shown = await self.registration.getNotifications({ tag }).catch(() => []);
      const rich = shown.find((n) => n.data && n.data.token && Array.isArray(n.actions) && n.actions.length);
      if (!actions.length && rich) {
        token = rich.data.token;
        actions = pickActions(rich.actions, token);
      }
      if (shown.length) {
        if (!data.url && shown[0].data && shown[0].data.url) url = safeUrl(shown[0].data.url);
        const same = shown.some((n) => n.title === title && n.body === body);
        if (same || ONE_PER_ITEM.test(tag)) renotify = false;
      }
    }
    await self.registration.showNotification(title, {
      body,
      ...(tag ? { tag, renotify } : {}),
      icon: '/icons/icon-192.png',
      badge: BADGE,
      actions,
      requireInteraction: Boolean(data.require_interaction),
      data: { url, token },
    });
  })());
});

// Ask an open window to show a page itself (OpenFromNotifications.tsx):
// no reload, so a message being typed there isn't lost. True when it said so.
function askToOpen(client, url) {
  return new Promise((resolve) => {
    let channel;
    try {
      channel = new MessageChannel();
    } catch (err) {
      resolve(false);
      return;
    }
    let timer;
    const settle = (opened) => {
      clearTimeout(timer);
      channel.port1.onmessage = null;
      try { channel.port1.close(); } catch (err) { /* already closed */ }
      resolve(opened);
    };
    timer = setTimeout(() => settle(false), 1500);
    channel.port1.onmessage = (message) => settle(Boolean(message.data && message.data.type === 'cognitrix:opened'));
    try {
      client.postMessage({ type: 'cognitrix:open', url }, [channel.port2]);
    } catch (err) {
      settle(false);
    }
  });
}

// Pages that aren't the app itself (sign-in helpers, shared pages, quick
// ask): a window showing one is only used when no app window is open.
function isSidePage(client) {
  try {
    const path = new URL(client.url).pathname;
    return /^\/(passkey|oauth\/complete|quick)(\/|$)/.test(path) || path.startsWith('/s/');
  } catch (err) {
    return true;
  }
}

async function openApp(url) {
  const windows = await self.clients.matchAll({ type: 'window', includeUncontrolled: true });
  const offline = windows.length ? await offlineClientIds() : new Set();
  // App windows before side pages; the window in front first.
  const ordered = [...windows].sort((a, b) =>
    (Number(isSidePage(a)) - Number(isSidePage(b))) || (Number(b.focused) - Number(a.focused)));
  for (const client of ordered) {
    if (!('focus' in client)) continue;
    await client.focus().catch(() => {});
    if (!offline.has(client.id) && await askToOpen(client, url)) return;
    if (!('navigate' in client)) continue;
    try {
      await client.navigate(url);
      return;
    } catch (err) {
      // Not this worker's window (or it went away): try the next one.
    }
  }
  await self.clients.openWindow(url);
}

async function answer(data, approved) {
  try {
    const response = await fetch('/api/v1/push/approval', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ token: data.token, approved }),
    });
    if (response.ok) {
      await self.registration.showNotification(approved ? 'Approved' : 'Denied', {
        body: approved ? 'The agent is carrying on.' : 'The agent was told not to.',
        tag: 'approval-answer',
        icon: '/icons/icon-192.png',
        badge: BADGE,
        silent: true,
        data: { url: data.url },
      });
      // Just a confirmation: clear it after a moment.
      await new Promise((resolve) => setTimeout(resolve, 4000));
      for (const shown of await self.registration.getNotifications({ tag: 'approval-answer' })) shown.close();
      return;
    }
  } catch (err) {
    // Offline or the server is down: open the app instead.
  }
  // Already answered, expired, or it failed: show where to answer it.
  await openApp(data.url);
}

self.addEventListener('notificationclick', (event) => {
  event.notification.close();
  const data = event.notification.data || {};
  const url = safeUrl(data.url);
  if ((event.action === 'approve' || event.action === 'deny') && data.token) {
    event.waitUntil(answer({ ...data, url }, event.action === 'approve'));
    return;
  }
  event.waitUntil(openApp(url));
});

// Share to Cognitrix (the installed app is in the phone's share sheet, see
// share_target in manifest.webmanifest). The shared text and files are kept
// in a cache for a moment; the chat page picks them up and clears it.
const SHARE_CACHE = 'cognitrix-share';

async function keepShare(request) {
  try {
    const form = await request.formData();
    const cache = await caches.open(SHARE_CACHE);
    for (const key of await cache.keys()) await cache.delete(key);
    const text = ['title', 'text', 'url']
      .map((name) => form.get(name))
      .filter((value) => typeof value === 'string' && value.trim())
      .filter((value, index, all) => all.indexOf(value) === index)
      .join('\n');
    const files = form.getAll('files').filter((file) => file && typeof file === 'object' && 'name' in file).slice(0, 10);
    await cache.put('/__share/meta', new Response(JSON.stringify({
      text, files: files.map((file) => ({ name: file.name, type: file.type })),
    }), { headers: { 'Content-Type': 'application/json' } }));
    for (let i = 0; i < files.length; i += 1) {
      await cache.put(`/__share/file/${i}`, new Response(files[i], {
        headers: { 'Content-Type': files[i].type || 'application/octet-stream' },
      }));
    }
  } catch (err) {
    // Nothing kept: the chat page just opens empty.
  }
  return Response.redirect(new URL('/home?new=1&shared=1', self.location.origin).href, 303);
}

// The offline page, in the person's language where the app has one. Built
// here, not cached, so there is nothing to go stale.
const OFFLINE_TEXT = {
  en: { title: 'You’re offline', body: 'Cognitrix can’t reach its server right now. Check your connection; this page opens the app by itself as soon as the server answers again.', retry: 'Try again' },
  fr: { title: 'Vous êtes hors ligne', body: 'Cognitrix ne parvient pas à joindre son serveur pour le moment. Vérifiez votre connexion ; cette page rouvre l’app d’elle-même dès que le serveur répond à nouveau.', retry: 'Réessayer' },
  es: { title: 'Sin conexión', body: 'Cognitrix no puede conectar con su servidor ahora mismo. Revisa tu conexión; esta página vuelve a abrir la app sola en cuanto el servidor responda de nuevo.', retry: 'Reintentar' },
};

function offlinePage() {
  const lang = String((self.navigator && self.navigator.language) || 'en').slice(0, 2).toLowerCase();
  const text = OFFLINE_TEXT[lang] || OFFLINE_TEXT.en;
  const html = `<!doctype html><html lang="${OFFLINE_TEXT[lang] ? lang : 'en'}"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="theme-color" content="#0b0c0e"><title>Cognitrix</title>
<style>
:root{color-scheme:dark light;--bg:#0b0c0e;--fg:#ececea;--dim:#9a9b97;--accent:#c6f24e;--ink:#0b0c0e}
@media (prefers-color-scheme:light){:root{--bg:#f7f7f4;--fg:#18191b;--dim:#5f605c}}
html,body{height:100%;margin:0}
body{display:grid;place-items:center;background:var(--bg);color:var(--fg);font:15px/1.5 system-ui,-apple-system,"Segoe UI",sans-serif;padding:env(safe-area-inset-top) env(safe-area-inset-right) env(safe-area-inset-bottom) env(safe-area-inset-left)}
main{max-width:340px;padding:24px;text-align:center}
.logo{width:56px;height:56px;margin:0 auto 18px;border-radius:14px;background:var(--accent);display:grid;place-items:center}
h1{font-size:20px;margin:0 0 8px}
p{color:var(--dim);margin:0 0 20px}
button{min-height:44px;padding:0 20px;border:0;border-radius:10px;background:var(--accent);color:var(--ink);font:inherit;font-weight:600;cursor:pointer}
</style></head><body><main>
<div class="logo"><svg width="26" height="26" viewBox="0 0 24 24" fill="none" stroke="#0b0c0e" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M13 2 4 14h7l-1 8 9-12h-7z"/></svg></div>
<h1>${text.title}</h1><p>${text.body}</p>
<button type="button" onclick="location.reload()">${text.retry}</button>
</main><script>
// Back as soon as the server answers again: when the network returns, and
// also while the browser thinks it is online all along (a server restart, a
// tunnel that dropped), checked less and less often, up to once a minute.
(function(){var wait=3000;function check(){fetch('/health',{cache:'no-store'}).then(function(r){if(r.ok)location.reload();else later()},later)}function later(){wait=Math.min(wait*1.6,60000);setTimeout(check,wait)}setTimeout(check,wait);addEventListener('online',check)})();
</script></body></html>`;
  return new Response(html, {
    status: 503,
    headers: { 'Content-Type': 'text/html; charset=utf-8', 'Cache-Control': 'no-store' },
  });
}

self.addEventListener('fetch', (event) => {
  const request = event.request;
  const url = new URL(request.url);
  if (url.origin !== self.location.origin) return;
  if (request.method === 'POST' && url.pathname === '/share-target') {
    event.respondWith(keepShare(request));
    return;
  }
  // Opening a page: straight from the network, every time. Only when the
  // server can't be reached at all is the offline page shown. API calls,
  // assets and everything else are left to the browser untouched.
  if (request.method === 'GET' && request.mode === 'navigate' && !url.pathname.startsWith('/api/')) {
    event.respondWith((async () => {
      try {
        const response = await fetch(request);
        event.waitUntil(setOfflineClient(event.resultingClientId, false));
        return response;
      } catch (err) {
        event.waitUntil(setOfflineClient(event.resultingClientId, true));
        return offlinePage();
      }
    })());
  }
});
