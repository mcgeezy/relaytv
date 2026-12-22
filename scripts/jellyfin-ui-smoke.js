#!/usr/bin/env node
'use strict';

const CURRENT_HOME_ROW_IDS = [
  'recently_added_movies',
  'recently_added_tv',
  'continue_watching_movies',
  'continue_watching_tv',
];
const CONTINUE_WATCHING_ROW_IDS = [
  'continue_watching_movies',
  'continue_watching_tv',
];

function option(name, fallback) {
  const prefix = `--${name}=`;
  const fromArg = process.argv.find((value) => value.startsWith(prefix));
  if (fromArg) return fromArg.slice(prefix.length);
  return process.env[name.toUpperCase().replaceAll('-', '_')] || fallback;
}

function check(condition, message) {
  if (!condition) throw new Error(message);
}

function extractSearchQuery(title) {
  const raw = String(title || '').trim();
  if (!raw) return '';
  const tokens = raw
    .split(/\s+/)
    .map((part) => part.replace(/^[^\p{L}\p{N}]+|[^\p{L}\p{N}]+$/gu, ''))
    .filter(Boolean);
  const meaningful = tokens.filter((token) => token.length >= 2);
  const pool = meaningful.length > 0 ? meaningful : tokens;
  if (pool.length === 0) return raw;
  return pool.slice().sort((a, b) => b.length - a.length)[0];
}

function assertHomeRowSemantics(rows, label) {
  check(Array.isArray(rows) && rows.length > 0, `${label}: home rendered no rows`);
  check(
    !rows.some((row) => row.id === 'continue_watching'),
    `${label}: obsolete continue_watching row was rendered`,
  );
  const unknownRows = rows.map((row) => row.id).filter((id) => !CURRENT_HOME_ROW_IDS.includes(id));
  check(
    unknownRows.length === 0,
    `${label}: unexpected home row IDs: ${unknownRows.join(', ')}`,
  );
  const totalItems = rows.reduce((sum, row) => sum + (Array.isArray(row.items) ? row.items.length : 0), 0);
  check(totalItems > 0, `${label}: home rows contain no items`);

  for (const row of rows) {
    check(String(row.title || '').trim().length > 0, `${label}: home row ${row.id} is missing a title`);
    const items = Array.isArray(row.items) ? row.items : [];
    if (row.id === 'continue_watching_movies') {
      check(items.length > 0, `${label}: empty continue_watching_movies row should be omitted`);
      check(
        items.every((item) => item.type === 'movie'),
        `${label}: continue_watching_movies contained non-movie items`,
      );
      check(
        items.every((item) => !(Number(item.resumePos) > 0) || item.actions.includes('resume')),
        `${label}: continue_watching_movies item with resume_pos > 0 lacked resume action`,
      );
    } else if (row.id === 'continue_watching_tv') {
      check(items.length > 0, `${label}: empty continue_watching_tv row should be omitted`);
      check(
        items.every((item) => item.type === 'episode' || item.type === 'series'),
        `${label}: continue_watching_tv contained non-TV items`,
      );
      check(
        items.every((item) => !(Number(item.resumePos) > 0) || item.actions.includes('resume')),
        `${label}: continue_watching_tv item with resume_pos > 0 lacked resume action`,
      );
    } else if (row.id === 'recently_added_movies' && items.length > 0) {
      check(
        items.every((item) => item.type === 'movie'),
        `${label}: recently_added_movies contained non-movie items`,
      );
      check(
        items.every((item) => item.actions.includes('play_now') && item.actions.includes('play_last')),
        `${label}: recently_added_movies item lacked Play/Queue quick actions`,
      );
    } else if (row.id === 'recently_added_tv' && items.length > 0) {
      check(
        items.every((item) => item.type === 'series' || item.type === 'episode'),
        `${label}: recently_added_tv contained non-TV items`,
      );
      check(
        items.every((item) => item.actions.includes('play_now') && item.actions.includes('play_last')),
        `${label}: recently_added_tv item lacked Play/Queue quick actions`,
      );
    }
  }

  return {
    rowIds: rows.map((row) => row.id),
    totalItems,
    continueWatchingRows: rows
      .filter((row) => CONTINUE_WATCHING_ROW_IDS.includes(row.id))
      .map((row) => row.id),
  };
}

