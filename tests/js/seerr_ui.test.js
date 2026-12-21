'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const SOURCE = fs.readFileSync(
  path.join(__dirname, '../../app/relaytv_app/static/ui/seerr.js'),
  'utf8',
);

function fakeElement(){
  const classes = new Set();
  return {
    children: [],
    className: '',
    textContent: '',
    value: '',
    disabled: false,
    classList: {
      add: (...names) => names.forEach(name => classes.add(name)),
      remove: (...names) => names.forEach(name => classes.delete(name)),
      toggle: (name, force) => force ? classes.add(name) : classes.delete(name),
      contains: name => classes.has(name),
    },
    append(...children){ this.children.push(...children); },
    appendChild(child){ this.children.push(child); return child; },
    replaceChildren(...children){ this.children = children; },
    setAttribute(){},
    addEventListener(){},
    focus(){},
    style: {},
    querySelector(){ return null; },
    querySelectorAll(){ return []; },
  };
}

function fixture(){
  let nextTimer = 1;
  const timers = new Map();
  const elements = new Map([
    ['seerrSearchInput', fakeElement()],
    ['seerrRequestFilter', fakeElement()],
    ['seerrGrid', fakeElement()],
    ['seerrMoreBtn', fakeElement()],
    ['seerrBrowseStatus', fakeElement()],
    ['seerrConnection', fakeElement()],
  ]);
  const context = vm.createContext({
    AbortController,
    URL,
    console,
    fetch: async() => ({ok:true, json:async() => ({})}),
    history: {back(){}},
    requestAnimationFrame: callback => callback(),
    setInterval: () => 1,
    clearInterval(){},
    setTimeout(callback){
      const id = nextTimer++;
      timers.set(id, callback);
      return id;
    },
    clearTimeout(id){ timers.delete(id); },
    document: {
      activeElement: null,
      body: {classList: fakeElement().classList},
      createElement: fakeElement,
      getElementById: id => elements.get(id) || null,
      querySelectorAll: () => [],
      addEventListener(){},
    },
    window: {addEventListener(){}},
    __uiNavDepth: 0,
    _uiPushLayer(){},
  });
  vm.runInContext(SOURCE, context, {filename:'seerr.js'});
  const realLoadSeerrBrowse = vm.runInContext('loadSeerrBrowse', context);
  vm.runInContext('loadSeerrBrowse = () => {};', context);
  return {
    context,
    elements,
    realLoadSeerrBrowse,
    timers,
    evaluate: source => vm.runInContext(source, context),
  };
}

test('selecting a section retires the pending search debounce', () => {
  const state = fixture();
  state.evaluate(`
    __seerrSearchTimer = setTimeout(() => { __seerrQuery = 'stale'; }, 350);
    _seerrSelectSection('movies');
  `);

  for(const callback of state.timers.values()) callback();

  assert.equal(state.evaluate('__seerrQuery'), '');
  assert.equal(state.evaluate('__seerrSection'), 'movies');
  assert.equal(state.evaluate('__seerrSearchTimer'), 0);
});

test('active movie requests show state while failed requests remain retryable', () => {
  const state = fixture();
  state.evaluate("__seerrRequestMode = 'shared_admin';");
  const activeCases = [
    [{request:{status:'pending'}, media_status:'pending'}, 'Request pending in Seerr'],
    [{request:{status:'approved'}, media_status:'processing'}, 'Request approved in Seerr'],
    [{request:{status:'completed'}, media_status:'available'}, 'Request completed in Seerr'],
    [{request:null, media_status:'processing'}, 'Request processing in Seerr'],
    [{request:null, media_status:'available'}, 'Available in Seerr'],
  ];
  for(const [item, label] of activeCases){
    const controls = state.evaluate(`_seerrRequestControls(${JSON.stringify({
      media_type:'movie',
      playback_available:false,
      ...item,
    })})`);
    assert.equal(controls.children[0].className, 'seerrExistingRequest');
    assert.equal(controls.children[0].textContent, label);
    assert.equal(
      controls.children.some(child => child.textContent === 'Request movie'),
      false,
    );
  }

  for(const requestStatus of ['failed', 'declined']){
    const controls = state.evaluate(`_seerrRequestControls(${JSON.stringify({
      media_type:'movie',
      media_status:'unknown',
      playback_available:false,
      request:{status:requestStatus},
    })})`);
    assert.equal(
      controls.children.some(child => child.textContent === 'Request movie'),
      true,
    );
  }
});

