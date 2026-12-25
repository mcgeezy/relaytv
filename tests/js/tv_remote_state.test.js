// SPDX-License-Identifier: GPL-3.0-only
'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const ui = name => fs.readFileSync(path.join(__dirname, '../../app/relaytv_app/static/ui', name), 'utf8');
const script = ui('tv_remote_state.js');
const idle = {state:'idle', playing:false, paused:false, queue_length:0, has_now_playing:false,
  transition_in_progress:false, transitioning_between_items:false};
const on = {
  cec_monitor_enabled:true,
  cec_controller:{availability:{available:true}, running:true, logical_addr:'4', phys_addr:'2100'},
  tv_power_state:'on', tv_power_age_sec:0, tv_power_fresh:true,
  active_source_phys_addr:'2100', active_source_age_sec:0, active_source_fresh:true,
};
const standby = {...on, tv_power_state:'standby'};
const controller = patch => ({...on, cec_controller:{...on.cec_controller, ...patch}});
const flush = () => new Promise(resolve => setImmediate(resolve));

// Each request stays open until the test releases it. Ignore abort on purpose:
// a transport may already have handed off the response to response.json().
function setup({hidden = false, fallback = false, shared = false} = {}){
  let now = 100000;
  let nextId = 0;
  const timers = new Map();
  const calls = [];
  const updates = [];
  const document = Object.assign(new EventTarget(), {hidden});
  const get = (url, options, timeout) => new Promise((resolve, reject) => {
    calls.push({url, options, timeout, resolve, reject});
  });
  const sandbox = {
    document, AbortController, Date:{now:() => now},
    setTimeout(callback, ms){
      timers.set(++nextId, {at:now + ms, callback});
      return nextId;
    },
    clearTimeout(id){ timers.delete(id); },
  };
  sandbox.window = sandbox;
  if (shared) {
    sandbox.fetch = get;
    vm.runInNewContext(ui('api_client.js'), sandbox);
    const helper = ui('app.js').match(/^function _fetchWithTimeout\([\s\S]*?^}/m);
    assert.ok(helper);
    vm.runInNewContext(helper[0], sandbox);
  } else {
    sandbox[fallback ? 'fetch' : '_fetchWithTimeout'] = get;
  }
  vm.runInNewContext(script, sandbox);
  const state = sandbox.RelayTVRemoteState.create(value => updates.push({...value}));
  return {
    state, sandbox, timers, calls, updates,
    current:() => ({...state.current()}),
    jump(ms){ now += ms; },
    // Run timer callbacks in time order without waiting on a blocked fetch.
    async advance(ms){
      const end = now + ms;
      for (;;) {
        const due = [...timers].sort((a, b) => a[1].at - b[1].at)[0];
        if (!due || due[1].at > end) break;
        now = Math.max(now, due[1].at);
        timers.delete(due[0]);
        due[1].callback();
        await flush();
      }
      now = end;
    },
    hidden(value){
      document.hidden = value;
      document.dispatchEvent(new Event('visibilitychange'));
    },
    async blockBody(){
      let body;
      calls.at(-1).resolve({ok:true, json:() => new Promise((resolve, reject) => {
        body = {resolve, reject};
      })});
      await flush();
      assert.ok(body, 'the fetch returned and response.json() is pending');
      return body;
    },
    async reply(status){
      calls.at(-1).resolve({ok:true, json:async () => status});
      await flush();
    },
    async reload(status){
      state.refresh();
      await this.reply(status);
    },
  };
}

test('only effective monitoring and usable hardware reveal the remote, with slow rediscovery', async () => {
  const h = setup();
  h.state.playback(idle);
  for (const status of [{...on, cec_monitor_enabled:false}, {...on, cec_monitor_enabled:undefined},
    controller({availability:{available:false}}), controller({availability:{available:1}})]) {
    await h.reply(status);
    assert.equal(h.current().visibility, 'hidden');
    assert.equal(h.current().tile, 'close');
    const count = h.calls.length;
    await h.advance(59999);
    assert.equal(h.calls.length, count);
    await h.advance(1);
    assert.equal(h.calls.length, count + 1);
  }
  await h.reply(on);
  assert.equal(h.current().visibility, 'ready');
  await h.reload({...on, cec_monitor_enabled:false});
  await h.reload(standby);
  assert.equal(h.current().visibility, 'ready', 'settings changes bypass slow discovery');
});

