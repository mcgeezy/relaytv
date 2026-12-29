#!/usr/bin/env node
// SPDX-License-Identifier: GPL-3.0-only
'use strict';

const { option, check, trapErrors, main } = require('./lib/ui-smoke-harness');
const BASE = option('base', 'http://127.0.0.1:8787').replace(/\/$/, '');

async function waitForCount(page, selector, count) {
  await page.waitForFunction(([selector, count]) => document.querySelectorAll(selector).length === count, [selector, count]);
}

async function plex(page) {
  const movie = id => ({id, title:`Movie ${id}`});
  const status = {enabled:true, linked:true, server_selected:true, server:{name:'Seeded Plex'}};
  await page.route('**/integrations/plex/status', route => route.fulfill({json:status}));
  await page.route('**/plex/home?*', route => route.fulfill({json:{rows:[{title:'Movies', items:[movie('a')]}]}}));
  await page.route('**/plex/libraries', route => route.fulfill({json:{libraries:[{id:'movies', title:'Movies'}]}}));
  const starts = [];
  await page.route('**/plex/libraries/movies/items?*', route => {
    const start = Number(new URL(route.request().url()).searchParams.get('start'));
    starts.push(start);
    return route.fulfill({json:start === 0
      ? {items:[movie('a'), movie('b')], count:3, next_start:2}
      : {items:[movie('c')], count:3}});
  });
  await page.route('**/plex/search?*', route => route.fulfill({json:{items:[movie('c')], count:1}}));
  await page.goto(`${BASE}/ui`, {waitUntil:'domcontentloaded'});
  // A unified browse button may replace the provider-specific launcher.
  await page.waitForFunction(() => document.getElementById('plexOpenBtn').classList.contains('show'));
  await page.evaluate(() => document.getElementById('plexOpenBtn').click());
  await waitForCount(page, '#plexContent .plexCard', 1);
  await page.locator('.plexTab[data-plex-view="libraries"]').click();
  await page.locator('.plexLibrary').click();
  const cards = page.locator('#plexContent .plexCard');
  await waitForCount(page, '#plexContent .plexCard', 2);
  const first = await cards.first().elementHandle();
  await page.locator('#plexMoreBtn').click();
  await waitForCount(page, '#plexContent .plexCard', 3);
  check(await first.evaluate(node => node.isConnected), 'Plex pagination replaced an existing card');
  check(starts.join(',') === '0,2', `Plex used the wrong page offsets (${starts})`);
  await page.locator('#plexMoreBtn').waitFor({state:'hidden'});
  await page.locator('#plexSearchInput').fill('Movie c');
  await waitForCount(page, '#plexContent .plexCard', 1);
  check(await cards.first().getAttribute('data-item-id') === 'c', 'Plex search left old library cards in the grid');
}

