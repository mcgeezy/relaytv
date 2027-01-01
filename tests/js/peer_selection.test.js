// SPDX-License-Identifier: GPL-3.0-only
'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');
const source = fs.readFileSync(path.join(__dirname, '../../app/relaytv_app/static/ui/peers.js'), 'utf8');
const app = fs.readFileSync(path.join(__dirname, '../../app/relaytv_app/static/ui/app.js'), 'utf8');
const realtime = require('../../app/relaytv_app/static/ui/realtime_transport.js');

function extract(name, script = source){
  const start = script.indexOf(`async function ${name}(`) >= 0
    ? script.indexOf(`async function ${name}(`)
    : script.indexOf(`function ${name}(`);
  assert.ok(start >= 0, name);
  let depth = 0;
  const body = script.indexOf('{', script.indexOf(')', start));
  for (let i = body; i < script.length; i++) {
    if (script[i] === '{') depth++;
    else if (script[i] === '}' && --depth === 0) return script.slice(start, i + 1);
  }
  throw Error(name);
}

function item(id){
  return {url:`https://example.com/${id}`, title:id.toUpperCase(), queue_id:id};
}

function fixture(){
  const status = {queue: [item('a')]};
  const state = {mode: 'send', items: [], deselected: new Set(), scopedSelection: null};
  const backdrop = {classList: {remove(){}}};
  const sent = [];
  const messages = [];
  const events = new Map();
  const peer = {id:'bedroom', name:'Bedroom', online:true};
  const context = vm.createContext({
    state, peer, Set, encodeURIComponent, document: {activeElement: null},
    __lastStatus: status,
    $: id => id === 'peersBackdrop' ? backdrop : null,
    isOpen: () => false, setStatus: (msg, kind) => messages.push({msg, kind}),
    setAddHelper(){}, toggleAddForm(){}, syncModes(){},
    load: async() => {},
    fetch: async (url, opts) => {
      sent.push({url, body:JSON.parse(opts.body)});
      return {ok:true, json:async () => ({})};
    },
    sendSummary: () => ({msg:'Sent', kind:'ok'}),
    render: () => context.buildItems(),
    // Model the main remote deferring its redraw while the sheet is open.
    renderStatus(){},
    window: {},
    __uiEventSource: null, __uiEventGeneration: 1,
    __uiRealtimeSequence: realtime.createSequenceTracker(),
    _uiEventMarkAlive(){},
    EventSource: class {
      addEventListener(name, fn){ events.set(name, fn); }
    },
  });
  for (const name of ['_t', 'lastStatus', 'playbackActive', 'itemRow', 'buildItems', 'isSelected', 'selectedNow',
    'selectedQueueIndexes', 'nothingToSend', 'sendRequest', 'sendToPeer', 'api', 'postJson', 'open',
    'syncPlayback']) {
    vm.runInContext(extract(name), context);
  }
  for (const name of ['_openUiSseTransport', '_parseUiEventPayload', '_dispatchUiRealtimeEvent', '_applyUiStatusEvent']) {
    vm.runInContext(extract(name, app), context);
  }
  vm.runInContext('_openUiSseTransport({}, 1)', context);
  return {
    status, state, context, sent, messages, peer,
    request: () => JSON.parse(JSON.stringify(context.sendRequest(peer))),
    send: () => context.sendToPeer(peer),
    push: data => events.get('status')({data:JSON.stringify(data)}),
  };
}

test('sending the only tile retains its explicit id in the request', () => {
  const f = fixture();
  vm.runInContext("open({index:0, queueId:'a'})", f.context);
  assert.deepEqual(f.request().body, {mode: 'move', queue_ids: ['a']});
});

test('tile selection excludes items arriving while the sheet is open', () => {
  const f = fixture();
  vm.runInContext("open({index:0, queueId:'a'})", f.context);
  f.status.queue.push({url: 'https://example.com/b', title: 'B', queue_id: 'b'});
  vm.runInContext('buildItems()', f.context);
  assert.deepEqual(f.request().body.queue_ids, ['a']);
  // The selected tile disappears: its replacement must not become selected.
  f.status.queue.shift();
  vm.runInContext('buildItems()', f.context);
  assert.equal(f.request(), null);
});

test('Send freezes displayed IDs before a status-driven redraw can add picks', async () => {
  const f = fixture();
  f.status.queue.push(item('b'));
  vm.runInContext('open({})', f.context);
  f.push({queue:[item('b'), item('a'), item('c')]});
  await f.send();
  assert.deepEqual(f.sent, [{url:'/peers/bedroom/send', body:{mode:'move', queue_ids:['a', 'b']}}]);
  assert.deepEqual(Array.from(f.state.items, row => row.queueId), ['b', 'a', 'c']);
});

test('a delivered status that replaces even one selected row requires another click', async () => {
  const f = fixture();
  f.status.queue.push(item('b'));
  vm.runInContext('open({})', f.context);
  f.push({queue:[item('c'), item('b')]});
  await f.send();
  assert.deepEqual(f.sent, []);
  assert.match(f.messages.at(-1).msg, /selection changed/i);
  assert.deepEqual(Array.from(f.state.items, row => row.queueId), ['c', 'b']);
  await f.send();
  assert.deepEqual(f.sent, [{url:'/peers/bedroom/send', body:{mode:'move', queue_ids:['c', 'b']}}]);
});

