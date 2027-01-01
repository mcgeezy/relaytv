// SPDX-License-Identifier: GPL-3.0-only
// Native Seerr browser and request actions.

var _t = (typeof _t === 'function') ? _t : function(key, vars, fallback){
  try {
    const api = (typeof window !== 'undefined' && window) ? window.RelayTVI18n : null;
    if (api && typeof api.t === 'function') {
      const out = api.t(key, vars || undefined);
      if (typeof out === 'string' && out && out !== key) return out;
    }
  } catch (_e) {}
  return (typeof fallback === 'string') ? fallback : String(key);
};

let __seerrVisible = false;
let __seerrEnabled = false;
let __seerrConfigured = false;
let __seerrRequestMode = 'disabled';
let __seerrCallerConnected = false;
let __seerrLastStatus = null;
let __seerrSection = 'trending';
let __seerrQuery = '';
let __seerrPage = 1;
let __seerrTotalPages = 1;
let __seerrTotalResults = 0;
let __seerrItems = [];
let __seerrDetailItem = null;
let __seerrDetailRef = null;
let __seerrBrowseController = null;
let __seerrDetailController = null;
let __seerrRequestSerial = 0;
let __seerrSearchTimer = 0;
let __seerrLastFocus = null;
let __seerrRequestPoll = 0;
let __seerrQuickFlowId = '';
let __seerrQuickPollTimer = 0;
let __seerrQuickBusy = false;
let __seerrQuickSerial = 0;
let __seerrLocaleBound = false;
const __SEERR_REQUEST_POLL_MS = 30000;
const __SEERR_TIMEOUT_MS = 12000;

function _seerrPopulateRequestUsers(select, usersPayload, configuredUserId){
  if (!select) return;
  select.replaceChildren();

  const defaultOption = document.createElement('option');
  defaultOption.value = '';
  defaultOption.textContent = _t('settings.api_identity_default', null, 'API identity (default)');
  select.appendChild(defaultOption);

  const configuredId = Number(configuredUserId);
  const selectedId = Number.isInteger(configuredId) && configuredId > 0 ? configuredId : 0;
  let selectedIdAvailable = false;
  const users = usersPayload && Array.isArray(usersPayload.users) ? usersPayload.users : [];
  users.forEach(user => {
    const id = Number(user && user.id);
    if (!Number.isInteger(id) || id <= 0) return;
    const option = document.createElement('option');
    option.value = String(id);
    const display = String(user.display_name || user.username || _t('browse.seerr.user_fallback', {id}, `User ${id}`));
    const username = String(user.username || '');
    option.textContent = username && username !== display ? `${display} (${username})` : display;
    select.appendChild(option);
    if (id === selectedId) selectedIdAvailable = true;
  });

  // A failed lookup, or a user no longer returned by Seerr, must not turn an
  // unrelated settings save into an explicit request-attribution clear.
  if (selectedId && !selectedIdAvailable) {
    const retainedOption = document.createElement('option');
    retainedOption.value = String(selectedId);
    retainedOption.textContent = _t('browse.seerr.configured_user_unavailable', {id: selectedId}, `Configured user #${selectedId} (unavailable)`);
    select.appendChild(retainedOption);
  }
  select.value = selectedId ? String(selectedId) : '';
}

function _seerrErrorMessage(body, status){
  const detail = body && body.detail;
  if (detail && typeof detail === 'object' && detail.message) return String(detail.message);
  if (typeof detail === 'string') return detail;
  return _t('browse.seerr.request_failed_http', {status}, `Request failed (HTTP ${status})`);
}

function _seerrFetch(url, options){
  const fetcher = (typeof window !== 'undefined' && window && window.RelayTvApi && typeof window.RelayTvApi.fetch === 'function')
    ? window.RelayTvApi.fetch
    : fetch;
  return fetcher(url, options);
}

async function _seerrFetchJson(url, controller){
  const hasApiFetch = typeof window !== 'undefined' && window && window.RelayTvApi && typeof window.RelayTvApi.fetch === 'function';
  if (hasApiFetch) {
    const response = await window.RelayTvApi.fetch(url, {
      cache:'no-store',
      signal:controller.signal,
      timeoutMs:__SEERR_TIMEOUT_MS,
    });
    const body = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(_seerrErrorMessage(body, response.status));
    return body;
  }
  const timer = setTimeout(() => controller.abort(), __SEERR_TIMEOUT_MS);
  try {
    const response = await _seerrFetch(url, {cache:'no-store', signal:controller.signal});
    const body = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(_seerrErrorMessage(body, response.status));
    return body;
  } finally {
    clearTimeout(timer);
  }
}

function _seerrSetStatus(text, error){
  const el = document.getElementById('seerrBrowseStatus');
  if (!el) return;
  el.textContent = String(text || '');
  el.classList.toggle('err', !!error);
}

function _seerrSetLaunchVisible(visible){
  const button = document.getElementById('seerrOpenBtn');
  if (!button) return;
  button.classList.toggle('show', !!visible);
  button.disabled = !visible;
  if (!visible && __seerrVisible) closeSeerrShell({force:true});
}

// Settings and standalone refreshes share one publication order. A locale
// repaint uses the existing snapshot without superseding a pending read.
let __seerrStatusSeq = 0;
function _seerrBeginStatusRead(){
  const seq = ++__seerrStatusSeq;
  return () => seq === __seerrStatusSeq;
}

function _seerrAccessKey(value){
  return JSON.stringify([value.enabled, value.configured, value.server_url,
    value.request_mode, value.request_user_id, value.writes_allowed,
    value.caller_connected, value.caller_identity]);
}

