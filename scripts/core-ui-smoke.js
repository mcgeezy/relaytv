#!/usr/bin/env node
'use strict';

// Browser smoke for the core /ui remote: Now Playing, transport, volume, DVR,
// track pickers, queue, Add Link, share target, History, Notify, Settings and
// the API-token challenge.
//
// Runs against the hermetic server from scripts/run-ui-smoke-suite.sh (no mpv,
// so playback state and transport POSTs are intercepted with page.route while
// queue/history/settings/overlay use the real backend). Do not point this at a
// live device: it clears the queue and history.

const { option, check, trapErrors, api, postJson, main } = require('./lib/ui-smoke-harness');

const BASE = option('base', 'http://127.0.0.1:8787').replace(/\/$/, '');
const VIEWPORTS = [
  { name: 'desktop', viewport: { width: 1280, height: 900 }, colorScheme: 'dark' },
  { name: 'phone', viewport: { width: 390, height: 844 }, colorScheme: 'light' },
];

const STREAMS = {
  audio: {
    current_audio_language: 'eng', current_audio_stream_index: 1,
    options: [
      { index: 1, language: 'eng', display: 'English 5.1', is_current: true, is_default: true },
      { index: 2, language: 'spa', display: 'Spanish stereo', is_current: false },
    ],
  },
  subtitle: {
    current_subtitle_off: true, current_subtitle_stream_index: -1,
    options: [
      { index: -1, is_off: true, display: 'Off', is_current: true },
      { index: 3, language: 'eng', display: 'English SDH', is_current: false },
    ],
  },
};

const VOD = {
  state: 'playing', playing: true, paused: false, has_now_playing: true,
  now_playing: {
    title: 'Smoke Movie', provider: 'jellyfin', jellyfin_item_id: 'abc',
    url: 'http://jf.local/Videos/abc/stream', duration_sec: 600,
    audio_streams: [{ index: 1 }, { index: 2 }], subtitle_streams: [{ index: 3 }],
  },
  position: 30, duration: 600, volume: 80, mute: false, queue: [], queue_length: 0,
};

async function resetServer() {
  // The runner closes the session once so the server does not try to start
  // mpv (absent here) for every queued item; keep it closed between steps.
  await postJson(BASE, '/close');
  await postJson(BASE, '/clear');
  await postJson(BASE, '/history/clear');
}

async function openPage(browser, vp, { realtime = false } = {}) {
  const context = await browser.newContext({ viewport: vp.viewport, colorScheme: vp.colorScheme });
  const page = await context.newPage();
  // Settings polls Seerr's user list, which answers 503 on a server where
  // Seerr is not configured. That is the backend's "not configured" signal.
  const trap = trapErrors(page, { ignore: ['/integrations/seerr/users'] });
  const mock = { state: null, actions: [], tokenRequired: false, tokens: [] };

  // Overlay playback state onto the real (idle) server response so the page
  // renders a deterministic player without mpv.
  const overlayState = async (route) => {
    try {
      const real = await route.fetch();
      const body = await real.json();
      await route.fulfill({ json: mock.state ? { ...body, ...mock.state } : body });
    } catch (_e) {
      // The page can navigate or close while a poll is in flight.
    }
  };
  if (!realtime) {
    // Server pushes would replace the mocked state with the real idle one, so
    // the playback-mock steps run on polling only. `realtimeSync` below keeps
    // the real SSE/WebSocket path covered.
    await page.route('**/realtime/capabilities', (route) => route.fulfill({
      json: { protocol_version: 0, websocket: { enabled: false }, sse: { enabled: true, ui: '/ui/events' } },
    }));
    await page.route('**/ui/events*', (route) => route.fulfill({
      status: 200, contentType: 'text/event-stream', body: ': smoke keepalive\n\n',
    }));
  }
  // Keep the run hermetic: the About modal's sponsor badge is remote.
  await page.route(/^https?:\/\/(?!127\.0\.0\.1|localhost)/, (route) => route.fulfill({ status: 204, body: '' }));
  await page.route('**/playback/state', overlayState);
  await page.route('**/status', overlayState);
  const control = ['/playback/toggle', '/next', '/seek', '/volume', '/mute', '/close', '/playback/live'];
  for (const path of control) {
    await page.route(`**${path}`, (route) => {
      const request = route.request();
      if (request.method() !== 'POST') return route.fallback();
      let body = null;
      try { body = request.postDataJSON(); } catch (_e) { /* empty body */ }
      mock.actions.push({ path, body });
      return route.fulfill({ json: { ok: true } });
    });
  }
  await page.route('**/jellyfin/audio/options*', (route) => route.fulfill({ json: STREAMS.audio }));
  await page.route('**/jellyfin/subtitle/options*', (route) => route.fulfill({ json: STREAMS.subtitle }));
  await page.route('**/jellyfin/audio/select', (route) => {
    mock.actions.push({ path: '/jellyfin/audio/select', body: route.request().postDataJSON() });
    return route.fulfill({ json: { ok: true, current_audio_language: 'spa' } });
  });
  await page.route('**/jellyfin/subtitle/select', (route) => {
    mock.actions.push({ path: '/jellyfin/subtitle/select', body: route.request().postDataJSON() });
    return route.fulfill({ json: { ok: true, current_subtitle_language: 'eng' } });
  });
  return { context, page, trap, mock };
}

