'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const source = fs.readFileSync(
  path.join(__dirname, '../../app/relaytv_app/static/ui/jellyfin.js'),
  'utf8',
);

function createDomElement(tagName, owner) {
  const classes = new Set();
  const attributes = new Map();
  const children = [];
  const listeners = new Map();
  const dataset = new Proxy({}, {
    get(_target, prop) {
      const attr = 'data-' + String(prop).replace(/[A-Z]/g, (m) => `-${m.toLowerCase()}`);
      return attributes.get(attr) || '';
    },
    set(_target, prop, value) {
      const attr = 'data-' + String(prop).replace(/[A-Z]/g, (m) => `-${m.toLowerCase()}`);
      attributes.set(attr, String(value));
      return true;
    },
  });

  const el = {
    tagName: String(tagName || 'div').toUpperCase(),
    id: '',
    className: '',
    textContent: '',
    value: '',
    disabled: false,
    tabIndex: 0,
    scrollTop: 0,
    scrollLeft: 0,
    scrollHeight: 1200,
    clientHeight: 600,
    offsetTop: 0,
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
        const shouldAdd = force === undefined ? !classes.has(n) : !!force;
        if (shouldAdd) classes.add(n);
        else classes.delete(n);
        return shouldAdd;
      },
    },
    setAttribute(name, val) {
      const s = String(val);
      attributes.set(name, s);
      if (name === 'id') {
        this.id = s;
        owner.elements.set(s, this);
      }
      if (name === 'class') {
        classes.clear();
        s.split(/\s+/).filter(Boolean).forEach((c) => classes.add(c));
      }
    },
    getAttribute(name) {
      if (name === 'id') return this.id || null;
      return attributes.has(name) ? attributes.get(name) : null;
    },
    appendChild(child) {
      if (!child) return child;
      if (child.isFragment) {
        child.children.slice().forEach((c) => this.appendChild(c));
        child.children.length = 0;
        return child;
      }
      child.parentNode = this;
      child.parentElement = this;
      children.push(child);
      if (child.id) owner.elements.set(child.id, child);
      return child;
    },
    insertBefore(node, ref) {
      return this.appendChild(node, ref);
    },
    remove() {
      if (!this.parentNode) return;
      const idx = this.parentNode.children.indexOf(this);
      if (idx >= 0) this.parentNode.children.splice(idx, 1);
    },
    addEventListener(type, fn) {
      if (!listeners.has(type)) listeners.set(type, []);
      listeners.get(type).push(fn);
    },
    removeEventListener() {},
    focus() {},
    scrollTo(opts) {
      if (opts && typeof opts === 'object') {
        if (typeof opts.top === 'number') this.scrollTop = opts.top;
        if (typeof opts.left === 'number') this.scrollLeft = opts.left;
      }
    },
    getBoundingClientRect() {
      return {top: 0, left: 0, right: 800, bottom: 600, width: 800, height: 600};
    },
    querySelectorAll(selector) {
      const results = [];
      const visit = (node) => {
        for (const child of node.children || []) {
          if (matchesSelector(child, selector)) results.push(child);
          visit(child);
        }
      };
      visit(this);
      return results;
    },
    querySelector(selector) {
      return this.querySelectorAll(selector)[0] || null;
    },
  };

  Object.defineProperty(el, 'innerHTML', {
    get() {
      return '';
    },
    set() {
      children.length = 0;
    },
  });

  Object.defineProperty(el, 'className', {
    get() {
      return Array.from(classes).join(' ');
    },
    set(v) {
      classes.clear();
      String(v || '').split(/\s+/).filter(Boolean).forEach((c) => classes.add(c));
    },
  });

  return el;
}