test('request-user selector preserves a configured user missing from inventory', () => {
  const state = fixture();
  const result = state.evaluate(`(() => {
    const select = document.createElement('select');
    _seerrPopulateRequestUsers(select, {
      users: [{id: 2, display_name: 'Available User', username: 'available'}],
    }, 7);
    return {
      value: select.value,
      options: select.children.map(option => ({
        value: option.value,
        textContent: option.textContent,
      })),
    };
  })()`);

  assert.equal(result.value, '7');
  assert.deepEqual(JSON.parse(JSON.stringify(result.options)), [
    {value: '', textContent: 'API identity (default)'},
    {value: '2', textContent: 'Available User (available)'},
    {value: '7', textContent: 'Configured user #7 (unavailable)'},
  ]);
});

test('request-user selector survives lookup failure and permits an intentional clear', () => {
  const state = fixture();
  const result = state.evaluate(`(() => {
    const select = document.createElement('select');
    _seerrPopulateRequestUsers(select, null, 7);
    const retainedValue = select.value;
    select.value = '';
    return {
      retainedValue,
      clearedValue: select.value,
      options: select.children.map(option => option.value),
    };
  })()`);

  assert.equal(result.retainedValue, '7');
  assert.equal(result.clearedValue, '');
  assert.deepEqual(result.options, ['', '7']);
});

test('multi-word search distinguishes upstream failure from zero matches', async() => {
  const state = fixture();
  const urls = [];
  state.context.loadSeerrBrowse = state.realLoadSeerrBrowse;
  state.evaluate('__seerrVisible = true; __seerrQuery = "the matrix";');

  state.context.fetch = async url => {
    urls.push(url);
    return {
      ok: false,
      status: 502,
      json: async() => ({detail: {message: 'Seerr returned an upstream error'}}),
    };
  };
  await state.realLoadSeerrBrowse({append: false});
  assert.equal(urls[0], '/seerr/search?query=the%20matrix&page=1');
  assert.equal(
    state.elements.get('seerrGrid').children[0].textContent,
    'Search could not be completed.',
  );
  assert.equal(
    state.elements.get('seerrBrowseStatus').textContent,
    'Seerr returned an upstream error',
  );

  state.context.fetch = async url => {
    urls.push(url);
    return {
      ok: true,
      status: 200,
      json: async() => ({page: 1, total_pages: 1, total_results: 0, results: []}),
    };
  };
  await state.realLoadSeerrBrowse({append: false});
  assert.equal(
    state.elements.get('seerrGrid').children[0].textContent,
    'No matching movies or series.',
  );
  assert.equal(state.elements.get('seerrBrowseStatus').textContent, '0 results');
});

test('updateSeerrStatus hides Connected status badge unless caller_session is active', () => {
  const state = fixture();
  const connection = state.elements.get('seerrConnection');

  state.evaluate(`updateSeerrStatus({
    enabled: true,
    configured: true,
    reachable: true,
    version: '2.5.2',
    request_mode: 'shared_admin',
  })`);
  assert.equal(connection.classList.contains('hidden'), true);
  assert.equal(connection.textContent, '');

  state.evaluate(`updateSeerrStatus({
    enabled: true,
    configured: true,
    reachable: true,
    request_mode: 'caller_session',
    caller_connected: false,
  })`);
  assert.equal(connection.classList.contains('hidden'), false);
  assert.equal(connection.textContent, 'Connect account');
});

