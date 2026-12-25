// SPDX-License-Identifier: GPL-3.0-only
// Read only the server's cached observations. Even a "refresh" command is
// sent by the UI, never by the polling loop.
(function(){
  'use strict';

  const OBSERVATION_MS = 30000; // cec_policy.OBSERVATION_TTL_SEC
  const POLL_MS = 5000;
  const DISCOVERY_MS = 60000;
  const STATUS_MS = 12000; // app.js stream health window, fallback polls every 8s

  function path(value){
    // cec_commands.valid_path, excluding the TV itself as an input target.
    if (typeof value !== 'string' || value.length !== 4) return '';
    const address = value.toLowerCase();
    return address !== 'ffff' && /^[1-9a-f]+0*$/.test(address) ? address : '';
  }

  function expires(start, fresh, age){
    // A slow response must spend its time in flight out of the same budget.
    return fresh === true && Number.isFinite(age) && age >= 0
      ? start + OBSERVATION_MS - age * 1000 : start;
  }

  function snapshot(status, start){
    const controller = status?.cec_controller;
    if (status?.cec_monitor_enabled !== true || controller?.availability?.available !== true) {
      return null;
    }
    const logical = controller.logical_addr;
    if (controller.running !== true || typeof logical !== 'string' || !/^[1-9a-e]$/.test(logical)) {
      return {visibility:'connecting'};
    }
    const source = status.active_source_phys_addr;
    return {
      visibility:'ready',
      start,
      // Older servers report only the detected address. An explicitly empty
      // effective address on newer servers means there is no usable target.
      ours:path('effective_phys_addr' in controller ? controller.effective_phys_addr : controller.phys_addr),
      // 0000 is a valid report from the TV, but never our own address.
      source:source === '0000' ? source : path(source),
      sourceUntil:expires(start, status.active_source_fresh, status.active_source_age_sec),
      power:['on', 'standby'].includes(status.tv_power_state) ? status.tv_power_state : 'unknown',
      powerUntil:expires(start, status.tv_power_fresh, status.tv_power_age_sec),
    };
  }

  function idle(st){
    // A queue event alone can reach renderStatus before the first full status.
    // Fast and full views may also disagree briefly during a handoff.
    if (!st || !['idle', 'closed'].includes(st.state) || st.playing !== false || st.paused !== false) return false;
    if (st.queue_length !== 0 && st.queue_length !== undefined) return false;
    if (st.queue !== undefined && (!Array.isArray(st.queue) || st.queue.length)) return false;
    if (st.queue_length === undefined && st.queue === undefined) return false;
    if (st.playback_telemetry_freshness === 'stale') return false;
    if (st.playback_runtime_state !== undefined && st.playback_runtime_state !== st.state) return false;
    if (st.has_now_playing || st.now_playing) {
      return st.state === 'closed' && st.now_playing?.closed === true;
    }
    return true;
  }

  function model(tv, st, canShortcut, now){
    // An open session can still be cancelled while mpv is starting or stalled.
    const active = !!(st?.playing || st?.paused || st?.transition_in_progress || st?.transitioning_between_items ||
      (st?.state && !['idle', 'closed'].includes(st.state)) ||
      (st?.playback_runtime_state && !['idle', 'closed'].includes(st.playback_runtime_state)) ||
      ((st?.has_now_playing || st?.now_playing) && st?.now_playing?.closed !== true));
    let visibility = tv?.visibility || 'hidden';
    if (visibility === 'ready' && (now < tv.start || now >= tv.start + STATUS_MS)) visibility = 'connecting';
    const ready = visibility === 'ready';
    const ours = ready ? tv.ours : '';
    const power = ready && now < tv.powerUntil ? tv.power : 'unknown';
    const source = ready && now < tv.sourceUntil ? tv.source : '';
    const input = !source || !ours ? 'unknown' : source === ours ? 'own' : 'other';
    let tile = active || visibility === 'hidden' ? 'close' : 'disabled';
    if (!active && canShortcut && idle(st)) {
      if (power === 'standby') tile = 'wake';
      if (power === 'on' && input === 'own') tile = 'standby';
    }
    return {visibility, tile, power, source, ours, input, active};
  }

  function create(onChange){
    let tv; // undefined until discovery, null for a disabled or absent adapter
    let playbackStatus = null;
    let playbackAt = 0;
    let lastModel;
    let pollTimer, expiryTimer;
    let inFlight = null;
    let queued = false;
    let stopped = false;

    function visible(){
      return !stopped && !document.hidden && document.visibilityState !== 'hidden';
    }

    function modelAt(now){
      // The sampler deduplicates idle snapshots. A healthy stream can stay
      // quiet indefinitely. A deferred render, however, may be a play behind.
      const caughtUp = typeof __lastStatus === 'undefined' || __lastStatus === playbackStatus;
      const recent = now >= playbackAt && now < playbackAt + STATUS_MS;
      const live = recent || (typeof _uiEventHealthy === 'function' && _uiEventHealthy());
      return model(tv, playbackStatus, visible() && caughtUp && live, now);
    }

    function publish(){
      clearTimeout(expiryTimer);
      if (!visible()) return;
      const now = Date.now();
      const next = modelAt(now);
      if (next.visibility === 'ready') {
        // Expire reports even while the next request is blocked. current()
        // independently rechecks the deadlines if browser timers run late.
        const deadlines = [tv.start + STATUS_MS, tv.powerUntil, tv.sourceUntil, playbackAt + STATUS_MS];
        const delay = Math.min(...deadlines.filter(t => t > now)) - now;
        if (Number.isFinite(delay)) expiryTimer = setTimeout(publish, Math.ceil(delay));
      }
      if (!lastModel || Object.keys(next).some(key => lastModel[key] !== next[key])) {
        lastModel = next;
        onChange(next);
      }
    }

    function playback(st){
      if (stopped) return;
      // Cached rerenders (including failed refreshes) are not new samples.
      if (st !== playbackStatus) playbackAt = Date.now();
      playbackStatus = st;
      publish();
    }

    async function fetchStatus(signal){
      const options = {cache:'no-store', signal};
      // Use our single deadline below. A second timeout in the API client
      // would detach the caller's abort signal once the headers arrive.
      const response = typeof _fetchWithTimeout === 'function'
        ? await _fetchWithTimeout('/tv/status', options, 0)
        : await fetch('/tv/status', options);
      return response.ok && !signal?.aborted ? response.json() : null;
    }

    async function read(){
      if (!visible()) return;
      if (inFlight) {
        queued = true;
        return;
      }
      const start = Date.now();
      const controller = typeof AbortController === 'function' ? new AbortController() : null;
      // Retire the read even if the transport ignores abort during JSON parsing.
      const request = {obsolete:false};
      const retired = new Promise(resolve => {
        request.retire = () => {
          clearTimeout(request.timeout);
          controller?.abort();
          resolve(null);
        };
        request.timeout = setTimeout(request.retire, POLL_MS);
      });
      inFlight = request;
      let status;
      try {
        status = await Promise.race([fetchStatus(controller?.signal), retired]);
      } catch (_e) {
        // A failed read cannot confirm that the same controller is connected.
      } finally {
        clearTimeout(request.timeout);
        inFlight = null;
      }
      if (!visible()) return;
      if (queued) {
        queued = false;
        return read();
      }
      if (request.obsolete) return;
      if (status && Date.now() - start < POLL_MS) tv = snapshot(status, start);
      else if (tv) tv = {visibility:'connecting'};
      pollTimer = setTimeout(read, tv === null ? DISCOVERY_MS : POLL_MS);
      publish();
    }

    function cancel(){
      clearTimeout(pollTimer);
      clearTimeout(expiryTimer);
      queued = false;
      if (inFlight) {
        inFlight.obsolete = true;
        inFlight.retire();
      }
    }

    function refresh(){
      if (stopped) return;
      cancel();
      if (tv) tv = {visibility:'connecting'};
      if (!visible()) return;
      publish();
      return read();
    }

    function afterCommand(action){
      if (!visible() || !['wake', 'standby', 'select_input', 'refresh'].includes(action)) return;
      cancel();
      // Wait for the asynchronous inbound report. Keep manual controls usable.
      if (tv?.visibility === 'ready' && action !== 'refresh') {
        tv.sourceUntil = 0;
        if (action !== 'select_input') tv.powerUntil = 0;
      }
      pollTimer = setTimeout(read, 1500);
      publish();
    }

    function stop(){
      stopped = true;
      tv = null;
      document.removeEventListener('visibilitychange', refresh);
      cancel();
    }

    document.addEventListener('visibilitychange', refresh);
    read();
    return {playback, refresh, afterCommand, current:() => modelAt(Date.now()), stop};
  }

  window.RelayTVRemoteState = {create};
})();