async function applyState(page, mock, state) {
  mock.state = state;
  await page.evaluate(() => { __lastStatusFullFetchTs = 0; return refresh(); });
}

async function lastAction(page, mock, path, since) {
  const deadline = Date.now() + 5000;
  let hit = mock.actions.slice(since).find((a) => a.path === path);
  while (!hit && Date.now() < deadline) {
    await page.waitForTimeout(25);
    hit = mock.actions.slice(since).find((a) => a.path === path);
  }
  check(hit, `expected a POST ${path}; saw ${JSON.stringify(mock.actions.slice(since))}`);
  return hit;
}

async function remoteAndNowPlaying(ctx, label) {
  const { page, mock } = ctx;
  await page.goto(`${BASE}/ui`, { waitUntil: 'domcontentloaded' });
  await page.locator('#nowTopCard').waitFor();
  await page.waitForFunction(() => typeof refresh === 'function' && typeof renderStatus === 'function');

  await applyState(page, mock, VOD);
  await page.waitForFunction(() => document.querySelector('#now')?.textContent.includes('Smoke Movie'));
  check(/0?0:30/.test(await page.locator('#pos').textContent()), `${label}: position not rendered`);
  check(/10:00/.test(await page.locator('#dur').textContent()), `${label}: duration not rendered`);

  let mark = mock.actions.length;
  await page.locator('#playPauseBtn').click();
  await lastAction(page, mock, '/playback/toggle', mark);
  mark = mock.actions.length;
  await page.locator('button[aria-label="Play next"]').click();
  await lastAction(page, mock, '/next', mark);
  mark = mock.actions.length;
  await page.locator('button[aria-label="Back 10 seconds"]').click();
  check((await lastAction(page, mock, '/seek', mark)).body.sec === -10, `${label}: back seek is not -10`);
  mark = mock.actions.length;
  await page.locator('button[aria-label="Forward 30 seconds"]').click();
  check((await lastAction(page, mock, '/seek', mark)).body.sec === 30, `${label}: forward seek is not +30`);
  mark = mock.actions.length;
  await page.locator('#muteBtn').click();
  await lastAction(page, mock, '/mute', mark);

  // Volume slider: label tracks input immediately, POST commits on change.
  mark = mock.actions.length;
  await page.locator('#remoteVolSlider').evaluate((el) => {
    el.value = '120';
    el.dispatchEvent(new Event('input', { bubbles: true }));
  });
  check((await page.locator('#remoteVolValue').textContent()).trim() === '120%', `${label}: volume label did not follow the slider`);
  await page.locator('#remoteVolSlider').evaluate((el) => el.dispatchEvent(new Event('change', { bubbles: true })));
  check((await lastAction(page, mock, '/volume', mark)).body.set === 120, `${label}: volume POST did not carry set=120`);

  mark = mock.actions.length;
  await page.locator('#closeBtn').click();
  await lastAction(page, mock, '/close', mark);

  // Paused state tag.
  await applyState(page, mock, { ...VOD, playing: false, paused: true, state: 'paused' });
  await page.waitForFunction(() => /paused/i.test(document.querySelector('#nowStateTag')?.textContent || '')
    && !document.querySelector('#nowStateTag').classList.contains('hidden'));

  // DVR: behind-live tag offers a return-to-live action.
  const live = {
    ...VOD, paused: false, playing: true, state: 'playing',
    now_playing: { title: 'Smoke Live', provider: 'iptv', is_live: true, url: 'http://x/live.m3u8' },
    duration: null, position: 900,
    dvr: { seekable: true, is_at_live: false, delay_sec: 42, live_edge: 1000, buffer_start: 100 },
  };
  await applyState(page, mock, live);
  await page.waitForFunction(() => /DVR\s*-\s*0?0:42/.test(document.querySelector('#nowStateTag')?.textContent || ''));
  mark = mock.actions.length;
  await page.locator('#nowStateTag').click();
  await lastAction(page, mock, '/playback/live', mark);
  await applyState(page, mock, { ...live, dvr: { ...live.dvr, is_at_live: true, delay_sec: 0 } });
  await page.waitForFunction(() => /^live$/i.test((document.querySelector('#nowStateTag')?.textContent || '').trim()));
  check(!/DVR/.test(await page.locator('#nowStateTag').textContent()), `${label}: DVR tag stuck after returning to live`);

  // Audio / subtitle pickers (Jellyfin items only).
  await applyState(page, mock, VOD);
  await page.locator('#nowLangBtn:not(.hidden)').click();
  await page.locator('#langBackdrop:not(.hidden)').waitFor();
  // The status message is cleared again when the option list re-renders, so
  // assert on the request that was sent instead.
  await Promise.all([
    page.waitForResponse((r) => r.url().endsWith('/jellyfin/audio/select')),
    page.locator('#langList .langOpt:not([disabled])').first().click(),
  ]);
  check(mock.actions.some((a) => a.path === '/jellyfin/audio/select' && a.body.index === 2), `${label}: audio select did not POST index 2`);
  await page.keyboard.press('Escape');
  await page.locator('#langBackdrop.hidden').waitFor({ state: 'attached' });

  await page.locator('#nowSubLangBtn:not(.hidden)').click();
  await page.locator('#subLangBackdrop:not(.hidden)').waitFor();
  await Promise.all([
    page.waitForResponse((r) => r.url().endsWith('/jellyfin/subtitle/select')),
    page.locator('#subLangList .langOpt:not([disabled])').first().click(),
  ]);
  check(mock.actions.some((a) => a.path === '/jellyfin/subtitle/select' && a.body.index === 3), `${label}: subtitle select did not POST index 3`);
  await page.locator('#subLangCloseBtn').click();
  await page.locator('#subLangBackdrop.hidden').waitFor({ state: 'attached' });

  // Switch from this video's track picker to the corresponding library default.
  const enabledSettings = async route => {
    const response = await route.fetch();
    await route.fulfill({response, json:{...await response.json(), jellyfin_enabled:true, audio_lang:'en', sub_lang:'off'}});
  };
  await page.route('**/settings', enabledSettings);
  for (const [button, link, target, inherited] of [
    ['nowLangBtn', 'langDefaultsBtn', 'setJfAudioLangPreset', 'English'],
    ['nowSubLangBtn', 'subLangDefaultsBtn', 'setJfSubLangPreset', 'Always off'],
  ]) {
    const depth = await page.evaluate(() => __uiNavDepth);
    await page.click('#' + button);
    await page.click('#' + link);
    await page.waitForFunction(id => document.activeElement?.id === id, target, {timeout:5000});
    check((await page.locator('#' + target + ' option').first().textContent()).includes(inherited), label + ' missing inherited value');
    await page.click('#settingsCloseBtn');
    await page.locator('#settingsBackdrop.hidden').waitFor({state:'attached'});
    check(await page.evaluate(() => __uiNavDepth) === depth, label + ' picker left an extra history entry');
  }
  await page.unroute('**/settings', enabledSettings);
  await applyState(page, mock, null);
}

