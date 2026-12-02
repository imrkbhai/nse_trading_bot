"""
Forex / Crypto Signal Engine
=============================
Strategy (15-minute bars):
  1. Break of Structure (BOS)  — close crosses N-bar swing high / low
  2. Fair Value Gap (FVG)      — unmitigated 3-candle gap in BOS direction
  3. Entry at FVG              — current close trades inside the FVG zone

Signal output:
  BUY  : bullish BOS  +  bullish FVG  +  price retraces into FVG
  SELL : bearish BOS  +  bearish FVG  +  price retraces into FVG

Risk:
  SL  = FVG edge ∓ 0.5 × ATR
  T   = entry + 2 × risk  (1:2 R:R)
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import List, Optional, Tuple

import pandas as pd

logger = logging.getLogger(__name__)

# ── Tuning constants ──────────────────────────────────────────────────────────
BOS_LOOKBACK = 20   # bars used to define the swing reference window
FVG_LOOKBACK = 30   # bars scanned backwards for the FVG
ATR_PERIOD   = 14
SL_ATR_MULT  = 0.5  # SL distance = SL_ATR_MULT × ATR beyond FVG edge
RR_RATIO     = 2.0  # risk:reward — target is RR × risk away from entry


# ── Result dataclass ──────────────────────────────────────────────────────────

@dataclass
class ForexSignal:
    ticker:     str
    signal:     str           # "BUY" | "SELL"
    price:      float         # entry price (current close, inside FVG)
    stop_loss:  float
    target:     float
    fvg_low:    float
    fvg_high:   float
    bos_level:  float         # the swing level that was broken
    atr_value:  float
    confidence: float
    reasons:    List[str] = field(default_factory=list)


# ── Engine ────────────────────────────────────────────────────────────────────

class ForexEngine:
    """
    Stateless per-call engine.  Pass a 15-min OHLCV DataFrame and receive
    a ForexSignal when the BOS → FVG → entry setup is complete, else None.
    """

    def analyze(self, ticker: str, df: pd.DataFrame) -> Optional[ForexSignal]:
        """
        Full signal check on the supplied 15-min OHLCV dataframe.

        Three conditions must ALL be true on the latest bar:
          1. BOS: close broke above N-bar swing high (BUY) or below swing low (SELL)
          2. FVG: an unmitigated FVG exists in the BOS direction within recent bars
          3. Entry: the current close is inside the FVG zone
        """
        if len(df) < BOS_LOOKBACK + 10:
            return None

        curr_close = float(df["close"].iloc[-1])
        prev_close = float(df["close"].iloc[-2])

        # ── 1. BOS ────────────────────────────────────────────────────────
        # Reference window: bars [-BOS_LOOKBACK-1 : -1]  (excludes current bar)
        ref        = df.iloc[-BOS_LOOKBACK - 1: -1]
        swing_high = float(ref["high"].max())
        swing_low  = float(ref["low"].min())

        side: Optional[str] = None
        if curr_close > swing_high and prev_close <= swing_high:
            side = "BUY"
        elif curr_close < swing_low and prev_close >= swing_low:
            side = "SELL"

        if side is None:
            return None

        bos_level = swing_high if side == "BUY" else swing_low
        atr       = self._atr(df)

        # ── 2. FVG ────────────────────────────────────────────────────────
        fvg = self._find_fvg(df, side)
        if fvg is None:
            return None
        fvg_low, fvg_high = fvg

        # ── 3. Entry: current close must be inside the FVG zone ───────────
        if not (fvg_low <= curr_close <= fvg_high):
            return None

        # ── Risk management ───────────────────────────────────────────────
        if side == "BUY":
            stop_loss = fvg_low - SL_ATR_MULT * atr
            risk      = curr_close - stop_loss
            target    = curr_close + RR_RATIO * risk
        else:
            stop_loss = fvg_high + SL_ATR_MULT * atr
            risk      = stop_loss - curr_close
            target    = curr_close - RR_RATIO * risk

        if risk <= 0:
            return None

        # ── Confidence (50–90) ────────────────────────────────────────────
        fvg_size   = fvg_high - fvg_low
        # How centred is the entry inside the FVG? (1=midpoint, 0=edge)
        centre     = 1 - abs(curr_close - (fvg_low + fvg_high) / 2) / (fvg_size / 2 + 1e-10)
        # FVG depth relative to ATR (bigger = more significant gap)
        depth_pts  = min(fvg_size / (atr + 1e-10) * 25, 20)
        confidence = min(50 + centre * 25 + depth_pts, 90)

        reasons = [
            f"BOS {'UP' if side == 'BUY' else 'DN'}: close {curr_close:.5g} "
            f"broke swing {'high' if side == 'BUY' else 'low'} {bos_level:.5g}",
            f"{'Bullish' if side == 'BUY' else 'Bearish'} FVG "
            f"[{fvg_low:.5g} – {fvg_high:.5g}]",
            f"Price inside FVG → entry @ {curr_close:.5g}",
            f"SL {stop_loss:.5g}  |  T {target:.5g}  |  R:R 1:{RR_RATIO:.0f}",
        ]

        return ForexSignal(
            ticker     = ticker,
            signal     = side,
            price      = curr_close,
            stop_loss  = stop_loss,
            target     = target,
            fvg_low    = fvg_low,
            fvg_high   = fvg_high,
            bos_level  = bos_level,
            atr_value  = atr,
            confidence = round(confidence, 1),
            reasons    = reasons,
        )

    # ── Internal helpers ──────────────────────────────────────────────────────

    @staticmethod
    def _atr(df: pd.DataFrame, period: int = ATR_PERIOD) -> float:
        """Average True Range over the last `period` bars."""
        h = df["high"]
        l = df["low"]
        c = df["close"].shift(1)
        tr = pd.concat([(h - l), (h - c).abs(), (l - c).abs()], axis=1).max(axis=1)
        return float(tr.iloc[-period:].mean())

    @staticmethod
    def _find_fvg(
        df: pd.DataFrame,
        side: str,
        lookback: int = FVG_LOOKBACK,
    ) -> Optional[Tuple[float, float]]:
        """
        Walk backwards through the last `lookback` bars looking for the most
        recent unmitigated FVG in the given direction.

        Bullish FVG  (side='BUY'):
          Three-candle pattern: candle[i-2].high < candle[i].low
          Zone  = [candle[i-2].high, candle[i].low]
          Unmitigated = no subsequent close has traded below the zone mid-point

        Bearish FVG  (side='SELL'):
          Three-candle pattern: candle[i-2].low > candle[i].high
          Zone  = [candle[i].high, candle[i-2].low]
          Unmitigated = no subsequent close has traded above the zone mid-point
        """
        n     = len(df)
        start = max(2, n - lookback)

        for i in range(n - 2, start - 1, -1):
            if i < 2:
                break
            c0 = df.iloc[i - 2]   # oldest candle in the trio
            c2 = df.iloc[i]       # newest candle in the trio

            if side == "BUY":
                if float(c2["low"]) > float(c0["high"]):          # gap up
                    fvg_low  = float(c0["high"])
                    fvg_high = float(c2["low"])
                    mid      = (fvg_low + fvg_high) / 2
                    # Unmitigated: all subsequent closes stayed above mid
                    if (df["close"].iloc[i + 1:] >= mid).all():
                        return fvg_low, fvg_high

            elif side == "SELL":
                if float(c2["high"]) < float(c0["low"]):          # gap down
                    fvg_low  = float(c2["high"])
                    fvg_high = float(c0["low"])
                    mid      = (fvg_low + fvg_high) / 2
                    # Unmitigated: all subsequent closes stayed below mid
                    if (df["close"].iloc[i + 1:] <= mid).all():
                        return fvg_low, fvg_high

        return None
