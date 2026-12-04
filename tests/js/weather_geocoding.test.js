'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const UI_DIR = path.join(__dirname, '../../app/relaytv_app/static/ui');
const APP_JS = fs.readFileSync(path.join(UI_DIR, 'app.js'), 'utf8');
const I18N_JS = fs.readFileSync(path.join(UI_DIR, 'i18n.js'), 'utf8');

function extractFunction(source, name){
  for(const prefix of [`async function ${name}(`, `function ${name}(`]){
    const start = source.indexOf(prefix);
    if(start === -1) continue;
    let depth = 0;
    let seenBody = false;
    for(let i = start; i < source.length; i++){
      const ch = source[i];
      if(ch === '{'){
        depth++;
        seenBody = true;
      }else if(ch === '}'){
        depth--;
        if(seenBody && depth === 0) return source.slice(start, i + 1);
      }
    }
  }
  throw new Error(`Function not found: ${name}`);
}

const GEOCODE_SOURCE = extractFunction(APP_JS, 'geocodeWeatherCity');

function makeSandbox({relaytvI18n = null, docLang = '', fetchImpl} = {}){
  const urls = [];
  const context = vm.createContext({
    Array,
    Number,
    String,
    encodeURIComponent,
    fetch: async(url, opts) => {
      urls.push({url: String(url), opts});
      return fetchImpl(String(url), opts);
    },
    document: {
      documentElement: {lang: docLang},
    },
    window: relaytvI18n ? {RelayTVI18n: relaytvI18n} : {},
  });
  if(relaytvI18n) context.RelayTVI18n = relaytvI18n;
  vm.runInContext(GEOCODE_SOURCE, context, {filename: 'app.js'});
  return {
    urls,
    geocode: query => context.geocodeWeatherCity(query),
  };
}

test('geocodeWeatherCity sends primary language subtag for de, ja, pt-BR, and he/iw', async() => {
  const cases = [
    [{getUiLocale: () => 'de-DE'}, 'München', 'de', {name: 'München', admin1: 'Bayern', country: 'Deutschland', latitude: 48.1374, longitude: 11.5755}],
    [{getUiLocale: () => 'ja'}, '東京', 'ja', {name: '東京都', country: '日本', latitude: 35.6895, longitude: 139.6917}],
    [{getUiLocale: () => 'pt-BR'}, 'São Paulo', 'pt', {name: 'São Paulo', admin1: 'São Paulo', country: 'Brasil', latitude: -23.5475, longitude: -46.6361}],
    [{getUiLocale: () => 'iw-IL'}, 'ירושלים', 'he', {name: 'ירושלים', country: 'ישראל', latitude: 31.769, longitude: 35.2163}],
  ];

  for(const [i18nStub, query, expectedLang, hit] of cases){
    const sb = makeSandbox({
      relaytvI18n: i18nStub,
      fetchImpl: async() => ({
        ok: true,
        json: async() => ({results: [hit]}),
      }),
    });
    const resolved = await sb.geocode(query);
    assert.equal(sb.urls.length, 1);
    const parsed = new URL(sb.urls[0].url);
    assert.equal(parsed.searchParams.get('language'), expectedLang);
    assert.equal(parsed.searchParams.get('name'), query);
    assert.equal(resolved.latitude, hit.latitude);
    assert.equal(resolved.longitude, hit.longitude);
  }
});

test('geocodeWeatherCity falls back to language=en when non-English Open-Meteo results are empty', async() => {
  const i18nCtx = vm.createContext({
    RELAYTV_I18N: {
      locale: 'he',
      supported: [
        {code: 'en', native_name: 'English', dir: 'ltr', plural_rule: 'en'},
        {code: 'he', native_name: 'עברית', dir: 'rtl', plural_rule: 'he'},
      ],
      messages: {},
    },
  });
  i18nCtx.window = i18nCtx;
  i18nCtx.globalThis = i18nCtx;
  vm.runInContext(I18N_JS, i18nCtx, {filename: 'i18n.js'});

  const sb = makeSandbox({
    relaytvI18n: i18nCtx.RelayTVI18n,
    fetchImpl: async url => {
      const lang = new URL(url).searchParams.get('language');
      if(lang === 'he'){
        return {ok: true, json: async() => ({results: []})};
      }
      assert.equal(lang, 'en');
      return {
        ok: true,
        json: async() => ({
          results: [{name: 'Chicago', admin1: 'Illinois', country: 'United States', latitude: 41.85, longitude: -87.65}],
        }),
      };
    },
  });

  const resolved = await sb.geocode('Chicago');
  assert.equal(sb.urls.length, 2);
  assert.equal(new URL(sb.urls[0].url).searchParams.get('language'), 'he');
  assert.equal(new URL(sb.urls[1].url).searchParams.get('language'), 'en');
  assert.deepEqual(JSON.parse(JSON.stringify(resolved)), {
    latitude: 41.85,
    longitude: -87.65,
    location_name: 'Chicago, Illinois, United States',
  });
});

test('geocodeWeatherCity does not double-fetch when active language is already en or invalid', async() => {
  for(const badLocale of ['en', 'x-pseudo', 'auto', '../bad']){
    const sb = makeSandbox({
      relaytvI18n: {getUiLocale: () => badLocale},
      fetchImpl: async() => ({ok: true, json: async() => ({})}),
    });
    const resolved = await sb.geocode('Nowhere');
    assert.equal(resolved, null);
    assert.equal(sb.urls.length, 1);
    assert.equal(new URL(sb.urls[0].url).searchParams.get('language'), 'en');
  }
});