test('seerr fetches append active UI language and reload on live locale change', async() => {
  const state = fixture();
  const detail = fakeElement();
  const backdrop = fakeElement();
  state.elements.set('seerrDetail', detail);
  state.elements.set('seerrDetailBackdrop', backdrop);

  let activeLocale = 'pt-BR';
  const localeListeners = [];
  state.context.window.RelayTVI18n = {
    getUiLocale: () => activeLocale,
    onChange: fn => localeListeners.push(fn),
  };

  const urls = [];
  state.context.loadSeerrBrowse = state.realLoadSeerrBrowse;
  state.context.fetch = async url => {
    urls.push(String(url));
    if(String(url).startsWith('/seerr/item/movie/101')){
      const lang = new URL(url, 'http://relaytv.local').searchParams.get('language');
      return {
        ok: true,
        status: 200,
        json: async() => ({
          media_type: 'movie',
          media_id: 101,
          title: lang === 'es' ? 'Duna' : 'Duna (BR)',
          overview: lang === 'es' ? 'Resumen' : 'Sinopse',
          genres: [],
        }),
      };
    }
    return {
      ok: true,
      status: 200,
      json: async() => ({
        page: 1,
        total_pages: 1,
        total_results: 1,
        results: [{media_type: 'movie', media_id: 101, title: activeLocale === 'es' ? 'Duna' : 'Duna (BR)'}],
      }),
    };
  };

  state.evaluate('bindSeerrUi(); __seerrVisible = true; __seerrSection = "trending";');
  urls.length = 0;

  // 1. Discover, search, requests, and item detail each append language=<activeLocale>
  await state.realLoadSeerrBrowse({append: false});
  assert.equal(urls.at(-1), '/seerr/discover?section=trending&page=1&language=pt-BR');

  state.evaluate('__seerrQuery = "duna";');
  await state.realLoadSeerrBrowse({append: false});
  assert.equal(urls.at(-1), '/seerr/search?query=duna&page=1&language=pt-BR');

  state.evaluate('__seerrQuery = ""; __seerrSection = "requests";');
  await state.realLoadSeerrBrowse({append: false});
  assert.equal(urls.at(-1), '/seerr/requests?take=40&skip=0&filter=all&language=pt-BR');

  await state.evaluate('openSeerrDetail("movie", 101, "Duna")');
  assert.equal(urls.at(-1), '/seerr/item/movie/101?language=pt-BR');

  // 2. Live locale switch while open reloads browse and open detail in new language
  urls.length = 0;
  activeLocale = 'es';
  for(const listener of localeListeners) listener({locale: 'es'});
  await new Promise(resolve => setImmediate(resolve));

  assert.equal(urls.includes('/seerr/requests?take=40&skip=0&filter=all&language=es'), true);
  assert.equal(urls.includes('/seerr/item/movie/101?language=es'), true);
  assert.equal(state.evaluate('__seerrDetailItem && __seerrDetailItem.title'), 'Duna');

  // 3. Switching locale while shell is closed invalidates cached items via RelayTVI18n.onChange
  activeLocale = 'ja';
  state.evaluate('__seerrVisible = false;');
  for(const listener of localeListeners) listener({locale: 'ja'});
  assert.equal(state.evaluate('__seerrItems.length'), 0);
  assert.equal(state.evaluate('__seerrDetailItem'), null);
  assert.equal(state.evaluate('_seerrBrowseUrl(1)'), '/seerr/requests?take=40&skip=0&filter=all&language=ja');
});

test('a locale change during the first detail load re-requests the item', async() => {
  const state = fixture();
  const detail = fakeElement();
  state.elements.set('seerrDetail', detail);
  state.elements.set('seerrDetailBackdrop', fakeElement());
  let activeLocale = 'en';
  state.context.window.RelayTVI18n = {getUiLocale: () => activeLocale, onChange(){}};
  const urls = [];
  state.context.fetch = (url, options) => {
    urls.push(String(url));
    if(String(url).endsWith('language=es')){
      return Promise.resolve({ok:true, status:200, json:async() => ({media_type:'movie', media_id:101, title:'Duna', genres:[]})});
    }
    return new Promise((_resolve, reject) => {
      options?.signal?.addEventListener('abort', () => {
        const error = new Error('aborted');
        error.name = 'AbortError';
        reject(error);
      });
    });
  };
  state.evaluate('bindSeerrUi(); __seerrVisible = true;');
  detail.classList.add('hidden');

  state.evaluate('openSeerrDetail("movie", 101, "Dune")');
  activeLocale = 'es';
  state.evaluate('_seerrRerenderOnLocaleChange()');
  await new Promise(resolve => setImmediate(resolve));

  assert.equal(urls.includes('/seerr/item/movie/101?language=es'), true);
  assert.equal(state.evaluate('__seerrDetailItem && __seerrDetailItem.title'), 'Duna');
});
