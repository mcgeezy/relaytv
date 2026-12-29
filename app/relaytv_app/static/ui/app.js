// --- i18n helpers (safe when i18n.js is absent, e.g. in isolated test sandboxes)
function _t(key, vars, fallback){
  try {
    const api = (typeof window !== 'undefined' && window) ? window.RelayTVI18n : null;
    if (api && typeof api.t === 'function'){
      const out = api.t(key, vars || undefined);
      if (typeof out === 'string' && out && out !== key) return out;
    }
  } catch(_e) {}
  return (typeof fallback === 'string') ? fallback : String(key);
}

// Localized language name for a BCP-47/ISO code; uppercase code when unknown.
function _langLabel(code){
  const raw = String(code == null ? '' : code).trim();
  if (!raw) return '';
  try {
    const api = (typeof window !== 'undefined' && window) ? window.RelayTVI18n : null;
    if (api && typeof api.formatLanguageName === 'function'){
      const out = api.formatLanguageName(raw);
      if (typeof out === 'string' && out) return out;
    }
  } catch(_e) {}
  return raw.toUpperCase();
}

// --- Optional API token support (RELAYTV_API_TOKEN, docs/API.md) -----------
// When the operator enables the write-endpoint token, browsers must send
// Authorization: Bearer <token>. The token lives in localStorage and is
// attached transparently to same-origin requests; on the first rejected
// write we prompt once, store the entered token, and retry.
(function(){
  const sharedApi = (typeof window !== 'undefined' && window && window.RelayTvApi)
    || (typeof RelayTvApi !== 'undefined' ? RelayTvApi : null);
  if (sharedApi && typeof sharedApi.installGlobalFetch === 'function') {
    sharedApi.installGlobalFetch(window);
    return;
  }
  const STORAGE_KEY = 'relaytv_api_token';
  let promptedThisLoad = false;

  function storedToken(){
    try { return (window.localStorage.getItem(STORAGE_KEY) || '').trim(); } catch(_e) { return ''; }
  }
  function storeToken(value){
    try {
      const v = String(value || '').trim();
      if (v) window.localStorage.setItem(STORAGE_KEY, v);
      else window.localStorage.removeItem(STORAGE_KEY);
    } catch(_e) {}
  }
  function isSameOrigin(input){
    try {
      const url = typeof input === 'string'
        ? input
        : (input instanceof URL ? input.href : ((input && input.url) || ''));
      return new URL(url, window.location.href).origin === window.location.origin;
    } catch(_e) { return false; }
  }
  function withAuth(opts, token){
    const out = Object.assign({}, opts || {});
    const headers = new Headers((opts && opts.headers) || {});
    headers.set('Authorization', 'Bearer ' + token);
    out.headers = headers;
    return out;
  }

  const nativeFetch = window.fetch.bind(window);
  window.fetch = async function(input, opts){
    const onAuthChallenge = opts && opts.onAuthChallenge;
    const retryAfterAuth = opts?.retryAfterAuth !== false;
    if (onAuthChallenge || opts?.retryAfterAuth !== undefined){
      opts = Object.assign({}, opts);
      delete opts.onAuthChallenge;
      delete opts.retryAfterAuth;
    }
    const sameOrigin = isSameOrigin(input);
    const token = sameOrigin ? storedToken() : '';
    let res = await nativeFetch(input, token ? withAuth(opts, token) : opts);
    if (res.status === 401 && sameOrigin && !promptedThisLoad){
      let wantsBearer = false;
      try { wantsBearer = ((res.headers.get('www-authenticate') || '').toLowerCase().indexOf('bearer') === 0); } catch(_e) {}
      if (wantsBearer){
        promptedThisLoad = true;
        if (typeof onAuthChallenge === 'function'){
          try { onAuthChallenge(); } catch(_e) {}
          // window.prompt blocks painting, so give the change time to show.
          await new Promise((resolve) => setTimeout(resolve, 50));
        }
        const entered = window.prompt(_t('errors.api_token_prompt', null, 'This RelayTV server requires an API token for control actions.\nEnter the API token (RELAYTV_API_TOKEN):'), '');
        const v = String(entered || '').trim();
        if (v){
          storeToken(v);
          if (!retryAfterAuth) {
            promptedThisLoad = false;
            return res;
          }
          const retryOpts = Object.assign({}, opts || {});
          delete retryOpts.signal;
          res = await nativeFetch(input, withAuth(retryOpts, v));
          if (res.status === 401){
            storeToken('');
            promptedThisLoad = false;
          }
        }
      }
    }
      return res;
    };
    try {
      window.RelayTVClientAuth = {
        hasToken: () => !!storedToken(),
        setToken: (val) => { storeToken(val); promptedThisLoad = false; },
        clearToken: () => { storeToken(''); promptedThisLoad = false; },
        probeStatus: async () => {
          const tok = storedToken();
          const reqOpts = tok ? withAuth({method: 'POST'}, tok) : {method: 'POST'};
          const r = await nativeFetch('/auth/check', reqOpts);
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
    } catch(_e) {}
  })();

function _fetchWithTimeout(url, opts, timeoutMs){
  const ms = Number(timeoutMs || 0);
  const hasApiFetch = typeof window !== 'undefined' && window && window.RelayTvApi && typeof window.RelayTvApi.fetch === 'function';
  if (hasApiFetch) {
    const finalOpts = (Number.isFinite(ms) && ms > 0)
      ? Object.assign({}, opts || {}, {timeoutMs: ms})
      : (opts || {});
    return window.RelayTvApi.fetch(url, finalOpts);
  }
  if (!(Number.isFinite(ms) && ms > 0) || typeof AbortController === 'undefined'){
    return fetch(url, opts || {});
  }
  const controller = new AbortController();
  const finalOpts = Object.assign({}, opts || {}, {signal: controller.signal});
  const timer = setTimeout(() => {
    try { controller.abort(); } catch(_e) {}
  }, ms);
  return fetch(url, finalOpts).finally(() => clearTimeout(timer));
}

// Turn a rejected response into one short line worth showing the user.
async function _commandErrorDetail(response){
  const _tt = (typeof _t === 'function') ? _t : (_k, _v, f) => (typeof f === 'string' ? f : String(_k));
  const status = Number(response && response.status) || 0;
  let payload = null;
  try {
    const parsed = await response.json();
    if (parsed && typeof parsed === 'object') payload = parsed;
  } catch(_e) {}
  if (payload){
    const rawCode = payload.error_code
      || (payload.error && typeof payload.error === 'object' ? payload.error.code : '')
      || (payload.detail && typeof payload.detail === 'object' ? payload.detail.code : '');
    const code = String(rawCode || '').trim().toLowerCase().replace(/[^a-z0-9_]/g, '');
    if (code){
      const key = `errors.${code}`;
      const api = (typeof window !== 'undefined' && window && window.RelayTVI18n)
        || (typeof globalThis !== 'undefined' && globalThis.RelayTVI18n)
        || null;
      if (api && typeof api.t === 'function'){
        try {
          const translated = api.t(key);
          if (typeof translated === 'string' && translated && translated !== key){
            return translated.replace(/\s+/g, ' ').trim().slice(0, 120);
          }
        } catch(_e) {}
      }
    }
  }
  if (status === 401 || status === 403) return _tt('errors.not_authorized', null, 'Not authorized — check API token');
  let detail = '';
  if (payload){
    if (typeof payload.detail === 'string'){
      detail = payload.detail;
    } else if (payload.detail && typeof payload.detail === 'object' && typeof payload.detail.message === 'string'){
      detail = payload.detail.message;
    } else if (payload.error && typeof payload.error === 'object' && typeof payload.error.message === 'string'){
      detail = payload.error.message;
    } else if (typeof payload.message === 'string'){
      detail = payload.message;
    }
  }
  // Collapse to a single short line: it goes in a one-line badge, and the
  // server's detail is free text we do not control the length of.
  detail = detail.replace(/\s+/g, ' ').trim().slice(0, 120);
  return detail || _tt('errors.command_failed_http', {status: status || '?'}, `Command failed (HTTP ${status || '?'})`);
}

async function post(path, body, postOpts) {
  const _tt = (typeof _t === 'function') ? _t : (_k, _v, f) => (typeof f === 'string' ? f : String(_k));
  const opts = {
    method: 'POST',
    headers: {'Content-Type':'application/json'},
    body: body ? JSON.stringify(body) : '{}'
  };
  // Generous timeout: Android wifi power-save adds seconds of first-packet
  // latency right when the user picks the phone up.
  let response = null;
  let unreachable = false;
  try {
    response = await _fetchWithTimeout(path, opts, 5000);
  } catch(_e) {
    // A network error doesn't prove the request never reached the server (the
    // connection can drop after the command lands), and most commands are
    // toggles or relative seeks where a resend would double-apply. Only
    // retry commands the caller marked idempotent (absolute sets); everything
    // else surfaces the failure so the user can retap.
    unreachable = true;
    if (postOpts && postOpts.idempotent) {
      try {
        response = await _fetchWithTimeout(path, opts, 5000);
        unreachable = false;
      } catch(_e2) {}
    }
  }

  if (unreachable || !response){
    _connSignal(false, {sticky: true, message: _tt('errors.command_failed_connection', null, 'Command failed — check connection')});
    refresh().catch(() => null);
    return {ok: false, status: 0, detail: 'unreachable', reached: false};
  }

  // The request arrived and the server answered. A resend would double-apply,
  // so a rejection is never retried here regardless of `idempotent` — it is
  // reported instead.
  if (!response.ok){
    const detail = await _commandErrorDetail(response);
    _commandRejected(detail);
    refresh().catch(() => null);
    return {ok: false, status: response.status, detail, reached: true};
  }

  _connSignal(true);
  refresh().catch(() => null);
  return {ok: true, status: response.status, detail: '', reached: true};
}

// --- Manual URL modal + clipboard helpers
async function clipboardText(){
  try {
    // Clipboard read is restricted in many contexts (must be secure context + user gesture).
    if (!window.isSecureContext) return "";
    if (!navigator.clipboard || !navigator.clipboard.readText) return "";
    return (await navigator.clipboard.readText()) || "";
  } catch (_) {
    return "";
  }
}

function looksLikeUrl(s){
  if (!s) return false;
  const t = String(s).trim();
  const isScheme = /^(?:https?|rtsps?):\/\//i.test(t);
  const isWww = !isScheme && /^www\./i.test(t);
  if (!isScheme && !isWww) return false;
  const candidate = isWww ? 'https://' + t : t;
  if (/\s/.test(candidate)) return false;
  if (typeof URL === 'function') {
    try {
      const parsed = new URL(candidate);
      const host = String(parsed.hostname || '').trim().toLowerCase();
      if (!host || (isWww && host === 'www.')) return false;
      return true;
    } catch (_) {
      return false;
    }
  }
  return isWww
    ? /^www\.[^.\s/?#:]+/i.test(t)
    : /^(?:https?|rtsps?):\/\/(?:[^/@\s]+@)?(?:\[[^\];/?#\s]+\]|[^/:?#@\s]+)/i.test(t);
}

function normalizeUrl(s){
  const t = String(s || "").trim();
  if (!t) return "";
  if (/^(?:https?|rtsps?):\/\//i.test(t)) {
    return t.replace(/^(?:https?|rtsps?)(?=:\/\/)/i, (scheme) => scheme.toLowerCase());
  }
  if (/^www\./i.test(t)) return "https://" + t;
  return t;
}

function _setAddHelper(msg, kind){
  const el = document.getElementById('addHelperTxt');
  if (!el) return;
  el.classList.remove('err', 'ok');
  if (kind === 'err' || kind === 'ok') el.classList.add(kind);
  if (String(msg || '').trim()) {
    el.textContent = String(msg).trim();
    return;
  }
  const tt = (typeof _t === 'function') ? _t : (_k, _v, f) => (typeof f === 'string' ? f : String(_k));
  const fallback = String(el.getAttribute('data-default') || '').trim();
  el.textContent = String(tt('link.tip_clipboard_paste_works_automatically', null, fallback) || fallback).trim();
}

async function openAddUrl(){
  const bd = document.getElementById('addBackdrop');
  const inp = document.getElementById('addUrlInput');
  if (!bd || !inp) return;
  if (!bd.classList.contains('hidden')) return;
  bd.classList.remove('hidden');
  _uiPushLayer();
  _setAddHelper('', '');
  const clip = await clipboardText();
  if (looksLikeUrl(clip) && !inp.value.trim()) inp.value = normalizeUrl(clip);
  window.RelayTVPlaylistQueue?.update();
  inp.focus();
  inp.select();
}

function closeAddUrl(opts){
  const bd = document.getElementById('addBackdrop');
  if (!bd) return;
  const fromNav = !!(opts && opts.fromNav);
  if (!fromNav && !bd.classList.contains('hidden') && __uiNavDepth > 0) {
    try { history.back(); } catch (_e) {}
    return;
  }
  bd.classList.add('hidden');
  if (typeof _flushDeferredStatusRender === 'function') _flushDeferredStatusRender();
}

async function pasteIntoAddUrl(){
  const inp = document.getElementById('addUrlInput');
  if (!inp) return;
  let clip = '';
  let blockedReason = '';
  if (!window.isSecureContext) {
    blockedReason = _t('link.paste_unavailable_secure', null, 'Paste unavailable here. Use HTTPS/localhost (secure context) to access clipboard.');
  } else if (!navigator.clipboard || !navigator.clipboard.readText) {
    blockedReason = _t('link.paste_unavailable_browser', null, 'Paste unavailable in this browser/runtime (Clipboard API not exposed).');
  } else {
    try {
      clip = (await navigator.clipboard.readText()) || '';
    } catch (_e) {
      blockedReason = _t('link.clipboard_blocked', null, 'Clipboard access blocked. Allow clipboard permissions and retry.');
    }
  }
  if (clip) {
    inp.value = normalizeUrl(clip);
    window.RelayTVPlaylistQueue?.update();
    _setAddHelper(_t('link.pasted', null, 'Pasted from clipboard.'), 'ok');
  } else if (blockedReason) {
    _setAddHelper(blockedReason, 'err');
  } else {
    _setAddHelper(_t('link.clipboard_empty', null, 'Clipboard is empty.'), '');
  }
  inp.focus();
  inp.select();
}

// Guards the window between submitting and the modal closing. Resolving a link
// can take seconds, and the modal stays open and clickable throughout — a
// second tap in that window used to add the item all over again.
let addUrlSubmitting = false;

async function submitAddUrl(mode){
  const _tt = (typeof _t === 'function') ? _t : (_k, _v, f) => (typeof f === 'string' ? f : String(_k));
  if (addUrlSubmitting) return;
  const inp = document.getElementById('addUrlInput');
  if (!inp) return;
  const url = normalizeUrl(inp.value);
  const playlist = window.RelayTVPlaylistQueue?.linkInfo(url);
  if (playlist && !playlist.hasVideo){
    if (!playlist.dynamic) await window.RelayTVPlaylistQueue.submit();
    return;
  }
  if (!looksLikeUrl(url)) {
    const invalidMsg = _tt('link.invalid_url', null, 'Please enter a valid URL (starting with http(s)://, rtsp(s)://, or www.)');
    if (typeof _setAddHelper === 'function') _setAddHelper(invalidMsg, 'err');
    alert(invalidMsg);
    inp.focus();
    return;
  }

  addUrlSubmitting = true;
  try {
    const result = (mode === 'queue')
      ? await post('/enqueue', {url, playlist_mode:'video'})
      : await post('/play_now', {url, playlist_mode:'video', preserve_current:true, preserve_to:'queue_front', resume_current:true, reason:'add_menu'});
    // Keep the modal open when the server refused, so the link is still there
    // to retry or correct. Closing it used to look exactly like success.
    if (result && result.ok === false){
      _setAddHelper(result.detail || _tt('link.add_failed', null, 'Could not add that link.'), 'err');
      return;
    }
    closeAddUrl();
  } finally {
    addUrlSubmitting = false;
  }
}

function openNotifyModal(){
  closeHeaderMenu();
  const bd = document.getElementById('notifyBackdrop');
  if (!bd || !bd.classList.contains('hidden')) return;
  bd.classList.remove('hidden');
  _uiPushLayer();
  _setNotifyHelper('', '');
  const txt = document.getElementById('notifyTextInput');
  if (txt) txt.focus();
}

function closeNotifyModal(opts){
  const bd = document.getElementById('notifyBackdrop');
  if (!bd) return;
  const fromNav = !!(opts && opts.fromNav);
  if (!fromNav && !bd.classList.contains('hidden') && __uiNavDepth > 0) {
    try { history.back(); } catch (_e) {}
    return;
  }
  bd.classList.add('hidden');
  if (typeof _flushDeferredStatusRender === 'function') _flushDeferredStatusRender();
}

function _setNotifyHelper(msg, kind){
  const el = document.getElementById('notifyHelperTxt');
  if (!el) return;
  el.classList.remove('err', 'ok');
  if (kind === 'err' || kind === 'ok') el.classList.add(kind);
  el.textContent = String(msg || '').trim();
}

function readNotifyImageDataUrl(file){
  return new Promise((resolve, reject) => {
    if (!file) {
      resolve('');
      return;
    }
    if (!String(file.type || '').toLowerCase().startsWith('image/')) {
      reject(new Error('Please choose an image file.'));
      return;
    }
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result || ''));
    reader.onerror = () => reject(new Error('Could not read selected image.'));
    reader.readAsDataURL(file);
  });
}

async function submitNotificationToast(){
  const titleEl = document.getElementById('notifyTitleInput');
  const textEl = document.getElementById('notifyTextInput');
  const imageEl = document.getElementById('notifyImageInput');
  const imageUrlEl = document.getElementById('notifyImageUrlInput');
  const posEl = document.getElementById('notifyPositionSelect');
  const durEl = document.getElementById('notifyDurationInput');
  const sendBtn = document.getElementById('notifySendBtn');
  const title = String(titleEl?.value || '').trim();
  const text = String(textEl?.value || '').trim();
  if (!text) {
    _setNotifyHelper(_t('notify.enter_text', null, 'Enter notification text first.'), 'err');
    if (textEl) textEl.focus();
    return;
  }
  const position = String(posEl?.value || 'top-left').trim() || 'top-left';
  let duration = Number(durEl?.value || 5);
  if (!Number.isFinite(duration)) duration = 5;
  duration = Math.min(30, Math.max(0.8, duration));
  const payload = {text, position, duration, level:'info', icon:'info'};
  if (title) payload.title = title;
  try {
    if (sendBtn) sendBtn.disabled = true;
    _setNotifyHelper(_t('notify.sending', null, 'Sending…'), '');
    const file = imageEl && imageEl.files && imageEl.files.length ? imageEl.files[0] : null;
    const imageUrl = file ? await readNotifyImageDataUrl(file) : String(imageUrlEl?.value || '').trim();
    if (imageUrl) {
      const normalizedImageUrl = normalizeUrl(imageUrl);
      if (!/^(https?:\/\/|\/|data:image\/)/i.test(normalizedImageUrl)) {
        throw new Error('Image URL must start with http(s)://, www., /, or data:image/.');
      }
      payload.image_url = normalizedImageUrl;
    }
    const r = await _fetchWithTimeout('/overlay', {
      method:'POST',
      headers:{'Content-Type':'application/json'},
      body: JSON.stringify(payload)
    }, 5000);
    if (!r.ok) {
      let detail = '';
      try {
        const body = await r.json();
        detail = body && body.detail ? (typeof body.detail === 'string' ? body.detail : (body.detail.message || body.detail.error || '')) : '';
      } catch(_e) {}
      throw new Error(detail || `Notification failed (${r.status})`);
    }
    _setNotifyHelper(_t('notify.sent', null, 'Notification sent.'), 'ok');
    if (imageEl) imageEl.value = '';
    if (imageUrlEl) imageUrlEl.value = '';
  } catch (e) {
    _setNotifyHelper(e && e.message ? e.message : _t('notify.failed', null, 'Notification failed.'), 'err');
  } finally {
    if (sendBtn) sendBtn.disabled = false;
  }
}

function fmtTime(s){
  if (s == null || isNaN(s)) return '--:--';
  s = Math.max(0, Math.floor(s));
  const h = Math.floor(s/3600);
  const m = Math.floor((s%3600)/60);
  const sec = s%60;
  return (h>0?`${h}:`:'') + String(m).padStart(2,'0') + ':' + String(sec).padStart(2,'0');
}

let __lastStatus = null;
let __lastStatusFullFetchTs = 0;
var __uiRealtimeMutationEpoch = 0;
var __uiRealtimePlaybackEpoch = 0;
var __uiRealtimeStatusEpoch = 0;
var __uiRealtimeQueueEpoch = 0;
var __refreshInFlight = null;
var __refreshPendingFollowup = false;
var __refreshFollowupPromise = null;
var __statusRenderDeferred = false;
// Active realtime transport wrapper: {kind, handle, generation}.
let __uiEventSource = null;
let __uiEventSourceLastTs = 0;
let __uiEventSourceBornTs = 0;
let __uiEventReconnectTimer = 0;
let __uiEventGeneration = 0;
let __uiEventConnectInFlight = false;
let __uiEventFailureCount = 0;
let __uiRealtimeCapabilities = null;
const __uiRealtimePolicy = window.RelayTVRealtime.createPolicy({
  fallbackCapabilities:{
    protocol_version:0,
    preferred_transport:'sse',
    websocket:{enabled:false},
    sse:{enabled:true, ui:'/ui/events'},
  },
  capabilityTtlMs:300000,
  websocketCooldownMs:60000,
});
const __uiRealtimeSequence = window.RelayTVRealtime.createSequenceTracker();
let __remoteVolumeKnownValue = null;

function _mergePlaybackStateIntoStatus(base, fast){
  const out = Object.assign({}, (base && typeof base === 'object') ? base : {});
  const src = (fast && typeof fast === 'object') ? fast : null;
  if (!src) return out;
  [
    'state',
    'playing',
    'paused',
    'queue_length',
    'transition_in_progress',
    'transitioning_between_items',
    'playback_runtime_state',
    'playback_telemetry_source',
    'playback_telemetry_freshness',
    'dvr',
  ].forEach((key) => {
    if (Object.prototype.hasOwnProperty.call(src, key)) out[key] = src[key];
  });
  ['position', 'duration', 'volume', 'mute'].forEach((key) => {
    if (!Object.prototype.hasOwnProperty.call(src, key)) return;
    const value = src[key];
    if (value != null || !src.playing || !out.playing) out[key] = value;
  });
  if (Object.prototype.hasOwnProperty.call(src, 'has_now_playing')) {
    out.has_now_playing = !!src.has_now_playing;
    if (!out.has_now_playing && !src.playing && !src.paused) {
      out.now_playing = null;
      out.resume_available = false;
    }
  }
  return out;
}

function _shouldRefreshFullStatus(st, fast){
  if (!st || typeof st !== 'object') return true;
  if (!fast || typeof fast !== 'object') return true;
  const now = Date.now();
  const fastPlaying = !!fast.playing;
  const maxAgeMs = fastPlaying ? 5000 : 12000;
  if ((now - __lastStatusFullFetchTs) > maxAgeMs) return true;
  const hasNow = _hasNowPlayingItem(st, st.now_playing || {});
  if (!!fast.has_now_playing !== !!hasNow) return true;
  if (Array.isArray(st.queue) && Number(st.queue.length || 0) !== Number(fast.queue_length || 0)) return true;
  if (!Array.isArray(st.queue) && Number(fast.queue_length || 0) > 0) return true;
  return false;
}

async function _fetchFastPlaybackState(){
  const r = await _fetchWithTimeout('/playback/state', {cache:'no-store'}, 2500);
  if (!r.ok) throw new Error(`playback_state ${r.status}`);
  return await r.json();
}

async function _fetchFullStatus(){
  const r = await _fetchWithTimeout('/status', {cache:'no-store'}, 4000);
  if (!r.ok) throw new Error(`status ${r.status}`);
  return await r.json();
}

function _uiEventMarkAlive(){
  __uiEventSourceLastTs = Date.now();
  __uiEventFailureCount = 0;
  _connSignal(true);
}

function _uiEventHealthy(){
  // Server pings every 5s when idle; allow two missed pings before we call
  // the stream dead. Only real events stamp the clock, so a stream that never
  // delivers anything can never read as healthy — the fallback poll and the
  // reconnect badge stay armed while reconnect attempts are unproven.
  return !!(__uiEventSource && __uiEventSourceLastTs
    && ((Date.now() - __uiEventSourceLastTs) < 12000));
}

function _closeUiEventStream(reason='closed_by_client'){
  if (__uiEventReconnectTimer) {
    try { window.clearTimeout(__uiEventReconnectTimer); } catch (_e) {}
    __uiEventReconnectTimer = 0;
  }
  const active = __uiEventSource;
  __uiEventSource = null;
  __uiEventGeneration += 1;
  __uiEventConnectInFlight = false;
  if (active) __uiRealtimePolicy.retire(active.kind, reason, active.websocketAttempt);
  if (active && active.handle) { try { active.handle.close(); } catch (_e) {} }
}

// Reconnect on staleness, not just on a null handle: connections killed by
// Android screen-off/Doze or an AP roam often die without ever firing onerror,
// leaving a zombie EventSource that would otherwise block reconnects forever.
function _ensureUiEventStream(){
  if (__uiEventConnectInFlight) return;
  if (!__uiEventSource && __uiEventReconnectTimer) return;
  if (__uiEventSource){
    if (_uiEventHealthy()) return;
    // A fresh stream gets time to connect and deliver its first event before
    // we recycle it — but it stays "unhealthy" until that event arrives, so
    // this grace never suppresses the fallback poll.
    if ((Date.now() - __uiEventSourceBornTs) < 12000) return;
  }
  _closeUiEventStream('stale');
  connectUiEventStream();
}

// --- Connection indicator ---------------------------------------------------
let __connFailStreak = 0;
let __connBadgeStickyUntil = 0;

function _connSignal(ok, opts){
  const badge = document.getElementById('connBadge');
  if (ok){
    __connFailStreak = 0;
    if (badge && Date.now() >= __connBadgeStickyUntil){
      badge.classList.add('hidden');
      badge.classList.remove('cmdErr');
      document.body.classList.remove('connLost');
    }
    return;
  }
  const o = (opts && typeof opts === 'object') ? opts : {};
  __connFailStreak += 1;
  if (o.sticky) __connBadgeStickyUntil = Date.now() + 2500;
  if (__connFailStreak >= 2 || o.sticky){
    if (badge){
      badge.textContent = o.message || _t('header.reconnecting', null, 'Reconnecting…');
      badge.classList.remove('cmdErr');
      badge.classList.remove('hidden');
    }
    document.body.classList.add('connLost');
  }
}

// A command the server actively rejected is not a connection problem: the
// request arrived, was understood, and was refused. Reporting it as
// "Reconnecting…" sends the user to check their wifi over a 409 or an expired
// token, and dimming the remote implies the whole app is offline. Rejections
// get their own badge and leave the connLost state alone.
function _commandRejected(message){
  __connFailStreak = 0;
  __connBadgeStickyUntil = Date.now() + 3500;
  const badge = document.getElementById('connBadge');
  if (!badge) return;
  badge.textContent = String(message || _t('errors.command_rejected', null, 'Command rejected'));
  badge.classList.add('cmdErr');
  badge.classList.remove('hidden');
}

function _scheduleUiEventReconnect(){
  if (document.visibilityState !== 'visible' || __uiEventReconnectTimer) return;
  __uiEventFailureCount += 1;
  const exponent = Math.min(5, Math.max(0, __uiEventFailureCount - 1));
  const baseDelay = Math.min(30000, 1000 * (2 ** exponent));
  const delay = Math.round(baseDelay * (0.75 + (Math.random() * 0.5)));
  __uiEventReconnectTimer = window.setTimeout(() => {
    __uiEventReconnectTimer = 0;
    connectUiEventStream();
  }, delay);
}

function _parseUiEventPayload(ev){
  try {
    return JSON.parse(ev && ev.data ? ev.data : '{}');
  } catch (_e) {
    return null;
  }
}

// Queue drag state (prevents UI refresh from nuking DOM mid-drag)
let __draggingQueue = false;
let __queueRenderSignature = null;
let __queueArtworkFailed = false;

let __dragStartTs = 0;
let __queueDnDBound = false;
let __queueDnDCleanup = null;

function _queueTileFromPoint(x, y){
  const el = document.elementFromPoint(x, y);
  if (!el) return null;
  return el.closest ? el.closest('.qTile') : null;
}

function bindQueuePointerDnD(){
  if (__queueDnDBound) return;
  __queueDnDBound = true;

  const ol = document.getElementById('queue');
  if (!ol) return;

  let startFrom = null;
  let overTo = null;
  let startQueueId = '';
  let overQueueId = '';
  let startX = 0, startY = 0;
  let active = false;
  const MOVE_PX = 4;

  const cleanup = () => {
    const wasDragging = __draggingQueue;
    __draggingQueue = false;
    active = false;
    startFrom = null;
    overTo = null;
    startQueueId = '';
    overQueueId = '';
    __dragStartTs = 0;
    document.body.classList.remove('noScroll');
    document.querySelectorAll('.qTile.dragging').forEach(x => x.classList.remove('dragging'));
    document.querySelectorAll('.qTile.dragOver').forEach(x => x.classList.remove('dragOver'));
    if (wasDragging && typeof _flushDeferredStatusRender === 'function') {
      _flushDeferredStatusRender();
    }
  };

  __queueDnDCleanup = cleanup;

  const finish = async () => {
    const from = startFrom;
    const to = overTo;
    const fromQueueId = startQueueId;
    const toQueueId = overQueueId;
    const didDrag = active; // capture before cleanup() resets state
    cleanup();
    if (didDrag && from != null && to != null && from !== to) {
      await qMove(from, to, fromQueueId, toQueueId);
    }
  };

  ol.addEventListener('pointerdown', (e) => {
    const handle = e.target && e.target.closest ? e.target.closest('.qHandle') : null;
    if (!handle) return;
    const tile = handle.closest('.qTile');
    if (!tile) return;

    // Only primary mouse button; touch/pen OK.
    if (e.button != null && e.button !== 0) return;

    const fromIdx = parseInt(tile.dataset.index || '', 10);
    if (isNaN(fromIdx)) return;

    startFrom = fromIdx;
    overTo = fromIdx;
    startQueueId = String(tile.dataset.queueId || '');
    overQueueId = startQueueId;
    startX = e.clientX || 0;
    startY = e.clientY || 0;
    active = false;

    __draggingQueue = true;
    __dragStartTs = Date.now();

    tile.classList.add('dragging');
    document.body.classList.add('noScroll');

    try { ol.setPointerCapture(e.pointerId); } catch(_){}
    try { e.preventDefault(); } catch(_){}
  }, {passive:false});

  ol.addEventListener('pointermove', (e) => {
    if (!__draggingQueue || startFrom == null) return;

    const dx = (e.clientX || 0) - startX;
    const dy = (e.clientY || 0) - startY;
    if (!active && (Math.abs(dx) + Math.abs(dy) < MOVE_PX)) return;
    active = true;

    const tile = _queueTileFromPoint(e.clientX, e.clientY);
    if (!tile) return;
    const toIdx = parseInt(tile.dataset.index || '', 10);
    if (isNaN(toIdx)) return;
    overTo = toIdx;
    overQueueId = String(tile.dataset.queueId || '');

    document.querySelectorAll('.qTile.dragOver').forEach(x => x.classList.remove('dragOver'));
    tile.classList.add('dragOver');

    try { e.preventDefault(); } catch(_){}
  }, {passive:false});

  ol.addEventListener('pointerup', async (e) => { try { e.preventDefault(); } catch(_){} await finish(); }, {passive:false});
  ol.addEventListener('pointercancel', async (e) => { try { e.preventDefault(); } catch(_){} await finish(); }, {passive:false});
  const __winUp = async (e) => {
    if (!__draggingQueue) return;
    try { e.preventDefault(); } catch(_){}
    await finish();
  };
  window.addEventListener('pointerup', __winUp, {passive:false});
  window.addEventListener('pointercancel', __winUp, {passive:false});
  window.addEventListener('blur', () => cleanup(), {once:false});
}


// Scrubber state
let __scrubbing = false;
let __scrubPct = 0;
let __uiNavDepth = 0;
let __uiNavPendingForcePops = 0;

function _isHiddenEl(el){
  return !el || el.classList.contains('hidden');
}

function _uiRefreshInteractionLockActive(){
  if (document.visibilityState === 'hidden') return true;
  if (__draggingQueue) return true;
  if (__queueMenuEl) return true;
  if (__pendingRemove) return true;
  const modalIds = ['addBackdrop', 'notifyBackdrop', 'histBackdrop', 'aboutBackdrop', 'settingsBackdrop', 'langBackdrop', 'subLangBackdrop', 'peersBackdrop'];
  for (const id of modalIds) {
    const el = document.getElementById(id);
    if (!_isHiddenEl(el)) return true;
  }
  const menu = document.getElementById('hdrMenuPanel');
  if (menu && !menu.classList.contains('hidden')) return true;
  return false;
}

function _uiPushLayer(){
  try {
    history.pushState({relaytv_ui: 1, t: Date.now()}, '');
    __uiNavDepth += 1;
    return true;
  } catch (_e) { return false; }
}

function _popTvRemoteLayer(){
  if (__uiNavDepth < 1) return;
  __uiNavDepth -= 1;
  __uiNavPendingForcePops += 1;
  try { history.back(); } catch (_e) { __uiNavPendingForcePops -= 1; }
}

function _uiCloseTopLayerFromNav(){
  if (window.RelayTVRemote?.back?.()) return true;
  if (__queueMenuEl) {
    closeQueueMenu();
    return true;
  }
  if (window.relaytvPlex && window.relaytvPlex.isDetailOpen()) {
    window.relaytvPlex.closeDetail({fromNav:true});
    return true;
  }
  if (window.relaytvPlex && window.relaytvPlex.isOpen()) {
    window.relaytvPlex.close({fromNav:true, force:true});
    return true;
  }
  if (window.relaytvSeerr && window.relaytvSeerr.isDetailOpen()) {
    window.relaytvSeerr.closeDetail({fromNav:true});
    return true;
  }
  if (window.relaytvSeerr && window.relaytvSeerr.isOpen()) {
    window.relaytvSeerr.close({fromNav:true, force:true});
    return true;
  }
  if (window.relaytvIptv && window.relaytvIptv.isOpen()) {
    window.relaytvIptv.close({fromNav:true});
    return true;
  }
  if (_jfIsDetailOpen()) {
    _jfCloseDetailPanel({fromNav:true});
    return true;
  }
  if (__jfUiVisible) {
    closeJellyfinShell({fromNav:true, force:true});
    return true;
  }
  const langBd = document.getElementById('langBackdrop');
  if (!_isHiddenEl(langBd)) {
    closeNowLanguageModal({fromNav:true});
    return true;
  }
  const subLangBd = document.getElementById('subLangBackdrop');
  if (!_isHiddenEl(subLangBd)) {
    closeNowSubtitleModal({fromNav:true});
    return true;
  }
  const settingsBd = document.getElementById('settingsBackdrop');
  if (!_isHiddenEl(settingsBd)) {
    // A browser Back has already popped the layer. Replace it if the
    // editor consumed Back or an unsaved draft kept Settings open.
    if (!_settingsBack()) closeSettings({fromNav:true});
    if (!_isHiddenEl(settingsBd)) _uiPushLayer();
    return true;
  }
  const aboutBd = document.getElementById('aboutBackdrop');
  if (!_isHiddenEl(aboutBd)) {
    closeAbout({fromNav:true});
    return true;
  }
  const peersBd = document.getElementById('peersBackdrop');
  if (!_isHiddenEl(peersBd)) {
    if (window.relaytvPeers) window.relaytvPeers.close({fromNav:true});
    else peersBd.classList.add('hidden');
    if (typeof _flushDeferredStatusRender === 'function') {
      _flushDeferredStatusRender();
    }
    return true;
  }
  const histBd = document.getElementById('histBackdrop');
  if (!_isHiddenEl(histBd)) {
    closeHistory({fromNav:true});
    return true;
  }
  const notifyBd = document.getElementById('notifyBackdrop');
  if (!_isHiddenEl(notifyBd)) {
    closeNotifyModal({fromNav:true});
    return true;
  }
  const addBd = document.getElementById('addBackdrop');
  if (!_isHiddenEl(addBd)) {
    closeAddUrl({fromNav:true});
    return true;
  }
  const menu = document.getElementById('hdrMenuPanel');
  if (menu && !menu.classList.contains('hidden')) {
    closeHeaderMenu();
    return true;
  }
  return false;
}

function _safeUrlHost(u){
  try {
    const uu = new URL(u);
    return (uu.hostname || '').toLowerCase();
  } catch (_) {
    return '';
  }
}

function _looksLikeJellyfinMediaUrl(u){
  try {
    const raw = String(u || '').trim();
    if (!raw) return false;
    const isRelativePath = raw.startsWith('/') && !raw.startsWith('//');
    const uu = isRelativePath ? new URL(raw, 'http://relaytv.local') : new URL(raw);
    const proto = (uu.protocol || '').toLowerCase();
    if (proto !== 'http:' && proto !== 'https:') return false;
    const p = (uu.pathname || '').toLowerCase();
    const hasApi = uu.searchParams.has('api_key') || uu.searchParams.has('ApiKey');
    if ((p.includes('/videos/') || p.includes('/items/')) && (hasApi || p.includes('/stream'))) return true;
  } catch (_) {}
  return false;
}

const __favBrandColors = {
  'youtube.com': '#ff0033', 'youtu.be': '#ff0033',
  'rumble.com': '#85c742',
  'twitch.tv': '#9146ff',
  'tiktok.com': '#000000',
  'vimeo.com': '#17b3e8',
  'odysee.com': '#ef1970',
  'dailymotion.com': '#00aaff',
  'peertube.tv': '#f1680d',
  'bitchute.com': '#d2441c',
  'x.com': '#000000', 'twitter.com': '#1d9bf0',
  'facebook.com': '#0866ff', 'fb.watch': '#0866ff',
  'instagram.com': '#ff0069',
  'kick.com': '#53fc19',
};
const __favPalette = ['#2b6ce7', '#7c3aed', '#0891b2', '#059669', '#d97706', '#dc2626', '#db2777', '#4f46e5'];

const __providerIconPaths = Object.freeze({
  youtube: '/pwa/providers/youtube.svg',
  rumble: '/pwa/providers/rumble.svg',
  twitch: '/pwa/providers/twitch.svg',
  tiktok: '/pwa/providers/tiktok.svg',
  odysee: '/pwa/providers/odysee.svg',
  vimeo: '/pwa/providers/vimeo.svg',
  dailymotion: '/pwa/providers/dailymotion.svg',
  peertube: '/pwa/providers/peertube.svg',
  plex: '/pwa/providers/plex.svg',
  x: '/pwa/providers/x.svg',
  facebook: '/pwa/providers/facebook.svg',
  instagram: '/pwa/providers/instagram.svg',
  kick: '/pwa/providers/kick.svg',
});

const __providerIconDomains = Object.freeze([
  ['youtube', ['youtube.com', 'youtu.be', 'youtube-nocookie.com', 'youtubekids.com']],
  ['rumble', ['rumble.com']],
  ['twitch', ['twitch.tv']],
  ['tiktok', ['tiktok.com']],
  ['odysee', ['odysee.com', 'lbry.tv']],
  ['vimeo', ['vimeo.com']],
  ['dailymotion', ['dailymotion.com', 'dai.ly']],
  ['peertube', ['peertube.tv']],
  ['x', ['x.com', 'twitter.com']],
  ['facebook', ['facebook.com', 'fb.watch']],
  ['instagram', ['instagram.com']],
  ['kick', ['kick.com']],
]);

function _hostMatchesDomain(host, domain){
  const candidate = String(host || '').toLowerCase().replace(/\.$/, '');
  const expected = String(domain || '').toLowerCase().replace(/\.$/, '');
  return !!candidate && !!expected && (candidate === expected || candidate.endsWith(`.${expected}`));
}

function _providerIconKey(provider, host){
  let key = String(provider || '').trim().toLowerCase();
  if (key === 'twitter') key = 'x';
  if (__providerIconPaths[key]) return key;
  for (const [candidate, domains] of __providerIconDomains) {
    if (domains.some(domain => _hostMatchesDomain(host, domain))) return candidate;
  }
  return '';
}

/* Local-first provider badge: a letter tile rendered as an SVG data URI.
   Deterministic per host, needs no network and leaks nothing to third
   parties (the Google S2 favicon service used to see every queued domain). */
function _letterFaviconDataUri(host){
  const clean = String(host || '').replace(/^www\./, '').replace(/^\[|\]$/g, '');
  const letter = (clean[0] || '?').toUpperCase();
  const rootDomain = clean.split('.').slice(-2).join('.');
  let color = Object.hasOwn(__favBrandColors, clean)
    ? __favBrandColors[clean]
    : (Object.hasOwn(__favBrandColors, rootDomain) ? __favBrandColors[rootDomain] : '');
  if (!color) {
    let h = 0;
    for (let i = 0; i < clean.length; i++) h = (h * 31 + clean.charCodeAt(i)) >>> 0;
    color = __favPalette[h % __favPalette.length];
  }
  const svg = `<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 64 64'><rect width='64' height='64' rx='14' fill='${color}'/><text x='32' y='43' font-family='system-ui,Segoe UI,sans-serif' font-size='32' font-weight='700' fill='#ffffff' text-anchor='middle'>${letter}</text></svg>`;
  return 'data:image/svg+xml;utf8,' + encodeURIComponent(svg);
}

function faviconUrl(input){
  const obj = (input && typeof input === 'object') ? input : null;
  const u = obj ? String(obj.url || '') : String(input || '');
  const provider = obj ? String(obj.provider || '').trim().toLowerCase() : '';
  if (provider === 'jellyfin' || _looksLikeJellyfinMediaUrl(u)) {
    return __jfServerType === 'emby' ? '/pwa/emby.svg' : '/pwa/jellyfin.svg';
  }
  const host = _safeUrlHost(u);
  const providerIcon = __providerIconPaths[_providerIconKey(provider, host)];
  if (providerIcon) return providerIcon;
  if (!host) return provider === 'rtsp' ? _letterFaviconDataUri('rtsp') : '';
  return _letterFaviconDataUri(host);
}

function _plexDisplayParts(item){
  if (String(item?.provider || '').trim().toLowerCase() !== 'plex') return null;
  // Queue references and loopback stream hosts are internal routing details.
  const parts = ['Plex'];
  if (item.type === 'episode' && item.subtitle) parts.push(item.subtitle);
  else if (item.year) parts.push(item.year);
  const seconds = Number(item.duration_sec);
  if (Number.isFinite(seconds) && seconds > 0 && typeof _plexFormatDuration === 'function') {
    parts.push(_plexFormatDuration(seconds * 1000));
  }
  const height = Number(item.plex_video_height);
  if (Number.isInteger(height) && height > 0) parts.push(height + 'p');
  return parts.filter(Boolean);
}

function displaySub(item){
  const plexParts = _plexDisplayParts(item);
  if (plexParts) return plexParts.join(' · ');
  if (item && String(item.provider || '').trim().toLowerCase() === 'upload') {
    return _uploadSummary(item);
  }
  // Prefer channel/uploader when available; otherwise show a shortened URL host.
  const ch = item?.channel || '';
  if (ch) return ch;
  const u = item?.url || '';
  try {
    const uu = new URL(u);
    return uu.hostname || u;
  } catch (_){
    return u;
  }
}

function _uploadKind(item){
  const mime = String(item?.mime_type || '').trim().toLowerCase();
  if (mime.startsWith('audio/')) return 'Uploaded audio';
  if (mime.startsWith('video/')) return 'Uploaded video';
  return 'Uploaded media';
}

function _uploadRemovedCopy(item){
  const mime = String(item?.mime_type || '').trim().toLowerCase();
  if (mime.startsWith('audio/')) return 'Uploaded audio removed';
  if (mime.startsWith('video/')) return 'Uploaded video removed';
  return 'Uploaded media removed';
}

function _formatUploadSize(bytes){
  const raw = Number(bytes);
  if (!Number.isFinite(raw) || raw <= 0) return '';
  const units = ['B', 'KB', 'MB', 'GB', 'TB'];
  let value = raw;
  let idx = 0;
  while (value >= 1024 && idx < units.length - 1) {
    value /= 1024;
    idx += 1;
  }
  const digits = value >= 100 || idx === 0 ? 0 : 1;
  return `${value.toFixed(digits)} ${units[idx]}`;
}

function _uploadSummary(item){
  if (!item || String(item.provider || '').trim().toLowerCase() !== 'upload') return '';
  const base = item.available === false ? _uploadRemovedCopy(item) : _uploadKind(item);
  const size = _formatUploadSize(item.size_bytes);
  return size ? `${base} • ${size}` : base;
}

function _hasNowPlayingItem(st, np){
  if (st && (st.playing || st.paused)) return true;
  const hasItem = !!(np && (np.title || np.url || np.stream));
  // Both /status and /playback/state now carry the authoritative flag; trust
  // it when present so the fast and full views cannot disagree at idle.
  if (st && typeof st.has_now_playing === 'boolean') return st.has_now_playing && hasItem;
  return hasItem;
}

function _isNowPlayingJellyfin(np){
  if (!np || typeof np !== 'object') return false;
  const provider = String(np.provider || '').trim().toLowerCase();
  if (provider === 'jellyfin') return true;
  if (String(np.jellyfin_item_id || '').trim()) return true;
  return _looksLikeJellyfinMediaUrl(String(np.url || ''));
}

function _isNowPlayingLive(np){
  if (!np || typeof np !== 'object') return false;
  const provider = String(np.provider || '').trim().toLowerCase();
  const liveStatus = String(np.live_status || '').trim().toLowerCase();
  if (provider === 'iptv' || provider === 'rtsp') return true;
  if (np.is_live === true || np.live === true) return true;
  return liveStatus === 'is_live' || liveStatus === 'live';
}

function _labelNowAudioLanguage(np){
  const _tt = (typeof _t === 'function') ? _t : (_k, _v, f) => (typeof f === 'string' ? f : String(_k));
  const _ll = (typeof _langLabel === 'function') ? _langLabel : (c) => String(c == null ? '' : c).trim().toUpperCase();
  const lang = String(
    (np && (np.jellyfin_audio_language || np.audio_language)) || ''
  ).trim();
  if (!lang) return _tt('remote.audio', null, 'Audio');
  return _tt('remote.audio_with_language', {language: _ll(lang)}, `Audio: ${_ll(lang)}`);
}

function _labelNowSubtitleLanguage(np){
  const _tt = (typeof _t === 'function') ? _t : (_k, _v, f) => (typeof f === 'string' ? f : String(_k));
  const _ll = (typeof _langLabel === 'function') ? _langLabel : (c) => String(c == null ? '' : c).trim().toUpperCase();
  const idx = String((np && np.jellyfin_subtitle_stream_index) || '').trim();
  const lang = String(
    (np && (np.jellyfin_subtitle_language || np.subtitle_language)) || ''
  ).trim();
  if (idx === '-1' || lang.toLowerCase() === 'off') return _tt('remote.subs_off', null, 'Subs: Off');
  if (!lang) return _tt('remote.subs', null, 'Subs');
  return _tt('remote.subs_with_language', {language: _ll(lang)}, `Subs: ${_ll(lang)}`);
}

function _renderNowLanguageButton(st, np, hasNow){
  const btn = document.getElementById('nowLangBtn');
  if (!btn) return;
  const streamCount = Array.isArray(np && np.audio_streams) ? np.audio_streams.length : 0;
  const hasMultipleOrUnknown = (streamCount === 0) || (streamCount > 1);
  const show = !!(hasNow && _isNowPlayingJellyfin(np) && hasMultipleOrUnknown);
  btn.classList.toggle('hidden', !show);
  btn.disabled = !show;
  btn.textContent = _labelNowAudioLanguage(np);
}

function _renderNowSubtitleButton(st, np, hasNow){
  const btn = document.getElementById('nowSubLangBtn');
  if (!btn) return;
  const hasKnownStreams = Array.isArray(np && np.subtitle_streams);
  const hasSubtitlesOrUnknown = !hasKnownStreams || np.subtitle_streams.length > 0;
  const show = !!(hasNow && _isNowPlayingJellyfin(np) && hasSubtitlesOrUnknown);
  btn.classList.toggle('hidden', !show);
  btn.disabled = !show;
  btn.textContent = _labelNowSubtitleLanguage(np);
}

function youtubeIdFromUrl(u){
  try {
    const uu = new URL(u);
    const host = (uu.hostname || '').toLowerCase();
    if (host.endsWith('youtu.be')) {
      const id = (uu.pathname || '').replace(/^\//,'').split('/')[0];
      return id || null;
    }
    if (host.includes('youtube.com')) {
      const v = uu.searchParams.get('v');
      if (v) return v;
      const p = uu.pathname || '';
      if (p.startsWith('/shorts/')) return p.split('/')[2] || null;
      if (p.startsWith('/embed/')) return p.split('/')[2] || null;
      if (p.startsWith('/live/')) return p.split('/')[2] || null;
    }
  } catch (_) {}
  return null;
}

function thumbUrl(item){
  // Prefer locally cached thumbnail, then upstream URL.
  const th = item?.thumbnail_local || item?.thumbnail || '';
  if (th) return th;

  const u = item?.url || '';
  const prov = item?.provider || '';
  if (prov === 'youtube') {
    const id = youtubeIdFromUrl(u);
    if (id) return `https://i.ytimg.com/vi/${encodeURIComponent(id)}/hqdefault.jpg`;
  }
  return '';
}

function _safeCssUrlValue(rawUrl){
  return String(rawUrl || '').replace(/["')\\\r\n]/g, '').trim();
}

function setBg(el, imgUrl){
  if (!el) return;
  const safeUrl = _safeCssUrlValue(imgUrl);
  if (safeUrl) {
    el.classList.add('hasBg');
    // Overlay gradient keeps text readable over busy thumbs
    el.style.backgroundImage = `linear-gradient(to top, rgba(0,0,0,.45) 0%, rgba(0,0,0,.30) 40%, rgba(0,0,0,.10) 75%, rgba(0,0,0,.05) 100%), url('${safeUrl}')`;
  } else {
    el.classList.remove('hasBg');
    el.style.backgroundImage = '';
  }
}

function _setProgressFill(pct){
  const fill = document.getElementById('progFill');
  if (!fill) return;
  const clamped = Math.max(0, Math.min(1, pct));
  fill.style.width = `${(clamped*100).toFixed(2)}%`;
}

function _renderRemoteVolume(value, opts){
  const options = (opts && typeof opts === 'object') ? opts : {};
  const source = String(options.source || 'status');
  const label = document.getElementById('remoteVolValue');
  const slider = document.getElementById('remoteVolSlider');
  const num = Number(value);
  let safe = Number.isFinite(num) ? Math.max(0, Math.min(200, Math.round(num))) : null;
  const known = Number.isFinite(Number(__remoteVolumeKnownValue))
    ? Math.max(0, Math.min(200, Math.round(Number(__remoteVolumeKnownValue))))
    : null;
  if (safe === 0 && source !== 'user' && known != null && known > 0) {
    safe = known;
  }
  const effective = safe != null ? safe : known;
  if (slider) {
    if (effective != null && !slider.__draggingVolume) slider.value = String(effective);
    const liveDragValue = Math.max(0, Math.min(200, Number(slider.value || 100)));
    const base = slider.__draggingVolume ? liveDragValue : (effective != null ? effective : liveDragValue);
    slider.style.setProperty('--remote-vol-pct', `${((base / 200) * 100).toFixed(2)}%`);
    if (label) label.textContent = `${Math.round(base)}%`;
  } else if (label) {
    label.textContent = effective == null ? '--%' : `${effective}%`;
  }
  if (effective != null) {
    __remoteVolumeKnownValue = effective;
    try { localStorage.setItem('relaytv.remoteVolume', String(effective)); } catch (_e) {}
  }
}

function initRemoteVolumeSlider(){
  const slider = document.getElementById('remoteVolSlider');
  if (!slider || slider.__volumeBound) return;
  slider.__volumeBound = true;

  try {
    const cached = Number(localStorage.getItem('relaytv.remoteVolume'));
    if (Number.isFinite(cached)) {
      __remoteVolumeKnownValue = Math.max(0, Math.min(200, Math.round(cached)));
      _renderRemoteVolume(cached, {source:'cache'});
    }
  } catch (_e) {}

  let lastCommittedVal = null;
  let lastCommittedAt = 0;
  const commit = async (ev) => {
    const val = Math.max(0, Math.min(200, Number(slider.value || 0)));
    const now = Date.now();
    slider.__draggingVolume = false;
    if (ev && (ev.type === 'change' || ev.type === 'pointerup') && lastCommittedVal === val && (now - lastCommittedAt) < 250) {
      return;
    }
    lastCommittedVal = val;
    lastCommittedAt = now;
    _renderRemoteVolume(val, {source:'user'});
    await post('/volume', {set: val}, {idempotent: true});
  };

  slider.addEventListener('pointerdown', () => { slider.__draggingVolume = true; });
  slider.addEventListener('input', () => {
    slider.__draggingVolume = true;
    _renderRemoteVolume(slider.value, {source:'user'});
  });
  slider.addEventListener('change', commit);
  slider.addEventListener('pointerup', commit);
  slider.addEventListener('pointercancel', () => { slider.__draggingVolume = false; });
}

async function primeRemoteVolumeSlider(){
  try {
    if (__lastStatus && Number.isFinite(Number(__lastStatus.volume))) {
      _renderRemoteVolume(__lastStatus.volume, {source:'status'});
      return;
    }
    if (typeof __refreshInFlight !== 'undefined' && __refreshInFlight) {
      const st = await __refreshInFlight;
      if (st && Number.isFinite(Number(st.volume))) {
        _renderRemoteVolume(st.volume, {source:'status'});
      }
      return;
    }
    const fetcher = (typeof window !== 'undefined' && window && window.RelayTvApi && typeof window.RelayTvApi.fetch === 'function')
      ? window.RelayTvApi.fetch
      : fetch;
    const r = await fetcher('/status', {cache:'no-store'});
    if (!r.ok) return;
    const st = await r.json();
    if (st && Number.isFinite(Number(st.volume))) _renderRemoteVolume(st.volume, {source:'status'});
  } catch (_e) {}
}

function _updatePreviewTime(pct){
  // Show preview time while scrubbing
  const posEl = document.getElementById('pos');
  if (!posEl || !__lastStatus) return;
  const isLive = _isNowPlayingLive(__lastStatus.now_playing);
  const dvr = __lastStatus.dvr;
  if (isLive) {
    if (!dvr || !dvr.seekable || dvr.live_edge == null || dvr.buffer_start == null) return;
    const target = dvr.buffer_start + pct * (dvr.live_edge - dvr.buffer_start);
    const delay = Math.max(0, dvr.live_edge - target);
    posEl.textContent = (delay < 3 || pct >= 0.98) ? _t('remote.live_badge', null, 'LIVE') : ('-' + fmtTime(delay));
    return;
  }
  const dur = __lastStatus.duration;
  if (dur == null || isNaN(dur) || dur <= 0) return;
  const sec = pct * dur;
  posEl.textContent = fmtTime(sec);
}

function _pctFromClientX(clientX){
  const bar = document.getElementById('progress');
  if (!bar) return 0;
  const rect = bar.getBoundingClientRect();
  const x = (clientX ?? 0) - rect.left;
  return Math.max(0, Math.min(1, x / Math.max(1, rect.width)));
}

async function _commitSeekFromPct(pct){
  if (!__lastStatus || !__lastStatus.playing) return;
  const isLive = _isNowPlayingLive(__lastStatus.now_playing);
  const dvr = __lastStatus.dvr;
  if (isLive) {
    if (!dvr || !dvr.seekable || dvr.live_edge == null || dvr.buffer_start == null) return;
    if (pct >= 0.98) {
      await post('/playback/live', {}, {idempotent: true});
    } else {
      const target = dvr.buffer_start + pct * (dvr.live_edge - dvr.buffer_start);
      await post('/seek_abs', {sec: target}, {idempotent: true});
    }
    return;
  }
  const dur = __lastStatus.duration;
  if (dur == null || isNaN(dur) || dur <= 0) return;
  const sec = pct * dur;
  await post('/seek_abs', {sec: sec}, {idempotent: true});
}

function initScrubber(){
  const bar = document.getElementById('progress');
  if (!bar) return;

  // Avoid double-binding if UI hot reloads
  if (bar.__scrubberBound) return;
  bar.__scrubberBound = true;

  bar.addEventListener('pointerdown', (e) => {
    if (!__lastStatus || !__lastStatus.playing) return;
    const isLive = _isNowPlayingLive(__lastStatus.now_playing);
    const dvr = __lastStatus.dvr;
    if (isLive && (!dvr || !dvr.seekable)) return;
    if (!isLive) {
      const dur = __lastStatus.duration;
      if (dur == null || isNaN(dur) || dur <= 0) return;
    }
    if (typeof e.preventDefault === 'function') e.preventDefault();

    __scrubbing = true;
    __scrubPct = _pctFromClientX(e.clientX);
    _setProgressFill(__scrubPct);
    _updatePreviewTime(__scrubPct);
    const pointerId = e.pointerId;

    try { bar.setPointerCapture(pointerId); } catch (_) {}

    const onMove = (ev) => {
      if (!__scrubbing) return;
      if (typeof ev.preventDefault === 'function') ev.preventDefault();
      __scrubPct = _pctFromClientX(ev.clientX);
      _setProgressFill(__scrubPct);
      _updatePreviewTime(__scrubPct);
    };

    const onUp = async (ev) => {
      if (!__scrubbing) return;
      if (typeof ev.preventDefault === 'function') ev.preventDefault();
      __scrubbing = false;

      window.removeEventListener('pointermove', onMove);
      window.removeEventListener('pointerup', onUp);
      window.removeEventListener('pointercancel', onUp);

      try { bar.releasePointerCapture(pointerId); } catch (_) {}

      // Commit seek on release
      const pct = _pctFromClientX(ev.clientX);
      _setProgressFill(pct);
      await _commitSeekFromPct(pct);
    };

    window.addEventListener('pointermove', onMove);
    window.addEventListener('pointerup', onUp);
    window.addEventListener('pointercancel', onUp);
  });
}

function _applyQueueSnapshot(payload){
  if (!payload || typeof payload !== 'object' || !Array.isArray(payload.queue)) return false;
  const next = (__lastStatus && typeof __lastStatus === 'object') ? {...__lastStatus} : {};
  next.queue = payload.queue;
  next.queue_length = Number(payload.queue_length ?? payload.queue.length ?? 0);
  __lastStatus = next;
  return true;
}

async function qRemove(index, queueId){
  try {
    const request = {index};
    if (queueId) request.queue_id = String(queueId);
    const res = await fetch('/queue/remove', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify(request)});
    let payload = null;
    try { payload = await res.json(); } catch(_) {}
    if (!res.ok) {
      console.warn('queue/remove failed', res.status, payload);
    } else {
      _applyQueueSnapshot(payload);
    }
  } catch (e) {
    console.warn('queue/remove error', e);
  }
  await refresh();
}

async function qPlayNow(index, queueId){
  const _tt = (typeof _t === 'function') ? _t : (_k, _v, f) => (typeof f === 'string' ? f : String(_k));
  try {
    const request = {index};
    if (queueId) request.queue_id = String(queueId);
    const res = await fetch('/queue/play', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify(request)});
    let payload = null;
    try { payload = await res.json(); } catch(_) {}
    if (!res.ok) {
      console.warn('queue/play failed', res.status, payload);
      _showToast((payload && payload.detail) ? String(payload.detail) : _tt('errors.queue_play_failed', null, 'Could not play that item'), {kind:'warn'});
    } else {
      _applyQueueSnapshot(payload);
    }
  } catch (e) {
    console.warn('queue/play error', e);
    _showToast(_tt('errors.queue_play_failed', null, 'Could not play that item'), {kind:'warn'});
  }
  await refresh();
}

/* ---- queue tile action menu (Play now / Send to device / Remove) ---- */
let __queueMenuEl = null;
let __queueMenuBackdrop = null;

function _queueMenuKeyHandler(ev){
  if (ev.key === 'Escape') {
    ev.stopPropagation();
    closeQueueMenu();
  }
}

function closeQueueMenu(){
  const hadMenu = !!__queueMenuEl;
  if (__queueMenuBackdrop) { __queueMenuBackdrop.remove(); __queueMenuBackdrop = null; }
  if (__queueMenuEl) { __queueMenuEl.remove(); __queueMenuEl = null; }
  document.removeEventListener('keydown', _queueMenuKeyHandler, true);
  if (hadMenu && typeof _flushDeferredStatusRender === 'function') {
    _flushDeferredStatusRender();
  }
}

function _queueMenuItem(label, svgPath, onPick, cls){
  const btn = document.createElement('button');
  btn.type = 'button';
  btn.className = 'qPopItem' + (cls ? ' ' + cls : '');
  btn.innerHTML = `<svg viewBox="0 0 24 24" aria-hidden="true"><path d="${svgPath}" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round" fill="none"/></svg><span></span>`;
  btn.querySelector('span').textContent = label;
  btn.onclick = () => { closeQueueMenu(); onPick(); };
  return btn;
}

function openQueueMenu(index, item, anchor){
  closeQueueMenu();
  const backdrop = document.createElement('div');
  backdrop.className = 'qPopBackdrop';
  backdrop.addEventListener('pointerdown', (ev) => { ev.preventDefault(); closeQueueMenu(); });

  const menu = document.createElement('div');
  menu.className = 'qPopMenu';
  menu.setAttribute('role', 'menu');
  menu.setAttribute('aria-label', _t('queue.item_actions_menu', null, 'Queue item actions'));
  const queueId = String((item && item.queue_id) || '');
  menu.appendChild(_queueMenuItem(_t('queue.play_now', null, 'Play now'), 'M8 5.5v13l11-6.5z', () => qPlayNow(index, queueId)));
  menu.appendChild(_queueMenuItem(_t('queue.send_to_device', null, 'Send to device'), 'M4 12h13m0 0-4.5-4.5M17 12l-4.5 4.5M20 5v14', () => {
    if (window.relaytvPeers) window.relaytvPeers.open({index, queueId, title: (item && (item.title || item.url)) || ''});
  }));
  menu.appendChild(_queueMenuItem(_t('common.remove', null, 'Remove'), 'M5 7h14M10 7V5h4v2m-7 0 1 12h8l1-12', () => qSoftRemove(index, queueId), 'danger'));

  document.body.appendChild(backdrop);
  document.body.appendChild(menu);
  __queueMenuBackdrop = backdrop;
  __queueMenuEl = menu;
  document.addEventListener('keydown', _queueMenuKeyHandler, true);

  const r = anchor.getBoundingClientRect();
  const mw = menu.offsetWidth;
  const mh = menu.offsetHeight;
  let left = Math.min(r.right - mw, window.innerWidth - mw - 8);
  left = Math.max(8, left);
  let top = r.bottom + 6;
  if (top + mh > window.innerHeight - 8) top = Math.max(8, r.top - mh - 6);
  menu.style.left = left + 'px';
  menu.style.top = top + 'px';
  const first = menu.querySelector('button');
  if (first) first.focus({preventScroll: true});
}

/* ---- undo toast + soft remove ---- */
let __toastEl = null;
let __toastTimer = null;

function _hideToast(){
  if (__toastTimer) { clearTimeout(__toastTimer); __toastTimer = null; }
  if (__toastEl) { __toastEl.remove(); __toastEl = null; }
}

function _showToast(label, {actionLabel = null, onAction = null, duration = 4000, kind = 'info'} = {}){
  _hideToast();
  const el = document.createElement('div');
  el.className = 'qToast ' + kind;
  el.setAttribute('role', 'status');
  const span = document.createElement('span');
  span.className = 'qToastLabel';
  span.textContent = label;
  el.appendChild(span);
  if (actionLabel && onAction) {
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'qToastAction';
    btn.textContent = actionLabel;
    btn.onclick = () => { onAction(); };
    el.appendChild(btn);
  }
  document.body.appendChild(el);
  __toastEl = el;
  if (duration > 0) __toastTimer = setTimeout(_hideToast, duration);
  return el;
}

/* Soft remove: the tile collapses immediately but the server delete only
   fires when the undo window closes. If the tab goes away first, the item
   simply stays queued — the safer failure direction. */
let __pendingRemove = null;
let __removeFlushPromise = null;

function _commitPendingRemove(pending){
  if (!pending) return Promise.resolve();
  const flush = Promise.resolve(qRemove(pending.index, pending.queueId)).finally(() => {
    if (__removeFlushPromise === flush) __removeFlushPromise = null;
    if (typeof __lastStatus !== 'undefined' && __lastStatus &&
        typeof _uiRefreshInteractionLockActive === 'function' && !_uiRefreshInteractionLockActive()) {
      renderStatus(__lastStatus);
    }
  });
  __removeFlushPromise = flush;
  return flush;
}

function _flushPendingRemove(){
  if (__removeFlushPromise) return __removeFlushPromise;
  if (!__pendingRemove) return Promise.resolve();
  const pending = __pendingRemove;
  __pendingRemove = null;
  clearTimeout(pending.timer);
  return _commitPendingRemove(pending);
}

function qSoftRemove(index, queueId){
  const _tt = (typeof _t === 'function') ? _t : (_k, _v, f) => (typeof f === 'string' ? f : String(_k));
  if (__removeFlushPromise) {
    _showToast(_tt('queue.finishing_removal', null, 'Finishing the previous removal…'), {duration: 2500});
    return;
  }
  if (__pendingRemove) {
    _flushPendingRemove();
    // The selected index came from the pre-removal queue. Do not reuse it
    // after the first request shifts the server-side indexes; the refreshed
    // queue will expose a safe target for the user's next action.
    _showToast(_tt('queue.previous_removal_saved', null, 'Previous removal saved — select Remove again'), {duration: 3000});
    return;
  }
  // Closing the menu may have flushed a reordered queue.
  if (queueId) {
    index = (__lastStatus?.queue || []).findIndex(item => item?.queue_id === queueId);
    if (index < 0) return;
  }
  const tile = document.querySelector(`.qTile[data-index="${index}"]`);
  if (tile) {
    tile.classList.add('qPendingRemove');
    // A rejected removal must restore this tile even if the snapshot is identical.
    __queueRenderSignature = null;
  }
  const timer = setTimeout(() => {
    const pending = __pendingRemove;
    __pendingRemove = null;
    _hideToast();
    if (pending) _commitPendingRemove(pending);
  }, 6000);
  __pendingRemove = { index, queueId: String(queueId || ''), timer };
  _showToast(_tt('queue.removed_undo', null, 'Removed from queue'), {
    actionLabel: _tt('common.undo', null, 'Undo'),
    duration: 6000,
    onAction: () => {
      if (__pendingRemove) clearTimeout(__pendingRemove.timer);
      __pendingRemove = null;
      _hideToast();
      const t = document.querySelector(`.qTile[data-index="${index}"]`);
      if (t) t.classList.remove('qPendingRemove');
      if (typeof __lastStatus !== 'undefined' && __lastStatus &&
          typeof _uiRefreshInteractionLockActive === 'function' && !_uiRefreshInteractionLockActive()) {
        renderStatus(__lastStatus);
      }
    },
  });
}

async function qMove(from_index, to_index, queueId, toQueueId){
  try {
    const request = {from_index, to_index};
    if (queueId) request.queue_id = String(queueId);
    if (toQueueId) request.to_queue_id = String(toQueueId);
    const res = await fetch('/queue/move', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify(request)});
    let payload = null;
    try { payload = await res.json(); } catch(_) {}
    if (!res.ok) {
      console.warn('queue/move failed', res.status, payload);
    } else {
      _applyQueueSnapshot(payload);
    }
  } catch (e) {
    console.warn('queue/move error', e);
  }
  await refresh();
}

const __UI_FALLBACK_REFRESH_MS = 8000;
const __NOW_IDLE_DEBOUNCE_MS = 4000;
let __nowIdleSinceTs = 0;
let __nowIdleSettleTimer = 0;
let __nowLastShownNp = null;
const __UI_EVENT_RECONNECT_MS = 5000;
const __UI_TRANSPORT_UPGRADE_MS = 300000;

function _flushDeferredStatusRender(){
  if (typeof __statusRenderDeferred !== 'undefined' && !__statusRenderDeferred) return false;
  if (typeof _uiRefreshInteractionLockActive === 'function' && _uiRefreshInteractionLockActive()) return false;
  if (typeof __statusRenderDeferred !== 'undefined') __statusRenderDeferred = false;
  if (typeof __lastStatus !== 'undefined' && __lastStatus && typeof renderStatus === 'function') {
    renderStatus(__lastStatus);
    return true;
  }
  return false;
}

function closePeersModal(opts){
  const bd = document.getElementById('peersBackdrop');
  if (!bd) return;
  if (window.relaytvPeers && typeof window.relaytvPeers.close === 'function') {
    window.relaytvPeers.close(opts);
  } else {
    const fromNav = !!(opts && opts.fromNav);
    if (!fromNav && !bd.classList.contains('hidden') && __uiNavDepth > 0) {
      try { history.back(); } catch (_e) {}
      return;
    }
    bd.classList.add('hidden');
  }
  _flushDeferredStatusRender();
}

function bindPeersCloseFlush(){
  const peersApi = (typeof window !== 'undefined' && window && window.relaytvPeers) ? window.relaytvPeers : null;
  if (peersApi && typeof peersApi.close === 'function' && !peersApi.close.__relaytvFlushWrapped) {
    const origClose = peersApi.close;
    const wrappedClose = function(){
      const out = origClose.apply(this, arguments);
      _flushDeferredStatusRender();
      return out;
    };
    wrappedClose.__relaytvFlushWrapped = true;
    peersApi.close = wrappedClose;
  }
  const bd = (typeof document !== 'undefined' && document) ? document.getElementById('peersBackdrop') : null;
  if (!bd || bd.__relaytvCloseFlushBound) return;
  bd.__relaytvCloseFlushBound = true;
  if (typeof MutationObserver === 'function') {
    const observer = new MutationObserver(() => {
      if (bd.classList.contains('hidden')) _flushDeferredStatusRender();
    });
    observer.observe(bd, {attributes:true, attributeFilter:['class']});
  }
  const closeBtn = document.getElementById('peersCloseBtn');
  if (closeBtn && typeof closeBtn.addEventListener === 'function') {
    closeBtn.addEventListener('click', () => {
      if (bd.classList.contains('hidden')) _flushDeferredStatusRender();
    });
  }
  if (typeof bd.addEventListener === 'function') {
    bd.addEventListener('click', (e) => {
      if (e && e.target === bd && bd.classList.contains('hidden')) _flushDeferredStatusRender();
    });
  }
  if (typeof document.addEventListener === 'function') {
    document.addEventListener('keydown', (e) => {
      if (e && e.key === 'Escape' && bd.classList.contains('hidden')) _flushDeferredStatusRender();
    });
  }
}

function _updateNowCardClasses(card, opts){
  if (!card || !opts) return;
  const {hasNow, paused, liveNow, dvr, dvrAtLive, ended} = opts;
  card.classList.toggle('isIdle', !hasNow);
  card.classList.toggle('isPaused', !!paused);
  card.classList.toggle('isLive', !!liveNow);
  card.classList.toggle('hasDvr', !!(liveNow && dvr && dvr.seekable));
  card.classList.toggle('isDvrRewound', !!(liveNow && dvr && !dvrAtLive));
  card.classList.toggle('isEnded', !!ended);
}

function renderStatus(st) {
  if (!st) return;
  window.RelayTVRemote?.playback(st);
  // The peer sheet itself locks the main controls. Keep its selection and
  // provider availability current while the rest of the remote is locked.
  if (window.relaytvPeers && window.relaytvPeers.syncPlayback) window.relaytvPeers.syncPlayback();

  if (document.visibilityState !== 'hidden') _jfSetLaunchVisible(_jfCanLaunchFromStatus(st));
  if (_uiRefreshInteractionLockActive()) {
    if (typeof __statusRenderDeferred !== 'undefined') __statusRenderDeferred = true;
    return;
  }
  if (typeof __statusRenderDeferred !== 'undefined') __statusRenderDeferred = false;
  applyJfBranding(st.jellyfin_server_type, st.jellyfin_server_url_configured);
  if (typeof window.iptvUpdateLaunch === 'function') window.iptvUpdateLaunch(st);

  // state pill
  const dot = document.getElementById('dot');
  const state = document.getElementById('state');
  const brand = document.getElementById('appBrandName');
  const sess = st.state || (st.playing ? (st.paused ? 'paused' : 'playing') : 'idle');
  if (brand) brand.textContent = st.device_name || 'RelayTV';
  _syncAndroidBrandAriaLabel();
  const menuDev = document.getElementById('menuDeviceName');
  if (menuDev) menuDev.textContent = st.device_name || 'RelayTV';
  if (dot) {
    dot.className = 'dot' + (sess === 'playing' ? ' playing' : (sess === 'paused' ? ' paused' : (sess === 'closed' ? ' closed' : '')));
  }
  if (state) state.textContent = sess;

  // now playing
  let np = st.now_playing || {};
  const picon = document.getElementById('picon');
  // Debounce the idle flip: a transient idle signal (transition gap, fast/full
  // disagreement) must not blank the card. Content applies instantly; idle
  // only lands after the signal has been stable for a few seconds, and the
  // last-shown item stays frozen on screen during that window.
  let hasNow = _hasNowPlayingItem(st, np);
  if (!hasNow){
    if (!__nowIdleSinceTs){
      __nowIdleSinceTs = Date.now();
      if (!__nowIdleSettleTimer){
        __nowIdleSettleTimer = window.setTimeout(() => {
          __nowIdleSettleTimer = 0;
          if (__lastStatus) renderStatus(__lastStatus);
        }, __NOW_IDLE_DEBOUNCE_MS + 300);
      }
    }
    if (((Date.now() - __nowIdleSinceTs) < __NOW_IDLE_DEBOUNCE_MS) && __nowLastShownNp){
      hasNow = true;
      np = __nowLastShownNp;
    }
  } else {
    __nowIdleSinceTs = 0;
    if (__nowIdleSettleTimer){ window.clearTimeout(__nowIdleSettleTimer); __nowIdleSettleTimer = 0; }
  }
  if (hasNow) __nowLastShownNp = np;
  else __nowLastShownNp = null;
  const fav = hasNow ? faviconUrl(np) : '/pwa/brand/logo.svg';
  picon.innerHTML = fav ? `<img src="${fav}" alt="" />` : '🎞️';
  document.getElementById('now').textContent = hasNow ? (np.title || _t('remote.now_playing', null, 'Now Playing')) : _t('remote.ready', null, 'Ready');
  document.getElementById('nowSub').textContent = hasNow ? (displaySub(np) || '') : '';
  if (picon) picon.classList.toggle('hidden', !hasNow);
  _renderNowLanguageButton(st, np, hasNow);
  _renderNowSubtitleButton(st, np, hasNow);
  const nowSkipBtn = document.getElementById('nowSkipBtn');
  if (nowSkipBtn) {
    const canSkipNow = !!hasNow;
    nowSkipBtn.classList.toggle('hidden', !canSkipNow);
    nowSkipBtn.onclick = async (e) => {
      try { if (e) e.preventDefault(); } catch(_){}
      await post('/now_playing/clear');
    };
  }

  // hero artwork (YouTube supported; others fall back to glass gradient)
  setBg(document.getElementById('nHeroArt'), hasNow ? thumbUrl(np) : '');

  const nowCardEl = document.getElementById('nowTopCard');
  const paused = !!st.paused && hasNow;
  const activelyPlaying = !!st.playing && !st.paused && hasNow;
  const liveNow = !!hasNow && _isNowPlayingLive(np);
  const dvr = (st && st.dvr && typeof st.dvr === 'object') ? st.dvr : null;
  const dvrAtLive = (!dvr || dvr.is_at_live !== false);
  const dvrDelay = (dvr && typeof dvr.delay_sec === 'number') ? dvr.delay_sec : 0;
  // Ended/closed: an item is still on the card but playback is down and no
  // transition is in flight. This is the state that used to render as a live
  // card with dead "--:--" times.
  const ended = hasNow && !st.playing && !st.paused
    && !st.transitioning_between_items && !st.transition_in_progress
    && String(st.playback_runtime_state || '') !== 'buffering';
  const resumePos = (np && typeof np.resume_pos === 'number' && Number.isFinite(np.resume_pos)) ? np.resume_pos : null;
  const npDuration = (np && typeof np.duration_sec === 'number' && Number.isFinite(np.duration_sec) && np.duration_sec > 0) ? np.duration_sec : null;
  const effDuration = st.duration != null ? st.duration : (ended ? npDuration : null);
  if (nowCardEl){
    _updateNowCardClasses(nowCardEl, {hasNow, paused, liveNow, dvr, dvrAtLive, ended});
  }
  const stateTag = document.getElementById('nowStateTag');
  if (stateTag) {
    let tagText = paused ? _t('remote.paused', null, 'Paused') : (ended ? _t('remote.ended', null, 'Ended') : _t('remote.live', null, 'Live'));
    if (liveNow && !paused && dvr && !dvrAtLive) {
      tagText = _t('remote.dvr_behind', {time: fmtTime(dvrDelay)}, 'DVR -' + fmtTime(dvrDelay));
      stateTag.title = _t('remote.return_to_live', null, 'Rewound from live — click to return to live');
      stateTag.onclick = async (e) => {
        try { if (e) e.preventDefault(); } catch(_){}
        await post('/playback/live');
      };
    } else {
      stateTag.title = '';
      stateTag.onclick = null;
    }
    stateTag.textContent = tagText;
    stateTag.classList.toggle('hidden', !paused && !liveNow && !ended);
    stateTag.classList.toggle('live', liveNow && !paused && dvrAtLive);
    stateTag.classList.toggle('dvr', liveNow && !paused && !dvrAtLive);
  }
  const stateDot = document.getElementById('nowStateDot');
  if (stateDot) {
    stateDot.classList.toggle('playing', activelyPlaying);
    stateDot.classList.toggle('live', liveNow && activelyPlaying && dvrAtLive);
    stateDot.classList.toggle('dvr', liveNow && activelyPlaying && !dvrAtLive);
  }

  let posTxt;
  let durTxt;
  if (liveNow) {
    if (dvr && !dvrAtLive) {
      posTxt = '-' + fmtTime(dvrDelay);
      durTxt = _t('remote.live_behind', {time: fmtTime(dvrDelay)}, 'Live -' + fmtTime(dvrDelay));
    } else {
      posTxt = _t('remote.live_badge', null, 'LIVE');
      durTxt = paused ? _t('remote.paused', null, 'Paused') : _t('remote.streaming', null, 'Streaming');
    }
  } else {
    posTxt = fmtTime((ended && st.position == null && resumePos != null) ? resumePos : st.position);
    durTxt = fmtTime(effDuration);
  }

  // Only overwrite the pos readout if not scrubbing
  if (!__scrubbing) document.getElementById('pos').textContent = posTxt;
  document.getElementById('dur').textContent = durTxt;
  const progressEl = document.getElementById('progress');
  if (progressEl) {
    if (liveNow) {
      const seekable = !!(dvr && dvr.seekable);
      progressEl.title = seekable ? (dvrAtLive ? _t('remote.progress_live_dvr', null, 'Live stream (Drag to rewind DVR)') : _t('remote.progress_dvr_rewound', null, 'DVR rewound (Drag to seek or tap to return)')) : _t('remote.progress_live', null, 'Live stream');
      progressEl.setAttribute('aria-disabled', seekable ? 'false' : 'true');
    } else {
      progressEl.title = _t('remote.drag_to_seek_or_tap', null, 'Drag to seek (or tap)');
      progressEl.setAttribute('aria-disabled', 'false');
    }
  }

  _renderRemoteVolume(st.volume);
  const mute = !!st.mute;
  const mb = document.getElementById('muteBtn');
  if (mb){
    mb.classList.toggle('muted', mute);
    const muteLbl = mb.querySelector('.rLabel');
    if (muteLbl) muteLbl.textContent = mute ? _t('remote.unmute', null, 'Unmute') : _t('remote.mute', null, 'Mute');
  }
  const ppb = document.getElementById('playPauseBtn');
  if (ppb) {
    ppb.classList.toggle('isPlaying', !!st.playing && !st.paused);
    // In the ended state the button resumes the closed session; say so.
    const ppLbl = ppb.querySelector('.rLabel');
    if (ppLbl) ppLbl.textContent = ended ? _t('remote.resume', null, 'Resume') : _t('remote.play_pause', null, 'Play/Pause');
  }
  const qCount = document.getElementById('queueCount');
  if (qCount) qCount.textContent = String(st.queue_length || 0);
  const qClear = document.getElementById('queueClearBtn');
  if (qClear) qClear.classList.toggle('hidden', !(Number(st.queue_length) > 0));
  // Sending needs something to send, which includes a lone playing item with an
  // empty queue; peers.js owns the sheet behind this button.
  const qSend = document.getElementById('queueSendBtn');
  const canSend = Number(st.queue_length) > 0 || !!st.playing || !!st.paused;
  if (qSend) qSend.classList.toggle('hidden', !canSend);

  // progress bar fill
  if (!__scrubbing && liveNow) {
    if (dvr && dvr.seekable && dvr.live_edge != null && dvr.buffer_start != null && dvr.live_edge > dvr.buffer_start) {
      const curPos = (st.position != null && !isNaN(st.position)) ? Number(st.position) : dvr.live_edge;
      const dvrPct = Math.max(0, Math.min(1, (curPos - dvr.buffer_start) / (dvr.live_edge - dvr.buffer_start)));
      _setProgressFill(dvrPct);
    } else {
      _setProgressFill(1.0);
    }
  } else if (!__scrubbing && ended && resumePos != null && effDuration != null && effDuration > 0) {
    // Show where a resume would pick up, not an empty bar.
    _setProgressFill(resumePos / effDuration);
  } else if (!__scrubbing && st.position != null && st.duration != null && st.duration > 0) {
    _setProgressFill(st.position / st.duration);
  } else if (!__scrubbing && (!st.playing || st.duration == null || st.duration <= 0)) {
    _setProgressFill(0);
  }

  // up-next strip: the queue's head with a direct play action, shown whenever
  // nothing live is on the card (ended item or empty idle card).
  const upNextEl = document.getElementById('nowUpNext');
  if (upNextEl) {
    const nextItem = (Array.isArray(st.queue) && st.queue.length) ? st.queue[0] : null;
    const showUpNext = !!nextItem && (ended || !hasNow);
    upNextEl.classList.toggle('hidden', !showUpNext);
    if (showUpNext) {
      const titleEl = document.getElementById('upNextTitle');
      if (titleEl) titleEl.textContent = nextItem.title || nextItem.url || '';
      const thumbEl = document.getElementById('upNextThumb');
      if (thumbEl) {
        const tu = _safeCssUrlValue(thumbUrl(nextItem));
        thumbEl.style.backgroundImage = tu ? `url('${tu}')` : '';
        thumbEl.classList.toggle('hasThumb', !!tu);
      }
      const playBtn = document.getElementById('upNextPlayBtn');
      if (playBtn) playBtn.onclick = () => qPlayNow(0, nextItem.queue_id);
    }
  }

  // queue list
  const ol = document.getElementById('queue');

  // If a drag got stuck (e.g., pointerup missed), recover so UI keeps rendering.
  if (__draggingQueue && __dragStartTs && (Date.now() - __dragStartTs) > 8000) {
    try { if (typeof __queueDnDCleanup === 'function') __queueDnDCleanup(); } catch(_e) {}
  }

  // Include ordered metadata and action IDs, even for same-length replacements.
  // Keep this after the interaction lock and outside playback/peer updates.
  const signature = JSON.stringify([__jfServerType, st.queue || []]);
  if (!__draggingQueue && signature !== __queueRenderSignature) {
    // The re-render detaches the tile the menu was anchored to.
    closeQueueMenu();
    ol.innerHTML = '';
    __queueArtworkFailed = false;
    (st.queue || []).forEach((item, idx) => {
    const li = document.createElement('li');
    li.className = 'qTile';
    if (item && item.available === false) li.classList.add('isUnavailable');
    li.dataset.index = String(idx);
    li.dataset.queueId = String((item && item.queue_id) || '');

    // Contained 16:9 artwork (not a background: text stays on clean glass)
    const thumb = document.createElement('div');
    thumb.className = 'qThumb';
    const turl = thumbUrl(item);
    if (turl){
      const art = document.createElement('img');
      art.className = 'qThumbImg';
      art.alt = '';
      art.loading = 'lazy';
      art.src = turl;
      art.onerror = () => { __queueArtworkFailed = true; art.remove(); };
      thumb.appendChild(art);
    }
    const thumbFav = faviconUrl(item);
    if (thumbFav){
      const favBadge = document.createElement('img');
      favBadge.className = 'qThumbFav';
      favBadge.alt = '';
      favBadge.loading = 'lazy';
      favBadge.src = thumbFav;
      favBadge.onerror = () => { __queueArtworkFailed = true; favBadge.remove(); };
      thumb.appendChild(favBadge);
    }

    // Drag handle (hamburger)
    const handle = document.createElement('div');
    handle.className = 'qHandle';
    handle.innerHTML = `
      <svg class="qGrip" viewBox="0 0 24 24" fill="none" xmlns="http://www.w3.org/2000/svg" aria-hidden="true">
        <path d="M8 6h8M8 12h8M8 18h8" stroke="currentColor" stroke-width="2" stroke-linecap="round"/>
      </svg>`;
    handle.title = _t('queue.drag_to_reorder', null, 'Drag to reorder');

    const body = document.createElement('div');
    body.className = 'qBody';

    const title = document.createElement('div');
    title.className = 'qTitle';

    const tspan = document.createElement('span');
    tspan.className = 'qTitleText';
    tspan.textContent = item.title || item.url || '';

    title.appendChild(tspan);
    const titleBadge = _uploadBadge(item);
    if (titleBadge) title.insertAdjacentHTML('beforeend', titleBadge);

    const chan = document.createElement('div');
    chan.className = 'qChan';
    const plexParts = _plexDisplayParts(item);
    if (plexParts) {
      chan.classList.add('qPlexMeta');
      for (const detail of plexParts) {
        const field = document.createElement('span');
        if (chan.childElementCount) {
          const separator = document.createElement('span');
          separator.textContent = ' · ';
          field.appendChild(separator);
        }
        field.append(String(detail));
        chan.appendChild(field);
      }
    } else {
      chan.textContent = displaySub(item) || '';
    }
    if (item && item.available === false){
      const tag = document.createElement('span');
      tag.className = 'qUnavailTag';
      tag.textContent = _t('queue.unavailable', null, 'unavailable');
      chan.appendChild(tag);
    }

    body.appendChild(title);
    body.appendChild(chan);

    // One indirection into the tile's actions keeps the tile clean; a button
    // per action would not scale and crams tap targets together.
    const menuBtn = document.createElement('button');
    menuBtn.className = 'qMenuBtn';
    menuBtn.type = 'button';
    menuBtn.title = _t('queue.item_actions', null, 'Item actions');
    menuBtn.setAttribute('aria-label', _t('queue.item_actions', null, 'Item actions'));
    menuBtn.setAttribute('aria-haspopup', 'menu');
    menuBtn.textContent = '⋯';
    menuBtn.onclick = () => openQueueMenu(idx, item, menuBtn);

    li.appendChild(thumb);
    li.appendChild(body);
    li.appendChild(handle);
    li.appendChild(menuBtn);
    ol.appendChild(li);
  });
    __queueRenderSignature = signature;
  }

  // Bind once (event delegation on the <ol>)
  bindQueuePointerDnD();

}

function _uiRealtimeEpoch(){
  return (typeof __uiRealtimeMutationEpoch === 'number') ? __uiRealtimeMutationEpoch : 0;
}
function _uiPlaybackEpoch(){
  return (typeof __uiRealtimePlaybackEpoch === 'number') ? __uiRealtimePlaybackEpoch : 0;
}
function _uiStatusEpoch(){
  return (typeof __uiRealtimeStatusEpoch === 'number') ? __uiRealtimeStatusEpoch : 0;
}
function _uiQueueEpoch(){
  return (typeof __uiRealtimeQueueEpoch === 'number') ? __uiRealtimeQueueEpoch : 0;
}

async function _executeRefresh(){
  const startEpoch = _uiRealtimeEpoch();
  const startStatusEpoch = _uiStatusEpoch();
  let st = (typeof __lastStatus !== 'undefined' && __lastStatus) ? __lastStatus : null;
  let fast = null;
  let full = null;
  let fullApplied = false;
  let reachedServer = false;
  try {
    fast = await _fetchFastPlaybackState();
    reachedServer = true;
    if (_uiRealtimeEpoch() === startEpoch) {
      st = _mergePlaybackStateIntoStatus(st, fast);
    } else if (typeof __lastStatus !== 'undefined' && __lastStatus) {
      st = __lastStatus;
    }
  } catch(_e) {}

  try {
    if (_uiStatusEpoch() === startStatusEpoch && _shouldRefreshFullStatus(st, fast)) {
      const fullStartPlaybackEpoch = _uiPlaybackEpoch();
      const fullStartQueueEpoch = _uiQueueEpoch();
      const fetchedFull = await _fetchFullStatus();
      reachedServer = true;
      if (_uiStatusEpoch() === startStatusEpoch && fetchedFull && typeof fetchedFull === 'object') {
        // Full status is fetched after fast playback state, so full is
        // authoritative; overlay only newer playback/queue WS ticks that arrived
        // while /status was in flight.
        full = fetchedFull;
        if (
          _uiPlaybackEpoch() !== fullStartPlaybackEpoch
          && typeof __lastStatus !== 'undefined'
          && __lastStatus
          && typeof __lastStatus === 'object'
        ) {
          full = _mergePlaybackStateIntoStatus(full, __lastStatus);
        }
        if (
          _uiQueueEpoch() !== fullStartQueueEpoch
          && typeof __lastStatus !== 'undefined'
          && __lastStatus
          && Array.isArray(__lastStatus.queue)
        ) {
          full = Object.assign({}, full, {
            queue: __lastStatus.queue,
            queue_length: Number(__lastStatus.queue_length ?? __lastStatus.queue.length ?? 0),
          });
        }
        __lastStatusFullFetchTs = Date.now();
        st = full;
        fullApplied = true;
      }
    }
  } catch(_e) {}

  _connSignal(reachedServer);
  if (!fullApplied && _uiRealtimeEpoch() !== startEpoch) {
    return (typeof __lastStatus !== 'undefined') ? __lastStatus : st;
  }
  if (!st) return null;
  __lastStatus = st;
  renderStatus(st);
  return st;
}

function _startRefreshRun() {
  const run = (async () => {
    try {
      return await _executeRefresh();
    } finally {
      if (__refreshInFlight === run) {
        __refreshInFlight = null;
      }
    }
  })();
  __refreshInFlight = run;
  return run;
}

function refresh() {
  if (__refreshInFlight) {
    __refreshPendingFollowup = true;
    if (!__refreshFollowupPromise) {
      const prior = __refreshInFlight;
      __refreshFollowupPromise = Promise.resolve(prior)
        .catch(() => null)
        .then(() => {
          __refreshFollowupPromise = null;
          if (__refreshPendingFollowup) {
            __refreshPendingFollowup = false;
            return _startRefreshRun();
          }
          return (typeof __lastStatus !== 'undefined') ? __lastStatus : null;
        });
    }
    return __refreshFollowupPromise;
  }
  return _startRefreshRun();
}

function _applyUiPlaybackEvent(payload){
  if (!payload || typeof payload !== 'object') return;
  _uiEventMarkAlive();
  if (typeof __uiRealtimeMutationEpoch === 'number') __uiRealtimeMutationEpoch += 1;
  if (typeof __uiRealtimePlaybackEpoch === 'number') __uiRealtimePlaybackEpoch += 1;
  const merged = _mergePlaybackStateIntoStatus((typeof __lastStatus !== 'undefined' && __lastStatus) ? __lastStatus : {}, payload);
  __lastStatus = merged;
  renderStatus(merged);
}

function _applyUiStatusEvent(payload){
  if (!payload || typeof payload !== 'object') return;
  _uiEventMarkAlive();
  if (typeof __uiRealtimeMutationEpoch === 'number') __uiRealtimeMutationEpoch += 1;
  if (typeof __uiRealtimeStatusEpoch === 'number') __uiRealtimeStatusEpoch += 1;
  __lastStatus = payload;
  __lastStatusFullFetchTs = Date.now();
  renderStatus(payload);
}

function _applyUiQueueEvent(payload){
  if (!payload || typeof payload !== 'object') return;
  _uiEventMarkAlive();
  const applied = _applyQueueSnapshot(payload);
  if (applied && typeof __uiRealtimeMutationEpoch === 'number') __uiRealtimeMutationEpoch += 1;
  if (applied && typeof __uiRealtimeQueueEpoch === 'number') __uiRealtimeQueueEpoch += 1;
  if (applied && __lastStatus) renderStatus(__lastStatus);
  if (document.visibilityState !== 'hidden' && (!applied || _uiRefreshInteractionLockActive())) {
    refresh().catch(() => {});
  }
}

var __settingsDirty = false;

function _isSettingsControlFocused(settingsBd){
  const bd = settingsBd || (typeof document !== 'undefined' ? document.getElementById('settingsBackdrop') : null);
  const active = (typeof document !== 'undefined' && document) ? document.activeElement : null;
  if (!bd || !active || active === bd) return false;
  const tag = String(active.tagName || '').toUpperCase();
  const isEditable = tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || !!active.isContentEditable;
  if (!isEditable) return false;
  if (typeof bd.contains === 'function') return !!bd.contains(active);
  if (typeof active.closest === 'function') return !!active.closest('#settingsBackdrop');
  let cur = active;
  while (cur) {
    if (cur === bd) return true;
    cur = cur.parentNode || cur.parentElement || null;
  }
  return /^set(?:tings|[A-Z])/.test(String(active.id || ''));
}

function _applyUiJellyfinEvent(payload, opts){
  if (!payload || typeof payload !== 'object') return;
  const isDeferred = !!(opts && opts.deferred);
  if (!isDeferred) _uiEventMarkAlive();
  if (document.visibilityState === 'hidden') return;
  if (!isDeferred) {
    const settingsBd = document.getElementById('settingsBackdrop');
    const settingsOpen = !!(settingsBd && !settingsBd.classList.contains('hidden'));
    if (payload.refresh_settings && settingsOpen && !__settingsDirty && !_isSettingsControlFocused(settingsBd)) {
      loadSettingsUi().catch(console.warn);
    }
  }

  if (!payload.refresh_active_tab || !__jfUiVisible) {
    if (!isDeferred && payload.refresh_status) refresh().catch(() => {});
    return;
  }

  const pendingSeries = opts?.reconnect && __jfBusy && __jfPendingSeries;
  if (__jfBusy && !pendingSeries) {
    _applyUiJellyfinEvent._pendingPayload = payload;
    if (!_applyUiJellyfinEvent._retryTimer) {
      _applyUiJellyfinEvent._retryTimer = window.setTimeout(() => {
        _applyUiJellyfinEvent._retryTimer = 0;
        const pending = _applyUiJellyfinEvent._pendingPayload;
        _applyUiJellyfinEvent._pendingPayload = null;
        if (pending) _applyUiJellyfinEvent(pending, {deferred: true});
      }, 700);
    }
    return;
  }
  if (_applyUiJellyfinEvent._retryTimer) {
    try { window.clearTimeout(_applyUiJellyfinEvent._retryTimer); } catch (_e) {}
    _applyUiJellyfinEvent._retryTimer = 0;
    _applyUiJellyfinEvent._pendingPayload = null;
  }

  if (pendingSeries) {
    loadJellyfinTvSeriesDetail(pendingSeries.sid, {...pendingSeries.options, refresh:true}).catch(console.warn);
  } else if (__jfLastMode === 'search' && __jfLastQuery) {
    runJellyfinSearch(true).catch(console.warn);
  } else if (__jfActiveTab === 'tv' && __jfTvViewMode === 'detail' && __jfTvSeriesId) {
    loadJellyfinTvSeriesDetail(__jfTvSeriesId, {
      title: __jfTvSeriesTitle,
      thumbnail: __jfTvSeriesThumb,
      thumbnail_local: __jfTvSeriesThumb,
      refresh: true,
    }).catch(console.warn);
  } else if (_jfIsDetailOpen()) {
    // Refreshing a list behind a detail must not pop its history entry.
    if (__jfActiveTab === 'movies') loadJellyfinMovies(true);
    else if (__jfActiveTab === 'tv') loadJellyfinTvSeries(true);
    else loadJellyfinHome(true);
  } else {
    _jfLoadActiveTabDefault(true);
  }

  if (__jfSelectedItemId && _jfIsDetailOpen()) {
    loadJellyfinDetail(__jfSelectedItemId, {keepDetail:true}).catch(console.warn);
  }
}

async function _loadUiRealtimeCapabilities(options){
  const settings = (options && typeof options === 'object') ? options : {};
  __uiRealtimeCapabilities = await __uiRealtimePolicy.discover(async()=>{
      const response = await _fetchWithTimeout('/realtime/capabilities', {cache:'no-store'}, 2500);
      if (!response.ok) {
        const error = new Error(`realtime capabilities ${response.status}`);
        error.status = response.status;
        error.legacy = response.status === 404;
        throw error;
      }
      const payload = await response.json();
      if (!payload || Number(payload.protocol_version) !== 1) {
        const error = new Error('unsupported realtime protocol');
        error.cacheFallback = true;
        throw error;
      }
      return payload;
  }, {force:settings.force === true});
  return __uiRealtimeCapabilities;
}

function _dispatchUiRealtimeEvent(eventName, payload, sequence, meta){
  const name = String(eventName || '').trim();
  if (!name) return;
  _uiEventMarkAlive();
  const sequenceDecision = (meta && meta.replay)
    ? __uiRealtimeSequence.accept(name, sequence, meta)
    : __uiRealtimeSequence.accept(name, sequence);
  if (sequenceDecision.gap && document.visibilityState === 'visible') refresh().catch(() => {});
  if (!sequenceDecision.apply) return;
  if (name === 'hello') {
    if (document.visibilityState !== 'visible') return;
    if (__uiEventGeneration > 1) _refreshUiAfterReconnect();
    else if (!__lastStatus) refresh().catch(() => {});
  } else if (name === 'ping') {
    return;
  } else if (name === 'playback') {
    _applyUiPlaybackEvent(payload);
  } else if (name === 'status') {
    _applyUiStatusEvent(payload);
  } else if (name === 'queue') {
    _applyUiQueueEvent(payload);
  } else if (name === 'jellyfin') {
    _applyUiJellyfinEvent(payload);
  }
}

function _retireUiRealtimeTransport(active, opts){
  if (__uiEventSource !== active || active.generation !== __uiEventGeneration) return;
  const options = (opts && typeof opts === 'object') ? opts : {};
  __uiEventSource = null;
  __uiEventGeneration += 1;
  try { active.handle.close(); } catch (_e) {}
  __uiRealtimePolicy.retire(
    active.kind,
    String(options.reason || 'closed'),
    active.websocketAttempt,
  );
  _scheduleUiEventReconnect();
}

function _openUiSseTransport(capabilities, generation){
  if (generation !== __uiEventGeneration || __uiEventSource) return;
  const path = String(capabilities?.sse?.ui || '/ui/events');
  let es = null;
  try {
    es = new EventSource(path);
  } catch (_e) {
    _scheduleUiEventReconnect();
    return;
  }
  const active = {kind:'sse', handle:es, generation};
  __uiEventSource = active;
  window.__relaytvRealtimeTransport = 'sse';
  ['hello', 'ping', 'playback', 'status', 'queue', 'jellyfin'].forEach((name) => {
    es.addEventListener(name, (ev) => {
      if (__uiEventSource !== active || generation !== __uiEventGeneration) return;
      _dispatchUiRealtimeEvent(name, _parseUiEventPayload(ev), 0);
    });
  });
  es.onerror = () => _retireUiRealtimeTransport(active, {reason:'error'});
}

function _openUiWebSocketTransport(capabilities, generation){
  if (generation !== __uiEventGeneration || __uiEventSource) return;
  const configuredPath = String(capabilities?.websocket?.ui || '/ui/ws');
  const socketUrl = new URL(configuredPath, window.location.href);
  socketUrl.protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
  let socket = null;
  try {
    socket = new WebSocket(socketUrl.toString(), 'relaytv.realtime.v1');
  } catch (_e) {
    __uiRealtimePolicy.retire('websocket', 'open_error', null);
    if (capabilities?.sse?.enabled !== false) {
      _openUiSseTransport(capabilities, generation);
    } else {
      window.__relaytvRealtimeTransport = 'poll';
      _scheduleUiEventReconnect();
    }
    return;
  }
  const active = {
    kind:'websocket',
    handle:socket,
    generation,
    websocketAttempt:__uiRealtimePolicy.createWebSocketAttempt(capabilities),
  };
  __uiEventSource = active;
  window.__relaytvRealtimeTransport = 'websocket';
  socket.onmessage = (ev) => {
    if (__uiEventSource !== active || generation !== __uiEventGeneration) return;
    let envelope = null;
    try { envelope = JSON.parse(ev.data || '{}'); }
    catch (_e) {
      _retireUiRealtimeTransport(active, {reason:'protocol_error'});
      return;
    }
    const accepted = __uiRealtimePolicy.acceptWebSocketEnvelope(active.websocketAttempt, envelope);
    if (!accepted) {
      _retireUiRealtimeTransport(active, {reason:'protocol_error'});
      return;
    }
    _dispatchUiRealtimeEvent(accepted.event, accepted.payload, accepted.sequence, {replay:accepted.replay === true});
  };
  socket.onerror = () => {};
  socket.onclose = () => _retireUiRealtimeTransport(active, {reason:'closed'});
}

async function _connectUiRealtimeGeneration(generation){
  const capabilities = await _loadUiRealtimeCapabilities();
  if (generation !== __uiEventGeneration || __uiEventSource) return;
  const selected = __uiRealtimePolicy.select(capabilities, {
    websocketAvailable:typeof window.WebSocket === 'function',
  });
  if (selected === 'websocket') {
    _openUiWebSocketTransport(capabilities, generation);
  } else if (selected === 'sse') {
    _openUiSseTransport(capabilities, generation);
  } else {
    window.__relaytvRealtimeTransport = 'poll';
    _scheduleUiEventReconnect();
  }
}

function connectUiEventStream(){
  if (document.visibilityState !== 'visible' || __uiEventSource || __uiEventConnectInFlight) return;
  if (__uiEventReconnectTimer) {
    try { window.clearTimeout(__uiEventReconnectTimer); } catch (_e) {}
    __uiEventReconnectTimer = 0;
  }
  const generation = ++__uiEventGeneration;
  __uiEventConnectInFlight = true;
  // Birth is only a connection grace clock. Health starts with a real message.
  __uiEventSourceBornTs = Date.now();
  __uiEventSourceLastTs = 0;
  _connectUiRealtimeGeneration(generation)
    .catch(() => _scheduleUiEventReconnect())
    .finally(() => {
      if (generation === __uiEventGeneration) __uiEventConnectInFlight = false;
    });
}

// --- History modal (hidden by default)
async function fetchHistory(){
  const r = await fetch('/history', {cache:'no-store'});
  if (!r || !r.ok) throw new Error(`HTTP ${r ? r.status : 'error'}`);
  return await r.json();
}

function closeHeaderMenu(){
  const panel = document.getElementById('hdrMenuPanel');
  const btn = document.getElementById('hdrMenuBtn');
  if (panel) panel.classList.add('hidden');
  if (btn) btn.setAttribute('aria-expanded', 'false');
  if (typeof _flushDeferredStatusRender === 'function') _flushDeferredStatusRender();
}

// --- Theme override (Auto / Dark / Light) -----------------------------------
// All light styling lives in `prefers-color-scheme: light` media blocks; the
// manual override rewrites those rules' media conditions at runtime instead of
// duplicating every block under a data-attribute selector.
const __THEME_KEY = 'relaytv_theme';
const __THEME_RE = /\(prefers-color-scheme:\s*(light|dark)\)/;

function _themeStoredMode(){
  try {
    const v = localStorage.getItem(__THEME_KEY);
    return (v === 'dark' || v === 'light') ? v : 'auto';
  } catch (_e) { return 'auto'; }
}

function _themeApplyToSheets(mode){
  for (const sheet of Array.from(document.styleSheets)){
    let rules = null;
    try { rules = sheet.cssRules; } catch (_e) { continue; }
    if (!rules) continue;
    for (const rule of Array.from(rules)){
      if (!rule.media || !rule.media.mediaText) continue;
      const orig = rule.__relaytvOrigMedia || rule.media.mediaText;
      const m = orig.match(__THEME_RE);
      if (!m) continue;
      rule.__relaytvOrigMedia = orig;
      if (mode === 'auto'){
        rule.media.mediaText = orig;
      } else {
        // Always/never tokens that stay valid inside `and (...)` chains.
        const on = (m[1] === mode);
        rule.media.mediaText = orig.replace(__THEME_RE, on ? '(min-width: 0px)' : '(min-width: 99999px)');
      }
    }
  }
}

function _themeEffective(mode){
  if (mode !== 'auto') return mode;
  try {
    return (window.matchMedia && window.matchMedia('(prefers-color-scheme: light)').matches) ? 'light' : 'dark';
  } catch (_e) { return 'dark'; }
}

var __androidBridgeReady = false;

function _reportAndroidTheme(effective, bgColorHex){
  if (typeof __androidBridgeReady === 'undefined' || !__androidBridgeReady) return;
  const plexOpen = !!(window.relaytvPlex && typeof window.relaytvPlex.isOpen === 'function' && window.relaytvPlex.isOpen());
  const seerrOpen = !!(window.relaytvSeerr && typeof window.relaytvSeerr.isOpen === 'function' && window.relaytvSeerr.isOpen());
  const reportTheme = (plexOpen || seerrOpen) ? 'dark' : effective;
  const reportHex = plexOpen ? '#0b0b0c' : (seerrOpen ? '#090815' : bgColorHex);
  try { window.RelayTVAndroid?.onThemeChanged?.(reportTheme, reportHex); } catch (_e) {}
}

function syncAndroidStatusBarTheme(){
  const effective = _themeEffective(_themeStoredMode());
  const bgColorHex = effective === 'light' ? '#edf2ff' : '#05070d';
  _reportAndroidTheme(effective, bgColorHex);
}

function applyTheme(mode){
  _themeApplyToSheets(mode);
  try { document.documentElement.style.colorScheme = (mode === 'auto') ? '' : mode; } catch (_e) {}
  const effective = _themeEffective(mode);
  const bgColorHex = effective === 'light' ? '#edf2ff' : '#05070d';
  const meta = document.querySelector('meta[name="theme-color"]');
  if (meta) meta.setAttribute('content', bgColorHex);
  _reportAndroidTheme(effective, bgColorHex);
  document.querySelectorAll('.mtBtn').forEach((b) => {
    const on = (b.dataset.themeMode || 'auto') === mode;
    b.classList.toggle('on', on);
    b.setAttribute('aria-checked', on ? 'true' : 'false');
  });
}

function bindThemeUi(){
  document.querySelectorAll('.mtBtn').forEach((b) => {
    b.onclick = () => {
      const mode = b.dataset.themeMode || 'auto';
      try { localStorage.setItem(__THEME_KEY, mode); } catch (_e) {}
      applyTheme(mode);
    };
  });
  try {
    const mq = window.matchMedia('(prefers-color-scheme: light)');
    const onChange = () => applyTheme(_themeStoredMode());
    if (mq.addEventListener) mq.addEventListener('change', onChange);
    else if (mq.addListener) mq.addListener(onChange);
  } catch (_e) {}
}

// Apply immediately (deferred script: DOM and stylesheets are already in) so a
// stored override never flashes the system theme; re-applied on `load` in case
// a stylesheet finished late.
try { applyTheme(_themeStoredMode()); } catch (_e) {}
window.addEventListener('load', () => { try { applyTheme(_themeStoredMode()); } catch (_e) {} });

let __menuFootVersionLoaded = false;
async function _loadMenuFootVersion(){
  if (__menuFootVersionLoaded) return;
  __menuFootVersionLoaded = true;
  try {
    const r = await fetch('/app/info', {cache:'no-store'});
    if (!r.ok) throw new Error('status ' + r.status);
    const info = await r.json();
    const v = String(info.version || info.release_version || '').trim();
    const el = document.getElementById('menuAppVersion');
    if (el && v) el.textContent = /^\d/.test(v) ? `v${v}` : v;
  } catch (_e) {
    __menuFootVersionLoaded = false;
  }
}

function bindHeaderMenu(){
  const wrap = document.getElementById('hdrMenuWrap');
  const btn = document.getElementById('hdrMenuBtn');
  const panel = document.getElementById('hdrMenuPanel');
  if (!btn || !panel || !wrap) return;

  btn.onclick = (e) => {
    try { if (e) e.preventDefault(); } catch(_){}
    const isHidden = panel.classList.contains('hidden');
    panel.classList.toggle('hidden', !isHidden);
    btn.setAttribute('aria-expanded', isHidden ? 'true' : 'false');
    if (isHidden) _loadMenuFootVersion().catch(() => {});
    else if (typeof _flushDeferredStatusRender === 'function') _flushDeferredStatusRender();
  };
  panel.addEventListener('pointerdown', (e) => {
    try { e.stopPropagation(); } catch(_){}
  });
  panel.addEventListener('click', (e) => {
    try { e.stopPropagation(); } catch(_){}
  });

  document.addEventListener('click', (e) => {
    if (panel.classList.contains('hidden')) return;
    const t = e && e.target;
    if (t && t.closest && t.closest('#hdrMenuWrap')) return;
    closeHeaderMenu();
  });
  window.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') closeHeaderMenu();
  });
}

function _syncAndroidBrandAriaLabel(){
  const _tt = (typeof _t === 'function') ? _t : (_k, _v, f) => (typeof f === 'string' ? f : String(_k));
  if (!document.documentElement || !document.documentElement.classList || !document.documentElement.classList.contains('android-app')) return;
  const hdrBrand = document.getElementById('hdrBrand');
  if (!hdrBrand) return;
  const brandName = String(document.getElementById('appBrandName')?.textContent || '').trim();
  hdrBrand.setAttribute('aria-label', brandName ? _tt('header.switch_server_named', {name: brandName}, `${brandName} — Switch RelayTV server`) : _tt('header.switch_server_aria', null, 'Switch RelayTV server'));
}

function bindAndroidBridge(){
  const bridge = window.RelayTVAndroid;
  if (!bridge || typeof bridge !== 'object') return false;

  try { document.documentElement.classList.add('android-app'); } catch (_e) {}

  const brand = document.getElementById('hdrBrand');
  if (brand) {
    brand.setAttribute('role', 'button');
    brand.setAttribute('tabindex', '0');
    _syncAndroidBrandAriaLabel();
    brand.setAttribute('title', 'Switch RelayTV server');
    const openServers = () => {
      closeHeaderMenu();
      try { window.RelayTVAndroid?.openServers?.(); } catch (_e) {}
    };
    brand.onclick = openServers;
    brand.onkeydown = (e) => {
      if (!e) return;
      if (e.key === 'Enter' || e.key === ' ') {
        try { e.preventDefault(); } catch (_err) {}
        openServers();
      }
    };
  }

  const androidSection = document.getElementById('hdrMenuAndroidSection');
  if (androidSection) androidSection.classList.remove('hidden');

  const menuBindings = [
    ['androidServersBtn', 'openServers'],
    ['androidSettingsBtn', 'openSettings'],
    ['androidReloadBtn', 'reload'],
    ['androidPrivacyBtn', 'openPrivacy'],
  ];
  for (const [id, method] of menuBindings) {
    const el = document.getElementById(id);
    if (!el) continue;
    el.onclick = () => {
      closeHeaderMenu();
      try { window.RelayTVAndroid?.[method]?.(); } catch (_e) {}
    };
  }

  try { bridge.onBridgeReady?.(); } catch (_e) {}
  __androidBridgeReady = true;
  try { applyTheme(_themeStoredMode()); } catch (_e) {}
  return true;
}

function _fmtTs(ts){
  // Compact: time-only today, short date within the year, year beyond that.
  // The verbose locale string used to eat the whole meta line and truncate
  // the mode suffix ("auto ne…") it shares the row with.
  try {
    const d = new Date((ts||0)*1000);
    if (isNaN(d.getTime())) return '';
    const now = new Date();
    if (d.toDateString() === now.toDateString()) {
      return d.toLocaleTimeString([], {hour:'numeric', minute:'2-digit'});
    }
    if (d.getFullYear() === now.getFullYear()) {
      return d.toLocaleString([], {month:'short', day:'numeric', hour:'numeric', minute:'2-digit'});
    }
    return d.toLocaleString([], {month:'short', day:'numeric', year:'numeric'});
  } catch (_) { return ''; }
}

function _fmtTsFull(ts){
  try {
    const d = new Date((ts||0)*1000);
    if (isNaN(d.getTime())) return '';
    return d.toLocaleString();
  } catch (_) { return ''; }
}

function _uploadBadge(item){
  if (!item || String(item.provider || '').trim().toLowerCase() !== 'upload') return '';
  const _tt = (typeof _t === 'function') ? _t : (_k, _v, f) => (typeof f === 'string' ? f : String(_k));
  const unavailable = item.available === false;
  const label = unavailable
    ? _tt('history.badge_removed', null, 'Removed')
    : _tt('history.badge_uploaded', null, 'Uploaded');
  const safeLabel = String(label || '').replace(/[&<>'"]/g, (ch) => ({'&':'&amp;','<':'&lt;','>':'&gt;',"'":'&#39;','"':'&quot;'}[ch]));
  return `<span class="mediaBadge${unavailable ? ' unavailable' : ''}">${safeLabel}</span>`;
}

function openHistory(){
  closeHeaderMenu();
  const bd = document.getElementById('histBackdrop');
  if (!bd || !bd.classList.contains('hidden')) return;
  bd.classList.remove('hidden');
  _uiPushLayer();
  renderHistory();
}

function closeHistory(opts){
  const bd = document.getElementById('histBackdrop');
  if (!bd) return;
  const fromNav = !!(opts && opts.fromNav);
  if (!fromNav && !bd.classList.contains('hidden') && __uiNavDepth > 0) {
    try { history.back(); } catch (_e) {}
    return;
  }
  bd.classList.add('hidden');
  if (typeof _flushDeferredStatusRender === 'function') _flushDeferredStatusRender();
}

let __historyRenderSeq = 0;

async function renderHistory(){
  const list = document.getElementById('histList');
  if (!list) return;
  const seq = ++__historyRenderSeq;

  let data;
  try {
    data = await fetchHistory();
  } catch (_e) {
    if (seq !== __historyRenderSeq) return;
    list.innerHTML = '';
    const err = document.createElement('div');
    err.className = 'muted';
    err.textContent = _t('errors.generic', null, 'Something went wrong');
    list.appendChild(err);
    return;
  }
  if (seq !== __historyRenderSeq) return;
  list.innerHTML = '';
  const items = (data && Array.isArray(data.history)) ? data.history : [];
  if (!items.length){
    const empty = document.createElement('div');
    empty.className = 'muted';
    empty.textContent = _t('history.empty', null, 'No history yet.');
    list.appendChild(empty);
    return;
  }

  items.forEach((it, idx) => {
    const available = it && it.available !== false;
    const row = document.createElement('div');
    row.className = 'histItem';
    if (!available) row.classList.add('isUnavailable');

    const thumb = document.createElement('div');
    thumb.className = 'histThumb';
    const turl = thumbUrl(it);
    if (turl){
      const img = document.createElement('img');
      img.className = 'histThumbImg';
      img.alt = '';
      img.loading = 'lazy';
      img.src = turl;
      img.onerror = () => { try { img.remove(); } catch(_e){} };
      thumb.appendChild(img);
    }
    const fav = faviconUrl(it);
    if (fav){
      const badge = document.createElement('img');
      badge.className = 'histThumbFav';
      badge.alt = '';
      badge.loading = 'lazy';
      badge.src = fav;
      badge.onerror = () => { try { badge.remove(); } catch(_e){} };
      thumb.appendChild(badge);
    }

    const resumePos = Number(it.resume_pos);
    const duration = Number(it.duration_sec);
    const progressRatio = (it.completed === true) ? 0 : (resumePos / duration);
    if (Number.isFinite(progressRatio) && progressRatio > 0 && progressRatio < 1) {
      const bar = document.createElement('div');
      bar.className = 'histProgress';
      const fill = document.createElement('span');
      fill.style.width = `${Math.max(0, Math.min(100, progressRatio * 100))}%`;
      bar.appendChild(fill);
      thumb.appendChild(bar);
    }

    const meta = document.createElement('div');
    meta.className = 'histMeta';

    const title = document.createElement('div');
    title.className = 'histTitle';
    const tspan = document.createElement('span');
    tspan.className = 'histTitleText';
    tspan.textContent = it.title || it.url || '(unknown)';
    title.appendChild(tspan);
    const titleBadge = _uploadBadge(it);
    if (titleBadge) title.insertAdjacentHTML('beforeend', titleBadge);

    const channel = document.createElement('div');
    channel.className = 'histSub';
    channel.textContent = displaySub(it) || '';

    const when = document.createElement('div');
    when.className = 'histSub';
    when.textContent = `${_fmtTs(it.ts)} · ${String(it.mode || '').replace(/_/g, ' ')}`.replace(/ · $/, '');
    when.title = _fmtTsFull(it.ts);

    const tags = document.createElement('div');
    tags.className = 'histTags';
    if (it.completed === true){
      const t = document.createElement('span');
      t.className = 'histTag done';
      t.textContent = _t('history.completed', null, 'Completed');
      tags.appendChild(t);
    } else if (Number.isFinite(resumePos) && resumePos > 0){
      const t = document.createElement('span');
      t.className = 'histTag resume';
      t.textContent = _t('history.resume_at', {time: fmtTime(resumePos)}, `Resume ${fmtTime(resumePos)}`);
      tags.appendChild(t);
    }
    if (!available){
      const t = document.createElement('span');
      t.className = 'histTag gone';
      t.textContent = _t('history.upload_removed', null, 'Upload removed');
      tags.appendChild(t);
    }

    const btns = document.createElement('div');
    btns.className = 'histBtns';

    // Identify by history_id so a list that changed under an open dialog can't
    // redirect the click to another row; index stays for entries without an id.
    const histId = (it && it.history_id) ? String(it.history_id) : '';
    const histReqBody = histId ? {history_id: histId, index: idx} : {index: idx};

    const play = document.createElement('button');
    play.className = 'histPlayBtn';
    play.textContent = _t('remote.play', null, 'Play');
    play.disabled = !available;
    play.onclick = async () => {
      if (!available) return;
      try {
        const res = await fetch('/history/play', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify(histReqBody)});
        if (res && res.status === 409) { await renderHistory(); return; }
        if (!res || !res.ok) return;
        closeHistory();
        await refresh();
      } catch (_e) {}
    };

    const queue = document.createElement('button');
    queue.className = 'histQueueBtn';
    queue.textContent = _t('link.queue', null, 'Queue');
    queue.disabled = !available;
    queue.onclick = async () => {
      if (!available) return;
      try {
        // Requeue by reference so the server uses its stored (unredacted) URL —
        // the url in this payload is display-safe and may lack credentials.
        const res = await fetch('/history/requeue', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify(histReqBody)});
        if (res && res.status === 409) { await renderHistory(); return; }
        if (!res || !res.ok) return;
        await refresh();
      } catch (_e) {}
    };

    btns.appendChild(play);
    btns.appendChild(queue);

    meta.appendChild(title);
    meta.appendChild(channel);
    meta.appendChild(when);
    if (tags.childElementCount > 0) meta.appendChild(tags);
    meta.appendChild(btns);

    row.appendChild(thumb);
    row.appendChild(meta);
    list.appendChild(row);
  });
}

function bindHistoryUi(){
  const btn = document.getElementById('histBtn');
  const closeBtn = document.getElementById('histCloseBtn');
  const clearBtn = document.getElementById('histClearBtn');
  const bd = document.getElementById('histBackdrop');

  if (btn) btn.onclick = openHistory;
  if (closeBtn) closeBtn.onclick = closeHistory;
  if (clearBtn) clearBtn.onclick = async () => {
    // Two-tap guard: wiping the whole history record deserves a beat.
    if (clearBtn.dataset.armed !== '1') {
      clearBtn.dataset.armed = '1';
      clearBtn.dataset.label = clearBtn.textContent;
      clearBtn.textContent = _t('history.clear_all_confirm', null, 'Clear all?');
      clearBtn.classList.add('armed');
      setTimeout(() => {
        if (clearBtn.dataset.armed === '1') {
          delete clearBtn.dataset.armed;
          clearBtn.textContent = clearBtn.dataset.label || _t('common.clear', null, 'Clear');
          clearBtn.classList.remove('armed');
        }
      }, 3500);
      return;
    }
    delete clearBtn.dataset.armed;
    clearBtn.textContent = clearBtn.dataset.label || _t('common.clear', null, 'Clear');
    clearBtn.classList.remove('armed');
    try {
      const res = await fetch('/history/clear', {method:'POST', headers:{'Content-Type':'application/json'}, body: '{}'});
      if (!res || !res.ok) return;
      await renderHistory();
    } catch (_e) {}
  };
  if (bd) bd.addEventListener('click', (e) => {
    if (e.target === bd) closeHistory();
  });
  window.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') closeHistory();
  });
}

let __aboutInfoLoadedAt = 0;

function _aboutSetText(id, text){
  const el = document.getElementById(id);
  if (el) el.textContent = text;
}

function _aboutSetHref(id, href){
  const el = document.getElementById(id);
  const raw = String(href || '').trim();
  if (el && /^https?:\/\//i.test(raw)) el.href = raw;
}

function _aboutSetUpdateState(text, cls){
  const el = document.getElementById('aboutUpdateValue');
  if (!el) return;
  el.classList.remove('ok', 'warn', 'err');
  if (cls) el.classList.add(cls);
  el.textContent = text;
}

async function loadAboutInfo(force){
  const now = Date.now();
  if (!force && __aboutInfoLoadedAt && (now - __aboutInfoLoadedAt) < 300000) return;
  __aboutInfoLoadedAt = now;
  _aboutSetText('aboutVersionValue', _t('common.loading', null, 'Loading…'));
  _aboutSetText('aboutRevisionValue', _t('common.loading', null, 'Loading…'));
  _aboutSetUpdateState(_t('about.checking', null, 'Checking…'), '');
  try {
    const r = await fetch('/app/info', {cache:'no-store'});
    if (!r.ok) throw new Error('status ' + r.status);
    const info = await r.json();
    const version = String(info.version || info.release_version || 'unknown');
    const imageVersion = String(info.image_version || '').trim();
    const suffix = imageVersion && imageVersion !== version ? ` (${imageVersion})` : '';
    _aboutSetText('aboutVersionValue', `${version}${suffix}`);
    const rev = String(info.revision_short || info.revision || '').trim();
    const created = String(info.image_created || '').trim();
    _aboutSetText('aboutRevisionValue', rev ? `${rev}${created ? ` · ${created}` : ''}` : 'Not available');
    _aboutSetHref('aboutGithubLink', String(info.source_url || 'https://github.com/mcgeezy/relaytv'));
    _aboutSetHref('aboutChangelogLink', String(info.changelog_url || 'https://github.com/mcgeezy/relaytv/blob/main/CHANGELOG.md'));
    const latest = info.latest_release || {};
    const latestTag = String(latest.tag_name || '').trim();
    const latestUrl = String(latest.html_url || info.releases_url || '').trim();
    _aboutSetHref('aboutReleaseLink', latestUrl || String(info.releases_url || 'https://github.com/mcgeezy/relaytv/releases'));
    const releaseSub = document.getElementById('aboutReleaseLinkSub');
    if (releaseSub && latestTag) releaseSub.textContent = _t('about.latest_published', {tag: latestTag}, `Latest published release: ${latestTag}`);
    if (info.update_available === true) {
      _aboutSetUpdateState(latestTag ? _t('about.update_available_tag', {tag: latestTag}, `Update available: ${latestTag}`) : _t('about.update_available', null, 'Update available'), 'warn');
    } else if (info.update_available === false) {
      _aboutSetUpdateState(latestTag ? _t('about.up_to_date_tag', {tag: latestTag}, `Up to date (${latestTag})`) : _t('about.up_to_date', null, 'Up to date'), 'ok');
    } else {
      const reason = String(info.update_check_error || '').trim();
      _aboutSetUpdateState(reason === 'disabled' ? _t('about.update_check_disabled', null, 'Update check disabled') : _t('about.update_status_unavailable', null, 'Update status unavailable'), reason === 'disabled' ? '' : 'err');
    }
  } catch (_e) {
    _aboutSetText('aboutVersionValue', _t('common.unavailable', null, 'Unavailable'));
    _aboutSetText('aboutRevisionValue', _t('common.unavailable', null, 'Unavailable'));
    _aboutSetUpdateState(_t('about.update_status_unavailable', null, 'Update status unavailable'), 'err');
  }
}

function openAbout(){
  closeHeaderMenu();
  const bd = document.getElementById('aboutBackdrop');
  if (!bd || !bd.classList.contains('hidden')) return;
  bd.classList.remove('hidden');
  const support = bd.querySelector('.aboutSupportImg[data-src]');
  if (support && !support.hasAttribute('src')) support.src = support.dataset.src;
  loadAboutInfo(false);
  _uiPushLayer();
}

function closeAbout(opts){
  const bd = document.getElementById('aboutBackdrop');
  if (!bd) return;
  const fromNav = !!(opts && opts.fromNav);
  if (!fromNav && !bd.classList.contains('hidden') && __uiNavDepth > 0) {
    try { history.back(); } catch (_e) {}
    return;
  }
  bd.classList.add('hidden');
  if (typeof _flushDeferredStatusRender === 'function') _flushDeferredStatusRender();
}

function bindAboutUi(){
  const btn = document.getElementById('aboutBtn');
  const closeBtn = document.getElementById('aboutCloseBtn');
  const bd = document.getElementById('aboutBackdrop');
  if (btn) btn.onclick = openAbout;
  if (closeBtn) closeBtn.onclick = closeAbout;
  if (bd) bd.addEventListener('click', (e) => {
    if (e.target === bd) closeAbout();
  });
  window.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') closeAbout();
  });
}

function closeNowLanguageModal(opts){
  const bd = document.getElementById('langBackdrop');
  if (!bd) return;
  const fromNav = !!(opts && opts.fromNav);
  if (!fromNav && !bd.classList.contains('hidden') && __uiNavDepth > 0) {
    try { history.back(); } catch (_e) {}
    return;
  }
  bd.classList.add('hidden');
  if (typeof _flushDeferredStatusRender === 'function') _flushDeferredStatusRender();
}

async function _fetchNowLanguageOptions(refresh){
  const url = `/jellyfin/audio/options${refresh ? '?refresh=1' : ''}`;
  const r = await fetch(url, {cache:'no-store'});
  const body = await r.json().catch(() => ({}));
  if (!r.ok) {
    const msg = String((body && (body.detail || body.reason || body.error)) || `HTTP ${r.status}`);
    throw new Error(msg);
  }
  return body;
}

function _renderNowLanguageOptions(optionsBody){
  const _tt = (typeof _t === 'function') ? _t : (_k, _v, f) => (typeof f === 'string' ? f : String(_k));
  const _ll = (typeof _langLabel === 'function') ? _langLabel : (c) => String(c == null ? '' : c).trim().toUpperCase();
  const list = document.getElementById('langList');
  const cur = document.getElementById('langCurrent');
  const msg = document.getElementById('langMsg');
  if (!list || !cur || !msg) return;
  msg.classList.remove('ok', 'err');
  msg.textContent = '';
  list.innerHTML = '';

  const currentLang = String(optionsBody.current_audio_language || '').trim();
  const currentIdx = optionsBody.current_audio_stream_index;
  const currentIdxText = (currentIdx === 0 || Number.isInteger(currentIdx)) ? String(currentIdx) : '--';
  cur.textContent = currentLang ? _tt('tracks.current_language', {language: _ll(currentLang), index: currentIdxText}, `Current: ${_ll(currentLang)} (#${currentIdxText})`) : _tt('tracks.current_audio_track', {index: currentIdxText}, `Current audio track: #${currentIdxText}`);

  const rows = Array.isArray(optionsBody.options) ? optionsBody.options : [];
  if (!rows.length) {
    const empty = document.createElement('div');
    empty.className = 'muted';
    empty.textContent = _tt('tracks.no_audio_streams', null, 'No alternate audio streams were reported for this item.');
    list.appendChild(empty);
    return;
  }

  rows.forEach((row) => {
    const idx = Number(row && row.index);
    if (!Number.isInteger(idx)) return;
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = `langOpt${row && row.is_current ? ' active' : ''}`;
    const lang = String((row && row.language) || '').trim();
    const display = String((row && row.display) || '').trim();
    const suffix = [];
    if (row && row.is_default) suffix.push(_tt('tracks.default', null, 'default'));
    if (row && row.is_current) suffix.push(_tt('tracks.active', null, 'active'));
    const idxSpan = document.createElement('span');
    idxSpan.className = 'langOptIdx';
    idxSpan.textContent = `#${idx}`;
    const labelSpan = document.createElement('span');
    labelSpan.textContent = `${lang ? _ll(lang) : _tt('tracks.unknown_language', null, 'Unknown language')}${display ? ` — ${display}` : ''}`;
    const metaSpan = document.createElement('span');
    metaSpan.className = 'langOptMeta';
    metaSpan.textContent = suffix.join(' · ');
    btn.appendChild(idxSpan);
    btn.appendChild(labelSpan);
    btn.appendChild(metaSpan);
    btn.disabled = !!(row && row.is_current);
    btn.onclick = async () => {
      const oldText = btn.textContent || '';
      btn.disabled = true;
      btn.textContent = _tt('tracks.switching_to', {index: idx}, `Switching to #${idx}…`);
      try {
        const r = await fetch('/jellyfin/audio/select', {
          method:'POST',
          headers:{'Content-Type':'application/json'},
          body: JSON.stringify({index: idx})
        });
        const b = await r.json().catch(() => ({}));
        if (!r.ok) {
          throw new Error(String((b && (b.detail || b.reason || b.error)) || `HTTP ${r.status}`));
        }
        msg.classList.remove('err');
        msg.classList.add('ok');
        const switchedLang = String((b && b.current_audio_language) || '').trim();
        msg.textContent = switchedLang
          ? _tt('tracks.audio_switched_language', {language: _ll(switchedLang)}, `Audio switched to ${_ll(switchedLang)}.`)
          : _tt('tracks.audio_switched_track', {index: idx}, `Audio switched to track #${idx}.`);
        await refresh();
        const latest = await _fetchNowLanguageOptions(false);
        _renderNowLanguageOptions(latest);
      } catch (e) {
        btn.disabled = false;
        btn.textContent = oldText;
        msg.classList.remove('ok');
        msg.classList.add('err');
        msg.textContent = _tt('tracks.switch_failed', {error: (e && e.message ? e.message : e)}, `Switch failed: ${e && e.message ? e.message : e}`);
      }
    };
    list.appendChild(btn);
  });
}

async function openNowLanguageModal(){
  closeHeaderMenu();
  const bd = document.getElementById('langBackdrop');
  const msg = document.getElementById('langMsg');
  const cur = document.getElementById('langCurrent');
  const list = document.getElementById('langList');
  if (!bd || !cur || !list) return;
  if (!bd.classList.contains('hidden')) return;
  bd.classList.remove('hidden');
  _uiPushLayer();
  if (msg) {
    msg.classList.remove('ok', 'err');
    msg.textContent = '';
  }
  cur.textContent = _t('tracks.loading_audio_tracks', null, 'Loading audio tracks…');
  list.innerHTML = '';
  try {
    const optionsBody = await _fetchNowLanguageOptions(false);
    _renderNowLanguageOptions(optionsBody);
  } catch (e) {
    if (msg) {
      msg.classList.add('err');
      msg.textContent = _t('tracks.audio_unavailable', {error: (e && e.message ? e.message : e)}, `Audio tracks unavailable: ${e && e.message ? e.message : e}`);
    }
  }
}

function bindNowLanguageUi(){
  const btn = document.getElementById('nowLangBtn');
  const closeBtn = document.getElementById('langCloseBtn');
  const bd = document.getElementById('langBackdrop');
  if (btn) btn.onclick = openNowLanguageModal;
  const defaults = document.getElementById('langDefaultsBtn');
  if (defaults) defaults.onclick = () => {
    closeNowLanguageModal({fromNav:true});
    openSettings('setJfAudioLangPreset');
  };
  if (closeBtn) closeBtn.onclick = () => closeNowLanguageModal();
  if (bd) bd.addEventListener('click', (e) => {
    if (e.target === bd) closeNowLanguageModal();
  });
  window.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') closeNowLanguageModal();
  });
}

function closeNowSubtitleModal(opts){
  const bd = document.getElementById('subLangBackdrop');
  if (!bd) return;
  const fromNav = !!(opts && opts.fromNav);
  if (!fromNav && !bd.classList.contains('hidden') && __uiNavDepth > 0) {
    try { history.back(); } catch (_e) {}
    return;
  }
  bd.classList.add('hidden');
  if (typeof _flushDeferredStatusRender === 'function') _flushDeferredStatusRender();
}

async function _fetchNowSubtitleOptions(refresh){
  const url = `/jellyfin/subtitle/options${refresh ? '?refresh=1' : ''}`;
  const r = await fetch(url, {cache:'no-store'});
  const body = await r.json().catch(() => ({}));
  if (!r.ok) {
    const msg = String((body && (body.detail || body.reason || body.error)) || `HTTP ${r.status}`);
    throw new Error(msg);
  }
  return body;
}

function _renderNowSubtitleOptions(optionsBody){
  const _tt = (typeof _t === 'function') ? _t : (_k, _v, f) => (typeof f === 'string' ? f : String(_k));
  const _ll = (typeof _langLabel === 'function') ? _langLabel : (c) => String(c == null ? '' : c).trim().toUpperCase();
  const list = document.getElementById('subLangList');
  const cur = document.getElementById('subLangCurrent');
  const msg = document.getElementById('subLangMsg');
  if (!list || !cur || !msg) return;
  msg.classList.remove('ok', 'err');
  msg.textContent = '';
  list.innerHTML = '';

  const currentOff = !!(optionsBody && optionsBody.current_subtitle_off);
  const currentLang = String(optionsBody.current_subtitle_language || '').trim();
  const currentIdx = optionsBody.current_subtitle_stream_index;
  const currentIdxText = currentOff
    ? 'Off'
    : ((currentIdx === 0 || Number.isInteger(currentIdx)) ? String(currentIdx) : '--');
  cur.textContent = currentOff
    ? _tt('tracks.current_off', null, 'Current: Off')
    : (currentLang ? _tt('tracks.current_language', {language: _ll(currentLang), index: currentIdxText}, `Current: ${_ll(currentLang)} (#${currentIdxText})`) : _tt('tracks.current_subtitle_track', {index: currentIdxText}, `Current subtitle track: #${currentIdxText}`));

  const rows = Array.isArray(optionsBody.options) ? optionsBody.options : [];
  if (!rows.length) {
    const empty = document.createElement('div');
    empty.className = 'muted';
    empty.textContent = _tt('tracks.no_subtitle_streams', null, 'No subtitle streams were reported for this item.');
    list.appendChild(empty);
    return;
  }

  rows.forEach((row) => {
    const idx = Number(row && row.index);
    if (!Number.isInteger(idx)) return;
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = `langOpt${row && row.is_current ? ' active' : ''}`;
    const isOff = !!(row && row.is_off);
    const lang = String((row && row.language) || '').trim();
    const display = String((row && row.display) || '').trim();
    const suffix = [];
    if (row && row.is_default) suffix.push(_tt('tracks.default', null, 'default'));
    if (row && row.is_current) suffix.push(_tt('tracks.active', null, 'active'));
    const idxSpan = document.createElement('span');
    idxSpan.className = 'langOptIdx';
    idxSpan.textContent = isOff ? _tt('tracks.off_badge', null, 'OFF') : `#${idx}`;
    const labelSpan = document.createElement('span');
    labelSpan.textContent = `${isOff ? _tt('common.off', null, 'Off') : (lang ? _ll(lang) : _tt('tracks.unknown_language', null, 'Unknown language'))}${display && !isOff ? ` — ${display}` : ''}`;
    const metaSpan = document.createElement('span');
    metaSpan.className = 'langOptMeta';
    metaSpan.textContent = suffix.join(' · ');
    btn.appendChild(idxSpan);
    btn.appendChild(labelSpan);
    btn.appendChild(metaSpan);
    btn.disabled = !!(row && row.is_current);
    btn.onclick = async () => {
      const oldText = btn.textContent || '';
      btn.disabled = true;
      btn.textContent = isOff ? _tt('tracks.turning_subtitles_off', null, 'Turning subtitles off…') : _tt('tracks.switching_to', {index: idx}, `Switching to #${idx}…`);
      try {
        const r = await fetch('/jellyfin/subtitle/select', {
          method:'POST',
          headers:{'Content-Type':'application/json'},
          body: JSON.stringify({index: idx})
        });
        const b = await r.json().catch(() => ({}));
        if (!r.ok) {
          throw new Error(String((b && (b.detail || b.reason || b.error)) || `HTTP ${r.status}`));
        }
        msg.classList.remove('err');
        msg.classList.add('ok');
        const switchedOff = !!(b && b.current_subtitle_off);
        const switchedLang = String((b && b.current_subtitle_language) || '').trim();
        msg.textContent = switchedOff
          ? _tt('tracks.subtitles_turned_off', null, 'Subtitles turned off.')
          : (switchedLang ? _tt('tracks.subtitles_switched_language', {language: _ll(switchedLang)}, `Subtitles switched to ${_ll(switchedLang)}.`) : _tt('tracks.subtitles_switched_track', {index: idx}, `Subtitles switched to track #${idx}.`));
        await refresh();
        const latest = await _fetchNowSubtitleOptions(false);
        _renderNowSubtitleOptions(latest);
      } catch (e) {
        btn.disabled = false;
        btn.textContent = oldText;
        msg.classList.remove('ok');
        msg.classList.add('err');
        msg.textContent = _tt('tracks.subtitle_switch_failed', {error: (e && e.message ? e.message : e)}, `Subtitle switch failed: ${e && e.message ? e.message : e}`);
      }
    };
    list.appendChild(btn);
  });
}

async function openNowSubtitleModal(){
  closeHeaderMenu();
  const bd = document.getElementById('subLangBackdrop');
  const msg = document.getElementById('subLangMsg');
  const cur = document.getElementById('subLangCurrent');
  const list = document.getElementById('subLangList');
  if (!bd || !cur || !list) return;
  if (!bd.classList.contains('hidden')) return;
  bd.classList.remove('hidden');
  _uiPushLayer();
  if (msg) {
    msg.classList.remove('ok', 'err');
    msg.textContent = '';
  }
  cur.textContent = _t('tracks.loading_subtitle_tracks', null, 'Loading subtitle tracks…');
  list.innerHTML = '';
  try {
    const optionsBody = await _fetchNowSubtitleOptions(false);
    _renderNowSubtitleOptions(optionsBody);
  } catch (e) {
    if (msg) {
      msg.classList.add('err');
      msg.textContent = _t('tracks.subtitle_unavailable', {error: (e && e.message ? e.message : e)}, `Subtitle tracks unavailable: ${e && e.message ? e.message : e}`);
    }
  }
}

function bindNowSubtitleUi(){
  const btn = document.getElementById('nowSubLangBtn');
  const closeBtn = document.getElementById('subLangCloseBtn');
  const bd = document.getElementById('subLangBackdrop');
  if (btn) btn.onclick = openNowSubtitleModal;
  const defaults = document.getElementById('subLangDefaultsBtn');
  if (defaults) defaults.onclick = () => {
    closeNowSubtitleModal({fromNav:true});
    openSettings('setJfSubLangPreset');
  };
  if (closeBtn) closeBtn.onclick = () => closeNowSubtitleModal();
  if (bd) bd.addEventListener('click', (e) => {
    if (e.target === bd) closeNowSubtitleModal();
  });
  window.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') closeNowSubtitleModal();
  });
}

function openSettings(trackDefaultId, reuseLayer = false){
  closeHeaderMenu();
  const bd = document.getElementById('settingsBackdrop');
  if (!bd || !bd.classList.contains('hidden')) return;
  try {
    if (typeof window !== 'undefined' && window) {
      window.__settingsLastFocus = (typeof document !== 'undefined' && document && document.activeElement) || null;
    }
  } catch (_e) {}
  __settingsDirty = false;
  if (typeof _disarmSettingsDiscardGuard === 'function') _disarmSettingsDiscardGuard();
  if (typeof _clearSettingsErrorBanner === 'function') _clearSettingsErrorBanner();
  if (typeof _clearSettingsSearch === 'function') _clearSettingsSearch();
  bd.classList.remove('hidden', 'editingSettings', 'findingSettings');
  if (typeof __settingsBaseline !== 'undefined') __settingsBaseline = null;
  const room = document.getElementById('settingsRoom');
  if (room) room.textContent = '';
  if (typeof _setTvCommandStatus === 'function') _setTvCommandStatus('');
  if (typeof _selectSettingsTab === 'function') _selectSettingsTab('device');
  if (typeof _renderSettingsDirtyStatus === 'function') _renderSettingsDirtyStatus();
  const tabs = document.getElementById('settingsTabs');
  if (tabs) tabs.scrollTop = 0;
  // A link from the track picker replaces its existing history layer.
  const fromTrack = trackDefaultId === 'setJfAudioLangPreset' || trackDefaultId === 'setJfSubLangPreset';
  const fromTv = trackDefaultId === 'setCecEnabled';
  if (!fromTrack && !(fromTv && reuseLayer)) _uiPushLayer();
  const loading = loadSettingsUi();
  if (fromTrack || fromTv) {
    const seq = __settingsLoadSeq;
    loading.then(() => {
      if (seq !== __settingsLoadSeq || !__settingsBaseline || bd.classList.contains('hidden')) return;
      if (document.activeElement !== document.getElementById('settingsCloseBtn')) return;
      _revealSettingsTarget(document.getElementById(trackDefaultId), document.getElementById(fromTv ? 'setTvControlGroup' : 'setJfGroup'));
    }).catch(console.warn);
  } else loading.catch(console.warn);
  try {
    const closeEl = document.getElementById('settingsCloseBtn');
    if (closeEl && typeof closeEl.focus === 'function') closeEl.focus();
  } catch (_e) {}
}
function closeSettings(opts){
  const bd = document.getElementById('settingsBackdrop');
  if (!bd) return;
  const fromNav = !!(opts && opts.fromNav);
  const force = !!(opts && opts.force);
  if (!force && !bd.classList.contains('hidden') && __settingsDirty) {
    _showDiscardPrompt();
    return;
  }
  bd.classList.remove('editingSettings', 'findingSettings');
  if (typeof _clearSettingsSearch === 'function') _clearSettingsSearch();
  if (typeof _stopPlexAutoPoll === 'function') _stopPlexAutoPoll();
  if (!fromNav && !bd.classList.contains('hidden') && __uiNavDepth > 0) {
    __settingsDirty = false;
    if (typeof _disarmSettingsDiscardGuard === 'function') _disarmSettingsDiscardGuard();
    try { history.back(); } catch (_e) {}
    return;
  }
  __settingsDirty = false;
  if (typeof _disarmSettingsDiscardGuard === 'function') _disarmSettingsDiscardGuard();
  bd.classList.add('hidden');
  if (typeof __settingsLoadSeq !== 'undefined') ++__settingsLoadSeq;
  if (typeof __browseServersSeq !== 'undefined') ++__browseServersSeq;
  if (typeof _syncTvTraffic === 'function') _syncTvTraffic();
  if (typeof _followTvStatus === 'function') _followTvStatus([]);
  try {
    const lf = (typeof window !== 'undefined' && window) ? window.__settingsLastFocus : null;
    if (typeof window !== 'undefined' && window) window.__settingsLastFocus = null;
    if (lf && typeof lf.focus === 'function') lf.focus();
  } catch (_e) {}
  if (typeof _flushDeferredStatusRender === 'function') _flushDeferredStatusRender();
}

function qualityToFormat(q) {
  // Keep this in sync with server-side state._normalize_ytdlp_format.
  if (q === 'worst') return 'worst';
  if (q === '360' || q === '480' || q === '720' || q === '1080') {
    return `bestvideo[vcodec!*=av01][height<=${q}][fps<=60]+bestaudio/best[height<=${q}][fps<=60]/best`;
  }
  // Auto -> server picks compatibility default.
  return '';
}

const IDLE_PANEL_CATALOG = window.RELAYTV_IDLE_PANEL_CATALOG || {};

function renderIdlePanelSettings(cfg){
  const host = document.getElementById('setIdlePanels');
  if (!host) return;
  const _tt = (typeof _t === 'function') ? _t : (_k, _v, f) => (typeof f === 'string' ? f : String(_k));
  const esc = (v) => String(v == null ? '' : v).replace(/[&<>'"]/g, (ch) => ({'&':'&amp;','<':'&lt;','>':'&gt;',"'":'&#39;','"':'&quot;'}[ch]));
  host.innerHTML = '';
  Object.entries(IDLE_PANEL_CATALOG).forEach(([key, meta]) => {
    const panel = (cfg && cfg[key]) || {};
    const enabled = !!panel.enabled;
    const layout = panel.layout || (meta.layouts && meta.layouts[0]) || 'default';
    const titleText = key === 'weather' ? _tt('settings.weather', null, meta.title || 'Weather') : String(meta.title || key);
    const descText = key === 'weather' ? _tt('settings.idle_panel_weather_desc', null, meta.desc || '') : String(meta.desc || '');

    const row = document.createElement('div');
    row.className = 'fieldRow';
    row.innerHTML = `
      <div class="toggleRow">
        <div class="toggleCopy">
          <div class="toggleTitle">${esc(titleText)}</div>
          <div class="toggleHint">${esc(descText)}</div>
        </div>
        <label class="toggleSwitch" title="${esc(titleText)}">
          <input type="checkbox" data-idle-enable="${key}" ${enabled ? 'checked' : ''}/>
          <span class="toggleTrack" aria-hidden="true"></span>
        </label>
      </div>`;

    const lbl = document.createElement('label');
    lbl.className = 'fieldLbl';
    lbl.textContent = _tt('settings.idle_card_layout', null, 'Card layout');
    row.appendChild(lbl);

    const sel = document.createElement('select');
    sel.className = 'input';
    sel.setAttribute('data-idle-layout', key);
    (meta.layouts || ['default']).forEach((opt) => {
      const o = document.createElement('option');
      o.value = opt;
      o.textContent = opt === 'split'
        ? _tt('settings.idle_layout_split', null, 'split')
        : opt === 'minimal'
          ? _tt('settings.idle_layout_minimal', null, 'minimal')
          : opt;
      sel.appendChild(o);
    });
    sel.value = layout;
    row.appendChild(sel);
    host.appendChild(row);
  });
}

function collectIdlePanelSettings(){
  const out = {};
  Object.keys(IDLE_PANEL_CATALOG).forEach((key) => {
    const enabled = !!document.querySelector(`[data-idle-enable="${key}"]`)?.checked;
    const layout = document.querySelector(`[data-idle-layout="${key}"]`)?.value || (IDLE_PANEL_CATALOG[key].layouts || ['default'])[0] || 'default';
    out[key] = {enabled, layout};
  });
  return out;
}

const WEATHER_LOCATION_STATE = { latitude: null, longitude: null, location_name: '' };
let SETTINGS_TV_CONTROL_BASELINE = null;

function setWeatherLocationMeta(msg, cls){
  const el = document.getElementById('setWeatherLocationMeta');
  if (!el) return;
  if (el.classList && typeof el.classList.remove === 'function') {
    el.classList.remove('err');
    if (cls) el.classList.add(cls);
  }
  el.textContent = msg || '';
}

function setWeatherLocation(name, latitude, longitude){
  WEATHER_LOCATION_STATE.latitude = Number.isFinite(Number(latitude)) ? Number(latitude) : null;
  WEATHER_LOCATION_STATE.longitude = Number.isFinite(Number(longitude)) ? Number(longitude) : null;
  WEATHER_LOCATION_STATE.location_name = String(name || '').trim();
  const cityInput = document.getElementById('setWeatherCity');
  if (cityInput) cityInput.value = WEATHER_LOCATION_STATE.location_name;
}

function weatherLocationSummary(name, lat, lon){
  const label = String(name || '').trim() || 'Selected location';
  const sLat = Number.isFinite(Number(lat)) ? Number(lat).toFixed(4) : '--';
  const sLon = Number.isFinite(Number(lon)) ? Number(lon).toFixed(4) : '--';
  return `${label} (${sLat}, ${sLon})`;
}

async function geocodeWeatherCity(cityQuery){
  const q = String(cityQuery || '').trim();
  if (!q) return null;
  let rawLang = 'en';
  try {
    const api = (typeof window !== 'undefined' && window && window.RelayTVI18n)
      || (typeof globalThis !== 'undefined' && globalThis.RelayTVI18n)
      || null;
    if (api && typeof api.getUiLocale === 'function') {
      rawLang = api.getUiLocale();
    } else if (typeof document !== 'undefined' && document && document.documentElement && document.documentElement.lang) {
      rawLang = document.documentElement.lang;
    }
  } catch (_e) {}
  const cleanedLang = String(rawLang || 'en').trim().toLowerCase();
  let subtag = (!cleanedLang || cleanedLang === 'auto' || cleanedLang === 'x-pseudo')
    ? 'en'
    : (cleanedLang.split(/[-_]/)[0] || 'en');
  if (subtag === 'iw') subtag = 'he';
  else if (subtag === 'in') subtag = 'id';
  else if (subtag === 'ji') subtag = 'yi';
  const geoLang = /^[a-z]{2,3}$/.test(subtag) ? subtag : 'en';

  const lookup = async (lang) => {
    const url = `https://geocoding-api.open-meteo.com/v1/search?name=${encodeURIComponent(q)}&count=1&language=${encodeURIComponent(lang)}&format=json`;
    const hasAbort = typeof AbortController === 'function' && typeof setTimeout === 'function' && typeof clearTimeout === 'function';
    const controller = hasAbort ? new AbortController() : null;
    const timer = controller ? setTimeout(() => { try { controller.abort(); } catch (_e) {} }, 8000) : 0;
    try {
      const opts = controller ? {cache:'no-store', signal: controller.signal} : {cache:'no-store'};
      const r = await fetch(url, opts);
      if (!r || !r.ok) return {ok: false, first: null};
      const j = await r.json();
      const first = (j && Array.isArray(j.results) && j.results.length) ? j.results[0] : null;
      return {ok: true, first};
    } catch (_e) {
      return {ok: false, first: null};
    } finally {
      if (timer) clearTimeout(timer);
    }
  };

  let attempt = await lookup(geoLang);
  if (!attempt.ok) return null;
  let first = attempt.first;
  if (!first && geoLang !== 'en') {
    attempt = await lookup('en');
    if (!attempt.ok) return null;
    first = attempt.first;
  }
  if (!first) return null;
  const parts = [first.name, first.admin1, first.country].filter(Boolean);
  return {
    latitude: Number(first.latitude),
    longitude: Number(first.longitude),
    location_name: parts.join(', ') || q,
  };
}

async function geocodeWeatherCandidates(cityQuery, maxCount){
  const q = String(cityQuery || '').trim();
  if (!q) return [];
  const limit = Math.max(1, Math.min(8, Number(maxCount) || 5));
  let rawLang = 'en';
  try {
    const api = (typeof window !== 'undefined' && window && window.RelayTVI18n)
      || (typeof globalThis !== 'undefined' && globalThis.RelayTVI18n)
      || null;
    if (api && typeof api.getUiLocale === 'function') rawLang = api.getUiLocale();
    else if (typeof document !== 'undefined' && document && document.documentElement && document.documentElement.lang) rawLang = document.documentElement.lang;
  } catch (_e) {}
  const cleanedLang = String(rawLang || 'en').trim().toLowerCase();
  let subtag = (!cleanedLang || cleanedLang === 'auto' || cleanedLang === 'x-pseudo')
    ? 'en'
    : (cleanedLang.split(/[-_]/)[0] || 'en');
  if (subtag === 'iw') subtag = 'he';
  else if (subtag === 'in') subtag = 'id';
  else if (subtag === 'ji') subtag = 'yi';
  const geoLang = /^[a-z]{2,3}$/.test(subtag) ? subtag : 'en';

  const lookup = async (lang) => {
    const url = `https://geocoding-api.open-meteo.com/v1/search?name=${encodeURIComponent(q)}&count=${limit}&language=${encodeURIComponent(lang)}&format=json`;
    const hasAbort = typeof AbortController === 'function' && typeof setTimeout === 'function' && typeof clearTimeout === 'function';
    const controller = hasAbort ? new AbortController() : null;
    const timer = controller ? setTimeout(() => { try { controller.abort(); } catch (_e) {} }, 8000) : 0;
    try {
      const opts = controller ? {cache:'no-store', signal: controller.signal} : {cache:'no-store'};
      const r = await fetch(url, opts);
      if (!r || !r.ok) return {ok: false, list: []};
      const j = await r.json();
      const list = (j && Array.isArray(j.results)) ? j.results : [];
      return {ok: true, list};
    } catch (_e) {
      return {ok: false, list: []};
    } finally {
      if (timer) clearTimeout(timer);
    }
  };

  let attempt = await lookup(geoLang);
  if (!attempt.ok) return [];
  let list = attempt.list;
  if (!list.length && geoLang !== 'en') {
    attempt = await lookup('en');
    if (!attempt.ok) return [];
    list = attempt.list;
  }
  const seen = new Set();
  const out = [];
  for (const item of list) {
    if (!item) continue;
    const lat = Number(item.latitude);
    const lon = Number(item.longitude);
    if (!Number.isFinite(lat) || !Number.isFinite(lon)) continue;
    const key = `${lat.toFixed(2)},${lon.toFixed(2)}`;
    if (seen.has(key)) continue;
    seen.add(key);
    const parts = [item.name, item.admin1, item.country].filter(Boolean);
    out.push({latitude: lat, longitude: lon, location_name: parts.join(', ') || q});
  }
  return out;
}

function defaultJellyfinServerUrl(){
  try {
    const host = (window.location.hostname || '').trim();
    if (host && host !== 'localhost' && host !== '127.0.0.1') return `http://${host}:8096`;
  } catch (_e) {}
  return 'http://127.0.0.1:8096';
}

function syncSeerrRequestModeUi(){
  const tt = (typeof _t === 'function') ? _t : (_k, _v, f) => (typeof f === 'string' ? f : String(_k));
  const mode = String(document.getElementById('setSeerrRequestMode')?.value || 'disabled');
  const hint = document.getElementById('setSeerrRequestModeHint');
  const keyState = document.getElementById('setSeerrApiKeyState');
  const userRow = document.getElementById('setSeerrRequestUserRow');
  if (userRow) userRow.classList.toggle('hidden', mode !== 'shared_admin');
  if (keyState) {
    const configured = keyState.getAttribute('data-configured') === '1';
    keyState.textContent = mode === 'caller_session'
      ? (configured
        ? tt('settings.seerr_key_unused_caller_retained', null, 'API key is not used in caller-specific mode; the stored key is retained.')
        : tt('settings.seerr_key_unused_caller', null, 'API key is not used in caller-specific mode.'))
      : (configured
        ? tt('settings.api_key_stored', null, 'API key is stored.')
        : tt('settings.no_api_key_stored', null, 'No API key stored.'));
  }
  if (!hint) return;
  if (mode === 'shared_admin') {
    hint.textContent = tt('settings.seerr_mode_shared_admin_hint', null, "Uses Seerr's administrator API identity and may auto-approve regardless of the attributed user's normal policy.");
  } else if (mode === 'caller_session') {
    hint.textContent = tt('settings.seerr_mode_caller_hint', null, 'Each browser must connect through Jellyfin Quick Connect; Seerr applies that caller’s permissions, quotas, and approval policy.');
  } else {
    hint.textContent = tt('settings.seerr_mode_disabled_hint', null, 'Browsing remains available, but RelayTV will not create Seerr requests.');
  }
}

function syncJellyfinAuthModeUi(){
  const tt = (typeof _t === 'function') ? _t : (_k, _v, f) => (typeof f === 'string' ? f : String(_k));
  const shared = !!document.getElementById('setJfSharedCastEnabled')?.checked;
  const hint = document.getElementById('setJfAuthModeHint');
  if (hint) {
    hint.textContent = shared
      ? tt('settings.jf_auth_shared_hint', null, 'Requires a server API key. Client login remains active for browsing. Leave login empty for a cast-only setup.')
      : tt('settings.jf_auth_login_hint', null, 'Casting uses the client login’s session and server permissions. Any stored API key is retained but inactive.');
  }
  const attrSel = document.getElementById('setJfCastWatchAttribution');
  const attrRow = document.getElementById('setJfCastWatchAttributionRow');
  document.getElementById('setJfKeyOptions')?.classList.toggle('hidden', !shared);
  const pending = document.getElementById('setJfCastPending');
  if (pending) pending.classList.toggle('hidden', !__settingsBaseline || shared === __settingsBaseline.setJfSharedCastEnabled);
  if (attrSel) attrSel.disabled = !shared;
  if (attrRow && attrRow.classList) attrRow.classList.toggle('isDisabled', !shared);
}

function jellyfinCredentialsError({enabled, server, shared, apiKey, clearApiKey, apiKeyConfigured, user, password, clearPassword, passwordConfigured}){
  const tt = (typeof _t === 'function') ? _t : (_k, _v, f) => (typeof f === 'string' ? f : String(_k));
  if (!enabled) return '';
  if (!server) return tt('settings.server_url_required', null, 'Server URL is required.');
  const hasApiKey = !clearApiKey && (!!apiKey || apiKeyConfigured);
  const hasPassword = !clearPassword && (!!password || passwordConfigured);
  if (shared && !hasApiKey) return tt('settings.jf_shared_key_required', null, 'A server API key is required for the shared cast target.');
  if ((!shared || user || hasPassword) && !(user && hasPassword)) {
    return tt('settings.jf_login_credentials_required', null, 'A username and password are required for client login. For casting only, clear the username and stored password, and enable the shared cast target.');
  }
  return '';
}

let __plexLinkFlowId = '';

function _settingsErrorMessage(body, status){
  const tt = (typeof _t === 'function') ? _t : (_k, _v, f) => (typeof f === 'string' ? f : String(_k));
  const detail = body && body.detail;
  if (detail && typeof detail === 'object' && detail.message) return String(detail.message);
  if (typeof detail === 'string' && detail) return detail;
  const base = tt('settings.save_failed', null, 'Failed to save settings');
  return status ? `${base} (HTTP ${status}).` : `${base}.`;
}

function _plexErrorMessage(body, status){
  const tt = (typeof _t === 'function') ? _t : (_k, _v, f) => (typeof f === 'string' ? f : String(_k));
  const detail = body && body.detail;
  if (detail && typeof detail === 'object' && detail.message) return String(detail.message);
  if (typeof detail === 'string' && detail) return detail;
  const st = status || 'error';
  return tt('browse.plex.settings_request_failed', {status: st}, `Plex request failed (HTTP ${st}).`);
}

function _renderPlexSettings(cur, plexStatus, plexServers){
  const tt = (typeof _t === 'function') ? _t : (_k, _v, f) => (typeof f === 'string' ? f : String(_k));
  const status = plexStatus && typeof plexStatus === 'object' ? plexStatus : {};
  const linked = !!status.linked;
  const selected = status.server && typeof status.server === 'object' ? status.server : null;
  const servers = plexServers && Array.isArray(plexServers.servers) ? plexServers.servers : [];
  const enabled = Object.prototype.hasOwnProperty.call(status, 'enabled')
    ? !!status.enabled
    : !!cur.plex_enabled;
  const enabledInput = document.getElementById('setPlexEnabled');
  if (enabledInput) enabledInput.checked = enabled;
  const playbackMode = document.getElementById('setPlexPlaybackMode');
  if (playbackMode) playbackMode.value = ['direct', 'transcode'].includes(cur.plex_playback_mode) ? cur.plex_playback_mode : 'auto';
  const maxBitrate = document.getElementById('setPlexMaxBitrate');
  if (maxBitrate) maxBitrate.value = ['4000', '8000', '12000', '20000'].includes(String(cur.plex_max_bitrate)) ? String(cur.plex_max_bitrate) : '0';

  const badge = document.getElementById('setPlexStatus');
  if (badge) {
    const reachable = !!(status.last_server_test && status.last_server_test.reachable);
    badge.textContent = !enabled
      ? tt('common.disabled', null, 'Disabled')
      : linked
        ? (selected
          ? (reachable
            ? tt('header.connected', null, 'Connected')
            : tt('browse.plex.status_configured', null, 'Configured'))
          : tt('browse.plex.status_choose_server', null, 'Choose Server'))
        : tt('browse.plex.status_link_account', null, 'Link Account');
    badge.classList.remove('up', 'down', 'warn', 'unknown');
    badge.classList.add(!enabled ? 'unknown' : (linked && selected ? (reachable ? 'up' : 'warn') : 'warn'));
  }

  const accountStatus = document.getElementById('setPlexAccountStatus');
  if (accountStatus) {
    const account = status.account || {};
    const label = account.friendly_name || account.username || tt('browse.plex.linked_account_fallback', null, 'linked account');
    const unresolved = !!status.server_token_unresolved;
    accountStatus.textContent = linked
      ? (unresolved
        ? tt('browse.plex.linked_token_unresolved', {account: label}, `Linked as ${label}, but this server's credential could not be resolved. Browsing works; playback will fail. Reselect the server, or unlink and link again.`)
        : tt('browse.plex.linked_as', {account: label}, `Linked as ${label}.`))
      : (__plexLinkFlowId
        ? tt('browse.plex.waiting_authorization', null, 'Waiting for Plex authorization.')
        : tt('settings.no_account_linked', null, 'No account linked.'));
    accountStatus.classList.toggle('err', linked && unresolved);
  }
  const linkBtn = document.getElementById('setPlexLinkBtn');
  const linkUrl = document.getElementById('setPlexLinkUrl');
  const pollBtn = document.getElementById('setPlexPollBtn');
  const cancelBtn = document.getElementById('setPlexCancelBtn');
  const unlinkBtn = document.getElementById('setPlexUnlinkBtn');
  if (linkBtn) linkBtn.classList.toggle('hidden', linked || !!__plexLinkFlowId);
  if (linkUrl) linkUrl.classList.toggle('hidden', linked || !__plexLinkFlowId || !linkUrl.getAttribute('href') || linkUrl.getAttribute('href') === '#');
  if (pollBtn) pollBtn.classList.toggle('hidden', linked || !__plexLinkFlowId);
  if (cancelBtn) cancelBtn.classList.toggle('hidden', linked || !__plexLinkFlowId);
  if (unlinkBtn) unlinkBtn.classList.toggle('hidden', !linked);

  const serverSelect = document.getElementById('setPlexServer');
  if (serverSelect) {
    serverSelect.replaceChildren();
    const placeholder = document.createElement('option');
    placeholder.value = '';
    placeholder.textContent = linked
      ? (servers.length
        ? tt('browse.plex.choose_plex_server', null, 'Choose a Plex server')
        : tt('browse.plex.no_direct_server_found', null, 'No direct server connection found'))
      : tt('settings.link_an_account_to_load', null, 'Link an account to load servers');
    serverSelect.appendChild(placeholder);
    const localTag = tt('browse.plex.server_local', null, 'local');
    const ownedTag = tt('browse.plex.server_owned', null, 'owned');
    for (const server of servers) {
      const option = document.createElement('option');
      option.value = String(server.machine_id || '');
      const local = Array.isArray(server.connections) && server.connections.some(connection => connection && connection.local);
      const tags = [server.name || 'Plex Media Server'];
      if (local) tags.push(localTag);
      if (server.owned) tags.push(ownedTag);
      option.textContent = tags.join(' · ');
      serverSelect.appendChild(option);
    }
    const selectedMachineId = String((selected && selected.machine_id) || cur.plex_server_machine_id || '');
    serverSelect.value = selectedMachineId;
    serverSelect.setAttribute('data-selected-machine-id', selectedMachineId);
  }
  const testBtn = document.getElementById('setPlexTestBtn');
  if (testBtn) testBtn.disabled = !selected;
  const diag = document.getElementById('setPlexDiag');
  if (diag) {
    const transport = selected ? [
      selected.local ? tt('browse.plex.server_local', null, 'local') : tt('browse.plex.server_remote', null, 'remote'),
      selected.secure ? tt('browse.plex.server_secure', null, 'secure') : 'HTTP',
    ].join(', ') : '';
    const test = status.last_server_test || {};
    diag.textContent = selected
      ? `${selected.name || 'Plex Media Server'} · ${transport}${test.version ? ` · PMS ${test.version}` : ''}`
      : (linked
        ? tt('browse.plex.choose_server_finish_setup', null, 'Choose a library server to finish setup.')
        : tt('browse.plex.link_account_discover_servers', null, 'Link a Plex account to discover its servers.'));
  }
}

let __browseServersCache = [];
let __activeSettingsTab = 'remote';
var __settingsDirty = false;
var __settingsBaseline = null;
let __settingsSearchActive = false;
let __settingsDiscardArmed = false;
let __plexAutoPollTimer = null;
let __plexPollInFlight = false;
let __cecAdapterAvailable = false;

const __SETTINGS_PERSISTED_CONTROLS = [
  {id: 'setDeviceName', kind: 'value'},
  {id: 'setAudioDev', kind: 'value'},
  {id: 'setQuality', kind: 'value'},
  {id: 'setAudioLang', kind: 'value'},
  {id: 'setAudioLangCustom', kind: 'value'},
  {id: 'setSubs', kind: 'value'},
  {id: 'setSubsCustom', kind: 'value'},
  {id: 'setDeviceLocale', kind: 'value'},
  {id: 'setClockFormat', kind: 'value'},
  {id: 'setIdleDashboardEnabled', kind: 'checked'},
  {id: 'setIdleNotificationsEnabled', kind: 'checked'},
  {id: 'setIdleQrEnabled', kind: 'checked'},
  {id: 'setIdleQrSize', kind: 'value'},
  {id: 'setWeatherDays', kind: 'value'},
  {id: 'setWeatherCity', kind: 'value'},
  {id: 'setCecEnabled', kind: 'checked'},
  {id: 'setTvTakeoverEnabled', kind: 'checked'},
  {id: 'setTvTakeoverMode', kind: 'value'},
  {id: 'setTvPauseOnInputChange', kind: 'checked'},
  {id: 'setTvAutoResumeOnReturn', kind: 'checked'},
  {id: 'setTvPollInterval', kind: 'value'},
  {id: 'setTvIdleStandby', kind: 'value'},
  {id: 'setTvRemoteEnabled', kind: 'checked'},
  {id: 'setTvRemotePlay', kind: 'value'},
  {id: 'setTvRemotePause', kind: 'value'},
  {id: 'setTvRemotePlayPause', kind: 'value'},
  {id: 'setTvRemoteStop', kind: 'value'},
  {id: 'setTvRemoteRewind', kind: 'value'},
  {id: 'setTvRemoteFastForward', kind: 'value'},
  {id: 'setJfEnabled', kind: 'checked'},
  {id: 'setJfServerUrl', kind: 'value'},
  {id: 'setJfUsername', kind: 'value'},
  {id: 'setJfPassword', kind: 'value'},
  {id: 'setJfClearPassword', kind: 'checked'},
  {id: 'setJfUserId', kind: 'value'},
  {id: 'setJfSharedCastEnabled', kind: 'checked'},
  {id: 'setJfApiKey', kind: 'value'},
  {id: 'setJfClearApiKey', kind: 'checked'},
  {id: 'setJfCastWatchAttribution', kind: 'value'},
  {id: 'setJfAudioLang', kind: 'value'},
  {id: 'setJfSubLang', kind: 'value'},
  {id: 'setJfPlaybackMode', kind: 'value'},
  {id: 'setPlexEnabled', kind: 'checked'},
  {id: 'setPlexServer', kind: 'value'},
  {id: 'setPlexPlaybackMode', kind: 'value'},
  {id: 'setPlexMaxBitrate', kind: 'value'},
  {id: 'setSeerrEnabled', kind: 'checked'},
  {id: 'setSeerrServerUrl', kind: 'value'},
  {id: 'setSeerrApiKey', kind: 'value'},
  {id: 'setSeerrClearApiKey', kind: 'checked'},
  {id: 'setSeerrRequestMode', kind: 'value'},
  {id: 'setSeerrRequestUser', kind: 'value'},
  {id: 'setYtdlpAutoUpdate', kind: 'checked'},
  {id: 'setYtUseInvidious', kind: 'checked'},
  {id: 'setYtInvidiousBase', kind: 'value'},
  {id: 'setIptvEnabled', kind: 'checked'},
  {id: 'setUploadMaxSize', kind: 'value'},
  {id: 'setUploadRetentionHours', kind: 'value'},
];

const __SETTINGS_STREAM_RESTART_IDS = new Set([
  'setQuality',
  'setYtUseInvidious',
  'setYtInvidiousBase',
  'setJfEnabled',
  'setJfServerUrl',
  'setJfPlaybackMode',
  'setPlexEnabled',
  'setPlexServer',
  'setPlexPlaybackMode',
  'setPlexMaxBitrate',
]);

function _isLocalOnlySettingsTarget(el){
  if (!el) return true;
  const id = String(el.id || '');
  if (
    id === 'setUiLocale'
    || id === 'settingsSearchInput'
    || id === 'setApiTokenInput'
    || id === 'setYtCookiesFile'
    || id === 'setJfAudioLangPreset'
    || id === 'setJfSubLangPreset'
    || id.startsWith('setBrowseForm')
  ) {
    return true;
  }
  if (typeof el.getAttribute === 'function' && el.getAttribute('data-settings-local') === '1') {
    return true;
  }
  return false;
}

function _snapshotSettingsControls(){
  const snap = {};
  for (const spec of __SETTINGS_PERSISTED_CONTROLS) {
    const el = document.getElementById(spec.id);
    if (!el) continue;
    snap[spec.id] = spec.kind === 'checked' ? !!el.checked : String(el.value ?? '');
  }
  if (typeof document.querySelectorAll === 'function') {
    const idleEls = document.querySelectorAll('#setIdlePanels [data-idle-enable], #setIdlePanels [data-idle-layout]');
    if (idleEls && typeof idleEls.forEach === 'function') {
      idleEls.forEach((el) => {
        const enKey = typeof el.getAttribute === 'function' ? el.getAttribute('data-idle-enable') : null;
        const layKey = typeof el.getAttribute === 'function' ? el.getAttribute('data-idle-layout') : null;
        if (enKey) snap[`idle_enable:${enKey}`] = !!el.checked;
        else if (layKey) snap[`idle_layout:${layKey}`] = String(el.value ?? '');
      });
    }
  }
  return snap;
}

function _applySettingsControlValues(entries){
  if (!entries || typeof entries !== 'object') return;
  for (const spec of __SETTINGS_PERSISTED_CONTROLS) {
    if (!Object.prototype.hasOwnProperty.call(entries, spec.id)) continue;
    const el = document.getElementById(spec.id);
    if (!el) continue;
    if (spec.kind === 'checked') el.checked = !!entries[spec.id];
    else el.value = String(entries[spec.id] ?? '');
  }
  if (typeof document.querySelector === 'function') {
    Object.keys(entries).forEach((k) => {
      if (k.startsWith('idle_enable:')) {
        const panelKey = k.slice('idle_enable:'.length);
        const el = document.querySelector(`[data-idle-enable="${panelKey}"]`);
        if (el) el.checked = !!entries[k];
      } else if (k.startsWith('idle_layout:')) {
        const panelKey = k.slice('idle_layout:'.length);
        const el = document.querySelector(`[data-idle-layout="${panelKey}"]`);
        if (el) el.value = String(entries[k] ?? '');
      }
    });
  }
}

function _getSettingsDirtyKeys(){
  if (!__settingsBaseline) return [];
  const cur = _snapshotSettingsControls();
  const dirty = [];
  for (const key of Object.keys(cur)) {
    if (Object.prototype.hasOwnProperty.call(__settingsBaseline, key) && cur[key] !== __settingsBaseline[key]) {
      dirty.push(key);
    }
  }
  return dirty;
}

function _renderSettingsDirtyStatus(customText, customCls){
  document.getElementById('settingsFooter')?.classList.toggle('hidden', !__settingsDirty);
  const el = document.getElementById('settingsDirtyStatus');
  if (!el) return;
  const tt = (typeof _t === 'function') ? _t : (_k, _v, f) => (typeof f === 'string' ? f : String(_k));
  if (el.classList && typeof el.classList.remove === 'function') {
    el.classList.remove('isDirty', 'isSaved');
  }
  if (typeof customText === 'string' && customText) {
    if (customCls && el.classList && typeof el.classList.add === 'function') el.classList.add(customCls);
    el.textContent = customText;
    return;
  }
  if (!__settingsDirty) {
    el.textContent = '';
    return;
  }
  const count = __settingsBaseline ? Math.max(1, _getSettingsDirtyKeys().length) : 1;
  if (el.classList && typeof el.classList.add === 'function') el.classList.add('isDirty');
  el.textContent = tt(
    'settings.unsaved_changes',
    {count},
    count === 1 ? '1 unsaved change' : `${count} unsaved changes`,
  );
}

function _disarmSettingsDiscardGuard(){
  __settingsDiscardArmed = false;
  document.getElementById('settingsFooter')?.classList.remove('confirmDiscard');
  const cancel = document.getElementById('settingsCancelBtn');
  if (cancel && cancel.classList.contains('danger')) {
    cancel.classList.remove('danger');
    cancel.textContent = _t('common.cancel', null, 'Cancel');
  }
}

function _showDiscardPrompt(){
  __settingsDiscardArmed = true;
  const cancel = document.getElementById('settingsCancelBtn');
  document.getElementById('settingsFooter')?.classList.add('confirmDiscard');
  cancel.classList.add('danger');
  cancel.textContent = _t('settings.discard_changes_confirm', null, 'Discard changes?');
  document.getElementById('settingsKeepBtn')?.focus();
}

function _recomputeSettingsDirty(){
  if (!__settingsBaseline) return __settingsDirty;
  const dirtyKeys = _getSettingsDirtyKeys();
  __settingsDirty = dirtyKeys.length > 0;
  if (__settingsDiscardArmed) _disarmSettingsDiscardGuard();
  _renderSettingsDirtyStatus();
  return __settingsDirty;
}

function _hasStreamRestartChanges(plexMachineId){
  const serverSelect = document.getElementById('setPlexServer');
  const selectedMachineId = String(serverSelect?.getAttribute?.('data-selected-machine-id') || '').trim();
  if (plexMachineId && plexMachineId !== selectedMachineId) return true;
  if (!__settingsBaseline) return false;
  return _getSettingsDirtyKeys().some((k) => __SETTINGS_STREAM_RESTART_IDS.has(k));
}

function _clearSettingsErrorBanner(){
  const banner = document.getElementById('settingsErrorBanner');
  const text = document.getElementById('settingsErrorText');
  if (text) text.textContent = '';
  if (banner && banner.classList) banner.classList.add('hidden');
}

function _focusSettingsField(controlId){
  if (!controlId) return;
  const el = document.getElementById(controlId);
  if (!el) return;
  if (typeof __settingsSearchActive !== 'undefined' && __settingsSearchActive && typeof _clearSettingsSearch === 'function') {
    _clearSettingsSearch();
  }
  let group = (typeof el.closest === 'function') ? el.closest('.settingsGroup') : null;
  if (!group && typeof document.querySelectorAll === 'function') {
    document.querySelectorAll('.settingsGroup').forEach((g) => {
      if (!group && typeof g.contains === 'function' && g.contains(el)) group = g;
    });
  }
  if (group) {
    for (let parent = el.parentElement; parent && parent !== group; parent = parent.parentElement) {
      if (parent.tagName === 'DETAILS') parent.open = true;
    }
    document.getElementById('settingsBackdrop')?.classList.add('editingSettings');
    const cat = String(group.getAttribute?.('data-settings-cat') || '');
    if (cat && __activeSettingsTab !== cat) {
      _selectSettingsTab(cat);
    }
    group.open = true;
    if (typeof group.setAttribute === 'function') group.setAttribute('open', '');
  }
  if (el.classList && typeof el.classList.add === 'function') {
    el.classList.add('inputError');
    if (typeof el.addEventListener === 'function' && !el.__errClearBound) {
      el.__errClearBound = true;
      const clearErr = () => el.classList.remove('inputError');
      el.addEventListener('input', clearErr);
      el.addEventListener('change', clearErr);
    }
  }
  if (typeof el.scrollIntoView === 'function') {
    try { el.scrollIntoView({behavior: 'smooth', block: 'center'}); } catch (_e) {}
  }
  if (typeof el.focus === 'function') {
    try { el.focus(); } catch (_e) {}
  }
}

function _showSettingsError(message, focusId){
  const banner = document.getElementById('settingsErrorBanner');
  const text = document.getElementById('settingsErrorText');
  if (text) text.textContent = String(message || '');
  if (banner && banner.classList) banner.classList.remove('hidden');
  document.getElementById('settingsRetryBtn')?.classList.add('hidden');
  document.getElementById('settingsErrorDismissBtn')?.classList.remove('hidden');
  if (focusId) _focusSettingsField(focusId);
}

// Keep the form (including file inputs and unsaved secrets) in the DOM while
// a child sheet owns focus and one additional browser history entry.
let settingsChild = null;
function suspendSettings(trigger){
  const bd = document.getElementById('settingsBackdrop');
  if (!bd || bd.classList.contains('hidden')) return;
  settingsChild = trigger;
  // Retire reads started before the playlist manager changed the sources.
  if (trigger?.id === 'setIptvManageSourcesBtn') ++__settingsLoadSeq;
  bd.classList.add('hidden');
  if (typeof _syncTvTraffic === 'function') _syncTvTraffic();
}

function _renderIptvSummary(enabled, body){
  const iptvBadge = document.getElementById('setIptvStatus');
  if (iptvBadge) {
    iptvBadge.textContent = enabled ? _t('common.enabled', null, 'Enabled') : _t('common.disabled', null, 'Disabled');
    iptvBadge.classList.remove('up', 'down', 'warn', 'unknown');
    iptvBadge.classList.add(enabled ? 'up' : 'unknown');
  }
  const summary = document.getElementById('setIptvSummary');
  if (!summary) return;
  if (!enabled) {
    summary.textContent = '';
  } else if (!Array.isArray(body?.items)) {
    summary.textContent = _t('common.unavailable', null, 'Unavailable');
  } else if (!body.items.length) {
    summary.textContent = _t('settings.iptv_sources_empty', null, 'No playlists configured yet.');
  } else {
    const active = body.items.filter(s => s && s.enabled !== false);
    const sources = active.length;
    const channels = active.reduce((sum, s) => sum + Number(s.channel_count || 0), 0);
    summary.textContent = _t('settings.iptv_sources_summary', {sources, channels}, `${sources} playlist(s) · ${channels} channels`);
  }
}

async function _refreshIptvSummary(){
  const load = __settingsLoadSeq;
  let body = null;
  try {
    const res = await fetch('/iptv/sources', {cache:'no-store'});
    if (res.ok) body = await res.json();
  } catch (_e) {}
  if (load === __settingsLoadSeq) _renderIptvSummary(true, body);
}

function resumeSettings(trigger){
  if (!settingsChild || settingsChild !== trigger) return false;
  settingsChild = null;
  document.getElementById('settingsBackdrop').classList.remove('hidden');
  // The playlist manager may have enabled IPTV and edited sources. Preserve
  // the rest of the suspended form, including local drafts and file inputs.
  if (trigger.id === 'setIptvManageSourcesBtn' && __settingsBaseline?.setIptvEnabled) {
    _refreshIptvSummary();
  }
  if (typeof _syncTvTraffic === 'function') _syncTvTraffic();
  trigger.focus({preventScroll:true});
  return true;
}

function _settingsHome(){
  const bd = document.getElementById('settingsBackdrop');
  bd.classList.remove('editingSettings', 'findingSettings');
  if (typeof _syncTvTraffic === 'function') _syncTvTraffic();
  const active = document.querySelector?.('.settingsTabBtn.active');
  active?.focus({preventScroll:true});
  active?.scrollIntoView({block:'nearest'});
}

function _settingsBack(){
  const bd = document.getElementById('settingsBackdrop');
  if (bd.classList.contains('findingSettings') || __settingsSearchActive) {
    _clearSettingsSearch();
    bd.classList.remove('findingSettings');
    document.getElementById('settingsFindBtn')?.focus();
    return true;
  }
  if (bd.classList.contains('editingSettings') && window.matchMedia('(max-width: 760px)').matches) {
    _settingsHome();
    return true;
  }
  return false;
}

function _selectSettingsTab(tabName){
  __activeSettingsTab = tabName;
  const panel = document.getElementById('settingsTabPanel');
  if (typeof document.querySelectorAll !== 'function') return;
  document.querySelectorAll('.settingsTabBtn').forEach((btn) => {
    const active = btn.getAttribute('data-settings-tab') === tabName;
    btn.classList.toggle('active', active);
    btn.setAttribute('aria-current', String(active));
    if (active) panel?.setAttribute('aria-labelledby', btn.id);
  });
  document.querySelectorAll('.settingsGroup[data-settings-cat]').forEach((group) => {
    group.classList.toggle('hidden', group.getAttribute('data-settings-cat') !== tabName);
  });
  if (panel) panel.scrollTop = 0;
  if (typeof _syncTvTraffic === 'function') _syncTvTraffic();
}

function _openSettingsEditor(tabName){
  const bd = document.getElementById('settingsBackdrop');
  if (__settingsSearchActive) _clearSettingsSearch();
  bd.classList.remove('findingSettings');
  bd.classList.add('editingSettings');
  _selectSettingsTab(tabName);
  document.getElementById('settingsTabPanel')?.focus({preventScroll:true});
}

function _revealSettingsTarget(el, group){
  _openSettingsEditor(group.getAttribute('data-settings-cat'));
  group.open = true;
  for (let parent = el.parentElement; parent && parent !== group; parent = parent.parentElement) {
    if (parent.tagName === 'DETAILS') parent.open = true;
  }
  // Disabled integrations still have searchable preferences. Land on the
  // enabling switch without turning anything on as a side effect of search.
  if (el.disabled || el.matches(':disabled') || !el.getClientRects().length) {
    const prerequisite = el.closest('#setIdleQrSection.hidden, #setIdleWeatherSection.hidden') ? 'setIdleDashboardEnabled'
      : el.closest('#setIdleQrSection') ? 'setIdleQrEnabled'
      : el.closest('#setJfKeyOptions') ? 'setJfSharedCastEnabled'
      : el.closest('#setYtInvidiousRow') ? 'setYtUseInvidious' : '';
    const toggle = document.getElementById(prerequisite);
    el = toggle?.getClientRects().length ? toggle :
      Array.from(group.querySelectorAll('input:not(:disabled), select:not(:disabled)'))
        .find(control => control.getClientRects().length) || group.querySelector('summary');
  }
  el?.focus({preventScroll:true});
  el?.scrollIntoView({block:'center'});
}

function _applySettingsSearchFilter(rawQuery){
  const tokens = String(rawQuery || '').trim().toLowerCase().split(/\s+/).filter(Boolean);
  const results = document.getElementById('settingsResults');
  if (!results) return;
  __settingsSearchActive = tokens.length > 0;
  document.getElementById('settingsSearchClearBtn').classList.toggle('hidden', !__settingsSearchActive);
  document.getElementById('settingsBackdrop').classList.toggle('hasSettingsResults', __settingsSearchActive);
  results.classList.toggle('hidden', !__settingsSearchActive);
  if (typeof _syncTvTraffic === 'function') _syncTvTraffic();
  results.replaceChildren();
  if (!__settingsSearchActive) return;
  const matches = text => tokens.every(t => text.toLowerCase().includes(t));
  document.querySelectorAll('.settingsGroup[data-settings-cat]').forEach(group => {
    const summary = group.querySelector('summary');
    const title = (summary.querySelector('.summaryTitle') || summary).textContent.trim();
    const add = (label, target) => {
      const button = document.createElement('button');
      button.type = 'button';
      button.className = 'settingsResult';
      button.textContent = label;
      button.onclick = () => _revealSettingsTarget(target, group);
      results.appendChild(button);
    };
    const titleMatch = matches(title);
    if (titleMatch) add(title, summary);
    for (const label of group.querySelectorAll('.fieldLbl, .toggleTitle, .settingsEditor > summary, button.btn')) {
      if (label.closest('.browseServerRow, #setBrowseServerForm, #setApiTokenWrap.hidden')) continue;
      const text = (label.querySelector(':scope > span[id]') || label).textContent.trim();
      if (!text || !(matches(text) || (!titleMatch && matches(title + ' ' + text)))) continue;
      const target = label.matches('button,summary') ? label :
        label.control || label.closest('.toggleRow, .fieldRow')?.querySelector('input, select, button');
      if (target) add(title + ' › ' + text, target);
    }
  });
  if (!results.children.length) results.textContent = document.getElementById('settingsSearchEmpty').textContent;
  results.scrollTop = 0;
}

function _clearSettingsSearch(){
  const inp = document.getElementById('settingsSearchInput');
  if (inp) inp.value = '';
  _applySettingsSearchFilter('');
}

function _syncJfLangPresetFromInput(presetId, inputId, presets){
  const presetEl = document.getElementById(presetId);
  const inputEl = document.getElementById(inputId);
  if (!presetEl || !inputEl) return;
  const val = String(inputEl.value || '').trim().toLowerCase();
  if (presets.has(val)) {
    presetEl.value = val;
    if (inputEl.classList) inputEl.classList.add('hidden');
  } else {
    presetEl.value = 'custom';
    if (inputEl.classList) inputEl.classList.remove('hidden');
  }
}

function _syncSettingsProgressiveDisclosure(){
  for (const [preset, base] of [['setJfAudioLangPreset','setAudioLang'], ['setJfSubLangPreset','setSubs']]) {
    const choice = document.getElementById(base);
    const inherit = document.getElementById(preset)?.options?.[0];
    if (!inherit || !choice) continue;
    const value = choice.value === 'custom' ? document.getElementById(base + 'Custom')?.value.trim() : choice.selectedOptions?.[0]?.textContent;
    const label = _t('settings.inherit_playback_default', null, 'Inherit Playback default');
    inherit.textContent = value ? label + ' · ' + value : label;
  }

  const jfEnabled = document.getElementById('setJfEnabled');
  const jfBody = document.getElementById('setJfConfigBody');
  if (jfBody && jfEnabled && jfBody.classList) {
    jfBody.classList.toggle('hidden', !jfEnabled.checked);
  }
  const plexEnabled = document.getElementById('setPlexEnabled');
  const plexBody = document.getElementById('setPlexConfigBody');
  if (plexBody && plexEnabled && plexBody.classList) {
    plexBody.classList.toggle('hidden', !plexEnabled.checked && !__plexLinkFlowId);
  }
  const seerrEnabled = document.getElementById('setSeerrEnabled');
  const seerrBody = document.getElementById('setSeerrConfigBody');
  if (seerrBody && seerrEnabled && seerrBody.classList) {
    seerrBody.classList.toggle('hidden', !seerrEnabled.checked);
  }
  const ytUseInv = document.getElementById('setYtUseInvidious');
  const ytInvRow = document.getElementById('setYtInvidiousRow');
  const ytInvBase = document.getElementById('setYtInvidiousBase');
  if (ytUseInv) {
    const invOn = !!ytUseInv.checked;
    if (ytInvRow && ytInvRow.classList) ytInvRow.classList.toggle('isDisabled', !invOn);
    if (ytInvBase) ytInvBase.disabled = !invOn;
  }
  const cecEnabled = document.getElementById('setCecEnabled');
  const cecChildren = document.getElementById('setCecChildOptions');
  if (cecEnabled) {
    cecEnabled.disabled = !__cecAdapterAvailable;
    const childActive = __cecAdapterAvailable && !!cecEnabled.checked;
    if (cecChildren && cecChildren.classList) cecChildren.classList.toggle('isDisabled', !childActive);
    const takeoverMode = document.getElementById('setTvTakeoverMode');
    if (takeoverMode) takeoverMode.disabled = !childActive || !document.getElementById('setTvTakeoverEnabled')?.checked;
    ['setTvTakeoverEnabled', 'setTvPauseOnInputChange', 'setTvAutoResumeOnReturn', 'setTvPollInterval', 'setTvIdleStandby', 'setTvRemoteEnabled'].forEach((id) => {
      const el = document.getElementById(id);
      if (el) el.disabled = !childActive;
    });
    const remoteOn = childActive && !!document.getElementById('setTvRemoteEnabled')?.checked;
    Object.values(_TV_REMOTE_SELECTS).forEach((id) => {
      const el = document.getElementById(id);
      if (el) el.disabled = !remoteOn;
    });
    document.getElementById('setTvRemoteMap')?.classList.toggle('hidden', !remoteOn);
    // Commands follow the saved setting. An unsaved toggle has not reached the server.
    const commandsOn = __cecAdapterAvailable && SETTINGS_TV_CONTROL_BASELINE?.cec_enabled === '1';
    const actions = document.getElementById('setCecActions');
    if (actions) {
      actions.disabled = !commandsOn;
      actions.classList.toggle('hidden', !__cecAdapterAvailable);
    }
    const actionsHint = document.getElementById('setCecActionsHint');
    if (actionsHint) actionsHint.textContent = commandsOn
      ? _t('settings.cec_controls_hint', null, 'Buttons act on the TV right away. There is nothing to save.')
      : _t('settings.cec_controls_off', null, 'Turn on HDMI-CEC and save to use these buttons.');
  }
  const idleDash = document.getElementById('setIdleDashboardEnabled');
  const dashOn = idleDash ? !!idleDash.checked : true;
  const qrSec = document.getElementById('setIdleQrSection');
  const qrEnabled = document.getElementById('setIdleQrEnabled');
  const qrSize = document.getElementById('setIdleQrSize');
  if (qrSec && qrSec.classList) qrSec.classList.toggle('hidden', !dashOn);
  if (qrEnabled) qrEnabled.disabled = !dashOn;
  if (qrSize) qrSize.disabled = !dashOn || (qrEnabled ? !qrEnabled.checked : false);

  const weatherSec = document.getElementById('setIdleWeatherSection');
  if (weatherSec && weatherSec.classList) weatherSec.classList.toggle('hidden', !dashOn);
  const weatherToggle = (typeof document.querySelector === 'function')
    ? document.querySelector('[data-idle-enable="weather"]')
    : null;
  if (weatherToggle) weatherToggle.disabled = !dashOn;
  const weatherOn = dashOn && (weatherToggle ? !!weatherToggle.checked : true);
  const weatherLayout = (typeof document.querySelector === 'function')
    ? document.querySelector('[data-idle-layout="weather"]')
    : null;
  if (weatherLayout) weatherLayout.disabled = !weatherOn;
  ['setWeatherDays', 'setWeatherCity', 'setWeatherFindBtn'].forEach((id) => {
    const el = document.getElementById(id);
    if (el) el.disabled = !weatherOn;
  });

  const iptvEnabled = document.getElementById('setIptvEnabled');
  const iptvManageBtn = document.getElementById('setIptvManageSourcesBtn');
  if (iptvEnabled && iptvManageBtn) iptvManageBtn.disabled = !iptvEnabled.checked;

  if (typeof syncJellyfinAuthModeUi === 'function') syncJellyfinAuthModeUi();
  if (typeof syncSeerrRequestModeUi === 'function') syncSeerrRequestModeUi();
}

const _HW_CODECS = [
  ['h264', 'H.264'],
  ['hevc', 'HEVC'],
  ['hevc10', 'HEVC 10-bit'],
  ['vp9', 'VP9'],
  ['av1', 'AV1'],
];
const _HW_BACKEND_NAMES = {vaapi: 'VA-API', nvdec: 'NVDEC', drm: 'DRM', cuda: 'CUDA', qsv: 'QSV', vulkan: 'Vulkan', v4l2m2m: 'V4L2'};

function _fmtHwBackend(raw){
  const s = String(raw ?? '').trim();
  return s ? (_HW_BACKEND_NAMES[s.toLowerCase()] || s) : '';
}

function _inferLegacyHwBackend(caps, vp){
  if (vp?.pi_hevc_verified === true) return 'drm';
  const prof = String(vp?.decode_profile || caps?.decode_profile || '').trim().toLowerCase();
  if (prof === 'software') return '';
  const accels = Array.isArray(vp?.hwaccels) ? vp.hwaccels.map((x) => String(x || '').toLowerCase()) : [];
  const v4l2 = Array.isArray(vp?.v4l2_decoders) ? vp.v4l2_decoders.map((x) => String(x || '').toLowerCase()) : [];
  if (prof.includes('vaapi') || accels.includes('vaapi')) return 'vaapi';
  if (/nvidia|cuda|nvdec/.test(prof) || accels.includes('nvdec') || accels.includes('cuda')) return 'nvdec';
  if (prof.includes('qsv') || accels.includes('qsv')) return 'qsv';
  if (prof.includes('vulkan') || accels.includes('vulkan')) return 'vulkan';
  if (accels.includes('drm') || v4l2.includes('rpi-hevc-dec')) return 'drm';
  if (accels.includes('v4l2m2m') || v4l2.length) return 'v4l2m2m';
  return '';
}

function _buildHardwareDiagModel(runtimeCaps, dev){
  const _tt = (typeof _t === 'function') ? _t : (_k, _v, f) => (typeof f === 'string' ? f : String(_k));
  const connectors = Array.isArray(dev?.drm_connectors) ? dev.drm_connectors : [];
  const activeConn = connectors.find((c) => c && (c.status === 'connected' || c.connected)) || connectors[0] || null;
  const connLabel = activeConn ? String(activeConn.name || activeConn.connector || '') : '';
  const modeStr = String(runtimeCaps.visual_runtime_mode || runtimeCaps.player_backend || 'auto');
  const capHeight = runtimeCaps.display_cap_height ? `${runtimeCaps.display_cap_height}p` : _tt('common.auto', null, 'Auto');
  const vp = (runtimeCaps.video_profile && typeof runtimeCaps.video_profile === 'object' && !Array.isArray(runtimeCaps.video_profile)) ? runtimeCaps.video_profile : null;
  const decodeProfName = String(runtimeCaps.decode_profile || vp?.decode_profile || 'auto');
  const decodeProf = [decodeProfName, String(runtimeCaps.gpu_vendor || vp?.gpu_vendor || '')].filter(Boolean).join(' · ');
  const hw = (vp?.hardware_decode && typeof vp.hardware_decode === 'object' && !Array.isArray(vp.hardware_decode)) ? vp.hardware_decode : null;

  const mkChips = (map) => {
    if (!map || typeof map !== 'object' || Array.isArray(map)) return null;
    if (!_HW_CODECS.some(([k]) => typeof map[k] === 'boolean')) return null;
    return _HW_CODECS.map(([codec, label]) => {
      const v = map[codec];
      if (v === true) return {codec, label, state: 'supported', symbol: '✓', ariaLabel: _tt('settings.diag_codec_supported', {codec: label}, `${label}: hardware decode verified`)};
      if (v === false) return {codec, label, state: 'unsupported', symbol: '×', ariaLabel: _tt('settings.diag_codec_unsupported', {codec: label}, `${label}: hardware decode unsupported`)};
      return {codec, label, state: 'untested', symbol: '–', ariaLabel: _tt('settings.diag_codec_untested', {codec: label}, `${label}: not verified`)};
    });
  };

  const statusMeta = {
    verified: [_tt('settings.diag_hw_status_verified', null, 'Verified'), 'ok'],
    partial: [_tt('settings.diag_hw_status_partial', null, 'Partial'), 'warn'],
    failed: [_tt('settings.diag_hw_status_failed', null, 'Failed'), 'err'],
    disabled: [_tt('settings.diag_hw_status_manual', null, 'Manual'), 'muted'],
    unavailable: [_tt('common.unavailable', null, 'Unavailable'), 'muted'],
    pending: [_tt('settings.diag_hw_status_pending', null, 'Pending'), 'muted'],
  };

  let hwValue = '', hwTone = 'muted', hwState = 'unverified', codecsChips = null, codecsText = '', codecsTone = 'muted';
  if (hw) {
    const backend = _fmtHwBackend(hw.backend);
    const st = String(hw.status ?? '').trim().toLowerCase();
    const [stLabel, stTone] = statusMeta[st] || ['', ''];
    hwState = st || 'unknown';
    hwTone = stTone;
    hwValue = [backend, stLabel || (!backend ? _tt('common.unknown', null, 'Unknown') : '')].filter(Boolean).join(' · ');
    if (st === 'disabled') {
      codecsText = _tt('settings.diag_codecs_manual', null, 'Manual configuration');
    } else if ((codecsChips = mkChips(hw.codecs))) {
      codecsText = codecsChips.map((c) => `${c.symbol} ${c.label}`).join(', ');
    } else if (st === 'pending') {
      codecsText = _tt('settings.diag_codecs_pending', null, 'Verification pending…');
    } else if (st === 'unavailable') {
      codecsText = _tt('settings.diag_codecs_unverified', null, 'Codec probe unavailable');
    } else if (st === 'failed') {
      codecsText = _tt('settings.diag_codecs_failed', null, 'Probe failed');
      codecsTone = 'err';
    } else {
      codecsText = _tt('settings.diag_codecs_none_reported', null, 'Not reported');
    }
  } else if (vp?.pi_hevc_verified === true) {
    hwState = 'partial';
    hwTone = 'warn';
    hwValue = `${_fmtHwBackend('drm')} · ${statusMeta.partial[0]}`;
    codecsChips = mkChips({hevc: true, hevc10: true});
    codecsText = codecsChips.map((c) => `${c.symbol} ${c.label}`).join(', ');
  } else if (decodeProfName.trim().toLowerCase() === 'software') {
    hwState = 'unavailable';
    hwValue = statusMeta.unavailable[0];
    codecsText = _tt('settings.diag_codecs_unverified', null, 'Codec probe unavailable');
  } else {
    hwValue = [_fmtHwBackend(_inferLegacyHwBackend(runtimeCaps, vp)), _tt('settings.diag_hw_status_unverified', null, 'Not verified')].filter(Boolean).join(' · ');
    const av1Flag = typeof runtimeCaps.av1_hwdec === 'boolean' ? runtimeCaps.av1_hwdec : (typeof vp?.av1_hwdec === 'boolean' ? vp.av1_hwdec : null);
    codecsText = av1Flag !== null
      ? _tt('settings.diag_codecs_legacy_av1', {value: av1Flag ? _tt('settings.diag_yes', null, 'Yes') : _tt('settings.diag_no', null, 'No')}, `Not verified · AV1 hwdec: ${av1Flag ? 'Yes' : 'No'}`)
      : _tt('settings.diag_codecs_unverified', null, 'Codec probe unavailable');
  }

  const rawDec = String(runtimeCaps.hwdec_current ?? '').trim();
  const decLow = rawDec.toLowerCase();
  const engine = String(runtimeCaps.player_runtime_engine || '').trim().toLowerCase();
  const externalMpv = engine === 'qt_external_mpv' || engine === 'mpv_process';
  const qtIdle = !externalMpv
    && runtimeCaps.native_qt_mpv_runtime_playback_active === false
    && runtimeCaps.native_qt_mpv_runtime_stream_loaded === false
    && runtimeCaps.native_qt_mpv_runtime_playback_started !== true;
  const isSwToken = ['no', 'none', 'off', 'false', 'software', 'sw'].includes(decLow);
  let decState = 'hardware', decTone = 'ok', decText = '';
  if (!decLow || decLow === 'idle' || (isSwToken && qtIdle)) {
    decState = 'idle'; decTone = 'muted'; decText = _tt('settings.diag_decoder_idle', null, 'Idle');
  } else if (isSwToken) {
    decState = 'software'; decTone = 'warn'; decText = _tt('settings.diag_decoder_software', null, 'Software');
  } else {
    const lbl = _fmtHwBackend(rawDec);
    decText = _tt('settings.diag_decoder_hardware', {decoder: lbl}, `Hardware (${lbl})`);
  }

  const rows = [
    {label: _tt('settings.diag_display_runtime', null, 'Display runtime'), value: connLabel ? `${modeStr} (${connLabel})` : modeStr},
    {label: _tt('settings.diag_display_cap', null, 'Display cap'), value: capHeight},
    {label: _tt('settings.diag_decode_profile', null, 'Decode profile'), value: decodeProf},
    {label: _tt('settings.diag_hardware_decode', null, 'Hardware decode'), value: hwValue, tone: hwTone, attrs: {'data-diag-field': 'hardware-decode', 'data-hw-status': hwState}},
    codecsChips
      ? {label: _tt('settings.diag_verified_codecs', null, 'Verified codecs'), chips: codecsChips, attrs: {'data-diag-field': 'verified-codecs', 'data-hw-status': hw ? hwState : 'pi-legacy'}}
      : {label: _tt('settings.diag_verified_codecs', null, 'Verified codecs'), value: codecsText, tone: codecsTone, attrs: {'data-diag-field': 'verified-codecs', 'data-hw-status': hwState}},
    {label: _tt('settings.diag_active_decoder', null, 'Active decoder'), value: decText, tone: decTone, attrs: {'data-diag-field': 'active-decoder', 'data-decoder-state': decState}},
  ];
  const fallbackText = `Mode: ${modeStr}${connLabel ? ` (${connLabel})` : ''} · Cap: ${capHeight} · Decode: ${decodeProf} · Hardware: ${hwValue} · Codecs: ${codecsText} · Active: ${decText}`;
  return {rows, fallbackText};
}

function _renderDiagRows(hostEl, rows, fallbackText){
  if (!hostEl) return;
  if (!Array.isArray(rows) || !rows.length || typeof hostEl.replaceChildren !== 'function' || typeof document.createElement !== 'function') {
    hostEl.textContent = String(fallbackText || '');
    return;
  }
  hostEl.replaceChildren();
  rows.forEach((item) => {
    if (!item) return;
    const row = document.createElement('div');
    row.className = 'settingsDiagRow';
    if (item.attrs && typeof row.setAttribute === 'function') {
      Object.entries(item.attrs).forEach(([k, v]) => { if (v !== undefined && v !== null && v !== '') row.setAttribute(k, String(v)); });
    }
    const k = document.createElement('span');
    k.className = 'settingsDiagKey';
    k.textContent = String(item.label || '');
    const v = document.createElement('span');
    v.className = item.tone ? `settingsDiagVal is-${item.tone}` : 'settingsDiagVal';
    if (Array.isArray(item.chips) && item.chips.length) {
      const list = document.createElement('span');
      list.className = 'settingsDiagChipList';
      item.chips.forEach((c) => {
        if (!c) return;
        const chip = document.createElement('span');
        chip.className = `settingsDiagChip ${c.state === 'supported' ? 'is-ok' : (c.state === 'unsupported' ? 'is-no' : 'is-unknown')}`;
        if (typeof chip.setAttribute === 'function') {
          chip.setAttribute('dir', 'ltr');
          if (c.codec) chip.setAttribute('data-codec', String(c.codec));
          if (c.state) chip.setAttribute('data-state', String(c.state));
          if (c.ariaLabel) {
            chip.setAttribute('aria-label', String(c.ariaLabel));
            chip.setAttribute('title', String(c.ariaLabel));
          }
        }
        chip.textContent = `${c.symbol || ''} ${c.label || ''}`.trim();
        list.appendChild(chip);
      });
      v.appendChild(list);
    } else {
      v.textContent = String(item.value ?? '');
    }
    row.appendChild(k);
    row.appendChild(v);
    hostEl.appendChild(row);
  });
}

// --- HDMI-CEC controls -------------------------------------------------------
// Commands act on the TV at once. They stay out of the settings form, so they
// never mark it dirty and never wait for Save.
const _TV_REMOTE_SELECTS = {
  play: 'setTvRemotePlay',
  pause: 'setTvRemotePause',
  play_pause: 'setTvRemotePlayPause',
  stop: 'setTvRemoteStop',
  rewind: 'setTvRemoteRewind',
  fast_forward: 'setTvRemoteFastForward',
};
const _TV_REMOTE_DEFAULTS = {play: 'play', pause: 'pause', play_pause: 'toggle', stop: 'stop', rewind: 'seek_back', fast_forward: 'seek_forward'};
const _TV_REMOTE_ACTIONS = ['play', 'pause', 'toggle', 'stop', 'seek_back', 'seek_forward', 'none'];
const _TV_POLL_SECONDS = ['0', '10', '30', '60', '120', '300'];
const _TV_IDLE_MINUTES = ['0', '5', '10', '15', '30', '60', '120', '240'];
const _TV_TRAFFIC_POLL_MS = 2000;
const _TV_TRAFFIC_RETRY_MS = 5000;
const _TV_TRAFFIC_MAX_ROWS = 200;
let __lastTvStatus = null;
let __tvStatusSeq = 0;
let __tvStatusTimers = [];
let __tvPanelTimer = null;
let __tvCommandInFlight = false;
let __tvTrafficRun = null;

function _fmtDuration(seconds, unitDisplay){
  const sec = Math.max(0, Math.round(Number(seconds) || 0));
  const [value, unit] = sec < 60 ? [sec, 'second'] : (sec < 7200 && sec !== 3600 ? [Math.round(sec / 60), 'minute'] : [Math.round(sec / 360) / 10, 'hour']);
  const opts = {style: 'unit', unit, unitDisplay: unitDisplay || 'short'};
  const api = (typeof window !== 'undefined' && window && window.RelayTVI18n) || null;
  if (api && typeof api.formatNumber === 'function') return api.formatNumber(value, opts);
  return new Intl.NumberFormat('en', opts).format(value);
}

function _tvActionLabel(action){
  switch (action) {
    case 'play': return _t('settings.cec_act_resume', null, 'Resume');
    case 'pause': return _t('remote.pause', null, 'Pause');
    case 'toggle': return _t('remote.play_pause', null, 'Play/Pause');
    case 'stop': return _t('remote.stop', null, 'Stop');
    case 'seek_back': return _t('settings.cec_act_back', null, 'Back 10 s');
    case 'seek_forward': return _t('settings.cec_act_forward', null, 'Forward 10 s');
    default: return _t('settings.cec_act_none', null, 'Do nothing');
  }
}

function _tvDurationLabel(value, secondsPerUnit){
  return value === '0' ? _t('common.off', null, 'Off') : _fmtDuration(Number(value) * secondsPerUnit, 'long');
}

function _fillTvSelect(id, values, current, labelOf){
  const el = document.getElementById(id);
  if (!el) return;
  el.replaceChildren(...values.map((value) => {
    const option = document.createElement('option');
    option.value = value;
    option.textContent = labelOf(value);
    return option;
  }));
  el.value = current;
}

function _fillTvControlSelects(cur){
  const duration = (id, presets, raw, unit) => {
    // The API accepts any value in range. Keep one we have no preset for.
    const current = String(Number(raw) || 0);
    const values = [...new Set([...presets, current])].sort((a, b) => a - b);
    _fillTvSelect(id, values, current, (value) => _tvDurationLabel(value, unit));
  };
  duration('setTvPollInterval', _TV_POLL_SECONDS, cur.tv_poll_interval_sec, 1);
  duration('setTvIdleStandby', _TV_IDLE_MINUTES, cur.tv_idle_standby_min, 60);
  for (const [button, id] of Object.entries(_TV_REMOTE_SELECTS)) {
    const saved = cur.tv_remote_mapping?.[button];
    _fillTvSelect(id, _TV_REMOTE_ACTIONS, _TV_REMOTE_ACTIONS.includes(saved) ? saved : _TV_REMOTE_DEFAULTS[button], _tvActionLabel);
  }
}

// Relabel in place, so an unsaved choice survives a language change.
function _relabelTvControls(){
  if (!__settingsBaseline) return;
  const relabel = (id, labelOf) => Array.from(document.getElementById(id)?.options || []).forEach((option) => {
    option.textContent = labelOf(option.value);
  });
  relabel('setTvPollInterval', (value) => _tvDurationLabel(value, 1));
  relabel('setTvIdleStandby', (value) => _tvDurationLabel(value, 60));
  Object.values(_TV_REMOTE_SELECTS).forEach((id) => relabel(id, _tvActionLabel));
  _renderCecStatus(__lastTvStatus);
  _syncSettingsProgressiveDisclosure();
}

function _readTvControlExtras(){
  const read = (id) => document.getElementById(id)?.value;
  const poll = read('setTvPollInterval');
  const idle = read('setTvIdleStandby');
  const remote = document.getElementById('setTvRemoteEnabled');
  const mapping = {};
  for (const [button, id] of Object.entries(_TV_REMOTE_SELECTS)) mapping[button] = read(id);
  return {
    tv_poll_interval_sec: poll === undefined ? undefined : Number(poll),
    tv_idle_standby_min: idle === undefined ? undefined : Number(idle),
    tv_remote_enabled: remote ? (remote.checked ? '1' : '0') : undefined,
    tv_remote_mapping: Object.values(mapping).includes(undefined) ? undefined : mapping,
  };
}

function _dottedCecAddress(address){
  return String(address || '').split('').join('.');
}

function _renderCecLive(tvStatus){
  const own = String(tvStatus.cec_controller?.phys_addr || '').toLowerCase();
  const source = String(tvStatus.active_source_phys_addr || '').toLowerCase();
  const reported = (label, fresh, age) => {
    if (fresh === true) return label + ' · ' + _t('settings.cec_confirmed', null, 'confirmed');
    return Number.isFinite(age) ? label + ' · ' + _t('settings.cec_reported_ago', {age: _fmtDuration(age)}, `reported ${_fmtDuration(age)} ago`) : _t('common.unknown', null, 'Unknown');
  };
  const power = {
    on: _t('settings.cec_state_on', null, 'On'),
    standby: _t('settings.cec_standby', null, 'Standby'),
    in_transition_standby_to_on: _t('settings.cec_state_turning_on', null, 'Turning on'),
    in_transition_on_to_standby: _t('settings.cec_state_turning_off', null, 'Turning off'),
  }[tvStatus.tv_power_state];
  let input = source ? (/^[1-9a-f]000$/.test(source) ? 'HDMI ' + parseInt(source[0], 16) : _dottedCecAddress(source)) : '';
  if (input && source === own) input += ' (' + _t('settings.cec_this_device', null, 'this device') + ')';
  const unknown = _t('common.unknown', null, 'Unknown');
  const rows = [
    {label: _t('settings.cec_power_row', null, 'TV power'), value: power ? reported(power, tvStatus.tv_power_fresh, tvStatus.tv_power_age_sec) : unknown, tone: tvStatus.tv_power_fresh === true ? '' : 'muted'},
    {label: _t('settings.cec_input_row', null, 'TV input'), value: input ? reported(input, tvStatus.active_source_fresh, tvStatus.active_source_age_sec) : unknown, tone: tvStatus.active_source_fresh === true ? '' : 'muted'},
  ];
  if (Number.isFinite(tvStatus.tv_idle_remaining_sec)) {
    rows.push({label: _t('settings.cec_idle_left', null, 'Standby in'), value: _fmtDuration(tvStatus.tv_idle_remaining_sec)});
  }
  _renderDiagRows(document.getElementById('setCecLive'), rows, '');
  document.querySelectorAll?.('[data-tv-input]').forEach((button) => {
    const current = tvStatus.active_source_fresh === true && source[0] === button.getAttribute('data-tv-input')[0];
    if (current) button.setAttribute('aria-current', 'true');
    else button.removeAttribute('aria-current');
  });
}

function _renderCecStatus(tvStatus){
  __lastTvStatus = tvStatus;
  __tvStatusSeq += 1;
  const cecStatus = document.getElementById('setCecStatus');
  const cecAvailabilityHint = document.getElementById('setCecAvailabilityHint');
  const controller = tvStatus?.cec_controller;
  const availability = controller?.availability || {};
  const details = document.getElementById('setCecDetails');
  if (details) details.hidden = !controller;
  if (controller) {
    const observed = (value, age) => Number.isFinite(age) ? value + ' · ' + Math.floor(age) + ' s' : '—';
    const address = [controller.logical_addr, controller.phys_addr].filter(Boolean).join(' / ');
    const rows = [
      {label: _t('settings.cec_adapter', null, 'Adapter'), value: availability.selected_adapter || availability.devices?.join(', ') || '—'},
      {label: _t('settings.cec_addresses', null, 'Logical / physical address'), value: address || '—'},
      {label: _t('settings.cec_power', null, 'Last TV power report'), value: observed(tvStatus.tv_power_state, tvStatus.tv_power_age_sec)},
      {label: _t('settings.cec_input', null, 'Last active input'), value: observed(tvStatus.active_source_phys_addr, tvStatus.active_source_age_sec)},
      {label: _t('settings.cec_decision', null, 'Last decision'), value: controller.last_decision || '—'},
      {label: _t('settings.cec_attempt', null, 'Last wake attempt'), value: controller.last_wake_tx || '—'},
    ];
    if (controller.last_error) rows.push({label: 'cec-client', value: controller.last_error});
    _renderDiagRows(document.getElementById('setCecDiag'), rows, '');
    _renderCecLive(tvStatus);
  }
  const cecAvailable = availability.available === true;
  __cecAdapterAvailable = cecAvailable;
  const cecKnown = !!tvStatus && typeof tvStatus.cec_controller === 'object';
  if (cecStatus) {
    cecStatus.classList.remove('up', 'down', 'warn', 'unknown');
    cecStatus.classList.add(cecAvailable ? 'up' : (cecKnown ? 'down' : 'unknown'));
    cecStatus.textContent = cecAvailable ? _t('settings.cec_available', null, 'Available') : (cecKnown ? _t('common.unavailable', null, 'Unavailable') : _t('common.unknown', null, 'Unknown'));
  }
  if (cecAvailabilityHint) {
    const devices = Array.isArray(availability.devices) ? availability.devices : [];
    const adapters = Array.isArray(availability.adapters_reported) ? availability.adapters_reported : [];
    if (cecAvailable) {
      cecAvailabilityHint.textContent = devices.length ? _t('settings.cec_adapter_visible', {devices: devices.join(', ')}, `Adapter visible: ${devices.join(', ')}`) : _t('settings.cec_adapter_visible_generic', null, 'CEC adapter is visible to RelayTV.');
    } else if (cecKnown) {
      const reason = availability.last_error ? ' ' + _t('settings.cec_last_error', {error: availability.last_error}, `Last error: ${availability.last_error}`) : '';
      cecAvailabilityHint.textContent = devices.length || adapters.length
        ? _t('settings.cec_detected_unusable', null, 'CEC adapter is detected but not usable by the running container.') + reason
        : _t('settings.cec_none_visible', null, 'No CEC adapter is visible to the running container. Enable CEC passthrough during install and recreate the container.') + reason;
    } else {
      cecAvailabilityHint.textContent = _t('settings.cec_status_unavailable', null, 'CEC status is unavailable.');
    }
  }
}

async function _refreshTvStatus(){
  if (document.visibilityState === 'hidden') return;
  const seq = ++__tvStatusSeq;
  try {
    const response = await _fetchWithTimeout('/tv/status', {cache: 'no-store'}, 8000);
    const status = response.ok ? await response.json() : null;
    // A settings load or a later refresh already drew something newer.
    if (!status || seq !== __tvStatusSeq || document.getElementById('settingsBackdrop')?.classList.contains('hidden')) return;
    _renderCecStatus(status);
    _syncSettingsProgressiveDisclosure();
  } catch (_e) {}
}

function _followTvStatus(delays){
  __tvStatusTimers.forEach((timer) => clearTimeout(timer));
  __tvStatusTimers = delays.map((ms) => setTimeout(_refreshTvStatus, ms));
}

function _setTvCommandStatus(message, kind){
  const el = document.getElementById('setCecCommandStatus');
  if (!el) return;
  el.classList.remove('ok', 'err');
  if (kind) el.classList.add(kind);
  el.textContent = message;
}

function _tvCommandError(status, body){
  if (status === 401 || status === 403) return _t('errors.not_authorized', null, 'Not authorized — check API token');
  // Show reason codes only. Other server text could carry details we should not repeat.
  const detail = body && typeof body.detail === 'string' ? body.detail : '';
  const reason = /^[a-z0-9_-]{1,64}$/.test(detail) ? detail : `HTTP ${status}`;
  if (reason === 'cec_shortcut_unavailable') return _t('remote.tv_shortcut_unavailable', null, 'TV or playback changed. Check the current status and try again.');
  if (reason === 'cec_disabled' || reason === 'cec_monitor_disabled') return _t('settings.cec_err_off', null, 'HDMI-CEC control is off.');
  if (reason === 'cec_invalid_physical_address') return _t('settings.cec_address_invalid', null, 'Enter an address such as 2100 or 2.1.0.0.');
  if (/^cec_(controller|adapter|source_address|write)_/.test(reason)) {
    return _t('settings.cec_err_not_ready', {reason}, `HDMI-CEC is not ready (${reason}). Check the diagnostics, then try again.`);
  }
  return _t('settings.cec_err_failed', {reason}, `The command was not sent (${reason}).`);
}

async function _sendTvCommand(action, label, physicalAddress, options){
  // One at a time, never queued or retried: a volume step sent twice is a bug.
  if (__tvCommandInFlight) return false;
  // The remote supplies its own confirmation and feedback. Settings uses the
  // existing confirmation and must not update a hidden remote panel.
  const feedback = options?.feedback || _setTvCommandStatus;
  if (!options && action === 'standby' && !window.confirm(_t('settings.cec_standby_confirm', null, 'Put the TV in standby?'))) return false;
  __tvCommandInFlight = true;
  const panel = options ? null : document.getElementById('setCecActions');
  try {
    panel?.setAttribute('aria-busy', 'true');
    feedback(_t('settings.cec_sending', null, 'Sending…'));
    const body = action === 'select_input' ? {action, physical_address: physicalAddress} : {action};
    if (options?.shortcut) body.shortcut = true;
    const response = await _fetchWithTimeout('/tv/command', {
      method: 'POST',
      // A power decision may be obsolete by the time the token is entered.
      retryAfterAuth: action !== 'standby' && action !== 'wake',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify(body),
    }, 8000);
    const reply = await response.json().catch(() => null);
    if (response.status === 401 && (action === 'standby' || action === 'wake')) {
      feedback(_t('remote.tv_auth_retry', null, 'Power command not sent. Check your API token and TV status, then try again.'), 'err');
      return false;
    }
    if (!response.ok || reply?.ok !== true) {
      feedback(_tvCommandError(response.status, reply), 'err');
      return false;
    }
    feedback(_t('settings.cec_sent', {action: label}, `Sent: ${label}`), 'ok');
    // The reply only confirms the send. Read back what the TV reports.
    if (!options && !['volume_up', 'volume_down', 'mute'].includes(action)) {
      if (action !== 'refresh') window.RelayTVRemote?.refresh();
      _followTvStatus([1500, 6000]);
    }
    return true;
  } catch (_e) {
    feedback(_t('settings.cec_err_no_reply', null, 'No reply from RelayTV. The command may still have reached the TV.'), 'err');
    return false;
  } finally {
    __tvCommandInFlight = false;
    panel?.setAttribute('aria-busy', 'false');
  }
}

function _sendCustomTvInput(){
  const input = document.getElementById('setCecAddress');
  const raw = String(input?.value || '').trim().toLowerCase();
  const address = /^[0-9a-f](\.[0-9a-f]){3}$/.test(raw) ? raw.replace(/\./g, '') : raw;
  const valid = address.length === 4 && address !== 'ffff' && /^[1-9a-f]+0*$/.test(address);
  input?.setAttribute('aria-invalid', String(!valid));
  if (!valid) {
    _setTvCommandStatus(_t('settings.cec_address_invalid', null, 'Enter an address such as 2100 or 2.1.0.0.'), 'err');
    input?.focus();
    return Promise.resolve(false);
  }
  return _sendTvCommand('select_input', _dottedCecAddress(address), address);
}

function _tvSectionVisible(id){
  const viewer = document.getElementById(id);
  if (!viewer || document.visibilityState === 'hidden') return false;
  for (let el = viewer; el; el = el.parentElement) {
    if ((el.tagName === 'DETAILS' && !el.open) || el.hidden || el.classList?.contains('hidden')) return false;
  }
  // Covers panes hidden by a media query, such as the settings list on phones.
  return typeof viewer.checkVisibility !== 'function' || viewer.checkVisibility();
}

function _syncTvPanelTimer(){
  // Keep the countdown and source highlight current using cached observations.
  // Only POST /tv/command can request a new report from the TV.
  if (!_tvSectionVisible('setCecLive')) {
    clearTimeout(__tvPanelTimer);
    __tvPanelTimer = null;
  } else if (__tvPanelTimer === null) {
    const timer = setTimeout(async () => {
      if (_tvSectionVisible('setCecLive')) await _refreshTvStatus();
      if (__tvPanelTimer !== timer) return;
      __tvPanelTimer = null;
      _syncTvPanelTimer();
    }, 10000);
    __tvPanelTimer = timer;
  }
}

function _clearTvTrafficLog(){
  const host = document.getElementById('setCecTrafficLog');
  if (!host) return;
  host.replaceChildren();
  // Otherwise the same frames would count as already drawn next time.
  host.__signature = null;
}

function _stopTvTraffic(){
  const run = __tvTrafficRun;
  __tvTrafficRun = null;
  // The next view must earn its frames with a fresh, authorized read.
  _clearTvTrafficLog();
  if (!run) return;
  clearTimeout(run.timer);
  run.controller.abort();
}

function _syncTvTraffic(){
  _syncTvPanelTimer();
  if (!_tvSectionVisible('setCecTraffic')) {
    _stopTvTraffic();
  } else if (!__tvTrafficRun) {
    __tvTrafficRun = {controller: new AbortController(), timer: 0};
    _setTvTrafficStatus(_t('common.loading', null, 'Loading…'));
    _pollTvTraffic(__tvTrafficRun);
  }
}

function _setTvTrafficStatus(message){
  const el = document.getElementById('setCecTrafficStatus');
  if (el && el.textContent !== message) el.textContent = message;
}

async function _pollTvTraffic(run){
  if (run !== __tvTrafficRun) return;
  if (!_tvSectionVisible('setCecTraffic')) {
    _stopTvTraffic();
    return;
  }
  let delay = _TV_TRAFFIC_POLL_MS;
  const onAuthChallenge = () => {
    if (run !== __tvTrafficRun) return;
    _clearTvTrafficLog();
    _setTvTrafficStatus(_t('errors.not_authorized', null, 'Not authorized — check API token'));
  };
  try {
    // This read needs the API token. The shared fetch client adds it, and
    // reports a refusal before it waits for the user to enter a new one.
    const response = await _fetchWithTimeout('/tv/traffic', {cache: 'no-store', signal: run.controller.signal, onAuthChallenge}, 8000);
    const body = response.ok ? await response.json() : null;
    if (run !== __tvTrafficRun) return;
    if (response.status === 401 || response.status === 403) {
      // Asking again would fail the same way. Reopening the viewer retries.
      onAuthChallenge();
      return;
    }
    if (!body || !Array.isArray(body.frames)) throw new Error('traffic unavailable');
    _renderTvTraffic(body.frames);
  } catch (_e) {
    if (run !== __tvTrafficRun) return;
    _setTvTrafficStatus(_t('settings.cec_traffic_failed', null, 'Traffic is unavailable. Trying again…'));
    delay = _TV_TRAFFIC_RETRY_MS;
  }
  run.timer = setTimeout(() => _pollTvTraffic(run), delay);
}

function _renderTvTraffic(frames){
  const host = document.getElementById('setCecTrafficLog');
  if (!host) return;
  const rows = frames.filter((item) => item && Number.isFinite(item.ts)
    && (item.direction === 'rx' || item.direction === 'tx')
    && /^[0-9a-f]{2}(:[0-9a-f]{2})*$/.test(item.frame)).slice(-_TV_TRAFFIC_MAX_ROWS);
  _setTvTrafficStatus(rows.length ? '' : _t('settings.cec_traffic_empty', null, 'No messages yet.'));
  const signature = JSON.stringify(rows);
  if (host.__signature === signature) return;
  // Replacing the rows would drop a selection the user is about to copy.
  const selection = window.getSelection?.();
  if (selection && !selection.isCollapsed && host.contains(selection.anchorNode)) return;
  host.__signature = signature;
  const top = host.scrollTop;
  const following = host.scrollHeight - top - host.clientHeight < 24;
  host.replaceChildren(...rows.map((item) => {
    const row = document.createElement('div');
    row.className = 'cecFrame is-' + item.direction;
    const date = new Date(item.ts * 1000);
    const time = [date.getHours(), date.getMinutes(), date.getSeconds()].map((part) => String(part).padStart(2, '0')).join(':');
    [time, item.direction.toUpperCase(), item.frame].forEach((text) => {
      const cell = document.createElement('span');
      cell.textContent = text;
      row.appendChild(cell);
    });
    return row;
  }));
  host.scrollTop = following ? host.scrollHeight : top;
}

function _bindTvControls(){
  if (typeof document.querySelectorAll !== 'function') return;
  document.querySelectorAll('#setCecActions [data-tv-command]').forEach((button) => {
    button.onclick = () => _sendTvCommand(
      button.getAttribute('data-tv-command'),
      button.getAttribute('aria-label') || button.textContent.trim(),
      button.getAttribute('data-tv-input') || undefined,
    );
  });
  const send = document.getElementById('setCecAddressBtn');
  if (send) send.onclick = _sendCustomTvInput;
  const address = document.getElementById('setCecAddress');
  address?.addEventListener('keydown', (event) => {
    if (event.key !== 'Enter' || event.isComposing) return;
    event.preventDefault();
    _sendCustomTvInput();
  });
  address?.addEventListener('input', () => address.removeAttribute('aria-invalid'));
  ['setTvControlGroup', 'setCecDetails', 'setCecTraffic'].forEach((id) => {
    document.getElementById(id)?.addEventListener('toggle', _syncTvTraffic);
  });
  document.addEventListener?.('visibilitychange', _syncTvTraffic);
  window.RelayTVI18n?.onChange?.(_relabelTvControls);
}

function _stopPlexAutoPoll(){
  if (__plexAutoPollTimer) {
    try {
      if (typeof window !== 'undefined' && window && typeof window.clearInterval === 'function') {
        window.clearInterval(__plexAutoPollTimer);
      } else if (typeof clearInterval === 'function') {
        clearInterval(__plexAutoPollTimer);
      }
    } catch (_e) {}
    __plexAutoPollTimer = null;
  }
}

function _startPlexAutoPoll(pollOnceFn){
  _stopPlexAutoPoll();
  if (!__plexLinkFlowId || typeof pollOnceFn !== 'function') return;
  const setInt = (typeof window !== 'undefined' && window && typeof window.setInterval === 'function')
    ? window.setInterval.bind(window)
    : null;
  if (!setInt) return;
  __plexAutoPollTimer = setInt(() => {
    const bd = document.getElementById('settingsBackdrop');
    if (!__plexLinkFlowId || (bd && bd.classList && bd.classList.contains('hidden'))) {
      _stopPlexAutoPoll();
      return;
    }
    if (document.visibilityState !== 'visible') return;
    pollOnceFn({silentWaiting: true}).catch(() => {});
  }, 3000);
}

let __tokenProbeSeq = 0;
async function _refreshApiTokenSettingsUi(){
  const seq = ++__tokenProbeSeq;
  const load = __settingsLoadSeq;
  const wrap = document.getElementById('setApiTokenWrap');
  if (!wrap) return;
  const tt = (typeof _t === 'function') ? _t : (_k, _v, f) => (typeof f === 'string' ? f : String(_k));
  const authApi = (typeof window !== 'undefined' && window && window.RelayTVClientAuth) || null;
  let hasStored = !!(authApi && typeof authApi.hasToken === 'function' && authApi.hasToken());
  let tokenRequired = false;
  let authorized = true;
  if (authApi && typeof authApi.probeStatus === 'function') {
    try {
      const st = await authApi.probeStatus();
      tokenRequired = !!st.tokenRequired;
      authorized = st.authorized !== false;
      hasStored = !!st.hasStored;
    } catch (_e) {}
  }
  if (seq !== __tokenProbeSeq || load !== __settingsLoadSeq) return;
  const show = tokenRequired || hasStored;
  if (wrap.classList) wrap.classList.toggle('hidden', !show);
  const statusEl = document.getElementById('setApiTokenStatus');
  const clearBtn = document.getElementById('setApiTokenClearBtn');
  if (clearBtn && clearBtn.classList) clearBtn.classList.toggle('hidden', !hasStored);
  if (statusEl) {
    statusEl.classList.toggle('err', tokenRequired && !authorized);
    statusEl.textContent = (hasStored && authorized)
      ? tt('settings.api_token_saved_browser', null, 'API token is saved in this browser.')
      : tt('settings.api_token_required_browser', null, 'This RelayTV requires RELAYTV_API_TOKEN for control actions.');
  }
}

function _focusSettingsGroup(groupId){
  const group = document.getElementById(groupId);
  if (!group) return;
  _revealSettingsTarget(group.querySelector('summary'), group);
}

function _setBrowseActionMsg(text, cls){
  const el = document.getElementById('setBrowseActionMsg');
  if (!el) return;
  el.classList.remove('ok', 'err');
  if (cls) el.classList.add(cls);
  el.textContent = String(text || '');
}

function _syncBrowseServerFormFields(){
  const typeEl = document.getElementById('setBrowseFormType');
  const jfFields = document.getElementById('setBrowseFormJfFields');
  const plexFields = document.getElementById('setBrowseFormPlexFields');
  const stype = String((typeEl && typeEl.value) || 'jellyfin').toLowerCase();
  if (jfFields) jfFields.classList.toggle('hidden', stype === 'plex');
  if (plexFields) plexFields.classList.toggle('hidden', stype !== 'plex');
}

function _openBrowseServerForm(server){
  const tt = (typeof _t === 'function') ? _t : (_k, _v, f) => (typeof f === 'string' ? f : String(_k));
  const form = document.getElementById('setBrowseServerForm');
  if (!form) return;
  const s = server && typeof server === 'object' ? server : null;
  const titleEl = document.getElementById('setBrowseFormTitle');
  const idEl = document.getElementById('setBrowseFormId');
  const typeEl = document.getElementById('setBrowseFormType');
  const nameEl = document.getElementById('setBrowseFormName');
  const urlEl = document.getElementById('setBrowseFormUrl');
  const userEl = document.getElementById('setBrowseFormUsername');
  const passEl = document.getElementById('setBrowseFormPassword');
  const keyEl = document.getElementById('setBrowseFormApiKey');
  const uidEl = document.getElementById('setBrowseFormUserId');
  const tokEl = document.getElementById('setBrowseFormToken');
  if (titleEl) {
    const sName = s && s.name ? s.name : tt('browse.jellyfin.server_fallback', null, 'server');
    titleEl.textContent = s
      ? tt('browse.jellyfin.edit_server_named', {name: sName}, `Edit ${sName}`)
      : tt('settings.add_media_server', null, 'Add media server');
  }
  if (idEl) idEl.value = s ? String(s.id || '') : '';
  if (typeEl) typeEl.value = s ? String(s.type || 'jellyfin') : 'jellyfin';
  if (nameEl) nameEl.value = s ? String(s.name || '') : '';
  if (urlEl) urlEl.value = s ? String(s.server_url || '') : '';
  if (userEl) userEl.value = s ? String(s.username || '') : '';
  if (passEl) passEl.value = '';
  if (keyEl) keyEl.value = '';
  if (uidEl) uidEl.value = s ? String(s.user_id || '') : '';
  if (tokEl) tokEl.value = '';
  _syncBrowseServerFormFields();
  form.classList.remove('hidden');
}

function _closeBrowseServerForm(){
  const form = document.getElementById('setBrowseServerForm');
  if (form) form.classList.add('hidden');
}

let __browseServersSeq = 0;
async function _refreshBrowseServersSettings(){
  const seq = ++__browseServersSeq;
  let data = null;
  try {
    const res = await fetch('/browse/servers', {cache:'no-store'});
    if (res.ok) data = await res.json();
  } catch (_e) {}
  if (seq === __browseServersSeq) _renderBrowseServersSettings(data);
}

function _renderBrowseServersSettings(data){
  const tt = (typeof _t === 'function') ? _t : (_k, _v, f) => (typeof f === 'string' ? f : String(_k));
  const servers = data && Array.isArray(data.servers) ? data.servers : [];
  __browseServersCache = servers;
  const connectedCount = servers.filter(s => s && s.enabled && s.connected).length;
  const enabledCount = servers.filter(s => s && s.enabled).length;
  const badge = document.getElementById('setBrowseStatus');
  if (badge) {
    badge.textContent = !data ? tt('common.unavailable', null, 'Unavailable')
      : connectedCount > 0
      ? tt('browse.jellyfin.servers_connected_count', {count: connectedCount}, `${connectedCount} connected`)
      : (enabledCount > 0
        ? tt('browse.jellyfin.servers_configured_count', {count: enabledCount}, `${enabledCount} configured`)
        : tt('browse.jellyfin.servers_none', null, 'None'));
    badge.classList.remove('up', 'down', 'warn', 'unknown');
    badge.classList.add(connectedCount > 0 ? 'up' : (enabledCount > 0 ? 'warn' : 'unknown'));
  }
  const host = document.getElementById('setBrowseServerList');
  if (!host || typeof host.replaceChildren !== 'function' || typeof document.createElement !== 'function') return;
  host.replaceChildren();
  if (!data) return;
  if (!servers.length) {
    const empty = document.createElement('div');
    empty.className = 'hint';
    empty.textContent = tt('browse.jellyfin.no_servers_configured', null, 'No media servers configured yet. Enable a primary server below or click "+ Add server".');
    host.appendChild(empty);
    return;
  }
  servers.forEach(server => {
    const row = document.createElement('div');
    row.className = 'browseServerRow';
    const info = document.createElement('div');
    info.className = 'browseServerInfo';
    const top = document.createElement('div');
    top.className = 'browseServerTop';
    const name = document.createElement('strong');
    name.className = 'browseServerName';
    name.textContent = String(server.name || server.id || tt('browse.jellyfin.server_capitalized', null, 'Server'));
    const typeBadge = document.createElement('span');
    typeBadge.className = 'browseServerBadge type';
    typeBadge.textContent = String(server.type || 'jellyfin').toUpperCase();
    const stateBadge = document.createElement('span');
    const isUp = !!(server.enabled && server.connected);
    stateBadge.className = `browseServerBadge ${!server.enabled ? 'muted' : (isUp ? 'up' : 'down')}`;
    stateBadge.textContent = !server.enabled
      ? tt('common.disabled', null, 'Disabled')
      : (isUp ? tt('header.connected', null, 'Connected') : tt('common.unavailable', null, 'Unavailable'));
    top.appendChild(name);
    top.appendChild(typeBadge);
    top.appendChild(stateBadge);
    const meta = document.createElement('div');
    meta.className = 'browseServerMeta hint';
    const metaParts = [];
    if (server.server_url) metaParts.push(String(server.server_url));
    if (server.username) metaParts.push(tt('browse.jellyfin.server_meta_user', {username: server.username}, `user: ${server.username}`));
    if (server.last_error && !isUp) metaParts.push(tt('browse.jellyfin.server_meta_error', {error: server.last_error}, `error: ${server.last_error}`));
    meta.textContent = metaParts.join(' · ') || tt('browse.jellyfin.configured_via_primary', null, 'Configured via primary integration');
    info.appendChild(top);
    info.appendChild(meta);
    row.appendChild(info);

    const actions = document.createElement('div');
    actions.className = 'browseServerActions';
    const probeBtn = document.createElement('button');
    probeBtn.type = 'button';
    probeBtn.className = 'btn sm';
    probeBtn.textContent = tt('browse.jellyfin.probe_btn', null, 'Probe');
    probeBtn.disabled = !server.enabled;
    probeBtn.onclick = async () => {
      if (!server.enabled) return;
      probeBtn.disabled = true;
      const sName = server.name || tt('browse.jellyfin.server_fallback', null, 'server');
      _setBrowseActionMsg(tt('browse.jellyfin.probing_named', {name: sName}, `Probing ${sName}…`), '');
      try {
        const r = await fetch('/browse/servers/probe', {
          method: 'POST',
          headers: {'Content-Type': 'application/json'},
          body: JSON.stringify({server_id: server.id}),
        });
        const j = await r.json().catch(() => ({}));
        if (!r.ok) throw new Error(j.detail || `HTTP ${r.status}`);
        await _refreshBrowseServersSettings();
        const res = j.result || {};
        if (res.enabled === false) {
          _setBrowseActionMsg(tt('browse.jellyfin.probe_result_disabled', {name: server.name}, `${server.name}: disabled`), '');
        } else {
          const fallbackUnreach = tt('browse.jellyfin.unreachable', null, 'unreachable');
          _setBrowseActionMsg(
            res.connected
              ? tt('browse.jellyfin.probe_result_reachable', {name: server.name}, `${server.name}: reachable`)
              : tt('browse.jellyfin.probe_result_error', {name: server.name, error: res.last_error || fallbackUnreach}, `${server.name}: ${res.last_error || fallbackUnreach}`),
            res.connected ? 'ok' : 'err'
          );
        }
      } catch (err) {
        _setBrowseActionMsg(err && err.message ? err.message : tt('browse.jellyfin.probe_failed', null, 'Probe failed.'), 'err');
      } finally {
        probeBtn.disabled = !server.enabled;
      }
    };
    actions.appendChild(probeBtn);

    if (server.origin === 'primary') {
      const cfgBtn = document.createElement('button');
      cfgBtn.type = 'button';
      cfgBtn.className = 'btn sm';
      cfgBtn.textContent = tt('browse.jellyfin.configure_btn', null, 'Configure');
      cfgBtn.onclick = () => {
        _focusSettingsGroup(server.id === 'plex_primary' ? 'setPlexGroup' : 'setJfGroup');
      };
      actions.appendChild(cfgBtn);
    } else if (server.origin === 'custom') {
      const editBtn = document.createElement('button');
      editBtn.type = 'button';
      editBtn.className = 'btn sm';
      editBtn.textContent = tt('browse.jellyfin.edit_btn', null, 'Edit');
      editBtn.onclick = () => _openBrowseServerForm(server);
      const toggleBtn = document.createElement('button');
      toggleBtn.type = 'button';
      toggleBtn.className = 'btn sm';
      toggleBtn.textContent = server.enabled
        ? tt('browse.jellyfin.disable_btn', null, 'Disable')
        : tt('browse.jellyfin.enable_btn', null, 'Enable');
      toggleBtn.onclick = async () => {
        toggleBtn.disabled = true;
        try {
          await fetch('/browse/servers', {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({
              id: server.id,
              type: server.type,
              name: server.name,
              server_url: server.server_url,
              enabled: !server.enabled,
              username: server.username,
              user_id: server.user_id,
            }),
          });
          await _refreshBrowseServersSettings();
        } finally {
          toggleBtn.disabled = false;
        }
      };
      const delBtn = document.createElement('button');
      delBtn.type = 'button';
      delBtn.className = 'btn sm danger';
      delBtn.textContent = tt('common.remove', null, 'Remove');
      delBtn.onclick = async () => {
        delBtn.disabled = true;
        try {
          await fetch(`/browse/servers/${encodeURIComponent(server.id)}`, {method: 'DELETE'});
          await _refreshBrowseServersSettings();
          _setBrowseActionMsg(tt('browse.jellyfin.removed_server_named', {name: server.name}, `Removed ${server.name}.`), 'ok');
        } finally {
          delBtn.disabled = false;
        }
      };
      actions.appendChild(editBtn);
      actions.appendChild(toggleBtn);
      actions.appendChild(delBtn);
    }
    row.appendChild(actions);
    host.appendChild(row);
  });
}

function _normalizeAudioSelectionKey(rawId){
  const s = String(rawId || '').trim();
  if (!s) return '';
  return s.replace(/^alsa\//i, '');
}

function _populateAudioDeviceSelect(audioDev, dev, curAudioDevice){
  if (!audioDev) return;
  const _tt = (typeof _t === 'function') ? _t : (_k, _v, f) => (typeof f === 'string' ? f : String(_k));
  audioDev.innerHTML = '';
  const optAuto = document.createElement('option');
  optAuto.value = '';
  optAuto.textContent = _tt('settings.audio_device_auto', null, 'Auto (System Default)');
  audioDev.appendChild(optAuto);

  const audioList = Array.isArray(dev?.audio_devices)
    ? dev.audio_devices
    : (Array.isArray(dev?.alsa_devices) ? dev.alsa_devices : []);
  const seenAudioIds = new Map([['', '']]);
  audioList.forEach(d => {
    const id = String(d?.id || '').trim();
    const normKey = _normalizeAudioSelectionKey(id);
    if (!id || seenAudioIds.has(normKey)) return;
    seenAudioIds.set(normKey, id);
    const o = document.createElement('option');
    o.value = id;
    o.textContent = d.label || (d.desc ? `${id} — ${d.desc}` : id);
    o.title = id;
    audioDev.appendChild(o);
  });
  const rawCurAudioVal = String(curAudioDevice || '').trim();
  const curAudioVal = rawCurAudioVal.toLowerCase() === 'auto' ? '' : rawCurAudioVal;
  const curNormKey = _normalizeAudioSelectionKey(curAudioVal);
  if (curAudioVal && !seenAudioIds.has(curNormKey)) {
    seenAudioIds.set(curNormKey, curAudioVal);
    const oCur = document.createElement('option');
    oCur.value = curAudioVal;
    oCur.textContent = _tt('settings.audio_device_current', {device: curAudioVal}, `${curAudioVal} (current)`);
    oCur.title = curAudioVal;
    audioDev.appendChild(oCur);
  }
  audioDev.value = curAudioVal ? (seenAudioIds.get(curNormKey) || curAudioVal) : '';
}

const __AUDIO_LANG_PRESETS = new Set([
  '', 'en', 'es', 'de', 'fr', 'pt', 'ja', 'pl', 'ar', 'he', 'ja,en', 'es,en',
]);
const __SUB_LANG_PRESETS = new Set([
  '', 'off', 'en', 'es', 'de', 'fr', 'pt', 'ja', 'pl', 'ar', 'he', 'en,es',
]);

function _syncMediaLangField(selectEl, customEl, rawValue, presets) {
  if (!selectEl) return;
  const val = String(rawValue || '').trim().toLowerCase();
  if (presets.has(val)) {
    selectEl.value = val;
    if (customEl) {
      customEl.value = '';
      customEl.classList.add('hidden');
    }
  } else {
    selectEl.value = 'custom';
    if (customEl) {
      customEl.value = val;
      customEl.classList.remove('hidden');
    }
  }
}

function _syncMediaLangCustomVisibility(selectEl, customEl) {
  if (!selectEl || !customEl) return;
  customEl.classList.toggle('hidden', selectEl.value !== 'custom');
}

function _readMediaLangField(selectEl, customEl) {
  if (!selectEl) return '';
  const sel = String(selectEl.value || '').trim().toLowerCase();
  if (sel === 'custom') {
    return String((customEl && customEl.value) || '').trim().toLowerCase();
  }
  return sel;
}

var __settingsLoadSeq = 0;

async function loadSettingsUi(){
  const opts = arguments.length > 0 ? arguments[0] : undefined;
  const _tt = (typeof _t === 'function') ? _t : (_k, _v, f) => (typeof f === 'string' ? f : String(_k));
  const preserveDirty = !!(opts && opts.preserveDirty);
  const resetSet = new Set(Array.isArray(opts && opts.resetIds) ? opts.resetIds : []);
  const seq = ++__settingsLoadSeq;
  // Save stays disabled until the form has been filled from a real snapshot.
  const hasSnapshot = typeof __settingsBaseline !== 'undefined' && !!__settingsBaseline;
  const loadSaveBtn = document.getElementById('settingsSaveBtn');
  const panel = document.getElementById('settingsTabPanel');
  if (!hasSnapshot) {
    if (loadSaveBtn) loadSaveBtn.disabled = true;
    if (panel) panel.inert = true;
  }
  // Use this load's persisted flags, never a boot snapshot or unsaved draft.
  // Start dependent reads as soon as their prerequisite resolves.
  const read = async path => {
    try {
      const res = await fetch(path, {cache:'no-store'});
      return res.ok ? await res.json() : null;
    } catch (_e) { return null; }
  };
  const settings = fetch('/settings', {cache:'no-store'}).catch(() => null);
  const snapshot = settings.then(res => res?.ok ? res.json() : null).catch(() => null);
  const plex = globalThis.window?.relaytvPlex;
  const seerr = globalThis.window?.relaytvSeerr;
  // Closing or suspending the form retires its DOM work. The provider
  // reads also superseded any wake refresh and still own global access.
  const formCurrent = () => seq === __settingsLoadSeq;
  const plexCurrent = plex?.beginStatusRead?.() || formCurrent;
  const seerrCurrent = seerr?.beginStatusRead?.() || formCurrent;

  // Do not let an unrelated slow list, probe or settings read postpone a
  // revocation. Grants still wait for the matching snapshot below.
  const plexRead = read('/integrations/plex/status').then(status => {
    if (plexCurrent() && plex?.status?.enabled && !(status?.enabled && status.linked && status.server_selected)) {
      plex.updateStatus(status, plexCurrent);
    }
    return status;
  });
  const seerrRead = read('/integrations/seerr/status').then(status => {
    if (seerrCurrent() && seerr?.status?.enabled
        && (!status?.enabled || !status.configured || (seerr.status.writes_allowed && !status.writes_allowed))) {
      seerr.updateStatus(status, seerrCurrent);
    }
    return status;
  });
  // Neither list carries an owner. Check its identity again after the read.
  // Use local settings for Seerr to avoid a second upstream connectivity probe.
  const plexList = plexRead.then(async status => {
    if (!formCurrent() || !plexCurrent() || !status?.linked) return {status};
    const servers = await read('/plex/servers');
    if (!formCurrent() || !plexCurrent()) return {status};
    const after = await read('/integrations/plex/status');
    const changed = after && plex?.accessKey?.(after) !== plex?.accessKey?.(status);
    return {servers:after && !changed ? servers : null, changed, status:after};
  });
  const userList = snapshot.then(async saved => {
    if (!formCurrent() || !seerrCurrent() || !saved?.seerr_enabled || saved.seerr_request_mode === 'caller_session') return {};
    const users = await read('/integrations/seerr/users');
    if (!formCurrent() || !seerrCurrent()) return {};
    const after = await read('/settings');
    const changed = after && ['seerr_enabled', 'seerr_server_url', 'seerr_request_mode', 'seerr_request_user_id']
      .some(key => after[key] !== saved[key]);
    return {users:after && !changed ? users : null, changed, verified:!!after};
  });
  const [devices, setRes, cur, tvStatus, jfStatus, seerrResult, runtimeCaps,
    serverList, requestUsers, iptvSourcesBody] = await Promise.all([
    read('/devices'), settings, snapshot, read('/tv/status'),
    read('/integrations/jellyfin/status'), seerrRead,
    read('/runtime/capabilities'), plexList, userList,
    snapshot.then(s => seq === __settingsLoadSeq && s?.iptv_enabled ? read('/iptv/sources') : null),
  ]);
  const plexStatus = plexCurrent() ? serverList.status : plex?.status;
  const plexServers = plexCurrent() ? serverList.servers : null;
  const status = seerrCurrent() ? seerrResult : seerr?.status;
  const seerrMatches = cur && status && !requestUsers.changed && requestUsers.verified !== false
    && (status.enabled == null || !!status.enabled === !!cur.seerr_enabled)
    && (status.server_url == null || status.server_url === cur.seerr_server_url)
    && (!status.request_mode || status.request_mode === cur.seerr_request_mode);
  const seerrStatus = seerrMatches ? status : null;
  const seerrUsers = seerrMatches && seerrCurrent() ? requestUsers.users : null;

  // Publish access independently of form dirtiness, including a failure to
  // verify access. A standalone status read may already have superseded us.
  if (plexCurrent()) plex?.updateStatus?.(plexStatus || {}, plexCurrent);
  if (seerrCurrent()) seerr?.updateStatus?.(seerrStatus || {
    enabled:!!cur?.seerr_enabled && !!status?.enabled, configured:false,
  }, seerrCurrent);
  if (!formCurrent()) return;
  if (!opts?.retried && ((seerrCurrent() && requestUsers.changed) || (plexCurrent() && serverList.changed))) {
    return loadSettingsUi({...opts, retried:true, preserveDirty:hasSnapshot});
  }
  if (typeof _refreshApiTokenSettingsUi === 'function') _refreshApiTokenSettingsUi().catch(() => {});
  const dev = devices || {};
  // An error body is not a settings snapshot: rendering it would show blank
  // defaults that a later Save would write over the real configuration.
  const errorBanner = document.getElementById('settingsErrorBanner');
  if (!cur || typeof cur !== 'object' || Array.isArray(cur)) {
    if (typeof _showSettingsError === 'function') {
      const reason = (setRes && setRes.status) ? `HTTP ${setRes.status}` : _tt('common.unavailable', null, 'Unavailable');
      _showSettingsError(_tt('settings.load_failed', {error: reason}, `Could not load settings (${reason}).`));
      if (errorBanner) errorBanner.__loadError = true;
      document.getElementById('settingsRetryBtn')?.classList.remove('hidden');
      document.getElementById('settingsErrorDismissBtn')?.classList.toggle('hidden', !hasSnapshot);
    }
    return;
  }
  try {
    if (typeof window !== 'undefined' && window && window.RelayTvApi && typeof window.RelayTvApi.setBootSettings === 'function') {
      window.RelayTvApi.setBootSettings(cur);
    }
  } catch (_e) {}
  if (typeof _refreshBrowseServersSettings === 'function') _refreshBrowseServersSettings();
  if (!preserveDirty && __settingsDirty) {
    if (!hasSnapshot && typeof _showSettingsError === 'function') {
      const reason = _tt('common.unavailable', null, 'Unavailable');
      _showSettingsError(_tt('settings.load_failed', {error: reason}, 'Close and reopen Settings to retry.'));
      if (errorBanner) errorBanner.__loadError = true;
    }
    return;
  }

  // Capture the current draft at the last synchronous boundary. The user
  // can keep editing other sections while a provider refresh is in flight.
  let preservedEntries = null;
  let preservedWeatherState = null;
  if (preserveDirty && typeof _snapshotSettingsControls === 'function' && __settingsBaseline) {
    const preSnap = _snapshotSettingsControls();
    preservedEntries = {};
    Object.keys(preSnap).forEach((k) => {
      // Only reset what Apply actually submitted. A subsequent edit can
      // even restore the previous baseline while the save is in flight.
      const baseline = resetSet.has(k) ? opts.submitted : __settingsBaseline;
      if (baseline && Object.hasOwn(baseline, k) && preSnap[k] !== baseline[k]) {
        preservedEntries[k] = preSnap[k];
      }
    });
    if (
      Object.prototype.hasOwnProperty.call(preservedEntries, 'setWeatherCity')
      && typeof WEATHER_LOCATION_STATE === 'object'
      && WEATHER_LOCATION_STATE
    ) {
      const metaEl = document.getElementById('setWeatherLocationMeta');
      preservedWeatherState = {
        latitude: WEATHER_LOCATION_STATE.latitude,
        longitude: WEATHER_LOCATION_STATE.longitude,
        location_name: WEATHER_LOCATION_STATE.location_name,
        metaText: metaEl ? String(metaEl.textContent || '') : '',
      };
    }
  }

  const deviceName = document.getElementById('setDeviceName');
  const audioDev = document.getElementById('setAudioDev');
  const qual = document.getElementById('setQuality');
  const ytUseInvidious = document.getElementById('setYtUseInvidious');
  const ytInvidiousBase = document.getElementById('setYtInvidiousBase');
  const ytdlpAutoUpdate = document.getElementById('setYtdlpAutoUpdate');
  const ytCookiesFile = document.getElementById('setYtCookiesFile');
  const ytCookiesState = document.getElementById('setYtCookiesState');
  const audioLang = document.getElementById('setAudioLang');
  const audioLangCustom = document.getElementById('setAudioLangCustom');
  const subs = document.getElementById('setSubs');
  const subsCustom = document.getElementById('setSubsCustom');
  const cecEnabled = document.getElementById('setCecEnabled');
  const tvRemoteEnabled = document.getElementById('setTvRemoteEnabled');
  const tvTakeoverEnabled = document.getElementById('setTvTakeoverEnabled');
  const tvTakeoverMode = document.getElementById('setTvTakeoverMode');
  const tvPauseOnInputChange = document.getElementById('setTvPauseOnInputChange');
  const tvAutoResumeOnReturn = document.getElementById('setTvAutoResumeOnReturn');
  const idleDashboardEnabled = document.getElementById('setIdleDashboardEnabled');
  const idleNotificationsEnabled = document.getElementById('setIdleNotificationsEnabled');
  const idleQrEnabled = document.getElementById('setIdleQrEnabled');
  const idleQrSize = document.getElementById('setIdleQrSize');
  const idleQrSizeVal = document.getElementById('setIdleQrSizeVal');
  const wDays = document.getElementById('setWeatherDays');
  const uploadMaxSize = document.getElementById('setUploadMaxSize');
  const uploadRetentionHours = document.getElementById('setUploadRetentionHours');
  const iptvEnabled = document.getElementById('setIptvEnabled');
  const jfEnabled = document.getElementById('setJfEnabled');
  const jfServerUrl = document.getElementById('setJfServerUrl');
  const jfSharedCast = document.getElementById('setJfSharedCastEnabled');
  const jfCastAttr = document.getElementById('setJfCastWatchAttribution');
  const jfApiKeyInput = document.getElementById('setJfApiKey');
  const jfClearApiKey = document.getElementById('setJfClearApiKey');
  const jfApiKeyState = document.getElementById('setJfApiKeyState');
  const jfUsername = document.getElementById('setJfUsername');
  const jfUserId = document.getElementById('setJfUserId');
  const jfUserIdState = document.getElementById('setJfUserIdState');
  const jfPwInput = document.getElementById('setJfPassword');
  const jfClearPw = document.getElementById('setJfClearPassword');
  const jfPwState = document.getElementById('setJfPasswordState');
  const jfAudioLang = document.getElementById('setJfAudioLang');
  const jfSubLang = document.getElementById('setJfSubLang');
  const jfPlaybackMode = document.getElementById('setJfPlaybackMode');
  const jfSyncDiag = document.getElementById('setJfSyncDiag');
  const jfCacheClearMsg = document.getElementById('setJfCacheClearResult');
  const seerrEnabled = document.getElementById('setSeerrEnabled');
  const seerrServerUrl = document.getElementById('setSeerrServerUrl');
  const seerrApiKey = document.getElementById('setSeerrApiKey');
  const seerrClearApiKey = document.getElementById('setSeerrClearApiKey');
  const seerrApiKeyState = document.getElementById('setSeerrApiKeyState');
  const seerrRequestMode = document.getElementById('setSeerrRequestMode');
  const seerrRequestUser = document.getElementById('setSeerrRequestUser');
  const seerrDiag = document.getElementById('setSeerrDiag');
  const hwDiag = document.getElementById('setHardwareDiag');

  if (deviceName) deviceName.value = (cur.device_name || 'RelayTV');
  if (typeof _populateLocaleSelects === 'function') _populateLocaleSelects(cur);
  if (iptvEnabled) iptvEnabled.checked = !!cur.iptv_enabled;
  _renderIptvSummary(cur.iptv_enabled, iptvSourcesBody);
  if (ytUseInvidious) ytUseInvidious.checked = !!cur.youtube_use_invidious;
  if (ytInvidiousBase) ytInvidiousBase.value = (cur.youtube_invidious_base || '');
  if (ytdlpAutoUpdate) ytdlpAutoUpdate.checked = !!cur.ytdlp_auto_update_enabled;
  if (!hasSnapshot && ytCookiesFile) ytCookiesFile.value = '';
  if (ytCookiesState && !preserveDirty) {
    ytCookiesState.classList.remove('ok', 'err');
    ytCookiesState.textContent = cur.youtube_cookies_configured ? _tt('settings.yt_cookies_configured', null, 'cookies.txt is configured.') : _tt('settings.yt_cookies_missing', null, 'No cookies.txt uploaded.');
  }
  if (typeof applyJfBranding === 'function') {
    applyJfBranding(
      (jfStatus && jfStatus.server_type) || cur.jellyfin_server_type,
      !!String(cur.jellyfin_server_url || '').trim()
    );
  }
  if (jfEnabled) jfEnabled.checked = !!cur.jellyfin_enabled;
  if (jfServerUrl) {
    jfServerUrl.value = String(cur.jellyfin_server_url || '');
    const defUrl = (typeof defaultJellyfinServerUrl === 'function') ? defaultJellyfinServerUrl() : '';
    if (defUrl && typeof jfServerUrl.setAttribute === 'function') {
      jfServerUrl.setAttribute('placeholder', defUrl);
    }
  }
  if (jfSharedCast) jfSharedCast.checked = (cur.jellyfin_auth_mode || (cur.jellyfin_api_key_configured ? 'shared_api_key' : 'user_login')) === 'shared_api_key';
  if (jfCastAttr) {
    jfCastAttr.value = String(cur.jellyfin_cast_watch_attribution || '').trim().toLowerCase() === 'off'
      ? 'off'
      : 'initiating_user';
  }
  if (typeof syncJellyfinAuthModeUi === 'function') syncJellyfinAuthModeUi();
  if (jfApiKeyInput) jfApiKeyInput.value = '';
  if (jfClearApiKey) jfClearApiKey.checked = false;
  if (jfApiKeyState) {
    const hasApiKey = !!cur.jellyfin_api_key_configured;
    jfApiKeyState.textContent = hasApiKey
      ? _tt('settings.server_api_key_stored', null, 'Server API key is stored.')
      : _tt('settings.no_server_api_key_stored', null, 'No server API key stored.');
    jfApiKeyState.setAttribute('data-configured', hasApiKey ? '1' : '0');
  }
  if (jfUsername) jfUsername.value = (cur.jellyfin_username || '');
  if (jfUserId) jfUserId.value = (cur.jellyfin_user_id || '');
  if (jfUserIdState) {
    const rejected = (jfStatus && jfStatus.catalog_user_id_rejected ? jfStatus.catalog_user_id_rejected : '').toString().trim();
    jfUserIdState.classList.toggle('err', !!rejected);
    jfUserIdState.textContent = rejected
      ? _tt('settings.jf_user_id_rejected', {id: rejected}, `“${rejected}” is not a server user ID, so it is being ignored. Use the ID from the server’s user page, or clear this field to use the signed-in account.`)
      : '';
  }
  if (jfAudioLang) jfAudioLang.value = String(cur.jellyfin_audio_lang || '').trim().toLowerCase();
  if (jfSubLang) jfSubLang.value = String(cur.jellyfin_sub_lang || '').trim().toLowerCase();
  if (typeof _syncJfLangPresetFromInput === 'function') {
    _syncJfLangPresetFromInput('setJfAudioLangPreset', 'setJfAudioLang', __AUDIO_LANG_PRESETS);
    _syncJfLangPresetFromInput('setJfSubLangPreset', 'setJfSubLang', __SUB_LANG_PRESETS);
  }
  if (jfPlaybackMode) jfPlaybackMode.value = (cur.jellyfin_playback_mode || 'auto');
  if (jfPwInput) jfPwInput.value = '';
  if (jfClearPw) jfClearPw.checked = false;
  if (jfPwState) {
    const hasPw = !!cur.jellyfin_password_configured;
    jfPwState.textContent = hasPw
      ? _tt('settings.password_stored', null, 'Password is stored.')
      : _tt('settings.no_password_stored', null, 'No password stored.');
    jfPwState.setAttribute('data-configured', hasPw ? '1' : '0');
  }
  const jfClientStatus = document.getElementById('setJfClientStatus');
  const jfCastStatus = document.getElementById('setJfCastStatus');
  if (jfClientStatus) {
    const jfUserLabel = (jfStatus && jfStatus.auth_user) || cur.jellyfin_username || _tt('settings.configured_user', null, 'configured user');
    jfClientStatus.textContent = !cur.jellyfin_enabled ? _tt('settings.jf_client_disabled', null, 'Client login: integration disabled.')
      : !jfStatus ? _tt('settings.jf_client_unavailable', null, 'Client login: status unavailable.')
      : jfStatus.authenticated ? _tt('settings.jf_client_connected_as', {user: jfUserLabel}, `Client login: connected as ${jfUserLabel}.`)
      : jfStatus.last_auth_ok === false ? _tt('settings.jf_client_failed', null, 'Client login: failed. Check the username and password.')
      : jfStatus.auth_user_partial ? _tt('settings.jf_client_incomplete', null, 'Client login: incomplete. Fill in both the username and the password — browsing stays off until then.')
      : cur.jellyfin_username ? _tt('settings.jf_client_waiting', null, 'Client login: waiting for sign-in.')
      : _tt('settings.jf_client_not_configured', null, 'Client login: not configured. Sign in above to use your personal library.');
  }
  if (jfCastStatus) {
    jfCastStatus.textContent = !cur.jellyfin_enabled ? _tt('settings.jf_cast_disabled', null, 'Cast target: integration disabled.')
      : !jfStatus ? _tt('settings.jf_cast_unavailable', null, 'Cast target: status unavailable.')
      : jfStatus.cast_target_ready
        ? (jfStatus.cast_target_scope === 'shared'
          ? _tt('settings.jf_cast_ready_shared', null, 'Cast target: ready (shared API key).')
          : _tt('settings.jf_cast_ready_login', null, 'Cast target: ready (client login session).'))
        : _tt('settings.jf_cast_not_ready', null, 'Cast target: not ready.');
  }
  const jfBadge = document.getElementById('setJfStatus');
  if (jfBadge) {
    const enabled = jfStatus && Object.prototype.hasOwnProperty.call(jfStatus, 'enabled')
      ? !!jfStatus.enabled
      : !!cur.jellyfin_enabled;
    const castReady = !!(enabled && jfStatus && jfStatus.cast_target_ready);
    const up = !!(enabled && jfStatus && (castReady || jfStatus.connected || jfStatus.authenticated));
    const castScope = String((jfStatus && jfStatus.cast_target_scope) || 'unavailable');
    jfBadge.textContent = enabled
      ? (castReady
        ? (castScope === 'shared'
          ? _tt('settings.jf_status_shared_cast', null, 'Shared Cast')
          : _tt('settings.jf_status_cast_ready', null, 'Cast Ready'))
        : (up ? _tt('header.connected', null, 'Connected') : _tt('settings.status_down', null, 'Down')))
      : _tt('common.disabled', null, 'Disabled');
    jfBadge.classList.remove('up', 'down', 'warn', 'unknown');
    jfBadge.classList.add(enabled ? (up ? 'up' : 'down') : 'unknown');
  }
  const room = document.getElementById('settingsRoom');
  if (room) room.textContent = cur.device_name || '';
  const loginFailed = !!(cur.jellyfin_enabled && jfStatus && !jfStatus.authenticated &&
    (jfStatus.last_auth_ok === false || jfStatus.auth_user_partial));
  document.getElementById('setJfLoginWarning')?.classList.toggle('hidden', !loginFailed);
  jfClientStatus?.classList.toggle('err', loginFailed);
  const clearCache = document.getElementById('setJfCacheClearBtn');
  if (clearCache) clearCache.disabled = !cur.jellyfin_enabled;
  if (jfSyncDiag) {
    if (!jfStatus) {
      if (typeof _renderDiagRows === 'function') _renderDiagRows(jfSyncDiag, [], _tt('settings.status_unavailable', null, 'Status unavailable.'));
      else jfSyncDiag.textContent = _tt('settings.status_unavailable', null, 'Status unavailable.');
    } else {
      const pOk = Number(jfStatus.progress_success_count || 0);
      const pFail = Number(jfStatus.progress_failure_count || 0);
      const sOk = Number(jfStatus.stopped_success_count || 0);
      const sFail = Number(jfStatus.stopped_failure_count || 0);
      const sSupp = Number(jfStatus.stopped_suppressed_count || 0);
      const pLat = Number.isFinite(Number(jfStatus.last_progress_latency_ms)) ? `${Number(jfStatus.last_progress_latency_ms)}ms` : 'n/a';
      const sLat = Number.isFinite(Number(jfStatus.last_stopped_latency_ms)) ? `${Number(jfStatus.last_stopped_latency_ms)}ms` : 'n/a';
      const auth = jfStatus.authenticated ? 'yes' : 'no';
      const castReady = jfStatus.cast_target_ready ? 'ready' : 'not ready';
      const castScope = (jfStatus.cast_target_scope || 'unavailable').toString();
      const controlAuth = (jfStatus.control_auth_source || 'none').toString();
      const catalogReady = jfStatus.catalog_ready ? 'ready' : 'not ready';
      const catalogAuth = (jfStatus.catalog_auth_source || 'none').toString();
      const catalogUserId = (jfStatus.catalog_user_id || '').toString().trim();
      const catalogUserSource = (jfStatus.catalog_user_source || 'none').toString().trim();
      const catalogUserRejected = (jfStatus.catalog_user_id_rejected || '').toString().trim();
      const catalogUser = (catalogUserId ? `${catalogUserId} (${catalogUserSource || 'preferred'})` : 'auto')
        + (catalogUserRejected ? `, ignoring ${catalogUserRejected}` : '');
      const cacheEntries = Number(jfStatus.catalog_cache_entries || 0);
      const cacheMax = Number(jfStatus.catalog_cache_max_entries || 0);
      const cacheDiag = cacheMax > 0 ? `${cacheEntries}/${cacheMax}` : String(cacheEntries);
      const cacheClears = Number(jfStatus.catalog_cache_clears || 0);
      const cacheClearReason = (jfStatus.catalog_cache_last_cleared_reason || '').toString().trim();
      const health = (jfStatus.sync_health || 'unknown').toString();
      const healthReason = (jfStatus.sync_health_reason || '').toString().trim();
      const attrMode = (jfStatus.cast_watch_attribution_mode || cur.jellyfin_cast_watch_attribution || 'initiating_user').toString();
      const err = (jfStatus.last_error || '').toString().trim();
      const diagText =
        `Health: ${health}${healthReason ? ` (${healthReason})` : ''} · Cast: ${castReady}, ${castScope} (${controlAuth}) · Watch sync: ${attrMode} · Catalog: ${catalogReady} (${catalogAuth}), login: ${auth}, user: ${catalogUser} · Cache: ${cacheDiag} (clears: ${cacheClears}${cacheClearReason ? `, ${cacheClearReason}` : ''}) · Progress ok/fail: ${pOk}/${pFail} (${pLat}) · Stopped ok/fail: ${sOk}/${sFail} (${sLat}) · Stop dedupe: ${sSupp}` +
        (err ? ` · Last error: ${err}` : '');
      const rows = [
        {label: _tt('settings.diag_sync_health', null, 'Sync health'), value: `${health}${healthReason ? ` (${healthReason})` : ''}`},
        {label: _tt('settings.diag_cast_target', null, 'Cast target'), value: `${castReady} · ${castScope} (${controlAuth})`},
        {label: _tt('settings.diag_cast_watch_sync', null, 'Cast watch sync'), value: attrMode},
        {label: _tt('settings.diag_catalog', null, 'Catalog'), value: `${catalogReady} (${catalogAuth}) · login: ${auth}`},
        {label: _tt('settings.diag_catalog_user', null, 'Catalog user'), value: catalogUser},
        {label: _tt('settings.diag_catalog_cache', null, 'Catalog cache'), value: `${cacheDiag} (clears: ${cacheClears}${cacheClearReason ? `, ${cacheClearReason}` : ''})`},
        {label: _tt('settings.diag_progress_stop', null, 'Progress / Stop'), value: `${pOk}/${pFail} (${pLat}) · ${sOk}/${sFail} (${sLat}) · dedupe ${sSupp}`},
      ];
      if (err) rows.push({label: _tt('settings.diag_last_error', null, 'Last error'), value: err});
      if (typeof _renderDiagRows === 'function') _renderDiagRows(jfSyncDiag, rows, diagText);
      else jfSyncDiag.textContent = diagText;
    }
  }
  if (jfCacheClearMsg && !preserveDirty) {
    jfCacheClearMsg.classList.remove('ok', 'err');
    jfCacheClearMsg.textContent = '';
  }
  if (typeof _renderPlexSettings === 'function') _renderPlexSettings(cur, plexStatus, plexServers);
  if (seerrEnabled) seerrEnabled.checked = !!cur.seerr_enabled;
  if (seerrServerUrl) seerrServerUrl.value = String(cur.seerr_server_url || '');
  if (seerrApiKey) seerrApiKey.value = '';
  if (seerrClearApiKey) seerrClearApiKey.checked = false;
  if (seerrApiKeyState) {
    const configured = !!cur.seerr_api_key_configured;
    seerrApiKeyState.textContent = configured
      ? _tt('settings.api_key_stored', null, 'API key is stored.')
      : _tt('settings.no_api_key_stored', null, 'No API key stored.');
    seerrApiKeyState.setAttribute('data-configured', configured ? '1' : '0');
  }
  if (seerrRequestMode) seerrRequestMode.value = String(cur.seerr_request_mode || (cur.seerr_shared_requests_enabled ? 'shared_admin' : 'disabled'));
  if (typeof syncSeerrRequestModeUi === 'function') syncSeerrRequestModeUi();
  if (typeof _seerrPopulateRequestUsers === 'function') {
    const draftUrl = preservedEntries?.setSeerrServerUrl;
    const sameServer = draftUrl == null || draftUrl.trim() === cur.seerr_server_url;
    _seerrPopulateRequestUsers(seerrRequestUser, sameServer ? seerrUsers : null, cur.seerr_request_user_id);
  }
  const seerrBadge = document.getElementById('setSeerrStatus');
  if (seerrBadge) {
    const enabled = seerrStatus ? !!seerrStatus.enabled : !!cur.seerr_enabled;
    const reachable = !!(enabled && seerrStatus && seerrStatus.reachable);
    seerrBadge.textContent = enabled
      ? (reachable ? _tt('header.connected', null, 'Connected') : _tt('settings.status_down', null, 'Down'))
      : _tt('common.disabled', null, 'Disabled');
    seerrBadge.classList.remove('up', 'down', 'warn', 'unknown');
    seerrBadge.classList.add(enabled ? (reachable ? 'up' : 'down') : 'unknown');
  }
  if (seerrDiag) {
    if (!seerrStatus) seerrDiag.textContent = _tt('settings.status_unavailable', null, 'Status unavailable.');
    else seerrDiag.textContent = [
      seerrStatus.application_title || 'Seerr',
      seerrStatus.version ? `v${seerrStatus.version}` : '',
      seerrStatus.media_server_type || '',
      seerrStatus.auth_mode === 'shared_api_key'
        ? _tt('settings.seerr_diag_server_api_key', null, 'server API key')
        : _tt('settings.seerr_diag_not_authenticated', null, 'not authenticated'),
    ].filter(Boolean).join(' · ');
  }

  if (typeof _populateAudioDeviceSelect === 'function') {
    _populateAudioDeviceSelect(audioDev, dev, cur.audio_device);
  }
  if (hwDiag) {
    if (!runtimeCaps) {
      if (typeof _renderDiagRows === 'function') _renderDiagRows(hwDiag, [], _tt('settings.status_unavailable', null, 'Status unavailable.'));
      else hwDiag.textContent = _tt('settings.status_unavailable', null, 'Status unavailable.');
    } else {
      const hwModel = _buildHardwareDiagModel(runtimeCaps, dev);
      if (typeof _renderDiagRows === 'function') _renderDiagRows(hwDiag, hwModel.rows, hwModel.fallbackText);
      else hwDiag.textContent = hwModel.fallbackText;
    }
  }

  // Quality dropdown from quality_mode/quality_cap (fallback: ytdlp_format heuristic)
  if (qual){
    const qMode = (cur.quality_mode || '').toString().toLowerCase();
    let sel = '';
    if (qMode === 'auto' || qMode === 'auto_profile' || qMode === 'profile') {
      const cap = (cur.quality_cap || '').toString().trim();
      sel = cap || '';
    } else {
      const yf = (cur.ytdlp_format || '').toString();
      const m = yf.match(/height<=([0-9]+)/);
      if (m) sel = m[1];
      if (yf.trim() === 'worst') sel = 'worst';
    }
    qual.value = sel;
  }

  if (typeof _syncMediaLangField === 'function') {
    _syncMediaLangField(audioLang, audioLangCustom, cur.audio_lang, __AUDIO_LANG_PRESETS);
    _syncMediaLangField(subs, subsCustom, cur.sub_lang, __SUB_LANG_PRESETS);
  }
  if (cecEnabled) cecEnabled.checked = ['1', 'true', 'yes', 'on'].includes(String(cur.cec_enabled || '').trim().toLowerCase());
  if (tvTakeoverMode) tvTakeoverMode.value = cur.tv_takeover_mode || 'wake_and_switch';
  if (tvTakeoverEnabled) tvTakeoverEnabled.checked = String(cur.tv_takeover_enabled ?? '1').trim() !== '0';
  if (tvPauseOnInputChange) tvPauseOnInputChange.checked = String(cur.tv_pause_on_input_change ?? '1').trim() !== '0';
  if (tvAutoResumeOnReturn) tvAutoResumeOnReturn.checked = ['1', 'true', 'yes', 'on'].includes(String(cur.tv_auto_resume_on_return || '').trim().toLowerCase());
  _fillTvControlSelects(cur);
  if (tvRemoteEnabled) tvRemoteEnabled.checked = String(cur.tv_remote_enabled ?? '0').trim() === '1';
  SETTINGS_TV_CONTROL_BASELINE = {
    ..._readTvControlExtras(),
    cec_enabled: cecEnabled ? (cecEnabled.checked ? '1' : '0') : undefined,
    tv_takeover_mode: tvTakeoverMode?.value,
    tv_takeover_enabled: tvTakeoverEnabled ? (tvTakeoverEnabled.checked ? '1' : '0') : undefined,
    tv_pause_on_input_change: tvPauseOnInputChange ? (tvPauseOnInputChange.checked ? '1' : '0') : undefined,
    tv_auto_resume_on_return: tvAutoResumeOnReturn ? (tvAutoResumeOnReturn.checked ? '1' : '0') : undefined,
  };
  _renderCecStatus(tvStatus);
  if (idleDashboardEnabled) idleDashboardEnabled.checked = (cur.idle_dashboard_enabled !== false);
  if (idleNotificationsEnabled) idleNotificationsEnabled.checked = (cur.idle_notifications_enabled !== false);
  if (idleQrEnabled) idleQrEnabled.checked = (cur.idle_qr_enabled !== false);
  if (idleQrSize) {
    const size = Number(cur.idle_qr_size);
    const safe = Number.isFinite(size) ? Math.max(96, Math.min(280, Math.round(size))) : 168;
    idleQrSize.value = String(safe);
    if (idleQrSizeVal) idleQrSizeVal.textContent = `${safe}px`;
  }

  if (wDays) wDays.value = (cur.weather && cur.weather.forecast_days) ? String(cur.weather.forecast_days) : '7';
  if (uploadMaxSize) {
    const maxSize = Number(cur.uploads && cur.uploads.max_size_gb);
    uploadMaxSize.value = String(Number.isFinite(maxSize) ? maxSize : 5);
  }
  if (uploadRetentionHours) {
    const retention = Number(cur.uploads && cur.uploads.retention_hours);
    uploadRetentionHours.value = String(Number.isFinite(retention) ? retention : 24);
  }

  const weather = cur.weather || {};
  if (typeof setWeatherLocation === 'function') {
    setWeatherLocation(
      weather.location_name || 'New York, NY',
      weather.latitude,
      weather.longitude,
    );
  }
  if (typeof setWeatherLocationMeta === 'function' && typeof weatherLocationSummary === 'function' && typeof WEATHER_LOCATION_STATE === 'object') {
    setWeatherLocationMeta(weatherLocationSummary(WEATHER_LOCATION_STATE.location_name, WEATHER_LOCATION_STATE.latitude, WEATHER_LOCATION_STATE.longitude));
  }
  const weatherCandEl = document.getElementById('setWeatherCandidates');
  if (weatherCandEl && !preserveDirty) {
    if (typeof weatherCandEl.replaceChildren === 'function') weatherCandEl.replaceChildren();
    if (weatherCandEl.classList) weatherCandEl.classList.add('hidden');
  }

  if (typeof renderIdlePanelSettings === 'function') renderIdlePanelSettings(cur.idle_panels || {});
  if (typeof _snapshotSettingsControls === 'function') {
    __settingsBaseline = _snapshotSettingsControls();
  }
  if (preserveDirty && preservedEntries && Object.keys(preservedEntries).length > 0 && typeof _applySettingsControlValues === 'function') {
    _applySettingsControlValues(preservedEntries);
    if (preservedWeatherState && typeof WEATHER_LOCATION_STATE === 'object') {
      WEATHER_LOCATION_STATE.latitude = preservedWeatherState.latitude;
      WEATHER_LOCATION_STATE.longitude = preservedWeatherState.longitude;
      WEATHER_LOCATION_STATE.location_name = preservedWeatherState.location_name;
      if (preservedWeatherState.metaText && typeof setWeatherLocationMeta === 'function') {
        setWeatherLocationMeta(preservedWeatherState.metaText);
      }
    }
    if (typeof _syncMediaLangCustomVisibility === 'function') {
      _syncMediaLangCustomVisibility(audioLang, audioLangCustom);
      _syncMediaLangCustomVisibility(subs, subsCustom);
    }
    if (typeof _syncJfLangPresetFromInput === 'function') {
      _syncJfLangPresetFromInput('setJfAudioLangPreset', 'setJfAudioLang', __AUDIO_LANG_PRESETS);
      _syncJfLangPresetFromInput('setJfSubLangPreset', 'setJfSubLang', __SUB_LANG_PRESETS);
    }
  }
  if (typeof _syncSettingsProgressiveDisclosure === 'function') {
    _syncSettingsProgressiveDisclosure();
  }
  if (loadSaveBtn) loadSaveBtn.disabled = false;
  if (panel) panel.inert = false;
  if (errorBanner && errorBanner.__loadError) {
    errorBanner.__loadError = false;
    if (typeof _clearSettingsErrorBanner === 'function') _clearSettingsErrorBanner();
  }
  if (preserveDirty && typeof _recomputeSettingsDirty === 'function' && __settingsBaseline) {
    _recomputeSettingsDirty();
  } else {
    __settingsDirty = false;
    if (typeof _disarmSettingsDiscardGuard === 'function') _disarmSettingsDiscardGuard();
    if (typeof _renderSettingsDirtyStatus === 'function') _renderSettingsDirtyStatus();
  }
}

function bindSettingsUi(){
  const _tt = (typeof _t === 'function') ? _t : (_k, _v, f) => (typeof f === 'string' ? f : String(_k));
  const btn = document.getElementById('settingsBtn');
  const closeBtn = document.getElementById('settingsCloseBtn');
  const cancelBtn = document.getElementById('settingsCancelBtn');
  const saveBtn = document.getElementById('settingsSaveBtn');
  const bd = document.getElementById('settingsBackdrop');

  if (btn) btn.onclick = openSettings;
  if (closeBtn) closeBtn.onclick = () => closeSettings();
  if (cancelBtn) cancelBtn.onclick = () => closeSettings({force: __settingsDiscardArmed});
  const keep = document.getElementById('settingsKeepBtn');
  if (keep) keep.onclick = () => {
    _disarmSettingsDiscardGuard();
    cancelBtn.focus();
  };
  const retry = document.getElementById('settingsRetryBtn');
  if (retry) retry.onclick = async () => {
    retry.disabled = true;
    try { await loadSettingsUi({preserveDirty:true}); }
    finally { retry.disabled = false; }
  };
  const back = document.getElementById('settingsBackBtn');
  if (back) back.onclick = _settingsBack;
  const find = document.getElementById('settingsFindBtn');
  if (find) find.onclick = () => {
    bd.classList.add('findingSettings');
    document.getElementById('settingsSearchInput').focus();
  };
  if (bd) {
    bd.addEventListener('click', (e) => { if (e.target === bd) closeSettings(); });
    const markSettingsDirty = (e) => {
      const t = e && e.target;
      if (!t || t === bd) return;
      if (typeof _isLocalOnlySettingsTarget === 'function' ? _isLocalOnlySettingsTarget(t) : (t.id === 'setUiLocale')) {
        return;
      }
      const tag = String((t && t.tagName) || '').toUpperCase();
      if (!tag || tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || !!(t && t.isContentEditable)) {
        if (typeof _syncSettingsProgressiveDisclosure === 'function') _syncSettingsProgressiveDisclosure();
        if (typeof _recomputeSettingsDirty === 'function' && typeof __settingsBaseline !== 'undefined' && __settingsBaseline !== null) {
          _recomputeSettingsDirty();
        } else {
          __settingsDirty = true;
          if (typeof _renderSettingsDirtyStatus === 'function') _renderSettingsDirtyStatus();
        }
      }
    };
    bd.addEventListener('input', markSettingsDirty);
    bd.addEventListener('change', markSettingsDirty);
  }
  window.addEventListener('keydown', (e) => {
    const open = bd && !bd.classList.contains('hidden');
    if (!open) return;
    if (e.key === 'Escape') {
      if (__settingsDiscardArmed) keep.click();
      else if (!_settingsBack()) closeSettings();
      e.preventDefault();
      return;
    }
    if (e.key === 'Tab' && typeof bd.querySelectorAll === 'function') {
      const focusable = Array.from(
        bd.querySelectorAll('button:not([disabled]), [href], input:not([disabled]), select:not([disabled]), textarea:not([disabled]), summary, [tabindex]:not([tabindex="-1"])')
      ).filter((el) => {
        if (!el || (el.getClientRects && !el.getClientRects().length)) return false;
        if (el.classList && el.classList.contains('hidden')) return false;
        let curEl = el.parentElement;
        while (curEl && curEl !== bd) {
          if (curEl.classList && curEl.classList.contains('hidden')) return false;
          if (curEl.tagName === 'DETAILS' && !(curEl.open || (typeof curEl.hasAttribute === 'function' && curEl.hasAttribute('open'))) && el.tagName !== 'SUMMARY') {
            return false;
          }
          curEl = curEl.parentElement;
        }
        return true;
      });
      if (focusable.length >= 2) {
        const first = focusable[0];
        const last = focusable[focusable.length - 1];
        const active = document.activeElement;
        if (e.shiftKey && active === first) {
          last.focus?.();
          e.preventDefault?.();
        } else if (!e.shiftKey && active === last) {
          first.focus?.();
          e.preventDefault?.();
        }
      }
    }
  });

  if (typeof document.querySelectorAll === 'function') {
    document.querySelectorAll('[data-settings-jump]').forEach(link => {
      link.onclick = () => _focusSettingsGroup(link.dataset.settingsJump);
    });
    const tabBtns = Array.from(document.querySelectorAll('.settingsTabBtn'));
    tabBtns.forEach((tabBtn, idx) => {
      tabBtn.onclick = () => _openSettingsEditor(tabBtn.getAttribute('data-settings-tab'));
      tabBtn.addEventListener('keydown', (e) => {
        if (['ArrowDown','ArrowUp','Home','End'].includes(e.key)) {
          let nextIdx = idx;
          if (e.key === 'Home') nextIdx = 0;
          else if (e.key === 'End') nextIdx = tabBtns.length - 1;
          else nextIdx = (idx + (e.key === 'ArrowDown' ? 1 : -1) + tabBtns.length) % tabBtns.length;
          const next = tabBtns[nextIdx];
          if (next) {
            next.focus();
            e.preventDefault();
          }
        }
      });
    });
    _selectSettingsTab(__activeSettingsTab);
  }

  const searchInput = document.getElementById('settingsSearchInput');
  const searchClearBtn = document.getElementById('settingsSearchClearBtn');
  const errDismissBtn = document.getElementById('settingsErrorDismissBtn');
  if (searchInput && typeof searchInput.addEventListener === 'function') {
    searchInput.addEventListener('keydown', event => {
      if (!__settingsSearchActive || event.isComposing) return;
      const first = document.querySelector('#settingsResults button');
      if (event.key === 'Enter') first?.click();
      else if (event.key === 'ArrowDown') first?.focus();
      else return;
      event.preventDefault();
    });
    searchInput.addEventListener('input', () => {
      if (typeof _applySettingsSearchFilter === 'function') _applySettingsSearchFilter(searchInput.value);
    });
  }
  if (searchClearBtn) {
    searchClearBtn.onclick = () => {
      if (typeof _clearSettingsSearch === 'function') _clearSettingsSearch();
      if (searchInput && typeof searchInput.focus === 'function') searchInput.focus();
    };
  }
  if (errDismissBtn) {
    errDismissBtn.onclick = () => {
      if (typeof _clearSettingsErrorBanner === 'function') _clearSettingsErrorBanner();
    };
  }

  if (typeof _bindTvControls === 'function') _bindTvControls();

  const openPeersBtn = document.getElementById('setOpenPeersBtn');
  if (openPeersBtn) {
    openPeersBtn.onclick = () => {
      const peersApi = (typeof window !== 'undefined' && window && window.relaytvPeers) || null;
      if (peersApi && typeof peersApi.open === 'function') {
        suspendSettings(openPeersBtn);
        peersApi.open({manage:true});
      }
    };
  }

  const audioRefreshBtn = document.getElementById('setAudioRefreshBtn');
  if (audioRefreshBtn) {
    audioRefreshBtn.onclick = async () => {
      const audioDevEl = document.getElementById('setAudioDev');
      const curVal = audioDevEl ? audioDevEl.value : '';
      audioRefreshBtn.disabled = true;
      try {
        const res = await fetch('/devices?refresh=true');
        if (res && res.ok) {
          const devData = await res.json().catch(() => ({}));
          if (typeof _populateAudioDeviceSelect === 'function') {
            _populateAudioDeviceSelect(audioDevEl, devData, curVal);
          }
        }
      } catch (_e) {}
      finally {
        audioRefreshBtn.disabled = false;
      }
    };
  }

  const apiTokenInput = document.getElementById('setApiTokenInput');
  const apiTokenSaveBtn = document.getElementById('setApiTokenSaveBtn');
  const apiTokenClearBtn = document.getElementById('setApiTokenClearBtn');
  if (apiTokenSaveBtn) {
    apiTokenSaveBtn.onclick = async () => {
      const tok = String(apiTokenInput?.value || '').trim();
      const authApi = (typeof window !== 'undefined' && window && window.RelayTVClientAuth) || null;
      if (!tok || !authApi || typeof authApi.setToken !== 'function') return;
      authApi.setToken(tok);
      if (apiTokenInput) apiTokenInput.value = '';
      if (typeof _refreshApiTokenSettingsUi === 'function') await _refreshApiTokenSettingsUi();
    };
  }
  if (apiTokenClearBtn) {
    apiTokenClearBtn.onclick = async () => {
      const authApi = (typeof window !== 'undefined' && window && window.RelayTVClientAuth) || null;
      if (authApi && typeof authApi.clearToken === 'function') authApi.clearToken();
      if (apiTokenInput) apiTokenInput.value = '';
      if (typeof _refreshApiTokenSettingsUi === 'function') await _refreshApiTokenSettingsUi();
    };
  }

  const audioLangSel = document.getElementById('setAudioLang');
  const audioLangCustom = document.getElementById('setAudioLangCustom');
  const subsSel = document.getElementById('setSubs');
  const subsCustom = document.getElementById('setSubsCustom');
  if (audioLangSel) audioLangSel.onchange = () => _syncMediaLangCustomVisibility(audioLangSel, audioLangCustom);
  if (subsSel) subsSel.onchange = () => _syncMediaLangCustomVisibility(subsSel, subsCustom);

  const jfAudioPreset = document.getElementById('setJfAudioLangPreset');
  const jfAudioInput = document.getElementById('setJfAudioLang');
  const jfSubPreset = document.getElementById('setJfSubLangPreset');
  const jfSubInput = document.getElementById('setJfSubLang');
  if (jfAudioPreset && jfAudioInput) {
    jfAudioPreset.onchange = () => {
      const sel = String(jfAudioPreset.value || '').trim().toLowerCase();
      if (sel === 'custom') {
        if (jfAudioInput.classList) jfAudioInput.classList.remove('hidden');
        if (typeof jfAudioInput.focus === 'function') jfAudioInput.focus();
      } else {
        jfAudioInput.value = sel;
        if (jfAudioInput.classList) jfAudioInput.classList.add('hidden');
      }
      if (typeof _recomputeSettingsDirty === 'function' && __settingsBaseline !== null) _recomputeSettingsDirty();
    };
  }
  if (jfSubPreset && jfSubInput) {
    jfSubPreset.onchange = () => {
      const sel = String(jfSubPreset.value || '').trim().toLowerCase();
      if (sel === 'custom') {
        if (jfSubInput.classList) jfSubInput.classList.remove('hidden');
        if (typeof jfSubInput.focus === 'function') jfSubInput.focus();
      } else {
        jfSubInput.value = sel;
        if (jfSubInput.classList) jfSubInput.classList.add('hidden');
      }
      if (typeof _recomputeSettingsDirty === 'function' && __settingsBaseline !== null) _recomputeSettingsDirty();
    };
  }

  const weatherCityInput = document.getElementById('setWeatherCity');
  const weatherFindBtn = document.getElementById('setWeatherFindBtn');
  const weatherCandidatesEl = document.getElementById('setWeatherCandidates');
  const idleQrSize = document.getElementById('setIdleQrSize');
  const idleQrSizeVal = document.getElementById('setIdleQrSizeVal');
  const jfApplyBtn = document.getElementById('setJfApplyBtn');
  const jfApplyMsg = document.getElementById('setJfApplyResult');
  const jfCacheClearBtn = document.getElementById('setJfCacheClearBtn');
  const jfCacheClearMsg = document.getElementById('setJfCacheClearResult');
  const jfSharedCast = document.getElementById('setJfSharedCastEnabled');
  if (jfSharedCast) jfSharedCast.onchange = syncJellyfinAuthModeUi;
  const plexApplyBtn = document.getElementById('setPlexApplyBtn');
  const plexTestBtn = document.getElementById('setPlexTestBtn');
  const plexLinkBtn = document.getElementById('setPlexLinkBtn');
  const plexLinkUrl = document.getElementById('setPlexLinkUrl');
  const plexPollBtn = document.getElementById('setPlexPollBtn');
  const plexCancelBtn = document.getElementById('setPlexCancelBtn');
  const plexUnlinkBtn = document.getElementById('setPlexUnlinkBtn');
  const plexApplyMsg = document.getElementById('setPlexApplyResult');
  const plexAccountStatus = document.getElementById('setPlexAccountStatus');
  const seerrApplyBtn = document.getElementById('setSeerrApplyBtn');
  const seerrTestBtn = document.getElementById('setSeerrTestBtn');
  const seerrApplyMsg = document.getElementById('setSeerrApplyResult');
  const seerrRequestMode = document.getElementById('setSeerrRequestMode');
  const ytUploadBtn = document.getElementById('setYtCookiesUploadBtn');
  const ytClearBtn = document.getElementById('setYtCookiesClearBtn');
  const ytCookiesFile = document.getElementById('setYtCookiesFile');
  const ytCookiesState = document.getElementById('setYtCookiesState');
  const browseProbeBtn = document.getElementById('setBrowseProbeBtn');
  const browseAddServerBtn = document.getElementById('setBrowseAddServerBtn');
  const browseFormType = document.getElementById('setBrowseFormType');
  const browseFormSaveBtn = document.getElementById('setBrowseFormSaveBtn');
  const browseFormCancelBtn = document.getElementById('setBrowseFormCancelBtn');

  if (seerrRequestMode) seerrRequestMode.onchange = syncSeerrRequestModeUi;
  if (browseFormType) browseFormType.onchange = _syncBrowseServerFormFields;
  if (browseAddServerBtn) browseAddServerBtn.onclick = () => _openBrowseServerForm(null);
  if (browseFormCancelBtn) browseFormCancelBtn.onclick = _closeBrowseServerForm;
  if (browseProbeBtn) browseProbeBtn.onclick = async () => {
    browseProbeBtn.disabled = true;
    _setBrowseActionMsg(_tt('browse.jellyfin.probing_servers', null, 'Probing servers…'), '');
    try {
      const r = await fetch('/browse/servers/probe', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({}),
      });
      const j = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(j.detail || `HTTP ${r.status}`);
      await _refreshBrowseServersSettings();
      const results = Array.isArray(j.results) ? j.results : [];
      const upCount = results.filter(x => x && x.connected).length;
      _setBrowseActionMsg(
        _tt('browse.jellyfin.probed_servers_summary', {count: results.length, reachable: upCount}, `Probed ${results.length} server${results.length === 1 ? '' : 's'} · ${upCount} reachable.`),
        upCount > 0 ? 'ok' : 'err',
      );
    } catch (err) {
      _setBrowseActionMsg(err && err.message ? err.message : _tt('browse.jellyfin.probe_failed', null, 'Probe failed.'), 'err');
    } finally {
      browseProbeBtn.disabled = false;
    }
  };
  if (browseFormSaveBtn) browseFormSaveBtn.onclick = async () => {
    const idVal = String(document.getElementById('setBrowseFormId')?.value || '').trim();
    const typeVal = String(document.getElementById('setBrowseFormType')?.value || 'jellyfin').trim().toLowerCase();
    const nameVal = String(document.getElementById('setBrowseFormName')?.value || '').trim();
    const urlVal = String(document.getElementById('setBrowseFormUrl')?.value || '').trim();
    const userVal = String(document.getElementById('setBrowseFormUsername')?.value || '').trim();
    const passVal = String(document.getElementById('setBrowseFormPassword')?.value || '');
    const keyVal = String(document.getElementById('setBrowseFormApiKey')?.value || '').trim();
    const uidVal = String(document.getElementById('setBrowseFormUserId')?.value || '').trim();
    const tokVal = String(document.getElementById('setBrowseFormToken')?.value || '').trim();
    if (!urlVal) {
      _setBrowseActionMsg(_tt('settings.server_url_required', null, 'Server URL is required.'), 'err');
      return;
    }
    const body = {
      type: typeVal,
      name: nameVal,
      server_url: urlVal,
      enabled: true,
      username: userVal,
      user_id: uidVal,
    };
    if (idVal) body.id = idVal;
    if (passVal) body.password = passVal;
    if (keyVal) body.api_key = keyVal;
    if (tokVal) body.token = tokVal;
    browseFormSaveBtn.disabled = true;
    try {
      const r = await fetch('/browse/servers', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify(body),
      });
      const j = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(j.detail || `HTTP ${r.status}`);
      _closeBrowseServerForm();
      await _refreshBrowseServersSettings();
      const srv = j.server || {};
      const srvName = srv.name || _tt('browse.jellyfin.server_fallback', null, 'server');
      _setBrowseActionMsg(_tt('browse.jellyfin.saved_server_named', {name: srvName}, `Saved ${srvName}.`), 'ok');
    } catch (err) {
      _setBrowseActionMsg(err && err.message ? err.message : _tt('browse.jellyfin.save_server_failed', null, 'Failed to save server.'), 'err');
    } finally {
      browseFormSaveBtn.disabled = false;
    }
  };

  function setYtCookiesStatus(text, cls){
    if (!ytCookiesState) return;
    ytCookiesState.classList.remove('ok', 'err');
    if (cls) ytCookiesState.classList.add(cls);
    ytCookiesState.textContent = text || '';
  }

  let __weatherGeocodeSeq = 0;
  function clearWeatherCandidates(){
    if (!weatherCandidatesEl) return;
    if (typeof weatherCandidatesEl.replaceChildren === 'function') weatherCandidatesEl.replaceChildren();
    if (weatherCandidatesEl.classList) weatherCandidatesEl.classList.add('hidden');
  }
  async function runWeatherLookup(){
    const city = weatherCityInput?.value || '';
    clearWeatherCandidates();
    if (!city.trim()) {
      setWeatherLocationMeta(_tt('settings.weather_enter_city', null, 'Enter a city to search.'));
      return;
    }
    const reqSeq = ++__weatherGeocodeSeq;
    setWeatherLocationMeta(_tt('settings.looking_up_city', null, 'Looking up city…'));
    let list = [];
    try {
      if (typeof geocodeWeatherCandidates === 'function') {
        list = await geocodeWeatherCandidates(city, 5);
      } else if (typeof geocodeWeatherCity === 'function') {
        const single = await geocodeWeatherCity(city);
        if (single) list = [single];
      }
    } catch (_e) {
      list = [];
    }
    if (reqSeq !== __weatherGeocodeSeq) return;
    if (!list.length) {
      setWeatherLocationMeta(_tt('settings.city_not_found', null, 'City not found. Try adding state/country.'), 'err');
      return;
    }
    const first = list[0];
    setWeatherLocation(first.location_name, first.latitude, first.longitude);
    setWeatherLocationMeta(weatherLocationSummary(first.location_name, first.latitude, first.longitude));
    if (typeof _recomputeSettingsDirty === 'function' && __settingsBaseline !== null) _recomputeSettingsDirty();

    if (list.length > 1 && weatherCandidatesEl && typeof weatherCandidatesEl.appendChild === 'function' && typeof document.createElement === 'function') {
      const pillBtns = [];
      list.forEach((cand, idx) => {
        const pill = document.createElement('button');
        pill.type = 'button';
        pill.className = idx === 0 ? 'weatherCandidateBtn active' : 'weatherCandidateBtn';
        if (typeof pill.setAttribute === 'function') {
          pill.setAttribute('role', 'option');
          pill.setAttribute('aria-selected', idx === 0 ? 'true' : 'false');
        }
        pill.textContent = cand.location_name;
        pill.onclick = () => {
          setWeatherLocation(cand.location_name, cand.latitude, cand.longitude);
          setWeatherLocationMeta(weatherLocationSummary(cand.location_name, cand.latitude, cand.longitude));
          pillBtns.forEach((b, bIdx) => {
            if (b.classList) b.classList.toggle('active', bIdx === idx);
            if (typeof b.setAttribute === 'function') b.setAttribute('aria-selected', bIdx === idx ? 'true' : 'false');
          });
          if (typeof _recomputeSettingsDirty === 'function' && __settingsBaseline !== null) _recomputeSettingsDirty();
        };
        pillBtns.push(pill);
        weatherCandidatesEl.appendChild(pill);
      });
      if (weatherCandidatesEl.classList) weatherCandidatesEl.classList.remove('hidden');
    }
  }
  if (weatherFindBtn) weatherFindBtn.onclick = runWeatherLookup;
  if (weatherCityInput && typeof weatherCityInput.addEventListener === 'function') {
    weatherCityInput.addEventListener('keydown', (e) => {
      if (e.key === 'Enter') {
        e.preventDefault?.();
        runWeatherLookup();
      }
    });
    weatherCityInput.addEventListener('input', () => {
      clearWeatherCandidates();
    });
  }

  if (idleQrSize) {
    const syncQrSizeLabel = () => {
      const n = Number(idleQrSize.value || '168');
      const safe = Number.isFinite(n) ? Math.max(96, Math.min(280, Math.round(n))) : 168;
      if (idleQrSizeVal) idleQrSizeVal.textContent = `${safe}px`;
    };
    idleQrSize.addEventListener('input', syncQrSizeLabel);
    syncQrSizeLabel();
  }

  if (ytUploadBtn) ytUploadBtn.onclick = async () => {
    const file = ytCookiesFile?.files && ytCookiesFile.files[0] ? ytCookiesFile.files[0] : null;
    if (!file) {
      setYtCookiesStatus(_tt('settings.yt_cookies_choose_first', null, 'Choose a cookies.txt file first.'), 'err');
      return;
    }
    ytUploadBtn.disabled = true;
    setYtCookiesStatus(_tt('settings.yt_cookies_uploading', null, 'Uploading cookies.txt…'));
    try {
      const text = await file.text();
      const r = await fetch('/settings/youtube/cookies', {
        method:'POST',
        headers:{'Content-Type':'application/json'},
        body: JSON.stringify({cookies_text: text, filename: file.name || ''})
      });
      const j = await r.json().catch(() => ({}));
      if (!r.ok) {
        const detail = String((j && j.detail) || `HTTP ${r.status}`);
        setYtCookiesStatus(_tt('settings.yt_cookies_upload_failed', {error: detail}, `Upload failed: ${detail}`), 'err');
        return;
      }
      setYtCookiesStatus(_tt('settings.yt_cookies_uploaded', null, 'cookies.txt uploaded and applied.'), 'ok');
      if (ytCookiesFile?.files?.[0] === file) ytCookiesFile.value = '';
      await loadSettingsUi({preserveDirty: true});
    } catch (e) {
      const detail = e && e.message ? e.message : String(e);
      setYtCookiesStatus(_tt('settings.yt_cookies_upload_failed', {error: detail}, `Upload failed: ${detail}`), 'err');
    } finally {
      ytUploadBtn.disabled = false;
    }
  };

  if (ytClearBtn) ytClearBtn.onclick = async () => {
    if (!window.confirm(ytClearBtn.textContent.trim() + '?')) return;
    ytClearBtn.disabled = true;
    setYtCookiesStatus(_tt('settings.yt_cookies_clearing', null, 'Clearing cookies configuration…'));
    try {
      const r = await fetch('/settings/youtube/cookies/clear', {method:'POST'});
      const j = await r.json().catch(() => ({}));
      if (!r.ok) {
        const detail = String((j && j.detail) || `HTTP ${r.status}`);
        setYtCookiesStatus(_tt('settings.yt_cookies_clear_failed', {error: detail}, `Clear failed: ${detail}`), 'err');
        return;
      }
      setYtCookiesStatus(_tt('settings.yt_cookies_cleared', null, 'cookies.txt configuration cleared.'), 'ok');
      await loadSettingsUi({preserveDirty: true});
    } catch (e) {
      const detail = e && e.message ? e.message : String(e);
      setYtCookiesStatus(_tt('settings.yt_cookies_clear_failed', {error: detail}, `Clear failed: ${detail}`), 'err');
    } finally {
      ytClearBtn.disabled = false;
    }
  };

  // POST /settings merges a patch. An unrelated edit must never replay
  // provider access, server identity or attribution from an older form.
  function providerEdits(payload, submitted, baseline = __settingsBaseline){
    const fields = {
      iptv_enabled:'setIptvEnabled',
      jellyfin_enabled:'setJfEnabled', jellyfin_server_url:'setJfServerUrl',
      jellyfin_auth_mode:'setJfSharedCastEnabled', jellyfin_cast_watch_attribution:'setJfCastWatchAttribution',
      jellyfin_username:'setJfUsername', jellyfin_user_id:'setJfUserId',
      jellyfin_audio_lang:'setJfAudioLang', jellyfin_sub_lang:'setJfSubLang',
      jellyfin_playback_mode:'setJfPlaybackMode',
      plex_enabled:'setPlexEnabled', plex_playback_mode:'setPlexPlaybackMode', plex_max_bitrate:'setPlexMaxBitrate',
      seerr_enabled:'setSeerrEnabled', seerr_server_url:'setSeerrServerUrl',
      seerr_request_mode:'setSeerrRequestMode', seerr_request_user_id:'setSeerrRequestUser',
    };
    const edited = id => !baseline || !Object.hasOwn(baseline, id) || submitted[id] !== baseline[id];
    // The server clears omitted identity fields on origin changes and
    // interprets a new Jellyfin key without an auth mode as shared casting.
    const login = ['jellyfin_server_url', 'jellyfin_auth_mode', 'jellyfin_username', 'jellyfin_user_id'];
    const keepLogin = login.some(key => edited(fields[key]))
      || (payload.jellyfin_enabled && edited('setJfEnabled'))
      || Object.hasOwn(payload, 'jellyfin_password') || Object.hasOwn(payload, 'jellyfin_api_key');
    const keepSeerrUrl = (payload.seerr_enabled && edited('setSeerrEnabled')) || !!payload.seerr_api_key;
    for (const [key, id] of Object.entries(fields)) {
      if (keepLogin && login.includes(key)) continue;
      if (keepSeerrUrl && key === 'seerr_server_url') continue;
      if (!edited(id)) delete payload[key];
    }
  }

  async function applyJellyfinOnly(){
    const submitted = _snapshotSettingsControls();
    if (jfApplyMsg) {
      jfApplyMsg.classList.remove('ok', 'err');
      jfApplyMsg.textContent = '';
    }
    const jfEnabled = !!document.getElementById('setJfEnabled')?.checked;
    const jfServer = (document.getElementById('setJfServerUrl')?.value || '').trim();
    const jfAuthMode = document.getElementById('setJfSharedCastEnabled')?.checked ? 'shared_api_key' : 'user_login';
    const jfCastAttrRaw = String(document.getElementById('setJfCastWatchAttribution')?.value || 'initiating_user').trim().toLowerCase();
    const jfCastAttr = jfCastAttrRaw === 'off' ? 'off' : 'initiating_user';
    const jfApiKey = (document.getElementById('setJfApiKey')?.value || '').trim();
    const jfClearApiKey = !!document.getElementById('setJfClearApiKey')?.checked;
    const jfApiKeyConfigured = (document.getElementById('setJfApiKeyState')?.getAttribute('data-configured') || '') === '1';
    const jfUser = (document.getElementById('setJfUsername')?.value || '').trim();
    const jfUserId = (document.getElementById('setJfUserId')?.value || '').trim();
    const jfPass = (document.getElementById('setJfPassword')?.value || '').trim();
    const jfClearPw = !!document.getElementById('setJfClearPassword')?.checked;
    const jfPwConfigured = (document.getElementById('setJfPasswordState')?.getAttribute('data-configured') || '') === '1';
    const jfAudioLang = (document.getElementById('setJfAudioLang')?.value || '').trim().toLowerCase();
    const jfSubLang = (document.getElementById('setJfSubLang')?.value || '').trim().toLowerCase();
    const jfPlaybackMode = (document.getElementById('setJfPlaybackMode')?.value || 'auto').trim().toLowerCase();

    const jfError = jellyfinCredentialsError({
      enabled: jfEnabled, server: jfServer, shared: jfAuthMode === 'shared_api_key',
      apiKey: jfApiKey, clearApiKey: jfClearApiKey, apiKeyConfigured: jfApiKeyConfigured,
      user: jfUser, password: jfPass, clearPassword: jfClearPw, passwordConfigured: jfPwConfigured,
    });
    if (jfError) {
      if (jfApplyMsg) { jfApplyMsg.classList.add('err'); jfApplyMsg.textContent = jfError; }
      return;
    }

    const payload = {
      jellyfin_enabled: jfEnabled,
      jellyfin_server_url: jfServer,
      jellyfin_auth_mode: jfAuthMode,
      jellyfin_cast_watch_attribution: jfCastAttr,
      jellyfin_username: jfUser,
      jellyfin_user_id: jfUserId,
      jellyfin_audio_lang: jfAudioLang,
      jellyfin_sub_lang: jfSubLang,
      jellyfin_playback_mode: (jfPlaybackMode === 'direct' || jfPlaybackMode === 'transcode') ? jfPlaybackMode : 'auto',
      apply_now: true
    };
    if (jfApiKey || jfClearApiKey) payload.jellyfin_api_key = jfClearApiKey ? '' : jfApiKey;
    if (jfPass || jfClearPw) payload.jellyfin_password = jfClearPw ? '' : jfPass;

    // Explicit Apply reconnects even when the saved credentials are unchanged.
    if (jfApplyBtn) jfApplyBtn.disabled = true;
    try {
      const r = await fetch('/settings', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify(payload)});
      if (!r.ok) {
        if (jfApplyMsg) {
          jfApplyMsg.classList.add('err');
          jfApplyMsg.textContent = _tt('settings.apply_failed', null, 'Apply failed.');
        }
        return;
      }
      const body = await r.json().catch(() => ({}));
      const failed = Array.isArray(body.live_apply_failed) ? body.live_apply_failed : [];
      if (failed.length) {
        if (jfApplyMsg) {
          jfApplyMsg.classList.add('err');
          jfApplyMsg.textContent = `Apply failed: ${failed.join(', ')}`;
        }
      } else {
        if (jfApplyMsg) {
          jfApplyMsg.classList.add('ok');
          jfApplyMsg.textContent = _tt('settings.jellyfin_applied', null, 'Jellyfin settings applied.');
        }
      }
      await loadSettingsUi({
        preserveDirty: true, submitted,
        resetIds: [
          'setJfEnabled', 'setJfServerUrl', 'setJfSharedCastEnabled',
          'setJfCastWatchAttribution', 'setJfApiKey', 'setJfClearApiKey', 'setJfUsername',
          'setJfUserId', 'setJfPassword', 'setJfClearPassword', 'setJfAudioLang',
          'setJfSubLang', 'setJfPlaybackMode',
        ],
      });
    } catch (_e) {
      if (jfApplyMsg) {
        jfApplyMsg.classList.add('err');
        jfApplyMsg.textContent = _tt('settings.apply_failed', null, 'Apply failed.');
      }
    } finally {
      if (jfApplyBtn) jfApplyBtn.disabled = false;
    }
  }

  if (jfApplyBtn) jfApplyBtn.onclick = applyJellyfinOnly;

  function setPlexMessage(text, cls){
    if (!plexApplyMsg) return;
    plexApplyMsg.classList.remove('ok', 'err');
    if (cls) plexApplyMsg.classList.add(cls);
    plexApplyMsg.textContent = text || '';
  }

  async function selectPlexServerIfChanged(machineId){
    const serverSelect = document.getElementById('setPlexServer');
    const selectedMachineId = String(serverSelect?.getAttribute('data-selected-machine-id') || '').trim();
    if (!machineId || machineId === selectedMachineId) return false;
    const response = await fetch('/integrations/plex/server', {
      method:'POST',
      headers:{'Content-Type':'application/json'},
      body:JSON.stringify({machine_id:machineId}),
    });
    const body = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(_plexErrorMessage(body, response.status));
    if (serverSelect) serverSelect.setAttribute('data-selected-machine-id', machineId);
    return true;
  }

  async function applyPlexOnly(){
    const submitted = _snapshotSettingsControls();
    const enabled = !!document.getElementById('setPlexEnabled')?.checked;
    const machineId = String(document.getElementById('setPlexServer')?.value || '').trim();
    const playbackMode = String(document.getElementById('setPlexPlaybackMode')?.value || 'auto').trim().toLowerCase();
    const maxBitrate = Number(document.getElementById('setPlexMaxBitrate')?.value || '0');
    // The restart decision uses the presence of Plex settings in the patch.
    const payload = {
      plex_enabled:enabled,
      plex_playback_mode:['direct', 'transcode'].includes(playbackMode) ? playbackMode : 'auto',
      plex_max_bitrate:[4000, 8000, 12000, 20000].includes(maxBitrate) ? maxBitrate : 0,
      apply_now:true,
    };
    if (plexApplyBtn) plexApplyBtn.disabled = true;
    if (plexTestBtn) plexTestBtn.disabled = true;
    setPlexMessage(_tt('browse.plex.applying_settings', null, 'Applying Plex settings…'));
    try {
      await selectPlexServerIfChanged(machineId);
      const settingsResponse = await fetch('/settings', {
        method:'POST',
        headers:{'Content-Type':'application/json'},
        body:JSON.stringify(payload),
      });
      const settingsBody = await settingsResponse.json().catch(() => ({}));
      if (!settingsResponse.ok) throw new Error(_plexErrorMessage(settingsBody, settingsResponse.status));
      if (settingsBody.apply_performed && settingsBody.apply_succeeded === false) {
        setPlexMessage(_tt('browse.plex.settings_saved_restart_failed', null, 'Plex settings saved, but current playback could not be restarted.'), 'err');
        return false;
      }
      await loadSettingsUi({
        preserveDirty: true, submitted,
        resetIds: ['setPlexEnabled', 'setPlexServer', 'setPlexPlaybackMode', 'setPlexMaxBitrate'],
      });
      setPlexMessage(
        enabled
          ? _tt('browse.plex.settings_applied', null, 'Plex settings applied.')
          : _tt('browse.plex.settings_disabled', null, 'Plex disabled.'),
        'ok',
      );
      return true;
    } catch (error) {
      setPlexMessage(error && error.message ? error.message : _tt('browse.plex.apply_failed', null, 'Plex apply failed.'), 'err');
      return false;
    } finally {
      if (plexApplyBtn) plexApplyBtn.disabled = false;
      if (plexTestBtn) plexTestBtn.disabled = false;
    }
  }

  if (plexApplyBtn) plexApplyBtn.onclick = applyPlexOnly;

  async function pollPlexFlowOnce(pollOpts){
    if (!__plexLinkFlowId || __plexPollInFlight) return false;
    const silentWaiting = !!(pollOpts && pollOpts.silentWaiting);
    __plexPollInFlight = true;
    if (plexPollBtn && !silentWaiting) plexPollBtn.disabled = true;
    if (!silentWaiting) {
      setPlexMessage(_tt('browse.plex.checking_authorization', null, 'Checking Plex authorization…'));
    }
    try {
      const response = await fetch('/integrations/plex/auth/poll', {
        method:'POST',
        headers:{'Content-Type':'application/json'},
        body:JSON.stringify({flow_id:__plexLinkFlowId}),
      });
      const body = await response.json().catch(() => ({}));
      if (!response.ok) {
        if (typeof _stopPlexAutoPoll === 'function') _stopPlexAutoPoll();
        throw new Error(_plexErrorMessage(body, response.status));
      }
      if (!body.linked) {
        if (!silentWaiting) {
          setPlexMessage(_tt('browse.plex.still_waiting_approval', null, 'Still waiting for approval on Plex.'), '');
        }
        return false;
      }
      __plexLinkFlowId = '';
      if (typeof _stopPlexAutoPoll === 'function') _stopPlexAutoPoll();
      if (plexLinkUrl) plexLinkUrl.href = '#';
      await loadSettingsUi({preserveDirty: true, resetIds: ['setPlexServer']});
      setPlexMessage(_tt('browse.plex.account_linked_choose_server', null, 'Plex account linked. Choose a library server.'), 'ok');
      return true;
    } catch (error) {
      setPlexMessage(error && error.message ? error.message : _tt('browse.plex.link_finish_failed', null, 'Could not finish Plex linking.'), 'err');
      return false;
    } finally {
      __plexPollInFlight = false;
      if (plexPollBtn) plexPollBtn.disabled = false;
    }
  }

  if (plexLinkBtn) plexLinkBtn.onclick = async () => {
    plexLinkBtn.disabled = true;
    setPlexMessage(_tt('browse.plex.starting_link', null, 'Starting secure Plex link…'));
    try {
      const response = await fetch('/integrations/plex/auth/start', {method:'POST'});
      const body = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(_plexErrorMessage(body, response.status));
      __plexLinkFlowId = String(body.flow_id || '');
      const linkUrl = String(body.link_url || '').trim();
      if (!__plexLinkFlowId || !/^https?:\/\//i.test(linkUrl)) {
        throw new Error(_tt('browse.plex.incomplete_link_response', null, 'Plex returned an incomplete link response.'));
      }
      if (plexLinkUrl) {
        plexLinkUrl.href = linkUrl;
        plexLinkUrl.classList.remove('hidden');
      }
      if (plexPollBtn) plexPollBtn.classList.remove('hidden');
      if (plexCancelBtn) plexCancelBtn.classList.remove('hidden');
      plexLinkBtn.classList.add('hidden');
      if (typeof _syncSettingsProgressiveDisclosure === 'function') _syncSettingsProgressiveDisclosure();
      if (plexAccountStatus) plexAccountStatus.textContent = _tt('settings.plex_approve_hint', null, 'Open Plex and approve RelayTV — status updates automatically (or choose Check link).');
      setPlexMessage(_tt('browse.plex.link_ready', null, 'Plex link is ready.'), 'ok');
      if (typeof _startPlexAutoPoll === 'function') _startPlexAutoPoll(pollPlexFlowOnce);
    } catch (error) {
      setPlexMessage(error && error.message ? error.message : _tt('browse.plex.link_start_failed', null, 'Could not start Plex linking.'), 'err');
    } finally {
      plexLinkBtn.disabled = false;
    }
  };

  if (plexPollBtn) plexPollBtn.onclick = () => pollPlexFlowOnce({silentWaiting: false});

  if (plexCancelBtn) plexCancelBtn.onclick = async () => {
    if (!__plexLinkFlowId) return;
    plexCancelBtn.disabled = true;
    try {
      const response = await fetch('/integrations/plex/auth/cancel', {
        method:'POST',
        headers:{'Content-Type':'application/json'},
        body:JSON.stringify({flow_id:__plexLinkFlowId}),
      });
      const body = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(_plexErrorMessage(body, response.status));
      __plexLinkFlowId = '';
      if (typeof _stopPlexAutoPoll === 'function') _stopPlexAutoPoll();
      if (plexLinkUrl) plexLinkUrl.href = '#';
      await loadSettingsUi({preserveDirty: true, resetIds: ['setPlexServer']});
      setPlexMessage(_tt('browse.plex.link_cancelled', null, 'Plex link cancelled.'));
    } catch (error) {
      setPlexMessage(error && error.message ? error.message : _tt('browse.plex.link_cancel_failed', null, 'Could not cancel Plex linking.'), 'err');
    } finally {
      plexCancelBtn.disabled = false;
    }
  };

  if (plexUnlinkBtn) plexUnlinkBtn.onclick = async () => {
    if (!window.confirm(plexUnlinkBtn.textContent.trim() + '?')) return;
    plexUnlinkBtn.disabled = true;
    setPlexMessage(_tt('browse.plex.unlinking_account', null, 'Removing the linked Plex account…'));
    try {
      const response = await fetch('/integrations/plex/disconnect', {method:'POST'});
      const body = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(_plexErrorMessage(body, response.status));
      __plexLinkFlowId = '';
      if (typeof _stopPlexAutoPoll === 'function') _stopPlexAutoPoll();
      if (plexLinkUrl) plexLinkUrl.href = '#';
      await loadSettingsUi({preserveDirty: true, resetIds: ['setPlexServer']});
      setPlexMessage(_tt('browse.plex.account_unlinked', null, 'Plex account unlinked.'), 'ok');
    } catch (error) {
      setPlexMessage(error && error.message ? error.message : _tt('browse.plex.unlink_failed', null, 'Could not unlink Plex.'), 'err');
    } finally {
      plexUnlinkBtn.disabled = false;
    }
  };

  if (plexTestBtn) plexTestBtn.onclick = async () => {
    plexTestBtn.disabled = true;
    setPlexMessage(_tt('browse.plex.testing_server', null, 'Testing the selected Plex server…'));
    try {
      const response = await fetch('/integrations/plex/test', {method:'POST'});
      const body = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(_plexErrorMessage(body, response.status));
      await loadSettingsUi({preserveDirty: true});
      setPlexMessage(
        body.version
          ? _tt('browse.plex.connected_pms_version', {version: body.version}, `Connected to PMS ${body.version}.`)
          : _tt('browse.plex.connected_dot', null, 'Connected.'),
        'ok',
      );
    } catch (error) {
      setPlexMessage(error && error.message ? error.message : _tt('browse.plex.server_test_failed', null, 'Plex server test failed.'), 'err');
    } finally {
      plexTestBtn.disabled = false;
    }
  };

  async function applySeerrOnly(){
    const submitted = _snapshotSettingsControls();
    if (seerrApplyMsg) { seerrApplyMsg.classList.remove('ok', 'err'); seerrApplyMsg.textContent = ''; }
    const enabled = !!document.getElementById('setSeerrEnabled')?.checked;
    const serverUrl = String(document.getElementById('setSeerrServerUrl')?.value || '').trim();
    const apiKey = String(document.getElementById('setSeerrApiKey')?.value || '').trim();
    const clearKey = !!document.getElementById('setSeerrClearApiKey')?.checked;
    const keyConfigured = document.getElementById('setSeerrApiKeyState')?.getAttribute('data-configured') === '1';
    const requestMode = String(document.getElementById('setSeerrRequestMode')?.value || 'disabled');
    const requestUserRaw = String(document.getElementById('setSeerrRequestUser')?.value || '').trim();
    if (enabled && !serverUrl) { if (seerrApplyMsg) { seerrApplyMsg.classList.add('err'); seerrApplyMsg.textContent = _tt('settings.seerr_url_required', null, 'Seerr server URL is required.'); } return false; }
    if (enabled && requestMode !== 'caller_session' && !apiKey && (!keyConfigured || clearKey)) { if (seerrApplyMsg) { seerrApplyMsg.classList.add('err'); seerrApplyMsg.textContent = _tt('settings.seerr_key_required', null, 'Seerr API key is required for shared browsing.'); } return false; }
    const payload = {
      seerr_enabled: enabled,
      seerr_server_url: serverUrl,
      seerr_request_mode: requestMode,
      seerr_request_user_id: requestUserRaw ? Number(requestUserRaw) : null,
      apply_now: false,
    };
    if (apiKey) payload.seerr_api_key = apiKey;
    if (clearKey) payload.seerr_api_key_clear = true;
    providerEdits(payload, submitted);
    if (seerrApplyBtn) seerrApplyBtn.disabled = true;
    if (seerrTestBtn) seerrTestBtn.disabled = true;
    try {
      const response = await fetch('/settings', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(payload)});
      const body = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(_seerrErrorMessage(body, response.status));
      const message = enabled
        ? _tt('browse.seerr.settings_applied', null, 'Seerr settings applied.')
        : _tt('browse.seerr.settings_disabled', null, 'Seerr disabled.');
      await loadSettingsUi({
        preserveDirty: true, submitted,
        resetIds: [
          'setSeerrEnabled', 'setSeerrServerUrl', 'setSeerrApiKey',
          'setSeerrClearApiKey', 'setSeerrRequestMode', 'setSeerrRequestUser',
        ],
      });
      if (seerrApplyMsg) { seerrApplyMsg.classList.add('ok'); seerrApplyMsg.textContent = message; }
      return true;
    } catch (error) {
      if (seerrApplyMsg) { seerrApplyMsg.classList.add('err'); seerrApplyMsg.textContent = error && error.message ? error.message : _tt('browse.seerr.apply_failed', null, 'Seerr apply failed.'); }
      return false;
    } finally {
      if (seerrApplyBtn) seerrApplyBtn.disabled = false;
      if (seerrTestBtn) seerrTestBtn.disabled = false;
    }
  }

  if (seerrApplyBtn) seerrApplyBtn.onclick = applySeerrOnly;
  if (seerrTestBtn) seerrTestBtn.onclick = async () => {
    seerrTestBtn.disabled = true;
    if (seerrApplyBtn) seerrApplyBtn.disabled = true;
    if (seerrApplyMsg) { seerrApplyMsg.classList.remove('ok', 'err'); seerrApplyMsg.textContent = ''; }
    try {
      const testResponse = await fetch('/integrations/seerr/test', {method:'POST'});
      const testBody = await testResponse.json().catch(() => ({}));
      if (!testResponse.ok) throw new Error(_seerrErrorMessage(testBody, testResponse.status));
      const identity = testBody.identity || {};
      const who = identity.display_name || identity.username;
      const message = who
        ? _tt('browse.seerr.connected_as', {user: who}, `Connected as ${who}.`)
        : _tt('browse.seerr.connected_dot', null, 'Connected.');
      if (seerrApplyMsg) { seerrApplyMsg.classList.add('ok'); seerrApplyMsg.textContent = message; }
    } catch (error) {
      if (seerrApplyMsg) { seerrApplyMsg.classList.add('err'); seerrApplyMsg.textContent = error.message; }
    } finally {
      seerrTestBtn.disabled = false;
      if (seerrApplyBtn) seerrApplyBtn.disabled = false;
    }
  };

  async function clearJellyfinCatalogCache(){
    if (!window.confirm(jfCacheClearBtn.textContent.trim() + '?')) return;
    if (jfCacheClearMsg) {
      jfCacheClearMsg.classList.remove('ok', 'err');
      jfCacheClearMsg.textContent = '';
    }
    if (jfCacheClearBtn) jfCacheClearBtn.disabled = true;
    try {
      const r = await fetch('/integrations/jellyfin/catalog/cache_clear', {method:'POST'});
      if (!r.ok) {
        if (jfCacheClearMsg) {
          jfCacheClearMsg.classList.add('err');
          jfCacheClearMsg.textContent = _tt('settings.cache_clear_failed', null, 'Cache clear failed.');
        }
        return;
      }
      if (jfCacheClearMsg) {
        jfCacheClearMsg.classList.add('ok');
        jfCacheClearMsg.textContent = _tt('settings.catalog_cache_cleared', null, 'Catalog cache cleared.');
      }
      await loadSettingsUi({preserveDirty: true});
    } catch (_e) {
      if (jfCacheClearMsg) {
        jfCacheClearMsg.classList.add('err');
        jfCacheClearMsg.textContent = _tt('settings.cache_clear_failed', null, 'Cache clear failed.');
      }
    } finally {
      if (jfCacheClearBtn) jfCacheClearBtn.disabled = false;
    }
  }

  if (jfCacheClearBtn) jfCacheClearBtn.onclick = clearJellyfinCatalogCache;

  let __settingsSaveInFlight = false;
  async function _submitSettingsSave(){
    if (__settingsSaveInFlight || !__settingsBaseline) return false;
    const submitted = _snapshotSettingsControls();
    const baseline = __settingsBaseline;
    __settingsSaveInFlight = true;
    if (saveBtn) saveBtn.disabled = true;
    const panel = document.getElementById('settingsTabPanel');
    if (panel) panel.inert = true;
    if (typeof _clearSettingsErrorBanner === 'function') _clearSettingsErrorBanner();

    const failValidation = (msg, focusId) => {
      if (panel) panel.inert = false;
      if (typeof _showSettingsError === 'function' && document.getElementById('settingsErrorBanner')) {
        _showSettingsError(msg, focusId);
      } else if (typeof alert === 'function') {
        alert(msg);
      }
      return false;
    };

    try {
      const deviceName = (document.getElementById('setDeviceName')?.value || '').trim();
      const audioDev = document.getElementById('setAudioDev')?.value || '';
      const qual = document.getElementById('setQuality')?.value || '';
      const ytUseInvidious = !!document.getElementById('setYtUseInvidious')?.checked;
      const ytInvidiousBase = (document.getElementById('setYtInvidiousBase')?.value || '').trim();
      const ytdlpAutoUpdate = !!document.getElementById('setYtdlpAutoUpdate')?.checked;
      const audioLang = (typeof _readMediaLangField === 'function')
        ? _readMediaLangField(document.getElementById('setAudioLang'), document.getElementById('setAudioLangCustom'))
        : '';
      const subs = (typeof _readMediaLangField === 'function')
        ? _readMediaLangField(document.getElementById('setSubs'), document.getElementById('setSubsCustom'))
        : '';
      const cecEnabled = !!document.getElementById('setCecEnabled')?.checked;
      const tvTakeoverEnabled = document.getElementById('setTvTakeoverEnabled')?.checked !== false;
      const tvPauseOnInputChange = document.getElementById('setTvPauseOnInputChange')?.checked !== false;
      const tvAutoResumeOnReturn = !!document.getElementById('setTvAutoResumeOnReturn')?.checked;
      const idleDashboardEnabled = document.getElementById('setIdleDashboardEnabled')?.checked !== false;
      const idleNotificationsEnabled = document.getElementById('setIdleNotificationsEnabled')?.checked !== false;
      const idleQrEnabled = !!document.getElementById('setIdleQrEnabled')?.checked;
      const idleQrSize = Number(document.getElementById('setIdleQrSize')?.value || '168');
      const idleQrSizeSafe = Number.isFinite(idleQrSize) ? Math.max(96, Math.min(280, Math.round(idleQrSize))) : 168;
      const weatherDays = Number(document.getElementById('setWeatherDays')?.value || '7');
      const uploadMaxSize = Number(document.getElementById('setUploadMaxSize')?.value || '5');
      const uploadRetentionHours = Number(document.getElementById('setUploadRetentionHours')?.value || '24');
      const jfEnabled = !!document.getElementById('setJfEnabled')?.checked;
      const jfServer = (document.getElementById('setJfServerUrl')?.value || '').trim();
      const jfAuthMode = document.getElementById('setJfSharedCastEnabled')?.checked ? 'shared_api_key' : 'user_login';
      const jfCastAttrRaw = String(document.getElementById('setJfCastWatchAttribution')?.value || 'initiating_user').trim().toLowerCase();
      const jfCastAttr = jfCastAttrRaw === 'off' ? 'off' : 'initiating_user';
      const jfApiKey = (document.getElementById('setJfApiKey')?.value || '').trim();
      const jfClearApiKey = !!document.getElementById('setJfClearApiKey')?.checked;
      const jfApiKeyConfigured = (document.getElementById('setJfApiKeyState')?.getAttribute('data-configured') || '') === '1';
      const jfUser = (document.getElementById('setJfUsername')?.value || '').trim();
      const jfUserId = (document.getElementById('setJfUserId')?.value || '').trim();
      const jfPass = (document.getElementById('setJfPassword')?.value || '').trim();
      const jfClearPw = !!document.getElementById('setJfClearPassword')?.checked;
      const jfPwConfigured = (document.getElementById('setJfPasswordState')?.getAttribute('data-configured') || '') === '1';
      const jfAudioLang = (document.getElementById('setJfAudioLang')?.value || '').trim().toLowerCase();
      const jfSubLang = (document.getElementById('setJfSubLang')?.value || '').trim().toLowerCase();
      const jfPlaybackMode = (document.getElementById('setJfPlaybackMode')?.value || 'auto').trim().toLowerCase();
      const plexEnabled = !!document.getElementById('setPlexEnabled')?.checked;
      const plexMachineId = String(document.getElementById('setPlexServer')?.value || '').trim();
      const plexPlaybackMode = String(document.getElementById('setPlexPlaybackMode')?.value || 'auto').trim().toLowerCase();
      const plexMaxBitrate = Number(document.getElementById('setPlexMaxBitrate')?.value || '0');
      const seerrEnabled = !!document.getElementById('setSeerrEnabled')?.checked;
      const seerrServerUrl = String(document.getElementById('setSeerrServerUrl')?.value || '').trim();
      const seerrApiKey = String(document.getElementById('setSeerrApiKey')?.value || '').trim();
      const seerrClearApiKey = !!document.getElementById('setSeerrClearApiKey')?.checked;
      const seerrApiKeyConfigured = document.getElementById('setSeerrApiKeyState')?.getAttribute('data-configured') === '1';
      const seerrRequestMode = String(document.getElementById('setSeerrRequestMode')?.value || 'disabled');
      const seerrRequestUserRaw = String(document.getElementById('setSeerrRequestUser')?.value || '').trim();

      const typedCity = (weatherCityInput?.value || '').trim();
      if (typedCity && typedCity !== String(WEATHER_LOCATION_STATE.location_name || '').trim()) {
        ++__weatherGeocodeSeq;
        if (typeof geocodeWeatherCity === 'function') {
          let found = null;
          try {
            found = await geocodeWeatherCity(typedCity);
          } catch (_e) {
            found = null;
          }
          if (!found) {
            const msg = _tt('settings.city_not_found', null, 'City not found. Try adding state/country.');
            if (typeof setWeatherLocationMeta === 'function') setWeatherLocationMeta(msg, 'err');
            return failValidation(msg, 'setWeatherCity');
          }
          if (typeof setWeatherLocation === 'function') {
            setWeatherLocation(found.location_name, found.latitude, found.longitude);
          }
          if (typeof setWeatherLocationMeta === 'function' && typeof weatherLocationSummary === 'function') {
            setWeatherLocationMeta(weatherLocationSummary(found.location_name, found.latitude, found.longitude));
          }
        }
      }
      if (ytUseInvidious && !ytInvidiousBase) {
        return failValidation(
          _tt('settings.invidious_required', null, 'Invidious server URL is required when YouTube Invidious mode is enabled.'),
          'setYtInvidiousBase',
        );
      }
      const jfError = jellyfinCredentialsError({
        enabled: jfEnabled, server: jfServer, shared: jfAuthMode === 'shared_api_key',
        apiKey: jfApiKey, clearApiKey: jfClearApiKey, apiKeyConfigured: jfApiKeyConfigured,
        user: jfUser, password: jfPass, clearPassword: jfClearPw, passwordConfigured: jfPwConfigured,
      });
      if (jfError) {
        const jfFocus = !jfServer ? 'setJfServerUrl' : (jfAuthMode === 'shared_api_key' && !jfApiKey && (!jfApiKeyConfigured || jfClearApiKey) ? 'setJfApiKey' : 'setJfUsername');
        return failValidation(jfError, jfFocus);
      }
      if (seerrEnabled && !seerrServerUrl) {
        return failValidation(_tt('settings.seerr_url_required', null, 'Seerr server URL is required.'), 'setSeerrServerUrl');
      }
      if (seerrEnabled && seerrRequestMode !== 'caller_session' && !seerrApiKey && (!seerrApiKeyConfigured || seerrClearApiKey)) {
        return failValidation(_tt('settings.seerr_key_required', null, 'Seerr API key is required for shared browsing.'), 'setSeerrApiKey');
      }

      const shouldRestartStream = (typeof _hasStreamRestartChanges === 'function')
        ? _hasStreamRestartChanges(plexMachineId)
        : false;

      const payload = {
        device_name: deviceName || 'RelayTV',
        ...((typeof _readDeviceLocaleSettings === 'function') ? _readDeviceLocaleSettings() : {}),
        audio_device: audioDev,
        quality_mode: (qual ? 'manual' : 'auto_profile'),
        quality_cap: (qual && qual !== 'worst') ? qual : '',
        ytdlp_format: (qual && typeof qualityToFormat === 'function' ? qualityToFormat(qual) : ''),
        youtube_use_invidious: ytUseInvidious,
        youtube_invidious_base: ytInvidiousBase,
        ytdlp_auto_update_enabled: ytdlpAutoUpdate,
        audio_lang: audioLang,
        sub_lang: subs,
        idle_dashboard_enabled: idleDashboardEnabled,
        idle_notifications_enabled: idleNotificationsEnabled,
        idle_qr_enabled: idleQrEnabled,
        idle_qr_size: idleQrSizeSafe,
        idle_panels: (typeof collectIdlePanelSettings === 'function') ? collectIdlePanelSettings() : {},
        weather: {
          forecast_days: [1,3,7].includes(weatherDays) ? weatherDays : 7,
          latitude: Number.isFinite(WEATHER_LOCATION_STATE.latitude) ? WEATHER_LOCATION_STATE.latitude : 40.7128,
          longitude: Number.isFinite(WEATHER_LOCATION_STATE.longitude) ? WEATHER_LOCATION_STATE.longitude : -74.006,
          location_name: (WEATHER_LOCATION_STATE.location_name || typedCity || 'New York, NY').trim()
        },
        uploads: {
          max_size_gb: Number.isFinite(uploadMaxSize) ? Math.max(0.25, Math.min(500, Number(uploadMaxSize.toFixed(2)))) : 5,
          retention_hours: Number.isFinite(uploadRetentionHours) ? Math.max(1, Math.min(2160, Math.round(uploadRetentionHours))) : 24
        },
        iptv_enabled: !!document.getElementById('setIptvEnabled')?.checked,
        jellyfin_enabled: jfEnabled,
        jellyfin_server_url: jfServer,
        jellyfin_auth_mode: jfAuthMode,
        jellyfin_cast_watch_attribution: jfCastAttr,
        jellyfin_username: jfUser,
        jellyfin_user_id: jfUserId,
        jellyfin_audio_lang: jfAudioLang,
        jellyfin_sub_lang: jfSubLang,
        jellyfin_playback_mode: (jfPlaybackMode === 'direct' || jfPlaybackMode === 'transcode') ? jfPlaybackMode : 'auto',
        plex_enabled: plexEnabled,
        plex_playback_mode: (plexPlaybackMode === 'direct' || plexPlaybackMode === 'transcode') ? plexPlaybackMode : 'auto',
        plex_max_bitrate: [4000, 8000, 12000, 20000].includes(plexMaxBitrate) ? plexMaxBitrate : 0,
        seerr_enabled: seerrEnabled,
        seerr_server_url: seerrServerUrl,
        seerr_request_mode: seerrRequestMode,
        seerr_request_user_id: seerrRequestUserRaw ? Number(seerrRequestUserRaw) : null,
        apply_now: shouldRestartStream,
      };
      const tvControl = {
        cec_enabled: cecEnabled ? '1' : '0',
        tv_takeover_mode: document.getElementById('setTvTakeoverMode')?.value,
        tv_takeover_enabled: tvTakeoverEnabled ? '1' : '0',
        tv_pause_on_input_change: tvPauseOnInputChange ? '1' : '0',
        tv_auto_resume_on_return: tvAutoResumeOnReturn ? '1' : '0',
        ...((typeof _readTvControlExtras === 'function') ? _readTvControlExtras() : {}),
      };
      const tvBaseline = SETTINGS_TV_CONTROL_BASELINE || {};
      Object.entries(tvControl).forEach(([key, value]) => {
        if (key !== 'tv_remote_mapping' && tvBaseline[key] !== undefined && value !== tvBaseline[key]) payload[key] = value;
      });
      // The server merges this map. Send only edited buttons, so a form opened
      // earlier cannot undo what another client saved for the rest.
      const mappingBaseline = tvBaseline.tv_remote_mapping || {};
      const mappingEdits = Object.entries(tvControl.tv_remote_mapping || {})
        .filter(([button, action]) => mappingBaseline[button] !== undefined && action !== mappingBaseline[button]);
      if (mappingEdits.length) payload.tv_remote_mapping = Object.fromEntries(mappingEdits);
      if (jfApiKey || jfClearApiKey) payload.jellyfin_api_key = jfClearApiKey ? '' : jfApiKey;
      if (jfPass || jfClearPw) payload.jellyfin_password = jfClearPw ? '' : jfPass;
      if (seerrApiKey) payload.seerr_api_key = seerrApiKey;
      if (seerrClearApiKey) payload.seerr_api_key_clear = true;
      providerEdits(payload, submitted, baseline);

      try {
        await selectPlexServerIfChanged(plexMachineId);
      } catch (error) {
        return failValidation(
          error && error.message ? error.message : _tt('settings.plex_select_failed', null, 'Failed to select Plex server'),
          'setPlexServer',
        );
      }
      const r = await fetch('/settings', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify(payload)});
      const settingsBody = await r.json().catch(() => ({}));
      if (!r.ok) {
        return failValidation(_settingsErrorMessage(settingsBody, r.status));
      }
      ++__settingsLoadSeq;
      __settingsDirty = false;
      if (settingsBody.settings) window.RelayTvApi?.setBootSettings?.(settingsBody.settings);
      window.RelayTVRemote?.refresh();
      window.relaytvPlex?.refreshStatus?.();
      window.relaytvSeerr?.refreshStatus?.();
      if (typeof _disarmSettingsDiscardGuard === 'function') _disarmSettingsDiscardGuard();
      // Server-type detection runs during apply; rebrand right away instead of
      // waiting for the next status poll.
      try {
        const jfRes = await fetch('/integrations/jellyfin/status');
        if (jfRes && jfRes.ok) {
          const jf = await jfRes.json();
          if (typeof applyJfBranding === 'function') applyJfBranding(jf.server_type, !!jfServer);
        }
      } catch (_e) {}
      closeSettings();
      return true;
    } catch (error) {
      return failValidation(error && error.message ? error.message : _settingsErrorMessage(null, 0));
    } finally {
      __settingsSaveInFlight = false;
      if (saveBtn) saveBtn.disabled = false;
      if (panel) panel.inert = false;
    }
  }

  if (saveBtn) saveBtn.onclick = _submitSettingsSave;
}


// Consume the ``?share=`` parameter the share target redirects us to.
//
// ``GET /share`` used to play the link itself. It no longer does: a bare GET is
// reachable from any page the operator visits, so the side effect moved here,
// behind the same authenticated JSON POST every other control uses. The user
// still gets one tap — the modal opens prefilled — and now gets a choice
// between Play and Queue that the old share target never offered.
async function consumeShareParam(){
  let shared = '';
  try {
    shared = (new URLSearchParams(window.location.search || '').get('share') || '').trim();
  } catch(_e) {
    return false;
  }
  if (!shared) return false;
  // Strip it before anything can fail, so a reload or a back-navigation does
  // not re-open the modal with a link the user already dealt with.
  try {
    const here = new URL(window.location.href);
    here.searchParams.delete('share');
    history.replaceState(history.state, '', here.pathname + here.search + here.hash);
  } catch(_e) {}
  const normalized = normalizeUrl(shared);
  if (!looksLikeUrl(normalized)) return false;
  const inp = document.getElementById('addUrlInput');
  // Set the value first: openAddUrl only reaches for the clipboard when the
  // field is empty, and the shared link is the better answer.
  if (inp) inp.value = normalized;
  await openAddUrl();
  return true;
}


const __BROWSE_PROVIDER_KEY = 'relaytv_browse_provider';

function _getPreferredBrowseProvider(){
  try {
    const v = localStorage.getItem(__BROWSE_PROVIDER_KEY);
    return v === 'plex' ? 'plex' : 'jellyfin';
  } catch (_e) {
    return 'jellyfin';
  }
}

function _setPreferredBrowseProvider(provider){
  try {
    localStorage.setItem(__BROWSE_PROVIDER_KEY, provider === 'plex' ? 'plex' : 'jellyfin');
  } catch (_e) {}
}

function syncBrowseLaunchButtons(){
  const _tt = (typeof _t === 'function') ? _t : (_k, _v, f) => (typeof f === 'string' ? f : String(_k));
  const jfBtn = document.getElementById('jellyfinOpenBtn');
  const plexBtn = document.getElementById('plexOpenBtn');
  const jfReady = typeof __jfLaunchVisible !== 'undefined' && __jfLaunchVisible;
  const plexReady = typeof __plexReady !== 'undefined' && __plexReady;
  const anyReady = jfReady || plexReady;
  if (!anyReady && typeof __jfUiVisible !== 'undefined' && __jfUiVisible) {
    closeJellyfinShell({fromNav:true, force:true});
  }
  if (jfBtn) {
    jfBtn.classList.toggle('show', anyReady);
    jfBtn.classList.remove('browseAltHidden');
    jfBtn.disabled = !anyReady;
    const browseLabel = _tt('header.browse_libraries_aria', null, 'Browse media libraries');
    jfBtn.title = browseLabel;
    jfBtn.setAttribute('aria-label', browseLabel);
    jfBtn.setAttribute('data-i18n-title', 'header.browse_libraries_aria');
    jfBtn.setAttribute('data-i18n-aria-label', 'header.browse_libraries_aria');
  }
  if (plexBtn) {
    plexBtn.classList.add('browseAltHidden');
  }
  const jfSwitch = document.getElementById('jfSwitchToPlexBtn');
  const plexSwitch = document.getElementById('plexSwitchToJfBtn');
  if (jfSwitch) jfSwitch.classList.add('hidden');
  if (plexSwitch) plexSwitch.classList.add('hidden');
}

function bindAddUrlUi(){
  window.RelayTVPlaylistQueue?.bind();
  const btn = document.getElementById('addUrlBtn');
  const bd  = document.getElementById('addBackdrop');
  const closeBtn = document.getElementById('addCloseBtn');
  const pasteBtn = document.getElementById('addPasteBtn');
  const playBtn  = document.getElementById('addPlayBtn');
  const queueBtn = document.getElementById('addQueueBtn');
  const inp      = document.getElementById('addUrlInput');
  const notifyOpenBtn = document.getElementById('notifyOpenBtn');
  const notifyMenuBtn = document.getElementById('notifyMenuBtn');
  const notifyBd = document.getElementById('notifyBackdrop');
  const notifyCloseBtn = document.getElementById('notifyCloseBtn');
  const notifyBtn = document.getElementById('notifySendBtn');
  const jfSwitchBtn = document.getElementById('jfSwitchToPlexBtn');
  const plexSwitchBtn = document.getElementById('plexSwitchToJfBtn');

  if (btn) btn.onclick = openAddUrl;
  if (closeBtn) closeBtn.onclick = closeAddUrl;
  if (pasteBtn) pasteBtn.onclick = pasteIntoAddUrl;
  if (playBtn) playBtn.onclick = ()=>submitAddUrl('play');
  if (queueBtn) queueBtn.onclick = ()=>submitAddUrl('queue');
  if (notifyOpenBtn) notifyOpenBtn.onclick = openNotifyModal;
  if (notifyMenuBtn) notifyMenuBtn.onclick = openNotifyModal;
  if (notifyCloseBtn) notifyCloseBtn.onclick = closeNotifyModal;
  if (notifyBtn) notifyBtn.onclick = submitNotificationToast;

  if (jfSwitchBtn) jfSwitchBtn.onclick = () => {
    _setPreferredBrowseProvider('plex');
    syncBrowseLaunchButtons();
    closeJellyfinShell({fromNav:true, force:true});
    if (typeof openPlexShell === 'function') openPlexShell();
  };
  if (plexSwitchBtn) plexSwitchBtn.onclick = () => {
    _setPreferredBrowseProvider('jellyfin');
    syncBrowseLaunchButtons();
    if (typeof closePlexShell === 'function') closePlexShell({fromNav:true, force:true});
    openJellyfinShell();
  };

  if (bd) bd.addEventListener('click', (e) => {
    if (e.target === bd) closeAddUrl();
  });
  if (notifyBd) notifyBd.addEventListener('click', (e) => {
    if (e.target === notifyBd) closeNotifyModal();
  });

  // Some browsers only allow clipboard reads after a user gesture.
  if (inp) inp.addEventListener('focus', async ()=>{
    if (inp.value.trim()) return;
    const clip = await clipboardText();
    if (looksLikeUrl(clip)) inp.value = normalizeUrl(clip);
    window.RelayTVPlaylistQueue?.update();
  });

  window.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') {
      closeAddUrl();
      closeNotifyModal();
    }
    // When the modal is open, Enter defaults to Play.
    const open = bd && !bd.classList.contains('hidden');
    if (!open || e.key !== 'Enter') return;
    const target = e.target;
    if (!(target && target.closest)) { submitAddUrl('play'); return; }
    if (target.closest('#notifySection')) return;
    // A focused control already turns Enter into a click, so handling it here
    // too submits twice — and from the Queue button that meant one keypress
    // firing play_now *and* enqueue, adding the item twice and stealing
    // playback with it.
    if (target.closest('button, a[href], select, textarea')) return;
    submitAddUrl('play');
  });
}

// --- Language & clock settings --------------------------------------------
// Remote language is browser-local (localStorage + relaytv_lang cookie via
// RelayTVI18n.setUiLocale); TV language and clock format persist to /settings.
function _i18nApi(){
  try { return (typeof window !== 'undefined' && window && window.RelayTVI18n) ? window.RelayTVI18n : null; }
  catch(_e) { return null; }
}

function _fillLocaleSelect(sel, supported, value){
  if (!sel || typeof sel.appendChild !== 'function') return;
  // Keep the server-rendered (data-i18n) Auto option; rebuild only the locale entries.
  const existing = Array.from(sel.children || []);
  existing.forEach((o) => { if (o && o.value !== 'auto') sel.removeChild(o); });
  if (!existing.some((o) => o && o.value === 'auto')) {
    const o = document.createElement('option');
    o.value = 'auto';
    o.textContent = _t('common.auto', null, 'Auto');
    sel.appendChild(o);
  }
  (supported || []).forEach((entry) => {
    const code = String((entry && entry.code) || '').trim();
    if (!code || code === 'auto') return;
    const o = document.createElement('option');
    o.value = code;
    o.textContent = String((entry && entry.native_name) || code);
    sel.appendChild(o);
  });
  sel.value = value || 'auto';
  if (sel.value !== (value || 'auto')) sel.value = 'auto';
}

function _populateLocaleSelects(cur){
  const api = _i18nApi();
  let supported = [];
  try { supported = (api && typeof api.getSupportedLocales === 'function') ? api.getSupportedLocales() : []; } catch(_e) {}
  if (!Array.isArray(supported) || !supported.length) supported = [{code:'en', native_name:'English'}];
  const remote = document.getElementById('setUiLocale');
  const device = document.getElementById('setDeviceLocale');
  const clock = document.getElementById('setClockFormat');
  let pref = 'auto';
  try { pref = (api && typeof api.getUiLocalePreference === 'function') ? api.getUiLocalePreference() : 'auto'; } catch(_e) {}
  _fillLocaleSelect(remote, supported, pref || 'auto');
  const cfg = (cur && typeof cur === 'object') ? cur : {};
  _fillLocaleSelect(device, supported, String(cfg.locale || 'auto') || 'auto');
  if (clock) clock.value = ['12h', '24h'].includes(String(cfg.clock_format || '')) ? String(cfg.clock_format) : 'auto';
}

function _readDeviceLocaleSettings(){
  const out = {};
  const device = document.getElementById('setDeviceLocale');
  const clock = document.getElementById('setClockFormat');
  if (device) out.locale = String(device.value || 'auto') || 'auto';
  if (clock) out.clock_format = String(clock.value || 'auto') || 'auto';
  return out;
}

// Re-render text that JS owns (status, queue, open modals) after a locale switch.
function _rerenderLocalizedUi(){
  __queueRenderSignature = null;
  const api = _i18nApi();
  try { if (api && typeof api.applyTranslations === 'function') api.applyTranslations(document); } catch(_e) {}
  try { syncBrowseLaunchButtons(); } catch(_e) {}
  try { _syncAndroidBrandAriaLabel(); } catch(_e) {}
  try {
    const badge = document.getElementById('connBadge');
    if (badge && !badge.classList.contains('hidden') && !badge.classList.contains('cmdErr')) {
      badge.textContent = _t('header.reconnecting', null, 'Reconnecting…');
    }
  } catch(_e) {}
  try { refresh().catch(() => null); } catch(_e) {}
  const open = (id) => { const el = document.getElementById(id); return !!(el && !el.classList.contains('hidden')); };
  try { if (open('histBackdrop')) renderHistory().catch(() => null); } catch(_e) {}
  try { if (open('aboutBackdrop')) loadAboutInfo(true).catch(() => null); } catch(_e) {}
  try {
    if (open('settingsBackdrop')) {
      loadSettingsUi(__settingsDirty ? {preserveDirty: true} : undefined).catch(() => null);
    }
  } catch(_e) {}
}

async function _applyRemoteLocaleChoice(value){
  const api = _i18nApi();
  if (!api || typeof api.setUiLocale !== 'function') return null;
  const choice = String(value || 'auto') || 'auto';
  let deviceLocale;
  try { deviceLocale = (document.getElementById('setDeviceLocale') || {}).value; } catch(_e) {}
  const result = await api.setUiLocale(choice, {deviceLocale: (deviceLocale && deviceLocale !== 'auto') ? deviceLocale : undefined});
  if (!result || !result.stale) _rerenderLocalizedUi();
  return result;
}

function _bindLocaleUi(){
  const remote = document.getElementById('setUiLocale');
  if (remote && !remote.__relaytvLocaleBound) {
    remote.__relaytvLocaleBound = true;
    remote.addEventListener('change', () => {
      _applyRemoteLocaleChoice(remote.value).catch((e) => console.warn('remote locale change failed', e));
    });
  }
}

async function _bootI18n(){
  const api = _i18nApi();
  if (!api) return;
  try {
    // Explicit ?lang=<tag> query overrides win over saved browser preference.
    let explicitQueryLang = '';
    try {
      const search = (typeof window !== 'undefined' && window && window.location && window.location.search) || '';
      if (search && typeof URLSearchParams === 'function') {
        const params = new URLSearchParams(search);
        if (params.has('lang')) {
          const rawQueryLang = params.get('lang');
          if (rawQueryLang) {
            const norm = (typeof api.normalizeLocale === 'function')
              ? api.normalizeLocale(rawQueryLang, {allowAuto: true, defaultValue: ''})
              : String(rawQueryLang).trim();
            if (norm) explicitQueryLang = norm;
          }
        }
      }
    } catch(_e) {}
    if (explicitQueryLang === 'auto') {
      if (typeof api.setUiLocale === 'function') {
        await api.setUiLocale('auto', {persist: false});
      }
    } else if (!explicitQueryLang) {
      // The browser preference (localStorage) wins over what the server guessed
      // when the cookie was missing; re-resolve once if they disagree.
      const pref = (typeof api.getUiLocalePreference === 'function') ? api.getUiLocalePreference() : 'auto';
      if (pref && pref !== 'auto' && typeof api.setUiLocale === 'function') {
        const expected = (typeof api.resolveSupportedLocale === 'function')
          ? api.resolveSupportedLocale(pref)
          : pref;
        const matched = String(expected || '').toLowerCase();
        const active = String(api.getUiLocale() || '').toLowerCase();
        if (matched && matched !== active) await api.setUiLocale(pref, {});
      }
    }
  } catch(e) { console.warn('i18n boot failed', e); }
  try { api.applyTranslations(document); } catch(_e) {}
}

// Bind UI handlers only after the full DOM is parsed. The Settings modal markup
// is defined after this script block in the HTML template.
if (typeof window !== 'undefined' && window) window.__relaytvAppManagesBoot = true;
window.addEventListener('DOMContentLoaded', () => {
  _bootI18n().then(() => { try { _rerenderLocalizedUi(); } catch(_e) {} }).catch(() => {});
  _bindLocaleUi();
  initScrubber();
  initRemoteVolumeSlider();
  bindHeaderMenu();
  bindThemeUi();
  bindAndroidBridge();
  bindHistoryUi();
  bindAboutUi();
  bindNowLanguageUi();
  bindNowSubtitleUi();
  bindSettingsUi();
  window.RelayTVRemote?.init({
    send: _sendTvCommand,
    openSettings: (reuseLayer) => openSettings('setCecEnabled', reuseLayer),
    pushLayer: _uiPushLayer,
    popLayer: _popTvRemoteLayer,
  });
  bindAddUrlUi();
  bindPeersCloseFlush();
  bindSeerrUi();
  bindJellyfinUi();
  bindPlexUi();
  _jfSetShellVisible(false);
  _jfSetActiveTab('dashboard', {refresh:false});
  try { history.replaceState(Object.assign({}, history.state || {}, {relaytv_root: 1}), ''); } catch (_e) {}
  window.addEventListener('popstate', () => {
    if (__uiNavPendingForcePops > 0) {
      __uiNavPendingForcePops = Math.max(0, __uiNavPendingForcePops - 1);
      return;
    }
    if (__uiNavDepth > 0) __uiNavDepth = Math.max(0, __uiNavDepth - 1);
    _uiCloseTopLayerFromNav();
  });
  _bindUiPolling();
  refresh();
  primeRemoteVolumeSlider().catch(() => {});
  consumeShareParam().catch(() => {});
});

// Realtime replay need not include settings, provider access or a same-length
// queue replacement. Revalidate on wake even if the transport stayed healthy.
function _refreshUiAfterReconnect(){
  if (document.visibilityState !== 'visible') return;
  // Retire both halves of an in-flight poll. Its trailing refresh must
  // still fetch full status unless a newer full push already supplied it.
  ++__uiRealtimeMutationEpoch;
  ++__uiRealtimeStatusEpoch;
  __lastStatusFullFetchTs = 0;
  if (__queueArtworkFailed) __queueRenderSignature = null;
  _flushDeferredStatusRender();
  refresh().catch(() => {});
  const settings = document.getElementById('settingsBackdrop');
  if (!_isHiddenEl(settings) || settingsChild) {
    loadSettingsUi({preserveDirty:true}).catch(console.warn);
  } else {
    window.relaytvPlex?.refreshStatus?.();
    window.relaytvSeerr?.refreshStatus?.();
  }
  if (__jfUiVisible) {
    _applyUiJellyfinEvent({refresh_active_tab:true}, {deferred:true, reconnect:true});
  }
}

function _bindUiPolling(){
  let timers = [];
  function syncVisibility(event){
    if (document.visibilityState !== 'visible') {
      timers.forEach(clearInterval);
      timers = [];
      if (__uiEventReconnectTimer) {
        window.clearTimeout(__uiEventReconnectTimer);
        __uiEventReconnectTimer = 0;
      }
      return;
    }
    if (!timers.length) timers = _startUiPolling();
    if (!event) {
      connectUiEventStream();
      return;
    }
    if (event.type === 'pageshow' && !event.persisted) return;
    _ensureUiEventStream();
    _refreshUiAfterReconnect();
  }
  document.addEventListener('visibilitychange', syncVisibility);
  window.addEventListener('online', syncVisibility);
  window.addEventListener('pageshow', syncVisibility);
  syncVisibility();
}

function _startUiPolling(){
  const fallback = setInterval(() => {
    if (_uiEventHealthy()) return;
    refresh().catch(() => {});
  }, __UI_FALLBACK_REFRESH_MS);
  const watchdog = setInterval(() => {
    _ensureUiEventStream();
  }, __UI_EVENT_RECONNECT_MS);
  const upgrade = setInterval(async() => {
    const active = __uiEventSource;
    if (!active || active.kind !== 'sse') return;
    if (document.visibilityState !== 'visible') return;
    const generation = active.generation;
    const capabilities = await _loadUiRealtimeCapabilities({force:true});
    if (document.visibilityState !== 'visible' || __uiEventSource !== active || generation !== __uiEventGeneration) return;
    const selected = __uiRealtimePolicy.select(capabilities, {
      websocketAvailable:typeof window.WebSocket === 'function',
    });
    if (selected !== 'websocket') return;
    _closeUiEventStream('upgrade');
    connectUiEventStream();
  }, __UI_TRANSPORT_UPGRADE_MS);
  const dashboard = setInterval(() => {
    if (document.visibilityState !== 'visible') return;
    if (!__jfUiVisible) return;
    if (__jfActiveTab !== 'dashboard') return;
    if (__jfLastMode === 'search' && __jfLastQuery) return;
    loadJellyfinHome(false);
  }, __JF_DASHBOARD_REFRESH_MS);
  return [fallback, watchdog, upgrade, dashboard];
}
