// SPDX-License-Identifier: GPL-3.0-only
// Shared frontend API client, same-origin bearer auth, and WebView-safe token modal.
(function exposeRelayTvApi(root, factory){
  const api = factory(root);
  if (typeof module === 'object' && module.exports) module.exports = api;
  if (root) {
    root.RelayTvApi = api;
  }
  if (
    root
    && root.window === root
    && root.document
    && root.location
    && typeof module === 'undefined'
  ) {
    api.installGlobalFetch(root);
  }
})(typeof globalThis !== 'undefined' ? globalThis : this, function buildRelayTvApi(globalRoot){
  'use strict';

  const STORAGE_KEY = 'relaytv_api_token';

  function createApiClient(options){
    const opts = (options && typeof options === 'object') ? options : {};
    const envWindow = opts.window || (globalRoot && globalRoot.window) || globalRoot || null;
    const envDocument = opts.document || (envWindow && envWindow.document) || null;
    const explicitFetch = typeof opts.fetch === 'function' ? opts.fetch : null;
    let capturedNativeFetch = (envWindow && typeof envWindow.fetch === 'function')
      ? envWindow.fetch.bind(envWindow)
      : null;
    let wrappedFetchRef = null;

    let inflightPromptPromise = null;
    let inflightChallengePromise = null;
    let dismissedThisLoad = false;
    let bootSettingsSnapshot = null;
    let bootSettingsPromise = null;

    function _t(key, vars, fallback){
      try {
        const i18nApi = (envWindow && envWindow.RelayTVI18n)
          || (globalRoot && globalRoot.RelayTVI18n)
          || null;
        if (i18nApi && typeof i18nApi.t === 'function') {
          const out = i18nApi.t(key, vars || undefined);
          if (typeof out === 'string' && out && out !== key) return out;
        }
      } catch (_e) {}
      return (typeof fallback === 'string') ? fallback : String(key);
    }

    function makeAbortError(){
      if (typeof DOMException === 'function') {
        return new DOMException('The operation was aborted.', 'AbortError');
      }
      const err = new Error('The operation was aborted.');
      err.name = 'AbortError';
      return err;
    }

    function getStorage(){
      if (opts.storage !== undefined) return opts.storage;
      try {
        return envWindow && envWindow.localStorage ? envWindow.localStorage : null;
      } catch (_e) {
        return null;
      }
    }

    function getBridgeToken(){
      try {
        const bridge = envWindow && envWindow.RelayTVAndroid;
        if (bridge && typeof bridge.getApiToken === 'function') {
          return String(bridge.getApiToken() || '').trim();
        }
      } catch (_e) {}
      return '';
    }

    function getToken(){
      const storage = getStorage();
      if (storage && typeof storage.getItem === 'function') {
        try {
          const val = String(storage.getItem(STORAGE_KEY) || '').trim();
          if (val) return val;
        } catch (_e) {}
      }
      return getBridgeToken();
    }

    function setToken(value){
      const v = String(value == null ? '' : value).trim();
      const storage = getStorage();
      if (storage) {
        try {
          if (v && typeof storage.setItem === 'function') storage.setItem(STORAGE_KEY, v);
          else if (!v && typeof storage.removeItem === 'function') storage.removeItem(STORAGE_KEY);
        } catch (_e) {}
      }
      dismissedThisLoad = false;
    }

    function clearToken(){
      setToken('');
    }

    function hasToken(){
      return !!getToken();
    }

    function getBaseHref(){
      try {
        if (envWindow && envWindow.location && envWindow.location.href) {
          return String(envWindow.location.href);
        }
        if (envWindow && envWindow.location && envWindow.location.origin) {
          return String(envWindow.location.origin) + '/';
        }
      } catch (_e) {}
      return 'http://localhost/';
    }

    function getBaseOrigin(){
      try {
        if (envWindow && envWindow.location && envWindow.location.origin) {
          const parsedOrigin = new URL(String(envWindow.location.origin));
          if (parsedOrigin.protocol === 'http:' || parsedOrigin.protocol === 'https:') {
            return parsedOrigin.origin;
          }
        }
        const base = new URL(getBaseHref());
        if (base.protocol === 'http:' || base.protocol === 'https:') {
          return base.origin;
        }
      } catch (_e) {}
      return '';
    }

    function extractUrlString(input){
      if (typeof input === 'string') return input;
      if (typeof URL === 'function' && input instanceof URL) return input.href;
      if (input && typeof input === 'object' && typeof input.url === 'string') return input.url;
      return '';
    }

    function isSameOrigin(input){
      try {
        const rawUrl = extractUrlString(input);
        if (!rawUrl) return false;
        const baseOrigin = getBaseOrigin();
        if (!baseOrigin) return false;
        const resolved = new URL(rawUrl, getBaseHref());
        if (resolved.protocol !== 'http:' && resolved.protocol !== 'https:') return false;
        return resolved.origin === baseOrigin;
      } catch (_e) {
        return false;
      }
    }

    function makeHeaders(rawHeaders){
      if (typeof Headers === 'function') {
        return new Headers(rawHeaders || {});
      }
      const map = new Map();
      if (rawHeaders && typeof rawHeaders.forEach === 'function') {
        rawHeaders.forEach((v, k) => map.set(String(k).toLowerCase(), [String(k), String(v)]));
      } else if (rawHeaders && typeof rawHeaders === 'object') {
        Object.keys(rawHeaders).forEach((k) => {
          map.set(String(k).toLowerCase(), [String(k), String(rawHeaders[k])]);
        });
      }
      return {
        get: (name) => {
          const hit = map.get(String(name || '').toLowerCase());
          return hit ? hit[1] : null;
        },
        set: (name, value) => {
          map.set(String(name || '').toLowerCase(), [String(name), String(value)]);
        },
        has: (name) => map.has(String(name || '').toLowerCase()),
        delete: (name) => map.delete(String(name || '').toLowerCase()),
        forEach: (cb) => map.forEach((entry) => cb(entry[1], entry[0])),
      };
    }

    function withAuth(init, token, attemptSignal){
      const base = (init && typeof init === 'object') ? init : null;
      const hasTimeoutProp = !!(base && Object.prototype.hasOwnProperty.call(base, 'timeoutMs'));
      if (!token && !attemptSignal && !hasTimeoutProp) {
        return init;
      }
      const out = base ? Object.assign({}, base) : {};
      if (hasTimeoutProp) {
        delete out.timeoutMs;
      }
      delete out.onAuthChallenge;
      delete out.retryAfterAuth;
      if (attemptSignal) {
        out.signal = attemptSignal;
      }
      if (token) {
        const headers = makeHeaders(out.headers);
        headers.set('Authorization', 'Bearer ' + token);
        out.headers = headers;
      }
      return out;
    }

    function wantsBearerChallenge(res){
      if (!res || res.status !== 401) return false;
      try {
        const hdrs = res.headers;
        if (!hdrs) return false;
        const val = typeof hdrs.get === 'function'
          ? hdrs.get('www-authenticate')
          : (hdrs['www-authenticate'] || hdrs['WWW-Authenticate'] || '');
        return String(val || '').toLowerCase().indexOf('bearer') === 0;
      } catch (_e) {
        return false;
      }
    }

    function canRenderDomModal(){
      return !!(
        envDocument
        && envDocument.body
        && typeof envDocument.body.appendChild === 'function'
        && typeof envDocument.createElement === 'function'
      );
    }

    function openDomTokenModal(){
      return new Promise((resolve) => {
        const doc = envDocument;
        const body = doc.body;
        const prevFocus = doc.activeElement || null;
        const existing = typeof doc.getElementById === 'function'
          ? doc.getElementById('relaytvApiTokenModal')
          : null;
        if (existing) {
          try {
            if (typeof existing.remove === 'function') existing.remove();
            else if (existing.parentNode && typeof existing.parentNode.removeChild === 'function') {
              existing.parentNode.removeChild(existing);
            }
          } catch (_e) {}
        }

        // A body-level overlay is inert behind a native modal (TV remote).
        // Put the token prompt on the same browser dialog stack in that case.
        const nested = !!doc.querySelector?.('dialog[open]');
        const backdrop = doc.createElement(nested ? 'dialog' : 'div');
        backdrop.id = 'relaytvApiTokenModal';
        backdrop.className = 'modalBackdrop relaytvAuthModalBackdrop';
        backdrop.setAttribute('role', 'dialog');
        backdrop.setAttribute('aria-modal', 'true');
        backdrop.setAttribute('aria-labelledby', 'relaytvApiTokenTitle');
        if (backdrop.style) {
          backdrop.style.position = 'fixed';
          backdrop.style.inset = '0';
          backdrop.style.zIndex = '9999';
          backdrop.style.display = 'flex';
          backdrop.style.alignItems = 'center';
          backdrop.style.justifyContent = 'center';
          backdrop.style.padding = '16px';
          backdrop.style.background = 'rgba(5, 7, 13, 0.78)';
          if (nested) {
            Object.assign(backdrop.style, {
              width: '100%', height: '100%', maxWidth: 'none', maxHeight: 'none',
              margin: '0', border: '0', boxSizing: 'border-box',
            });
          }
        }

        const dialog = doc.createElement('div');
        dialog.className = 'modal relaytvAuthModal';
        if (dialog.style) {
          dialog.style.width = 'min(420px, 100%)';
          dialog.style.padding = '18px';
          dialog.style.borderRadius = '16px';
          dialog.style.background = '#101827';
          dialog.style.color = '#f1f5f9';
          dialog.style.border = '1px solid rgba(148, 163, 184, 0.25)';
          dialog.style.boxShadow = '0 24px 48px rgba(0, 0, 0, 0.55)';
        }

        const title = doc.createElement('div');
        title.id = 'relaytvApiTokenTitle';
        title.className = 'modalTitle';
        title.textContent = _t('peers.api_token', null, 'API token');

        const promptText = doc.createElement('p');
        promptText.className = 'helperTxt';
        promptText.textContent = _t(
          'errors.api_token_prompt',
          null,
          'This RelayTV server requires an API token for control actions.\nEnter the API token (RELAYTV_API_TOKEN):'
        );

        const input = doc.createElement('input');
        input.id = 'relaytvApiTokenModalInput';
        input.className = 'input';
        input.type = 'password';
        input.autocomplete = 'off';
        input.spellcheck = false;
        input.placeholder = _t('settings.api_token_placeholder', null, 'Enter RELAYTV_API_TOKEN…');
        input.setAttribute('aria-label', _t('peers.api_token', null, 'API token'));
        if (input.style) {
          input.style.width = '100%';
          input.style.boxSizing = 'border-box';
          input.style.marginTop = '10px';
        }

        const actions = doc.createElement('div');
        actions.className = 'modalBtns amActions';
        if (actions.style) {
          actions.style.display = 'flex';
          actions.style.justifyContent = 'flex-end';
          actions.style.gap = '10px';
          actions.style.marginTop = '14px';
        }

        const cancelBtn = doc.createElement('button');
        cancelBtn.id = 'relaytvApiTokenCancelBtn';
        cancelBtn.type = 'button';
        cancelBtn.setAttribute('data-action', 'cancel');
        cancelBtn.textContent = _t('common.cancel', null, 'Cancel');

        const submitBtn = doc.createElement('button');
        submitBtn.id = 'relaytvApiTokenSubmitBtn';
        submitBtn.type = 'button';
        submitBtn.className = 'good';
        submitBtn.setAttribute('data-action', 'submit');
        submitBtn.textContent = _t('common.save', null, 'Save');

        actions.appendChild(cancelBtn);
        actions.appendChild(submitBtn);
        dialog.appendChild(title);
        dialog.appendChild(promptText);
        dialog.appendChild(input);
        dialog.appendChild(actions);
        backdrop.appendChild(dialog);

        let settled = false;
        const onKeyDown = (event) => {
          if (!event) return;
          if (event.key === 'Escape') {
            if (typeof event.preventDefault === 'function') event.preventDefault();
            if (typeof event.stopPropagation === 'function') event.stopPropagation();
            if (typeof event.stopImmediatePropagation === 'function') event.stopImmediatePropagation();
            settle('');
          } else if (event.key === 'Enter' && event.target === input) {
            if (typeof event.preventDefault === 'function') event.preventDefault();
            if (typeof event.stopPropagation === 'function') event.stopPropagation();
            if (typeof event.stopImmediatePropagation === 'function') event.stopImmediatePropagation();
            settle(input.value);
          }
        };

        function cleanup(){
          try {
            if (typeof doc.removeEventListener === 'function') {
              doc.removeEventListener('keydown', onKeyDown, true);
            }
          } catch (_e) {}
          try {
            if (typeof backdrop.remove === 'function') backdrop.remove();
            else if (backdrop.parentNode && typeof backdrop.parentNode.removeChild === 'function') {
              backdrop.parentNode.removeChild(backdrop);
            }
          } catch (_e) {}
          try {
            if (prevFocus && typeof prevFocus.focus === 'function') prevFocus.focus();
          } catch (_e) {}
        }

        function settle(value){
          if (settled) return;
          settled = true;
          cleanup();
          resolve(String(value == null ? '' : value).trim());
        }

        const onCancel = () => settle('');
        const onSubmit = () => settle(input.value);
        cancelBtn.onclick = onCancel;
        submitBtn.onclick = onSubmit;
        if (typeof cancelBtn.addEventListener === 'function') {
          cancelBtn.addEventListener('click', onCancel);
        }
        if (typeof submitBtn.addEventListener === 'function') {
          submitBtn.addEventListener('click', onSubmit);
        }
        if (typeof input.addEventListener === 'function') {
          input.addEventListener('keydown', onKeyDown);
        }
        if (typeof backdrop.addEventListener === 'function') {
          backdrop.addEventListener('click', (event) => {
            if (event && event.target === backdrop) settle('');
          });
          backdrop.addEventListener('keydown', onKeyDown);
        }
        if (typeof doc.addEventListener === 'function') {
          doc.addEventListener('keydown', onKeyDown, true);
        }

        body.appendChild(backdrop);
        if (nested && typeof backdrop.showModal === 'function') {
          backdrop.addEventListener('cancel', onCancel);
          backdrop.showModal();
        }
        try {
          if (typeof input.focus === 'function') input.focus();
        } catch (_e) {}
      });
    }

    function promptForToken(){
      if (inflightPromptPromise) return inflightPromptPromise;
      const run = Promise.resolve().then(() => {
        if (canRenderDomModal()) {
          return openDomTokenModal();
        }
        if (envWindow && typeof envWindow.prompt === 'function') {
          const entered = envWindow.prompt(
            _t(
              'errors.api_token_prompt',
              null,
              'This RelayTV server requires an API token for control actions.\nEnter the API token (RELAYTV_API_TOKEN):'
            ),
            ''
          );
          return String(entered || '').trim();
        }
        return '';
      }).finally(() => {
        if (inflightPromptPromise === run) inflightPromptPromise = null;
      });
      inflightPromptPromise = run;
      return run;
    }

    function raceWithAbortSignal(promise, signal){
      if (!signal) return promise;
      if (signal.aborted) return Promise.reject(makeAbortError());
      return new Promise((resolve, reject) => {
        let done = false;
        const onAbort = () => {
          if (done) return;
          done = true;
          cleanup();
          reject(makeAbortError());
        };
        const cleanup = () => {
          if (typeof signal.removeEventListener === 'function') {
            try { signal.removeEventListener('abort', onAbort); } catch (_e) {}
          }
        };
        if (typeof signal.addEventListener === 'function') {
          signal.addEventListener('abort', onAbort, {once: true});
        }
        promise.then(
          (val) => {
            if (done) return;
            done = true;
            cleanup();
            resolve(val);
          },
          (err) => {
            if (done) return;
            done = true;
            cleanup();
            reject(err);
          }
        );
      });
    }

    function acquireTokenAfter401(failedWithToken){
      if (inflightChallengePromise) return inflightChallengePromise;
      const current = getToken();
      if (current && current !== failedWithToken) {
        return Promise.resolve(current);
      }
      if (dismissedThisLoad) {
        return Promise.resolve('');
      }
      const run = promptForToken().then((entered) => {
        const trimmed = String(entered || '').trim();
        if (trimmed) {
          setToken(trimmed);
          return trimmed;
        }
        dismissedThisLoad = true;
        return '';
      }).finally(() => {
        if (inflightChallengePromise === run) inflightChallengePromise = null;
      });
      inflightChallengePromise = run;
      return run;
    }

    function resolveTransport(){
      if (explicitFetch) return explicitFetch;
      if (envWindow && typeof envWindow.fetch === 'function' && envWindow.fetch !== wrappedFetchRef) {
        return envWindow.fetch.bind(envWindow);
      }
      if (capturedNativeFetch) return capturedNativeFetch;
      if (typeof fetch === 'function') return fetch;
      throw new Error('fetch is unavailable');
    }

    function getRequestSignal(input, init){
      if (init && init.signal) return init.signal;
      if (input && typeof input === 'object' && input.signal) return input.signal;
      return null;
    }

    function createAttemptAbort(callerSignal, timeoutMs){
      if (callerSignal && callerSignal.aborted) {
        return {
          signal: callerSignal,
          didTimeOut: () => false,
          cleanup: () => {},
        };
      }
      const hasTimeout = Number.isFinite(timeoutMs) && timeoutMs > 0;
      if (!hasTimeout || typeof AbortController === 'undefined') {
        return {
          signal: callerSignal || null,
          didTimeOut: () => false,
          cleanup: () => {},
        };
      }
      const controller = new AbortController();
      let timedOut = false;
      let onCallerAbort = null;
      if (callerSignal && typeof callerSignal.addEventListener === 'function') {
        onCallerAbort = () => {
          try { controller.abort(); } catch (_e) {}
        };
        callerSignal.addEventListener('abort', onCallerAbort, {once: true});
      }
      const timer = setTimeout(() => {
        timedOut = true;
        try { controller.abort(); } catch (_e) {}
      }, timeoutMs);
      return {
        signal: controller.signal,
        didTimeOut: () => timedOut,
        cleanup: () => {
          clearTimeout(timer);
          if (callerSignal && onCallerAbort && typeof callerSignal.removeEventListener === 'function') {
            try { callerSignal.removeEventListener('abort', onCallerAbort); } catch (_e) {}
          }
        },
      };
    }

    async function executeSingleAttempt(input, init, token, callerSignal, timeoutMs){
      if (callerSignal && callerSignal.aborted) {
        throw makeAbortError();
      }
      const transport = resolveTransport();
      const attemptAbort = createAttemptAbort(callerSignal, timeoutMs);
      const reqInit = withAuth(init, token, attemptAbort.signal);
      try {
        return await transport(input, reqInit);
      } catch (err) {
        if (attemptAbort.didTimeOut() && (!callerSignal || !callerSignal.aborted)) {
          if (err && typeof err === 'object') {
            try {
              err.timedOut = true;
              throw err;
            } catch (_assignErr) {
              const abortErr = makeAbortError();
              abortErr.timedOut = true;
              throw abortErr;
            }
          }
          const abortErr = makeAbortError();
          abortErr.timedOut = true;
          throw abortErr;
        }
        throw err;
      } finally {
        attemptAbort.cleanup();
      }
    }

    async function apiFetch(input, init){
      const callerSignal = getRequestSignal(input, init);
      if (callerSignal && callerSignal.aborted) {
        throw makeAbortError();
      }
      const rawTimeout = init && init.timeoutMs;
      const timeoutMs = Number(rawTimeout || 0);
      const perAttemptTimeoutMs = (Number.isFinite(timeoutMs) && timeoutMs > 0) ? timeoutMs : 0;
      const sameOrigin = isSameOrigin(input);
      const token = sameOrigin ? getToken() : '';

      const res = await executeSingleAttempt(input, init, token, callerSignal, perAttemptTimeoutMs);
      if (res && res.status === 401 && sameOrigin && wantsBearerChallenge(res)) {
        if (callerSignal && callerSignal.aborted) {
          throw makeAbortError();
        }
        // The prompt below can stay open indefinitely. Let a caller hide data
        // this session may no longer read before it appears.
        if (init && typeof init.onAuthChallenge === 'function') {
          try { init.onAuthChallenge(); } catch (_e) {}
        }
        const nextToken = await raceWithAbortSignal(acquireTokenAfter401(token), callerSignal);
        if (callerSignal && callerSignal.aborted) {
          throw makeAbortError();
        }
        if (nextToken && init?.retryAfterAuth !== false) {
          const retryRes = await executeSingleAttempt(input, init, nextToken, callerSignal, perAttemptTimeoutMs);
          if (retryRes && retryRes.status === 401 && getToken() === nextToken) {
            clearToken();
          }
          return retryRes;
        }
      }
      return res;
    }

    function authMeta(){
      return {
        hasToken,
        setToken,
        clearToken,
        probeStatus: async () => {
          const tok = getToken();
          const transport = resolveTransport();
          const reqOpts = tok ? withAuth({method: 'POST'}, tok) : {method: 'POST'};
          const r = await transport('/auth/check', reqOpts);
          if (r && r.status === 401) {
            return {tokenRequired: true, authorized: false, hasStored: !!tok};
          }
          if (r && r.ok) {
            const j = await r.json().catch(() => ({}));
            return {tokenRequired: !!j.token_required, authorized: true, hasStored: !!tok};
          }
          return {tokenRequired: false, authorized: true, hasStored: !!tok};
        },
      };
    }

    function installGlobalFetch(targetWin){
      const win = targetWin || envWindow;
      if (!win || typeof win.fetch !== 'function') return null;
      if (win.fetch === wrappedFetchRef && win.RelayTVClientAuth) {
        return win.RelayTVClientAuth;
      }
      if (!win.fetch.__relayTvWrapped) {
        capturedNativeFetch = win.fetch.bind(win);
      }
      if (!wrappedFetchRef) {
        wrappedFetchRef = function relayTvFetch(input, init){
          return apiFetch(input, init);
        };
        wrappedFetchRef.__relayTvWrapped = true;
      }
      win.fetch = wrappedFetchRef;
      const clientAuth = authMeta();
      try { win.RelayTVClientAuth = clientAuth; } catch (_e) {}
      return clientAuth;
    }

    function setBootSettings(settings){
      if (settings && typeof settings === 'object') {
        bootSettingsSnapshot = settings;
      }
      return bootSettingsSnapshot;
    }

    function peekBootSettings(){
      return bootSettingsSnapshot;
    }

    function clearBootSettings(){
      bootSettingsSnapshot = null;
      bootSettingsPromise = null;
    }

    function getBootSettings(fetcher){
      if (bootSettingsSnapshot) return Promise.resolve(bootSettingsSnapshot);
      if (bootSettingsPromise) return bootSettingsPromise;
      const loadFn = typeof fetcher === 'function'
        ? fetcher
        : async () => {
          const r = await apiFetch('/settings', {cache: 'no-store'});
          if (!r || !r.ok) throw new Error('settings failed');
          return await r.json();
        };
      const run = Promise.resolve().then(loadFn).then((data) => {
        if (data && typeof data === 'object') bootSettingsSnapshot = data;
        return data;
      }).finally(() => {
        if (bootSettingsPromise === run) bootSettingsPromise = null;
      });
      bootSettingsPromise = run;
      return run;
    }

    return {
      STORAGE_KEY,
      fetch: apiFetch,
      getToken,
      setToken,
      clearToken,
      hasToken,
      isSameOrigin,
      promptForToken,
      installGlobalFetch,
      getBootSettings,
      setBootSettings,
      peekBootSettings,
      clearBootSettings,
      createApiClient,
    };
  }

  const defaultClient = createApiClient();
  return Object.assign({}, defaultClient, { createApiClient });
});
