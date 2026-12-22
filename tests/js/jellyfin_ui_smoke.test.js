'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const { EventEmitter } = require('node:events');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const {
  CURRENT_HOME_ROW_IDS,
  assertHomeRowSemantics,
  extractSearchQuery,
  createErrorTrap,
} = require('../../scripts/jellyfin-ui-smoke.js');

const jellyfinSource = fs.readFileSync(
  path.join(__dirname, '../../app/relaytv_app/static/ui/jellyfin.js'),
  'utf8',
);

function createElement(tagName, owner) {
  const classes = new Set();
  const attrs = new Map();
  const children = [];
  const dataset = new Proxy({}, {
    get(_t, prop) {
      return attrs.get('data-' + String(prop).replace(/[A-Z]/g, (m) => `-${m.toLowerCase()}`)) || '';
    },
    set(_t, prop, val) {
      attrs.set('data-' + String(prop).replace(/[A-Z]/g, (m) => `-${m.toLowerCase()}`), String(val));
      return true;
    },
  });
  const el = {
    tagName: String(tagName || 'div').toUpperCase(),
    id: '',
    textContent: '',
    value: '',
    disabled: false,
    tabIndex: 0,
    style: {},
    dataset,
    children,
    parentNode: null,
    parentElement: null,
    classList: {
      add: (...names) => names.forEach((n) => classes.add(n)),
      remove: (...names) => names.forEach((n) => classes.delete(n)),
      contains: (n) => classes.has(n),
      toggle: (n, force) => {
        const next = force === undefined ? !classes.has(n) : !!force;
        if (next) classes.add(n);
        else classes.delete(n);
        return next;
      },
    },
    setAttribute(name, val) {
      const str = String(val);
      attrs.set(name, str);
      if (name === 'id') { this.id = str; owner.elements.set(str, this); }
      if (name === 'class') { classes.clear(); str.split(/\s+/).filter(Boolean).forEach((c) => classes.add(c)); }
    },
    getAttribute(name) { return name === 'id' ? (this.id || null) : (attrs.get(name) ?? null); },
    appendChild(child) {
      if (!child) return child;
      if (child.isFragment) {
        child.children.splice(0).forEach((c) => this.appendChild(c));
        return child;
      }
      child.parentNode = child.parentElement = this;
      children.push(child);
      if (child.id) owner.elements.set(child.id, child);
      return child;
    },
    addEventListener() {},
    removeEventListener() {},
    remove() {},
    focus() {},
    getBoundingClientRect: () => ({ top: 0, left: 0, right: 800, bottom: 600, width: 800, height: 600 }),
    querySelectorAll(selector) {
      const out = [];
      const visit = (node) => {
        for (const child of node.children || []) {
          if (child.classList.contains(selector.slice(1))) out.push(child);
          visit(child);
        }
      };
      visit(this);
      return out;
    },
    querySelector(selector) { return this.querySelectorAll(selector)[0] || null; },
  };
  Object.defineProperty(el, 'innerHTML', { get: () => '', set: () => { children.length = 0; } });
  Object.defineProperty(el, 'className', {
    get: () => Array.from(classes).join(' '),
    set: (v) => { classes.clear(); String(v || '').split(/\s+/).filter(Boolean).forEach((c) => classes.add(c)); },
  });
  return el;
}

function loadJellyfinVm(fetchImpl) {
  const owner = { elements: new Map() };
  const ensure = (id) => {
    if (!owner.elements.has(id)) {
      const el = createElement('div', owner);
      el.setAttribute('id', id);
    }
    return owner.elements.get(id);
  };
  [
    'jellyfinShell', 'jellyfinCard', 'jfGrid', 'jfRows', 'jfDetail', 'jfStatus',
    'jfConnection', 'jfConnectionLabel', 'jfCardHeadLabel', 'jfSearchInput',
    'jfSortSelect', 'jfAlphaIndicator', 'jfActionStatus',
  ].forEach(ensure);

  const context = vm.createContext({
    URLSearchParams, AbortController, Set, Map, Math, Number, String, Boolean, Array, Object, JSON, Promise, Error,
    __uiNavDepth: 0, _uiPushLayer() {}, refresh: async () => {},
    requestAnimationFrame: (fn) => fn(), setTimeout: () => 1, clearTimeout() {},
    window: { innerWidth: 1280, matchMedia: () => ({ matches: false }), addEventListener() {}, setTimeout: () => 1 },
    document: {
      scrollingElement: createElement('html', owner),
      documentElement: createElement('html', owner),
      body: createElement('body', owner),
      activeElement: null,
      getElementById: (id) => owner.elements.get(id) || null,
      createElement: (tag) => createElement(tag, owner),
      createDocumentFragment: () => ({ isFragment: true, children: [], appendChild(c) { this.children.push(c); return c; } }),
      querySelectorAll: (sel) => ensure('jfRows').querySelectorAll(sel),
      querySelector: (sel) => ensure('jfRows').querySelector(sel),
    },
    fetch: (url, init) => fetchImpl(String(url), init),
  });
  vm.runInContext(jellyfinSource, context);
  vm.runInContext("__jfActiveTab = 'dashboard'; __jfUiVisible = true;", context);
  return { context, ensure };
}