function updateSeerrStatus(status, current = _seerrBeginStatusRead()){
  if (!current()) return null;
  const value = status && typeof status === 'object' ? status : {};
  const changed = __seerrLastStatus && _seerrAccessKey(value) !== _seerrAccessKey(__seerrLastStatus);
  __seerrLastStatus = value;
  __seerrEnabled = !!value.enabled;
  __seerrConfigured = !!value.configured;
  __seerrRequestMode = __seerrEnabled && ['shared_admin','caller_session'].includes(value.request_mode)
    ? value.request_mode : 'disabled';
  __seerrCallerConnected = __seerrRequestMode === 'caller_session' && !!value.caller_connected;
  if (changed) {
    _seerrCancelPendingSearch();
    _seerrInvalidateCachedCatalog();
    // On disable the shell owns both history entries. Otherwise retire
    // only the invalid detail and keep the current shell open.
    if (!__seerrEnabled && __seerrVisible) {
      closeSeerrShell({force:true});
    } else {
      const hadDetail = __seerrVisible && window.relaytvSeerr.isDetailOpen();
      _seerrCloseDetailNow();
      if (hadDetail) _seerrPopLayers(1);
      closeSeerrQuickConnect();
    }
    _seerrRender();
    _seerrSetStatus('', false);
    if (__seerrVisible && _seerrCanBrowse()) loadSeerrBrowse({append:false});
    else if (__seerrVisible && __seerrRequestMode === 'caller_session') {
      _seerrSetStatus(_t('browse.seerr.connect_to_browse', null, 'Connect your Seerr account to browse.'), false);
    }
  }
  _seerrPaintStatus(value);
  return value;
}

function _seerrCanBrowse(){
  return __seerrEnabled && __seerrConfigured
    && (__seerrRequestMode !== 'caller_session' || __seerrCallerConnected);
}

function _seerrPaintStatus(value){
  _seerrSetLaunchVisible(__seerrEnabled);
  const connection = document.getElementById('seerrConnection');
  const title = document.getElementById('seerrTitle');
  if (title) title.textContent = String(value.application_title || 'Seerr');
  if (connection) {
    const showAccount = __seerrRequestMode === 'caller_session';
    const ready = __seerrEnabled && __seerrConfigured && !!value.reachable;
    connection.classList.toggle('hidden', !showAccount);
    connection.classList.toggle('account', showAccount);
    connection.classList.toggle('up', showAccount && ready);
    connection.classList.toggle('down', showAccount && __seerrEnabled && !ready);
    if (showAccount) {
      const identity = value.caller_identity || {};
      const name = String(identity.display_name || identity.username || _t('browse.seerr.caller_fallback', null, 'Caller'));
      connection.textContent = __seerrCallerConnected
        ? _t('browse.seerr.user_sign_out', {name}, `${name} · Sign out`)
        : _t('browse.seerr.connect_account', null, 'Connect account');
      connection.title = __seerrCallerConnected
        ? _t('browse.seerr.sign_out_session_title', null, 'Sign out of this browser’s Seerr session')
        : _t('browse.seerr.connect_browser_title', null, 'Connect this browser to Seerr');
    } else {
      connection.textContent = '';
      connection.title = '';
    }
  }
}

async function refreshSeerrStatus(){
  const current = _seerrBeginStatusRead();
  try {
    const controller = new AbortController();
    return updateSeerrStatus(await _seerrFetchJson('/integrations/seerr/status', controller), current);
  } catch (_e) {
    return updateSeerrStatus({enabled:__seerrEnabled, configured:false, reachable:false}, current);
  }
}

function _seerrAbortBrowse(){
  ++__seerrRequestSerial;
  if (__seerrBrowseController) __seerrBrowseController.abort();
  __seerrBrowseController = null;
}

function _seerrCancelPendingSearch(){
  if (__seerrSearchTimer) clearTimeout(__seerrSearchTimer);
  __seerrSearchTimer = 0;
}

function _seerrStatusPillText(raw, isCard){
  const norm = String(raw || '').trim().toLowerCase();
  if (!norm || norm === 'unknown') {
    return isCard ? _t('browse.seerr.not_requested', null, 'Not requested') : '';
  }
  switch (norm) {
    case 'pending': return _t('browse.seerr.pill_pending', null, 'pending');
    case 'processing': return _t('browse.seerr.pill_processing', null, 'processing');
    case 'partially_available': return _t('browse.seerr.pill_partially_available', null, 'partially available');
    case 'available': return _t('browse.seerr.pill_available', null, 'available');
    case 'failed': return _t('browse.seerr.pill_failed', null, 'failed');
    case 'declined': return _t('browse.seerr.pill_declined', null, 'declined');
    case 'approved': return _t('browse.seerr.pill_approved', null, 'approved');
    case 'completed': return _t('browse.seerr.pill_completed', null, 'completed');
    default: return norm.replaceAll('_', ' ');
  }
}