function matchesSelector(el, selector) {
  const parts = String(selector || '').split(',').map((s) => s.trim()).filter(Boolean);
  if (parts.length > 1) return parts.some((p) => matchesSelector(el, p));
  const s = parts[0] || '';
  if (s === '.jfUnavailable' || s === '.jfSeriesPlayAllBtn') return el.classList.contains(s.slice(1));
  if (s === '.jfSeasonChooseBtn') return el.classList.contains('jfSeasonChooseBtn');
  if (s.endsWith('.jfSeasonModalRow')) return el.classList.contains('jfSeasonModalRow');
  if (s === '.jfItem') return el.classList.contains('jfItem');
  if (s === '.jfItem.selected') return el.classList.contains('jfItem') && el.classList.contains('selected');
  if (s === '.jfRow') return el.classList.contains('jfRow');
  if (s === '.jfTabBtn') return el.classList.contains('jfTabBtn');
  if (s.includes('.jfCatalogScroller') || s.includes('.jfScroller')) {
    return el.classList.contains('jfCatalogScroller') || el.classList.contains('jfScroller');
  }
  if (s.includes('.jfSeasonOption.active')) {
    return el.classList.contains('jfSeasonOption') && el.classList.contains('active');
  }
  if (s.includes('.jfSeasonOption')) return el.classList.contains('jfSeasonOption');
  const rowMatch = s.match(/^\.jfRow\[data-row-id="([^"]+)"\]$/);
  if (rowMatch) return el.classList.contains('jfRow') && el.dataset.rowId === rowMatch[1];
  return false;
}

function createFixture(sharedStorage) {
  const storageMap = sharedStorage || new Map();
  const localStorage = {
    getItem: (k) => (storageMap.has(k) ? storageMap.get(k) : null),
    setItem: (k, v) => storageMap.set(k, String(v)),
    removeItem: (k) => storageMap.delete(k),
  };

  const owner = {elements: new Map()};
  const ensureElement = (id) => {
    if (!owner.elements.has(id)) {
      const el = createDomElement('div', owner);
      el.id = id;
      owner.elements.set(id, el);
    }
    return owner.elements.get(id);
  };

  [
    'jellyfinShell',
    'jellyfinCard',
    'jfGrid',
    'jfRows',
    'jfDetail',
    'jfStatus',
    'jfConnection',
    'jfConnectionLabel',
    'jfCardHeadLabel',
    'jfSearchInput',
    'jfSortSelect',
    'jfAlphaIndicator',
    'jfActionStatus',
  ].forEach(ensureElement);

  const scrollingElement = createDomElement('html', owner);
  const documentElement = createDomElement('html', owner);
  const body = createDomElement('body', owner);

  const requestedUrls = [];
  const seasonsBySeries = {
    'series-a': [
      {season_id: 'sa-1', season_number: 1, title: 'Season 1'},
      {season_id: 'sa-2', season_number: 2, title: 'Season 2'},
      {season_id: 'sa-3', season_number: 3, title: 'Season 3'},
    ],
    'series-b': [
      {season_id: 'sb-1', season_number: 1, title: 'Season 1'},
      {season_id: 'sb-2', season_number: 2, title: 'Season 2'},
    ],
    'series-a-remake': [
      {season_id: 'sar-1', season_number: 1, title: 'Season 1'},
      {season_id: 'sar-2', season_number: 2, title: 'Season 2'},
      {season_id: 'sar-3', season_number: 3, title: 'Season 3'},
    ],
  };

  const context = vm.createContext({
    URLSearchParams,
    AbortController,
    Set,
    Map,
    Math,
    Number,
    String,
    Boolean,
    Array,
    Object,
    JSON,
    Promise,
    Error,
    localStorage,
    __uiNavDepth: 0,
    _uiPushLayer() {},
    refresh: async () => {},
    requestAnimationFrame: (fn) => fn(),
    setTimeout: () => 1,
    clearTimeout() {},
    window: {
      innerWidth: 1280,
      matchMedia: () => ({matches: false}),
      addEventListener() {},
      setTimeout: () => 1,
    },
    document: {
      scrollingElement,
      documentElement,
      body,
      activeElement: null,
      getElementById: (id) => owner.elements.get(id) || null,
      createElement: (tag) => createDomElement(tag, owner),
      createDocumentFragment: () => ({isFragment: true, children: [], appendChild(c) { this.children.push(c); return c; }}),
      querySelectorAll: (sel) => ensureElement('jfRows').querySelectorAll(sel),
      querySelector: (sel) => ensureElement('jfRows').querySelector(sel),
    },
    fetch: async (url) => {
      const u = String(url);
      requestedUrls.push(u);
      if (u.startsWith('/browse/tv/series?')) {
        return {
          ok: true,
          status: 200,
          json: async () => ({
            connected: true,
            count: 2,
            limit: 48,
            items: [
              {item_id: 'series-a', title: 'Severance', type: 'series'},
              {item_id: 'series-b', title: 'The Bear', type: 'series'},
            ],
          }),
        };
      }
      const seasonMatch = u.match(/^\/browse\/tv\/series\/([^/?]+)\/seasons/);
      if (seasonMatch) {
        const sid = decodeURIComponent(seasonMatch[1]);
        return {
          ok: true,
          status: 200,
          json: async () => ({
            ok: true,
            connected: true,
            series_id: sid,
            seasons: seasonsBySeries[sid] || [],
          }),
        };
      }
      const epMatch = u.match(/^\/browse\/tv\/series\/([^/?]+)\/episodes(?:\?(.*))?$/);
      if (epMatch) {
        const sid = decodeURIComponent(epMatch[1]);
        const qs = new URLSearchParams(epMatch[2] || '');
        const sNum = Number(qs.get('season_number') || 1);
        return {
          ok: true,
          status: 200,
          json: async () => ({
            ok: true,
            connected: true,
            episodes: [
              {
                item_id: `${sid}-s${sNum}e1`,
                title: `S${sNum}E1`,
                subtitle: 'Pilot',
                type: 'episode',
                season_number: sNum,
                episode_number: 1,
              },
            ],
          }),
        };
      }
      return {ok: true, status: 200, json: async () => ({connected: true})};
    },
  });

  vm.runInContext(source, context);
  vm.runInContext("__jfActiveTab = 'tv';", context);
  return {context, ensureElement, requestedUrls, storageMap, scrollingElement};
}

