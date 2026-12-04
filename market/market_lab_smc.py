"""Causal Smart Money analysis for Market Lab charts.

The structure, gap, order-block, VWAP, and liquidity concepts are adapted
from Market Lab (MIT; see ``third_party/market-lab/LICENSE``).
"""
from __future__ import annotations

from typing import Any

import numpy as np
import pandas as pd


def analyze_smart_money(ohlc: pd.DataFrame, swing_bars: int = 2) -> dict[str, Any]:
    """Return confirmed structure events and chart levels from closed OHLCV bars."""
    if swing_bars < 1:
        raise ValueError("swing_bars must be at least 1")
    required = {"open", "high", "low", "close"}
    missing = required.difference(ohlc.columns)
    if missing:
        raise ValueError(f"OHLC data is missing columns: {', '.join(sorted(missing))}")
    if ohlc.empty:
        return {
            "bias": "neutral",
            "regime": "unconfirmed",
            "events": [],
            "fair_value_gaps": [],
            "order_blocks": [],
            "liquidity_sweeps": [],
            "levels": {},
            "indicators": {},
        }

    frame = ohlc.copy()
    for column in ("open", "high", "low", "close"):
        frame[column] = pd.to_numeric(frame[column], errors="coerce")
    if "volume" not in frame:
        frame["volume"] = 0.0
    frame["volume"] = pd.to_numeric(frame["volume"], errors="coerce").fillna(0.0)
    frame = frame.dropna(subset=["open", "high", "low", "close"]).sort_index()
    if frame.empty:
        return {
            "bias": "neutral",
            "regime": "unconfirmed",
            "events": [],
            "fair_value_gaps": [],
            "order_blocks": [],
            "liquidity_sweeps": [],
            "levels": {},
            "indicators": {},
        }

    opens = frame["open"].to_numpy(dtype=float)
    highs = frame["high"].to_numpy(dtype=float)
    lows = frame["low"].to_numpy(dtype=float)
    closes = frame["close"].to_numpy(dtype=float)
    stamps = [stamp.isoformat() if hasattr(stamp, "isoformat") else str(stamp) for stamp in frame.index]
    last_swing_high = None
    last_swing_low = None
    previous_close = None
    bias = 0
    events: list[dict[str, Any]] = []
    gaps: list[dict[str, Any]] = []
    order_blocks: list[dict[str, Any]] = []
    sweeps: list[dict[str, Any]] = []

    for i, close in enumerate(closes):
        if previous_close is not None:
            if last_swing_high is not None:
                if highs[i] > last_swing_high and close < last_swing_high:
                    sweeps.append({"side": "buy-side", "price": round(last_swing_high, 2),
                                   "time": stamps[i], "bar_index": i})
                    events.append({"kind": "liquidity-sweep", "side": "buy-side",
                                   "price": round(last_swing_high, 2), "time": stamps[i], "bar_index": i})
                elif previous_close <= last_swing_high < close:
                    kind = "BOS" if bias >= 0 else "CHoCH"
                    event = {"kind": kind, "side": "bullish", "price": round(last_swing_high, 2),
                             "time": stamps[i], "bar_index": i}
                    events.append(event)
                    bias = 1
                    for j in range(i - 1, max(-1, i - 13), -1):
                        if closes[j] < opens[j]:
                            order_blocks.append({"side": "bullish", "low": round(lows[j], 2),
                                                 "high": round(highs[j], 2), "time": stamps[j], "bar_index": j})
                            break

            if last_swing_low is not None:
                if lows[i] < last_swing_low and close > last_swing_low:
                    sweeps.append({"side": "sell-side", "price": round(last_swing_low, 2),
                                   "time": stamps[i], "bar_index": i})
                    events.append({"kind": "liquidity-sweep", "side": "sell-side",
                                   "price": round(last_swing_low, 2), "time": stamps[i], "bar_index": i})
                elif previous_close >= last_swing_low > close:
                    kind = "BOS" if bias <= 0 else "CHoCH"
                    event = {"kind": kind, "side": "bearish", "price": round(last_swing_low, 2),
                             "time": stamps[i], "bar_index": i}
                    events.append(event)
                    bias = -1
                    for j in range(i - 1, max(-1, i - 13), -1):
                        if closes[j] > opens[j]:
                            order_blocks.append({"side": "bearish", "low": round(lows[j], 2),
                                                 "high": round(highs[j], 2), "time": stamps[j], "bar_index": j})
                            break

        if i >= 2:
            middle = i - 1
            if highs[i - 2] < lows[i] and closes[middle] > opens[middle]:
                gap = {"side": "bullish", "low": round(highs[i - 2], 2), "high": round(lows[i], 2),
                       "time": stamps[i], "bar_index": i}
                gaps.append(gap)
                events.append({"kind": "FVG", **gap})
            elif lows[i - 2] > highs[i] and closes[middle] < opens[middle]:
                gap = {"side": "bearish", "low": round(highs[i], 2), "high": round(lows[i - 2], 2),
                       "time": stamps[i], "bar_index": i}
                gaps.append(gap)
                events.append({"kind": "FVG", **gap})

        pivot = i - swing_bars
        if pivot >= swing_bars:
            left = pivot - swing_bars
            right = pivot + swing_bars + 1
            high_window = highs[left:right]
            low_window = lows[left:right]
            if highs[pivot] == max(high_window) and np.count_nonzero(high_window == highs[pivot]) == 1:
                last_swing_high = highs[pivot]
            if lows[pivot] == min(low_window) and np.count_nonzero(low_window == lows[pivot]) == 1:
                last_swing_low = lows[pivot]
        previous_close = close

    close_series = frame["close"]
    ema20 = close_series.ewm(span=20, adjust=False).mean()
    ema50 = close_series.ewm(span=50, adjust=False).mean()
    previous = close_series.shift(1)
    true_range = pd.concat(
        [frame["high"] - frame["low"], (frame["high"] - previous).abs(), (frame["low"] - previous).abs()],
        axis=1,
    ).max(axis=1)
    atr14 = true_range.ewm(alpha=1 / 14, adjust=False).mean()
    delta = close_series.diff()
    gain = delta.clip(lower=0).ewm(alpha=1 / 14, adjust=False).mean()
    loss = -delta.clip(upper=0).ewm(alpha=1 / 14, adjust=False).mean()
    relative_strength = gain / loss.replace(0, np.nan)
    rsi14 = 100 - 100 / (1 + relative_strength)
    typical = (frame["high"] + frame["low"] + frame["close"]) / 3
    day_key = pd.Index(frame.index.date)
    cumulative_volume = frame["volume"].groupby(day_key).cumsum()
    vwap = (typical * frame["volume"]).groupby(day_key).cumsum() / cumulative_volume.replace(0, np.nan)

    latest_close = float(close_series.iloc[-1])
    latest_ema20 = float(ema20.iloc[-1])
    latest_ema50 = float(ema50.iloc[-1])
    regime = ("bullish" if latest_close > latest_ema20 > latest_ema50 else
              "bearish" if latest_close < latest_ema20 < latest_ema50 else "mixed")
    levels: dict[str, float] = {}
    dates = pd.Series(frame.index.date, index=frame.index)
    today = dates.iloc[-1]
    today_frame = frame[dates == today]
    prior_days = list(dict.fromkeys(dates.tolist()))[:-1]
    if prior_days:
        prior_frame = frame[dates == prior_days[-1]]
        levels["previous_day_high"] = round(float(prior_frame["high"].max()), 2)
        levels["previous_day_low"] = round(float(prior_frame["low"].min()), 2)
    opening = today_frame.between_time("09:15", "09:29")
    if not opening.empty:
        levels["opening_range_high"] = round(float(opening["high"].max()), 2)
        levels["opening_range_low"] = round(float(opening["low"].min()), 2)
    if last_swing_high is not None:
        levels["last_swing_high"] = round(float(last_swing_high), 2)
    if last_swing_low is not None:
        levels["last_swing_low"] = round(float(last_swing_low), 2)

    return {
        "bias": {1: "bullish", -1: "bearish", 0: "neutral"}[bias],
        "regime": regime,
        "events": events[-60:],
        "fair_value_gaps": gaps[-20:],
        "order_blocks": order_blocks[-12:],
        "liquidity_sweeps": sweeps[-20:],
        "levels": levels,
        "indicators": {
            "close": round(latest_close, 2),
            "ema20": round(latest_ema20, 2),
            "ema50": round(latest_ema50, 2),
            "atr14": round(float(atr14.iloc[-1]), 2),
            "rsi14": round(float(rsi14.iloc[-1]), 2) if pd.notna(rsi14.iloc[-1]) else None,
            "vwap": round(float(vwap.iloc[-1]), 2) if pd.notna(vwap.iloc[-1]) else None,
        },
    }
