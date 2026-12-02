import assert from 'node:assert/strict';
import { filterCategoryRows, marketRowsForCategory, mergeResults } from '../public/js/search.js';
import { createFeed, searchFx, tfById } from '../public/js/datafeed.js';

let n = 0;
const ok = (name, fn) => { fn(); n++; console.log(`  ok ${name}`); };
const has = (category, full) => marketRowsForCategory(category).some((row) => row.full === full);

ok('market categories include chartable forex, stocks, funds, crypto and indices', () => {
  assert.equal(has('forex', 'YAHOO:EURUSD=X'), true);
  assert.equal(has('stocks', 'YAHOO:AAPL'), true);
  assert.equal(has('funds', 'YAHOO:SPY'), true);
  assert.equal(has('crypto', 'BINANCE:BTCUSDT'), true);
  assert.equal(has('indices', 'YAHOO:^GSPC'), true);
});

ok('futures and economy categories include their available chart symbols', () => {
  assert.equal(has('futures', 'YAHOO:GC=F'), true);
  assert.equal(has('economy', 'YAHOO:^TNX'), true);
});

ok('category filters retain all results only for All', () => {
  const rows = [{ full: 'YAHOO:AAPL', category: 'stocks' }, { full: 'YAHOO:GC=F', category: 'futures' }];
  assert.deepEqual(filterCategoryRows(rows, 'stocks'), [rows[0]]);
  assert.deepEqual(filterCategoryRows(rows, 'all'), rows);
});

ok('an exact FX symbol ranks ahead of its Yahoo futures alias', () => {
  const rows = mergeResults([
    [{ full: 'YAHOO:GC=F', ticker: 'GC=F', alias: true }],
    [{ full: 'FX:XAUUSD', ticker: 'XAUUSD' }],
  ], 'XAUUSD');
  assert.equal(rows[0].full, 'FX:XAUUSD');
});

const originalFetch = globalThis.fetch;
const fxBars = [
  { time: 1700000000000, open: 1990, high: 2000, low: 1985, close: 1995, volume: 0 },
  { time: 1700000060000, open: 1995, high: 2005, low: 1990, close: 2000, volume: 0 },
];
globalThis.fetch = async (input) => {
  const url = new URL(input, 'http://localhost');
  let body;
  if (url.pathname === '/api/health') body = { app: 'wickline', features: ['bot-api'] };
  else if (url.pathname === '/api/bot/chart/symbols') body = [
    { ticker: 'XAUUSD', description: 'Gold Spot / U.S. Dollar', type: 'commodity' },
    { ticker: 'EURUSD', description: 'Euro / U.S. Dollar', type: 'forex' },
  ];
  else if (url.pathname === '/api/bot/chart/symbolinfo') body = {
    ticker: 'XAUUSD', description: 'Gold Spot / U.S. Dollar', type: 'commodity',
    prefix: 'FX', currency: 'USD', mintick: 0.01, pricescale: 100,
  };
  else if (url.pathname === '/api/bot/chart/bars') body = fxBars;
  else body = { error: `Unexpected test request: ${url.pathname}` };
  return new Response(JSON.stringify(body), { status: 200, headers: { 'Content-Type': 'application/json' } });
};
try {
  const gold = (await searchFx('OANDA:XAUUSD'))[0];
  assert.equal(gold.full, 'FX:XAUUSD');
  assert.equal(gold.category, 'forex');
  const feed = createFeed('FX:XAUUSD', tfById('1m'));
  const chart = await feed.loadInitial();
  feed.close();
  assert.equal(chart.meta.symbol, 'XAUUSD');
  assert.equal(chart.meta.precision, 2);
  assert.equal(chart.bars[0].time, 1700000000);
  n++;
  console.log('  ok old Charts FX symbols resolve and load into Wickline');
} finally {
  globalThis.fetch = originalFetch;
}

console.log(`search: ${n} checks passed`);
