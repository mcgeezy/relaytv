'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const I18N_PATH = path.join(__dirname, '../../app/relaytv_app/static/ui/i18n.js');
const I18N_SOURCE = fs.readFileSync(I18N_PATH, 'utf8');
const i18nModule = require(I18N_PATH);

function createFakeElement(tag = 'div', attrs = {}) {
  const attributes = new Map(Object.entries(attrs));
  let textVal = '';
  let innerHtmlWrites = 0;

  return {
    tagName: String(tag).toUpperCase(),
    get innerHtmlWrites() {
      return innerHtmlWrites;
    },
    get textContent() {
      return textVal;
    },
    set textContent(v) {
      textVal = String(v ?? '');
    },
    get innerHTML() {
      return '';
    },
    set innerHTML(_v) {
      innerHtmlWrites += 1;
      throw new Error('innerHTML must never be assigned by i18n.js');
    },
    getAttribute(name) {
      return attributes.has(name) ? attributes.get(name) : null;
    },
    setAttribute(name, val) {
      attributes.set(name, String(val));
    },
  };
}

function createFakeEnvironment({ bootstrap, languages = ['en-US'], fetchImpl = null } = {}) {
  const storageMap = new Map();
  const cookies = [];
  const docElAttrs = new Map();
  const elements = [];

  const documentElement = {
    lang: 'en',
    dir: 'ltr',
    setAttribute(name, val) {
      docElAttrs.set(name, String(val));
    },
    getAttribute(name) {
      return docElAttrs.has(name) ? docElAttrs.get(name) : null;
    },
  };

  const fakeDocument = {
    documentElement,
    get cookie() {
      return cookies.join('; ');
    },
    set cookie(val) {
      cookies.push(String(val));
    },
    querySelectorAll() {
      return elements.slice();
    },
  };

  const fakeStorage = {
    getItem(k) {
      return storageMap.has(k) ? storageMap.get(k) : null;
    },
    setItem(k, v) {
      storageMap.set(k, String(v));
    },
    removeItem(k) {
      storageMap.delete(k);
    },
  };

  const fakeNavigator = {
    language: languages[0] || 'en-US',
    languages: languages.slice(),
  };

  const api = i18nModule.createI18n({
    bootstrap,
    document: fakeDocument,
    storage: fakeStorage,
    navigator: fakeNavigator,
    fetch: fetchImpl,
  });

  return {
    api,
    cookies,
    documentElement,
    elements,
    fakeDocument,
    storageMap,
  };
}

test('vm load exposes window.RelayTVI18n and window.t using window.RELAYTV_I18N', () => {
  const sandbox = {
    Intl,
    URLSearchParams,
    encodeURIComponent,
    RELAYTV_I18N: {
      locale: 'en',
      dir: 'ltr',
      clock_format: 'auto',
      messages: {
        'common.close': 'Close',
        'tv.toast.queue_added': 'Added to queue: {title}',
      },
      supported: [{ code: 'en', native_name: 'English', dir: 'ltr', plural_rule: 'en' }],
    },
  };
  sandbox.window = sandbox;
  sandbox.globalThis = sandbox;
  vm.createContext(sandbox);
  vm.runInContext(I18N_SOURCE, sandbox);

  assert.equal(typeof sandbox.RelayTVI18n, 'object');
  assert.equal(typeof sandbox.t, 'function');
  assert.equal(sandbox.t('common.close'), 'Close');
  assert.equal(sandbox.t('tv.toast.queue_added', { title: 'Test' }), 'Added to queue: Test');
});

test('t() handles interpolation, missing vars, stray braces, and CLDR plurals', () => {
  const enEnv = createFakeEnvironment({
    bootstrap: {
      locale: 'en',
      messages: {
        'tv.toast.queue_added': 'Added to queue: {title}',
        'queue.count_one': '{count} item',
        'queue.count_other': '{count} items',
        'brace.weird': 'Keep { stray } and {name} and {missing}',
      },
    },
  });

  assert.equal(enEnv.api.t('tv.toast.queue_added', { title: 'Demo' }), 'Added to queue: Demo');
  assert.equal(enEnv.api.t('tv.toast.queue_added'), 'Added to queue: {title}');
  assert.equal(
    enEnv.api.t('brace.weird', { name: 'RelayTV' }),
    'Keep { stray } and RelayTV and {missing}',
  );
  assert.equal(enEnv.api.t('queue.count', { count: 0 }), '0 items');
  assert.equal(enEnv.api.t('queue.count', { count: 1 }), '1 item');
  assert.equal(enEnv.api.t('queue.count', { count: 4 }), '4 items');
  assert.equal(enEnv.api.t('unknown.key'), 'unknown.key');

  // Polish 4-form plurals via Intl.PluralRules.
  const plEnv = createFakeEnvironment({
    bootstrap: {
      locale: 'pl',
      messages: {
        'queue.count_one': '{count} element',
        'queue.count_few': '{count} elementy',
        'queue.count_many': '{count} elementów',
        'queue.count_other': '{count} elementu',
      },
    },
  });
  assert.equal(plEnv.api.t('queue.count', { count: 1 }), '1 element');
  assert.equal(plEnv.api.t('queue.count', { count: 3 }), '3 elementy');
  assert.equal(plEnv.api.t('queue.count', { count: 5 }), '5 elementów');
  assert.equal(plEnv.api.t('queue.count', { count: 22 }), '22 elementy');
  assert.equal(plEnv.api.t('queue.count', { count: 1.5 }), '1.5 elementu');

  // Japanese always selects _other.
  const jaEnv = createFakeEnvironment({
    bootstrap: {
      locale: 'ja',
      messages: { 'queue.count_other': '{count}件' },
    },
  });
  assert.equal(jaEnv.api.t('queue.count', { count: 1 }), '1件');
  assert.equal(jaEnv.api.t('queue.count', { count: 5 }), '5件');

  // Arabic 6-form plurals.
  const arEnv = createFakeEnvironment({
    bootstrap: {
      locale: 'ar',
      messages: {
        'queue.count_zero': 'لا توجد عناصر',
        'queue.count_one': 'عنصر واحد',
        'queue.count_two': 'عنصران',
        'queue.count_few': '{count} عناصر',
        'queue.count_many': '{count} عنصرًا',
        'queue.count_other': '{count} عنصر',
      },
    },
  });
  assert.equal(arEnv.api.t('queue.count', { count: 0 }), 'لا توجد عناصر');
  assert.equal(arEnv.api.t('queue.count', { count: 1 }), 'عنصر واحد');
  assert.equal(arEnv.api.t('queue.count', { count: 2 }), 'عنصران');
  assert.equal(arEnv.api.t('queue.count', { count: 5 }), '5 عناصر');
  assert.equal(arEnv.api.t('queue.count', { count: 15 }), '15 عنصرًا');
  assert.equal(arEnv.api.t('queue.count', { count: 100 }), '100 عنصر');
});

test('applyTranslations updates textContent and attributes only, with zero innerHTML writes', () => {
  const env = createFakeEnvironment({
    bootstrap: {
      locale: 'en',
      messages: {
        'header.browse': '<img src=x onerror=alert(1)> Browse',
        'header.browse_aria': 'Browse library',
        'common.search': 'Search library',
      },
    },
  });

  const btn = createFakeElement('button', {
    'data-i18n': 'header.browse',
    'data-i18n-title': 'header.browse_aria',
    'data-i18n-aria-label': 'header.browse_aria',
  });
  const input = createFakeElement('input', {
    'data-i18n-placeholder': 'common.search',
  });
  env.elements.push(btn, input);

  env.api.applyTranslations();

  assert.equal(btn.textContent, '<img src=x onerror=alert(1)> Browse');
  assert.equal(btn.getAttribute('title'), 'Browse library');
  assert.equal(btn.getAttribute('aria-label'), 'Browse library');
  assert.equal(input.getAttribute('placeholder'), 'Search library');
  assert.equal(btn.innerHtmlWrites, 0);
  assert.equal(input.innerHtmlWrites, 0);
});

