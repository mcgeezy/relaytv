'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const STATIC_DIR = path.join(__dirname, '../../app/relaytv_app/static');
const APP_JS = fs.readFileSync(path.join(STATIC_DIR, 'ui/app.js'), 'utf8');
const PLEX_JS = fs.readFileSync(path.join(STATIC_DIR, 'ui/plex.js'), 'utf8');
const SEERR_JS = fs.readFileSync(path.join(STATIC_DIR, 'ui/seerr.js'), 'utf8');
const IPTV_JS = fs.readFileSync(path.join(STATIC_DIR, 'ui/iptv.js'), 'utf8');
const PEERS_JS = fs.readFileSync(path.join(STATIC_DIR, 'ui/peers.js'), 'utf8');
const OVERLAY_JS = fs.readFileSync(path.join(STATIC_DIR, 'overlay/x11_overlay.js'), 'utf8');
const IDLE_HTML = fs.readFileSync(path.join(STATIC_DIR, 'idle/idle.html'), 'utf8');

function extractFunction(source, name){
  for(const prefix of [`async function ${name}(`, `function ${name}(`]){
    const start = source.indexOf(prefix);
    if(start === -1) continue;
    let depth = 0;
    let seenBody = false;
    for(let i = start; i < source.length; i++){
      const ch = source[i];
      if(ch === '{'){
        depth++;
        seenBody = true;
      }else if(ch === '}'){
        depth--;
        if(seenBody && depth === 0) return source.slice(start, i + 1);
      }
    }
  }
  throw new Error(`Function not found: ${name}`);
}