test('registration gates commands independently of TV observations', async () => {
  const h = setup();
  h.state.playback(idle);
  await h.reply(controller({running:false}));
  for (const logical_addr of ['', '0', 'f', '44', 'A', 4, null, 'a\n']) {
    assert.equal(h.current().visibility, 'connecting');
    assert.equal(h.current().tile, 'disabled');
    await h.advance(5000);
    await h.reply(controller({logical_addr}));
  }
  assert.equal(h.current().visibility, 'connecting');
  await h.reload({...controller({logical_addr:'e', phys_addr:''}), tv_power_state:'unknown', active_source_fresh:false});
  assert.deepEqual(h.current(), {visibility:'ready', tile:'disabled', power:'unknown', source:'', ours:'', input:'unknown', active:false});
  await h.reload(on);
  await h.advance(5000);
  await h.reply(controller({running:false}));
  assert.equal(h.current().visibility, 'connecting');
  h.state.playback({paused:true});
  assert.equal(h.current().tile, 'close');
  await h.advance(5000);
  await h.reply(on);
  assert.equal(h.current().visibility, 'ready');
});

test('match a valid complete input path, including downstream switches, before offering standby', async () => {
  const h = setup();
  h.state.playback(idle);
  await h.reply({...controller({phys_addr:'2A00'}), active_source_phys_addr:'2a00'});
  assert.deepEqual(h.current(), {visibility:'ready', tile:'standby', power:'on', source:'2a00', ours:'2a00', input:'own', active:false});
  for (const address of ['2000', '2200', '0000']) {
    await h.reload({...on, active_source_phys_addr:address});
    assert.equal(h.current().source, address);
    assert.equal(h.current().input, 'other');
    assert.equal(h.current().tile, 'disabled');
  }
  for (const address of ['0000', 'ffff', '1020', '100', 'x100', 2100, null]) {
    await h.reload({...controller({phys_addr:address}), active_source_phys_addr:address});
    assert.equal(h.current().ours, '');
    assert.equal(h.current().source, address === '0000' ? address : '');
    assert.equal(h.current().input, 'unknown');
    assert.equal(h.current().tile, 'disabled');
  }
  await h.reload({...standby, active_source_fresh:false});
  assert.equal(h.current().tile, 'wake');
});

test('the effective address overrides detection, even when it rules out an input target', async () => {
  const h = setup();
  h.state.playback(idle);
  const effective = controller({effective_phys_addr:'3A00'});
  await h.reply(effective);
  assert.equal(h.current().ours, '3a00');
  assert.equal(h.current().input, 'other');
  assert.equal(h.current().tile, 'disabled');
  await h.reload({...effective, active_source_phys_addr:'3a00'});
  assert.equal(h.current().tile, 'standby');
  for (const effective_phys_addr of ['', null, 'ffff', '1020']) {
    await h.reload(controller({effective_phys_addr}));
    assert.equal(h.current().visibility, 'ready');
    assert.equal(h.current().ours, '');
    assert.equal(h.current().input, 'unknown');
    assert.equal(h.current().tile, 'disabled');
  }
  await h.reload(on);
  assert.equal(h.current().ours, '2100', 'older controller without the effective field');
  assert.equal(h.current().tile, 'standby');
});

test('a shortcut needs unambiguous idle or closed playback and an empty queue', async () => {
  const h = setup();
  await h.reply(on);
  assert.equal(h.current().tile, 'disabled');
  for (const st of [null, {}, {queue:[]}, {state:'idle'},
    {...idle, paused:undefined}, {...idle, playing:undefined}, {...idle, queue_length:undefined},
    {...idle, queue_length:1, queue:[]}, {...idle, queue:[{}]}, {...idle, queue_length:null},
    {...idle, playback_telemetry_freshness:'stale'}]) {
    h.state.playback(st);
    assert.equal(h.current().tile, 'disabled', JSON.stringify(st));
  }
  h.state.playback({...idle, queue_length:undefined, queue:[]});
  assert.equal(h.current().tile, 'standby');
  h.state.playback({...idle, state:'closed', playback_runtime_state:'closed', has_now_playing:true,
    now_playing:{closed:true, resume_pos:170}});
  assert.equal(h.current().tile, 'standby');
  await h.reload(standby);
  assert.equal(h.current().tile, 'wake');
  for (const st of [{playing:true}, {paused:true}, {state:'playing'}, {state:'paused'},
    {...idle, paused:true}, {...idle, playback_runtime_state:'playing'}]) {
    h.state.playback(st);
    assert.equal(h.current().active, true);
    assert.equal(h.current().tile, 'close');
  }
});