test('selecting a TV series resets browse scroll containers to the top of the page', async () => {
  const f = createFixture();
  await vm.runInContext('loadJellyfinTvSeries(false)', f.context);

  const shell = f.ensureElement('jellyfinShell');
  const card = f.ensureElement('jellyfinCard');
  const rows = f.ensureElement('jfRows');
  shell.scrollTop = 840;
  card.scrollTop = 320;
  rows.scrollTop = 410;
  f.scrollingElement.scrollTop = 500;

  await vm.runInContext(
    "_jfOpenSeriesDetailFromRich({item_id: 'series-a', title: 'Severance', type: 'series'})",
    f.context,
  );

  assert.equal(shell.scrollTop, 0);
  assert.equal(card.scrollTop, 0);
  assert.equal(rows.scrollTop, 0);
  assert.equal(f.scrollingElement.scrollTop, 0);

  // A background push refresh while already viewing the same series should preserve user scroll.
  shell.scrollTop = 620;
  await vm.runInContext(
    "loadJellyfinTvSeriesDetail('series-a', {title: 'Severance', refresh: true})",
    f.context,
  );
  assert.equal(shell.scrollTop, 620);
});

test('clicking a TV series selects the last season that was browsed for that series', async () => {
  const sharedStorage = new Map();
  const f = createFixture(sharedStorage);

  // First open of series-a defaults to Season 1.
  await vm.runInContext(
    "loadJellyfinTvSeriesDetail('series-a', {title: 'Severance'})",
    f.context,
  );
  assert.equal(vm.runInContext('__jfTvSeasonNumber', f.context), 1);
  assert.ok(f.requestedUrls.includes('/browse/tv/series/series-a/episodes?season_number=1'));

  // User browses Season 3 of series-a.
  await vm.runInContext(
    "_jfOpenSeriesDetailFromRich({type: 'season', series_id: 'series-a', season_number: 3})",
    f.context,
  );
  assert.equal(vm.runInContext('__jfTvSeasonNumber', f.context), 3);
  assert.ok(f.requestedUrls.includes('/browse/tv/series/series-a/episodes?season_number=3'));

  // User navigates back to the TV series list (which clears active series state).
  await vm.runInContext('loadJellyfinTvSeries(false)', f.context);
  assert.equal(vm.runInContext('__jfTvSeasonNumber', f.context), null);

  // Another series with the exact same title but a distinct series_id must NOT inherit Season 3.
  await vm.runInContext(
    "loadJellyfinTvSeriesDetail('series-a-remake', {title: 'Severance'})",
    f.context,
  );
  assert.equal(vm.runInContext('__jfTvSeasonNumber', f.context), 1);
  assert.ok(f.requestedUrls.includes('/browse/tv/series/series-a-remake/episodes?season_number=1'));
  await vm.runInContext('loadJellyfinTvSeries(false)', f.context);

  // User opens series-b: should default to Season 1 of series-b, not Season 3 from series-a.
  await vm.runInContext(
    "loadJellyfinTvSeriesDetail('series-b', {title: 'The Bear'})",
    f.context,
  );
  assert.equal(vm.runInContext('__jfTvSeasonNumber', f.context), 1);

  // User browses Season 2 of series-b, then returns to the series list.
  await vm.runInContext(
    "_jfOpenSeriesDetailFromRich({type: 'season', series_id: 'series-b', season_number: 2})",
    f.context,
  );
  assert.equal(vm.runInContext('__jfTvSeasonNumber', f.context), 2);
  await vm.runInContext('loadJellyfinTvSeries(false)', f.context);

  // Clicking series-a again selects Season 3 (the last season browsed on series-a).
  f.requestedUrls.length = 0;
  await vm.runInContext(
    "loadJellyfinTvSeriesDetail('series-a', {title: 'Severance'})",
    f.context,
  );
  assert.equal(vm.runInContext('__jfTvSeasonNumber', f.context), 3);
  assert.ok(f.requestedUrls.includes('/browse/tv/series/series-a/episodes?season_number=3'));

  // Reloading the page (fresh VM context with the same localStorage) also remembers Season 2 for series-b.
  const reloaded = createFixture(sharedStorage);
  await vm.runInContext(
    "loadJellyfinTvSeriesDetail('series-b', {title: 'The Bear'})",
    reloaded.context,
  );
  assert.equal(vm.runInContext('__jfTvSeasonNumber', reloaded.context), 2);
  assert.ok(reloaded.requestedUrls.includes('/browse/tv/series/series-b/episodes?season_number=2'));
});

