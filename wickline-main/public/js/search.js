import {
  searchCrypto, searchFyers, searchYahoo, searchFx, listFxSymbols, warmSymbolLists, parseSymbol,
  displayTicker, sourceName, loadUniverse,
} from './datafeed.js';
import { isServerMode } from './env.js';
import { CRYPTOCAP_IDS, cryptocapRow, searchCryptocap } from './cryptocap.js';
import { $, esc } from './util.js';
import { t, lang } from './i18n.js';
import { MARKET_GROUPS } from './markets.js';

const p = (full, ticker, name, exchange, type, category) => ({ full, ticker, name, exchange, type, category });
const POPULAR = [
  p('FYERS:NSE:NIFTY', 'NIFTY', 'NIFTY 50', 'NSE', 'Index', 'indices'),
  p('FYERS:NSE:RELIANCE', 'RELIANCE', 'Reliance Industries', 'NSE', 'Stock', 'stocks'),
  p('BINANCE:BTCUSDT', 'BTCUSDT', 'BTC / USDT', 'Binance', 'Crypto', 'crypto'),
  p('BINANCE:ETHUSDT', 'ETHUSDT', 'ETH / USDT', 'Binance', 'Crypto', 'crypto'),
  p('BINANCEF:BTCUSDT', 'BTCUSDT.P', t('feed.perpName', { base: 'BTC', quote: 'USDT' }), 'Binance Futures', 'Crypto perpetual', 'crypto'),
  p('COINBASE:BTC-USD', 'BTC-USD', 'BTC / USD', 'Coinbase', 'Crypto', 'crypto'),
  p('YAHOO:AAPL', 'AAPL', 'Apple Inc.', 'NASDAQ', 'Stock', 'stocks'),
  p('YAHOO:NVDA', 'NVDA', 'NVIDIA Corporation', 'NASDAQ', 'Stock', 'stocks'),
  p('YAHOO:TSLA', 'TSLA', 'Tesla, Inc.', 'NASDAQ', 'Stock', 'stocks'),
  p('YAHOO:SPY', 'SPY', 'SPDR S&P 500 ETF', 'NYSE Arca', 'ETF', 'funds'),
  p('YAHOO:QQQ', 'QQQ', 'Invesco QQQ (Nasdaq 100)', 'NASDAQ', 'ETF', 'funds'),
  p('YAHOO:^GSPC', '^GSPC', 'S&P 500', 'Index', 'Index', 'indices'),
  p('YAHOO:^IXIC', '^IXIC', 'NASDAQ Composite', 'Index', 'Index', 'indices'),
  p('YAHOO:^GDAXI', '^GDAXI', 'DAX', 'Index', 'Index', 'indices'),
  p('YAHOO:EURUSD=X', 'EURUSD=X', 'EUR / USD', 'Forex', 'Currency', 'forex'),
  p('YAHOO:USDJPY=X', 'USDJPY=X', 'USD / JPY', 'Forex', 'Currency', 'forex'),
  p('YAHOO:GC=F', 'GC=F', 'Gold Futures', 'COMEX', 'Futures', 'futures'),
  p('YAHOO:CL=F', 'CL=F', 'Crude Oil Futures', 'NYMEX', 'Futures', 'futures'),
  p('YAHOO:ES=F', 'ES=F', 'S&P 500 E-mini Futures', 'CME', 'Futures', 'futures'),
];

const TITLES = {
  open: t('search.title.open'), add: t('search.title.add'), compare: t('search.title.compare'), alert: t('search.title.alert'),
};