function _seerrCard(item){
  const button = document.createElement('button');
  button.type = 'button';
  button.className = 'seerrCard';
  const mediaType = String(item.media_type || 'media');
  const mediaId = Number(item.media_id || 0);
  const rawLabel = String(item.title || `${mediaType} ${mediaId}`);
  button.setAttribute('aria-label', _t('browse.seerr.open_item_aria', {title: rawLabel}, `Open ${rawLabel}`));
  if (item.poster_url) {
    const image = document.createElement('img');
    image.className = 'seerrPoster';
    image.loading = 'lazy';
    image.alt = '';
    image.src = item.poster_url;
    image.onerror = () => {
      const fallback = document.createElement('div');
      fallback.className = 'seerrPoster seerrPosterFallback';
      fallback.textContent = '✦';
      image.replaceWith(fallback);
    };
    button.appendChild(image);
  } else {
    const fallback = document.createElement('div');
    fallback.className = 'seerrPoster seerrPosterFallback';
    fallback.textContent = '✦';
    button.appendChild(fallback);
  }
  const body = document.createElement('span');
  body.className = 'seerrCardBody';
  const title = document.createElement('span');
  title.className = 'seerrCardTitle';
  title.textContent = String(item.title || (mediaType === 'tv'
    ? _t('browse.seerr.series_numbered', {id: mediaId}, `Series #${mediaId}`)
    : _t('browse.seerr.movie_numbered', {id: mediaId}, `Movie #${mediaId}`)));
  const meta = document.createElement('span');
  meta.className = 'seerrCardMeta';
  const typeLabel = mediaType === 'tv'
    ? _t('browse.seerr.type_series', null, 'Series')
    : _t('browse.seerr.type_movie', null, 'Movie');
  meta.textContent = [item.year || '', typeLabel, item.rating ? `★ ${item.rating}` : ''].filter(Boolean).join(' · ');
  const state = document.createElement('span');
  state.className = 'seerrState';
  // Upstream's "unknown" means nobody asked for it; say so in human terms.
  state.textContent = _seerrStatusPillText(item.status || item.media_status || 'unknown', true);
  body.append(title, meta, state);
  button.appendChild(body);
  if (mediaId > 0 && (mediaType === 'movie' || mediaType === 'tv')) {
    button.onclick = () => { if (__seerrItems.includes(item)) openSeerrDetail(mediaType, mediaId, title.textContent); };
  } else {
    button.disabled = true;
  }
  return button;
}

function _seerrRender(emptyText){
  const grid = document.getElementById('seerrGrid');
  const more = document.getElementById('seerrMoreBtn');
  if (!grid || !more) return;
  grid.replaceChildren();
  if (!__seerrItems.length) {
    const empty = document.createElement('div');
    empty.className = 'seerrEmpty';
    empty.textContent = emptyText || (__seerrQuery
      ? _t('browse.seerr.empty_no_matches', null, 'No matching movies or series.')
      : _t('browse.seerr.empty_nothing_yet', null, 'Nothing to show yet.'));
    grid.appendChild(empty);
  } else {
    __seerrItems.forEach(item => grid.appendChild(_seerrCard(item)));
  }
  more.classList.toggle('hidden', __seerrPage >= __seerrTotalPages || !__seerrItems.length);
}

function _seerrUiLanguage(){
  try {
    const api = (typeof window !== 'undefined' && window && window.RelayTVI18n)
      || (typeof globalThis !== 'undefined' && globalThis.RelayTVI18n)
      || null;
    if (api && typeof api.getUiLocale === 'function') {
      const trimmed = String(api.getUiLocale() || '').trim();
      if (trimmed && trimmed.toLowerCase() !== 'auto') {
        return trimmed.toLowerCase() === 'x-pseudo' ? 'en' : trimmed;
      }
    }
    const docLang = (typeof document !== 'undefined' && document && document.documentElement)
      ? String(document.documentElement.lang || '').trim()
      : '';
    if (docLang && docLang.toLowerCase() !== 'auto') {
      return docLang.toLowerCase() === 'x-pseudo' ? 'en' : docLang;
    }
  } catch (_e) {}
  return '';
}

function _seerrWithLanguage(url){
  const lang = _seerrUiLanguage();
  if (!lang) return url;
  const sep = url.includes('?') ? '&' : '?';
  return `${url}${sep}language=${encodeURIComponent(lang)}`;
}

function _seerrBrowseUrl(page){
  if (__seerrQuery) {
    return _seerrWithLanguage(`/seerr/search?query=${encodeURIComponent(__seerrQuery)}&page=${page}`);
  }
  if (__seerrSection === 'requests') {
    const filter = document.getElementById('seerrRequestFilter')?.value || 'all';
    return _seerrWithLanguage(`/seerr/requests?take=40&skip=${(page - 1) * 40}&filter=${encodeURIComponent(filter)}`);
  }
  return _seerrWithLanguage(`/seerr/discover?section=${encodeURIComponent(__seerrSection)}&page=${page}`);
}

function _seerrDetailUrl(mediaType, mediaId){
  return _seerrWithLanguage(`/seerr/item/${encodeURIComponent(mediaType)}/${Number(mediaId)}`);
}

function _seerrBrowseCountText(total){
  if (__seerrQuery) {
    return _t('browse.seerr.result_count', {count: total}, `${total} result${total === 1 ? '' : 's'}`);
  }
  if (__seerrSection === 'requests') {
    return _t('browse.seerr.request_count', {count: total}, `${total} request${total === 1 ? '' : 's'}`);
  }
  return '';
}

async function loadSeerrBrowse(options){
  if (!__seerrVisible || !_seerrCanBrowse()) return;
  const append = !!(options && options.append);
  const page = append ? __seerrPage + 1 : 1;
  _seerrAbortBrowse();
  const controller = new AbortController();
  __seerrBrowseController = controller;
  const serial = __seerrRequestSerial;
  _seerrSetStatus(append ? _t('browse.seerr.loading_more', null, 'Loading more…') : _t('common.loading', null, 'Loading…'), false);
  const more = document.getElementById('seerrMoreBtn');
  if (more) more.disabled = true;
  try {
    const payload = await _seerrFetchJson(_seerrBrowseUrl(page), controller);
    if (serial !== __seerrRequestSerial || !__seerrVisible) return;
    const rows = Array.isArray(payload.results) ? payload.results : [];
    __seerrItems = append ? __seerrItems.concat(rows) : rows;
    __seerrPage = Number(payload.page || page) || page;
    __seerrTotalPages = Math.max(__seerrPage, Number(payload.total_pages || 1) || 1);
    _seerrRender();
    // The raw upstream total ("10000 results") is noise for browsed sections;
    // counts only mean something for searches and the requests list.
    const total = Number(payload.total_results ?? __seerrItems.length);
    __seerrTotalResults = total;
    _seerrSetStatus(_seerrBrowseCountText(total), false);
  } catch (error) {
    if (error && error.name === 'AbortError') return;
    if (serial !== __seerrRequestSerial) return;
    if (!append) {
      __seerrItems = [];
      _seerrRender(__seerrQuery
        ? _t('browse.seerr.search_failed_empty', null, 'Search could not be completed.')
        : _t('browse.seerr.load_failed_empty', null, 'Seerr could not be loaded.'));
    }
    _seerrSetStatus(error && error.message ? error.message : _t('browse.seerr.unavailable', null, 'Seerr is unavailable.'), true);
  } finally {
    if (__seerrBrowseController === controller) __seerrBrowseController = null;
    if (more && serial === __seerrRequestSerial) more.disabled = false;
  }
}

