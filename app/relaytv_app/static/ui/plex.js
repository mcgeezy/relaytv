// SPDX-License-Identifier: GPL-3.0-only
// Plex personal-library browser and playback actions.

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

var _langLabel = (typeof _langLabel === 'function') ? _langLabel : function(code){
  const raw = String(code == null ? '' : code).trim();
  if (!raw) return '';
  try {
    const api = (typeof window !== 'undefined' && window) ? window.RelayTVI18n : null;
    if (api && typeof api.formatLanguageName === 'function') {
      const out = api.formatLanguageName(raw);
      if (typeof out === 'string' && out) return out;
    }
  } catch (_e) {}
  return raw.toUpperCase();
};

let __plexVisible = false;
let __plexReady = false;
let __plexLastStatus = null;
let __plexView = 'home';
let __plexQuery = '';
let __plexLibrary = null;
let __plexHomeRows = [];
let __plexLibrariesList = [];
let __plexItems = [];
let __plexTotalCount = 0;
let __plexDetailItem = null;
let __plexNextStart = null;
let __plexRequestController = null;
let __plexRequestSerial = 0;
let __plexDetailController = null;
let __plexDetailSerial = 0;
let __plexChildrenController = null;
let __plexChildrenSerial = 0;
let __plexSearchTimer = 0;
let __plexLastFocus = null;
let __plexDetailFocus = null;
let __plexLocaleBound = false;
const __PLEX_TIMEOUT_MS = 12000;
const __PLEX_PAGE_SIZE = 60;

function _plexBrowseErrorMessage(body, status){
  const detail = body && body.detail;
  if (detail && typeof detail === 'object' && detail.message) return String(detail.message);
  if (typeof detail === 'string') return detail;
  return _t('browse.plex.request_failed_http', {status}, `Request failed (HTTP ${status})`);
}

async function _plexFetchJson(url, controller){
  const timer = setTimeout(() => controller.abort(), __PLEX_TIMEOUT_MS);
  try {
    const response = await fetch(url, {cache:'no-store', signal:controller.signal});
    const body = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(_plexBrowseErrorMessage(body, response.status));
    return body;
  } finally {
    clearTimeout(timer);
  }
}

function _plexSetStatus(text, error){
  const node = document.getElementById('plexBrowseStatus');
  if (!node) return;
  node.textContent = String(text || '');
  node.classList.toggle('err', !!error);
}

// Settings and standalone refreshes share one publication order. A locale
// repaint uses the existing snapshot without superseding a pending read.
let __plexStatusSeq = 0;
function _plexBeginStatusRead(){
  const seq = ++__plexStatusSeq;
  return () => seq === __plexStatusSeq;
}

function _plexAccessKey(value){
  return JSON.stringify([value.enabled, value.linked, value.server_selected,
    value.account?.id || value.account?.username, value.server?.machine_id]);
}

function updatePlexStatus(status, current = _plexBeginStatusRead()){
  if (!current()) return null;
  const value = status && typeof status === 'object' ? status : {};
  const changed = __plexLastStatus && _plexAccessKey(value) !== _plexAccessKey(__plexLastStatus);
  __plexLastStatus = value;
  __plexReady = !!(value.enabled && value.linked && value.server_selected);
  if (changed) {
    if (__plexVisible) closePlexShell({fromNav:true, force:true});
    __plexHomeRows = [];
    __plexLibrariesList = [];
    __plexItems = [];
    __plexLibrary = null;
    __plexNextStart = null;
    document.getElementById('plexContent')?.replaceChildren();
    _plexSetMoreVisible(false);
    _plexSetStatus('', false);
  }
  _plexPaintStatus(value);
  return value;
}

function _plexPaintStatus(value){
  const launch = document.getElementById('plexOpenBtn');
  if (launch) {
    launch.classList.toggle('show', __plexReady);
    launch.disabled = !__plexReady;
  }
  if (typeof syncBrowseLaunchButtons === 'function') syncBrowseLaunchButtons();
  const connection = document.getElementById('plexConnection');
  if (connection) {
    connection.classList.toggle('up', __plexReady);
    connection.classList.toggle('down', !!value.enabled && !__plexReady);
    const server = value.server || {};
    const serverName = String(server.name || 'Plex Media Server');
    connection.textContent = __plexReady
      ? _t('browse.plex.connected_server', {server: serverName}, `Connected · ${serverName}`)
      : (value.enabled
        ? _t('browse.plex.setup_required', null, 'Setup required in Settings')
        : _t('common.disabled', null, 'Disabled'));
  }
}

async function refreshPlexStatus(){
  const current = _plexBeginStatusRead();
  try {
    const controller = new AbortController();
    return updatePlexStatus(await _plexFetchJson('/integrations/plex/status', controller), current);
  } catch (_error) {
    return updatePlexStatus({enabled:true, linked:false, server_selected:false}, current);
  }
}

function _plexAbortRequest(){
  if (__plexRequestController) __plexRequestController.abort();
  __plexRequestController = null;
}

function _plexFormatDuration(durationMs){
  const minutes = Math.round(Math.max(0, Number(durationMs || 0)) / 60000);
  if (!minutes) return '';
  const hours = Math.floor(minutes / 60);
  const rest = minutes % 60;
  return hours
    ? _t('browse.plex.duration_hours_minutes', {hours, minutes: rest}, `${hours}h ${rest}m`)
    : _t('browse.plex.duration_minutes', {minutes: rest}, `${rest}m`);
}

