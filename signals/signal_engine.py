"""
ICT / SMC Signal Engine
=======================
BUY  — Price > VWAP + Bullish IFVG retest + Liquidity sweep + Demand zone + Volume spike + Session
SELL — Price < VWAP + Bearish IFVG retest + Liquidity sweep + Supply  zone + Volume spike + Session
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Dict, List, Literal, Optional, Tuple

import numpy as np
import pandas as pd

from signals.confidence_scorer import ConfidenceScorer

logger = logging.getLogger(__name__)

SignalType = Literal["BUY", "SELL", "NEUTRAL"]

IST_OPEN_H,  IST_OPEN_M  = 9,  20
IST_CLOSE_H, IST_CLOSE_M = 15, 20


# ── Data classes ─────────────────────────────────────────────────────────────

@dataclass
class Zone:
    top:    float
    bot:    float
    dir:    int    # 1 = bullish/demand, -1 = bearish/supply

@dataclass
class Signal:
    symbol:           str
    signal:           SignalType
    confidence:       float
    price:            float
    atr_value:        float
    stop_loss:        float
    target:           float
    reasons:          List[str] = field(default_factory=list)
    indicator_scores: Dict[str, float] = field(default_factory=dict)
    rsi_value:        float = 0.0
    volume_ratio:     float = 0.0


# ── Core helpers ──────────────────────────────────────────────────────────────

def _atr(high: np.ndarray, low: np.ndarray, close: np.ndarray, period: int = 14) -> np.ndarray:
    prev = np.roll(close, 1); prev[0] = close[0]
    tr = np.maximum(high - low, np.maximum(np.abs(high - prev), np.abs(low - prev)))
    out = np.zeros_like(tr)
    out[0] = tr[0]
    alpha = 1.0 / period
    for i in range(1, len(tr)):
        out[i] = alpha * tr[i] + (1 - alpha) * out[i - 1]
    return out


def _rsi(close: pd.Series, period: int = 14) -> pd.Series:
    delta = close.diff()
    gain  = delta.clip(lower=0)
    loss  = (-delta).clip(lower=0)
    ag = gain.ewm(com=period - 1, min_periods=period).mean()
    al = loss.ewm(com=period - 1, min_periods=period).mean()
    return 100 - 100 / (1 + ag / (al + 1e-10))


def _vwap(high: pd.Series, low: pd.Series,
          close: pd.Series, volume: pd.Series) -> pd.Series:
    tp  = (high + low + close) / 3
    cum = (tp * volume).cumsum()
    vol = volume.cumsum()
    return cum / vol.replace(0, np.nan)


def _vol_ratio(volume: pd.Series, period: int = 20) -> pd.Series:
    avg = volume.rolling(period, min_periods=1).mean()
    return volume / (avg + 1)


def _session_vwap(df: pd.DataFrame) -> float:
    """VWAP computed only over the current session (today's bars)."""
    try:
        idx = df.index
        last_date = idx[-1].date()
        mask = [i.date() == last_date for i in idx]
        sess = df[mask]
        if len(sess) < 1:
            sess = df
    except Exception:
        sess = df
    tp     = (sess["high"] + sess["low"] + sess["close"]) / 3
    cum_pv = (tp * sess["volume"]).cumsum()
    cum_v  = sess["volume"].cumsum()
    return float((cum_pv / cum_v.replace(0, np.nan)).iloc[-1])


# ── IFVG detection ────────────────────────────────────────────────────────────

def _detect_ifvgs(
    df: pd.DataFrame,
    atr_period: int = 14,
    min_gap_atr: float = 0.20,
    max_age: int = 60,
) -> Tuple[List[Zone], List[Zone]]:
    """
    Scan OHLCV dataframe and return (bull_ifvgs, bear_ifvgs) active at last bar.

    Algorithm:
      1. Detect raw FVGs (3-candle gap):
         Bullish raw FVG : high[i-2] < low[i]
         Bearish raw FVG : low[i-2]  > high[i]
      2. When stored bearish FVG's top is breached by close  → Bullish IFVG
         When stored bullish FVG's bot is breached by close  → Bearish IFVG
      3. Return IFVGs that have NOT been fully invalidated at the last bar.
    """
    c  = df["close"].values
    h  = df["high"].values
    lo = df["low"].values
    o  = df["open"].values
    _atr_arr = _atr(h, lo, c, atr_period)

    stored: List[dict] = []
    bull_ifvgs: List[Zone] = []
    bear_ifvgs: List[Zone] = []

    for i in range(2, len(df)):
        safe_atr = max(_atr_arr[i], 1e-10)
        rng  = max(h[i] - lo[i], 1e-10)
        body = abs(c[i] - o[i])

        # Age + prune stored FVGs
        stored = [f for f in stored if f["age"] < max_age]
        for f in stored:
            f["age"] += 1

        # Detect new raw FVGs
        # Bullish raw FVG: gap above candle[i-2] high
        if lo[i] > h[i - 2]:
            gap_atr = (lo[i] - h[i - 2]) / safe_atr
            if gap_atr >= min_gap_atr:
                stored.append({"top": lo[i], "bot": h[i - 2], "dir": 1,
                                "age": 0, "gap_atr": gap_atr,
                                "body_ratio": body / rng, "range_atr": rng / safe_atr})

        # Bearish raw FVG: gap below candle[i-2] low
        if h[i] < lo[i - 2]:
            gap_atr = (lo[i - 2] - h[i]) / safe_atr
            if gap_atr >= min_gap_atr:
                stored.append({"top": lo[i - 2], "bot": h[i], "dir": -1,
                                "age": 0, "gap_atr": gap_atr,
                                "body_ratio": body / rng, "range_atr": rng / safe_atr})

        # Check inversions
        to_remove = []
        for f in stored:
            # Bearish raw FVG → Bullish IFVG when close breaks above top
            if f["dir"] == -1 and c[i] > f["top"]:
                bull_ifvgs.append(Zone(top=f["top"], bot=f["bot"], dir=1))
                to_remove.append(f)
            # Bullish raw FVG → Bearish IFVG when close breaks below bot
            elif f["dir"] == 1 and c[i] < f["bot"]:
                bear_ifvgs.append(Zone(top=f["top"], bot=f["bot"], dir=-1))
                to_remove.append(f)

        for f in to_remove:
            stored.remove(f)

    # Remove invalidated IFVGs at last bar
    last_c = c[-1]
    valid_bull = [z for z in bull_ifvgs[-10:] if last_c > z.bot]
    valid_bear = [z for z in bear_ifvgs[-10:] if last_c < z.top]
    return valid_bull, valid_bear


# ── Order block (demand / supply) detection ───────────────────────────────────

def _detect_order_blocks(
    df: pd.DataFrame,
    pivot_len: int = 5,
) -> Tuple[List[Zone], List[Zone]]:
    """
    Demand zone : last bearish candle before a significant swing low breakout.
    Supply zone : last bullish candle before a significant swing high breakout.
    """
    h  = df["high"].values
    lo = df["low"].values
    c  = df["close"].values
    o  = df["open"].values
    _atr_arr = _atr(h, lo, c, 14)

    demand: List[Zone] = []
    supply: List[Zone] = []
    n = len(df)

    pl = pivot_len
    for i in range(pl, n - pl):
        cur_atr = max(_atr_arr[i], 1e-10)

        # Pivot high → supply zone
        if all(h[i] >= h[i - j] for j in range(1, pl + 1)) and \
           all(h[i] >= h[i + j] for j in range(1, pl + 1)):
            for j in range(1, min(12, i)):
                if c[i - j] > o[i - j]:           # last bullish candle before pivot high
                    supply.append(Zone(
                        top=h[i - j],
                        bot=min(o[i - j], c[i - j]) - cur_atr * 0.3,
                        dir=-1,
                    ))
                    break

        # Pivot low → demand zone
        if all(lo[i] <= lo[i - j] for j in range(1, pl + 1)) and \
           all(lo[i] <= lo[i + j] for j in range(1, pl + 1)):
            for j in range(1, min(12, i)):
                if c[i - j] < o[i - j]:           # last bearish candle before pivot low
                    demand.append(Zone(
                        top=max(o[i - j], c[i - j]) + cur_atr * 0.3,
                        bot=lo[i - j],
                        dir=1,
                    ))
                    break

    last_c = c[-1]
    valid_demand = [z for z in demand[-5:] if last_c > z.bot]
    valid_supply = [z for z in supply[-5:] if last_c < z.top]
    return valid_demand, valid_supply


# ── Liquidity sweep ───────────────────────────────────────────────────────────

def _liquidity_sweep(df: pd.DataFrame, lookback: int = 4) -> Tuple[bool, bool]:
    """
    Bullish sweep : low < prev_low  AND  close > prev_high  (swept lows, strong close)
    Bearish sweep : high > prev_high AND  close < prev_low  (swept highs, strong close)
    """
    n = len(df)
    bull = False
    bear = False
    for i in range(1, min(lookback + 1, n - 1)):
        bar  = df.iloc[-i]
        prev = df.iloc[-(i + 1)]
        if bar["low"] < prev["low"] and bar["close"] > prev["high"]:
            bull = True
        if bar["high"] > prev["high"] and bar["close"] < prev["low"]:
            bear = True
        if bull and bear:
            break
    return bull, bear


def _sweep_cement(df: pd.DataFrame) -> Tuple[bool, bool]:
    """
    Single-bar Sweep+Cement candle (Pine Script logic):
      Bullish : low  < low[1]  AND close > high[1]  — sweeps prev low,  closes above prev high
      Bearish : high > high[1] AND close < low[1]   — sweeps prev high, closes below prev low
    """
    if len(df) < 2:
        return False, False
    cur  = df.iloc[-1]
    prev = df.iloc[-2]
    bull = bool(cur["low"] < prev["low"]  and cur["close"] > prev["high"])
    bear = bool(cur["high"] > prev["high"] and cur["close"] < prev["low"])
    return bull, bear


def _ema_alignment(close: pd.Series) -> Tuple[int, int]:
    """
    Bull alignment : EMA21 > EMA50  AND  close > EMA21  AND  close > EMA50  AND  close > EMA100
    Bear alignment : EMA21 < EMA50  AND  close < EMA21  AND  close < EMA50  AND  close < EMA100
    Returns (bull: 0|1, bear: 0|1)
    """
    if len(close) < 100:
        return 0, 0
    ema21  = close.ewm(span=21,  adjust=False).mean().iloc[-1]
    ema50  = close.ewm(span=50,  adjust=False).mean().iloc[-1]
    ema100 = close.ewm(span=100, adjust=False).mean().iloc[-1]
    last   = close.iloc[-1]
    bull = 1 if (ema21 > ema50 and last > ema21 and last > ema50 and last > ema100) else 0
    bear = 1 if (ema21 < ema50 and last < ema21 and last < ema50 and last < ema100) else 0
    return bull, bear


def _pullback_sniper(df: pd.DataFrame,
                     fast_span: int = 21,
                     slow_span: int = 100,
                     slope_lb:  int = 5,
                     pb_lb:     int = 15) -> Tuple[bool, bool]:
    """
    RKY Pullback Sniper entry — fast O(pb_lb) version.

    Bull:
      1. Trend   : EMA21 > EMA100  AND  close > EMA100  AND  EMA21 sloping up (5-bar)
      2. Pullback: low touched EMA21 within last pb_lb bars
      3. Confirm : close > EMA21, close > open,
                   AND (close > prev_high  OR  lower-wick ≥ 50% of body)

    Bear : mirror opposite.
    Returns (bull_signal, bear_signal).
    """
    n = len(df)
    if n < slow_span + slope_lb + 4:
        return False, False

    c  = df["close"].values
    h  = df["high"].values
    lo = df["low"].values
    o  = df["open"].values

    ef = df["close"].ewm(span=fast_span, adjust=False).mean().values  # EMA21
    es = df["close"].ewm(span=slow_span, adjust=False).mean().values  # EMA100

    cur     = n - 1
    body    = abs(c[cur] - o[cur])
    lo_wick = min(c[cur], o[cur]) - lo[cur]
    hi_wick = h[cur] - max(c[cur], o[cur])

    # Trend
    bull_trend = ef[cur] > es[cur] and c[cur] > es[cur] and ef[cur] > ef[cur - slope_lb]
    bear_trend = ef[cur] < es[cur] and c[cur] < es[cur] and ef[cur] < ef[cur - slope_lb]

    # Confirmation candle (Balanced mode)
    bull_conf = (c[cur] > ef[cur] and c[cur] > o[cur] and
                 (c[cur] > h[cur - 1] or lo_wick >= body * 0.5))
    bear_conf = (c[cur] < ef[cur] and c[cur] < o[cur] and
                 (c[cur] < lo[cur - 1] or hi_wick >= body * 0.5))

    # Pullback: did low/high touch EMA21 in the last pb_lb bars (before current)?
    look = min(pb_lb, cur - 1)
    bull_pb = any(lo[cur - i] <= ef[cur - i] for i in range(1, look + 1))
    bear_pb = any(h[cur - i]  >= ef[cur - i] for i in range(1, look + 1))

    return (bull_trend and bull_conf and bull_pb), (bear_trend and bear_conf and bear_pb)


# ── Session check ─────────────────────────────────────────────────────────────

def _in_session(df: pd.DataFrame) -> bool:
    """True if the last candle falls within 09:20 – 15:20 IST."""
    try:
        import pytz
        ist = pytz.timezone("Asia/Kolkata")
        ts  = df.index[-1]
        if ts.tzinfo is None:
            ts = ts.tz_localize("UTC").tz_convert(ist)
        else:
            ts = ts.tz_convert(ist)
        minutes = ts.hour * 60 + ts.minute
        open_m  = IST_OPEN_H  * 60 + IST_OPEN_M
        close_m = IST_CLOSE_H * 60 + IST_CLOSE_M
        return open_m <= minutes <= close_m
    except Exception:
        return True   # don't block if tz fails (e.g. in backtest)


# ── Main signal engine ────────────────────────────────────────────────────────

class SignalEngine:
    def __init__(self, config):
        self.config = config
        self.scorer = ConfidenceScorer()

    def analyze(
        self,
        symbol: str,
        df_5m: pd.DataFrame,
        df_15m: Optional[pd.DataFrame] = None,
        df_1h:  Optional[pd.DataFrame] = None,
    ) -> Optional[Signal]:
        if df_5m is None or len(df_5m) < 60:
            return None

        try:
            return self._evaluate(symbol, df_5m, df_15m, df_1h)
        except Exception as exc:
            logger.debug(f"SignalEngine.analyze({symbol}): {exc}")
            return None

    # ── Internal ─────────────────────────────────────────────────────────────

    def _evaluate(
        self,
        symbol:  str,
        df:      pd.DataFrame,
        df_15m:  Optional[pd.DataFrame] = None,
        df_1h:   Optional[pd.DataFrame] = None,
    ) -> Optional[Signal]:
        c   = df["close"]
        h   = df["high"]
        lo  = df["low"]
        vol = df["volume"]

        last_c   = c.iloc[-1]
        last_h   = h.iloc[-1]
        last_lo  = lo.iloc[-1]
        atr_val  = _atr(h.values, lo.values, c.values)[-1]
        safe_atr = max(atr_val, 1e-10)

        # ── Gate 1: Pullback Sniper (EMA21/100 + bounce confirmation) ─────────
        bull_ps, bear_ps = _pullback_sniper(df)

        # ── Gate 2: Session VWAP ─────────────────────────────────────────────
        vwap_val   = _session_vwap(df)
        above_vwap = last_c > vwap_val
        below_vwap = last_c < vwap_val

        # ── IFVG ─────────────────────────────────────────────────────────────
        bull_ifvgs, bear_ifvgs = _detect_ifvgs(df)

        bull_ifvg_active  = len(bull_ifvgs) > 0
        bear_ifvg_active  = len(bear_ifvgs) > 0
        bull_ifvg_retest  = any(z.bot <= last_c <= z.top for z in bull_ifvgs)
        bear_ifvg_retest  = any(z.bot <= last_c <= z.top for z in bear_ifvgs)

        # ── Order blocks ──────────────────────────────────────────────────────
        demand_zones, supply_zones = _detect_order_blocks(df)

        in_demand = any(z.bot <= last_c <= z.top for z in demand_zones)
        in_supply = any(z.bot <= last_c <= z.top for z in supply_zones)

        # ── Liquidity sweep ───────────────────────────────────────────────────
        bull_sweep, bear_sweep = _liquidity_sweep(df)

        # ── Volume spike ──────────────────────────────────────────────────────
        vr     = _vol_ratio(vol).iloc[-1]
        vol_ok = vr >= self.config.VOLUME_SPIKE_MULTIPLIER

        # ── Session ───────────────────────────────────────────────────────────
        in_sess = _in_session(df)

        # ── RSI (info only) ───────────────────────────────────────────────────
        rsi_val = _rsi(c).iloc[-1]

        # ── Score & signal ───────────────────────────────────────────────────
        def _make_scores_reasons(
            vwap_ok, ifvg_active, ifvg_retest, sweep, ob, vol_sp, side: str,
        ) -> Tuple[Dict[str, float], List[str]]:
            scores = {
                "ifvg_active":  1.0 if ifvg_active else 0.0,
                "ifvg_retest":  1.0 if ifvg_retest else 0.0,
                "liq_sweep":    1.0 if sweep        else 0.0,
                "order_block":  1.0 if ob           else 0.0,
                "vwap":         1.0 if vwap_ok      else 0.0,
                "volume":       min(1.0, (vr - 1.0) / 2.0) if vol_sp else 0.0,
            }
            reasons: List[str] = []
            if ifvg_active and ifvg_retest:
                reasons.append("IFVG retest")
            elif ifvg_active:
                reasons.append("Active IFVG")
            if sweep:
                reasons.append("Liquidity sweep")
            if ob:
                reasons.append(f"{'Demand' if side == 'BUY' else 'Supply'} order block")
            if vwap_ok:
                reasons.append(f"Price {'above' if side == 'BUY' else 'below'} session VWAP")
            if vol_sp:
                reasons.append(f"Volume {vr:.1f}x")
            if in_sess:
                reasons.append("In session")
            return scores, reasons

        buy_scores, buy_reasons = _make_scores_reasons(
            above_vwap, bull_ifvg_active, bull_ifvg_retest,
            bull_sweep, in_demand, vol_ok, "BUY",
        )
        sell_scores, sell_reasons = _make_scores_reasons(
            below_vwap, bear_ifvg_active, bear_ifvg_retest,
            bear_sweep, in_supply, vol_ok, "SELL",
        )

        buy_conf  = self.scorer.calculate(buy_scores)
        sell_conf = self.scorer.calculate(sell_scores)
        threshold = self.config.MIN_CONFIDENCE_SCORE

        if buy_conf >= threshold and buy_conf > sell_conf:
            # Gate 1: Pullback Sniper
            if not bull_ps:
                logger.debug(f"{symbol}: BUY blocked — Pullback Sniper not set up")
                return None
            # Gate 2: session VWAP
            if not above_vwap:
                logger.debug(f"{symbol}: BUY blocked — price below session VWAP ({vwap_val:.2f})")
                return None
            if in_sess:
                buy_conf = min(100, buy_conf + 5)
            buy_reasons.append("Pullback Sniper")
            sl = round(last_lo - self.config.ATR_SL_MULTIPLIER     * safe_atr, 2)
            tg = round(last_c  + self.config.ATR_TARGET_MULTIPLIER * safe_atr, 2)
            return Signal(
                symbol=symbol, signal="BUY", confidence=buy_conf,
                price=last_c, atr_value=safe_atr, stop_loss=sl, target=tg,
                reasons=buy_reasons, indicator_scores=buy_scores,
                rsi_value=rsi_val, volume_ratio=vr,
            )

        if sell_conf >= threshold and sell_conf > buy_conf:
            # Gate 1: Pullback Sniper
            if not bear_ps:
                logger.debug(f"{symbol}: SELL blocked — Pullback Sniper not set up")
                return None
            # Gate 2: session VWAP
            if not below_vwap:
                logger.debug(f"{symbol}: SELL blocked — price above session VWAP ({vwap_val:.2f})")
                return None
            if in_sess:
                sell_conf = min(100, sell_conf + 5)
            sell_reasons.append("Pullback Sniper")
            sl = round(last_h  + self.config.ATR_SL_MULTIPLIER     * safe_atr, 2)
            tg = round(last_c  - self.config.ATR_TARGET_MULTIPLIER * safe_atr, 2)
            return Signal(
                symbol=symbol, signal="SELL", confidence=sell_conf,
                price=last_c, atr_value=safe_atr, stop_loss=sl, target=tg,
                reasons=sell_reasons, indicator_scores=sell_scores,
                rsi_value=rsi_val, volume_ratio=vr,
            )

        return None
