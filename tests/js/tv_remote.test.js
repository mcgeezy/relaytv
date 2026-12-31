'use strict';
// Drives the shipped dialog markup and tv_remote.js. The TV state module, the
// command transport and the DOM primitives are stand-ins.

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

// Compare elements by id. A failed assert on the elements themselves would
// print the whole cyclic tree and exhaust memory.
const STATIC_DIR = path.join(__dirname, '../../app/relaytv_app/static');
const read = (name) => fs.readFileSync(path.join(STATIC_DIR, name), 'utf8');
const SOURCE = read('ui/tv_remote.js');
const INDEX_HTML = read('ui/index.html');
const EN = JSON.parse(read('locales/en.json'));

const OWN = {visibility: 'ready', tile: 'standby', power: 'on', source: '1000', ours: '1000', input: 'own', active: false};
const OTHER = {...OWN, tile: 'disabled', source: '2000', input: 'other'};
const STANDBY = {...OWN, tile: 'wake', power: 'standby', source: '', input: 'unknown'};
const UNKNOWN = {...OWN, tile: 'disabled', power: 'unknown', source: '', input: 'unknown'};
const PLAYING = {...OWN, tile: 'close', active: true};
const CONNECTING = {...UNKNOWN, visibility: 'connecting', ours: ''};
const HIDDEN = {...UNKNOWN, visibility: 'hidden', tile: 'close', ours: ''};
const CHANGED = EN['remote.tv_shortcut_unavailable'];

class Element {
  constructor(doc, tag, attrs) {
    Object.assign(this, {doc, tag, attrs, parent: null, children: [], text: '', style: {}, listeners: {}, open: false});
    this.ownDisabled = 'disabled' in attrs;
    const names = new Set((attrs.class || '').split(/\s+/).filter(Boolean));
    this.classList = {
      contains: (name) => names.has(name),
      add: (name) => names.add(name),
      toggle: (name, on) => { if (on) names.add(name); else names.delete(name); this.blurIfHidden(); },
    };
    this.dataset = {};
    for (const [name, value] of Object.entries(attrs)) {
      if (name.startsWith('data-')) this.dataset[name.slice(5).replace(/-(\w)/g, (_m, c) => c.toUpperCase())] = value;
    }
  }
  get chain() { const out = []; for (let el = this; el; el = el.parent) out.push(el); return out; }
  get disabled() { return this.chain.some((el) => el.ownDisabled && (el === this || el.tag === 'fieldset')); }
  set disabled(on) { this.ownDisabled = !!on; }
  get visible() { return !this.chain.some((el) => el.classList.contains('hidden') || (el.tag === 'dialog' && !el.open)); }
  get textContent() { return this.text || this.children.map((child) => child.textContent).join(''); }
  set textContent(value) { this.text = String(value); }
  getAttribute(name) { return this.attrs[name] ?? null; }
  setAttribute(name, value) { this.attrs[name] = String(value); }
  removeAttribute(name) { delete this.attrs[name]; }
  querySelectorAll(selector) {
    assert.equal(selector, '[data-remote-action]');
    return this.children.flatMap((child) => [...(child.dataset.remoteAction ? [child] : []), ...child.querySelectorAll(selector)]);
  }
  matches(selector) { assert.equal(selector, ':disabled'); return this.disabled; }
  closest(tag) { return this.chain.find((el) => el.tag === tag) || null; }
  focus() { if (this.visible && !this.disabled) this.doc.activeElement = this; }
  blurIfHidden() { if (this.doc.activeElement && !this.doc.activeElement.visible) this.doc.activeElement = this.doc.body; }
  addEventListener(type, fn) { (this.listeners[type] ||= []).push(fn); }
  emit(type, event = {}) { for (const fn of this.listeners[type] || []) fn({type, target: this, ...event}); }
  click() { if (this.visible && !this.disabled) this.emit('click'); }
  showModal() { assert.equal(this.open, false); this.open = true; this.opener = this.doc.activeElement; }
  close() { this.open = false; this.blurIfHidden(); this.opener.focus(); }
}

