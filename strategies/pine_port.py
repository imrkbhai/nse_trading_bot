"""Python ports of the Pine indicators in pine/ so the bot and TradingView agree.

All functions take an OHLCV DataFrame indexed by naive IST bar-start times
(see ``to_ist_naive``) with columns open/high/low/close/volume.

* ``vwap_ema_rejection`` — pine/ema_orb_rky.pine "VWAP EMA Early Rejection"
  (same inputs, filters, confidence score and cooldown).
* ``orb_breakouts`` — first close beyond the opening range, one per side per
  day. The Pine version filters with higher-timeframe EMAs (EMA20 on 1x vs 3x
  the chart TF); here EMA20 vs EMA60 on the chart approximates that.
* ``value_area`` / ``prior_value_area`` — volume profile POC/VAH/VAL (70%),
  as in pine/htf_volume_footprint_pro.pine (volume spread uniformly per bar).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, time, timedelta
from typing import Dict, List, Optional

import numpy as np
import pandas as pd

SESSION_OPEN = time(9, 15)


# ── Data helpers ─────────────────────────────────────────────────────────────

def to_ist_naive(df: pd.DataFrame) -> pd.DataFrame:
    """Fyers candles are indexed by naive UTC; convert to naive IST."""
    if df is None or df.empty:
        return df
    idx = df.index
    idx = idx.tz_localize("UTC") if idx.tz is None else idx
    out = df.copy()
    out.index = idx.tz_convert("Asia/Kolkata").tz_localize(None)
    return out


def bar_duration(df: pd.DataFrame) -> timedelta:
    if len(df) < 2:
        return timedelta(minutes=5)
    diffs = pd.Series(df.index).diff().dropna()
    diffs = diffs[diffs > pd.Timedelta(0)]
    return diffs.min().to_pytimedelta() if len(diffs) else timedelta(minutes=5)


def drop_unfinished(df: pd.DataFrame, now_ist: datetime) -> pd.DataFrame:
    """Drop the last bar if it has not closed yet (Pine: barstate.isconfirmed)."""
    if df is None or df.empty:
        return df
    if df.index[-1] + bar_duration(df) > now_ist:
        return df.iloc[:-1]
    return df


# ── Pine built-ins ───────────────────────────────────────────────────────────

def rma(s: pd.Series, n: int) -> pd.Series:
    return s.ewm(alpha=1.0 / n, adjust=False).mean()


def ema(s: pd.Series, n: int) -> pd.Series:
    return s.ewm(span=n, adjust=False).mean()


def true_range(df: pd.DataFrame) -> pd.Series:
    prev = df["close"].shift(1)
    tr = pd.concat([df["high"] - df["low"], (df["high"] - prev).abs(), (df["low"] - prev).abs()], axis=1).max(axis=1)
    return tr.fillna(df["high"] - df["low"])


def atr(df: pd.DataFrame, n: int = 14) -> pd.Series:
    return rma(true_range(df), n)


def dmi(df: pd.DataFrame, n: int = 14):
    """ta.dmi(n, n) -> (+DI, -DI, ADX)."""
    up = df["high"].diff()
    down = -df["low"].diff()
    plus_dm = pd.Series(np.where((up > down) & (up > 0), up, 0.0), index=df.index)
    minus_dm = pd.Series(np.where((down > up) & (down > 0), down, 0.0), index=df.index)
    tr = rma(true_range(df), n).replace(0, np.nan)
    plus = 100 * rma(plus_dm, n) / tr
    minus = 100 * rma(minus_dm, n) / tr
    dx = 100 * (plus - minus).abs() / (plus + minus).replace(0, np.nan)
    return plus.fillna(0), minus.fillna(0), rma(dx.fillna(0), n)


def session_vwap(df: pd.DataFrame, source: Optional[pd.Series] = None) -> pd.Series:
    """ta.vwap anchored to each trading day; falls back to a running mean without volume."""
    src = source if source is not None else (df["high"] + df["low"] + df["close"]) / 3.0
    day = pd.Series(df.index.date, index=df.index)
    vol = df["volume"].fillna(0)
    cum_v = vol.groupby(day).cumsum()
    vwap = (src * vol).groupby(day).cumsum() / cum_v.replace(0, np.nan)
    fallback = src.groupby(day).expanding().mean().reset_index(level=0, drop=True)
    return vwap.fillna(fallback)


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


# ── Opening range breakout ───────────────────────────────────────────────────

def orb_breakouts(df: pd.DataFrame, minutes: int = 15, with_trend: bool = True) -> pd.DataFrame:
    """One BUY (close above ORB high) and one SELL (close below ORB low) per day at most."""
    out = pd.DataFrame({"buy": False, "sell": False, "orb_high": np.nan, "orb_low": np.nan}, index=df.index)
    trend_fast, trend_slow = ema(df["close"], 20), ema(df["close"], 60)
    for day, g in df.groupby(df.index.date):
        start = datetime.combine(day, SESSION_OPEN)
        end = start + timedelta(minutes=minutes)
        rng = g[(g.index >= start) & (g.index < end)]
        if rng.empty:
            continue
        hi, lo = rng["high"].max(), rng["low"].min()
        after = g[g.index >= end]
        out.loc[g.index, "orb_high"] = hi
        out.loc[g.index, "orb_low"] = lo
        up_done = dn_done = False
        for ts, bar in after.iterrows():
            if not up_done and bar["close"] > hi:
                up_done = True
                if not with_trend or trend_fast[ts] > trend_slow[ts]:
                    out.at[ts, "buy"] = True
            if not dn_done and bar["close"] < lo:
                dn_done = True
                if not with_trend or trend_fast[ts] < trend_slow[ts]:
                    out.at[ts, "sell"] = True
    return out


# ── Volume profile value area ────────────────────────────────────────────────

def value_area(df: pd.DataFrame, rows: int = 40, pct: float = 0.70) -> Optional[Dict[str, float]]:
    if df is None or df.empty:
        return None
    lo, hi = float(df["low"].min()), float(df["high"].max())
    vol = df["volume"].fillna(0).to_numpy(dtype=float)
    if hi <= lo or vol.sum() <= 0:
        return None
    step = (hi - lo) / rows
    edges = lo + step * np.arange(rows + 1)
    prof = np.zeros(rows)
    for bh, bl, v in zip(df["high"].to_numpy(float), df["low"].to_numpy(float), vol):
        if v <= 0:
            continue
        if bh <= bl:
            prof[min(rows - 1, int((bl - lo) / step))] += v
            continue
        overlap = np.clip(np.minimum(bh, edges[1:]) - np.maximum(bl, edges[:-1]), 0, None)
        if overlap.sum() > 0:
            prof += v * overlap / overlap.sum()
    poc = int(prof.argmax())
    va_lo = va_hi = poc
    acc, target = prof[poc], prof.sum() * pct
    while acc < target and (va_hi < rows - 1 or va_lo > 0):
        up = prof[va_hi + 1] if va_hi < rows - 1 else -1
        dn = prof[va_lo - 1] if va_lo > 0 else -1
        if up >= dn:
            va_hi += 1
            acc += up
        else:
            va_lo -= 1
            acc += dn
    return {"poc": round(lo + step * (poc + 0.5), 2), "vah": round(edges[va_hi + 1], 2),
            "val": round(edges[va_lo], 2)}


def prior_value_area(df: pd.DataFrame, rows: int = 40) -> Optional[Dict[str, float]]:
    """Value area of the last complete day before the latest bar's day."""
    if df is None or df.empty:
        return None
    days = sorted(set(df.index.date))
    if len(days) < 2:
        return None
    prev = days[-2]
    return value_area(df[df.index.date == prev], rows)


