"""Fyers-first live data adapters for the Market Lab dashboard."""
from __future__ import annotations

import logging
import threading
import time
from datetime import datetime
from typing import Callable, Optional
from zoneinfo import ZoneInfo

import requests

from market.india_market import parse_quotes

logger = logging.getLogger(__name__)
IST = ZoneInfo("Asia/Kolkata")
NSE_FNO_URL = "https://www.nseindia.com/api/NextApi/apiClient/marketWatchApi"
INDEX_SYMBOLS = ["NSE:NIFTY50-INDEX", "NSE:NIFTYBANK-INDEX", "NSE:FINNIFTY-INDEX"]
QUOTE_BATCH_SIZE = 50
LIVE_TTL_SECONDS = 60
CLOSED_TTL_SECONDS = 300
UNIVERSE_TTL_SECONDS = 24 * 60 * 60


def parse_fno_universe(payload: dict) -> list[dict]:
    """Read equity constituents from NSE's 'Securities in F&O' market-watch response."""
    data = payload.get("data")
    rows = data.get("data") if isinstance(data, dict) else data
    if not isinstance(rows, list):
        raise ValueError("NSE F&O response did not contain a data list")
    members = []
    seen = set()
    for row in rows:
        if not isinstance(row, dict) or str(row.get("series") or "").upper() != "EQ":
            continue
        symbol = str(row.get("symbol") or "").strip().upper()
        if not symbol or symbol in seen:
            continue
        seen.add(symbol)
        members.append({
            "symbol": symbol,
            "name": str(row.get("companyName") or symbol).strip(),
            "industry": str(row.get("industry") or "").strip(),
        })
    if not members:
        raise ValueError("NSE F&O response contained no EQ constituents")
    return members


def fetch_fno_universe(get: Callable = requests.get) -> list[dict]:
    response = get(
        NSE_FNO_URL,
        params={"functionName": "getIndicesData", "symbol": "SECURITIES IN F&O"},
        headers={"User-Agent": "Mozilla/5.0"},
        timeout=15,
    )
    response.raise_for_status()
    return parse_fno_universe(response.json())


class MarketLabService:
    """Cache NSE's F&O universe and Fyers live quotes without polling from page requests."""

    def __init__(
        self,
        client,
        market_open: Callable[[], bool],
        get: Callable = requests.get,
        now: Callable[[], datetime] = lambda: datetime.now(IST),
    ):
        self._client = client
        self._market_open = market_open
        self._get = get
        self._now = now
        self._lock = threading.Lock()
        self._universe: list[dict] = []
        self._universe_at = 0.0
        self._snapshot: Optional[dict] = None
        self._snapshot_at = 0.0

    def _load_universe(self) -> list[dict]:
        if self._universe and time.monotonic() - self._universe_at < UNIVERSE_TTL_SECONDS:
            return self._universe
        self._universe = fetch_fno_universe(self._get)
        self._universe_at = time.monotonic()
        return self._universe

    def _quotes(self, symbols: list[str]) -> dict[str, dict]:
        quotes = {}
        for start in range(0, len(symbols), QUOTE_BATCH_SIZE):
            batch = symbols[start:start + QUOTE_BATCH_SIZE]
            response = self._client.fyers.quotes(data={"symbols": ",".join(batch)})
            quotes.update(parse_quotes(response))
        return quotes

    def snapshot(self, force: bool = False) -> dict:
        with self._lock:
            if not force and self._snapshot:
                ttl = LIVE_TTL_SECONDS if self._snapshot.get("market_open") else CLOSED_TTL_SECONDS
                if time.monotonic() - self._snapshot_at < ttl:
                    return self._snapshot
            try:
                universe = self._load_universe()
                equity_symbols = [f"NSE:{row['symbol']}-EQ" for row in universe]
                quotes = self._quotes(list(dict.fromkeys(equity_symbols + INDEX_SYMBOLS)))
                stocks = []
                for member in universe:
                    fyers_symbol = f"NSE:{member['symbol']}-EQ"
                    quote = quotes.get(fyers_symbol)
                    if not quote:
                        continue
                    stocks.append({
                        **member,
                        **quote,
                        "fyers_symbol": fyers_symbol,
                        "source": "Fyers",
                    })
                if not stocks:
                    raise RuntimeError("Fyers returned no F&O stock quotes")
                stocks.sort(key=lambda stock: (-float(stock.get("change_pct") or 0), stock["symbol"]))
                indices = [
                    {"symbol": symbol, **quotes[symbol], "source": "Fyers"}
                    for symbol in INDEX_SYMBOLS if symbol in quotes
                ]
                now = self._now().astimezone(IST).isoformat()
                result = {
                    "status": "ok",
                    "message": "",
                    "updated": now,
                    "market_open": bool(self._market_open()),
                    "source": "Fyers live quotes",
                    "universe_source": "NSE Securities in F&O",
                    "universe_count": len(universe),
                    "quoted_count": len(stocks),
                    "indices": indices,
                    "stocks": stocks,
                    "gainers": stocks[:20],
                    "losers": list(reversed(stocks[-20:])),
                }
                self._snapshot = result
                self._snapshot_at = time.monotonic()
                return result
            except Exception as exc:
                logger.warning("Market Lab live refresh failed: %s", exc)
                if self._snapshot:
                    return dict(self._snapshot, status="stale", message=f"Live refresh failed: {exc}")
                return {
                    "status": "error",
                    "message": f"Market Lab data unavailable: {exc}",
                    "updated": None,
                    "source": "Fyers live quotes",
                    "universe_source": "NSE Securities in F&O",
                    "indices": [],
                    "stocks": [],
                    "gainers": [],
                    "losers": [],
                }
