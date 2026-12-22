'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const UI_DIR = path.join(__dirname, '../../app/relaytv_app/static/ui');
const LOCALES_DIR = path.join(__dirname, '../../app/relaytv_app/static/locales');
const APP_JS = fs.readFileSync(path.join(UI_DIR, 'app.js'), 'utf8');
const I18N_MODULE = require(path.join(UI_DIR, 'i18n.js'));
const IIFE_SLICE = APP_JS.slice(0, APP_JS.indexOf('})();') + 5);
const SETTINGS_START = APP_JS.indexOf('function openSettings()');
const SETTINGS_SLICE = APP_JS.slice(SETTINGS_START, APP_JS.indexOf('// Consume the', SETTINGS_START));

async function renderDiag(runtimeCaps, {capsOk = true, locale = null} = {}) {
  let innerHtmlWrites = 0;
  const fetchedUrls = [];
  const makeNode = (tag, id = '') => {
    const classes = new Set();
    const attrs = new Map();
    const children = [];
    let textVal = '';
    let clsVal = '';
    const el = {
      tagName: String(tag || 'div').toUpperCase(),
      id,
      value: '',
      checked: false,
      disabled: false,
      children,
      get className() { return clsVal; },
      set className(v) {
        clsVal = String(v ?? '');
        classes.clear();
        clsVal.split(/\s+/).filter(Boolean).forEach((c) => classes.add(c));
      },
      classList: {
        add: (...n) => n.forEach((x) => classes.add(x)),
        remove: (...n) => n.forEach((x) => classes.delete(x)),
        contains: (x) => classes.has(x),
        toggle: (x, on) => ((on === undefined ? !classes.has(x) : Boolean(on)) ? (classes.add(x), true) : (classes.delete(x), false)),
      },
      setAttribute: (k, v) => attrs.set(k, String(v)),
      getAttribute: (k) => (attrs.has(k) ? attrs.get(k) : null),
      addEventListener() {},
      dispatchEvent() {},
      appendChild: (c) => (children.push(c), c),
      replaceChildren: (...next) => { children.length = 0; children.push(...next); },
      querySelector: () => null,
      querySelectorAll: () => [],
      get textContent() { return children.length ? children.map((c) => c.textContent).join(' ') : textVal; },
      set textContent(v) { children.length = 0; textVal = String(v ?? ''); },
      get innerHTML() { return ''; },
      set innerHTML(_v) { innerHtmlWrites += 1; throw new Error('innerHTML forbidden'); },
    };
    return el;
  };

  const els = new Map(['setHardwareDiag', 'settingsSaveBtn', 'settingsApplyStayBtn', 'settingsErrorBanner', 'settingsErrorText', 'settingsDirtyStatus', 'settingsCancelBtn', 'settingsBackdrop'].map((id) => [id, makeNode('div', id)]));
  let translator = null;
  if (locale) {
    const messages = JSON.parse(fs.readFileSync(path.join(LOCALES_DIR, `${locale}.json`), 'utf8'));
    const fallback = JSON.parse(fs.readFileSync(path.join(LOCALES_DIR, 'en.json'), 'utf8'));
    const api = I18N_MODULE.createI18n({bootstrap: {locale, messages, fallback_messages: fallback}});
    translator = (k, v) => api.t(k, v);
  }
  const win = {location: {origin: 'http://relaytv.local', pathname: '/ui', search: ''}, t: translator, RelayTVI18n: translator ? {t: translator} : null, addEventListener() {}, setTimeout, clearTimeout, setInterval, clearInterval};
  const ctx = vm.createContext({
    window: win,
    document: {getElementById: (id) => els.get(id) || null, querySelector: () => null, querySelectorAll: () => [], createElement: (t) => makeNode(t)},
    console, URL, URLSearchParams, setTimeout, clearTimeout, setInterval, clearInterval,
    fetch: async (url) => {
      const u = String(url);
      fetchedUrls.push(u);
      if (u === '/settings') return {ok: true, status: 200, json: async () => ({device_name: 'TV', weather: {}, uploads: {}})};
      if (u === '/devices') return {ok: true, status: 200, json: async () => ({drm_connectors: [{name: 'HDMI-A-1', status: 'connected'}]})};
      if (u === '/runtime/capabilities') return capsOk ? {ok: true, status: 200, json: async () => runtimeCaps} : {ok: false, status: 500, json: async () => ({})};
      return {ok: true, status: 200, json: async () => ({})};
    },
  });
  win.fetch = ctx.fetch;
  vm.runInContext(IIFE_SLICE, ctx);
  ctx.fetch = win.fetch;
  vm.runInContext(SETTINGS_SLICE, ctx);
  await ctx.loadSettingsUi();

  const diag = els.get('setHardwareDiag');
  const row = (field) => diag.children.find((r) => r.getAttribute('data-diag-field') === field) || null;
  const chips = () => (row('verified-codecs')?.children[1]?.children[0]?.children) || [];
  return {diag, row, chips, fetchedUrls, innerHtmlWrites};
}

