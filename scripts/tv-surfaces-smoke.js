#!/usr/bin/env node
'use strict';

// Browser smoke for the TV-facing pages: /idle (clock, date, locale, QR,
// weather) and /x11/overlay (realtime connection, client_state report, toast).
//
// Runs against the hermetic server from scripts/run-ui-smoke-suite.sh. It
// changes TV locale/clock/QR settings and restores them on exit; weather and
// host URLs are served from fixtures so no outbound network is needed.

const { option, check, trapErrors, api, postJson, main } = require('./lib/ui-smoke-harness');
const { execFileSync } = require('node:child_process');
const path = require('node:path');

const BASE = option('base', 'http://127.0.0.1:8787').replace(/\/$/, '');
const TV = { width: 1920, height: 1080 };

const WEEKDAYS = {
  en: /(Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday)/,
  es: /(lunes|martes|miércoles|jueves|viernes|sábado|domingo)/i,
  de: /(Montag|Dienstag|Mittwoch|Donnerstag|Freitag|Samstag|Sonntag)/,
};

const WEATHER = {
  current: { temperature_2m: 72.4, apparent_temperature: 70.1, wind_speed_10m: 6.2, weather_code: 0, is_day: 1 },
  daily: {
    time: ['2026-12-03', '2026-12-04', '2026-12-05'],
    weather_code: [0, 3, 61],
    temperature_2m_max: [75, 68, 61],
    temperature_2m_min: [55, 52, 48],
    precipitation_probability_max: [0, 10, 70],
    wind_speed_10m_max: [8, 9, 14],
  },
};

const HOST_URLS = {
  urls: ['http://192.168.1.50:8787/ui'],
  public_urls: ['http://192.168.1.50:8787/ui'],
  primary: 'http://192.168.1.50:8787/ui',
};

async function mockTvNetwork(page) {
  await page.route('**/x11/host_urls', (route) => route.fulfill({ json: HOST_URLS }));
  await page.route('**/api.open-meteo.com/**', (route) => route.fulfill({ json: WEATHER }));
  await page.route('**/idle/weather*', (route) => route.fulfill({ json: WEATHER }));
}

async function setTv(settings) {
  const res = await postJson(BASE, '/settings', settings);
  check(res.ok, `POST /settings ${JSON.stringify(settings)} failed (${res.status})`);
}

async function idleScenarios(browser) {
  const results = [];
  const cases = [
    { locale: 'en', clock: '12h' },
    { locale: 'es', clock: '24h' },
    { locale: 'de', clock: '24h' },
  ];
  for (const { locale, clock } of cases) {
    const label = `idle/${locale}/${clock}`;
    await setTv({ locale, clock_format: clock });
    const catalog = (await api(BASE, `/static/locales/${locale}.json`)).json || {};
    const context = await browser.newContext({ viewport: TV });
    const page = await context.newPage();
    const trap = trapErrors(page);
    try {
      await mockTvNetwork(page);
      await page.goto(`${BASE}/idle`, { waitUntil: 'domcontentloaded' });
      const timeRe = clock === '24h' ? /^\d{2}:\d{2}$/ : /^\d{1,2}:\d{2}\s?(AM|PM)$/i;
      await page.waitForFunction(([src, flags]) => new RegExp(src, flags)
        .test((document.querySelector('#clock')?.textContent || '').trim()), [timeRe.source, timeRe.flags], { timeout: 15000 })
        .catch(async () => { throw new Error(`${label}: clock "${await page.locator('#clock').textContent()}" does not match ${timeRe}`); });
      await page.waitForFunction((code) => document.documentElement.lang === code, locale, { timeout: 15000 });
      const date = (await page.locator('#date').textContent()).trim();
      check(WEEKDAYS[locale].test(date), `${label}: date "${date}" is not in ${locale}`);
      const idleCopy = catalog['tv.idle.status_idle'];
      if (idleCopy) {
        await page.waitForFunction((copy) => document.querySelector('#now')?.textContent.trim() === copy, idleCopy, { timeout: 15000 })
          .catch(async () => { throw new Error(`${label}: status line "${await page.locator('#now').textContent()}" is not "${idleCopy}"`); });
      }
      await page.waitForFunction(() => document.querySelector('#weatherHeroPanel .weatherTemp'), null, { timeout: 15000 });
      check(/72\s*°F/.test(await page.locator('#weatherHeroPanel .weatherTemp').first().textContent()), `${label}: mocked weather temperature not rendered`);
      check(await page.locator('#forecastStrip .weatherDay').count() >= 1, `${label}: forecast days not rendered`);
      trap.assertClean(label);
      results.push({ label, clock: (await page.locator('#clock').textContent()).trim(), date });
    } finally {
      await context.close();
    }
  }
  return results;
}

