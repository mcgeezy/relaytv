// SPDX-License-Identifier: GPL-3.0-only
'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const ROOT_DIR = path.join(__dirname, '../..');
const UI_DIR = path.join(ROOT_DIR, 'app/relaytv_app/static/ui');
const IDLE_DIR = path.join(ROOT_DIR, 'app/relaytv_app/static/idle');
const OVERLAY_DIR = path.join(ROOT_DIR, 'app/relaytv_app/static/overlay');

const API_CLIENT_JS = fs.readFileSync(path.join(UI_DIR, 'api_client.js'), 'utf8');
const I18N_JS = fs.readFileSync(path.join(UI_DIR, 'i18n.js'), 'utf8');
const REALTIME_JS = fs.readFileSync(path.join(UI_DIR, 'realtime_transport.js'), 'utf8');
const APP_JS = fs.readFileSync(path.join(UI_DIR, 'app.js'), 'utf8');
const APP_JELLYFIN_JS = fs.readFileSync(path.join(UI_DIR, 'jellyfin.js'), 'utf8');

function extractPopstateRegistration(source){
  const marker = "window.addEventListener('popstate',";
  const start = source.indexOf(marker);
  if (start === -1) throw new Error('popstate listener not found in app.js');
  const end = source.indexOf('});', start);
  if (end === -1) throw new Error('popstate listener terminator not found in app.js');
  return source.slice(start, end + 3);
}
const SEERR_JS = fs.readFileSync(path.join(UI_DIR, 'seerr.js'), 'utf8');
const IPTV_JS = fs.readFileSync(path.join(UI_DIR, 'iptv.js'), 'utf8');
const IDLE_HTML = fs.readFileSync(path.join(IDLE_DIR, 'idle.html'), 'utf8');
const IDLE_JS = fs.readFileSync(path.join(IDLE_DIR, 'idle.js'), 'utf8');
const OVERLAY_JS = fs.readFileSync(path.join(OVERLAY_DIR, 'x11_overlay.js'), 'utf8');

function extractFunction(source, name){
  for (const prefix of [`async function ${name}(`, `function ${name}(`]) {
    const start = source.indexOf(prefix);
    if (start === -1) continue;
    let depth = 0;
    let seenBody = false;
    for (let i = start; i < source.length; i++) {
      const ch = source[i];
      if (ch === '{') {
        depth += 1;
        seenBody = true;
      } else if (ch === '}') {
        depth -= 1;
        if (seenBody && depth === 0) return source.slice(start, i + 1);
      }
    }
  }
  throw new Error(`${name} not found`);
}

function createFakeDom(){
  const byId = new Map();
  const docListeners = new Map();

  function makeNode(tag = 'div', id = '', initialClasses = []){
    const classes = new Set(initialClasses);
    const attrs = new Map();
    const listeners = new Map();
    const children = [];
    const el = {
      tagName: String(tag || 'div').toUpperCase(),
      _id: id,
      get id(){ return this._id; },
      set id(val){
        if (this._id && byId.get(this._id) === this) byId.delete(this._id);
        this._id = String(val || '');
        if (this._id) byId.set(this._id, this);
      },
      type: '',
      value: '',
      placeholder: '',
      autocomplete: '',
      spellcheck: false,
      disabled: false,
      textContent: '',
      innerHTML: '',
      dataset: {},
      style: { setProperty(){}, removeProperty(){} },
      parentNode: null,
      children,
      classList: {
        add: (...names) => names.forEach((n) => classes.add(n)),
        remove: (...names) => names.forEach((n) => classes.delete(n)),
        toggle: (n, force) => {
          const on = force === undefined ? !classes.has(n) : !!force;
          if (on) classes.add(n);
          else classes.delete(n);
          return on;
        },
        contains: (n) => classes.has(n),
      },
      get className(){ return Array.from(classes).join(' '); },
      set className(val){
        classes.clear();
        String(val || '').split(/\s+/).filter(Boolean).forEach((c) => classes.add(c));
      },
      setAttribute(name, val){
        attrs.set(name, String(val));
        if (name === 'id') this.id = String(val);
      },
      removeAttribute(name){ attrs.delete(name); },
      getAttribute(name){ return attrs.has(name) ? attrs.get(name) : null; },
      appendChild(child){
        if (!child) return child;
        child.parentNode = el;
        children.push(child);
        if (child.id) byId.set(child.id, child);
        const indexSubtree = (node) => {
          if (node.id) byId.set(node.id, node);
          for (const sub of node.children || []) indexSubtree(sub);
        };
        indexSubtree(child);
        return child;
      },
      append(...nodes){ nodes.forEach((n) => el.appendChild(n)); },
      prepend(...nodes){
        for (let i = nodes.length - 1; i >= 0; i--) {
          const child = nodes[i];
          if (!child) continue;
          child.parentNode = el;
          children.unshift(child);
          if (child.id) byId.set(child.id, child);
        }
      },
      get lastElementChild(){ return children.length ? children[children.length - 1] : null; },
      replaceChildren(...nodes){
        children.length = 0;
        nodes.forEach((n) => el.appendChild(n));
      },
      removeChild(child){
        const idx = children.indexOf(child);
        if (idx >= 0) children.splice(idx, 1);
        child.parentNode = null;
        const dropSubtree = (node) => {
          if (node.id && byId.get(node.id) === node) byId.delete(node.id);
          for (const sub of node.children || []) dropSubtree(sub);
        };
        dropSubtree(child);
        return child;
      },
      remove(){
        if (el.parentNode) el.parentNode.removeChild(el);
      },
      addEventListener(type, fn){
        if (!listeners.has(type)) listeners.set(type, []);
        listeners.get(type).push(fn);
      },
      removeEventListener(type, fn){
        const list = listeners.get(type);
        if (!list) return;
        const idx = list.indexOf(fn);
        if (idx >= 0) list.splice(idx, 1);
      },
      dispatchEvent(type, ev = {}){
        const eventObj = { target: el, preventDefault(){}, stopPropagation(){}, ...ev };
        for (const fn of listeners.get(type) || []) fn(eventObj);
        if (type === 'click' && typeof el.onclick === 'function') el.onclick(eventObj);
      },
      querySelector(){ return null; },
      querySelectorAll(){ return []; },
      focus(){ doc.activeElement = el; },
    };
    if (id) byId.set(id, el);
    return el;
  }

  const body = makeNode('body', 'body');
  const doc = {
    readyState: 'complete',
    activeElement: null,
    documentElement: makeNode('html', 'html'),
    body,
    getElementById: (id) => byId.get(id) || null,
    createElement: (tag) => makeNode(tag),
    querySelector: (sel) => (sel === '.timePanel' ? byId.get('timePanel') || null : null),
    querySelectorAll: () => [],
    addEventListener(type, fn, opts){
      const capture = typeof opts === 'boolean' ? opts : !!(opts && opts.capture);
      if (!docListeners.has(type)) docListeners.set(type, []);
      docListeners.get(type).push({ fn, capture });
    },
    removeEventListener(type, fn, opts){
      const capture = typeof opts === 'boolean' ? opts : !!(opts && opts.capture);
      const list = docListeners.get(type);
      if (!list) return;
      const idx = list.findIndex((entry) => entry.fn === fn && entry.capture === capture);
      if (idx >= 0) list.splice(idx, 1);
    },
    dispatchEvent(type, ev = {}){
      let stopped = false;
      let immediateStopped = false;
      let defaultPrevented = false;
      const eventObj = {
        target: doc,
        ...ev,
        preventDefault(){
          defaultPrevented = true;
          if (typeof ev.preventDefault === 'function') ev.preventDefault();
        },
        stopPropagation(){
          stopped = true;
          if (typeof ev.stopPropagation === 'function') ev.stopPropagation();
        },
        stopImmediatePropagation(){
          stopped = true;
          immediateStopped = true;
          if (typeof ev.stopImmediatePropagation === 'function') ev.stopImmediatePropagation();
        },
      };
      const entries = (docListeners.get(type) || []).slice();
      for (const entry of entries) {
        if (!entry.capture) continue;
        entry.fn(eventObj);
        if (immediateStopped) return !defaultPrevented;
      }
      if (stopped) return !defaultPrevented;
      for (const entry of entries) {
        if (entry.capture) continue;
        entry.fn(eventObj);
        if (immediateStopped || stopped) break;
      }
      return !defaultPrevented;
    },
  };
  return { doc, body, byId, makeNode };
}

