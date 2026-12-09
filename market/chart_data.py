"""Candles, symbol catalog and market metadata for the Pine Script chart page.

Two sources sit behind one interface:
  * ``fyers`` — NSE/BSE stocks and indices via the Fyers history API.
  * ``fyers_nse`` — NSE-only Fyers symbols for the legacy Charts and Terminal pages.
  * ``fx``    — forex pairs, gold/silver futures and DXY via Yahoo Finance.

Bars are returned in the shape the chart expects: ``{time, open, high, low,
close, volume}`` with ``time`` = bar OPEN time in epoch milliseconds.
"""
from __future__ import annotations

import json
import logging
import math
import re
import threading
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Callable, Dict, List, Optional, Tuple
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

import pandas as pd
import requests

from market.global_market import fetch_scanner
from market.india_market import INDICES, NIFTY50_FALLBACK, SECTORS, FyersAuthError, _raise_for_error

logger = logging.getLogger(__name__)

IST = ZoneInfo("Asia/Kolkata")
NEW_YORK = ZoneInfo("America/New_York")

MASTER_URLS = {
    "NSE": "https://public.fyers.in/sym_details/NSE_CM.csv",
    "BSE": "https://public.fyers.in/sym_details/BSE_CM.csv",
}
# Fyers symbol-master column positions.
_COL_NAME, _COL_TICK, _COL_SESSION, _COL_SYMBOL, _COL_SHORT = 1, 4, 6, 9, 13

FYERS_NATIVE_MINUTES = {1, 2, 3, 5, 10, 15, 20, 30, 45, 60, 120, 180, 240}
FYERS_MAX_DAYS = {"intraday": 100, "D": 366}   # per-request range limits
NSE_SESSION = "0915-1530"
NSE_MINUTES_PER_DAY = 375

YF_INTRADAY = {1: "1m", 2: "2m", 5: "5m", 15: "15m", 30: "30m", 60: "60m", 90: "90m"}
# Furthest back Yahoo serves each interval, and the widest single request.
YF_LOOKBACK_DAYS = {"1m": 29, "2m": 59, "5m": 59, "15m": 59, "30m": 59, "60m": 729, "90m": 59}
YF_MAX_SPAN_DAYS = {"1m": 7}

MAX_BARS_PER_REQUEST = 3000

BINANCE_FAPI = "https://fapi.binance.com/fapi/v1"
BINANCE_INTERVALS = {1: "1m", 3: "3m", 5: "5m", 15: "15m", 30: "30m", 60: "1h", 120: "2h",
                     240: "4h", 360: "6h", 480: "8h", 720: "12h"}
BINANCE_PAGE = 1500
SPOT_BASIS_TTL = 10.0
AUTH_RETRY_SECONDS = 30      # don't re-send a rejected Fyers token on every chart poll
FAILURE_RETRY_SECONDS = 15   # other Fyers failures pause just that symbol
RATE_LIMIT_RETRIES = 4       # waits of 0.5 s, 1 s, 1.5 s, 2 s between attempts
RATE_LIMIT_WAIT_SECONDS = 0.5
CATALOG_REQUEST_TIMEOUT_SECONDS = 5


def _is_rate_limited(resp: dict) -> bool:
    return "requests/second" in str(resp.get("message") or "").lower()
CATALOG_RETRY_SECONDS = 600  # a failed symbol-master download is retried, not kept all day


@dataclass(frozen=True)
class FxSymbol:
    ticker: str
    yahoo: str
    description: str
    type: str
    decimals: int
    prefix: str = ""
    binance: str = ""   # real-time Binance USDⓈ-M perpetual used for candles
    spot_tv: str = ""   # TradingView spot symbol the candles are shifted onto


