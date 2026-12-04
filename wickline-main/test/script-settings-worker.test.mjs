// Settings-only worker/sanitizer coverage extracted from the original mixed API test.
// Run: node test/script-settings-worker.test.mjs. No DOM or native runtime required.
import assert from 'node:assert/strict';
import { coerceParam, coerceParams, LIMITS, normalizeTimeInput, sanitizeResult, validInputKey } from '../public/js/script-sanitize.js';

let reply;
globalThis.self = { postMessage: (message) => { reply = message; } };
await import('../public/js/script-worker.js');
const data = Object.fromEntries(['time', 'open', 'high', 'low', 'close', 'volume'].map((key) => [key,
  Float64Array.from({ length: 4 }, (_, i) => key === 'time' ? 1700000000 + i * 300 : 100 + i),
]));
function run(code, inputs = {}) {
  reply = null;
  self.onmessage({ data: { id: 1, code, data, inputs, ctx: { tfSec: 300 } } });
  assert.equal(reply?.id, 1);
  return reply;
}
function success(code, inputs = {}) {
  const reply = run(code, inputs);
  assert.equal(reply.ok, true, reply.error);
  return sanitizeResult(reply.result, { bars: 4 });
}
let count = 0;
const ok = (name, fn) => { fn(); count++; console.log(`  ok ${name}`); };
const source = `indicator('Settings', {overlay:true, shortName:'S', inputsInLegend:false});
const color=input('Color','#abCDEF',{key:'asia_color',type:'color',group:'SESSIONS',inline:'asia',hideLabel:true,tooltip:'Session color'});
const start=input('Start','09:30',{key:'asia_start',type:'time',group:'SESSIONS',inline:'asia'});
const rows=input('Rows','// comment\\n0930, blue, NY Open',{key:'open_rows',type:'textarea',group:'OPEN'});
log(color, start); log(rows); plot(close, {color, editable:false});`;