function loadApiClient(options = {}){
  const dom = createFakeDom();
  const storageMap = new Map();
  let modalCreates = 0;
  const origCreate = dom.doc.createElement;
  dom.doc.createElement = (tag) => {
    const el = origCreate(tag);
    Object.defineProperty(el, 'id', {
      configurable: true,
      get(){ return el._id; },
      set(v){
        if (v === 'relaytvApiTokenModal') modalCreates += 1;
        if (el._id && dom.byId.get(el._id) === el) dom.byId.delete(el._id);
        el._id = String(v || '');
        if (el._id) dom.byId.set(el._id, el);
      },
    });
    return el;
  };

  const win = {
    location: options.location || { href: 'http://127.0.0.1:8787/ui', origin: 'http://127.0.0.1:8787' },
    localStorage: {
      getItem: (k) => (storageMap.has(k) ? storageMap.get(k) : null),
      setItem: (k, v) => storageMap.set(k, String(v)),
      removeItem: (k) => storageMap.delete(k),
    },
    document: dom.doc,
    fetch: options.fetch,
    prompt: options.prompt,
  };
  const apiMod = require(path.join(UI_DIR, 'api_client.js'));
  const client = apiMod.createApiClient({
    window: win,
    document: dom.doc,
    fetch: options.fetch,
  });
  return {
    dom,
    win,
    client,
    storageMap,
    getModalCreateCount: () => modalCreates,
  };
}

test('RelayTvApi queues 4 concurrent 401 responses behind 1 WebView-safe modal and retries all', async () => {
  const calls = [];
  const env = loadApiClient({
    fetch: async (url, init) => {
      const auth = init && init.headers ? init.headers.get('Authorization') : null;
      calls.push({ url: String(url), auth });
      if (auth === 'Bearer shared-secret') {
        return { ok: true, status: 200, headers: new Headers(), json: async () => ({ url: String(url) }) };
      }
      return {
        ok: false,
        status: 401,
        headers: new Headers({ 'www-authenticate': 'Bearer realm="relaytv"' }),
        json: async () => ({ detail: 'api token required' }),
      };
    },
  });

  const pStatus = env.client.fetch('/status');
  const pSettings = env.client.fetch('/settings');
  const pQueue = env.client.fetch('/queue');
  const pPeers = env.client.fetch('/peers');

  // Allow initial 401s to settle and open the shared modal
  await new Promise((r) => setImmediate(r));
  await new Promise((r) => setImmediate(r));

  assert.equal(env.getModalCreateCount(), 1, '4 concurrent 401s must open only 1 modal');
  const modal = env.dom.byId.get('relaytvApiTokenModal');
  assert.ok(modal, 'token modal should be present in DOM');
  const input = env.dom.byId.get('relaytvApiTokenModalInput');
  assert.equal(input.type, 'password');

  input.value = 'shared-secret';
  input.dispatchEvent('keydown', { key: 'Enter' });

  const results = await Promise.all([pStatus, pSettings, pQueue, pPeers]);
  assert.deepEqual(results.map((r) => r.status), [200, 200, 200, 200]);
  assert.equal(env.storageMap.get('relaytv_api_token'), 'shared-secret');
  assert.equal(env.dom.byId.get('relaytvApiTokenModal'), undefined, 'modal must be removed after submit');
  assert.equal(calls.filter((c) => c.auth === 'Bearer shared-secret').length, 4);
});

test('RelayTvApi preserves AbortSignal across 401 prompt wait and cancels aborted retries', async () => {
  const retryCalls = [];
  const initialCalls = [];
  const env = loadApiClient({
    fetch: async (url, init) => {
      const auth = init && init.headers ? init.headers.get('Authorization') : null;
      if (auth) {
        retryCalls.push({ url: String(url), signal: init.signal });
        return { ok: true, status: 200, headers: new Headers(), json: async () => ({ ok: true }) };
      }
      initialCalls.push({ url: String(url), signal: init && init.signal });
      return {
        ok: false,
        status: 401,
        headers: new Headers({ 'www-authenticate': 'Bearer realm="relaytv"' }),
        json: async () => ({ detail: 'api token required' }),
      };
    },
  });

  // 1. Pre-aborted signal rejects before hitting transport
  const preAborted = new AbortController();
  preAborted.abort();
  await assert.rejects(
    () => env.client.fetch('/play', { method: 'POST', signal: preAborted.signal }),
    (err) => err && err.name === 'AbortError',
  );
  assert.equal(initialCalls.length, 0);

  // 2. Two concurrent 401 requests: ac1 aborts while modal is open, ac2 stays active
  const ac1 = new AbortController();
  const ac2 = new AbortController();
  const p1 = env.client.fetch('/play', { method: 'POST', signal: ac1.signal });
  const p2 = env.client.fetch('/next', { method: 'POST', signal: ac2.signal });

  await new Promise((r) => setImmediate(r));
  await new Promise((r) => setImmediate(r));
  assert.ok(env.dom.byId.get('relaytvApiTokenModal'));

  ac1.abort();
  await assert.rejects(p1, (err) => err && err.name === 'AbortError');

  // Submit token for remaining non-aborted request
  const input = env.dom.byId.get('relaytvApiTokenModalInput');
  input.value = 'valid-token';
  env.dom.byId.get('relaytvApiTokenSubmitBtn').dispatchEvent('click');

  const res2 = await p2;
  assert.equal(res2.status, 200);
  assert.equal(retryCalls.length, 1, 'aborted request must NOT fire retry fetch');
  assert.equal(retryCalls[0].url, '/next');
  assert.equal(retryCalls[0].signal, ac2.signal, 'active AbortSignal must be preserved on retry');
});

test('RelayTvApi attaches Authorization header only to same-origin URLs', async () => {
  const seen = [];
  const env = loadApiClient({
    fetch: async (url, init) => {
      const auth = init && init.headers ? init.headers.get('Authorization') : null;
      seen.push({ url: String(url), auth });
      return { ok: true, status: 200, headers: new Headers(), json: async () => ({ ok: true }) };
    },
  });
  env.client.setToken('local-secret-token');

  await env.client.fetch('/status');
  await env.client.fetch('http://127.0.0.1:8787/queue');
  await env.client.fetch(new URL('/peers', 'http://127.0.0.1:8787'));
  await env.client.fetch('https://evil.example/api');
  await env.client.fetch('//evil.example/steal');
  await env.client.fetch('http://127.0.0.1:9999/other-port');

  assert.equal(seen[0].auth, 'Bearer local-secret-token');
  assert.equal(seen[1].auth, 'Bearer local-secret-token');
  assert.equal(seen[2].auth, 'Bearer local-secret-token');
  assert.equal(seen[3].auth, null);
  assert.equal(seen[4].auth, null);
  assert.equal(seen[5].auth, null);
});