function createErrorTrap(page, { allowResponse, allowConsole } = {}) {
  const browserErrors = [];
  const unexpectedResponses = [];

  page.on('console', (message) => {
    if (message.type() !== 'error') return;
    const text = message.text();
    if (allowConsole && allowConsole(text)) return;
    browserErrors.push(`console: ${text}`);
  });
  page.on('pageerror', (error) => browserErrors.push(`page: ${error.message}`));
  page.on('requestfailed', (request) => {
    const errorText = String(request.failure()?.errorText || 'unknown');
    if (errorText.includes('ERR_ABORTED')) return;
    browserErrors.push(`request: ${errorText} ${request.url()}`);
  });
  page.on('response', (response) => {
    if (response.status() < 400) return;
    if (allowResponse && allowResponse(response)) return;
    unexpectedResponses.push(`${response.status()} ${response.url()}`);
  });

  return {
    browserErrors,
    unexpectedResponses,
    assertClean(label) {
      check(browserErrors.length === 0, `${label}: browser errors: ${browserErrors.join('; ')}`);
      check(unexpectedResponses.length === 0, `${label}: HTTP errors: ${unexpectedResponses.join('; ')}`);
    },
  };
}

async function waitForItems(page, rowId) {
  const ready = await page.waitForFunction((id) => {
    const count = document.querySelectorAll(`.jfRow[data-row-id="${id}"] .jfItem`).length;
    return count > 0 ? count : 0;
  }, rowId, { timeout: 15000 });
  return ready.jsonValue();
}

async function waitForHomeRows(page) {
  const ready = await page.waitForFunction((allowedIds) => {
    const shell = document.querySelector('#jellyfinShell');
    const card = document.querySelector('#jellyfinCard');
    const label = String(document.querySelector('#jfConnectionLabel')?.textContent || '').trim();
    if (shell?.classList.contains('jfLoading') || card?.getAttribute('aria-busy') === 'true') {
      return 0;
    }
    if (label === 'Checking…') return 0;
    const rows = Array.from(document.querySelectorAll('#jfRows .jfRow'));
    const count = rows.reduce((sum, row) => {
      const id = String(row.dataset.rowId || '');
      if (!allowedIds.includes(id)) return sum;
      return sum + row.querySelectorAll('.jfItem').length;
    }, 0);
    return count > 0 ? count : 0;
  }, CURRENT_HOME_ROW_IDS, { timeout: 15000 });
  return ready.jsonValue();
}

async function verifyHomeRows(page, label) {
  const rows = await page.locator('#jfRows .jfRow').evaluateAll((nodes) => nodes.map((row) => ({
    id: String(row.dataset.rowId || ''),
    title: String(row.querySelector('.jfRowTitle')?.textContent || '').trim(),
    items: Array.from(row.querySelectorAll('.jfItem')).map((item) => ({
      id: String(item.dataset.itemId || ''),
      type: String(item.dataset.itemType || '').toLowerCase(),
      resumePos: Number(item.dataset.itemResumePos || 0),
      actions: Array.from(item.querySelectorAll('.jfQuickBtn')).map((btn) => String(btn.dataset.jfAction || '')),
    })),
  })));
  return assertHomeRowSemantics(rows, label);
}