function _plexPoster(item){
  if (item.poster_url) {
    const image = document.createElement('img');
    image.className = 'plexPoster';
    image.loading = 'lazy';
    image.alt = '';
    image.src = String(item.poster_url);
    image.onerror = () => {
      const fallback = document.createElement('span');
      fallback.className = 'plexPoster plexPosterFallback';
      fallback.textContent = '›';
      image.replaceWith(fallback);
    };
    return image;
  }
  const fallback = document.createElement('span');
  fallback.className = 'plexPoster plexPosterFallback';
  fallback.textContent = '›';
  return fallback;
}

function _plexMoveCardFocus(source, key){
  if (!['ArrowLeft', 'ArrowRight', 'ArrowUp', 'ArrowDown'].includes(key)) return false;
  const grid = source && source.closest ? source.closest('.plexGrid') : null;
  const cards = grid ? Array.from(grid.querySelectorAll('.plexCard')) : [];
  const index = cards.indexOf(source);
  if (index < 0 || cards.length < 2) return false;
  let target = null;
  if (key === 'ArrowLeft' || key === 'ArrowRight') {
    target = cards[index + (key === 'ArrowLeft' ? -1 : 1)] || null;
  } else if (typeof source.getBoundingClientRect === 'function') {
    const sourceRect = source.getBoundingClientRect();
    const sourceX = sourceRect.left + sourceRect.width / 2;
    const sourceY = sourceRect.top + sourceRect.height / 2;
    const direction = key === 'ArrowUp' ? -1 : 1;
    const candidates = cards.filter(card => {
      if (card === source || typeof card.getBoundingClientRect !== 'function') return false;
      const rect = card.getBoundingClientRect();
      return direction * (rect.top + rect.height / 2 - sourceY) > 1;
    });
    candidates.sort((left, right) => {
      const leftRect = left.getBoundingClientRect();
      const rightRect = right.getBoundingClientRect();
      const leftY = Math.abs(leftRect.top + leftRect.height / 2 - sourceY);
      const rightY = Math.abs(rightRect.top + rightRect.height / 2 - sourceY);
      const leftX = Math.abs(leftRect.left + leftRect.width / 2 - sourceX);
      const rightX = Math.abs(rightRect.left + rightRect.width / 2 - sourceX);
      return (leftY - rightY) || (leftX - rightX);
    });
    target = candidates[0] || null;
  }
  if (!target || typeof target.focus !== 'function') return false;
  target.focus();
  if (typeof target.scrollIntoView === 'function') {
    target.scrollIntoView({block:'nearest', inline:'nearest'});
  }
  return true;
}

function _plexCard(item){
  const untitled = _t('browse.plex.untitled', null, 'Untitled');
  const itemTitle = String(item.title || untitled);
  const openTarget = String(item.title || _t('browse.plex.plex_item', null, 'Plex item'));
  const button = document.createElement('button');
  button.type = 'button';
  button.className = 'plexCard';
  button.dataset.itemId = String(item.id || '');
  button.dataset.itemTitle = itemTitle;
  button.setAttribute('aria-label', _t('browse.plex.open_item_aria', {title: openTarget}, `Open ${openTarget}`));
  button.appendChild(_plexPoster(item));
  const body = document.createElement('span');
  body.className = 'plexCardBody';
  const title = document.createElement('span');
  title.className = 'plexCardTitle';
  title.textContent = itemTitle;
  const meta = document.createElement('span');
  meta.className = 'plexCardMeta';
  meta.textContent = [item.subtitle || '', item.year || '', _plexFormatDuration(item.duration_ms)].filter(Boolean).join(' · ');
  body.append(title, meta);
  if (item.watched) {
    const watched = document.createElement('span');
    watched.className = 'plexWatched';
    watched.textContent = _t('browse.plex.watched', null, 'Watched');
    body.appendChild(watched);
  }
  button.appendChild(body);
  const progressValue = Math.max(0, Math.min(100, Number(item.progress || 0)));
  if (progressValue > 0 && progressValue < 100) {
    const progress = document.createElement('span');
    progress.className = 'plexProgress';
    const fill = document.createElement('span');
    fill.style.width = `${progressValue}%`;
    progress.appendChild(fill);
    button.appendChild(progress);
  }
  button.onclick = () => openPlexDetail(String(item.id || ''), title.textContent, button);
  button.addEventListener('keydown', event => {
    if (!_plexMoveCardFocus(button, event.key)) return;
    event.preventDefault();
    event.stopPropagation();
  });
  return button;
}

function _plexGrid(items){
  const grid = document.createElement('div');
  grid.className = 'plexGrid';
  (Array.isArray(items) ? items : []).forEach(item => grid.appendChild(_plexCard(item)));
  return grid;
}

function _plexEmpty(text){
  const node = document.createElement('div');
  node.className = 'plexBrowseStatus';
  node.textContent = String(text || _t('browse.plex.nothing_to_show', null, 'Nothing to show.'));
  return node;
}