test('RelayTvApi separates per-attempt timeoutMs from modal wait and caller AbortSignal', async () => {
  // 1. Slow modal wait (120ms) survives 50ms per-attempt timeoutMs, and retry gets a fresh 50ms timeout
  const attempts = [];
  let retryDelayMs = 5;
  const env = loadApiClient({
    fetch: (url, init) => new Promise((resolve, reject) => {
      const auth = init && init.headers ? init.headers.get('Authorization') : null;
      const sig = init && init.signal;
      attempts.push({ url: String(url), auth, signal: sig, hasTimeoutProp: !!(init && 'timeoutMs' in init) });
      if (sig && sig.aborted) {
        const err = new Error('aborted');
        err.name = 'AbortError';
        reject(err);
        return;
      }
      if (auth === 'Bearer slow-modal-token') {
        const timer = setTimeout(() => {
          resolve({ ok: true, status: 200, headers: new Headers(), json: async () => ({ ok: true }) });
        }, retryDelayMs);
        if (sig && typeof sig.addEventListener === 'function') {
          sig.addEventListener('abort', () => {
            clearTimeout(timer);
            const err = new Error('aborted');
            err.name = 'AbortError';
            reject(err);
          }, { once: true });
        }
        return;
      }
      resolve({
        ok: false,
        status: 401,
        headers: new Headers({ 'www-authenticate': 'Bearer realm="relaytv"' }),
        json: async () => ({ detail: 'api token required' }),
      });
    }),
  });

  const pSlowModal = env.client.fetch('/play', { method: 'POST', timeoutMs: 50 });
  await new Promise((r) => setTimeout(r, 120));
  assert.ok(env.dom.byId.get('relaytvApiTokenModal'), 'modal must stay open beyond 50ms attempt timeout');
  const input = env.dom.byId.get('relaytvApiTokenModalInput');
  input.value = 'slow-modal-token';
  env.dom.byId.get('relaytvApiTokenSubmitBtn').dispatchEvent('click');

  const res = await pSlowModal;
  assert.equal(res.status, 200);
  assert.equal(attempts.length, 2);
  assert.equal(attempts[0].hasTimeoutProp, false);
  assert.equal(attempts[1].hasTimeoutProp, false);
  assert.notEqual(attempts[1].signal, attempts[0].signal, 'retry must use a fresh AbortSignal');

  // 2. Retry that actually hangs > 50ms rejects with timedOut AbortError
  env.client.clearToken();
  retryDelayMs = 150;
  const pSlowRetry = env.client.fetch('/play', { method: 'POST', timeoutMs: 50 });
  await new Promise((r) => setImmediate(r));
  await new Promise((r) => setImmediate(r));
  const input2 = env.dom.byId.get('relaytvApiTokenModalInput');
  input2.value = 'slow-modal-token';
  env.dom.byId.get('relaytvApiTokenSubmitBtn').dispatchEvent('click');
  await assert.rejects(pSlowRetry, (err) => err && err.name === 'AbortError' && err.timedOut === true);

  // 3. Explicit caller AbortSignal still aborts pending modal wait even with long timeoutMs
  env.client.clearToken();
  const callerAc = new AbortController();
  const callsBeforeAbort = attempts.length;
  const pCancelled = env.client.fetch('/next', { method: 'POST', signal: callerAc.signal, timeoutMs: 5000 });
  await new Promise((r) => setImmediate(r));
  await new Promise((r) => setImmediate(r));
  callerAc.abort();
  await assert.rejects(pCancelled, (err) => err && err.name === 'AbortError');
  assert.equal(attempts.length, callsBeforeAbort + 1, 'aborted caller signal must not retry');
});

test('RelayTvApi reports a bearer challenge once, before the prompt, without changing the request', async () => {
  let respond;
  const seen = [];
  const env = loadApiClient({fetch: async (url, init) => { seen.push(init); return respond(init); }});
  const reply = (status, headers = {}) => ({ok: status < 400, status, headers: new Headers(headers), json: async () => ({})});
  const challenge = () => reply(401, {'www-authenticate': 'Bearer realm="relaytv"'});
  const modal = () => env.dom.byId.get('relaytvApiTokenModal');
  const modalAtCall = [];
  const onAuthChallenge = () => { modalAtCall.push(!!modal()); throw new Error('caller bug'); };

  // Only a bearer challenge counts.
  for (const answer of [reply(200), reply(401), reply(403)]) {
    respond = () => answer;
    assert.equal((await env.client.fetch('/tv/traffic', {timeoutMs: 5000, onAuthChallenge})).status, answer.status);
  }
  assert.deepEqual(modalAtCall, []);

  respond = (init) => (init.headers && init.headers.get('Authorization') === 'Bearer good' ? reply(200) : challenge());
  const pending = env.client.fetch('/tv/traffic', {cache: 'no-store', timeoutMs: 5000, onAuthChallenge});
  await new Promise((r) => setImmediate(r));
  await new Promise((r) => setImmediate(r));
  assert.ok(modal(), 'a throwing callback does not stop the prompt');
  assert.deepEqual(modalAtCall, [false], 'told before the prompt opened');
  env.dom.byId.get('relaytvApiTokenModalInput').value = 'good';
  env.dom.byId.get('relaytvApiTokenSubmitBtn').dispatchEvent('click');
  assert.equal((await pending).status, 200);
  assert.equal(modalAtCall.length, 1);
  assert.equal(seen.at(-1).cache, 'no-store');
  assert.ok(seen.every((init) => !('onAuthChallenge' in init)), 'the option stays inside the client');
});

test('RelayTvApi preserves newer concurrent token on retry 401 and stops Escape propagation in modal', async () => {
  // 1. Concurrent token update must not be wiped if an older retry returns 401
  let releaseRetry;
  let envRef;
  envRef = loadApiClient({
    fetch: (_url, init) => new Promise((resolve) => {
      const auth = init && init.headers ? init.headers.get('Authorization') : null;
      if (auth === 'Bearer token-A') {
        releaseRetry = () => resolve({ ok: false, status: 401, headers: new Headers() });
        return;
      }
      resolve({
        ok: false,
        status: 401,
        headers: new Headers({ 'www-authenticate': 'Bearer realm="relaytv"' }),
      });
    }),
  });

  const pReq = envRef.client.fetch('/settings', { method: 'POST' });
  await new Promise((r) => setImmediate(r));
  await new Promise((r) => setImmediate(r));
  envRef.dom.byId.get('relaytvApiTokenModalInput').value = 'token-A';
  envRef.dom.byId.get('relaytvApiTokenSubmitBtn').dispatchEvent('click');
  await new Promise((r) => setImmediate(r));

  envRef.client.setToken('token-B');
  releaseRetry();
  await pReq;
  assert.equal(envRef.client.getToken(), 'token-B', 'stale token-A 401 must not clear newer token-B');

  // 2. Capture-phase Escape inside token modal stops propagation to underlying document keydown handlers
  let underlyingEscapes = 0;
  const envModal = loadApiClient({
    fetch: async () => ({
      ok: false,
      status: 401,
      headers: new Headers({ 'www-authenticate': 'Bearer realm="relaytv"' }),
    }),
  });
  envModal.dom.doc.addEventListener('keydown', (e) => {
    if (e && e.key === 'Escape') underlyingEscapes += 1;
  });

  const pModal = envModal.client.fetch('/pause', { method: 'POST' });
  await new Promise((r) => setImmediate(r));
  await new Promise((r) => setImmediate(r));
  assert.ok(envModal.dom.byId.get('relaytvApiTokenModal'));

  let stopCalls = 0;
  let immediateCalls = 0;
  let preventCalls = 0;
  envModal.dom.doc.dispatchEvent('keydown', {
    key: 'Escape',
    preventDefault(){ preventCalls += 1; },
    stopPropagation(){ stopCalls += 1; },
    stopImmediatePropagation(){ immediateCalls += 1; },
  });
  await pModal;
  assert.equal(preventCalls, 1);
  assert.equal(stopCalls, 1);
  assert.equal(immediateCalls, 1);
  assert.equal(underlyingEscapes, 0, 'Escape inside token modal must not leak to underlying document handlers');
});

