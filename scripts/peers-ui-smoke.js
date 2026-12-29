#!/usr/bin/env node
'use strict';

// Browser smoke for the send-to-device sheet.
//
// Needs two RelayTV servers: --base is the sender whose /ui is driven, --peer
// is the receiving device that gets added and sent to. Run against a remote
// browser service (default) or a local chromium with --local=1.

const { chromium } = require('playwright');

// Endpoints that answer 4xx/5xx on a device without the matching integration
// or without cached artwork. Unrelated to the send-to-device sheet.
const IGNORED_ERROR_PATHS = ['/jellyfin/', '/integrations/', '/thumbs/', '/idle/weather'];

// Seeded on the sender and tracked by URL on the receiver, which is the only
// handle that survives the receiver playing an item out.
const SEED_URLS = ['https://example.com/smoke-one', 'https://example.com/smoke-two'];

function option(name, fallback) {
  const prefix = `--${name}=`;
  const value = process.argv.find((item) => item.startsWith(prefix));
  return value ? value.slice(prefix.length) : fallback;
}

function check(condition, message) {
  if (!condition) throw new Error(message);
}

async function browserFor(wsEndpoint) {
  if (option('local', '0') === '1') return chromium.launch({ headless: true });
  return chromium.connect(wsEndpoint);
}

async function queueLength(url) {
  const payload = await fetch(`${url}/queue`).then((r) => r.json());
  return Number(payload.queue_length || 0);
}

async function forgetSavedPeers(page) {
  await page.evaluate(async () => {
    const listing = await fetch('/peers').then((r) => r.json());
    for (const peer of (listing.peers || [])) {
      await fetch(`/peers/${encodeURIComponent(peer.id)}`, { method: 'DELETE' });
    }
  });
}

async function seedSenderQueue(page) {
  // Put two known items in the queue. The device may be playing while this
  // runs, so nothing downstream assumes an exact count.
  await page.evaluate(async (urls) => {
    await fetch('/clear', { method: 'POST' });
    for (const url of urls) {
      await fetch('/enqueue', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ url }),
      });
    }
  }, SEED_URLS);
}

async function dropNowPlaying(page) {
  // Take the session out of the selection so a transfer is a plain queue send.
  // A smoke run must not seize a live device's screen, and the assertions that
  // follow are about the queue either way.
  await page.evaluate(() => {
    document.querySelectorAll('#peersPick .pmPickRow.on').forEach((row) => {
      const meta = row.querySelector('.pmMeta')?.textContent || '';
      if (meta.startsWith('Now playing')) row.click();
    });
  });
  await page.waitForFunction(() => {
    const rows = Array.from(document.querySelectorAll('#peersPick .pmPickRow.on'));
    return rows.every((row) => !(row.querySelector('.pmMeta')?.textContent || '').startsWith('Now playing'));
  });
}