test('setUiLocale switches RTL dir, persists localStorage + cookie, and fetches live catalog', async () => {
  const fetchedUrls = [];
  const catalogs = {
    ar: { 'common.close': 'إغلاق' },
    de: { 'common.close': 'Schließen' },
    en: { 'common.close': 'Close' },
  };
  const env = createFakeEnvironment({
    bootstrap: {
      locale: 'en',
      dir: 'ltr',
      asset_version: '42',
      messages: catalogs.en,
      supported: [
        { code: 'en', native_name: 'English', dir: 'ltr', plural_rule: 'en' },
        { code: 'de', native_name: 'Deutsch', dir: 'ltr', plural_rule: 'de' },
        { code: 'ar', native_name: 'العربية', dir: 'rtl', plural_rule: 'ar' },
      ],
    },
    languages: ['de-DE', 'en-US'],
    fetchImpl: async (url) => {
      fetchedUrls.push(url);
      const match = /\/static\/locales\/([^.?]+)\.json/.exec(url);
      const code = match ? decodeURIComponent(match[1]) : 'en';
      return {
        ok: Boolean(catalogs[code]),
        async json() {
          return catalogs[code];
        },
      };
    },
  });

  const label = createFakeElement('span', { 'data-i18n': 'common.close' });
  env.elements.push(label);

  const arResult = await env.api.setUiLocale('ar');
  assert.deepEqual(arResult, { locale: 'ar', preference: 'ar', dir: 'rtl' });
  assert.equal(env.api.getUiLocale(), 'ar');
  assert.equal(env.api.getUiLocalePreference(), 'ar');
  assert.equal(env.documentElement.lang, 'ar');
  assert.equal(env.documentElement.dir, 'rtl');
  assert.equal(label.textContent, 'إغلاق');
  assert.equal(env.storageMap.get('relaytv_ui_locale'), 'ar');
  assert.ok(env.cookies[env.cookies.length - 1].includes('relaytv_lang=ar'));
  assert.ok(env.cookies[env.cookies.length - 1].includes('SameSite=Lax'));
  assert.ok(env.cookies[env.cookies.length - 1].includes('Path=/'));
  assert.deepEqual(fetchedUrls, ['/static/locales/ar.json?v=42']);

  // Switching back to "auto" resolves navigator.languages (de-DE -> de) and clears the cookie.
  const autoResult = await env.api.setUiLocale('auto');
  assert.deepEqual(autoResult, { locale: 'de', preference: 'auto', dir: 'ltr' });
  assert.equal(env.api.getUiLocale(), 'de');
  assert.equal(env.api.getUiLocalePreference(), 'auto');
  assert.equal(env.documentElement.lang, 'de');
  assert.equal(env.documentElement.dir, 'ltr');
  assert.equal(label.textContent, 'Schließen');
  assert.equal(env.storageMap.get('relaytv_ui_locale'), 'auto');
  assert.ok(env.cookies[env.cookies.length - 1].includes('Max-Age=0'));
  assert.deepEqual(fetchedUrls, ['/static/locales/ar.json?v=42', '/static/locales/de.json?v=42']);
});

test('formatLanguageName, formatNumber, formatDateTime, and formatClock work cleanly', () => {
  const env = createFakeEnvironment({
    bootstrap: {
      locale: 'en',
      clock_format: 'auto',
      messages: { 'common.unknown': 'Unknown' },
    },
  });

  assert.equal(env.api.formatLanguageName('en', 'en'), 'English');
  assert.equal(env.api.formatLanguageName('es', 'en'), 'Spanish');
  assert.equal(env.api.formatLanguageName('de', 'de'), 'Deutsch');
  assert.equal(env.api.formatLanguageName('und', 'en'), 'Unknown');
  assert.equal(env.api.formatLanguageName('qzz', 'en'), 'QZZ');

  assert.equal(env.api.formatNumber(1234, { locale: 'en-US' }), '1,234');

  const sampleDate = new Date(Date.UTC(2026, 10, 28, 15, 5, 0));
  const clock24 = env.api.formatClock(sampleDate, {
    locale: 'en-US',
    clockFormat: '24h',
    timeZone: 'UTC',
  });
  const clock12 = env.api.formatClock(sampleDate, {
    locale: 'en-US',
    clockFormat: '12h',
    timeZone: 'UTC',
  });
  assert.match(clock24, /15:05/);
  assert.match(clock12, /3:05/);
  assert.match(clock12, /PM/i);

  const formattedDate = env.api.formatDateTime(sampleDate, {
    locale: 'en-US',
    timeZone: 'UTC',
    year: 'numeric',
    month: 'short',
    day: 'numeric',
  });
  assert.match(formattedDate, /2026/);
});

// --- Phase 3: web remote language & clock settings wiring -------------------

const APP_JS_SOURCE = fs.readFileSync(
  path.join(__dirname, '../../app/relaytv_app/static/ui/app.js'),
  'utf8'
);

function extractAppFunction(name) {
  for (const prefix of [`async function ${name}(`, `function ${name}(`]) {
    const start = APP_JS_SOURCE.indexOf(prefix);
    if (start === -1) continue;
    let depth = 0;
    let seenBody = false;
    for (let i = start; i < APP_JS_SOURCE.length; i++) {
      const ch = APP_JS_SOURCE[i];
      if (ch === '{') {
        depth++;
        seenBody = true;
      } else if (ch === '}') {
        depth--;
        if (seenBody && depth === 0) return APP_JS_SOURCE.slice(start, i + 1);
      }
    }
  }
  throw new Error(`${name} not found in app.js`);
}

function createFakeSelect(id, initial = []) {
  const children = initial.map((o) => ({ value: o.value, textContent: o.text }));
  const select = {
    id,
    children,
    value: '',
    appendChild(child) {
      children.push(child);
      return child;
    },
    removeChild(child) {
      const idx = children.indexOf(child);
      if (idx >= 0) children.splice(idx, 1);
      return child;
    },
    set innerHTML(_v) {
      throw new Error('innerHTML must not be used for locale selects');
    },
  };
  return select;
}

function createLocaleSettingsHarness({ supported, preference = 'auto', withI18n = true } = {}) {
  const calls = [];
  const elements = {
    setUiLocale: createFakeSelect('setUiLocale', [{ value: 'auto', text: 'Auto (browser)' }]),
    setDeviceLocale: createFakeSelect('setDeviceLocale', [{ value: 'auto', text: 'Auto (English)' }]),
    setClockFormat: createFakeSelect('setClockFormat', [
      { value: 'auto', text: 'Auto' },
      { value: '12h', text: '12-hour' },
      { value: '24h', text: '24-hour' },
    ]),
  };
  // A real <select> clamps value to an existing option; mimic that.
  for (const sel of Object.values(elements)) {
    let current = 'auto';
    Object.defineProperty(sel, 'value', {
      get: () => current,
      set: (v) => {
        current = sel.children.some((o) => o.value === v) ? v : (sel.children[0] || {}).value || '';
      },
    });
  }
  const api = withI18n
    ? {
      t: (key) => ({ 'common.auto': 'Auto' }[key] || key),
      getSupportedLocales: () => supported,
      getUiLocalePreference: () => preference,
      getUiLocale: () => 'en',
      applyTranslations: () => calls.push('apply'),
      setUiLocale: async (tag, opts) => {
        calls.push(['setUiLocale', tag, opts]);
        return { locale: tag };
      },
    }
    : null;
  const document = {
    getElementById: (id) => elements[id] || null,
    createElement: (tag) => ({ tagName: tag.toUpperCase(), value: '', textContent: '' }),
  };
  const sandbox = { document, console, Array, String, Object, Promise };
  sandbox.window = sandbox;
  if (api) sandbox.RelayTVI18n = api;
  vm.createContext(sandbox);
  for (const fn of [
    '_t',
    '_i18nApi',
    '_fillLocaleSelect',
    '_populateLocaleSelects',
    '_readDeviceLocaleSettings',
    '_applyRemoteLocaleChoice',
  ]) {
    vm.runInContext(extractAppFunction(fn), sandbox, { filename: 'app.js' });
  }
  // _applyRemoteLocaleChoice re-renders via _rerenderLocalizedUi; keep it inert here.
  vm.runInContext('function _rerenderLocalizedUi(){ globalThis.__rerendered = (globalThis.__rerendered || 0) + 1; }', sandbox);
  return { sandbox, elements, calls };
}