test('Close remains available to cancel a stalled start or queue handoff before playback begins', async () => {
  const h = setup();
  await h.reply(on);
  for (const patch of [{state:'loading'}, {transition_in_progress:true}, {transitioning_between_items:true},
    {playback_runtime_state:'buffering'}, {playback_runtime_state:'degraded'}, {has_now_playing:true},
    {state:'closed', now_playing:{closed:false}}]) {
    h.state.playback({...idle, ...patch});
    assert.equal(h.current().tile, 'close', JSON.stringify(patch));
    assert.equal(h.current().active, true);
  }
});

test('both fresh flags and finite nonnegative ages are required independently', async () => {
  const h = setup();
  h.state.playback(idle);
  await h.reply({...on, tv_power_state:'in_transition_on_to_standby'});
  assert.equal(h.current().power, 'unknown');
  for (const [fresh, age] of [[false, 0], [1, 0], [undefined, 2], [true, null],
    [true, NaN], [true, -1], [true, '0'], [true, 30], [true, 300]]) {
    await h.reload({...standby, tv_power_fresh:fresh, tv_power_age_sec:age});
    assert.equal(h.current().power, 'unknown');
    assert.equal(h.current().tile, 'disabled');
    await h.reload({...on, active_source_fresh:fresh, active_source_age_sec:age});
    assert.equal(h.current().power, 'on');
    assert.equal(h.current().source, '');
    assert.equal(h.current().tile, 'disabled');
  }
});

test('observations age in flight, before a delayed timer, and while another read is blocked', async () => {
  const h = setup();
  h.state.playback(idle);
  await h.advance(2000);
  await h.reply({...on, tv_power_age_sec:22, active_source_age_sec:27});
  assert.equal(h.current().tile, 'standby');
  h.jump(1000);
  assert.equal(h.updates.at(-1).tile, 'standby');
  assert.equal(h.current().tile, 'disabled', 'the caller can recheck before the browser runs timers');
  await h.advance(0);
  assert.equal(h.updates.at(-1).input, 'unknown');
  assert.equal(h.updates.at(-1).power, 'on');
  await h.advance(4999);
  assert.equal(h.calls.length, 2);
  assert.equal(h.current().power, 'on');
  await h.advance(1);
  assert.equal(h.updates.at(-1).power, 'unknown');
  await h.advance(4000);
  assert.equal(h.updates.at(-1).visibility, 'connecting');
  assert.equal(h.calls.length, 2);
  await h.reply({...standby, tv_power_age_sec:26});
  assert.equal(h.current().power, 'unknown');
});

test('a suspended timer cannot leave an old controller available for manual commands', async () => {
  const h = setup();
  await h.reply(on);
  h.jump(12000);
  assert.equal(h.updates.at(-1).visibility, 'ready');
  assert.equal(h.current().visibility, 'connecting');
  assert.equal(h.current().ours, '');
});

test('a cached rerender cannot renew idle playback, a healthy quiet stream can', async () => {
  const h = setup();
  h.state.playback(idle);
  await h.reply(standby);
  for (let i = 0; i < 2; i++) {
    await h.advance(5000);
    await h.reply(standby);
    h.state.playback(idle);
  }
  assert.equal(h.current().tile, 'wake');
  await h.advance(2000);
  assert.equal(h.updates.at(-1).tile, 'disabled');
  h.sandbox._uiEventHealthy = () => true;
  assert.equal(h.current().tile, 'wake');
  h.sandbox.__lastStatus = {playing:true};
  assert.equal(h.current().tile, 'disabled', 'newer playback has not reached renderStatus yet');
  h.sandbox.__lastStatus = {...idle};
  h.sandbox._uiEventHealthy = () => false;
  h.state.playback(h.sandbox.__lastStatus);
  assert.equal(h.current().tile, 'wake');
});

