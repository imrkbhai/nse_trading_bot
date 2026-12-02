"""Historical candles from TradingView via tvdatafeed (no login needed, ~5,000 bars per symbol).

Used for replays/backtests so they don't spend the Fyers daily request quota. TradingView keeps
history for indices and for option contracts that are still listed, but not for expired ones.
"""
from __future__ import annotations

import logging
import threading
import time
from datetime import date
from typing import Dict, Optional, Tuple

import pandas as pd

logger = logging.getLogger(__name__)

# Fyers index symbol -> (TradingView symbol, exchange)
TV_INDEX = {
    "NSE:NIFTY50-INDEX": ("NIFTY", "NSE"),
    "NSE:NIFTYBANK-INDEX": ("BANKNIFTY", "NSE"),
    "NSE:FINNIFTY-INDEX": ("CNXFINANCE", "NSE"),
    "NSE:INDIAVIX-INDEX": ("INDIAVIX", "NSE"),
    "BSE:SENSEX-INDEX": ("SENSEX", "BSE"),
}
CACHE_SECONDS = 60.0
MAX_BARS = 5000

_lock = threading.Lock()
_client = None
_cache: Dict[Tuple[str, str, str, Optional[int]], Tuple[float, Optional[pd.DataFrame]]] = {}


def tv_option_symbol(expiry: date, strike: int, kind: str, underlying: str = "NIFTY") -> str:
    """TradingView NSE option symbol, e.g. NIFTY261117C24900 (YYMMDD + C/P + strike)."""
    return f"{underlying}{expiry:%y%m%d}{'C' if kind == 'CE' else 'P'}{int(strike)}"


def _interval(resolution: str):
    from tvDatafeed import Interval
    return {"1": Interval.in_1_minute, "3": Interval.in_3_minute, "5": Interval.in_5_minute,
            "15": Interval.in_15_minute, "60": Interval.in_1_hour, "D": Interval.in_daily}[resolution]


def _history(symbol: str, exchange: str, resolution: str, fut_contract: Optional[int] = None) -> Optional[pd.DataFrame]:
    global _client
    key = (symbol, exchange, resolution, fut_contract)
    with _lock:   # tvdatafeed uses one websocket per call and isn't thread-safe
        hit = _cache.get(key)
        if hit and time.monotonic() - hit[0] < CACHE_SECONDS:
            return hit[1]
        if _client is None:
            from tvDatafeed import TvDatafeed
            logging.getLogger("tvDatafeed").setLevel(logging.ERROR)
            _client = TvDatafeed()
        try:
            df = _client.get_hist(symbol, exchange, _interval(resolution), n_bars=MAX_BARS, fut_contract=fut_contract)
        except Exception as exc:
            logger.warning("TradingView history %s:%s failed: %s", exchange, symbol, exc)
            df = None
        _cache[key] = (time.monotonic(), df)
        return df


def day_candles(symbol: str, exchange: str, day: date, resolution: str = "5") -> Optional[pd.DataFrame]:
    """One session's candles with a naive-UTC index, matching fno.replay.day_candles (Fyers)."""
    df = _history(symbol, exchange, resolution)
    if df is None or df.empty:
        return None
    df = df[df.index.date == day]   # TradingView returns exchange-local (IST) naive timestamps
    if df.empty:
        return None
    out = df[["open", "high", "low", "close", "volume"]].astype(float).copy()
    out.index = out.index.tz_localize("Asia/Kolkata").tz_convert("UTC").tz_localize(None)
    return out