const SUPPORTED_FIXTURE = [
  { code: 'en', native_name: 'English' },
  { code: 'pl', native_name: 'Polski' },
  { code: 'ar', native_name: 'العربية' },
];

test('settings populate Remote language, TV language, and clock selects without touching innerHTML', () => {
  const h = createLocaleSettingsHarness({ supported: SUPPORTED_FIXTURE, preference: 'pl' });
  vm.runInContext(
    "_populateLocaleSelects({locale: 'ar', clock_format: '24h'})",
    h.sandbox
  );

  const codes = (sel) => sel.children.map((o) => o.value);
  assert.deepEqual(codes(h.elements.setUiLocale), ['auto', 'en', 'pl', 'ar']);
  assert.deepEqual(codes(h.elements.setDeviceLocale), ['auto', 'en', 'pl', 'ar']);
  assert.equal(h.elements.setUiLocale.value, 'pl', 'browser-local preference selected');
  assert.equal(h.elements.setDeviceLocale.value, 'ar', 'TV locale comes from /settings');
  assert.equal(h.elements.setClockFormat.value, '24h');
  // The server-rendered Auto option (carrying data-i18n text) is preserved, not rebuilt.
  assert.equal(h.elements.setUiLocale.children[0].textContent, 'Auto (browser)');
  assert.equal(h.elements.setUiLocale.children[1].textContent, 'English');
  assert.equal(h.elements.setUiLocale.children[3].textContent, 'العربية');

  // Re-populating is idempotent (no duplicated entries).
  vm.runInContext("_populateLocaleSelects({locale: 'auto', clock_format: 'bogus'})", h.sandbox);
  assert.deepEqual(codes(h.elements.setDeviceLocale), ['auto', 'en', 'pl', 'ar']);
  assert.equal(h.elements.setDeviceLocale.value, 'auto');
  assert.equal(h.elements.setClockFormat.value, 'auto');
});

test('saveSettings payload carries locale and clock_format from the TV controls only', () => {
  const h = createLocaleSettingsHarness({ supported: SUPPORTED_FIXTURE, preference: 'pl' });
  vm.runInContext("_populateLocaleSelects({locale: 'pl', clock_format: 'auto'})", h.sandbox);
  h.elements.setDeviceLocale.value = 'ar';
  h.elements.setClockFormat.value = '12h';
  h.elements.setUiLocale.value = 'en'; // browser-local; must never reach /settings
  const out = vm.runInContext('_readDeviceLocaleSettings()', h.sandbox);
  assert.deepEqual({ ...out }, { locale: 'ar', clock_format: '12h' });
  assert.equal('ui_locale' in out, false);

  // saveBtn spreads this helper into the POST /settings payload.
  assert.match(APP_JS_SOURCE, /\.\.\.\(\(typeof _readDeviceLocaleSettings === 'function'\) \? _readDeviceLocaleSettings\(\) : \{\}\)/);
  assert.match(APP_JS_SOURCE, /_populateLocaleSelects\(cur\)/);
});

test('changing Remote language calls RelayTVI18n.setUiLocale and re-renders dynamic text', async () => {
  const h = createLocaleSettingsHarness({ supported: SUPPORTED_FIXTURE });
  vm.runInContext("_populateLocaleSelects({locale: 'ar', clock_format: 'auto'})", h.sandbox);
  const result = await vm.runInContext("_applyRemoteLocaleChoice('pl')", h.sandbox);
  assert.equal(result.locale, 'pl');
  const [name, tag, opts] = h.calls.find((c) => Array.isArray(c));
  assert.equal(name, 'setUiLocale');
  assert.equal(tag, 'pl');
  assert.equal(opts.deviceLocale, 'ar', 'Auto resolution can fall back to the TV locale');
  assert.equal(h.sandbox.__rerendered, 1);

  const auto = await vm.runInContext("_applyRemoteLocaleChoice('auto')", h.sandbox);
  assert.equal(auto.locale, 'auto');
  assert.equal(h.calls.filter((c) => Array.isArray(c)).length, 2);
});

test('app.js helpers degrade to English when i18n.js is absent', async () => {
  const h = createLocaleSettingsHarness({ supported: SUPPORTED_FIXTURE, withI18n: false });
  assert.equal(vm.runInContext("_t('remote.ready', null, 'Ready')", h.sandbox), 'Ready');
  assert.equal(vm.runInContext("_t('remote.ready')", h.sandbox), 'remote.ready');
  assert.equal(await vm.runInContext("_applyRemoteLocaleChoice('pl')", h.sandbox), null);
  // Without i18n the selects still get a usable fallback entry.
  vm.runInContext('_populateLocaleSelects({})', h.sandbox);
  assert.deepEqual(h.elements.setUiLocale.children.map((o) => o.value), ['auto', 'en']);
});

test('track labels use RelayTVI18n.formatLanguageName with uppercase-code fallback', () => {
  const env = createFakeEnvironment({
    bootstrap: { locale: 'de', messages: { 'common.unknown': 'Unbekannt' } },
  });
  const sandbox = { String, RelayTVI18n: env.api };
  sandbox.window = sandbox;
  vm.createContext(sandbox);
  for (const fn of ['_t', '_langLabel', '_labelNowAudioLanguage', '_labelNowSubtitleLanguage']) {
    vm.runInContext(extractAppFunction(fn), sandbox, { filename: 'app.js' });
  }
  // Localized display names via Intl.DisplayNames in the active locale.
  assert.equal(vm.runInContext("_langLabel('fr')", sandbox), 'Französisch');
  assert.equal(vm.runInContext("_langLabel('qzz')", sandbox), 'QZZ');
  assert.equal(vm.runInContext("_langLabel('')", sandbox), '');
  assert.equal(
    vm.runInContext("_labelNowAudioLanguage({audio_language: 'en'})", sandbox),
    'Audio: Englisch'
  );
  assert.equal(
    vm.runInContext("_labelNowSubtitleLanguage({subtitle_language: 'off'})", sandbox),
    'Subs: Off'
  );

  // No i18n runtime at all: uppercase codes and English labels, as before Phase 3.
  const bare = { String };
  bare.window = bare;
  vm.createContext(bare);
  for (const fn of ['_t', '_langLabel', '_labelNowAudioLanguage', '_labelNowSubtitleLanguage']) {
    vm.runInContext(extractAppFunction(fn), bare, { filename: 'app.js' });
  }
  assert.equal(vm.runInContext("_langLabel('en')", bare), 'EN');
  assert.equal(vm.runInContext("_labelNowAudioLanguage({audio_language: 'en'})", bare), 'Audio: EN');
  assert.equal(vm.runInContext("_labelNowSubtitleLanguage({subtitle_language: 'fr'})", bare), 'Subs: FR');
});

// --- Phase 4: browse shells & peer transfer controller localization ----------

const UI_DIR = path.join(__dirname, '../../app/relaytv_app/static/ui');
const EN_CATALOG = JSON.parse(
  fs.readFileSync(path.join(__dirname, '../../app/relaytv_app/static/locales/en.json'), 'utf8')
);

