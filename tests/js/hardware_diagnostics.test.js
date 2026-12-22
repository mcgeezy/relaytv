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

function createHardwareDiagHarness({
  runtimeCaps = null,
  capsOk = true,
  drmConnectors = [{name: 'HDMI-A-1', status: 'connected'}],
  locale = null,
} = {}) {
  let innerHtmlWrites = 0;
  const fetchedUrls = [];

  function makeNode(tag, id = '', initialClasses = []) {
    const classes = new Set(initialClasses);
    const attributes = new Map();
    const children = [];
    let textVal = '';
    let classNameVal = initialClasses.join(' ');

    const el = {
      tagName: String(tag || 'div').toUpperCase(),
      id,
      value: '',
      checked: false,
      disabled: false,
      children,
      parentElement: null,
      get className() {
        return classNameVal;
      },
      set className(v) {
        classNameVal = String(v ?? '');
        classes.clear();
        classNameVal.split(/\s+/).filter(Boolean).forEach((c) => classes.add(c));
      },
      classList: {
        add: (...names) => names.forEach((n) => classes.add(n)),
        remove: (...names) => names.forEach((n) => classes.delete(n)),
        contains: (name) => classes.has(name),
        toggle: (name, on) => {
          const next = on === undefined ? !classes.has(name) : Boolean(on);
          if (next) classes.add(name);
          else classes.delete(name);
          return next;
        },
      },
      setAttribute: (name, val) => {
        attributes.set(name, String(val));
      },
      getAttribute: (name) => (attributes.has(name) ? attributes.get(name) : null),
      hasAttribute: (name) => attributes.has(name),
      addEventListener() {},
      dispatchEvent() {},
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
      querySelector: () => null,
      querySelectorAll: () => [],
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
      set innerHTML(_v) {
        innerHtmlWrites += 1;
        throw new Error('innerHTML must not be used for hardware diagnostics');
      },
    };
    return el;
  }

  const elements = new Map();
  for (const id of [
    'setHardwareDiagWrap',
    'setHardwareDiag',
    'settingsSaveBtn',
    'settingsApplyStayBtn',
    'settingsErrorBanner',
    'settingsErrorText',
    'settingsDirtyStatus',
    'settingsCancelBtn',
    'settingsBackdrop',
  ]) {
    elements.set(id, makeNode('div', id));
  }

  const doc = {
    activeElement: null,
    getElementById: (id) => elements.get(id) || null,
    querySelector: () => null,
    querySelectorAll: () => [],
    createElement: (tag) => makeNode(tag),
  };

  let translator = null;
  if (locale) {
    const messages = JSON.parse(fs.readFileSync(path.join(LOCALES_DIR, `${locale}.json`), 'utf8'));
    const fallbackMessages = JSON.parse(fs.readFileSync(path.join(LOCALES_DIR, 'en.json'), 'utf8'));
    const i18nApi = I18N_MODULE.createI18n({
      bootstrap: {locale, messages, fallback_messages: fallbackMessages},
    });
    translator = (key, vars) => i18nApi.t(key, vars);
  }

  const win = {
    location: {origin: 'http://relaytv.local', pathname: '/ui', search: ''},
    t: translator,
    RelayTVI18n: translator ? {t: translator} : null,
    addEventListener() {},
    setTimeout,
    clearTimeout,
    setInterval,
    clearInterval,
  };

  const context = vm.createContext({
    window: win,
    document: doc,
    console,
    URL,
    URLSearchParams,
    setTimeout,
    clearTimeout,
    setInterval,
    clearInterval,
    fetch: async (url) => {
      const u = String(url);
      fetchedUrls.push(u);
      if (u === '/settings') {
        return {
          ok: true,
          status: 200,
          json: async () => ({
            device_name: 'Living Room TV',
            audio_device: '',
            quality_mode: 'auto_profile',
            quality_cap: '',
            audio_lang: 'en',
            sub_lang: '',
            idle_dashboard_enabled: true,
            idle_notifications_enabled: true,
            idle_qr_enabled: true,
            idle_qr_size: 168,
            weather: {forecast_days: 7, location_name: 'New York, NY', latitude: 40.71, longitude: -74.0},
            uploads: {max_size_gb: 5, retention_hours: 24},
          }),
        };
      }
      if (u === '/devices') {
        return {ok: true, status: 200, json: async () => ({audio_devices: [], drm_connectors: drmConnectors})};
      }
      if (u === '/runtime/capabilities') {
        if (!capsOk) return {ok: false, status: 500, json: async () => ({detail: 'err'})};
        return {ok: true, status: 200, json: async () => runtimeCaps};
      }
      return {ok: true, status: 200, json: async () => ({})};
    },
  });
  win.fetch = context.fetch;

  const iifeEnd = APP_JS.indexOf('})();') + 5;
  vm.runInContext(APP_JS.slice(0, iifeEnd), context);
  context.fetch = win.fetch;

  const settingsSliceStart = APP_JS.indexOf('function openSettings()');
  const settingsSliceEnd = APP_JS.indexOf('// Consume the', settingsSliceStart);
  vm.runInContext(APP_JS.slice(settingsSliceStart, settingsSliceEnd), context);

  function rowByField(fieldName) {
    return elements.get('setHardwareDiag').children.find((r) => r.getAttribute('data-diag-field') === fieldName) || null;
  }

  function codecChips() {
    const row = rowByField('verified-codecs');
    if (!row || !row.children[1] || !row.children[1].children[0]) return [];
    return row.children[1].children[0].children || [];
  }

  return {
    context,
    diagEl: elements.get('setHardwareDiag'),
    fetchedUrls,
    rowByField,
    codecChips,
    get innerHtmlWrites() {
      return innerHtmlWrites;
    },
  };
}

