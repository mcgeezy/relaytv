'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const UI_DIR = path.join(__dirname, '../../app/relaytv_app/static/ui');
const APP_JS = fs.readFileSync(path.join(UI_DIR, 'app.js'), 'utf8');
const IPTV_JS = fs.readFileSync(path.join(UI_DIR, 'iptv.js'), 'utf8');
const INDEX_HTML = fs.readFileSync(path.join(UI_DIR, 'index.html'), 'utf8');

function createSettingsHarness(initialServerSettings = {}) {
  const elements = new Map();
  const groups = [];
  const tabBtns = [];

  function makeNode(tag, id = '', initialClasses = [], attrs = {}) {
    const classes = new Set(initialClasses);
    const attributes = new Map(Object.entries(attrs));
    const listeners = new Map();
    const children = [];
    let textVal = '';
    let focused = false;

    const el = {
      tagName: String(tag || 'div').toUpperCase(),
      id,
      value: '',
      checked: false,
      disabled: false,
      open: attributes.has('open'),
      href: '#',
      parentElement: null,
      children,
      classList: {
        add: (...names) => names.forEach((n) => classes.add(n)),
        remove: (...names) => names.forEach((n) => classes.delete(n)),
        contains: (name) => classes.has(name),
        toggle: (name, on) => {
          const shouldAdd = on === undefined ? !classes.has(name) : Boolean(on);
          if (shouldAdd) classes.add(name);
          else classes.delete(name);
          return shouldAdd;
        },
      },
      setAttribute: (name, val) => {
        attributes.set(name, String(val));
        if (name === 'open') el.open = true;
      },
      getAttribute: (name) => (attributes.has(name) ? attributes.get(name) : null),
      hasAttribute: (name) => attributes.has(name),
      addEventListener: (ev, fn) => {
        if (!listeners.has(ev)) listeners.set(ev, []);
        listeners.get(ev).push(fn);
      },
      dispatchEvent: (ev, eventObj = {}) => {
        const payload = {target: el, preventDefault() {}, ...eventObj};
        for (const fn of listeners.get(ev) || []) fn(payload);
      },
      appendChild: (child) => {
        child.parentElement = el;
        children.push(child);
        return child;
      },
      replaceChildren: (...next) => {
        children.length = 0;
        next.forEach((c) => {
          c.parentElement = el;
          children.push(c);
        });
      },
      contains: (other) => {
        let cur = other;
        while (cur) {
          if (cur === el) return true;
          cur = cur.parentElement;
        }
        return false;
      },
      closest: (sel) => {
        if (sel === '.settingsGroup') {
          let cur = el;
          while (cur) {
            if (cur.classList && cur.classList.contains('settingsGroup')) return cur;
            cur = cur.parentElement;
          }
        }
        return null;
      },
      querySelector: (sel) => {
        if (sel === 'summary') return el._summaryEl || null;
        return null;
      },
      querySelectorAll: (sel) => {
        if (sel.includes('.fieldRow')) return el._rows || [];
        if (sel === 'input, select, textarea') return el._inputs || [];
        return [];
      },
      scrollIntoView() {},
      focus() {
        focused = true;
        doc.activeElement = el;
      },
      get isFocused() {
        return focused && doc.activeElement === el;
      },
      get textContent() {
        if (children.length > 0) return children.map((c) => c.textContent).join(' ');
        return textVal;
      },
      set textContent(v) {
        children.length = 0;
        textVal = String(v ?? '');
      },
      get innerHTML() {
        return '';
      },
      set innerHTML(v) {
        if (String(v ?? '') === '') {
          children.length = 0;
          textVal = '';
        }
      },
    };
    return el;
  }

  for (const match of INDEX_HTML.matchAll(/<([a-z0-9]+)([^>]*\bid="((?:set|settings)[^"]+)"[^>]*)>/gi)) {
    const [, tag, rawAttrs, id] = match;
    const clsMatch = rawAttrs.match(/\bclass="([^"]*)"/i);
    const classes = clsMatch ? clsMatch[1].split(/\s+/).filter(Boolean) : [];
    const attrs = {};
    for (const attrMatch of rawAttrs.matchAll(/\b(data-[a-z0-9-]+|role|aria-[a-z-]+)="([^"]*)"/gi)) {
      attrs[attrMatch[1]] = attrMatch[2];
    }
    if (/\bopen(?:\s|>|$)/i.test(rawAttrs)) attrs.open = '';
    const node = makeNode(tag, id, classes, attrs);
    elements.set(id, node);
    if (classes.includes('settingsGroup')) groups.push(node);
    if (classes.includes('settingsTabBtn')) tabBtns.push(node);
  }

  // Wire key controls to their parent .settingsGroup for tab/search/focus routing
  const groupMembership = {
    setRemoteGroup: ['setUiLocale', 'setApiTokenWrap', 'setApiTokenInput', 'setApiTokenSaveBtn', 'setApiTokenClearBtn', 'setApiTokenStatus'],
    setHardwareDiagWrap: ['setHardwareDiag'],
    setSyncGroup: ['setJfSyncDiag'],
    setPlaybackGroup: ['setDeviceName', 'setOpenPeersBtn', 'setAudioDev', 'setAudioRefreshBtn', 'setQuality', 'setAudioLang', 'setAudioLangCustom', 'setSubs', 'setSubsCustom'],
    setIdleGroup: ['setDeviceLocale', 'setClockFormat', 'setIdleDashboardEnabled', 'setIdleNotificationsEnabled', 'setIdleQrSection', 'setIdleQrEnabled', 'setIdleQrSize', 'setIdleWeatherSection', 'setWeatherDays', 'setWeatherCity', 'setWeatherFindBtn', 'setWeatherCandidates', 'setWeatherLocationMeta'],
    setTvControlGroup: ['setCecEnabled', 'setCecChildOptions', 'setTvTakeoverEnabled', 'setTvTakeoverMode', 'setTvPauseOnInputChange', 'setTvAutoResumeOnReturn'],
    setJfGroup: ['setJfEnabled', 'setJfConfigBody', 'setJfServerUrl', 'setJfUsername', 'setJfPassword', 'setJfClearPassword', 'setJfPasswordState', 'setJfUserId', 'setJfSharedCastEnabled', 'setJfApiKey', 'setJfClearApiKey', 'setJfApiKeyState', 'setJfCastWatchAttribution', 'setJfCastWatchAttributionRow', 'setJfAudioLangPreset', 'setJfAudioLang', 'setJfSubLangPreset', 'setJfSubLang', 'setJfPlaybackMode', 'setJfApplyBtn', 'setJfApplyResult'],
    setPlexGroup: ['setPlexEnabled', 'setPlexConfigBody', 'setPlexServer', 'setPlexPlaybackMode', 'setPlexMaxBitrate', 'setPlexApplyBtn', 'setPlexLinkBtn', 'setPlexPollBtn', 'setPlexCancelBtn', 'setPlexUnlinkBtn', 'setPlexTestBtn', 'setPlexApplyResult'],
    setSeerrGroup: ['setSeerrEnabled', 'setSeerrConfigBody', 'setSeerrServerUrl', 'setSeerrApiKey', 'setSeerrClearApiKey', 'setSeerrApiKeyState', 'setSeerrRequestMode', 'setSeerrRequestUser', 'setSeerrApplyBtn'],
    setBrowseServersGroup: ['setBrowseAddServerBtn'],
    setYoutubeGroup: ['setYtdlpAutoUpdate', 'setYtUseInvidious', 'setYtInvidiousRow', 'setYtInvidiousBase', 'setYtCookiesFile', 'setYtCookiesUploadBtn', 'setYtCookiesClearBtn', 'setYtCookiesState'],
    setIptvGroup: ['setIptvEnabled', 'setIptvManageSourcesBtn', 'setIptvSummary'],
    setUploadsGroup: ['setUploadMaxSize', 'setUploadRetentionHours'],
  };
  for (const [gid, childIds] of Object.entries(groupMembership)) {
    const g = elements.get(gid);
    if (!g) continue;
    g._summaryEl = makeNode('summary');
    g._summaryEl.textContent = gid;
    g._rows = [];
    for (const cid of childIds) {
      const child = elements.get(cid);
      if (!child) continue;
      child.parentElement = g;
      const fakeRow = makeNode('div', `row-${cid}`, ['fieldRow']);
      fakeRow.textContent = `${cid}`;
      fakeRow._inputs = [child];
      g._rows.push(fakeRow);
    }
  }

  let serverSettings = {
    device_name: 'Living Room TV',
    locale: 'auto',
    clock_format: 'auto',
    audio_device: '',
    quality_mode: 'auto_profile',
    quality_cap: '',
    ytdlp_format: '',
    audio_lang: 'en',
    sub_lang: '',
    youtube_use_invidious: false,
    youtube_invidious_base: '',
    ytdlp_auto_update_enabled: true,
    youtube_cookies_configured: false,
    idle_dashboard_enabled: true,
    idle_notifications_enabled: true,
    idle_qr_enabled: true,
    idle_qr_size: 168,
    idle_panels: {},
    weather: {forecast_days: 7, latitude: 40.7128, longitude: -74.006, location_name: 'New York, NY'},
    uploads: {max_size_gb: 5, retention_hours: 24},
    iptv_enabled: true,
    jellyfin_enabled: true,
    jellyfin_server_url: '',
    jellyfin_auth_mode: 'shared_api_key',
    jellyfin_cast_watch_attribution: 'initiating_user',
    jellyfin_api_key_configured: false,
    jellyfin_password_configured: false,
    jellyfin_username: '',
    jellyfin_user_id: '',
    jellyfin_audio_lang: '',
    jellyfin_sub_lang: '',
    jellyfin_playback_mode: 'auto',
    plex_enabled: false,
    plex_playback_mode: 'auto',
    plex_max_bitrate: 0,
    seerr_enabled: false,
    seerr_server_url: '',
    seerr_api_key_configured: false,
    seerr_request_mode: 'disabled',
    cec_enabled: '1',
    tv_takeover_enabled: '1',
    tv_pause_on_input_change: '1',
    tv_auto_resume_on_return: '0',
    ...initialServerSettings,
  };

  let jfStatus = {
    enabled: true,
    cast_target_ready: false,
    cast_target_scope: 'unavailable',
    connected: false,
    authenticated: false,
    sync_health: 'ok',
  };
  let tvStatus = {cec_controller: {availability: {available: true, devices: ['/dev/cec0']}}};
  let healthBody = {ok: true, token_required: false};
  let geocodeResponses = new Map();
  const posts = [];
  const alerts = [];
  const localStore = new Map();

  const doc = {
    activeElement: null,
    documentElement: {lang: 'en'},
    getElementById: (id) => elements.get(id) || null,
    createElement: (tag) => makeNode(tag),
    querySelector: () => null,
    querySelectorAll: (sel) => {
      if (sel === '.settingsTabBtn') return tabBtns;
      if (sel === '.settingsGroup[data-settings-cat]' || sel === '.settingsGroup') return groups;
      if (sel === '.settingsRowMatch') {
        const matched = [];
        groups.forEach((g) => (g._rows || []).forEach((r) => {
          if (r.classList.contains('settingsRowMatch')) matched.push(r);
        }));
        return matched;
      }
      return [];
    },
  };

  const win = {
    location: {href: 'http://10.0.55.10:8787/ui', origin: 'http://10.0.55.10:8787', hostname: '10.0.55.10'},
    localStorage: {
      getItem: (k) => (localStore.has(k) ? localStore.get(k) : null),
      setItem: (k, v) => localStore.set(k, String(v)),
      removeItem: (k) => localStore.delete(k),
    },
    addEventListener() {},
    relaytvPeers: {opened: 0, open() { this.opened += 1; }},
    relaytvSeerr: {updateStatus() {}, refreshStatus() {}},
    relaytvPlex: {updateStatus() {}},
  };

  const context = vm.createContext({
    window: win,
    document: doc,
    URL,
    Headers,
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
    console,
    __uiNavDepth: 0,
    _uiPushLayer() { context.__uiNavDepth += 1; },
    history: {
      back() {
        if (context.__uiNavDepth > 0) context.__uiNavDepth -= 1;
        context.closeSettings({fromNav: true});
      },
    },
    closeHeaderMenu() {},
    applyJfBranding() {},
    jfBrandName: () => 'Jellyfin',
    _seerrPopulateRequestUsers() {},
    _seerrErrorMessage: (_b, s) => `Seerr HTTP ${s}`,
    _populateLocaleSelects: (cur) => {
      if (elements.get('setDeviceLocale')) elements.get('setDeviceLocale').value = cur.locale || 'auto';
      if (elements.get('setClockFormat')) elements.get('setClockFormat').value = cur.clock_format || 'auto';
    },
    _readDeviceLocaleSettings: () => ({
      locale: elements.get('setDeviceLocale')?.value || 'auto',
      clock_format: elements.get('setClockFormat')?.value || 'auto',
    }),
    alert: (m) => alerts.push(m),
    setTimeout: () => 1,
    clearTimeout() {},
    fetch: async (url, options) => {
      const u = String(url);
      if (u.startsWith('https://geocoding-api.open-meteo.com/')) {
        const parsed = new URL(u);
        const q = parsed.searchParams.get('name') || '';
        const results = geocodeResponses.get(q) || [];
        return {ok: true, status: 200, json: async () => ({results})};
      }
      if (u === '/auth/check') {
        if (healthBody.token_required) {
          const authHdr = options && options.headers && typeof options.headers.get === 'function'
            ? options.headers.get('Authorization')
            : '';
          if (!authHdr) {
            return {ok: false, status: 401, headers: new Headers({'www-authenticate': 'Bearer realm="relaytv"'}), json: async () => ({detail: 'unauthorized'})};
          }
        }
        return {ok: true, status: 200, headers: new Headers(), json: async () => ({ok: true, token_required: !!healthBody.token_required})};
      }
      if (u === '/settings' && (!options || !options.method || options.method === 'GET')) {
        return {ok: true, status: 200, json: async () => JSON.parse(JSON.stringify(serverSettings))};
      }
      if (u === '/settings' && options && options.method === 'POST') {
        const body = JSON.parse(options.body);
        posts.push(body);
        serverSettings = {...serverSettings, ...body};
        if (Object.hasOwn(body, 'jellyfin_api_key')) {
          serverSettings.jellyfin_api_key_configured = Boolean(body.jellyfin_api_key);
          jfStatus = {
            ...jfStatus,
            cast_target_ready: Boolean(body.jellyfin_api_key),
            cast_target_scope: body.jellyfin_api_key ? 'shared' : 'unavailable',
          };
        }
        return {ok: true, status: 200, json: async () => ({ok: true, settings: serverSettings})};
      }
      if (u === '/integrations/jellyfin/status') {
        return {ok: true, status: 200, json: async () => ({...jfStatus})};
      }
      if (u === '/tv/status') {
        return {ok: true, status: 200, json: async () => JSON.parse(JSON.stringify(tvStatus))};
      }
      if (u.startsWith('/devices')) {
        return {
          ok: true,
          status: 200,
          json: async () => ({
            audio_devices: u.includes('refresh=true')
              ? [{id: 'alsa/hdmi:CARD=PCH,DEV=1', label: 'HDMI 2 (Refreshed)'}]
              : [{id: 'alsa/hdmi:CARD=PCH,DEV=0', label: 'HDMI 1'}],
            drm_connectors: [{name: 'HDMI-A-1', status: 'connected'}],
          }),
        };
      }
      if (u === '/runtime/capabilities') {
        return {
          ok: true,
          status: 200,
          json: async () => ({
            visual_runtime_mode: 'qt_shell',
            display_cap_height: 1080,
            decode_profile: 'vaapi',
            gpu_vendor: 'intel',
            hwdec_current: 'vaapi',
            av1_hwdec: true,
          }),
        };
      }
      if (u === '/iptv/sources') {
        return {
          ok: true,
          status: 200,
          json: async () => ({items: [{id: 's1', enabled: true, channel_count: 42}]}),
        };
      }
      return {ok: true, status: 200, json: async () => ({})};
    },
  });
  win.fetch = context.fetch;

  // Load client token IIFE + full settings slice from openSettings through bindSettingsUi
  const iifeEnd = APP_JS.indexOf('})();') + 5;
  vm.runInContext(APP_JS.slice(0, iifeEnd), context);
  context.fetch = win.fetch;

  const settingsSliceStart = APP_JS.indexOf('function openSettings(');
  const settingsSliceEnd = APP_JS.indexOf('// Consume the', settingsSliceStart);
  vm.runInContext(APP_JS.slice(settingsSliceStart, settingsSliceEnd), context);
  context.bindSettingsUi();

  return {
    el: (id) => elements.get(id),
    context,
    win,
    posts,
    alerts,
    localStore,
    setGeocode: (q, results) => geocodeResponses.set(q, results),
    setJellyfin: next => { jfStatus = {...jfStatus, ...next}; },
    setTvStatus: next => { tvStatus = next; },
    setHealth: (next) => { healthBody = {...healthBody, ...next}; },
    getServerSettings: () => serverSettings,
  };
}