test('app.js, seerr.js, and jellyfin.js timeout helpers delegate timeoutMs cleanly to RelayTvApi.fetch', async () => {
  const seenCalls = [];
  const fakeApi = {
    fetch: async (url, opts) => {
      seenCalls.push({ url: String(url), opts: opts || {} });
      if (String(url).includes('/jf-timeout')) {
        const err = new Error('aborted');
        err.name = 'AbortError';
        err.timedOut = true;
        throw err;
      }
      return { ok: true, status: 200, json: async () => ({ ok: true }) };
    },
  };

  // app.js _fetchWithTimeout
  const appCtx = vm.createContext({
    AbortController,
    Number,
    Object,
    window: { RelayTvApi: fakeApi },
    fetch: () => { throw new Error('raw fetch should not be called directly'); },
  });
  vm.runInContext(extractFunction(APP_JS, '_fetchWithTimeout'), appCtx);
  await appCtx._fetchWithTimeout('/status', { cache: 'no-store' }, 5000);
  assert.equal(seenCalls.at(-1).opts.timeoutMs, 5000);
  assert.equal(seenCalls.at(-1).opts.signal, undefined);

  // seerr.js _seerrFetchJson
  const seerrCtx = vm.createContext({
    Number,
    Object,
    __SEERR_TIMEOUT_MS: 8000,
    window: { RelayTvApi: fakeApi },
    _seerrFetch: () => { throw new Error('_seerrFetch fallback should not run'); },
    _seerrErrorMessage: (_b, s) => `HTTP ${s}`,
  });
  vm.runInContext(extractFunction(SEERR_JS, '_seerrFetchJson'), seerrCtx);
  const callerAc = new AbortController();
  await seerrCtx._seerrFetchJson('/seerr/discover', callerAc);
  assert.equal(seenCalls.at(-1).opts.timeoutMs, 8000);
  assert.equal(seenCalls.at(-1).opts.signal, callerAc.signal);

  // jellyfin.js _jfFetchWithTimeout
  const jfCtx = vm.createContext({
    AbortController,
    Number,
    Math,
    String,
    Object,
    Error,
    __JF_REQ_TIMEOUT_MS: 12000,
    window: { RelayTvApi: fakeApi },
    _t: (_k, _v, fb) => fb,
  });
  vm.runInContext(extractFunction(APP_JELLYFIN_JS, '_jfFetchWithTimeout'), jfCtx);
  await jfCtx._jfFetchWithTimeout('/jellyfin/items', {}, 6500);
  assert.equal(seenCalls.at(-1).opts.timeoutMs, 6500);
  await assert.rejects(
    () => jfCtx._jfFetchWithTimeout('/jf-timeout', {}, 4000),
    /Request timed out \(4s\)/,
  );
});

test('seerr.js and iptv.js reconcile __uiNavDepth and history on {force: true} shell close', async () => {
  const dom = createFakeDom();
  for (const id of [
    'seerrShell', 'seerrOpenBtn', 'seerrBackBtn', 'seerrDetail', 'seerrDetailBackdrop',
    'seerrConnectBackdrop', 'seerrSearchInput', 'seerrRequestFilter', 'seerrGrid',
    'seerrMoreBtn', 'seerrBrowseStatus', 'seerrConnection',
    'iptvShell', 'iptvOpenBtn', 'iptvBackBtn', 'iptvStatus',
    'iptvBrowsePanel', 'iptvDiscoverPanel', 'iptvSourcesPanel',
    'iptvChannelGrid', 'iptvDiscoverGrid', 'iptvMoreBtn', 'iptvDiscoverMoreBtn',
    'iptvDiscoverSearch', 'iptvDiscoverGroup', 'iptvSearch',
    'iptvSourceList', 'iptvAddCard', 'iptvDirectoryGrid',
  ]) {
    dom.makeNode('div', id, id.endsWith('Shell') || id.endsWith('Detail') || id.endsWith('Backdrop') ? ['hidden'] : []);
  }

  const historyCalls = [];
  const winListeners = new Map();
  const ctx = vm.createContext({
    AbortController,
    URL,
    URLSearchParams,
    Set,
    Map,
    Array,
    Object,
    String,
    Number,
    Boolean,
    JSON,
    Promise,
    Error,
    console,
    Date,
    document: dom.doc,
    requestAnimationFrame: (cb) => cb(),
    setTimeout: () => 1,
    clearTimeout() {},
    setInterval: () => 1,
    clearInterval() {},
    __uiNavDepth: 0,
    __uiNavPendingForcePops: 0,
    _uiPushLayer(){ ctx.__uiNavDepth += 1; },
    history: {
      back(){
        historyCalls.push('back');
        for (const fn of winListeners.get('popstate') || []) fn();
      },
      go(n){
        historyCalls.push(['go', n]);
        for (const fn of winListeners.get('popstate') || []) fn();
      },
    },
    window: {
      addEventListener(type, fn){
        if (!winListeners.has(type)) winListeners.set(type, []);
        winListeners.get(type).push(fn);
      },
      confirm: () => true,
    },
    fetch: async (url) => {
      const u = String(url);
      if (u === '/integrations/seerr/status') {
        return { ok: true, status: 200, json: async () => ({ enabled: true, configured: true, reachable: true, request_mode: 'shared_admin' }) };
      }
      if (u === '/settings') {
        return { ok: true, status: 200, json: async () => ({ iptv_enabled: true }) };
      }
      if (u.startsWith('/seerr/item/')) {
        return { ok: true, status: 200, json: async () => ({ media_type: 'movie', media_id: 1, title: 'Movie', genres: [] }) };
      }
      return { ok: true, status: 200, json: async () => ({ results: [], items: [], total: 0, has_more: false, groups: [] }) };
    },
  });

  // Wire the REAL popstate handler extracted from app.js
  ctx.closedLayers = 0;
  ctx._uiCloseTopLayerFromNav = () => { ctx.closedLayers += 1; };
  vm.runInContext(extractPopstateRegistration(APP_JS), ctx, { filename: 'app-popstate.js' });

  vm.runInContext(SEERR_JS, ctx, { filename: 'seerr.js' });
  vm.runInContext(IPTV_JS, ctx, { filename: 'iptv.js' });
  ctx.bindSeerrUi();
  await new Promise((r) => setImmediate(r));

  // Open Seerr shell + detail => depth 2
  await ctx.openSeerrShell();
  await ctx.openSeerrDetail('movie', 1, 'Movie');
  assert.equal(ctx.__uiNavDepth, 2);
  assert.equal(ctx.window.relaytvSeerr.isOpen(), true);
  assert.equal(ctx.window.relaytvSeerr.isDetailOpen(), true);

  // Force-close Seerr shell => depth back to 0 and history.go(-2) fired cleanly without double-decrement
  ctx.closeSeerrShell({ force: true });
  assert.equal(ctx.window.relaytvSeerr.isOpen(), false);
  assert.equal(ctx.window.relaytvSeerr.isDetailOpen(), false);
  assert.equal(ctx.__uiNavDepth, 0);
  assert.equal(ctx.__uiNavPendingForcePops, 0);
  assert.equal(ctx.closedLayers, 0);
  assert.deepEqual(historyCalls.at(-1), ['go', -2]);

  // Open IPTV shell => depth 1, then force-close => depth 0
  historyCalls.length = 0;
  await dom.byId.get('iptvOpenBtn').dispatchEvent('click');
  assert.equal(ctx.window.relaytvIptv.isOpen(), true);
  assert.equal(ctx.__uiNavDepth, 1);

  ctx.window.relaytvIptv.close({ force: true });
  assert.equal(ctx.window.relaytvIptv.isOpen(), false);
  assert.equal(ctx.__uiNavDepth, 0);
  assert.equal(ctx.__uiNavPendingForcePops, 0);
  assert.equal(historyCalls.at(-1), 'back');
});