FX_SYMBOLS: List[FxSymbol] = [
    FxSymbol("EURUSD", "EURUSD=X", "Euro / US Dollar", "forex", 5),
    FxSymbol("GBPUSD", "GBPUSD=X", "British Pound / US Dollar", "forex", 5),
    FxSymbol("USDJPY", "JPY=X", "US Dollar / Japanese Yen", "forex", 3),
    FxSymbol("AUDUSD", "AUDUSD=X", "Australian Dollar / US Dollar", "forex", 5),
    FxSymbol("USDCAD", "CAD=X", "US Dollar / Canadian Dollar", "forex", 5),
    FxSymbol("USDCHF", "CHF=X", "US Dollar / Swiss Franc", "forex", 5),
    FxSymbol("NZDUSD", "NZDUSD=X", "New Zealand Dollar / US Dollar", "forex", 5),
    FxSymbol("EURJPY", "EURJPY=X", "Euro / Japanese Yen", "forex", 3),
    FxSymbol("GBPJPY", "GBPJPY=X", "British Pound / Japanese Yen", "forex", 3),
    FxSymbol("EURGBP", "EURGBP=X", "Euro / British Pound", "forex", 5),
    FxSymbol("USDINR", "INR=X", "US Dollar / Indian Rupee", "forex", 4),
    FxSymbol("EURINR", "EURINR=X", "Euro / Indian Rupee", "forex", 4),
    FxSymbol("GBPINR", "GBPINR=X", "British Pound / Indian Rupee", "forex", 4),
    FxSymbol("GC1!", "GC=F", "Gold Futures, continuous (Yahoo, delayed ~10-15 min)", "futures", 1, "COMEX"),
    FxSymbol("SI1!", "SI=F", "Silver Futures, continuous (Yahoo, delayed ~10-15 min)", "futures", 3, "COMEX"),
    # Free spot-metal candles don't exist: real-time Binance perps are shifted onto the live
    # TradingView spot price; Yahoo COMEX futures are the fallback.
    FxSymbol("XAUUSD", "GC=F", "Gold Spot / US Dollar (live, matched to TradingView OANDA:XAUUSD)", "commodity", 2,
             binance="XAUUSDT", spot_tv="OANDA:XAUUSD"),
    FxSymbol("XAGUSD", "SI=F", "Silver Spot / US Dollar (live, matched to TradingView TVC:SILVER)", "commodity", 3,
             binance="XAGUSDT", spot_tv="TVC:SILVER"),
    FxSymbol("DXY", "DX-Y.NYB", "US Dollar Index (Yahoo, delayed)", "index", 3, "ICE"),
    # Instruments the Forex page links to (previously charted by the removed Wickline app).
    FxSymbol("AUDJPY", "AUDJPY=X", "Australian Dollar / Japanese Yen", "forex", 3),
    FxSymbol("EURCHF", "EURCHF=X", "Euro / Swiss Franc", "forex", 5),
    FxSymbol("XPTUSD", "PL=F", "Platinum Futures, continuous (Yahoo, delayed)", "futures", 2, "NYMEX"),
    FxSymbol("XCUUSD", "HG=F", "Copper Futures, continuous (Yahoo, delayed)", "futures", 4, "COMEX"),
    FxSymbol("USOIL", "CL=F", "WTI Crude Oil Futures, continuous (Yahoo, delayed)", "futures", 2, "NYMEX"),
    FxSymbol("UKOIL", "BZ=F", "Brent Crude Oil Futures, continuous (Yahoo, delayed)", "futures", 2, "ICE"),
    FxSymbol("NATGAS", "NG=F", "Natural Gas Futures, continuous (Yahoo, delayed)", "futures", 3, "NYMEX"),
    FxSymbol("SP500", "^GSPC", "S&P 500 Index (Yahoo, delayed)", "index", 2, "INDEX"),
    FxSymbol("DOW", "^DJI", "Dow Jones Industrial Average (Yahoo, delayed)", "index", 2, "INDEX"),
    FxSymbol("NASDAQ", "^IXIC", "Nasdaq Composite (Yahoo, delayed)", "index", 2, "INDEX"),
    FxSymbol("FTSE100", "^FTSE", "FTSE 100 (Yahoo, delayed)", "index", 2, "INDEX"),
    FxSymbol("DAX", "^GDAXI", "DAX (Yahoo, delayed)", "index", 2, "INDEX"),
    FxSymbol("CAC40", "^FCHI", "CAC 40 (Yahoo, delayed)", "index", 2, "INDEX"),
    FxSymbol("NIKKEI", "^N225", "Nikkei 225 (Yahoo, delayed)", "index", 2, "INDEX"),
    FxSymbol("HANGSENG", "^HSI", "Hang Seng (Yahoo, delayed)", "index", 2, "INDEX"),
    FxSymbol("SHANGHAI", "000001.SS", "SSE Composite (Yahoo, delayed)", "index", 2, "INDEX"),
    FxSymbol("ASX200", "^AXJO", "S&P/ASX 200 (Yahoo, delayed)", "index", 2, "INDEX"),
    FxSymbol("KOSPI", "^KS11", "KOSPI (Yahoo, delayed)", "index", 2, "INDEX"),
]
_FX_BY_TICKER = {s.ticker: s for s in FX_SYMBOLS}