const CATEGORIES = ['all', 'stocks', 'funds', 'futures', 'forex', 'crypto', 'indices', 'bonds', 'economy', 'options'];
const CATEGORY_GROUPS = {
  stocks: ['us', 'europe', 'asia'],
  funds: ['etfs'],
  futures: ['commodities', 'futures'],
  forex: ['forex'],
  crypto: ['crypto', 'perps', 'coinbase'],
  indices: ['indices'],
  bonds: ['bonds'],
  economy: ['bonds', 'forex'],
};
const CATEGORY_TYPES = {
  stocks: 'Stock', funds: 'ETF', futures: 'Futures', forex: 'Forex', crypto: 'Crypto',
  indices: 'Index', bonds: 'Bond', economy: 'Economy',
};
const CATEGORY_UNIVERSES = { stocks: ['us-stocks'], funds: ['us-etfs'], crypto: ['binance'] };
const ECONOMY_ROWS = [
  p('YAHOO:^IRX', '^IRX', 'U.S. 13-week Treasury bill', 'Yahoo Finance', 'Economy', 'economy'),
  p('YAHOO:^FVX', '^FVX', 'U.S. 5-year Treasury yield', 'Yahoo Finance', 'Economy', 'economy'),
  p('YAHOO:^TNX', '^TNX', 'U.S. 10-year Treasury yield', 'Yahoo Finance', 'Economy', 'economy'),
  p('YAHOO:^TYX', '^TYX', 'U.S. 30-year Treasury yield', 'Yahoo Finance', 'Economy', 'economy'),
  p('YAHOO:DX-Y.NYB', 'DX-Y.NYB', 'U.S. Dollar Index', 'Yahoo Finance', 'Economy', 'economy'),
];

/** Curated chartable symbols for a market category, before any full-universe rows are loaded. */
export function marketRowsForCategory(category) {
  if (category === 'economy') return ECONOMY_ROWS;
  const groups = new Set(CATEGORY_GROUPS[category] || []);
  const items = MARKET_GROUPS.filter((group) => groups.has(group.id)).flatMap((group) => group.items || []);
  const seen = new Set();
  return items.filter((item) => !seen.has(item.full) && seen.add(item.full)).map((item) => ({
    ...item,
    ticker: displayTicker(item.full),
    exchange: sourceName(item.full),
    type: CATEGORY_TYPES[category] || 'Instrument',
    category,
  }));
}

export function filterCategoryRows(rows, category) {
  return category === 'all' ? rows : rows.filter((row) => row.category === category);
}

// Instrument types (and the words Index / Forex / Crypto in the exchange column) in the UI language.
// Display only: rows keep the English type, and English shows it as the source gives it.
const TYPE_KEYS = {
  stock: 'stock', equity: 'stock', 'common stock': 'stock', index: 'index', currency: 'currency',
  'physical currency': 'currency', forex: 'forex', futures: 'futures', future: 'futures', crypto: 'crypto',
  cryptocurrency: 'crypto', 'digital currency': 'crypto', 'crypto perpetual': 'cryptoPerp', fund: 'fund',
  commodity: 'commodity', 'mutual fund': 'mutualFund', mutualfund: 'mutualFund', 'depositary receipt': 'depositary',
  'preferred stock': 'preferred', bond: 'bond', warrant: 'warrant',
};
function typeLabel(word) {
  const key = lang !== 'en' && TYPE_KEYS[String(word || '').toLowerCase()];
  return key ? t(`search.type.${key}`) : word;
}

/** Where a result's data comes from, shown as a badge on its row. */
function sourceOf(r) {
  const src = parseSymbol(r.full).source;
  if (src === 'BINANCE') return { key: 'binance', label: 'Binance' };
  if (src === 'BINANCEF') return { key: 'binance', label: 'Binance Futures' };
  if (src === 'COINBASE') return { key: 'coinbase', label: 'Coinbase' };
  if (src === 'BYBIT' || src === 'BYBITF') return { key: 'bybit', label: src === 'BYBIT' ? 'Bybit' : 'Bybit Futures' };
  if (src === 'OKX' || src === 'OKXF') return { key: 'okx', label: src === 'OKX' ? 'OKX' : 'OKX Futures' };
  if (src === 'CRYPTOCAP') return { key: 'cmc', label: 'CoinMarketCap' };
  if (src === 'FYERS') return { key: 'fyers', label: 'Fyers' };
  if (src === 'FX') return { key: 'fx', label: 'FX feed' };
  return isServerMode() ? { key: 'yahoo', label: 'Yahoo' } : { key: 'twelvedata', label: 'Twelve Data' };
}

