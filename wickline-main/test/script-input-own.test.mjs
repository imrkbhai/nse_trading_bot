// Keyed inputs read saved own properties, never the input dictionary's prototype.
import assert from 'node:assert/strict';
import { renderSettingsInputs } from '../public/js/script-settings.js';

let reply;
globalThis.self = { postMessage: (message) => { reply = message; } };
await import('../public/js/script-worker.js');
const data = Object.fromEntries(Object.entries({
  time: [1700000000, 1700000060], open: [100, 101], high: [102, 103],
  low: [99, 100], close: [101, 102], volume: [10, 20],
}).map(([key, values]) => [key, Float64Array.from(values)]));
function run(declaration, inputs = {}) {
  reply = null;
  self.onmessage({ data: { id: 1, code: `indicator('Own inputs'); ${declaration}`,
    data, inputs, ctx: { tfSec: 60, symbol: 'SAMPLE' } } });
  assert.equal(reply?.ok, true, reply?.error);
  return reply.result;
}
let count = 0;
function check(name, fn) { fn(); count++; console.log(`  ok ${name}`); }
for (const key of ['toString', 'valueOf', 'hasOwnProperty', 'isPrototypeOf', 'propertyIsEnumerable', 'toLocaleString']) {
  check(`${key}: false default is not inherited`, () => {
    const r = run(`plot(input('Enabled', false, {key:${JSON.stringify(key)}}) ? 1 : 0);`);
    assert.equal(r.plots[0].values[0], 0);
  });
  check(`${key}: text default is not inherited`, () => {
    const r = run(`log(input('Label', 'expected', {key:${JSON.stringify(key)}}));`);
    assert.equal(r.logs[0], 'expected');
  });
}
check('explicit own inherited-name value is used', () => {
  const r = run("log(input('Label', 'default', {key:'toString'}));", { toString: 'saved' });
  assert.equal(r.logs[0], 'saved');
});
check('explicit own false is retained', () => {
  const r = run("plot(input('Enabled', true, {key:'valueOf'}) ? 1 : 0);", { valueOf: false });
  assert.equal(r.plots[0].values[0], 0);
});
check('inherited custom saved value is ignored', () => {
  const r = run("plot(input('Length', 7, {key:'length'}) );", Object.create({ length: 99 }));
  assert.equal(r.plots[0].values[0], 7);
});
check('null-prototype dictionary and numeric zero work', () => {
  const inputs = Object.assign(Object.create(null), { length: 0 });
  const r = run("plot(input('Length', 7, {key:'length'}));", inputs);
  assert.equal(r.plots[0].values[0], 0);
});
check('own undefined still selects the declared default', () => {
  const r = run("plot(input('Length', 7, {key:'length'}));", { length: undefined });
  assert.equal(r.plots[0].values[0], 7);
});
check('legacy positional own values are unchanged', () => {
  const r = run("plot(input('Length', 7));", { in0: 11 });
  assert.equal(r.plots[0].values[0], 11);
});
check('legacy positional inherited values are ignored', () => {
  const r = run("plot(input('Length', 7));", Object.create({ in0: 11 }));
  assert.equal(r.plots[0].values[0], 7);
});
check('settings renderer ignores inherited checkbox value', () => {
  const html = renderSettingsInputs([{ key: 'toString', type: 'bool', def: false }]);
  assert.equal(html.includes(' checked'), false);
});
check('settings renderer ignores inherited text value', () => {
  const html = renderSettingsInputs([{ key: 'valueOf', type: 'text', def: 'expected' }]);
  assert.ok(html.includes('value="expected"'));
  assert.equal(html.includes('[native code]'), false);
});
check('settings renderer retains explicit own inherited-name value', () => {
  const html = renderSettingsInputs([{ key: 'valueOf', type: 'text', def: 'default' }], { valueOf: 'saved' });
  assert.ok(html.includes('value="saved"'));
});
console.log(`\n${count} own-input regression checks passed.`);
