// Runs user indicator scripts in a Web Worker: no access to the page, its storage or the DOM,
// and the app can stop it if it runs too long. See README → "Writing your own indicators".

import { TA } from './indicators.js';
import { runBacktest } from './backtest.js';
import { LIMITS, normalizeColorInput, normalizeTimeInput, validInputKey, markerSize } from './script-sanitize.js';
import { usesUtcTime } from './script-time.js';

// Scripts can be shared publicly, so take away everything that reaches the network, the app's
// storage or the page before any script runs. (`(() => {}).constructor('return this')()` gets around
// the BLOCKED names below, so they have to be gone from the worker itself.) The worker's own way to
// talk to the page is kept here first, out of the scripts' reach. Each script also runs in a worker
// of its own (scripts.js), so anything a script changes in here can only affect that script.
// The desktop app also serves this file with a Content-Security-Policy that blocks all network access.
const post = self.postMessage.bind(self);
const listen = typeof self.addEventListener === 'function' ? self.addEventListener.bind(self) : null;
const NETWORK = ['fetch', 'XMLHttpRequest', 'WebSocket', 'WebSocketStream', 'EventSource', 'WebTransport', 'importScripts',
  'indexedDB', 'caches', 'BroadcastChannel', 'Worker', 'SharedWorker', 'navigator', 'Request', 'cookieStore'];
// Messages and events: a script can't post results of its own, listen in, or stop the worker.
const MESSAGING = ['postMessage', 'addEventListener', 'removeEventListener', 'dispatchEvent', 'onmessage', 'onmessageerror',
  'close', 'Notification'];
const REMOVE = [...NETWORK, ...MESSAGING];
for (let o = self; o && o !== Object.prototype; o = Object.getPrototypeOf(o)) {
  for (const name of REMOVE) {
    try {
      if (Object.prototype.hasOwnProperty.call(o, name)) delete o[name];
    } catch { /* ignore */ }
  }
}
for (const name of REMOVE) {
  if (!listen && name === 'onmessage') continue; // the Node tests' stand-in worker is driven through self.onmessage
  try { Object.defineProperty(self, name, { value: undefined, writable: false, configurable: false }); } catch { /* ignore */ }
}

// The `ta` library is shared by every run in this worker, so scripts get it frozen: a script can't
// swap `ta.ema` for its own version in later runs.
for (const v of [...Object.values(TA), ...Object.values(TA.bars)]) Object.freeze(v);
Object.freeze(TA.bars);
Object.freeze(TA);

// User code runs inside its own block, so it may declare names like `max` or `n` itself.
const PREFIX = '"use strict";{\n';
const SUFFIX = '\n}';
// Names a script can't reach directly (shadowed with undefined). Not a hard security boundary,
// but it keeps scripts focused on chart math.
const BLOCKED = ['self', 'globalThis', 'postMessage', 'importScripts', 'fetch', 'XMLHttpRequest', 'WebSocket',
  'EventSource', 'indexedDB', 'caches', 'navigator', 'location', 'Worker'];

let lineOffset = null;

function compile(names, code) {
  return new Function(...names, PREFIX + code + SUFFIX); // eslint-disable-line no-new-func
}

/** Line of the user's code that an error stack points at, or null. */
function errorLine(err, names) {
  const stack = String(err?.stack || '');
  const m = /<anonymous>:(\d+):(\d+)/.exec(stack);
  if (!m) return null;
  if (lineOffset === null) {
    try { compile(names, 'throw new Error("x")')(); } catch (e) {
      const k = /<anonymous>:(\d+):\d+/.exec(String(e.stack));
      lineOffset = k ? Number(k[1]) - 1 : 2;
    }
  }
  const line = Number(m[1]) - lineOffset;
  return line >= 1 ? line : null;
}

const SHAPES = { up: 'arrowUp', down: 'arrowDown', arrowUp: 'arrowUp', arrowDown: 'arrowDown', circle: 'circle', square: 'square' };
const POSITIONS = { above: 'aboveBar', below: 'belowBar', inside: 'inBar', aboveBar: 'aboveBar', belowBar: 'belowBar', inBar: 'inBar' };
const STYLES = ['line', 'histogram', 'dots', 'step'];

