// The world an agent's page script runs in. One is made for each script, apart
// from the page's own scripts and from the driver's helpers, and it ends when
// the tool call does: on its result, its time limit, Stop, Pause, or the
// debugger letting go.
//
// "Ends" has to hold for work the script left waiting (a timer, a fetch, a
// listener), which nothing outside the page can take back once it is set up.
// So everything in this world that could run code later is gated: it only runs
// while the script is alive. That covers every `await` too, because promises
// here are made to go through a gated `then`. As a second line, ending wrecks
// the world's own copies of the page's methods, so anything that did slip
// through fails at its next step instead of pressing something.
//
// `prepare` is stringified and evaluated in that world, so it must stand alone.

/** Set the world up for a script that may live `ms`, and without a beat from
 *  the driver no longer than `stale` ms. Returns the page it belongs to. */
export function prepare(ms, stale) {
  const g = globalThis;
  const apply = Reflect.apply;
  const now = Date.now.bind(Date);
  const deadline = now() + ms;
  let ended = false;
  let beat = now();
  const requests = new Set();
  const alive = () => !ended && now() < deadline && now() - beat < stale;
  const gated = new WeakMap();
  const gate = (fn) => {
    if (typeof fn !== 'function') return fn;
    let out = gated.get(fn);
    if (!out) {
      out = function (...args) {
        return alive() ? apply(fn, this, args) : undefined;
      };
      gated.set(fn, out);
    }
    return out;
  };

  // Promises: `await` normally skips `then` for a plain promise. With another
  // constructor on the prototype it goes through `then`, which is gated here,
  // so nothing resumes after the end whatever it was waiting on.
  const realThen = Promise.prototype.then;
  class Gated extends Promise {}
  Promise.prototype.then = function (onDone, onFail) {
    return apply(realThen, this, [gate(onDone), gate(onFail)]);
  };
  Promise.prototype.constructor = Gated;

  // Timers and the like: the callback only runs while alive. Text to run later is refused.
  for (const name of ['setTimeout', 'setInterval', 'requestAnimationFrame', 'requestIdleCallback', 'queueMicrotask']) {
    const real = g[name];
    if (typeof real !== 'function') continue;
    g[name] = function (fn, ...rest) {
      if (typeof fn !== 'function') throw new TypeError(`${name} needs a function in a page script.`);
      return apply(real, g, [gate(fn), ...rest]);
    };
  }

  // Listeners and observers.
  const add = EventTarget.prototype.addEventListener;
  const remove = EventTarget.prototype.removeEventListener;
  const listener = (fn) => (fn && typeof fn === 'object' && typeof fn.handleEvent === 'function'
    ? gate(fn.handleEvent.bind(fn)) : gate(fn));
  EventTarget.prototype.addEventListener = function (type, fn, options) {
    return apply(add, this, [type, listener(fn), options]);
  };
  EventTarget.prototype.removeEventListener = function (type, fn, options) {
    return apply(remove, this, [type, gated.get(fn) || fn, options]);
  };
  for (const name of Object.getOwnPropertyNames(g)) {
    let made;
    try {
      made = g[name];
    } catch {
      continue;
    }
    if (typeof made !== 'function' || !made.prototype) continue;
    if (/Observer$/.test(name)) {
      g[name] = new Proxy(made, { construct: (target, args) => Reflect.construct(target, [gate(args[0]), ...args.slice(1)]) });
      continue;
    }
    // onclick, onload and the rest: the handler is gated like any listener.
    for (const key of Object.getOwnPropertyNames(made.prototype)) {
      if (!key.startsWith('on')) continue;
      const found = Object.getOwnPropertyDescriptor(made.prototype, key);
      if (!found || !found.set || !found.configurable) continue;
      Object.defineProperty(made.prototype, key, { ...found, set(fn) { apply(found.set, this, [gate(fn)]); } });
    }
  }
  for (const key of Object.getOwnPropertyNames(g)) {
    if (!key.startsWith('on')) continue;
    const found = Object.getOwnPropertyDescriptor(g, key);
    if (found && found.set && found.configurable) Object.defineProperty(g, key, { ...found, set(fn) { apply(found.set, this, [gate(fn)]); } });
  }

  // Requests are cut off at the end as well.
  const realFetch = g.fetch;
  if (typeof realFetch === 'function') {
    g.fetch = function (input, init) {
      const control = new AbortController();
      const outer = init && init.signal;
      if (outer) {
        if (outer.aborted) control.abort();
        else apply(add, outer, ['abort', () => control.abort()]);
      }
      requests.add(control);
      return apply(realFetch, g, [input, { ...(init || {}), signal: control.signal }]);
    };
  }
  if (g.XMLHttpRequest) {
    const send = g.XMLHttpRequest.prototype.send;
    g.XMLHttpRequest.prototype.send = function (...args) {
      requests.add(this);
      return apply(send, this, args);
    };
  }
  // Channels that would keep talking have no place in a script that ends with its call.
  for (const name of ['WebSocket', 'EventSource', 'MessageChannel', 'BroadcastChannel', 'Worker', 'SharedWorker', 'WebTransport', 'RTCPeerConnection']) {
    try {
      delete g[name];
      if (g[name]) g[name] = undefined;
    } catch {
      // not there
    }
  }

  // Ending takes the world's own tools away too, so it keeps what it needs first
  // and loops by index: iterators and `Object` itself are among what goes.
  const names = Object.getOwnPropertyNames;
  const describe = Object.getOwnPropertyDescriptor;
  const define = Object.defineProperty;
  const protoOf = Object.getPrototypeOf;
  const keysOf = Reflect.ownKeys;
  const Fail = Error;
  const seen = new WeakSet([Object.prototype, Function.prototype, Promise.prototype, Gated.prototype]);
  const has = WeakSet.prototype.has;
  const mark = WeakSet.prototype.add;
  const abortFetch = AbortController.prototype.abort;
  const abortXhr = g.XMLHttpRequest ? g.XMLHttpRequest.prototype.abort : null;
  const each = Set.prototype.forEach;
  const dead = () => {
    throw new Fail('This page script has ended.');
  };
  // The page's own interfaces only answer while the script is alive. A callback is
  // already held back by its gate; this is for a script that is still running when its
  // time is up or Stop was pressed (a loop that never lets go): its next touch of the
  // page fails. The language's own objects (Array, Map, JSON) cannot touch a page and
  // are left as they are.
  const LANGUAGE = /^(Object|Function|Array|Number|Boolean|String|Symbol|BigInt|Math|JSON|Reflect|Proxy|Map|Set|WeakMap|WeakSet|WeakRef|FinalizationRegistry|Date|RegExp|Promise|Iterator|AsyncIterator|ArrayBuffer|SharedArrayBuffer|DataView|Atomics|Intl|WebAssembly|globalThis|escape|unescape|eval|isFinite|isNaN|parseFloat|parseInt|decodeURI|decodeURIComponent|encodeURI|encodeURIComponent|\w*Error|\w+Array)$/;
  const guarded = new WeakSet();
  const guard = (fn) => {
    const out = function (...args) {
      if (!alive()) throw new Fail('This page script has ended.');
      return apply(fn, this, args);
    };
    apply(mark, guarded, [out]);
    return out;
  };
  const guardAll = (target) => {
    if (!target || (typeof target !== 'object' && typeof target !== 'function') || apply(has, seen, [target]) || apply(has, guarded, [target])) return;
    apply(mark, guarded, [target]);
    const keys = keysOf(target);
    for (let i = 0; i < keys.length; i += 1) {
      if (keys[i] === 'constructor') continue;
      try {
        const found = describe(target, keys[i]);
        if (!found || !found.configurable) continue;
        if (typeof found.value === 'function') {
          if (!apply(has, guarded, [found.value])) define(target, keys[i], { ...found, value: guard(found.value) });
        } else if (found.get || found.set) {
          define(target, keys[i], { ...found, get: found.get && guard(found.get), set: found.set && guard(found.set) });
        }
      } catch {
        // leave it
      }
    }
  };
  {
    const all = names(g);
    for (let i = 0; i < all.length; i += 1) {
      if (LANGUAGE.test(all[i])) continue;
      let value;
      try {
        value = g[all[i]];
      } catch {
        continue;
      }
      if (typeof value === 'function') guardAll(value.prototype);
      else if (value && typeof value === 'object') guardAll(protoOf(value));
    }
  }
  const wreck = (target) => {
    if (!target || (typeof target !== 'object' && typeof target !== 'function') || apply(has, seen, [target])) return;
    apply(mark, seen, [target]);
    const keys = keysOf(target);
    for (let i = 0; i < keys.length; i += 1) {
      try {
        const found = describe(target, keys[i]);
        if (!found || !found.configurable) continue;
        if (typeof found.value === 'function') define(target, keys[i], { value: dead, configurable: true, writable: true });
        else if (found.get || found.set) define(target, keys[i], { get: dead, set: dead, configurable: true });
      } catch {
        // leave it
      }
    }
  };
  const end = () => {
    if (ended) return;
    ended = true;
    try {
      apply(each, requests, [(request) => {
        try {
          if (abortXhr && request instanceof g.XMLHttpRequest) apply(abortXhr, request, []);
          else apply(abortFetch, request, []);
        } catch {
          // already over
        }
      }]);
    } catch {
      // nothing to cut
    }
    // This world's own copies of click, submit, value and the rest stop working.
    // The page's own scripts have theirs and are not touched. The gated `then`
    // stays: with it nothing waiting ever resumes.
    try {
      const all = names(g);
      const values = [];
      for (let i = 0; i < all.length; i += 1) {
        try {
          values[i] = g[all[i]];
        } catch {
          values[i] = undefined;
        }
      }
      for (let i = 0; i < all.length; i += 1) {
        const value = values[i];
        if (typeof value === 'function') wreck(value.prototype);
        else if (value && typeof value === 'object') wreck(protoOf(value));
      }
      for (let i = 0; i < all.length; i += 1) {
        try {
          const found = describe(g, all[i]);
          if (found && found.configurable && typeof found.value === 'function') define(g, all[i], { value: dead, configurable: true, writable: true });
        } catch {
          // leave it
        }
      }
    } catch {
      // the gates above still hold
    }
  };
  // Run the script and end the world the moment it settles, before anything it left
  // waiting gets a turn. The callbacks here are not gated: they are the driver's.
  const run = (fn) => {
    let going;
    try {
      going = fn();
    } catch (error) {
      end();
      throw error;
    }
    return apply(realThen, going, [(value) => {
      end();
      return value;
    }, (error) => {
      end();
      throw error;
    }]);
  };
  // The driver starts the script through this name, which is gone the moment it is read:
  // by the time any of the script's own code runs there is nothing to find.
  define(g, '__cgxRunOnce', { configurable: true, enumerable: false, get() {
    delete g.__cgxRunOnce;
    return run;
  } });
  // The driver holds these; the script cannot reach them (they are not on the global).
  return { url: String(g.location.href), end, beat: () => { beat = now(); }, alive };
}
