'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const SOURCE = fs.readFileSync(
  path.join(__dirname, '../../app/relaytv_app/static/ui/plex.js'),
  'utf8',
);

function fakeElement(){
  const classes = new Set(['hidden']);
  const listeners = new Map();
  return {
    children: [],
    className: '',
    textContent: '',
    value: '',
    disabled: false,
    dataset: {},
    style: {},
    listeners,
    classList: {
      add: (...names) => names.forEach(name => classes.add(name)),
      remove: (...names) => names.forEach(name => classes.delete(name)),
      toggle: (name, force) => force ? classes.add(name) : classes.delete(name),
      contains: name => classes.has(name),
    },
    append(...children){ this.children.push(...children); },
    appendChild(child){ this.children.push(child); return child; },
    replaceChildren(...children){ this.children = children; },
    replaceWith(){},
    setAttribute(){},
    addEventListener(name, callback){ listeners.set(name, callback); },
    querySelector(){ return null; },
    focus(){},
  };
}

function fixture(){
  let nextTimer = 1;
  const timers = new Map();
  const elements = new Map([
    ['plexOpenBtn', fakeElement()],
    ['plexConnection', fakeElement()],
    ['plexSearchInput', fakeElement()],
    ['plexMoreBtn', fakeElement()],
    ['plexBackBtn', fakeElement()],
    ['plexDetailBackdrop', fakeElement()],
    ['plexDetail', fakeElement()],
  ]);
  const homeTab = fakeElement(); homeTab.dataset.plexView = 'home';
  const librariesTab = fakeElement(); librariesTab.dataset.plexView = 'libraries';
  const context = vm.createContext({
    AbortController,
    URLSearchParams,
    console,
    fetch: async() => ({ok:true, status:200, json:async() => ({})}),
    history: {back(){}},
    requestAnimationFrame: callback => callback(),
    setTimeout(callback){ const id = nextTimer++; timers.set(id, callback); return id; },
    clearTimeout(id){ timers.delete(id); },
    document: {
      activeElement: null,
      body: {classList: fakeElement().classList},
      createElement: fakeElement,
      getElementById: id => elements.get(id) || null,
      querySelectorAll: selector => selector === '.plexTab' ? [homeTab, librariesTab] : [],
    },
    window: {addEventListener(){}},
    __uiNavDepth: 0,
    _uiPushLayer(){},
  });
  vm.runInContext(SOURCE, context, {filename:'plex.js'});
  return {
    context,
    elements,
    homeTab,
    librariesTab,
    timers,
    evaluate: source => vm.runInContext(source, context),
  };
}

test('Plex launch appears only for an enabled linked account with a server', () => {
  const state = fixture();
  state.evaluate("updatePlexStatus({enabled:true, linked:true, server_selected:false})");
  assert.equal(state.elements.get('plexOpenBtn').classList.contains('show'), false);
  assert.match(state.elements.get('plexConnection').textContent, /setup required/i);

  state.evaluate("updatePlexStatus({enabled:true, linked:true, server_selected:true, server:{name:'Living Room'}})");
  assert.equal(state.elements.get('plexOpenBtn').classList.contains('show'), true);
  assert.equal(state.elements.get('plexOpenBtn').disabled, false);
  assert.match(state.elements.get('plexConnection').textContent, /Living Room/);
});

test('a rejected older library page cannot redraw or enable pagination for its replacement', async () => {
  const state = fixture();
  const status = fakeElement();
  state.elements.set('plexBrowseStatus', status);
  state.evaluate('bindPlexUi()');
  await new Promise(resolve => setImmediate(resolve));
  const more = state.elements.get('plexMoreBtn');
  const requests = [];
  state.context.fetch = url => new Promise((resolve, reject) => requests.push({url, resolve, reject}));
  const oldPage = state.evaluate("__plexVisible = true; _plexOpenLibrary({id:'old', title:'Old'})");
  const newPage = state.evaluate("_plexOpenLibrary({id:'new', title:'New'})");
  assert.equal(requests.length, 2);
  requests[0].reject(new Error('Old transport failed'));
  await oldPage;
  assert.match(status.textContent, /Loading New/);
  assert.equal(more.disabled, true);

  requests[1].resolve({ok:true, json:async () => ({items:[], count:0, next_start:null})});
  await newPage;
  assert.match(status.textContent, /New.*0 of 0/);
  assert.equal(more.disabled, false);
  assert.equal(more.classList.contains('hidden'), true);
  const exhausted = more.listeners.get('click')();
  assert.equal(requests.length, 2, 'a library with no cursor must not request page zero again');
  await exhausted;
});

