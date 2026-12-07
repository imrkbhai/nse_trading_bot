"""Live Indian market snapshot built from Fyers quotes.

A background thread polls Fyers and keeps the latest snapshot in memory so
dashboard requests never hit the broker API directly.
"""
from __future__ import annotations

import logging
import re
import threading
import time
from datetime import date, datetime, timedelta
from typing import Callable, Dict, Iterable, List, Optional, Tuple
from zoneinfo import ZoneInfo

import requests

from market.nse_india import fetch_nse_live_market_data

logger = logging.getLogger(__name__)

IST = ZoneInfo("Asia/Kolkata")

# Symbols verified against Fyers' public symbol master (NSE_CM / BSE_CM).
INDICES: List[Tuple[str, str]] = [
    ("NSE:NIFTY50-INDEX", "NIFTY 50"),
    ("NSE:NIFTYBANK-INDEX", "BANK NIFTY"),
    ("NSE:FINNIFTY-INDEX", "FIN NIFTY"),
    ("NSE:MIDCPNIFTY-INDEX", "MIDCAP SELECT"),
    ("NSE:NIFTYNXT50-INDEX", "NIFTY NEXT 50"),
    ("NSE:NIFTYIT-INDEX", "NIFTY IT"),
    ("BSE:SENSEX-INDEX", "SENSEX"),
    ("NSE:INDIAVIX-INDEX", "INDIA VIX"),
]

SECTORS: List[Tuple[str, str]] = [
    ("NSE:NIFTYIT-INDEX", "IT"),
    ("NSE:NIFTYPVTBANK-INDEX", "Pvt Bank"),
    ("NSE:NIFTYPSUBANK-INDEX", "PSU Bank"),
    ("NSE:NIFTYAUTO-INDEX", "Auto"),
    ("NSE:NIFTYPHARMA-INDEX", "Pharma"),
    ("NSE:NIFTYHEALTHCARE-INDEX", "Healthcare"),
    ("NSE:NIFTYFMCG-INDEX", "FMCG"),
    ("NSE:NIFTYMETAL-INDEX", "Metal"),
    ("NSE:NIFTYENERGY-INDEX", "Energy"),
    ("NSE:NIFTYOILANDGAS-INDEX", "Oil & Gas"),
    ("NSE:NIFTYREALTY-INDEX", "Realty"),
    ("NSE:NIFTYMEDIA-INDEX", "Media"),
    ("NSE:NIFTYINFRA-INDEX", "Infra"),
    ("NSE:NIFTYCONSRDURBL-INDEX", "Cons. Durables"),
    ("NSE:NIFTYCAPITALMKT-INDEX", "Capital Mkt"),
    ("NSE:NIFTYINDDEFENCE-INDEX", "Defence"),
]

NIFTY50_CSV_URL = "https://nsearchives.nseindia.com/content/indices/ind_nifty50list.csv"

# Used only when NSE's constituent file can't be downloaded.
NIFTY50_FALLBACK: List[str] = [
    "ADANIENT", "ADANIPORTS", "APOLLOHOSP", "ASIANPAINT", "AXISBANK", "BSE",
    "BAJAJ-AUTO", "BAJFINANCE", "BAJAJFINSV", "BEL", "BHARTIARTL", "CIPLA",
    "COALINDIA", "DRREDDY", "EICHERMOT", "ETERNAL", "GRASIM", "HCLTECH",
    "HDFCBANK", "HDFCLIFE", "HINDALCO", "HINDUNILVR", "ICICIBANK", "ITC",
    "INFY", "INDIGO", "JSWSTEEL", "JIOFIN", "KOTAKBANK", "LT", "M&M",
    "MARUTI", "MAXHEALTH", "NTPC", "NESTLEIND", "ONGC", "POWERGRID",
    "RELIANCE", "SBILIFE", "SHRIRAMFIN", "SBIN", "SUNPHARMA", "TCS",
    "TATACONSUM", "TMPV", "TATASTEEL", "TECHM", "TITAN", "TRENT", "ULTRACEMCO",
]