async function runScenario(browser, baseUrl, peerUrl, scenario, screenshotDir) {
  const context = await browser.newContext({ viewport: scenario.viewport, colorScheme: scenario.colorScheme });
  const page = await context.newPage();
  const errors = [];
  page.on('pageerror', (error) => errors.push(`page: ${error.message}`));
  page.on('console', (message) => {
    // Network failures arrive as untyped "Failed to load resource" text; the
    // response listener below judges those with the URL in hand.
    if (message.type() !== 'error') return;
    if (message.text().includes('Failed to load resource')) return;
    errors.push(`console: ${message.text()}`);
  });
  page.on('response', (response) => {
    if (response.status() < 400) return;
    const url = response.url();
    // Only this device's own responses are the feature's business, and these
    // paths are legitimately unavailable on a device without the matching
    // integration or cached artwork.
    if (!url.startsWith(baseUrl)) return;
    if (IGNORED_ERROR_PATHS.some((path) => url.includes(path))) return;
    errors.push(`http ${response.status()}: ${url}`);
  });
  try {
    await page.goto(`${baseUrl}/ui`, { waitUntil: 'domcontentloaded' });
    await forgetSavedPeers(page);
    await seedSenderQueue(page);
    await page.reload({ waitUntil: 'domcontentloaded' });

    // The Send pill only appears once there is something to send.
    await page.locator('#queueSendBtn:not(.hidden)').waitFor({ timeout: 15000 });
    await page.locator('#queueSendBtn').click();
    await page.locator('#peersBackdrop:not(.hidden)').waitFor();
    // Shape, not an exact count: a live device may be draining its queue while
    // the smoke runs, so the subtitle is compared against the copy contract.
    const subtitle = (await page.locator('#peersSubtitle').textContent()) || '';
    check(
      /^(Nothing playing or queued|Nothing selected|Now playing|Now playing \+ \d+ items?|\d+ items?)$/.test(subtitle.trim()),
      `${scenario.name}: sheet did not report the selection ("${subtitle}")`,
    );

    // Wait for the settled list. With no saved devices the sheet shows either
    // the empty row or, when discovery found something, the nearby group only.
    await page.waitForFunction(() => {
      const saved = document.querySelectorAll('#peersList .pmRow').length;
      const empty = (document.querySelector('.pmEmpty')?.textContent || '').includes('No other devices yet');
      const nearby = document.querySelectorAll('#peersNearby .pmRow').length;
      return saved === 0 && (empty || nearby > 0);
    });

    // Discovery: when the peer is announcing itself over mDNS it shows up under
    // "Found nearby" and one tap adopts it. Skipped when the run's devices are
    // not on a network where multicast reaches them.
    const discovery = await page.evaluate(() => fetch('/peers').then((r) => r.json()).then((d) => d.discovery || {}));
    let adopted = false;
    if (discovery.active && discovery.found > 0) {
      await page.locator('#peersNearbyWrap:not(.hidden)').waitFor();
      await page.waitForFunction(() => document.querySelectorAll('#peersNearby .pmRow').length > 0);
      await page.locator('#peersNearby .pmRowBtn').first().click();
      await page.waitForFunction(() => document.querySelectorAll('#peersList .pmRow').length === 1);
      // Adopting removes the candidate from the nearby list (same device id).
      await page.waitForFunction(() => document.querySelectorAll('#peersNearby .pmRow').length === 0);
      adopted = true;
      page.once('dialog', (dialog) => dialog.accept());
      await page.locator('#peersList .pmRowBtn.danger').first().click();
      await page.waitForFunction(() => document.querySelectorAll('#peersList .pmRow').length === 0);
    } else {
      check(
        (await page.locator('#peersNearbyNote').textContent()).length > 0,
        `${scenario.name}: discovery state was not explained to the user`,
      );
    }

    // Test connection names the device before it is saved.
    await page.locator('#peersAddToggle').click();
    await page.locator('#peersAddForm:not(.hidden)').waitFor();
    await page.locator('#peerUrlInput').fill(peerUrl);
    await page.locator('#peerTestBtn').click();
    await page.waitForFunction(() => (document.querySelector('#peerAddHelper')?.textContent || '').includes('Found'));
    const nameGuess = await page.locator('#peerNameInput').inputValue();
    check(nameGuess.length > 0, `${scenario.name}: probe did not prefill the device name`);

    // Adding this device to itself must be refused.
    await page.locator('#peerUrlInput').fill(baseUrl);
    await page.locator('#peerTestBtn').click();
    await page.waitForFunction(() => (document.querySelector('#peerAddHelper')?.textContent || '').includes('this device'));

    await page.locator('#peerUrlInput').fill(peerUrl);
    await page.locator('#peerSaveBtn').click();
    await page.waitForFunction(() => document.querySelectorAll('#peersList .pmRow').length === 1);
    await page.waitForFunction(() => !!document.querySelector('.pmDot.isOnline'));
    const peerName = ((await page.locator('#peersList .pmName').first().textContent()) || '').trim();

    const layout = await page.evaluate(() => ({
      bodyOverflow: document.body.scrollWidth > document.body.clientWidth,
      modalOverflow: (() => {
        const modal = document.querySelector('.peersModal');
        return modal ? modal.scrollWidth > modal.clientWidth : false;
      })(),
      nestedInteractive: document.querySelectorAll('button button, a a, [role="button"] button').length,
    }));
    check(!layout.bodyOverflow && !layout.modalOverflow, `${scenario.name}: horizontal overflow detected`);
    check(layout.nestedInteractive === 0, `${scenario.name}: nested interactive controls detected`);

    if (screenshotDir) await page.screenshot({ path: `${screenshotDir}/peers-${scenario.name}.png`, fullPage: true });

    // Tapping the device sends the queue; the receiver ends up holding it.
    // Re-seed first: a device that is playing consumes its own queue, and this
    // assertion is about the transfer, not about autoplay timing.
    await seedSenderQueue(page);
    // Leave the session out so the transfer is a plain queue send whether or not
    // this device happens to be playing. Taking over a live device's screen is
    // not something a smoke run should do unasked.
    await page.locator('[data-peer-mode="copy"]').click();
    await dropNowPlaying(page);
    await page.locator('#peersList .pmDevice').first().click();
    await page.waitForFunction(() => /^Copied \d+ item/.test(document.querySelector('#peersStatus')?.textContent || ''));
    const sentText = (await page.locator('#peersStatus').textContent()) || '';
    const sentCount = Number((sentText.match(/^Copied (\d+) item/) || [])[1] || 0);
    check(sentCount > 0, `${scenario.name}: send reported no items ("${sentText}")`);
    // Copy is defined by leaving this device alone.
    check(
      (await queueLength(baseUrl)) > 0,
      `${scenario.name}: copy emptied the sender's queue`,
    );

    // Read the receiver from node, not the page: a cross-origin fetch from
    // /ui would be blocked by CORS and tell us nothing about the feature.
    //
    // Assert on arrival by URL rather than on a queue-length delta. An idle
    // receiver starts playing what it is sent, and these seed URLs are not
    // playable, so it can burn through both before this runs — a real device
    // consuming its queue is not a transfer failure.
    const receiverQueue = await fetch(`${peerUrl}/queue`).then((r) => r.json());
    const receiverHistory = await fetch(`${peerUrl}/history`).then((r) => r.json()).catch(() => ({}));
    const holds = [
      ...(receiverQueue.queue || []),
      receiverQueue.now_playing || {},
      ...(receiverHistory.history || receiverHistory.items || []),
    ];
    const landed = SEED_URLS.filter((url) => holds.some((item) => (item || {}).url === url));
    check(
      landed.length >= sentCount,
      `${scenario.name}: receiver accounts for ${landed.length} of ${sentCount} sent items`,
    );
    // Provenance is checked on whatever is still queued; playing it out drops
    // the marker, which is expected.
    const queuedFromPeer = (receiverQueue.queue || []).filter((item) => SEED_URLS.includes(item.url));
    check(
      queuedFromPeer.every((item) => (item.peer_origin || {}).name),
      `${scenario.name}: receiver did not record the sending device`,
    );

    // Mode selector: both modes are always offered, and the title follows.
    const modes = await page.evaluate(() =>
      Array.from(document.querySelectorAll('.pmMode'))
        .filter((button) => !button.classList.contains('hidden'))
        .map((button) => button.dataset.peerMode),
    );
    check(
      modes.length === 2 && modes.includes('send') && modes.includes('copy'),
      `${scenario.name}: mode selector is incomplete (${modes.join(',')})`,
    );
    await page.locator('[data-peer-mode="send"]').click();
    // The device list heads itself with the mode, next to the rows it acts on;
    // the dialog title names the sheet and does not move.
    await page.waitForFunction(() => document.querySelector('#peersListHead')?.textContent === 'Send to:');
    check(
      (await page.locator('#peersTitle').textContent()) === 'Send to another device',
      `${scenario.name}: dialog title is not static`,
    );
    await page.locator('[data-peer-mode="copy"]').click();
    await page.waitForFunction(() => document.querySelector('#peersListHead')?.textContent === 'Copy to:');
    await page.locator('[data-peer-mode="send"]').click();

    // The picker lists the session and the queue, all selected, and a live
    // channel is offered as unselectable rather than failing after the send.
    // Reopen first: exclusions deliberately survive while the sheet stays open,
    // and "starts fully selected" is a claim about opening it.
    await seedSenderQueue(page);
    await page.keyboard.press('Escape');
    await page.locator('#peersBackdrop').waitFor({ state: 'hidden' });
    await page.locator('#queueSendBtn').click();
    await page.locator('#peersBackdrop:not(.hidden)').waitFor();
    await page.waitForFunction(() => document.querySelectorAll('#peersPick .pmPickRow').length > 0);
    const picker = await page.evaluate(() => {
      const rows = Array.from(document.querySelectorAll('#peersPick .pmPickRow'));
      return {
        total: rows.length,
        selected: rows.filter((row) => row.classList.contains('on')).length,
        blocked: rows.filter((row) => row.classList.contains('blocked')).length,
      };
    });
    check(picker.total > 0, `${scenario.name}: picker listed nothing to send`);
    check(
      picker.selected === picker.total - picker.blocked,
      `${scenario.name}: picker did not start fully selected (${picker.selected}/${picker.total})`,
    );

    // Toggling an item takes it out of the send, and the header says so.
    const beforeToggle = ((await page.locator('#peersSubtitle').textContent()) || '').trim();
    await page.locator('#peersPick .pmPickRow:not(.blocked)').first().click();
    await page.waitForFunction(
      (prev) => (document.querySelector('#peersSubtitle')?.textContent || '').trim() !== prev,
      beforeToggle,
    );
    const afterToggle = await page.evaluate(() =>
      document.querySelectorAll('#peersPick .pmPickRow.on').length,
    );
    check(
      afterToggle === picker.selected - 1,
      `${scenario.name}: toggling left ${afterToggle} selected, expected ${picker.selected - 1}`,
    );
    // None then All returns the picker to its opening state.
    await page.locator('#peersPickNone').click();
    await page.waitForFunction(
      () => (document.querySelector('#peersSubtitle')?.textContent || '').trim() === 'Nothing selected',
    );
    check(
      await page.locator('#peersList .pmDevice').first().isDisabled(),
      `${scenario.name}: devices stayed tappable with nothing selected`,
    );
    await page.locator('#peersPickAll').click();
    await page.waitForFunction(
      (want) => document.querySelectorAll('#peersPick .pmPickRow.on').length === want,
      picker.selected,
    );

    // Send hands over ownership: the sender's queue is empty afterwards. The
    // session is left out so this stays a queue transfer.
    await dropNowPlaying(page);
    await page.locator('#peersList .pmDevice').first().click();
    await page.waitForFunction(() => /^Moved \d+ item/.test(document.querySelector('#peersStatus')?.textContent || ''));
    const afterMove = await queueLength(baseUrl);
    check(afterMove === 0, `${scenario.name}: send left ${afterMove} items on the sender`);

    // Per-item send: the tile's ⋯ opens the sheet with only that item selected.
    await page.keyboard.press('Escape');
    await page.locator('#peersBackdrop').waitFor({ state: 'hidden' });
    await seedSenderQueue(page);
    await page.waitForFunction(() => document.querySelectorAll('#queue .qTile').length >= 1);
    const itemTitle = ((await page.locator('#queue .qTitleText').first().textContent()) || '').trim();
    // Per-item send lives in the tile's ⋯ menu; pointer layouts reveal the
    // button on hover.
    const firstTile = page.locator('#queue .qTile').first();
    await firstTile.hover();
    await firstTile.locator('.qMenuBtn').click();
    await page.locator('.qPopMenu [role="menuitem"], .qPopMenu button').filter({ hasText: /send to device/i }).first().click();
    await page.locator('#peersBackdrop:not(.hidden)').waitFor();
    await page.waitForFunction(
      () => (document.querySelector('#peersSubtitle')?.textContent || '').trim() === '1 item',
    );
    const scoped = await page.evaluate(() => {
      const on = document.querySelectorAll('#peersPick .pmPickRow.on');
      return { count: on.length, title: (on[0]?.querySelector('.pmName')?.textContent || '').trim() };
    });
    check(scoped.count === 1, `${scenario.name}: item scope selected ${scoped.count} rows`);
    check(scoped.title === itemTitle, `${scenario.name}: item scope selected the wrong item ("${scoped.title}")`);
    const beforeItem = await queueLength(peerUrl);
    await page.locator('[data-peer-mode="copy"]').click();
    await page.locator('#peersList .pmDevice').first().click();
    await page.waitForFunction(() => /^Copied 1 item/.test(document.querySelector('#peersStatus')?.textContent || ''));
    check(
      (await queueLength(peerUrl)) >= beforeItem + 1,
      `${scenario.name}: receiver did not gain the single item`,
    );

    // Escape closes the sheet, and removal clears the row.
    await page.keyboard.press('Escape');
    await page.locator('#peersBackdrop').waitFor({ state: 'hidden' });
    await page.locator('#queueSendBtn').click();
    await page.locator('#peersBackdrop:not(.hidden)').waitFor();
    page.once('dialog', (dialog) => dialog.accept());
    await page.locator('#peersList .pmRowBtn.danger').first().click();
    await page.waitForFunction(() => document.querySelectorAll('#peersList .pmRow').length === 0);

    check(errors.length === 0, `${scenario.name}: browser errors: ${errors.join('; ')}`);
    return { name: scenario.name, peerName, sentCount, layout, discovery, adopted };
  } finally {
    await context.close();
  }
}

