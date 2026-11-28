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
