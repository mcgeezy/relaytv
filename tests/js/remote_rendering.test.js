// SPDX-License-Identifier: GPL-3.0-only
'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const ui = path.join(__dirname, '../../app/relaytv_app/static/ui');
const scripts = ['realtime_transport.js', 'app.js', 'jellyfin.js'].map(file =>
  new vm.Script(fs.readFileSync(path.join(ui, file), 'utf8'), {filename:file}));

function element(){
  const classes = new Set();
  return {
    children: [], style: {}, dataset: {},
    classList: {
      add: name => classes.add(name), remove: name => classes.delete(name),
      contains: name => classes.has(name),
      toggle: (name, on) => on ? classes.add(name) : classes.delete(name),
    },
    set innerHTML(value){ this.children.length = 0; },
    appendChild(child){ this.children.push(child); },
    setAttribute(){}, addEventListener(){},
  };
}

function fixture(){
  const elements = {queue:element(), pos:element(), dur:element(), now:element(), nowSub:element(),
    picon:element(), nHeroArt:element(), settingsBackdrop:element(), aboutBackdrop:element()};
  elements.settingsBackdrop.classList.add('hidden');
  elements.aboutBackdrop.classList.add('hidden');
  const intervals = new Map();
  const timeouts = new Map();
  const listeners = {};
  const addEventListener = (type, fn) => { listeners[type] = fn; };
  let id = 0;
  const document = {
    visibilityState:'visible', body:element(), addEventListener, removeEventListener(){},
    createElement:element, getElementById:key => elements[key] || null,
    querySelector:sel => sel.startsWith('.qTile') ? elements.queue.children[0] : null,
    querySelectorAll:() => [],
  };
  const ctx = vm.createContext({
    URL, URLSearchParams, document, addEventListener, requestAnimationFrame:fn => fn(),
    fetch:async () => ({ok:true, json:async () => ({})}),
    setInterval(fn, ms){ intervals.set(++id, {fn, ms}); return id; },
    clearInterval:key => intervals.delete(key),
    setTimeout(fn, ms){ timeouts.set(++id, {fn, ms}); return id; },
    clearTimeout:key => timeouts.delete(key),
  });
  ctx.window = ctx;
  scripts.forEach(script => script.runInContext(ctx));
  const visibility = state => {
    document.visibilityState = state;
    listeners.visibilitychange({type:'visibilitychange'});
  };
  return {ctx, elements, visibility, intervals, timeouts, listeners};
}

const status = {
  playing:true, has_now_playing:true, position:1, duration:240, browse_connected:true, queue_length:2,
  queue:[{queue_id:'a', title:'One', provider:'jellyfin'}, {queue_id:'b', title:'Two'}],
};

test('position ticks keep queue nodes while metadata, branding, order, locale and action IDs stay current', () => {
  const {ctx, elements} = fixture();
  let peerUpdates = 0;
  ctx.relaytvPeers = {syncPlayback(){ peerUpdates++; }};
  ctx._applyUiStatusEvent(structuredClone(status));
  const first = elements.queue.children[0];
  const position = elements.pos.textContent;
  ctx._applyUiPlaybackEvent({position:24});
  ctx._applyUiStatusEvent({...structuredClone(status), position:25});
  assert.ok(elements.queue.children[0] === first, 'position-only tick rebuilt queue tiles');
  assert.notEqual(elements.pos.textContent, position);
  assert.equal(peerUpdates, 3);

  const next = structuredClone(status);
  next.jellyfin_server_type = 'emby';
  ctx._applyUiStatusEvent(next);
  assert.equal(elements.queue.children[0].children[0].children[0].src, '/pwa/emby.svg');
  next.queue[0].available = false;
  ctx._applyUiStatusEvent(next);
  assert.ok(elements.queue.children[0].classList.contains('isUnavailable'));
  next.queue.reverse();
  ctx._applyUiStatusEvent(next);
  assert.equal(elements.queue.children[0].dataset.queueId, 'b');
  next.queue[0] = {...next.queue[0], queue_id:'replacement'};
  ctx._applyUiStatusEvent(next);
  let action;
  ctx.openQueueMenu = (index, item) => { action = [index, item.queue_id]; };
  elements.queue.children[0].children[3].onclick();
  assert.deepEqual(action, [0, 'replacement']);

  ctx.refresh = async () => ctx.renderStatus(next);
  ctx.RelayTVI18n = {t:key => key === 'queue.item_actions' ? 'Aktionen' : key};
  ctx._rerenderLocalizedUi();
  assert.equal(elements.queue.children[0].children[3].title, 'Aktionen');
});