async function realtimeSync(ctx, label) {
  const { page } = ctx;
  await page.goto(`${BASE}/ui`, { waitUntil: 'domcontentloaded' });
  await page.locator('#queue').waitFor();
  check(await page.locator('#queue .qTile').count() === 0, `${label}: queue should start empty`);
  // Added from outside the page: the open /ui must pick it up without reload.
  const queued = await postJson(BASE, '/enqueue', { url: 'https://example.com/realtime-one' });
  check(queued.ok, `${label}: /enqueue failed (${queued.status})`);
  await page.waitForFunction(() => document.querySelectorAll('#queue .qTile').length === 1, null, { timeout: 15000 });
  await postJson(BASE, '/clear');
  await page.waitForFunction(() => document.querySelectorAll('#queue .qTile').length === 0, null, { timeout: 15000 });
}

async function serverQueueLength() {
  return (await api(BASE, '/queue')).json.queue_length;
}

async function openFirstTileMenu(page) {
  // Pointer layouts only reveal the tile actions on hover/focus.
  const tile = page.locator('#queue .qTile').first();
  await tile.hover();
  await tile.locator('.qMenuBtn').click();
}

async function addLink(page, url, expectedTiles) {
  await page.locator('#addUrlBtn').click();
  await page.locator('#addBackdrop:not(.hidden)').waitFor();
  await page.locator('#addUrlInput').fill(url);
  await page.locator('#addQueueBtn').click();
  // The queue list is not re-rendered while the modal holds the interaction
  // lock, so close it before asserting the tile count.
  if (await page.locator('#addBackdrop:not(.hidden)').count()) await page.keyboard.press('Escape');
  await page.locator('#addBackdrop.hidden').waitFor({ state: 'attached' });
  await page.waitForFunction((n) => document.querySelectorAll('#queue .qTile').length === n, expectedTiles, { timeout: 15000 });
}