CHART_RESOLUTIONS = {"1", "3", "5", "15"}
_QUOTE_BATCH = 50          # Fyers quotes endpoint limit per request
_NSE_MIN_REFRESH_SECONDS = 30.0
_AUTH_ERROR_CODES = {-8, -15, -16, -17}
_IST_OFFSET_SECONDS = 19800  # lightweight-charts renders epoch seconds as UTC
_NSE_INDEX_ALIASES = {
    "NSE:NIFTY50-INDEX": ("NIFTY 50",),
    "NSE:NIFTYBANK-INDEX": ("NIFTY BANK", "BANK NIFTY"),
    "NSE:FINNIFTY-INDEX": ("NIFTY FINANCIAL SERVICES", "NIFTY FIN SERVICE", "FIN NIFTY"),
    "NSE:MIDCPNIFTY-INDEX": ("NIFTY MIDCAP SELECT", "MIDCAP SELECT"),
    "NSE:NIFTYNXT50-INDEX": ("NIFTY NEXT 50",),
    "NSE:NIFTYIT-INDEX": ("NIFTY IT",),
    "BSE:SENSEX-INDEX": ("SENSEX",),
    "NSE:INDIAVIX-INDEX": ("INDIA VIX",),
    "NSE:NIFTYPVTBANK-INDEX": ("NIFTY PRIVATE BANK", "NIFTY PVT BANK"),
    "NSE:NIFTYPSUBANK-INDEX": ("NIFTY PSU BANK",),
    "NSE:NIFTYAUTO-INDEX": ("NIFTY AUTO",),
    "NSE:NIFTYPHARMA-INDEX": ("NIFTY PHARMA",),
    "NSE:NIFTYHEALTHCARE-INDEX": ("NIFTY HEALTHCARE",),
    "NSE:NIFTYFMCG-INDEX": ("NIFTY FMCG",),
    "NSE:NIFTYMETAL-INDEX": ("NIFTY METAL",),
    "NSE:NIFTYENERGY-INDEX": ("NIFTY ENERGY",),
    "NSE:NIFTYOILANDGAS-INDEX": ("NIFTY OIL & GAS", "NIFTY OIL AND GAS"),
    "NSE:NIFTYREALTY-INDEX": ("NIFTY REALTY",),
    "NSE:NIFTYMEDIA-INDEX": ("NIFTY MEDIA",),
    "NSE:NIFTYINFRA-INDEX": ("NIFTY INFRA",),
    "NSE:NIFTYCONSRDURBL-INDEX": ("NIFTY CONSUMER DURABLES",),
    "NSE:NIFTYCAPITALMKT-INDEX": ("NIFTY CAPITAL MARKETS", "NIFTY CAPITAL MARKET"),
    "NSE:NIFTYINDDEFENCE-INDEX": ("NIFTY INDIA DEFENCE", "NIFTY DEFENCE"),
}


class FyersAuthError(RuntimeError):
    pass


def _num(value) -> Optional[float]:
    try:
        return None if value is None else float(str(value).replace(",", ""))
    except (TypeError, ValueError):
        return None


def _raise_for_error(resp: dict, what: str) -> None:
    if resp.get("s") == "ok":
        return
    code = resp.get("code")
    message = str(resp.get("message") or resp)
    if code in _AUTH_ERROR_CODES or "token" in message.lower():
        raise FyersAuthError(message)
    raise RuntimeError(f"Fyers {what} failed: {message}")


def parse_quotes(resp: dict) -> Dict[str, dict]:
    """Map a Fyers quotes response to normalised quote dicts keyed by symbol."""
    _raise_for_error(resp, "quotes")
    out: Dict[str, dict] = {}
    for item in resp.get("d") or []:
        if item.get("s") != "ok":
            continue
        v = item.get("v") or {}
        ltp = _num(v.get("lp"))
        symbol = item.get("n") or v.get("symbol")
        if ltp is None or not symbol:
            continue
        out[symbol] = {
            "ltp": ltp,
            "change": _num(v.get("ch")) or 0.0,
            "change_pct": _num(v.get("chp")) or 0.0,
            "open": _num(v.get("open_price")),
            "high": _num(v.get("high_price")),
            "low": _num(v.get("low_price")),
            "prev_close": _num(v.get("prev_close_price")),
            "volume": _num(v.get("volume")),
        }
    return out