// Short names traders know, for the long ones Yahoo returns.
const EXCHANGE_SHORT = {
  'Chicago Mercantile Exchange': 'CME', 'Chicago Board of Trade': 'CBOT', 'New York Commodity Exchange': 'COMEX',
  'New York Mercantile Exchange': 'NYMEX', 'BATS Trading': 'Cboe BZX', 'Zurich Stock Exchange': 'SIX',
  'Chicago Board Options Exchange': 'Cboe', 'Nasdaq GIDS': 'Nasdaq', 'NYSEArca': 'NYSE Arca', CCC: 'Crypto', CCY: 'Forex',
};
const shortExchange = (e) => EXCHANGE_SHORT[e] || e;

const norm = (v) => String(v || '').toUpperCase().replace(/[^A-Z0-9]/g, '');

/** How well a result matches the query (higher first). */
function score(r, Q, lower) {
  const t = norm(String(r.ticker).replace(/\.P$/, '')); // BTCUSDT.P (perpetual) -> BTCUSDT
  const base = r.category === 'crypto' ? norm(String(r.name).split('/')[0]) : '';
  const name = String(r.name || '').toLowerCase();
  if (t === Q) return 110;
  if (r.alias) return 100;
  if (base && base === Q) return 92;
  // The query plus an exchange or type suffix: SAP.DE, BTC-USD, GC=F.
  const root = norm(String(r.ticker).split(/[.=^-]/).filter(Boolean)[0]);
  if (r.category !== 'crypto' && root === Q) return 90;
  if (t.startsWith(Q)) return 75;
  if (name.startsWith(lower)) return 60;
  if (base && base.startsWith(Q)) return 55;
  if (name.includes(lower)) return 40;
  return 20;
}

/** One list from every source, best matches first; ties keep each source's own order. */
export function mergeResults(lists, q) {
  const Q = norm(q), lower = q.toLowerCase();
  const all = lists.flatMap((list) => list.map((r, i) => ({ r, i, s: score(r, Q, lower) })));
  // Ties keep each source's own order, except prefix matches, where the shorter ticker wins.
  all.sort((a, b) => b.s - a.s || (a.s === 75 ? a.r.ticker.length - b.r.ticker.length : 0) || a.i - b.i);
  const seen = new Set();
  return all.map((x) => x.r).filter((r) => !seen.has(r.full) && seen.add(r.full)).slice(0, 60);
}

export class SymbolSearch {
  constructor(options) {
    this.opts = options;
    const { onSelect } = options;
    this.onSelect = onSelect;
    this.el = $('#search-modal');
    this.input = $('#search-input');
    this.categories = $('#search-categories');
    this.list = $('#search-results');
    this.mode = 'open';
    this.category = 'all';
    this.crypto = [];
    this.fyers = [];
    this.yahoo = [];
    this.fx = [];
    this.rows = [];
    this.active = 0;
    this.seq = 0;
    this.yahooTimer = null;
    this.searchPending = 0;
    this.browseRows = new Map();
    this.browsePending = new Set();
    this.browseLoaded = new Set();
    this.browseErrors = new Map();

    this.input.addEventListener('input', () => this.query());
    this.input.addEventListener('keydown', (e) => this.onKey(e));
    this.categories.addEventListener('click', (e) => {
      const button = e.target.closest('[data-category]');
      if (!button) return;
      const category = button.dataset.category;
      if (category === 'options') {
        this.close();
        this.opts.onOptions?.();
        return;
      }
      this.category = category;
      this.renderCategories();
      this.query();
    });
    this.el.addEventListener('mousedown', (e) => { if (e.target === this.el) this.close(); });
    this.el.querySelector('.close').addEventListener('click', () => this.close());
    this.list.addEventListener('click', (e) => {
      const watch = e.target.closest('[data-watch]');
      if (watch) {
        const row = this.rows[Number(watch.dataset.watch)];
        if (row) {
          this.opts.onWatchlist?.(row.full);
          this.render(this.input.value.trim());
        }
        return;
      }
      const row = e.target.closest('[data-i]');
      if (row) this.pick(Number(row.dataset.i));
    });
    this.renderCategories();
  }

  get isOpen() { return !this.el.hidden; }

  open(mode = 'open', text = '') {
    this.mode = mode;
    this.el.hidden = false;
    this.el.querySelector('.search-title').textContent = TITLES[mode] || TITLES.open;
    this.category = 'all';
    this.renderCategories();
    this.input.value = text;
    this.input.focus();
    this.query();
    warmSymbolLists();
  }