async function queueAndAddLink(ctx, label) {
  const { page } = ctx;
  await page.goto(`${BASE}/ui`, { waitUntil: 'domcontentloaded' });
  await addLink(page, 'https://example.com/smoke-one', 1);
  await addLink(page, 'rtsp://cam.local:8554/front', 2);
  check(((await page.locator('#queueCount').textContent()) || '').trim() === '2', `${label}: queue count is not 2`);

  // ⋯ menu → Remove → Undo restores, no server delete.
  await openFirstTileMenu(page);
  const menu = page.locator('.qPopMenu');
  await menu.waitFor();
  check(await menu.locator('button').count() >= 3, `${label}: item actions menu is missing entries`);
  await menu.locator('button.danger, button:has-text("Remove")').first().click();
  await page.locator('.qToast .qToastAction').click();
  await page.waitForFunction(() => !document.querySelector('.qPendingRemove'));
  { const ql = await serverQueueLength(); check(ql === 2, `${label}: Undo still removed the item server-side (len ${ql})`); }

  // Remove for real: the delete lands once the undo window closes.
  await openFirstTileMenu(page);
  await page.locator('.qPopMenu button.danger, .qPopMenu button:has-text("Remove")').first().click();
  await page.waitForFunction(async () => (await fetch('/queue').then((r) => r.json())).queue_length === 1, null, { polling: 250, timeout: 15000 });

  // Clear Queue.
  await page.locator('#queueClearBtn:not(.hidden)').click();
  await page.waitForFunction(async () => (await fetch('/queue').then((r) => r.json())).queue_length === 0, null, { polling: 250, timeout: 10000 });
  await page.waitForFunction(() => document.querySelectorAll('#queue .qTile').length === 0);

  // Share target prefill (rtsp) lands in the Add Link modal without playing.
  await page.goto(`${BASE}/share?url=${encodeURIComponent('rtsp://cam.local:8554/front')}`, { waitUntil: 'domcontentloaded' });
  await page.waitForURL(/\/ui/);
  await page.locator('#addBackdrop:not(.hidden)').waitFor();
  check((await page.locator('#addUrlInput').inputValue()) === 'rtsp://cam.local:8554/front', `${label}: share prefill lost the rtsp URL`);
  check((await api(BASE, '/queue')).json.queue_length === 0, `${label}: share target enqueued instead of prefilling`);
  await page.keyboard.press('Escape');
}