test('renders verified VA-API backend, all 5 codec chips, live hardware decoder, and adds no new API calls', async () => {
  const h = createHardwareDiagHarness({
    runtimeCaps: {
      visual_runtime_mode: 'qt_shell',
      display_cap_height: 2160,
      decode_profile: 'intel_amd64_vaapi',
      gpu_vendor: 'intel',
      hwdec_current: 'vaapi',
      av1_hwdec: true,
      video_profile: {
        decode_profile: 'intel_amd64_vaapi',
        gpu_vendor: 'intel',
        hardware_decode: {
          backend: 'vaapi',
          status: 'verified',
          codecs: {h264: true, hevc: true, hevc10: true, vp9: true, av1: true},
          cached: true,
        },
      },
    },
  });

  await h.context.loadSettingsUi();

  assert.equal(h.innerHtmlWrites, 0);
  assert.equal(h.diagEl.children.length, 6);
  assert.deepEqual(
    h.fetchedUrls.filter((u) => u.includes('runtime') || u.includes('hardware') || u.includes('codec')),
    ['/runtime/capabilities'],
  );

  const hwRow = h.rowByField('hardware-decode');
  assert.ok(hwRow);
  assert.equal(hwRow.getAttribute('data-hw-status'), 'verified');
  assert.equal(hwRow.children[1].textContent, 'VA-API · Verified');
  assert.equal(hwRow.children[1].classList.contains('is-ok'), true);

  const chips = h.codecChips();
  assert.equal(chips.length, 5);
  assert.deepEqual(
    chips.map((c) => ({
      codec: c.getAttribute('data-codec'),
      state: c.getAttribute('data-state'),
      dir: c.getAttribute('dir'),
      text: c.textContent,
    })),
    [
      {codec: 'h264', state: 'supported', dir: 'ltr', text: '✓ H.264'},
      {codec: 'hevc', state: 'supported', dir: 'ltr', text: '✓ HEVC'},
      {codec: 'hevc10', state: 'supported', dir: 'ltr', text: '✓ HEVC 10-bit'},
      {codec: 'vp9', state: 'supported', dir: 'ltr', text: '✓ VP9'},
      {codec: 'av1', state: 'supported', dir: 'ltr', text: '✓ AV1'},
    ],
  );
  assert.equal(chips[2].getAttribute('aria-label'), 'HEVC 10-bit: hardware decode verified');

  const activeRow = h.rowByField('active-decoder');
  assert.equal(activeRow.getAttribute('data-decoder-state'), 'hardware');
  assert.equal(activeRow.children[1].textContent, 'Hardware (VA-API)');
  assert.equal(activeRow.children[1].classList.contains('is-ok'), true);
});