async function idleQr(browser) {
  const label = 'idle/qr';
  await setTv({ locale: 'auto', clock_format: 'auto', idle_qr_enabled: true, idle_qr_size: 168 });
  const context = await browser.newContext({ viewport: TV });
  const page = await context.newPage();
  const trap = trapErrors(page);
  try {
    await mockTvNetwork(page);
    await page.goto(`${BASE}/idle`, { waitUntil: 'domcontentloaded' });
    await page.locator('#idleQrWrap:not(.hidden)').waitFor({ timeout: 15000 });
    check((await page.locator('#idleQrImg').getAttribute('src')).includes('/qr/connect.svg'), `${label}: QR image does not point at /qr/connect.svg`);
    check((await page.locator('#idleQrLabel').textContent()).includes('192.168.1.50:8787'), `${label}: QR label lost the host URL`);
    const widthAt = () => page.locator('#idleQrImg').evaluate((el) => Math.round(el.getBoundingClientRect().width));
    const before = await widthAt();
    await setTv({ idle_qr_size: 260 });
    // The page re-reads settings on a 4s cadence; no reload.
    await page.waitForFunction((was) => Math.round(document.querySelector('#idleQrImg').getBoundingClientRect().width) > was + 40, before, { timeout: 15000 })
      .catch(async () => { throw new Error(`${label}: QR size stayed ${await widthAt()}px after idle_qr_size=260 (was ${before}px)`); });
    await setTv({ idle_qr_enabled: false });
    await page.locator('#idleQrWrap.hidden').waitFor({ state: 'attached', timeout: 15000 });
    trap.assertClean(label);
    return { before, grown: true, hiddenWhenDisabled: true };
  } finally {
    await context.close();
    await setTv({ idle_qr_enabled: true, idle_qr_size: 168 });
  }
}

async function idlePointer(browser) {
  // The smoke server runs without a display. Render with a short-lived owner
  // in a separate process so the fixture cannot dismiss a real display.
  const { html, token } = JSON.parse(execFileSync(process.env.PYTHON || 'python3', ['-c', `
import json
from fastapi import Request
from relaytv_app import api_auth, config, routes
token = api_auth.issue_dismiss_token("idle_browser")
request = Request({"type": "http", "client": ("127.0.0.1", 1),
                   "headers": [(b"host", f"127.0.0.1:{config.server_port()}".encode()),
                               (b"sec-fetch-dest", b"document")],
                   "query_string": b"kiosk=1"})
print(json.dumps({"html": routes.idle_page(request).body.decode(), "token": token}))
`], {
    encoding: 'utf8',
    env: { ...process.env, PYTHONPATH: path.resolve(__dirname, '../app'),
      RELAYTV_QT_CURSOR_MODE: 'autohide', RELAYTV_QT_CURSOR_AUTOHIDE_MS: '800' },
  }));
  const context = await browser.newContext({ viewport: TV });
  const page = await context.newPage();
  const trap = trapErrors(page);
  const requests = [];
  try {
    await mockTvNetwork(page);
    await page.route(`${BASE}/idle?kiosk=1`, (route) => route.fulfill({ contentType: 'text/html', body: html }));
    await page.route('**/x11/overlay/dismiss', (route) => {
      requests.push(route.request());
      return route.fulfill({ status: requests.length === 1 ? 409 : 200, json: {} });
    });
    await page.goto(`${BASE}/idle`, { waitUntil: 'domcontentloaded' });
    const button = page.locator('#idleDismissBtn');
    const cursor = () => page.locator('body').evaluate((el) => getComputedStyle(el).cursor);
    await page.mouse.move(200, 200);
    check(await button.isHidden() && await cursor() !== 'none', 'idle preview owns the pointer');
    await page.goto(`${BASE}/idle?kiosk=1`, { waitUntil: 'domcontentloaded' });
    check(await button.isHidden() && await cursor() === 'none', 'kiosk cursor visible on load');
    await page.mouse.move(300, 300, { steps: 3 });
    await button.waitFor({ state: 'visible', timeout: 2000 });
    check(await cursor() !== 'none' && await button.getAttribute('tabindex') === '0', 'kiosk did not wake');
    await button.waitFor({ state: 'hidden', timeout: 3000 });
    check(await cursor() === 'none' && await button.getAttribute('tabindex') === '-1'
      && await button.getAttribute('aria-hidden') === 'true', 'kiosk did not hide after inactivity');
    for (const status of [409, 200]) {
      await page.mouse.move(400, 300);
      const reply = page.waitForResponse(`${BASE}/x11/overlay/dismiss`, { timeout: 4000 });
      await button.click({ timeout: 3000 });
      check((await reply).status() === status && await button.isHidden(), 'dismiss failed to hide');
    }
    check(requests.length === 2 && requests.every((r) => r.method() === 'POST'
      && r.headers()['x-relaytv-dismiss-token'] === token), 'unexpected kiosk dismiss request');
    trap.assertClean('idle pointer');
    return { autohide: true, retry: true };
  } finally {
    await context.close();
  }
}