test('a rejected removal restores a hidden tile even when refresh returns the identical snapshot', async () => {
  const {ctx, elements} = fixture();
  ctx._applyUiStatusEvent(status);
  ctx._showToast = () => {};
  ctx.fetch = async () => ({ok:false, status:409, json:async () => ({})});
  ctx.refresh = async () => ctx.renderStatus(status);
  ctx.qSoftRemove(0, 'a');
  assert.ok(elements.queue.children[0].classList.contains('qPendingRemove'));
  await ctx._flushPendingRemove();
  assert.equal(elements.queue.children[0].classList.contains('qPendingRemove'), false);
});

test('hidden polling and retries stop, then wake and transport recovery refresh once per event', async () => {
  const {ctx, elements, intervals, visibility, timeouts, listeners} = fixture();
  const reads = [];
  ctx.fetch = async url => {
    reads.push(url);
    const body = url === '/realtime/capabilities'
      ? {protocol_version:1, sse:{enabled:true, ui:'/ui/events'}, websocket:{enabled:false}}
      : status;
    return {ok:true, json:async () => body};
  };
  const streams = [];
  ctx.EventSource = class {
    constructor(){ streams.push(this); }
    addEventListener(name, fn){ this[name] = fn; }
    close(){}
  };
  let providerReads = 0;
  let settingsReads = 0;
  ctx.relaytvSeerr = {refreshStatus(){ providerReads++; }};
  ctx.loadSettingsUi = async () => { settingsReads++; };
  const settle = () => new Promise(resolve => setImmediate(resolve));
  ctx._bindUiPolling();
  await settle();
  assert.equal(intervals.size, 4);
  streams[0].status({data:JSON.stringify(status)});
  streams[0].onerror();
  assert.equal(timeouts.size, 1);
  visibility('hidden');
  assert.equal(intervals.size, 0);
  assert.equal(timeouts.size, 0);
  ctx._scheduleUiEventReconnect();
  assert.equal(timeouts.size, 0);
  listeners.online({type:'online'});
  await settle();
  assert.equal(streams.length, 1);
  assert.equal(providerReads, 0);

  visibility('visible');
  await settle();
  assert.equal(streams.length, 2);
  assert.equal(intervals.size, 4);
  assert.equal(providerReads, 1);
  assert.equal(reads.filter(url => url === '/status').length, 1);
  elements.settingsBackdrop.classList.remove('hidden');
  streams[1].hello({data:'{}'});
  await settle();
  assert.equal(settingsReads, 1);
  visibility('hidden');
  visibility('visible');
  await settle();
  assert.equal(settingsReads, 2, 'healthy stream does not guarantee fresh settings');
  assert.equal(intervals.size, 4);
  ctx.__settingsDirty = true;
  listeners.online({type:'online'});
  assert.equal(settingsReads, 3, 'merge fresh settings around drafts on recovery');
  assert.equal(providerReads, 1, 'Settings already reads provider access');
});