test('handles partial NVDEC codec results, null entries, and rejects non-boolean truthy codec values', async () => {
  const h = createHardwareDiagHarness({
    runtimeCaps: {
      visual_runtime_mode: 'qt_shell',
      decode_profile: 'nvidia_cuda',
      gpu_vendor: 'nvidia',
      hwdec_current: 'nvdec',
      video_profile: {
        hardware_decode: {
          backend: 'nvdec',
          status: 'partial',
          codecs: {h264: true, hevc: true, hevc10: false, vp9: null, av1: 'yes'},
          cached: false,
        },
      },
    },
  });

  await h.context.loadSettingsUi();

  const hwRow = h.rowByField('hardware-decode');
  assert.equal(hwRow.getAttribute('data-hw-status'), 'partial');
  assert.equal(hwRow.children[1].textContent, 'NVDEC · Partial');
  assert.equal(hwRow.children[1].classList.contains('is-warn'), true);

  const chips = h.codecChips();
  assert.deepEqual(
    chips.map((c) => [c.getAttribute('data-codec'), c.getAttribute('data-state'), c.textContent]),
    [
      ['h264', 'supported', '✓ H.264'],
      ['hevc', 'supported', '✓ HEVC'],
      ['hevc10', 'unsupported', '× HEVC 10-bit'],
      ['vp9', 'untested', '– VP9'],
      ['av1', 'untested', '– AV1'],
    ],
  );
  assert.equal(h.rowByField('active-decoder').children[1].textContent, 'Hardware (NVDEC)');
});

test('handles disabled, unavailable, failed, pending, empty/null hardware_decode, and failed capabilities fetch', async () => {
  // 1. Disabled guard must never display verified hardware codec chips even if stale codecs map exists
  const disabledH = createHardwareDiagHarness({
    runtimeCaps: {
      visual_runtime_mode: 'qt_shell',
      decode_profile: 'software',
      hwdec_current: 'no',
      video_profile: {
        hardware_decode: {
          backend: '',
          status: 'disabled',
          codecs: {h264: true, hevc: true},
          cached: true,
        },
      },
    },
  });
  await disabledH.context.loadSettingsUi();
  assert.equal(disabledH.rowByField('hardware-decode').children[1].textContent, 'Disabled');
  assert.equal(disabledH.codecChips().length, 0);
  assert.equal(disabledH.rowByField('verified-codecs').children[1].textContent, 'Disabled (software decode)');
  assert.equal(disabledH.rowByField('active-decoder').getAttribute('data-decoder-state'), 'software');
  assert.equal(disabledH.rowByField('active-decoder').children[1].textContent, 'Software');

  // 2. Unavailable with empty codecs
  const unavailH = createHardwareDiagHarness({
    runtimeCaps: {
      visual_runtime_mode: 'mpv',
      decode_profile: 'software',
      hwdec_current: '',
      video_profile: {
        hardware_decode: {backend: '', status: 'unavailable', codecs: {}, cached: false},
      },
    },
  });
  await unavailH.context.loadSettingsUi();
  assert.equal(unavailH.rowByField('hardware-decode').children[1].textContent, 'Unavailable');
  assert.equal(unavailH.rowByField('verified-codecs').children[1].textContent, 'Unavailable (software decode)');
  assert.equal(unavailH.rowByField('active-decoder').getAttribute('data-decoder-state'), 'idle');
  assert.equal(unavailH.rowByField('active-decoder').children[1].textContent, 'Idle');

  // 3. Failed with empty codecs vs explicit false codecs
  const failedEmptyH = createHardwareDiagHarness({
    runtimeCaps: {
      visual_runtime_mode: 'qt_shell',
      decode_profile: 'vaapi_generic',
      hwdec_current: 'no',
      video_profile: {
        hardware_decode: {backend: 'vaapi', status: 'failed', codecs: {}, cached: false},
      },
    },
  });
  await failedEmptyH.context.loadSettingsUi();
  assert.equal(failedEmptyH.rowByField('hardware-decode').children[1].textContent, 'VA-API · Failed');
  assert.equal(failedEmptyH.rowByField('hardware-decode').children[1].classList.contains('is-err'), true);
  assert.equal(failedEmptyH.rowByField('verified-codecs').children[1].textContent, 'Probe failed (software decode)');

  const failedCodecsH = createHardwareDiagHarness({
    runtimeCaps: {
      visual_runtime_mode: 'qt_shell',
      decode_profile: 'vaapi_generic',
      hwdec_current: 'no',
      video_profile: {
        hardware_decode: {
          backend: 'vaapi',
          status: 'failed',
          codecs: {h264: false, hevc: false, hevc10: false, vp9: false, av1: false},
          cached: true,
        },
      },
    },
  });
  await failedCodecsH.context.loadSettingsUi();
  assert.equal(failedCodecsH.codecChips().length, 5);
  assert.ok(failedCodecsH.codecChips().every((c) => c.getAttribute('data-state') === 'unsupported'));

  // 4. Pending probe
  const pendingH = createHardwareDiagHarness({
    runtimeCaps: {
      visual_runtime_mode: 'qt_shell',
      decode_profile: 'intel_amd64_vaapi',
      hwdec_current: '',
      video_profile: {
        hardware_decode: {backend: 'vaapi', status: 'pending', codecs: {}, cached: false},
      },
    },
  });
  await pendingH.context.loadSettingsUi();
  assert.equal(pendingH.rowByField('hardware-decode').children[1].textContent, 'VA-API · Pending');
  assert.equal(pendingH.rowByField('verified-codecs').children[1].textContent, 'Verification pending…');

  // 5. Malformed / null fields in hardware_decode
  const malformedH = createHardwareDiagHarness({
    runtimeCaps: {
      visual_runtime_mode: 'qt_shell',
      decode_profile: 'auto',
      hwdec_current: null,
      video_profile: {
        hardware_decode: {backend: null, status: null, codecs: null, cached: null},
      },
    },
  });
  await malformedH.context.loadSettingsUi();
  assert.equal(malformedH.rowByField('hardware-decode').children[1].textContent, 'Unknown');
  assert.equal(malformedH.rowByField('verified-codecs').children[1].textContent, 'Not reported');
  assert.equal(malformedH.rowByField('active-decoder').children[1].textContent, 'Idle');

  // 6. Capabilities endpoint failure
  const downH = createHardwareDiagHarness({capsOk: false});
  await downH.context.loadSettingsUi();
  assert.equal(downH.diagEl.textContent, 'Status unavailable.');
});

