'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const appSource = fs.readFileSync(
  path.join(__dirname, '../../app/relaytv_app/static/ui/app.js'),
  'utf8',
);
const indexMarkup = fs.readFileSync(
  path.join(__dirname, '../../app/relaytv_app/static/ui/index.html'),
  'utf8',
);

function createSettingsFixture(initialSettings) {
  const elements = new Map();
  const innerHtmlWrites = [];

  function makeElement(id, initialClasses = []) {
    const classes = new Set(initialClasses);
    const attributes = new Map();
    const listeners = new Map();
    const el = {
      id,
      tagName: id.includes('Custom') ? 'INPUT' : 'SELECT',
      value: '',
      checked: false,
      textContent: '',
      disabled: false,
      classList: {
        add: (...names) => names.forEach(n => classes.add(n)),
        remove: (...names) => names.forEach(n => classes.delete(n)),
        contains: name => classes.has(name),
        toggle: (name, on) => (on ? classes.add(name) : classes.delete(name)),
      },
      setAttribute: (name, value) => attributes.set(name, value),
      getAttribute: name => attributes.get(name),
      addEventListener: (ev, fn) => {
        if (!listeners.has(ev)) listeners.set(ev, []);
        listeners.get(ev).push(fn);
      },
      dispatchEvent: (ev, target) => {
        for (const fn of listeners.get(ev) || []) fn({target: target || el});
      },
      replaceChildren() {},
      appendChild() {},
    };
    Object.defineProperty(el, 'innerHTML', {
      get: () => '',
      set: v => innerHtmlWrites.push({id, value: v}),
    });
    return el;
  }

  for (const match of indexMarkup.matchAll(/<([a-z0-9]+)[^>]*\bid="((?:set|settings)[^"]+)"([^>]*)>/gi)) {
    const [, tag, id, rest] = match;
    const clsMatch = rest.match(/class="([^"]*)"/i);
    const initialClasses = clsMatch ? clsMatch[1].split(/\s+/).filter(Boolean) : [];
    const el = makeElement(id, initialClasses);
    el.tagName = tag.toUpperCase();
    elements.set(id, el);
  }

  let currentSettings = {...initialSettings};
  const posts = [];
  const alerts = [];

  const context = vm.createContext({
    _t: (_key, _vars, fallback) => fallback,
    setTimeout: () => 1,
    clearTimeout() {},
    __settingsDirty: false,
    __activeSettingsTab: 'playback',
    SETTINGS_TV_CONTROL_BASELINE: {},
    WEATHER_LOCATION_STATE: {location_name: 'New York, NY', latitude: 40.7128, longitude: -74.006},
    document: {
      getElementById: id => elements.get(id) || null,
      querySelectorAll: () => [],
      createElement: tag => makeElement(`created-${tag}`),
    },
    window: {addEventListener() {}},
    openSettings() {},
    closeSettings() {},
    syncSeerrRequestModeUi() {},
    _seerrPopulateRequestUsers() {},
    _refreshBrowseServersSettings() {},
    _renderPlexSettings() {},
    _populateAudioDeviceSelect() {},
    _selectSettingsTab() {},
    setWeatherLocation() {},
    setWeatherLocationMeta() {},
    weatherLocationSummary: () => '',
    renderIdlePanelSettings() {},
    collectIdlePanelSettings: () => ({}),
    selectPlexServerIfChanged: async () => {},
    applyJfBranding() {},
    defaultJellyfinServerUrl: () => '',
    jfBrandName: () => 'Jellyfin',
    qualityToFormat: q => q,
    _plexErrorMessage: (_b, s) => `HTTP ${s}`,
    alert: msg => alerts.push(msg),
    fetch: async (url, options) => {
      if (url === '/settings' && (!options || !options.method)) {
        return {ok: true, json: async () => ({...currentSettings})};
      }
      if (url === '/settings' && options && options.method === 'POST') {
        const body = JSON.parse(options.body);
        posts.push(body);
        currentSettings = {...currentSettings, ...body};
        return {ok: true, json: async () => ({ok: true, settings: currentSettings})};
      }
      return {ok: true, json: async () => ({})};
    },
  });

  const helpersStart = appSource.indexOf('function syncJellyfinAuthModeUi()');
  const bindEnd = appSource.indexOf('// Consume the', helpersStart);
  vm.runInContext(appSource.slice(helpersStart, bindEnd), context);
  vm.runInContext('bindSettingsUi()', context);

  return {
    el: id => elements.get(id),
    posts,
    alerts,
    innerHtmlWrites,
    context,
    setServerSettings: next => {
      currentSettings = {...next};
    },
    isDirty: () => Boolean(vm.runInContext('__settingsDirty', context)),
  };
}

