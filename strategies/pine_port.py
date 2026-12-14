"""Python ports of the Pine indicators in pine/ so the bot and TradingView agree.

All functions take an OHLCV DataFrame indexed by naive IST bar-start times
(see ``to_ist_naive``) with columns open/high/low/close/volume.

* ``orb_breakouts`` — first close beyond the opening range, one per side per
  day. The Pine version filters with higher-timeframe EMAs (EMA20 on 1x vs 3x
  the chart TF); here EMA20 vs EMA60 on the chart approximates that.
* ``value_area`` / ``prior_value_area`` — volume profile POC/VAH/VAL (70%),
  as in pine/htf_volume_footprint_pro.pine (volume spread uniformly per bar).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, time, timedelta
from typing import Callable, Dict, List, Optional

import numpy as np
import pandas as pd

from indicators import technical
from indicators.technical import ema, rma  # noqa: F401  (re-exported: strategies.regime imports ema from here)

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

def true_range(df: pd.DataFrame) -> pd.Series:
    return technical.true_range(df["high"], df["low"], df["close"])


def atr(df: pd.DataFrame, n: int = 14) -> pd.Series:
    return technical.atr(df["high"], df["low"], df["close"], n)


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

# Strategies the live scanner can run (PINE_STRATEGIES). VWAP-EMA rejection and PDH/PDL breakouts lost
# money in the 1-year 5-minute backtest and were archived to tools/ as research code.
STRATEGIES = {
    "orb": "Opening Range Breakout",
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


def _orb_signals(df: pd.DataFrame, rr: float, orb_minutes: int) -> List[Optional[StrategySignal]]:
    dur = bar_duration(df)
    a = atr(df, 14)
    out: List[Optional[StrategySignal]] = []
    res = orb_breakouts(df, orb_minutes)
    for ts in res.index[res["buy"] | res["sell"]]:
        bar, r = df.loc[ts], res.loc[ts]
        side = "BUY" if r["buy"] else "SELL"
        mid = (r["orb_high"] + r["orb_low"]) / 2
        # Stop at the range midpoint, but never tighter than half an ATR.
        stop = min(mid, bar["close"] - 0.5 * a[ts]) if side == "BUY" else max(mid, bar["close"] + 0.5 * a[ts])
        reasons = [f"{STRATEGIES['orb']} {orb_minutes}m {'high' if side == 'BUY' else 'low'} "
                   f"{r['orb_high'] if side == 'BUY' else r['orb_low']:.2f}", "With EMA trend"]
        out.append(_mk(ts, ts + dur, "orb", side, bar["close"], stop, rr, 70.0, reasons))
    return out


# Strategy name -> signal function(df, rr, orb_minutes). Research code in tools/ can be plugged in here
# for a backtest or a test; only these names run in the live scanner.
_GENERATORS: Dict[str, Callable[[pd.DataFrame, float, int], List[Optional[StrategySignal]]]] = {
    "orb": _orb_signals,
}


def generate(df: pd.DataFrame, strategy: str, rr: float = 2.0, orb_minutes: int = 15) -> List[StrategySignal]:
    """All signals of ``strategy`` in ``df`` with ATR/structure stops and an R-multiple target."""
    if df is None or len(df) < 30:
        return []
    fn = _GENERATORS.get(strategy)
    if fn is None:
        raise ValueError(f"Unknown strategy: {strategy}")
    return [s for s in fn(df, rr, orb_minutes) if s is not None]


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