function _plexLocalizeRowTitle(rawTitle){
  const title = String(rawTitle || '').trim();
  const lower = title.toLowerCase();
  if (lower === 'continue watching') return _t('browse.plex.row_continue_watching', null, 'Continue Watching');
  if (lower === 'on deck') return _t('browse.plex.row_on_deck', null, 'On Deck');
  if (lower === 'recently added') return _t('browse.plex.row_recently_added', null, 'Recently Added');
  if (lower === 'recently added movies') return _t('browse.plex.row_recently_added_movies', null, 'Recently Added Movies');
  if (lower === 'recently added tv') return _t('browse.plex.row_recently_added_tv', null, 'Recently Added TV');
  return title || 'Plex';
}

function _plexRenderRows(rows){
  const content = document.getElementById('plexContent');
  if (!content) return;
  content.replaceChildren();
  const values = Array.isArray(rows) ? rows : [];
  if (!values.length) {
    content.appendChild(_plexEmpty(_t('browse.plex.nothing_from_server', null, 'Nothing from this Plex server yet.')));
    return;
  }
  values.forEach(row => {
    const section = document.createElement('section');
    section.className = 'plexRow';
    const heading = document.createElement('h2');
    heading.textContent = _plexLocalizeRowTitle(row.title);
    section.append(heading, _plexGrid(row.items));
    content.appendChild(section);
  });
}

function _plexRenderItems(items, emptyText, appendFrom = 0){
  const content = document.getElementById('plexContent');
  if (!content) return;
  const grid = content.firstElementChild;
  if (appendFrom && grid?.classList.contains('plexGrid') && grid.children.length === appendFrom) {
    const page = document.createDocumentFragment();
    for (const item of items.slice(appendFrom)) page.appendChild(_plexCard(item));
    grid.appendChild(page);
    return;
  }
  content.replaceChildren();
  if (!items.length) content.appendChild(_plexEmpty(emptyText));
  else content.appendChild(_plexGrid(items));
}

function _plexRenderLibraries(libraries){
  const content = document.getElementById('plexContent');
  if (!content) return;
  content.replaceChildren();
  const values = Array.isArray(libraries) ? libraries : [];
  if (!values.length) {
    content.appendChild(_plexEmpty(_t('browse.plex.no_libraries_available', null, 'No movie or TV libraries are available.')));
    return;
  }
  const grid = document.createElement('div');
  grid.className = 'plexLibraryGrid';
  values.forEach(library => {
    const button = document.createElement('button');
    button.type = 'button';
    button.className = 'plexLibrary';
    const icon = document.createElement('span');
    icon.className = 'plexLibraryIcon';
    icon.textContent = library.type === 'show' ? '▣' : '▰';
    const copy = document.createElement('span');
    const title = document.createElement('strong');
    title.textContent = String(library.title || _t('browse.plex.plex_library', null, 'Plex Library'));
    const type = document.createElement('small');
    type.textContent = library.type === 'show'
      ? _t('browse.plex.type_tv_shows', null, 'TV shows')
      : _t('browse.plex.type_movies', null, 'Movies');
    copy.append(title, type);
    button.append(icon, copy);
    button.onclick = () => _plexOpenLibrary(library);
    grid.appendChild(button);
  });
  content.appendChild(grid);
}

function _plexSetActiveTab(view){
  document.querySelectorAll('.plexTab').forEach(button => {
    const active = button.dataset.plexView === view;
    button.classList.toggle('active', active);
    button.setAttribute('aria-selected', active ? 'true' : 'false');
  });
}

function _plexSetMoreVisible(visible){
  document.getElementById('plexMoreBtn')?.classList.toggle('hidden', !visible);
}

function _plexBeginRequest(){
  _plexAbortRequest();
  const controller = new AbortController();
  __plexRequestController = controller;
  const serial = ++__plexRequestSerial;
  return {controller, serial};
}

function _plexRequestCurrent(request){
  return __plexVisible && __plexRequestController === request.controller && __plexRequestSerial === request.serial;
}

function _plexFinishRequest(request){
  if (__plexRequestController === request.controller) __plexRequestController = null;
}

async function loadPlexHome(){
  __plexView = 'home';
  __plexQuery = '';
  __plexLibrary = null;
  __plexItems = [];
  __plexNextStart = null;
  _plexSetMoreVisible(false);
  _plexSetActiveTab('home');
  const request = _plexBeginRequest();
  _plexSetStatus(_t('browse.plex.loading_home', null, 'Loading Plex home…'), false);
  try {
    const payload = await _plexFetchJson('/plex/home?limit=20', request.controller);
    if (!_plexRequestCurrent(request)) return;
    __plexHomeRows = Array.isArray(payload.rows) ? payload.rows : [];
    _plexRenderRows(__plexHomeRows);
    _plexSetStatus('', false);
  } catch (error) {
    if (error && error.name === 'AbortError') return;
    __plexHomeRows = [];
    _plexSetStatus(error && error.message ? error.message : _t('browse.plex.unavailable', null, 'Plex is unavailable.'), true);
    _plexRenderRows([]);
  } finally {
    _plexFinishRequest(request);
  }
}