def parse_market_open(resp: dict) -> Optional[bool]:
    """NSE cash-market open state from Fyers market_status, if reported."""
    if resp.get("s") != "ok":
        return None
    for seg in resp.get("marketStatus") or []:
        # exchange 10 = NSE, segment 10 = capital market; block-deal/auction sessions are listed too
        if seg.get("exchange") == 10 and seg.get("segment") == 10 and seg.get("market_type", "NORMAL") == "NORMAL":
            return str(seg.get("status", "")).upper() == "OPEN"
    return None


def is_nse_session(now: datetime) -> bool:
    """Clock-based fallback using weekday hours and the NSE holiday calendar."""
    from market.holidays import is_trading_day

    now = now.astimezone(IST)
    if not is_trading_day(now.date()):
        return False
    minutes = now.hour * 60 + now.minute
    return 9 * 60 + 15 <= minutes <= 15 * 60 + 30


def load_nifty50_constituents(
    get: Callable[..., requests.Response] = requests.get,
) -> List[dict]:
    try:
        resp = get(NIFTY50_CSV_URL, headers={"User-Agent": "Mozilla/5.0"}, timeout=15)
        resp.raise_for_status()
        lines = resp.text.strip().splitlines()
        header = [h.strip() for h in lines[0].split(",")]
        sym_i, ind_i = header.index("Symbol"), header.index("Industry")
        rows = []
        for line in lines[1:]:
            cols = line.split(",")
            if len(cols) > max(sym_i, ind_i) and cols[sym_i].strip():
                rows.append({"name": cols[sym_i].strip(), "industry": cols[ind_i].strip()})
        if len(rows) >= 40:
            return [dict(r, symbol=f"NSE:{r['name']}-EQ") for r in rows]
        logger.warning("NIFTY 50 list from NSE looked incomplete (%d rows)", len(rows))
    except Exception as exc:
        logger.warning("Could not download NIFTY 50 constituents: %s", exc)
    return [{"symbol": f"NSE:{s}-EQ", "name": s, "industry": ""} for s in NIFTY50_FALLBACK]


def _with_names(pairs: Iterable[Tuple[str, str]], quotes: Dict[str, dict]) -> List[dict]:
    return [dict(quotes[sym], symbol=sym, name=name) for sym, name in pairs if sym in quotes]


def rank_intraday_candidates(stocks: List[dict], limit: int = 10) -> List[dict]:
    candidates = []
    for stock in stocks:
        volume = _num(stock.get("volume"))
        ltp = _num(stock.get("ltp"))
        prev_close = _num(stock.get("prev_close"))
        high = _num(stock.get("high"))
        low = _num(stock.get("low"))
        if volume is None or volume <= 0 or ltp is None:
            continue

        range_pct = (
            max(0.0, high - low) / prev_close * 100
            if high is not None and low is not None and prev_close is not None and prev_close > 0
            else abs(_num(stock.get("change_pct")) or 0.0)
        )
        candidates.append({
            "symbol": stock["symbol"],
            "name": stock["name"],
            "industry": stock.get("industry", ""),
            "ltp": ltp,
            "change_pct": _num(stock.get("change_pct")) or 0.0,
            "volume": volume,
            "range_pct": range_pct,
        })

    if not candidates or limit <= 0:
        return []

    volumes = [candidate["volume"] for candidate in candidates]
    ranges = [candidate["range_pct"] for candidate in candidates]
    for candidate in candidates:
        volume_rank = sum(value <= candidate["volume"] for value in volumes) / len(volumes) * 100
        range_rank = sum(value <= candidate["range_pct"] for value in ranges) / len(ranges) * 100
        candidate["score"] = round(volume_rank * 0.55 + range_rank * 0.45, 1)

    return sorted(
        candidates,
        key=lambda candidate: (
            -candidate["score"],
            -candidate["volume"],
            -candidate["range_pct"],
            candidate["symbol"],
        ),
    )[:limit]