async function historyAndNotify(ctx, label) {
  const { page } = ctx;
  await postJson(BASE, '/history/clear');
  await page.goto(`${BASE}/ui`, { waitUntil: 'domcontentloaded' });

  // History is only written by real playback (no mpv here), so serve one
  // entry and record the requeue/clear calls instead of mutating state.
  const calls = [];
  await page.route('**/history', (route) => {
    if (route.request().method() !== 'GET') return route.fallback();
    return route.fulfill({ json: { history: [{ title: 'Smoke History Item', url: 'https://example.com/hist', provider: 'other', available: true }], history_length: 1, limit: 200 } });
  });
  for (const path of ['/history/requeue', '/history/clear']) {
    await page.route(`**${path}`, (route) => {
      calls.push({ path, body: route.request().postData() });
      return route.fulfill({ json: { ok: true } });
    });
  }
  await page.locator('#hdrMenuBtn').click();
  await page.locator('#histBtn').click();
  await page.locator('#histBackdrop:not(.hidden)').waitFor();
  await page.locator('#histList .histItem').first().waitFor();
  check((await page.locator('#histList').textContent()).includes('Smoke History Item'), `${label}: history entry not rendered`);
  await page.locator('#histList .histQueueBtn').first().click();
  const deadline = Date.now() + 5000;
  while (!calls.some((c) => c.path === '/history/requeue') && Date.now() < deadline) await page.waitForTimeout(50);
  const requeue = calls.find((c) => c.path === '/history/requeue');
  check(requeue && JSON.parse(requeue.body).index === 0, `${label}: requeue did not POST index 0`);
  // Clear is a two-tap confirm.
  await page.locator('#histClearBtn').click();
  check(!calls.some((c) => c.path === '/history/clear'), `${label}: Clear skipped its confirmation`);
  await page.locator('#histClearBtn').click();
  const deadline2 = Date.now() + 5000;
  while (!calls.some((c) => c.path === '/history/clear') && Date.now() < deadline2) await page.waitForTimeout(50);
  check(calls.some((c) => c.path === '/history/clear'), `${label}: confirmed Clear did not POST /history/clear`);
  await page.locator('#histCloseBtn').click();
  await page.locator('#histBackdrop.hidden').waitFor({ state: 'attached' });

  // Notification toast through the real /overlay path.
  await page.locator('#notifyOpenBtn').click();
  await page.locator('#notifyBackdrop:not(.hidden)').waitFor();
  await page.locator('#notifyTitleInput').fill('Smoke title');
  const body = page.locator('#notifySection textarea, #notifySection input[type="text"]').nth(1);
  if (await body.count()) await body.fill('Smoke body');
  const sent = page.waitForResponse((r) => /\/(overlay|notify)$/.test(new URL(r.url()).pathname) && r.request().method() === 'POST');
  await page.locator('#notifySendBtn').click();
  const response = await sent;
  check(response.ok(), `${label}: notify POST failed with ${response.status()}`);
  await page.keyboard.press('Escape');
}

async function settingsAndLocale(ctx, label) {
  const { page } = ctx;
  await page.goto(`${BASE}/ui`, { waitUntil: 'domcontentloaded' });
  await page.locator('#hdrMenuBtn').click();
  await page.locator('#settingsBtn').click();
  await page.locator('#settingsBackdrop:not(.hidden)').waitFor();
  const phone = page.viewportSize().width <= 760;
  const category = async id => {
    if (phone && await page.locator('#settingsBackBtn').isVisible()) await page.click('#settingsBackBtn');
    await page.click('#settingsTab' + id);
  };
  check(await page.locator('.settingsTabBtn').count() === 6, label + ' missing category');
  await category('Remote');
  await page.locator('#setUiLocale').selectOption('es');
  await page.waitForFunction(() => document.documentElement.lang.startsWith('es') || /Idioma|idioma/.test(document.querySelector('label[for="setUiLocale"]')?.textContent || ''));
  const spanish = await page.locator('label[for="setUiLocale"]').textContent();
  check(!/Remote language/.test(spanish), `${label}: UI copy did not switch to Spanish without reload (${spanish})`);
  await page.locator('#setUiLocale').selectOption('en');
  await page.waitForFunction(() => /Remote language/.test(document.querySelector('label[for="setUiLocale"]')?.textContent || ''));

  await category('Device');
  const device = page.locator('#setDeviceName');
  const name = await device.inputValue();
  await device.fill('Draft room');
  await page.click('#setOpenPeersBtn');
  await page.locator('#peersBackdrop.managePeers').waitFor();
  await page.click('#peersCloseBtn');
  await device.waitFor();
  check(await device.inputValue() === 'Draft room', label + ' room draft lost');
  await category('Sources');
  await page.click('#setIptvGroup > summary');
  await page.click('#setIptvManageSourcesBtn');
  await page.locator('#iptvSourcesPanel').waitFor();
  await page.goBack();
  await page.locator('#setIptvManageSourcesBtn').waitFor();
  check(await device.inputValue() === 'Draft room', label + ' IPTV draft lost');
  check(await page.locator('#settingsFooter').isVisible(), label + ' dirty state lost');
  await category('Device');
  await device.fill(name);
  await page.locator('#settingsFooter').waitFor({state:'hidden'});

  await category('Media');
  check(await page.locator('#setPlexGroup > summary').evaluate(el => el.getBoundingClientRect().bottom < innerHeight), label + ' Jellyfin obscures other services');
  await page.click('#setJfGroup > summary');
  await page.click('label[for="setJfEnabled"]');
  if (phone) await page.click('#settingsFindBtn');
  await page.fill('#settingsSearchInput', 'subtitle');
  const hit = page.locator('.settingsResult').filter({hasText:'Preferred subtitle language'});
  await hit.click();
  check(await page.evaluate(() => document.activeElement.id === 'setJfSubLangPreset'), label + ' wrong search destination');
  check(await page.locator('#settingsTabPanel').evaluate(el => { el.scrollTop = el.scrollHeight; return el.scrollTop > 0; }), label + ' missing scroll fixture');
  await category('Tv');
  check(await page.locator('#settingsTabPanel').evaluate(el => el.scrollTop === 0), label + ' leaked scroll position');
  await page.click('#settingsCloseBtn');
  await page.click('#settingsKeepBtn');
  await page.click('#settingsCloseBtn');
  await page.click('#settingsCancelBtn');
  await page.locator('#settingsBackdrop.hidden').waitFor({state:'attached'});
  await page.click('#hdrMenuBtn');
  await page.click('#settingsBtn');
  await page.locator('#settingsTabPanel:not([inert])').waitFor({state:'attached'});
  await page.fill('#settingsSearchInput', 'clock');
  await page.locator('.settingsResult').filter({hasText:'clock format'}).click();
  await page.waitForFunction(() => document.activeElement.id === 'setClockFormat');
  await page.locator('#setClockFormat').selectOption('24h');
  const saved = page.waitForResponse((r) => new URL(r.url()).pathname === '/settings' && r.request().method() === 'POST');
  await page.locator('#settingsSaveBtn').click();
  check((await saved).ok(), `${label}: settings save failed`);
  check((await api(BASE, '/settings')).json.clock_format === '24h', `${label}: /settings did not persist 24h`);
  // Closing the modal pops a history entry; let that settle before navigating.
  await page.locator('#settingsBackdrop.hidden').waitFor({ state: 'attached' });
  await page.waitForLoadState('networkidle').catch(() => {});
  await page.goto(`${BASE}/ui`, { waitUntil: 'domcontentloaded' });
  await page.locator('#hdrMenuBtn').click();
  await page.locator('#settingsBtn').click();
  await page.locator('#settingsBackdrop:not(.hidden)').waitFor();
  await page.locator('#settingsTabTv').click();
  await page.waitForFunction(() => document.querySelector('#setClockFormat')?.value === '24h', null, { timeout: 10000 })
    .catch(() => { throw new Error(`${label}: clock format did not survive reload`); });
  await page.locator('#setClockFormat').selectOption('auto');
  const restored = page.waitForResponse((r) => new URL(r.url()).pathname === '/settings' && r.request().method() === 'POST');
  await page.locator('#settingsSaveBtn').click();
  check((await restored).ok(), `${label}: restoring clock format failed`);
  check((await api(BASE, '/settings')).json.clock_format === 'auto', `${label}: clock format not restored`);
}