test('season chooser reuses only the current series, preserving episodes and refreshing on selection', async () => {
  const {context, ensureElement, requestedUrls} = createFixture();
  const rows = ensureElement('jfRows');
  const shell = ensureElement('jellyfinShell');
  await context.loadJellyfinTvSeriesDetail('series-a', {title:'Severance'});
  const button = rows.querySelector('.jfSeasonChooseBtn');
  const episode = rows.querySelector('.jfItem');
  assert.ok(episode);
  context._jfToggleTvSeasonChooser();
  assert.equal(rows.querySelectorAll('.jfSeasonOption').length, 3);
  assert.equal(button.getAttribute('aria-expanded'), 'true');
  assert.equal(shell.classList.contains('jfSeasonChooserOpen'), true);
  context._jfToggleTvSeasonChooser();
  assert.equal(button.getAttribute('aria-expanded'), 'false');
  assert.equal(rows.querySelectorAll('.jfSeasonOption').length, 0);
  assert.equal(rows.querySelector('.jfItem'), episode);
  assert.equal(requestedUrls.length, 2);

  await context._jfOpenSeriesDetailFromRich({type:'season', series_id:'series-a', season_number:2});
  assert.match(requestedUrls.at(-1), /episodes\?season_number=2$/);
  context._jfToggleTvSeasonChooser();
  assert.equal(rows.querySelector('.jfSeasonOption.active').dataset.seasonNumber, '2');
  await context.loadJellyfinTvSeriesDetail('series-b', {title:'The Bear'});
  context._jfToggleTvSeasonChooser();
  assert.deepEqual(rows.querySelectorAll('.jfSeasonOption').map(el => el.dataset.seriesId), ['series-b', 'series-b']);
  assert.equal(requestedUrls.length, 6);
  await context.loadJellyfinTvSeriesDetail('series-b', {refresh:true});
  assert.match(requestedUrls.at(-1), /refresh=1/);
  context.closeJellyfinShell({fromNav:true});
  context._jfToggleTvSeasonChooser();
  assert.equal(rows.querySelectorAll('.jfSeasonOption').length, 0);
  assert.equal(requestedUrls.length, 8);
});