async function runRealtimeSelectionScenario(browser, baseUrl) {
  const context = await browser.newContext();
  const page = await context.newPage();
  const errors = [];
  page.on('pageerror', error => errors.push(error.message));
  const item = id => ({queue_id:id, title:`Track ${id.toUpperCase()}`, url:`https://example.invalid/${id}`});
  let status = {state:'closed', playing:false, paused:false, has_now_playing:false, queue:[item('a'), item('b')], queue_length:2};
  let socket;
  let sequence = 0;
  let fullReads = 0;
  let peerProbes = 0;
  const postBodies = [];
  const send = (event, data) => socket.send(JSON.stringify({
    version:1, event, sequence:sequence++, timestamp:Date.now()/1000, data,
  }));
  try {
    await page.route(`${baseUrl}/status`, route => {
      fullReads += 1;
      return route.fulfill({json:status});
    });
    await page.route(`${baseUrl}/playback/state`, route => {
      const {queue, ...playback} = status;
      return route.fulfill({json:playback});
    });
    await page.route(`${baseUrl}/peers`, route => route.fulfill({
      json:{peers:[{id:'fixture', base_url:baseUrl}]},
    }));
    await page.route(`${baseUrl}/peers/fixture/probe`, route => route.fulfill({
      json:{online:true, device_name:`Room probe ${++peerProbes}`},
    }));
    await page.route(`${baseUrl}/peers/fixture/send`, route => {
      const body = route.request().postDataJSON();
      postBodies.push(body);
      if (body.queue_ids?.some(id => !status.queue.some(row => row.queue_id === id))) {
        return route.fulfill({status:409, json:{detail:'queue changed; refresh and retry'}});
      }
      return route.fulfill({json:{accepted:2, sent:2, peer:{name:'Other room'}}});
    });
    await page.routeWebSocket('**/ui/ws', route => {
      socket = route;
      send('hello', {protocol_version:1, heartbeat_sec:5});
      send('status', status);
    });
    await page.goto(`${baseUrl}/ui`, {waitUntil:'domcontentloaded'});
    await page.locator('#queueSendBtn').click();
    const picker = page.locator('#peersPick .pmName');
    await picker.last().waitFor();
    check((await picker.allTextContents()).join(',') === 'Track A,Track B', 'wrong initial peer picks');
    const device = page.locator('#peersList .pmDevice');
    await page.locator('#peersList .pmDot.isOnline').waitFor();
    check(socket, 'the UI did not open its realtime WebSocket');
    status = {...status, queue:[item('c'), item('d')]};
    send('status', status);
    await page.waitForFunction(() => __lastStatus?.queue?.[0]?.queue_id === 'c');
    const shown = (await picker.allTextContents()).join(',');
    if (shown === 'Track A,Track B') {
      // The standalone remote can defer its status render while the sheet is open.
      await device.click();
      await page.locator('#peersStatus.err').filter({hasText:'selection changed'}).waitFor();
      check(postBodies.length === 0, 'Send posted a transfer for stale picks');
    } else {
      check(shown === 'Track C,Track D', `unexpected peer picks after the status update (${shown})`);
    }
    check((await picker.allTextContents()).join(',') === 'Track C,Track D', 'the picker did not recover to the current queue');
    await device.click();
    await page.waitForFunction(() => document.querySelector('#peersStatus')?.textContent.includes('2 items'));
    check(postBodies.length === 1 && postBodies[0].mode === 'move'
      && postBodies[0].queue_ids?.join(',') === 'c,d', 'Send did not submit the displayed queue IDs');

    // A same-length replacement with no push forces recovery through /status.
    const beforeConflict = fullReads;
    status = {...status, queue:[item('e'), item('f')]};
    await device.click();
    await page.locator('#peersStatus.err').filter({hasText:'queue changed'}).waitFor();
    await page.waitForFunction(() => document.querySelector('#peersPick .pmName')?.textContent === 'Track E', null, {timeout:5000})
      .catch(() => { throw new Error('peer conflict did not refresh the displayed queue'); });
    check(fullReads > beforeConflict, 'peer conflict recovery skipped full status');
    check(postBodies.length === 2 && postBodies[1].queue_ids?.join(',') === 'c,d', 'conflict recovery retried without a click');
    await device.click();
    await page.waitForFunction(() => document.querySelector('#peersStatus.ok')?.textContent.includes('2 items'));
    check(postBodies.length === 3 && postBodies[2].queue_ids?.join(',') === 'e,f', 'retry reused the stale queue IDs');

    await page.locator('#peersCloseBtn').click();
    await page.locator('#peersBackdrop').waitFor({state:'hidden'});
    status = {...status, state:'playing', playing:true, has_now_playing:true, now_playing:item('playing'), position:21};
    send('status', status);
    await page.waitForFunction(() => __lastStatus?.position === 21);
    const probeName = `Room probe ${peerProbes + 1}`;
    await page.locator('#queueSendBtn').click();
    // Wait for this opening's peer load and probe to finish before taking a row handle.
    await page.locator('#peersList .pmName').filter({hasText:probeName}).waitFor();
    const nowRow = page.locator('#peersPick .pmPickRow').filter({hasText:'Track PLAYING'});
    const focused = await nowRow.evaluateHandle(row => {
      row.focus();
      return row;
    });
    status = {...status, position:22};
    send('status', status);
    await page.waitForFunction(() => __lastStatus?.position === 22);
    if (!(await nowRow.textContent()).includes('0:22')) {
      // Standalone defers the main render here. Reapply the current mode as
      // the user could do, keeping focus on the picker while it redraws.
      await page.locator('[data-peer-mode="send"]').evaluate(button => button.click());
    }
    check(await focused.evaluate(row => row.isConnected && document.activeElement === row && row.textContent.includes('0:22')),
      'position ticks must update the picker without replacing its focused row');
    check(errors.length === 0, `realtime peer picker browser errors: ${errors.join('; ')}`);
    return {
      statusDelivered:true, refreshedBeforeClick:shown === 'Track C,Track D', sent:postBodies[0].queue_ids,
      conflictRetry:postBodies[2].queue_ids, retainedPositionFocus:true,
    };
  } finally {
    await context.close();
  }
}