test('baseline dirty tracking clears on revert and requires explicit discard, even on browser Back', async () => {
  const h = createSettingsHarness();
  h.context.openSettings();
  await h.context.loadSettingsUi();

  assert.equal(h.context.__settingsDirty, false);
  assert.equal(h.el('settingsDirtyStatus').textContent, '');

  // Edit device name -> dirty (1 unsaved change)
  h.el('setDeviceName').value = 'Bedroom TV';
  h.el('settingsBackdrop').dispatchEvent('input', {target: h.el('setDeviceName')});
  assert.equal(h.context.__settingsDirty, true);
  assert.equal(h.el('settingsDirtyStatus').textContent, '1 unsaved change');

  // First close attempt arms discard guard instead of closing modal
  h.context.closeSettings();
  assert.equal(h.el('settingsBackdrop').classList.contains('hidden'), false);
  assert.equal(h.el('settingsCancelBtn').textContent, 'Discard changes?');
  assert.equal(h.el('settingsCancelBtn').classList.contains('danger'), true);

  // Reverting edit back to baseline automatically clears dirty state and disarms guard!
  h.el('setDeviceName').value = 'Living Room TV';
  h.el('settingsBackdrop').dispatchEvent('input', {target: h.el('setDeviceName')});
  assert.equal(h.context.__settingsDirty, false);
  assert.equal(h.el('settingsDirtyStatus').textContent, '');
  assert.equal(h.el('settingsCancelBtn').textContent, 'Cancel');
  assert.equal(h.el('settingsCancelBtn').classList.contains('danger'), false);

  // Repeated dismissal cannot discard a draft. Only the discard button can.
  h.el('setDeviceName').value = 'Patio TV';
  h.el('settingsBackdrop').dispatchEvent('input', {target: h.el('setDeviceName')});
  h.context.closeSettings();
  assert.equal(h.el('settingsBackdrop').classList.contains('hidden'), false);
  h.context.closeSettings({fromNav:true});
  assert.equal(h.context.__settingsDirty, true);
  assert.equal(h.el('settingsBackdrop').classList.contains('hidden'), false);
  h.el('settingsCancelBtn').onclick();
  assert.equal(h.el('settingsBackdrop').classList.contains('hidden'), true);
  assert.equal(h.context.__settingsDirty, false);
});