async function iptv(page) {
  const channel = name => ({source_id:'test', channel_id:name, name, active:true, added:true, group_title:'News', availability:'available'});
  const pinned = {...channel('Pinned'), favorite:true};
  const offsets = {chan:[], disc:[]};
  await page.route('**/iptv/channels?*', route => {
    const params = new URL(route.request().url()).searchParams;
    if (params.has('favorites')) return route.fulfill({json:{items:[pinned]}});
    const which = params.has('added_only') ? 'chan' : 'disc';
    const offset = Number(params.get('offset'));
    offsets[which].push(offset);
    const items = params.has('q') || offset > 0
      ? [channel('Last')]
      : [pinned, channel('First'), channel('Second')];
    return route.fulfill({json:{items, total:4, has_more:offset === 0 && !params.has('q'), groups:['News']}});
  });
  let socket;
  let sequence = 0;
  const send = (event, data) => socket.send(JSON.stringify({
    version:1, event, sequence:sequence++, timestamp:Date.now()/1000, data,
  }));
  await page.routeWebSocket('**/ui/ws', route => {
    socket = route;
    send('hello', {protocol_version:1, heartbeat_sec:5});
  });
  await page.goto(`${BASE}/ui`, {waitUntil:'domcontentloaded'});
  await page.locator('#iptvOpenBtn').click();
  const channels = '#iptvChannelGrid .iptvChannel';
  await waitForCount(page, channels, 3);
  const first = await page.locator(channels).nth(1).elementHandle();
  const down = await page.locator(channels).nth(2).locator('[data-action="down"]').elementHandle();
  check(await down.isDisabled(), 'My Channels enabled move-down at the page boundary');
  const card = page.locator(`${channels}[data-channel="First"]`);
  const badge = card.locator('.iptvAvail');
  check(await badge.isVisible(), 'the seeded channel has no availability badge');
  await page.waitForFunction(() => window.__relaytvRealtimeTransport === 'websocket');
  const sendStatus = async (nowPlaying) => {
    send('status', {
      ...(await page.evaluate(() => __lastStatus)), now_playing:nowPlaying,
      has_now_playing:!!nowPlaying, playing:!!nowPlaying, paused:false, state:nowPlaying ? 'playing' : 'closed',
    });
  };
  await sendStatus({url:'iptv://test/First', iptv_source_id:'test', iptv_channel_id:'First', title:'First', provider:'iptv'});
  await card.locator('.iptvNowTag').waitFor();
  check(!(await badge.isVisible()), 'availability must be hidden while a channel plays');
  await sendStatus(null);
  await card.locator('.iptvNowTag').waitFor({state:'hidden'});
  check(await badge.isVisible(), 'availability did not return when playback stopped');

  await sendStatus({url:'iptv://test/Last', iptv_source_id:'test', iptv_channel_id:'Last', title:'Last', provider:'iptv'});
  await page.waitForFunction(() => __lastStatus?.now_playing?.iptv_channel_id === 'Last');
  await page.locator('#iptvMoreBtn').click();
  await waitForCount(page, channels, 4);
  const last = page.locator(`${channels}[data-channel="Last"]`);
  await last.locator('.iptvNowTag').waitFor();
  check(!(await last.locator('.iptvAvail').isVisible()), 'availability must be hidden on a newly appended playing tile');
  await sendStatus(null);
  await last.locator('.iptvNowTag').waitFor({state:'hidden'});
  check(await last.locator('.iptvAvail').isVisible(), 'availability did not return on a tile added during playback');
  check(await first.evaluate(node => node.isConnected), 'My Channels pagination replaced an existing tile');
  check(await badge.isVisible(), 'availability disappeared from a retained tile after pagination');
  check(await down.evaluate(node => node.isConnected && !node.disabled), 'My Channels did not update the preceding move-down button');
  check(await page.locator(channels).last().locator('[data-action="down"]').isDisabled(), 'My Channels enabled move-down for the new last tile');
  check(offsets.chan.join(',') === '0,3', `My Channels pagination counted rendered rows as its offset (${offsets.chan})`);

  const discover = '#iptvDiscoverGrid .iptvChannel';
  await page.locator('[data-iptv-goto="discover"]').first().click();
  await waitForCount(page, discover, 3);
  const tile = await page.locator(discover).first().elementHandle();
  await page.locator('#iptvDiscoverMoreBtn').click();
  await waitForCount(page, discover, 4);
  check(await tile.evaluate(node => node.isConnected), 'Discover pagination replaced an existing tile');
  check(offsets.disc.join(',') === '0,3', `Discover used the wrong page offsets (${offsets.disc})`);
  await page.locator('#iptvDiscoverSearch').fill('Last');
  await waitForCount(page, discover, 1);
  check((await page.locator(discover).locator('.iptvChannelTitle').textContent()) === 'Last', 'Discover search left old tiles in the grid');
}

main('catalog-pagination-smoke', async (browser) => {
  const context = await browser.newContext();
  try {
    await context.route('https://img.buymeacoffee.com/**', route => route.fulfill({status:204}));
    for (const scenario of [plex, iptv]) {
      const page = await context.newPage();
      const trap = trapErrors(page);
      await scenario(page);
      trap.assertClean(scenario.name);
      await page.close();
    }
    return ['Plex library', 'IPTV My Channels', 'IPTV Discover'];
  } finally {
    await context.close();
  }
});