class ChartDataError(RuntimeError):
    """Raised for requests the chart page should report to the user."""


# ── Timeframes ───────────────────────────────────────────────────────────────

def parse_timeframe(tf: str) -> Tuple[str, int]:
    """Return (unit, count) with unit in {'min', 'D', 'W', 'M'}.

    Accepts the chart's TradingView-style strings: '5', '60', '240', 'D', '1D',
    'W', 'M', plus '15m' / '4h' forms. Upper-case 'M' is a month; 'm' a minute.
    """
    m = re.fullmatch(r"\s*(\d*)\s*([mhHDdWwM]?)\s*", tf or "")
    if not m or (not m.group(1) and not m.group(2)):
        raise ChartDataError(f"Unsupported timeframe: {tf!r}")
    n = int(m.group(1) or 1)
    unit = m.group(2)
    if n <= 0:
        raise ChartDataError(f"Unsupported timeframe: {tf!r}")
    if unit in ("", "m"):
        return "min", n
    if unit in ("h", "H"):
        return "min", n * 60
    if unit in ("D", "d"):
        return "D", n
    if unit in ("W", "w"):
        if n != 1:
            raise ChartDataError(f"Unsupported timeframe: {tf!r}")
        return "W", 1
    if n != 1:
        raise ChartDataError(f"Unsupported timeframe: {tf!r}")
    return "M", 1


def _resample(df: pd.DataFrame, unit: str, n: int, tz: ZoneInfo, intraday_anchor_min: int) -> pd.DataFrame:
    """Aggregate OHLCV to a coarser bar. Intraday bins start at the session open."""
    local = df.tz_convert(tz)
    if unit == "min":
        rule = dict(rule=f"{n}min", origin="start_day", offset=f"{intraday_anchor_min}min")
    elif unit == "W":
        rule = dict(rule="W-MON", label="left", closed="left")
    elif unit == "M":
        rule = dict(rule="MS")
    elif n > 1:
        # Hours, not "nD": pandas ignores origin for day frequencies. Epoch-anchored so
        # n-day bar boundaries don't move with the requested window.
        rule = dict(rule=f"{n * 24}h", origin="epoch")
    else:
        rule = dict(rule="D")
    out = local.resample(**rule).agg(
        {"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"}
    ).dropna(subset=["open"])
    return out.tz_convert("UTC")


def _to_bars(df: pd.DataFrame, frm_ms: Optional[int], to_ms: Optional[int], limit: Optional[int]) -> List[dict]:
    if df.empty:
        return []
    # Unit-agnostic: pandas 3 may store datetimes in s/ms/us rather than ns.
    ms = (df.index - pd.Timestamp(0, tz="UTC")) // pd.Timedelta(milliseconds=1)
    df = df.assign(time=ms.astype("int64"))
    if frm_ms is not None:
        df = df[df["time"] >= frm_ms]
    if to_ms is not None:
        df = df[df["time"] <= to_ms]
    df = df[~df["time"].duplicated(keep="last")].sort_values("time")
    if limit:
        df = df.tail(limit)
    return [
        {"time": int(r.time), "open": float(r.open), "high": float(r.high), "low": float(r.low),
         "close": float(r.close), "volume": float(r.volume or 0.0)}
        for r in df.itertuples(index=False)
    ]


def _lookback_days(unit: str, n: int, limit: int, minutes_per_day: float, days_per_week: float) -> float:
    if unit == "min":
        trading_days = limit * n / minutes_per_day
    elif unit == "D":
        trading_days = limit * n
    elif unit == "W":
        trading_days = limit * days_per_week
    else:
        trading_days = limit * days_per_week * 4.35
    # Calendar padding covers weekends and exchange holidays.
    return trading_days * 7 / days_per_week * 1.15 + 4


# ── Calendars ────────────────────────────────────────────────────────────────