function run({ code, data, inputs = {}, ctx = {} }) {
  const n = data.time.length;
  const col = (k) => Array.from(data[k]);
  const time = col('time'), open = col('open'), high = col('high'), low = col('low'), close = col('close'), volume = col('volume');
  // Keep chart coordinates and legacy scripts unchanged. UTC is a separate, read-only series.
  const offset = Number.isFinite(ctx.tzOffset) ? ctx.tzOffset : 0;
  const time_utc = usesUtcTime(code)
    ? Object.freeze(time.map((t, i) => Number.isFinite(data.utcTime?.[i]) ? data.utcTime[i] : t - offset))
    : undefined;
  const bars = time.map((t, i) => ({ time: t, open: open[i], high: high[i], low: low[i], close: close[i], volume: volume[i] }));
  const hl2 = bars.map((b) => (b.high + b.low) / 2);
  const hlc3 = bars.map((b) => (b.high + b.low + b.close) / 3);
  const ohlc4 = bars.map((b) => (b.open + b.high + b.low + b.close) / 4);
  const logs = [];

  const out = {
    meta: { name: 'Untitled script', short: '', overlay: false, precision: null },
    inputs: [], plots: [], hlines: [], fills: [], markers: [], consts: {},
  };

  const toSeries = (v, what) => {
    let arr;
    if (typeof v === 'number' || typeof v === 'boolean') arr = new Array(n).fill(Number(v));
    else if (typeof v === 'function') arr = Array.from({ length: n }, (_, i) => v(i));
    else if (v && typeof v.length === 'number') arr = Array.from(v, (x) => (x == null ? NaN : Number(x)));
    else throw new Error(`${what}: expected an array of ${n} values, a number or a function (i) => value`);
    if (arr.length !== n) throw new Error(`${what}: got ${arr.length} values but the chart has ${n} bars`);
    return arr;
  };

  const elementwise = (f) => (a, b) => {
    const A = Array.isArray(a), B = Array.isArray(b);
    if (!A && !B) return f(a, b);
    return Array.from({ length: n }, (_, i) => f(A ? a[i] : a, B ? b[i] : b));
  };

  // Bar-based helpers get this chart's bars bound in.
  const ta = { ...TA };
  delete ta.bars;
  for (const [k, fn] of Object.entries(TA.bars)) ta[k] = (...args) => fn(bars, ...args);
  Object.freeze(ta);

  // --- strategy (backtesting) ------------------------------------------------
  const strat = { declared: false, props: {}, entries: [], closes: [], exits: [], onBar: null };
  const toWhen = (when, what) => {
    if (when === undefined || when === true) return true;
    if (when === false || when == null) return false;
    if (typeof when === 'function') return when;
    return toSeries(when, what);
  };
  const needStrategy = (fn) => {
    if (!strat.declared) throw new Error(`strategy.${fn}(): call strategy('Name', { … }) at the top of the script first`);
  };
  const DIRS = { long: 'long', short: 'short', buy: 'long', sell: 'short' };
  const strategy = (name, opts = {}) => {
    strat.declared = true;
    out.meta.name = String(name || 'Untitled strategy').slice(0, 60);
    out.meta.short = String(opts.shortName || '').slice(0, 30);
    out.meta.overlay = opts.overlay !== false;
    out.meta.strategy = true;
    if (opts.precision != null) out.meta.precision = Math.max(0, Math.min(10, Math.round(opts.precision)));
    const size = opts.size;
    let sizeType, sizeValue;
    if (typeof size === 'number') { sizeType = 'percent'; sizeValue = size; }
    else if (size?.percent != null) { sizeType = 'percent'; sizeValue = size.percent; }
    else if (size?.cash != null) { sizeType = 'cash'; sizeValue = size.cash; }
    else if (size?.qty != null) { sizeType = 'fixed'; sizeValue = size.qty; }
    strat.props = {
      initialCapital: opts.capital, sizeType, sizeValue, commission: opts.commission, slippage: opts.slippage,
      pyramiding: opts.pyramiding, fillOn: opts.fillOn === 'close' ? 'close' : opts.fillOn === 'open' ? 'open' : undefined,
    };
  };
  strategy.entry = (id, direction, when = true, opts = {}) => {
    needStrategy('entry');
    const dir = DIRS[String(direction).toLowerCase()];
    if (!dir) throw new Error(`strategy.entry(): direction must be 'long' or 'short', got ${JSON.stringify(direction)}`);
    strat.entries.push({ id: String(id), dir, when: toWhen(when, 'strategy.entry()'), qty: opts.qty, comment: opts.comment });
  };
  strategy.close = (id = null, when = true) => {
    needStrategy('close');
    strat.closes.push({ id: id == null ? null : String(id), when: toWhen(when, 'strategy.close()') });
  };
  strategy.closeAll = (when = true) => strategy.close(null, when);
  strategy.exit = (opts = {}) => {
    needStrategy('exit');
    const price = (v, what) => (v == null ? null : typeof v === 'number' ? v : toSeries(v, what));
    strat.exits.push({
      from: opts.from == null ? null : String(opts.from),
      stopLoss: Number(opts.stopLoss) || 0, takeProfit: Number(opts.takeProfit) || 0, trailing: Number(opts.trailing) || 0,
      stopPrice: price(opts.stopPrice, 'strategy.exit({ stopPrice })'), limitPrice: price(opts.limitPrice, 'strategy.exit({ limitPrice })'),
    });
  };
  strategy.onBar = (fn) => {
    needStrategy('onBar');
    if (typeof fn !== 'function') throw new Error('strategy.onBar(): pass a function (i, s) => { … }');
    strat.onBar = fn;
  };

  const api = {
    strategy,
    // data
    open, high, low, close, volume, time, time_utc, hl2, hlc3, ohlc4, n,
    bar_index: Array.from({ length: n }, (_, i) => i),
    timeframe: Object.freeze({ seconds: ctx.tfSec || 0, intraday: (ctx.tfSec || 0) < 86400 }),
    symbol: ctx.symbol || '',
    // declarations
    indicator(name, opts = {}) {
      out.meta.name = String(name || 'Untitled script').slice(0, 60);
      out.meta.short = String(opts.shortName || '').slice(0, 30);
      out.meta.overlay = !!opts.overlay;
      if (opts.inputsInLegend === false) out.meta.inputsInLegend = false;
      if (opts.precision != null) out.meta.precision = Math.max(0, Math.min(10, Math.round(opts.precision)));
    },
    input(title, def, opts = {}) {
      if (out.inputs.length >= LIMITS.inputs) throw new Error(`input(): a script can have at most ${LIMITS.inputs} inputs`);
      if (opts.key !== undefined && !validInputKey(opts.key)) throw new Error(`input("${title}"): key must be an ASCII identifier of at most 48 characters`);
      const key = opts.key ?? `in${out.inputs.length}`;
      if (out.inputs.some((p) => p.key === key)) throw new Error(`input("${title}"): duplicate key "${key}"`);
      // Native controls are opt-in; ordinary strings and selects keep their existing inference.
      // Explicit color wins over options, and never copies option lists or numeric constraints.
      const explicit = ['color', 'time', 'textarea'].includes(opts.type) ? opts.type : null;
      const type = explicit || (typeof def === 'boolean' ? 'bool' : typeof def === 'string' ? (opts.options ? 'select' : 'text') : 'number');
      if (type === 'color') {
        def = normalizeColorInput(def);
        if (def === null) throw new Error(`input("${title}"): color default must be a #RRGGBB string (six hex digits)`);
      }
      if (type === 'time' && !normalizeTimeInput(def)) throw new Error(`input("${title}"): a time default must be HH:MM (00:00–23:59)`);
      if (type === 'textarea' && typeof def !== 'string') throw new Error(`input("${title}"): default must be text`);
      if (type === 'number' && !Number.isFinite(def)) throw new Error(`input("${title}"): default must be a number, true/false or text`);
      if (typeof def === 'string' && def.length > LIMITS.text) throw new Error(`input("${title}"): text can be at most ${LIMITS.text} characters`);
      const options = type === 'select' ? Array.from(opts.options, String) : undefined;
      if (options && (options.length > LIMITS.options || options.some((o) => o.length > LIMITS.optionText))) {
        throw new Error(`input("${title}"): at most ${LIMITS.options} options of up to ${LIMITS.optionText} characters`);
      }
      const metadataText = (v, max) => typeof v === 'string' ? v.slice(0, max) : undefined;
      out.inputs.push({ key, title: String(title), def, type, options,
        min: type === 'color' ? undefined : opts.min, max: type === 'color' ? undefined : opts.max, step: type === 'color' ? undefined : opts.step,
        group: metadataText(opts.group, 60), inline: metadataText(opts.inline, 40), hideLabel: opts.hideLabel === true,
        tooltip: metadataText(opts.tooltip, 240) });
      const v = Object.hasOwn(inputs, key) ? inputs[key] : undefined;
      if (type === 'color') return normalizeColorInput(v) || def;
      if (v === undefined) return def;
      if (type === 'time') return normalizeTimeInput(v) || def;
      if (type === 'number') return Number.isFinite(Number(v)) ? Number(v) : def;
      if (type === 'bool') return !!v;
      return String(v).slice(0, LIMITS.text);
    },
    plot(series, opts = {}) {
      if (out.plots.length >= LIMITS.plots) throw new Error(`plot(): a script can draw at most ${LIMITS.plots} plots`);
      const values = toSeries(series, 'plot()');
      const key = `p${out.plots.length}`;
      let color = typeof opts.color === 'string' ? opts.color : '#4FA3F7';
      let colors = null;
      if (Array.isArray(opts.color)) colors = Array.from({ length: n }, (_, i) => { const c = opts.color[i]; return c ? String(c) : null; });
      else if (typeof opts.color === 'function') colors = values.map((v, i) => { const c = opts.color(i, v); return c ? String(c) : null; });
      if (colors) color = colors.find(Boolean) || color;
      out.plots.push({
        key,
        title: String(opts.title || `Plot ${out.plots.length + 1}`).slice(0, 40),
        color, colors,
        type: STYLES.includes(opts.style) ? opts.style : 'line',
        width: opts.width ? Math.max(1, Math.min(4, Number(opts.width))) : undefined,
        values: Float64Array.from(values),
        ...(opts.editable === false ? { editable: false } : {}),
      });
      return key;
    },
    hline(price, opts = {}) {
      if (out.hlines.length >= LIMITS.hlines) throw new Error(`hline(): a script can draw at most ${LIMITS.hlines} levels`);
      out.hlines.push({ price: Number(price), color: opts.color || '#8E8A82' });
    },
    fill(a, b, opts = {}) {
      if (out.fills.length >= LIMITS.fills) throw new Error(`fill(): a script can have at most ${LIMITS.fills} fills`);
      const ref = (x) => {
        if (typeof x === 'number') { const k = `_c${Object.keys(out.consts).length}`; out.consts[k] = x; return k; }
        if (typeof x === 'string' && /^p\d+$/.test(x) && Number(x.slice(1)) < out.plots.length) return x;
        throw new Error('fill(): pass two values returned by plot(), or numbers');
      };
      out.fills.push({ from: ref(a), to: ref(b), color: opts.color || 'rgba(79, 163, 247, 0.12)' });
    },
    marker(condition, opts = {}) {
      const c = toSeries(condition, 'marker()');
      const shape = SHAPES[opts.shape] || 'circle';
      const position = POSITIONS[opts.position] || 'aboveBar';
      const size = markerSize(opts.size);
      for (let i = 0; i < n && out.markers.length < LIMITS.markers; i++) {
        if (c[i] && !Number.isNaN(c[i])) {
          out.markers.push({ i, shape, position, size, color: opts.color || '#4FA3F7', text: opts.text ? String(opts.text).slice(0, 20) : '' });
        }
      }
    },
    log(...args) {
      if (logs.length < LIMITS.logs) logs.push(args.map((a) => (typeof a === 'object' ? JSON.stringify(a) : String(a))).join(' ').slice(0, LIMITS.logText));
    },
    // helpers
    ta,
    na: NaN,
    nz: (x, y = 0) => (Array.isArray(x) ? x.map((v) => (Number.isFinite(v) ? v : y)) : Number.isFinite(x) ? x : y),
    add: elementwise((a, b) => a + b),
    sub: elementwise((a, b) => a - b),
    mul: elementwise((a, b) => a * b),
    div: elementwise((a, b) => a / b),
    max: elementwise(Math.max),
    min: elementwise(Math.min),
    iff: (cond, a, b) => Array.from({ length: n }, (_, i) => ((Array.isArray(cond) ? cond[i] : cond)
      ? (Array.isArray(a) ? a[i] : a) : (Array.isArray(b) ? b[i] : b))),
    rgba(hex, alpha = 1) {
      const h = String(hex).replace('#', '');
      const v = parseInt(h.length === 3 ? h.split('').map((x) => x + x).join('') : h, 16);
      return `rgba(${(v >> 16) & 255}, ${(v >> 8) & 255}, ${v & 255}, ${alpha})`;
    },
  };

  const names = [...Object.keys(api), ...BLOCKED];
  let fn;
  try {
    fn = compile(names, code);
  } catch (e) {
    return { ok: false, error: `${e.name}: ${e.message}`, line: null, logs };
  }
  try {
    fn(...Object.values(api), ...BLOCKED.map(() => undefined));
    if (strat.declared) {
      const report = runBacktest(bars, strat, { ...strat.props, ...(ctx.strategy || {}) }, strat.onBar, ctx.tfSec || 86400);
      out.strategy = report;
    }
  } catch (e) {
    return { ok: false, error: `${e.name || 'Error'}: ${e.message}`, line: errorLine(e, names), logs };
  }
  // A backtest over a date range shows only its report: a value per bar for each plot would be a lot
  // of memory over a million bars, for lines nobody sees.
  if (ctx.noPlots) { out.plots = []; out.fills = []; }
  return { ok: true, result: { ...out, logs } };
}