function extractSourceFunction(source, name) {
  for (const prefix of [`async function ${name}(`, `function ${name}(`]) {
    const start = source.indexOf(prefix);
    if (start === -1) continue;
    let depth = 0;
    let seenBody = false;
    for (let i = start; i < source.length; i++) {
      const ch = source[i];
      if (ch === '{') {
        depth++;
        seenBody = true;
      } else if (ch === '}') {
        depth--;
        if (seenBody && depth === 0) return source.slice(start, i + 1);
      }
    }
  }
  throw new Error(`${name} not found`);
}

function makeControllerDom() {
  const elements = new Map();
  function node(tag = 'div', id = '') {
    const classes = new Set();
    const attrs = new Map();
    const listeners = new Map();
    const children = [];
    let textVal = '';
    const el = {
      id,
      tagName: String(tag).toUpperCase(),
      value: '',
      checked: false,
      disabled: false,
      title: '',
      dataset: {},
      style: {},
      children,
      listeners,
      classList: {
        add: (...ns) => ns.forEach((n) => classes.add(n)),
        remove: (...ns) => ns.forEach((n) => classes.delete(n)),
        contains: (n) => classes.has(n),
        toggle: (n, f) => {
          const on = f === undefined ? !classes.has(n) : !!f;
          if (on) classes.add(n);
          else classes.delete(n);
          return on;
        },
      },
      get textContent() {
        return children.length ? children.map((c) => c.textContent).join('') : textVal;
      },
      set textContent(v) {
        children.length = 0;
        textVal = String(v ?? '');
      },
      set innerHTML(v) {
        if (String(v ?? '') !== '') {
          throw new Error('non-empty innerHTML is forbidden in localized controllers');
        }
        children.length = 0;
        textVal = '';
      },
      setAttribute(k, v) {
        attrs.set(k, String(v));
        if (k === 'id') {
          this.id = String(v);
          elements.set(this.id, this);
        }
      },
      getAttribute(k) {
        return attrs.has(k) ? attrs.get(k) : null;
      },
      appendChild(c) {
        if (!c) return c;
        if (c.isFragment) {
          c.children.slice().forEach((ch) => this.appendChild(ch));
          c.children.length = 0;
          return c;
        }
        children.push(c);
        if (c.id) elements.set(c.id, c);
        return c;
      },
      append(...cs) {
        cs.forEach((c) => this.appendChild(c));
      },
      replaceChildren(...cs) {
        children.length = 0;
        textVal = '';
        cs.forEach((c) => this.appendChild(c));
      },
      addEventListener(type, fn) {
        if (!listeners.has(type)) listeners.set(type, []);
        listeners.get(type).push(fn);
      },
      querySelectorAll() { return []; },
      querySelector() { return null; },
      scrollTo() {},
      focus() {},
    };
    if (id) elements.set(id, el);
    return el;
  }
  return { elements, node };
}

test('Jellyfin controller pluralizes movie/season/queue counts and falls back cleanly without i18n', () => {
  const jfSource = fs.readFileSync(path.join(UI_DIR, 'jellyfin.js'), 'utf8');
  const plCatalog = {
    'browse.jellyfin.movies_loaded_of_total_one': 'Filmy · {loaded} z {count} pozycji',
    'browse.jellyfin.movies_loaded_of_total_few': 'Filmy · {loaded} z {count} pozycji (kilka)',
    'browse.jellyfin.movies_loaded_of_total_many': 'Filmy · {loaded} z {count} pozycji (wiele)',
    'browse.jellyfin.movies_loaded_of_total_other': 'Filmy · {loaded} z {count} pozycji',
    'browse.jellyfin.season_count_one': '{count} sezon',
    'browse.jellyfin.season_count_few': '{count} sezony',
    'browse.jellyfin.season_count_many': '{count} sezonów',
    'browse.jellyfin.season_count_other': '{count} sezonu',
    'browse.jellyfin.queued_items_total_one': 'Dodano {count} pozycję · Kolejka {total}',
    'browse.jellyfin.queued_items_total_few': 'Dodano {count} pozycje · Kolejka {total}',
    'browse.jellyfin.queued_items_total_many': 'Dodano {count} pozycji · Kolejka {total}',
    'browse.jellyfin.queued_items_total_other': 'Dodano {count} pozycji · Kolejka {total}',
  };
  const env = createFakeEnvironment({
    bootstrap: {
      locale: 'pl',
      supported: [
        { code: 'en', native_name: 'English', dir: 'ltr', plural_rule: 'en' },
        { code: 'pl', native_name: 'Polski', dir: 'ltr', plural_rule: 'pl' },
      ],
      messages: Object.assign({}, EN_CATALOG, plCatalog),
    },
  });
  const dom = makeControllerDom();
  for (const id of ['jfRows', 'jfDetail', 'jfStatus', 'jellyfinShell', 'jellyfinCard']) {
    dom.node('div', id);
  }
  const ctx = vm.createContext({
    Math, Number, String, Array, Object, Set, Map, Promise, AbortController, URLSearchParams,
    RelayTVI18n: env.api,
    requestAnimationFrame: (cb) => cb(),
    setTimeout: () => 1,
    clearTimeout() {},
    document: {
      getElementById: (id) => dom.elements.get(id) || null,
      createElement: (tag) => dom.node(tag),
      createDocumentFragment: () => ({ isFragment: true, children: [], appendChild(c) { this.children.push(c); return c; } }),
      querySelectorAll: () => [],
      querySelector: () => null,
    },
  });
  ctx.window = ctx;
  vm.runInContext(jfSource, ctx, { filename: 'jellyfin.js' });

  assert.equal(ctx._jfCatalogStatus('movies', 1, 1), 'Filmy · 1 z 1 pozycji');
  assert.equal(ctx._jfCatalogStatus('movies', 3, 3), 'Filmy · 3 z 3 pozycji (kilka)');
  assert.equal(ctx._jfCatalogStatus('movies', 12, 12), 'Filmy · 12 z 12 pozycji (wiele)');

  ctx._jfRenderRows([{ id: 'tv_series_header', title: 'Dark', seasonCount: 3, seasonLabel: 'Sezon 1' }]);
  const heroText = dom.elements.get('jfRows').textContent;
  assert.match(heroText, /3 sezony/);

  // Bare context without RelayTVI18n preserves English singular/plural fallbacks.
  const bareCtx = vm.createContext({ Math, Number, String });
  bareCtx.window = bareCtx;
  vm.runInContext(
    jfSource.slice(0, jfSource.indexOf('let __jfBusy')) + '\n' + extractSourceFunction(jfSource, '_jfCatalogStatus'),
    bareCtx
  );
  assert.equal(bareCtx._jfCatalogStatus('movies', 1, 1), 'Movies · 1 of 1 item');
  assert.equal(bareCtx._jfCatalogStatus('movies', 5, 10), 'Movies · 5 of 10 items');
});

