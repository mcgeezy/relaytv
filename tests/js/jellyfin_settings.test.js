'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const source = fs.readFileSync(path.join(__dirname, '../../app/relaytv_app/static/ui/app.js'), 'utf8');

function fixture(){
  const elements = new Map();
  function element(id){
    if (!elements.has(id)) {
      const classes = new Set();
      const attributes = new Map();
      elements.set(id, {
        value: '', checked: false, textContent: '', disabled: false,
        classList: {
          add: (...names) => names.forEach(name => classes.add(name)),
          remove: (...names) => names.forEach(name => classes.delete(name)),
          contains: name => classes.has(name),
          toggle: (name, on) => on ? classes.add(name) : classes.delete(name),
        },
        setAttribute: (name, value) => attributes.set(name, value),
        getAttribute: name => attributes.get(name),
        addEventListener(){},
      });
    }
    return elements.get(id);
  }
  // Use only real IDs from the served settings markup, so removed selectors
  // cannot quietly remain available to the event handlers under test.
  const markup = fs.readFileSync(path.join(__dirname, '../../app/relaytv_app/static/ui/index.html'), 'utf8');
  for (const match of markup.matchAll(/id="((?:set|settings)[^"]+)"/g)) element(match[1]);
  const requests = [];
  const alerts = [];
  const context = vm.createContext({
    document: {getElementById: id => elements.get(id) || null},
    window: {addEventListener(){}},
    openSettings(){}, closeSettings(){}, loadSettingsUi: async() => {},
    syncSeerrRequestModeUi(){}, applyJfBranding(){}, jfBrandName: () => 'Jellyfin',
    SETTINGS_TV_CONTROL_BASELINE: {}, WEATHER_LOCATION_STATE: {},
    collectIdlePanelSettings: () => ({}),
    alert: message => alerts.push(message),
    fetch: async(url, options) => {
      if (options) requests.push({url, body: JSON.parse(options.body)});
      return {ok: true, json: async() => ({})};
    },
  });
  const helpersStart = source.indexOf('function syncJellyfinAuthModeUi()');
  vm.runInContext(source.slice(helpersStart, source.indexOf('async function loadSettingsUi()', helpersStart)), context);
  const bindStart = source.indexOf('function bindSettingsUi()');
  vm.runInContext(source.slice(bindStart, source.indexOf('// Consume the', bindStart)), context);
  context.__settingsBaseline = {};
  vm.runInContext('bindSettingsUi()', context);
  element('setJfEnabled').checked = true;
  element('setJfServerUrl').value = 'http://jf.example';
  element('setJfSharedCastEnabled').checked = true;
  element('setJfApiKey').value = 'cast-key';
  element('setJfUsername').value = 'viewer';
  element('setJfPassword').value = 'password';
  return {element, requests, alerts, context};
}

for (const button of ['setJfApplyBtn', 'settingsSaveBtn']) {
  test(`${button} saves client login alongside the shared cast key`, async() => {
    const f = fixture();
    await f.element(button).onclick();
    assert.equal(f.requests.length, 1);
    assert.equal(f.requests[0].body.jellyfin_auth_mode, 'shared_api_key');
    assert.equal(f.requests[0].body.jellyfin_api_key, 'cast-key');
    assert.equal(f.requests[0].body.jellyfin_username, 'viewer');
    assert.equal(f.requests[0].body.jellyfin_password, 'password');
  });

  test(`${button} preserves blank secrets and switches casting without hiding login`, async() => {
    const f = fixture();
    f.element('setJfPassword').value = '';
    f.element('setJfPasswordState').setAttribute('data-configured', '1');
    f.element('setJfApiKey').value = '';
    f.element('setJfApiKeyState').setAttribute('data-configured', '1');
    for (const shared of [true, false]) {
      f.element('setJfSharedCastEnabled').checked = shared;
      f.element('setJfSharedCastEnabled').onchange();
      assert.equal(f.element('setJfUserAuthFields').classList.contains('hidden'), false);
      assert.equal(f.element('setJfSharedAuthFields').classList.contains('hidden'), false);
      await f.element(button).onclick();
      const {body} = f.requests.at(-1);
      assert.equal(body.jellyfin_auth_mode, shared ? 'shared_api_key' : 'user_login');
      assert.equal(Object.hasOwn(body, 'jellyfin_password'), false);
      assert.equal(Object.hasOwn(body, 'jellyfin_api_key'), false);
    }
    assert.equal(f.requests.length, 2);
  });

  test(`${button} rejects incomplete client login even when casting is configured`, async() => {
    const f = fixture();
    f.element('setJfPassword').value = '';
    await f.element(button).onclick();
    assert.equal(f.requests.length, 0);
    assert.equal(f.alerts.length, 0);
    const error = button === 'settingsSaveBtn'
      ? f.element('settingsErrorText').textContent
      : f.element('setJfApplyResult').textContent;
    if (button === 'settingsSaveBtn') {
      assert.equal(f.element('settingsErrorBanner').classList.contains('hidden'), false);
    }
    assert.match(error, /required for client login/);
  });

  test(`${button} honors explicit clear over a newly typed secret`, async() => {
    const f = fixture();
    f.element('setJfClearApiKey').checked = true;
    await f.element(button).onclick();
    assert.equal(f.requests.length, 0);
    f.element('setJfClearApiKey').checked = false;
    f.element('setJfClearPassword').checked = true;
    await f.element(button).onclick();
    assert.equal(f.requests.length, 0);
    f.element('setJfUsername').value = '';
    await f.element(button).onclick();
    assert.equal(f.requests.length, 1);
    assert.equal(f.requests[0].body.jellyfin_password, '');
    assert.equal(f.requests[0].body.jellyfin_auth_mode, 'shared_api_key');
  });
}