function parse(doc) {
  const root = new Element(doc, 'body', {});
  let current = root;
  const html = INDEX_HTML.slice(INDEX_HTML.indexOf('<body'), INDEX_HTML.lastIndexOf('</body>'))
    .replace(/<!--[\s\S]*?-->/g, '').replace(/<script[\s\S]*?<\/script>/g, '');
  for (const [, close, tag, raw, text] of html.matchAll(/<(\/?)([a-z][\w-]*)((?:"[^"]*"|[^>"])*)>([^<]*)/gi)) {
    if (tag === 'body') continue;
    if (close) {
      const match = current.closest(tag);
      if (match) current = match.parent;
      continue;
    }
    const attrs = Object.fromEntries([...raw.matchAll(/([\w:-]+)(?:="([^"]*)")?/g)].map(([, name, value]) => [name, value ?? '']));
    const el = new Element(doc, tag, attrs);
    el.text = text.trim();
    el.parent = current;
    current.children.push(el);
    if (!/^(input|br|hr|img|link|meta)$/.test(tag) && !raw.trimEnd().endsWith('/')) current = el;
  }
  return root;
}

function setup(model = OWN, {canPush = true, stateModule = true} = {}) {
  const document = {};
  document.body = parse(document);
  document.activeElement = document.body;
  const ids = {};
  (function index(el) { if (el.attrs.id) ids[el.attrs.id] = el; el.children.forEach(index); })(document.body);
  document.getElementById = (id) => ids[id] || null;
  const h = {ids, document, time: 1000, sent: [], after: [], calls: [], timers: [], live: model, reply: async () => true};
  const listeners = [];
  let locale = EN;
  h.translate = translations => {
    locale = translations;
    for (const listener of listeners) listener();
  };
  const window = {
    RelayTVRemoteState: {
      create(onChange) {
        h.publish = (next) => { h.live = next; onChange(next); };
        return {
          current: () => h.live, afterCommand: (action) => h.after.push(action),
          playback: (st) => h.calls.push(['playback', st]), refresh: () => h.calls.push(['refresh']), stop() {},
        };
      },
    },
    RelayTVI18n: {
      t: (key, vars) => (locale[key] ?? key).replace(/\{(\w+)\}/g, (_m, name) => vars?.[name]),
      onChange: listener => listeners.push(listener),
    },
  };
  if (!stateModule) delete window.RelayTVRemoteState;
  vm.runInNewContext(SOURCE, {
    window, document, Date: {now: () => h.time}, clearTimeout() {},
    setTimeout: (fn) => h.timers.push(fn),
  });
  h.remote = window.RelayTVRemote;
  h.init = () => h.remote.init({
    send: (action, label, address, options) => {
      h.sent.push({action, label, address, shortcut: options.shortcut});
      h.feedback = options.feedback;
      return h.reply();
    },
    openSettings: (reuse) => h.calls.push(['settings', reuse]),
    pushLayer: () => { h.calls.push(['push']); return canPush; },
    popLayer: () => h.calls.push(['pop']),
  });
  h.init();
  h.wait = (ms = 1000) => { h.time += ms; };
  h.key = (action, input) => ids.tvRemoteDialog.querySelectorAll('[data-remote-action]')
    .find((el) => el.dataset.remoteAction === action && (!input || el.dataset.remoteInput === input));
  h.settle = () => new Promise((resolve) => setImmediate(resolve));
  h.nav = () => h.calls.map(([name]) => name).filter((name) => ['push', 'pop', 'settings'].includes(name));
  h.wait();
  return h;
}

const tile = ({ids}) => ids.tvPowerShortcut.visible ? ids.tvPowerShortcutLabel.textContent
  : ids.closeBtn.disabled ? 'Close (disabled)' : 'Close';

test('scripts load in contract order and Close keeps its own handler', () => {
  const order = ['api_client.js', 'tv_remote_state.js', 'tv_remote.js', 'app.js'].map((name) => INDEX_HTML.indexOf(`/static/ui/${name}?`));
  assert.ok(order.every((at) => at > 0));
  assert.deepEqual(order, [...order].sort((a, b) => a - b));
  const {ids} = setup();
  assert.equal(ids.closeBtn.attrs.onclick, "post('/close')");
  assert.equal(ids.closeBtn.listeners.click, undefined);
  const all = ids.tvRemoteDialog.querySelectorAll('[data-remote-action]');
  assert.equal(all.length, 11);
  assert.ok(all.every((el) => !('data-tv-command' in el.attrs) && !('data-tv-input' in el.attrs)), 'Settings must not bind these');
});

test('status updates skip closed dialog controls and opening renders the latest report', () => {
  const h = setup();
  const dialog = h.ids.tvRemoteDialog;
  const querySelectorAll = dialog.querySelectorAll.bind(dialog);
  let scans = 0;
  dialog.querySelectorAll = selector => { scans += 1; return querySelectorAll(selector); };

  h.publish(STANDBY);
  assert.equal(scans, 0);
  assert.equal(tile(h), 'TV on');
  h.ids.tvRemoteBtn.click();
  assert.equal(scans, 1);
  assert.equal(h.key('standby').disabled, true);
  assert.equal(h.key('wake').disabled, false);
});

test('the tile and the opener follow the model', () => {
  const cases = [
    [HIDDEN, 'Close', false, true], [CONNECTING, 'Close', true, true], [PLAYING, 'Close', true, false],
    [OWN, 'TV off', true, false], [STANDBY, 'TV on', true, false],
    [OTHER, 'Close (disabled)', true, false], [UNKNOWN, 'Close (disabled)', true, false],
    // Playback always wins, whatever tile the model carries.
    [{...PLAYING, tile: 'standby'}, 'Close', true, false], [{...PLAYING, tile: 'disabled'}, 'Close', true, false],
    [{...CONNECTING, tile: 'wake'}, 'Close', true, true],
  ];
  const h = setup();
  for (const [model, label, visible, disabled] of cases) {
    h.publish(model);
    assert.equal(tile(h), label);
    assert.equal(h.ids.tvRemoteBtn.visible, visible);
    assert.equal(h.ids.tvRemoteBtn.disabled, disabled);
  }
});

test('without CEC or the state module the page keeps its original controls', () => {
  const bare = setup(OWN, {stateModule: false});
  assert.equal(tile(bare), 'Close');
  assert.equal(bare.ids.tvRemoteBtn.visible, false);
  assert.doesNotThrow(() => { bare.remote.playback({}); bare.remote.refresh(); });
  assert.equal(bare.remote.back(), false);
  const h = setup(HIDDEN);
  assert.equal(tile(h), 'Close');
  assert.equal(h.ids.tvRemoteBtn.visible, false);
  assert.equal(h.remote.back(), false);
  assert.doesNotThrow(() => { h.remote.playback({}); h.remote.refresh(); });
  assert.deepEqual(h.calls, [['playback', {}], ['refresh']]);
});

test('the report names only what the TV said', () => {
  const h = setup();
  h.ids.tvRemoteBtn.click();
  for (const [model, text] of [
    [OWN, 'On · RelayTV'], [OTHER, 'On · HDMI 2'], [{...OTHER, source: '2100'}, 'On · 2.1.0.0'],
    [{...OTHER, source: '0000'}, 'On'], [STANDBY, 'Standby'], [UNKNOWN, 'Status unknown'], [CONNECTING, 'Reconnecting…'],
  ]) {
    h.publish(model);
    assert.equal(h.ids.tvRemoteHint.textContent, text);
    assert.equal(h.ids.tvRemoteReport.textContent, text);
  }
});

test('changing language redraws live labels and warnings without resetting confirmation or feedback', async () => {
  const es = JSON.parse(read('locales/es.json'));
  const h = setup();
  h.ids.tvRemoteBtn.click();
  h.translate(es);
  assert.equal(tile(h), es['remote.tv_off']);
  assert.equal(h.ids.tvRemoteHint.textContent, es['settings.cec_state_on'] + ' · RelayTV');
  assert.equal(h.ids.tvRemoteReport.textContent, h.ids.tvRemoteHint.textContent);
  assert.equal(h.ids.tvRemoteTitle.textContent, es['remote.tv_remote']);
  assert.equal(h.ids.tvRemoteFeedback.textContent, es['remote.tv_hint']);
  h.key('standby').click();
  h.translate(EN);
  assert.equal(h.ids.tvRemoteTitle.textContent, EN['remote.tv_off_title']);
  assert.equal(h.ids.tvRemoteWarning.textContent, EN['remote.tv_off_own']);
  assert.equal(h.document.activeElement.attrs.id, 'tvRemoteCancel');
  assert.deepEqual(h.sent, []);
  h.ids.tvRemoteCancel.click();
  h.key('mute').click();
  h.feedback('command feedback', 'ok');
  await h.settle();
  h.translate(es);
  assert.equal(h.ids.tvRemoteFeedback.textContent, 'command feedback');
  assert.deepEqual(h.nav(), ['push']);
});

test('panel commands carry the raw action and address, and never the shortcut flag', async () => {
  const h = setup(OTHER);
  h.ids.tvRemoteBtn.click();
  for (const [action, input, label, address] of [
    ['volume_down', null, 'TV volume down'], ['mute', null, 'Mute'], ['volume_up', null, 'TV volume up'],
    ['select_input', '3000', 'HDMI 3', '3000'], ['select_input', 'own', 'RelayTV', '1000'], ['refresh', null, 'Refresh status'],
  ]) {
    h.key(action, input).click();
    await h.settle();
    assert.deepEqual(h.sent.at(-1), {action, label, address, shortcut: false});
    assert.equal(h.after.at(-1), action);
  }
  // Nothing is drawn from the send itself.
  assert.equal(h.ids.tvRemoteReport.textContent, 'On · HDMI 2');
  assert.equal(h.key('select_input', '2000').getAttribute('aria-current'), 'true');
  assert.equal(h.key('select_input', '3000').getAttribute('aria-current'), null);
  h.publish(UNKNOWN);
  assert.equal(h.key('select_input', '2000').getAttribute('aria-current'), null);
});

test('one command at a time, and a failed one is not followed up', async () => {
  const h = setup();
  let finish;
  h.reply = () => new Promise((resolve) => { finish = resolve; });
  h.ids.tvRemoteBtn.click();
  h.key('volume_up').click();
  h.key('volume_up').click();
  h.key('mute').click();
  assert.equal(h.sent.length, 1);
  assert.equal(h.ids.tvRemoteMain.getAttribute('aria-busy'), 'true');
  finish(false);
  await h.settle();
  assert.deepEqual(h.after, []);
  h.reply = async () => { throw new Error('offline'); };
  h.key('mute').click();
  await h.settle();
  assert.equal(h.ids.tvRemoteFeedback.textContent, EN['settings.cec_err_no_reply']);
  assert.equal(h.ids.tvRemoteMain.getAttribute('aria-busy'), 'false');
});

test('controls stop working when the evidence expired without a redraw', () => {
  const h = setup();
  h.ids.tvRemoteBtn.click();
  h.live = CONNECTING;
  h.key('volume_up').focus();
  h.key('volume_up').click();
  assert.equal(h.sent.length, 0);
  assert.equal(h.ids.tvRemoteControls.disabled, true);
  assert.equal(h.ids.tvRemoteSettings.disabled, false);
  assert.equal(h.document.activeElement.attrs.id, 'tvRemoteDismiss');
});

test('standby needs a confirmation that names the risk', async () => {
  for (const [model, warning] of [
    [OWN, EN['remote.tv_off_own']], [UNKNOWN, EN['remote.tv_off_unknown']],
    [OTHER, 'HDMI 2 is selected. This will interrupt anyone using that input.'],
    [{...OTHER, source: '0000'}, EN['remote.tv_off_unknown']],
  ]) {
    const h = setup(model);
    h.ids.tvRemoteBtn.click();
    h.key('standby').click();
    assert.equal(h.sent.length, 0);
    assert.equal(h.ids.tvRemoteWarning.textContent, warning);
    assert.equal(h.document.activeElement.attrs.id, 'tvRemoteCancel');
    h.wait();
    h.ids.tvRemoteStandbyYes.click();
    h.ids.tvRemoteStandbyYes.click();
    await h.settle();
    assert.deepEqual(h.sent, [{action: 'standby', label: 'TV off', address: undefined, shortcut: false}]);
    assert.equal(h.ids.tvRemoteDialog.open, true);
  }
});

test('the shortcut confirms standby, sends it guarded and reports outside the dialog', async () => {
  const h = setup();
  h.ids.tvPowerShortcut.click();
  assert.equal(h.ids.tvRemoteConfirm.visible, true);
  h.wait();
  h.ids.tvRemoteStandbyYes.click();
  assert.equal(h.ids.tvRemoteDialog.open, false);
  assert.deepEqual(h.sent, [{action: 'standby', label: 'TV off', address: undefined, shortcut: true}]);
  h.feedback('Sent: TV off', 'ok');
  assert.equal(h.ids.tvRemoteNote.textContent, 'Sent: TV off');
  assert.equal(h.ids.tvRemoteNote.visible, true);
  await h.settle();
  assert.equal(tile(h), 'TV off', 'only a TV report may change the tile');
  assert.deepEqual(h.nav(), ['push', 'pop']);
});

test('the wake shortcut sends at once', async () => {
  const h = setup(STANDBY);
  h.ids.tvPowerShortcut.click();
  h.ids.tvPowerShortcut.click();
  await h.settle();
  assert.deepEqual(h.sent, [{action: 'wake', label: 'TV on', address: undefined, shortcut: true}]);
  assert.equal(h.ids.tvRemoteDialog.open, false);
});

for (const [name, next] of [['playback', PLAYING], ['the input', OTHER], ['the power report', UNKNOWN], ['the connection', CONNECTING]]) {
  test(`a change of ${name} voids the question, drawn or not`, async () => {
    for (const drawn of [true, false]) {
      for (const opener of ['shortcut', 'panel']) {
        const h = setup();
        if (opener === 'shortcut') h.ids.tvPowerShortcut.click();
        else { h.ids.tvRemoteBtn.click(); h.key('standby').click(); }
        h.wait();
        if (drawn) h.publish(next);
        else h.live = next;
        // Even if the first report comes back before the press lands.
        if (drawn) h.publish(OWN);
        h.ids.tvRemoteStandbyYes.click();
        await h.settle();
        assert.deepEqual(h.sent, []);
        const note = opener === 'shortcut' ? h.ids.tvRemoteNote : h.ids.tvRemoteFeedback;
        assert.equal(note.textContent, CHANGED);
        assert.equal(h.ids.tvRemoteDialog.open, opener === 'panel');
        assert.equal(h.ids.tvRemoteConfirm.visible, false);
      }
    }
  });
}

test('transient queue activity voids a shortcut confirmation but leaves explicit standby available', async () => {
  const queued = {...OWN, tile:'disabled'};
  const h = setup();
  h.ids.tvPowerShortcut.click();
  assert.equal(h.ids.tvRemoteConfirm.visible, true);
  h.publish(queued);
  h.publish(OWN);
  h.wait();
  h.ids.tvRemoteStandbyYes.click();
  assert.deepEqual(h.sent, []);
  assert.equal(h.ids.tvRemoteDialog.open, false);
  assert.equal(h.ids.tvRemoteNote.textContent, CHANGED);

  h.ids.tvRemoteBtn.click();
  h.key('standby').click();
  h.publish(queued);
  h.wait();
  h.ids.tvRemoteStandbyYes.click();
  await h.settle();
  assert.deepEqual(h.sent, [{action:'standby', label:'TV off', address:undefined, shortcut:false}]);
});

test('a shortcut also rechecks queue eligibility synchronously at confirmation', () => {
  const h = setup();
  h.ids.tvPowerShortcut.click();
  h.live = {...OWN, tile:'disabled'};
  h.wait();
  h.ids.tvRemoteStandbyYes.click();
  assert.deepEqual(h.sent, []);
  assert.equal(h.ids.tvRemoteNote.textContent, CHANGED);
});

test('a shortcut drawn from an expired report does nothing', () => {
  for (const [drawn, live] of [[STANDBY, PLAYING], [STANDBY, UNKNOWN], [OWN, STANDBY], [OWN, OTHER]]) {
    const h = setup(drawn);
    h.live = live;
    h.ids.tvPowerShortcut.click();
    assert.deepEqual(h.sent, []);
    assert.equal(h.ids.tvRemoteDialog.open, false);
    assert.equal(h.ids.tvRemoteNote.textContent, CHANGED);
  }
});

test('a double tap cannot carry over to a control that just changed', async () => {
  const h = setup(PLAYING);
  h.publish(STANDBY); // Close became TV on under the finger.
  h.wait(200);
  h.ids.tvPowerShortcut.click();
  assert.deepEqual(h.sent, []);
  h.publish(OWN);
  h.wait(200);
  h.ids.tvPowerShortcut.click();
  assert.equal(h.ids.tvRemoteDialog.open, false);
  h.wait(500);
  h.ids.tvPowerShortcut.click();
  h.wait(200);
  h.ids.tvRemoteStandbyYes.click();
  h.ids.tvRemoteDialog.emit('click'); // the backdrop
  assert.deepEqual(h.sent, []);
  assert.equal(h.ids.tvRemoteConfirm.visible, true);
  h.wait(500);
  h.ids.tvRemoteStandbyYes.click();
  assert.equal(h.sent.length, 1);
});

test('every manual close pops the pushed layer exactly once', () => {
  const closers = {
    dismiss: (h) => h.ids.tvRemoteDismiss.click(),
    backdrop: (h) => h.ids.tvRemoteDialog.emit('click'),
    escape: (h) => { h.ids.tvRemoteDialog.open = false; },
    swipe: (h) => {
      h.ids.tvRemoteHead.emit('pointerdown', {pointerType: 'touch', clientY: 10});
      h.ids.tvRemoteHead.emit('pointermove', {clientY: 120});
      h.ids.tvRemoteHead.emit('pointerup', {clientY: 120});
    },
    vanished: (h) => h.publish(HIDDEN),
  };
  for (const [name, close] of Object.entries(closers)) {
    for (const canPush of [true, false]) {
      const h = setup(OWN, {canPush});
      h.ids.tvRemoteBtn.click();
      h.wait();
      close(h);
      h.ids.tvRemoteDialog.emit('close');
      assert.equal(h.ids.tvRemoteDialog.open, false, name);
      assert.deepEqual(h.nav(), canPush ? ['push', 'pop'] : ['push'], name);
      assert.equal(h.remote.back(), false, name);
    }
  }
});

test('a late close event does not shut a reopened dialog', () => {
  const h = setup();
  h.ids.tvRemoteBtn.click();
  h.ids.tvRemoteDismiss.click();
  h.ids.tvRemoteBtn.click();
  h.ids.tvRemoteDialog.emit('close');
  assert.equal(h.remote.back(), true);
});

test('a short or cancelled swipe, or a mouse drag, leaves the sheet open', () => {
  const h = setup();
  h.ids.tvRemoteBtn.click();
  for (const [pointerType, end, y] of [['touch', 'pointerup', 60], ['touch', 'pointercancel', 300], ['mouse', 'pointerup', 300]]) {
    h.ids.tvRemoteHead.emit('pointerdown', {pointerType, clientY: 10});
    h.ids.tvRemoteHead.emit('pointermove', {clientY: y});
    h.ids.tvRemoteHead.emit(end, {clientY: y});
    assert.equal(h.ids.tvRemoteDialog.open, true);
    assert.equal(h.ids.tvRemoteDialog.style.transform || '', '');
  }
});

test('Back and TV settings leave the history layer to the caller', () => {
  const h = setup();
  h.ids.tvRemoteBtn.click();
  h.key('standby').click();
  assert.equal(h.remote.back(), true);
  assert.equal(h.ids.tvRemoteDialog.open, false);
  assert.deepEqual(h.nav(), ['push']);
  assert.deepEqual(h.sent, []);
  for (const canPush of [true, false]) {
    const s = setup(OWN, {canPush});
    s.ids.tvRemoteBtn.click();
    s.ids.tvRemoteSettings.click();
    assert.deepEqual(s.nav(), ['push', 'settings']);
    assert.deepEqual(s.calls.at(-1), ['settings', canPush]);
    assert.equal(s.ids.tvRemoteDialog.open, false);
  }
});

test('focus follows the tile, and falls back to the opener', () => {
  for (const [next, id] of [[PLAYING, 'closeBtn'], [OTHER, 'tvRemoteBtn']]) {
    const h = setup(PLAYING);
    h.ids.closeBtn.focus();
    h.publish(OWN);
    assert.equal(h.document.activeElement.attrs.id, 'tvPowerShortcut');
    h.wait();
    h.ids.tvPowerShortcut.click();
    assert.equal(h.document.activeElement.attrs.id, 'tvRemoteCancel');
    h.publish(next);
    assert.equal(h.document.activeElement.attrs.id, id);
  }
});