function _seerrSelectSection(section){
  _seerrCancelPendingSearch();
  __seerrSection = ['trending','movies','tv','requests'].includes(section) ? section : 'trending';
  __seerrQuery = '';
  const search = document.getElementById('seerrSearchInput');
  const filter = document.getElementById('seerrRequestFilter');
  if (search) search.value = '';
  if (filter) filter.classList.toggle('hidden', __seerrSection !== 'requests');
  document.querySelectorAll('.seerrTab').forEach(button => {
    const selected = button.dataset.seerrSection === __seerrSection;
    button.classList.toggle('active', selected);
    button.setAttribute('aria-selected', selected ? 'true' : 'false');
  });
  loadSeerrBrowse({append:false});
}

function _seerrCloseDetailNow(){
  if (__seerrDetailController) __seerrDetailController.abort();
  __seerrDetailController = null;
  __seerrDetailItem = null;
  __seerrDetailRef = null;
  const detail = document.getElementById('seerrDetail');
  const backdrop = document.getElementById('seerrDetailBackdrop');
  if (detail) { detail.classList.add('hidden'); detail.setAttribute('aria-hidden', 'true'); detail.replaceChildren(); }
  if (backdrop) { backdrop.classList.add('hidden'); backdrop.setAttribute('aria-hidden', 'true'); }
}

function closeSeerrDetail(options){
  const fromNav = !!(options && options.fromNav);
  if (!fromNav && window.relaytvSeerr.isDetailOpen() && typeof _uiPushLayer === 'function' && __uiNavDepth > 0) {
    try { history.back(); } catch (_e) {}
    return;
  }
  _seerrCloseDetailNow();
}

