// SPDX-License-Identifier: GPL-3.0-only
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');

test('catalog artwork tries distinct candidates then renders the title safely', () => {
  const src = fs.readFileSync(path.join(__dirname, '../../app/relaytv_app/static/ui/jellyfin.js'), 'utf8');
  const ctx = {document: {createElement: () => ({})}};
  vm.runInNewContext(src.slice(src.indexOf('function _jfPreloadImage('), src.indexOf('function _jfDetailPlaceholder(')), ctx);
  const used = [];
  let onError, tile;
  const img = {
    dataset: {fallbackTitle: '<Episode>'},
    addEventListener(name, handler){ if (name === 'error') onError = handler; },
    parentElement: {appendChild(el){ tile = el; }},
    set src(value){ used.push(value); },
    remove(){ this.removed = true; },
  };
  const poster = '/browse/artwork/jf_primary?path=poster';
  ctx._jfBindImageFallback(img, [poster, '', poster, '/thumbs/alternate']);
  assert.deepEqual(used, [poster + '&optional=true']);
  onError();
  assert.equal(used[1], '/thumbs/alternate');
  assert.equal(tile, undefined);
  onError();
  assert.equal(tile.textContent, '<Episode>');
  assert.equal(img.removed, true);
  assert.equal(used.length, 2);
  assert.equal(ctx._jfArtworkUrl('https://example.com/img'), 'https://example.com/img');
});