test('a superseded catalog failure cannot replace a newer series or resurrect old seasons', async () => {
  const {context, ensureElement} = createFixture();
  const fetch = context.fetch;
  let rejectPage;
  context.fetch = url => url.startsWith('/browse/tv/series?')
    ? new Promise((_, reject) => { rejectPage = reject; })
    : fetch(url);
  const old = context.loadJellyfinTvSeries(false);
  assert.equal(typeof rejectPage, 'function');
  await context.loadJellyfinTvSeriesDetail('series-b', {title:'The Bear'});
  rejectPage(new Error('late response from prior server'));
  await old;
  const rows = ensureElement('jfRows');
  assert.ok(rows.querySelector('.jfSeasonChooseBtn'));
  context.fetch = async () => ({ok:false, status:403, json:async () => ({})});
  await context.loadJellyfinTvSeriesDetail('series-b', {refresh:true});
  context._jfToggleTvSeasonChooser();
  assert.equal(rows.querySelectorAll('.jfSeasonOption').length, 0);
  assert.ok(!rows.querySelector('.jfItem'), 'failed refresh must remove stale episode actions');
});

test('an old page cannot append into a refreshed catalog at the same offset', async () => {
  const {context} = createFixture();
  let release;
  let server = 'first';
  context.fetch = async url => {
    if (url.includes('start=48')) return new Promise(resolve => { release = resolve; });
    return {ok:true, json:async () => ({connected:true, items:[{item_id:server}], next_start_index:48})};
  };
  await context.loadJellyfinTvSeries(false);
  const page = context._jfLoadNextCatalogPage('tv');
  assert.equal(typeof release, 'function');
  server = 'second';
  await context.loadJellyfinTvSeries(true);
  release({ok:true, json:async () => ({items:[{item_id:'first-page-2'}]})});
  await page;
  const catalog = vm.runInContext('__jfCatalogState.tv', context);
  assert.deepEqual(Array.from(catalog.itemIds), ['second']);
  assert.equal(catalog.nextStart, 48);
});

test('a reconnect probe completing after navigation leaves the newer series intact', async () => {
  const {context, ensureElement} = createFixture();
  const fetch = context.fetch;
  let release, started;
  const probing = new Promise(resolve => { started = resolve; });
  context.fetch = url => url === '/browse/servers/probe'
    ? new Promise(resolve => { release = resolve; started(); }) : fetch(url);
  const reconnect = context.reconnectJellyfin();
  await probing;
  await context.loadJellyfinTvSeriesDetail('series-b', {title:'The Bear'});
  release({ok:false, status:403, json:async () => ({})});
  await reconnect;
  assert.ok(ensureElement('jfRows').querySelector('.jfSeasonChooseBtn'));
});

test('a series refresh does not displace the open episode while its detail is loading', async () => {
  const {context, ensureElement} = createFixture();
  await context.loadJellyfinTvSeriesDetail('series-a', {title:'Severance'});
  const fetch = context.fetch;
  let release;
  context.fetch = url => url.startsWith('/browse/item/')
    ? new Promise(resolve => { release = resolve; }) : fetch(url);
  const detail = context.loadJellyfinDetail('series-a-s1e1');
  assert.equal(typeof release, 'function');
  await context.loadJellyfinTvSeriesDetail('series-a', {refresh:true});
  release({ok:true, json:async () => ({item:{item_id:'series-a-s1e1', title:'Pilot'}})});
  await detail;
  assert.equal(ensureElement('jfDetailTitle').textContent, 'Pilot');
});