def build_snapshot(
    quotes: Dict[str, dict],
    constituents: List[dict],
    market_open: bool,
    now: datetime,
) -> dict:
    stocks = [
        dict(quotes[c["symbol"]], symbol=c["symbol"], name=c["name"], industry=c.get("industry", ""))
        for c in constituents
        if c["symbol"] in quotes
    ]
    by_change = sorted(stocks, key=lambda s: s["change_pct"], reverse=True)
    advances = sum(1 for s in stocks if s["change_pct"] > 0)
    declines = sum(1 for s in stocks if s["change_pct"] < 0)
    return {
        "status": "ok",
        "message": "",
        "updated": now.astimezone(IST).isoformat(),
        "market_open": market_open,
        "indices": _with_names(INDICES, quotes),
        "sectors": sorted(_with_names(SECTORS, quotes), key=lambda s: s["change_pct"], reverse=True),
        "stocks": by_change,
        "gainers": [s for s in by_change if s["change_pct"] > 0][:5],
        "losers": [s for s in reversed(by_change) if s["change_pct"] < 0][:5],
        "intraday_candidates": [],
        "intraday_candidates_at": None,
        "intraday_candidates_ready": False,
        "breadth": {
            "advances": advances,
            "declines": declines,
            "unchanged": len(stocks) - advances - declines,
            "total": len(stocks),
        },
    }


def _nse_rows(payload: dict, description: str) -> list[dict]:
    rows = payload if isinstance(payload, list) else payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise RuntimeError(f"NSE returned an unexpected {description} response.")
    return rows


def _nse_key(value: object) -> str:
    return re.sub(r"[^A-Z0-9]", "", str(value or "").upper())


def _nse_quote(row: dict) -> Optional[dict]:
    def first_number(*fields):
        return next((number for field in fields if (number := _num(row.get(field))) is not None), None)

    ltp = first_number("last", "lastPrice", "ltp", "indexLast")
    if ltp is None:
        return None
    previous_close = first_number("previousClose", "prevClose", "previous_close")
    change = first_number("variation", "change", "indexChange")
    change_pct = first_number("percentChange", "pChange", "change_pct")
    if change is None and previous_close is not None:
        change = ltp - previous_close
    if change_pct is None and previous_close:
        change_pct = (ltp - previous_close) / previous_close * 100
    return {
        "ltp": ltp,
        "change": change or 0.0,
        "change_pct": change_pct or 0.0,
        "open": first_number("open", "openPrice", "openIndex"),
        "high": first_number("high", "dayHigh", "highIndex"),
        "low": first_number("low", "dayLow", "lowIndex"),
        "prev_close": previous_close,
        "volume": first_number("totalTradedVolume", "volume"),
    }


def parse_nse_market_data(payload: dict) -> tuple[Dict[str, dict], List[dict]]:
    """Normalize NSE all-index and NIFTY 50 equity responses to the dashboard schema."""
    if not isinstance(payload, dict):
        raise ValueError("NSE market data must be an object.")
    index_rows = _nse_rows(payload.get("indices"), "all-indices")
    equity_rows = _nse_rows(payload.get("equities"), "NIFTY 50 equity")

    index_names = {
        _nse_key(alias): symbol
        for symbol, aliases in _NSE_INDEX_ALIASES.items()
        for alias in aliases
    }
    quotes: Dict[str, dict] = {}
    for row in index_rows:
        identity = next(
            (
                index_names[_nse_key(row.get(field))]
                for field in ("indexSymbol", "index", "indexName", "name")
                if _nse_key(row.get(field)) in index_names
            ),
            None,
        )
        quote_data = _nse_quote(row)
        if identity and quote_data:
            quotes[identity] = quote_data

    constituents = []
    for row in equity_rows:
        name = str(row.get("symbol") or "").strip().upper()
        if not re.fullmatch(r"[A-Z0-9&.-]{1,30}", name):
            continue
        quote_data = _nse_quote(row)
        if quote_data is None:
            continue
        symbol = f"NSE:{name}-EQ"
        quotes[symbol] = quote_data
        constituents.append({
            "symbol": symbol,
            "name": str(row.get("companyName") or row.get("meta") or name).strip(),
            "industry": str(row.get("industry") or "").strip(),
        })

    if "NSE:NIFTY50-INDEX" not in quotes or len(constituents) < 40:
        raise RuntimeError(
            f"NSE market response was incomplete ({len(constituents)} NIFTY 50 constituents)."
        )
    return quotes, constituents