test('Plex cards render metadata and partial progress without HTML injection', () => {
  const state = fixture();
  const result = state.evaluate(`(() => {
    const card = _plexCard({
      id:'opaque', title:'<b>A Movie</b>', subtitle:'Drama', year:2026,
      duration_ms:7200000, progress:25, poster_url:''
    });
    return {
      itemId:card.dataset.itemId,
      itemTitle:card.dataset.itemTitle,
      title:card.children[1].children[0].textContent,
      meta:card.children[1].children[1].textContent,
      progress:card.children[2].children[0].style.width,
    };
  })()`);

  assert.deepEqual(JSON.parse(JSON.stringify(result)), {
    itemId:'opaque',
    itemTitle:'<b>A Movie</b>',
    title:'<b>A Movie</b>',
    meta:'Drama · 2026 · 2h 0m',
    progress:'25%',
  });
});

test('Plex card arrow keys move focus within the current grid', () => {
  const state = fixture();
  const result = state.evaluate(`(() => {
    const first = _plexCard({id:'first', title:'First'});
    const second = _plexCard({id:'second', title:'Second'});
    const grid = {querySelectorAll:() => [first, second]};
    first.closest = () => grid;
    second.closest = () => grid;
    second.focus = () => { globalThis.__focusedCard = second.dataset.itemId; };
    second.scrollIntoView = () => { globalThis.__scrolledCard = second.dataset.itemId; };
    const event = {
      key:'ArrowRight',
      preventDefault:() => { globalThis.__prevented = true; },
      stopPropagation:() => { globalThis.__stopped = true; },
    };
    first.listeners.get('keydown')(event);
    return {
      focused:globalThis.__focusedCard,
      scrolled:globalThis.__scrolledCard,
      prevented:globalThis.__prevented,
      stopped:globalThis.__stopped,
    };
  })()`);

  assert.deepEqual(JSON.parse(JSON.stringify(result)), {
    focused:'second',
    scrolled:'second',
    prevented:true,
    stopped:true,
  });
});

test('closing Plex details restores focus to the launching card', () => {
  const state = fixture();
  const restored = state.evaluate(`(() => {
    const origin = document.createElement('button');
    origin.isConnected = true;
    origin.focus = () => { globalThis.__restoredFocus = true; };
    __plexVisible = true;
    __plexDetailFocus = origin;
    _plexCloseDetailNow();
    return globalThis.__restoredFocus;
  })()`);

  assert.equal(restored, true);
});

test('switching tabs retires a pending Plex search', () => {
  const state = fixture();
  state.evaluate('refreshPlexStatus = () => {}; loadPlexHome = () => {}; loadPlexLibraries = () => {}; bindPlexUi();');
  state.elements.get('plexSearchInput').listeners.get('input')({target:{value:'stale search'}});
  assert.equal(state.timers.size, 1);

  state.homeTab.listeners.get('click')();
  for (const callback of state.timers.values()) callback();

  assert.equal(state.evaluate('__plexSearchTimer'), 0);
  assert.equal(state.evaluate('__plexQuery'), '');
});

test('searching Plex retires a stale library paging control', async () => {
  const state = fixture();
  state.elements.get('plexMoreBtn').classList.remove('hidden');
  await state.evaluate("searchPlex('movie')");

  assert.equal(state.elements.get('plexMoreBtn').classList.contains('hidden'), true);
});

test('playable Plex details offer start, resume, and queue actions', () => {
  const state = fixture();
  const labels = state.evaluate(`(() => {
    _plexRenderDetail({
      id:'opaque', type:'movie', title:'A Movie', summary:'Summary',
      duration_ms:7200000, view_offset_ms:1800000, children_available:false
    });
    const detail = document.getElementById('plexDetail');
    const actions = detail.children[1].children.find(child => child.className === 'plexActions');
    return actions.children.map(child => child.textContent).filter(Boolean);
  })()`);

  assert.deepEqual(JSON.parse(JSON.stringify(labels)), [
    'Play now', 'Resume', 'Play next', 'Add to queue',
  ]);
});

test('multi-version Plex details expose explicit media choices', () => {
  const state = fixture();
  const result = state.evaluate(`(() => {
    _plexRenderDetail({
      id:'opaque', type:'movie', title:'A Movie', summary:'Summary',
      children_available:false,
      versions:[
        {id:'part-one', label:'1080 · MKV · H264'},
        {id:'part-two', label:'720 · MP4 · H264'},
      ]
    });
    const detail = document.getElementById('plexDetail');
    const actions = detail.children[1].children.find(child => child.className === 'plexActions');
    const selector = actions.children.find(child => child.className === 'plexVersion').children[1];
    return selector.children.map(option => ({value:option.value, label:option.textContent}));
  })()`);

  assert.deepEqual(JSON.parse(JSON.stringify(result)), [
    {value:'part-one', label:'1080 · MKV · H264'},
    {value:'part-two', label:'720 · MP4 · H264'},
  ]);
});