test('scoped Save Jellyfin refreshes status and secret state while preserving unsaved edits in other tabs', async () => {
  const h = createSettingsHarness({
    jellyfin_server_url: 'http://10.0.55.2:8096',
  });
  h.context.openSettings();
  await h.context.loadSettingsUi();

  h.el('setDeviceName').value = 'Draft room';
  h.el('settingsBackdrop').dispatchEvent('input', {target: h.el('setDeviceName')});
  h.el('setWeatherDays').value = '3';
  h.el('settingsBackdrop').dispatchEvent('change', {target: h.el('setWeatherDays')});
  h.el('setUploadRetentionHours').value = '48';
  h.el('settingsBackdrop').dispatchEvent('input', {target: h.el('setUploadRetentionHours')});
  assert.equal(h.context.__settingsDirty, true);

  // User enters a new Jellyfin API key and clicks Save Jellyfin
  h.el('setJfApiKey').value = 'new-shared-cast-key';
  h.el('settingsBackdrop').dispatchEvent('input', {target: h.el('setJfApiKey')});
  await h.el('setJfApplyBtn').onclick();

  assert.equal(h.posts.length, 1);
  assert.equal(h.posts[0].jellyfin_api_key, 'new-shared-cast-key');

  assert.equal('device_name' in h.posts[0], false);
  assert.equal(h.el('setDeviceName').value, 'Draft room');

  // Jellyfin status & secret flag refreshed even though __settingsDirty was true!
  assert.equal(h.el('setJfApiKey').value, '');
  assert.equal(h.el('setJfApiKeyState').getAttribute('data-configured'), '1');
  assert.equal(h.el('setJfStatus').textContent, 'Shared Cast');

  // Meanwhile, unsaved edits in TV & Idle and Streams & Storage were NOT clobbered!
  assert.equal(h.el('setWeatherDays').value, '3');
  assert.equal(h.el('setUploadRetentionHours').value, '48');
  assert.equal(h.context.__settingsDirty, true);
  assert.equal(h.el('settingsDirtyStatus').textContent, '3 unsaved changes');
});

test('a failed personal login is visible even when Jellyfin casting is ready', async () => {
  const h = createSettingsHarness({jellyfin_username:'Alex'});
  h.setJellyfin({last_auth_ok:false, authenticated:false, cast_target_ready:true, cast_target_scope:'shared'});
  await h.context.loadSettingsUi();
  assert.equal(h.el('setJfStatus').textContent, 'Shared Cast');
  assert.equal(h.el('setJfLoginWarning').classList.contains('hidden'), false);
  assert.match(h.el('setJfClientStatus').textContent, /failed/i);
  h.setJellyfin({authenticated:true, last_auth_ok:true});
  await h.context.loadSettingsUi();
  assert.equal(h.el('setJfLoginWarning').classList.contains('hidden'), true);
  assert.match(h.el('setJfClientStatus').textContent, /Alex/);
});

test('a provider refresh retains unrelated edits made while the response is in flight', async () => {
  const h = createSettingsHarness();
  await h.context.loadSettingsUi();
  const fetch = h.context.fetch;
  let release, started;
  const pending = new Promise(resolve => { release = resolve; });
  const requested = new Promise(resolve => { started = resolve; });
  h.context.fetch = async (url, opts) => {
    if (url === '/settings') {
      started();
      await pending;
    }
    return fetch(url, opts);
  };
  const refresh = h.context.loadSettingsUi({preserveDirty:true, resetIds:['setJfEnabled']});
  await requested;
  h.el('setDeviceName').value = 'Changed while waiting';
  h.el('settingsBackdrop').dispatchEvent('input', {target:h.el('setDeviceName')});
  release();
  await refresh;
  assert.equal(h.el('setDeviceName').value, 'Changed while waiting');
  assert.equal(h.context.__settingsDirty, true);
});

test('dashboard controls collapse independently of desktop notifications', async () => {
  const h = createSettingsHarness({idle_dashboard_enabled:true, idle_notifications_enabled:true});
  await h.context.loadSettingsUi();
  h.el('setIdleDashboardEnabled').checked = false;
  h.el('settingsBackdrop').dispatchEvent('change', {target:h.el('setIdleDashboardEnabled')});
  assert.equal(h.el('setIdleNotificationsEnabled').checked, true);
  assert.equal(h.el('setIdleNotificationsEnabled').disabled, false);
  for (const id of ['setIdleQrSection','setIdleWeatherSection']) {
    assert.equal(h.el(id).classList.contains('hidden'), true);
  }
  h.el('setIdleDashboardEnabled').checked = true;
  h.el('settingsBackdrop').dispatchEvent('change', {target:h.el('setIdleDashboardEnabled')});
  assert.equal(h.el('setIdleWeatherSection').classList.contains('hidden'), false);
});