async function loadPlexLibraries(){
  __plexView = 'libraries';
  __plexQuery = '';
  __plexLibrary = null;
  __plexItems = [];
  __plexNextStart = null;
  _plexSetMoreVisible(false);
  _plexSetActiveTab('libraries');
  const request = _plexBeginRequest();
  _plexSetStatus(_t('browse.plex.loading_libraries', null, 'Loading libraries…'), false);
  try {
    const payload = await _plexFetchJson('/plex/libraries', request.controller);
    if (!_plexRequestCurrent(request)) return;
    __plexLibrariesList = Array.isArray(payload.libraries) ? payload.libraries : [];
    _plexRenderLibraries(__plexLibrariesList);
    _plexSetStatus('', false);
  } catch (error) {
    if (error && error.name === 'AbortError') return;
    __plexLibrariesList = [];
    _plexSetStatus(error && error.message ? error.message : _t('browse.plex.libraries_unavailable', null, 'Libraries are unavailable.'), true);
    _plexRenderLibraries([]);
  } finally {
    _plexFinishRequest(request);
  }
}

async function _plexOpenLibrary(library){
  __plexView = 'library';
  __plexQuery = '';
  __plexLibrary = library;
  __plexItems = [];
  __plexNextStart = 0;
  _plexSetActiveTab('libraries');
  await loadPlexLibraryPage(false);
}

function _plexLibraryProgressText(libraryTitle, loaded, total){
  const libName = String(libraryTitle || _t('browse.plex.library_fallback', null, 'Library'));
  return _t('browse.plex.library_loaded_of_total', {library: libName, loaded, total}, `${libName} · ${loaded} of ${total}`);
}

async function loadPlexLibraryPage(append){
  if (!__plexLibrary) return;
  const start = append ? __plexNextStart : 0;
  if (append && !Number.isInteger(start)) return;
  const request = _plexBeginRequest();
  const more = document.getElementById('plexMoreBtn');
  if (!append) _plexSetMoreVisible(false);
  if (more) more.disabled = true;
  const libTitle = String(__plexLibrary.title || _t('browse.plex.library_lower', null, 'library'));
  _plexSetStatus(
    append
      ? _t('browse.plex.loading_more', null, 'Loading more…')
      : _t('browse.plex.loading_named', {title: libTitle}, `Loading ${libTitle}…`),
    false,
  );
  try {
    const params = new URLSearchParams({start:String(start), limit:String(__PLEX_PAGE_SIZE), sort:'title'});
    const path = `/plex/libraries/${encodeURIComponent(String(__plexLibrary.id || ''))}/items?${params.toString()}`;
    const payload = await _plexFetchJson(path, request.controller);
    if (!_plexRequestCurrent(request) || __plexView !== 'library') return;
    const pageItems = Array.isArray(payload.items) ? payload.items : [];
    const appendFrom = append ? __plexItems.length : 0;
    __plexItems = append ? __plexItems.concat(pageItems) : pageItems;
    __plexNextStart = Number.isInteger(payload.next_start) ? payload.next_start : null;
    _plexRenderItems(__plexItems, _t('browse.plex.library_empty', null, 'This library is empty.'), appendFrom);
    _plexSetMoreVisible(__plexNextStart !== null);
    const total = Math.max(__plexItems.length, Number(payload.count || 0));
    __plexTotalCount = total;
    _plexSetStatus(_plexLibraryProgressText(__plexLibrary.title, __plexItems.length, total), false);
  } catch (error) {
    if (!_plexRequestCurrent(request) || error?.name === 'AbortError') return;
    _plexSetStatus(error && error.message ? error.message : _t('browse.plex.library_items_unavailable', null, 'Library items are unavailable.'), true);
    if (!append) _plexRenderItems([], _t('browse.plex.library_load_failed', null, 'This library could not be loaded.'));
  } finally {
    if (more && _plexRequestCurrent(request)) more.disabled = false;
    _plexFinishRequest(request);
  }
}

async function searchPlex(query){
  __plexQuery = String(query || '').trim();
  if (!__plexQuery) {
    if (__plexView === 'libraries' || __plexView === 'library') await loadPlexLibraries();
    else await loadPlexHome();
    return;
  }
  __plexView = 'search';
  __plexLibrary = null;
  __plexItems = [];
  __plexNextStart = null;
  _plexSetMoreVisible(false);
  _plexSetActiveTab('');
  const request = _plexBeginRequest();
  _plexSetStatus(_t('browse.plex.searching_for', {query: __plexQuery}, `Searching for “${__plexQuery}”…`), false);
  try {
    const payload = await _plexFetchJson(`/plex/search?q=${encodeURIComponent(__plexQuery)}&limit=60`, request.controller);
    if (!_plexRequestCurrent(request) || __plexView !== 'search') return;
    __plexItems = Array.isArray(payload.items) ? payload.items : [];
    _plexRenderItems(__plexItems, _t('browse.plex.no_matching_items', null, 'No matching movies or episodes.'));
    const count = Number(payload.count ?? __plexItems.length);
    __plexTotalCount = count;
    _plexSetStatus(_t('browse.plex.result_count', {count}, `${count} result${count === 1 ? '' : 's'}`), false);
  } catch (error) {
    if (error && error.name === 'AbortError') return;
    _plexSetStatus(error && error.message ? error.message : _t('browse.plex.search_failed', null, 'Search failed.'), true);
    _plexRenderItems([], _t('browse.plex.search_could_not_complete', null, 'Search could not be completed.'));
  } finally {
    _plexFinishRequest(request);
  }
}