test('Plex track choices follow the selected version and reach playback actions', async () => {
  const state = fixture();
  const selectors = state.evaluate(`(() => {
    _plexRenderDetail({
      id:'opaque-item', type:'movie', title:'A Movie', summary:'Summary',
      children_available:false,
      versions:[
        {
          id:'part-one', label:'1080 · MKV · H264',
          audio_tracks:[{id:'audio-one', label:'English'}, {id:'audio-two', label:'Spanish'}],
          subtitle_tracks:[{id:'subtitle-one', label:'English (SRT)'}],
        },
        {
          id:'part-two', label:'720 · MP4 · H264',
          audio_tracks:[{id:'audio-three', label:'Commentary'}],
          subtitle_tracks:[{id:'subtitle-two', label:'French (SRT)'}],
        },
      ]
    });
    const detail = document.getElementById('plexDetail');
    const actions = detail.children[1].children.find(child => child.className === 'plexActions');
    const version = actions.children.find(child => child.className === 'plexVersion').children[1];
    const tracks = actions.children.filter(child => child.className === 'plexTrack').map(child => child.children[1]);
    version.value = 'part-two';
    version.onchange();
    return {
      audio:tracks[0].children.map(option => ({value:option.value, label:option.textContent})),
      subtitles:tracks[1].children.map(option => ({value:option.value, label:option.textContent})),
    };
  })()`);

  assert.deepEqual(JSON.parse(JSON.stringify(selectors)), {
    audio:[{value:'', label:'Plex default'}, {value:'audio-three', label:'Commentary'}],
    subtitles:[{value:'', label:'Off'}, {value:'subtitle-two', label:'French (SRT)'}],
  });

  await state.evaluate(`(() => {
    fetch = async(_url, options) => {
      globalThis.__plexActionBody = JSON.parse(options.body);
      return {ok:true, status:200, json:async() => ({ok:true})};
    };
    __plexReady = __plexVisible = true;
    __plexDetailItem = {id:'opaque-item'};
    return _plexRunAction(
      __plexDetailItem, 'play_next', null,
      'part-two', 'audio-three', 'subtitle-two'
    );
  })()`);
  assert.deepEqual(
    JSON.parse(JSON.stringify(state.evaluate('__plexActionBody'))),
    {
      item_id:'opaque-item', command:'play_next', version_id:'part-two',
      audio_id:'audio-three', subtitle_id:'subtitle-two',
    },
  );
});

test('Plex account changes clear the active catalog and reject actions from the old detail', async () => {
  const state = fixture();
  const access = {enabled:true, linked:true, server_selected:true, server:{machine_id:'m'}};
  state.context.updatePlexStatus({...access, account:{id:'a'}});
  state.evaluate('__plexVisible = true');
  let release;
  const posts = [];
  state.context.fetch = async (url, options) => {
    if (url.startsWith('/plex/home')) return new Promise(resolve => { release = resolve; });
    if (options.method === 'POST') posts.push(url);
    return {ok:true, json:async () => ({item:{id:'old', title:'Film'}})};
  };
  const home = state.context.loadPlexHome();
  assert.equal(typeof release, 'function');
  await state.context.openPlexDetail('old');
  const item = state.evaluate('__plexDetailItem');
  assert.equal(item.id, 'old');
  await state.context._plexRunAction(item, 'play_next');
  assert.deepEqual(posts, ['/plex/items/action']);
  state.context.updatePlexStatus({...access, account:{id:'b'}});
  release({ok:true, json:async () => ({rows:[{title:'Old'}]})});
  await home;
  assert.equal(state.evaluate('__plexHomeRows.length'), 0);
  assert.equal(state.context.window.relaytvPlex.isDetailOpen(), false);
  state.evaluate('__plexVisible = true');
  await state.context._plexRunAction(item, 'play_next');
  assert.equal(posts.length, 1);
});

test('a late Play response cannot close the replacement Plex session', async () => {
  const state = fixture();
  const access = {enabled:true, linked:true, server_selected:true};
  state.context.updatePlexStatus({...access, server:{machine_id:'a'}});
  state.evaluate('__plexVisible = true');
  state.context.fetch = async () => ({ok:true, json:async () => ({item:{id:'same'}})});
  await state.context.openPlexDetail('same');
  let release;
  state.context.fetch = () => new Promise(resolve => { release = resolve; });
  const old = state.context._plexRunAction(state.evaluate('__plexDetailItem'), 'play_now');
  assert.equal(typeof release, 'function');
  state.context.updatePlexStatus({...access, server:{machine_id:'b'}});
  assert.equal(state.context.window.relaytvPlex.isOpen(), false);
  state.evaluate('__plexVisible = true');
  release({ok:true, json:async () => ({ok:true})});
  await old;
  assert.ok(state.context.window.relaytvPlex.isOpen());
});