async function assertConnectedState(page, label) {
  const conn = await page.evaluate(() => {
    const shell = document.querySelector('#jellyfinShell');
    const labelEl = document.querySelector('#jfConnectionLabel');
    const unavailable = document.querySelector('.jfUnavailable');
    const status = document.querySelector('#jfStatus');
    return {
      offline: !!shell?.classList.contains('jfOffline'),
      label: String(labelEl?.textContent || '').trim(),
      hasUnavailable: !!unavailable,
      statusErr: !!status?.classList.contains('err'),
      statusText: String(status?.textContent || '').trim(),
    };
  });
  check(!conn.offline && !conn.hasUnavailable, `${label}: Jellyfin shell is offline or unavailable`);
  check(!conn.statusErr, `${label}: Jellyfin status reported an error: ${conn.statusText}`);
  check(
    conn.label === 'Connected' || /^\d+\s+servers$/.test(conn.label),
    `${label}: Jellyfin did not connect (label="${conn.label}")`,
  );
}

async function waitForCatalog(page, rowId) {
  await page.waitForFunction((id) => {
    const row = document.querySelector(`.jfRow[data-row-id="${id}"]`);
    return row?.classList.contains('catalog') && row.querySelectorAll('.jfItem').length > 0;
  }, rowId, { timeout: 15000 });
}