async function cecSettings({ page }, label) {
  // Simulate a registered controller without opening a real host adapter.
  const commands = [];
  await page.route('**/tv/command', route => {
    const body = route.request().postDataJSON();
    commands.push(body);
    return route.fulfill({ json: { ok: true, action: body.action } });
  });
  await page.route('**/tv/traffic', route => route.fulfill({ json: {
    frames: [{ts: 1700000000, direction: 'rx', frame: '01:90:00'}],
  }}));
  await page.route('**/tv/status', route => route.fulfill({ json: {
    cec_controller: {
      running: true,
      availability: { available: true, devices: ['/dev/cec0'] },
      logical_addr: '1', phys_addr: '1000', last_wake_tx: '10:04',
    },
    tv_power_state: 'on', tv_power_age_sec: 3,
  }}));
  await page.route('**/settings', async route => {
    if (route.request().method() !== 'GET') return route.continue();
    const response = await route.fetch();
    await route.fulfill({ json: { ...await response.json(), cec_enabled: '1' } });
  });
  await page.goto(BASE + '/ui', { waitUntil: 'domcontentloaded' });
  await page.click('#hdrMenuBtn');
  await page.click('#settingsBtn');
  await page.click('#settingsTabTv');
  await page.click('#setTvControlGroup > summary');
  const mode = page.locator('#setTvTakeoverMode');
  await page.locator('#setTvTakeoverMode:enabled').waitFor();
  check(await mode.inputValue() === 'wake_and_switch', label + ' wrong default action');
  page.once('dialog', dialog => dialog.dismiss());
  await page.click('[data-tv-command="standby"]');
  const sent = page.waitForResponse(r => new URL(r.url()).pathname === '/tv/command');
  await page.click('[data-tv-input="2000"]');
  await sent;
  check(commands.length === 1 && commands[0].action === 'select_input' &&
    commands[0].physical_address === '2000', label + ' wrong TV action');
  check(!await page.locator('#settingsFooter').isVisible(), label + ' command changed settings');
  await page.click('label[for="setTvTakeoverEnabled"]');
  check(await mode.isDisabled(), label + ' master switch did not disable action');
  await page.click('label[for="setTvTakeoverEnabled"]');
  await page.click('#setCecDetails > summary');
  const details = await page.locator('#setCecDiag').innerText();
  for (const value of ['/dev/cec0', '1 / 1000', 'on · 3 s', '10:04']) {
    check(details.includes(value), label + ' missing diagnostic ' + value);
  }
  await page.click('#setCecTraffic > summary');
  await page.locator('#setCecTrafficLog').filter({hasText:'01:90:00'}).waitFor({timeout:5000});
  await page.click('#setCecTraffic > summary');
  await page.selectOption('#setTvPollInterval', '10');
  await page.selectOption('#setTvIdleStandby', '15');
  await page.click('label[for="setTvRemoteEnabled"]');
  await page.selectOption('#setTvRemoteStop', 'none');
  await mode.selectOption('switch_only');
  const saved = page.waitForResponse(r => new URL(r.url()).pathname === '/settings' && r.request().method() === 'POST');
  await page.click('#settingsSaveBtn');
  const response = await saved;
  check(response.ok() && !('cec_enabled' in response.request().postDataJSON()), label + ' changed CEC enablement');
  const tv = (await api(BASE, '/settings')).json;
  check(tv.tv_takeover_mode === 'switch_only' && tv.tv_poll_interval_sec === 10 &&
    tv.tv_idle_standby_min === 15 && tv.tv_remote_enabled === '1' &&
    tv.tv_remote_mapping.stop === 'none', label + ' TV settings not saved');
  await postJson(BASE, '/settings', { tv_takeover_mode: 'wake_and_switch',
    tv_poll_interval_sec: 0, tv_idle_standby_min: 0, tv_remote_enabled: '0', tv_remote_mapping: {} });
}