  renderCategories() {
    this.categories.innerHTML = CATEGORIES.map((id) =>
      `<button type="button" role="tab" data-category="${id}" aria-selected="${id === this.category}" class="${id === this.category ? 'on' : ''}">${esc(t(`search.category.${id}`))}</button>`,
    ).join('');
  }

  query() {
    const q = this.input.value.trim();
    const seq = ++this.seq;
    clearTimeout(this.yahooTimer);
    // Drop results for the previous text right away, so Enter never picks a stale row.
    this.crypto = [];
    this.fyers = [];
    this.yahoo = [];
    this.fx = [];
    this.searchPending = 0;
    this.render(q);
    if (!q) {
      this.loadCategory(this.category);
      return;
    }
    this.searchPending = 4;
    const finished = () => {
      if (seq !== this.seq) return;
      this.searchPending = Math.max(0, this.searchPending - 1);
      this.render(q);
    };
    searchCrypto(q)
      .then((rows) => { if (seq === this.seq) this.crypto = rows; })
      .catch(() => { if (seq === this.seq) this.crypto = []; })
      .finally(finished);
    searchFyers(q)
      .then((rows) => { if (seq === this.seq) this.fyers = rows; })
      .catch(() => { if (seq === this.seq) this.fyers = []; })
      .finally(finished);
    searchFx(q)
      .then((rows) => { if (seq === this.seq) this.fx = rows; })
      .catch(() => { if (seq === this.seq) this.fx = []; })
      .finally(finished);
    this.yahooTimer = setTimeout(() => {
      searchYahoo(q)
        .then((rows) => { if (seq === this.seq) this.yahoo = rows; })
        .catch(() => { if (seq === this.seq) this.yahoo = []; })
        .finally(finished);
    }, 220);
  }

  loadCategory(category) {
    const universes = CATEGORY_UNIVERSES[category] || [];
    const includeFx = ['all', 'forex', 'futures', 'indices'].includes(category);
    if ((!universes.length && !includeFx) || this.browseLoaded.has(category) || this.browsePending.has(category)) return;
    this.browsePending.add(category);
    if (category !== 'all') this.browseRows.set(category, marketRowsForCategory(category));
    const jobs = [...universes.map((id) => loadUniverse(id)), ...(includeFx ? [listFxSymbols()] : [])];
    Promise.allSettled(jobs).then((results) => {
      const rows = [];
      const errors = [];
      for (const [index, result] of results.entries()) {
        if (result.status === 'rejected') { errors.push(result.reason?.message || String(result.reason)); continue; }
        if (includeFx && index === universes.length) {
          const fxRows = result.value;
          this.fx = fxRows;
          rows.push(...(category === 'all' ? [] : fxRows.filter((row) => row.category === category)));
        } else {
          for (const row of result.value) rows.push({
            ...row,
            exchange: sourceName(row.full),
            type: CATEGORY_TYPES[category],
            category,
          });
        }
      }
      const curated = this.browseRows.get(category) || [];
      const byFull = new Map([...rows, ...curated].map((row) => [row.full, row]));
      if (category !== 'all') this.browseRows.set(category, [...byFull.values()].sort((a, b) => (b.rank || 0) - (a.rank || 0)));
      this.browseLoaded.add(category);
      if (errors.length) this.browseErrors.set(category, errors[0]);
      this.browsePending.delete(category);
      if (this.isOpen && this.category === category && !this.input.value.trim()) this.render('');
    });
  }