def nse_calendar(frm_ms: int, to_ms: int) -> List[Tuple[int, int]]:
    """09:15-15:30 IST windows on NSE trading days (weekends and exchange holidays skipped)."""
    from market.holidays import is_trading_day

    out = []
    day = datetime.fromtimestamp(frm_ms / 1000, IST).date() - timedelta(days=1)
    last = datetime.fromtimestamp(to_ms / 1000, IST).date()
    while day <= last:
        if is_trading_day(day):
            start = datetime(day.year, day.month, day.day, 9, 15, tzinfo=IST)
            end = datetime(day.year, day.month, day.day, 15, 30, tzinfo=IST)
            s, e = int(start.timestamp() * 1000), int(end.timestamp() * 1000)
            if e > frm_ms and s < to_ms:
                out.append((s, e))
        day += timedelta(days=1)
    return out


def fx_calendar(frm_ms: int, to_ms: int) -> List[Tuple[int, int]]:
    """Spot FX week: Sunday 17:00 to Friday 17:00 New York time (DST-aware)."""
    out = []
    day = datetime.fromtimestamp(frm_ms / 1000, NEW_YORK).date() - timedelta(days=7)
    last = datetime.fromtimestamp(to_ms / 1000, NEW_YORK).date()
    sunday = day - timedelta(days=(day.weekday() + 1) % 7)
    while sunday <= last:
        start = datetime(sunday.year, sunday.month, sunday.day, 17, 0, tzinfo=NEW_YORK)
        friday = sunday + timedelta(days=5)
        end = datetime(friday.year, friday.month, friday.day, 17, 0, tzinfo=NEW_YORK)
        s, e = int(start.timestamp() * 1000), int(end.timestamp() * 1000)
        if e > frm_ms and s < to_ms:
            out.append((s, e))
        sunday += timedelta(days=7)
    return out


def _tick_meta(mintick: float) -> dict:
    decimals = max(0, -int(math.floor(math.log10(mintick)))) if mintick > 0 else 2
    pricescale = 10 ** decimals
    return {"mintick": mintick, "pricescale": pricescale, "minmove": max(1, round(mintick * pricescale))}


# ── Fyers symbol catalog ─────────────────────────────────────────────────────

def parse_master(exchange: str, text: str) -> Dict[str, dict]:
    """Index a Fyers symbol master by TradingView-style ticker (e.g. RELIANCE, NIFTY)."""
    rank = {"EQ": 0, "INDEX": 1, "BE": 2}
    keep_suffixes = {"EQ", "BE", "INDEX"} if exchange == "NSE" else {"INDEX"}
    display = dict(INDICES + SECTORS)
    best: Dict[str, Tuple[int, dict]] = {}
    for line in text.splitlines():
        cols = line.split(",")
        if len(cols) <= _COL_SHORT:
            continue
        fy_symbol = cols[_COL_SYMBOL].strip()
        suffix = fy_symbol.rsplit("-", 1)[-1] if "-" in fy_symbol else ""
        if suffix not in keep_suffixes:
            continue
        ticker = (cols[_COL_SHORT].strip() or fy_symbol.split(":", 1)[-1].rsplit("-", 1)[0]).upper().replace(" ", "")
        try:
            tick = float(cols[_COL_TICK])
        except ValueError:
            tick = 0.05
        session = cols[_COL_SESSION].split("|")[0].strip() or NSE_SESSION
        entry = {
            "ticker": ticker,
            "fyers": fy_symbol,
            "description": display.get(fy_symbol) or cols[_COL_NAME].strip() or ticker,
            "type": "index" if suffix == "INDEX" else "stock",
            "prefix": exchange,
            "mintick": tick if tick > 0 else 0.05,
            "session": session if re.fullmatch(r"\d{4}-\d{4}", session) else NSE_SESSION,
        }
        r = rank.get(suffix, 9)
        if ticker not in best or r < best[ticker][0]:
            best[ticker] = (r, entry)
    return {t: e for t, (_, e) in best.items()}