function deferred(){
  let resolve;
  let reject;
  const promise = new Promise((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return {promise, resolve, reject};
}

function makeClassList(initial = []){
  const set = new Set(initial);
  return {
    add(...names){ names.forEach(n => set.add(n)); },
    remove(...names){ names.forEach(n => set.delete(n)); },
    toggle(name, force){
      if(force === undefined){
        if(set.has(name)){ set.delete(name); return false; }
        set.add(name);
        return true;
      }
      if(force) set.add(name);
      else set.delete(name);
      return !!force;
    },
    contains(name){ return set.has(name); },
  };
}

function makeElement(tag = 'div', initialClasses = []){
  const listeners = new Map();
  let _innerHTML = '';
  return {
    tagName: String(tag).toUpperCase(),
    className: '',
    textContent: '',
    get innerHTML(){ return _innerHTML; },
    set innerHTML(v){ _innerHTML = String(v == null ? '' : v); if(!_innerHTML) this.children = []; },
    value: '',
    checked: false,
    disabled: false,
    dataset: {},
    style: {},
    attrs: {},
    children: [],
    classList: makeClassList(initialClasses),
    get childElementCount(){ return this.children.length; },
    setAttribute(k, v){ this.attrs[k] = String(v); },
    getAttribute(k){ return Object.prototype.hasOwnProperty.call(this.attrs, k) ? this.attrs[k] : null; },
    appendChild(child){ if(child) this.children.push(child); return child; },
    append(...children){ children.forEach(c => { if(c) this.children.push(c); }); },
    replaceChildren(...children){ this.children = children.filter(Boolean); },
    insertAdjacentHTML(){},
    querySelector(){ return null; },
    querySelectorAll(){ return []; },
    focus(){},
    select(){},
    addEventListener(type, fn){
      if(!listeners.has(type)) listeners.set(type, []);
      listeners.get(type).push(fn);
    },
    removeEventListener(type, fn){
      const arr = listeners.get(type);
      if(!arr) return;
      const idx = arr.indexOf(fn);
      if(idx >= 0) arr.splice(idx, 1);
    },
    dispatch(type, ev = {}){
      const arr = [...(listeners.get(type) || [])];
      return arr.map(fn => fn(Object.assign({type, target: this, preventDefault(){}}, ev)));
    },
    listenerCount(type){ return (listeners.get(type) || []).length; },
    setPointerCapture(){},
    releasePointerCapture(){},
    getBoundingClientRect(){ return {left: 0, width: 200}; },
  };
}

// --- UI-5: Plex async races ---

test('plex.js openPlexDetail and _plexLoadChildren ignore stale responses and errors, and openPlexShell re-checks __plexVisible', async() => {
  const detail = makeElement('div', ['hidden']);
  const backdrop = makeElement('div', ['hidden']);
  const shell = makeElement('div', ['hidden']);
  const childrenHost = makeElement('div');
  const backBtn = makeElement('button');
  const elements = {
    plexDetail: detail,
    plexDetailBackdrop: backdrop,
    plexShell: shell,
    plexBackBtn: backBtn,
  };
  const pending = new Map();
  let renderedItems = [];
  let homeLoads = 0;
  const statusDef = deferred();

  const ctx = vm.createContext({
    Array, Number, String, Object, encodeURIComponent, AbortController,
    setTimeout, clearTimeout,
    _t: (_k, _v, fb) => fb,
    _uiPushLayer(){},
    refreshPlexStatus: () => statusDef.promise,
    loadPlexHome: async() => { homeLoads += 1; },
    _plexRenderDetail: item => {
      renderedItems.push(item.id);
      detail.textContent = `rendered:${item.id}`;
    },
    _plexEmpty: text => ({text}),
    _plexCard: item => ({id: item.id, text: item.title}),
    _plexFetchJson: (url, controller) => {
      const d = deferred();
      pending.set(url, {d, controller});
      return d.promise;
    },
    document: {
      activeElement: null,
      body: {classList: makeClassList()},
      getElementById: id => elements[id] || null,
    },
    window: {
      relaytvPlex: {
        isDetailOpen: () => !detail.classList.contains('hidden'),
      },
    },
  });
  ctx.globalThis = ctx;

  vm.runInContext([
    'let __plexVisible = true;',
    'let __plexReady = true;',
    'let __plexDetailItem = null;',
    'let __plexDetailFocus = null;',
    'let __plexLastFocus = null;',
    'let __plexDetailController = null;',
    'let __plexDetailSerial = 0;',
    'let __plexChildrenController = null;',
    'let __plexChildrenSerial = 0;',
    extractFunction(PLEX_JS, '_plexLoadChildren'),
    extractFunction(PLEX_JS, 'openPlexDetail'),
    extractFunction(PLEX_JS, 'openPlexShell'),
  ].join('\n'), ctx, {filename: 'plex.js'});

  // Stale detail rejection must not clobber newer item detail.
  const firstOpen = ctx.openPlexDetail('itemA', 'A');
  const secondOpen = ctx.openPlexDetail('itemB', 'B');
  assert.equal(pending.get('/plex/items/itemA').controller.signal.aborted, true);
  pending.get('/plex/items/itemB').d.resolve({item: {id: 'itemB', title: 'B'}});
  await secondOpen;
  pending.get('/plex/items/itemA').d.reject(new Error('stale boom'));
  await firstOpen;
  assert.deepEqual(renderedItems, ['itemB']);
  assert.equal(detail.textContent, 'rendered:itemB');

  // Stale children response must not clobber newer children list.
  const firstKids = ctx._plexLoadChildren('showA', childrenHost);
  const secondKids = ctx._plexLoadChildren('showB', childrenHost);
  assert.equal(pending.get('/plex/items/showA/children?limit=100').controller.signal.aborted, true);
  pending.get('/plex/items/showB/children?limit=100').d.resolve({items: [{id: 'epB', title: 'Ep B'}]});
  await secondKids;
  pending.get('/plex/items/showA/children?limit=100').d.resolve({items: [{id: 'epA', title: 'Ep A'}]});
  await firstKids;
  assert.deepEqual(childrenHost.children.map(c => c.id), ['epB']);

  // Closing Plex shell while refreshPlexStatus() is pending skips loadPlexHome().
  vm.runInContext('__plexVisible = false;', ctx);
  const openShellPromise = ctx.openPlexShell();
  vm.runInContext('__plexVisible = false;', ctx);
  statusDef.resolve();
  await openShellPromise;
  assert.equal(homeLoads, 0);
});

// --- UI-5: Seerr async races ---

test('seerr.js openSeerrDetail guards catch by controller and openSeerrShell re-checks __seerrVisible', async() => {
  const detail = makeElement('div', ['hidden']);
  const backdrop = makeElement('div', ['hidden']);
  const shell = makeElement('div', ['hidden']);
  const elements = {
    seerrDetail: detail,
    seerrDetailBackdrop: backdrop,
    seerrShell: shell,
  };
  const pending = new Map();
  let quickConnectCalls = 0;
  let sectionCalls = 0;
  const statusDef = deferred();

  const ctx = vm.createContext({
    Array, Number, String, Object, AbortController,
    _t: (_k, _v, fb) => fb,
    _uiPushLayer(){},
    _seerrDetailUrl: (type, id) => `/seerr/${type}/${id}`,
    _seerrFetchJson: (url, controller) => {
      const d = deferred();
      pending.set(url, {d, controller});
      return d.promise;
    },
    _seerrRenderDetail: item => { detail.textContent = `rendered:${item.id}`; },
    refreshSeerrStatus: () => statusDef.promise,
    startSeerrQuickConnect: () => { quickConnectCalls += 1; },
    _seerrSelectSection: () => { sectionCalls += 1; },
    document: {
      activeElement: null,
      body: {classList: makeClassList()},
      getElementById: id => elements[id] || null,
    },
    window: {
      relaytvSeerr: {
        isDetailOpen: () => !detail.classList.contains('hidden'),
      },
    },
  });
  ctx.globalThis = ctx;

  vm.runInContext([
    'let __seerrVisible = true;',
    'let __seerrEnabled = true;',
    'let __seerrRequestMode = "shared_admin";',
    'let __seerrCallerConnected = true;',
    'let __seerrSection = "trending";',
    'let __seerrDetailItem = null;',
    'let __seerrDetailRef = null;',
    'let __seerrDetailController = null;',
    'let __seerrLastFocus = null;',
    'let __seerrConfigured = true;',
    extractFunction(SEERR_JS, '_seerrCanBrowse'),
    extractFunction(SEERR_JS, 'openSeerrDetail'),
    extractFunction(SEERR_JS, 'openSeerrShell'),
  ].join('\n'), ctx, {filename: 'seerr.js'});

  // Stale non-AbortError rejection must NOT overwrite newer detail.
  const first = ctx.openSeerrDetail('movie', 1, 'First');
  const second = ctx.openSeerrDetail('movie', 2, 'Second');
  pending.get('/seerr/movie/2').d.resolve({id: 2});
  await second;
  pending.get('/seerr/movie/1').d.reject(new Error('stale network failure'));
  await first;
  assert.equal(detail.textContent, 'rendered:2');

  // Closing Seerr shell during refreshSeerrStatus() skips section/quick-connect.
  vm.runInContext('__seerrVisible = false;', ctx);
  const shellOpen = ctx.openSeerrShell();
  vm.runInContext('__seerrVisible = false;', ctx);
  statusDef.resolve();
  await shellOpen;
  assert.equal(quickConnectCalls, 0);
  assert.equal(sectionCalls, 0);
});

// --- UI-5: IPTV loadDirectory race ---

test('iptv.js loadDirectory discards stale out-of-order responses and errors', async() => {
  const host = makeElement('div');
  const search = makeElement('input');
  const pending = new Map();
  const stateObj = {directoryItems: null, directoryController: null, directorySerial: 0};

  const ctx = vm.createContext({
    Array, String, encodeURIComponent, AbortController,
    state: stateObj,
    $: id => (id === 'iptvDirectoryGrid' ? host : (id === 'iptvDirectorySearch' ? search : null)),
    _t: (_k, _v, fb) => fb,
    buildEmptyNode: (_cls, msg) => ({empty: msg}),
    setChildren: (el, nodes) => { el.children = nodes; },
    renderDirectoryItems: items => { host.children = items; },
    api: (url, opts) => {
      const d = deferred();
      pending.set(url, {d, signal: opts && opts.signal});
      return d.promise;
    },
  });

  vm.runInContext(extractFunction(IPTV_JS, 'loadDirectory'), ctx, {filename: 'iptv.js'});

  search.value = 'news';
  const req1 = ctx.loadDirectory();
  search.value = 'sports';
  const req2 = ctx.loadDirectory();
  assert.equal(pending.get('/iptv/directory?q=news').signal.aborted, true);

  pending.get('/iptv/directory?q=sports').d.resolve({items: [{id: 'sp1'}]});
  await req2;
  pending.get('/iptv/directory?q=news').d.reject(new Error('late news failure'));
  await req1;

  assert.deepEqual(stateObj.directoryItems, [{id: 'sp1'}]);
  assert.deepEqual(host.children, [{id: 'sp1'}]);
});

// --- UI-5: app.js renderHistory races & res.ok checks ---

test('app.js renderHistory preserves existing list while loading, ignores stale results, and checks res.ok on actions', async() => {
  const list = makeElement('div');
  list.innerHTML = '<div>previous</div>';
  const clearBtn = makeElement('button');
  clearBtn.dataset.armed = '1';
  const pending = [];
  let closeCalls = 0;
  let refreshCalls = 0;
  let postBehavior = {ok: false, status: 500};

  const ctx = vm.createContext({
    Array, Number, String, JSON,
    fetch: async(url) => {
      if(url === '/history'){
        const d = deferred();
        pending.push(d);
        return d.promise;
      }
      return postBehavior;
    },
    _t: (_k, _v, fb) => fb,
    _uploadBadge: () => '',
    thumbUrl: () => '',
    faviconUrl: () => '',
    displaySub: () => '',
    _fmtTs: () => 'now',
    _fmtTsFull: () => 'now',
    fmtTime: s => String(s),
    closeHistory: () => { closeCalls += 1; },
    refresh: async() => { refreshCalls += 1; },
    window: {addEventListener(){}},
    document: {
      createElement: tag => makeElement(tag),
      getElementById: id => {
        if(id === 'histList') return list;
        if(id === 'histClearBtn') return clearBtn;
        return null;
      },
    },
    setTimeout,
  });

  vm.runInContext([
    'let __historyRenderSeq = 0;',
    extractFunction(APP_JS, 'fetchHistory'),
    extractFunction(APP_JS, 'renderHistory'),
    extractFunction(APP_JS, 'bindHistoryUi'),
  ].join('\n'), ctx, {filename: 'app.js'});

  // Existing content stays visible until fetchHistory resolves.
  const firstRender = ctx.renderHistory();
  assert.equal(list.innerHTML, '<div>previous</div>');
  const secondRender = ctx.renderHistory();

  pending[1].resolve({ok: true, json: async() => ({history: [{title: 'Fresh'}]})});
  await secondRender;
  assert.equal(list.children.length, 1);

  // Stale rejection from firstRender must NOT replace Fresh.
  pending[0].resolve({ok: false, status: 503, json: async() => ({})});
  await firstRender;
  assert.equal(list.children.length, 1);
  assert.equal(list.children[0].children[1].children[0].children[0].textContent, 'Fresh');

  // Non-OK /history/play and /history/requeue do not close modal or refresh.
  const btns = list.children[0].children[1].children[3].children;
  const playBtn = btns[0];
  const queueBtn = btns[1];
  await playBtn.onclick();
  assert.equal(closeCalls, 0);
  await queueBtn.onclick();
  assert.equal(refreshCalls, 0);

  // Non-OK /history/clear does not trigger re-fetch.
  ctx.bindHistoryUi();
  const fetchCountBeforeClear = pending.length;
  await clearBtn.onclick();
  assert.equal(pending.length, fetchCountBeforeClear);

  // Non-OK standalone fetch shows error message cleanly instead of rejecting.
  const errRender = ctx.renderHistory();
  pending[pending.length - 1].resolve({ok: false, status: 500, json: async() => ({})});
  await errRender;
  assert.equal(list.children.length, 1);
  assert.equal(list.children[0].textContent, 'Something went wrong');
});

test('app.js history Play and Queue send history_id, keep index for legacy rows, and re-render on 409', async() => {
  const list = makeElement('div');
  const posts = [];
  let postStatus = 200;
  let historyFetches = 0;
  const ctx = vm.createContext({
    Array, Number, String, JSON,
    fetch: async(url, opts) => {
      if(url === '/history'){
        historyFetches += 1;
        return {ok: true, json: async() => ({history: [
          {title: 'With id', history_id: 'hid-1'},
          {title: 'Legacy'},
        ]})};
      }
      posts.push({url, body: JSON.parse(opts.body)});
      return {ok: postStatus < 400, status: postStatus};
    },
    _t: (_k, _v, fb) => fb,
    _uploadBadge: () => '',
    thumbUrl: () => '',
    faviconUrl: () => '',
    displaySub: () => '',
    _fmtTs: () => 'now',
    _fmtTsFull: () => 'now',
    fmtTime: s => String(s),
    closeHistory: () => {},
    refresh: async() => {},
    window: {addEventListener(){}},
    document: {
      createElement: tag => makeElement(tag),
      getElementById: id => (id === 'histList' ? list : null),
    },
    setTimeout,
  });
  vm.runInContext([
    'let __historyRenderSeq = 0;',
    extractFunction(APP_JS, 'fetchHistory'),
    extractFunction(APP_JS, 'renderHistory'),
    extractFunction(APP_JS, 'bindHistoryUi'),
  ].join('\n'), ctx, {filename: 'app.js'});

  await ctx.renderHistory();
  const btnsOf = i => list.children[i].children[1].children[3].children;
  await btnsOf(0)[0].onclick();
  await btnsOf(0)[1].onclick();
  await btnsOf(1)[0].onclick();
  await btnsOf(1)[1].onclick();
  assert.deepEqual(posts.map(p => [p.url, p.body]), [
    ['/history/play', {history_id: 'hid-1', index: 0}],
    ['/history/requeue', {history_id: 'hid-1', index: 0}],
    ['/history/play', {index: 1}],
    ['/history/requeue', {index: 1}],
  ]);

  postStatus = 409;
  const before = historyFetches;
  await btnsOf(0)[0].onclick();
  await btnsOf(0)[1].onclick();
  assert.equal(historyFetches, before + 2);
});

// --- UI-7: Offline weather geocoding & settings save guard ---

test('app.js geocodeWeatherCity and geocodeWeatherCandidates survive offline fetch rejections', async() => {
  const ctx = vm.createContext({
    Array, Number, String, encodeURIComponent,
    AbortController, setTimeout, clearTimeout,
    fetch: async() => { throw new TypeError('Failed to fetch'); },
    document: {documentElement: {lang: 'en'}},
    window: {},
  });
  vm.runInContext([
    extractFunction(APP_JS, 'geocodeWeatherCity'),
    extractFunction(APP_JS, 'geocodeWeatherCandidates'),
  ].join('\n'), ctx, {filename: 'app.js'});

  assert.equal(await ctx.geocodeWeatherCity('Chicago'), null);
  assert.deepEqual(Array.from(await ctx.geocodeWeatherCandidates('Chicago', 5)), []);
});

test('app.js _submitSettingsSave disables buttons before geocode, prevents duplicate submit, and uses _settingsErrorMessage', async() => {
  const saveBtn = makeElement('button');
  const settingsTabPanel = makeElement('div');
  const weatherCityInput = makeElement('input');
  weatherCityInput.value = 'Austin';
  const banner = makeElement('div');
  const geocodeDef = deferred();
  const errors = [];
  let settingsPosts = 0;

  const elements = {
    settingsTabPanel, setWeatherCity: weatherCityInput,
    settingsErrorBanner: banner,
  };

  // Extract inner _submitSettingsSave block cleanly with its guard variable.
  const marker = 'let __settingsSaveInFlight = false;';
  const start = APP_JS.indexOf(marker);
  assert.ok(start > 0);
  const fnStart = APP_JS.indexOf('async function _submitSettingsSave(', start);
  const fnText = extractFunction(APP_JS.slice(fnStart), '_submitSettingsSave');

  const ctx = vm.createContext({
    Array, Number, String, Object, JSON,
    saveBtn, weatherCityInput,
    __settingsBaseline: {},
    WEATHER_LOCATION_STATE: {location_name: 'New York, NY', latitude: 40.7128, longitude: -74.006},
    SETTINGS_TV_CONTROL_BASELINE: {},
    __weatherGeocodeSeq: 0,
    __settingsDirty: true,
    _tt: (_k, _v, fb) => fb,
    _t: (_k, _v, fb) => fb,
    _clearSettingsErrorBanner(){},
    _showSettingsError: msg => errors.push(msg),
    setWeatherLocationMeta(){},
    setWeatherLocation(){},
    weatherLocationSummary: n => n,
    jellyfinCredentialsError: () => '',
    selectPlexServerIfChanged: async() => {},
    geocodeWeatherCity: () => geocodeDef.promise,
    _plexErrorMessage: () => { throw new Error('must not call _plexErrorMessage'); },
    fetch: async(url) => {
      if(url === '/settings'){
        settingsPosts += 1;
        return {ok: false, status: 500, json: async() => ({})};
      }
      return {ok: true, json: async() => ({})};
    },
    document: {getElementById: id => elements[id] || null},
  });
  vm.runInContext([
    extractFunction(APP_JS, '_settingsErrorMessage'),
    extractFunction(APP_JS, 'providerEdits'),
    'const _snapshotSettingsControls = () => ({});',
    'let __settingsSaveInFlight = false;',
    fnText,
  ].join('\n'), ctx, {filename: 'app.js'});

  const first = ctx._submitSettingsSave();
  // Disabled immediately before geocode resolves.
  assert.equal(saveBtn.disabled, true);
  assert.equal(settingsTabPanel.inert, true);

  // Duplicate submit while in flight is ignored.
  const second = await ctx._submitSettingsSave();
  assert.equal(second, false);
  assert.equal(settingsPosts, 0);

  geocodeDef.resolve({location_name: 'Austin, TX', latitude: 30.27, longitude: -97.74});
  const firstResult = await first;
  assert.equal(firstResult, false);
  assert.equal(settingsPosts, 1);
  assert.equal(saveBtn.disabled, false);
  assert.equal(settingsTabPanel.inert, false);
  assert.match(errors[0], /Failed to save settings/i);
  assert.doesNotMatch(errors[0], /Plex/i);
});

// --- UI-8: Scrubber listener removal & localized link tip ---

test('app.js initScrubber removes window listeners synchronously before _commitSeekFromPct resolves', async() => {
  const bar = makeElement('div');
  const win = makeElement('window');
  const seekDef = deferred();

  const ctx = vm.createContext({
    Math, Number,
    __lastStatus: {playing: true, duration: 100, now_playing: {}},
    __scrubbing: false,
    __scrubPct: 0,
    _isNowPlayingLive: () => false,
    _pctFromClientX: () => 0.5,
    _setProgressFill(){},
    _updatePreviewTime(){},
    _commitSeekFromPct: () => seekDef.promise,
    window: win,
    document: {getElementById: id => (id === 'progress' ? bar : null)},
  });

  vm.runInContext(extractFunction(APP_JS, 'initScrubber'), ctx, {filename: 'app.js'});
  ctx.initScrubber();
  bar.dispatch('pointerdown', {clientX: 10, pointerId: 1});
  assert.equal(win.listenerCount('pointermove'), 1);
  assert.equal(win.listenerCount('pointerup'), 1);
  assert.equal(win.listenerCount('pointercancel'), 1);

  win.dispatch('pointerup', {clientX: 100});
  // Removed synchronously while seek promise is still unresolved.
  assert.equal(win.listenerCount('pointermove'), 0);
  assert.equal(win.listenerCount('pointerup'), 0);
  assert.equal(win.listenerCount('pointercancel'), 0);
  seekDef.resolve();
});

test('app.js _setAddHelper uses translated link tip instead of hardcoded data-default', () => {
  const helper = makeElement('div');
  helper.setAttribute('data-default', 'English default');
  const ctx = vm.createContext({
    String,
    _t: key => (key === 'link.tip_clipboard_paste_works_automatically' ? 'Consejo en español' : ''),
    document: {getElementById: id => (id === 'addHelperTxt' ? helper : null)},
  });
  vm.runInContext(extractFunction(APP_JS, '_setAddHelper'), ctx, {filename: 'app.js'});
  ctx._setAddHelper('', '');
  assert.equal(helper.textContent, 'Consejo en español');
});

// --- Quick Frontend Lows ---

test('app.js volume slider deduplicates pointerup + change for the same value', async() => {
  const slider = makeElement('input');
  slider.value = '65';
  const posts = [];

  const ctx = vm.createContext({
    Math, Number, Date,
    __remoteVolumeKnownValue: null,
    localStorage: {getItem: () => null},
    _renderRemoteVolume(){},
    post: async(url, body) => { posts.push({url, body}); },
    document: {getElementById: id => (id === 'remoteVolSlider' ? slider : null)},
  });

  // Extract bindRemoteVolumeSlider or the commit binding snippet.
  const bindFnStart = APP_JS.indexOf('function initRemoteVolumeSlider(');
  const fnName = bindFnStart >= 0 ? 'initRemoteVolumeSlider' : 'bindRemoteVolumeSlider';
  vm.runInContext(extractFunction(APP_JS, fnName), ctx, {filename: 'app.js'});
  ctx[fnName]();

  slider.dispatch('pointerup');
  slider.dispatch('change');
  assert.equal(posts.length, 1);
  assert.equal(posts[0].body.set, 65);

  slider.value = '80';
  slider.dispatch('change');
  assert.equal(posts.length, 2);
  assert.equal(posts[1].body.set, 80);
});

test('peers.js adoptCandidate matches token error case-insensitively', async() => {
  const urlInput = makeElement('input');
  const nameInput = makeElement('input');
  let formShown = false;
  let helperMsg = '';
  const stateObj = {adopting: ''};

  const ctx = vm.createContext({
    state: stateObj,
    $: id => (id === 'peerUrlInput' ? urlInput : (id === 'peerNameInput' ? nameInput : null)),
    _t: (_k, _v, fb) => fb,
    setStatus(){},
    render(){},
    toggleAddForm: show => { formShown = show; },
    setAddHelper: msg => { helperMsg = msg; },
    load: async() => {},
    postJson: async() => { throw new Error('API Token required'); },
  });

  vm.runInContext(extractFunction(PEERS_JS, 'adoptCandidate'), ctx, {filename: 'peers.js'});
  await ctx.adoptCandidate({base_url: 'http://10.0.0.9:8087', device_name: 'Den'});
  assert.equal(formShown, true);
  assert.equal(urlInput.value, 'http://10.0.0.9:8087');
  assert.equal(nameInput.value, 'Den');
  assert.match(helperMsg, /API token/i);
});

test('x11_overlay.js blocks backslash protocol-relative link and image URLs', () => {
  const linkMatch = OVERLAY_JS.match(/const safeLinkUrl = (.+);/);
  const imgMatch = OVERLAY_JS.match(/const safeImageUrl = (.+);/);
  assert.ok(linkMatch && imgMatch);

  const checkLink = new Function('rawLinkUrl', `return (${linkMatch[1]});`);
  const checkImg = new Function('rawImageUrl', `return (${imgMatch[1]});`);

  for(const bad of ['/\\evil.com', '\\\\evil.com', '//evil.com', '\\/evil.com']){
    assert.equal(checkLink(bad), '', `link should block ${bad}`);
    assert.equal(checkImg(bad), '', `image should block ${bad}`);
  }
  assert.equal(checkLink('/ui/settings'), '/ui/settings');
  assert.equal(checkLink('https://example.com/path'), 'https://example.com/path');
  assert.equal(checkImg('/thumbs/abc.jpg'), '/thumbs/abc.jpg');
  assert.equal(checkImg('data:image/png;base64,AAAA'), 'data:image/png;base64,AAAA');
});

test('idle.html versions i18n.js with __UI_ASSET_V__', () => {
  assert.match(IDLE_HTML, /<script src="\/static\/ui\/i18n\.js\?v=__UI_ASSET_V__"><\/script>/);
});
