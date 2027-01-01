'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const APP_JS = fs.readFileSync(
  path.join(__dirname, '../../app/relaytv_app/static/ui/app.js'),
  'utf8',
);

function extractFunction(source, name) {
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

const refreshFunctions = [
  '_isHiddenEl',
  '_uiRefreshInteractionLockActive',
  '_hasNowPlayingItem',
  '_mergePlaybackStateIntoStatus',
  '_shouldRefreshFullStatus',
  '_fetchFastPlaybackState',
  '_fetchFullStatus',
  '_applyQueueSnapshot',
  '_uiRealtimeEpoch',
  '_uiPlaybackEpoch',
  '_uiStatusEpoch',
  '_uiQueueEpoch',
  '_executeRefresh',
  '_startRefreshRun',
  'refresh',
  '_applyUiPlaybackEvent',
  '_applyUiStatusEvent',
  '_applyUiQueueEvent',
  '_flushDeferredStatusRender',
  'closePeersModal',
  'bindPeersCloseFlush',
  'closeSettings',
  'closeHistory',
  'closeAddUrl',
  'closeNotifyModal',
  'closeAbout',
  'closeNowLanguageModal',
  'closeNowSubtitleModal',
  'closeHeaderMenu',
  '_uiCloseTopLayerFromNav',
];
const refreshScript = new vm.Script(
  refreshFunctions.map((name) => extractFunction(APP_JS, name)).join('\n'),
  { filename: 'app.js' },
);

// Wrap renderStatus faithfully around the real interaction-lock/deferred guard
// from app.js so we test the real guard behavior while capturing rendered snapshots.
const realRenderStart = extractFunction(APP_JS, 'renderStatus');
assert.match(realRenderStart, /if \(_uiRefreshInteractionLockActive\(\)\)/);
assert.match(realRenderStart, /__statusRenderDeferred\s*=\s*true/);
const renderScript = new vm.Script(`
  function renderStatus(st) {
    if (!st) return;
    if (_uiRefreshInteractionLockActive()) {
      if (typeof __statusRenderDeferred !== 'undefined') __statusRenderDeferred = true;
      return;
    }
    if (typeof __statusRenderDeferred !== 'undefined') __statusRenderDeferred = false;
    __renderedSnapshots.push(JSON.parse(JSON.stringify(st)));
  }
`);

function makeFakeElement(id, initialClasses = []) {
  const classes = new Set(initialClasses);
  const attrs = new Map();
  const listeners = new Map();
  return {
    id,
    textContent: '',
    value: '',
    disabled: false,
    classList: {
      add: (...names) => names.forEach((n) => classes.add(n)),
      remove: (...names) => names.forEach((n) => classes.delete(n)),
      contains: (n) => classes.has(n),
      toggle: (n, force) => {
        const on = force === undefined ? !classes.has(n) : !!force;
        if (on) classes.add(n);
        else classes.delete(n);
        return on;
      },
    },
    setAttribute: (k, v) => attrs.set(k, String(v)),
    getAttribute: (k) => (attrs.has(k) ? attrs.get(k) : null),
    addEventListener: (type, fn) => {
      if (!listeners.has(type)) listeners.set(type, []);
      listeners.get(type).push(fn);
    },
    dispatchEvent: (type, ev = {}) => {
      for (const fn of listeners.get(type) || []) fn(ev);
    },
  };
}

function createRefreshHarness(fetchImpl) {
  const rendered = [];
  const connSignals = [];
  let mutationObservers = [];

  class FakeMutationObserver {
    constructor(cb) {
      this._cb = cb;
      mutationObservers.push(this);
    }
    observe() {}
    trigger() {
      this._cb();
    }
  }

  const modalIds = [
    'addBackdrop',
    'notifyBackdrop',
    'histBackdrop',
    'aboutBackdrop',
    'settingsBackdrop',
    'langBackdrop',
    'subLangBackdrop',
    'peersBackdrop',
    'hdrMenuPanel',
  ];
  const elements = new Map();
  for (const id of modalIds) {
    elements.set(id, makeFakeElement(id, ['hidden']));
  }
  elements.set('hdrMenuBtn', makeFakeElement('hdrMenuBtn'));
  elements.set('peersCloseBtn', makeFakeElement('peersCloseBtn'));

  const document = {
    activeElement: null,
    getElementById: (id) => elements.get(id) || null,
    addEventListener: () => {},
  };

  const peersCloseCalls = [];
  const windowObj = {
    relaytvPeers: {
      close: (opts) => {
        peersCloseCalls.push(opts);
        elements.get('peersBackdrop').classList.add('hidden');
      },
    },
    relaytvPlex: { isDetailOpen: () => false, isOpen: () => false },
    relaytvSeerr: { isDetailOpen: () => false, isOpen: () => false },
    relaytvIptv: { isOpen: () => false },
  };

  const context = vm.createContext({
    AbortController,
    Date,
    Error,
    Map,
    Math,
    Number,
    Object,
    Array,
    Promise,
    Set,
    String,
    Boolean,
    JSON,
    console,
    MutationObserver: FakeMutationObserver,
    window: windowObj,
    document,
    history: { back: () => {} },
    __draggingQueue: false,
    __queueMenuEl: null,
    __pendingRemove: null,
    __uiNavDepth: 0,
    __jfUiVisible: false,
    __settingsDirty: false,
    __lastStatus: null,
    __lastStatusFullFetchTs: 0,
    __uiRealtimeMutationEpoch: 0,
    __uiRealtimePlaybackEpoch: 0,
    __uiRealtimeStatusEpoch: 0,
    __uiRealtimeQueueEpoch: 0,
    __refreshInFlight: null,
    __refreshPendingFollowup: false,
    __refreshFollowupPromise: null,
    __statusRenderDeferred: false,
    _jfIsDetailOpen: () => false,
    _fetchWithTimeout: (url, opts) => fetchImpl(url, opts),
    _connSignal: (ok) => connSignals.push(Boolean(ok)),
    _uiEventMarkAlive: () => {},
    _disarmSettingsDiscardGuard: () => {},
    _stopPlexAutoPoll: () => {},
  });

  refreshScript.runInContext(context);
  renderScript.runInContext(Object.assign(context, { __renderedSnapshots: rendered }));

  return { context, elements, rendered, connSignals, peersCloseCalls, mutationObservers };
}

test('fast playback events preserve transitions and clear them again on Close', () => {
  const {context, rendered} = createRefreshHarness();
  context.__lastStatus = {state:'idle', playing:false, paused:false, playback_runtime_state:'idle'};
  for (const state of ['buffering', 'closed']) {
    const transition = state === 'buffering';
    context._applyUiPlaybackEvent({
      playback_runtime_state:state, transition_in_progress:transition,
      transitioning_between_items:transition, state:transition ? 'idle' : 'closed',
    });
    const update = rendered.at(-1);
    assert.equal(update.playback_runtime_state, state);
    assert.equal(update.transition_in_progress, transition);
    assert.equal(update.transitioning_between_items, transition);
  }
});

test('Back closes the remote without cancelling a shared token challenge', () => {
  const {context, elements} = createRefreshHarness();
  let cancelled = false;
  context.window.RelayTVRemote = {back: () => true};
  elements.set('relaytvApiTokenCancelBtn', {click: () => { cancelled = true; }});
  assert.equal(context._uiCloseTopLayerFromNav(), true);
  assert.equal(cancelled, false);
});

test('refresh keeps authoritative full status when full is fetched after fast', async () => {
  const fetchCalls = [];
  const olderFast = {
    state: 'idle',
    playing: false,
    paused: false,
    has_now_playing: false,
    position: 10,
    duration: 120,
    volume: 30,
    mute: true,
    queue_length: 0,
    playback_telemetry_source: 'mpv_ipc',
    playback_telemetry_freshness: 'unknown',
    dvr: null,
  };
  const newerFull = {
    state: 'playing',
    playing: true,
    paused: false,
    has_now_playing: true,
    now_playing: { title: 'Fresh Movie', url: 'https://example.com/fresh.mp4' },
    position: 42,
    duration: 300,
    volume: 75,
    mute: false,
    queue_length: 1,
    queue: [{ title: 'Next Up', url: 'https://example.com/next.mp4', queue_id: 'q1' }],
    playback_telemetry_source: 'qt_runtime',
    playback_telemetry_freshness: 'fresh',
    dvr: null,
  };

  const { context, rendered } = createRefreshHarness(async (url) => {
    fetchCalls.push(url);
    if (url === '/playback/state') {
      return { ok: true, status: 200, json: async () => olderFast };
    }
    if (url === '/status') {
      return { ok: true, status: 200, json: async () => newerFull };
    }
    throw new Error(`unexpected URL: ${url}`);
  });

  await context.refresh();

  assert.deepEqual(fetchCalls, ['/playback/state', '/status']);
  assert.equal(context.__lastStatus.state, 'playing');
  assert.equal(context.__lastStatus.playing, true);
  assert.equal(context.__lastStatus.position, 42);
  assert.equal(context.__lastStatus.volume, 75);
  assert.equal(context.__lastStatus.mute, false);
  assert.equal(context.__lastStatus.queue_length, 1);
  assert.equal(context.__lastStatus.now_playing.title, 'Fresh Movie');
  assert.equal(rendered.at(-1).position, 42);
  assert.equal(rendered.at(-1).volume, 75);
});

test('slow in-flight refresh does not overwrite newer WebSocket status or pre-WS ticks', async () => {
  let resolveFast;
  let resolveFull;
  let notifyFullStarted;
  const fullStarted = new Promise((resolve) => { notifyFullStarted = resolve; });
  let fastCount = 0;
  let fullCount = 0;

  const { context, rendered } = createRefreshHarness((url) => {
    if (url === '/playback/state') {
      fastCount += 1;
      if (fastCount === 1) {
        return new Promise((resolve) => {
          resolveFast = () =>
            resolve({
              ok: true,
              status: 200,
              json: async () => ({
                state: 'idle',
                playing: false,
                paused: false,
                has_now_playing: false,
                position: 5,
                queue_length: 0,
              }),
            });
        });
      }
      return Promise.resolve({
        ok: true,
        status: 200,
        json: async () => ({
          state: 'playing',
          playing: true,
          paused: false,
          has_now_playing: true,
          position: 105,
          queue_length: 1,
        }),
      });
    }
    if (url === '/status') {
      fullCount += 1;
      if (fullCount === 1) {
        notifyFullStarted();
        return new Promise((resolve) => {
          resolveFull = () =>
            resolve({
              ok: true,
              status: 200,
              json: async () => ({
                state: 'idle',
                playing: false,
                paused: false,
                has_now_playing: false,
                now_playing: null,
                position: 5,
                queue_length: 0,
                queue: [],
              }),
            });
        });
      }
      throw new Error('unexpected second /status fetch');
    }
    throw new Error(`unexpected URL: ${url}`);
  });

  const p1 = context.refresh();
  assert.equal(fastCount, 1);

  // While slow refresh is paused at /playback/state, WS delivers newer status + playback + queue state.
  context._applyUiStatusEvent({
    state: 'playing',
    playing: true,
    paused: false,
    has_now_playing: true,
    now_playing: { title: 'WS Live', url: 'https://example.com/ws.mp4' },
    position: 95,
    volume: 80,
    queue_length: 0,
    queue: [],
  });
  context._applyUiPlaybackEvent({
    state: 'playing',
    playing: true,
    paused: false,
    has_now_playing: true,
    position: 99,
    volume: 80,
  });
  context._applyUiQueueEvent({
    queue_length: 1,
    queue: [{ title: 'WS Queued', queue_id: 'q-ws' }],
  });
  assert.equal(context.__lastStatus.position, 99);
  assert.equal(context.__lastStatus.queue_length, 1);

  // Now the slow pre-WS fast fetch resolves — it must NOT fetch /status or clobber WS state.
  resolveFast();
  await p1;
  assert.equal(fullCount, 0);
  assert.equal(context.__lastStatus.position, 99);
  assert.equal(context.__lastStatus.playing, true);
  assert.equal(context.__lastStatus.queue_length, 1);
  assert.equal(rendered.at(-1).position, 99);

  // Slow /status response resolving after a WS status event must be discarded
  // without overwriting __lastStatus or advancing __lastStatusFullFetchTs.
  context.__lastStatusFullFetchTs = 0;
  const p2 = context.refresh();
  assert.equal(fastCount, 2);
  await fullStarted;
  assert.equal(fullCount, 1);

  context._applyUiStatusEvent({
    state: 'paused',
    playing: true,
    paused: true,
    has_now_playing: true,
    now_playing: { title: 'WS Authoritative', url: 'https://example.com/auth.mp4' },
    position: 222,
    queue_length: 1,
    queue: [{ title: 'WS Queued', queue_id: 'q-ws' }],
  });
  const wsStatusTs = context.__lastStatusFullFetchTs;
  context.__lastStatusFullFetchTs = 12345;

  resolveFull();
  await p2;
  assert.ok(wsStatusTs > 0);
  assert.equal(context.__lastStatusFullFetchTs, 12345, 'discarded full must not advance __lastStatusFullFetchTs');
  assert.equal(context.__lastStatus.now_playing.title, 'WS Authoritative');
  assert.equal(context.__lastStatus.position, 222);
  assert.equal(rendered.at(-1).now_playing.title, 'WS Authoritative');
});

test('playback WS tick during full /status merges live playback fields onto full instead of discarding full', async () => {
  let resolveFull;
  let notifyFullStarted;
  const fullStarted = new Promise((resolve) => { notifyFullStarted = resolve; });

  const { context, rendered } = createRefreshHarness((url) => {
    if (url === '/playback/state') {
      return Promise.resolve({
        ok: true,
        status: 200,
        json: async () => ({
          state: 'playing',
          playing: true,
          paused: false,
          has_now_playing: true,
          position: 10,
          queue_length: 0,
        }),
      });
    }
    if (url === '/status') {
      notifyFullStarted();
      return new Promise((resolve) => {
        resolveFull = () =>
          resolve({
            ok: true,
            status: 200,
            json: async () => ({
              state: 'playing',
              playing: true,
              paused: false,
              has_now_playing: true,
              now_playing: { title: 'Slow Pi Movie', url: 'https://example.com/slow.mp4' },
              position: 11,
              duration: 600,
              volume: 70,
              mute: false,
              queue_length: 1,
              queue: [{ title: 'Loaded From Full', queue_id: 'q-full' }],
            }),
          });
      });
    }
    throw new Error(`unexpected URL: ${url}`);
  });

  const req = context.refresh();
  await fullStarted;

  // A 0.75s playback tick arrives while /status is in flight (no status/queue WS event).
  context._applyUiPlaybackEvent({
    state: 'playing',
    playing: true,
    paused: false,
    has_now_playing: true,
    position: 14,
    volume: 85,
  });

  const beforeTs = context.__lastStatusFullFetchTs;
  resolveFull();
  await req;

  assert.ok(context.__lastStatusFullFetchTs > beforeTs);
  assert.equal(context.__lastStatus.now_playing.title, 'Slow Pi Movie');
  assert.equal(context.__lastStatus.queue.length, 1);
  assert.equal(context.__lastStatus.queue[0].title, 'Loaded From Full');
  assert.equal(context.__lastStatus.position, 14);
  assert.equal(context.__lastStatus.volume, 85);
  assert.equal(rendered.at(-1).now_playing.title, 'Slow Pi Movie');
  assert.equal(rendered.at(-1).position, 14);
});

test('post-mutation refresh while an earlier refresh is in flight runs one shared trailing refresh', async () => {
  let resolveFirstFast;
  let fastCount = 0;
  let fullCount = 0;

  const { context, rendered } = createRefreshHarness((url) => {
    if (url === '/playback/state') {
      fastCount += 1;
      if (fastCount === 1) {
        return new Promise((resolve) => {
          resolveFirstFast = () =>
            resolve({
              ok: true,
              status: 200,
              json: async () => ({
                state: 'playing',
                playing: true,
                has_now_playing: true,
                position: 5,
                queue_length: 2,
              }),
            });
        });
      }
      return Promise.resolve({
        ok: true,
        status: 200,
        json: async () => ({
          state: 'playing',
          playing: true,
          has_now_playing: true,
          position: 6,
          queue_length: 1,
        }),
      });
    }
    if (url === '/status') {
      fullCount += 1;
      if (fullCount === 1) {
        return Promise.resolve({
          ok: true,
          status: 200,
          json: async () => ({
            state: 'playing',
            playing: true,
            has_now_playing: true,
            now_playing: { title: 'Current', url: 'https://example.com/cur.mp4' },
            position: 5,
            queue_length: 2,
            queue: [
              { title: 'Pre-Mutation A', queue_id: 'qa' },
              { title: 'Pre-Mutation B', queue_id: 'qb' },
            ],
          }),
        });
      }
      return Promise.resolve({
        ok: true,
        status: 200,
        json: async () => ({
          state: 'playing',
          playing: true,
          has_now_playing: true,
          now_playing: { title: 'Current', url: 'https://example.com/cur.mp4' },
          position: 6,
          queue_length: 1,
          queue: [{ title: 'Post-Mutation B', queue_id: 'qb' }],
        }),
      });
    }
    throw new Error(`unexpected URL: ${url}`);
  });

  // First refresh starts in epoch 0.
  const preMutationRefresh = context.refresh();
  assert.equal(fastCount, 1);

  // Local HTTP mutation (e.g. qRemove/qMove) completes with no WS event yet and calls refresh() in same epoch 0.
  const postMutationA = context.refresh();
  const postMutationB = context.refresh();
  assert.notEqual(postMutationA, preMutationRefresh);
  assert.equal(postMutationA, postMutationB, 'multiple callers waiting on trailing refresh share one promise');

  resolveFirstFast();
  await Promise.all([preMutationRefresh, postMutationA, postMutationB]);

  assert.equal(fastCount, 2, 'trailing refresh executes a fresh fetch after the first settles');
  assert.equal(fullCount, 2);
  assert.equal(context.__lastStatus.queue_length, 1);
  assert.equal(context.__lastStatus.queue[0].title, 'Post-Mutation B');
  assert.equal(rendered.at(-1).queue[0].title, 'Post-Mutation B');
});

test('refresh cleans up flight state and recovers cleanly after a thrown error', async () => {
  let resolveFirstFast;
  let fastCount = 0;
  let shouldThrowOnRender = true;

  const { context, rendered } = createRefreshHarness((url) => {
    if (url === '/playback/state') {
      fastCount += 1;
      if (fastCount === 1) {
        return new Promise((resolve) => {
          resolveFirstFast = () =>
            resolve({
              ok: true,
              status: 200,
              json: async () => ({
                state: 'playing',
                playing: true,
                has_now_playing: true,
                position: 12,
                queue_length: 0,
              }),
            });
        });
      }
      return Promise.resolve({
        ok: true,
        status: 200,
        json: async () => ({
          state: 'playing',
          playing: true,
          has_now_playing: true,
          position: 77,
          queue_length: 0,
        }),
      });
    }
    if (url === '/status') {
      return Promise.resolve({
        ok: true,
        status: 200,
        json: async () => ({
          state: 'playing',
          playing: true,
          has_now_playing: true,
          now_playing: { title: `Run ${fastCount}`, url: 'https://example.com/run.mp4' },
          position: fastCount === 1 ? 12 : 77,
          queue_length: 0,
          queue: [],
        }),
      });
    }
    throw new Error(`unexpected URL: ${url}`);
  });

  const origRender = context.renderStatus;
  context.renderStatus = (st) => {
    if (shouldThrowOnRender) {
      shouldThrowOnRender = false;
      throw new Error('render boom');
    }
    return origRender(st);
  };

  const first = context.refresh();
  const trailing = context.refresh();
  resolveFirstFast();

  await assert.rejects(first, /render boom/);
  await trailing;
  assert.equal(context.__refreshInFlight, null);
  assert.equal(context.__refreshFollowupPromise, null);
  assert.equal(context.__lastStatus.position, 77);
  assert.equal(rendered.at(-1).position, 77);

  // Subsequent standalone refresh also works normally.
  await context.refresh();
  assert.equal(fastCount, 3);
  assert.equal(context.__refreshInFlight, null);
});

test('deferred renderStatus replays when interaction-locked modals or menus close', () => {
  const { context, elements, rendered } = createRefreshHarness(async () => ({
    ok: true,
    status: 200,
    json: async () => ({}),
  }));
  context.bindPeersCloseFlush();

  // 1. Settings modal open defers render and replays on closeSettings()
  elements.get('settingsBackdrop').classList.remove('hidden');
  context._applyUiStatusEvent({ state: 'playing', playing: true, position: 15, queue: [] });
  assert.equal(rendered.length, 0);
  assert.equal(context.__statusRenderDeferred, true);
  assert.equal(context.__lastStatus.position, 15);

  context.closeSettings();
  assert.equal(elements.get('settingsBackdrop').classList.contains('hidden'), true);
  assert.equal(context.__statusRenderDeferred, false);
  assert.equal(rendered.length, 1);
  assert.equal(rendered[0].position, 15);

  // 2. Header menu open defers render and replays on closeHeaderMenu()
  elements.get('hdrMenuPanel').classList.remove('hidden');
  context._applyUiPlaybackEvent({ state: 'paused', playing: true, paused: true, position: 33 });
  assert.equal(rendered.length, 1);
  assert.equal(context.__statusRenderDeferred, true);

  context.closeHeaderMenu();
  assert.equal(context.__statusRenderDeferred, false);
  assert.equal(rendered.length, 2);
  assert.equal(rendered[1].position, 33);
  assert.equal(rendered[1].paused, true);

  // 3. Peers modal open defers render and replays on window.relaytvPeers.close()
  elements.get('peersBackdrop').classList.remove('hidden');
  context._applyUiStatusEvent({ state: 'playing', playing: true, position: 77, queue: [] });
  assert.equal(rendered.length, 2);
  assert.equal(context.__statusRenderDeferred, true);

  context.window.relaytvPeers.close();
  assert.equal(context.__statusRenderDeferred, false);
  assert.equal(rendered.length, 3);
  assert.equal(rendered[2].position, 77);

  // 4. Nested modals: closing one while another remains open keeps deferral armed until last closes
  elements.get('histBackdrop').classList.remove('hidden');
  elements.get('aboutBackdrop').classList.remove('hidden');
  context._applyUiStatusEvent({ state: 'idle', playing: false, position: 0, queue: [] });
  assert.equal(context.__statusRenderDeferred, true);
  assert.equal(rendered.length, 3);

  context.closeAbout();
  assert.equal(context.__statusRenderDeferred, true, 'histBackdrop is still open');
  assert.equal(rendered.length, 3);

  context.closeHistory();
  assert.equal(context.__statusRenderDeferred, false);
  assert.equal(rendered.length, 4);
  assert.equal(rendered[3].state, 'idle');
});