function _plexCloseDetailNow(options){
  const restoreFocus = !(options && options.restoreFocus === false);
  __plexDetailSerial += 1;
  if (__plexDetailController) {
    try { __plexDetailController.abort(); } catch (_error) {}
    __plexDetailController = null;
  }
  __plexChildrenSerial += 1;
  if (__plexChildrenController) {
    try { __plexChildrenController.abort(); } catch (_error) {}
    __plexChildrenController = null;
  }
  __plexDetailItem = null;
  const detail = document.getElementById('plexDetail');
  const backdrop = document.getElementById('plexDetailBackdrop');
  if (detail) {
    detail.classList.add('hidden');
    detail.setAttribute('aria-hidden', 'true');
    detail.replaceChildren();
  }
  if (backdrop) {
    backdrop.classList.add('hidden');
    backdrop.setAttribute('aria-hidden', 'true');
  }
  const focus = __plexDetailFocus;
  __plexDetailFocus = null;
  if (restoreFocus && __plexVisible && focus && focus.isConnected !== false && typeof focus.focus === 'function') {
    requestAnimationFrame(() => focus.focus());
  }
}

function closePlexDetail(options){
  const fromNav = !!(options && options.fromNav);
  if (!fromNav && window.relaytvPlex.isDetailOpen() && __uiNavDepth > 0) {
    try { history.back(); } catch (_error) {}
    return;
  }
  _plexCloseDetailNow();
}