test('Save all & close computes smart apply_now and avoids polluting empty Jellyfin URL', async () => {
  const h = createSettingsHarness({jellyfin_enabled: false, jellyfin_server_url: ''});
  h.context.openSettings();
  await h.context.loadSettingsUi();

  // Empty jellyfin_server_url stays empty in .value while default hint goes to placeholder
  assert.equal(h.el('setJfServerUrl').value, '');
  assert.equal(h.el('setJfServerUrl').getAttribute('placeholder'), 'http://10.0.55.10:8096');

  // Non-restart change sends apply_now: false and closes the modal
  h.el('setClockFormat').value = '24h';
  h.el('settingsBackdrop').dispatchEvent('change', {target: h.el('setClockFormat')});
  await h.el('settingsSaveBtn').onclick();

  assert.equal(h.posts.length, 1);
  assert.equal(h.posts[0].clock_format, '24h');
  assert.ok(!Object.hasOwn(h.posts[0], 'jellyfin_server_url'), 'untouched URL must not reset remote changes');
  assert.equal(h.posts[0].apply_now, false);
  assert.equal(h.el('settingsBackdrop').classList.contains('hidden'), true);
  assert.equal(h.context.__settingsDirty, false);
  h.context.openSettings();
  await h.context.loadSettingsUi();

  // Stream-restart change (quality cap) via Save & Close sends apply_now: true and closes modal
  h.el('setQuality').value = '720';
  h.el('settingsBackdrop').dispatchEvent('change', {target: h.el('setQuality')});
  await h.el('settingsSaveBtn').onclick();

  assert.equal(h.posts.length, 2);
  assert.equal(h.posts[1].quality_cap, '720');
  assert.equal(h.posts[1].apply_now, true);
});

test('unverified weather city blocks save with inline error focus instead of saving stale coordinates, and multi-match pills select candidates', async () => {
  const h = createSettingsHarness();
  h.context.openSettings();
  await h.context.loadSettingsUi();

  // Type an invalid city without clicking Find city -> Save must fail inline without posting New York coordinates
  h.setGeocode('NoSuchPlace999', []);
  h.el('setWeatherCity').value = 'NoSuchPlace999';
  h.el('settingsBackdrop').dispatchEvent('input', {target: h.el('setWeatherCity')});

  const ok = await h.el('settingsSaveBtn').onclick();
  assert.equal(ok, false);
  assert.equal(h.posts.length, 0);
  assert.deepEqual(h.alerts, []);
  assert.equal(h.el('settingsErrorBanner').classList.contains('hidden'), false);
  assert.match(h.el('settingsErrorText').textContent, /City not found/i);
  assert.equal(vm.runInContext('__activeSettingsTab', h.context), 'tv');
  assert.equal(h.el('setWeatherCity').classList.contains('inputError'), true);

  // Multi-match lookup deduplicates identical coordinates and renders candidate pills
  h.setGeocode('Springfield', [
    {name: 'Springfield', admin1: 'Illinois', country: 'United States', latitude: 39.7817, longitude: -89.6501},
    {name: 'Springfield', admin1: 'Illinois', country: 'United States', latitude: 39.782, longitude: -89.6504}, // same 0.01 grid -> deduped
    {name: 'Springfield', admin1: 'Missouri', country: 'United States', latitude: 37.209, longitude: -93.2923},
  ]);
  h.el('setWeatherCity').value = 'Springfield';
  await h.el('setWeatherFindBtn').onclick();

  const weatherState = vm.runInContext('WEATHER_LOCATION_STATE', h.context);
  assert.equal(h.el('setWeatherCandidates').classList.contains('hidden'), false);
  assert.equal(h.el('setWeatherCandidates').children.length, 2);
  assert.equal(weatherState.location_name, 'Springfield, Illinois, United States');

  // Selecting the 2nd candidate pill updates location and coordinates
  h.el('setWeatherCandidates').children[1].onclick();
  assert.equal(weatherState.location_name, 'Springfield, Missouri, United States');
  assert.equal(weatherState.latitude, 37.209);
});

test('instant search, progressive disclosure, audio refresh, room devices shortcut, and browser-only API token work cohesively', async () => {
  const h = createSettingsHarness({jellyfin_enabled: false, cec_enabled: '0'});
  h.setHealth({token_required: true});
  h.context.openSettings();
  await h.context.loadSettingsUi();

  // Progressive disclosure hides disabled Jellyfin body and disables CEC children
  assert.equal(h.el('setJfConfigBody').classList.contains('hidden'), true);
  assert.equal(h.el('setTvTakeoverEnabled').disabled, true);
  h.el('setCecEnabled').checked = true;
  h.el('settingsBackdrop').dispatchEvent('change', {target: h.el('setCecEnabled')});
  assert.equal(h.el('setTvTakeoverEnabled').disabled, false);

  // Hardware & IPTV summary populated from /runtime/capabilities and /iptv/sources
  assert.equal(h.el('setHardwareDiag').children.length, 6);
  assert.match(h.el('setHardwareDiag').textContent, /VA-API · Not verified/);
  assert.match(h.el('setHardwareDiag').textContent, /Hardware \(VA-API\)/);
  assert.match(h.el('setIptvSummary').textContent, /1 playlist\(s\) · 42 channels/);

  // Search lists matching sections without moving the active editor. Browser smoke covers field links.
  h.context._selectSettingsTab('device');
  assert.equal(h.el('setYoutubeGroup').classList.contains('hidden'), true);
  h.el('settingsSearchInput').value = 'Youtube';
  h.el('settingsSearchInput').dispatchEvent('input');
  assert.equal(h.el('settingsResults').children[0].textContent, 'setYoutubeGroup');
  assert.equal(h.el('setYoutubeGroup').classList.contains('hidden'), true);
  h.el('settingsSearchClearBtn').onclick();
  assert.equal(h.el('setYoutubeGroup').classList.contains('hidden'), true);

  // Audio refresh calls /devices?refresh=true and updates options
  await h.el('setAudioRefreshBtn').onclick();
  assert.equal(h.el('setAudioDev').children[1].textContent, 'HDMI 2 (Refreshed)');

  // Browser-local API token card saves/forgets in localStorage ONLY and never leaks into /settings POST
  assert.equal(h.el('setApiTokenWrap').classList.contains('hidden'), false);
  h.el('setApiTokenInput').value = 'browser-secret-token';
  await h.el('setApiTokenSaveBtn').onclick();
  assert.equal(h.localStore.get('relaytv_api_token'), 'browser-secret-token');
  assert.equal(h.el('setApiTokenClearBtn').classList.contains('hidden'), false);

  await h.el('settingsSaveBtn').onclick();
  assert.equal(h.posts.length, 1);
  assert.equal(Object.keys(h.posts[0]).some((k) => k.includes('token')), false);

  await h.el('setApiTokenClearBtn').onclick();
  assert.equal(h.localStore.has('relaytv_api_token'), false);

  // Room devices suspends the form and restores the draft on return
  h.el('settingsBackdrop').classList.remove('hidden');
  h.el('setDeviceName').value = 'Den';
  h.el('settingsBackdrop').dispatchEvent('input', {target:h.el('setDeviceName')});
  h.el('setOpenPeersBtn').onclick();
  assert.equal(h.win.relaytvPeers.opened, 1);
  assert.equal(h.el('settingsBackdrop').classList.contains('hidden'), true);
  assert.equal(h.context.resumeSettings(h.el('setOpenPeersBtn')), true);
  assert.equal(h.el('settingsBackdrop').classList.contains('hidden'), false);
  assert.equal(h.context.__settingsDirty, true);
  assert.equal(h.el('setDeviceName').value, 'Den');
});

