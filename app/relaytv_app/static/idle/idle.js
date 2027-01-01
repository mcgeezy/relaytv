    window.RELAYTV_I18N = __I18N_BOOTSTRAP__;
    try {
      if (window.RelayTVI18n && typeof window.RelayTVI18n.createI18n === 'function') {
        window.RelayTVI18n = window.RelayTVI18n.createI18n({ bootstrap: window.RELAYTV_I18N });
        window.t = window.RelayTVI18n.t;
      }
      if (window.RelayTVI18n && !window.RelayTvI18n) {
        window.RelayTvI18n = window.RelayTVI18n;
      }
    } catch (_e) {}
    const CATALOG = __IDLE_CATALOG__;
    const CLOCK_OFFSET_MINUTES = Number(__CLOCK_OFFSET_MINUTES__) || 0;
    const SERVER_NOW_MS = Number(__SERVER_NOW_MS__) || Date.now();
    const CLOCK_SKEW_MS = SERVER_NOW_MS - Date.now();
    let __idleQrEnabled = true;
    let __idleQrSize = 168;
    let __idleQrUrl = '';

    function _setupIdlePointer(){
      const managedKiosk = __IDLE_MANAGED_KIOSK__;
      if (window.self !== window.top || !managedKiosk) {
        document.body.classList.remove('cursor-hidden');
        return;
      }
      const cursorMode = __CURSOR_MODE__;
      if (cursorMode === 'hidden') return;
      const cursorAutohideMs = __CURSOR_AUTOHIDE_MS__;
      const dismissEnabled = __IDLE_DISMISS_ENABLED__;
      const token = __IDLE_DISMISS_TOKEN__;
      const button = document.getElementById('idleDismissBtn');
      let timer, lastX, lastY;
      let inFlight = false;

      function hideButton(){
        button.hidden = true;
        button.setAttribute('aria-hidden', 'true');
        button.tabIndex = -1;
      }
      function onMovement(event){
        if (event.pointerType && event.pointerType !== 'mouse') return;
        // Chromium reports the same movement through both pointer and mouse events.
        if (event.clientX === lastX && event.clientY === lastY) return;
        const first = lastX === undefined;
        lastX = event.clientX;
        lastY = event.clientY;
        // A synthetic move on initial layout only establishes the baseline.
        if (first) return;
        document.body.classList.remove('cursor-hidden');
        if (dismissEnabled && !inFlight && button.hidden) {
          button.hidden = false;
          button.removeAttribute('aria-hidden');
          button.tabIndex = 0;
        }
        clearTimeout(timer);
        timer = setTimeout(() => {
          if (cursorMode === 'autohide') document.body.classList.add('cursor-hidden');
          hideButton();
        }, cursorAutohideMs);
      }
      window.addEventListener('mousemove', onMovement);
      window.addEventListener('pointermove', onMovement);
      button.addEventListener('click', async () => {
        if (inFlight || button.hidden || !dismissEnabled || !token) return;
        inFlight = true;
        hideButton();
        const controller = new AbortController();
        const timeout = setTimeout(() => controller.abort(), 4000);
        try {
          const response = await fetch('/x11/overlay/dismiss', {
            method: 'POST', redirect: 'error', signal: controller.signal,
            headers: { 'X-RelayTV-Dismiss-Token': token },
          });
          // On success the server tears down this browser.
          if (!response.ok) inFlight = false;
        } catch (_e) {
          inFlight = false;
        } finally {
          clearTimeout(timeout);
        }
      });
    }
    _setupIdlePointer();

    const IDLE_RTL_LANGS = new Set(['ar','dv','fa','he','ku','ps','sd','ug','ur','yi']);
    const IDLE_RTL_SCRIPTS = new Set(['Arab','Hebr','Syrc','Thaa']);
    const IDLE_CLOCK_FORMATS = new Set(['auto','12h','24h']);

    function _normIdleLocale(raw, allowAuto=true){
      if (raw === null || raw === undefined || typeof raw === 'boolean') return allowAuto ? 'auto' : 'en';
      const txt = String(raw).trim().replace(/_/g, '-');
      if (!txt) return allowAuto ? 'auto' : 'en';
      if (txt.toLowerCase() === 'auto') return allowAuto ? 'auto' : 'en';
      if (txt.toLowerCase() === 'x-pseudo') return 'x-pseudo';
      if (!/^[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8})*$/.test(txt)) return allowAuto ? 'auto' : 'en';
      const parts = txt.split('-');
      parts[0] = parts[0].toLowerCase();
      for (let i = 1; i < parts.length; i += 1) {
        if (/^[A-Za-z]{4}$/.test(parts[i])) {
          parts[i] = parts[i].charAt(0).toUpperCase() + parts[i].slice(1).toLowerCase();
        } else if (/^(?:[A-Za-z]{2}|[0-9]{3})$/.test(parts[i])) {
          parts[i] = parts[i].toUpperCase();
        } else {
          parts[i] = parts[i].toLowerCase();
        }
      }
      return parts.join('-');
    }

    function _normIdleClockFormat(raw){
      const txt = String(raw ?? '').trim().toLowerCase();
      return IDLE_CLOCK_FORMATS.has(txt) ? txt : 'auto';
    }

    function _isIdleRtl(locale){
      const norm = _normIdleLocale(locale, false);
      if (!norm || norm === 'x-pseudo') return false;
      const supported = Array.isArray(__i18nState.supported) ? __i18nState.supported : [];
      const found = supported.find((item) => item && String(item.code || '').toLowerCase() === norm.toLowerCase());
      if (found && (found.dir === 'rtl' || found.dir === 'ltr')) return found.dir === 'rtl';
      const parts = norm.split('-');
      if (IDLE_RTL_LANGS.has(parts[0])) return true;
      if (parts.length > 1 && IDLE_RTL_SCRIPTS.has(parts[1])) return true;
      return false;
    }

    const __bootI18n = (window.RELAYTV_I18N && typeof window.RELAYTV_I18N === 'object') ? window.RELAYTV_I18N : {};
    const __i18nState = {
      locale: _normIdleLocale(__bootI18n.locale || 'en', false),
      catalogLocale: _normIdleLocale(__bootI18n.catalog_locale || __bootI18n.locale || 'en', false),
      clockFormat: _normIdleClockFormat(__bootI18n.clock_format),
      assetVersion: String(__bootI18n.asset_version || ''),
      supported: Array.isArray(__bootI18n.supported) ? __bootI18n.supported : [{code:'en', dir:'ltr'}],
      messages: Object.assign({}, (__bootI18n.messages && typeof __bootI18n.messages === 'object') ? __bootI18n.messages : {}),
      fallbackMessages: {},
      catalogCache: new Map(),
      pluralCache: new Map(),
      rev: 0,
      syncGen: 0,
      pendingKey: '',
      pendingPromise: null,
    };
    if (__i18nState.catalogLocale === 'en') {
      __i18nState.fallbackMessages = Object.assign({}, __i18nState.messages);
    }
    if (Object.keys(__i18nState.messages).length) {
      __i18nState.catalogCache.set(__i18nState.catalogLocale, Object.assign({}, __i18nState.messages));
    }

    function _idleIntlLocale(){
      return (!__i18nState.locale || __i18nState.locale === 'x-pseudo') ? 'en' : __i18nState.locale;
    }

    function _idlePluralCat(locale, count){
      const loc = (!locale || locale === 'x-pseudo') ? 'en' : locale;
      let pr = __i18nState.pluralCache.get(loc);
      if (!pr) {
        try { pr = new Intl.PluralRules(loc); } catch (_e) { pr = new Intl.PluralRules('en'); }
        __i18nState.pluralCache.set(loc, pr);
      }
      try { return pr.select(count); } catch (_e) { return count === 1 ? 'one' : 'other'; }
    }

    function _idleT(key, vars){
      if (!key) return '';
      const active = __i18nState.messages || {};
      const fallback = __i18nState.fallbackMessages || {};
      let tmpl = null;
      if (vars && typeof vars === 'object' && typeof vars.count === 'number' && Number.isFinite(vars.count)) {
        const cat = _idlePluralCat(__i18nState.locale, vars.count);
        tmpl = active[`${key}_${cat}`] || active[`${key}_other`] || active[key];
        if (!tmpl) {
          const enCat = _idlePluralCat('en', vars.count);
          tmpl = fallback[`${key}_${enCat}`] || fallback[`${key}_other`] || fallback[key];
        }
      } else {
        tmpl = active[key] || fallback[key] || null;
      }
      if (typeof tmpl !== 'string' || !tmpl) return key;
      if (!vars || typeof vars !== 'object' || !tmpl.includes('{')) return tmpl;
      return tmpl.replace(/\{([A-Za-z0-9_]+)\}/g, (full, name) => (
        Object.prototype.hasOwnProperty.call(vars, name) && vars[name] !== undefined && vars[name] !== null
          ? String(vars[name])
          : full
      ));
    }

    if (typeof window !== 'undefined' && window && !window.RelayTvI18n) {
      window.RelayTvI18n = window.RelayTVI18n || {
        t: _idleT,
        getUiLocale: () => __i18nState.locale,
        isRtl: _isIdleRtl,
      };
    }

    function _matchIdleCatalogCode(locale){
      const norm = _normIdleLocale(locale, false);
      if (norm === 'x-pseudo') return 'x-pseudo';
      const supported = Array.isArray(__i18nState.supported) ? __i18nState.supported : [];
      const byLower = new Map();
      const byBase = new Map();
      for (const entry of supported) {
        const code = _normIdleLocale(entry && entry.code, false);
        if (!code) continue;
        byLower.set(code.toLowerCase(), code);
        const base = code.split('-')[0].toLowerCase();
        if (!byBase.has(base)) byBase.set(base, code);
      }
      const parts = norm.split('-');
      const candidates = [norm];
      if (parts.length > 2) candidates.push(`${parts[0]}-${parts[1]}`);
      candidates.push(parts[0]);
      for (const cand of candidates) {
        const hit = byLower.get(cand.toLowerCase());
        if (hit) return hit;
      }
      return byBase.get(parts[0].toLowerCase()) || 'en';
    }

    async function _fetchIdleCatalog(code){
      if (__i18nState.catalogCache.has(code)) return __i18nState.catalogCache.get(code);
      const qs = __i18nState.assetVersion ? `?v=${encodeURIComponent(__i18nState.assetVersion)}` : '';
      const res = await fetch(`/static/locales/${encodeURIComponent(code)}.json${qs}`, {cache:'default'});
      if (!res.ok) throw new Error(`locale ${code} ${res.status}`);
      const data = await res.json();
      if (data && typeof data === 'object') {
        __i18nState.catalogCache.set(code, Object.assign({}, data));
        return data;
      }
      return null;
    }

    function _applyIdleStaticChrome(){
      const metaEl = document.getElementById('idleFooterMeta');
      const subtitle = _idleT('tv.idle.dashboard_subtitle');
      if (metaEl && metaEl.textContent !== subtitle) metaEl.textContent = subtitle;
      const qrImg = document.getElementById('idleQrImg');
      const qrAlt = _idleT('tv.idle.scan_qr_alt');
      if (qrImg && qrImg.getAttribute('alt') !== qrAlt) qrImg.setAttribute('alt', qrAlt);
      const dismiss = document.getElementById('idleDismissBtn');
      if (dismiss) {
        const label = _idleT('tv.idle.dismiss_screen');
        dismiss.setAttribute('aria-label', label);
        dismiss.setAttribute('title', label);
      }
    }

    async function _syncIdleLocale(settings){
      // refresh() runs on a 4s interval and can overlap a slow catalog fetch
      // (weather alone may take 9s), so every new target claims a generation.
      // Duplicate polls for the same in-flight target coalesce onto it, while
      // any newer different target -- even a no-op return to the current
      // locale -- invalidates older in-flight switches so a late catalog never
      // overwrites the locale the TV was told to show more recently.
      const rawLoc = settings && settings.locale !== undefined ? settings.locale : 'auto';
      const pref = _normIdleLocale(rawLoc, true);
      const nextLocale = pref === 'auto' ? 'en' : pref;
      const nextClock = _normIdleClockFormat(settings && settings.clock_format);
      const nextCatalog = _matchIdleCatalogCode(nextLocale);
      const targetKey = `${nextLocale}|${nextClock}|${nextCatalog}`;
      if (__i18nState.pendingPromise && __i18nState.pendingKey === targetKey) {
        return await __i18nState.pendingPromise;
      }
      const gen = ++__i18nState.syncGen;
      __i18nState.pendingKey = '';
      __i18nState.pendingPromise = null;
      if (
        nextLocale === __i18nState.locale
        && nextClock === __i18nState.clockFormat
        && nextCatalog === __i18nState.catalogLocale
      ) {
        return;
      }
      const run = (async () => {
        let loadedCatalog = nextCatalog === __i18nState.catalogLocale;
        let catData = null;
        if (!loadedCatalog) {
          try {
            if (!Object.keys(__i18nState.fallbackMessages).length && nextCatalog !== 'en') {
              try {
                const enData = await _fetchIdleCatalog('en');
                if (enData && !Object.keys(__i18nState.fallbackMessages).length) {
                  __i18nState.fallbackMessages = Object.assign({}, enData);
                }
              } catch (_enErr) {
                // Preserve existing fallbackMessages if English catalog fetch fails.
              }
            }
            catData = await _fetchIdleCatalog(nextCatalog);
          } catch (_e) {
            catData = null;
          }
        }
        if (gen !== __i18nState.syncGen) return;
        if (catData) {
          __i18nState.messages = Object.assign({}, __i18nState.fallbackMessages, catData);
          if (nextCatalog === 'en') __i18nState.fallbackMessages = Object.assign({}, catData);
          __i18nState.catalogLocale = nextCatalog;
          loadedCatalog = true;
        }
        if (!loadedCatalog) {
          if (Object.keys(__i18nState.fallbackMessages).length) {
            __i18nState.messages = Object.assign({}, __i18nState.fallbackMessages);
            __i18nState.catalogLocale = 'en';
          }
          if (nextLocale === 'x-pseudo') {
            // Pseudo-locale is gated off on production servers; fall back to English cleanly.
            __i18nState.locale = 'en';
          }
        }
        if (!(nextLocale === 'x-pseudo' && __i18nState.catalogLocale !== 'x-pseudo')) {
          __i18nState.locale = nextLocale;
        }
        __i18nState.clockFormat = nextClock;
        __i18nState.rev += 1;
        const dir = _isIdleRtl(__i18nState.locale) ? 'rtl' : 'ltr';
        if (document.documentElement) {
          document.documentElement.lang = __i18nState.locale;
          document.documentElement.dir = dir;
        }
        if (window.RELAYTV_I18N && typeof window.RELAYTV_I18N === 'object') {
          window.RELAYTV_I18N.locale = __i18nState.locale;
          window.RELAYTV_I18N.dir = dir;
          window.RELAYTV_I18N.clock_format = __i18nState.clockFormat;
          window.RELAYTV_I18N.messages = __i18nState.messages;
        }
        try {
          if (window.RelayTVI18n && typeof window.RelayTVI18n.setUiLocale === 'function') {
            await window.RelayTVI18n.setUiLocale(__i18nState.locale, {
              messages: __i18nState.messages,
              clockFormat: __i18nState.clockFormat,
              persist: false,
              apply: false,
            });
          }
        } catch (_e) {}
        _applyIdleStaticChrome();
        tick();
      })();
      __i18nState.pendingKey = targetKey;
      __i18nState.pendingPromise = run;
      try {
        await run;
      } finally {
        if (__i18nState.pendingPromise === run) {
          __i18nState.pendingKey = '';
          __i18nState.pendingPromise = null;
        }
      }
    }

    let lastClockMinute;
    let lastClockRevision;
    let clockTimeFormatter;
    let clockDateFormatter;

    function _fmtClockTime(date){
      const fmt = __i18nState.clockFormat;
      try {
        clockTimeFormatter ||= new Intl.DateTimeFormat(_idleIntlLocale(), {
          timeZone: 'UTC',
          hour: fmt === '24h' ? '2-digit' : 'numeric',
          minute: '2-digit',
          hour12: fmt === 'auto' ? undefined : fmt === '12h',
        });
        return clockTimeFormatter.format(date);
      } catch (_e) {
        const h24 = date.getUTCHours();
        const min = String(date.getUTCMinutes()).padStart(2, '0');
        if (fmt === '24h') return `${String(h24).padStart(2, '0')}:${min}`;
        const h12 = (h24 % 12) || 12;
        return `${h12}:${min} ${h24 >= 12 ? 'PM' : 'AM'}`;
      }
    }
    function _fmtClockDate(date){
      try {
        clockDateFormatter ||= new Intl.DateTimeFormat(_idleIntlLocale(), {
          timeZone: 'UTC',
          weekday: 'long',
          month: 'long',
          day: 'numeric',
        });
        return clockDateFormatter.format(date);
      } catch (_e) {
        return date.toISOString().slice(0, 10);
      }
    }
    function tick(){
      const clockMs = Date.now() + CLOCK_SKEW_MS + CLOCK_OFFSET_MINUTES * 60000;
      const minute = Math.floor(clockMs / 60000);
      const revision = __i18nState.rev;
      if (minute === lastClockMinute && revision === lastClockRevision) return;
      if (revision !== lastClockRevision) {
        clockTimeFormatter = clockDateFormatter = null;
        lastClockRevision = revision;
      }
      lastClockMinute = minute;
      const d = new Date(clockMs);
      const clockEl = document.getElementById('clock');
      const timeStr = _fmtClockTime(d);
      if (clockEl && clockEl.textContent !== timeStr) {
        clockEl.textContent = timeStr;
      }
      const dateEl = document.getElementById('date');
      const dateStr = _fmtClockDate(d);
      if (dateEl && dateEl.textContent !== dateStr) {
        dateEl.textContent = dateStr;
      }
    }
    _applyIdleStaticChrome();
    setInterval(tick,1000); tick();

    function _applyIdleQrSizing(px){
      let size = Number(px);
      if (!Number.isFinite(size)) size = 168;
      size = Math.max(96, Math.min(280, Math.round(size)));
      __idleQrSize = size;
      const mobile = Math.max(88, Math.min(220, Math.round(size * 0.7)));
      const root = document.documentElement;
      if (root && root.style) {
        root.style.setProperty('--idleQrSizePx', `${size / 16}rem`);
        root.style.setProperty('--idleQrSizeMobilePx', `${mobile / 16}rem`);
      }
    }
    _applyIdleQrSizing(__idleQrSize);

    function setIdleQr(url){
      const wrap = document.getElementById('idleQrWrap');
      const img = document.getElementById('idleQrImg');
      const label = document.getElementById('idleQrLabel');
      if (!wrap || !img || !label) return;
      const show = !!(__idleQrEnabled && url && String(url).trim());
      document.body.classList.toggle('hasQr', show);
      if (!show) {
        wrap.classList.add('hidden');
        wrap.setAttribute('aria-hidden', 'true');
        return;
      }
      const target = String(url || '').trim();
      if (__idleQrUrl !== target) {
        __idleQrUrl = target;
        img.src = `/qr/connect.svg?logo=1&u=${encodeURIComponent(target)}&ts=${Date.now()}`;
      }
      const targetLabel = target.replace(/^https?:\/\//i, '');
      if (label.textContent !== targetLabel) {
        label.textContent = targetLabel;
      }
      wrap.classList.remove('hidden');
      wrap.setAttribute('aria-hidden', 'false');
    }

    async function refreshUrls(){
      try{
        const r=await fetch('/x11/host_urls',{cache:'no-store'});
        const j=await r.json();
        const el=document.getElementById('urls');
        const src=((j.public_urls&&j.public_urls.length)?j.public_urls:(j.urls||[])).filter(u=>!u.includes('127.0.0.1')&&!u.includes('localhost'));
        if (el){
          el.innerHTML='';
          src.slice(0,4).forEach(u=>{ const p=document.createElement('div'); p.className='pill'; p.textContent=u; el.appendChild(p); });
        }
        setIdleQr(src[0] || '');
      }catch(_e){
        setIdleQr('');
      }
    }
    setInterval(refreshUrls,30000); refreshUrls();

    function wxCodeToAsset(code, isDay=true){
      if (code === 0) return isDay ? 'clear_day.svg' : 'clear_night.svg';
      if (code === 1) return isDay ? 'mostly_clear_day.svg' : 'mostly_clear_night.svg';
      if (code === 2) return isDay ? 'partly_cloudy_day.svg' : 'partly_cloudy_night.svg';
      if (code === 3) return 'cloudy.svg';
      if ([45,48].includes(code)) return 'haze_fog_dust_smoke.svg';
      if ([51,53,55,56,57].includes(code)) return 'drizzle.svg';
      if ([61,63,80,81].includes(code)) return 'showers_rain.svg';
      if ([65,82].includes(code)) return 'heavy_rain.svg';
      if ([66,67].includes(code)) return 'mixed_rain_hail_sleet.svg';
      if ([71,73,85].includes(code)) return 'flurries.svg';
      if ([75,86].includes(code)) return 'heavy_snow.svg';
      if (code === 77) return 'icy.svg';
      if (code === 95) return 'thunderstorms.svg';
      if ([96,99].includes(code)) return 'strong_thunderstorms.svg';
      return 'not-available.svg';
    }

    function wxTheme(){
      try{
        return (window.matchMedia && window.matchMedia('(prefers-color-scheme: light)').matches) ? 'light' : 'dark';
      }catch(_e){
        return 'dark';
      }
    }

    function wxAssetImg(code, isDay, className='weatherIcon'){
      const asset = wxCodeToAsset(code, isDay);
      const label = escIdleHtml(wxCodeToLabel(code));
      const theme = wxTheme();
      return `<img class="${className}" src="/pwa/weather/${asset}?theme=${encodeURIComponent(theme)}" alt="${label}" loading="lazy" decoding="async"/>`;
    }

    function wxCodeToLabel(code){
      const num = Number(code);
      if (!Number.isFinite(num) || num < 0) return _idleT('tv.weather.weather_unavailable');
      if (num === 0) return _idleT('tv.weather.clear');
      if ([1,2].includes(num)) return _idleT('tv.weather.partly_cloudy');
      if (num === 3) return _idleT('tv.weather.overcast');
      if ([45,48].includes(num)) return _idleT('tv.weather.fog');
      if ([51,53,55,56,57].includes(num)) return _idleT('tv.weather.drizzle');
      if ([61,63,65,80,81,82].includes(num)) return _idleT('tv.weather.rain');
      if ([66,67].includes(num)) return _idleT('tv.weather.freezing_rain');
      if ([71,73,75,77,85,86].includes(num)) return _idleT('tv.weather.snow');
      if ([95,96,99].includes(num)) return _idleT('tv.weather.thunderstorm');
      return _idleT('tv.weather.mixed');
    }

    async function _fetchWeatherWithTimeout(url, timeoutMs){
      const hasAbort = typeof AbortController === 'function';
      const ctrl = hasAbort ? new AbortController() : null;
      const timer = ctrl ? setTimeout(() => { try { ctrl.abort(); } catch (_e) {} }, timeoutMs) : 0;
      try {
        return await fetch(url, ctrl ? {cache:'no-store', signal: ctrl.signal} : {cache:'no-store'});
      } finally {
        if (timer) clearTimeout(timer);
      }
    }

    async function fetchWeather(settings){
      try {
        const proxyRes = await _fetchWeatherWithTimeout('/idle/weather', 4500);
        if (proxyRes && proxyRes.ok) {
          const proxyData = await proxyRes.json();
          if (proxyData && typeof proxyData === 'object' && (proxyData.current || proxyData.daily)) {
            return proxyData;
          }
        }
      } catch (_e) {}
      const w = settings?.weather || {};
      const lat = Number.isFinite(Number(w.latitude)) ? Number(w.latitude) : 40.7128;
      const lon = Number.isFinite(Number(w.longitude)) ? Number(w.longitude) : -74.006;
      const forecastDays = [1,3,7].includes(Number(w.forecast_days)) ? Number(w.forecast_days) : 7;
      const units = (w.units === 'metric') ? 'celsius' : 'fahrenheit';
      const windUnits = (w.units === 'metric') ? 'kmh' : 'mph';
      const url = `https://api.open-meteo.com/v1/forecast?latitude=${lat}&longitude=${lon}&current=temperature_2m,weather_code,is_day,apparent_temperature,wind_speed_10m&daily=weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max,wind_speed_10m_max&temperature_unit=${units}&wind_speed_unit=${windUnits}&forecast_days=${forecastDays}`;
      const r = await _fetchWeatherWithTimeout(url, 4500);
      if (!r.ok) throw new Error('weather fetch failed');
      return await r.json();
    }

    const WEATHER_REFRESH_MS = 180000; // 3 minutes
    const WEATHER_REQUEST_TIMEOUT_MS = 9000;
    let __weatherCache = null;
    let __weatherCacheAt = 0;
    let __weatherInflight = null;
    let __weatherSig = '';
    let __idlePanelsRenderSig = '';

    function weatherSignature(settings){
      const w = settings?.weather || {};
      const lat = Number.isFinite(Number(w.latitude)) ? Number(w.latitude).toFixed(4) : '40.7128';
      const lon = Number.isFinite(Number(w.longitude)) ? Number(w.longitude).toFixed(4) : '-74.0060';
      const units = (w.units === 'metric') ? 'metric' : 'imperial';
      const days = [1,3,7].includes(Number(w.forecast_days)) ? String(Number(w.forecast_days)) : '7';
      return `${lat}|${lon}|${units}|${days}`;
    }

    function weatherViewSignature(settings, weatherData){
      const w = settings?.weather || {};
      const location = String(w.location_name || '').trim();
      const hasCurrent = !!(weatherData && weatherData.current);
      return `${weatherSignature(settings)}|${location}|${__weatherCacheAt}|${hasCurrent ? '1' : '0'}|${__i18nState.locale}|${__i18nState.clockFormat}|${__i18nState.rev}`;
    }

    async function weatherForIdle(settings){
      const sig = weatherSignature(settings);
      if (sig !== __weatherSig) {
        __weatherSig = sig;
        __weatherCache = null;
        __weatherCacheAt = 0;
      }

      const now = Date.now();
      if (__weatherCache && (now - __weatherCacheAt) < WEATHER_REFRESH_MS) {
        return __weatherCache;
      }
      if (__weatherInflight) {
        try { return await __weatherInflight; } catch(_e) {}
      }

      __weatherInflight = (async () => {
        try {
          const timeout = new Promise((_, reject) => setTimeout(() => reject(new Error('weather timeout')), WEATHER_REQUEST_TIMEOUT_MS));
          const fresh = await Promise.race([fetchWeather(settings), timeout]);
          __weatherCache = fresh;
          __weatherCacheAt = Date.now();
          return fresh;
        } catch (_e) {
          // Keep last good weather data visible during API/rate-limit hiccups.
          if (__weatherCache) return __weatherCache;
          return null;
        } finally {
          __weatherInflight = null;
        }
      })();
      return await __weatherInflight;
    }

    function escIdleHtml(v){
      return String(v ?? '').replace(/[&<>"']/g, (ch) => (
        ch === '&' ? '&amp;' : ch === '<' ? '&lt;' : ch === '>' ? '&gt;' : ch === '"' ? '&quot;' : '&#39;'
      ));
    }

    function _fmtForecastWeekday(isoDate){
      const d = new Date(`${isoDate}T00:00:00Z`);
      if (!Number.isFinite(d.getTime())) return '--';
      try {
        return new Intl.DateTimeFormat(_idleIntlLocale(), {timeZone: 'UTC', weekday: 'short'}).format(d);
      } catch (_e) {
        return d.toLocaleDateString([], {timeZone: 'UTC', weekday: 'short'});
      }
    }

    function renderWeatherCard(heroCard, forecastCard, panel, settings, weatherData){
      const wset = settings?.weather || {};
      const unitSym = (wset.units === 'metric') ? '°C' : '°F';
      if (!weatherData || !weatherData.current){
        heroCard.innerHTML = `<div class="cardTitle">${escIdleHtml(_idleT('tv.weather.unknown'))}</div><div class="cardDesc">${escIdleHtml(_idleT('tv.weather.live_forecast_unavailable'))}</div><div class="cardValue">${wxAssetImg(-1, true, "weatherIcon")} --</div>`;
        forecastCard.innerHTML = '';
        return;
      }
      const cur = weatherData.current;
      const temp = Number(cur.temperature_2m);
      const feelsLike = Number(cur.apparent_temperature);
      const windNow = Number(cur.wind_speed_10m);
      const code = Number(cur.weather_code);
      const days = [1,3,7].includes(Number(wset.forecast_days)) ? Number(wset.forecast_days) : 7;
      const layout = (panel.layout||'split');
      const daily = weatherData.daily || {};
      const times = Array.isArray(daily.time) ? daily.time : [];
      const mins = Array.isArray(daily.temperature_2m_min) ? daily.temperature_2m_min : [];
      const maxs = Array.isArray(daily.temperature_2m_max) ? daily.temperature_2m_max : [];
      const codes = Array.isArray(daily.weather_code) ? daily.weather_code : [];
      const rainChance = Array.isArray(daily.precipitation_probability_max) ? daily.precipitation_probability_max : [];
      const winds = Array.isArray(daily.wind_speed_10m_max) ? daily.wind_speed_10m_max : [];
      const isDay = Number(cur.is_day) === 1;
      const icon = wxAssetImg(code, isDay, "wxCode");
      const location = escIdleHtml(String(wset.location_name || '').trim());
      const windUnit = (wset.units === 'metric') ? 'km/h' : 'mph';
      const safeTemp = Number.isFinite(temp) ? `${Math.round(temp)}${unitSym}` : '--';
      const safeFeels = Number.isFinite(feelsLike) ? `${Math.round(feelsLike)}${unitSym}` : '--';
      const feelsCopy = escIdleHtml(_idleT('tv.weather.feels_like', {temp: safeFeels}));
      const windCopy = escIdleHtml(
        Number.isFinite(windNow)
          ? _idleT('tv.weather.wind', {speed: Math.round(windNow), unit: windUnit})
          : _idleT('tv.weather.wind', {speed: '--', unit: ''}).trim()
      );
      const forecast = times.slice(0, days).map((t, i) => {
        const dow = escIdleHtml(_fmtForecastWeekday(t));
        const lo = Number(mins[i]);
        const hi = Number(maxs[i]);
        const c = Number(codes[i]);
        const rain = Number(rainChance[i]);
        const wind = Number(winds[i]);
        const condLabel = escIdleHtml(wxCodeToLabel(c));
        const range = `${Number.isFinite(hi) ? Math.round(hi) : '--'}${unitSym}/${Number.isFinite(lo) ? Math.round(lo) : '--'}${unitSym}`;
        const rainText = escIdleHtml(Number.isFinite(rain) ? _idleT('tv.weather.rain_chance', {percent: Math.round(rain)}) : '--');
        const windText = escIdleHtml(Number.isFinite(wind) ? _idleT('tv.weather.wind', {speed: Math.round(wind), unit: windUnit}) : '--');
        return `<div class="weatherDay"><div class="weatherDow">${dow}</div><div class="weatherCond">${wxAssetImg(c, true)}<div class="weatherLabel">${condLabel}</div></div><div class="weatherRange" dir="ltr">${range}</div><div class="weatherDatapoint rain">${rainText}</div><div class="weatherDatapoint wind">${windText}</div></div>`;
      }).join('');
      heroCard.innerHTML = `
        <div class="weatherHero">
          <div class="weatherNow">
            <div class="wxHero">${icon}</div>
            <div class="weatherCurrent">
              <div class="weatherTemp" dir="ltr">${safeTemp}</div>
              <div class="weatherSummary">${escIdleHtml(wxCodeToLabel(code))}</div>
              <div class="cardDesc">${location || escIdleHtml(_idleT('tv.weather.local_forecast'))}</div>
              <div class="weatherMeta"><span>${feelsCopy}</span><span>${windCopy}</span></div>
            </div>
          </div>
        </div>
      `;
      const unavailAlt = escIdleHtml(_idleT('tv.weather.weather_unavailable'));
      forecastCard.innerHTML = `<div class="weatherDays">${forecast || `<div class="weatherDay"><div class="weatherDow">--</div><img class="weatherIcon" src="/pwa/weather/not-available.svg" alt="${unavailAlt}"/><div class="weatherRange">--</div></div>`}</div>`;
    }

    function renderPanels(cfg, settings, weatherData){
      const timePanel = document.querySelector('.timePanel');
      const hero=document.getElementById('weatherHeroPanel');
      const forecast=document.getElementById('forecastStrip');
      if (!hero || !forecast || !timePanel) return;
      const weatherPanel = ((cfg && cfg.weather) || {});
      const weatherLayout = String(weatherPanel.layout || 'split');
      const renderSig = weatherPanel.enabled
        ? `weather|${weatherLayout}|${weatherViewSignature(settings, weatherData)}`
        : 'weather|disabled';
      if (renderSig === __idlePanelsRenderSig) return;
      __idlePanelsRenderSig = renderSig;
      timePanel.classList.toggle('hasWeather', !!weatherPanel.enabled);
      hero.innerHTML='';
      forecast.innerHTML='';
      if (!weatherPanel.enabled) return;
      renderWeatherCard(hero, forecast, weatherPanel, settings, weatherData);
    }

    let __cachedSettings = null;

    async function getSettings(){
      // The open dashboard picks up remote changes on the next refresh.
      try {
        const setRes = await fetch('/settings', {cache:'no-store'});
        if (setRes.ok) __cachedSettings = await setRes.json();
      } catch (_e) {}
      return __cachedSettings || {};
    }

    let refreshInFlight = null;

    async function refresh(){
      if (refreshInFlight) return refreshInFlight;
      const run = (async () => {
        try{
          const [settings, stRes] = await Promise.all([getSettings(), fetch('/status',{cache:'no-store'})]);
          await _syncIdleLocale(settings);
          const st=await stRes.json();
          const name = (settings.device_name || st.device_name || 'RelayTV');
          const dn = document.getElementById('idleDeviceName');
          if (dn && dn.textContent !== name) dn.textContent = name;
          __idleQrEnabled = (settings.idle_qr_enabled !== false);
          _applyIdleQrSizing(settings.idle_qr_size);
          if (!__idleQrEnabled) setIdleQr('');
          else if (__idleQrUrl) setIdleQr(__idleQrUrl);
          let weatherData = null;
          if (((settings.idle_panels||{}).weather||{}).enabled) {
            weatherData = await weatherForIdle(settings);
          }
          renderPanels(settings.idle_panels||{}, settings, weatherData);
          const np=st.now_playing||null;
          // Only live sessions may say Now Playing; a retained item after close
          // is "Ended", not something still on the screen.
          const sessState = String(st.state || '').trim().toLowerCase();
          const npTitle = np ? String(np.title || np.url || _idleT('remote.play')) : '';
          let nowText = _idleT('tv.idle.status_idle');
          if (np && (st.playing || st.paused || sessState === 'playing' || sessState === 'paused')) {
            nowText = (st.paused || sessState === 'paused')
              ? _idleT('tv.idle.status_paused', {title: npTitle})
              : _idleT('tv.idle.status_now_playing', {title: npTitle});
          } else if (np && sessState === 'closed') {
            nowText = _idleT('tv.idle.status_ended', {title: npTitle});
          }
          const nowEl = document.getElementById('now');
          if (nowEl && nowEl.textContent !== nowText) {
            nowEl.textContent = nowText;
          }
        }catch(_e){}
      })();
      refreshInFlight = run;
      try {
        return await run;
      } finally {
        if (refreshInFlight === run) refreshInFlight = null;
      }
    }
    setInterval(refresh,4000); refresh();