test('verified VA-API and partial NVDEC render backend, strict boolean codec chips, and add no API calls', async () => {
  const ok = await renderDiag({
    visual_runtime_mode: 'qt_shell', display_cap_height: 2160, decode_profile: 'intel_amd64_vaapi', gpu_vendor: 'intel', hwdec_current: 'vaapi',
    video_profile: {hardware_decode: {backend: 'vaapi', status: 'verified', codecs: {h264: true, hevc: true, hevc10: true, vp9: true, av1: true}, cached: true}},
  });
  assert.equal(ok.innerHtmlWrites, 0);
  assert.equal(ok.diag.children.length, 6);
  assert.deepEqual(ok.fetchedUrls.filter((u) => /runtime|hardware|codec/.test(u)), ['/runtime/capabilities']);
  assert.equal(ok.row('hardware-decode').children[1].textContent, 'VA-API · Verified');
  assert.deepEqual(ok.chips().map((c) => [c.getAttribute('data-codec'), c.getAttribute('data-state'), c.getAttribute('dir'), c.textContent]), [
    ['h264', 'supported', 'ltr', '✓ H.264'],
    ['hevc', 'supported', 'ltr', '✓ HEVC'],
    ['hevc10', 'supported', 'ltr', '✓ HEVC 10-bit'],
    ['vp9', 'supported', 'ltr', '✓ VP9'],
    ['av1', 'supported', 'ltr', '✓ AV1'],
  ]);
  assert.equal(ok.row('active-decoder').children[1].textContent, 'Hardware (VA-API)');

  // Partial codecs with null and truthy non-boolean values must never be coerced to supported
  const partial = await renderDiag({
    decode_profile: 'nvidia_cuda', hwdec_current: 'nvdec',
    video_profile: {hardware_decode: {backend: 'nvdec', status: 'partial', codecs: {h264: true, hevc: false, vp9: null, av1: 'yes'}, cached: false}},
  });
  assert.equal(partial.row('hardware-decode').children[1].textContent, 'NVDEC · Partial');
  assert.deepEqual(partial.chips().map((c) => [c.getAttribute('data-codec'), c.getAttribute('data-state')]), [
    ['h264', 'supported'], ['hevc', 'unsupported'], ['hevc10', 'untested'], ['vp9', 'untested'], ['av1', 'untested'],
  ]);
  assert.equal(partial.row('active-decoder').children[1].textContent, 'Hardware (NVDEC)');
});

test('manual override (disabled), unavailable, failed, pending, and null payloads avoid misleading software claims', async () => {
  // Explicit decoder override (e.g. RELAYTV_MPV_HWDEC=nvdec) bypasses probe -> status=disabled with live HW decode!
  const manual = await renderDiag({
    decode_profile: 'nvidia_cuda', hwdec_current: 'nvdec',
    video_profile: {hardware_decode: {backend: '', status: 'disabled', codecs: {h264: true}, cached: false}},
  });
  assert.equal(manual.row('hardware-decode').children[1].textContent, 'Manual');
  assert.equal(manual.chips().length, 0);
  assert.equal(manual.row('verified-codecs').children[1].textContent, 'Manual configuration');
  assert.doesNotMatch(manual.diag.textContent, /software/i);
  assert.equal(manual.row('active-decoder').getAttribute('data-decoder-state'), 'hardware');
  assert.equal(manual.row('active-decoder').children[1].textContent, 'Hardware (NVDEC)');

  const unavail = await renderDiag({
    decode_profile: 'arm_safe', hwdec_current: '',
    video_profile: {hardware_decode: {backend: '', status: 'unavailable', codecs: {}, cached: false}},
  });
  assert.equal(unavail.row('hardware-decode').children[1].textContent, 'Unavailable');
  assert.equal(unavail.row('verified-codecs').children[1].textContent, 'Codec probe unavailable');
  assert.doesNotMatch(unavail.diag.textContent, /software/i);

  const failed = await renderDiag({
    decode_profile: 'vaapi_generic', hwdec_current: '',
    video_profile: {hardware_decode: {backend: 'vaapi', status: 'failed', codecs: {}, cached: false}},
  });
  assert.equal(failed.row('hardware-decode').children[1].textContent, 'VA-API · Failed');
  assert.equal(failed.row('verified-codecs').children[1].textContent, 'Probe failed');
  assert.doesNotMatch(failed.diag.textContent, /software/i);

  const pending = await renderDiag({video_profile: {hardware_decode: {backend: 'vaapi', status: 'pending', codecs: {}, cached: false}}});
  assert.equal(pending.row('hardware-decode').children[1].textContent, 'VA-API · Pending');
  assert.equal(pending.row('verified-codecs').children[1].textContent, 'Verification pending…');

  const malformed = await renderDiag({hwdec_current: null, video_profile: {hardware_decode: {backend: null, status: null, codecs: null}}});
  assert.equal(malformed.row('hardware-decode').children[1].textContent, 'Unknown');
  assert.equal(malformed.row('verified-codecs').children[1].textContent, 'Not reported');
  assert.equal(malformed.row('active-decoder').children[1].textContent, 'Idle');

  const down = await renderDiag(null, {capsOk: false});
  assert.equal(down.diag.textContent, 'Status unavailable.');
});

