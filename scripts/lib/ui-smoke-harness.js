'use strict';

// Shared helpers for the Playwright smoke scripts that run in CI against the
// hermetic server started by scripts/run-ui-smoke-suite.sh. The older
// per-feature scripts predate this and carry their own copies.

const { chromium } = require('playwright');

function option(name, fallback) {
  const prefix = `--${name}=`;
  const arg = process.argv.find((value) => value.startsWith(prefix));
  if (arg) return arg.slice(prefix.length);
  return process.env[name.toUpperCase().replaceAll('-', '_')] || fallback;
}

function check(condition, message) {
  if (!condition) throw new Error(message);
}

async function launch() {
  const ws = option('ws', '');
  if (ws) return chromium.connect(ws);
  return chromium.launch({ headless: true });
}

// Fail-closed error trap: any uncaught page exception, console.error, failed
// request or 5xx response is recorded. 4xx responses are legitimate in many
// flows (401 challenge, 409 not-playing), so only 5xx counts; the browser's
// generic "Failed to load resource" console line is skipped because the
// response listener below already reports the status with its URL.
function trapErrors(page, { ignore = [] } = {}) {
  const errors = [];
  const ignored = (text) => ignore.some((needle) => text.includes(needle));
  page.on('pageerror', (error) => errors.push(`pageerror: ${error.message}`));
  page.on('console', (message) => {
    if (message.type() !== 'error') return;
    const text = message.text();
    if (text.startsWith('Failed to load resource')) return;
    if (!ignored(text)) errors.push(`console.error: ${text}`);
  });
  page.on('requestfailed', (request) => {
    const reason = String(request.failure()?.errorText || 'unknown');
    if (reason.includes('ERR_ABORTED')) return;
    const text = `requestfailed: ${reason} ${request.url()}`;
    if (!ignored(text)) errors.push(text);
  });
  page.on('response', (response) => {
    if (response.status() < 500) return;
    const text = `http ${response.status()}: ${response.url()}`;
    if (!ignored(text)) errors.push(text);
  });
  return {
    errors,
    assertClean(label) {
      check(errors.length === 0, `${label}: browser errors:\n  ${errors.join('\n  ')}`);
    },
  };
}

async function api(base, path, init) {
  const response = await fetch(`${base}${path}`, init);
  const text = await response.text();
  let json = null;
  try { json = JSON.parse(text); } catch (_e) { /* non-JSON body */ }
  return { status: response.status, ok: response.ok, json, text };
}

function postJson(base, path, body) {
  return api(base, path, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body || {}),
  });
}

// Runs `scenario(browser)` and turns a rejection into a non-zero exit.
function main(name, scenario) {
  (async () => {
    const browser = await launch();
    try {
      const result = await scenario(browser);
      process.stdout.write(`${JSON.stringify({ ok: true, name, result }, null, 2)}\n`);
    } finally {
      await browser.close();
    }
  })().catch((error) => {
    process.stderr.write(`${name} failed: ${error.stack || error}\n`);
    process.exit(1);
  });
}

module.exports = { option, check, launch, trapErrors, api, postJson, main };
