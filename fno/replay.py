"""Replay a past (or today's) NIFTY FNO session through the live OptionsEngine.

Contracts are chosen the same way the live scanner does it (``fno.contracts``),
using the spot price of the first 5-min candle as the 09:20 scan's ATM.
"""
from __future__ import annotations

import time
from datetime import date, timedelta
from typing import Callable, Dict, List, Optional

import pandas as pd

from fno.contracts import parse_expiries, select_contracts
from fno.options_engine import OptionsEngine

SPOT_SYMBOL = "NSE:NIFTY50-INDEX"
RATE_LIMIT_RETRIES = 4
CHAIN_CACHE_SECONDS = 600
SOURCES = ("fyers", "tv")

_chain_cache: Dict[str, tuple] = {}


class ReplayError(RuntimeError):
    pass


def _call(fn, data: dict) -> dict:
    """Fyers call that waits and retries when the Standard plan's 5 req/s limit is hit."""
    for attempt in range(RATE_LIMIT_RETRIES):
        resp = fn(data=data)
        if "limit" not in str(resp.get("message", "")).lower():
            return resp
        time.sleep(1.0 + attempt)
    return resp


def day_candles(fyers, symbol: str, day: date, resolution: str = "5") -> Optional[pd.DataFrame]:
    resp = _call(fyers.history, {"symbol": symbol, "resolution": resolution, "date_format": "1",
                                 "range_from": day.isoformat(), "range_to": day.isoformat(), "cont_flag": "1"})
    if resp.get("s") != "ok" and "token" in str(resp.get("message", "")).lower():
        raise ReplayError(f"Fyers token rejected ({resp.get('message')}). Run `python auth_fyers.py`, then restart the bot.")
    if resp.get("s") != "ok" or not resp.get("candles"):
        return None
    df = pd.DataFrame(resp["candles"], columns=["ts", "open", "high", "low", "close", "volume"])
    df.index = pd.to_datetime(df.pop("ts"), unit="s")   # naive UTC, like FyersClient.get_ohlcv
    df = df[~df.index.duplicated(keep="last")].sort_index()
    return df.astype(float)


def prev_close(fyers, symbol: str, day: date) -> Optional[float]:
    """Close of the last daily candle before ``day`` (skips weekends and holidays)."""
    resp = _call(fyers.history, {"symbol": symbol, "resolution": "D", "date_format": "1",
                                 "range_from": (day - timedelta(days=10)).isoformat(),
                                 "range_to": (day - timedelta(days=1)).isoformat(), "cont_flag": "1"})
    candles = [c for c in resp.get("candles") or []
               if pd.Timestamp(c[0], unit="s", tz="UTC").tz_convert("Asia/Kolkata").date() < day]
    return float(candles[-1][4]) if resp.get("s") == "ok" and candles else None


def _expiry_chain(fyers, spot_symbol: str) -> dict:
    """Fyers option-chain data (for its expiry list), reused for 10 min to spare the daily quota."""
    hit = _chain_cache.get(spot_symbol)
    if hit and time.monotonic() - hit[0] < CHAIN_CACHE_SECONDS:
        return hit[1]
    chain = _call(fyers.optionchain, {"symbol": spot_symbol, "strikecount": 1, "timestamp": ""})
    if chain.get("s") != "ok":
        if hit:   # Fyers unavailable (e.g. daily limit): the expiry list barely changes
            return hit[1]
        raise ReplayError(chain.get("message") or "Fyers option chain failed")
    _chain_cache[spot_symbol] = (time.monotonic(), chain["data"])
    return chain["data"]


def replay_day(fyers, config, day: date, to_state: Callable[[object], dict],
               spot_symbol: str = SPOT_SYMBOL, source: str = "fyers") -> Dict:
    """``source`` "tv" reads candles from TradingView, so only the expiry list comes from Fyers."""
    from data import tv_history

    chain_data = _expiry_chain(fyers, spot_symbol)
    if source == "tv":
        if spot_symbol not in tv_history.TV_INDEX:
            raise ReplayError(f"No TradingView mapping for {spot_symbol}")
        spot = tv_history.day_candles(*tv_history.TV_INDEX[spot_symbol], day)
    else:
        spot = day_candles(fyers, spot_symbol, day)
    if spot is None or spot.empty:
        raise ReplayError(f"No NIFTY candles for {day} (holiday, weekend or data limit)")
    c = select_contracts(parse_expiries(chain_data), day, float(spot["close"].iloc[0]))

    if source == "tv":
        legs = [tv_history.tv_option_symbol(c.expiry, k, kind) for k, kind in ((c.ce_strike, "CE"), (c.pe_strike, "PE"))]
        ce, pe = (tv_history.day_candles(s, "NSE", day) for s in legs)
    else:
        legs = [c.ce, c.pe]
        ce, pe = day_candles(fyers, c.ce, day), day_candles(fyers, c.pe, day)
    if ce is None or pe is None:
        missing = legs[0] if ce is None else legs[1]
        raise ReplayError(f"No candles for {missing} on {day} (expired contracts have no history)")
    common = ce.index.intersection(pe.index).intersection(spot.index)
    ce, pe, spot = ce.loc[common], pe.loc[common], spot.loc[common]

    engine = OptionsEngine(config)
    engine.ce_symbol, engine.pe_symbol = c.ce, c.pe
    signals: List = []
    for i in range(2, len(common) + 1):
        signals.extend(engine.update(ce.iloc[:i], pe.iloc[:i], spot.iloc[:i], session_date=day))

    return {
        "date": day.isoformat(),
        "source": source,
        "ce_symbol": c.ce, "pe_symbol": c.pe, "atm": c.atm,
        "expiry": c.expiry.isoformat(), "expiry_day": c.expiry_day,
        "bars": len(common),
        "signals": [to_state(s) for s in signals],
    }