test('boot deduplication avoids duplicate GET /status and GET /settings requests', async () => {
  // 1. primeRemoteVolumeSlider awaits in-flight refresh instead of issuing a duplicate /status
  let statusFetches = 0;
  let renderedVol = null;
  let resolveStatus;
  const volCtx = vm.createContext({
    Number,
    fetch: async (url) => {
      if (String(url) === '/status') statusFetches += 1;
      return { ok: true, status: 200, json: async () => ({ volume: 65 }) };
    },
    __lastStatus: null,
    __refreshInFlight: new Promise((r) => { resolveStatus = r; }),
    _renderRemoteVolume(v){ renderedVol = v; },
    window: {},
  });
  vm.runInContext(extractFunction(APP_JS, 'primeRemoteVolumeSlider'), volCtx);

  const primePromise = volCtx.primeRemoteVolumeSlider();
  resolveStatus({ volume: 77 });
  await primePromise;
  assert.equal(statusFetches, 0, 'primeRemoteVolumeSlider must reuse __refreshInFlight instead of fetching /status');
  assert.equal(renderedVol, 77);

  // 2. iptv.js skips duplicate boot /settings when app.js manages boot
  const dom = createFakeDom();
  for (const id of ['iptvOpenBtn', 'iptvShell', 'setIptvEnabled']) dom.makeNode('div', id);
  let settingsFetches = 0;
  const iptvCtx = vm.createContext({
    URLSearchParams,
    Set,
    document: dom.doc,
    window: { __relaytvAppManagesBoot: true },
    fetch: async (url) => {
      if (String(url) === '/settings') settingsFetches += 1;
      return { ok: true, status: 200, json: async () => ({ iptv_enabled: true }) };
    },
  });
  vm.runInContext(IPTV_JS, iptvCtx, { filename: 'iptv.js' });
  await new Promise((r) => setImmediate(r));
  assert.equal(settingsFetches, 0, 'iptv.js must not issue duplicate /settings fetch when app.js manages boot');

  // 3. iptvUpdateLaunch does not overwrite setIptvEnabled checkbox while Settings modal is open
  const settingsBackdrop = dom.makeNode('div', 'settingsBackdrop'); // no 'hidden' class => open
  const checkbox = dom.byId.get('setIptvEnabled');
  checkbox.checked = false;
  iptvCtx.window.iptvUpdateLaunch({ iptv_enabled: true });
  assert.equal(checkbox.checked, false, 'background status must not overwrite checkbox while settings modal is open');
  settingsBackdrop.classList.add('hidden');
  iptvCtx.window.iptvUpdateLaunch({ iptv_enabled: true });
  assert.equal(checkbox.checked, true);
});

function idlePointer({ managed = true, embedded = false, mode = 'autohide' } = {}){
  const { doc, body, makeNode } = createFakeDom();
  const button = makeNode('button', 'idleDismissBtn');
  button.hidden = true;
  button.tabIndex = -1;
  button.setAttribute('aria-hidden', 'true');
  if (mode !== 'visible') body.classList.add('cursor-hidden');
  const window = makeNode('window');
  window.self = window;
  window.top = embedded ? {} : window;
  const timers = new Map();
  const posts = [];
  vm.runInNewContext(IDLE_JS, {
    window, document: doc, AbortController,
    __I18N_BOOTSTRAP__: {}, __IDLE_CATALOG__: {}, __CLOCK_OFFSET_MINUTES__: 0, __SERVER_NOW_MS__: 0,
    __IDLE_MANAGED_KIOSK__: managed, __CURSOR_MODE__: mode, __CURSOR_AUTOHIDE_MS__: 725,
    __IDLE_DISMISS_ENABLED__: true, __IDLE_DISMISS_TOKEN__: 'kiosk-token',
    setInterval(){},
    setTimeout(fn, ms){ timers.set(fn, ms); return fn; },
    clearTimeout(fn){ timers.delete(fn); },
    fetch(url, options){
      return new Promise((resolve, reject) => {
        if (options?.method !== 'POST') return;
        posts.push({ url, options, resolve });
        options.signal.addEventListener('abort', () => reject(new Error('aborted')));
      });
    },
  });
  function expire(ms){
    const entries = [...timers].filter(([, delay]) => delay === ms);
    assert.equal(entries.length, 1);
    timers.delete(entries[0][0]);
    entries[0][0]();
  }
  return {
    button, posts, expire, timers,
    hidden: () => body.classList.contains('cursor-hidden'),
    move: (x, type = 'mousemove') => window.dispatchEvent(type, { clientX: x, clientY: 40 }),
  };
}

test('managed idle hides the cursor and removes the dismiss button from focus after inactivity', () => {
  const { button, hidden, move, expire, timers } = idlePointer();
  assert.ok(hidden() && button.hidden);
  move(0, 'pointermove');
  move(0);
  assert.ok(hidden() && button.hidden);
  assert.equal(timers.size, 0);
  move(80);
  assert.ok(!hidden() && !button.hidden);
  assert.equal(button.getAttribute('aria-hidden'), null);
  assert.equal(button.tabIndex, 0);
  const first = [...timers.keys()];
  move(80, 'pointermove');
  assert.deepEqual([...timers.keys()], first);
  move(81, 'pointermove');
  assert.ok(!timers.has(first[0]));
  expire(725);
  assert.ok(hidden() && button.hidden);
  assert.equal(button.getAttribute('aria-hidden'), 'true');
  assert.equal(button.tabIndex, -1);
  move(81);
  assert.ok(hidden() && button.hidden);
});

test('idle iframe and preview leave cursor ownership to the host, and kiosk respects overrides', () => {
  for (const options of [{ embedded: true }, { managed: false }, { mode: 'hidden' }]) {
    const surface = idlePointer(options);
    surface.move(0);
    surface.move(100);
    assert.equal(surface.hidden(), options.mode === 'hidden');
    assert.ok(surface.button.hidden);
    surface.button.dispatchEvent('click');
    assert.equal(surface.posts.length, 0);
  }
  const visible = idlePointer({ mode: 'visible' });
  visible.move(0);
  assert.ok(!visible.hidden() && visible.button.hidden);
  visible.move(40);
  assert.ok(!visible.button.hidden);
  visible.expire(725);
  assert.ok(!visible.hidden() && visible.button.hidden);
});

test('kiosk dismiss debounces, retries after HTTP failure and timeout, and stays hidden on success', async () => {
  const { button, posts, move, expire } = idlePointer();
  move(0);
  move(80);
  button.dispatchEvent('click');
  assert.ok(button.hidden);
  move(81);
  assert.ok(button.hidden);
  button.dispatchEvent('click');
  assert.equal(posts.length, 1);
  assert.equal(posts[0].url, '/x11/overlay/dismiss');
  assert.equal(posts[0].options.headers['X-RelayTV-Dismiss-Token'], 'kiosk-token');
  assert.equal(posts[0].options.redirect, 'error');
  posts[0].resolve({ ok: false });
  await new Promise(setImmediate);
  move(82);
  button.dispatchEvent('click');
  assert.equal(posts.length, 2);
  expire(4000);
  await new Promise(setImmediate);
  move(83);
  button.dispatchEvent('click');
  assert.equal(posts.length, 3);
  posts[2].resolve({ ok: true });
  await new Promise(setImmediate);
  move(84);
  assert.ok(button.hidden);
});

