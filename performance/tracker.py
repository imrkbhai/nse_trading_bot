"""Closes open signals by replaying candles after the entry.

Rules (intraday):
  * Bars that start at or after the signal time are checked in order.
  * BUY: low <= stop -> STOP, high >= target -> TARGET (SELL mirrored).
    A bar touching both counts as STOP (conservative).
  * Anything still open after its session ends is closed as EXPIRED at the
    last close of that day.
FNO entries are closed by the engine's own T2/SL events; the tracker only
expires those still open after the session.
"""
from __future__ import annotations

import logging
import threading
from collections import defaultdict
from datetime import date, datetime, time
from typing import Callable, Dict, Optional, Tuple
from zoneinfo import ZoneInfo

import pandas as pd

from storage.signal_store import FNO_SOURCES, SignalStore

logger = logging.getLogger(__name__)

IST = ZoneInfo("Asia/Kolkata")
SESSION_END = time(15, 30)
TRACKED_SOURCES = ("equity", "tradingview", *FNO_SOURCES)

# fetch(symbol, since_day) -> DataFrame[open, high, low, close] indexed by naive IST bar-start times
CandleFetcher = Callable[[str, date], Optional[pd.DataFrame]]


def evaluate(entry: dict, candles: Optional[pd.DataFrame], now: datetime,
             use_levels: bool = True) -> Optional[Tuple[str, Optional[float], str]]:
    """Return (outcome, exit_price, exit_time) once the trade is resolved, else None."""
    entry_ts = datetime.fromisoformat(entry["time"])
    day = entry_ts.date()
    side = entry.get("side") or "BUY"
    target, stop, price = entry.get("target"), entry.get("stop_loss"), entry.get("entry")
    levels_ok = bool(use_levels and target and stop and price) and (
        (side == "BUY" and stop < price < target) or (side == "SELL" and target < price < stop)
    )

    bars = None
    if candles is not None and len(candles):
        same_day = candles[candles.index.date == day]
        bars = same_day[same_day.index >= entry_ts]

    if levels_ok and bars is not None:
        for ts, bar in bars.iterrows():
            hit_stop = bar["low"] <= stop if side == "BUY" else bar["high"] >= stop
            hit_target = bar["high"] >= target if side == "BUY" else bar["low"] <= target
            if hit_stop:
                return "STOP", float(stop), ts.isoformat()
            if hit_target:
                return "TARGET", float(target), ts.isoformat()

    now_ist = now.astimezone(IST).replace(tzinfo=None) if now.tzinfo else now
    session_over = now_ist.date() > day or now_ist.time() >= SESSION_END
    if not session_over:
        return None
    if bars is not None and len(bars):
        return "EXPIRED", float(bars["close"].iloc[-1]), bars.index[-1].isoformat()
    return "EXPIRED", None, datetime.combine(day, SESSION_END).isoformat()


class OutcomeTracker:
    def __init__(self, store: SignalStore, fetch: CandleFetcher,
                 now_fn: Callable[[], datetime] = lambda: datetime.now(IST)):
        self.store = store
        self.fetch = fetch
        self.now_fn = now_fn
        self._lock = threading.Lock()
        self.status: Dict[str, object] = {"last_run": None, "closed": 0, "open": 0, "error": None}

    def run(self) -> int:
        """Resolve what can be resolved now; returns the number of trades closed."""
        if not self._lock.acquire(blocking=False):
            return 0
        closed = 0
        try:
            now = self.now_fn()
            entries = self.store.open_entries(TRACKED_SOURCES)
            by_symbol = defaultdict(list)
            for e in entries:
                symbol = e.get("symbol") or ""
                # FNO entries are resolved by engine events intraday; only expire them afterwards.
                if e["source"] in FNO_SOURCES and not _session_over(e, now):
                    continue
                by_symbol[symbol].append(e)

            for symbol, items in by_symbol.items():
                since = min(datetime.fromisoformat(e["time"]).date() for e in items)
                candles = None
                if symbol:
                    try:
                        candles = self.fetch(symbol, since)
                    except Exception as exc:
                        logger.debug("Outcome tracker fetch failed for %s: %s", symbol, exc)
                for e in items:
                    result = evaluate(e, candles, now, use_levels=e["source"] not in FNO_SOURCES)
                    if result is None:
                        continue
                    outcome, exit_price, exit_time = result
                    if self.store.close_signal(e["id"], outcome, exit_price, exit_time):
                        closed += 1
            self.status.update(last_run=now.isoformat(timespec="seconds"), closed=closed,
                               open=len(self.store.open_entries(TRACKED_SOURCES)), error=None)
            if closed:
                logger.info("Outcome tracker closed %d signal(s)", closed)
        except Exception as exc:
            logger.error("Outcome tracker failed: %s", exc, exc_info=True)
            self.status.update(error=str(exc))
        finally:
            self._lock.release()
        return closed


def _session_over(entry: dict, now: datetime) -> bool:
    day = datetime.fromisoformat(entry["time"]).date()
    now_ist = now.astimezone(IST).replace(tzinfo=None) if now.tzinfo else now
    return now_ist.date() > day or now_ist.time() >= SESSION_END


def fyers_fetcher(client) -> CandleFetcher:
    """Adapt FyersClient.get_ohlcv (UTC-naive index) to the tracker's IST-naive 5-minute candles."""
    def fetch(symbol: str, since: date) -> Optional[pd.DataFrame]:
        days = max(1, (datetime.now(IST).date() - since).days + 1)
        df = client.get_ohlcv(symbol, "5minute", days=min(days, 30))
        if df is None or df.empty:
            return None
        idx = df.index
        idx = idx.tz_localize("UTC") if idx.tz is None else idx
        df = df.copy()
        df.index = idx.tz_convert(IST).tz_localize(None)
        return df
    return fetch