test('IPTV Manage playlists suspends Settings until the child closes', async () => {
  const visits = [];
  const elements = new Map();
  for (const id of ['iptvShell', 'iptvBrowsePanel', 'iptvDiscoverPanel', 'iptvSourcesPanel', 'iptvStatus', 'setIptvManageSourcesBtn', 'iptvOpenBtn']) {
    const classes = new Set(id === 'iptvShell' || id === 'iptvDiscoverPanel' || id === 'iptvSourcesPanel' ? ['hidden'] : []);
    const listeners = new Map();
    elements.set(id, {
      id,
      value: '',
      textContent: '',
      disabled: false,
      classList: {
        add: (...n) => n.forEach((x) => classes.add(x)),
        remove: (...n) => n.forEach((x) => classes.delete(x)),
        contains: (n) => classes.has(n),
        toggle: (n, on) => (on ? classes.add(n) : classes.delete(n)),
      },
      setAttribute() {},
      getAttribute: () => null,
      addEventListener: (ev, fn) => {
        if (!listeners.has(ev)) listeners.set(ev, []);
        listeners.get(ev).push(fn);
      },
      dispatchEvent: (ev) => {
        for (const fn of listeners.get(ev) || []) fn({target: elements.get(id), preventDefault() {}});
      },
      replaceChildren() {},
      focus() {},
    });
  }
  const ctx = vm.createContext({
    Set,
    Map,
    Array,
    Object,
    String,
    Number,
    Boolean,
    Promise,
    URLSearchParams,
    console,
    window: {addEventListener() {}, confirm: () => false, __relaytvAppManagesBoot: true},
    document: {
      activeElement: null,
      body: {classList: {toggle() {}}},
      addEventListener() {},
      getElementById: (id) => elements.get(id) || null,
      querySelectorAll: () => [],
      createElement: () => ({classList: {add() {}, remove() {}, toggle() {}}, setAttribute() {}, appendChild() {}, replaceChildren() {}}),
      createDocumentFragment: () => ({appendChild() {}}),
    },
    _uiPushLayer() {},
    suspendSettings: btn => visits.push(['open',btn.id]),
    resumeSettings: btn => visits.push(['close',btn.id]),
    fetch: async (url) => ({
      ok: true,
      status: 200,
      json: async () => (String(url).includes('/settings') ? {iptv_enabled: true} : {items: [], groups: []}),
    }),
  });
  vm.runInContext(IPTV_JS, ctx);
  elements.get('setIptvManageSourcesBtn').dispatchEvent('click');
  await new Promise((r) => setImmediate(r));
  assert.deepEqual(visits, [], 'declining enable leaves Settings visible');
  assert.equal(elements.get('setIptvManageSourcesBtn').disabled, false);
  ctx.window.confirm = () => true;
  ctx.__settingsBaseline = {setIptvEnabled:false, setDeviceName:'Old room'};
  ctx._recomputeSettingsDirty = () => {};

  elements.get('setIptvManageSourcesBtn').dispatchEvent('click');
  await new Promise((r) => setImmediate(r));

  assert.deepEqual(ctx.__settingsBaseline, {setIptvEnabled:true, setDeviceName:'Old room'});
  assert.deepEqual(visits, [['open','setIptvManageSourcesBtn']]);
  assert.equal(elements.get('iptvShell').classList.contains('hidden'), false);
  assert.equal(elements.get('iptvSourcesPanel').classList.contains('hidden'), false);
  ctx.window.relaytvIptv.close({fromNav:true});
  assert.deepEqual(visits[1], ['close','setIptvManageSourcesBtn']);
});

test('testing a saved Seerr server never sends the draft settings', async () => {
  const h = createSettingsHarness({seerr_enabled:true, seerr_server_url:'https://saved.example', seerr_api_key_configured:true});
  await h.context.loadSettingsUi();
  h.el('setSeerrServerUrl').value = 'https://draft.example';
  h.el('setSeerrApiKey').value = 'draft';
  const requests = [];
  h.context.fetch = async (url, opts) => {
    requests.push([url, opts.method, opts.body]);
    return {ok:true, json:async () => ({identity:{username:'Example'}})};
  };
  await h.el('setSeerrTestBtn').onclick();
  assert.deepEqual(requests, [['/integrations/seerr/test','POST',undefined]]);
  assert.match(h.el('setSeerrApplyResult').textContent, /Example/);
  assert.equal(h.el('setSeerrApiKey').value, 'draft');
});

test('CEC diagnostics and playback mode reflect device state and save only edits', async () => {
  const h = createSettingsHarness({jellyfin_enabled: false, tv_takeover_enabled: '0'});
  h.setTvStatus({
    cec_controller: {
      availability: {available: true, selected_adapter: '/dev/cec1'},
      logical_addr: '4', phys_addr: '2000', last_wake_tx: '40:04', last_decision: 'wake_only',
    },
    tv_power_state: 'on', tv_power_age_sec: 3.8,
  });
  h.context.openSettings();
  await h.context.loadSettingsUi();
  const mode = h.el('setTvTakeoverMode');
  assert.equal(mode.value, 'wake_and_switch');
  assert.equal(mode.disabled, true);
  assert.match(h.el('setCecDiag').textContent, /cec1.*4 \/ 2000.*on · 3 s.*wake_only.*40:04/);
  h.el('setTvTakeoverEnabled').checked = true;
  h.el('settingsBackdrop').dispatchEvent('change', {target: h.el('setTvTakeoverEnabled')});
  assert.equal(mode.disabled, false);
  mode.value = 'switch_only';
  h.el('settingsBackdrop').dispatchEvent('change', {target: mode});
  await h.el('settingsSaveBtn').onclick();
  assert.equal(h.posts[0].tv_takeover_mode, 'switch_only');
  assert.equal(h.posts[0].tv_takeover_enabled, '1');
  assert.equal(h.posts[0].apply_now, false);
  assert.equal(h.posts[0].cec_enabled, undefined);
  h.context.openSettings();
  await h.context.loadSettingsUi();
  assert.equal(mode.value, 'switch_only');
});

test('Settings gates dependent reads on the fresh snapshot and clears prior results without losing attribution', async () => {
  const h = createSettingsHarness({iptv_enabled:false, seerr_enabled:false, seerr_request_user_id:7});
  vm.runInContext(fs.readFileSync(path.join(UI_DIR, 'seerr.js'), 'utf8'), h.context);
  const calls = [];
  const fetch = h.context.fetch;
  h.context.fetch = async (url, options) => {
    if (url === '/iptv/sources' || url === '/integrations/seerr/users') calls.push(url);
    if (url === '/integrations/seerr/users') {
      return {ok:true, json:async () => ({users:[{id:7, username:'old-account'}]})};
    }
    return fetch(url, options);
  };
  const user = h.el('setSeerrRequestUser');
  const summary = h.el('setIptvSummary');
  await h.context.loadSettingsUi();
  assert.deepEqual(calls, []);
  assert.equal(user.value, '7');
  assert.equal(summary.textContent, '');

  const settings = h.getServerSettings();
  Object.assign(settings, {iptv_enabled:true, seerr_enabled:true, seerr_request_mode:'shared_admin'});
  await h.context.loadSettingsUi();
  assert.deepEqual(calls.sort(), ['/integrations/seerr/users', '/iptv/sources']);
  assert.match(user.textContent, /old-account/);
  assert.match(summary.textContent, /42 channels/);

  calls.length = 0;
  Object.assign(settings, {iptv_enabled:false, seerr_server_url:'https://another.example', seerr_request_mode:'caller_session'});
  await h.context.loadSettingsUi();
  assert.deepEqual(calls, []);
  assert.doesNotMatch(user.textContent, /old-account/);
  assert.equal(user.value, '7');
  assert.equal(summary.textContent, '');
});