function pineStyle(style) {
  const name = String(style || 'line').replace(/^style_/, '');
  if (name === 'histogram' || name === 'columns') return 'histogram';
  if (name === 'circles' || name === 'cross') return 'dots';
  if (name === 'stepline' || name === 'stepline_diamond') return 'step';
  return 'line';
}

function pineMarkers(plot, timeIndex, markers) {
  const opts = plot.options || {};
  const shapeName = String(opts.shape || '').toLowerCase();
  const shape = shapeName.includes('triangle') || shapeName.includes('arrow')
    ? (shapeName.includes('down') ? 'arrowDown' : 'arrowUp')
    : shapeName.includes('square') ? 'square' : 'circle';
  const location = String(opts.location || 'AboveBar').toLowerCase();
  const position = location === 'belowbar' || location === 'bottom' ? 'belowBar'
    : location === 'absolute' ? 'inBar' : 'aboveBar';
  for (const point of plot.data || []) {
    if (!point?.value) continue;
    const i = timeIndex.get(Number(point.time));
    if (i == null) continue;
    if (markers.length >= LIMITS.markers) throw new Error(`Pine Script can draw at most ${LIMITS.markers} markers in Wickline`);
    const pointOptions = point.options || {};
    markers.push({
      i, shape, position, size: 1,
      color: pointOptions.color || opts.color || '#4FA3F7',
      text: String(pointOptions.text || opts.text || '').slice(0, 20),
    });
  }
}

