// The linked browser's connection to the server: the same outgoing socket a
// paired PC keeps. It is what shows this browser as online in Settings and
// carries its switches (Ask about pages, paused). It is open while the side
// panel is, and briefly after a switch changes.

import { cleanSites } from './sites.js';
import { forgetLink, linked, load, powers } from './store.js';

export function socketUrl(server) {
  return `${server.replace(/^http/i, 'ws')}/api/v1/computer/devices/connect`;
}

export function hello(config, version) {
  return {
    type: 'hello', token: config.deviceToken, protocol: 2, client: 'browser', powers: powers(config),
    paused: Boolean(config.paused), sites: cleanSites(config.sites), ask_sites: config.askSites !== false,
    folders: [], version, platform: config.name || 'Browser',
  };
}

/** What the server is told when a switch or the site list changes. */
export function stateOf(config) {
  return {
    type: 'state', powers: powers(config), paused: Boolean(config.paused), sites: cleanSites(config.sites),
    ask_sites: config.askSites !== false, folders: [],
  };
}

/** Keep a connection open until close() is called. onState(online) on changes; onGone() when unlinked. */
/** The close code the server uses when another connection for the same browser took this one's place. */
export const REPLACED = 4000;

export function keepConnected({ version, onState = () => {}, onGone = () => {}, onCall = null, onMessage = () => {} }) {
  let socket = null;
  let closed = false;
  let retry = 2000;
  let timer = null;
  let ping = null;

  const open = async () => {
    if (closed) return;
    const config = await load();
    if (!linked(config)) return;
    try {
      socket = new WebSocket(socketUrl(config.server));
    } catch {
      again();
      return;
    }
    const mine = socket;
    mine.onopen = () => mine.send(JSON.stringify(hello(config, version)));
    mine.onmessage = async (event) => {
      let message = null;
      try {
        message = JSON.parse(event.data);
      } catch {
        return;
      }
      if (message?.type === 'welcome') {
        retry = 2000;
        onState(true);
        clearInterval(ping);
        ping = setInterval(() => {
          if (mine.readyState === WebSocket.OPEN) mine.send(JSON.stringify({ type: 'ping' }));
        }, 25000);
      } else if (message?.type === 'unpaired' || (message?.type === 'error' && message.code === 'revoked')) {
        closed = true;
        if (await forgetLink(config)) onGone();
      } else if (message?.type === 'call') {
        // An agent's tool call (the tab driver answers it), or nothing this browser does.
        let result = { ok: false, error: 'failed', message: 'This browser only shares pages you send.' };
        if (onCall) {
          try {
            result = await onCall(message);
          } catch {
            result = { ok: false, error: 'failed', message: 'The call failed in the browser.' };
          }
        }
        if (mine.readyState === WebSocket.OPEN) mine.send(JSON.stringify({ type: 'result', id: message.id, ...result }));
      } else if (message?.type) {
        onMessage(message);
      }
    };
    mine.onclose = (event) => {
      clearInterval(ping);
      if (socket === mine) socket = null;
      onState(false);
      // Another panel of this browser (a second window) connected: it speaks
      // for the browser now. Reconnecting would only knock it off in turn, so
      // this one waits until it is the panel in use again (`wake`).
      if (event?.code === REPLACED) {
        clearTimeout(timer);
        return;
      }
      again();
    };
    mine.onerror = () => {};
  };

  const again = () => {
    if (closed) return;
    clearTimeout(timer);
    timer = setTimeout(open, retry);
    retry = Math.min(retry * 2, 60000);
  };

  open();
  return {
    /** Tell the server the switches changed. */
    async state() {
      const config = await load();
      if (socket?.readyState === WebSocket.OPEN) {
        socket.send(JSON.stringify(stateOf(config)));
      } else {
        this.wake(); // the hello carries the switches
      }
    },
    /** Say something to the server (Stop pressed in a tab). False when not connected. */
    send(message) {
      if (socket?.readyState !== WebSocket.OPEN) return false;
      socket.send(JSON.stringify(message));
      return true;
    },
    /** Connect now if not connected (the panel came back into use). */
    wake() {
      if (closed || socket) return;
      clearTimeout(timer);
      retry = 2000;
      open();
    },
    close() {
      closed = true;
      clearTimeout(timer);
      clearInterval(ping);
      try {
        socket?.close();
      } catch {
        // already closed
      }
    },
  };
}

/** Connect just long enough to report the switches (used when no panel is open). */
export async function reportOnce(version, wait = 8000) {
  const config = await load();
  if (!linked(config)) return false;
  return new Promise((resolve) => {
    let socket;
    try {
      socket = new WebSocket(socketUrl(config.server));
    } catch {
      resolve(false);
      return;
    }
    const done = (ok) => {
      clearTimeout(timer);
      try {
        socket.close();
      } catch {
        // already closed
      }
      resolve(ok);
    };
    const timer = setTimeout(() => done(false), wait);
    socket.onopen = () => socket.send(JSON.stringify(hello(config, version)));
    socket.onmessage = async (event) => {
      let message = null;
      try {
        message = JSON.parse(event.data);
      } catch {
        return;
      }
      if (message?.type === 'welcome') done(true);
      else if (message?.type === 'unpaired' || message?.type === 'error') {
        if (message.type === 'unpaired' || message.code === 'revoked') await forgetLink(config);
        done(false);
      }
    };
    socket.onerror = () => done(false);
  });
}