test('a delayed settings snapshot cannot publish old permissions, boot settings or dependent lists', async () => {
  const h = createSettingsHarness({device_name:'New', iptv_enabled:false});
  const fetch = h.context.fetch;
  const published = [], permissions = [], dependent = [];
  h.win.RelayTvApi = {setBootSettings:s => published.push(s.device_name)};
  h.win.relaytvSeerr.updateStatus = status => permissions.push(status.writes_allowed);
  let release, started;
  const reading = new Promise(resolve => { started = resolve; });
  const slow = new Promise(resolve => { release = resolve; });
  let first = true;
  h.context.fetch = async (url, options) => {
    if (url === '/settings' && first) {
      first = false;
      return {ok:true, json:async () => { started(); return slow; }};
    }
    if (url === '/integrations/seerr/status') return {ok:true, json:async () => ({writes_allowed:false})};
    if (url === '/iptv/sources' || url === '/integrations/seerr/users') dependent.push(url);
    return fetch(url, options);
  };
  const old = h.context.loadSettingsUi();
  await reading;
  await h.context.loadSettingsUi();
  release({device_name:'Old', seerr_enabled:true, iptv_enabled:true});
  await old;
  assert.deepEqual(published, ['New']);
  assert.deepEqual(permissions, [false]);
  assert.deepEqual(dependent, []);
  assert.equal(h.el('setDeviceName').value, 'New');
});

test('late server list and token probe cannot replace newer settings results', async () => {
  const h = createSettingsHarness();
  let releaseServers, releaseProbe;
  h.context.fetch = () => new Promise(resolve => { releaseServers = resolve; });
  h.win.RelayTVClientAuth.probeStatus = () => new Promise(resolve => { releaseProbe = resolve; });
  const servers = h.context._refreshBrowseServersSettings();
  const probe = h.context._refreshApiTokenSettingsUi();
  h.context.fetch = async () => ({ok:true, json:async () => ({servers:[{name:'Current server'}]})});
  h.win.RelayTVClientAuth.probeStatus = async () => ({hasStored:false, authorized:false, tokenRequired:true});
  await h.context._refreshBrowseServersSettings();
  await h.context._refreshApiTokenSettingsUi();
  releaseServers({ok:true, json:async () => ({servers:[{name:'Stale server'}]})});
  releaseProbe({hasStored:true, authorized:true, tokenRequired:true});
  await Promise.all([servers, probe]);
  assert.match(h.el('setBrowseServerList').textContent, /Current server/);
  assert.ok(h.el('setApiTokenStatus').classList.contains('err'));
  assert.ok(h.el('setApiTokenClearBtn').classList.contains('hidden'));
});

test('closing Settings retires an in-flight request before it can grant old provider access', async () => {
  const h = createSettingsHarness();
  const fetch = h.context.fetch;
  let release;
  const published = [];
  h.win.relaytvSeerr.updateStatus = status => published.push(status);
  h.context.fetch = url => url === '/settings'
    ? new Promise(resolve => { release = resolve; }) : fetch(url);
  h.el('settingsBackdrop').classList.remove('hidden');
  const loading = h.context.loadSettingsUi();
  h.context.closeSettings({fromNav:true});
  release({ok:true, json:async () => ({device_name:'Gone'})});
  await loading;
  assert.deepEqual(published, []);
});

test('a provider status from the prior server cannot authorize or populate the new server', async () => {
  const h = createSettingsHarness({
    seerr_enabled:true, seerr_server_url:'https://new.example', seerr_request_mode:'shared_admin',
  });
  const fetch = h.context.fetch;
  let access, users;
  h.win.relaytvSeerr.updateStatus = status => { access = status; };
  h.context._seerrPopulateRequestUsers = (_el, body) => { users = body; };
  h.context.fetch = async (url, options) => {
    if (url === '/integrations/seerr/status') return {ok:true, json:async () => ({
      enabled:true, server_url:'https://old.example', request_mode:'shared_admin', writes_allowed:true,
    })};
    if (url === '/integrations/seerr/users') return {ok:true, json:async () => ({users:[{id:1}]})};
    return fetch(url, options);
  };
  await h.context.loadSettingsUi();
  assert.equal(access.enabled, true);
  assert.ok(!access.writes_allowed && !access.request_mode);
  assert.equal(users, null);
});

test('return from playlist manager refreshes only the source summary, newest visit wins', async () => {
  const h = createSettingsHarness();
  await h.context.loadSettingsUi();
  h.el('settingsBackdrop').classList.remove('hidden');
  const fetch = h.context.fetch;
  let release;
  h.context.fetch = (url, opts) => url === '/settings'
    ? new Promise(resolve => { release = resolve; }) : fetch(url, opts);
  const background = h.context.loadSettingsUi();
  h.el('setDeviceName').value = 'Draft room';
  const trigger = h.el('setIptvManageSourcesBtn');
  const reads = [];
  h.context.fetch = url => new Promise(resolve => {
    reads.push({url, finish:n => resolve({ok:true, json:async () => ({items:[{channel_count:n}]})})});
  });
  for (let i = 0; i < 2; i++) {
    h.context.suspendSettings(trigger);
    h.context.resumeSettings(trigger);
  }
  assert.deepEqual(reads.map(r => r.url), ['/iptv/sources', '/iptv/sources']);
  reads[1].finish(83);
  await new Promise(resolve => setImmediate(resolve));
  assert.match(h.el('setIptvSummary').textContent, /83 channels/);
  reads[0].finish(9);
  await new Promise(resolve => setImmediate(resolve));
  assert.match(h.el('setIptvSummary').textContent, /83 channels/);
  h.context.fetch = fetch;
  release({ok:true, json:async () => ({iptv_enabled:false})});
  await background;
  assert.match(h.el('setIptvSummary').textContent, /83 channels/);
  assert.equal(h.el('setDeviceName').value, 'Draft room');
});

function providerHarness(){
  const h = createSettingsHarness({
    jellyfin_enabled:false, plex_enabled:true, seerr_enabled:true, seerr_api_key_configured:true,
    seerr_server_url:'https://a.example', seerr_request_mode:'shared_admin', seerr_request_user_id:7,
  });
  h.context.AbortController = AbortController;
  for (const file of ['seerr.js', 'plex.js']) {
    vm.runInContext(fs.readFileSync(path.join(UI_DIR, file), 'utf8'), h.context, {filename:file});
  }
  const api = {
    '/integrations/seerr/status':{enabled:true, configured:true, server_url:'https://a.example', request_mode:'shared_admin', writes_allowed:true},
    '/integrations/plex/status':{enabled:true, linked:true, server_selected:true, account:{id:'a', username:'Alice'}, server:{machine_id:'old', name:'Old'}},
    '/integrations/seerr/users':{users:[{id:7, username:'Alice'}]},
    '/plex/servers':{servers:[{machine_id:'old', name:'Old'}]},
  };
  const fetch = h.context.fetch;
  const holds = new Map();
  h.context.fetch = async (url, options) => {
    const data = api[url] ? structuredClone(api[url]) : null;
    const res = data ? {ok:true, json:async () => data} : await fetch(url, options);
    if (holds.has(url)) {
      const hold = holds.get(url);
      holds.delete(url);
      const body = await res.json();
      hold.started();
      await hold.pending;
      return {ok:true, json:async () => body};
    }
    return res;
  };
  const hold = url => {
    const gate = {};
    gate.ready = new Promise(resolve => { gate.started = resolve; });
    gate.pending = new Promise(resolve => { gate.release = resolve; });
    holds.set(url, gate);
    return gate;
  };
  const revoke = () => {
    Object.assign(h.getServerSettings(), {seerr_enabled:false, plex_enabled:false, seerr_request_mode:'disabled'});
    Object.assign(api['/integrations/seerr/status'], {enabled:false, writes_allowed:false, request_mode:'disabled'});
    api['/integrations/plex/status'].enabled = false;
  };
  const access = () => [h.win.relaytvSeerr.status.enabled, h.win.relaytvPlex.status.enabled];
  const refresh = () => Promise.all([h.win.relaytvSeerr.refreshStatus(), h.win.relaytvPlex.refreshStatus()]);
  return {...h, api, hold, revoke, access, refresh};
}

