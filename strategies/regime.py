"""Market regime filter: avoid trend-following entries in ranges or against the trend."""
from __future__ import annotations

from typing import Optional, Tuple

import pandas as pd

from strategies.pine_port import dmi, ema

MODES = ("off", "tag", "block")


def classify(df: pd.DataFrame, vix: Optional[float] = None, adx_trend: float = 22.0,
             adx_range: float = 18.0, vix_high: float = 20.0) -> Optional[dict]:
    """Regime from ADX(14) and EMA20/EMA50 on ``df`` (any intraday TF), plus India VIX."""
    if df is None or len(df) < 60:
        return None
    _, _, adx_s = dmi(df, 14)
    adx = float(adx_s.iloc[-1])
    fast, slow = float(ema(df["close"], 20).iloc[-1]), float(ema(df["close"], 50).iloc[-1])
    if adx >= adx_trend:
        name = "trend_up" if fast > slow else "trend_down"
    elif adx < adx_range:
        name = "range"
    else:
        name = "weak_up" if fast > slow else "weak_down"
    labels = {"trend_up": "Trending up", "trend_down": "Trending down", "range": "Range-bound",
              "weak_up": "Weak uptrend", "weak_down": "Weak downtrend"}
    volatile = vix is not None and vix >= vix_high
    label = labels[name] + (" · high VIX" if volatile else "")
    return {"name": name, "label": label, "adx": round(adx, 1), "ema20": round(fast, 2), "ema50": round(slow, 2),
            "vix": vix, "volatile": volatile}


def check(side: str, regime: Optional[dict]) -> Tuple[bool, str]:
    """Is a trend-following ``side`` entry aligned with ``regime``? Returns (aligned, note)."""
    if not regime:
        return True, ""
    name = regime["name"]
    note = f"Regime: {regime['label']} (ADX {regime['adx']:.0f})"
    if name == "range":
        return False, note + " — no trend"
    if (side == "BUY" and name in ("trend_down", "weak_down")) or (side == "SELL" and name in ("trend_up", "weak_up")):
        return False, note + " — against trend"
    return True, note


def apply(mode: str, side: str, confidence: float, reasons: list, regime: Optional[dict]) -> Optional[float]:
    """Apply the filter in ``mode``: returns the (possibly reduced) confidence, or None to drop the signal."""
    if mode == "off" or not regime:
        return confidence
    aligned, note = check(side, regime)
    reasons.append(note)
    if aligned:
        return confidence
    if mode == "block":
        return None
    reasons.append("⚠ Counter-regime: confidence -10")
    return max(0.0, confidence - 10.0)