async function tvRemote({page, mock}, label) {
  // Exercise the real remote, auth modal and history stack without touching HDMI.
  const commands = [];
  const tv = {
    cec_monitor_enabled: true,
    cec_controller: {running: true, logical_addr: '1', phys_addr: '1000', availability: {available: true}},
    tv_power_state: 'on', tv_power_fresh: true, tv_power_age_sec: 1,
    active_source_phys_addr: '1000', active_source_fresh: true, active_source_age_sec: 1,
  };
  const idle = {state: 'idle', playing: false, paused: false, playback_runtime_state: 'idle',
    has_now_playing: false, now_playing: null, queue: [], queue_length: 0};
  mock.state = idle;
  await page.route('**/tv/status', route => route.fulfill({json: tv}));
  await page.route('**/tv/command', route => {
    if (route.request().headers().authorization !== 'Bearer remote-test') {
      return route.fulfill({status: 401, headers: {'WWW-Authenticate': 'Bearer'}, json: {}});
    }
    const body = route.request().postDataJSON();
    commands.push(body);
    return route.fulfill({json: {ok: true, action: body.action}});
  });
  await page.goto(BASE + '/ui', {waitUntil: 'domcontentloaded'});
  const power = page.locator('#tvPowerShortcut[data-power="standby"]');
  const remote = page.locator('#tvRemoteBtn');
  const dialog = page.locator('#tvRemoteDialog');
  const waitForGuard = () => page.waitForTimeout(700); // Prevent a second tap on Close from powering off the TV.
  await power.waitFor({timeout: 7000});
  const muteBox = await page.locator('#muteBtn').boundingBox();
  const powerBox = await power.boundingBox();
  check(Math.abs(muteBox.y - powerBox.y) < 2, label + ' TV power is not beside Mute');
  await waitForGuard();
  await power.click();
  await page.click('#tvRemoteCancel');
  await dialog.waitFor({state: 'hidden'});
  check(!commands.length && !mock.actions.length, label + ' cancelling standby issued an action');
  await remote.click();
  await page.locator('[data-remote-input="1000"][aria-current="true"]').waitFor({timeout: 3000});
  await page.click('[data-remote-action="standby"]');
  await waitForGuard();
  await page.click('#tvRemoteStandbyYes');
  const token = page.locator('#relaytvApiTokenModalInput');
  await token.waitFor({timeout: 4000});
  check(await token.evaluate(el => el === document.activeElement), label + ' remote blocked token prompt');
  await applyState(page, mock, VOD);
  await token.fill('remote-test');
  await page.click('#relaytvApiTokenSubmitBtn');
  await page.locator('#tvRemoteFeedback.err').waitFor({timeout: 4000});
  check(!commands.length, label + ' authentication replayed standby');
  await applyState(page, mock, idle);
  await page.click('[data-remote-action="volume_up"]');
  await page.locator('#tvRemoteFeedback.ok').waitFor({timeout: 4000});
  check(commands.length === 1 && commands[0].action === 'volume_up' && !mock.actions.length,
    label + ' TV volume must leave player volume alone');
  await page.goBack();
  await dialog.waitFor({state: 'hidden', timeout: 3000});
  await power.waitFor();
  await waitForGuard();
  await power.click();
  await waitForGuard();
  await page.click('#tvRemoteStandbyYes');
  await page.locator('#tvRemoteNote.ok').waitFor({timeout: 3000});
  check(commands.length === 2 && commands[1].action === 'standby' && commands[1].shortcut === true,
    label + ' missing guarded standby');
  await applyState(page, mock, {...VOD, state: 'paused', paused: true, playback_runtime_state: 'paused'});
  await page.locator('#closeBtn:enabled').click({timeout: 5000});
  await lastAction(page, mock, '/close', 0);
  check(commands.length === 2, label + ' Close changed the TV');
  await remote.click();
  await page.click('#tvRemoteSettings');
  await page.locator('#setTvControlGroup[open] #setCecEnabled').waitFor({timeout: 5000});
  check(!await dialog.isVisible(), label + ' remote still open behind settings');
  if (page.viewportSize().width < 500) {
    await page.setViewportSize({width:320, height:690});
    await page.goto(BASE + '/ui?lang=de', {waitUntil:'domcontentloaded'});
    await remote.waitFor();
    check(await page.evaluate(() => {
      const hint = document.getElementById('tvRemoteHint');
      return document.documentElement.scrollWidth <= innerWidth && hint.scrollWidth <= hint.clientWidth;
    }), label + ' small-screen TV status clipped');
  }
}