test('distinguishes active hardware decoder, explicit overrides, active software decode, and idle Qt shell', async () => {
  // Qt shell explicitly idle with mpv reporting hwdec-current="no" must report Idle, not Software
  const qtIdleNoH = createHardwareDiagHarness({
    runtimeCaps: {
      visual_runtime_mode: 'qt_shell',
      decode_profile: 'intel_amd64_vaapi',
      hwdec_current: 'no',
      native_qt_mpv_runtime_playback_active: false,
      native_qt_mpv_runtime_stream_loaded: false,
      native_qt_mpv_runtime_playback_started: false,
      video_profile: {
        hardware_decode: {backend: 'vaapi', status: 'verified', codecs: {h264: true}, cached: true},
      },
    },
  });
  await qtIdleNoH.context.loadSettingsUi();
  assert.equal(qtIdleNoH.rowByField('active-decoder').getAttribute('data-decoder-state'), 'idle');
  assert.equal(qtIdleNoH.rowByField('active-decoder').children[1].textContent, 'Idle');

  // Qt shell actively playing with hwdec-current="no" must report Software
  const qtPlayingSwH = createHardwareDiagHarness({
    runtimeCaps: {
      visual_runtime_mode: 'qt_shell',
      decode_profile: 'intel_amd64_vaapi',
      hwdec_current: 'no',
      native_qt_mpv_runtime_playback_active: true,
      native_qt_mpv_runtime_stream_loaded: true,
      native_qt_mpv_runtime_playback_started: true,
      video_profile: {
        hardware_decode: {backend: 'vaapi', status: 'verified', codecs: {h264: true}, cached: true},
      },
    },
  });
  await qtPlayingSwH.context.loadSettingsUi();
  assert.equal(qtPlayingSwH.rowByField('active-decoder').getAttribute('data-decoder-state'), 'software');
  assert.equal(qtPlayingSwH.rowByField('active-decoder').children[1].textContent, 'Software');

  // Explicit override decoders like drm-copy or v4l2m2m-copy are preserved clearly
  const overrideH = createHardwareDiagHarness({
    runtimeCaps: {
      visual_runtime_mode: 'qt_shell',
      decode_profile: 'arm_safe',
      hwdec_current: 'drm-copy',
      video_profile: {
        hardware_decode: {backend: 'drm', status: 'partial', codecs: {hevc: true, hevc10: true}, cached: true},
      },
    },
  });
  await overrideH.context.loadSettingsUi();
  assert.equal(overrideH.rowByField('active-decoder').getAttribute('data-decoder-state'), 'hardware');
  assert.equal(overrideH.rowByField('active-decoder').children[1].textContent, 'Hardware (drm-copy)');
});