async function runScenario(browser, baseUrl, scenario, screenshotDir) {
  const context = await browser.newContext({
    viewport: scenario.viewport,
    colorScheme: scenario.colorScheme,
  });
  const page = await context.newPage();
  const trap = createErrorTrap(page);

  try {
    await page.goto(`${baseUrl}/ui`, { waitUntil: 'domcontentloaded' });
    await page.locator('#jellyfinOpenBtn').waitFor({ state: 'visible', timeout: 15000 });
    await page.locator('#jellyfinOpenBtn').click();
    await page.locator('#jellyfinShell:not(.hidden)').waitFor();
    await waitForHomeRows(page);

    check(
      await page.locator('#jellyfinShell').evaluate((shell) => shell.classList.contains('jfModern')),
      `${scenario.name}: product shell styling is missing`,
    );
    await assertConnectedState(page, scenario.name);
    const home = await verifyHomeRows(page, scenario.name);

    await page.locator('.jfTabBtn[data-jf-tab="movies"]').click();
    await waitForCatalog(page, 'movies');
    const movieCards = page.locator('.jfRow[data-row-id="movies"] .jfItem');
    const initialMovies = await movieCards.count();
    check(initialMovies > 0 && initialMovies <= 48, `${scenario.name}: initial Movies page was not bounded`);

    const firstMovie = movieCards.first();
    await firstMovie.focus();
    const firstMovieId = await firstMovie.getAttribute('data-item-id');
    await page.keyboard.press('ArrowRight');
    const keyboardFocusId = await page.evaluate(() => document.activeElement?.dataset?.itemId || '');
    check(keyboardFocusId && keyboardFocusId !== firstMovieId, `${scenario.name}: card ArrowRight navigation failed`);

    const sentinelButton = page.locator('.jfCatalogSentinel .jfCatalogMoreBtn');
    const canLoadMore = (await sentinelButton.count()) > 0 && !(await sentinelButton.isDisabled());
    if (canLoadMore) {
      await page.locator('.jfCatalogSentinel').scrollIntoViewIfNeeded();
      await page.waitForFunction((initial) => {
        return document.querySelectorAll('.jfRow[data-row-id="movies"] .jfItem').length > initial;
      }, initialMovies, { timeout: 15000 });
    }
    const appendedMovies = await movieCards.count();
    const uniqueMovieIds = await movieCards.evaluateAll((cards) => {
      return new Set(cards.map((card) => card.dataset.itemId).filter(Boolean)).size;
    });
    check(uniqueMovieIds === appendedMovies, `${scenario.name}: appended Movies contain duplicate IDs`);

    const detailTarget = movieCards.nth(Math.min(1, appendedMovies - 1));
    await detailTarget.focus();
    const detailTargetId = await detailTarget.getAttribute('data-item-id');
    await page.keyboard.press('Enter');
    await page.waitForFunction(() => document.querySelector('#jfDetail')?.getAttribute('aria-hidden') === 'false');
    await page.waitForFunction(() => document.querySelector('#jfDetail .jfDetailTitle'));
    await page.waitForFunction(() => {
      const detail = document.querySelector('#jfDetail');
      return detail && detail.contains(document.activeElement);
    });
    await page.waitForFunction((mobile) => {
      const rect = document.querySelector('#jfDetail')?.getBoundingClientRect();
      if (!rect) return false;
      return mobile
        ? Math.abs(rect.left) <= 1 && Math.abs(rect.right - innerWidth) <= 1 && Math.abs(rect.bottom - innerHeight) <= 1
        : Math.abs(rect.top) <= 1 && Math.abs(rect.right - innerWidth) <= 1 && Math.abs(rect.bottom - innerHeight) <= 1;
    }, scenario.mobile);
    const detailMetrics = await page.evaluate(() => {
      const detail = document.querySelector('#jfDetail');
      const rect = detail.getBoundingClientRect();
      return {
        left: Math.round(rect.left),
        top: Math.round(rect.top),
        right: Math.round(rect.right),
        bottom: Math.round(rect.bottom),
        width: Math.round(rect.width),
        focusedInside: detail.contains(document.activeElement),
      };
    });
    check(detailMetrics.focusedInside, `${scenario.name}: detail did not receive focus`);
    if (scenario.mobile) {
      check(detailMetrics.left === 0 && detailMetrics.right === scenario.viewport.width, `${scenario.name}: sheet width is not viewport anchored`);
      check(detailMetrics.bottom === scenario.viewport.height, `${scenario.name}: sheet is not bottom anchored`);
    } else {
      check(detailMetrics.top === 0 && detailMetrics.bottom === scenario.viewport.height, `${scenario.name}: drawer height is not viewport anchored`);
      check(detailMetrics.right === scenario.viewport.width, `${scenario.name}: drawer is not right anchored`);
    }
    await page.keyboard.press('Escape');
    await page.waitForFunction(() => document.querySelector('#jfDetail')?.getAttribute('aria-hidden') === 'true');
    const restoredFocusId = await page.evaluate(() => document.activeElement?.dataset?.itemId || '');
    check(restoredFocusId === detailTargetId, `${scenario.name}: detail focus did not return to its card`);

    const query = extractSearchQuery(await firstMovie.getAttribute('data-item-title'));
    const searchInput = page.locator('#jfSearchInput');
    await searchInput.fill(query);
    await page.waitForFunction(() => document.querySelector('.jfRow[data-row-id="search"]'));
    const searchTypes = await page.locator('.jfRow[data-row-id="search"] .jfItem').evaluateAll((cards) => {
      return [...new Set(cards.map((card) => card.dataset.itemType))];
    });
    check(
      searchTypes.length > 0 && searchTypes.every((type) => type === 'movie'),
      `${scenario.name}: Movies search returned empty or leaked another media type`,
    );
    await searchInput.focus();
    await page.keyboard.press('Escape');
    await waitForCatalog(page, 'movies');

    await page.locator('.jfTabBtn[data-jf-tab="tv"]').click();
    await waitForItems(page, 'tv_series');
    const seriesCards = page.locator('.jfRow[data-row-id="tv_series"] .jfItem');
    const seriesCount = await seriesCards.count();
    check(seriesCount > 0 && seriesCount <= 48, `${scenario.name}: TV series page was not bounded`);
    await seriesCards.first().focus();
    await page.keyboard.press('Enter');
    await page.waitForFunction(() => document.querySelector('.jfRow[data-row-id="tv_series_header"]'));
    const episodeCount = await waitForItems(page, 'tv_episodes');
    // Jellyfin push updates may replace the series header while the catalog is
    // refreshing. Dispatch the click without Playwright's stability wait; the
    // UI queues the toggle whenever a refresh is already in flight.
    await page.locator('[data-jf-action="toggle_tv_season_chooser"]').click({ force: true });
    await page.locator('.jfSeasonModal[role="dialog"]').waitFor();
    check((await page.locator('.jfSeasonOption').count()) > 0, `${scenario.name}: season chooser has no options`);
    await page.keyboard.press('Escape');
    await page.waitForFunction(() => !document.querySelector('.jfSeasonModal'));
    check(!(await page.locator('#jellyfinShell').evaluate((shell) => shell.classList.contains('hidden'))), `${scenario.name}: season Escape closed the shell`);

    const a11y = await page.evaluate(() => {
      const shell = document.querySelector('#jellyfinShell');
      const nav = document.querySelector('.jfTabs');
      const catalog = document.querySelector('.jfCatalogScroller');
      return {
        bodyOverflow: document.body.scrollWidth > document.body.clientWidth,
        shellOverflow: shell.scrollWidth > shell.clientWidth,
        nestedCatalogScroll: catalog && catalog.scrollHeight > catalog.clientHeight + 8 &&
          ['auto', 'scroll'].includes(getComputedStyle(catalog).overflowY),
        nestedInteractive: document.querySelectorAll('button button, a a, [role="button"] button, [role="button"] a').length,
        navPosition: getComputedStyle(nav).position,
      };
    });
    check(!a11y.bodyOverflow && !a11y.shellOverflow, `${scenario.name}: horizontal viewport overflow detected`);
    check(!a11y.nestedCatalogScroll, `${scenario.name}: nested catalog scrolling returned`);
    check(a11y.nestedInteractive === 0, `${scenario.name}: nested interactive controls detected`);
    check(a11y.navPosition === (scenario.mobile ? 'fixed' : 'sticky'), `${scenario.name}: responsive navigation position is wrong`);
    trap.assertClean(scenario.name);

    if (screenshotDir) {
      await page.screenshot({ path: `${screenshotDir}/${scenario.name}.png` });
    }

    return {
      name: scenario.name,
      viewport: scenario.viewport,
      colorScheme: scenario.colorScheme,
      home,
      initialMovies,
      appendedMovies,
      uniqueMovieIds,
      seriesCount,
      episodeCount,
      detailMetrics,
      a11y,
    };
  } finally {
    await context.close();
  }
}