for (const [first, second] of [['refresh','refresh'], ['refresh','settings'], ['settings','refresh']]) {
  test('revocation wins across delayed provider reads from ' + first + ' then ' + second, async () => {
    const h = providerHarness();
    const read = {refresh:h.refresh, settings:h.context.loadSettingsUi};
    const gates = ['/integrations/plex/status', '/integrations/seerr/status'].map(h.hold);
    const old = read[first]();
    await Promise.all(gates.map(g => g.ready));
    h.revoke();
    await read[second]();
    assert.deepEqual(h.access(), [false,false]);
    gates.forEach(g => g.release());
    await old;
    assert.deepEqual(h.access(), [false,false]);
  });
}

test('Settings applies revocations before a slow unrelated read without losing a draft or cookies file', async () => {
  const h = providerHarness();
  await h.context.loadSettingsUi();
  assert.deepEqual(h.access(), [true,true]);
  h.el('setYtCookiesFile').value = 'local.txt';
  const gate = h.hold('/devices');
  h.revoke();
  const load = h.context.loadSettingsUi({preserveDirty:true});
  await gate.ready;
  h.el('setDeviceName').value = 'Local edit';
  h.el('settingsBackdrop').dispatchEvent('input', {target:h.el('setDeviceName')});
  await new Promise(resolve => setImmediate(resolve));
  assert.deepEqual(h.access(), [false,false]);
  gate.release();
  await load;
  assert.equal(h.el('setYtCookiesFile').value, 'local.txt');
  assert.equal(h.el('setDeviceName').value, 'Local edit');
  assert.equal(h.el('setSeerrRequestMode').value, 'disabled');
  assert.equal(h.context.__settingsDirty, true);
});

test('Save and scoped Apply omit unchanged provider grants even before a wake read returns', async () => {
  const h = providerHarness();
  await h.context.loadSettingsUi();
  h.revoke();
  h.el('setSeerrServerUrl').value = 'https://b.example';
  await h.el('setSeerrApplyBtn').onclick();
  assert.equal(h.posts[0].seerr_server_url, 'https://b.example');
  assert.ok(!Object.hasOwn(h.posts[0], 'seerr_request_mode'));
  h.el('setDeviceName').value = 'New name';
  await h.el('settingsSaveBtn').onclick();
  assert.equal(h.posts[1].device_name, 'New name');
  assert.deepEqual(Object.keys(h.posts[1]).filter(k => /^(plex|seerr|jellyfin|iptv)_/.test(k)), []);
  assert.equal(h.getServerSettings().seerr_request_mode, 'disabled');
  assert.equal(h.getServerSettings().plex_enabled, false);
});

test('Apply resets only submitted values and preserves a later change back to the old baseline', async () => {
  const h = providerHarness();
  await h.context.loadSettingsUi();
  const gate = h.hold('/integrations/seerr/status');
  h.el('setSeerrRequestMode').value = 'disabled';
  const apply = h.el('setSeerrApplyBtn').onclick();
  await gate.ready;
  assert.equal(h.posts[0].seerr_request_mode, 'disabled');
  h.el('setSeerrRequestMode').value = 'shared_admin';
  h.el('setSeerrApiKey').value = 'new-draft';
  h.el('setDeviceName').value = 'Local';
  gate.release();
  await apply;
  assert.equal(h.el('setSeerrRequestMode').value, 'shared_admin');
  assert.equal(h.el('setSeerrApiKey').value, 'new-draft');
  assert.equal(h.el('setDeviceName').value, 'Local');
  assert.equal(h.context.__settingsBaseline.setSeerrRequestMode, 'disabled');
  assert.ok(h.context.__settingsDirty);
});

test('a server change during a user lookup cannot mix the URL and users of different servers', async () => {
  const h = providerHarness();
  const gate = h.hold('/settings');
  const load = h.context.loadSettingsUi();
  await gate.ready;
  h.getServerSettings().seerr_server_url = 'https://b.example';
  h.api['/integrations/seerr/status'].server_url = 'https://b.example';
  h.api['/integrations/seerr/users'].users[0].username = 'Bob';
  gate.release();
  await load;
  assert.equal(h.el('setSeerrServerUrl').value, 'https://b.example');
  assert.match(h.el('setSeerrRequestUser').textContent, /Bob/);
  assert.equal(h.win.relaytvSeerr.status.server_url, 'https://b.example');
});

test('a Plex account change during server discovery cannot mix the account and server list', async () => {
  const h = providerHarness();
  const gate = h.hold('/integrations/plex/status');
  const load = h.context.loadSettingsUi();
  await gate.ready;
  const status = h.api['/integrations/plex/status'];
  status.account = {id:'b', username:'Bob'};
  status.server = {machine_id:'new', name:'New server'};
  h.api['/plex/servers'].servers = [status.server];
  gate.release();
  await load;
  assert.match(h.el('setPlexAccountStatus').textContent, /Bob/);
  assert.match(h.el('setPlexServer').textContent, /New server/);
  assert.equal(h.el('setPlexServer').value, 'new');
});

test('an in-flight probe list survives the IPTV manager suspending Settings', async () => {
  const h = providerHarness();
  h.api['/browse/servers'] = {servers:[{name:'Retired'}]};
  await h.context.loadSettingsUi();
  await new Promise(resolve => setImmediate(resolve));
  const list = h.el('setBrowseServerList');
  assert.match(list.textContent, /Retired/);
  h.el('settingsBackdrop').classList.remove('hidden');
  h.api['/browse/servers'].servers = [{name:'New server'}];
  const gate = h.hold('/browse/servers');
  const probe = h.el('setBrowseProbeBtn').onclick();
  await gate.ready;
  const trigger = h.el('setIptvManageSourcesBtn');
  h.context.suspendSettings(trigger);
  gate.release();
  await probe;
  h.context.resumeSettings(trigger);
  assert.match(list.textContent, /New server/);
  assert.doesNotMatch(list.textContent, /Retired/);
});

test('rotating a Jellyfin key retains personal login instead of implicitly granting shared casting', async () => {
  const h = createSettingsHarness({jellyfin_enabled:true, jellyfin_server_url:'https://jf.example',
    jellyfin_username:'Viewer', jellyfin_password_configured:true, jellyfin_auth_mode:'user_login'});
  await h.context.loadSettingsUi();
  h.el('setJfApiKey').value = 'replacement';
  await h.el('setJfApplyBtn').onclick();
  assert.equal(h.posts[0].jellyfin_auth_mode, 'user_login');
  assert.equal(h.posts[0].jellyfin_api_key, 'replacement');
});

test('cookie upload completion leaves a newer file selection intact', async () => {
  const h = createSettingsHarness();
  await h.context.loadSettingsUi();
  const file = h.el('setYtCookiesFile');
  let release;
  file.files = [{name:'first.txt', text:() => new Promise(resolve => { release = resolve; })}];
  const uploaded = h.el('setYtCookiesUploadBtn').onclick();
  assert.equal(typeof release, 'function');
  file.files = [{name:'second.txt'}];
  file.value = 'second.txt';
  release('sample');
  await uploaded;
  assert.equal(file.value, 'second.txt');
});

test('a locale repaint cannot retire a pending revocation', async () => {
  const h = providerHarness();
  await h.refresh();
  h.revoke();
  const gates = ['/integrations/plex/status','/integrations/seerr/status'].map(h.hold);
  const refresh = h.refresh();
  await Promise.all(gates.map(g => g.ready));
  h.context._plexRerenderOnLocaleChange();
  h.context._seerrRerenderOnLocaleChange();
  gates.forEach(g => g.release());
  await refresh;
  assert.deepEqual(h.access(), [false,false]);
});

test('a denied settings refresh still checks the current browser credential without clearing edits', async () => {
  const h = createSettingsHarness();
  await h.context.loadSettingsUi();
  h.el('setDeviceName').value = 'Draft';
  h.win.RelayTVClientAuth.probeStatus = async () => ({hasStored:true, authorized:false, tokenRequired:true});
  h.context.fetch = async () => ({ok:false, status:401});
  await h.context.loadSettingsUi({preserveDirty:true});
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(h.el('setDeviceName').value, 'Draft');
  assert.ok(h.el('setApiTokenStatus').classList.contains('err'));
});