test('_renderNowSubtitleButton shows for unknown or non-empty subtitle_streams and hides when known empty', () => {
  const f = fixture();
  const subBtn = f.element('nowSubLangBtn');
  const nowHelpersStart = source.indexOf('function _looksLikeJellyfinMediaUrl(u)');
  const nowHelpersEnd = source.indexOf('function youtubeIdFromUrl(u)', nowHelpersStart);
  vm.runInContext(source.slice(nowHelpersStart, nowHelpersEnd), f.context);

  // 1. Queue-advanced Jellyfin item before subtitle_streams is populated on NOW_PLAYING
  f.context._renderNowSubtitleButton(
    {playing: true},
    {
      provider: 'jellyfin',
      jellyfin_item_id: 'fd21d371452f90b5e2ef6ef16b77801c',
      url: 'http://jf.example/Videos/fd21d371452f90b5e2ef6ef16b77801c/stream?static=true',
    },
    true,
  );
  assert.equal(subBtn.classList.contains('hidden'), false);
  assert.equal(subBtn.disabled, false);
  assert.equal(subBtn.textContent, 'Subs');

  // 2. Enriched Jellyfin item with subtitle streams and Subs: Off selected
  f.context._renderNowSubtitleButton(
    {playing: true},
    {
      provider: 'jellyfin',
      jellyfin_item_id: 'fd21d371452f90b5e2ef6ef16b77801c',
      jellyfin_subtitle_stream_index: '-1',
      subtitle_language: 'off',
      subtitle_streams: [{index: 3, language: 'eng'}],
    },
    true,
  );
  assert.equal(subBtn.classList.contains('hidden'), false);
  assert.equal(subBtn.disabled, false);
  assert.equal(subBtn.textContent, 'Subs: Off');

  // 3. Enriched Jellyfin item known to have zero subtitle streams
  f.context._renderNowSubtitleButton(
    {playing: true},
    {
      provider: 'jellyfin',
      jellyfin_item_id: 'fd21d371452f90b5e2ef6ef16b77801c',
      subtitle_streams: [],
    },
    true,
  );
  assert.equal(subBtn.classList.contains('hidden'), true);
  assert.equal(subBtn.disabled, true);
});

test('setJfCastWatchAttribution round-trips and disables when shared cast is off', async() => {
  const f = fixture();
  f.element('setJfSharedCastEnabled').checked = false;
  f.element('setJfSharedCastEnabled').onchange();
  assert.equal(f.element('setJfCastWatchAttribution').disabled, true);

  f.element('setJfSharedCastEnabled').checked = true;
  f.element('setJfSharedCastEnabled').onchange();
  assert.equal(f.element('setJfCastWatchAttribution').disabled, false);

  f.element('setJfCastWatchAttribution').value = 'off';
  await f.element('setJfApplyBtn').onclick();
  assert.equal(f.requests.at(-1).body.jellyfin_cast_watch_attribution, 'off');

  f.element('setJfCastWatchAttribution').value = 'initiating_user';
  await f.element('settingsSaveBtn').onclick();
  assert.equal(f.requests.at(-1).body.jellyfin_cast_watch_attribution, 'initiating_user');
});
