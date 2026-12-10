"""Global cues for the next Indian session, from TradingView's public scanner.

A short, curated list (GIFT Nifty, US and Asian indices, the US 10-year yield, the dollar,
VIX, crude, gold, USD/INR) with each move tagged as supportive or adverse for Indian equities.
The tally is market context for the dashboard, not a trading signal.
"""
from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Callable, Dict, List, Optional
from zoneinfo import ZoneInfo

from market.global_market import fetch_scanner

logger = logging.getLogger(__name__)
IST = ZoneInfo("Asia/Kolkata")
SOURCE = "TradingView scanner (delayed for some exchanges)"
# Moves smaller than this (in %) count as flat in the tally.
FLAT_PCT = 0.15


@dataclass(frozen=True)
class Cue:
    id: str
    tv_symbol: str
    screener: str
    name: str
    group: str        # india | us | asia | macro | commodity
    decimals: int
    # +1: a rise is supportive for Indian equities, -1: a rise is adverse, 0: informational only.
    risk: int
    weight: int = 1
    unit: str = ""


# Each symbol and screener pair was checked against TradingView's scanner.
CUES: List[Cue] = [
    Cue("GIFTNIFTY", "NSEIX:NIFTY1!", "futures", "GIFT Nifty", "india", 1, +1, weight=2),
    Cue("SP500", "SP:SPX", "cfd", "S&P 500", "us", 2, +1),
    Cue("NASDAQ", "NASDAQ:IXIC", "america", "Nasdaq", "us", 2, +1),
    Cue("DOW", "DJ:DJI", "cfd", "Dow Jones", "us", 2, +1),
    Cue("NIKKEI", "TVC:NI225", "cfd", "Nikkei 225", "asia", 2, +1),
    Cue("HANGSENG", "HSI:HSI", "cfd", "Hang Seng", "asia", 2, +1),
    Cue("US10Y", "TVC:US10Y", "global", "US 10Y yield", "macro", 3, -1, unit="%"),
    Cue("DXY", "TVC:DXY", "cfd", "Dollar index", "macro", 2, -1),
    Cue("VIX", "CBOE:VIX", "cfd", "VIX", "macro", 2, -1),
    Cue("BRENT", "FX:UKOIL", "cfd", "Brent crude", "commodity", 2, -1),
    Cue("GOLD", "OANDA:XAUUSD", "cfd", "Gold", "commodity", 2, 0),
    Cue("USDINR", "FX_IDC:USDINR", "forex", "USD/INR", "macro", 3, -1),
]


def _num(v) -> Optional[float]:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if f == f else None


def build_cues(rows: Dict[str, dict], nifty_close: Optional[float] = None) -> dict:
    """Turn scanner rows into cue cards plus a supportive/adverse tally."""
    items, score, counted = [], 0, 0
    for cue in CUES:
        row = rows.get(cue.tv_symbol) or {}
        close, chg = _num(row.get("close")), _num(row.get("change"))
        if close is None:
            continue
        item = {"id": cue.id, "name": cue.name, "group": cue.group, "symbol": cue.tv_symbol,
                "close": round(close, cue.decimals), "change_pct": None if chg is None else round(chg, 2),
                "unit": cue.unit, "effect": "neutral"}
        if chg is not None and chg > -100:
            prev = close / (1 + chg / 100)
            item["change"] = round(close - prev, cue.decimals)
            if cue.id == "US10Y":
                item["change_bps"] = round((close - prev) * 100, 1)
            if cue.risk and abs(chg) >= FLAT_PCT:
                good = (chg > 0) == (cue.risk > 0)
                item["effect"] = "supportive" if good else "adverse"
                score += cue.weight if good else -cue.weight
            if cue.risk:
                counted += cue.weight
        if cue.id == "GIFTNIFTY" and nifty_close:
            item["vs_nifty"] = round(close - nifty_close, 1)
            item["vs_nifty_pct"] = round((close / nifty_close - 1) * 100, 2)
        items.append(item)
    if not counted:
        label = "No data"
    elif score >= max(3, counted * 0.3):
        label = "Risk-on"
    elif score <= -max(3, counted * 0.3):
        label = "Risk-off"
    else:
        label = "Mixed"
    return {"cues": items, "score": score, "max_score": counted, "label": label}


class GlobalCuesService:
    def __init__(self, nifty_close: Callable[[], Optional[float]] = lambda: None,
                 fetch: Optional[Callable] = None, ttl: float = 60.0):
        self._nifty_close = nifty_close
        self._fetch = fetch
        self.ttl = ttl
        self._lock = threading.Lock()
        self._cache: Optional[tuple] = None

    def snapshot(self) -> dict:
        with self._lock:
            if self._cache and time.monotonic() - self._cache[0] < self.ttl:
                return self._cache[1]
            groups: Dict[str, List[str]] = {}
            for cue in CUES:
                groups.setdefault(cue.screener, []).append(cue.tv_symbol)
            rows: Dict[str, dict] = {}
            errors = []
            fetch = self._fetch or fetch_scanner
            for screener, symbols in groups.items():
                try:
                    rows.update(fetch(screener, symbols))
                except Exception as exc:
                    logger.info("Global cues: %s screener failed: %s", screener, exc)
                    errors.append(f"{screener}: {type(exc).__name__}")
            try:
                nifty = self._nifty_close()
            except Exception:
                nifty = None
            out = build_cues(rows, nifty)
            out.update({"source": SOURCE, "updated": datetime.now(IST).isoformat(timespec="seconds"),
                        "errors": errors, "nifty_close": nifty})
            # A complete failure is retried on the next request instead of being cached.
            if out["cues"]:
                self._cache = (time.monotonic(), out)
            return out