class IndiaMarketService:
    def __init__(
        self,
        client,
        refresh_seconds: float = 30,
        closed_refresh_seconds: float = 300,
        constituents: Optional[List[dict]] = None,
        extra_symbols: Iterable[str] = (),
        nse_market_fetch: Optional[Callable[[], dict]] = None,
    ):
        self.client = client
        self.nse_market_fetch = nse_market_fetch
        requested_refresh = max(2.0, float(refresh_seconds))
        self.refresh_seconds = (
            max(_NSE_MIN_REFRESH_SECONDS, requested_refresh)
            if nse_market_fetch is not None
            else requested_refresh
        )
        self.closed_refresh_seconds = max(self.refresh_seconds, float(closed_refresh_seconds))
        self._constituents = constituents
        self._extra_symbols = list(extra_symbols)
        self._quotes: Dict[str, dict] = {}
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._snapshot: dict = {
            "status": "loading",
            "message": (
                "Connecting to NSE website market data…"
                if nse_market_fetch is not None
                else "Connecting to Fyers…"
            ),
        }
        self._market_open = False
        self._status_checked: Optional[float] = None
        self._chart_cache: Dict[Tuple[str, str], Tuple[float, List[dict]]] = {}
        self._intraday_candidate_day: Optional[date] = None
        self._intraday_candidates: List[dict] = []
        self._intraday_candidates_at: Optional[str] = None

    # ── Lifecycle ──────────────────────────────────────────────────────────

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, daemon=True, name="IndiaMarket")
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _run(self) -> None:
        if self._constituents is None:
            self._constituents = load_nifty50_constituents()
        have_data = False
        while not self._stop.is_set():
            in_session = is_nse_session(datetime.now(IST))
            # Outside market hours one snapshot is enough; quotes don't change.
            if in_session or not have_data:
                have_data = self.refresh() or have_data
            fast = in_session and self._market_open
            self._stop.wait(self.refresh_seconds if fast else self.closed_refresh_seconds)

    # ── Data ───────────────────────────────────────────────────────────────

    def allowed_symbols(self) -> set:
        syms = {s for s, _ in INDICES} | {s for s, _ in SECTORS}
        syms |= {c["symbol"] for c in (self._constituents or [])}
        return syms

    def _fetch_quotes(self, symbols: List[str]) -> Dict[str, dict]:
        quotes: Dict[str, dict] = {}
        for i in range(0, len(symbols), _QUOTE_BATCH):
            batch = symbols[i:i + _QUOTE_BATCH]
            quotes.update(parse_quotes(self.client.fyers.quotes(data={"symbols": ",".join(batch)})))
        return quotes

    def _refresh_market_status(self, now: datetime) -> None:
        if self._status_checked is not None and time.monotonic() - self._status_checked < 60:
            return
        state = None
        try:
            state = parse_market_open(self.client.fyers.market_status())
        except Exception as exc:
            logger.debug("market_status failed: %s", exc)
        self._market_open = is_nse_session(now) if state is None else state
        self._status_checked = time.monotonic()

    def refresh(self) -> bool:
        """Poll NSE first when configured, then use an explicitly labelled Fyers fallback."""
        now = datetime.now(IST)
        if self._intraday_candidate_day != now.date():
            self._intraday_candidate_day = now.date()
            self._intraday_candidates = []
            self._intraday_candidates_at = None
            with self._lock:
                self._snapshot = dict(
                    self._snapshot,
                    intraday_candidates=[],
                    intraday_candidates_at=None,
                    intraday_candidates_ready=False,
                )
        constituents = self._constituents or []
        nse_error = None
        if self.nse_market_fetch is not None:
            try:
                quotes, constituents = parse_nse_market_data(self.nse_market_fetch())
                self._constituents = constituents
                self._market_open = is_nse_session(now)
                snap = build_snapshot(quotes, constituents, self._market_open, now)
                snap["source"] = "NSE website"
                self._store_snapshot(snap, quotes, now)
                return True
            except Exception as exc:
                nse_error = exc
                logger.warning("NSE website market refresh failed: %s", exc)

        symbols = [s for s, _ in INDICES] + [s for s, _ in SECTORS] + [c["symbol"] for c in constituents]
        symbols += [s for s in self._extra_symbols if s not in symbols]
        try:
            self._refresh_market_status(now)
            quotes = self._fetch_quotes(symbols)
            if not quotes:
                raise RuntimeError("Fyers returned no quotes")
            snap = build_snapshot(quotes, constituents, self._market_open, now)
            snap["source"] = "Fyers fallback" if nse_error is not None else "Fyers"
            if nse_error is not None:
                snap["status"] = "fallback"
                snap["message"] = (
                    f"NSE website data unavailable ({nse_error}); showing the clearly labelled Fyers fallback."
                )
            self._store_snapshot(snap, quotes, now)
            return True
        except FyersAuthError as exc:
            detail = f"Fyers rejected the access token ({exc}). Run `python auth_fyers.py`, then restart the bot."
            if nse_error is not None:
                detail = f"NSE website data unavailable ({nse_error}); {detail}"
            self._set_error(
                "auth_error",
                detail,
            )
        except Exception as exc:
            logger.warning("India market refresh failed: %s", exc)
            detail = f"Fyers fallback failed: {exc}" if nse_error is not None else f"Live update failed: {exc}"
            if nse_error is not None:
                detail = f"NSE website data unavailable ({nse_error}); {detail}"
            self._set_error("stale", detail)
        return False

    def _store_snapshot(self, snap: dict, quotes: Dict[str, dict], now: datetime) -> None:
        if (
            self._market_open
            and (now.hour, now.minute) >= (9, 20)
            and self._intraday_candidates_at is None
        ):
            candidates = rank_intraday_candidates(snap["stocks"])
            if candidates:
                self._intraday_candidates = candidates
                self._intraday_candidates_at = now.isoformat()
        snap["intraday_candidates"] = self._intraday_candidates
        snap["intraday_candidates_at"] = self._intraday_candidates_at
        snap["intraday_candidates_ready"] = self._intraday_candidates_at is not None
        with self._lock:
            self._snapshot = snap
            self._quotes = quotes

    def _set_error(self, status: str, message: str) -> None:
        with self._lock:
            # Keep the last good data on screen but flag that it is not live.
            self._snapshot = dict(self._snapshot, status=status, message=message)

    def snapshot(self) -> dict:
        with self._lock:
            return dict(self._snapshot)

    def quotes(self) -> Dict[str, dict]:
        """Latest normalized quotes by symbol from the active market-data source."""
        with self._lock:
            return dict(self._quotes)

    def chart(self, symbol: str, resolution: str = "5") -> List[dict]:
        """Fyers intraday candles for the latest trading session, time-shifted to display IST."""
        if symbol not in self.allowed_symbols():
            raise ValueError(f"Unsupported symbol: {symbol}")
        if resolution not in CHART_RESOLUTIONS:
            raise ValueError(f"Unsupported resolution: {resolution}")

        key = (symbol, resolution)
        cached = self._chart_cache.get(key)
        if cached and time.monotonic() - cached[0] < 30:
            return cached[1]

        today = datetime.now(IST).date()
        resp = self.client.fyers.history(data={
            "symbol": symbol,
            "resolution": resolution,
            "date_format": "1",
            # Look back far enough to cover weekends and exchange holidays.
            "range_from": (today - timedelta(days=7)).isoformat(),
            "range_to": today.isoformat(),
            "cont_flag": "1",
        })
        _raise_for_error(resp, "history")
        candles = resp.get("candles") or []
        if candles:
            last_day = datetime.fromtimestamp(candles[-1][0], IST).date()
            candles = [c for c in candles if datetime.fromtimestamp(c[0], IST).date() == last_day]
        bars = [
            {"time": int(c[0]) + _IST_OFFSET_SECONDS, "open": c[1], "high": c[2], "low": c[3], "close": c[4]}
            for c in candles
        ]
        self._chart_cache[key] = (time.monotonic(), bars)
        return bars