function pineTradeReport(strategy, bars) {
  const n = bars.length;
  const config = strategy.config || {};
  const initialCapital = Number(strategy.initial_capital) || Number(config.initial_capital) || 10000;
  const closed = Array.isArray(strategy.closedtrades) ? strategy.closedtrades : [];
  const opened = Array.isArray(strategy.opentrades) ? strategy.opentrades : [];
  const toTrade = (trade) => {
    const size = Number(trade.size);
    const qty = Math.abs(size);
    const entryIndex = Math.trunc(Number(trade.entry_bar_index));
    const exitIndex = Math.trunc(Number(trade.exit_bar_index));
    const entryPrice = Number(trade.entry_price);
    const exitPrice = Number(trade.exit_price);
    const pnl = Number(trade.profit);
    if (!(qty > 0) || !Number.isInteger(entryIndex) || entryIndex < 0 || entryIndex >= n
        || !Number.isFinite(entryPrice) || !Number.isFinite(pnl)) return null;
    const denominator = entryPrice * qty;
    return {
      id: String(trade.entry_id || trade.id || 'Trade').slice(0, 60),
      side: size < 0 ? 'short' : 'long',
      qty,
      comment: String(trade.entry_comment || '').slice(0, 60),
      reason: String(trade.exit_comment || 'Close').slice(0, 60),
      entryIndex,
      entryPrice,
      exitIndex: Number.isInteger(exitIndex) && exitIndex >= entryIndex && exitIndex < n ? exitIndex : n - 1,
      exitPrice: Number.isFinite(exitPrice) ? exitPrice : bars[n - 1]?.close,
      pnl,
      pnlPct: denominator > 0 ? pnl / denominator * 100 : 0,
      commission: Number(trade.commission) || 0,
      runup: Number(trade.max_runup) || 0,
      drawdown: Number(trade.max_drawdown) || 0,
      bars: Math.max(0, exitIndex - entryIndex),
      entryCommission: Number(trade._entry_commission) || 0,
    };
  };
  const trades = closed.map(toTrade).filter(Boolean);
  const openTrades = opened.map((trade) => {
    const mapped = toTrade({ ...trade, profit: 0, exit_bar_index: n - 1 });
    if (!mapped) return null;
    const last = bars[n - 1];
    const pnl = (last.close - mapped.entryPrice) * (Number(trade.size) || 0) - mapped.entryCommission;
    return {
      id: mapped.id, side: mapped.side, qty: mapped.qty, comment: mapped.comment,
      entryIndex: mapped.entryIndex, entryPrice: mapped.entryPrice, pnl,
      pnlPct: mapped.entryPrice * mapped.qty > 0 ? pnl / (mapped.entryPrice * mapped.qty) * 100 : 0,
      bars: Math.max(0, n - 1 - mapped.entryIndex),
    };
  }).filter(Boolean);

  const markers = [];
  for (const trade of trades) {
    markers.push({ i: trade.entryIndex, kind: 'entry', side: trade.side, id: trade.id, price: trade.entryPrice, comment: trade.comment });
    markers.push({ i: trade.exitIndex, kind: 'exit', side: trade.side, id: trade.id, price: trade.exitPrice, reason: trade.reason });
  }
  for (const trade of openTrades) {
    markers.push({ i: trade.entryIndex, kind: 'entry', side: trade.side, id: trade.id, price: trade.entryPrice, comment: trade.comment });
  }
  markers.sort((a, b) => a.i - b.i);

  const stats = (list) => {
    const wins = list.filter((trade) => trade.pnl > 0);
    const losses = list.filter((trade) => trade.pnl <= 0);
    const sum = (items, key = 'pnl') => items.reduce((total, item) => total + (Number(item[key]) || 0), 0);
    const avg = (items, key = 'pnl') => items.length ? sum(items, key) / items.length : null;
    let consecutiveWins = 0, consecutiveLosses = 0, maxWins = 0, maxLosses = 0;
    for (const trade of list) {
      if (trade.pnl > 0) { consecutiveWins++; consecutiveLosses = 0; }
      else { consecutiveLosses++; consecutiveWins = 0; }
      maxWins = Math.max(maxWins, consecutiveWins);
      maxLosses = Math.max(maxLosses, consecutiveLosses);
    }
    const grossProfit = sum(wins), grossLoss = sum(losses);
    return {
      netProfit: grossProfit + grossLoss,
      netProfitPct: (grossProfit + grossLoss) / initialCapital * 100,
      grossProfit, grossLoss,
      profitFactor: grossLoss < 0 ? grossProfit / -grossLoss : null,
      trades: list.length, wins: wins.length, losses: losses.length,
      winRate: list.length ? wins.length / list.length * 100 : null,
      avgTrade: avg(list), avgTradePct: avg(list, 'pnlPct'),
      avgWin: avg(wins), avgLoss: avg(losses),
      ratioWinLoss: wins.length && losses.length && avg(losses) < 0 ? avg(wins) / -avg(losses) : null,
      largestWin: wins.length ? Math.max(...wins.map((trade) => trade.pnl)) : null,
      largestLoss: losses.length ? Math.min(...losses.map((trade) => trade.pnl)) : null,
      avgBars: avg(list, 'bars'), maxConsecWins: maxWins, maxConsecLosses: maxLosses,
      commission: sum(list, 'commission'),
    };
  };
  const equity = new Float64Array(n);
  const drawdown = new Float64Array(n);
  const buyHold = new Float64Array(n);
  const firstClose = bars[0]?.close || 0;
  let peak = -Infinity;
  for (let i = 0; i < n; i++) {
    let value = initialCapital;
    for (const trade of trades) {
      if (i < trade.entryIndex) continue;
      if (i >= trade.exitIndex) value += trade.pnl;
      else value += (bars[i].close - trade.entryPrice) * (trade.side === 'long' ? trade.qty : -trade.qty) - trade.entryCommission;
    }
    for (const trade of openTrades) {
      if (i >= trade.entryIndex) value += (bars[i].close - trade.entryPrice) * (trade.side === 'long' ? trade.qty : -trade.qty);
    }
    equity[i] = value;
    peak = Math.max(peak, value);
    drawdown[i] = peak > 0 ? -((peak - value) / peak) * 100 : 0;
    buyHold[i] = firstClose ? initialCapital * bars[i].close / firstClose : initialCapital;
  }

  const summary = {
    ...stats(trades),
    long: stats(trades.filter((trade) => trade.side === 'long')),
    short: stats(trades.filter((trade) => trade.side === 'short')),
    maxDrawdown: Number(strategy.max_drawdown) || 0,
    maxDrawdownPct: (Number(strategy.max_drawdown_percent_value) || 0) * 100,
    openPnl: Number(strategy.openprofit) || 0,
    finalEquity: Number(strategy.equity) || equity[n - 1] || initialCapital,
    buyHoldPct: Number.isFinite(Number(strategy.buy_and_hold_per_gain)) ? Number(strategy.buy_and_hold_per_gain) : null,
    sharpe: Number.isFinite(Number(strategy.sharpe_ratio)) ? Number(strategy.sharpe_ratio) : null,
    sortino: Number.isFinite(Number(strategy.sortino_ratio)) ? Number(strategy.sortino_ratio) : null,
    exposurePct: n ? Math.min(100, [...trades, ...openTrades].reduce((total, trade) => total + trade.bars, 0) / n * 100) : 0,
    commissionPaid: closed.reduce((total, trade) => total + (Number(trade.commission) || 0), 0),
    bars: n,
  };
  return {
    props: {
      initialCapital,
      sizeType: config.default_qty_type === 'percent_of_equity' ? 'percent'
        : config.default_qty_type === 'cash' ? 'cash' : 'fixed',
      sizeValue: Number(config.default_qty_value) || 1,
      commission: Number(config.commission_value) || 0,
      slippage: Number(config.slippage) || 0,
      pyramiding: Math.max(1, Math.trunc(Number(config.pyramiding) || 1)),
      fillOn: config.process_orders_on_close ? 'close' : 'open',
    },
    trades: trades.map(({ entryCommission, ...trade }) => trade),
    openTrades,
    markers,
    equity,
    drawdown,
    buyHold,
    summary,
  };
}

