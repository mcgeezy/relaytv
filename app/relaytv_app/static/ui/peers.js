// SPDX-License-Identifier: GPL-3.0-only
// Send-to-device sheet: pick a peer RelayTV device and send it what is playing
// here plus the queue.
//
// The two modes differ only in what happens *here*: Send gives the session away
// and this device stops, Copy leaves this device exactly as it was. The payload
// is identical, so the choice is about this room, not the other one.
//
// Tapping a device sends immediately, so the header always reports the current
// selection — the item list itself sits below the fold. Peers stay listed while
// offline with the reason shown, because a device that disappears from the list
// reads as data loss rather than an outage.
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

  const $ = (id) => document.getElementById(id);

  const state = {
    manage: false,
    peers: [],
    discovered: [],
    discovery: null,
    device: null,
    loading: false,
    sending: '',
    adopting: '',
    mode: 'send',
    items: [],
    // The whole-sheet view selects new arrivals by default. A tile-scoped
    // selection (or None) instead keeps an explicit set of selected keys.
    deselected: new Set(),
    scopedSelection: null,
    pickSignature: '',
    nowPlayingMeta: null,
    lastFocus: null,
  };

  async function api(path, opts){
    const fetcher = (typeof window !== 'undefined' && window && window.RelayTvApi && typeof window.RelayTvApi.fetch === 'function')
      ? window.RelayTvApi.fetch
      : fetch;
    const res = await fetcher(path, opts || {});
    let payload = null;
    try { payload = await res.json(); } catch (_e) { payload = null; }
    if (!res.ok) {
      const detail = (payload && (payload.detail || payload.error))
        || _t('peers.request_failed', {status: res.status}, `request failed (${res.status})`);
      throw Object.assign(new Error(String(detail)), {status:res.status});
    }
    return payload || {};
  }

  function postJson(path, body){
    return api(path, {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify(body || {}),
    });
  }

  function setStatus(msg, kind){
    const el = $('peersStatus');
    if (!el) return;
    el.classList.remove('err', 'ok');
    if (kind) el.classList.add(kind);
    el.textContent = String(msg || '');
  }

  function setAddHelper(msg, kind){
    const el = $('peerAddHelper');
    if (!el) return;
    el.classList.remove('err', 'ok');
    if (kind) el.classList.add(kind);
    el.textContent = String(msg || '');
  }

  function lastStatus(){
    // app.js keeps the last status payload in a script-scoped binding shared
    // across the UI's classic scripts.
    try {
      if (typeof __lastStatus !== 'undefined' && __lastStatus) return __lastStatus;
    } catch (_e) {}
    return {};
  }

  function itemRow(item, kind, index){
    const tt = (typeof _t === 'function') ? _t : (_k, _v, f) => (typeof f === 'string' ? f : String(_k));
    const source = (item && typeof item === 'object') ? item : {};
    const url = String(source.url || '');
    const provider = String(source.provider || '').trim().toLowerCase();
    const queueId = String(source.queue_id || '').trim();
    const missingQueueId = kind === 'queue' && !queueId;
    // Mirror the server's rule (see peers.wire_items): a live channel's stream
    // URL can carry credentials anywhere in its path, so it never travels.
    // Queue indexes can point to a different item by the time a send arrives.
    const sendable = !!url && !missingQueueId && provider !== 'iptv' && provider !== 'plex';
    return {
      kind,
      index,
      queueId,
      url,
      provider,
      title: String(source.title || source.name || url || tt('peers.untitled', null, 'Untitled')),
      channel: String(source.channel || ''),
      thumbnail: String(source.thumbnail || source.thumbnail_local || ''),
      sendable,
      reason: sendable ? '' : (provider === 'iptv'
        ? tt('peers.reason_iptv', null, 'Live TV stays here')
        : (provider === 'plex'
          ? tt('peers.reason_plex', null, 'Plex stays here')
          : (url && missingQueueId ? 'This queue item has no stable ID.'
            : tt('peers.reason_no_link', null, 'No shareable link')))),
    };
  }

  function buildItems(){
    const st = lastStatus();
    const rows = [];
    const np = st.now_playing;
    // Only offer the session when there really is one: the server refuses a
    // handoff otherwise, and a resumable-but-stopped item is not playing.
    if (playbackActive() && np && np.url) rows.push(itemRow(np, 'now', null));
    (Array.isArray(st.queue) ? st.queue : []).forEach((item, idx) => rows.push(itemRow(item, 'queue', idx)));

    // Queue instance ids survive reordering and distinguish duplicate URLs.
    // Keep a display key for rows that cannot be sent.
    const seen = Object.create(null);
    rows.forEach((row) => {
      const base = row.queueId ? `${row.kind}:id:${row.queueId}` : `${row.kind}:${row.url}`;
      const n = (seen[base] = (seen[base] || 0) + 1);
      row.key = n === 1 ? base : `${base}#${n}`;
    });

    // Drop exclusions whose item is gone, so a returning URL starts selected.
    const keys = new Set(rows.map((row) => row.key));
    Array.from(state.deselected).forEach((key) => {
      if (!keys.has(key)) state.deselected.delete(key);
    });
    if (state.scopedSelection !== null) {
      rows.forEach((row) => {
        if (!state.scopedSelection.has(row.key)) state.deselected.add(row.key);
      });
    }
    state.items = rows;
  }

  function isSelected(row){
    return !!row && row.sendable && !state.deselected.has(row.key);
  }

  function selectedNow(){
    return state.items.find((row) => row.kind === 'now' && isSelected(row)) || null;
  }

  function selectedQueueIndexes(){
    return state.items.filter((row) => row.kind === 'queue' && isSelected(row)).map((row) => row.index);
  }

  function syncSubtitle(){
    const el = $('peersSubtitle');
    if (!el) return;
    if (!state.items.length){
      el.textContent = _t('peers.nothing_playing_or_queued', null, 'Nothing playing or queued');
      return;
    }
    const now = !!selectedNow();
    const n = selectedQueueIndexes().length;
    if (now && n > 0){
      el.textContent = _t('peers.subtitle_now_and_count', {count: n}, `Now playing + ${n} ${n === 1 ? 'item' : 'items'}`);
    } else if (now){
      el.textContent = _t('peers.now_playing', null, 'Now playing');
    } else if (n > 0){
      el.textContent = _t('peers.item_count', {count: n}, `${n} ${n === 1 ? 'item' : 'items'}`);
    } else {
      el.textContent = _t('peers.nothing_selected', null, 'Nothing selected');
    }
  }

  function syncTitle(){
    // The dialog title stays static — it names the sheet, and doubles as the
    // dialog's accessible name. The mode belongs on the list it acts on: that
    // is where the tap happens, and on a phone the title is a scroll away.
    const head = $('peersListHead');
    if (head) {
      head.textContent = state.mode === 'copy'
        ? _t('peers.copy_to_head', null, 'Copy to:')
        : _t('peers.send_to_head', null, 'Send to:');
    }
  }

  function modeNote(){
    const now = !!selectedNow();
    if (state.mode === 'copy'){
      return now
        ? _t('peers.note_copy_now', null, 'Both devices play. Nothing here changes.')
        : _t('peers.note_copy_queue', null, 'The other device gets a copy. Nothing here changes.');
    }
    return now
      ? _t('peers.note_send_now', null, 'Playback continues there and stops here.')
      : _t('peers.note_send_queue', null, 'The selected items move off this device.');
  }

  function syncModes(){
    document.querySelectorAll('.pmMode').forEach((button) => {
      const on = (button.dataset.peerMode || 'send') === state.mode;
      button.classList.toggle('on', on);
      button.setAttribute('aria-checked', on ? 'true' : 'false');
    });
    syncTitle();
  }

  function setMode(mode){
    state.mode = String(mode || 'send') === 'copy' ? 'copy' : 'send';
    setStatus('');
    render();
  }

  function nothingToSend(){
    return !selectedNow() && selectedQueueIndexes().length === 0;
  }

  function hostLabel(baseUrl){
    try {
      const u = new URL(String(baseUrl || ''));
      return u.port ? `${u.hostname}:${u.port}` : u.hostname;
    } catch (_e) {
      return String(baseUrl || '');
    }
  }

  function peerMeta(peer){
    if (peer.online === false) {
      const errText = (!peer.last_error || peer.last_error === 'offline')
        ? _t('peers.offline', null, 'offline')
        : peer.last_error;
      return {text: errText, kind: 'err'};
    }
    return {text: hostLabel(peer.base_url), kind: ''};
  }

  function deviceRow(peer){
    const row = document.createElement('div');
    row.className = 'pmRow';

    const pick = document.createElement(state.manage ? 'div' : 'button');
    pick.className = 'pmDevice';
    if (!state.manage) {
      pick.type = 'button';
      pick.disabled = state.sending === peer.id || nothingToSend() || peer.online === false;
      pick.title = peer.online === false
        ? _t('peers.device_offline', null, 'Device is offline')
        : (state.mode === 'copy'
          ? _t('peers.copy_to_named', {name: peer.name}, `Copy to ${peer.name}`)
          : _t('peers.send_to_named', {name: peer.name}, `Send to ${peer.name}`));
      pick.addEventListener('click', () => sendToPeer(peer));
    }

    const dot = document.createElement('span');
    dot.className = 'pmDot';
    if (peer.online === true) dot.classList.add('isOnline');
    if (peer.online === false) dot.classList.add('isOffline');

    const text = document.createElement('span');
    text.className = 'pmDeviceText';
    const name = document.createElement('span');
    name.className = 'pmName';
    name.textContent = peer.name || 'RelayTV';
    const meta = document.createElement('span');
    const info = peerMeta(peer);
    meta.className = info.kind ? `pmMeta ${info.kind}` : 'pmMeta';
    if (!info.kind && state.sending !== peer.id && info.text) meta.setAttribute('dir', 'ltr');
    meta.textContent = state.sending === peer.id ? _t('peers.sending', null, 'Sending…') : info.text;
    text.appendChild(name);
    text.appendChild(meta);

    pick.appendChild(dot);
    pick.appendChild(text);

    const remove = document.createElement('button');
    remove.type = 'button';
    remove.className = 'pmRowBtn danger';
    remove.textContent = _t('common.remove', null, 'Remove');
    remove.title = _t('peers.forget_named', {name: peer.name}, `Forget ${peer.name}`);
    remove.addEventListener('click', () => removePeer(peer));

    row.appendChild(pick);
    row.appendChild(remove);
    return row;
  }

  function nearbyRow(candidate){
    const row = document.createElement('div');
    row.className = 'pmRow';

    const text = document.createElement('span');
    text.className = 'pmDeviceText';
    const name = document.createElement('span');
    name.className = 'pmName';
    name.textContent = candidate.device_name || candidate.name || 'RelayTV';
    const meta = document.createElement('span');
    meta.className = 'pmMeta';
    meta.setAttribute('dir', 'ltr');
    meta.textContent = hostLabel(candidate.base_url);
    text.appendChild(name);
    text.appendChild(meta);

    const add = document.createElement('button');
    add.type = 'button';
    add.className = 'pmRowBtn';
    const adopting = state.adopting === candidate.base_url;
    add.textContent = adopting ? _t('peers.adding', null, 'Adding…') : _t('peers.add', null, 'Add');
    add.disabled = adopting;
    add.title = candidate.device_name
      ? _t('peers.save_named', {name: candidate.device_name}, `Save ${candidate.device_name}`)
      : _t('peers.save_this_device', null, 'Save this device');
    add.addEventListener('click', () => adoptCandidate(candidate));

    row.appendChild(text);
    row.appendChild(add);
    return row;
  }

  function discoveryNote(found){
    const discovery = state.discovery || {};
    if (discovery.enabled === false) return _t('peers.discovery_disabled', null, 'Discovery is turned off on this device.');
    if (discovery.active === false){
      // A bridged container never receives multicast, which is the common
      // cause; say what to change instead of showing an empty list.
      if (discovery.last_error) {
        return _t(
          'peers.discovery_unavailable_reason',
          {reason: discovery.last_error},
          `Discovery is unavailable on this network (${discovery.last_error}). Host networking is required for mDNS.`,
        );
      }
      return _t('peers.discovery_unavailable', null, 'Discovery is unavailable on this network. Host networking is required for mDNS.');
    }
    if (found > 0) return '';
    return _t('peers.no_devices_found_yet', null, 'No devices found yet. Add one by address below.');
  }

  function pickRow(row){
    const button = document.createElement('button');
    button.type = 'button';
    button.className = 'pmPickRow';
    button.setAttribute('role', 'checkbox');
    const on = isSelected(row);
    button.setAttribute('aria-checked', on ? 'true' : 'false');
    button.classList.toggle('on', on);
    if (!row.sendable){
      button.classList.add('blocked');
      button.disabled = true;
      button.title = row.reason;
    } else {
      button.title = on
        ? _t('peers.leave_out_named', {title: row.title}, `Leave out ${row.title}`)
        : _t('peers.include_named', {title: row.title}, `Include ${row.title}`);
      button.addEventListener('click', () => toggleItem(row));
    }

    const check = document.createElement('span');
    check.className = 'pmCheck';
    check.setAttribute('aria-hidden', 'true');
    check.textContent = row.sendable ? (on ? '✓' : '') : '✕';

    const thumb = document.createElement('span');
    thumb.className = 'pmPickThumb';
    if (row.thumbnail){
      const img = document.createElement('img');
      img.src = row.thumbnail;
      img.alt = '';
      img.loading = 'lazy';
      img.addEventListener('error', () => img.remove());
      thumb.appendChild(img);
    }

    const text = document.createElement('span');
    text.className = 'pmDeviceText';
    const title = document.createElement('span');
    title.className = 'pmName';
    title.textContent = row.title;
    const meta = document.createElement('span');
    meta.className = 'pmMeta';
    if (row.kind === 'now'){
      state.nowPlayingMeta = meta;
    } else {
      meta.textContent = row.reason || row.channel || '';
    }
    text.appendChild(title);
    text.appendChild(meta);

    button.appendChild(check);
    button.appendChild(thumb);
    button.appendChild(text);
    return button;
  }

  function nowPlayingPosition(){
    const seconds = Number(lastStatus().position || 0);
    if (!Number.isFinite(seconds) || seconds < 1) return '';
    const total = Math.floor(seconds);
    const hours = Math.floor(total / 3600);
    const minutes = Math.floor((total % 3600) / 60);
    const secs = total % 60;
    const pad = (n) => String(n).padStart(2, '0');
    return hours ? `${hours}:${pad(minutes)}:${pad(secs)}` : `${minutes}:${pad(secs)}`;
  }

  function toggleItem(row){
    if (!row.sendable) return;
    if (state.deselected.has(row.key)) state.deselected.delete(row.key);
    else state.deselected.add(row.key);
    if (state.scopedSelection !== null) {
      if (state.deselected.has(row.key)) state.scopedSelection.delete(row.key);
      else state.scopedSelection.add(row.key);
    }
    setStatus('');
    render();
  }

  function selectAll(on){
    state.deselected.clear();
    state.scopedSelection = on ? null : new Set();
    if (!on) state.items.forEach((row) => { if (row.sendable) state.deselected.add(row.key); });
    setStatus('');
    render();
  }

  function currentLocaleKey(){
    try {
      const api = (typeof window !== 'undefined' && window) ? window.RelayTVI18n : null;
      if (api && typeof api.getUiLocale === 'function') return String(api.getUiLocale() || 'en');
    } catch (_e) {}
    return 'en';
  }

  function renderPicker(){
    const wrap = $('peersPickWrap');
    const list = $('peersPick');
    if (!wrap || !list) return;
    const signature = JSON.stringify([currentLocaleKey(), state.mode, state.items.map((row) => [
      row.key, row.title, row.channel, row.thumbnail, row.sendable, row.reason, isSelected(row),
    ])]);
    if (signature !== state.pickSignature) {
      state.pickSignature = signature;
      wrap.classList.toggle('hidden', state.items.length === 0);
      const note = $('peersPickNote');
      if (note) note.textContent = state.items.length ? modeNote() : '';
      $('peersPickBulk')?.classList.toggle('hidden', state.items.length < 2);
      syncSubtitle();

      state.nowPlayingMeta = null;
      list.innerHTML = '';
      state.items.forEach((row) => list.appendChild(pickRow(row)));
    }

    // Position changes while the sheet is open. Keep the focused rows mounted.
    const meta = state.nowPlayingMeta;
    if (meta) {
      const at = nowPlayingPosition();
      const text = at
        ? _t('peers.now_playing_at', {time: at}, `Now playing · at ${at}`)
        : _t('peers.now_playing', null, 'Now playing');
      if (meta.textContent !== text) meta.textContent = text;
    }
  }

  function renderDevices(){
    const candidates = state.discovered.filter((c) => !state.peers.some((p) => p.device_id && p.device_id === c.device_id));

    const list = $('peersList');
    if (list){
      list.innerHTML = '';
      if (!state.peers.length){
        // Stay quiet when a nearby device is already offering something to do:
        // "No other devices yet" directly above a found device contradicts it.
        if (state.loading || candidates.length === 0){
          const empty = document.createElement('div');
          empty.className = 'pmEmpty';
          empty.textContent = state.loading
            ? _t('peers.loading_devices', null, 'Loading devices…')
            : _t('peers.no_other_devices', null, 'No other devices yet.');
          list.appendChild(empty);
        }
      } else {
        state.peers.forEach((peer) => list.appendChild(deviceRow(peer)));
      }
    }

    // Nothing to head when there are no saved devices: the empty row or the
    // nearby group already says what the space is for.
    const listHead = $('peersListHead');
    if (listHead) listHead.classList.toggle('hidden', !state.peers.length);

    const wrap = $('peersNearbyWrap');
    const nearby = $('peersNearby');
    const note = $('peersNearbyNote');
    if (wrap && nearby){
      nearby.innerHTML = '';
      // Show the group when there is something new to adopt, or — for someone
      // with no devices yet — to make clear that discovery exists. Once devices
      // are saved and nothing new is around, an empty group is just noise.
      const discovery = state.discovery || {};
      const show = candidates.length > 0 || (state.peers.length === 0 && discovery.enabled === true);
      wrap.classList.toggle('hidden', !show);
      candidates.forEach((candidate) => nearby.appendChild(nearbyRow(candidate)));
      if (note) note.textContent = discoveryNote(candidates.length);
    }
  }

  function render(){
    buildItems();
    renderDevices();
    syncModes();
    renderPicker();
  }

  async function probeAll(){
    // Probe in parallel on open so status is current without serializing on
    // the slowest device.
    await Promise.all(state.peers.map(async (peer) => {
      try {
        const result = await postJson(`/peers/${encodeURIComponent(peer.id)}/probe`, {});
        peer.online = !!result.online;
        peer.last_error = String(result.error || '');
        if (result.device_name) peer.name = peer.name || result.device_name;
      } catch (_e) {
        peer.online = false;
        peer.last_error = 'offline';
      }
    }));
    render();
  }

  async function load(){
    state.loading = true;
    render();
    try {
      const payload = await api('/peers');
      state.device = payload.device || null;
      state.peers = Array.isArray(payload.peers) ? payload.peers : [];
      state.discovered = Array.isArray(payload.discovered) ? payload.discovered : [];
      state.discovery = payload.discovery || null;
      setStatus('');
    } catch (e) {
      setStatus(e.message || _t('peers.load_failed', null, 'Could not load devices'), 'err');
    } finally {
      state.loading = false;
      render();
    }
    if (state.peers.length) probeAll().catch(() => null);
  }

  function sendSummary(result){
    const name = (result.peer && result.peer.name) || _t('peers.device_fallback', null, 'device');
    const accepted = Number(result.accepted || 0);
    const sent = Number(result.sent || 0);
    const rejected = Array.isArray(result.rejected) ? result.rejected : [];
    const noun = accepted === 1 ? 'item' : 'items';
    if (result.status === 'handed_off'){
      if (result.kept_local){
        const msg = accepted > 0
          ? _t('peers.also_playing_with_more', {name, count: accepted}, `Also playing on ${name} with ${accepted} more ${noun}`)
          : _t('peers.also_playing_on', {name}, `Also playing on ${name}`);
        return {msg, kind: 'ok'};
      }
      const msg = accepted > 0
        ? _t('peers.now_playing_with_more', {name, count: accepted}, `Now playing on ${name} with ${accepted} more ${noun}`)
        : _t('peers.now_playing_on', {name}, `Now playing on ${name}`);
      return {msg, kind: 'ok'};
    }
    if (!rejected.length){
      const msg = result.moved
        ? _t('peers.moved_count_to', {count: accepted, name}, `Moved ${accepted} ${noun} to ${name}`)
        : _t('peers.copied_count_to', {count: accepted, name}, `Copied ${accepted} ${noun} to ${name}`);
      return {msg, kind: 'ok'};
    }
    const r0 = rejected[0] && rejected[0].reason ? String(rejected[0].reason) : '';
    if (r0){
      const msg = result.moved
        ? _t('peers.moved_partial_reason', {accepted, sent, name, skipped: rejected.length, reason: r0}, `Moved ${accepted} of ${sent} to ${name} — ${rejected.length} skipped (${r0})`)
        : _t('peers.copied_partial_reason', {accepted, sent, name, skipped: rejected.length, reason: r0}, `Copied ${accepted} of ${sent} to ${name} — ${rejected.length} skipped (${r0})`);
      return {msg, kind: ''};
    }
    const msg = result.moved
      ? _t('peers.moved_partial', {accepted, sent, name, skipped: rejected.length}, `Moved ${accepted} of ${sent} to ${name} — ${rejected.length} skipped`)
      : _t('peers.copied_partial', {accepted, sent, name, skipped: rejected.length}, `Copied ${accepted} of ${sent} to ${name} — ${rejected.length} skipped`);
    return {msg, kind: ''};
  }

  function sendRequest(peer){
    const id = encodeURIComponent(peer.id);
    const keepLocal = state.mode === 'copy';
    const status = lastStatus();
    const queue = new Map((Array.isArray(status.queue) ? status.queue : [])
      .map(item => [String(item?.queue_id || '').trim(), item]));
    const queueIds = [];
    for (const row of state.items) {
      if (row.kind !== 'queue' || !isSelected(row)) continue;
      const current = itemRow(queue.get(row.queueId), 'queue', null);
      if (!current.sendable || current.url !== row.url || current.provider !== row.provider) return null;
      queueIds.push(row.queueId);
    }

    const now = selectedNow();
    if (now){
      const current = itemRow(status.now_playing, 'now', null);
      if (!playbackActive() || !current.sendable || current.url !== now.url ||
          current.provider !== now.provider || current.queueId !== now.queueId) return null;
      // A session is in play, so this is the handoff payload either way; the
      // mode only decides whether this device tears down afterwards.
      const body = {
        keep_local:keepLocal, queue_ids:queueIds,
        expected_url:now.url, expected_provider:now.provider,
      };
      if (now.queueId) body.expected_queue_id = now.queueId;
      return {path: `/peers/${id}/handoff`, body};
    }
    if (!queueIds.length) return null;
    return {path: `/peers/${id}/send`, body: {mode:keepLocal ? 'append' : 'move', queue_ids:queueIds}};
  }

  async function sendToPeer(peer){
    if (state.sending) return;
    if (nothingToSend()){
      setStatus(_t('peers.nothing_selected_error', null, 'Nothing selected to send.'), 'err');
      return;
    }
    // Status can advance while the main remote defers drawing the picker.
    // Freeze the displayed picks and check them before a render rebuilds them.
    const request = sendRequest(peer);
    if (!request){
      render();
      setStatus('The selection changed. Review the items and try again.', 'err');
      return;
    }
    state.sending = peer.id;
    setStatus(state.mode === 'copy'
      ? _t('peers.copying_to_named', {name: peer.name}, `Copying to ${peer.name}…`)
      : _t('peers.sending_to_named', {name: peer.name}, `Sending to ${peer.name}…`));
    render();
    try {
      const result = await postJson(request.path, request.body);
      const summary = sendSummary(result);
      peer.online = true;
      peer.last_error = '';
      setStatus(summary.msg, summary.kind);
      // Send changes this device's own queue and session; let the shared remote
      // catch up instead of leaving a stale list behind the sheet. Copy leaves
      // this device alone, so there is nothing to re-read.
      if (result.moved || (result.status === 'handed_off' && !result.kept_local)){
        state.deselected.clear();
        if (typeof window.refresh === 'function') window.refresh().catch(() => null);
      }
    } catch (e) {
      if (e.status === 409) {
        setStatus(e.message, 'err');
        // A same-length replacement is invisible to /playback/state.
        // Retire any in-flight refresh before invalidating the full-status age.
        if (typeof __uiRealtimeMutationEpoch === 'number') ++__uiRealtimeMutationEpoch;
        if (typeof __uiRealtimeStatusEpoch === 'number') ++__uiRealtimeStatusEpoch;
        if (typeof __lastStatusFullFetchTs === 'number') __lastStatusFullFetchTs = 0;
        if (typeof window.refresh === 'function') await window.refresh().catch(() => null);
        return;
      }
      peer.online = false;
      peer.last_error = e.message || _t('peers.send_failed', null, 'send failed');
      setStatus(_t('peers.peer_error', {name: peer.name, error: peer.last_error}, `${peer.name}: ${peer.last_error}`), 'err');
    } finally {
      state.sending = '';
      render();
    }
  }

  async function removePeer(peer){
    if (!window.confirm(_t('peers.confirm_remove', {name: peer.name}, `Remove ${peer.name} from this device?`))) return;
    try {
      await api(`/peers/${encodeURIComponent(peer.id)}`, {method: 'DELETE'});
      state.peers = state.peers.filter((p) => p.id !== peer.id);
      setStatus(_t('peers.removed_named', {name: peer.name}, `Removed ${peer.name}`), 'ok');
      render();
    } catch (e) {
      setStatus(e.message || _t('peers.remove_failed', null, 'Could not remove device'), 'err');
    }
  }

  function addFormValues(){
    return {
      base_url: String(($('peerUrlInput') || {}).value || '').trim(),
      name: String(($('peerNameInput') || {}).value || '').trim(),
      token: String(($('peerTokenInput') || {}).value || '').trim(),
    };
  }

  function clearAddForm(){
    ['peerUrlInput', 'peerNameInput', 'peerTokenInput'].forEach((id) => {
      const el = $(id);
      if (el) el.value = '';
    });
  }

  async function testAddress(){
    const values = addFormValues();
    if (!values.base_url){
      setAddHelper(_t('peers.enter_address', null, 'Enter the address of the other device.'), 'err');
      return;
    }
    setAddHelper(_t('peers.testing', null, 'Testing…'));
    try {
      const result = await postJson('/peers/probe', values);
      if (!result.online){
        setAddHelper(result.error || _t('peers.unreachable_address', null, 'Could not reach that address.'), 'err');
        return;
      }
      if (result.is_self){
        setAddHelper(_t('peers.is_self_error', null, 'That address is this device.'), 'err');
        return;
      }
      // Show the name the device reports so the operator can confirm the box
      // before saving it.
      setAddHelper(
        result.version
          ? _t('peers.found_device_version', {name: result.device_name, version: result.version}, `Found "${result.device_name}" · ${result.version}`)
          : _t('peers.found_device', {name: result.device_name}, `Found "${result.device_name}"`),
        'ok',
      );
      const nameInput = $('peerNameInput');
      if (nameInput && !nameInput.value.trim()) nameInput.value = result.device_name;
    } catch (e) {
      setAddHelper(e.message || _t('peers.unreachable_address', null, 'Could not reach that address.'), 'err');
    }
  }

  async function saveAddress(){
    const values = addFormValues();
    if (!values.base_url){
      setAddHelper(_t('peers.enter_address', null, 'Enter the address of the other device.'), 'err');
      return;
    }
    setAddHelper(_t('peers.adding', null, 'Adding…'));
    try {
      const result = await postJson('/peers', values);
      clearAddForm();
      setAddHelper('');
      toggleAddForm(false);
      const addedName = (result.peer && result.peer.name) || _t('peers.device_fallback', null, 'device');
      setStatus(_t('peers.added_named', {name: addedName}, `Added ${addedName}`), 'ok');
      await load();
    } catch (e) {
      setAddHelper(e.message || _t('peers.add_failed', null, 'Could not add that device.'), 'err');
    }
  }

  async function adoptCandidate(candidate){
    if (state.adopting) return;
    state.adopting = candidate.base_url;
    setStatus('');
    render();
    try {
      await postJson('/peers', {base_url: candidate.base_url, name: candidate.device_name || ''});
      state.adopting = '';
      await load();
      const adoptedName = candidate.device_name || _t('peers.device_fallback', null, 'device');
      setStatus(_t('peers.added_named', {name: adoptedName}, `Added ${adoptedName}`), 'ok');
    } catch (e) {
      state.adopting = '';
      // A device that requires a token cannot be adopted with one tap; send the
      // operator to the form with the address already filled in.
      const message = e.message || _t('peers.add_failed', null, 'Could not add that device.');
      if (/token/i.test(message)){
        toggleAddForm(true);
        const url = $('peerUrlInput');
        const name = $('peerNameInput');
        if (url) url.value = candidate.base_url;
        if (name && !name.value.trim()) name.value = candidate.device_name || '';
        setAddHelper(_t('peers.token_required_helper', null, 'That device requires an API token. Enter it and add again.'), 'err');
      } else {
        setStatus(message, 'err');
      }
      render();
    }
  }

  function toggleAddForm(show){
    const form = $('peersAddForm');
    const toggle = $('peersAddToggle');
    if (!form || !toggle) return;
    const next = (show === undefined) ? form.classList.contains('hidden') : !!show;
    form.classList.toggle('hidden', !next);
    toggle.setAttribute('aria-expanded', next ? 'true' : 'false');
    if (next){
      const input = $('peerUrlInput');
      if (input) input.focus();
    }
  }

  function isOpen(){
    const bd = $('peersBackdrop');
    return !!bd && !bd.classList.contains('hidden');
  }

  function open(opts){
    const bd = $('peersBackdrop');
    if (!bd || isOpen()) return;
    const scope = opts && typeof opts === 'object' ? opts : {};
    state.mode = 'send';
    state.deselected.clear();
    state.scopedSelection = null;
    state.pickSignature = '';
    buildItems();
    if (Number.isInteger(scope.index) || scope.queueId){
      state.scopedSelection = new Set();
      // Opened from one queue tile: that item is the whole point, so everything
      // else — including the session — starts excluded.
      state.items.forEach((row) => {
        const matches = scope.queueId ? row.queueId === String(scope.queueId) : row.index === scope.index;
        if (row.kind !== 'queue' || !matches) state.deselected.add(row.key);
        else state.scopedSelection.add(row.key);
      });
    }
    state.lastFocus = document.activeElement;
    state.manage = !!scope.manage;
    const title = $('peersTitle');
    if (title) {
      const key = state.manage ? 'settings.room_devices_btn' : 'peers.title';
      title.setAttribute('data-i18n', key);
      title.textContent = _t(key, null, state.manage ? 'Room devices…' : 'Send to another device');
    }
    if (state.manage) bd.classList.add('managePeers');
    else bd.classList.remove('managePeers');
    bd.classList.remove('hidden');
    setStatus('');
    setAddHelper('');
    toggleAddForm(false);
    syncModes();
    // Reuse the shared history-layer helper so Android back closes the sheet.
    if (typeof _uiPushLayer === 'function') _uiPushLayer();
    load().catch(() => null);
    const close = $('peersCloseBtn');
    if (close) close.focus();
  }

  function close(opts){
    const bd = $('peersBackdrop');
    if (!bd || bd.classList.contains('hidden')) return;
    const fromNav = !!(opts && opts.fromNav);
    if (!fromNav && typeof __uiNavDepth === 'number' && __uiNavDepth > 0){
      try { history.back(); } catch (_e) {}
      return;
    }
    bd.classList.add('hidden');
    if (typeof resumeSettings === 'function' && resumeSettings($('setOpenPeersBtn'))) return;
    const target = state.lastFocus && typeof state.lastFocus.focus === 'function' ? state.lastFocus : $('queueSendBtn');
    if (target) {
      try { target.focus(); } catch (_e) {}
    }
  }

  function playbackActive(){
    try {
      if (typeof __lastStatus !== 'undefined' && __lastStatus){
        return !!(__lastStatus.playing || __lastStatus.paused);
      }
    } catch (_e) {}
    return false;
  }

  function bind(){
    $('queueSendBtn')?.addEventListener('click', () => open());
    document.querySelectorAll('.pmMode').forEach((button) => {
      button.addEventListener('click', () => setMode(button.dataset.peerMode || 'send'));
    });
    $('peersPickAll')?.addEventListener('click', () => selectAll(true));
    $('peersPickNone')?.addEventListener('click', () => selectAll(false));
    $('peersCloseBtn')?.addEventListener('click', () => close());
    $('peersAddToggle')?.addEventListener('click', () => toggleAddForm());
    $('peerTestBtn')?.addEventListener('click', testAddress);
    $('peerSaveBtn')?.addEventListener('click', saveAddress);
    $('peersBackdrop')?.addEventListener('click', (event) => {
      if (event.target === $('peersBackdrop')) close();
    });
    document.addEventListener('keydown', (event) => {
      if (event.key === 'Escape' && isOpen()){
        event.preventDefault();
        close();
      }
    });
    $('peerUrlInput')?.addEventListener('keydown', (event) => {
      if (event.key === 'Enter'){
        event.preventDefault();
        testAddress();
      }
    });
    try {
      if (typeof window !== 'undefined' && window && window.RelayTVI18n && typeof window.RelayTVI18n.onChange === 'function') {
        window.RelayTVI18n.onChange(() => {
          if (!isOpen()) return;
          state.pickSignature = '';
          render();
        });
      }
    } catch (_e) {}
  }

  function syncPlayback(){
    if (!isOpen()) return;
    const wasNothingToSend = nothingToSend();
    buildItems();
    if (nothingToSend() !== wasNothingToSend) renderDevices();
    renderPicker();
  }

  window.relaytvPeers = {open, close, isOpen, refresh: load, syncPlayback};

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', bind);
  else bind();
})();
