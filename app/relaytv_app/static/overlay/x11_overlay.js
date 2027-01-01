    window.RELAYTV_I18N = __I18N_BOOTSTRAP__;
    window.relaySetControlsClearance = (pixels) => {
      document.documentElement.style.setProperty('--controls-clearance-bottom', Math.max(0, pixels) + 'px');
    };
    const $ = (id)=>document.getElementById(id);
    let _toastSvgSeq = 0;
    function buildToastIconSvg(iconKey, level){
      const id = `tg${++_toastSvgSeq}`;
      const key = String(iconKey || level || 'info').toLowerCase();
      let stopA = '#67e8f9', stopB = '#2aa8ff';
      if(level === 'success' || key === 'check'){ stopA = '#34d399'; stopB = '#38bdf8'; }
      else if(level === 'warn' || key === 'warn'){ stopA = '#fbbf24'; stopB = '#38bdf8'; }
      else if(level === 'error' || key === 'error'){ stopA = '#fb7185'; stopB = '#38bdf8'; }
      const defs = `<defs><linearGradient id="${id}" x1="12" y1="10" x2="52" y2="50" gradientUnits="userSpaceOnUse"><stop offset="0%" stop-color="${stopA}"/><stop offset="100%" stop-color="${stopB}"/></linearGradient></defs>`;
      const base = `<path d="M12 49 L32 55 L52 49" fill="none" stroke="url(#${id})" stroke-width="2" stroke-linecap="round" opacity="0.65"/>`;
      let glyph = '';
      if(key === 'camera'){
        glyph = `<path d="M15 27 L32 14 L49 27 V44 H15 Z" fill="rgba(56,189,248,0.10)" stroke="url(#${id})" stroke-width="2.4" stroke-linejoin="round"/><rect x="24.5" y="25.5" width="15" height="14" rx="4.5" fill="rgba(15,23,42,0.85)" stroke="#e0f2fe" stroke-width="1.8"/><circle cx="32" cy="32.5" r="3.2" fill="${stopA}"/>`;
      } else if(key === 'play'){
        glyph = `<rect x="15" y="15" width="34" height="30" rx="9" fill="rgba(56,189,248,0.10)" stroke="url(#${id})" stroke-width="2.4"/><path d="M27.5 23.5 L40.5 30 L27.5 36.5 Z" fill="#f0f9ff" stroke="url(#${id})" stroke-width="1.4" stroke-linejoin="round"/>`;
      } else if(key === 'share'){
        glyph = `<rect x="14" y="18" width="28" height="24" rx="6" fill="rgba(56,189,248,0.09)" stroke="url(#${id})" stroke-width="2.2"/><path d="M31 31 L47 15 M37 15 H47 V25" fill="none" stroke="#f0f9ff" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"/>`;
      } else if(key === 'check' || level === 'success'){
        glyph = `<circle cx="32" cy="29" r="14.5" fill="rgba(52,211,153,0.12)" stroke="url(#${id})" stroke-width="2.4"/><path d="M25 29.5 L30 34.5 L39.5 24.5" fill="none" stroke="#ecfdf5" stroke-width="2.8" stroke-linecap="round" stroke-linejoin="round"/>`;
      } else if(key === 'warn' || level === 'warn'){
        glyph = `<path d="M32 14 L49 43 H15 Z" fill="rgba(251,191,36,0.12)" stroke="url(#${id})" stroke-width="2.4" stroke-linejoin="round"/><path d="M32 24.5 V33.5" stroke="#fffbeb" stroke-width="2.8" stroke-linecap="round"/><circle cx="32" cy="38.5" r="1.7" fill="#fffbeb"/>`;
      } else if(key === 'error' || level === 'error'){
        glyph = `<circle cx="32" cy="29" r="14.5" fill="rgba(251,113,133,0.12)" stroke="url(#${id})" stroke-width="2.4"/><path d="M26.5 23.5 L37.5 34.5 M37.5 23.5 L26.5 34.5" stroke="#fff1f2" stroke-width="2.6" stroke-linecap="round"/>`;
      } else {
        glyph = `<path d="M32 14 C24.8 14 20 19.2 20 26.5 V34 L16.5 38 H47.5 L44 34 V26.5 C44 19.2 39.2 14 32 14 Z" fill="rgba(56,189,248,0.10)" stroke="url(#${id})" stroke-width="2.3" stroke-linejoin="round"/><circle cx="32" cy="42.5" r="2.6" fill="#e0f2fe"/>`;
      }
      return `<svg viewBox="0 0 64 64" aria-hidden="true" focusable="false">${defs}${base}${glyph}</svg>`;
    }
    const overlayAllowToastImages = __OVERLAY_ALLOW_IMAGES__;
    let _overlayRealtimeTransport = null;
    let _overlayRealtimeGeneration = 0;
    let _overlayRealtimeConnecting = false;
    let _overlayRealtimeCapabilities = null;
    let _overlayRealtimeRetryTimer = 0;
    let _overlayRealtimeFailures = 0;
    let _overlayLastEventTs = Date.now();
    let _overlayTransportBornTs = 0;
    let _overlayReportedState = '';
    const _overlayRealtimePolicy = RelayTVRealtime.createPolicy({
      fallbackCapabilities:{
        protocol_version:0,
        websocket:{enabled:false},
        sse:{enabled:true, overlay:'/x11/overlay/events'},
      },
      capabilityTtlMs:300000,
      websocketCooldownMs:60000,
    });
    const overlayToastMetrics = [
      ['--toast-width', 620],
      ['--toast-media-width', 540],
      ['--toast-min-width', 420],
      ['--toast-center-width', 540],
      ['--toast-min-height', 112],
      ['--toast-gap', 14],
      ['--toast-edge-x', 56],
      ['--toast-edge-y', 44],
      ['--toast-pad-y', 14],
      ['--toast-pad-x', 16],
      ['--toast-content-pad-right', 12],
      ['--toast-radius', 26],
      ['--toast-shadow-y', 20],
      ['--toast-shadow-blur', 48],
      ['--toast-top-gap', 22],
      ['--toast-tile-size', 84],
      ['--toast-tile-radius', 18],
      ['--toast-icon-size', 56],
      ['--toast-title-font', 25],
      ['--toast-single-font', 23],
      ['--toast-text-font', 19],
      ['--toast-text-gap', 5],
      ['--toast-link-font', 17],
      ['--toast-link-gap', 6],
      ['--toast-image-gap', 14],
      ['--toast-image-height', 286],
      ['--toast-image-radius', 16],
      ['--toast-enter-dist', 180],
      ['--toast-exit-dist', 260],
      ['--toast-glint-w', 150],
      ['--toast-glint-h', 3],
    ];

    function updateOverlayToastScale(){
      try{
        const vw = Math.max(1, Number(window.innerWidth || 1920));
        const vh = Math.max(1, Number(window.innerHeight || 1080));
        const scale = Math.min(4, Math.max(0.75, Math.min(vw / 1920, vh / 1080)));
        const root = document.documentElement;
        root.style.setProperty('--overlay-scale', scale.toFixed(3));
        for(const [name, base] of overlayToastMetrics){
          root.style.setProperty(name, `${Math.round(Number(base) * scale)}px`);
        }
      }catch(_e){}
    }

    updateOverlayToastScale();
    window.addEventListener('resize', updateOverlayToastScale, {passive:true});

    function overlayPlaybackVisible(state){
      const j = state || {};
      const sessionState = String(j.state || '').trim().toLowerCase();
      if (sessionState === 'closed') return false;
      const runtimeState = String(j.playback_runtime_state || '').trim().toLowerCase();
      const qtRuntimeActive = (
        j.native_qt_mpv_runtime_playback_active === true
        || j.native_qt_mpv_runtime_stream_loaded === true
        || j.native_qt_mpv_runtime_playback_started === true
      );
      const sessionActive = (
        j.playing === true
        || sessionState === 'playing'
        || sessionState === 'paused'
        || runtimeState === 'playing'
        || runtimeState === 'paused'
        || runtimeState === 'buffering'
        || runtimeState === 'degraded'
        || j.transition_in_progress === true
        || j.transitioning_between_items === true
      );
      if (j.native_qt_telemetry_selected) {
        return qtRuntimeActive || sessionActive;
      }
      return sessionActive;
    }

    function _overlayToastCount(){
      try{return document.querySelectorAll('#toasts .toast').length;}catch(_e){return 0;}
    }

    let _overlayReportTimer = null;
    let _overlayPendingReport = null;
    let _overlayLastReportTs = 0;
    let _overlayReportedReason = '';
    const _overlayClientHeartbeatMs = 20000;

    const _overlayClientToken = "__OVERLAY_CLIENT_TOKEN__";

    function _sendOverlayState(payload){
      try{
        const headers = {'Content-Type':'application/json'};
        if (_overlayClientToken) {
          headers['X-RelayTV-Overlay-Token'] = _overlayClientToken;
        }
        fetch('/x11/overlay/client_state', {
          method:'POST',
          headers,
          body: JSON.stringify(payload)
        }).catch(()=>{});
      }catch(_e){}
    }

    function reportOverlayState(state, reason='', clientEvent='client', clientReason='', force=false){
      try{
        const nextState = String(state || '').trim().toLowerCase() || 'connected';
        const nextReason = String(reason || '').trim().toLowerCase();
        const evt = String(clientEvent || 'client').trim().toLowerCase();
        const creason = String(clientReason || nextReason).trim().toLowerCase();
        const now = Date.now();

        if(!force && nextState === _overlayReportedState && nextReason === _overlayReportedReason) return;
        _overlayReportedState = nextState;
        _overlayReportedReason = nextReason;

        const payload = {
          state: nextState,
          reason: nextReason,
          client_event: evt,
          client_reason: creason,
          active_toasts: _overlayToastCount(),
        };

        const isUrgent = (nextState === 'displaying' || nextState === 'draining' || evt === 'toast');
        if(isUrgent || (now - _overlayLastReportTs) >= 500){
          if(_overlayReportTimer){ clearTimeout(_overlayReportTimer); _overlayReportTimer = null; }
          _overlayPendingReport = null;
          _overlayLastReportTs = now;
          _sendOverlayState(payload);
        } else {
          _overlayPendingReport = payload;
          if(!_overlayReportTimer){
            _overlayReportTimer = setTimeout(()=>{
              _overlayReportTimer = null;
              if(_overlayPendingReport){
                _overlayLastReportTs = Date.now();
                const p = _overlayPendingReport;
                _overlayPendingReport = null;
                _sendOverlayState(p);
              }
            }, 500);
          }
        }
      }catch(_e){}
    }

    const idleFrame = document.querySelector('.idleFrame');
    // The same-origin dashboard sizes and positions the code, including RTL.
    // Track it across iframe reloads, settings changes and screen resizes.
    if (typeof ResizeObserver === 'function') {
      const style = document.documentElement.style;
      const observer = new ResizeObserver(([entry])=>{
        const rect = entry.target.getBoundingClientRect();
        const right = rect.left > window.innerWidth / 2;
        const gap = rect.height ? window.innerHeight - rect.top + 16 : 0;
        style.setProperty('--qr-clearance-right', right ? gap + 'px' : '0px');
        style.setProperty('--qr-clearance-left', right ? '0px' : gap + 'px');
      });
      idleFrame?.addEventListener('load', ()=>{
        observer.disconnect();
        style.removeProperty('--qr-clearance-right');
        style.removeProperty('--qr-clearance-left');
        const card = idleFrame.contentDocument?.getElementById('idleQrWrap');
        if (card) observer.observe(card);
      });
    }

    function syncIdleFrame(show){
      if (!idleFrame || show === (idleFrame.src !== 'about:blank')) return;
      idleFrame.src = show ? `/idle?ts=${Date.now()}` : 'about:blank';
    }

    function idleDashboardEnabled(state){
      return !(state && state.idle_dashboard_enabled === false);
    }

    let _statusPollTimer = null;
    let _statusPollInFlight = false;
    let _overlayWsPlaybackActive = false;
    let _overlayPlaybackRevision = 0;

    function stopNowPlayingPoll(){
      if (_statusPollTimer) {
        clearTimeout(_statusPollTimer);
        _statusPollTimer = null;
      }
    }

    function scheduleNowPlayingPoll(delayMs){
      stopNowPlayingPoll();
      if (_overlayWsPlaybackActive) return;
      const ms = Math.max(250, Number(delayMs || 2000));
      _statusPollTimer = setTimeout(refreshNowPlaying, ms);
    }

    function applyOverlayPlaybackState(raw){
      const j = (raw && typeof raw === 'object' && raw.state && typeof raw.state === 'object')
        ? raw.state
        : (raw || {});
      const isPlaying = overlayPlaybackVisible(j);
      const showIdle = !isPlaying && idleDashboardEnabled(j);
      document.body.classList.toggle('playing', isPlaying);
      document.body.classList.toggle('idle', showIdle);
      syncIdleFrame(showIdle);
      return isPlaying ? 450 : 2500;
    }

    async function refreshNowPlaying(){
      if (_statusPollInFlight) return;
      _statusPollInFlight = true;
      const playbackRevision = _overlayPlaybackRevision;
      let timeoutId = null;
      let nextDelay = 900;
      try{
        const ctrl = new AbortController();
        timeoutId = setTimeout(() => ctrl.abort(), 1200);
        let j = null;
        try {
          const fast = await fetch('/playback/state', {cache:'no-store', signal: ctrl.signal});
          if (fast.ok) j = await fast.json();
        } catch(_e) {}
        if (!j) {
          const r = await fetch('/status', {cache:'no-store', signal: ctrl.signal});
          j = await r.json();
        }
        // A poll already in flight can finish after a newer playback push.
        if (playbackRevision === _overlayPlaybackRevision) {
          nextDelay = applyOverlayPlaybackState(j);
        }
      }catch(_e){
        nextDelay = 1200;
      }finally{
        if (timeoutId) clearTimeout(timeoutId);
        _statusPollInFlight = false;
        if (!_overlayWsPlaybackActive) scheduleNowPlayingPoll(nextDelay);
      }
    }
    refreshNowPlaying();

    const _knownPrefixTitles = {
      'playing now': 'Playing Now',
      'added to queue': 'Added to Queue',
      'temporary playback': 'Temporary Playback',
      'playback failed': 'Playback Failed',
    };

    function _overlayI18nText(key, fallback){
      try{
        const boot = (typeof globalThis !== 'undefined' && globalThis && globalThis.RELAYTV_I18N) ? globalThis.RELAYTV_I18N : null;
        const val = boot && boot.messages && boot.messages[key];
        if(typeof val === 'string' && val) return val;
      }catch(_e){}
      return fallback;
    }

    function _overlayTextDir(){
      try{
        const boot = (typeof globalThis !== 'undefined' && globalThis && globalThis.RELAYTV_I18N) ? globalThis.RELAYTV_I18N : null;
        if(boot && (boot.dir === 'rtl' || boot.dir === 'ltr')) return boot.dir;
        if(typeof document !== 'undefined' && document && document.documentElement && document.documentElement.dir){
          return document.documentElement.dir === 'rtl' ? 'rtl' : 'ltr';
        }
      }catch(_e){}
      return '';
    }

    function resolveToastCopy(msg){
      const explicitTitle = String(msg?.title || '').trim();
      const rawText = String(msg?.text || '').trim();
      if(explicitTitle){
        return {title: explicitTitle, body: rawText === explicitTitle ? '' : rawText};
      }
      if(!rawText){
        if(String(msg?.image_url || '').trim()){
          const imgFallback = (typeof msg?.image_fallback === 'string' && msg.image_fallback)
            ? msg.image_fallback
            : _overlayI18nText('tv.toast.image_fallback', '[image]');
          return {title: imgFallback, body: ''};
        }
        return {title: '', body: ''};
      }
      if(rawText.includes('\n')){
        const lines = rawText.split(/\r?\n/).map(s => s.trim()).filter(Boolean);
        if(lines.length >= 2){
          return {title: lines[0], body: lines.slice(1).join(' ')};
        }
        return {title: lines[0] || rawText, body: ''};
      }
      const colonMatch = /^(\[?\p{L}[^\n:：]{1,48}?)\s*(?::\s+|：\s*)(.+)$/u.exec(rawText);
      if(colonMatch){
        const rawPrefix = colonMatch[1].trim();
        const mapped = _knownPrefixTitles[rawPrefix.toLowerCase()] || rawPrefix;
        return {title: mapped, body: colonMatch[2].trim()};
      }
      const dashMatch = /^(.{4,42}?)\s+[—–]\s+(.+)$/.exec(rawText);
      if(dashMatch){
        const rest = dashMatch[2].trim();
        const body = rest ? (rest[0].toUpperCase() + rest.slice(1)) : '';
        return {title: dashMatch[1].trim(), body};
      }
      return {title: rawText, body: ''};
    }

    function addToast(msg){
      const root = $('toasts');
      if(!root) return;
      try{
        const allowedPositions = new Set(['top-right', 'top-left', 'bottom-right', 'bottom-left', 'top-center']);
        const position = allowedPositions.has(msg.position) ? msg.position : 'top-left';
        root.className = `toasts ${position}`;
        const el = document.createElement('div');
        const level = String(msg.level || 'info').toLowerCase();
        const levelCls = level === 'success' ? 'success' : level === 'warn' ? 'warn' : level === 'error' ? 'error' : '';
        el.className = levelCls ? `toast ${levelCls}` : 'toast';
        const toastDir = (msg && (msg.dir === 'rtl' || msg.dir === 'ltr')) ? msg.dir : _overlayTextDir();
        const toastLocale = (msg && typeof msg.locale === 'string' && msg.locale.trim()) ? msg.locale.trim() : '';
        if(typeof document !== 'undefined' && document && document.documentElement){
          if(toastLocale) document.documentElement.lang = toastLocale;
          if(toastDir) document.documentElement.dir = toastDir;
        }
        if(typeof globalThis !== 'undefined' && globalThis && globalThis.RELAYTV_I18N && typeof globalThis.RELAYTV_I18N === 'object'){
          if(toastLocale) globalThis.RELAYTV_I18N.locale = toastLocale;
          if(toastDir) globalThis.RELAYTV_I18N.dir = toastDir;
        }
        if(toastDir) el.dir = toastDir;

        const top = document.createElement('div');
        top.className = 'toastTop';

        const tile = document.createElement('div');
        tile.className = 'toastTile';
        tile.innerHTML = buildToastIconSvg(msg.icon, level);

        const content = document.createElement('div');
        content.className = 'tContent';
        const copy = resolveToastCopy(msg);
        if(copy.title){
          const ttlEl = document.createElement('div');
          ttlEl.className = copy.body ? 'tTitle' : 'tTitle single';
          ttlEl.textContent = copy.title;
          content.appendChild(ttlEl);
        }
        if(copy.body){
          const txt = document.createElement('div');
          txt.className = 'tTxt';
          txt.textContent = copy.body;
          content.appendChild(txt);
        }

        const rawLinkUrl = String(msg.link_url || '').trim();
        const safeLinkUrl = /^(https?:\/\/|\/)/i.test(rawLinkUrl) && !/^[\/\\]{2}/.test(rawLinkUrl) ? rawLinkUrl : '';
        const linkText = msg.link_text || rawLinkUrl;
        if(safeLinkUrl){
          const a = document.createElement('a');
          a.href = safeLinkUrl;
          a.textContent = linkText;
          a.target = '_blank';
          a.rel = 'noopener noreferrer';
          content.appendChild(a);
        }

        top.append(tile, content);
        el.appendChild(top);

        const rawImageUrl = String(msg.image_url || '').trim();
        if(overlayAllowToastImages && rawImageUrl){
          const safeImageUrl = /^(https?:\/\/|\/|data:image\/)/i.test(rawImageUrl) && !/^[\/\\]{2}/.test(rawImageUrl) ? rawImageUrl : '';
          if(safeImageUrl){
            const mediaWrap = document.createElement('div');
            mediaWrap.className = 'toastMedia';
            const img = document.createElement('img');
            img.className = 'toastImg';
            img.alt = '';
            img.decoding = 'async';
            img.loading = 'eager';
            img.referrerPolicy = 'no-referrer';
            let imgSettled = false;
            const dropImg = ()=>{
              if(imgSettled) return;
              imgSettled = true;
              try{ clearTimeout(imgTimeout); }catch(_e){}
              try{ img.removeAttribute('src'); }catch(_e){}
              try{ mediaWrap.remove(); }catch(_e){}
              el.classList.remove('has-media');
            };
            img.onload = ()=>{
              if(imgSettled) return;
              imgSettled = true;
              try{ clearTimeout(imgTimeout); }catch(_e){}
              el.classList.add('has-media');
              mediaWrap.classList.add('ready');
            };
            img.onerror = ()=>{ dropImg(); };
            const imgTimeout = setTimeout(()=>{ dropImg(); }, 4000);
            img.src = safeImageUrl;
            mediaWrap.appendChild(img);
            el.appendChild(mediaWrap);
          }
        }

        root.prepend(el);
        while(root.children.length > 4){
          try{ root.lastElementChild?.remove(); }catch(_e){ break; }
        }
        reportOverlayState('displaying', 'toast_visible', 'toast', 'toast_visible', true);
        const ttlSec = Number(msg.duration || __PLAYBACK_NOTIFY_DISPLAY_SEC__);
        const ttl = Math.min(30000, Math.max(800, Number.isFinite(ttlSec) ? Math.round(ttlSec * 1000) : Math.round(__PLAYBACK_NOTIFY_DISPLAY_SEC__ * 1000)));
        const exitMs = Math.max(80, Number(__PLAYBACK_NOTIFY_FADE_MS__ || 560));
        setTimeout(()=>{
          reportOverlayState('draining', 'toast_draining', 'toast', 'toast_draining', true);
          el.classList.add('is-exiting');
          setTimeout(()=>{
            try{ el.remove(); }catch(_e){}
            if(_overlayToastCount() <= 0) reportOverlayState('connected', 'toast_drained', 'toast', 'toast_drained', true);
          }, exitMs + 30);
        }, ttl);
      }catch(_e){}
    }

    async function loadOverlayRealtimeCapabilities(options){
      const settings = (options && typeof options === 'object') ? options : {};
      _overlayRealtimeCapabilities = await _overlayRealtimePolicy.discover(async()=>{
        const ctrl = new AbortController();
        const timeout = setTimeout(()=>ctrl.abort(), 2500);
        try{
          const response = await fetch('/realtime/capabilities', {cache:'no-store', signal:ctrl.signal});
          if(!response.ok){
            const error = new Error(`capabilities ${response.status}`);
            error.status = response.status;
            error.legacy = response.status === 404;
            throw error;
          }
          const payload = await response.json();
          if(Number(payload?.protocol_version) !== 1){
            const error = new Error('unsupported protocol');
            error.cacheFallback = true;
            throw error;
          }
          return payload;
        }finally{
          clearTimeout(timeout);
        }
      }, {force:settings.force === true});
      return _overlayRealtimeCapabilities;
    }

    function dispatchOverlayRealtime(msg, kind){
      if(!msg || typeof msg !== 'object') return;
      _overlayLastEventTs = Date.now();
      _overlayRealtimeFailures = 0;
      const event = String(msg.type || '').trim();
      const wasConnecting = ['retrying', 'stale'].includes(_overlayReportedState) || !_overlayReportedState;
      // Pings keep delivery health current even when the server only sends
      // playback snapshots on visibility changes. Keep toast state during a pulse.
      if(wasConnecting || Date.now() - _overlayLastReportTs >= _overlayClientHeartbeatMs){
        const showingToast = ['displaying', 'draining'].includes(_overlayReportedState);
        reportOverlayState(
          showingToast ? _overlayReportedState : 'connected',
          showingToast ? _overlayReportedReason : 'stream_connected',
          kind,
          event === 'ping' ? 'stream_ping' : (event || 'stream_event'),
          true
        );
      }
      if(event === 'playback_state'){
        _overlayPlaybackRevision += 1;
        if(kind === 'websocket'){
          _overlayWsPlaybackActive = true;
          stopNowPlayingPoll();
        }
        applyOverlayPlaybackState(msg);
      }
      if(event === 'toast') addToast(msg);
    }

    function scheduleOverlayRealtimeRetry(){
      if(_overlayRealtimeRetryTimer) return;
      _overlayRealtimeFailures += 1;
      const exponent = Math.min(5, Math.max(0, _overlayRealtimeFailures - 1));
      const base = Math.min(30000, 1000 * (2 ** exponent));
      const delay = Math.round(base * (0.75 + Math.random() * 0.5));
      _overlayRealtimeRetryTimer = setTimeout(()=>{
        _overlayRealtimeRetryTimer = 0;
        connectEvents();
      }, delay);
    }

    function retireOverlayRealtime(active, reason, policyReason=reason){
      if(_overlayRealtimeTransport !== active || active.generation !== _overlayRealtimeGeneration) return;
      _overlayRealtimeTransport = null;
      _overlayRealtimeGeneration += 1;
      if(active.kind === 'websocket'){
        _overlayWsPlaybackActive = false;
        scheduleNowPlayingPoll(2000);
      }
      try{ active.handle.close(); }catch(_e){}
      _overlayRealtimePolicy.retire(active.kind, policyReason, active.websocketAttempt);
      reportOverlayState('retrying', reason, active.kind, reason, true);
      scheduleOverlayRealtimeRetry();
    }

    function openOverlaySse(capabilities, generation){
      if(generation !== _overlayRealtimeGeneration || _overlayRealtimeTransport) return;
      const path = String(capabilities?.sse?.overlay || '/x11/overlay/events');
      let es = null;
      try{ es = new EventSource(path); }catch(_e){ scheduleOverlayRealtimeRetry(); return; }
      const active = {kind:'sse', handle:es, generation};
      _overlayRealtimeTransport = active;
      _overlayTransportBornTs = Date.now();
      es.onmessage = (ev)=>{
        if(_overlayRealtimeTransport !== active || generation !== _overlayRealtimeGeneration) return;
        try{ dispatchOverlayRealtime(JSON.parse(ev.data || '{}'), 'sse'); }catch(_e){}
      };
      es.onerror = ()=>retireOverlayRealtime(active, 'eventsource_error', 'error');
    }

    function openOverlayWebSocket(capabilities, generation){
      if(generation !== _overlayRealtimeGeneration || _overlayRealtimeTransport) return;
      const path = String(capabilities?.websocket?.overlay || '/x11/overlay/ws');
      const url = new URL(path, window.location.href);
      url.protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
      let socket = null;
      try{ socket = new WebSocket(url.toString(), 'relaytv.realtime.v1'); }
      catch(_e){
        _overlayRealtimePolicy.retire('websocket', 'open_error', null);
        if(capabilities?.sse?.enabled !== false) openOverlaySse(capabilities, generation);
        else scheduleOverlayRealtimeRetry();
        return;
      }
      const active = {
        kind:'websocket',
        handle:socket,
        generation,
        websocketAttempt:_overlayRealtimePolicy.createWebSocketAttempt(capabilities),
      };
      _overlayRealtimeTransport = active;
      _overlayTransportBornTs = Date.now();
      socket.onmessage = (ev)=>{
        if(_overlayRealtimeTransport !== active || generation !== _overlayRealtimeGeneration) return;
        let envelope = null;
        try{ envelope = JSON.parse(ev.data || '{}'); }
        catch(_e){
          retireOverlayRealtime(active, 'websocket_protocol_error', 'protocol_error');
          return;
        }
        const accepted = _overlayRealtimePolicy.acceptWebSocketEnvelope(active.websocketAttempt, envelope);
        if(!accepted){
          retireOverlayRealtime(active, 'websocket_protocol_error', 'protocol_error');
          return;
        }
        if(!accepted.payload.type) accepted.payload.type = accepted.event;
        dispatchOverlayRealtime(accepted.payload, 'websocket');
      };
      socket.onerror = ()=>{
        if(_overlayRealtimeTransport === active && active.generation === _overlayRealtimeGeneration){
          _overlayWsPlaybackActive = false;
          scheduleNowPlayingPoll(2000);
        }
      };
      socket.onclose = ()=>retireOverlayRealtime(active, 'websocket_closed', 'closed');
    }

    async function connectEvents(){
      if(_overlayRealtimeTransport || _overlayRealtimeConnecting) return;
      const generation = ++_overlayRealtimeGeneration;
      _overlayRealtimeConnecting = true;
      reportOverlayState('retrying', 'connect_start', 'realtime', 'connect_start', true);
      try{
        const capabilities = await loadOverlayRealtimeCapabilities();
        if(generation !== _overlayRealtimeGeneration || _overlayRealtimeTransport) return;
        const selected = _overlayRealtimePolicy.select(capabilities, {
          websocketAvailable:typeof window.WebSocket === 'function',
        });
        if(selected === 'websocket') openOverlayWebSocket(capabilities, generation);
        else if(selected === 'sse') openOverlaySse(capabilities, generation);
        else scheduleOverlayRealtimeRetry();
      }catch(_e){
        scheduleOverlayRealtimeRetry();
      }finally{
        if(generation === _overlayRealtimeGeneration) _overlayRealtimeConnecting = false;
      }
    }
    connectEvents();
    setInterval(()=>{
      const active = _overlayRealtimeTransport;
      if(!active) return;
      if((Date.now() - _overlayLastEventTs) < 15000) return;
      // A fresh connection has not had a chance to deliver an event yet.
      if((Date.now() - _overlayTransportBornTs) < 15000) return;
      reportOverlayState('stale', 'stream_stale', active.kind, 'stream_stale', true);
      retireOverlayRealtime(active, 'stream_stale', 'stale');
    }, 10000);
    setInterval(async()=>{
      const active = _overlayRealtimeTransport;
      if(!active || active.kind !== 'sse') return;
      const generation = active.generation;
      const capabilities = await loadOverlayRealtimeCapabilities({force:true});
      if(_overlayRealtimeTransport !== active || generation !== _overlayRealtimeGeneration) return;
      const selected = _overlayRealtimePolicy.select(capabilities, {
        websocketAvailable:typeof window.WebSocket === 'function',
      });
      if(selected !== 'websocket') return;
      retireOverlayRealtime(active, 'websocket_reprobe', 'upgrade');
    }, 300000);