test('rows without stable IDs stay visible and cannot become positional sends', async () => {
  const f = fixture();
  f.status.queue.unshift({...item('legacy'), queue_id:''});
  vm.runInContext('open({})', f.context);
  assert.equal(f.state.items[0].sendable, false);
  await f.send();
  assert.deepEqual(f.sent, [{url:'/peers/bedroom/send', body:{mode:'move', queue_ids:['a']}}]);
});

test('a handoff requires the displayed playing item and never falls through to a queue send', async () => {
  const f = fixture();
  Object.assign(f.status, {playing:true, now_playing:{...item('now'), provider:'YouTube'}});
  vm.runInContext('open({})', f.context);
  assert.deepEqual(f.request(), {path:'/peers/bedroom/handoff', body:{
    keep_local:false, queue_ids:['a'], expected_url:item('now').url,
    expected_provider:'youtube', expected_queue_id:'now',
  }});
  f.push({...f.status, now_playing:item('next')});
  await f.send();
  assert.deepEqual(f.sent, []);
  assert.match(f.messages.at(-1).msg, /selection changed/i);
});

test('a handoff without a queue ID still checks the displayed URL and provider', () => {
  const f = fixture();
  Object.assign(f.status, {playing:true, now_playing:{url:item('now').url}});
  vm.runInContext('open({})', f.context);
  assert.deepEqual(f.request().body, {
    keep_local:false, queue_ids:['a'], expected_url:item('now').url, expected_provider:'',
  });
});

test('a stale queue conflict retires an older status read and waits for a full refresh', async () => {
  const f = fixture();
  vm.runInContext('open({})', f.context);
  f.context.fetch = async () => ({ok:false, status:409, json:async () => ({detail:'queue changed; refresh and retry'})});
  const reads = [];
  const renders = [];
  let releaseOld;
  let releaseNew;
  Object.assign(f.context, {
    __lastStatusFullFetchTs:0,
    __refreshInFlight:null, __refreshFollowupPromise:null, __refreshPendingFollowup:false,
    __uiRealtimeMutationEpoch:0, __uiRealtimeStatusEpoch:0,
    _connSignal(){},
    _hasNowPlayingItem: () => false,
    renderStatus: status => renders.push(status),
    _fetchWithTimeout: async url => {
      reads.push(url);
      if (url === '/playback/state') {
        return {ok:true, json:async () => ({queue_length:1, has_now_playing:false, playing:false})};
      }
      return new Promise(resolve => {
        if (releaseOld) releaseNew = resolve;
        else releaseOld = resolve;
      });
    },
  });
  for (const name of ['_mergePlaybackStateIntoStatus', '_shouldRefreshFullStatus', '_fetchFastPlaybackState',
    '_fetchFullStatus', '_uiRealtimeEpoch', '_uiPlaybackEpoch', '_uiStatusEpoch', '_uiQueueEpoch',
    '_executeRefresh', '_startRefreshRun', 'refresh']) {
    vm.runInContext(extract(name, app), f.context);
  }
  f.context.window.refresh = f.context.refresh;
  const oldRefresh = f.context.refresh();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(typeof releaseOld, 'function', 'old /status must already be in flight');
  const send = f.send();
  await new Promise(resolve => setImmediate(resolve));
  assert.match(f.messages.at(-1).msg, /queue changed/i);
  assert.equal(f.state.sending, 'bedroom', 'the send must wait for recovery before allowing a retry');
  releaseOld({ok:true, json:async () => f.status});
  await oldRefresh;
  await new Promise(resolve => setImmediate(resolve));
  assert.deepEqual(renders, [], 'the older response must not update the remote after a conflict');
  assert.deepEqual(reads, ['/playback/state', '/status', '/playback/state', '/status']);
  assert.equal(typeof releaseNew, 'function');
  releaseNew({ok:true, json:async () => ({queue:[item('b')], queue_length:1})});
  await send;
  assert.deepEqual(f.request().body.queue_ids, ['b']);
  assert.equal(f.peer.online, true);
  assert.equal(f.state.sending, '');
});

test('room management rows cannot send and the queue still opens in send mode', () => {
  const {context} = fixture();
  const sent = [];
  const makeElement = tag => ({
    tag, children: [], events: {}, classList: {add() {}},
    addEventListener(type, fn) { this.events[type] = fn; },
    appendChild(child) { this.children.push(child); },
  });
  context.document.createElement = makeElement;
  context.$ = id => id === 'peersBackdrop' ? {classList:{add(){}, remove(){}}} : null;
  context._t = (_key, _vars, fallback) => fallback;
  context.peerMeta = () => ({text:''});
  context.nothingToSend = () => false;
  context.sendToPeer = peer => sent.push(peer.id);
  vm.runInContext(extract('deviceRow'), context);
  const peer = {id:'bedroom', name:'Bedroom', online:true};
  context.open({manage:true});
  const [device, forget] = context.deviceRow(peer).children;
  assert.equal(device.tag, 'div');
  assert.equal(device.events.click, undefined);
  assert.equal(forget.tag, 'button');
  context.open();
  const [send] = context.deviceRow(peer).children;
  assert.equal(send.tag, 'button');
  send.events.click();
  assert.deepEqual(sent, ['bedroom']);
});