async function tokenChallenge(ctx, label) {
  const { context, page } = ctx;
  // A token-protected server is simulated: control POSTs answer 401 + Bearer
  // challenge until the request carries the right Authorization header.
  const seen = [];
  await page.route('**/clear', (route) => {
    const header = route.request().headers().authorization || '';
    seen.push(header);
    if (header === 'Bearer smoke-token') return route.fulfill({ json: { ok: true } });
    return route.fulfill({ status: 401, headers: { 'WWW-Authenticate': 'Bearer' }, json: { detail: 'unauthorized' } });
  });
  await page.goto(`${BASE}/ui`, { waitUntil: 'domcontentloaded' });
  const pendingFetch = page.evaluate(async () => (await fetch('/clear', { method: 'POST' })).status);
  const modal = page.locator('#relaytvApiTokenModal');
  await modal.waitFor({ timeout: 10000 });
  await page.locator('#relaytvApiTokenModalInput').fill('smoke-token');
  await page.locator('#relaytvApiTokenSubmitBtn').click();
  await modal.waitFor({ state: 'detached', timeout: 10000 });
  const status = await pendingFetch;
  check(status === 200, `${label}: retry with the entered token did not succeed (${status})`);
  check(seen.includes('Bearer smoke-token'), `${label}: retry did not send the bearer token`);
  const stored = await page.evaluate(() => localStorage.getItem('relaytv_api_token'));
  check(stored === 'smoke-token', `${label}: token was not stored`);
  await page.evaluate(() => localStorage.removeItem('relaytv_api_token'));
  await context.clearCookies();
}

async function runViewport(browser, vp) {
  const steps = [remoteAndNowPlaying, realtimeSync, queueAndAddLink, historyAndNotify, settingsAndLocale, cecSettings, tvRemote, tokenChallenge];
  const done = [];
  for (const step of steps) {
    await resetServer();
    const ctx = await openPage(browser, vp, { realtime: step !== remoteAndNowPlaying && step !== tvRemote });
    const label = `${vp.name}/${step.name}`;
    try {
      await step(ctx, label);
      ctx.trap.assertClean(label);
      done.push(step.name);
    } finally {
      await ctx.context.close();
    }
  }
  return { viewport: vp.name, steps: done };
}

main('core-ui-smoke', async (browser) => {
  const results = [];
  for (const vp of VIEWPORTS) results.push(await runViewport(browser, vp));
  await resetServer();
  return results;
});