def fallback_catalog() -> Dict[str, Dict[str, dict]]:
    """Minimal catalog used when the Fyers symbol master can't be downloaded.

    Tickers match what parse_master derives from the master file.
    """
    renamed = {"NIFTY50": "NIFTY", "NIFTYBANK": "BANKNIFTY"}
    nse: Dict[str, dict] = {}
    bse: Dict[str, dict] = {}
    for sym, name in INDICES + SECTORS:
        exch, rest = sym.split(":", 1)
        stem = rest.replace("-INDEX", "")
        ticker = renamed.get(stem, stem)
        target = bse if exch == "BSE" else nse
        target[ticker] = {"ticker": ticker, "fyers": sym, "description": name, "type": "index",
                          "prefix": exch, "mintick": 0.05, "session": NSE_SESSION}
    for s in NIFTY50_FALLBACK:
        nse[s] = {"ticker": s, "fyers": f"NSE:{s}-EQ", "description": s, "type": "stock",
                  "prefix": "NSE", "mintick": 0.05, "session": NSE_SESSION}
    return {"NSE": nse, "BSE": bse}


# ── Service ──────────────────────────────────────────────────────────────────

class ChartDataService:
    def __init__(self, client, get: Callable[..., requests.Response] = requests.get, yf_module=None,
                 spot_quote: Optional[Callable[[str], Optional[float]]] = None):
        self.client = client
        self._get = get
        self._yf = yf_module
        self._spot_quote = spot_quote or _tradingview_close
        self._basis: Dict[str, Tuple[float, float]] = {}
        self._catalog: Optional[Dict[str, Dict[str, dict]]] = None
        self._catalog_day: Optional[date] = None
        self._catalog_retry_at: Optional[float] = None
        self._catalog_lock = threading.Lock()
        self._yf_lock = threading.Lock()
        self._cache: Dict[tuple, Tuple[float, List[dict]]] = {}
        self._cache_lock = threading.Lock()
        # Fyers failure backoff: key None = token rejected (all symbols), else one symbol.
        self._fyers_failures: Dict[Optional[str], Tuple[float, float, Exception]] = {}

    # Catalog -----------------------------------------------------------------

    def _load_catalog(self) -> Dict[str, Dict[str, dict]]:
        today = datetime.now(IST).date()
        with self._catalog_lock:
            if self._catalog is not None and self._catalog_day == today and (
                self._catalog_retry_at is None or time.monotonic() < self._catalog_retry_at
            ):
                return self._catalog
            catalog: Dict[str, Dict[str, dict]] = {}
            for exch, url in MASTER_URLS.items():
                try:
                    resp = self._get(url, timeout=CATALOG_REQUEST_TIMEOUT_SECONDS)
                    resp.raise_for_status()
                    catalog[exch] = parse_master(exch, resp.text)
                except Exception as exc:
                    logger.warning("Fyers %s symbol master unavailable: %s", exch, exc)
            complete = all(catalog.get(exch) for exch in MASTER_URLS)
            if not catalog.get("NSE"):
                fallback = fallback_catalog()
                catalog = {k: {**fallback[k], **catalog.get(k, {})} for k in fallback}
            self._catalog, self._catalog_day = catalog, today
            self._catalog_retry_at = None if complete else time.monotonic() + CATALOG_RETRY_SECONDS
            return catalog

    def _resolve_fyers(self, ticker: str) -> dict:
        catalog = self._load_catalog()
        exch, _, bare = ticker.upper().rpartition(":")
        for e in ([exch] if exch else ["NSE", "BSE"]):
            entry = catalog.get(e, {}).get(bare)
            if entry:
                return entry
        raise ChartDataError(f"Unknown NSE/BSE symbol: {ticker}")

    def _resolve_provider_fyers(self, provider: str, ticker: str) -> dict:
        entry = self._resolve_fyers(ticker)
        if provider == "fyers_nse" and entry["prefix"] != "NSE":
            raise ChartDataError("Only NSE symbols are available in this chart.")
        return entry

    def symbols(self, provider: str) -> List[dict]:
        if provider in ("fyers", "fyers_nse"):
            catalog = self._load_catalog()
            exchanges = ("NSE",) if provider == "fyers_nse" else ("NSE", "BSE")
            rows = [e for exch in exchanges for e in catalog.get(exch, {}).values()]
            rows.sort(key=lambda e: (e["type"] != "index", e["ticker"]))
            return [{"ticker": e["ticker"], "description": e["description"], "type": e["type"],
                     "prefix": e["prefix"]} for e in rows]
        if provider == "fx":
            return [{"ticker": s.ticker, "description": s.description, "type": s.type,
                     **({"prefix": s.prefix} if s.prefix else {})} for s in FX_SYMBOLS]
        raise ChartDataError(f"Unknown provider: {provider}")

    def symbol_info(self, provider: str, ticker: str) -> dict:
        if provider in ("fyers", "fyers_nse"):
            e = self._resolve_provider_fyers(provider, ticker)
            return {
                "ticker": e["ticker"], "tickerid": f"{e['prefix']}:{e['ticker']}",
                "main_tickerid": f"{e['prefix']}:{e['ticker']}", "description": e["description"],
                "prefix": e["prefix"], "root": e["ticker"], "type": e["type"],
                "basecurrency": "INR", "currency": "INR", "timezone": "Asia/Kolkata",
                "session": e["session"], "pointvalue": 1, **_tick_meta(e["mintick"]),
            }
        s = self._fx(ticker)
        is_fx = s.type == "forex"
        return {
            "ticker": s.ticker, "tickerid": f"{s.prefix or 'FX'}:{s.ticker}",
            "main_tickerid": f"{s.prefix or 'FX'}:{s.ticker}", "description": s.description,
            "prefix": s.prefix or "FX", "root": re.sub(r"\d*!$", "", s.ticker), "type": s.type,
            "basecurrency": s.ticker[:3] if is_fx else "USD", "currency": s.ticker[3:6] if is_fx else "USD",
            "timezone": "America/New_York", "session": "1700-1700", "pointvalue": 1,
            **_tick_meta(10 ** -s.decimals),
        }

    def calendar(self, provider: str, ticker: str, frm_ms: int, to_ms: int) -> List[Tuple[int, int]]:
        if provider in ("fyers", "fyers_nse"):
            self._resolve_provider_fyers(provider, ticker)
            return nse_calendar(frm_ms, to_ms)
        self._fx(ticker)
        return fx_calendar(frm_ms, to_ms)

    @staticmethod
    def _fx(ticker: str) -> FxSymbol:
        s = _FX_BY_TICKER.get(ticker.upper().rpartition(":")[2])
        if not s:
            raise ChartDataError(f"Unknown forex/commodity symbol: {ticker}")
        return s

    # Bars --------------------------------------------------------------------

    def bars(self, provider: str, ticker: str, timeframe: str,
             frm_ms: Optional[int] = None, to_ms: Optional[int] = None, limit: Optional[int] = None) -> List[dict]:
        unit, n = parse_timeframe(timeframe)
        limit = min(int(limit), MAX_BARS_PER_REQUEST) if limit else (None if frm_ms else 500)
        now_ms = int(time.time() * 1000)
        live = to_ms is None or to_ms >= now_ms - 60_000
        key = (provider, ticker.upper(), timeframe, frm_ms, None if live else to_ms, limit)
        is_fyers = provider in ("fyers", "fyers_nse")
        ttl = (2.0 if is_fyers else 8.0) if live else 300.0
        with self._cache_lock:
            hit = self._cache.get(key)
            if hit and time.monotonic() - hit[0] < ttl:
                return hit[1]

        if is_fyers:
            entry = self._resolve_provider_fyers(provider, ticker)
            now = time.monotonic()
            for scope in (None, entry["fyers"]):
                failed = self._fyers_failures.get(scope)
                if failed and now - failed[0] < failed[1]:
                    raise failed[2]
            try:
                out = self._fyers_bars(entry, unit, n, frm_ms, to_ms, limit)
            except FyersAuthError as exc:
                self._fyers_failures[None] = (time.monotonic(), AUTH_RETRY_SECONDS, exc)
                raise
            except Exception as exc:
                if "requests/second" not in str(exc).lower():   # the rate limit is account-wide, not this symbol's fault
                    self._fyers_failures[entry["fyers"]] = (time.monotonic(), FAILURE_RETRY_SECONDS, exc)
                raise
            self._fyers_failures.pop(None, None)
            self._fyers_failures.pop(entry["fyers"], None)
        elif provider == "fx":
            out = self._fx_bars(self._fx(ticker), unit, n, frm_ms, to_ms, limit)
        else:
            raise ChartDataError(f"Unknown provider: {provider}")

        with self._cache_lock:
            if len(self._cache) > 500:
                self._cache.clear()
            self._cache[key] = (time.monotonic(), out)
        return out

    def _window(self, unit, n, frm_ms, to_ms, limit, minutes_per_day, days_per_week) -> Tuple[float, float]:
        end = (to_ms / 1000) if to_ms else time.time()
        if frm_ms is not None:
            return frm_ms / 1000, end
        return end - _lookback_days(unit, n, limit or 500, minutes_per_day, days_per_week) * 86400, end

    def _history(self, symbol: str, resolution: str, range_from: str, range_to: str) -> dict:
        """One Fyers history call. The 5 requests/second plan limit is shared with the scanners, so a
        rate-limit reply is retried after a short wait instead of being treated as a failed symbol."""
        payload = {"symbol": symbol, "resolution": resolution, "date_format": "1",
                   "range_from": range_from, "range_to": range_to, "cont_flag": "1"}
        for attempt in range(RATE_LIMIT_RETRIES + 1):
            resp = self.client.fyers.history(data=payload)
            if not _is_rate_limited(resp) or attempt == RATE_LIMIT_RETRIES:
                return resp
            time.sleep(RATE_LIMIT_WAIT_SECONDS * (attempt + 1))
        return resp

    def _fyers_bars(self, entry, unit, n, frm_ms, to_ms, limit) -> List[dict]:
        if unit == "min":
            native = n if n in FYERS_NATIVE_MINUTES else max(m for m in FYERS_NATIVE_MINUTES if n % m == 0)
            resolution, span = str(native), FYERS_MAX_DAYS["intraday"]
        else:
            native, resolution, span = None, "D", FYERS_MAX_DAYS["D"]

        start, end = self._window(unit, n, frm_ms, to_ms, limit, NSE_MINUTES_PER_DAY, 5)
        candles: List[list] = []
        cursor = datetime.fromtimestamp(start, IST).date()
        last_day = datetime.fromtimestamp(end, IST).date()
        while cursor <= last_day:
            stop = min(last_day, cursor + timedelta(days=span - 1))
            resp = self._history(entry["fyers"], resolution, cursor.isoformat(), stop.isoformat())
            if resp.get("s") != "no_data":
                _raise_for_error(resp, "history")
                candles.extend(resp.get("candles") or [])
            cursor = stop + timedelta(days=1)

        if not candles:
            return []
        df = pd.DataFrame(candles, columns=["ts", "open", "high", "low", "close", "volume"])
        df.index = pd.to_datetime(df.pop("ts"), unit="s", utc=True)
        df = df[~df.index.duplicated(keep="last")].sort_index().astype(float)
        if (unit == "min" and native != n) or unit in ("W", "M") or (unit == "D" and n > 1):
            df = _resample(df, unit, n, IST, 9 * 60 + 15)
        return _to_bars(df, frm_ms, to_ms, limit)

    def _yf_history(self, yahoo: str, interval: str, start: datetime, end: datetime) -> pd.DataFrame:
        yf = self._yf
        if yf is None:
            import yfinance as yf  # imported lazily: slow and only needed for this page
            self._yf = yf
        with self._yf_lock:  # yfinance shares global state across threads
            df = yf.Ticker(yahoo).history(start=start, end=end, interval=interval, auto_adjust=False, prepost=False)
        if df is None or df.empty:
            return pd.DataFrame(columns=["open", "high", "low", "close", "volume"])
        df = df.rename(columns=str.lower)[["open", "high", "low", "close", "volume"]]
        idx = df.index if df.index.tz is not None else df.index.tz_localize("UTC")
        df.index = idx.tz_convert("UTC")
        return df.astype(float)

    def _fx_bars(self, sym: FxSymbol, unit, n, frm_ms, to_ms, limit) -> List[dict]:
        if sym.binance:
            try:
                return self._binance_bars(sym, unit, n, frm_ms, to_ms, limit)
            except Exception as exc:
                logger.warning("Binance %s failed, using Yahoo %s: %s", sym.binance, sym.yahoo, exc)
        if unit == "min":
            native = n if n in YF_INTRADAY else max(m for m in YF_INTRADAY if n % m == 0)
            interval = YF_INTRADAY[native]
        else:
            native, interval = None, {"D": "1d", "W": "1wk", "M": "1mo"}[unit]

        start_s, end_s = self._window(unit, n, frm_ms, to_ms, limit, 1440, 5)
        start = datetime.fromtimestamp(start_s, timezone.utc)
        end = datetime.fromtimestamp(end_s, timezone.utc) + timedelta(minutes=1)
        if interval in YF_LOOKBACK_DAYS:
            earliest = datetime.now(timezone.utc) - timedelta(days=YF_LOOKBACK_DAYS[interval])
            if end <= earliest:
                return []   # older than Yahoo keeps: lets the chart stop backfilling
            start = max(start, earliest)

        span = timedelta(days=YF_MAX_SPAN_DAYS.get(interval, 100_000))
        frames, cursor = [], start
        while cursor < end:
            stop = min(end, cursor + span)
            frames.append(self._yf_history(sym.yahoo, interval, cursor, stop))
            cursor = stop
        frames = [f for f in frames if not f.empty]
        if not frames:
            return []
        df = pd.concat(frames)
        df = df[~df.index.duplicated(keep="last")].sort_index()
        if unit == "min" and native != n:
            df = _resample(df, unit, n, ZoneInfo("UTC"), 0)
        elif unit == "D" and n > 1:
            df = _resample(df, unit, n, ZoneInfo("UTC"), 0)
        return _to_bars(df, frm_ms, to_ms, limit)

    def _binance_json(self, path: str, **params):
        resp = self._get(f"{BINANCE_FAPI}/{path}?{urlencode(params)}", timeout=15)
        resp.raise_for_status()
        return json.loads(resp.text)

    def _spot_basis(self, sym: FxSymbol) -> float:
        """TradingView spot minus the perp price, so shifted candles match TradingView."""
        hit = self._basis.get(sym.ticker)
        if hit and time.monotonic() - hit[0] < SPOT_BASIS_TTL:
            return hit[1]
        basis = hit[1] if hit else 0.0
        try:
            spot = self._spot_quote(sym.spot_tv)
            perp = float(self._binance_json("ticker/price", symbol=sym.binance)["price"])
            if spot:
                basis = float(spot) - perp
        except Exception as exc:
            logger.warning("Spot basis for %s unavailable, keeping %.3f: %s", sym.ticker, basis, exc)
        self._basis[sym.ticker] = (time.monotonic(), basis)
        return basis

    def _binance_bars(self, sym: FxSymbol, unit, n, frm_ms, to_ms, limit) -> List[dict]:
        if unit == "min":
            native = n if n in BINANCE_INTERVALS else max(m for m in BINANCE_INTERVALS if n % m == 0)
            interval, step_ms = BINANCE_INTERVALS[native], native * 60_000
        else:
            native = None
            interval, step_ms = {"D": ("1d", 86_400_000), "W": ("1w", 7 * 86_400_000),
                                 "M": ("1M", 28 * 86_400_000)}[unit]

        start_s, end_s = self._window(unit, n, frm_ms, to_ms, limit, 1440, 5)
        cursor, end_ms = int(start_s * 1000), int(end_s * 1000)
        rows: List[list] = []
        for _ in range(40):
            page = self._binance_json("klines", symbol=sym.binance, interval=interval,
                                      startTime=cursor, endTime=end_ms, limit=BINANCE_PAGE)
            rows.extend(page)
            if len(page) < BINANCE_PAGE:
                break
            cursor = int(page[-1][0]) + step_ms
        if not rows:
            return []

        df = pd.DataFrame([r[:6] for r in rows], columns=["ts", "open", "high", "low", "close", "volume"])
        df.index = pd.to_datetime(df.pop("ts").astype("int64"), unit="ms", utc=True)
        df = df[~df.index.duplicated(keep="last")].sort_index().astype(float)
        # Perps trade 24/7; keep the spot FX week so bars line up with the chart calendar.
        if unit == "min":
            ny = df.index.tz_convert(NEW_YORK)
            closed = (ny.dayofweek == 5) | ((ny.dayofweek == 4) & (ny.hour >= 17)) | ((ny.dayofweek == 6) & (ny.hour < 17))
            df = df[~closed]
        elif unit == "D":
            df = df[df.index.dayofweek < 5]
        if unit == "min" and native != n:
            df = _resample(df, unit, n, ZoneInfo("UTC"), 0)
        elif unit == "D" and n > 1:
            df = _resample(df, unit, n, ZoneInfo("UTC"), 0)

        basis = self._spot_basis(sym)
        df[["open", "high", "low", "close"]] += basis
        return _to_bars(df, frm_ms, to_ms, limit)


def _tradingview_close(tv_symbol: str) -> Optional[float]:
    return fetch_scanner("cfd", [tv_symbol]).get(tv_symbol, {}).get("close")