function _seerrRenderDetail(item){
  const tt = (typeof _t === 'function') ? _t : (_k, _v, f) => (typeof f === 'string' ? f : String(_k));
  const detail = document.getElementById('seerrDetail');
  if (!detail) return;
  detail.replaceChildren();
  const hero = document.createElement('div');
  hero.className = 'seerrDetailHero';
  const heroBgUrl = String(item.backdrop_url || '').replace(/["')\\\r\n]/g, '').trim();
  if (heroBgUrl) hero.style.backgroundImage = `url("${heroBgUrl}")`;
  const copy = document.createElement('div');
  copy.className = 'seerrDetailCopy';
  const close = document.createElement('button');
  close.type = 'button';
  close.className = 'seerrDetailClose';
  close.setAttribute('aria-label', tt('browse.seerr.close_details', null, 'Close details'));
  close.textContent = '✕';
  close.onclick = () => closeSeerrDetail();
  const title = document.createElement('h2');
  title.id = 'seerrDetailTitle';
  title.textContent = String(item.title || tt('browse.seerr.untitled', null, 'Untitled'));
  const meta = document.createElement('div');
  meta.className = 'seerrDetailMeta';
  const statusLabel = typeof _seerrStatusPillText === 'function'
    ? _seerrStatusPillText(item.media_status || '', false)
    : String(item.media_status || '').replaceAll('_', ' ');
  meta.textContent = [
    item.year || '',
    item.runtime_minutes ? tt('browse.seerr.runtime_minutes', {minutes: item.runtime_minutes}, `${item.runtime_minutes} min`) : '',
    item.rating ? `★ ${item.rating}` : '',
    statusLabel,
  ].filter(Boolean).join(' · ');
  copy.append(close, title, meta); hero.appendChild(copy);
  const body = document.createElement('div'); body.className = 'seerrDetailBody';
  if (item.tagline) { const tagline = document.createElement('p'); tagline.textContent = String(item.tagline); body.appendChild(tagline); }
  const overview = document.createElement('p');
  overview.className = 'seerrDetailOverview';
  overview.textContent = String(item.overview || tt('browse.seerr.no_overview', null, 'No overview available.'));
  body.appendChild(overview);
  const genres = document.createElement('div'); genres.className = 'seerrGenres';
  (Array.isArray(item.genres) ? item.genres : []).forEach(genre => { const pill = document.createElement('span'); pill.className = 'seerrPill'; pill.textContent = String(genre.name || ''); genres.appendChild(pill); });
  body.appendChild(genres);
  if (Array.isArray(item.seasons) && item.seasons.length) {
    const heading = document.createElement('h3');
    heading.textContent = tt('browse.seerr.seasons', null, 'Seasons');
    body.appendChild(heading);
    const seasons = document.createElement('div'); seasons.className = 'seerrSeasons';
    item.seasons.filter(season => Number(season.season_number) > 0).forEach(season => {
      const pill = document.createElement('span');
      pill.className = 'seerrPill';
      const sName = String(season.name || tt('browse.seerr.season_number', {number: season.season_number}, `Season ${season.season_number}`));
      const epCount = Number(season.episode_count || 0);
      pill.textContent = tt('browse.seerr.season_with_episodes', {season: sName, count: epCount}, `${sName} · ${epCount} episode${epCount === 1 ? '' : 's'}`);
      seasons.appendChild(pill);
    });
    body.appendChild(seasons);
  }
  body.appendChild(_seerrRequestControls(item));
  detail.append(hero, body);
}

function _seerrExistingMovieRequestState(item){
  if (!item || item.media_type !== 'movie') return '';
  const requestStatus = String(item.request && item.request.status || '').trim().toLowerCase();
  if (requestStatus === 'declined' || requestStatus === 'failed') return '';
  if (requestStatus === 'pending') return _t('browse.seerr.request_pending', null, 'Request pending in Seerr');
  if (requestStatus === 'approved') return _t('browse.seerr.request_approved', null, 'Request approved in Seerr');
  if (requestStatus === 'completed') return _t('browse.seerr.request_completed', null, 'Request completed in Seerr');
  if (requestStatus) return _t('browse.seerr.request_exists', null, 'Request already exists in Seerr');
  const mediaStatus = String(item.media_status || '').trim().toLowerCase();
  if (mediaStatus === 'pending') return _t('browse.seerr.request_pending', null, 'Request pending in Seerr');
  if (mediaStatus === 'processing') return _t('browse.seerr.request_processing', null, 'Request processing in Seerr');
  if (mediaStatus === 'partially_available') return _t('browse.seerr.partially_available', null, 'Partially available in Seerr');
  if (mediaStatus === 'available') return _t('browse.seerr.available_in_seerr', null, 'Available in Seerr');
  return '';
}

function _seerrRequestControls(item){
  const controls = document.createElement('div');
  controls.className = 'seerrRequestControls';
  const status = document.createElement('div'); status.className = 'seerrRequestResult'; status.setAttribute('role','status');
  if (item.playback_available) {
    const playback = document.createElement('div'); playback.className = 'seerrRequestButtons';
    const play = document.createElement('button'); play.type = 'button'; play.className = 'seerrRequestBtn seerrPlaybackBtn'; play.textContent = _t('remote.play', null, 'Play'); play.onclick = () => _seerrSubmitPlayback(item, 'play_now', play, status);
    const queue = document.createElement('button'); queue.type = 'button'; queue.className = 'seerrRequestBtn secondary'; queue.textContent = _t('queue.add_url', null, 'Add to queue'); queue.onclick = () => _seerrSubmitPlayback(item, 'play_last', queue, status);
    playback.append(play, queue); controls.appendChild(playback);
  }
  if (__seerrRequestMode === 'disabled' || (__seerrLastStatus?.writes_allowed === false && _seerrCanBrowse())) {
    const disabled = document.createElement('span'); disabled.className = 'seerrDisabledAction'; disabled.textContent = _t('browse.seerr.requests_disabled_operator', null, 'Requests are disabled by the operator'); controls.append(disabled, status); return controls;
  }
  if (__seerrRequestMode === 'caller_session' && !__seerrCallerConnected) {
    const connect = document.createElement('button'); connect.type = 'button'; connect.className = 'seerrRequestBtn'; connect.textContent = _t('browse.seerr.connect_seerr_account', null, 'Connect Seerr account'); connect.onclick = () => window.relaytvSeerr.startQuickConnect(); controls.append(connect, status); return controls;
  }
  if (item.media_type === 'movie') {
    const existingRequest = _seerrExistingMovieRequestState(item);
    if (existingRequest) {
      const existing = document.createElement('span'); existing.className = 'seerrExistingRequest'; existing.textContent = existingRequest; controls.append(existing, status); return controls;
    }
    const button = document.createElement('button'); button.type = 'button'; button.className = 'seerrRequestBtn'; button.textContent = _t('browse.seerr.request_movie', null, 'Request movie'); button.onclick = () => _seerrSubmitRequest(item, null, button, status); controls.append(button, status); return controls;
  }
  const seasons = (Array.isArray(item.seasons) ? item.seasons : []).filter(season => Number(season.season_number) >= 0);
  if (seasons.length) {
    const choices = document.createElement('div'); choices.className = 'seerrSeasonChoices';
    seasons.forEach(season => {
      const label = document.createElement('label'); label.className = 'seerrSeasonChoice';
      const input = document.createElement('input'); input.type = 'checkbox'; input.value = String(Number(season.season_number));
      const text = document.createElement('span'); text.textContent = String(season.name || _t('browse.seerr.season_number', {number: season.season_number}, `Season ${season.season_number}`));
      label.append(input, text); choices.appendChild(label);
    });
    controls.appendChild(choices);
  }
  const actions = document.createElement('div'); actions.className = 'seerrRequestButtons';
  const selected = document.createElement('button'); selected.type = 'button'; selected.className = 'seerrRequestBtn'; selected.textContent = _t('browse.seerr.request_selected_seasons', null, 'Request selected seasons'); selected.onclick = () => {
    const values = Array.from(controls.querySelectorAll('.seerrSeasonChoice input:checked')).map(input => Number(input.value));
    if (!values.length) { status.textContent = _t('browse.seerr.select_at_least_one_season', null, 'Select at least one season.'); status.classList.add('err'); return; }
    _seerrSubmitRequest(item, values, selected, status);
  };
  const all = document.createElement('button'); all.type = 'button'; all.className = 'seerrRequestBtn secondary'; all.textContent = _t('browse.seerr.request_all_seasons', null, 'Request all seasons'); all.onclick = () => _seerrSubmitRequest(item, 'all', all, status);
  actions.append(selected, all); controls.append(actions, status); return controls;
}

async function _seerrSubmitPlayback(item, command, button, status){
  if (!__seerrVisible || !_seerrCanBrowse() || item !== __seerrDetailItem || !item.playback_available) return;
  button.disabled = true;
  status.classList.remove('err','ok');
  status.textContent = command === 'play_now'
    ? _t('browse.seerr.starting_playback', null, 'Starting playback…')
    : _t('browse.seerr.adding_to_queue', null, 'Adding to queue…');
  try {
    const response = await (
      (typeof window !== 'undefined' && window && window.RelayTvApi && typeof window.RelayTvApi.fetch === 'function')
        ? window.RelayTvApi.fetch('/seerr/playback', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({media_type:item.media_type, media_id:item.media_id, command})})
        : fetch('/seerr/playback', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({media_type:item.media_type, media_id:item.media_id, command})})
    );
    const body = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(_seerrErrorMessage(body, response.status));
    status.classList.add('ok');
    status.textContent = command === 'play_now'
      ? _t('browse.seerr.playback_started', null, 'Playback started on RelayTV.')
      : (body.queued
        ? _t('browse.seerr.added_to_queue', null, 'Added to the RelayTV queue.')
        : _t('browse.seerr.playback_started_idle_queue', null, 'Playback started because the queue was idle.'));
  } catch (error) {
    status.classList.add('err');
    status.textContent = error && error.message ? error.message : _t('browse.seerr.playback_failed', null, 'Playback failed.');
  } finally {
    button.disabled = false;
  }
}

