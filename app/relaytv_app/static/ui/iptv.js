// IPTV browse, favorites, ordering, source, and discovery UI.
(function(){
  'use strict';

  function _t(key, vars, fallback){
    try {
      const api = (typeof window !== 'undefined' && window) ? window.RelayTVI18n : null;
      if (api && typeof api.t === 'function') {
        const out = api.t(key, vars || undefined);
        if (typeof out === 'string' && out && out !== key) return out;
      }
    } catch (_e) {}
    return (typeof fallback === 'string') ? fallback : String(key);
  }

  function _langLabel(code){
    const raw = String(code == null ? '' : code).trim();
    if (!raw) return '';
    try {
      const api = (typeof window !== 'undefined' && window) ? window.RelayTVI18n : null;
      if (api && typeof api.formatLanguageName === 'function') {
        const out = api.formatLanguageName(raw);
        if (typeof out === 'string' && out) return out;
      }
    } catch (_e) {}
    return raw;
  }

  function mkEl(tag){
    if (typeof document !== 'undefined' && document && typeof document.createElement === 'function') {
      return document.createElement(tag);
    }
    return {
      tagName: String(tag || 'div').toUpperCase(),
      className: '',
      value: '',
      disabled: false,
      textContent: '',
      dataset: {},
      style: {},
      children: [],
      classList: { add(){}, remove(){}, toggle(){}, contains(){ return false; } },
      setAttribute(){},
      appendChild(c){ if (c) this.children.push(c); return c; },
      append(...cs){ cs.forEach((c) => this.appendChild(c)); },
    };
  }

  function setChildren(host, nodes){
    if (!host) return;
    if (typeof host.replaceChildren === 'function') {
      host.replaceChildren(...nodes);
      return;
    }
    if (Array.isArray(host.children)) host.children.length = 0;
    nodes.forEach((n) => { if (typeof host.appendChild === 'function') host.appendChild(n); });
  }

  const state = {
    visible: false,
    enabled: false,
    lastChannelCount: 0,
    tab: 'channels',
    sources: [],
    directoryItems: null,
    directoryController: null,
    directorySerial: 0,
    groups: [],
    lastFocus: null,
    lastPlayed: null,
    openMenu: null,
    directoryTimer: 0,
    // Link-driven navigation: My channels is home; Discover/Sources are pushed
    // onto this stack and popped by Back.
    nav: [],
    // Two channel browsers over the same catalog: the curated "My channels"
    // home (chan, favorites floated into their own section) and the
    // full-catalog explorer (disc).
    chan: { channels: [], favorites: [], total: 0, offset: 0, hasMore: false, busy: false, pendingReload: false, searchTimer: 0 },
    disc: { channels: [], total: 0, offset: 0, hasMore: false, busy: false, pendingReload: false, searchTimer: 0 },
  };
  const GRID = { chan: 'iptvChannelGrid', disc: 'iptvDiscoverGrid' };
  const MORE = { chan: 'iptvMoreBtn', disc: 'iptvDiscoverMoreBtn' };
  const $ = (id) => document.getElementById(id);

  async function api(path, opts){
    const final = Object.assign({cache:'no-store'}, opts || {});
    if (final.body && typeof final.body !== 'string') {
      final.headers = Object.assign({'Content-Type':'application/json'}, final.headers || {});
      final.body = JSON.stringify(final.body);
    }
    const fetcher = (typeof window !== 'undefined' && window && window.RelayTvApi && typeof window.RelayTvApi.fetch === 'function')
      ? window.RelayTvApi.fetch
      : fetch;
    const res = await fetcher(path, final);
    let body = {};
    try { body = await res.json(); } catch (_e) {}
    if (!res.ok) throw new Error(body.detail || _t('browse.iptv.request_failed', {status: res.status}, `Request failed (${res.status})`));
    return body;
  }

  function setStatus(message, bad){
    const el = $('iptvStatus');
    if (!el) return;
    el.textContent = String(message || '');
    el.classList.toggle('bad', !!bad);
  }

  // Keep the "On now" highlight in sync with the authoritative status — correct
  // after reload, playback from another client, or when playback stops.
  function syncNowPlaying(status){
    const np = status && status.now_playing;
    const sid = np && np.iptv_source_id ? String(np.iptv_source_id) : '';
    const cid = np && np.iptv_channel_id ? String(np.iptv_channel_id) : '';
    const next = (sid && cid) ? {source_id:sid, channel_id:cid} : null;
    const prev = state.lastPlayed;
    const same = (!next && !prev) || (next && prev && next.source_id === prev.source_id && next.channel_id === prev.channel_id);
    if (same) return;
    state.lastPlayed = next;
    if (state.visible) markPlaying();
  }

  function syncLaunchTitle(){
    const button = $('iptvOpenBtn');
    if (!button) return;
    const count = Number(state.lastChannelCount || 0);
    button.title = count
      ? _t('browse.iptv.watch_live_tv_count', {count}, `Watch live TV · ${count} channel${count === 1 ? '' : 's'}`)
      : _t('header.watch_live_tv', null, 'Watch live TV');
  }

  window.iptvUpdateLaunch = function(status){
    state.enabled = !!(status && status.iptv_enabled);
    if (status && Object.prototype.hasOwnProperty.call(status, 'iptv_channel_count')) {
      state.lastChannelCount = Number(status.iptv_channel_count || 0);
    }
    const settingsBackdrop = $('settingsBackdrop');
    const settingsOpen = !!(settingsBackdrop && settingsBackdrop.classList && !settingsBackdrop.classList.contains('hidden'));
    if (
      status
      && Object.prototype.hasOwnProperty.call(status, 'iptv_enabled')
      && $('setIptvEnabled')
      && !settingsOpen
      && !(typeof __settingsDirty === 'boolean' && __settingsDirty)
    ) {
      $('setIptvEnabled').checked = state.enabled;
    }
    syncNowPlaying(status);
    const button = $('iptvOpenBtn');
    if (button) {
      button.classList.toggle('show', state.enabled);
      button.disabled = !state.enabled;
      syncLaunchTitle();
    }
    if (!state.enabled && state.visible) closeShell({force:true});
  };

  function showShell(show){
    state.visible = !!show;
    const shell = $('iptvShell');
    if (!shell) return;
    shell.classList.toggle('hidden', !show);
    shell.setAttribute('aria-hidden', show ? 'false' : 'true');
    document.body.classList.toggle('iptvNoScroll', !!show);
  }

  async function openShell(){
    if (!state.enabled || state.visible) return;
    const shell = $('iptvShell');
    const wasHidden = !shell || shell.classList.contains('hidden');
    state.lastFocus = document.activeElement;
    showShell(true);
    if (wasHidden && typeof _uiPushLayer === 'function') _uiPushLayer();
    setStatus(_t('common.loading', null, 'Loading…'));
    $('iptvBackBtn')?.focus();
    try {
      await loadSources();
      // First run (no sources) opens Sources — add a playlist or pick a free
      // provider — with Back returning to My channels.
      if (state.sources.length) { state.nav = []; await selectTab('channels'); }
      else { state.nav = ['channels']; await selectTab('sources'); }
    } catch (error) {
      setStatus(error.message, true);
    }
  }

  function closeShell(opts){
    const fromNav = !!(opts && opts.fromNav);
    const force = !!(opts && opts.force);
    const wasVisible = state.visible;
    if (!fromNav && !force && wasVisible && typeof __uiNavDepth === 'number' && __uiNavDepth > 0) {
      try { history.back(); } catch (_e) {}
      return;
    }
    closeMenu();
    showShell(false);
    if (!fromNav && force && wasVisible && typeof __uiNavDepth === 'number' && __uiNavDepth > 0) {
      __uiNavDepth = Math.max(0, __uiNavDepth - 1);
      const hasForcePopCounter = typeof __uiNavPendingForcePops === 'number';
      if (hasForcePopCounter) __uiNavPendingForcePops += 1;
      try { history.back(); } catch (_e) {
        if (hasForcePopCounter) __uiNavPendingForcePops = Math.max(0, __uiNavPendingForcePops - 1);
      }
    }
    if ($('iptvShell')?.classList.contains('fromSettings')) {
      $('iptvShell').classList.remove('fromSettings');
      $('setIptvManageSourcesBtn').disabled = false;
    }
    if (typeof resumeSettings === 'function' && resumeSettings($('setIptvManageSourcesBtn'))) return;
    const target = state.lastFocus && typeof state.lastFocus.focus === 'function' ? state.lastFocus : $('iptvOpenBtn');
    target?.focus();
  }

  async function openSourcesFromSettings(trigger = null){
    if (!state.enabled) {
      await api('/settings', {method:'POST', body:{iptv_enabled:true, apply_now:false}});
      state.enabled = true;
      window.iptvUpdateLaunch({iptv_enabled:true});
      if (trigger && typeof __settingsBaseline !== 'undefined' && __settingsBaseline) {
        __settingsBaseline.setIptvEnabled = true;
        _recomputeSettingsDirty();
      }
    }
    if (trigger) {
      if ($('settingsBackdrop')?.classList.contains('hidden')) return;
      if (typeof suspendSettings === 'function') suspendSettings(trigger);
      $('iptvShell')?.classList.add('fromSettings');
    }
    if (!state.visible) {
      const shell = $('iptvShell');
      const wasHidden = !shell || shell.classList.contains('hidden');
      state.lastFocus = document.activeElement;
      showShell(true);
      if (wasHidden && typeof _uiPushLayer === 'function') _uiPushLayer();
      $('iptvBackBtn')?.focus();
    }
    state.nav = [];
    await selectTab('sources');
  }

  window.relaytvIptv = {
    isOpen: () => state.visible,
    close: closeShell,
    openSources: openSourcesFromSettings,
  };

  async function loadSources(){
    const result = await api('/iptv/sources');
    state.sources = Array.isArray(result.items) ? result.items : [];
    renderSources();
    const n = state.sources.length;
    setStatus(_t('browse.iptv.source_count', {count: n}, `${n} source${n === 1 ? '' : 's'}`));
  }

  // ---- Channel browsers (chan + disc) ----------------------------------

  function discQuery(reset){
    const ctx = state.disc;
    const params = new URLSearchParams();
    const q = $('iptvDiscoverSearch')?.value.trim();
    if (q) params.set('q', q);
    if ($('iptvDiscoverGroup')?.value) params.set('group', $('iptvDiscoverGroup').value);
    params.set('sort', 'name');
    params.set('visibility', 'visible');
    params.set('offset', String(reset ? 0 : ctx.offset));
    params.set('limit', '60');
    return params;
  }

  async function loadGrid(which, reset){
    if (which === 'chan') return loadChan(reset);
    const ctx = state.disc;
    if (ctx.busy) {
      if (reset) ctx.pendingReload = true;
      return;
    }
    ctx.busy = true;
    ctx.pendingReload = false;
    if (reset) { ctx.offset = 0; ctx.channels = []; }
    setStatus(_t('browse.iptv.loading_channels', null, 'Loading channels…'));
    try {
      const result = await api(`/iptv/channels?${discQuery(!!reset).toString()}`);
      const incoming = Array.isArray(result.items) ? result.items : [];
      const appendFrom = reset ? 0 : ctx.channels.length;
      ctx.channels = reset ? incoming : ctx.channels.concat(incoming);
      ctx.offset = ctx.channels.length;
      ctx.hasMore = !!result.has_more;
      ctx.total = Number(result.total || 0);
      state.groups = Array.isArray(result.groups) ? result.groups : [];
      updateGroups(state.groups);
      renderDisc(appendFrom);
      setStatus(_t('browse.iptv.channel_count', {count: ctx.total}, `${ctx.total} channel${ctx.total === 1 ? '' : 's'}`));
    } catch (error) {
      renderEmpty('disc', error.message);
      setStatus(error.message, true);
    } finally {
      ctx.busy = false;
      if (ctx.pendingReload) {
        ctx.pendingReload = false;
        loadGrid('disc', true);
      }
    }
  }

  // My channels: favorites are fetched separately so they always float to a
  // section at the top, and the paginated main list excludes them.
  async function loadChan(reset){
    const ctx = state.chan;
    if (ctx.busy) {
      if (reset) ctx.pendingReload = true;
      return;
    }
    ctx.busy = true;
    ctx.pendingReload = false;
    if (reset) { ctx.offset = 0; ctx.channels = []; }
    setStatus(_t('browse.iptv.loading_channels', null, 'Loading channels…'));
    try {
      const q = $('iptvSearch')?.value.trim() || '';
      // visibility=all so added channels that go unavailable or whose source
      // dropped them still appear in My Channels to retry or remove.
      const main = new URLSearchParams({added_only:'true', visibility:'all', sort:'manual', offset:String(reset ? 0 : ctx.offset), limit:'60'});
      if (q) main.set('q', q);
      const requests = [api(`/iptv/channels?${main.toString()}`)];
      if (reset) {
        const fav = new URLSearchParams({added_only:'true', favorites:'true', visibility:'all', sort:'manual', offset:'0', limit:'200'});
        if (q) fav.set('q', q);
        requests.push(api(`/iptv/channels?${fav.toString()}`));
      }
      const [mainRes, favRes] = await Promise.all(requests);
      if (reset) ctx.favorites = Array.isArray(favRes && favRes.items) ? favRes.items : [];
      // Only drop favorites we actually rendered in the Favorites section; any
      // past the fetched cap fall through to the main list instead of vanishing.
      const favIds = new Set(ctx.favorites.map((row) => `${row.source_id}/${row.channel_id}`));
      const rawItems = Array.isArray(mainRes.items) ? mainRes.items : [];
      ctx.offset = (reset ? 0 : ctx.offset) + rawItems.length;
      const incoming = rawItems.filter((row) => !favIds.has(`${row.source_id}/${row.channel_id}`));
      const appendFrom = reset ? 0 : ctx.channels.length;
      ctx.channels = reset ? incoming : ctx.channels.concat(incoming);
      ctx.hasMore = !!mainRes.has_more;
      ctx.total = Number(mainRes.total || 0);
      renderChan(appendFrom);
      setStatus(_t('browse.iptv.channel_count', {count: ctx.total}, `${ctx.total} channel${ctx.total === 1 ? '' : 's'}`));
    } catch (error) {
      renderEmpty('chan', error.message);
      setStatus(error.message, true);
    } finally {
      ctx.busy = false;
      if (ctx.pendingReload) {
        ctx.pendingReload = false;
        loadChan(true);
      }
    }
  }

  function updateGroups(groups){
    const select = $('iptvDiscoverGroup');
    if (!select) return;
    const selected = select.value;
    const allOpt = mkEl('option');
    allOpt.value = '';
    allOpt.textContent = _t('browse.iptv.all_groups', null, 'All groups');
    const nodes = [allOpt];
    groups.forEach((group) => {
      const opt = mkEl('option');
      opt.value = String(group);
      opt.textContent = String(group);
      nodes.push(opt);
    });
    setChildren(select, nodes);
    select.value = groups.includes(selected) ? selected : '';
  }

  function buildEmptyNode(titleText, hintText){
    const wrap = mkEl('div');
    wrap.className = 'iptvEmpty';
    if (titleText) {
      const strong = mkEl('strong');
      strong.textContent = String(titleText);
      wrap.appendChild(strong);
    }
    if (hintText) {
      const span = mkEl('span');
      span.textContent = String(hintText);
      wrap.appendChild(span);
    }
    return wrap;
  }

  function renderEmpty(which, message){
    const grid = $(GRID[which]);
    if (grid) {
      const searching = !!$(which === 'chan' ? 'iptvSearch' : 'iptvDiscoverSearch')?.value.trim();
      let title = _t('browse.iptv.empty_no_channels', null, 'No channels');
      let hint = message || _t('browse.iptv.empty_no_match', null, 'No channels match your search.');
      if (!message && !searching) {
        if (!state.sources.length) {
          title = _t('browse.iptv.empty_no_channels_yet', null, 'No channels yet');
          hint = _t('browse.iptv.empty_add_playlist_hint', null, 'Add a playlist or pick a free provider from Sources.');
        } else if (which === 'chan') {
          title = _t('browse.iptv.empty_no_channels_yet', null, 'No channels yet');
          hint = _t('browse.iptv.empty_add_from_discover_hint', null, 'Add channels from Discover to build your list.');
        }
      }
      setChildren(grid, [buildEmptyNode(title, hint)]);
    }
    $(MORE[which])?.classList.add('hidden');
  }

  function availabilityLabel(channel){
    if (!channel.active || channel.availability === 'unavailable') return {cls:'bad', text:_t('common.unavailable', null, 'Unavailable')};
    switch (channel.availability) {
      case 'available': return {cls:'ok', text:_t('browse.iptv.avail_available', null, 'Available')};
      case 'suspect': return {cls:'warn', text:_t('browse.iptv.avail_suspect', null, 'Suspect')};
      case 'geo_blocked': return {cls:'warn', text:_t('browse.iptv.avail_geo_blocked', null, 'Geo-blocked')};
      case 'checking': return {cls:'warn', text:_t('browse.iptv.avail_checking', null, 'Checking')};
      default: return null;
    }
  }

  function isPlaying(channel){
    return !!(state.lastPlayed && state.lastPlayed.source_id === channel.source_id && state.lastPlayed.channel_id === channel.channel_id);
  }

  function buildNowTag(){
    const tag = mkEl('span');
    tag.className = 'iptvNowTag';
    tag.textContent = _t('browse.iptv.on_now', null, 'On now');
    return tag;
  }

  function buildMenuBtn(action, glyph, label, disabled){
    const btn = mkEl('button');
    btn.type = 'button';
    btn.dataset.action = action;
    btn.setAttribute('data-action', action);
    btn.setAttribute('role', 'menuitem');
    if (disabled) btn.disabled = true;
    const icon = mkEl('span');
    icon.setAttribute('aria-hidden', 'true');
    icon.textContent = glyph;
    btn.appendChild(icon);
    const txt = mkEl('span');
    txt.textContent = label;
    btn.appendChild(txt);
    return btn;
  }

  function channelTileNode(channel, index, total, opts){
    const context = opts && opts.context;
    const manual = !!(opts && opts.manual);
    const unavailable = !channel.active || channel.availability === 'unavailable';
    const playing = isPlaying(channel);
    const chName = String(channel.name || '');

    const article = mkEl('article');
    article.className = `iptvChannel${unavailable ? ' isUnavailable' : ''}${playing ? ' isPlaying' : ''}`;
    article.dataset.source = String(channel.source_id || '');
    article.dataset.channel = String(channel.channel_id || '');
    article.setAttribute('data-source', String(channel.source_id || ''));
    article.setAttribute('data-channel', String(channel.channel_id || ''));

    const playBtn = mkEl('button');
    playBtn.type = 'button';
    playBtn.className = 'iptvChannelPlay';
    playBtn.dataset.action = 'play_now';
    playBtn.setAttribute('data-action', 'play_now');
    playBtn.title = _t('browse.iptv.play_named', {name: chName}, `Play ${chName}`);

    const logoWrap = mkEl('span');
    logoWrap.className = 'iptvChannelLogo';
    if (channel.logo_url) {
      const img = mkEl('img');
      img.src = String(channel.logo_url);
      img.alt = '';
      img.loading = 'lazy';
      img.referrerPolicy = 'no-referrer';
      img.setAttribute('referrerpolicy', 'no-referrer');
      logoWrap.appendChild(img);
    } else {
      const mark = mkEl('span');
      mark.setAttribute('aria-hidden', 'true');
      mark.textContent = '▦';
      logoWrap.appendChild(mark);
    }
    const playGlyph = mkEl('span');
    playGlyph.className = 'iptvPlayGlyph';
    playGlyph.setAttribute('aria-hidden', 'true');
    playGlyph.textContent = '▶';
    logoWrap.appendChild(playGlyph);

    const body = mkEl('span');
    body.className = 'iptvChannelBody';
    const titleEl = mkEl('span');
    titleEl.className = 'iptvChannelTitle';
    titleEl.textContent = chName;
    const metaEl = mkEl('span');
    metaEl.className = 'iptvChannelMeta';
    const groupText = String(channel.group_title || _t('browse.iptv.ungrouped', null, 'Ungrouped'));
    metaEl.textContent = channel.source_name ? `${groupText} · ${channel.source_name}` : groupText;
    body.appendChild(titleEl);
    body.appendChild(metaEl);

    const avail = availabilityLabel(channel);
    if (playing) {
      body.appendChild(buildNowTag());
    }
    if (avail) {
      const availEl = mkEl('span');
      availEl.className = 'iptvAvail';
      availEl.classList.toggle('hidden', playing);
      const dot = mkEl('span');
      dot.className = `iptvDot ${avail.cls}`;
      availEl.appendChild(dot);
      const availTxt = mkEl('span');
      availTxt.textContent = avail.text;
      availEl.appendChild(availTxt);
      body.appendChild(availEl);
    }

    playBtn.appendChild(logoWrap);
    playBtn.appendChild(body);
    article.appendChild(playBtn);

    const cornerCol = mkEl('div');
    cornerCol.className = 'iptvCornerCol';
    // Discover adds channels with a + toggle; My Channels pins with a star.
    if (context === 'discover') {
      const addBtn = mkEl('button');
      addBtn.type = 'button';
      addBtn.className = `iptvAdd${channel.added ? ' isAdded' : ''}`;
      addBtn.dataset.action = 'added';
      addBtn.setAttribute('data-action', 'added');
      addBtn.setAttribute('aria-pressed', channel.added ? 'true' : 'false');
      addBtn.setAttribute('aria-label', channel.added
        ? _t('browse.iptv.remove_named_from_my_channels', {name: chName}, `Remove ${chName} from My Channels`)
        : _t('browse.iptv.add_named_to_my_channels', {name: chName}, `Add ${chName} to My Channels`));
      addBtn.textContent = channel.added ? '✓' : '＋';
      cornerCol.appendChild(addBtn);
    } else {
      const favBtn = mkEl('button');
      favBtn.type = 'button';
      favBtn.className = `iptvFav${channel.favorite ? ' isFavorite' : ''}`;
      favBtn.dataset.action = 'favorite';
      favBtn.setAttribute('data-action', 'favorite');
      favBtn.setAttribute('aria-pressed', channel.favorite ? 'true' : 'false');
      favBtn.setAttribute('aria-label', channel.favorite
        ? _t('browse.iptv.unpin_named', {name: chName}, `Unpin ${chName}`)
        : _t('browse.iptv.pin_named_to_top', {name: chName}, `Pin ${chName} to top`));
      favBtn.textContent = channel.favorite ? '★' : '☆';
      cornerCol.appendChild(favBtn);
    }
    const kebab = mkEl('button');
    kebab.type = 'button';
    kebab.className = 'iptvKebab';
    kebab.dataset.action = 'menu';
    kebab.setAttribute('data-action', 'menu');
    kebab.setAttribute('aria-haspopup', 'menu');
    kebab.setAttribute('aria-expanded', 'false');
    kebab.setAttribute('aria-label', _t('browse.iptv.more_actions_for_named', {name: chName}, `More actions for ${chName}`));
    kebab.textContent = '⋯';
    cornerCol.appendChild(kebab);
    article.appendChild(cornerCol);

    const menu = mkEl('div');
    menu.className = 'iptvMenu hidden';
    menu.setAttribute('role', 'menu');
    menu.appendChild(buildMenuBtn('play_next', '⏭', _t('remote.play_next', null, 'Play next'), false));
    menu.appendChild(buildMenuBtn('play_last', '＋', _t('queue.add_url', null, 'Add to queue'), false));
    const sep1 = mkEl('div');
    sep1.className = 'iptvMenuSep';
    menu.appendChild(sep1);
    menu.appendChild(buildMenuBtn('check', '↻', _t('browse.iptv.check_availability', null, 'Check availability'), false));
    if (context === 'channels') {
      menu.appendChild(buildMenuBtn('added', '－', _t('browse.iptv.remove_from_my_channels', null, 'Remove from My Channels'), false));
    }
    if (manual) {
      const sep2 = mkEl('div');
      sep2.className = 'iptvMenuSep';
      menu.appendChild(sep2);
      menu.appendChild(buildMenuBtn('up', '↑', _t('browse.iptv.move_up', null, 'Move up'), index === 0));
      menu.appendChild(buildMenuBtn('down', '↓', _t('browse.iptv.move_down', null, 'Move down'), index === total - 1));
    }
    article.appendChild(menu);
    return article;
  }

  function appendChannelPage(grid, channels, from, context){
    const manual = context === 'channels';
    if (manual && from < channels.length) {
      // The previous page's last row now has a following row to move past.
      const down = grid.lastElementChild.querySelector('[data-action="down"]');
      if (down) down.disabled = false;
    }
    const page = document.createDocumentFragment();
    for (let index = from; index < channels.length; index += 1) {
      page.appendChild(channelTileNode(channels[index], index, channels.length, {context, manual}));
    }
    grid.appendChild(page);
  }

  function renderChan(appendFrom = 0){
    closeMenu();
    const grid = $('iptvChannelGrid');
    if (!grid) return;
    const favs = state.chan.favorites;
    const main = state.chan.channels;
    if (!favs.length && !main.length) { renderEmpty('chan'); return; }
    $('iptvMoreBtn')?.classList.toggle('hidden', !state.chan.hasMore);
    const currentGrid = grid.lastElementChild;
    if (appendFrom && currentGrid?.children.length === appendFrom) {
      appendChannelPage(currentGrid, main, appendFrom, 'channels');
      return;
    }
    const sections = [];
    if (favs.length) {
      const favLabel = mkEl('div');
      favLabel.className = 'iptvGroupLabel';
      favLabel.dataset.iptvSection = 'favorites';
      favLabel.setAttribute('data-iptv-section', 'favorites');
      const star = mkEl('span');
      star.setAttribute('aria-hidden', 'true');
      star.textContent = '★ ';
      const favTxt = mkEl('span');
      favTxt.textContent = _t('browse.iptv.favorites', null, 'Favorites');
      favLabel.appendChild(star);
      favLabel.appendChild(favTxt);
      sections.push(favLabel);
      const favGrid = mkEl('div');
      favGrid.className = 'iptvChannelGrid';
      favs.forEach((channel, index) => favGrid.appendChild(channelTileNode(channel, index, favs.length, {context:'channels', manual:false})));
      sections.push(favGrid);
    }
    if (main.length) {
      if (favs.length) {
        const chLabel = mkEl('div');
        chLabel.className = 'iptvGroupLabel';
        chLabel.textContent = _t('browse.iptv.channels_group', null, 'Channels');
        sections.push(chLabel);
      }
      const mainGrid = mkEl('div');
      mainGrid.className = 'iptvChannelGrid';
      main.forEach((channel, index) => mainGrid.appendChild(channelTileNode(channel, index, main.length, {context:'channels', manual:true})));
      sections.push(mainGrid);
    }
    setChildren(grid, sections);
  }

  function renderDisc(appendFrom = 0){
    closeMenu();
    const ctx = state.disc;
    const grid = $('iptvDiscoverGrid');
    if (!grid) return;
    if (!ctx.channels.length) { renderEmpty('disc'); return; }
    $('iptvDiscoverMoreBtn')?.classList.toggle('hidden', !ctx.hasMore);
    if (appendFrom && grid.children.length === appendFrom && grid.firstElementChild?.classList.contains('iptvChannel')) {
      appendChannelPage(grid, ctx.channels, appendFrom, 'discover');
      return;
    }
    const tiles = ctx.channels.map((channel, index) => channelTileNode(channel, index, ctx.channels.length, {context:'discover', manual:false}));
    setChildren(grid, tiles);
  }

  function closeMenu(){
    if (!state.openMenu) return;
    const { card, btn } = state.openMenu;
    card?.querySelector('.iptvMenu')?.classList.add('hidden');
    card?.classList.remove('menuOpen');
    if (btn) { btn.setAttribute('aria-expanded', 'false'); btn.classList.remove('open'); }
    state.openMenu = null;
  }

  function toggleMenu(card, btn){
    if (!card) return;
    const wasOpen = state.openMenu && state.openMenu.card === card;
    closeMenu();
    if (wasOpen) return;
    card.querySelector('.iptvMenu')?.classList.remove('hidden');
    card.classList.add('menuOpen');
    btn.setAttribute('aria-expanded', 'true');
    btn.classList.add('open');
    state.openMenu = { card, btn };
  }

  async function channelAction(which, card, action){
    const ctx = state[which];
    const sourceId = card?.dataset.source || '';
    const channelId = card?.dataset.channel || '';
    const pool = which === 'chan' ? ctx.channels.concat(ctx.favorites) : ctx.channels;
    const channel = pool.find((row) => row.source_id === sourceId && row.channel_id === channelId);
    if (!channel) return;
    setStatus(_t('browse.iptv.working', null, 'Working…'));
    try {
      if (['play_now','play_next','play_last'].includes(action)) {
        await api(`/iptv/channels/${encodeURIComponent(channelId)}/action`, {method:'POST', body:{source_id:sourceId, command:action}});
        if (action === 'play_now') { state.lastPlayed = {source_id:sourceId, channel_id:channelId}; markPlaying(); }
        setStatus(action === 'play_now'
          ? _t('browse.iptv.playing_named', {name: channel.name}, `Playing ${channel.name}`)
          : _t('browse.iptv.queued_named', {name: channel.name}, `Queued ${channel.name}`));
        return;
      }
      if (action === 'favorite') {
        // Favoriting (pin to top) only happens on My channels; restructure it.
        const next = !channel.favorite;
        await api(`/iptv/channels/${encodeURIComponent(channelId)}`, {method:'PATCH', body:{source_id:sourceId, favorite:next}});
        channel.favorite = next;
        await loadGrid('chan', true);
        setStatus(next
          ? _t('browse.iptv.pinned_named', {name: channel.name}, `Pinned ${channel.name}`)
          : _t('browse.iptv.unpinned_named', {name: channel.name}, `Unpinned ${channel.name}`));
        return;
      }
      if (action === 'added') {
        const next = !channel.added;
        await api(`/iptv/channels/${encodeURIComponent(channelId)}`, {method:'PATCH', body:{source_id:sourceId, added:next}});
        channel.added = next;
        // Removing from My channels drops it from that list; adding from
        // Discover updates the tile in place (keeps the reader's scroll spot).
        if (which === 'chan') {
          await loadGrid('chan', true);
          setStatus(_t('browse.iptv.removed_named_from_my_channels', {name: channel.name}, `Removed ${channel.name} from My Channels`));
        } else {
          updateAddTile(card, channel, next);
        }
        return;
      }
      if (action === 'check') {
        await api(`/iptv/channels/${encodeURIComponent(channelId)}/check`, {method:'POST', body:{source_id:sourceId, command:'check'}});
        await loadGrid(which, true);
        return;
      }
      if (action === 'up' || action === 'down') {
        const index = ctx.channels.indexOf(channel);
        const anchor = ctx.channels[index + (action === 'up' ? -1 : 1)];
        if (!anchor || anchor.source_id !== sourceId) return;
        const body = {source_id:sourceId, channel_id:channelId};
        if (action === 'up') body.before_channel_id = anchor.channel_id;
        else body.after_channel_id = anchor.channel_id;
        await api('/iptv/channels/reorder', {method:'POST', body});
        await loadGrid(which, true);
      }
    } catch (error) { setStatus(error.message, true); }
  }

  function updateAddTile(card, channel, next){
    closeMenu();
    const add = card?.querySelector('.iptvAdd');
    if (add) {
      add.classList.toggle('isAdded', next);
      add.setAttribute('aria-pressed', next ? 'true' : 'false');
      add.setAttribute('aria-label', next
        ? _t('browse.iptv.remove_named_from_my_channels', {name: channel.name}, `Remove ${channel.name} from My Channels`)
        : _t('browse.iptv.add_named_to_my_channels', {name: channel.name}, `Add ${channel.name} to My Channels`));
      add.textContent = next ? '✓' : '＋';
    }
    if (next && card) {
      card.classList.add('justAdded');
      card.scrollIntoView({block:'nearest', behavior:'smooth'});
      setTimeout(() => card.classList.remove('justAdded'), 900);
    }
    setStatus(next
      ? _t('browse.iptv.added_named_to_my_channels', {name: channel.name}, `Added ${channel.name} to My Channels`)
      : _t('browse.iptv.removed_named_from_my_channels', {name: channel.name}, `Removed ${channel.name} from My Channels`));
  }

  // Reflect the freshly-played channel across whichever grids are mounted
  // without a full reload, so the "On now" tag lights up instantly.
  function markPlaying(){
    ['chan','disc'].forEach((which) => {
      const grid = $(GRID[which]);
      if (!grid) return;
      grid.querySelectorAll('.iptvChannel').forEach((card) => {
        const playing = state.lastPlayed && card.dataset.source === state.lastPlayed.source_id && card.dataset.channel === state.lastPlayed.channel_id;
        card.classList.toggle('isPlaying', !!playing);
        const body = card.querySelector('.iptvChannelBody');
        if (!body) return;
        const existing = body.querySelector('.iptvNowTag');
        body.querySelector('.iptvAvail')?.classList.toggle('hidden', !!playing);
        if (playing && !existing) {
          body.appendChild(buildNowTag());
        } else if (!playing && existing) {
          existing.remove();
        }
      });
    });
  }

  // ---- Sources + provider directory ------------------------------------

  function renderSources(){
    const host = $('iptvSourceList');
    const add = $('iptvAddCard');
    if (add && !add.dataset.touched) add.open = !state.sources.length;
    if (!host) return;
    if (!state.sources.length) {
      setChildren(host, [buildEmptyNode(
        _t('browse.iptv.no_playlists_yet', null, 'No playlists yet'),
        _t('browse.iptv.no_playlists_hint', null, 'Add a custom M3U above, or pick a free provider from the directory below.'),
      )]);
      return;
    }
    const cards = state.sources.map((source) => {
      const card = mkEl('article');
      card.className = 'iptvSourceCard';
      card.dataset.source = String(source.id || '');
      card.setAttribute('data-source', String(source.id || ''));
      const h3 = mkEl('h3');
      h3.textContent = String(source.name || '');
      card.appendChild(h3);

      const meta = mkEl('div');
      meta.className = 'iptvSourceMeta';
      const locLabel = source.kind === 'upload'
        ? _t('browse.iptv.pasted_playlist', null, 'Pasted playlist')
        : String(source.location_host || _t('browse.iptv.configured_url', null, 'Configured URL'));
      const chCount = Number(source.channel_count || 0);
      const countLabel = _t('browse.iptv.channel_count', {count: chCount}, `${chCount} channel${chCount === 1 ? '' : 's'}`);
      const line1 = mkEl('span');
      line1.textContent = `${locLabel} · ${countLabel}`;
      const br = mkEl('br');
      const line2 = mkEl('span');
      line2.textContent = source.last_error
        ? _t('browse.iptv.last_error', {error: source.last_error}, `Last error: ${source.last_error}`)
        : (source.last_success_at
          ? _t('browse.iptv.last_refresh_succeeded', null, 'Last refresh succeeded')
          : _t('browse.iptv.not_refreshed_yet', null, 'Not refreshed yet'));
      meta.appendChild(line1);
      meta.appendChild(br);
      meta.appendChild(line2);
      card.appendChild(meta);

      const actions = mkEl('div');
      actions.className = 'iptvSourceActions';
      const refreshBtn = mkEl('button');
      refreshBtn.type = 'button';
      refreshBtn.dataset.sourceAction = 'refresh';
      refreshBtn.setAttribute('data-source-action', 'refresh');
      refreshBtn.textContent = _t('common.refresh', null, 'Refresh');
      const toggleBtn = mkEl('button');
      toggleBtn.type = 'button';
      toggleBtn.dataset.sourceAction = 'toggle';
      toggleBtn.setAttribute('data-source-action', 'toggle');
      toggleBtn.textContent = source.enabled ? _t('browse.iptv.disable', null, 'Disable') : _t('browse.iptv.enable', null, 'Enable');
      const delBtn = mkEl('button');
      delBtn.type = 'button';
      delBtn.className = 'danger';
      delBtn.dataset.sourceAction = 'delete';
      delBtn.setAttribute('data-source-action', 'delete');
      delBtn.textContent = _t('common.remove', null, 'Remove');
      actions.appendChild(refreshBtn);
      actions.appendChild(toggleBtn);
      actions.appendChild(delBtn);
      card.appendChild(actions);
      return card;
    });
    setChildren(host, cards);
  }

  async function sourceAction(card, action){
    const sourceId = card?.dataset.source || '';
    const source = state.sources.find((row) => row.id === sourceId);
    if (!source) return;
    try {
      if (action === 'delete') {
        if (!window.confirm(_t('browse.iptv.confirm_remove_source', {name: source.name}, `Remove ${source.name} and its catalog?`))) return;
        await api(`/iptv/sources/${encodeURIComponent(sourceId)}`, {method:'DELETE'});
      } else if (action === 'toggle') {
        await api(`/iptv/sources/${encodeURIComponent(sourceId)}`, {method:'PATCH', body:{enabled:!source.enabled}});
      } else {
        setStatus(_t('browse.iptv.refreshing_named', {name: source.name}, `Refreshing ${source.name}…`));
        await api(`/iptv/sources/${encodeURIComponent(sourceId)}/refresh`, {method:'POST'});
      }
      await loadSources();
      loadDirectory();
    } catch (error) { setStatus(error.message, true); }
  }

  async function addSource(){
    const name = $('iptvSourceName')?.value.trim() || '';
    const location = $('iptvSourceUrl')?.value.trim() || '';
    const content = $('iptvSourceContent')?.value.trim() || '';
    const msg = $('iptvSourceMsg');
    if (!name || (!location && !content)) {
      if (msg) msg.textContent = _t('browse.iptv.source_required', null, 'Name and URL or pasted M3U are required.');
      return;
    }
    try {
      if (msg) msg.textContent = _t('browse.iptv.adding', null, 'Adding…');
      const res = await api('/iptv/sources', {method:'POST', body:{name, location, content, refresh_now:true}});
      if ($('iptvSourceName')) $('iptvSourceName').value = '';
      if ($('iptvSourceUrl')) $('iptvSourceUrl').value = '';
      if ($('iptvSourceContent')) $('iptvSourceContent').value = '';
      if (msg) {
        msg.textContent = res && res.refresh_error
          ? _t('browse.iptv.source_added_refresh_failed', {error: res.refresh_error}, `Source added, but refresh failed: ${res.refresh_error}`)
          : _t('browse.iptv.source_added', null, 'Source added.');
      }
      await loadSources();
      loadDirectory();
    } catch (error) { if (msg) msg.textContent = error.message; }
  }

  function renderDirectoryItems(items){
    const host = $('iptvDirectoryGrid');
    if (!host) return;
    if (!items.length) {
      setChildren(host, [buildEmptyNode(
        _t('browse.iptv.no_providers_found', null, 'No providers found'),
        _t('browse.iptv.no_providers_hint', null, 'No providers match that search.'),
      )]);
      return;
    }
    const have = new Set(state.sources.map((source) => String(source.name || '').toLowerCase()));
    const cards = items.map((item) => {
      const added = have.has(String(item.name || '').toLowerCase());
      const card = mkEl('article');
      card.className = `iptvDirectoryCard${added ? ' isAdded' : ''}`;
      card.dataset.preset = String(item.id || '');
      card.setAttribute('data-preset', String(item.id || ''));
      const h3 = mkEl('h3');
      h3.textContent = String(item.name || '');
      const p = mkEl('p');
      const desc = mkEl('span');
      desc.textContent = String(item.description || '');
      const br = mkEl('br');
      const sub = mkEl('span');
      const langDisplay = item.language && /^[a-z]{2,3}(?:-[A-Za-z0-9]+)*$/i.test(String(item.language))
        ? _langLabel(item.language)
        : String(item.language || '');
      sub.textContent = [item.country || '', langDisplay, item.category || ''].filter(Boolean).join(' · ');
      p.appendChild(desc);
      p.appendChild(br);
      p.appendChild(sub);
      const btn = mkEl('button');
      btn.type = 'button';
      btn.className = added ? 'iptvGhostBtn' : 'good';
      btn.dataset.directoryAdd = '';
      btn.setAttribute('data-directory-add', '');
      if (added) btn.disabled = true;
      btn.textContent = added
        ? _t('browse.iptv.directory_added', null, '✓ Added')
        : _t('browse.iptv.add_source', null, 'Add source');
      card.appendChild(h3);
      card.appendChild(p);
      card.appendChild(btn);
      return card;
    });
    setChildren(host, cards);
  }

  async function loadDirectory(){
    const q = $('iptvDirectorySearch')?.value.trim() || '';
    const host = $('iptvDirectoryGrid');
    if (state.directoryController) {
      try { state.directoryController.abort(); } catch (_e) {}
    }
    const controller = typeof AbortController === 'function' ? new AbortController() : null;
    const serial = ++state.directorySerial;
    state.directoryController = controller;
    if (host) setChildren(host, [buildEmptyNode('', _t('browse.iptv.loading_providers', null, 'Loading providers…'))]);
    try {
      const opts = controller ? {signal: controller.signal} : undefined;
      const result = await api(`/iptv/directory?q=${encodeURIComponent(q)}`, opts);
      if (serial !== state.directorySerial) return;
      const items = Array.isArray(result.items) ? result.items : [];
      state.directoryItems = items;
      renderDirectoryItems(items);
    } catch (error) {
      if (serial !== state.directorySerial || (error && error.name === 'AbortError')) return;
      if (host) setChildren(host, [buildEmptyNode('', error.message)]);
    } finally {
      if (state.directoryController === controller) state.directoryController = null;
    }
  }

  async function addDirectory(card){
    const preset = card?.dataset.preset || '';
    const button = card?.querySelector('[data-directory-add]');
    if (!preset || !button) return;
    button.disabled = true;
    button.textContent = _t('browse.iptv.adding', null, 'Adding…');
    try {
      await api(`/iptv/directory/${encodeURIComponent(preset)}/add`, {method:'POST'});
      button.textContent = _t('browse.iptv.directory_added', null, '✓ Added');
      await loadSources();
    } catch (error) {
      button.disabled = false;
      button.textContent = _t('common.retry', null, 'Retry');
      setStatus(error.message, true);
    }
  }

  // ---- Navigation ------------------------------------------------------

  async function selectTab(tab){
    state.tab = tab;
    closeMenu();
    $('iptvBrowsePanel')?.classList.toggle('hidden', tab !== 'channels');
    $('iptvDiscoverPanel')?.classList.toggle('hidden', tab !== 'discover');
    $('iptvSourcesPanel')?.classList.toggle('hidden', tab !== 'sources');
    $('iptvShell')?.scrollTo({top:0});
    if (tab === 'channels') await loadGrid('chan', true);
    else if (tab === 'discover') await loadGrid('disc', true);
    else { await loadSources(); loadDirectory(); }
  }

  function goTo(tab){ if (tab === state.tab) return; state.nav.push(state.tab); selectTab(tab); }
  function goBack(){ selectTab(state.nav.pop() || 'channels'); }

  // Discover's refresh pulls fresh channels from the enabled sources (matching
  // the control's promise) before reloading the grid.
  async function refreshDiscover(){
    const enabled = state.sources.filter((source) => source.enabled);
    if (enabled.length) {
      setStatus(_t('browse.iptv.refreshing_sources', null, 'Refreshing sources…'));
      await Promise.all(enabled.map((source) => api(`/iptv/sources/${encodeURIComponent(source.id)}/refresh`, {method:'POST'}).catch(() => {})));
      await loadSources();
    }
    await loadGrid('disc', true);
  }

  async function openManageSourcesFromSettings(){
    const msg = $('setIptvApplyResult');
    const btn = $('setIptvManageSourcesBtn');
    if (btn) btn.disabled = true;
    try {
      if (!state.enabled && !window.confirm(_t('settings.enable_iptv', null, 'Enable IPTV') + '?')) return;
      await openSourcesFromSettings(btn);
    } catch (error) {
      if (!state.visible) {
        $('iptvShell')?.classList.remove('fromSettings');
        if (btn) btn.disabled = false;
        if (typeof resumeSettings === 'function') resumeSettings(btn);
      }
      if (msg) {
        msg.classList.add('err');
        msg.textContent = error && error.message ? error.message : String(error);
      }
    } finally {
      if (btn) btn.disabled = false;
    }
  }

  async function removeUnavailable(){
    if (!window.confirm(_t('browse.iptv.confirm_remove_unavailable', null, 'Permanently remove inactive and unavailable channels from all sources?'))) return;
    try {
      const result = await api('/iptv/channels/remove-unavailable', {method:'POST', body:{source_id:''}});
      const n = Number(result.removed || 0);
      setStatus(_t('browse.iptv.removed_unavailable_count', {count: n}, `Removed ${n} unavailable channel${n === 1 ? '' : 's'}.`));
      await loadSources();
    } catch (error) { setStatus(error.message, true); }
  }

  function rerenderOnLocaleChange(){
    syncLaunchTitle();
    if (!state.visible) return;
    if (state.tab === 'channels') {
      renderChan();
      const n = state.chan.total;
      setStatus(_t('browse.iptv.channel_count', {count: n}, `${n} channel${n === 1 ? '' : 's'}`));
    } else if (state.tab === 'discover') {
      updateGroups(state.groups);
      renderDisc();
      const n = state.disc.total;
      setStatus(_t('browse.iptv.channel_count', {count: n}, `${n} channel${n === 1 ? '' : 's'}`));
    } else {
      renderSources();
      if (Array.isArray(state.directoryItems)) renderDirectoryItems(state.directoryItems);
      const n = state.sources.length;
      setStatus(_t('browse.iptv.source_count', {count: n}, `${n} source${n === 1 ? '' : 's'}`));
    }
  }

  function bindGrid(which){
    $(GRID[which])?.addEventListener('click', (event) => {
      const button = event.target.closest('[data-action]');
      if (!button) return;
      const card = button.closest('.iptvChannel');
      if (button.dataset.action === 'menu') { toggleMenu(card, button); return; }
      closeMenu();
      channelAction(which, card, button.dataset.action);
    });
  }

  function bind(){
    $('iptvOpenBtn')?.addEventListener('click', openShell);
    $('iptvBackBtn')?.addEventListener('click', () => closeShell());
    $('setIptvManageSourcesBtn')?.addEventListener('click', openManageSourcesFromSettings);
    document.querySelectorAll('[data-iptv-goto]').forEach((button) => button.addEventListener('click', () => goTo(button.dataset.iptvGoto)));
    document.querySelectorAll('[data-iptv-back]').forEach((button) => button.addEventListener('click', goBack));
    $('iptvDiscoverRefresh')?.addEventListener('click', refreshDiscover);
    $('iptvDiscoverGroup')?.addEventListener('change', () => loadGrid('disc', true));
    $('iptvRemoveUnavailableBtn')?.addEventListener('click', removeUnavailable);
    $('iptvMoreBtn')?.addEventListener('click', () => loadGrid('chan', false));
    $('iptvDiscoverMoreBtn')?.addEventListener('click', () => loadGrid('disc', false));
    $('iptvSearch')?.addEventListener('input', () => { clearTimeout(state.chan.searchTimer); state.chan.searchTimer = setTimeout(() => loadGrid('chan', true), 240); });
    $('iptvDiscoverSearch')?.addEventListener('input', () => { clearTimeout(state.disc.searchTimer); state.disc.searchTimer = setTimeout(() => loadGrid('disc', true), 240); });
    $('iptvDirectorySearch')?.addEventListener('input', () => { clearTimeout(state.directoryTimer); state.directoryTimer = setTimeout(loadDirectory, 240); });
    $('iptvAddCard')?.addEventListener('toggle', (event) => { event.target.dataset.touched = '1'; });
    $('iptvAddSourceBtn')?.addEventListener('click', addSource);
    bindGrid('chan');
    bindGrid('disc');
    $('iptvSourceList')?.addEventListener('click', (event) => { const button = event.target.closest('[data-source-action]'); if (button) sourceAction(button.closest('.iptvSourceCard'), button.dataset.sourceAction); });
    $('iptvDirectoryGrid')?.addEventListener('click', (event) => { const button = event.target.closest('[data-directory-add]'); if (button) addDirectory(button.closest('.iptvDirectoryCard')); });
    document.addEventListener('click', (event) => { if (state.openMenu && !event.target.closest('.iptvMenu') && !event.target.closest('[data-action="menu"]')) closeMenu(); });
    document.addEventListener('keydown', (event) => { if (state.visible && event.key === 'Escape') { event.preventDefault(); if (state.openMenu) closeMenu(); else if (state.nav.length) goBack(); else closeShell(); } });
    try {
      if (typeof window !== 'undefined' && window && window.RelayTVI18n && typeof window.RelayTVI18n.onChange === 'function') {
        window.RelayTVI18n.onChange(rerenderOnLocaleChange);
      }
    } catch (_e) {}
    const applyBootIptvSettings = (settings) => {
      if (!settings || typeof settings !== 'object') return;
      const enabled = !!settings.iptv_enabled;
      if ($('setIptvEnabled')) $('setIptvEnabled').checked = enabled;
      window.iptvUpdateLaunch({iptv_enabled: enabled});
    };
    const sharedApi = (typeof window !== 'undefined' && window && window.RelayTvApi) ? window.RelayTvApi : null;
    const cachedSettings = sharedApi && typeof sharedApi.peekBootSettings === 'function'
      ? sharedApi.peekBootSettings()
      : null;
    if (cachedSettings) {
      applyBootIptvSettings(cachedSettings);
    } else if (!((typeof window !== 'undefined' && window && window.__relaytvAppManagesBoot) || typeof refresh === 'function')) {
      const loader = sharedApi && typeof sharedApi.getBootSettings === 'function'
        ? sharedApi.getBootSettings(() => api('/settings'))
        : api('/settings');
      loader.then(applyBootIptvSettings).catch(() => {});
    }
  }

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', bind);
  else bind();
})();
