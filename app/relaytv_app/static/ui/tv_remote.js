// HDMI-CEC TV remote: the contextual power tile and the TV remote dialog.
// tv_remote_state.js decides what the TV reports; this file only draws it.
// Nothing here is optimistic: labels change when a TV report changes them.
(function(global){
  'use strict';
  // Swallows the second half of a double tap when a control changes meaning.
  const TAP_GUARD_MS = 500;
  const SWIPE_CLOSE_PX = 80;
  const NOTE_MS = 6000;

  let options = null;
  let state = null;
  let model = {visibility: 'hidden', tile: 'close', power: 'unknown', source: '', ours: '', input: 'unknown', active: false};
  let sending = false;
  let pushed = false;
  let shown = false;
  let shownAt = 0;
  let tileAt = 0;
  let noteTimer = 0;
  let showingHint = false;
  let confirming = null; // {shortcut, seen, at} while asking about standby

  const el = (id) => document.getElementById(id);
  const now = () => Date.now();

  // Safe translator: falls back to English when i18n.js is not loaded.
  function t(key, vars, fallback){
    const out = global.RelayTVI18n?.t?.(key, vars || undefined);
    return typeof out === 'string' && out && out !== key ? out : fallback;
  }

  function inputName(source){
    // 0000 is the TV itself (a tuner or built-in app), not an HDMI input.
    if (!source || source === '0000') return '';
    return /^[1-9a-f]000$/.test(source) ? 'HDMI ' + parseInt(source[0], 16) : source.split('').join('.');
  }

  function reportText(){
    if (model.visibility === 'connecting') return t('remote.tv_reconnecting', null, 'Reconnecting…');
    if (model.power === 'standby') return t('settings.cec_standby', null, 'Standby');
    const input = model.input === 'own' ? 'RelayTV' : inputName(model.source);
    const power = model.power === 'on' ? t('settings.cec_state_on', null, 'On') : '';
    return [power, input].filter(Boolean).join(' · ') || t('remote.tv_status_unknown', null, 'Status unknown');
  }

  function warningText(){
    const input = inputName(model.source);
    if (model.input === 'own') return t('remote.tv_off_own', null, 'This sends the TV to standby. Other connected devices may also turn off.');
    if (model.input === 'other' && input) return t('remote.tv_off_other', {input}, `${input} is selected. This will interrupt anyone using that input.`);
    return t('remote.tv_off_unknown', null, 'The current TV input is unknown. Someone else may be watching.');
  }

  const wakeLabel = () => t('remote.tv_on', null, 'TV on');
  const standbyLabel = () => t('remote.tv_off', null, 'TV off');
  // Everything a standby confirmation relies on. Any change voids the question.
  const evidence = (m, shortcut) => [
    m.visibility, m.active, m.power, m.input, m.source, m.ours, shortcut ? m.tile : '',
  ].join('|');

  function say(message, kind){
    const host = el(shown ? 'tvRemoteFeedback' : 'tvRemoteNote');
    host.textContent = message || '';
    host.classList.toggle('ok', kind === 'ok');
    host.classList.toggle('err', kind === 'err');
    if (shown) {
      showingHint = false;
      return;
    }
    clearTimeout(noteTimer);
    host.classList.toggle('hidden', !message);
    if (message) noteTimer = setTimeout(() => host.classList.add('hidden'), NOTE_MS);
  }

  const sayChanged = () => say(t('remote.tv_shortcut_unavailable', null, 'TV or playback changed. Check the current status and try again.'), 'err');

  function renderTile(){
    const close = el('closeBtn');
    const shortcut = el('tvPowerShortcut');
    const idle = model.visibility === 'ready' && !model.active;
    const action = idle && ['wake', 'standby'].includes(model.tile) ? model.tile : '';
    const wasFocused = [close, shortcut].includes(document.activeElement);
    if (action !== shortcut.dataset.power) {
      shortcut.dataset.power = action;
      tileAt = now();
    }
    if (action) el('tvPowerShortcutLabel').textContent = action === 'wake' ? wakeLabel() : standbyLabel();
    shortcut.setAttribute('aria-busy', String(sending));
    close.disabled = idle && model.tile === 'disabled';
    close.classList.toggle('hidden', !!action);
    shortcut.classList.toggle('hidden', !action);
    const visible = action ? shortcut : close;
    if (wasFocused && document.activeElement !== visible && !visible.disabled) visible.focus();
  }

  function renderDialog(){
    const ready = model.visibility === 'ready';
    el('tvRemoteTitle').textContent = confirming ? t('remote.tv_off_title', null, 'Turn off the TV?') : t('remote.tv_remote', null, 'TV remote');
    el('tvRemoteReport').textContent = reportText();
    if (confirming) el('tvRemoteWarning').textContent = warningText();
    if (shown && showingHint) {
      el('tvRemoteFeedback').textContent = t('remote.tv_hint', null, 'The TV may ignore some commands.');
    }
    el('tvRemoteMain').classList.toggle('hidden', !!confirming);
    el('tvRemoteConfirm').classList.toggle('hidden', !confirming);
    el('tvRemoteMain').setAttribute('aria-busy', String(sending));
    el('tvRemoteControls').disabled = !ready;
    el('tvRemoteDialog').querySelectorAll('[data-remote-action]').forEach((button) => {
      const {remoteAction: action, remoteInput: input} = button.dataset;
      if (action === 'refresh') button.disabled = !ready;
      if (action === 'wake') button.disabled = model.power === 'on';
      if (action === 'standby') button.disabled = model.power === 'standby';
      if (action !== 'select_input') return;
      const own = input === 'own';
      if (own) button.disabled = !model.ours;
      const current = own ? model.input === 'own' : !!model.source && model.source[0] === input[0];
      if (current) button.setAttribute('aria-current', 'true');
      else button.removeAttribute('aria-current');
    });
    // A report can disable the button that was just pressed.
    if (shown && document.activeElement?.matches?.(':disabled')) el('tvRemoteDismiss').focus();
  }

  function render(){
    const button = el('tvRemoteBtn');
    button.classList.toggle('hidden', model.visibility === 'hidden');
    button.disabled = model.visibility !== 'ready';
    el('tvRemoteHint').textContent = reportText();
    renderTile();
    renderDialog();
  }

  function onChange(next){
    model = next;
    if (confirming && evidence(next, confirming.shortcut) !== confirming.seen) voidConfirm();
    if (shown && next.visibility === 'hidden') hide();
    render();
  }

  function show(){
    if (shown) return;
    shown = true;
    shownAt = now();
    say('');
    el('tvRemoteDialog').showModal();
    pushed = options.pushLayer?.() === true;
  }

  // keepLayer: the history entry is already gone, or Settings takes it over.
  function hide({keepLayer = false} = {}){
    if (!shown) return;
    const dialog = el('tvRemoteDialog');
    shown = false;
    confirming = null;
    dialog.style.transform = '';
    if (dialog.open) dialog.close();
    if (pushed && !keepLayer) options.popLayer?.();
    pushed = false;
    render();
    // The tile that opened the dialog may be hidden by now.
    if (!document.activeElement || document.activeElement === document.body) el('tvRemoteBtn').focus();
  }

  function openPanel(){
    model = state.current();
    render();
    if (model.visibility !== 'ready') return;
    show();
    showingHint = true;
    render();
    el('tvRemoteDismiss').focus();
  }

  function askStandby(shortcut){
    confirming = {shortcut, seen: evidence(model, shortcut), at: now()};
    show();
    render();
    el('tvRemoteCancel').focus();
  }

  function leaveConfirm(){
    const {shortcut} = confirming;
    confirming = null;
    if (shortcut) hide();
    else {
      render();
      el('tvRemoteDismiss').focus();
    }
  }

  function voidConfirm(){
    leaveConfirm();
    sayChanged();
  }

  function confirmStandby(){
    if (!confirming || sending || now() - confirming.at < TAP_GUARD_MS) return;
    const {shortcut, seen} = confirming;
    // Reports also expire with time, so ask again instead of trusting the last draw.
    model = state.current();
    if (evidence(model, shortcut) !== seen) {
      voidConfirm();
      return;
    }
    leaveConfirm();
    run('standby', standbyLabel(), undefined, shortcut);
  }

  function pressShortcut(){
    const action = el('tvPowerShortcut').dataset.power;
    if (!action || sending || now() - tileAt < TAP_GUARD_MS) return;
    model = state.current();
    render();
    if (model.active || model.visibility !== 'ready' || model.tile !== action) sayChanged();
    else if (action === 'standby') askStandby(true);
    else run('wake', wakeLabel(), undefined, true);
  }

  function pressRemote(button){
    const {remoteAction: action, remoteInput: input} = button.dataset;
    if (sending) return;
    model = state.current();
    render();
    if (button.disabled || model.visibility !== 'ready') return;
    if (action === 'standby') {
      askStandby(false);
      return;
    }
    const address = action !== 'select_input' ? undefined : input === 'own' ? model.ours : input;
    const label = input === 'own' ? 'RelayTV' : button.getAttribute('aria-label') || button.textContent.trim();
    run(action, label, address, false);
  }

  async function run(action, label, address, shortcut){
    if (sending) return;
    sending = true;
    render();
    try {
      if (await options.send(action, label, address, {shortcut, feedback: say})) state.afterCommand(action);
    } catch (_e) {
      say(t('settings.cec_err_no_reply', null, 'No reply from RelayTV. The command may still have reached the TV.'), 'err');
    } finally {
      sending = false;
      render();
    }
  }

  function bindSwipe(dialog){
    const handle = el('tvRemoteHead');
    let startY = null;
    const end = (event) => {
      if (startY === null) return;
      const distance = event.type === 'pointerup' ? event.clientY - startY : 0;
      startY = null;
      dialog.style.transform = '';
      if (distance > SWIPE_CLOSE_PX) hide();
    };
    handle.addEventListener('pointerdown', (event) => {
      if (event.pointerType === 'mouse' || event.target.closest('button')) return;
      startY = event.clientY;
      handle.setPointerCapture?.(event.pointerId);
    });
    handle.addEventListener('pointermove', (event) => {
      if (startY !== null) dialog.style.transform = `translateY(${Math.max(0, event.clientY - startY)}px)`;
    });
    handle.addEventListener('pointerup', end);
    handle.addEventListener('pointercancel', end);
  }

  function init(opts){
    const dialog = el('tvRemoteDialog');
    if (state || !global.RelayTVRemoteState || typeof dialog?.showModal !== 'function') return;
    options = opts;
    state = global.RelayTVRemoteState.create(onChange);
    el('tvPowerShortcut').addEventListener('click', pressShortcut);
    el('tvRemoteBtn').addEventListener('click', openPanel);
    el('tvRemoteDismiss').addEventListener('click', () => hide());
    el('tvRemoteCancel').addEventListener('click', leaveConfirm);
    el('tvRemoteStandbyYes').addEventListener('click', confirmStandby);
    el('tvRemoteSettings').addEventListener('click', () => {
      const reuseLayer = pushed;
      hide({keepLayer: true});
      options.openSettings(reuseLayer);
    });
    dialog.querySelectorAll('[data-remote-action]').forEach((button) => {
      button.addEventListener('click', () => pressRemote(button));
    });
    dialog.addEventListener('click', (event) => {
      if (event.target === dialog && now() - shownAt >= TAP_GUARD_MS) hide();
    });
    // Covers Esc and any close the browser forces.
    dialog.addEventListener('close', () => { if (!dialog.open) hide(); });
    bindSwipe(dialog);
    global.RelayTVI18n?.onChange?.(() => onChange(state.current()));
    model = state.current();
    render();
  }

  global.RelayTVRemote = {
    init,
    playback: (st) => state?.playback(st),
    refresh: () => state?.refresh(),
    // Browser Back already removed the history entry.
    back(){
      if (!shown) return false;
      hide({keepLayer: true});
      return true;
    },
  };
})(window);