async function _seerrSubmitRequest(item, seasons, button, status){
  if (!__seerrVisible || !_seerrCanBrowse() || item !== __seerrDetailItem
      || __seerrRequestMode === 'disabled' || !__seerrLastStatus.writes_allowed) return;
  button.disabled = true; status.classList.remove('err','ok'); status.textContent = _t('browse.seerr.sending_request', null, 'Sending request…');
  try {
    const response = await _seerrFetch('/seerr/requests', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({media_type:item.media_type, media_id:item.media_id, seasons, is_4k:false})});
    const body = await response.json().catch(() => ({}));
    if (item !== __seerrDetailItem) return;
    if (!response.ok) throw new Error(_seerrErrorMessage(body, response.status));
    status.classList.add('ok');
    status.textContent = body.created === false
      ? _t('browse.seerr.nothing_new_to_request', null, 'Nothing new to request.')
      : _t('browse.seerr.request_sent', null, 'Request sent to Seerr.');
    loadSeerrBrowse({append:false});
  } catch (error) {
    status.classList.add('err');
    status.textContent = error && error.message ? error.message : _t('browse.seerr.request_failed', null, 'Request failed.');
    button.disabled = false;
  }
}

function _seerrShowConnect(show){
  const backdrop = document.getElementById('seerrConnectBackdrop');
  if (!backdrop) return;
  backdrop.classList.toggle('hidden', !show);
  backdrop.setAttribute('aria-hidden', show ? 'false' : 'true');
  if (show) document.getElementById('seerrConnectClose')?.focus();
}

function _seerrStopQuickPoll(){
  if (__seerrQuickPollTimer) clearTimeout(__seerrQuickPollTimer);
  __seerrQuickPollTimer = 0; __seerrQuickBusy = false; __seerrQuickSerial += 1;
}

function closeSeerrQuickConnect(){
  _seerrStopQuickPoll(); __seerrQuickFlowId = ''; _seerrShowConnect(false);
}

async function startSeerrQuickConnect(){
  if (!__seerrVisible || !__seerrConfigured || __seerrRequestMode !== 'caller_session') return;
  if (__seerrCallerConnected) return;
  _seerrStopQuickPoll(); __seerrQuickFlowId = '';
  const serial = __seerrQuickSerial;
  const code = document.getElementById('seerrConnectCode');
  const status = document.getElementById('seerrConnectStatus');
  const retry = document.getElementById('seerrConnectRetry');
  if (code) code.textContent = '······';
  if (status) { status.classList.remove('err','ok'); status.textContent = _t('browse.seerr.starting_quick_connect', null, 'Starting Quick Connect…'); }
  if (retry) retry.classList.add('hidden');
  _seerrShowConnect(true);
  try {
    const response = await _seerrFetch('/integrations/seerr/session/quick-connect', {method:'POST'});
    const body = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(_seerrErrorMessage(body, response.status));
    if (serial !== __seerrQuickSerial || !__seerrVisible) return;
    __seerrQuickFlowId = String(body.flow_id || '');
    if (!__seerrQuickFlowId) throw new Error(_t('browse.seerr.quick_connect_not_started', null, 'Seerr did not start Quick Connect.'));
    if (code) code.textContent = String(body.code || '');
    if (status) status.textContent = _t('browse.seerr.waiting_for_jellyfin_approval', null, 'Waiting for approval in Jellyfin…');
    __seerrQuickPollTimer = setTimeout(_seerrPollQuickConnect, 1200);
  } catch (error) {
    if (serial !== __seerrQuickSerial || !__seerrVisible) return;
    if (status) { status.classList.add('err'); status.textContent = error && error.message ? error.message : _t('browse.seerr.quick_connect_failed', null, 'Quick Connect failed.'); }
    if (retry) retry.classList.remove('hidden');
  }
}

async function _seerrPollQuickConnect(){
  if (!__seerrQuickFlowId || __seerrQuickBusy || !__seerrVisible) return;
  const flowId = __seerrQuickFlowId;
  const serial = __seerrQuickSerial;
  __seerrQuickBusy = true;
  const status = document.getElementById('seerrConnectStatus');
  const retry = document.getElementById('seerrConnectRetry');
  try {
    const response = await _seerrFetch('/integrations/seerr/session/quick-connect/complete', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({flow_id:flowId})});
    const body = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(_seerrErrorMessage(body, response.status));
    if (serial !== __seerrQuickSerial || flowId !== __seerrQuickFlowId || !__seerrVisible) return;
    if (!body.connected) {
      __seerrQuickBusy = false;
      __seerrQuickPollTimer = setTimeout(_seerrPollQuickConnect, 2000);
      return;
    }
    if (status) { status.classList.add('ok'); status.textContent = _t('browse.seerr.connected_loading', null, 'Connected. Loading Seerr…'); }
    __seerrQuickFlowId = '';
    // The changed caller status retires this flow and reloads the catalog.
    await refreshSeerrStatus();
  } catch (error) {
    if (serial !== __seerrQuickSerial || !__seerrVisible) return;
    __seerrQuickFlowId = '';
    if (status) { status.classList.add('err'); status.textContent = error && error.message ? error.message : _t('browse.seerr.quick_connect_failed', null, 'Quick Connect failed.'); }
    if (retry) retry.classList.remove('hidden');
  } finally {
    if (serial === __seerrQuickSerial) __seerrQuickBusy = false;
  }
}