async function main() {
  const wsEndpoint = option('ws', 'ws://10.55.55.98:3000/');
  const baseUrl = option('base', 'http://10.55.55.2:8787').replace(/\/$/, '');
  const peerUrl = option('peer', '').replace(/\/$/, '');
  const screenshotDir = option('screenshots', '');
  check(peerUrl.length > 0, 'pass --peer=<url of a second RelayTV device>');
  const browser = await browserFor(wsEndpoint);
  try {
    const scenarios = [
      { name: 'phone-dark', viewport: { width: 390, height: 844 }, colorScheme: 'dark' },
      { name: 'desktop-light', viewport: { width: 1440, height: 1000 }, colorScheme: 'light' },
    ];
    const results = [];
    for (const scenario of scenarios) results.push(await runScenario(browser, baseUrl, peerUrl, scenario, screenshotDir));
    const realtimeSelection = await runRealtimeSelectionScenario(browser, baseUrl);
    process.stdout.write(`${JSON.stringify({ ok: true, wsEndpoint, baseUrl, peerUrl, results, realtimeSelection }, null, 2)}\n`);
  } finally {
    await browser.close();
  }
}

main().catch((error) => {
  process.stderr.write(`Peers UI smoke failed: ${error.stack || error}\n`);
  process.exit(1);
});