# ── Signals for the scanner / backtester ─────────────────────────────────────

STRATEGIES = {
    "vwap_ema": "VWAP EMA Rejection",
    "orb": "Opening Range Breakout",
    "pdh": "PDH Breakout (stocks, 1% risk, half at 1R)",
}


@dataclass
class StrategySignal:
    time: datetime          # bar start (IST naive)
    entry_time: datetime    # bar close — when the signal is actionable
    strategy: str
    side: str
    entry: float
    stop: float
    target: float
    confidence: float
    reasons: List[str] = field(default_factory=list)


def generate(df: pd.DataFrame, strategy: str, rr: float = 2.0, orb_minutes: int = 15,
             params: Optional[RejectionParams] = None) -> List[StrategySignal]:
    """All signals of ``strategy`` in ``df`` with ATR/structure stops and an R-multiple target."""
    params = params or RejectionParams()
    if df is None or len(df) < 30:
        return []
    dur = bar_duration(df)
    a = atr(df, params.atr_len)
    out: List[StrategySignal] = []

    if strategy == "vwap_ema":
        res = vwap_ema_rejection(df, params)
        for ts in res.index[res["buy"] | res["sell"]]:
            bar, r = df.loc[ts], res.loc[ts]
            side = "BUY" if r["buy"] else "SELL"
            buf = 0.1 * r["atr"]
            stop = bar["low"] - buf if side == "BUY" else bar["high"] + buf
            conf = r["buy_conf"] if side == "BUY" else r["sell_conf"]
            reasons = [f"{STRATEGIES[strategy]} ({'bullish' if side == 'BUY' else 'bearish'} wick at EMA zone)",
                       f"{'Above' if side == 'BUY' else 'Below'} VWAP {r['vwap']:.2f}", f"ADX {r['adx']:.0f}"]
            out.append(_mk(ts, ts + dur, strategy, side, bar["close"], stop, rr, conf, reasons))
    elif strategy == "orb":
        res = orb_breakouts(df, orb_minutes)
        for ts in res.index[res["buy"] | res["sell"]]:
            bar, r = df.loc[ts], res.loc[ts]
            side = "BUY" if r["buy"] else "SELL"
            mid = (r["orb_high"] + r["orb_low"]) / 2
            # Stop at the range midpoint, but never tighter than half an ATR.
            stop = min(mid, bar["close"] - 0.5 * a[ts]) if side == "BUY" else max(mid, bar["close"] + 0.5 * a[ts])
            reasons = [f"{STRATEGIES[strategy]} {orb_minutes}m {'high' if side == 'BUY' else 'low'} "
                       f"{r['orb_high'] if side == 'BUY' else r['orb_low']:.2f}", "With EMA trend"]
            out.append(_mk(ts, ts + dur, strategy, side, bar["close"], stop, rr, 70.0, reasons))
    elif strategy == "pdh":
        from strategies import pdh_breakout
        setups, _, _ = pdh_breakout.scan(df, pdh_breakout.PdhParams.from_config())
        for s in setups:
            ts = pd.Timestamp(s.breakout_time)
            out.append(StrategySignal(s.breakout_time, (ts + dur).to_pydatetime(), strategy, "BUY", s.trigger,
                                      s.stop, s.target, 70.0, list(s.reasons)))
    else:
        raise ValueError(f"Unknown strategy: {strategy}")
    return [s for s in out if s is not None]


