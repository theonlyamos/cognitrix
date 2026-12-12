// Cognitrix service worker: shows push notifications and opens the app when
// one is pressed. It caches nothing, so the app is never served stale: pages
// and API calls always go to the server, and only when a page can't be
// reached at all (no network, server down) is a small offline page drawn
// here instead of the browser's error screen.
//
// An approval arrives with Approve and Deny buttons (where the platform shows
// them) and a signed token: pressing one answers it without opening the app.

self.addEventListener('install', () => self.skipWaiting());
self.addEventListener('activate', (event) => event.waitUntil((async () => {
  // Pages load in parallel with the worker starting up, so opening the app
  // is no slower with it than without it.
  if (self.registration.navigationPreload) await self.registration.navigationPreload.enable().catch(() => {});
  await self.clients.claim();
})()));

function safeUrl(url) {
  return typeof url === 'string' && url.startsWith('/') && !url.startsWith('//') ? url : '/inbox';
}

self.addEventListener('push', (event) => {
  let data = {};
  try {
    data = event.data ? event.data.json() : {};
  } catch (err) {
    data = { title: 'Cognitrix', body: event.data ? event.data.text() : '' };
  }
  event.waitUntil((async () => {
    const windows = await self.clients.matchAll({ type: 'window', includeUncontrolled: true });
    // The open, focused app already shows its own notice.
    if (data.tag !== 'test' && windows.some((client) => client.focused)) return;
    const token = typeof data.action_token === 'string' ? data.action_token : '';
    const actions = token && Array.isArray(data.actions)
      ? data.actions
        .filter((a) => a && (a.action === 'approve' || a.action === 'deny'))
        .map((a) => ({ action: a.action, title: String(a.title || a.action) }))
      : [];
    await self.registration.showNotification(data.title || 'Cognitrix', {
      body: data.body || '',
      tag: data.tag || undefined,
      icon: '/icons/icon-192.png',
      badge: '/icons/icon-192.png',
      actions,
      requireInteraction: Boolean(data.require_interaction),
      data: { url: safeUrl(data.url), token },
    });
  })());
});

async function openApp(url) {
  const windows = await self.clients.matchAll({ type: 'window', includeUncontrolled: true });
  for (const client of windows) {
    if ('focus' in client) {
      await client.focus();
      if ('navigate' in client) await client.navigate(url).catch(() => {});
      return;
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
        badge: '/icons/icon-192.png',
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
  en: { title: 'You’re offline', body: 'Cognitrix can’t reach its server right now. Check your connection; this page tries again by itself when you’re back online.', retry: 'Try again' },
  fr: { title: 'Vous êtes hors ligne', body: 'Cognitrix ne parvient pas à joindre son serveur pour le moment. Vérifiez votre connexion ; cette page réessaie d’elle-même dès que vous êtes de nouveau en ligne.', retry: 'Réessayer' },
  es: { title: 'Sin conexión', body: 'Cognitrix no puede conectar con su servidor ahora mismo. Revisa tu conexión; esta página vuelve a intentarlo sola cuando vuelvas a estar en línea.', retry: 'Reintentar' },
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
</main><script>addEventListener('online',function(){location.reload()})</script></body></html>`;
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
        const preloaded = await event.preloadResponse;
        return preloaded || await fetch(request);
      } catch (err) {
        return offlinePage();
      }
    })());
  }
});