async function runPine({ code, data, ctx = {} }) {
  try {
    const { PineTS } = await import('../vendor/pinets.min.browser.es.js');
    const n = data.time.length;
    const offset = Number.isFinite(ctx.tzOffset) ? ctx.tzOffset : 0;
    const timeframe = ctx.tfSec === 86400 ? 'D'
      : ctx.tfSec === 604800 ? 'W'
        : ctx.tfSec === 2629800 ? 'M'
          : Number.isFinite(ctx.tfSec) && ctx.tfSec > 0 ? String(ctx.tfSec / 60) : '60';
    const bars = Array.from({ length: n }, (_, i) => {
      const time = Number.isFinite(data.utcTime?.[i]) ? data.utcTime[i] : data.time[i] - offset;
      return {
        openTime: time * 1000,
        open: data.open[i], high: data.high[i], low: data.low[i], close: data.close[i], volume: data.volume[i],
      };
    });
    const pine = new PineTS(bars, ctx.symbol, timeframe, n);
    const settings = ctx.strategy && typeof ctx.strategy === 'object' ? ctx.strategy : {};
    const overrides = {};
    if (Number.isFinite(settings.initialCapital)) overrides.initial_capital = settings.initialCapital;
    if (settings.sizeType === 'percent' || settings.sizeType === 'fixed' || settings.sizeType === 'cash') {
      overrides.default_qty_type = settings.sizeType === 'percent' ? 'percent_of_equity' : settings.sizeType;
    }
    if (Number.isFinite(settings.sizeValue)) overrides.default_qty_value = settings.sizeValue;
    if (Number.isFinite(settings.commission)) overrides.commission_value = settings.commission;
    if (Number.isFinite(settings.slippage)) overrides.slippage = settings.slippage;
    if (Number.isFinite(settings.pyramiding)) overrides.pyramiding = settings.pyramiding;
    if (settings.fillOn === 'open' || settings.fillOn === 'close') overrides.process_orders_on_close = settings.fillOn === 'close';
    const initializeContext = pine._initializeContext.bind(pine);
    pine._initializeContext = (source, inputs, secondary) => {
      const context = initializeContext(source, inputs, secondary);
      context._propOverrides = { ...context._propOverrides, ...overrides };
      return context;
    };
    const result = await pine.run(String(code || ''));
    const strategy = result.strategy || null;
    const declaration = strategy?.config || result.indicator || {};
    const timeIndex = new Map(bars.map((bar, i) => [bar.openTime, i]));
    const out = {
      meta: {
        name: String(declaration.title || 'Pine Script').slice(0, 60),
        short: String(declaration.shorttitle || '').slice(0, 30),
        overlay: !!declaration.overlay,
        precision: declaration.format && declaration.format !== 'inherit' && Number.isInteger(declaration.precision)
          ? declaration.precision : null,
        ...(strategy ? { strategy: true } : {}),
      },
      inputs: [], plots: [], hlines: [], fills: [], markers: [], consts: {}, logs: [],
    };
    const pinePlotKeys = new Map();
    for (const [name, plot] of Object.entries(result.plots || {})) {
      if (name.startsWith('__') || !Array.isArray(plot?.data)) continue;
      const opts = plot.options || {};
      if (opts.style === 'fill') {
        const from = pinePlotKeys.get(plot.plot1), to = pinePlotKeys.get(plot.plot2);
        if (from && to) {
          if (out.fills.length >= LIMITS.fills) throw new Error(`Pine Script can draw at most ${LIMITS.fills} fills in Wickline`);
          out.fills.push({ from, to, color: opts.color || '#4FA3F733' });
        }
        continue;
      }
      if (opts.style === 'shape' || opts.style === 'char') {
        pineMarkers(plot, timeIndex, out.markers);
        continue;
      }
      if (opts.style === 'hline') {
        if (out.hlines.length >= LIMITS.hlines) throw new Error(`Pine Script can draw at most ${LIMITS.hlines} levels in Wickline`);
        const point = plot.data.find((item) => Number.isFinite(Number(item?.value)));
        if (point) out.hlines.push({ price: Number(point.value), color: point.options?.color || opts.color || '#8E8A82' });
        continue;
      }
      if (out.plots.length >= LIMITS.plots) throw new Error(`Pine Script can draw at most ${LIMITS.plots} plots in Wickline`);
      const values = new Float64Array(n).fill(NaN);
      const colors = new Array(n).fill(null);
      let hasColors = false;
      for (const point of plot.data) {
        const i = timeIndex.get(Number(point?.time));
        if (i == null) continue;
        const value = Number(point.value);
        values[i] = Number.isFinite(value) ? value : NaN;
        const color = point.options?.color;
        if (typeof color === 'string') { colors[i] = color; hasColors = true; }
      }
      const key = `p${out.plots.length}`;
      if (plot._plotKey) pinePlotKeys.set(plot._plotKey, key);
      pinePlotKeys.set(name, key);
      const baseColor = opts.color || colors.find(Boolean) || '#4FA3F7';
      out.plots.push({
        key,
        title: String(plot.title || name).slice(0, 40),
        color: baseColor,
        ...(hasColors ? { colors } : {}),
        type: pineStyle(opts.style),
        width: opts.linewidth,
        values,
      });
    }
    if (strategy) out.strategy = pineTradeReport(strategy, bars);
    if (ctx.noPlots) { out.plots = []; out.hlines = []; out.fills = []; }
    return { ok: true, result: out };
  } catch (error) {
    return { ok: false, error: `${error?.name || 'Error'}: ${error?.message || error}`, line: null, logs: [] };
  }
}