test('About is the first and only assignment of the external support image', () => {
  const {ctx, elements} = fixture();
  const html = fs.readFileSync(path.join(ui, 'index.html'), 'utf8');
  const tag = html.match(/<img class="aboutSupportImg"[^>]+>/)[0];
  assert.doesNotMatch(tag, /\ssrc=/);
  const requests = [];
  elements.aboutBackdrop.querySelector = () => ({
    dataset:{src:tag.match(/data-src="([^"]+)"/)[1]},
    hasAttribute:() => requests.length > 0,
    set src(value){ requests.push(value); },
  });
  ctx.openAbout();
  ctx.closeAbout({fromNav:true});
  ctx.openAbout();
  assert.equal(requests.length, 1);
  assert.match(requests[0], /^https:\/\/img\.buymeacoffee\.com\//);
});

test('hidden queue and provider pushes avoid background reads and rendering, including Plex and TV polls', async () => {
  const {ctx, elements, intervals} = fixture();
  const calls = [];
  ctx.refresh = async () => calls.push('refresh');
  ctx.loadSettingsUi = async () => calls.push('settings');
  ctx.fetch = async url => { calls.push(url); return {ok:false}; };
  ctx._applyUiStatusEvent(status);
  const first = elements.queue.children[0];
  elements.settingsBackdrop.classList.remove('hidden');
  vm.runInContext("__plexLinkFlowId = 'flow'", ctx);
  ctx._startPlexAutoPoll(async () => calls.push('plex'));
  const poll = Array.from(intervals.values())[0].fn;
  ctx.document.visibilityState = 'hidden';
  ctx._applyUiJellyfinEvent({refresh_settings:true, refresh_status:true});
  poll();
  await ctx._refreshTvStatus();
  elements.settingsBackdrop.classList.add('hidden');
  ctx._applyUiQueueEvent({queue:[{queue_id:'replacement'}]});
  assert.ok(elements.queue.children[0] === first);
  assert.deepEqual(calls, []);
  ctx.document.visibilityState = 'visible';
  ctx._flushDeferredStatusRender();
  assert.equal(elements.queue.children[0].dataset.queueId, 'replacement');
  elements.settingsBackdrop.classList.remove('hidden');
  poll();
  await ctx._refreshTvStatus();
  assert.deepEqual(calls, ['plex', '/tv/status']);
});

test('realtime status syncs an open peer picker while the main queue stays locked', () => {
  const {ctx, elements} = fixture();
  ctx._applyUiStatusEvent(status);
  elements.peersBackdrop = element();
  let ids;
  ctx.relaytvPeers = {syncPlayback(){
    ids = Array.from(vm.runInContext('__lastStatus.queue', ctx), item => item.queue_id);
  }};
  ctx._applyUiQueueEvent({queue:[{queue_id:'c'}, {queue_id:'d'}]});
  assert.deepEqual(ids, ['c', 'd']);
  assert.equal(elements.queue.children[0].dataset.queueId, 'a');
});

test('wake exposes the newest pushed queue before its first playback read settles', async () => {
  const {ctx, elements} = fixture();
  ctx._applyUiStatusEvent(status);
  ctx.document.visibilityState = 'hidden';
  const next = {...status, queue:status.queue.slice().reverse()};
  ctx._applyUiStatusEvent(next);
  assert.equal(elements.queue.children[0].dataset.queueId, 'a');
  let release;
  ctx.fetch = url => url === '/playback/state' ? new Promise(resolve => { release = resolve; })
    : Promise.resolve({ok:true, json:async () => next});
  ctx.document.visibilityState = 'visible';
  ctx._refreshUiAfterReconnect();
  assert.equal(typeof release, 'function');
  assert.equal(elements.queue.children[0].dataset.queueId, 'b');
  release({ok:true, json:async () => next});
  await ctx.__refreshInFlight;
});

test('a full read started before wake cannot mark a same-length replacement fresh', async () => {
  const {ctx, elements} = fixture();
  const next = {...status, queue:[{queue_id:'c'}, {queue_id:'d'}]};
  const reads = [];
  ctx._applyUiStatusEvent(status);
  let release, started;
  const held = new Promise(resolve => { started = resolve; });
  ctx.fetch = async url => {
    reads.push(url);
    if (reads.length === 1) return {ok:false};
    if (reads.length === 2) return new Promise(resolve => { release = resolve; started(); });
    return {ok:true, json:async () => url === '/status' ? next : {playing:true, has_now_playing:true, queue_length:2}};
  };
  const before = ctx.refresh();
  await held;
  ctx._refreshUiAfterReconnect();
  const followup = ctx.__refreshFollowupPromise;
  release({ok:true, json:async () => status});
  await Promise.all([before, followup]);
  assert.deepEqual(reads, ['/playback/state','/status','/playback/state','/status']);
  assert.equal(elements.queue.children[0].dataset.queueId, 'c');
});

test('recovery retries failed artwork once while ordinary playback ticks reuse healthy nodes', async () => {
  const {ctx, elements} = fixture();
  ctx.fetch = async () => ({ok:true, json:async () => status});
  ctx._applyUiStatusEvent(status);
  const tile = () => elements.queue.children[0];
  const first = tile();
  const thumb = first.children[0];
  const image = thumb.children[0];
  image.remove = () => thumb.children.splice(0, 1);
  image.onerror();
  ctx._applyUiPlaybackEvent({position:5});
  assert.equal(tile(), first);
  ctx._refreshUiAfterReconnect();
  await ctx.__refreshInFlight;
  const healthy = tile();
  assert.equal(healthy.children[0].children[0]?.src, image.src);
  ctx._refreshUiAfterReconnect();
  await ctx.__refreshInFlight;
  assert.equal(tile(), healthy);
});

test('losing Plex last withdraws unified Browse immediately, even with its button already shown', () => {
  const {ctx, elements} = fixture();
  elements.jellyfinOpenBtn = element();
  vm.runInContext(fs.readFileSync(path.join(ui, 'plex.js'), 'utf8'), ctx);
  ctx.updatePlexStatus({enabled:true, linked:true, server_selected:true});
  vm.runInContext('__jfUiVisible = true', ctx);
  ctx._applyUiStatusEvent({...status, browse_connected:false});
  assert.equal(elements.jellyfinOpenBtn.disabled, false);
  ctx.updatePlexStatus({enabled:false});
  assert.equal(elements.jellyfinOpenBtn.disabled, true);
  assert.equal(vm.runInContext('__jfUiVisible', ctx), false);
});

test('a visible interaction lock cannot defer withdrawal of the last Browse provider', () => {
  const {ctx, elements} = fixture();
  elements.jellyfinOpenBtn = element();
  ctx._applyUiStatusEvent(status);
  assert.equal(elements.jellyfinOpenBtn.disabled, false);
  elements.settingsBackdrop.classList.remove('hidden');
  ctx._applyUiStatusEvent({...status, browse_connected:false});
  assert.equal(elements.jellyfinOpenBtn.disabled, true);
});