def _mk(ts, entry_time, strategy, side, entry, stop, rr, conf, reasons) -> Optional[StrategySignal]:
    risk = entry - stop if side == "BUY" else stop - entry
    if not risk or risk <= 0:
        return None
    target = entry + rr * risk if side == "BUY" else entry - rr * risk
    return StrategySignal(ts.to_pydatetime(), entry_time.to_pydatetime(), strategy, side, round(float(entry), 2),
                          round(float(stop), 2), round(float(target), 2), round(float(conf), 1), reasons)


def latest_signals(df: pd.DataFrame, strategies: List[str], now_ist: datetime, rr: float = 2.0,
                   orb_minutes: int = 15) -> List[StrategySignal]:
    """Signals on the most recent CLOSED bar only (for the live scanner)."""
    df = drop_unfinished(df, now_ist)
    if df is None or len(df) < 30:
        return []
    last = df.index[-1]
    found = []
    for name in strategies:
        found.extend(s for s in generate(df, name, rr, orb_minutes) if s.time == last)
    va = prior_value_area(df)
    for s in found:
        if va:
            where = "above prior VAH" if s.entry > va["vah"] else "below prior VAL" if s.entry < va["val"] \
                else "inside prior value area"
            s.reasons.append(f"Price {where} (POC {va['poc']})")
    return found
