'use strict';
// Drives the shipped Settings markup, app.js, api_client.js and i18n.js in one
// VM. Only the network, the clock and the DOM primitives are stand-ins.

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const STATIC_DIR = path.join(__dirname, '../../app/relaytv_app/static');
const read = (name) => fs.readFileSync(path.join(STATIC_DIR, name), 'utf8');
const APP_JS = read('ui/app.js');
const API_CLIENT_JS = read('ui/api_client.js');
const I18N_JS = read('ui/i18n.js');
const INDEX_HTML = read('ui/index.html');
const locale = (code) => JSON.parse(read(`locales/${code}.json`));

const VOID_TAGS = new Set(['INPUT', 'BR', 'HR', 'IMG', 'LINK', 'META', 'PATH', 'CIRCLE', 'RECT', 'USE', 'LINE', 'POLYLINE']);

class Node {
  constructor(tag, attrs = {}) {
    this.tagName = tag.toUpperCase();
    this.attrs = new Map(Object.entries(attrs));
    this.children = [];
    this.parentElement = null;
    this.listeners = new Map();
    this.text = '';
    this.style = {};
    this.checked = this.attrs.has('checked');
    this.disabled = this.attrs.has('disabled');
    this.hidden = this.attrs.has('hidden');
    this.open = this.attrs.has('open');
    this.scrollTop = 0;
    this.scrollHeight = 0;
    this.clientHeight = 0;
    this._value = this.attrs.get('value') ?? '';
    const node = this;
    const names = () => new Set((node.attrs.get('class') || '').split(/\s+/).filter(Boolean));
    const store = (set) => node.attrs.set('class', [...set].join(' '));
    this.classList = {
      contains: (name) => names().has(name),
      add: (...add) => store(new Set([...names(), ...add])),
      remove: (...drop) => store(new Set([...names()].filter((name) => !drop.includes(name)))),
      toggle: (name, on) => {
        const next = on === undefined ? !names().has(name) : !!on;
        node.classList[next ? 'add' : 'remove'](name);
        return next;
      },
    };
  }
  get id() { return this.attrs.get('id') || ''; }
  set id(value) { this.attrs.set('id', value); }
  get className() { return this.attrs.get('class') || ''; }
  set className(value) { this.attrs.set('class', value); }
  get options() { return this.tagName === 'SELECT' ? this.querySelectorAll('option') : undefined; }
  get value() {
    if (this.tagName !== 'SELECT') return this._value;
    return this.selected && this.options.includes(this.selected) ? this.selected._value : (this.options[0]?._value ?? '');
  }
  set value(next) {
    if (this.tagName !== 'SELECT') { this._value = String(next); return; }
    // Like a browser, a select cannot hold a value it has no option for.
    this.selected = this.options.find((option) => option._value === String(next)) || {_value: ''};
  }
  get textContent() { return this.children.length ? this.children.map((child) => child.textContent).join(' ') : this.text; }
  set textContent(value) { this.children = []; this.text = String(value); }
  set innerHTML(value) { if (value) throw new Error('innerHTML must stay unused here'); this.textContent = ''; }
  getAttribute(name) { return this.attrs.has(name) ? this.attrs.get(name) : null; }
  setAttribute(name, value) { this.attrs.set(name, String(value)); }
  removeAttribute(name) { this.attrs.delete(name); }
  hasAttribute(name) { return this.attrs.has(name); }
  appendChild(child) { child.parentElement = this; this.children.push(child); return child; }
  replaceChildren(...next) { this.children = []; this.text = ''; next.forEach((child) => this.appendChild(child)); }
  remove() { const {parentElement} = this; parentElement.children = parentElement.children.filter((child) => child !== this); }
  addEventListener(type, fn) { this.listeners.set(type, [...(this.listeners.get(type) || []), fn]); }
  emit(type, extra = {}) {
    const event = {type, target: this, preventDefault() {}, ...extra};
    for (const fn of this.listeners.get(type) || []) fn(event);
  }
  focus() {}
  contains(other) { for (let el = other; el; el = el.parentElement) if (el === this) return true; return false; }
  matches(selector) {
    return selector.split(',').some((alternative) => {
      const parts = alternative.trim().split(/\s+/);
      const own = (el, simple) => [...simple.matchAll(/([#.]?)([\w-]+)|\[([\w-]+)(?:="([^"]*)")?\]/g)].every(([, kind, name, attr, value]) => {
        if (attr) return el.hasAttribute(attr) && (value === undefined || el.getAttribute(attr) === value);
        if (kind === '#') return el.id === name;
        if (kind === '.') return el.classList.contains(name);
        return el.tagName === name.toUpperCase();
      });
      if (!own(this, parts.pop())) return false;
      let el = this.parentElement;
      while (parts.length) {
        while (el && !own(el, parts.at(-1))) el = el.parentElement;
        if (!el) return false;
        parts.pop();
        el = el.parentElement;
      }
      return true;
    });
  }
  querySelectorAll(selector) {
    return this.children.flatMap((child) => [...(child.matches(selector) ? [child] : []), ...child.querySelectorAll(selector)]);
  }
  querySelector(selector) { return this.querySelectorAll(selector)[0] || null; }
}

function parseSettingsMarkup() {
  const root = new Node('body');
  let current = root;
  const html = INDEX_HTML.slice(INDEX_HTML.indexOf('<body'), INDEX_HTML.lastIndexOf('</body>'))
    .replace(/<!--[\s\S]*?-->/g, '').replace(/<script[\s\S]*?<\/script>/g, '');
  for (const [, close, tag, rawAttrs, text] of html.matchAll(/<(\/?)([a-z][\w-]*)((?:"[^"]*"|[^>"])*)>([^<]*)/gi)) {
    if (tag === 'body') continue;
    if (close) {
      let el = current;
      while (el !== root && el.tagName !== tag.toUpperCase()) el = el.parentElement;
      if (el !== root) current = el.parentElement;
    } else {
      const attrs = {};
      for (const [, name, value] of rawAttrs.matchAll(/([\w:-]+)(?:="([^"]*)")?/g)) attrs[name] = value ?? '';
      const node = current.appendChild(new Node(tag, attrs));
      node.text = text.trim();
      if (!VOID_TAGS.has(node.tagName) && !rawAttrs.trimEnd().endsWith('/')) current = node;
    }
  }
  return root;
}

const ON_STATUS = {
  tv_power_state: 'on', tv_power_age_sec: 3, tv_power_fresh: true,
  active_source_phys_addr: '1000', active_source_age_sec: 3, active_source_fresh: true,
  tv_idle_remaining_sec: null,
  cec_controller: {phys_addr: '1000', logical_addr: '4', availability: {available: true, devices: ['/dev/cec0']}},
};

async function setup({settings = {}, status = ON_STATUS, token = '', lang = 'en', sharedClient = true} = {}) {
  const body = parseSettingsMarkup();
  const ids = new Map(body.querySelectorAll('[id]').map((el) => [el.id, el]));
  const byId = (id) => ids.get(id) || null;
  const requests = [];
  const confirms = [];
  const h = {
    requests, confirms, status, confirmAnswer: true,
    settings: {device_name: 'TV', cec_enabled: '1', weather: {}, uploads: {}, ...settings},
    replies: new Map(),
  };
  const json = (status_, payload, headers = {}) => ({
    ok: status_ < 400, status: status_, json: async () => payload,
    headers: new Headers(headers),
  });
  h.json = json;

  let now = 0;
  let nextTimer = 1;
  const timers = new Map();
  const listeners = new Map();
  const document = {
    body, activeElement: null, visibilityState: 'visible', documentElement: new Node('html'),
    getElementById: byId,
    querySelector: (selector) => body.querySelector(selector),
    querySelectorAll: (selector) => body.querySelectorAll(selector),
    createElement: (tag) => new Node(tag),
    addEventListener: (type, fn) => listeners.set(type, [...(listeners.get(type) || []), fn]),
  };
  const store = new Map(token ? [['relaytv_api_token', token]] : []);
  const context = vm.createContext({
    document, console, URL, Headers, Intl, AbortController, DOMException,
    __uiNavDepth: 0, closeHeaderMenu() {}, _uiPushLayer() {}, _seerrPopulateRequestUsers() {},
    location: {href: 'http://tv.local/ui', origin: 'http://tv.local'},
    localStorage: {getItem: (k) => store.get(k) ?? null, setItem: (k, v) => store.set(k, v), removeItem: (k) => store.delete(k)},
    RELAYTV_I18N: {locale: lang, messages: locale(lang), fallback_messages: locale('en'), supported: []},
    addEventListener() {},
    getSelection: () => h.selection || null,
    confirm: (message) => { confirms.push(message); return h.confirmAnswer; },
    setTimeout: (fn, ms) => { timers.set(nextTimer, {fn, at: now + (ms || 0)}); return nextTimer++; },
    clearTimeout: (id) => timers.delete(id),
    fetch: async (url, init = {}) => {
      const request = {
        init, url: String(url), method: init.method || 'GET', signal: init.signal,
        body: init.body ? JSON.parse(init.body) : undefined,
        auth: new Headers(init.headers).get('Authorization'),
      };
      requests.push(request);
      const reply = h.replies.get(request.url);
      if (reply) return reply(request);
      if (request.url === '/settings') {
        if (request.method === 'POST') {
          // Like the server, merge a partial remote mapping into the saved one.
          const tv_remote_mapping = {...h.settings.tv_remote_mapping, ...request.body.tv_remote_mapping};
          Object.assign(h.settings, request.body, {tv_remote_mapping});
        }
        return json(200, structuredClone(h.settings));
      }
      if (request.url === '/tv/status') return json(200, structuredClone(h.status));
      if (request.url === '/tv/command') return json(200, {ok: true, action: request.body.action});
      if (request.url === '/tv/traffic') return json(200, {frames: []});
      return json(200, {});
    },
  });
  context.window = context;
  context.globalThis = context;
  vm.runInContext(I18N_JS, context);
  if (sharedClient) vm.runInContext(API_CLIENT_JS, context);
  vm.runInContext(APP_JS.slice(0, APP_JS.indexOf('// --- Manual URL modal')), context);
  const start = APP_JS.indexOf('function openSettings(');
  vm.runInContext(APP_JS.slice(start, APP_JS.indexOf('// Consume the', start)), context);

  Object.assign(h, {
    context, document, el: byId,
    settle: async () => { for (let i = 0; i < 40; i += 1) await new Promise((resolve) => setImmediate(resolve)); },
    advance: async (ms) => {
      const end = now + ms;
      for (;;) {
        const due = [...timers].filter(([, timer]) => timer.at <= end).sort((a, b) => a[1].at - b[1].at)[0];
        if (!due) break;
        now = due[1].at;
        timers.delete(due[0]);
        due[1].fn();
        await h.settle();
      }
      now = end;
      await h.settle();
    },
    sent: (url) => requests.filter((request) => request.url === url && (url !== '/settings' || request.method === 'POST')),
    dirty: () => vm.runInContext('__settingsDirty', context),
    edit: (id, value) => {
      const el = byId(id);
      if (typeof value === 'boolean') el.checked = value;
      else { el.value = value; assert.equal(el.value, value, `${id} has no option ${value}`); }
      byId('settingsBackdrop').emit('change', {target: el});
    },
    command: (action, input) => body.querySelector(`#setCecActions [data-tv-command="${action}"]${input ? `[data-tv-input="${input}"]` : ''}`),
    toggle: (id, open) => { byId(id).open = open; byId(id).emit('toggle'); },
    visibility: (state) => { document.visibilityState = state; (listeners.get('visibilitychange') || []).forEach((fn) => fn()); },
    feedback: () => byId('setCecCommandStatus').textContent,
  });
  context.bindSettingsUi();
  context.openSettings();
  await h.settle();
  assert.ok(vm.runInContext('__settingsBaseline', context), 'Settings loaded');
  context._selectSettingsTab('tv');
  requests.length = 0;
  return h;
}

async function openTraffic(h) {
  h.toggle('setTvControlGroup', true);
  h.toggle('setCecDetails', true);
  h.toggle('setCecTraffic', true);
  await h.settle();
}

test('each button sends one exact command with the token and leaves settings alone', async () => {
  const h = await setup({token: 'browser-token'});
  const cases = [
    [h.command('wake'), {action: 'wake'}, 'Sent: Turn on'],
    [h.command('volume_down'), {action: 'volume_down'}, 'Sent: TV volume down'],
    [h.command('mute'), {action: 'mute'}, 'Sent: Mute'],
    [h.command('volume_up'), {action: 'volume_up'}, 'Sent: TV volume up'],
    ...[1, 2, 3, 4].map((n) => [h.command('select_input', `${n}000`), {action: 'select_input', physical_address: `${n}000`}, `Sent: HDMI ${n}`]),
  ];
  for (const [button, body, message] of cases) {
    const before = h.sent('/tv/command').length;
    assert.equal(button.getAttribute('type'), 'button');
    await button.onclick();
    const sent = h.sent('/tv/command').slice(before);
    assert.deepEqual(sent.map((r) => [r.method, r.body, r.auth]), [['POST', body, 'Bearer browser-token']]);
    assert.equal(h.feedback(), message);
  }
  assert.equal(h.dirty(), false);
  assert.deepEqual(h.sent('/settings'), []);
  assert.deepEqual(h.confirms, []);
});

test('refresh sends only the refresh query, then reads status back', async () => {
  const h = await setup();
  await h.command('refresh').onclick();
  h.status = {...ON_STATUS, tv_power_state: 'standby', active_source_phys_addr: '2100', tv_idle_remaining_sec: 720};
  await h.advance(10000);
  assert.deepEqual(h.requests.map((r) => [r.method, r.url, r.body]), [
    ['POST', '/tv/command', {action: 'refresh'}],
    ['GET', '/tv/status', undefined],
    ['GET', '/tv/status', undefined],
  ]);
  assert.match(h.el('setCecLive').textContent, /Standby · confirmed.*2\.1\.0\.0 · confirmed.*Standby in 12 min/);
  assert.equal(h.command('select_input', '2000').getAttribute('aria-current'), 'true');
  assert.equal(h.command('select_input', '1000').getAttribute('aria-current'), null);
});

test('old reports are shown with their age, never as the current input', async () => {
  const h = await setup({status: {...ON_STATUS, tv_power_fresh: false, tv_power_age_sec: 300, active_source_fresh: false, active_source_age_sec: 300}});
  assert.match(h.el('setCecLive').textContent, /On · reported 5 min ago.*HDMI 1 \(this device\) · reported 5 min ago/);
  assert.equal(h.command('select_input', '1000').getAttribute('aria-current'), null);
});

test('standby needs confirmation', async () => {
  const h = await setup();
  h.confirmAnswer = false;
  await h.command('standby').onclick();
  assert.equal(h.confirms.length, 1);
  assert.deepEqual(h.requests, []);
  h.confirmAnswer = true;
  await h.command('standby').onclick();
  assert.deepEqual(h.sent('/tv/command').map((r) => r.body), [{action: 'standby'}]);
});

test('a second press while one is in flight is dropped, and later presses work', async () => {
  const h = await setup();
  let release;
  h.replies.set('/tv/command', () => new Promise((resolve) => { release = () => resolve(h.json(200, {ok: true, action: 'volume_up'})); }));
  const first = h.command('volume_up').onclick();
  await h.settle();
  assert.equal(h.sent('/tv/command').length, 1);
  assert.equal(h.feedback(), 'Sending…');
  assert.equal(h.el('setCecActions').getAttribute('aria-busy'), 'true');
  const second = h.command('volume_up').onclick();
  await h.settle();
  assert.equal(h.sent('/tv/command').length, 1);
  release();
  await Promise.all([first, second]);
  assert.equal(h.el('setCecActions').getAttribute('aria-busy'), 'false');
  h.replies.delete('/tv/command');
  await h.command('volume_up').onclick();
  assert.equal(h.sent('/tv/command').length, 2);
});

test('failures are explained once, are not retried, and never repeat raw server text', async () => {
  const h = await setup();
  for (const [status, body, expected] of [
    [503, {detail: 'cec_controller_unavailable'}, /not ready \(cec_controller_unavailable\)/],
    [409, {detail: 'cec_monitor_disabled'}, /control is off/],
    [409, {detail: 'cec_intent_superseded'}, /not sent \(cec_intent_superseded\)/],
    [500, {detail: 'Traceback: token=hunter2'}, /not sent \(HTTP 500\)/],
    [200, {ok: false}, /not sent \(HTTP 200\)/],
    [401, {detail: 'unauthorized'}, /check API token/],
  ]) {
    const before = h.sent('/tv/command').length;
    h.replies.set('/tv/command', () => h.json(status, body));
    await h.command('mute').onclick();
    assert.equal(h.sent('/tv/command').length, before + 1);
    assert.match(h.feedback(), expected);
    assert.doesNotMatch(h.feedback(), /hunter2/);
    assert.equal(h.el('setCecCommandStatus').classList.contains('err'), true);
  }
  const before = h.sent('/tv/command').length;
  h.replies.set('/tv/command', () => Promise.reject(new Error('socket closed')));
  await h.command('mute').onclick();
  assert.equal(h.sent('/tv/command').length, before + 1);
  assert.match(h.feedback(), /may still have reached the TV/);
});

test('a custom address is checked before sending and is not a settings edit', async () => {
  const h = await setup();
  const input = h.el('setCecAddress');
  for (const bad of ['', '0000', 'ffff', '2010', '210', '21000', 'zzzz', '2.1.0', '2..100']) {
    input.value = bad;
    h.el('settingsBackdrop').emit('input', {target: input});
    await h.el('setCecAddressBtn').onclick();
    assert.equal(input.getAttribute('aria-invalid'), 'true', bad);
  }
  assert.deepEqual(h.requests, []);
  input.value = '2.1.0.0';
  h.el('settingsBackdrop').emit('input', {target: input});
  input.emit('keydown', {key: 'Enter'});
  await h.settle();
  input.value = 'A000';
  await h.el('setCecAddressBtn').onclick();
  assert.deepEqual(h.sent('/tv/command').map((r) => r.body.physical_address), ['2100', 'a000']);
  assert.equal(input.getAttribute('aria-invalid'), 'false');
  assert.equal(h.dirty(), false);
});

test('commands follow the saved CEC setting, not the unsaved switch', async () => {
  const off = await setup({settings: {cec_enabled: '0'}});
  assert.equal(off.el('setCecActions').disabled, true);
  off.edit('setCecEnabled', true);
  assert.equal(off.el('setTvPollInterval').disabled, false);
  assert.equal(off.el('setCecActions').disabled, true);
  assert.match(off.el('setCecActionsHint').textContent, /save to use/);

  const on = await setup();
  on.edit('setCecEnabled', false);
  assert.equal(on.el('setCecActions').disabled, false);

  const missing = await setup({status: {cec_controller: {availability: {available: false}}}});
  assert.equal(missing.el('setCecActions').disabled, true);
  assert.equal(missing.el('setCecActions').classList.contains('hidden'), true);
});

test('new settings default to off, track edits, and save only what changed', async () => {
  const h = await setup();
  assert.equal(h.el('setTvPollInterval').value, '0');
  assert.equal(h.el('setTvIdleStandby').value, '0');
  assert.equal(h.el('setTvRemoteEnabled').checked, false);
  assert.equal(h.el('setTvRemoteMap').classList.contains('hidden'), true);
  assert.deepEqual(
    ['Play', 'Pause', 'PlayPause', 'Stop', 'Rewind', 'FastForward'].map((name) => h.el(`setTvRemote${name}`).value),
    ['play', 'pause', 'toggle', 'stop', 'seek_back', 'seek_forward'],
  );
  assert.equal(h.dirty(), false);

  h.edit('setTvPollInterval', '60');
  assert.equal(h.dirty(), true);
  h.edit('setTvPollInterval', '0');
  assert.equal(h.dirty(), false);

  h.edit('setTvPollInterval', '30');
  h.edit('setTvIdleStandby', '15');
  h.edit('setTvRemoteEnabled', true);
  assert.equal(h.el('setTvRemoteMap').classList.contains('hidden'), false);
  h.edit('setTvRemoteStop', 'none');
  await h.el('settingsSaveBtn').onclick();
  const [saved] = h.sent('/settings');
  assert.equal(saved.body.tv_poll_interval_sec, 30);
  assert.equal(saved.body.tv_idle_standby_min, 15);
  assert.equal(saved.body.tv_remote_enabled, '1');
  assert.deepEqual(saved.body.tv_remote_mapping, {stop: 'none'});
  assert.equal('cec_enabled' in saved.body, false);
  assert.deepEqual(h.sent('/tv/command'), []);

  h.context.openSettings();
  await h.settle();
  assert.equal(h.el('setTvRemoteStop').value, 'none');
  h.edit('setTvIdleStandby', '30');
  await h.el('settingsSaveBtn').onclick();
  const again = h.sent('/settings')[1].body;
  assert.equal(again.tv_idle_standby_min, 30);
  for (const key of ['tv_poll_interval_sec', 'tv_remote_enabled', 'tv_remote_mapping']) assert.equal(key in again, false, key);
});

test('saving one remote button keeps what another client saved for the others', async () => {
  const mapping = {play: 'play', pause: 'pause', play_pause: 'toggle', stop: 'stop', rewind: 'seek_back', fast_forward: 'seek_forward'};
  const h = await setup({settings: {tv_remote_enabled: '1', tv_remote_mapping: mapping}});
  // This form still shows Stop as "stop" when another client turns it off.
  h.settings.tv_remote_mapping = {...mapping, stop: 'none'};
  assert.equal(h.el('setTvRemoteStop').value, 'stop');
  h.edit('setTvRemotePause', 'toggle');
  h.edit('setTvRemoteRewind', 'none');
  h.edit('setTvRemoteRewind', 'seek_back');
  await h.el('settingsSaveBtn').onclick();
  assert.deepEqual(h.sent('/settings')[0].body.tv_remote_mapping, {pause: 'toggle'});
  assert.deepEqual(h.settings.tv_remote_mapping, {...mapping, pause: 'toggle', stop: 'none'});

  h.context.openSettings();
  await h.settle();
  assert.equal(h.el('setTvRemoteStop').value, 'none');
  h.edit('setTvIdleStandby', '30');
  await h.el('settingsSaveBtn').onclick();
  assert.equal('tv_remote_mapping' in h.sent('/settings')[1].body, false);
});

test('values without a preset load clean, and a language change keeps the draft', async () => {
  const h = await setup({settings: {tv_poll_interval_sec: 45, tv_idle_standby_min: 7}});
  assert.equal(h.el('setTvPollInterval').value, '45');
  assert.equal(h.el('setTvIdleStandby').value, '7');
  assert.equal(h.dirty(), false);
  h.edit('setTvIdleStandby', '10');
  await h.context.RelayTVI18n.setUiLocale('de', {messages: locale('de')});
  await h.settle();
  assert.equal(h.el('setTvIdleStandby').value, '10');
  assert.equal(h.el('setTvIdleStandby').options.find((o) => o._value === '10').textContent, '10 Minuten');
  assert.equal(h.el('setTvPollInterval').options[0].textContent, 'Aus');
  assert.match(h.el('setCecLive').textContent, /Ein · bestätigt/);
  assert.equal(h.dirty(), true);
});

test('traffic is requested with the token, only while open, and never overlaps', async () => {
  const h = await setup({token: 'browser-token'});
  h.toggle('setTvControlGroup', true);
  h.toggle('setCecDetails', true);
  await h.advance(20000);
  assert.equal(h.sent('/tv/traffic').length, 0);
  h.toggle('setCecTraffic', true);
  await h.settle();
  assert.deepEqual(h.sent('/tv/traffic').map((r) => [r.method, r.auth]), [['GET', 'Bearer browser-token']]);
  assert.equal(h.el('setCecTrafficStatus').textContent, 'No messages yet.');
  await h.advance(4000);
  assert.equal(h.sent('/tv/traffic').length, 3);

  let release;
  h.replies.set('/tv/traffic', () => new Promise((resolve) => { release = () => resolve(h.json(200, {frames: []})); }));
  await h.advance(2000);
  h.toggle('setCecDetails', true);
  h.visibility('visible');
  await h.advance(6000);
  assert.equal(h.sent('/tv/traffic').length, 4, 'one request at a time');
  release();
  await h.settle();
  assert.equal(h.dirty(), false);
});

const HIDE_PATHS = {
  'viewer closed': [(h) => h.toggle('setCecTraffic', false), (h) => h.toggle('setCecTraffic', true)],
  'diagnostics closed': [(h) => h.toggle('setCecDetails', false), (h) => h.toggle('setCecDetails', true)],
  'section closed': [(h) => h.toggle('setTvControlGroup', false), (h) => h.toggle('setTvControlGroup', true)],
  'other tab': [(h) => h.context._selectSettingsTab('device'), (h) => h.context._selectSettingsTab('tv')],
  'browser hidden': [(h) => h.visibility('hidden'), (h) => h.visibility('visible')],
  'child sheet': [(h) => h.context.suspendSettings(h.el('setOpenPeersBtn')), (h) => h.context.resumeSettings(h.el('setOpenPeersBtn'))],
  'settings closed': [(h) => h.context.closeSettings(), (h) => { h.context.openSettings(); h.context._selectSettingsTab('tv'); }],
};
for (const [name, [hide, show]] of Object.entries(HIDE_PATHS)) {
  test(`traffic polling stops at once: ${name}`, async () => {
    const h = await setup();
    let release;
    h.replies.set('/tv/traffic', () => new Promise((resolve) => {
      release = () => resolve(h.json(200, {frames: [{ts: 1, direction: 'rx', frame: '0f:36'}]}));
    }));
    await openTraffic(h);
    const [inFlight] = h.sent('/tv/traffic');
    assert.equal(inFlight.signal.aborted, false);
    hide(h);
    assert.equal(inFlight.signal.aborted, true, 'the open request is cancelled');
    release();
    await h.settle();
    assert.equal(h.el('setCecTrafficLog').children.length, 0, 'a late reply is ignored');
    await h.advance(30000);
    assert.equal(h.sent('/tv/traffic').length, 1);
    h.replies.delete('/tv/traffic');
    show(h);
    await h.settle();
    assert.equal(h.sent('/tv/traffic').length, 2, 'showing it again resumes');
  });
}

test('traffic also stops when a media query hides the pane', async () => {
  const h = await setup();
  await openTraffic(h);
  h.el('setCecTraffic').checkVisibility = () => false;
  await h.advance(30000);
  assert.equal(h.sent('/tv/traffic').length, 1);
});

test('traffic backs off on errors, and a rejected token stops it', async () => {
  const h = await setup();
  h.replies.set('/tv/traffic', () => h.json(503, {detail: 'secret path /data/x'}));
  await openTraffic(h);
  assert.equal(h.el('setCecTrafficStatus').textContent, 'Traffic is unavailable. Trying again…');
  await h.advance(4999);
  assert.equal(h.sent('/tv/traffic').length, 1);
  h.replies.set('/tv/traffic', () => h.json(401, {detail: 'unauthorized'}));
  await h.advance(1);
  assert.equal(h.sent('/tv/traffic').length, 2);
  assert.match(h.el('setCecTrafficStatus').textContent, /check API token/);
  await h.advance(60000);
  assert.equal(h.sent('/tv/traffic').length, 2);
});

for (const status of [401, 403]) {
  test(`losing authorization (${status}) removes frames already shown, even selected ones`, async () => {
    const h = await setup();
    const shown = () => h.json(200, {frames: [{ts: 5, direction: 'rx', frame: '0f:36'}]});
    const log = h.el('setCecTrafficLog');
    h.replies.set('/tv/traffic', shown);
    await openTraffic(h);
    assert.match(log.textContent, /0f:36/);

    h.selection = {isCollapsed: false, anchorNode: log.children[0]};
    h.replies.set('/tv/traffic', () => h.json(status, {detail: 'API token required'}));
    await h.advance(2000);
    assert.match(h.el('setCecTrafficStatus').textContent, /check API token/);
    assert.equal(log.textContent, '');

    h.selection = null;
    h.replies.set('/tv/traffic', shown);
    h.toggle('setCecTraffic', false);
    h.toggle('setCecTraffic', true);
    await h.settle();
    assert.match(log.textContent, /0f:36/, 'the same frames are drawn again once authorized');
  });
}

test('reopening the viewer shows no earlier frames while the read is pending or refused', async () => {
  const h = await setup({token: 'browser-token'});
  h.replies.set('/tv/traffic', () => h.json(200, {frames: [{ts: 5, direction: 'rx', frame: '0f:36'}]}));
  await openTraffic(h);
  const log = h.el('setCecTrafficLog');
  assert.match(log.textContent, /0f:36/);
  h.toggle('setCecTraffic', false);
  assert.equal(log.textContent, '');

  h.context.RelayTVClientAuth.clearToken();
  let refuse;
  h.replies.set('/tv/traffic', () => new Promise((resolve) => { refuse = () => resolve(h.json(401, {detail: 'API token required'})); }));
  h.toggle('setCecTraffic', true);
  await h.settle();
  assert.equal(h.sent('/tv/traffic').at(-1).auth, null);
  assert.equal(log.textContent, '', 'pending');
  refuse();
  await h.settle();
  assert.match(h.el('setCecTrafficStatus').textContent, /check API token/);
  assert.equal(log.textContent, '', 'refused');
});

test('an open token prompt never has earlier frames behind it', async () => {
  const h = await setup({token: 'old-token'});
  const log = h.el('setCecTrafficLog');
  const prompt = () => h.document.body.querySelector('#relaytvApiTokenModal');
  // The server accepts whichever token is current and challenges the rest.
  let accepted = 'old-token';
  h.replies.set('/tv/traffic', (request) => (request.auth === `Bearer ${accepted}`
    ? h.json(200, {frames: [{ts: 5, direction: 'rx', frame: '0f:36'}]})
    : h.json(401, {detail: 'API token required'}, {'WWW-Authenticate': 'Bearer'})));
  await openTraffic(h);
  assert.match(log.textContent, /0f:36/);

  accepted = 'new-token';
  await h.advance(2000);
  assert.ok(prompt(), 'the shared client is waiting for the user');
  const asked = h.sent('/tv/traffic').length;
  await h.advance(60000);
  assert.ok(prompt());
  assert.equal(h.sent('/tv/traffic').length, asked, 'no polling behind the prompt');
  assert.equal(log.textContent, '');
  assert.match(h.el('setCecTrafficStatus').textContent, /check API token/);

  h.document.body.querySelector('#relaytvApiTokenModalInput').value = 'new-token';
  h.document.body.querySelector('#relaytvApiTokenSubmitBtn').onclick();
  await h.settle();
  assert.equal(prompt(), null);
  assert.equal(h.sent('/tv/traffic').at(-1).auth, 'Bearer new-token');
  assert.match(log.textContent, /0f:36/, 'the retry draws the same frames again');
  assert.equal(h.el('setCecTrafficStatus').textContent, '');

  accepted = 'another-token';
  await h.advance(2000);
  assert.equal(log.textContent, '');
  h.document.body.querySelector('#relaytvApiTokenCancelBtn').onclick();
  await h.settle();
  const refused = h.sent('/tv/traffic').length;
  await h.advance(60000);
  assert.equal(log.textContent, '');
  assert.equal(h.sent('/tv/traffic').length, refused);
});

test('without api_client.js, frames are gone and painted over before the blocking prompt', async () => {
  const h = await setup({token: 'old-token', sharedClient: false});
  assert.equal(h.context.RelayTvApi, undefined);
  const log = h.el('setCecTrafficLog');
  const inits = [];
  const prompts = [];
  let accepted = 'old-token';
  let answer = 'new-token';
  h.context.prompt = () => { prompts.push(log.textContent); return answer; };
  h.replies.set('/tv/traffic', (request) => {
    inits.push(request.init);
    return request.auth === `Bearer ${accepted}`
      ? h.json(200, {frames: [{ts: 5, direction: 'rx', frame: '0f:36'}]})
      : h.json(401, {detail: 'API token required'}, {'WWW-Authenticate': 'Bearer'});
  });
  await openTraffic(h);
  assert.match(log.textContent, /0f:36/);

  accepted = 'new-token';
  await h.advance(2000);
  assert.equal(log.textContent, '');
  assert.match(h.el('setCecTrafficStatus').textContent, /check API token/);
  assert.deepEqual(prompts, [], 'the browser gets time to paint first');
  await h.advance(50);
  assert.deepEqual(prompts, ['']);
  assert.equal(h.sent('/tv/traffic').at(-1).auth, 'Bearer new-token');
  assert.match(log.textContent, /0f:36/);
  assert.ok(inits.every((init) => !('onAuthChallenge' in init)));
});

test('without api_client.js, a throwing callback still prompts and other requests prompt at once', async () => {
  for (const onAuthChallenge of [undefined, () => { throw new Error('caller bug'); }]) {
    const h = await setup({sharedClient: false});
    let prompts = 0;
    h.context.prompt = () => { prompts += 1; return ''; };
    h.replies.set('/clear', () => h.json(401, {}, {'WWW-Authenticate': 'Bearer'}));
    const pending = h.context.fetch('/clear', {method: 'POST', onAuthChallenge});
    await h.settle();
    assert.equal(prompts, onAuthChallenge ? 0 : 1);
    await h.advance(50);
    assert.equal(prompts, 1);
    assert.equal((await pending).status, 401);
  }
});

test('the traffic log shows bounded, well-formed frames in order and keeps a selection', async () => {
  const h = await setup();
  const good = Array.from({length: 250}, (_, i) => ({ts: i, direction: i % 2 ? 'tx' : 'rx', frame: '10:82:' + i.toString(16).padStart(2, '0').slice(-2)}));
  let frames = [
    ...good,
    {ts: 1, direction: 'rx', frame: 'Authorization: Bearer hunter2'},
    {ts: 1, direction: '<img>', frame: '0f:36'},
    {ts: 'x', direction: 'rx', frame: '0f:36'},
    null,
  ];
  h.replies.set('/tv/traffic', () => h.json(200, {frames}));
  await openTraffic(h);
  const log = h.el('setCecTrafficLog');
  assert.equal(log.children.length, 200);
  assert.match(log.children[0].textContent, /^\d\d:\d\d:\d\d RX 10:82:32$/);
  assert.match(log.children.at(-1).textContent, /TX 10:82:f9$/);
  assert.doesNotMatch(log.textContent, /hunter2|img/);

  const kept = log.children[0];
  h.selection = {isCollapsed: false, anchorNode: kept};
  frames = [{ts: 5, direction: 'rx', frame: '0f:36'}];
  await h.advance(2000);
  assert.equal(log.children[0], kept);
  h.selection = null;
  await h.advance(2000);
  assert.equal(log.children.length, 1);
});

test('every language translates the CEC controls and keeps placeholders', () => {
  const en = locale('en');
  const keys = [...new Set([...`${APP_JS}${INDEX_HTML}`.matchAll(/settings\.cec_[a-z_0-9]+/g)].map(([key]) => key))];
  assert.ok(keys.length > 60);
  // Protocol words that some languages keep as they are.
  const same = new Set(['settings.cec_standby', 'settings.cec_idle_left', 'settings.cec_adapter']);
  for (const code of ['es', 'de', 'fr', 'pt-BR', 'ja', 'pl', 'ar', 'he']) {
    const catalog = locale(code);
    for (const key of keys) {
      assert.ok(catalog[key], `${code} ${key}`);
      if (!same.has(key)) assert.notEqual(catalog[key], en[key], `${code} ${key} is untranslated`);
      assert.deepEqual(catalog[key].match(/\{\w+\}/g), en[key].match(/\{\w+\}/g), `${code} ${key}`);
    }
  }
});

test('open TV panel updates input freshness and countdown without querying the bus', async () => {
  const h = await setup();
  h.toggle('setTvControlGroup', true);
  h.status = {...ON_STATUS, tv_idle_remaining_sec: 40};
  await h.advance(10000);
  assert.match(h.el('setCecLive').textContent, /Standby in 40 sec/);
  h.status = {...ON_STATUS, active_source_fresh: false, active_source_age_sec: 70};
  await h.advance(10000);
  assert.equal(h.command('select_input', '1000').getAttribute('aria-current'), null);
  assert.doesNotMatch(h.el('setCecLive').textContent, /Standby in/);
  h.visibility('hidden');
  await h.advance(20000);
  assert.deepEqual(h.requests.map((r) => r.url), ['/tv/status', '/tv/status']);
  h.visibility('visible');
  h.context._selectSettingsTab('general');
  await h.advance(20000);
  assert.equal(h.sent('/tv/status').length, 2);
});

test('a slow status read across a hide and reopen cannot start a second timer', async () => {
  const h = await setup();
  let release;
  h.replies.set('/tv/status', () => new Promise((resolve) => { release = () => resolve(h.json(200, ON_STATUS)); }));
  h.toggle('setTvControlGroup', true);
  await h.advance(10000);
  h.visibility('hidden');
  h.visibility('visible');
  h.replies.delete('/tv/status');
  release();
  await h.settle();
  await h.advance(10000);
  assert.equal(h.sent('/tv/status').length, 2);
});

test('TV remote shortcuts use guarded commands with their own confirmation and feedback', async () => {
  const h = await setup({token: 'test-remote'});
  const notices = [];
  const shortcut = {shortcut: true, feedback: (...args) => notices.push(args)};
  const send = h.context._sendTvCommand;
  assert.equal(await send('standby', 'TV off', undefined, shortcut), true);
  assert.deepEqual(h.confirms, [], 'remote already confirmed standby');
  assert.deepEqual(h.sent('/tv/command')[0].body, {action: 'standby', shortcut: true});
  assert.equal(h.sent('/tv/command')[0].auth, 'Bearer test-remote');
  assert.equal(notices.at(-1)[1], 'ok');
  assert.equal(h.feedback(), '', 'no hidden Settings feedback');
  await h.advance(7000);
  assert.equal(h.sent('/tv/status').length, 0, 'the remote owns follow-up updates');
  h.replies.set('/tv/command', () => h.json(409, {detail: 'cec_shortcut_unavailable'}));
  assert.equal(await send('wake', 'TV on', undefined, shortcut), false);
  assert.equal(notices.at(-1)[1], 'err');
  assert.match(notices.at(-1)[0], /TV or playback changed/);
  assert.equal(h.sent('/tv/command').length, 2, 'a stale shortcut cannot become an explicit command');
});

for (const sharedClient of [true, false]) {
  test(`token entry never replays a TV power command (shared client ${sharedClient})`, async () => {
    for (const [action, shortcut] of [['standby', false], ['standby', true], ['wake', true]]) {
      const h = await setup({sharedClient});
      const notices = [];
      h.replies.set('/tv/command', req => req.auth === 'Bearer new-token'
        ? h.json(200, {ok:true}) : h.json(401, {}, {'WWW-Authenticate':'Bearer'}));
      h.context.prompt = () => 'new-token';
      const options = {shortcut, feedback: msg => notices.push(msg)};
      const pending = h.context._sendTvCommand(action, 'Power', undefined, options);
      await h.settle();
      if (sharedClient) {
        await h.advance(60000);
        h.document.body.querySelector('#relaytvApiTokenModalInput').value = 'new-token';
        h.document.body.querySelector('#relaytvApiTokenSubmitBtn').onclick();
      }
      assert.equal(await pending, false);
      assert.equal(h.sent('/tv/command').length, 1);
      assert.match(notices.at(-1), /try again/i);
      assert.equal(await h.context._sendTvCommand(action, 'Power', undefined, options), true);
      assert.equal(h.sent('/tv/command').length, 2);
      assert.ok(h.sent('/tv/command').every(req => !('retryAfterAuth' in req.init)));
    }
  });
}

test('Settings invalidates the main remote display after power and input commands', async () => {
  const h = await setup();
  let reads = 0;
  h.context.RelayTVRemote = {refresh: () => { reads++; }};
  await h.command('volume_up').onclick();
  assert.equal(reads, 0);
  await h.context._sendTvCommand('select_input', 'HDMI 2', '2000');
  assert.equal(reads, 1);
  await h.command('wake').onclick();
  assert.equal(reads, 2);
});

test('Settings and the TV remote share one in-flight command', async () => {
  const h = await setup();
  let release;
  h.replies.set('/tv/command', () => new Promise(resolve => { release = () => resolve(h.json(200, {ok: true})); }));
  const pending = h.command('volume_down').onclick();
  await h.settle();
  assert.equal(typeof release, 'function');
  h.replies.delete('/tv/command');
  const remote = {shortcut: false, feedback: () => {}};
  try {
    assert.equal(await h.context._sendTvCommand('mute', 'Mute', undefined, remote), false);
  } finally {
    release();
  }
  await pending;
  assert.equal(await h.context._sendTvCommand('select_input', 'HDMI 2', '2000', remote), true);
  assert.deepEqual(h.sent('/tv/command').map(r => r.body), [
    {action: 'volume_down'}, {action: 'select_input', physical_address: '2000'},
  ]);
});