test('idle.html loads i18n.js and idle.js guards concurrent refresh() and routes weather via /idle/weather', async () => {
  const i18nIdx = IDLE_HTML.indexOf('/static/ui/i18n.js');
  const inlineIdx = IDLE_HTML.indexOf('__IDLE_JS__');
  assert.ok(i18nIdx >= 0 && i18nIdx < inlineIdx, 'idle.html must load i18n.js before idle.js');

  const dom = createFakeDom();
  for (const id of [
    'clock', 'date', 'urls', 'now', 'idleDeviceName', 'idleFooterMeta',
    'idleQrWrap', 'idleQrImg', 'idleQrLabel', 'weatherHeroPanel', 'forecastStrip', 'timePanel',
  ]) {
    dom.makeNode('div', id);
  }
  const fetched = [];
  let resolveStatus;
  let statusCalls = 0;
  let clockFormat = '24h';
  let settingsOk = true;
  let now = Date.UTC(2026, 11, 29, 13, 24, 10);
  let clockFormatterCount = 0;
  let clockFormats = 0;

  const idleSource = IDLE_JS
    .replace('__IDLE_MANAGED_KIOSK__', 'false')
    .replace('__I18N_BOOTSTRAP__', JSON.stringify({
      locale: 'en',
      clock_format: '24h',
      supported: [{ code: 'en', dir: 'ltr' }],
      messages: { 'tv.idle.status_idle': 'Idle', 'tv.idle.dashboard_subtitle': 'RelayTV Idle Dashboard', 'tv.idle.scan_qr_alt': 'Scan QR' },
    }))
    .replace('__IDLE_CATALOG__', '{}')
    .replace('__CLOCK_OFFSET_MINUTES__', '0')
    .replace('__SERVER_NOW_MS__', String(now));

  const sandbox = {
    window: { document: dom.doc, matchMedia: () => ({ matches: false }), RELAYTV_I18N: null },
    document: dom.doc,
    Intl: Object.assign(Object.create(Intl), {
      DateTimeFormat: function(locale, options){
        const formatter = new Intl.DateTimeFormat(locale, options);
        if (options?.timeZone !== 'UTC' || options.weekday === 'short') return formatter;
        clockFormatterCount += 1;
        return {format(date){ clockFormats += 1; return formatter.format(date); }};
      },
    }),
    Date: class extends Date { static now(){ return now; } },
    Map,
    Set,
    Number,
    String,
    Object,
    Array,
    Math,
    Promise,
    Error,
    encodeURIComponent,
    setInterval: () => 1,
    setTimeout: () => 1,
    clearTimeout: () => {},
    fetch: (url) => {
      const u = String(url);
      fetched.push(u);
      if (u === '/status') {
        statusCalls += 1;
        return new Promise((r) => { resolveStatus = r; });
      }
      if (u === '/settings') {
        return Promise.resolve({
          ok: settingsOk,
          json: async () => ({ device_name: 'TV', clock_format: clockFormat, idle_panels: { weather: { enabled: true } } }),
        });
      }
      if (u === '/idle/weather') {
        return Promise.resolve({
          ok: true,
          json: async () => ({
            current: { temperature_2m: 71, apparent_temperature: 70, wind_speed_10m: 5, weather_code: 0, is_day: 1 },
            daily: { time: ['2026-12-05'], temperature_2m_max: [75], temperature_2m_min: [55], weather_code: [0], precipitation_probability_max: [0], wind_speed_10m_max: [8] },
          }),
        });
      }
      return Promise.resolve({ ok: true, json: async () => ({ public_urls: [] }) });
    },
  };
  sandbox.globalThis = sandbox;
  sandbox.window.fetch = sandbox.fetch;
  vm.createContext(sandbox);
  vm.runInContext(I18N_JS, sandbox, { filename: 'i18n.js' });
  vm.runInContext(idleSource, sandbox, { filename: 'idle.js' });

  assert.equal(typeof sandbox.window.RelayTvI18n, 'object');
  assert.equal(sandbox.window.RelayTvI18n.t('tv.idle.status_idle'), 'Idle');

  // Initial refresh() already triggered on boot; calling refresh() again while in-flight coalesces
  const p1 = sandbox.refresh();
  const p2 = sandbox.refresh();
  assert.equal(statusCalls, 1, 'refreshInFlight guard must prevent overlapping /status fetches');
  resolveStatus({ ok: true, json: async () => ({ state: 'idle', playing: false }) });
  await Promise.all([p1, p2]);

  assert.equal(fetched.includes('/idle/weather'), true, 'weather must route through /idle/weather first');
  assert.equal(fetched.some((u) => u.includes('api.open-meteo.com')), false);

  assert.equal(dom.byId.get('clock').textContent, '13:24');
  assert.equal(clockFormatterCount, 2);
  now += 1000;
  sandbox.tick();
  assert.equal(clockFormats, 2, 'same-minute ticks must skip formatting');
  now += 3000;
  clockFormat = '12h';
  const refreshed = sandbox.refresh();
  resolveStatus({ok:true, json:async () => ({state:'idle'})});
  await refreshed;
  assert.match(dom.byId.get('clock').textContent, /^1:24\sPM$/, 'settings must update the clock within the same minute');
  assert.equal(clockFormatterCount, 4);
  now += 60000;
  sandbox.tick();
  assert.match(dom.byId.get('clock').textContent, /^1:25\sPM$/);
  assert.equal(clockFormatterCount, 4, 'minute changes must reuse formatters');

  settingsOk = false;
  clockFormat = '24h';
  const failed = sandbox.refresh();
  resolveStatus({ok:true, json:async () => ({state:'idle'})});
  await failed;
  assert.match(dom.byId.get('clock').textContent, /^1:25\sPM$/, 'a failed settings response must leave the last good clock settings in place');
});