function bindWake(context){
  const app = fs.readFileSync(path.join(__dirname, '../../app/relaytv_app/static/ui/app.js'), 'utf8');
  vm.runInContext(app.slice(app.indexOf('function _applyUiJellyfinEvent('),
    app.indexOf('async function _loadUiRealtimeCapabilities(')), context);
  vm.runInContext('__jfUiVisible = true', context);
  return () => context._applyUiJellyfinEvent({refresh_active_tab:true}, {deferred:true, reconnect:true});
}

test('wake refreshes the selected TV season opened through search instead of replacing it with search hits', async () => {
  const {context, ensureElement, requestedUrls} = createFixture();
  const wake = bindWake(context);
  ensureElement('jfSearchInput').value = 'The Bear';
  await context.runJellyfinSearch(false);
  assert.equal(vm.runInContext('__jfLastMode', context), 'search');
  await context.loadJellyfinTvSeriesDetail('series-b', {seasonNumber:2});
  requestedUrls.length = 0;
  wake();
  await new Promise(resolve => setImmediate(resolve));
  assert.deepEqual(requestedUrls, [
    '/browse/tv/series/series-b/seasons?refresh=1',
    '/browse/tv/series/series-b/episodes?season_number=2&refresh=1',
  ]);
  assert.equal(ensureElement('jfRows').querySelector('.jfItem').dataset.itemId, 'series-b-s2e1');
});

test('wake supersedes a pending season immediately and a disconnected episode list retires Play All', async () => {
  const {context, ensureElement} = createFixture();
  const wake = bindWake(context);
  const fetch = context.fetch;
  const pending = [];
  context.fetch = url => url.includes('/episodes?')
    ? new Promise(resolve => pending.push(resolve)) : fetch(url);
  const old = context.loadJellyfinTvSeriesDetail('series-b', {seasonNumber:2});
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(pending.length, 1);
  wake();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(pending.length, 2);
  pending[0]({ok:true, json:async () => ({connected:true, episodes:[{item_id:'stale', type:'episode'}]})});
  await old;
  const rows = ensureElement('jfRows');
  assert.ok(!rows.querySelector('.jfItem'));
  pending[1]({ok:true, json:async () => ({connected:false, episodes:[]})});
  await new Promise(resolve => setImmediate(resolve));
  context._jfToggleTvSeasonChooser();
  assert.ok(rows.querySelector('.jfUnavailable'));
  assert.ok(!rows.querySelector('.jfSeriesPlayAllBtn'));
  assert.ok(!rows.querySelector('.jfSeasonOption'));
});

test('disconnected seasons clear an existing series and cancel its pending detail actions', async () => {
  const {context, ensureElement} = createFixture();
  const rows = ensureElement('jfRows');
  vm.runInContext('__jfUiVisible = true', context);
  await context.loadJellyfinTvSeriesDetail('series-a');
  assert.ok(rows.querySelector('.jfSeriesPlayAllBtn'));
  const calls = [];
  let release;
  context.fetch = async url => {
    calls.push(url);
    if (url.startsWith('/browse/item/')) return new Promise(resolve => { release = resolve; });
    return {ok:true, json:async () => ({connected:false})};
  };
  const detail = context.loadJellyfinDetail('series-a-s1e1');
  assert.equal(typeof release, 'function');
  await context.loadJellyfinTvSeriesDetail('series-a', {refresh:true});
  assert.ok(rows.querySelector('.jfUnavailable'));
  assert.ok(!rows.querySelector('.jfSeriesPlayAllBtn'));
  release({ok:true, json:async () => ({item:{item_id:'series-a-s1e1', title:'Old'}})});
  await detail;
  assert.equal(vm.runInContext('__jfSelectedItem', context), null);
  await context._jfPlayAllSeries('series-a');
  assert.deepEqual(calls, ['/browse/item/series-a-s1e1','/browse/tv/series/series-a/seasons?refresh=1']);
});