async function _seerrAccountAction(){
  if (!__seerrVisible || !__seerrConfigured || __seerrRequestMode !== 'caller_session') return;
  if (!__seerrCallerConnected) { startSeerrQuickConnect(); return; }
  if (!window.confirm(_t('browse.seerr.confirm_sign_out', null, 'Sign out of Seerr on this browser?'))) return;
  try { await _seerrFetch('/integrations/seerr/session/logout', {method:'POST'}); } catch (_e) {}
  await refreshSeerrStatus();
}

async function openSeerrDetail(mediaType, mediaId, fallbackTitle){
  if (!__seerrVisible || !_seerrCanBrowse()) return;
  const detail = document.getElementById('seerrDetail');
  const backdrop = document.getElementById('seerrDetailBackdrop');
  if (!detail || !backdrop) return;
  if (__seerrDetailController) __seerrDetailController.abort();
  const controller = new AbortController(); __seerrDetailController = controller;
  __seerrDetailItem = null;
  __seerrDetailRef = {media_type: String(mediaType || ''), media_id: Number(mediaId || 0)};
  const wasDetailOpen = !!(window.relaytvSeerr && window.relaytvSeerr.isDetailOpen());
  detail.classList.remove('hidden'); detail.setAttribute('aria-hidden', 'false');
  backdrop.classList.remove('hidden'); backdrop.setAttribute('aria-hidden', 'false');
  detail.textContent = fallbackTitle
    ? _t('browse.seerr.loading_named', {title: String(fallbackTitle)}, `Loading ${String(fallbackTitle)}…`)
    : _t('browse.seerr.loading_details', null, 'Loading details…');
  if (!wasDetailOpen) _uiPushLayer();
  try {
    const item = await _seerrFetchJson(_seerrDetailUrl(mediaType, mediaId), controller);
    if (__seerrDetailController !== controller || !__seerrVisible) return;
    __seerrDetailItem = item;
    _seerrRenderDetail(item);
    detail.querySelector('.seerrDetailClose')?.focus();
  } catch (error) {
    if (__seerrDetailController !== controller || (error && error.name === 'AbortError')) return;
    detail.textContent = error && error.message ? error.message : _t('browse.seerr.details_unavailable', null, 'Details unavailable.');
  } finally {
    if (__seerrDetailController === controller) __seerrDetailController = null;
  }
}

async function openSeerrShell(){
  if (!__seerrEnabled || __seerrVisible) return;
  __seerrLastFocus = document.activeElement;
  __seerrVisible = true;
  if (typeof syncAndroidStatusBarTheme === 'function') syncAndroidStatusBarTheme();
  const shell = document.getElementById('seerrShell');
  if (shell) { shell.classList.remove('hidden'); shell.setAttribute('aria-hidden', 'false'); }
  document.body.classList.add('seerrNoScroll');
  _uiPushLayer();
  await refreshSeerrStatus();
  if (!__seerrVisible || !__seerrEnabled) return;
  if (__seerrRequestMode === 'caller_session' && !__seerrCallerConnected) {
    startSeerrQuickConnect();
  } else {
    _seerrSelectSection(__seerrSection);
    document.getElementById('seerrBackBtn')?.focus();
  }
}

function _seerrPopLayers(count){
  if (typeof __uiNavDepth !== 'number' || __uiNavDepth < 1) return;
  const layersToPop = Math.min(__uiNavDepth, count);
  __uiNavDepth = Math.max(0, __uiNavDepth - layersToPop);
  const hasForcePopCounter = typeof __uiNavPendingForcePops === 'number';
  if (hasForcePopCounter) __uiNavPendingForcePops += 1;
  try {
    if (layersToPop > 1 && typeof history.go === 'function') history.go(-layersToPop);
    else history.back();
  } catch (_e) {
    if (hasForcePopCounter) __uiNavPendingForcePops = Math.max(0, __uiNavPendingForcePops - 1);
  }
}

function closeSeerrShell(options){
  const fromNav = !!(options && options.fromNav);
  const force = !!(options && options.force);
  const wasVisible = __seerrVisible;
  const wasDetailOpen = !!(window.relaytvSeerr && window.relaytvSeerr.isDetailOpen());
  if (!fromNav && !force && wasVisible && __uiNavDepth > 0) {
    try { history.back(); } catch (_e) {}
    return;
  }
  __seerrVisible = false;
  if (typeof syncAndroidStatusBarTheme === 'function') syncAndroidStatusBarTheme();
  _seerrCancelPendingSearch();
  closeSeerrQuickConnect();
  _seerrAbortBrowse(); _seerrCloseDetailNow();
  const shell = document.getElementById('seerrShell');
  if (shell) { shell.classList.add('hidden'); shell.setAttribute('aria-hidden', 'true'); }
  document.body.classList.remove('seerrNoScroll');
  if (!fromNav && force && wasVisible) _seerrPopLayers(wasDetailOpen ? 2 : 1);
  const focus = __seerrLastFocus && typeof __seerrLastFocus.focus === 'function' ? __seerrLastFocus : document.getElementById('seerrOpenBtn');
  if (focus) requestAnimationFrame(() => focus.focus());
  __seerrLastFocus = null;
}

function _seerrInvalidateCachedCatalog(){
  _seerrAbortBrowse();
  if (__seerrDetailController) {
    __seerrDetailController.abort();
    __seerrDetailController = null;
  }
  __seerrItems = [];
  __seerrPage = 1;
  __seerrTotalPages = 1;
  __seerrTotalResults = 0;
}