test('Plex detail localizes track language labels via formatLanguageName while preserving English defaults', async () => {
  const plexSource = fs.readFileSync(path.join(UI_DIR, 'plex.js'), 'utf8');
  const deMessages = Object.assign({}, EN_CATALOG, {
    'browse.plex.plex_default': 'Plex-Standard',
    'common.off': 'Aus',
    'remote.audio': 'Audio',
    'remote.subtitles': 'Untertitel',
    'browse.plex.result_count_one': '{count} Ergebnis',
    'browse.plex.result_count_other': '{count} Ergebnisse',
  });
  const env = createFakeEnvironment({
    bootstrap: {
      locale: 'en',
      supported: [
        { code: 'en', native_name: 'English', dir: 'ltr', plural_rule: 'en' },
        { code: 'de', native_name: 'Deutsch', dir: 'ltr', plural_rule: 'de' },
      ],
      messages: EN_CATALOG,
    },
  });
  const dom = makeControllerDom();
  const detail = dom.node('aside', 'plexDetail');
  detail.classList.remove('hidden');
  dom.node('div', 'plexBrowseStatus');
  dom.node('div', 'plexContent');
  dom.node('button', 'plexMoreBtn').classList.add('hidden');

  const ctx = vm.createContext({
    AbortController, URLSearchParams, Math, Number, String, Array, Object, Promise,
    RelayTVI18n: env.api,
    fetch: async () => ({ ok: true, status: 200, json: async () => ({ count: 1, items: [] }) }),
    requestAnimationFrame: (cb) => cb(),
    setTimeout: () => 1,
    clearTimeout() {},
    __uiNavDepth: 0,
    _uiPushLayer() {},
    document: {
      activeElement: null,
      body: dom.node('body'),
      getElementById: (id) => dom.elements.get(id) || null,
      createElement: (tag) => dom.node(tag),
      querySelectorAll: () => [],
      addEventListener() {},
    },
    addEventListener() {},
  });
  ctx.window = ctx;
  vm.runInContext(plexSource, ctx, { filename: 'plex.js' });
  ctx.bindPlexUi();

  const sampleItem = {
    id: 'm1',
    type: 'movie',
    title: 'Amélie',
    versions: [{
      id: 'v1',
      label: '1080p',
      audio_tracks: [
        { id: 'a1', language: 'fr', label: 'French (AAC)' },
        { id: 'a2', language: 'es', label: 'Spanish' },
      ],
      subtitle_tracks: [
        { id: 's1', language: 'fr', label: 'French (SRT)' },
        { id: 's2', language: 'ja' },
      ],
    }],
  };
  vm.runInContext(`__plexVisible = true; __plexDetailItem = ${JSON.stringify(sampleItem)}; _plexRenderDetail(__plexDetailItem);`, ctx);
  const getTrackOptions = () => {
    const actions = detail.children[1].children.find((c) => c.className === 'plexActions');
    return actions.children
      .filter((c) => c.className === 'plexTrack')
      .map((c) => c.children[1].children.map((o) => o.textContent));
  };
  assert.deepEqual(getTrackOptions(), [
    ['Plex default', 'French (AAC)', 'Spanish'],
    ['Off', 'French (SRT)', 'Japanese'],
  ]);

  // Switch live locale to German -> onChange listener re-renders open detail with German track names!
  await env.api.setUiLocale('de', { messages: deMessages, fetch: false });
  assert.deepEqual(getTrackOptions(), [
    ['Plex-Standard', 'Französisch (AAC)', 'Spanisch'],
    ['Aus', 'Französisch (SRT)', 'Japanisch'],
  ]);
});

test('IPTV, Seerr, and Peers controllers pluralize counts, avoid innerHTML, and react to live locale switches', async () => {
  const iptvSource = fs.readFileSync(path.join(UI_DIR, 'iptv.js'), 'utf8');
  const seerrSource = fs.readFileSync(path.join(UI_DIR, 'seerr.js'), 'utf8');
  const peersSource = fs.readFileSync(path.join(UI_DIR, 'peers.js'), 'utf8');

  const esMessages = Object.assign({}, EN_CATALOG, {
    'browse.iptv.channel_count_one': '{count} canal',
    'browse.iptv.channel_count_other': '{count} canales',
    'browse.iptv.watch_live_tv_count_one': 'Ver TV en vivo · {count} canal',
    'browse.iptv.watch_live_tv_count_other': 'Ver TV en vivo · {count} canales',
    'browse.seerr.season_with_episodes_one': '{season} · {count} episodio',
    'browse.seerr.season_with_episodes_other': '{season} · {count} episodios',
    'peers.subtitle_now_and_count_one': 'Reproduciendo + {count} elemento',
    'peers.subtitle_now_and_count_other': 'Reproduciendo + {count} elementos',
    'peers.moved_count_to_one': 'Se movió {count} elemento a {name}',
    'peers.moved_count_to_other': 'Se movieron {count} elementos a {name}',
  });

  const env = createFakeEnvironment({
    bootstrap: {
      locale: 'en',
      supported: [
        { code: 'en', native_name: 'English', dir: 'ltr', plural_rule: 'en' },
        { code: 'es', native_name: 'Español', dir: 'ltr', plural_rule: 'es' },
      ],
      messages: EN_CATALOG,
    },
  });

  const dom = makeControllerDom();
  for (const id of [
    'iptvOpenBtn', 'iptvShell', 'iptvStatus', 'iptvChannelGrid', 'iptvMoreBtn',
    'seerrDetail', 'seerrGrid', 'seerrMoreBtn', 'seerrBrowseStatus',
    'peersBackdrop', 'peersSubtitle', 'peersList', 'peersListHead', 'peersNearbyWrap', 'peersNearby', 'peersNearbyNote', 'peersPickWrap', 'peersPick', 'peersPickNote', 'peersPickBulk', 'peersStatus',
  ]) {
    dom.node('div', id);
  }
  dom.elements.get('iptvShell').classList.add('hidden');

  const ctx = vm.createContext({
    URL, URLSearchParams, AbortController, Set, Map, Math, Number, String, Boolean, Array, Object, JSON, Promise, Error,
    RelayTVI18n: env.api,
    __lastStatus: {
      playing: true,
      now_playing: { url: 'https://example.com/live', title: 'Clip' },
      queue: [
        { url: 'https://example.com/1', title: 'One', queue_id: 'q1' },
        { url: 'https://example.com/2', title: 'Two', queue_id: 'q2' },
      ],
    },
    __uiNavDepth: 0,
    _uiPushLayer() {},
    requestAnimationFrame: (cb) => cb(),
    setTimeout: () => 1,
    clearTimeout() {},
    setInterval: () => 1,
    clearInterval() {},
    fetch: async (url) => {
      const u = String(url);
      if (u === '/peers') return { ok: true, status: 200, json: async () => ({ peers: [], discovered: [], discovery: { enabled: false } }) };
      if (u.startsWith('/iptv/sources')) return { ok: true, status: 200, json: async () => ({ items: [{ id: 's1', name: 'Main' }] }) };
      if (u.startsWith('/iptv/channels')) return { ok: true, status: 200, json: async () => ({ items: [{ source_id: 's1', channel_id: 'c1', name: 'News HD', active: true, availability: 'available' }], total: 1, has_more: false }) };
      return { ok: true, status: 200, json: async () => ({ enabled: true }) };
    },
    document: {
      readyState: 'complete',
      visibilityState: 'visible',
      activeElement: null,
      body: dom.node('body'),
      getElementById: (id) => dom.elements.get(id) || null,
      createElement: (tag) => dom.node(tag),
      querySelectorAll: () => [],
      addEventListener() {},
    },
    addEventListener() {},
    confirm: () => true,
  });
  ctx.window = ctx;

  vm.runInContext(iptvSource, ctx, { filename: 'iptv.js' });
  vm.runInContext(seerrSource, ctx, { filename: 'seerr.js' });
  vm.runInContext(peersSource, ctx, { filename: 'peers.js' });
  ctx.bindSeerrUi();

  // 1. IPTV launch button & channel count in English
  ctx.window.iptvUpdateLaunch({ iptv_enabled: true, iptv_channel_count: 1 });
  assert.equal(dom.elements.get('iptvOpenBtn').title, 'Watch live TV · 1 channel');
  ctx.window.iptvUpdateLaunch({ iptv_enabled: true, iptv_channel_count: 4 });
  assert.equal(dom.elements.get('iptvOpenBtn').title, 'Watch live TV · 4 channels');

  // 2. Seerr season pill pluralization in English
  const seerrShow = {
    media_type: 'tv',
    title: 'Andor',
    seasons: [
      { season_number: 1, name: 'Season 1', episode_count: 1 },
      { season_number: 2, name: 'Season 2', episode_count: 12 },
    ],
  };
  vm.runInContext(`__seerrVisible = true; __seerrDetailItem = ${JSON.stringify(seerrShow)}; _seerrRenderDetail(__seerrDetailItem);`, ctx);
  assert.match(dom.elements.get('seerrDetail').textContent, /Season 1 · 1 episode/);
  assert.match(dom.elements.get('seerrDetail').textContent, /Season 2 · 12 episodes/);

  // 3. Peers selection summary in English
  dom.elements.get('peersBackdrop').classList.add('hidden');
  ctx.window.relaytvPeers.open();
  await new Promise((r) => setImmediate(r));
  assert.equal(dom.elements.get('peersSubtitle').textContent, 'Now playing + 2 items');

  // 4. Switch live locale to Spanish -> IPTV title, Seerr detail, and Peers subtitle update immediately!
  await env.api.setUiLocale('es', { messages: esMessages, fetch: false });
  assert.equal(dom.elements.get('iptvOpenBtn').title, 'Ver TV en vivo · 4 canales');
  assert.match(dom.elements.get('seerrDetail').textContent, /Season 1 · 1 episodio/);
  assert.match(dom.elements.get('seerrDetail').textContent, /Season 2 · 12 episodios/);
  assert.equal(dom.elements.get('peersSubtitle').textContent, 'Reproduciendo + 2 elementos');
});