async function runRecoveryScenario(browser, baseUrl) {
  const context = await browser.newContext({ viewport: { width: 1024, height: 768 }, colorScheme: 'dark' });
  const page = await context.newPage();
  let outage = true;
  let outageCalls = 0;
  let recoveryCalls = 0;
  const trap = createErrorTrap(page, {
    allowResponse: (response) => outage && response.status() === 503 && response.url().includes('/browse/home'),
    allowConsole: (text) => outage && text.startsWith('Failed to load resource') && text.includes('503'),
  });
  await page.route('**/browse/home*', async (route) => {
    try {
      if (outage) {
        await route.fulfill({
          status: 503,
          contentType: 'application/json',
          body: JSON.stringify({ detail: 'simulated catalog outage' }),
        });
        outageCalls += 1;
      } else {
        await route.continue();
        recoveryCalls += 1;
      }
    } catch (_error) {
      await route.abort().catch(() => {});
    }
  });
  await page.route('**/integrations/jellyfin/register', (route) => route.fulfill({
    status: 200,
    contentType: 'application/json',
    body: JSON.stringify({ ok: true }),
  }));
  try {
    await page.goto(`${baseUrl}/ui`, { waitUntil: 'domcontentloaded' });
    await page.locator('#jellyfinOpenBtn').waitFor({ state: 'visible', timeout: 15000 });
    await page.locator('#jellyfinOpenBtn').click();
    await page.waitForFunction(() => {
      const shell = document.querySelector('#jellyfinShell');
      const label = document.querySelector('#jfConnectionLabel');
      const unavailable = document.querySelector('.jfUnavailable');
      return !!shell?.classList.contains('jfOffline')
        && !!unavailable
        && String(label?.textContent || '').trim().startsWith('Unavailable');
    });
    check(outageCalls >= 1, 'recovery: simulated /browse/home outage handler did not run');
    outage = false;
    await page.locator('.jfReconnectInline').click();
    await waitForHomeRows(page);
    check(recoveryCalls >= 1, 'recovery: /browse/home recovery route did not run after reconnect');
    const homeCalls = outageCalls + recoveryCalls;
    check(homeCalls >= 2, `recovery: expected at least 2 /browse/home calls, got ${homeCalls}`);
    await assertConnectedState(page, 'offline-recovery');
    const home = await verifyHomeRows(page, 'offline-recovery');
    trap.assertClean('offline-recovery');
    return {
      name: 'offline-recovery',
      outageCalls,
      recoveryCalls,
      homeCalls,
      recoveredRows: await page.locator('.jfRow').count(),
      home,
    };
  } finally {
    await context.close();
  }
}