test('retries network, HTTP and body failures without leaving commands enabled', async () => {
  const h = setup();
  h.state.playback(idle);
  h.calls[0].reject(new Error('offline'));
  await flush();
  assert.equal(h.current().visibility, 'hidden');
  await h.advance(5000);
  await h.reply(on);
  for (const fail of [
    req => req.reject(new Error('offline')),
    req => req.resolve({ok:false, json:async () => on}),
    req => req.resolve({ok:true, json:async () => { throw new Error('bad JSON'); }}),
  ]) {
    assert.equal(h.current().visibility, 'ready');
    await h.advance(5000);
    fail(h.calls.at(-1));
    await flush();
    assert.equal(h.current().visibility, 'connecting');
    assert.equal(h.current().tile, 'disabled');
    assert.equal(h.current().power, 'unknown');
    await h.advance(5000);
    await h.reply(on);
  }
  assert.equal(h.current().visibility, 'ready');
});

for (const fallback of [false, true]) {
  test(`stalled JSON times out within the original read budget (fallback=${fallback})`, async () => {
    const h = setup({fallback});
    await h.advance(4000);
    const body = await h.blockBody();
    await h.advance(999);
    assert.equal(h.calls[0].options.signal.aborted, false);
    await h.advance(1);
    assert.equal(h.calls[0].options.signal.aborted, true);
    await h.advance(5000);
    assert.equal(h.calls.length, 2, 'discovery retries without waiting for the old body');
    await h.reply(standby);
    await h.advance(1000);
    body.resolve(on);
    await flush();
    assert.equal(h.current().power, 'standby');
    await h.advance(4000);
    assert.equal(h.calls.length, 3);
    await h.reply(standby);
    await h.advance(1000);
    assert.equal(h.calls.length, 3, 'late success cannot start another polling loop');
  });
}

test('the shared API client keeps the transport abortable after headers arrive', async () => {
  const h = setup({shared:true});
  const body = await h.blockBody();
  const signal = h.calls[0].options.signal;
  assert.equal(signal.aborted, false);
  await h.advance(5000);
  assert.equal(signal.aborted, true);
  body.reject(new Error('aborted'));
  await h.advance(5000);
  assert.equal(h.calls.length, 2);
});

test('a delayed timeout callback cannot allow a body past the read deadline', async () => {
  const h = setup();
  const body = await h.blockBody();
  h.jump(5001);
  body.resolve(on);
  await flush();
  assert.equal(h.current().visibility, 'hidden');
  await h.advance(5000);
  assert.equal(h.calls.length, 2);
});

test('foreground discovery resumes immediately while a cancelled body is still pending', async () => {
  const h = setup();
  await h.reply(on);
  await h.advance(5000);
  const body = await h.blockBody();
  h.hidden(true);
  assert.equal(h.timers.size, 0);
  h.hidden(false);
  await flush();
  assert.equal(h.calls.length, 3, 'no need to wait for a timeout or body');
  assert.equal(h.calls[1].options.signal.aborted, true);
  await h.reply(standby);
  await h.advance(500);
  body.reject(new Error('old body finally failed'));
  await flush();
  assert.equal(h.current().power, 'standby');
  await h.advance(4500);
  assert.equal(h.calls.length, 4);
  await h.reply(standby);
  await h.advance(500);
  assert.equal(h.calls.length, 4, 'late failure cannot schedule a second poll');
});

test('settings saves coalesce behind a real pending body and discard its result', async () => {
  const h = setup();
  h.state.playback(idle);
  const body = await h.blockBody();
  h.state.refresh();
  h.state.refresh();
  assert.equal(h.calls[0].options.signal.aborted, true);
  assert.equal(h.calls.length, 1);
  await flush();
  assert.equal(h.calls.length, 2, 'settings refresh does not wait for the old body');
  body.resolve(on);
  await flush();
  assert.equal(h.current().visibility, 'hidden');
  await h.reply(standby);
  assert.equal(h.current().tile, 'wake');
  assert.ok(!h.updates.some(m => m.tile === 'standby'));
  h.state.refresh();
  assert.equal(h.current().visibility, 'connecting');
  await h.reply({...on, cec_monitor_enabled:false});
  assert.equal(h.current().visibility, 'hidden');
  await h.advance(15000);
  assert.equal(h.calls.length, 3, 'old poll was cancelled');
});