ok('actual worker metadata, stable keys and native types survive the page boundary', () => {
  const result = success(source);
  assert.deepEqual(result.inputs.map((p) => p.key), ['asia_color', 'asia_start', 'open_rows']);
  assert.deepEqual(result.inputs.map((p) => p.type), ['color', 'time', 'textarea']);
  assert.equal(result.inputs[0].group, 'SESSIONS');
  assert.equal(result.inputs[0].inline, 'asia');
  assert.equal(result.inputs[0].hideLabel, true);
  assert.equal(result.inputs[0].tooltip, 'Session color');
  assert.equal(result.meta.inputsInLegend, false);
  assert.equal(result.plots[0].editable, false);
});
ok('old positional values cannot contaminate explicitly keyed inputs', () => {
  const result = success(source, { in0: false, in1: 'bad', in2: 900 });
  assert.deepEqual(result.logs, ['#abcdef 09:30', '// comment\n0930, blue, NY Open']);
});
ok('keyed native overrides are normalized without losing multiline text', () => {
  const result = success(source, { asia_color: '#FF0000', asia_start: '23:59', open_rows: 'x\ny' });
  assert.deepEqual(result.logs, ['#ff0000 23:59', 'x\ny']);
  assert.equal(result.plots[0].color, '#ff0000');
  assert.equal(coerceParam('x\ny', result.inputs[2]), 'x\ny');
});
ok('bad native saved values retain safe declared defaults', () => {
  const result = success(source, { asia_color: 'red;background:url(x)', asia_start: '24:00' });
  assert.equal(result.logs[0], '#abcdef 09:30');
});
ok('legacy inference, positional keys and opt-in controls retain their defaults', () => {
  const result = success(`indicator('Old'); input('Length',14); input('On',true);
    input('Mode','EMA',{options:['EMA','SMA']}); input('Text','notes'); plot(close);`);
  assert.deepEqual(result.inputs.map((p) => p.key), ['in0', 'in1', 'in2', 'in3']);
  assert.deepEqual(result.inputs.map((p) => p.type), ['number', 'bool', 'select', 'text']);
  assert.equal(result.meta.inputsInLegend, undefined);
  assert.equal(result.plots[0].editable, undefined);
});
ok('stable keys keep values after insertion and reordering across sanitize/coerce/rerun', () => {
  const result = success(`input('Length',14,{key:'length'}); input('Start','09:30',{key:'start',type:'time'});`);
  const saved = coerceParams({ length: 21, start: '22:15', obsolete: 7 }, result.inputs);
  const reordered = success(`input('New',true,{key:'newFlag'});
    const start=input('Start','09:30',{key:'start',type:'time'});
    const length=input('Length',14,{key:'length'}); log(start, length);`, saved);
  assert.equal(reordered.logs[0], '22:15 21');
  assert.deepEqual(coerceParams(saved, reordered.inputs), { newFlag: true, start: '22:15', length: 21 });
});
ok('keys reject invalid, reserved, duplicate and positional collisions explicitly', () => {
  for (const key of ['bad.key', '__proto__', 'constructor', 'prototype', '中', '', 'A'.repeat(49), null, 42]) {
    assert.equal(validInputKey(key), false);
    const result = run(`input('X',1,{key:${JSON.stringify(key)}});`);
    assert.equal(result.ok, false);
    assert.match(result.error, /key must be an ASCII identifier/);
  }
  for (const code of ["input('A',1,{key:'same'});input('B',2,{key:'same'});",
    "input('A',1,{key:'in1'});input('B',2);", "input('A',1);input('B',2,{key:'in0'});"]) {
    const result = run(code);
    assert.equal(result.ok, false);
    assert.match(result.error, /duplicate key/);
  }
});
ok('48-character and inherited-name keys are valid own settings', () => {
  for (const key of ['A'.repeat(48), 'toString', 'valueOf', 'hasOwnProperty']) {
    assert.equal(validInputKey(key), true);
    const result = success(`plot(input('Value',7,{key:${JSON.stringify(key)}}));`, { [key]: 0 });
    assert.equal(result.inputs[0].key, key);
    assert.equal(result.plots[0].values[0], 0);
    assert.deepEqual(coerceParams({}, result.inputs), { [key]: 7 });
  }
});
ok('time values use exactly 24-hour HH:MM, never Dates or timezone conversion', () => {
  for (const value of ['24:00', '12:60', '1:00', '09:3', '', '09:30:00', ' 09:30', 930, null, ['09:30']]) {
    assert.equal(normalizeTimeInput(value), null);
    assert.equal(run(`input('Time',${JSON.stringify(value)},{type:'time'});`).ok, false);
    assert.equal(coerceParam(value, { type: 'time', def: '09:30' }), '09:30');
  }
  for (const value of ['00:00', '09:30', '23:59']) {
    assert.equal(normalizeTimeInput(value), value);
    assert.equal(success(`log(input('Time','09:30',{type:'time'}));`, { in0: value }).logs[0], value);
  }
  assert.equal(coerceParam('bad', { type: 'time', def: 'bad' }), '00:00');
});
ok('explicit time/textarea types take priority over selects and require text defaults', () => {
  const result = success(`input('Time','09:30',{type:'time',get options(){throw new Error('unused');}});
    input('Rows','x\\ny',{type:'textarea',get options(){throw new Error('unused');}});`);
  assert.deepEqual(result.inputs.map((p) => p.type), ['time', 'textarea']);
  assert.ok(result.inputs.every((p) => p.options === undefined));
  assert.equal(run("input('Rows',42,{type:'textarea'});").ok, false);
});
ok('textarea declarations and saved values obey the unchanged text cap', () => {
  assert.equal(run(`input('Rows',${JSON.stringify('x'.repeat(LIMITS.text + 1))},{type:'textarea'});`).ok, false);
  const result = success("log(input('Rows','',{type:'textarea'}));", { in0: 'x'.repeat(LIMITS.text + 1) });
  assert.equal(result.logs[0].length, LIMITS.text);
  assert.equal(coerceParam('x'.repeat(LIMITS.text + 1), result.inputs[0]).length, LIMITS.text);
});
ok('worker metadata is bounded text and flags require explicit booleans', () => {
  const result = success(`indicator('Flags',{inputsInLegend:0});
    input('Value',1,{key:'value',group:'G'.repeat(100),inline:'I'.repeat(100),tooltip:'T'.repeat(1000),hideLabel:1});
    plot(close,{editable:0});`);
  assert.equal(result.inputs[0].group.length, 60);
  assert.equal(result.inputs[0].inline.length, 40);
  assert.equal(result.inputs[0].tooltip.length, 240);
  assert.equal(result.inputs[0].hideLabel, false);
  assert.equal(result.meta.inputsInLegend, undefined);
  assert.equal(result.plots[0].editable, undefined);
});
ok('untrusted duplicate/fallback collisions get unique safe keys and flat bounded metadata', () => {
  const result = sanitizeResult({ inputs: [
    { key: 'in1', type: 'textarea', def: '</textarea>', group: '<img>'.repeat(100), tooltip: 'x'.repeat(1000) },
    { key: 'in1', type: 'time', def: '24:00', inline: 'x'.repeat(100), hideLabel: 'yes' },
    { key: '__proto__', group: ['nested'], tooltip: { nested: true }, extra: { nested: true } },
    { key: 'constructor' }, { key: 'prototype' },
  ] }, { bars: 4 });
  assert.equal(new Set(result.inputs.map((p) => p.key)).size, result.inputs.length);
  assert.ok(result.inputs.every((p) => validInputKey(p.key) && Object.getPrototypeOf(p) === Object.prototype));
  assert.equal(result.inputs[0].group.length, 60);
  assert.equal(result.inputs[0].tooltip.length, 240);
  assert.equal(result.inputs[1].inline.length, 40);
  assert.equal(result.inputs[1].def, '00:00');
  assert.equal(result.inputs[1].hideLabel, false);
  assert.equal(result.inputs[2].group, '');
  assert.equal(result.inputs[2].tooltip, '');
  assert.equal('extra' in result.inputs[2], false);
});
ok('keyed settings retain the existing input count limit at both boundaries', () => {
  const code = (n) => `for(let i=0;i<${n};i++)input('Value',i,{key:'key'+i,group:'G'});`;
  assert.equal(success(code(LIMITS.inputs)).inputs.length, LIMITS.inputs);
  assert.match(run(code(LIMITS.inputs + 1)).error, /at most 100 inputs/);
  assert.equal(sanitizeResult({ inputs: Array.from({ length: 200 }, (_, i) => ({ key: 'key' + i })) }, { bars: 4 }).inputs.length, LIMITS.inputs);
});
console.log(`script settings worker: ${count} checks passed`);