test('x11_overlay.js consumes WS playback_state, pauses HTTP polling, and recovers after reconnect', async () => {
  const dom = createFakeDom();
  dom.makeNode('div', 'toasts');
  const frameNavigations = [];
  const frame = {
    get src(){ return frameNavigations.at(-1) || 'about:blank'; },
    set src(value){ frameNavigations.push(value); },
  };
  dom.doc.querySelector = selector => selector === '.idleFrame' ? frame : null;
  const timers = new Map();
  let nextTimer = 1;
  const pollUrls = [];
  const reports = [];
  const sockets = [];
  const eventSources = [];
  let fallbackState = {state:'playing', playing:true, idle_dashboard_enabled:true};
  let deferFast = false;
  let finishFast;

  class FakeWebSocket {
    constructor(url, proto){
      this.url = url;
      this.proto = proto;
      sockets.push(this);
    }
    close(){}
  }

  class FakeEventSource {
    constructor(){ eventSources.push(this); }
    close(){}
  }

  const overlaySource = OVERLAY_JS
    .replace('__I18N_BOOTSTRAP__', JSON.stringify({ locale: 'en', dir: 'ltr', messages: {} }))
    .replace('__OVERLAY_ALLOW_IMAGES__', 'false')
    .replace('__OVERLAY_CLIENT_TOKEN__', 'test-token')
    .replace(/__PLAYBACK_NOTIFY_DISPLAY_SEC__/g, '4.5')
    .replace(/__PLAYBACK_NOTIFY_FADE_MS__/g, '560');

  const sandbox = {
    AbortController,
    URL,
    Date: class extends Date {
      static now(){ return sandbox.__nowMs; }
    },
    __nowMs: 1000,
    Set,
    Map,
    Math,
    Number,
    String,
    Array,
    Object,
    JSON,
    Promise,
    Error,
    encodeURIComponent,
    document: dom.doc,
    window: {
      innerWidth: 1920,
      innerHeight: 1080,
      location: { href: 'http://127.0.0.1:8787/x11/overlay', protocol: 'http:' },
      addEventListener(){},
      WebSocket: FakeWebSocket,
    },
    WebSocket: FakeWebSocket,
    EventSource: FakeEventSource,
    setTimeout(fn, ms){
      const id = nextTimer++;
      timers.set(id, { fn, ms });
      return id;
    },
    clearTimeout(id){ timers.delete(id); },
    setIntervalFns: [],
    setInterval(fn, ms){
      sandbox.setIntervalFns.push({ fn, ms });
      return sandbox.setIntervalFns.length;
    },
    clearInterval(){},
    fetch: async (url, options) => {
      const u = String(url);
      if (u === '/realtime/capabilities') {
        return {
          ok: true,
          status: 200,
          json: async () => ({
            protocol_version: 1,
            websocket: { enabled: true, overlay: '/x11/overlay/ws' },
            sse: { enabled: true, overlay: '/x11/overlay/events' },
            heartbeat_sec: 5,
          }),
        };
      }
      if (u === '/playback/state' || u === '/status') {
        pollUrls.push(u);
        if (deferFast && u === '/playback/state') return new Promise(resolve => { finishFast = resolve; });
        return { ok: true, status: 200, json: async () => fallbackState };
      }
      if (u === '/x11/overlay/client_state') {
        assert.equal(options.headers['X-RelayTV-Overlay-Token'], 'test-token');
        reports.push(JSON.parse(options.body));
      }
      return { ok: true, status: 200, json: async () => ({ ok: true }) };
    },
  };
  sandbox.globalThis = sandbox;
  sandbox.window.document = dom.doc;
  sandbox.window.fetch = sandbox.fetch;
  vm.createContext(sandbox);
  vm.runInContext(REALTIME_JS, sandbox, { filename: 'realtime_transport.js' });
  vm.runInContext(overlaySource, sandbox, { filename: 'x11_overlay.js' });

  await new Promise((r) => setImmediate(r));
  await new Promise((r) => setImmediate(r));

  assert.equal(sockets.length, 1, 'overlay must connect over WebSocket');
  const ws = sockets[0];
  sandbox.__nowMs += 600;

  // Deliver hello envelope -> WS playback mode stays inactive and HTTP poll stays scheduled until playback_state
  ws.onmessage({
    data: JSON.stringify({
      version: 1,
      event: 'hello',
      sequence: 0,
      timestamp: 1,
      data: { protocol_version: 1, heartbeat_sec: 5 },
    }),
  });
  assert.equal(vm.runInContext('_overlayWsPlaybackActive', sandbox), false, 'hello alone must not pause HTTP poll');
  assert.ok(vm.runInContext('_statusPollTimer', sandbox) !== null);

  // Deliver toast envelope -> toast renders, but WS playback mode still waits for playback_state
  ws.onmessage({
    data: JSON.stringify({
      version: 1,
      event: 'toast',
      sequence: 1,
      timestamp: 2,
      data: { type: 'toast', text: 'Playing Now: Test' },
    }),
  });
  assert.equal(dom.byId.get('toasts').children.length, 1);
  assert.equal(vm.runInContext('_overlayWsPlaybackActive', sandbox), false, 'toast alone must not pause HTTP poll');
  assert.equal(reports.at(-1).state, 'displaying');
  timers.get([...timers].find(([, timer]) => timer.ms === 4500)[0]).fn();
  assert.equal(reports.at(-1).state, 'draining');
  [...timers.values()].find(timer => timer.ms === 590).fn();
  assert.equal(reports.at(-1).client_reason, 'toast_drained');

  deferFast = true;
  const stalePoll = sandbox.refreshNowPlaying();
  assert.equal(typeof finishFast, 'function', 'HTTP poll must be in flight before the push');

  // Deliver live playback_state idle -> NOW WS playback mode activates and stops HTTP poll
  const pollsBeforeWsPush = pollUrls.length;
  ws.onmessage({
    data: JSON.stringify({
      version: 1,
      event: 'playback_state',
      sequence: 2,
      timestamp: 3,
      data: { type: 'playback_state', state: { state: 'idle', playing: false, idle_dashboard_enabled: true } },
    }),
  });
  assert.equal(vm.runInContext('_overlayWsPlaybackActive', sandbox), true);
  assert.equal(vm.runInContext('_statusPollTimer', sandbox), null, 'HTTP poll timer must be paused after playback_state');
  assert.equal(dom.body.classList.contains('idle'), true);
  assert.equal(dom.body.classList.contains('playing'), false);
  assert.equal(pollUrls.length, pollsBeforeWsPush);
  assert.match(frame.src, /^\/idle\?ts=/);
  finishFast({ok:true, json:async () => ({state:'playing'})});
  await stalePoll;
  assert.equal(dom.body.classList.contains('idle'), true, 'late HTTP result must leave the newer iframe mounted');

  // Deliver live playback_state playing -> body switches back to playing immediately
  ws.onmessage({
    data: JSON.stringify({
      version: 1,
      event: 'playback_state',
      sequence: 3,
      timestamp: 4,
      data: { type: 'playback_state', state: { state: 'playing', playing: true, idle_dashboard_enabled: true } },
    }),
  });
  assert.equal(dom.body.classList.contains('playing'), true);
  assert.equal(dom.body.classList.contains('idle'), false);
  assert.equal(frame.src, 'about:blank');
  assert.equal(frameNavigations.length, 2, 'only visibility transitions should navigate the frame');

  const reportsAfterToast = reports.length;
  for (let sequence = 4; sequence <= 8; sequence += 1) {
    sandbox.__nowMs += 1000;
    ws.onmessage({data:JSON.stringify({
      version:1, event:'playback_state', sequence, timestamp:sequence + 1,
      data:{type:'playback_state', state:{state:'playing', position:sequence}},
    })});
  }
  assert.equal(reports.length, reportsAfterToast, 'routine snapshots must not post within the heartbeat window');
  assert.equal(frameNavigations.length, 2, 'position ticks must not navigate the frame');
  // Wave 3 can leave a steady stream with only five-second transport pings.
  for (let ping = 0; ping < 8; ping += 1) {
    sandbox.__nowMs += 5000;
    ws.onmessage({data:JSON.stringify({
      version:1, event:'ping', sequence:8, timestamp:ping + 10, data:{type:'ping'},
    })});
    assert.equal(reports.length, reportsAfterToast + Math.floor((ping + 2) / 4));
  }
  assert.equal(reports.at(-1).client_reason, 'stream_ping');

  // Advance clock past 15s (half-open staleness threshold) -> watchdog retires stale socket
  const watchdog = sandbox.setIntervalFns.find((entry) => entry.ms === 10000);
  assert.ok(watchdog, '10s staleness watchdog interval must be registered');
  sandbox.__nowMs += 16000;
  watchdog.fn();
  assert.equal(vm.runInContext('_overlayWsPlaybackActive', sandbox), false);
  assert.ok(vm.runInContext('_statusPollTimer', sandbox) !== null, 'HTTP poll timer must resume after stale retire');

  const runScheduled = name => timers.get(vm.runInContext(name, sandbox)).fn();
  deferFast = false;
  fallbackState = {state:'idle', idle_dashboard_enabled:true};
  await runScheduled('_statusPollTimer');
  assert.match(frame.src, /^\/idle\?ts=/, 'HTTP fallback must restore the dashboard after the socket goes stale');

  ws.onmessage({
    data: JSON.stringify({
      version:1, event:'playback_state', sequence:9, timestamp:19,
      data:{type:'playback_state', state:{state:'playing'}},
    }),
  });
  assert.equal(dom.body.classList.contains('idle'), true, 'a late event from the retired socket must leave the HTTP state in place');

  runScheduled('_overlayRealtimeRetryTimer');
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(eventSources.length, 1, 'stale WebSocket must reconnect via SSE during cooldown');
  eventSources[0].onmessage({data:JSON.stringify({type:'hello'})});
  assert.ok(vm.runInContext('_statusPollTimer', sandbox), 'SSE hello must leave HTTP fallback active');

  deferFast = true;
  finishFast = null;
  const lateSsePoll = runScheduled('_statusPollTimer');
  assert.equal(typeof finishFast, 'function', 'HTTP fallback must be in flight before the SSE push');
  eventSources[0].onmessage({data:JSON.stringify({
    type:'playback_state', state:{state:'playing', idle_dashboard_enabled:true},
  })});
  assert.equal(frame.src, 'about:blank');
  finishFast({ok:true, json:async () => ({state:'idle', idle_dashboard_enabled:true})});
  await lateSsePoll;
  assert.equal(frame.src, 'about:blank', 'a delayed HTTP response must not reopen idle after SSE starts playback');
  assert.equal(dom.body.classList.contains('playing'), true);
  assert.ok(vm.runInContext('_statusPollTimer', sandbox), 'SSE playback pushes must leave fallback polling active');
  deferFast = false;
  await runScheduled('_statusPollTimer');
  assert.match(frame.src, /^\/idle\?ts=/, 'a newer HTTP response must still apply during SSE fallback');

  sandbox.__nowMs += 300000;
  eventSources[0].onmessage({data:JSON.stringify({type:'ping'})});
  await sandbox.setIntervalFns.find(timer => timer.ms === 300000).fn();
  runScheduled('_overlayRealtimeRetryTimer');
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(sockets.length, 2, 'capability reprobe must allow a new WebSocket after cooldown');
  const replacement = sockets[1];
  replacement.onmessage({data:JSON.stringify({
    version:1, event:'hello', sequence:14, timestamp:20,
    data:{protocol_version:1, heartbeat_sec:5},
  })});
  assert.ok(vm.runInContext('_statusPollTimer', sandbox), 'reconnect hello alone must leave HTTP fallback active');
  replacement.onmessage({data:JSON.stringify({
    version:1, event:'playback_state', sequence:14, timestamp:21,
    data:{type:'playback_state', state:{state:'playing'}},
  })});
  assert.equal(frame.src, 'about:blank', 'the replacement socket’s initial snapshot must override HTTP state');
  assert.equal(vm.runInContext('_statusPollTimer', sandbox), null);

  replacement.onclose();
  assert.equal(vm.runInContext('_overlayWsPlaybackActive', sandbox), false);
  assert.ok(vm.runInContext('_statusPollTimer', sandbox) !== null);
});