test('preset audio_lang and sub_lang (including off) load cleanly without dirtying form or writing innerHTML', async () => {
  const f = createSettingsFixture({
    device_name: 'Living Room',
    audio_lang: 'ja,en',
    sub_lang: 'off',
  });

  await f.context.loadSettingsUi();

  assert.equal(f.el('setAudioLang').value, 'ja,en');
  assert.equal(f.el('setAudioLangCustom').classList.contains('hidden'), true);
  assert.equal(f.el('setSubs').value, 'off');
  assert.equal(f.el('setSubsCustom').classList.contains('hidden'), true);
  assert.equal(f.isDirty(), false);
  const mediaLangInnerHtml = f.innerHtmlWrites.filter(
    w => w.id.startsWith('setAudioLang') || w.id.startsWith('setSubs'),
  );
  assert.deepEqual(mediaLangInnerHtml, []);

  await f.el('settingsSaveBtn').onclick();
  assert.equal(f.posts.length, 1);
  assert.equal(f.posts[0].audio_lang, 'ja,en');
  assert.equal(f.posts[0].sub_lang, 'off');
  assert.equal(f.isDirty(), false);
  assert.deepEqual(f.alerts, []);
});

test('custom comma-separated priority lists round-trip through custom inputs with clean dirty tracking', async () => {
  const f = createSettingsFixture({
    device_name: 'Theater',
    audio_lang: 'ko,ja,en',
    sub_lang: 'fr,de',
  });

  await f.context.loadSettingsUi();

  assert.equal(f.el('setAudioLang').value, 'custom');
  assert.equal(f.el('setAudioLangCustom').value, 'ko,ja,en');
  assert.equal(f.el('setAudioLangCustom').classList.contains('hidden'), false);
  assert.equal(f.el('setSubs').value, 'custom');
  assert.equal(f.el('setSubsCustom').value, 'fr,de');
  assert.equal(f.el('setSubsCustom').classList.contains('hidden'), false);
  assert.equal(f.isDirty(), false);

  // User edits custom inputs and switches subs back to preset.
  f.el('setAudioLangCustom').value = 'he,ar,en';
  f.el('settingsBackdrop').dispatchEvent('input', f.el('setAudioLangCustom'));
  assert.equal(f.isDirty(), true);

  f.el('setSubs').value = 'en,es';
  f.el('setSubs').onchange();
  assert.equal(f.el('setSubsCustom').classList.contains('hidden'), true);

  await f.el('settingsSaveBtn').onclick();
  assert.equal(f.posts.length, 1);
  assert.equal(f.posts[0].audio_lang, 'he,ar,en');
  assert.equal(f.posts[0].sub_lang, 'en,es');
  assert.equal(f.isDirty(), false);

  // Switching audio select to "custom" reveals custom input again.
  f.el('setAudioLang').value = 'en';
  f.el('setAudioLang').onchange();
  assert.equal(f.el('setAudioLangCustom').classList.contains('hidden'), true);
  f.el('setAudioLang').value = 'custom';
  f.el('setAudioLang').onchange();
  assert.equal(f.el('setAudioLangCustom').classList.contains('hidden'), false);
  const mediaLangInnerHtml = f.innerHtmlWrites.filter(
    w => w.id.startsWith('setAudioLang') || w.id.startsWith('setSubs'),
  );
  assert.deepEqual(mediaLangInnerHtml, []);
});