function _plexRenderDetail(item){
  const tt = (typeof _t === 'function') ? _t : (_k, _v, f) => (typeof f === 'string' ? f : String(_k));
  const ll = (typeof _langLabel === 'function') ? _langLabel : (c) => String(c == null ? '' : c).trim().toUpperCase();
  const detail = document.getElementById('plexDetail');
  if (!detail) return;
  detail.replaceChildren();
  const hero = document.createElement('div');
  hero.className = 'plexDetailHero';
  const heroBgUrl = String(item.backdrop_url || item.poster_url || '').replace(/["')\\\r\n]/g, '').trim();
  if (heroBgUrl) hero.style.backgroundImage = `url("${heroBgUrl}")`;
  const copy = document.createElement('div');
  copy.className = 'plexDetailCopy';
  const close = document.createElement('button');
  close.type = 'button';
  close.className = 'plexDetailClose';
  close.setAttribute('aria-label', tt('browse.plex.close_details', null, 'Close details'));
  close.textContent = '✕';
  close.onclick = () => closePlexDetail();
  const title = document.createElement('h2');
  title.id = 'plexDetailTitle';
  title.textContent = String(item.title || tt('browse.plex.plex_item', null, 'Plex item'));
  const meta = document.createElement('div');
  meta.className = 'plexDetailMeta';
  meta.textContent = [item.subtitle || '', item.year || '', item.content_rating || '', _plexFormatDuration(item.duration_ms)].filter(Boolean).join(' · ');
  copy.append(close, title, meta);
  hero.appendChild(copy);
  const body = document.createElement('div');
  body.className = 'plexDetailBody';
  if (item.tagline) {
    const tagline = document.createElement('p');
    tagline.className = 'plexDetailMeta';
    tagline.textContent = String(item.tagline);
    body.appendChild(tagline);
  }
  const summary = document.createElement('p');
  summary.className = 'plexDetailSummary';
  summary.textContent = String(item.summary || tt('browse.plex.no_summary', null, 'No summary is available.'));
  body.appendChild(summary);
  const genres = Array.isArray(item.genres) ? item.genres : [];
  if (genres.length) {
    const pills = document.createElement('div');
    pills.className = 'plexPills';
    genres.forEach(value => {
      const pill = document.createElement('span');
      pill.className = 'plexPill';
      pill.textContent = String(value);
      pills.appendChild(pill);
    });
    body.appendChild(pills);
  }
  if (item.children_available) {
    const children = document.createElement('section');
    children.className = 'plexChildren';
    const heading = document.createElement('h3');
    heading.textContent = item.type === 'show'
      ? tt('browse.plex.seasons', null, 'Seasons')
      : tt('browse.plex.episodes', null, 'Episodes');
    const content = document.createElement('div');
    content.className = 'plexGrid';
    content.textContent = tt('common.loading', null, 'Loading…');
    children.append(heading, content);
    body.appendChild(children);
    _plexLoadChildren(String(item.id || ''), content);
  } else if (item.type === 'movie' || item.type === 'episode') {
    const actions = document.createElement('div');
    actions.className = 'plexActions';
    const versions = Array.isArray(item.versions) ? item.versions.filter(version => version && version.id) : [];
    let versionSelect = null;
    if (versions.length > 1) {
      const versionLabel = document.createElement('label');
      versionLabel.className = 'plexVersion';
      const versionTitle = document.createElement('span');
      versionTitle.textContent = tt('browse.plex.version', null, 'Version');
      versionSelect = document.createElement('select');
      versionSelect.setAttribute('aria-label', tt('browse.plex.version_aria', null, 'Plex media version'));
      versions.forEach(version => {
        const option = document.createElement('option');
        option.value = String(version.id);
        option.textContent = String(version.label || tt('browse.plex.media_version', null, 'Media version'));
        versionSelect.appendChild(option);
      });
      versionLabel.append(versionTitle, versionSelect);
      actions.appendChild(versionLabel);
    }
    const versionTracks = version => ({
      audio: Array.isArray(version && version.audio_tracks) ? version.audio_tracks.filter(track => track && track.id) : [],
      subtitle: Array.isArray(version && version.subtitle_tracks) ? version.subtitle_tracks.filter(track => track && track.id) : [],
    });
    const formatTrackLabel = track => {
      const rawLabel = String((track && track.label) || '').trim();
      const langCode = String((track && (track.language_code || track.language)) || '').trim();
      if (!langCode) {
        return rawLabel || tt('browse.plex.media_track', null, 'Media track');
      }
      const localizedLang = ll(langCode);
      if (!rawLabel) {
        const codec = track && track.codec ? String(track.codec).toUpperCase() : '';
        return [localizedLang, codec].filter(Boolean).join(' · ') || tt('browse.plex.media_track', null, 'Media track');
      }
      try {
        const api = (typeof window !== 'undefined' && window) ? window.RelayTVI18n : null;
        if (api && typeof api.formatLanguageName === 'function') {
          const enLang = api.formatLanguageName(langCode, 'en');
          if (enLang && localizedLang && localizedLang !== enLang && rawLabel.startsWith(enLang)) {
            return localizedLang + rawLabel.slice(enLang.length);
          }
        }
      } catch (_e) {}
      if (rawLabel.toLowerCase() === langCode.toLowerCase()) return localizedLang || rawLabel;
      return rawLabel;
    };
    const selectedVersion = () => versions.find(version => String(version.id) === String(versionSelect ? versionSelect.value : '')) || versions[0] || null;
    const trackSelector = (title, ariaLabel, emptyLabel) => {
      const label = document.createElement('label');
      label.className = 'plexTrack';
      const heading = document.createElement('span');
      heading.textContent = title;
      const select = document.createElement('select');
      select.setAttribute('aria-label', ariaLabel);
      const empty = document.createElement('option');
      empty.value = '';
      empty.textContent = emptyLabel;
      select.appendChild(empty);
      label.append(heading, select);
      actions.appendChild(label);
      return select;
    };
    const hasAudioChoices = versions.some(version => versionTracks(version).audio.length > 1);
    const hasSubtitleChoices = versions.some(version => versionTracks(version).subtitle.length > 0);
    const audioSelect = hasAudioChoices ? trackSelector(
      tt('remote.audio', null, 'Audio'),
      tt('browse.plex.audio_track_aria', null, 'Plex audio track'),
      tt('browse.plex.plex_default', null, 'Plex default'),
    ) : null;
    const subtitleSelect = hasSubtitleChoices ? trackSelector(
      tt('remote.subtitles', null, 'Subtitles'),
      tt('browse.plex.subtitle_track_aria', null, 'Plex subtitle track'),
      tt('common.off', null, 'Off'),
    ) : null;
    const refreshTrackSelectors = () => {
      const tracks = versionTracks(selectedVersion());
      [[audioSelect, tracks.audio], [subtitleSelect, tracks.subtitle]].forEach(([select, values]) => {
        if (!select) return;
        const empty = select.children[0];
        select.replaceChildren(empty);
        values.forEach(track => {
          const option = document.createElement('option');
          option.value = String(track.id);
          option.textContent = formatTrackLabel(track);
          select.appendChild(option);
        });
        select.value = '';
      });
    };
    refreshTrackSelectors();
    if (versionSelect) versionSelect.onchange = refreshTrackSelectors;
    const choices = [[tt('queue.play_now', null, 'Play now'), 'play_now']];
    if (Number(item.view_offset_ms || 0) > 0) choices.push([tt('remote.resume', null, 'Resume'), 'resume']);
    choices.push([tt('remote.play_next', null, 'Play next'), 'play_next'], [tt('queue.add_url', null, 'Add to queue'), 'play_last']);
    choices.forEach(([label, command], index) => {
      const button = document.createElement('button');
      button.type = 'button';
      button.className = `plexAction${index === 0 ? ' primary' : ''}`;
      button.textContent = label;
      button.onclick = () => _plexRunAction(
        item,
        command,
        button,
        versionSelect ? versionSelect.value : '',
        audioSelect ? audioSelect.value : '',
        subtitleSelect ? subtitleSelect.value : '',
      );
      actions.appendChild(button);
    });
    const result = document.createElement('span');
    result.className = 'plexActionResult';
    result.setAttribute('aria-live', 'polite');
    actions.appendChild(result);
    body.appendChild(actions);
  }
  detail.append(hero, body);
}

async function _plexRunAction(item, command, source, versionId, audioId, subtitleId){
  if (!__plexReady || !__plexVisible || item !== __plexDetailItem) return;
  const actions = source && source.parentElement;
  const result = actions && actions.querySelector('.plexActionResult');
  const buttons = actions ? Array.from(actions.querySelectorAll('button')) : [];
  buttons.forEach(button => { button.disabled = true; });
  if (result) {
    result.textContent = command === 'play_last' || command === 'play_next'
      ? _t('browse.plex.adding', null, 'Adding…')
      : _t('browse.plex.starting', null, 'Starting…');
  }
  try {
    const response = await fetch('/plex/items/action', {
      method:'POST',
      cache:'no-store',
      headers:{'Content-Type':'application/json'},
      body:JSON.stringify({
        item_id:String(item.id || ''),
        command,
        version_id:String(versionId || ''),
        audio_id:String(audioId || ''),
        subtitle_id:String(subtitleId || ''),
      }),
    });
    const body = await response.json().catch(() => ({}));
    if (item !== __plexDetailItem) return;
    if (!response.ok) throw new Error(_plexBrowseErrorMessage(body, response.status));
    if (command === 'play_next' || command === 'play_last') {
      if (result) {
        result.textContent = command === 'play_next'
          ? _t('browse.plex.added_next', null, 'Added next.')
          : _t('browse.plex.added_to_queue', null, 'Added to queue.');
      }
    } else {
      closePlexShell({force: true});
    }
  } catch (error) {
    if (result) result.textContent = error && error.message ? error.message : _t('browse.plex.action_failed', null, 'Plex action failed.');
  } finally {
    buttons.forEach(button => { button.disabled = false; });
  }
}

async function _plexLoadChildren(itemId, host){
  if (__plexChildrenController) {
    try { __plexChildrenController.abort(); } catch (_error) {}
  }
  const controller = new AbortController();
  const serial = ++__plexChildrenSerial;
  __plexChildrenController = controller;
  try {
    const payload = await _plexFetchJson(`/plex/items/${encodeURIComponent(itemId)}/children?limit=100`, controller);
    if (__plexChildrenController !== controller || serial !== __plexChildrenSerial || !__plexVisible || !window.relaytvPlex.isDetailOpen()) return;
    host.replaceChildren();
    const items = Array.isArray(payload.items) ? payload.items : [];
    if (!items.length) host.appendChild(_plexEmpty(_t('browse.plex.nothing_listed_here', null, 'Nothing is listed here.')));
    else items.forEach(item => host.appendChild(_plexCard(item)));
  } catch (error) {
    if (__plexChildrenController !== controller || serial !== __plexChildrenSerial || (error && error.name === 'AbortError')) return;
    host.replaceChildren(_plexEmpty(error && error.message ? error.message : _t('browse.plex.could_not_load_list', null, 'Could not load this list.')));
  } finally {
    if (__plexChildrenController === controller) __plexChildrenController = null;
  }
}

async function openPlexDetail(itemId, fallbackTitle, source){
  const detail = document.getElementById('plexDetail');
  const backdrop = document.getElementById('plexDetailBackdrop');
  if (!__plexReady || !__plexVisible || source?.isConnected === false || !detail || !backdrop || !itemId) return;
  __plexDetailItem = null;
  if (__plexDetailController) {
    try { __plexDetailController.abort(); } catch (_error) {}
  }
  __plexChildrenSerial += 1;
  if (__plexChildrenController) {
    try { __plexChildrenController.abort(); } catch (_error) {}
    __plexChildrenController = null;
  }
  const controller = new AbortController();
  const serial = ++__plexDetailSerial;
  __plexDetailController = controller;
  const wasOpen = !detail.classList.contains('hidden');
  __plexDetailFocus = source && typeof source.focus === 'function' ? source : document.activeElement;
  detail.classList.remove('hidden');
  detail.setAttribute('aria-hidden', 'false');
  detail.textContent = fallbackTitle
    ? _t('browse.plex.loading_named', {title: String(fallbackTitle)}, `Loading ${String(fallbackTitle)}…`)
    : _t('browse.plex.loading_details', null, 'Loading details…');
  backdrop.classList.remove('hidden');
  backdrop.setAttribute('aria-hidden', 'false');
  if (!wasOpen) _uiPushLayer();
  try {
    const payload = await _plexFetchJson(`/plex/items/${encodeURIComponent(itemId)}`, controller);
    if (__plexDetailController !== controller || serial !== __plexDetailSerial || !__plexVisible || !window.relaytvPlex.isDetailOpen()) return;
    __plexDetailItem = payload.item || {};
    _plexRenderDetail(__plexDetailItem);
    detail.querySelector('.plexDetailClose')?.focus();
  } catch (error) {
    if (__plexDetailController !== controller || serial !== __plexDetailSerial || (error && error.name === 'AbortError')) return;
    detail.textContent = error && error.message ? error.message : _t('browse.plex.details_unavailable', null, 'Details are unavailable.');
  } finally {
    if (__plexDetailController === controller) __plexDetailController = null;
  }
}

async function openPlexShell(){
  if (!__plexReady || __plexVisible) return;
  if (typeof _setPreferredBrowseProvider === 'function') _setPreferredBrowseProvider('plex');
  if (typeof syncBrowseLaunchButtons === 'function') syncBrowseLaunchButtons();
  __plexLastFocus = document.activeElement;
  __plexVisible = true;
  if (typeof syncAndroidStatusBarTheme === 'function') syncAndroidStatusBarTheme();
  const shell = document.getElementById('plexShell');
  if (shell) {
    shell.classList.remove('hidden');
    shell.setAttribute('aria-hidden', 'false');
  }
  document.body.classList.add('plexNoScroll');
  _uiPushLayer();
  await refreshPlexStatus();
  if (!__plexVisible || !__plexReady) return;
  await loadPlexHome();
  if (!__plexVisible) return;
  document.getElementById('plexBackBtn')?.focus();
}

function closePlexShell(options){
  const fromNav = !!(options && options.fromNav);
  const force = !!(options && options.force);
  const wasVisible = __plexVisible;
  const wasDetailOpen = !!(window.relaytvPlex && window.relaytvPlex.isDetailOpen());
  if (!fromNav && !force && wasVisible && __uiNavDepth > 0) {
    try { history.back(); } catch (_error) {}
    return;
  }
  __plexVisible = false;
  if (__plexSearchTimer) clearTimeout(__plexSearchTimer);
  __plexSearchTimer = 0;
  _plexAbortRequest();
  _plexCloseDetailNow({restoreFocus:false});
  const shell = document.getElementById('plexShell');
  if (shell) {
    shell.classList.add('hidden');
    shell.setAttribute('aria-hidden', 'true');
  }
  document.body.classList.remove('plexNoScroll');
  if (typeof syncAndroidStatusBarTheme === 'function') syncAndroidStatusBarTheme();
  if (!fromNav && force && wasVisible && __uiNavDepth > 0) {
    const layersToPop = Math.min(__uiNavDepth, wasDetailOpen ? 2 : 1);
    __uiNavDepth = Math.max(0, __uiNavDepth - layersToPop);
    const hasForcePopCounter = typeof __uiNavPendingForcePops === 'number';
    if (hasForcePopCounter) __uiNavPendingForcePops += 1;
    try {
      if (layersToPop > 1 && typeof history.go === 'function') history.go(-layersToPop);
      else history.back();
    } catch (_error) {
      if (hasForcePopCounter) __uiNavPendingForcePops = Math.max(0, __uiNavPendingForcePops - 1);
    }
  }
  const focus = __plexLastFocus && typeof __plexLastFocus.focus === 'function'
    ? __plexLastFocus
    : document.getElementById('plexOpenBtn');
  if (focus) requestAnimationFrame(() => focus.focus());
  __plexLastFocus = null;
}

function _plexRerenderOnLocaleChange(){
  if (__plexLastStatus) _plexPaintStatus(__plexLastStatus);
  if (!__plexVisible) return;
  if (__plexView === 'home') {
    _plexRenderRows(__plexHomeRows);
  } else if (__plexView === 'libraries') {
    _plexRenderLibraries(__plexLibrariesList);
  } else if (__plexView === 'library' && __plexLibrary) {
    _plexRenderItems(__plexItems, _t('browse.plex.library_empty', null, 'This library is empty.'));
    _plexSetStatus(_plexLibraryProgressText(__plexLibrary.title, __plexItems.length, __plexTotalCount), false);
  } else if (__plexView === 'search') {
    _plexRenderItems(__plexItems, _t('browse.plex.no_matching_items', null, 'No matching movies or episodes.'));
    const count = __plexTotalCount;
    _plexSetStatus(_t('browse.plex.result_count', {count}, `${count} result${count === 1 ? '' : 's'}`), false);
  }
  if (window.relaytvPlex.isDetailOpen() && __plexDetailItem) {
    _plexRenderDetail(__plexDetailItem);
  }
}

function bindPlexUi(){
  document.getElementById('plexOpenBtn')?.addEventListener('click', openPlexShell);
  document.getElementById('plexBackBtn')?.addEventListener('click', () => closePlexShell({force: true}));
  document.getElementById('plexDetailBackdrop')?.addEventListener('click', () => closePlexDetail());
  document.getElementById('plexMoreBtn')?.addEventListener('click', () => loadPlexLibraryPage(true));
  document.querySelectorAll('.plexTab').forEach(button => button.addEventListener('click', () => {
    if (__plexSearchTimer) clearTimeout(__plexSearchTimer);
    __plexSearchTimer = 0;
    const input = document.getElementById('plexSearchInput');
    if (input) input.value = '';
    if (button.dataset.plexView === 'libraries') loadPlexLibraries();
    else loadPlexHome();
  }));
  document.getElementById('plexSearchInput')?.addEventListener('input', event => {
    if (__plexSearchTimer) clearTimeout(__plexSearchTimer);
    const query = String(event.target.value || '').trim();
    __plexSearchTimer = setTimeout(() => {
      __plexSearchTimer = 0;
      searchPlex(query);
    }, 350);
  });
  window.addEventListener('keydown', event => {
    if (event.key !== 'Escape' || !__plexVisible) return;
    if (window.relaytvPlex.isDetailOpen()) closePlexDetail();
    else closePlexShell();
    event.preventDefault();
  });
  if (!__plexLocaleBound) {
    __plexLocaleBound = true;
    try {
      if (typeof window !== 'undefined' && window && window.RelayTVI18n && typeof window.RelayTVI18n.onChange === 'function') {
        window.RelayTVI18n.onChange(_plexRerenderOnLocaleChange);
      }
    } catch (_e) {}
  }
  refreshPlexStatus();
}

window.relaytvPlex = {
  isOpen: () => __plexVisible,
  isDetailOpen: () => !document.getElementById('plexDetail')?.classList.contains('hidden'),
  close: closePlexShell,
  closeDetail: closePlexDetail,
  refreshStatus: refreshPlexStatus,
  updateStatus: updatePlexStatus,
  beginStatusRead: _plexBeginStatusRead,
  accessKey: _plexAccessKey,
  get status(){ return __plexLastStatus; },
};