test('preserves Raspberry Pi 4 (#227) verification and provides safe fallbacks for older servers', async () => {
  // 1. Pi 4 with legacy pi_hevc_verified=true (no hardware_decode dict yet)
  const piLegacyVerified = createHardwareDiagHarness({
    runtimeCaps: {
      visual_runtime_mode: 'qt_shell',
      display_cap_height: 1080,
      decode_profile: 'arm_safe',
      gpu_vendor: 'broadcom',
      hwdec_current: 'drm-copy',
      av1_hwdec: false,
      video_profile: {
        decode_profile: 'arm_safe',
        pi_generation: 4,
        pi_hevc_verified: true,
        v4l2_decoders: ['rpi-hevc-dec'],
        av1_hwdec: false,
      },
    },
  });
  await piLegacyVerified.context.loadSettingsUi();
  assert.equal(piLegacyVerified.rowByField('hardware-decode').children[1].textContent, 'DRM · Partial');
  assert.deepEqual(
    piLegacyVerified.codecChips().map((c) => [c.getAttribute('data-codec'), c.getAttribute('data-state')]),
    [
      ['h264', 'untested'],
      ['hevc', 'supported'],
      ['hevc10', 'supported'],
      ['vp9', 'untested'],
      ['av1', 'untested'],
    ],
  );
  assert.equal(piLegacyVerified.rowByField('active-decoder').children[1].textContent, 'Hardware (drm-copy)');

  // 2. Pi 4 where #227 probe did NOT verify HEVC must not claim HEVC verified
  const piLegacyUnverified = createHardwareDiagHarness({
    runtimeCaps: {
      visual_runtime_mode: 'qt_shell',
      decode_profile: 'arm_safe',
      gpu_vendor: 'broadcom',
      hwdec_current: '',
      av1_hwdec: false,
      video_profile: {
        decode_profile: 'arm_safe',
        pi_generation: 4,
        pi_hevc_verified: false,
        v4l2_decoders: ['rpi-hevc-dec'],
        av1_hwdec: false,
      },
    },
  });
  await piLegacyUnverified.context.loadSettingsUi();
  assert.equal(piLegacyUnverified.rowByField('hardware-decode').children[1].textContent, 'DRM · Not verified');
  assert.equal(piLegacyUnverified.codecChips().length, 0);
  assert.equal(piLegacyUnverified.rowByField('verified-codecs').children[1].textContent, 'Not verified · AV1 hwdec: No');

  // 3. Older server without video_profile at all
  const olderVaapi = createHardwareDiagHarness({
    runtimeCaps: {
      visual_runtime_mode: 'mpv',
      display_cap_height: 1080,
      decode_profile: 'intel_amd64_vaapi',
      gpu_vendor: 'intel',
      hwdec_current: 'vaapi',
      av1_hwdec: true,
    },
  });
  await olderVaapi.context.loadSettingsUi();
  assert.equal(olderVaapi.rowByField('hardware-decode').children[1].textContent, 'VA-API · Not verified');
  assert.equal(olderVaapi.rowByField('verified-codecs').children[1].textContent, 'Not verified · AV1 hwdec: Yes');
  assert.equal(olderVaapi.rowByField('active-decoder').children[1].textContent, 'Hardware (VA-API)');

  // 4. Older server with software profile
  const olderSw = createHardwareDiagHarness({
    runtimeCaps: {
      visual_runtime_mode: 'mpv',
      decode_profile: 'software',
      hwdec_current: '',
      av1_hwdec: false,
    },
  });
  await olderSw.context.loadSettingsUi();
  assert.equal(olderSw.rowByField('hardware-decode').children[1].textContent, 'Unavailable');
  assert.equal(olderSw.rowByField('verified-codecs').children[1].textContent, 'Unavailable (software decode)');
});