test('no background discovery, no late commits, and one foreground retry', async () => {
  const h = setup({hidden:true});
  h.state.playback(idle);
  h.state.refresh();
  h.state.afterCommand('refresh');
  await h.advance(60000);
  assert.equal(h.calls.length, 0);
  h.hidden(false);
  assert.equal(h.calls.length, 1);
  await h.reply(on);
  assert.equal(h.current().tile, 'disabled', 'playback aged while hidden');
  h.state.playback({...idle});
  assert.equal(h.current().tile, 'standby');
  await h.advance(5000);
  h.hidden(true);
  assert.equal(h.calls.at(-1).options.signal.aborted, true);
  assert.equal(h.timers.size, 0);
  const n = h.updates.length;
  await h.reply(standby);
  await h.advance(60000);
  assert.equal(h.updates.length, n);
  assert.equal(h.calls.length, 2);
  h.hidden(false);
  assert.equal(h.current().visibility, 'connecting');
  assert.equal(h.calls.length, 3);
  h.hidden(true);
  h.hidden(false);
  assert.equal(h.calls.length, 3);
  h.calls[2].reject(new Error('late failure'));
  await flush();
  assert.equal(h.calls.length, 4);
  await h.reply(standby);
  h.state.playback({...idle});
  assert.equal(h.current().tile, 'wake');
  await h.advance(5000);
  assert.equal(h.calls.length, 5);
});

test('command follow-up uses only passive GETs and supersedes old successes and failures', async () => {
  const h = setup();
  h.state.playback(idle);
  await h.reply(on);
  for (const action of ['volume_down', 'mute', 'volume_up']) h.state.afterCommand(action);
  await h.advance(5000);
  assert.equal(h.calls.length, 2);
  h.state.afterCommand('refresh');
  h.calls[1].reject(new Error('response predates refresh'));
  await flush();
  assert.equal(h.current().visibility, 'ready');
  await h.advance(1499);
  assert.equal(h.calls.length, 2);
  await h.advance(1);
  assert.equal(h.calls.length, 3);
  await h.reply(standby);
  assert.equal(h.current().tile, 'wake');
  await h.advance(5000);
  h.state.afterCommand('wake');
  await h.reply(standby);
  assert.equal(h.current().power, 'unknown');
  assert.equal(h.current().visibility, 'ready');
  await h.advance(1500);
  await h.reply(on);
  assert.equal(h.current().power, 'on');
  h.state.afterCommand('select_input');
  assert.equal(h.current().input, 'unknown');
  assert.equal(h.current().power, 'on');
  await h.advance(1500);
  await h.reply(on);
  h.state.afterCommand('standby');
  assert.equal(h.current().power, 'unknown');
  await h.advance(1500);
  await h.reply(standby);
  assert.equal(h.current().power, 'standby');
  assert.equal(h.calls.length, 7);
  for (const {url, options, timeout} of h.calls) {
    assert.equal(url, '/tv/status');
    assert.equal(options.method || 'GET', 'GET');
    assert.equal(options.cache, 'no-store');
    assert.equal(options.body, undefined);
    assert.equal(timeout, 0, 'the state module owns the deadline, including the body');
  }
});

test('stop retires timer, visibility, pending refresh and late response paths', async () => {
  const h = setup();
  h.state.playback(idle);
  await h.reply(on);
  await h.advance(5000);
  h.state.refresh();
  h.state.stop();
  const n = h.updates.length;
  await h.reply(standby);
  h.hidden(true);
  h.hidden(false);
  h.state.afterCommand('refresh');
  h.state.playback({playing:true});
  h.state.refresh();
  await h.advance(120000);
  assert.equal(h.calls.length, 2);
  assert.equal(h.updates.length, n);
  assert.equal(h.timers.size, 0);
  assert.equal(h.current().visibility, 'hidden');
});

test('native fetch fallback has a bounded wait and retries on abort', async () => {
  const h = setup({fallback:true});
  const call = h.calls[0];
  assert.equal(call.url, '/tv/status');
  call.options.signal.addEventListener('abort', () => call.reject(new Error('aborted')));
  await h.advance(10000);
  assert.equal(h.calls.length, 2);
  await h.reply(on);
  assert.equal(h.current().visibility, 'ready');
});