async function _seerrRefreshOpenDetailOnLocaleChange(mediaType, mediaId){
  if (__seerrDetailController) __seerrDetailController.abort();
  const controller = new AbortController();
  __seerrDetailController = controller;
  try {
    const refreshed = await _seerrFetchJson(_seerrDetailUrl(mediaType, mediaId), controller);
    if (__seerrDetailController !== controller || !__seerrVisible || !window.relaytvSeerr.isDetailOpen()) return;
    if (!refreshed || Number(refreshed.media_id) !== Number(mediaId)) return;
    __seerrDetailItem = refreshed;
    _seerrRenderDetail(refreshed);
  } catch (error) {
    // With nothing rendered yet, a swallowed error would leave "Loading…" up.
    const detail = document.getElementById('seerrDetail');
    if (__seerrDetailController === controller && !__seerrDetailItem && detail && !(error && error.name === 'AbortError')) {
      detail.textContent = error && error.message ? error.message : _t('browse.seerr.details_unavailable', null, 'Details unavailable.');
    }
  } finally {
    if (__seerrDetailController === controller) __seerrDetailController = null;
  }
}

function _seerrRerenderOnLocaleChange(){
  if (__seerrLastStatus) _seerrPaintStatus(__seerrLastStatus);
  if (!__seerrVisible) {
    _seerrInvalidateCachedCatalog();
    __seerrDetailItem = null;
    document.getElementById('seerrGrid')?.replaceChildren();
    return;
  }
  const detailOpen = window.relaytvSeerr.isDetailOpen();
  // While the first fetch is pending there is no item yet, only what was asked for.
  const detailRef = __seerrDetailItem || __seerrDetailRef;
  const detailType = detailOpen && detailRef ? String(detailRef.media_type || '') : '';
  const detailId = detailOpen && detailRef ? Number(detailRef.media_id || 0) : 0;
  if (detailOpen && __seerrDetailItem) {
    _seerrRenderDetail(__seerrDetailItem);
  }
  _seerrInvalidateCachedCatalog();
  if (!(__seerrRequestMode === 'caller_session' && !__seerrCallerConnected)) {
    loadSeerrBrowse({append:false});
  } else {
    _seerrRender();
    _seerrSetStatus(_t('browse.seerr.connect_to_browse', null, 'Connect your Seerr account to browse.'), false);
  }
  if (detailOpen && (detailType === 'movie' || detailType === 'tv') && detailId > 0) {
    _seerrRefreshOpenDetailOnLocaleChange(detailType, detailId);
  }
}

function bindSeerrUi(){
  document.getElementById('seerrOpenBtn')?.addEventListener('click', openSeerrShell);
  document.getElementById('seerrBackBtn')?.addEventListener('click', () => closeSeerrShell());
  document.getElementById('seerrMoreBtn')?.addEventListener('click', () => loadSeerrBrowse({append:true}));
  document.getElementById('seerrDetailBackdrop')?.addEventListener('click', () => closeSeerrDetail());
  document.getElementById('seerrConnection')?.addEventListener('click', _seerrAccountAction);
  document.getElementById('seerrConnectClose')?.addEventListener('click', closeSeerrQuickConnect);
  document.getElementById('seerrConnectRetry')?.addEventListener('click', startSeerrQuickConnect);
  document.querySelectorAll('.seerrTab').forEach(button => button.addEventListener('click', () => _seerrSelectSection(button.dataset.seerrSection)));
  document.getElementById('seerrRequestFilter')?.addEventListener('change', () => loadSeerrBrowse({append:false}));
  document.getElementById('seerrSearchInput')?.addEventListener('input', event => {
    _seerrCancelPendingSearch();
    const query = String(event.target.value || '').trim();
    __seerrSearchTimer = setTimeout(() => { __seerrSearchTimer = 0; __seerrQuery = query; loadSeerrBrowse({append:false}); }, 350);
  });
  window.addEventListener('keydown', event => {
    if (event.key !== 'Escape' || !__seerrVisible) return;
    if (!document.getElementById('seerrConnectBackdrop')?.classList.contains('hidden')) closeSeerrQuickConnect();
    else if (window.relaytvSeerr.isDetailOpen()) closeSeerrDetail();
    else closeSeerrShell();
    event.preventDefault();
  });
  document.addEventListener('visibilitychange', () => {
    if (document.visibilityState === 'visible' && __seerrVisible && __seerrSection === 'requests') loadSeerrBrowse({append:false});
  });
  if (__seerrRequestPoll) clearInterval(__seerrRequestPoll);
  __seerrRequestPoll = setInterval(() => {
    if (!__seerrVisible || document.visibilityState !== 'visible' || __seerrSection !== 'requests' || __seerrQuery) return;
    loadSeerrBrowse({append:false});
  }, __SEERR_REQUEST_POLL_MS);
  if (!__seerrLocaleBound) {
    __seerrLocaleBound = true;
    try {
      if (typeof window !== 'undefined' && window) {
        if (window.RelayTVI18n && typeof window.RelayTVI18n.onChange === 'function') {
          window.RelayTVI18n.onChange(_seerrRerenderOnLocaleChange);
        }
      }
    } catch (_e) {}
  }
  refreshSeerrStatus();
}

window.relaytvSeerr = {
  isOpen: () => __seerrVisible,
  isDetailOpen: () => !document.getElementById('seerrDetail')?.classList.contains('hidden'),
  close: closeSeerrShell,
  closeDetail: closeSeerrDetail,
  refreshStatus: refreshSeerrStatus,
  updateStatus: updateSeerrStatus,
  beginStatusRead: _seerrBeginStatusRead,
  get status(){ return __seerrLastStatus; },
  startQuickConnect: startSeerrQuickConnect,
};