for (const action of ['close', 'suspend']) {
  test('provider revocations survive Settings ' + action + ' and supersede a pending wake', async () => {
    const h = providerHarness();
    await h.context.loadSettingsUi();
    assert.deepEqual(h.access(), [true, true]);
    const holdStatus = () => ['/integrations/plex/status','/integrations/seerr/status'].map(h.hold);
    const wakeGates = holdStatus();
    const wake = h.refresh();
    await Promise.all(wakeGates.map(g => g.ready));
    h.revoke();
    const devices = h.hold('/devices');
    const settingsGates = holdStatus();
    h.el('settingsBackdrop').classList.remove('hidden');
    const load = h.context.loadSettingsUi();
    await Promise.all([devices.ready, ...settingsGates.map(g => g.ready)]);
    if (action === 'close') h.context.closeSettings({fromNav:true});
    else h.context.suspendSettings(h.el('setIptvManageSourcesBtn'));
    h.el('setDeviceName').value = 'Untouched';
    settingsGates.forEach(g => g.release());
    await new Promise(resolve => setImmediate(resolve));
    assert.deepEqual(h.access(), [false, false]);
    devices.release();
    await load;
    wakeGates.forEach(g => g.release());
    await wake;
    assert.deepEqual(h.access(), [false, false]);
    assert.equal(h.el('setDeviceName').value, 'Untouched');
  });
}

test('closing Settings during Plex server discovery preserves readiness', async () => {
  const h = providerHarness();
  await h.context.loadSettingsUi();
  assert.equal(vm.runInContext('__plexReady', h.context), true);
  const list = h.hold('/plex/servers');
  const load = h.context.loadSettingsUi();
  await list.ready;
  h.context.closeSettings({fromNav:true});
  list.release();
  await load;
  assert.equal(vm.runInContext('__plexReady', h.context), true);
  assert.equal(h.win.relaytvPlex.status.server.machine_id, 'old');
});

test('Plex revocation from the list verification read still applies after Settings closes', async () => {
  const h = providerHarness();
  await h.context.loadSettingsUi();
  const list = h.hold('/plex/servers');
  const load = h.context.loadSettingsUi();
  await list.ready;
  h.api['/integrations/plex/status'].linked = false;
  const verify = h.hold('/integrations/plex/status');
  list.release();
  await verify.ready;
  h.context.closeSettings({fromNav:true});
  verify.release();
  await load;
  assert.equal(h.win.relaytvPlex.status.linked, false);
});

const savedLogin = {
  jellyfin_enabled:true, jellyfin_server_url:'https://old.example', jellyfin_auth_mode:'user_login',
  jellyfin_username:'viewer', jellyfin_user_id:'viewer-id', jellyfin_password_configured:true,
};

for (const button of ['settingsSaveBtn','setJfApplyBtn']) {
  test(button + ' includes the visible Jellyfin identity on a server repoint', async () => {
    const h = createSettingsHarness(savedLogin);
    await h.context.loadSettingsUi();
    h.el('setJfServerUrl').value = 'https://new.example';
    h.el('setJfPassword').value = 'new-password';
    await h.el(button).onclick();
    const [patch] = h.posts;
    assert.equal(patch.jellyfin_server_url, 'https://new.example');
    assert.equal(patch.jellyfin_password, 'new-password');
    assert.equal(patch.jellyfin_username, 'viewer');
    assert.equal(patch.jellyfin_user_id, 'viewer-id');
    assert.equal(patch.jellyfin_auth_mode, 'user_login');
    assert.ok(!Object.hasOwn(patch, 'jellyfin_api_key'));
  });
}

for (const button of ['settingsSaveBtn','setSeerrApplyBtn']) {
  test(button + ' enables Seerr with the displayed URL without restoring request privileges', async () => {
    const h = createSettingsHarness({
      jellyfin_enabled:false, seerr_enabled:false, seerr_server_url:'https://seerr.example',
      seerr_request_mode:'shared_admin', seerr_api_key_configured:true,
    });
    await h.context.loadSettingsUi();
    Object.assign(h.getServerSettings(), {seerr_server_url:'', seerr_request_mode:'disabled'});
    h.el('setSeerrEnabled').checked = true;
    await h.el(button).onclick();
    const [patch] = h.posts;
    assert.equal(patch.seerr_enabled, true);
    assert.equal(patch.seerr_server_url, 'https://seerr.example');
    assert.ok(!Object.hasOwn(patch, 'seerr_request_mode'));
    assert.equal(h.getServerSettings().seerr_request_mode, 'disabled');
  });
}

test('explicit Jellyfin Apply reconnects with saved credentials even without field edits', async () => {
  const h = createSettingsHarness(savedLogin);
  await h.context.loadSettingsUi();
  await h.el('setJfApplyBtn').onclick();
  const [patch] = h.posts;
  assert.equal(patch.apply_now, true);
  assert.equal(patch.jellyfin_enabled, true);
  assert.equal(patch.jellyfin_playback_mode, 'auto');
  assert.equal(patch.jellyfin_username, 'viewer');
  assert.ok(!Object.hasOwn(patch, 'jellyfin_password'));
  assert.ok(!Object.hasOwn(patch, 'jellyfin_api_key'));
  assert.ok(Object.keys(patch).every(k => k === 'apply_now' || k.startsWith('jellyfin_')));
});

test('explicit Plex Apply re-applies playback settings even without field edits', async () => {
  const h = createSettingsHarness({plex_enabled:true, plex_playback_mode:'direct', plex_max_bitrate:8000});
  await h.context.loadSettingsUi();
  await h.el('setPlexApplyBtn').onclick();
  assert.deepEqual(h.posts, [{plex_enabled:true, plex_playback_mode:'direct', plex_max_bitrate:8000, apply_now:true}]);
});

for (const field of ['setJfServerUrl', 'setJfPassword', 'setJfApiKey', 'setJfEnabled']) {
  test('full Save keeps the login together when only ' + field + ' changes', async () => {
    const h = createSettingsHarness({...savedLogin, jellyfin_enabled:field !== 'setJfEnabled'});
    await h.context.loadSettingsUi();
    if (field === 'setJfEnabled') h.el(field).checked = true;
    else h.el(field).value = field === 'setJfServerUrl' ? 'https://new.example' : 'replacement';
    await h.el('settingsSaveBtn').onclick();
    const [patch] = h.posts;
    assert.equal(patch.jellyfin_server_url, field === 'setJfServerUrl' ? 'https://new.example' : savedLogin.jellyfin_server_url);
    assert.equal(patch.jellyfin_username, 'viewer');
    assert.equal(patch.jellyfin_user_id, 'viewer-id');
    assert.equal(patch.jellyfin_auth_mode, 'user_login');
    assert.ok(!Object.hasOwn(patch, 'jellyfin_cast_watch_attribution'));
  });
}

test('rotating the Seerr key includes the displayed server without replaying grants', async () => {
  const h = providerHarness();
  await h.context.loadSettingsUi();
  h.el('setSeerrApiKey').value = 'replacement';
  await h.el('settingsSaveBtn').onclick();
  const [patch] = h.posts;
  assert.equal(patch.seerr_server_url, 'https://a.example');
  assert.equal(patch.seerr_api_key, 'replacement');
  assert.ok(!Object.hasOwn(patch, 'seerr_request_mode'));
  assert.ok(!Object.hasOwn(patch, 'seerr_enabled'));
});

test('a cancelled Settings read tolerates missing provider scripts', async () => {
  const h = createSettingsHarness();
  delete h.win.relaytvPlex;
  delete h.win.relaytvSeerr;
  h.el('settingsBackdrop').classList.remove('hidden');
  const load = h.context.loadSettingsUi();
  h.context.closeSettings({fromNav:true});
  await load;
});