// --- Phase 5A/6A: CSS logical/RTL guards & structured API error codes -------

test('UI stylesheets use CSS logical properties and preserve RTL/LTR guards', () => {
  const uiDir = path.join(__dirname, '../../app/relaytv_app/static/ui');
  const appCss = fs.readFileSync(path.join(uiDir, 'app.css'), 'utf8');
  const jellyfinCss = fs.readFileSync(path.join(uiDir, 'jellyfin.css'), 'utf8');
  const plexCss = fs.readFileSync(path.join(uiDir, 'plex.css'), 'utf8');
  const iptvCss = fs.readFileSync(path.join(uiDir, 'iptv.css'), 'utf8');
  const seerrCss = fs.readFileSync(path.join(uiDir, 'seerr.css'), 'utf8');
  const peersCss = fs.readFileSync(path.join(uiDir, 'peers.css'), 'utf8');

  // Logical inline positioning & text alignment across stylesheets
  assert.match(appCss, /inset-inline-end:\s*0/);
  assert.match(appCss, /padding-inline:/);
  assert.match(appCss, /\.hdrActionLabel\s*\{[^}]*text-overflow:\s*ellipsis/);
  assert.match(iptvCss, /inset-inline-start:\s*16px/);
  assert.match(iptvCss, /padding-inline-start:\s*44px/);
  assert.match(iptvCss, /text-align:\s*end/);
  assert.match(jellyfinCss, /inset-inline-start|padding-inline-start|margin-inline-end/);
  assert.match(plexCss, /inset-inline-start|padding-inline|margin-inline|text-align:\s*start/);
  assert.match(peersCss, /padding-inline|margin-inline|text-align:\s*start/);

  // Explicit RTL direction overrides and LTR-locked codes/URLs
  assert.match(seerrCss, /html\[dir="rtl"\]/);
  assert.match(seerrCss, /\.seerrConnectCode\{[^}]*direction:ltr/);
});

test('_commandErrorDetail resolves error_code, error.code, and detail.code via RelayTVI18n and falls back to verbatim detail', async () => {
  const env = createFakeEnvironment({
    bootstrap: {
      locale: 'de',
      dir: 'ltr',
      messages: {
        'errors.upload_too_large': 'Datei überschreitet die maximale Größe',
        'errors.peer_unreachable': 'Gerät nicht erreichbar',
        'errors.invalid_url': 'Gültige http- oder https-URL eingeben',
        'errors.not_authorized': 'Nicht autorisiert — API-Token prüfen',
        'errors.command_failed_http': 'Befehl fehlgeschlagen (HTTP {status})',
      },
    },
  });

  const ctx = vm.createContext({
    console,
    Number,
    String,
    window: { RelayTVI18n: env.api },
  });
  vm.runInContext(extractAppFunction('_t'), ctx, { filename: 'app.js' });
  vm.runInContext(extractAppFunction('_commandErrorDetail'), ctx, { filename: 'app.js' });

  const makeRes = (status, payload) => ({
    ok: false,
    status,
    json: async () => payload,
  });

  // 1. Top-level error_code resolves via RelayTVI18n.t('errors.<code>')
  assert.equal(
    await ctx._commandErrorDetail(makeRes(413, {
      detail: 'Uploaded media exceeds configured storage size limit',
      error_code: 'upload_too_large',
    })),
    'Datei überschreitet die maximale Größe',
  );

  // 2. Nested error.code resolves via RelayTVI18n.t('errors.<code>')
  assert.equal(
    await ctx._commandErrorDetail(makeRes(502, {
      error: { code: 'peer_unreachable', message: 'Connection refused' },
    })),
    'Gerät nicht erreichbar',
  );

  // 3. Nested detail.code (e.g. Seerr structured detail) resolves via RelayTVI18n.t('errors.<code>')
  assert.equal(
    await ctx._commandErrorDetail(makeRes(400, {
      detail: { code: 'invalid_url', message: 'Bad URL' },
    })),
    'Gültige http- oder https-URL eingeben',
  );

  // 4. Unknown error_code falls back cleanly to verbatim payload.detail / message
  assert.equal(
    await ctx._commandErrorDetail(makeRes(409, {
      detail: 'No active playback for snapshot',
      error_code: 'unregistered_future_code',
    })),
    'No active playback for snapshot',
  );
  assert.equal(
    await ctx._commandErrorDetail(makeRes(400, {
      detail: { code: 'unregistered_code', message: 'Season already requested' },
    })),
    'Season already requested',
  );

  // 5. Missing/unparseable body falls back to localized HTTP status message
  assert.equal(
    await ctx._commandErrorDetail({
      ok: false,
      status: 503,
      json: async () => { throw new Error('not json'); },
    }),
    'Befehl fehlgeschlagen (HTTP 503)',
  );
});

test('setUiLocale ignores stale out-of-order catalog responses and stale rejections (de -> es -> en)', async () => {
  const deferred = new Map();
  const fetchMock = (url) => new Promise((resolve, reject) => {
    const match = /\/static\/locales\/([^.?]+)\.json/.exec(String(url));
    const code = match ? decodeURIComponent(match[1]) : String(url);
    deferred.set(code, { resolve, reject });
  });

  const env = createFakeEnvironment({
    bootstrap: {
      locale: 'en',
      dir: 'ltr',
      messages: { 'common.close': 'Close' },
      supported: [
        { code: 'en', native_name: 'English', dir: 'ltr', plural_rule: 'en' },
        { code: 'de', native_name: 'Deutsch', dir: 'ltr', plural_rule: 'de' },
        { code: 'es', native_name: 'Español', dir: 'ltr', plural_rule: 'es' },
        { code: 'ar', native_name: 'العربية', dir: 'rtl', plural_rule: 'ar' },
      ],
    },
    fetchImpl: fetchMock,
  });

  const btn = createFakeElement('button', { 'data-i18n': 'common.close' });
  env.elements.push(btn);

  const changeLog = [];
  env.api.onChange((ev) => changeLog.push(ev.locale));

  // Rapidly switch: de (slow) -> ar (slow, will reject) -> es (slow) -> en (cached, immediate)
  const pDe = env.api.setUiLocale('de');
  const pAr = env.api.setUiLocale('ar');
  const pEs = env.api.setUiLocale('es');
  const pEn = env.api.setUiLocale('en');

  const enRes = await pEn;
  assert.equal(enRes.locale, 'en');
  assert.equal(enRes.stale, undefined);
  assert.equal(env.api.getUiLocale(), 'en');
  assert.equal(btn.textContent, 'Close');

  // Now resolve the slower out-of-order fetches after 'en' already won.
  deferred.get('es').resolve({ ok: true, json: async () => ({ 'common.close': 'Cerrar' }) });
  deferred.get('ar').reject(new Error('network blip'));
  deferred.get('de').resolve({ ok: true, json: async () => ({ 'common.close': 'Schließen' }) });

  const [deRes, arRes, esRes] = await Promise.all([pDe, pAr, pEs]);
  assert.equal(deRes.stale, true);
  assert.equal(arRes.stale, true);
  assert.equal(esRes.stale, true);

  // Active state, DOM, direction, and change listeners must remain strictly on 'en'.
  assert.equal(env.api.getUiLocale(), 'en');
  assert.equal(env.documentElement.lang, 'en');
  assert.equal(env.documentElement.dir, 'ltr');
  assert.equal(btn.textContent, 'Close');
  assert.deepEqual(changeLog, ['en']);
});

