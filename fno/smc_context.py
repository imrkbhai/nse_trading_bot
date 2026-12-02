"""Causal smart-money context for closed NIFTY candles."""
from __future__ import annotations

import pandas as pd


def summarize_smc_context(ohlc: pd.DataFrame, swing_bars: int = 2) -> str:
    """Summarize confirmed structure breaks, three-bar gaps, and liquidity sweeps.

    Swing points are only available after ``swing_bars`` candles have closed
    on their right, so the current candle is never used to confirm and break
    the same pivot.
    """
    if swing_bars < 1:
        raise ValueError("swing_bars must be at least 1")
    required = {"open", "high", "low", "close"}
    missing = required.difference(ohlc.columns)
    if missing:
        raise ValueError(f"OHLC data is missing columns: {', '.join(sorted(missing))}")
    if ohlc.empty:
        return "Structure unconfirmed; no new break, FVG, or liquidity sweep"

    opens = ohlc["open"].astype(float).tolist()
    highs = ohlc["high"].astype(float).tolist()
    lows = ohlc["low"].astype(float).tolist()
    closes = ohlc["close"].astype(float).tolist()
    last_swing_high = None
    last_swing_low = None
    previous_close = None
    bias = 0
    latest_events: list[str] = []

    for i, close in enumerate(closes):
        events: list[str] = []

        if previous_close is not None:
            if last_swing_high is not None:
                if highs[i] > last_swing_high and close < last_swing_high:
                    events.append(f"buy-side liquidity swept at {last_swing_high:.2f}")
                elif previous_close <= last_swing_high < close:
                    label = "BOS" if bias >= 0 else "CHoCH"
                    events.append(f"Bullish {label} at {last_swing_high:.2f}")
                    bias = 1

            if last_swing_low is not None:
                if lows[i] < last_swing_low and close > last_swing_low:
                    events.append(f"sell-side liquidity swept at {last_swing_low:.2f}")
                elif previous_close >= last_swing_low > close:
                    label = "BOS" if bias <= 0 else "CHoCH"
                    events.append(f"Bearish {label} at {last_swing_low:.2f}")
                    bias = -1

        if i >= 2:
            middle = i - 1
            if highs[i - 2] < lows[i] and closes[middle] > opens[middle]:
                events.append(f"Bullish FVG {highs[i - 2]:.2f}-{lows[i]:.2f}")
            elif lows[i - 2] > highs[i] and closes[middle] < opens[middle]:
                events.append(f"Bearish FVG {highs[i]:.2f}-{lows[i - 2]:.2f}")

        pivot = i - swing_bars
        if pivot >= swing_bars:
            left = pivot - swing_bars
            right = pivot + swing_bars + 1
            high_window = highs[left:right]
            low_window = lows[left:right]
            if highs[pivot] == max(high_window) and high_window.count(highs[pivot]) == 1:
                last_swing_high = highs[pivot]
            if lows[pivot] == min(low_window) and low_window.count(lows[pivot]) == 1:
                last_swing_low = lows[pivot]

        previous_close = close
        latest_events = events

    bias_label = {1: "bullish", -1: "bearish", 0: "neutral"}[bias]
    details = " | ".join(latest_events) if latest_events else "no new BOS/CHoCH, FVG, or liquidity sweep"
    return f"Structure {bias_label}; {details}"