test('x11_overlay.js stale watchdog spares a freshly opened transport', async () => {
  const dom = createFakeDom();
  dom.makeNode('div', 'toasts');
  const timers = new Map();
  let nextTimer = 1;
  const pollUrls = [];
  const sockets = [];

  class FakeWebSocket {
    constructor(url, proto){
      this.url = url;
      this.proto = proto;
      sockets.push(this);
    }
    close(){}
  }

  const overlaySource = OVERLAY_JS
    .replace('__I18N_BOOTSTRAP__', JSON.stringify({ locale: 'en', dir: 'ltr', messages: {} }))
    .replace('__OVERLAY_ALLOW_IMAGES__', 'false')
    .replace('__OVERLAY_CLIENT_TOKEN__', 'test-token')
    .replace(/__PLAYBACK_NOTIFY_DISPLAY_SEC__/g, '4.5')
    .replace(/__PLAYBACK_NOTIFY_FADE_MS__/g, '560');

  const sandbox = {
    AbortController,
    URL,
    Date: class extends Date {
      static now(){ return sandbox.__nowMs; }
    },
    __nowMs: 1000,
    Set,
    Map,
    Math,
    Number,
    String,
    Array,
    Object,
    JSON,
    Promise,
    Error,
    encodeURIComponent,
    document: dom.doc,
    window: {
      innerWidth: 1920,
      innerHeight: 1080,
      location: { href: 'http://127.0.0.1:8787/x11/overlay', protocol: 'http:' },
      addEventListener(){},
      WebSocket: FakeWebSocket,
    },
    WebSocket: FakeWebSocket,
    setTimeout(fn, ms){
      const id = nextTimer++;
      timers.set(id, { fn, ms });
      return id;
    },
    clearTimeout(id){ timers.delete(id); },
    setIntervalFns: [],
    setInterval(fn, ms){
      sandbox.setIntervalFns.push({ fn, ms });
      return sandbox.setIntervalFns.length;
    },
    clearInterval(){},
    fetch: async (url) => {
      const u = String(url);
      if (u === '/realtime/capabilities') {
        return {
          ok: true,
          status: 200,
          json: async () => ({
            protocol_version: 1,
            websocket: { enabled: true, overlay: '/x11/overlay/ws' },
            sse: { enabled: true, overlay: '/x11/overlay/events' },
            heartbeat_sec: 5,
          }),
        };
      }
      if (u === '/playback/state' || u === '/status') {
        pollUrls.push(u);
        return { ok: true, status: 200, json: async () => ({ state: 'playing', playing: true, idle_dashboard_enabled: true }) };
      }
      return { ok: true, status: 200, json: async () => ({ ok: true }) };
    },
  };
  sandbox.globalThis = sandbox;
  sandbox.window.document = dom.doc;
  sandbox.window.fetch = sandbox.fetch;
  vm.createContext(sandbox);
  vm.runInContext(REALTIME_JS, sandbox, { filename: 'realtime_transport.js' });
  // A short-lived WebSocket puts the policy in cooldown, so reconnect may use SSE.
  sandbox.EventSource = class { close(){} };
  vm.runInContext(overlaySource, sandbox, { filename: 'x11_overlay.js' });
  const flush = () => new Promise((r) => setImmediate(r));
  await flush();
  await flush();
  const watchdog = sandbox.setIntervalFns.find((entry) => entry.ms === 10000);

  // Reconnect long after the last event: the new socket has delivered nothing yet.
  sandbox.__nowMs = 60000;
  sockets[0].onclose();
  for (const [id, timer] of Array.from(timers)) {
    if (timer.fn.toString().includes('connectEvents')) { timers.delete(id); timer.fn(); }
  }
  await flush();
  await flush();
  const active = () => vm.runInContext('_overlayRealtimeTransport && _overlayRealtimeTransport.handle', sandbox);
  const reconnected = active();
  assert.ok(reconnected && reconnected !== sockets[0], 'overlay must have reconnected');

  sandbox.__nowMs = 65000;
  watchdog.fn();
  assert.equal(active(), reconnected);

  // A transport that stays silent for the whole grace period is still retired.
  sandbox.__nowMs = 76000;
  watchdog.fn();
  assert.equal(vm.runInContext('_overlayRealtimeTransport', sandbox), null);
});

test('Enter on the API token Cancel button cancels instead of saving', async () => {
  const calls = [];
  const env = loadApiClient({
    fetch: async (url, init) => {
      calls.push(init && init.headers ? init.headers.get('Authorization') : null);
      return {
        ok: false,
        status: 401,
        headers: new Headers({ 'www-authenticate': 'Bearer realm="relaytv"' }),
        json: async () => ({ detail: 'api token required' }),
      };
    },
  });
  const pending = env.client.fetch('/status');
  await new Promise((r) => setImmediate(r));
  env.dom.byId.get('relaytvApiTokenModalInput').value = 'typed-but-cancelled';
  const cancel = env.dom.byId.get('relaytvApiTokenCancelBtn');

  let prevented = false;
  env.dom.doc.dispatchEvent('keydown', {
    key: 'Enter',
    target: cancel,
    preventDefault: () => { prevented = true; },
  });
  // Left alone, the browser turns Enter on a focused button into its click.
  assert.equal(prevented, false);
  cancel.dispatchEvent('click');
  await pending;

  assert.equal(env.client.getToken(), '');
  assert.equal(calls.length, 1, 'a cancelled prompt must not retry');
});

test('a bearer challenge above an open native remote dialog is modal and cancellable', async () => {
  const env = loadApiClient({fetch: async () => ({
    ok: false, status: 401, headers: new Headers({'www-authenticate': 'Bearer'}),
  })});
  const {doc, byId} = env.dom;
  const create = doc.createElement;
  const remote = create('dialog');
  doc.body.appendChild(remote);
  doc.querySelector = selector => selector === 'dialog[open]' ? remote : null;
  let top;
  doc.createElement = tag => {
    const node = create(tag);
    if (tag === 'dialog') node.showModal = () => { top = node; };
    return node;
  };
  const pending = env.client.fetch('/tv/command', {method: 'POST'});
  await new Promise(resolve => setImmediate(resolve));
  assert.ok(top);
  assert.equal(top, byId.get('relaytvApiTokenModal'));
  assert.equal(doc.activeElement, byId.get('relaytvApiTokenModalInput'));
  top.dispatchEvent('cancel');
  assert.ok(!byId.has('relaytvApiTokenModal'));
  assert.equal((await pending).status, 401);
});