test('_bootI18n preserves explicit ?lang= query override over saved localStorage preference', async () => {
  const setCalls = [];
  let applied = 0;
  const fakeApi = {
    normalizeLocale: i18nModule.normalizeLocale,
    getUiLocalePreference: () => 'de',
    getUiLocale: () => 'es',
    setUiLocale: async (tag) => { setCalls.push(tag); return { locale: tag }; },
    applyTranslations: () => { applied += 1; },
  };

  const ctx = vm.createContext({
    console,
    String,
    URLSearchParams,
    document: {},
    window: {
      RelayTVI18n: fakeApi,
      location: { search: '?lang=es' },
    },
  });
  vm.runInContext(extractAppFunction('_i18nApi'), ctx, { filename: 'app.js' });
  vm.runInContext(extractAppFunction('_bootI18n'), ctx, { filename: 'app.js' });

  await ctx._bootI18n();
  assert.deepEqual(setCalls, []);
  assert.equal(applied, 1);

  // Without ?lang=, saved localStorage preference reconciles when it disagrees with active locale.
  ctx.window.location.search = '';
  await ctx._bootI18n();
  assert.deepEqual(setCalls, ['de']);
});

// --- Review fix regression tests -------------------------------------------

test('all UI stylesheets have balanced braces and mobile .fieldGrid2 stays inside @media', () => {
  const uiDir = path.join(__dirname, '../../app/relaytv_app/static/ui');
  const cssFiles = fs.readdirSync(uiDir).filter((f) => f.endsWith('.css')).sort();
  assert.ok(cssFiles.length >= 6);

  for (const file of cssFiles) {
    const raw = fs.readFileSync(path.join(uiDir, file), 'utf8');
    // Strip CSS comments and quoted strings before walking brace depth.
    const clean = raw
      .replace(/\/\*[\s\S]*?\*\//g, '')
      .replace(/"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'/g, '""');
    let depth = 0;
    const lines = clean.split(/\r?\n/);
    let mobileFieldGridDepth = null;
    for (let i = 0; i < lines.length; i += 1) {
      const line = lines[i];
      if (file === 'app.css' && line.includes('.fieldGrid2{') && lines[i + 1] && lines[i + 1].includes('grid-template-columns: 1fr')) {
        mobileFieldGridDepth = depth;
      }
      for (const ch of line) {
        if (ch === '{') depth += 1;
        else if (ch === '}') {
          depth -= 1;
          assert.ok(depth >= 0, `${file}:${i + 1} has an unmatched closing brace`);
        }
      }
    }
    assert.equal(depth, 0, `${file} ended with unclosed brace depth=${depth}`);
    if (file === 'app.css') {
      assert.ok(mobileFieldGridDepth !== null && mobileFieldGridDepth >= 1,
        `expected mobile .fieldGrid2 rule inside @media, found depth=${mobileFieldGridDepth}`);
    }
  }
});

test('setUiLocale falls back to en on unsupported explicit tag and lazily populates fallbackMessages from en.json', async () => {
  const requested = [];
  const catalogs = {
    en: { 'common.close': 'Close', 'common.only_in_en': 'English Fallback' },
    es: { 'common.close': 'Cerrar', 'common.only_in_en': 'English Fallback' },
    de: { 'common.close': 'Schließen' }, // Partial catalog missing common.only_in_en
  };
  const env = createFakeEnvironment({
    bootstrap: {
      locale: 'es',
      dir: 'ltr',
      messages: catalogs.es,
      supported: [
        { code: 'en', native_name: 'English', dir: 'ltr', plural_rule: 'en' },
        { code: 'es', native_name: 'Español', dir: 'ltr', plural_rule: 'es' },
        { code: 'de', native_name: 'Deutsch', dir: 'ltr', plural_rule: 'de' },
      ],
    },
    fetchImpl: async (url) => {
      requested.push(String(url));
      const match = /\/static\/locales\/([^.?]+)\.json/.exec(String(url));
      const code = match ? decodeURIComponent(match[1]) : '';
      if (!catalogs[code]) {
        return { ok: false, status: 404, async json() { return {}; } };
      }
      return { ok: true, async json() { return catalogs[code]; } };
    },
  });

  // 1. Unsupported explicit tag ('it-IT') resolves to 'en' instead of requesting it-IT.json (404).
  const itRes = await env.api.setUiLocale('it-IT');
  assert.equal(itRes.locale, 'en');
  assert.equal(env.api.getUiLocale(), 'en');
  assert.ok(!requested.some((u) => u.includes('it-IT')), `unexpected fetch for unsupported locale: ${requested}`);
  assert.equal(env.api.t('common.only_in_en'), 'English Fallback');

  // 2. Fresh SSR boot on non-English ('es') switching to partial 'de' lazily loads en.json fallback.
  requested.length = 0;
  const nonEnBoot = createFakeEnvironment({
    bootstrap: {
      locale: 'es',
      dir: 'ltr',
      messages: catalogs.es,
      supported: [
        { code: 'en', native_name: 'English', dir: 'ltr', plural_rule: 'en' },
        { code: 'es', native_name: 'Español', dir: 'ltr', plural_rule: 'es' },
        { code: 'de', native_name: 'Deutsch', dir: 'ltr', plural_rule: 'de' },
      ],
    },
    fetchImpl: async (url) => {
      requested.push(String(url));
      const match = /\/static\/locales\/([^.?]+)\.json/.exec(String(url));
      const code = match ? decodeURIComponent(match[1]) : '';
      return { ok: Boolean(catalogs[code]), async json() { return catalogs[code] || {}; } };
    },
  });

  const deRes = await nonEnBoot.api.setUiLocale('de');
  assert.equal(deRes.locale, 'de');
  assert.ok(requested.some((u) => u.includes('/en.json')), `expected lazy en.json fetch: ${requested}`);
  assert.equal(nonEnBoot.api.t('common.close'), 'Schließen');
  assert.equal(nonEnBoot.api.t('common.only_in_en'), 'English Fallback');
});

test('changing #setUiLocale does not mark __settingsDirty while changing #setDeviceLocale does', () => {
  const listeners = new Map();
  const makeNode = (id, tagName = 'DIV') => ({
    id,
    tagName,
    classList: { contains: () => false, add() {}, remove() {}, toggle() {} },
    addEventListener(evt, fn) {
      if (!listeners.has(evt)) listeners.set(evt, []);
      listeners.get(evt).push(fn);
    },
    getAttribute: () => null,
    setAttribute() {},
  });
  const bd = makeNode('settingsBackdrop', 'DIV');
  const uiSel = makeNode('setUiLocale', 'SELECT');
  const devSel = makeNode('setDeviceLocale', 'SELECT');
  const noopBtn = makeNode('noopBtn', 'BUTTON');
  const byId = new Map([
    ['settingsBackdrop', bd],
    ['setUiLocale', uiSel],
    ['setDeviceLocale', devSel],
    ['settingsBtn', noopBtn],
    ['settingsCloseBtn', noopBtn],
    ['settingsCancelBtn', noopBtn],
    ['settingsSaveBtn', noopBtn],
  ]);

  const ctx = vm.createContext({
    console,
    Array,
    String,
    Object,
    __activeSettingsTab: 'device',
    __settingsDirty: false,
    document: { getElementById: (id) => byId.get(id) || null, querySelectorAll: () => [] },
    window: { addEventListener() {} },
    openSettings() {},
    closeSettings() {},
    _selectSettingsTab() {},
  });
  vm.runInContext(extractAppFunction('bindSettingsUi'), ctx, { filename: 'app.js' });
  ctx.bindSettingsUi();

  const changeHandlers = listeners.get('change') || [];
  assert.ok(changeHandlers.length >= 1);

  // Remote browser-local select must leave __settingsDirty === false.
  changeHandlers.forEach((fn) => fn({ target: uiSel }));
  assert.equal(ctx.__settingsDirty, false);

  // Server-persisted TV locale select must flip __settingsDirty === true.
  changeHandlers.forEach((fn) => fn({ target: devSel }));
  assert.equal(ctx.__settingsDirty, true);
});

test('_bootI18n handles ?lang=auto override and skips redundant fetch for regional localStorage match', async () => {
  const calls = [];
  const baseEnv = createFakeEnvironment({
    bootstrap: {
      locale: 'es',
      dir: 'ltr',
      messages: { 'common.close': 'Cerrar' },
      supported: [
        { code: 'en', native_name: 'English', dir: 'ltr', plural_rule: 'en' },
        { code: 'es', native_name: 'Español', dir: 'ltr', plural_rule: 'es' },
        { code: 'de', native_name: 'Deutsch', dir: 'ltr', plural_rule: 'de' },
      ],
    },
  });
  const wrappedApi = Object.assign({}, baseEnv.api, {
    getUiLocalePreference: () => 'es-419',
    getUiLocale: () => 'es',
    setUiLocale: async (tag, opts) => { calls.push({ tag, opts }); return { locale: tag }; },
    applyTranslations: () => {},
  });

  const ctx = vm.createContext({
    console,
    String,
    URLSearchParams,
    document: {},
    window: {
      RelayTVI18n: wrappedApi,
      location: { search: '' },
    },
  });
  vm.runInContext(extractAppFunction('_i18nApi'), ctx, { filename: 'app.js' });
  vm.runInContext(extractAppFunction('_bootI18n'), ctx, { filename: 'app.js' });

  // Regional preference 'es-419' resolves to already-active 'es' -> zero redundant fetch.
  await ctx._bootI18n();
  assert.deepEqual(calls, []);

  // Explicit ?lang=auto overrides saved preference without persisting 'auto' over localStorage.
  ctx.window.location.search = '?lang=auto';
  await ctx._bootI18n();
  assert.deepEqual(JSON.parse(JSON.stringify(calls)), [{ tag: 'auto', opts: { persist: false } }]);
});

test('syncBrowseLaunchButtons, _uploadBadge, and renderIdlePanelSettings localize copy cleanly', () => {
  const env = createFakeEnvironment({
    bootstrap: {
      locale: 'es',
      dir: 'ltr',
      messages: {
        'header.browse_libraries_aria': 'Explorar bibliotecas multimedia',
        'history.badge_uploaded': 'Subido',
        'history.badge_removed': 'Eliminado',
        'settings.weather': 'Clima',
        'settings.idle_panel_weather_desc': 'Actual + pronóstico breve',
        'settings.idle_card_layout': 'Diseño de tarjeta',
        'settings.idle_layout_split': 'dividido',
        'settings.idle_layout_minimal': 'mínimo',
      },
    },
  });
  function mkDomNode(tag = 'div') {
    const attrs = new Map();
    const children = [];
    const classes = new Set();
    return {
      tagName: tag.toUpperCase(),
      value: '',
      title: '',
      disabled: false,
      textContent: '',
      innerHTML: '',
      children,
      classList: {
        add: (...cs) => cs.forEach((c) => classes.add(c)),
        remove: (...cs) => cs.forEach((c) => classes.delete(c)),
        toggle: (c, f) => (f ? classes.add(c) : classes.delete(c)),
        contains: (c) => classes.has(c),
      },
      setAttribute: (k, v) => attrs.set(k, String(v)),
      getAttribute: (k) => (attrs.has(k) ? attrs.get(k) : null),
      appendChild: (c) => { children.push(c); return c; },
    };
  }
  const jfBtn = mkDomNode('button');
  const plexBtn = mkDomNode('button');
  const host = mkDomNode('div');
  const byId = new Map([
    ['jellyfinOpenBtn', jfBtn],
    ['plexOpenBtn', plexBtn],
    ['setIdlePanels', host],
  ]);

  const ctx = vm.createContext({
    console,
    Object,
    String,
    __jfLaunchVisible: true,
    __plexReady: false,
    IDLE_PANEL_CATALOG: {
      weather: { title: 'Weather', desc: 'Current + short outlook', layouts: ['split', 'minimal'] },
    },
    document: {
      getElementById: (id) => byId.get(id) || null,
      createElement: (tag) => mkDomNode(tag),
    },
    window: { RelayTVI18n: env.api },
  });
  vm.runInContext(extractAppFunction('_t'), ctx, { filename: 'app.js' });
  vm.runInContext(extractAppFunction('syncBrowseLaunchButtons'), ctx, { filename: 'app.js' });
  vm.runInContext(extractAppFunction('_uploadBadge'), ctx, { filename: 'app.js' });
  vm.runInContext(extractAppFunction('renderIdlePanelSettings'), ctx, { filename: 'app.js' });

  ctx.syncBrowseLaunchButtons();
  assert.equal(jfBtn.title, 'Explorar bibliotecas multimedia');
  assert.equal(jfBtn.getAttribute('aria-label'), 'Explorar bibliotecas multimedia');
  assert.equal(jfBtn.getAttribute('data-i18n-aria-label'), 'header.browse_libraries_aria');

  assert.equal(ctx._uploadBadge({ provider: 'upload', available: true }), '<span class="mediaBadge">Subido</span>');
  assert.equal(ctx._uploadBadge({ provider: 'upload', available: false }), '<span class="mediaBadge unavailable">Eliminado</span>');

  ctx.renderIdlePanelSettings({ weather: { enabled: true, layout: 'split' } });
  const renderedRow = host.children[0];
  assert.ok(renderedRow.innerHTML.includes('Clima'));
  assert.ok(renderedRow.innerHTML.includes('Actual + pronóstico breve'));
  assert.equal(renderedRow.children[0].textContent, 'Diseño de tarjeta');
  assert.deepEqual(
    renderedRow.children[1].children.map((o) => [o.value, o.textContent]),
    [['split', 'dividido'], ['minimal', 'mínimo']],
  );
});

test('Hebrew: legacy iw alias, RTL, and one/two/other plurals', () => {
  assert.equal(i18nModule.normalizeLocale('iw'), 'he');
  assert.equal(i18nModule.normalizeLocale('iw-IL'), 'he-IL');

  const heEnv = createFakeEnvironment({
    bootstrap: {
      locale: 'he',
      dir: 'rtl',
      messages: {
        'queue.count_one': '{count} פריט',
        'queue.count_two': '{count} פריטים (שני)',
        'queue.count_other': '{count} פריטים',
      },
    },
  });
  assert.equal(heEnv.api.isRtl('he'), true);
  assert.equal(heEnv.api.isRtl('iw-IL'), true);
  assert.equal(heEnv.api.t('queue.count', { count: 1 }), '1 פריט');
  assert.equal(heEnv.api.t('queue.count', { count: 2 }), '2 פריטים (שני)');
  assert.equal(heEnv.api.t('queue.count', { count: 5 }), '5 פריטים');
});
