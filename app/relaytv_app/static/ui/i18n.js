// SPDX-License-Identifier: GPL-3.0-only
// Zero-build internationalization (i18n) runtime for RelayTV browser surfaces.
//
// Reads initial server-injected state from `window.RELAYTV_I18N`, exposes
// `window.RelayTVI18n` and global shorthand `window.t`, and exports the API
// via CommonJS when loaded under Node's test runner.
//
// Security invariant: `applyTranslations()` ONLY writes via `textContent` and
// `setAttribute()` — never `innerHTML` — so interpolated media titles or
// catalog strings cannot inject markup.
(function exposeRelayTVI18n(root, factory){
  const api = factory(root);
  if(typeof module === 'object' && module.exports) module.exports = api;
  if(root){
    root.RelayTVI18n = api;
    root.t = api.t;
  }
})(typeof globalThis !== 'undefined' ? globalThis : this, function buildRelayTVI18n(globalRoot){
  'use strict';

  const DEFAULT_LOCALE = 'en';
  const AUTO_LOCALE = 'auto';
  const PSEUDO_LOCALE = 'x-pseudo';
  const STORAGE_KEY = 'relaytv_ui_locale';
  const COOKIE_NAME = 'relaytv_lang';
  const CLOCK_FORMATS = new Set(['auto', '12h', '24h']);

  const RTL_LANGUAGES = new Set([
    'ar', 'dv', 'fa', 'he', 'ku', 'ps', 'sd', 'ug', 'ur', 'yi',
  ]);
  const RTL_SCRIPTS = new Set(['Arab', 'Hebr', 'Syrc', 'Thaa']);
  const LANGUAGE_ALIASES = { in: 'id', iw: 'he', ji: 'yi' };
  const ZH_SCRIPT_BY_REGION = {
    CN: 'Hans',
    SG: 'Hans',
    TW: 'Hant',
    HK: 'Hant',
    MO: 'Hant',
  };

  const LANG_RE = /^[A-Za-z]{2,3}$/;
  const SCRIPT_RE = /^[A-Za-z]{4}$/;
  const REGION_RE = /^(?:[A-Za-z]{2}|[0-9]{3})$/;
  const VARIANT_RE = /^(?:[A-Za-z0-9]{5,8}|[0-9][A-Za-z0-9]{3})$/;
  const PLACEHOLDER_RE = /\{([A-Za-z0-9_]+)\}/g;

  function parseBcp47Parts(value){
    if(value === null || value === undefined || typeof value === 'boolean') return null;
    const raw = String(value).trim();
    if(!raw || raw.length > 35) return null;
    if(/[\/\\\x00\r\n\t\s]/.test(raw) || raw.includes('..')) return null;
    const cleaned = raw.replace(/_/g, '-');
    if(cleaned.toLowerCase() === PSEUDO_LOCALE){
      return { tag: PSEUDO_LOCALE, parts: [PSEUDO_LOCALE] };
    }
    const rawParts = cleaned.split('-');
    if(!rawParts.length || rawParts.some((p) => !p)) return null;
    if(!LANG_RE.test(rawParts[0])) return null;
    const rawLang = rawParts[0].toLowerCase();
    const lang = LANGUAGE_ALIASES[rawLang] || rawLang;

    let idx = 1;
    let script = '';
    let region = '';
    const variants = [];

    if(idx < rawParts.length && SCRIPT_RE.test(rawParts[idx])){
      const s = rawParts[idx].toLowerCase();
      script = s.charAt(0).toUpperCase() + s.slice(1);
      idx += 1;
    }
    if(idx < rawParts.length && REGION_RE.test(rawParts[idx])){
      region = rawParts[idx].toUpperCase();
      idx += 1;
    }
    while(idx < rawParts.length){
      const part = rawParts[idx];
      if(!VARIANT_RE.test(part)) return null;
      const variant = part.toLowerCase();
      if(variants.includes(variant)) return null;
      variants.push(variant);
      idx += 1;
    }

    if(lang === 'zh' && !script && Object.prototype.hasOwnProperty.call(ZH_SCRIPT_BY_REGION, region) && !variants.length){
      script = ZH_SCRIPT_BY_REGION[region];
      region = '';
    }

    const parts = [lang];
    if(script) parts.push(script);
    if(region) parts.push(region);
    for(const variant of variants) parts.push(variant);
    return { tag: parts.join('-'), parts };
  }

  function normalizeLocale(value, options){
    const opts = (options && typeof options === 'object') ? options : {};
    const allowAuto = opts.allowAuto !== false;
    const fallback = typeof opts.defaultValue === 'string' ? opts.defaultValue : '';
    if(value === null || value === undefined || typeof value === 'boolean') return fallback;
    const raw = String(value).trim();
    if(!raw) return fallback;
    if(raw.toLowerCase() === AUTO_LOCALE) return allowAuto ? AUTO_LOCALE : fallback;
    const parsed = parseBcp47Parts(raw);
    return parsed ? parsed.tag : fallback;
  }

  function normalizeClockFormat(value){
    if(value === null || value === undefined || typeof value === 'boolean') return 'auto';
    const raw = String(value).trim().toLowerCase();
    return CLOCK_FORMATS.has(raw) ? raw : 'auto';
  }

  function localeChainWithoutDefault(tag){
    const parsed = parseBcp47Parts(tag);
    if(!parsed) return [];
    if(parsed.tag === PSEUDO_LOCALE) return [PSEUDO_LOCALE];
    const parts = parsed.parts;
    const lang = parts[0];
    const script = parts.length > 1 && SCRIPT_RE.test(parts[1]) ? parts[1] : '';
    const regionIdx = script ? 2 : 1;
    const region = parts.length > regionIdx && REGION_RE.test(parts[regionIdx]) ? parts[regionIdx] : '';

    const chain = [];
    function add(candidate){
      if(candidate && !chain.includes(candidate)) chain.push(candidate);
    }
    add(parsed.tag);
    if(script && region) add(`${lang}-${script}-${region}`);
    if(script) add(`${lang}-${script}`);
    if(region && !script) add(`${lang}-${region}`);
    add(lang);
    return chain;
  }

  function resolveLocaleChain(tag){
    const chain = localeChainWithoutDefault(tag);
    if(!chain.includes(DEFAULT_LOCALE)) chain.push(DEFAULT_LOCALE);
    return chain;
  }

  function isRtlTag(locale){
    const parsed = parseBcp47Parts(locale);
    if(!parsed || parsed.tag === PSEUDO_LOCALE) return false;
    if(RTL_LANGUAGES.has(parsed.parts[0])) return true;
    if(parsed.parts.length > 1 && RTL_SCRIPTS.has(parsed.parts[1])) return true;
    return false;
  }

  function formatTemplate(template, vars){
    if(!vars || typeof vars !== 'object' || typeof template !== 'string' || !template.includes('{')){
      return String(template ?? '');
    }
    return template.replace(PLACEHOLDER_RE, (full, name) => {
      if(Object.prototype.hasOwnProperty.call(vars, name) && vars[name] !== undefined && vars[name] !== null){
        return String(vars[name]);
      }
      return full;
    });
  }

  function matchSupportedLocale(tag, supportedCodes){
    const chain = localeChainWithoutDefault(tag);
    if(!chain.length) return null;
    const byLower = new Map();
    const byBase = new Map();
    for(const rawCode of supportedCodes){
      const code = normalizeLocale(rawCode, { allowAuto: false });
      if(!code) continue;
      const lower = code.toLowerCase();
      if(!byLower.has(lower)){
        byLower.set(lower, code);
        const base = code.split('-')[0].toLowerCase();
        if(!byBase.has(base)) byBase.set(base, code);
      }
    }
    for(const candidate of chain){
      const hit = byLower.get(candidate.toLowerCase());
      if(hit) return hit;
    }
    const baseLang = chain[chain.length - 1].split('-')[0].toLowerCase();
    return byBase.get(baseLang) || null;
  }

  function createI18n(options){
    const opts = (options && typeof options === 'object') ? options : {};
    const envWindow = opts.window || (typeof globalRoot === 'object' ? globalRoot : null);
    const envDocument = opts.document || (envWindow && envWindow.document) || null;
    const envStorage = opts.storage !== undefined
      ? opts.storage
      : (() => {
        try{ return envWindow && envWindow.localStorage ? envWindow.localStorage : null; }
        catch(_err){ return null; }
      })();
    const envNavigator = opts.navigator || (envWindow && envWindow.navigator) || null;
    const envFetch = opts.fetch || (envWindow && typeof envWindow.fetch === 'function' ? envWindow.fetch.bind(envWindow) : null);

    const bootstrap = (opts.bootstrap && typeof opts.bootstrap === 'object')
      ? opts.bootstrap
      : (envWindow && envWindow.RELAYTV_I18N && typeof envWindow.RELAYTV_I18N === 'object'
        ? envWindow.RELAYTV_I18N
        : {});

    let activeLocale = normalizeLocale(bootstrap.locale, { allowAuto: false, defaultValue: DEFAULT_LOCALE });
    let clockFormat = normalizeClockFormat(bootstrap.clock_format);
    let assetVersion = bootstrap.asset_version !== undefined && bootstrap.asset_version !== null
      ? String(bootstrap.asset_version)
      : '';
    let supported = Array.isArray(bootstrap.supported) && bootstrap.supported.length
      ? bootstrap.supported.map((entry) => ({
        code: normalizeLocale(entry && entry.code, { allowAuto: false }) || DEFAULT_LOCALE,
        native_name: String((entry && entry.native_name) || (entry && entry.code) || 'English'),
        dir: (entry && entry.dir === 'rtl') ? 'rtl' : (isRtlTag(entry && entry.code) ? 'rtl' : 'ltr'),
        plural_rule: String((entry && entry.plural_rule) || DEFAULT_LOCALE),
      }))
      : [{ code: DEFAULT_LOCALE, native_name: 'English', dir: 'ltr', plural_rule: DEFAULT_LOCALE }];

    const catalogCache = new Map();
    const pluralRulesCache = new Map();
    const displayNamesCache = new Map();
    const listeners = new Set();
    let switchSeq = 0;

    let activeMessages = (bootstrap.messages && typeof bootstrap.messages === 'object')
      ? Object.assign({}, bootstrap.messages)
      : {};
    let fallbackMessages = activeLocale === DEFAULT_LOCALE ? Object.assign({}, activeMessages) : {};
    if(Object.keys(activeMessages).length){
      catalogCache.set(activeLocale, Object.assign({}, activeMessages));
    }

    function getSupportedLocales(){
      return supported.map((entry) => Object.assign({}, entry));
    }

    function supportedCodes(){
      return supported.map((entry) => entry.code);
    }

    function isRtl(locale){
      const target = normalizeLocale(locale !== undefined ? locale : activeLocale, { allowAuto: false });
      if(!target || target === PSEUDO_LOCALE) return false;
      const entry = supported.find((item) => item.code.toLowerCase() === target.toLowerCase());
      if(entry) return entry.dir === 'rtl';
      return isRtlTag(target);
    }

    function getPluralCategory(locale, count){
      const target = (locale === PSEUDO_LOCALE || !locale) ? DEFAULT_LOCALE : locale;
      let rules = pluralRulesCache.get(target);
      if(!rules){
        try{
          rules = new Intl.PluralRules(target);
        }catch(_err){
          rules = new Intl.PluralRules(DEFAULT_LOCALE);
        }
        pluralRulesCache.set(target, rules);
      }
      try{
        return rules.select(count);
      }catch(_err){
        return count === 1 ? 'one' : 'other';
      }
    }

    function lookupTemplate(key, vars){
      const hasCount = vars && typeof vars === 'object'
        && typeof vars.count === 'number'
        && Number.isFinite(vars.count);

      if(hasCount){
        const cat = getPluralCategory(activeLocale, vars.count);
        const activeExact = activeMessages[`${key}_${cat}`];
        if(typeof activeExact === 'string' && activeExact !== '') return activeExact;
        const activeOther = activeMessages[`${key}_other`];
        if(typeof activeOther === 'string' && activeOther !== '') return activeOther;
        const activeBase = activeMessages[key];
        if(typeof activeBase === 'string' && activeBase !== '') return activeBase;

        const enCat = getPluralCategory(DEFAULT_LOCALE, vars.count);
        const enExact = fallbackMessages[`${key}_${enCat}`];
        if(typeof enExact === 'string' && enExact !== '') return enExact;
        const enOther = fallbackMessages[`${key}_other`];
        if(typeof enOther === 'string' && enOther !== '') return enOther;
        const enBase = fallbackMessages[key];
        if(typeof enBase === 'string' && enBase !== '') return enBase;
        return null;
      }

      const direct = activeMessages[key];
      if(typeof direct === 'string' && direct !== '') return direct;
      const fallback = fallbackMessages[key];
      if(typeof fallback === 'string' && fallback !== '') return fallback;
      return null;
    }

    function t(key, vars){
      if(typeof key !== 'string' || !key) return '';
      const template = lookupTemplate(key, vars);
      if(template === null) return key;
      return formatTemplate(template, vars);
    }

    function applyElementTranslations(el){
      if(!el || typeof el.getAttribute !== 'function') return;
      const textKey = el.getAttribute('data-i18n');
      if(textKey){
        let vars = undefined;
        const rawVars = el.getAttribute('data-i18n-vars');
        if(rawVars){
          try{
            const parsed = JSON.parse(rawVars);
            if(parsed && typeof parsed === 'object') vars = parsed;
          }catch(_err){
            vars = undefined;
          }
        }
        el.textContent = t(textKey, vars);
      }
      const titleKey = el.getAttribute('data-i18n-title');
      if(titleKey){
        el.setAttribute('title', t(titleKey));
      }
      const ariaKey = el.getAttribute('data-i18n-aria-label');
      if(ariaKey){
        el.setAttribute('aria-label', t(ariaKey));
      }
      const placeholderKey = el.getAttribute('data-i18n-placeholder');
      if(placeholderKey){
        el.setAttribute('placeholder', t(placeholderKey));
      }
    }

    function applyTranslations(rootNode){
      const target = rootNode || envDocument;
      if(!target) return;
      if(typeof target.getAttribute === 'function'){
        applyElementTranslations(target);
      }
      if(typeof target.querySelectorAll === 'function'){
        const nodes = target.querySelectorAll(
          '[data-i18n],[data-i18n-title],[data-i18n-aria-label],[data-i18n-placeholder]'
        );
        for(const node of nodes){
          applyElementTranslations(node);
        }
      }
    }

    function syncDocumentDirection(locale){
      if(!envDocument || !envDocument.documentElement) return;
      const dir = isRtl(locale) ? 'rtl' : 'ltr';
      envDocument.documentElement.lang = locale;
      envDocument.documentElement.dir = dir;
      if(typeof envDocument.documentElement.setAttribute === 'function'){
        envDocument.documentElement.setAttribute('lang', locale);
        envDocument.documentElement.setAttribute('dir', dir);
      }
    }

    function getUiLocale(){
      return activeLocale;
    }

    function getClockFormat(){
      return clockFormat;
    }

    function getUiLocalePreference(){
      if(!envStorage || typeof envStorage.getItem !== 'function') return AUTO_LOCALE;
      try{
        const stored = envStorage.getItem(STORAGE_KEY);
        return normalizeLocale(stored, { allowAuto: true, defaultValue: AUTO_LOCALE }) || AUTO_LOCALE;
      }catch(_err){
        return AUTO_LOCALE;
      }
    }

    function writeLocalePreference(preference){
      if(envStorage && typeof envStorage.setItem === 'function'){
        try{
          if(preference === AUTO_LOCALE && typeof envStorage.removeItem === 'function'){
            envStorage.setItem(STORAGE_KEY, AUTO_LOCALE);
          }else{
            envStorage.setItem(STORAGE_KEY, preference);
          }
        }catch(_err){
          // Ignore storage quota / privacy mode errors.
        }
      }
      if(envDocument){
        try{
          if(preference === AUTO_LOCALE){
            envDocument.cookie = `${COOKIE_NAME}=; Path=/; SameSite=Lax; Max-Age=0`;
          }else{
            envDocument.cookie = `${COOKIE_NAME}=${encodeURIComponent(preference)}; Path=/; SameSite=Lax; Max-Age=31536000`;
          }
        }catch(_err){
          // Ignore non-writable cookie shims.
        }
      }
    }

    function resolveAutoLocale(deviceLocale){
      const codes = supportedCodes();
      const navLangs = [];
      if(envNavigator){
        if(Array.isArray(envNavigator.languages)){
          for(const item of envNavigator.languages){
            if(item) navLangs.push(item);
          }
        }
        if(envNavigator.language) navLangs.push(envNavigator.language);
      }
      for(const candidate of navLangs){
        const hit = matchSupportedLocale(candidate, codes);
        if(hit) return hit;
      }
      if(deviceLocale){
        const hit = matchSupportedLocale(deviceLocale, codes);
        if(hit) return hit;
      }
      return DEFAULT_LOCALE;
    }

    function catalogUrl(locale){
      const suffix = assetVersion ? `?v=${encodeURIComponent(assetVersion)}` : '';
      return `/static/locales/${encodeURIComponent(locale)}.json${suffix}`;
    }

    async function fetchCatalog(locale){
      if(catalogCache.has(locale)) return catalogCache.get(locale);
      if(!envFetch) return null;
      const response = await envFetch(catalogUrl(locale), { cache: 'default' });
      if(!response || !response.ok){
        throw new Error(`Failed to load locale catalog: ${locale}`);
      }
      const data = await response.json();
      if(!data || typeof data !== 'object'){
        throw new Error(`Invalid locale catalog JSON: ${locale}`);
      }
      catalogCache.set(locale, Object.assign({}, data));
      return data;
    }

    function resolveSupportedLocale(tag, resolveOpts){
      const cfg = (resolveOpts && typeof resolveOpts === 'object') ? resolveOpts : {};
      const pref = normalizeLocale(tag, { allowAuto: true, defaultValue: AUTO_LOCALE }) || AUTO_LOCALE;
      if(pref === AUTO_LOCALE) return resolveAutoLocale(cfg.deviceLocale);
      const codes = supportedCodes();
      if(pref === PSEUDO_LOCALE){
        return codes.includes(PSEUDO_LOCALE) ? PSEUDO_LOCALE : DEFAULT_LOCALE;
      }
      return matchSupportedLocale(pref, codes) || DEFAULT_LOCALE;
    }

    async function setUiLocale(tag, setOpts){
      const seq = ++switchSeq;
      const cfg = (setOpts && typeof setOpts === 'object') ? setOpts : {};
      const preference = normalizeLocale(tag, { allowAuto: true, defaultValue: AUTO_LOCALE }) || AUTO_LOCALE;
      const codes = supportedCodes();
      let targetLocale;
      if(cfg.messages && typeof cfg.messages === 'object'){
        targetLocale = preference === AUTO_LOCALE
          ? resolveAutoLocale(cfg.deviceLocale)
          : (normalizeLocale(preference, { allowAuto: false, defaultValue: DEFAULT_LOCALE }) || DEFAULT_LOCALE);
      }else if(preference === AUTO_LOCALE){
        targetLocale = resolveAutoLocale(cfg.deviceLocale);
      }else if(preference === PSEUDO_LOCALE){
        targetLocale = PSEUDO_LOCALE;
      }else{
        targetLocale = matchSupportedLocale(preference, codes) || DEFAULT_LOCALE;
      }

      if(cfg.persist !== false){
        writeLocalePreference(preference);
      }

      let nextMessages = null;
      let lazyEn = null;
      if(cfg.messages && typeof cfg.messages === 'object'){
        nextMessages = Object.assign({}, cfg.messages);
        catalogCache.set(targetLocale, nextMessages);
      }else if(cfg.fetch !== false){
        if(targetLocale !== DEFAULT_LOCALE && !Object.keys(fallbackMessages).length && envFetch){
          try{
            lazyEn = await fetchCatalog(DEFAULT_LOCALE);
          }catch(_enErr){
            lazyEn = null;
          }
          if(seq !== switchSeq){
            return {
              locale: activeLocale,
              preference,
              dir: isRtl(activeLocale) ? 'rtl' : 'ltr',
              stale: true,
            };
          }
        }
        if(catalogCache.has(targetLocale)){
          nextMessages = catalogCache.get(targetLocale);
        }else if(targetLocale === DEFAULT_LOCALE && Object.keys(fallbackMessages).length){
          nextMessages = fallbackMessages;
        }else if(envFetch){
          try{
            nextMessages = await fetchCatalog(targetLocale);
          }catch(err){
            if(seq !== switchSeq){
              return {
                locale: activeLocale,
                preference,
                dir: isRtl(activeLocale) ? 'rtl' : 'ltr',
                stale: true,
              };
            }
            if(targetLocale === PSEUDO_LOCALE){
              targetLocale = DEFAULT_LOCALE;
              if(catalogCache.has(DEFAULT_LOCALE)){
                nextMessages = catalogCache.get(DEFAULT_LOCALE);
              }else if(Object.keys(fallbackMessages).length){
                nextMessages = fallbackMessages;
              }else if(lazyEn){
                nextMessages = lazyEn;
              }else{
                try{
                  nextMessages = await fetchCatalog(DEFAULT_LOCALE);
                }catch(_enFallbackErr){
                  nextMessages = null;
                }
                if(seq !== switchSeq){
                  return {
                    locale: activeLocale,
                    preference,
                    dir: isRtl(activeLocale) ? 'rtl' : 'ltr',
                    stale: true,
                  };
                }
              }
            }else{
              throw err;
            }
          }
        }
      }

      if(seq !== switchSeq){
        return {
          locale: activeLocale,
          preference,
          dir: isRtl(activeLocale) ? 'rtl' : 'ltr',
          stale: true,
        };
      }

      if(lazyEn && !Object.keys(fallbackMessages).length){
        fallbackMessages = Object.assign({}, lazyEn);
      }
      activeLocale = targetLocale;
      if(nextMessages){
        activeMessages = Object.assign({}, fallbackMessages, nextMessages);
        if(targetLocale === DEFAULT_LOCALE){
          fallbackMessages = Object.assign({}, nextMessages);
        }
      }
      if(cfg.clockFormat !== undefined){
        clockFormat = normalizeClockFormat(cfg.clockFormat);
      }

      syncDocumentDirection(activeLocale);
      if(cfg.apply !== false){
        applyTranslations(cfg.root || envDocument);
      }

      const result = {
        locale: activeLocale,
        preference,
        dir: isRtl(activeLocale) ? 'rtl' : 'ltr',
      };
      for(const listener of listeners){
        try{ listener(result); }catch(_err){ /* isolate listener failures */ }
      }
      return result;
    }

    function formatLanguageName(code, locale){
      const raw = String(code ?? '').trim();
      if(!raw) return '';
      const lower = raw.toLowerCase();
      if(lower === 'und' || lower === 'unknown'){
        return t('common.unknown') || raw.toUpperCase();
      }
      const displayLocale = normalizeLocale(locale !== undefined ? locale : activeLocale, {
        allowAuto: false,
        defaultValue: DEFAULT_LOCALE,
      }) || DEFAULT_LOCALE;
      const effectiveDisplayLocale = displayLocale === PSEUDO_LOCALE ? DEFAULT_LOCALE : displayLocale;
      try{
        if(typeof Intl !== 'undefined' && typeof Intl.DisplayNames === 'function'){
          let dn = displayNamesCache.get(effectiveDisplayLocale);
          if(!dn){
            dn = new Intl.DisplayNames([effectiveDisplayLocale], { type: 'language' });
            displayNamesCache.set(effectiveDisplayLocale, dn);
          }
          const normalizedCode = normalizeLocale(raw, { allowAuto: false }) || raw;
          const label = dn.of(normalizedCode);
          if(label && label.toLowerCase() !== normalizedCode.toLowerCase()){
            return label;
          }
          // Intl.DisplayNames returns the input code itself for unknown/unrecognized tags.
          if(label && /^[a-z]{2,3}$/i.test(normalizedCode) && label.toLowerCase() === normalizedCode.toLowerCase()){
            return raw.toUpperCase();
          }
          if(label) return label;
        }
      }catch(_err){
        // Fall through to uppercase code fallback.
      }
      return raw.toUpperCase();
    }

    function formatNumber(value, formatOpts){
      const num = Number(value);
      if(!Number.isFinite(num)) return String(value ?? '');
      const cfg = (formatOpts && typeof formatOpts === 'object') ? Object.assign({}, formatOpts) : {};
      const loc = normalizeLocale(cfg.locale !== undefined ? cfg.locale : activeLocale, {
        allowAuto: false,
        defaultValue: DEFAULT_LOCALE,
      });
      delete cfg.locale;
      const effectiveLoc = (loc && loc !== PSEUDO_LOCALE) ? loc : DEFAULT_LOCALE;
      try{
        return new Intl.NumberFormat(effectiveLoc, cfg).format(num);
      }catch(_err){
        return String(num);
      }
    }

    function formatDateTime(date, formatOpts){
      const dateObj = date instanceof Date ? date : new Date(date);
      if(Number.isNaN(dateObj.getTime())) return '';
      const cfg = (formatOpts && typeof formatOpts === 'object') ? Object.assign({}, formatOpts) : {};
      const loc = normalizeLocale(cfg.locale !== undefined ? cfg.locale : activeLocale, {
        allowAuto: false,
        defaultValue: DEFAULT_LOCALE,
      });
      delete cfg.locale;
      const effectiveLoc = (loc && loc !== PSEUDO_LOCALE) ? loc : DEFAULT_LOCALE;
      try{
        return new Intl.DateTimeFormat(effectiveLoc, cfg).format(dateObj);
      }catch(_err){
        return dateObj.toISOString();
      }
    }

    function formatClock(date, formatOpts){
      const dateObj = date instanceof Date ? date : new Date(date);
      if(Number.isNaN(dateObj.getTime())) return '';
      const cfg = (formatOpts && typeof formatOpts === 'object') ? formatOpts : {};
      const loc = normalizeLocale(cfg.locale !== undefined ? cfg.locale : activeLocale, {
        allowAuto: false,
        defaultValue: DEFAULT_LOCALE,
      });
      const effectiveLoc = (loc && loc !== PSEUDO_LOCALE) ? loc : DEFAULT_LOCALE;
      const fmt = normalizeClockFormat(cfg.clockFormat !== undefined ? cfg.clockFormat : clockFormat);
      const intlOpts = {
        hour: fmt === '24h' ? '2-digit' : 'numeric',
        minute: '2-digit',
      };
      if(fmt === '12h') intlOpts.hour12 = true;
      else if(fmt === '24h') intlOpts.hour12 = false;
      if(cfg.timeZone) intlOpts.timeZone = cfg.timeZone;
      try{
        return new Intl.DateTimeFormat(effectiveLoc, intlOpts).format(dateObj);
      }catch(_err){
        return dateObj.toTimeString().slice(0, 5);
      }
    }

    function onChange(listener){
      if(typeof listener !== 'function') return () => {};
      listeners.add(listener);
      return () => listeners.delete(listener);
    }

    return {
      STORAGE_KEY,
      COOKIE_NAME,
      DEFAULT_LOCALE,
      AUTO_LOCALE,
      PSEUDO_LOCALE,
      normalizeLocale,
      normalizeClockFormat,
      resolveLocaleChain,
      resolveSupportedLocale,
      isRtl,
      t,
      applyTranslations,
      getUiLocale,
      getUiLocalePreference,
      getSupportedLocales,
      getClockFormat,
      setUiLocale,
      formatLanguageName,
      formatNumber,
      formatDateTime,
      formatClock,
      onChange,
      createI18n,
    };
  }

  return createI18n();
});