test('assertHomeRowSemantics validates current split rows, supports no continue-watching, and rejects legacy continue_watching', () => {
  const split = assertHomeRowSemantics([
    { id: 'recently_added_movies', title: 'Recently Added Movies', items: [{ id: 'm1', type: 'movie', resumePos: 0, actions: ['play_now', 'play_last'] }] },
    { id: 'recently_added_tv', title: 'Recently Added TV', items: [{ id: 's1', type: 'series', resumePos: 0, actions: ['play_now', 'play_last'] }] },
    { id: 'continue_watching_movies', title: 'Continue Watching', items: [{ id: 'm2', type: 'movie', resumePos: 120, actions: ['resume', 'play_last'] }] },
    { id: 'continue_watching_tv', title: 'Continue Watching', items: [{ id: 'e1', type: 'episode', resumePos: 65, actions: ['resume', 'play_last'] }] },
  ], 'split');
  assert.deepEqual(split.rowIds, CURRENT_HOME_ROW_IDS);

  const noCw = assertHomeRowSemantics([
    { id: 'recently_added_movies', title: 'Recently Added Movies', items: [{ id: 'm1', type: 'movie', resumePos: 0, actions: ['play_now', 'play_last'] }] },
    { id: 'recently_added_tv', title: 'Recently Added TV', items: [{ id: 's1', type: 'series', resumePos: 0, actions: ['play_now', 'play_last'] }] },
  ], 'no-cw');
  assert.deepEqual(noCw.continueWatchingRows, []);

  assert.throws(
    () => assertHomeRowSemantics([{ id: 'continue_watching', title: 'Continue Watching', items: [{ id: 'm1', type: 'movie', resumePos: 30, actions: ['resume', 'play_last'] }] }], 'legacy'),
    /obsolete continue_watching row/,
  );
});

test('extractSearchQuery and createErrorTrap enforce search token and error checks', () => {
  assert.equal(extractSearchQuery('(500) Days of Summer'), 'Summer');
  const page = new EventEmitter();
  let outage = true;
  const trap = createErrorTrap(page, {
    allowResponse: (res) => outage && res.status() === 503 && res.url().includes('/browse/home'),
    allowConsole: (text) => outage && text.startsWith('Failed to load resource') && text.includes('503'),
  });
  page.emit('response', { status: () => 503, url: () => 'http://127.0.0.1:8787/browse/home?limit=24' });
  page.emit('console', { type: () => 'error', text: () => 'Failed to load resource: the server responded with a status of 503' });
  trap.assertClean('outage');
  outage = false;
  page.emit('response', { status: () => 502, url: () => 'http://127.0.0.1:8787/browse/artwork/srv/img' });
  assert.throws(() => trap.assertClean('post-recovery'), /HTTP errors: 502/);
});

test('jellyfin.js loads /browse/home with and without continue-watching and recovers from /browse/home 503', async () => {
  let outage = true;
  let includeCw = false;
  const calls = [];
  const { context, ensure } = loadJellyfinVm(async (url) => {
    calls.push(url);
    if (url.startsWith('/browse/home')) {
      if (outage) return { ok: false, status: 503, json: async () => ({ detail: 'simulated catalog outage' }) };
      const rows = [
        { id: 'recently_added_movies', title: 'Recently Added Movies', items: [{ item_id: 'm1', title: 'Movie One', type: 'movie' }] },
        { id: 'recently_added_tv', title: 'Recently Added TV', items: [{ item_id: 's1', title: 'Series One', type: 'series' }] },
      ];
      if (includeCw) rows.push({ id: 'continue_watching_movies', title: 'Continue Watching Movies', items: [{ item_id: 'm2', title: 'Movie Two', type: 'movie', resume_pos: 120 }] });
      return { ok: true, status: 200, json: async () => ({ ok: true, connected: true, active_server_count: 1, servers: [{ id: 's1', name: 'Smoke', enabled: true, connected: true }], rows }) };
    }
    return { ok: true, status: 200, json: async () => ({ ok: true }) };
  });

  await vm.runInContext('loadJellyfinHome(false)', context);
  assert.ok(calls.some((u) => u.startsWith('/browse/home?')));
  assert.equal(calls.some((u) => u.includes('/jellyfin/home')), false);
  assert.ok(ensure('jellyfinShell').classList.contains('jfOffline'));
  assert.ok(ensure('jfRows').querySelector('.jfReconnectInline'));

  outage = false;
  await vm.runInContext('reconnectJellyfin()', context);
  await new Promise((r) => setImmediate(r));
  await new Promise((r) => setImmediate(r));
  assert.equal(ensure('jellyfinShell').classList.contains('jfOffline'), false);
  assert.equal(ensure('jfConnectionLabel').textContent, 'Connected');

  includeCw = true;
  await vm.runInContext('loadJellyfinHome(true)', context);
  const rows = ensure('jfRows').querySelectorAll('.jfRow').map((row) => ({
    id: String(row.dataset.rowId || ''),
    title: String(row.querySelector('.jfRowTitle')?.textContent || '').trim(),
    items: row.querySelectorAll('.jfItem').map((it) => ({
      id: String(it.dataset.itemId || ''),
      type: String(it.dataset.itemType || '').toLowerCase(),
      resumePos: Number(it.dataset.itemResumePos || 0),
      actions: it.querySelectorAll('.jfQuickBtn').map((b) => String(b.dataset.jfAction || '')),
    })),
  }));
  assert.deepEqual(assertHomeRowSemantics(rows, 'vm').continueWatchingRows, ['continue_watching_movies']);
});