  render(q) {
    // Empty: the popular symbols, then crypto market cap and dominance in a section of their own.
    const allRows = q
      ? filterCategoryRows(mergeResults([this.fyers, this.yahoo, this.fx, this.crypto, searchCryptocap(q)], q), this.category)
      : this.category === 'all'
        ? [...POPULAR, ...this.fx, ...CRYPTOCAP_IDS.map(cryptocapRow)]
        : [...(this.browseRows.get(this.category) || marketRowsForCategory(this.category))];
    const rows = allRows.slice(0, 60);
    this.rows = rows;
    let html = q ? '' : `<div class="sr-section">${esc(t(`search.category.${this.category}`))}</div>`;
    if (!q && this.browsePending.has(this.category) && !rows.length) html += `<div class="sr-empty">${esc(t('search.browse.loading'))}</div>`;
    if (!q && this.browseErrors.has(this.category)) {
      html += `<div class="sr-empty">${esc(t('search.browse.failed', { error: this.browseErrors.get(this.category) }))}</div>`;
    }
    rows.forEach((r, i) => {
      if (!q && this.category === 'all' && i === POPULAR.length + this.fx.length) html += `<div class="sr-section">${t('search.cryptocap')}</div>`;
      const src = sourceOf(r);
      // Crypto rows: the exchange is the source. Others: the exchange, then where the data comes from.
      const exch = ['binance', 'coinbase', 'bybit', 'okx', 'cmc'].includes(src.key) ? '' : shortExchange(r.exchange);
      const watched = this.opts.isWatchlisted?.(r.full) || false;
      html += `<div class="sr-row" data-i="${i}">
          <span class="sr-ticker">${esc(r.ticker)}</span>
          <span class="sr-name">${esc(r.name)}</span>
          <span class="sr-type">${esc(typeLabel(r.type))}</span>
          <span class="sr-src">${exch ? `<span class="sr-exch">${esc(typeLabel(exch))}</span>` : ''}<span class="sr-badge" data-src="${src.key}" title="${esc(t('search.dataFrom', { source: src.label }))}">${esc(src.label)}</span></span>
          <button type="button" class="sr-watch${watched ? ' on' : ''}" data-watch="${i}" aria-label="${esc(t(watched ? 'search.watch.remove' : 'search.watch.add'))}" aria-pressed="${watched}">${watched ? '✓' : '+'}</button>
        </div>`;
    });
    if (!rows.length && !(this.browsePending.has(this.category) && !q)) {
      const message = q
        ? this.searchPending ? t('search.searching') : t('search.noMatches')
        : this.category === 'all' ? t('search.typeToSearch') : t('search.browse.empty');
      html += `<div class="sr-empty">${esc(message)}</div>`;
    }
    this.list.innerHTML = html;
    this.active = 0;
    this.highlight();
    // Enter was pressed before results arrived: take the best match now.
    if (this.pendingEnter && this.rows.length) { this.pendingEnter = false; this.pick(0); }
  }

  highlight() {
    this.list.querySelectorAll('.sr-row').forEach((el) => {
      const on = Number(el.dataset.i) === this.active;
      el.classList.toggle('active', on);
      if (on) el.scrollIntoView({ block: 'nearest' });
    });
  }

  onKey(e) {
    if (e.key === 'ArrowDown') { this.active = Math.min(this.active + 1, this.rows.length - 1); this.highlight(); e.preventDefault(); }
    else if (e.key === 'ArrowUp') { this.active = Math.max(this.active - 1, 0); this.highlight(); e.preventDefault(); }
    else if (e.key === 'Enter') {
      if (this.rows.length) this.pick(this.active);
      else if (this.input.value.trim()) {
        // Results may still be loading: wait briefly for them, then fall back to the raw text.
        this.pendingEnter = true;
        const text = this.input.value.trim();
        setTimeout(() => { if (this.pendingEnter && this.isOpen) { this.pendingEnter = false; this.pickRaw(text); } }, 2500);
      }
    } else if (e.key === 'Escape') { this.close(); e.stopPropagation(); }
  }

  pick(i) {
    const r = this.rows[i];
    if (!r) return;
    this.close();
    this.onSelect(r.full, this.mode);
  }

  pickRaw(text) {
    this.close();
    const t = text.toUpperCase().replace(/\s+/g, '');
    if (/^(?:FX|OANDA):/.test(t)) return this.onSelect(`FX:${t.split(':').pop()}`, this.mode);
    if (/^(NSE|BSE):/.test(t)) return this.onSelect(`FYERS:${t}`, this.mode);
    const looksCrypto = /^[A-Z0-9]{2,12}(USDT|USDC|FDUSD|BTC|ETH|BNB)$/.test(t);
    const full = t.includes(':') ? t : looksCrypto ? `BINANCE:${t}` : `YAHOO:${t}`;
    this.onSelect(full, this.mode);
  }

  close() {
    this.el.hidden = true;
    this.pendingEnter = false;
    clearTimeout(this.yahooTimer);
  }
}