async function runNoContinueWatchingScenario(browser, baseUrl) {
  const context = await browser.newContext({ viewport: { width: 1280, height: 800 }, colorScheme: 'dark' });
  const page = await context.newPage();
  const trap = createErrorTrap(page);
  let homeCalls = 0;
  await page.route('**/browse/home*', async (route) => {
    homeCalls += 1;
    try {
      const response = await route.fetch();
      const body = await response.json();
      const filteredRows = Array.isArray(body.rows)
        ? body.rows.filter((row) => !String(row?.id || '').startsWith('continue_watching'))
        : [];
      await route.fulfill({
        status: response.status(),
        json: { ...body, rows: filteredRows },
      });
    } catch (_error) {
      // Initial boot /browse/home can be aborted when opening the shell starts a fresh load.
      await route.abort().catch(() => {});
    }
  });
  try {
    await page.goto(`${baseUrl}/ui`, { waitUntil: 'domcontentloaded' });
    await page.locator('#jellyfinOpenBtn').waitFor({ state: 'visible', timeout: 15000 });
    await page.locator('#jellyfinOpenBtn').click();
    await page.locator('#jellyfinShell:not(.hidden)').waitFor();
    await waitForHomeRows(page);
    check(homeCalls >= 1, 'no-continue-watching: /browse/home route handler did not run');
    await assertConnectedState(page, 'no-continue-watching');
    const home = await verifyHomeRows(page, 'no-continue-watching');
    check(
      home.continueWatchingRows.length === 0,
      `no-continue-watching: expected no continue-watching rows, found ${home.continueWatchingRows.join(', ')}`,
    );
    trap.assertClean('no-continue-watching');
    return {
      name: 'no-continue-watching',
      homeCalls,
      home,
    };
  } finally {
    await context.close();
  }
}

async function main() {
  const wsEndpoint = option('ws', 'ws://10.55.55.98:3000/');
  const baseUrl = option('base', 'http://10.55.55.2:8787').replace(/\/$/, '');
  const screenshotDir = option('screenshots', '');
  const scenarios = [
    { name: 'phone-dark', viewport: { width: 390, height: 844 }, colorScheme: 'dark', mobile: true },
    { name: 'desktop-light', viewport: { width: 1440, height: 1000 }, colorScheme: 'light', mobile: false },
  ];
  const { chromium } = require('playwright');
  const browser = option('local', '0') === '1' || wsEndpoint === 'launch'
    ? await chromium.launch({ headless: true })
    : await chromium.connect(wsEndpoint);
  try {
    const results = [];
    for (const scenario of scenarios) {
      results.push(await runScenario(browser, baseUrl, scenario, screenshotDir));
    }
    results.push(await runRecoveryScenario(browser, baseUrl));
    results.push(await runNoContinueWatchingScenario(browser, baseUrl));
    process.stdout.write(`${JSON.stringify({ ok: true, wsEndpoint, baseUrl, results }, null, 2)}\n`);
  } finally {
    await browser.close();
  }
}

if (require.main === module) {
  main().catch((error) => {
    process.stderr.write(`Jellyfin UI smoke failed: ${error.stack || error}\n`);
    process.exit(1);
  });
}

module.exports = {
  CURRENT_HOME_ROW_IDS,
  CONTINUE_WATCHING_ROW_IDS,
  assertHomeRowSemantics,
  extractSearchQuery,
  createErrorTrap,
};