test('localizes hardware diagnostics cleanly across catalogs including German and Arabic RTL', async () => {
  const newKeys = [
    'settings.diag_active_decoder',
    'settings.diag_codec_supported',
    'settings.diag_codec_unsupported',
    'settings.diag_codec_untested',
    'settings.diag_codecs_disabled',
    'settings.diag_codecs_failed',
    'settings.diag_codecs_legacy_av1',
    'settings.diag_codecs_none_reported',
    'settings.diag_codecs_pending',
    'settings.diag_codecs_unavailable',
    'settings.diag_codecs_unverified',
    'settings.diag_decoder_hardware',
    'settings.diag_decoder_idle',
    'settings.diag_decoder_software',
    'settings.diag_hardware_decode',
    'settings.diag_hw_status_failed',
    'settings.diag_hw_status_partial',
    'settings.diag_hw_status_pending',
    'settings.diag_hw_status_unverified',
    'settings.diag_hw_status_verified',
    'settings.diag_no',
    'settings.diag_verified_codecs',
    'settings.diag_yes',
  ];

  const manifest = JSON.parse(fs.readFileSync(path.join(LOCALES_DIR, 'manifest.json'), 'utf8'));
  for (const entry of manifest.locales) {
    const cat = JSON.parse(fs.readFileSync(path.join(LOCALES_DIR, `${entry.code}.json`), 'utf8'));
    for (const key of newKeys) {
      assert.equal(typeof cat[key], 'string', `${entry.code}.json missing ${key}`);
      assert.ok(cat[key].trim().length > 0, `${entry.code}.json has empty ${key}`);
    }
  }

  const deH = createHardwareDiagHarness({
    locale: 'de',
    runtimeCaps: {
      visual_runtime_mode: 'qt_shell',
      decode_profile: 'intel_amd64_vaapi',
      gpu_vendor: 'intel',
      hwdec_current: 'vaapi',
      video_profile: {
        hardware_decode: {
          backend: 'vaapi',
          status: 'verified',
          codecs: {h264: true, hevc: true, hevc10: true, vp9: true, av1: false},
          cached: true,
        },
      },
    },
  });
  await deH.context.loadSettingsUi();
  assert.equal(deH.rowByField('hardware-decode').children[0].textContent, 'Hardware-Dekodierung');
  assert.equal(deH.rowByField('hardware-decode').children[1].textContent, 'VA-API · Geprüft');
  assert.equal(deH.rowByField('verified-codecs').children[0].textContent, 'Geprüfte Codecs');
  assert.equal(deH.rowByField('active-decoder').children[0].textContent, 'Aktiver Decoder');
  assert.equal(deH.rowByField('active-decoder').children[1].textContent, 'Hardware (VA-API)');
  assert.equal(deH.codecChips()[4].getAttribute('aria-label'), 'AV1: Software-Dekodierung');

  const arH = createHardwareDiagHarness({
    locale: 'ar',
    runtimeCaps: {
      visual_runtime_mode: 'qt_shell',
      decode_profile: 'intel_amd64_vaapi',
      hwdec_current: 'no',
      native_qt_mpv_runtime_playback_active: true,
      video_profile: {
        hardware_decode: {
          backend: 'vaapi',
          status: 'partial',
          codecs: {h264: true, hevc: false, hevc10: true, vp9: false, av1: false},
          cached: true,
        },
      },
    },
  });
  await arH.context.loadSettingsUi();
  assert.equal(arH.rowByField('hardware-decode').children[0].textContent, 'فك الترميز العتادي');
  assert.equal(arH.rowByField('hardware-decode').children[1].textContent, 'VA-API · جزئي');
  assert.equal(arH.rowByField('active-decoder').children[1].textContent, 'برمجي');
  assert.ok(arH.codecChips().every((c) => c.getAttribute('dir') === 'ltr'));
});