test('distinguishes active hardware, software on external_mpv/mpv_process despite idle Qt dashboard, and idle qt_shell', async () => {
  const qtIdle = await renderDiag({
    player_runtime_engine: 'qt_shell', hwdec_current: 'no',
    native_qt_mpv_runtime_playback_active: false, native_qt_mpv_runtime_stream_loaded: false, native_qt_mpv_runtime_playback_started: false,
  });
  assert.equal(qtIdle.row('active-decoder').getAttribute('data-decoder-state'), 'idle');
  assert.equal(qtIdle.row('active-decoder').children[1].textContent, 'Idle');

  for (const engine of ['qt_external_mpv', 'mpv_process']) {
    const extSw = await renderDiag({
      player_runtime_engine: engine, hwdec_current: 'no',
      native_qt_mpv_runtime_playback_active: false, native_qt_mpv_runtime_stream_loaded: false, native_qt_mpv_runtime_playback_started: false,
    });
    assert.equal(extSw.row('active-decoder').getAttribute('data-decoder-state'), 'software', engine);
    assert.equal(extSw.row('active-decoder').children[1].textContent, 'Software', engine);
  }

  const override = await renderDiag({hwdec_current: 'drm-copy'});
  assert.equal(override.row('active-decoder').getAttribute('data-decoder-state'), 'hardware');
  assert.equal(override.row('active-decoder').children[1].textContent, 'Hardware (drm-copy)');
});

test('preserves Pi 4 (#227) and older server fallbacks, and localizes across all catalogs including RTL', async () => {
  const piOk = await renderDiag({
    decode_profile: 'arm_safe', hwdec_current: 'drm-copy',
    video_profile: {decode_profile: 'arm_safe', pi_generation: 4, pi_hevc_verified: true, v4l2_decoders: ['rpi-hevc-dec']},
  });
  assert.equal(piOk.row('hardware-decode').children[1].textContent, 'DRM · Partial');
  assert.deepEqual(piOk.chips().map((c) => [c.getAttribute('data-codec'), c.getAttribute('data-state')]), [
    ['h264', 'untested'], ['hevc', 'supported'], ['hevc10', 'supported'], ['vp9', 'untested'], ['av1', 'untested'],
  ]);

  const piNo = await renderDiag({
    decode_profile: 'arm_safe', av1_hwdec: false,
    video_profile: {decode_profile: 'arm_safe', pi_generation: 4, pi_hevc_verified: false, v4l2_decoders: ['rpi-hevc-dec']},
  });
  assert.equal(piNo.row('hardware-decode').children[1].textContent, 'DRM · Not verified');
  assert.equal(piNo.chips().length, 0);

  const legacy = await renderDiag({decode_profile: 'intel_amd64_vaapi', av1_hwdec: true, hwdec_current: 'vaapi'});
  assert.equal(legacy.row('hardware-decode').children[1].textContent, 'VA-API · Not verified');
  assert.equal(legacy.row('verified-codecs').children[1].textContent, 'Not verified · AV1 hwdec: Yes');

  const manifest = JSON.parse(fs.readFileSync(path.join(LOCALES_DIR, 'manifest.json'), 'utf8'));
  const keys = ['settings.diag_active_decoder', 'settings.diag_codecs_manual', 'settings.diag_hw_status_manual', 'settings.diag_codecs_failed', 'settings.diag_codec_unsupported', 'settings.diag_verified_codecs'];
  for (const {code} of manifest.locales) {
    const cat = JSON.parse(fs.readFileSync(path.join(LOCALES_DIR, `${code}.json`), 'utf8'));
    for (const k of keys) assert.ok(typeof cat[k] === 'string' && cat[k].trim(), `${code}:${k}`);
  }

  const de = await renderDiag({hwdec_current: 'vaapi', video_profile: {hardware_decode: {backend: 'vaapi', status: 'disabled', codecs: {}}}}, {locale: 'de'});
  assert.equal(de.row('hardware-decode').children[1].textContent, 'VA-API · Manuell');
  assert.equal(de.row('verified-codecs').children[1].textContent, 'Manuelle Konfiguration');

  const ar = await renderDiag({hwdec_current: 'no', player_runtime_engine: 'qt_external_mpv', video_profile: {hardware_decode: {backend: 'vaapi', status: 'partial', codecs: {h264: true, av1: false}}}}, {locale: 'ar'});
  assert.equal(ar.row('hardware-decode').children[1].textContent, 'VA-API · جزئي');
  assert.equal(ar.row('active-decoder').children[1].textContent, 'برمجي');
  assert.ok(ar.chips().every((c) => c.getAttribute('dir') === 'ltr'));
});