async function x11Overlay(browser) {
  const label = 'x11/overlay';
  await setTv({ locale: 'auto', clock_format: 'auto' });
  const context = await browser.newContext({ viewport: TV });
  const page = await context.newPage();
  const trap = trapErrors(page);
  try {
    const clientState = page.waitForRequest((r) => new URL(r.url()).pathname === '/x11/overlay/client_state' && r.method() === 'POST', { timeout: 20000 });
    await page.goto(`${BASE}/x11/overlay`, { waitUntil: 'domcontentloaded' });
    const report = await clientState;
    check(report.postDataJSON().state, `${label}: client_state POST carried no state`);

    // The overlay only receives pushes once its realtime subscription is up,
    // and a toast sent earlier is not replayed, so resend until one lands.
    let title = '';
    let rendered = false;
    for (let attempt = 1; attempt <= 6 && !rendered; attempt += 1) {
      title = `Smoke toast ${attempt} ${Date.now()}`;
      const sent = await postJson(BASE, '/overlay', { title, text: 'Smoked glass body', duration: 20 });
      check(sent.ok, `${label}: POST /overlay failed (${sent.status}): ${sent.text}`);
      rendered = await page.waitForFunction((needle) => Array.from(document.querySelectorAll('#toasts .toast'))
        .some((el) => el.textContent.includes(needle)), title, { timeout: 4000 }).then(() => true, () => false);
    }
    check(rendered, `${label}: no toast rendered after 6 pushes; toasts=${await page.locator('#toasts').innerHTML()}`);
    const toast = page.locator('#toasts .toast', { hasText: title }).first();
    check((await toast.textContent()).includes('Smoked glass body'), `${label}: toast lost its body text`);
    trap.assertClean(label);
    return { title };
  } finally {
    await context.close();
  }
}

async function overlayPlayback(browser) {
  const context = await browser.newContext({ viewport: TV });
  const page = await context.newPage();
  const trap = trapErrors(page);
  try {
    await mockTvNetwork(page);
    let socket;
    let sequence = 0;
    const send = (event, data) => socket.send(JSON.stringify({
      version:1, event, sequence:sequence++, timestamp:Date.now() / 1000, data,
    }));
    await page.routeWebSocket('**/x11/overlay/ws', (route) => {
      socket = route;
      send('hello', {protocol_version:1, heartbeat_sec:5});
      send('playback_state', {state:{state:'idle', idle_dashboard_enabled:true}});
    });
    await page.goto(`${BASE}/x11/overlay`, { waitUntil: 'domcontentloaded' });
    const frame = page.frameLocator('.idleFrame');
    await frame.locator('#clock').waitFor();
    await frame.locator('body').dispatchEvent('mousemove', { clientX: 200, clientY: 200, bubbles: true });
    check(await frame.locator('#idleDismissBtn').isHidden()
      && await frame.locator('body').evaluate((el) => getComputedStyle(el).cursor !== 'none'),
    'idle iframe took pointer ownership from Qt');
    const initialUrl = await frame.locator('html').evaluate(() => location.href);
    send('playback_state', {state:{state:'paused', idle_dashboard_enabled:true}});
    await page.waitForFunction(() => document.querySelector('.idleFrame')?.contentDocument?.URL === 'about:blank');

    await setTv({locale:'de', clock_format:'24h'});
    send('playback_state', {state:{state:'closed', idle_dashboard_enabled:true}});
    await frame.locator('html[lang="de"] #clock').waitFor();
    check(await frame.locator('html').evaluate(() => location.href) !== initialUrl, 'overlay did not reload the dashboard after playback');
    send('playback_state', {state:{state:'closed', idle_dashboard_enabled:false}});
    await page.waitForFunction(() => document.querySelector('.idleFrame')?.contentDocument?.URL === 'about:blank');
    trap.assertClean('overlay playback');
    return { unloadedOnPause: true, freshSettingsOnReturn: true, unloadedWhenDisabled: true };
  } finally {
    await context.close();
  }
}

main('tv-surfaces-smoke', async (browser) => {
  const original = (await api(BASE, '/settings')).json || {};
  try {
    return {
      idle: await idleScenarios(browser),
      pointer: await idlePointer(browser),
      qr: await idleQr(browser),
      overlay: await x11Overlay(browser),
      playback: await overlayPlayback(browser),
    };
  } finally {
    await setTv({
      locale: original.locale || 'auto',
      clock_format: original.clock_format || 'auto',
      idle_qr_enabled: original.idle_qr_enabled !== false,
      idle_qr_size: original.idle_qr_size || 168,
    });
  }
});