const onMessage = ({ data: msg }) => {
  const started = performance.now();
  if (msg.ctx?.language === 'pine') {
    runPine(msg).then((res) => {
      res.ms = Math.round(performance.now() - started);
      try {
        const transfer = res.ok ? res.result.plots.map((plot) => plot.values.buffer) : [];
        const report = res.ok && res.result.strategy;
        if (report) transfer.push(report.equity.buffer, report.drawdown.buffer, report.buyHold.buffer);
        post({ id: msg.id, ...res }, transfer);
      } catch (error) {
        post({ id: msg.id, ok: false, error: `The result can't be sent to the chart: ${String(error?.message || error)}`, line: null, logs: [], ms: res.ms });
      }
    });
    return;
  }
  let res;
  try {
    res = run(msg);
  } catch (e) {
    res = { ok: false, error: String(e?.message || e), line: null, logs: [] };
  }
  res.ms = Math.round(performance.now() - started);
  try {
    const transfer = res.ok ? res.result.plots.map((p) => p.values.buffer) : [];
    const st = res.ok && res.result.strategy;
    if (st) transfer.push(st.equity.buffer, st.drawdown.buffer, st.buyHold.buffer);
    post({ id: msg.id, ...res }, transfer);
  } catch (e) {
    // e.g. a result that can't be copied to the page
    post({ id: msg.id, ok: false, error: `The result can't be sent to the chart: ${String(e?.message || e)}`, line: null, logs: [], ms: res.ms });
  }
};
// A listener (not `onmessage`), added with the function kept before the scripts' reach was cut.
if (listen) listen('message', onMessage);
else self.onmessage = onMessage; // the Node tests' stand-in worker
