"""Archived research strategy: VWAP EMA early rejection, a port of pine/ema_orb_rky.pine
"VWAP EMA Early Rejection" (same inputs, filters, confidence score and cooldown).

It lost money in the 1-year 5-minute backtest (tools/intraday_backtest.py: about -0.26R per trade,
mostly costs on very tight stops), so the live scanner no longer offers it. Research only.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import List, Optional

import numpy as np
import pandas as pd

from strategies.pine_port import StrategySignal, _mk, atr, bar_duration, dmi, ema, session_vwap

NAME = "VWAP EMA Rejection"


# ── VWAP EMA early rejection ─────────────────────────────────────────────────

@dataclass
class RejectionParams:
    fast: int = 12
    slow: int = 21
    atr_len: int = 14
    body_mult: float = 0.25
    wick_ratio: float = 1.0
    touch_buffer: float = 0.10
    require_direction: bool = True
    require_close_outside: bool = True
    use_adx: bool = True
    adx_len: int = 14
    adx_min: float = 18.0
    use_slope: bool = True
    slope_lookback: int = 3
    cooldown: int = 3
    min_confidence: float = 60.0
    mintick: float = 0.05


def vwap_ema_rejection(df: pd.DataFrame, p: Optional[RejectionParams] = None) -> pd.DataFrame:
    p = p or RejectionParams()
    o, h, l, c = df["open"], df["high"], df["low"], df["close"]
    vwap = session_vwap(df)
    fast, slow = ema(c, p.fast), ema(c, p.slow)
    a = atr(df, p.atr_len)
    _, _, adx = dmi(df, p.adx_len)

    zone_hi, zone_lo = np.maximum(fast, slow), np.minimum(fast, slow)
    body = (c - o).abs()
    upper_wick = h - np.maximum(o, c)
    lower_wick = np.minimum(o, c) - l

    bull_trend = (c > vwap) & (fast > slow)
    bear_trend = (c < vwap) & (fast < slow)
    slope_long = ~pd.Series(p.use_slope, index=df.index) | (
        (fast > fast.shift(p.slope_lookback)) & (slow > slow.shift(p.slope_lookback)))
    slope_short = ~pd.Series(p.use_slope, index=df.index) | (
        (fast < fast.shift(p.slope_lookback)) & (slow < slow.shift(p.slope_lookback)))
    adx_ok = (adx >= p.adx_min) if p.use_adx else pd.Series(True, index=df.index)

    buf = a * p.touch_buffer
    long_touch = (l <= zone_hi + buf) & (l >= zone_lo - buf)
    short_touch = (h >= zone_lo - buf) & (h <= zone_hi + buf)
    min_wick = np.maximum(body * p.wick_ratio, p.mintick)
    long_rej = lower_wick >= min_wick
    short_rej = upper_wick >= min_wick
    body_strong = body >= a * p.body_mult
    long_close = (c > zone_hi) if p.require_close_outside else True
    short_close = (c < zone_lo) if p.require_close_outside else True
    long_dir = (c > o) if p.require_direction else True
    short_dir = (c < o) if p.require_direction else True

    raw_buy = bull_trend & slope_long & adx_ok & long_touch & long_rej & body_strong & long_close & long_dir
    raw_sell = bear_trend & slope_short & adx_ok & short_touch & short_rej & body_strong & short_close & short_dir

    body_score = np.where(a > 0, np.minimum(30.0, body / a.replace(0, np.nan) * 30.0), 0.0)
    safe_body = body.replace(0, np.nan)
    long_wick_score = np.minimum(25.0, (lower_wick / safe_body * 12.5).fillna(0))
    short_wick_score = np.minimum(25.0, (upper_wick / safe_body * 12.5).fillna(0))
    long_trend = np.where(c > vwap, 12.5, 0.0) + np.where(fast > slow, 12.5, 0.0)
    short_trend = np.where(c < vwap, 12.5, 0.0) + np.where(fast < slow, 12.5, 0.0)
    adx_score = np.minimum(20.0, adx / 40.0 * 20.0)
    buy_conf = np.minimum(100.0, np.nan_to_num(body_score) + long_wick_score + long_trend + adx_score)
    sell_conf = np.minimum(100.0, np.nan_to_num(body_score) + short_wick_score + short_trend + adx_score)

    warm = max(p.slow, p.atr_len, p.adx_len) * 2
    cand_buy = (raw_buy & (buy_conf >= p.min_confidence)).to_numpy()
    cand_sell = (raw_sell & (sell_conf >= p.min_confidence)).to_numpy()
    buy = np.zeros(len(df), dtype=bool)
    sell = np.zeros(len(df), dtype=bool)
    last = None
    for i in range(warm, len(df)):
        if last is not None and i - last <= p.cooldown:
            continue
        b, s = cand_buy[i], cand_sell[i]
        if b and not s:
            buy[i], last = True, i
        elif s and not b:
            sell[i], last = True, i

    return pd.DataFrame({
        "buy": buy, "sell": sell, "buy_conf": np.round(buy_conf, 1), "sell_conf": np.round(sell_conf, 1),
        "vwap": vwap, "ema_fast": fast, "ema_slow": slow, "atr": a, "adx": adx,
    }, index=df.index)


def signals(df: pd.DataFrame, rr: float = 2.0, orb_minutes: int = 15,
            params: Optional[RejectionParams] = None) -> List[StrategySignal]:
    """Signals with a stop 0.1 ATR beyond the rejection wick and an R-multiple target."""
    if df is None or len(df) < 30:
        return []
    params = params or RejectionParams()
    dur = bar_duration(df)
    res = vwap_ema_rejection(df, params)
    out = []
    for ts in res.index[res["buy"] | res["sell"]]:
        bar, r = df.loc[ts], res.loc[ts]
        side = "BUY" if r["buy"] else "SELL"
        buf = 0.1 * r["atr"]
        stop = bar["low"] - buf if side == "BUY" else bar["high"] + buf
        conf = r["buy_conf"] if side == "BUY" else r["sell_conf"]
        reasons = [f"{NAME} ({'bullish' if side == 'BUY' else 'bearish'} wick at EMA zone)",
                   f"{'Above' if side == 'BUY' else 'Below'} VWAP {r['vwap']:.2f}", f"ADX {r['adx']:.0f}"]
        out.append(_mk(ts, ts + dur, "vwap_ema", side, bar["close"], stop, rr, conf, reasons))
    return [s for s in out if s is not None]
