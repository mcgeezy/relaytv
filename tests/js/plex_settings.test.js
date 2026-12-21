'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const source = fs.readFileSync(
  path.join(__dirname, '../../app/relaytv_app/static/ui/app.js'),
  'utf8',
);

function fixture(){
  const elements = new Map();
  function element(id){
    if (!elements.has(id)) {
      const classes = new Set();
      const attributes = new Map();
      elements.set(id, {
        value: '', checked: false, textContent: '', disabled: false, href: '#',
        classList: {
          add: (...names) => names.forEach(name => classes.add(name)),
          remove: (...names) => names.forEach(name => classes.delete(name)),
          contains: name => classes.has(name),
          toggle: (name, on) => on ? classes.add(name) : classes.delete(name),
        },
        setAttribute: (name, value) => attributes.set(name, value),
        getAttribute: name => attributes.get(name),
        addEventListener(){},
      });
    }
    return elements.get(id);
  }
  const markup = fs.readFileSync(
    path.join(__dirname, '../../app/relaytv_app/static/ui/index.html'),
    'utf8',
  );
  for (const match of markup.matchAll(/id="((?:set|settings)[^"]+)"/g)) element(match[1]);
  const requests = [];
  const responses = new Map([
    ['/integrations/plex/auth/start', {flow_id:'flow-1', link_url:'https://app.plex.tv/auth#?code=abc'}],
    ['/integrations/plex/auth/poll', {linked:true}],
    ['/integrations/plex/auth/cancel', {cancelled:true}],
    ['/integrations/plex/disconnect', {linked:false}],
    ['/integrations/plex/server', {server:{machine_id:'server-1'}}],
    ['/integrations/plex/test', {reachable:true, version:'1.43.3'}],
    ['/settings', {ok:true}],
  ]);
  const responseMeta = new Map();
  const alerts = [];
  const context = vm.createContext({
    document: {getElementById: id => elements.get(id) || null},
    window: {addEventListener(){}, relaytvSeerr:null},
    openSettings(){}, closeSettings(){}, loadSettingsUi: async() => {},
    syncJellyfinAuthModeUi(){}, syncSeerrRequestModeUi(){},
    jellyfinCredentialsError: () => '',
    SETTINGS_TV_CONTROL_BASELINE: {}, WEATHER_LOCATION_STATE: {},
    collectIdlePanelSettings: () => ({}),
    alert(message){ alerts.push(message); },
    fetch: async(url, options={}) => {
      requests.push({url, body: options.body ? JSON.parse(options.body) : null});
      const body = responses.get(url) || {};
      const meta = responseMeta.get(url) || {};
      return {
        ok: meta.ok !== false,
        status: Number(meta.status || 200),
        json:async() => body,
      };
    },
  });
  const helperStart = source.indexOf('let __plexLinkFlowId');
  vm.runInContext(
    source.slice(helperStart, source.indexOf('async function loadSettingsUi()', helperStart)),
    context,
  );
  const bindStart = source.indexOf('function bindSettingsUi()');
  vm.runInContext(source.slice(bindStart, source.indexOf('// Consume the', bindStart)), context);
  context.__settingsBaseline = {};
  vm.runInContext('bindSettingsUi()', context);
  return {element, requests, context, responses, responseMeta, alerts};
}

test('Plex link start exposes the official authorization URL and polls its flow', async() => {
  const f = fixture();

  await f.element('setPlexLinkBtn').onclick();
  await f.element('setPlexPollBtn').onclick();

  assert.equal(f.element('setPlexLinkUrl').href, '#');
  assert.equal(f.requests[0].url, '/integrations/plex/auth/start');
  assert.deepEqual(f.requests[1], {
    url:'/integrations/plex/auth/poll',
    body:{flow_id:'flow-1'},
  });
  assert.match(f.element('setPlexApplyResult').textContent, /account linked/i);
});

test('Apply Plex selects the server before applying restart-sensitive settings', async() => {
  const f = fixture();
  f.element('setPlexEnabled').checked = true;
  f.element('setPlexServer').value = 'server-1';
  f.element('setPlexPlaybackMode').value = 'transcode';
  f.element('setPlexMaxBitrate').value = '8000';

  const result = await f.element('setPlexApplyBtn').onclick();

  assert.equal(result, true);
  assert.deepEqual(f.requests, [
    {url:'/integrations/plex/server', body:{machine_id:'server-1'}},
    {url:'/settings', body:{plex_enabled:true, plex_playback_mode:'transcode', plex_max_bitrate:8000, apply_now:true}},
  ]);
  assert.match(f.element('setPlexApplyResult').textContent, /settings applied/i);
});

test('Apply Plex reports a playback restart failure', async() => {
  const f = fixture();
  f.element('setPlexEnabled').checked = true;
  f.element('setPlexServer').value = '';
  f.responses.set('/settings', {ok:true, apply_performed:true, apply_succeeded:false});

  const result = await f.element('setPlexApplyBtn').onclick();

  assert.equal(result, false);
  assert.match(f.element('setPlexApplyResult').textContent, /could not be restarted/i);
  assert.equal(f.element('setPlexApplyResult').classList.contains('err'), true);
});

test('main Settings save applies a changed Plex server selection', async() => {
  const f = fixture();
  f.element('setPlexEnabled').checked = true;
  f.element('setPlexServer').setAttribute('data-selected-machine-id', 'server-old');
  f.element('setPlexServer').value = 'server-new';
  f.element('setPlexPlaybackMode').value = 'direct';
  f.element('setPlexMaxBitrate').value = '12000';

  await f.element('settingsSaveBtn').onclick();

  assert.deepEqual(f.requests[0], {
    url:'/integrations/plex/server',
    body:{machine_id:'server-new'},
  });
  assert.equal(f.requests[1].url, '/settings');
  assert.equal(f.requests[1].body.plex_enabled, true);
  assert.equal(f.requests[1].body.plex_playback_mode, 'direct');
  assert.equal(f.requests[1].body.plex_max_bitrate, 12000);
});

test('main Settings surfaces an active Plex lifecycle conflict', async() => {
  const f = fixture();
  f.responses.set('/settings', {
    detail:{code:'plex_playback_active', message:'Stop Plex playback before disabling Plex'},
  });
  f.responseMeta.set('/settings', {ok:false, status:409});

  await f.element('settingsSaveBtn').onclick();

  assert.deepEqual(f.alerts, []);
  assert.equal(f.element('settingsErrorBanner').classList.contains('hidden'), false);
  assert.equal(f.element('settingsErrorText').textContent, 'Stop Plex playback before disabling Plex');
});
