"""Independent daily OHLC pattern candidates for the local Data Lab."""
from __future__ import annotations

from typing import Any

import pandas as pd


_PIVOT_RADIUS = 2
_MIN_HISTORY = 30


def _column_map(frame: pd.DataFrame) -> dict[str, str]:
    return {str(column).strip().lower(): column for column in frame.columns}


def _pivots(values: list[float], radius: int, high: bool) -> list[int]:
    pivots = []
    for index in range(radius, len(values) - radius):
        window = values[index - radius:index + radius + 1]
        extreme = max(window) if high else min(window)
        if values[index] == extreme and window.count(extreme) == 1:
            pivots.append(index)
    return pivots


def _candidate(symbol: str, pattern: str, bias: str, as_of: str, details: str) -> dict[str, Any]:
    return {
        "symbol": symbol,
        "pattern": pattern,
        "bias": bias,
        "as_of": as_of,
        "details": details,
    }


def find_chart_patterns(frame: pd.DataFrame, symbol: str) -> list[dict[str, Any]]:
    """Find a bounded set of classic patterns in daily EOD candles.

    These rules identify chart shapes for research only; they do not forecast
    breakouts or provide trade recommendations.
    """
    columns = _column_map(frame)
    required = ("date", "high", "low", "close")
    if any(name not in columns for name in required):
        raise ValueError("Daily history must include Date, High, Low and Close columns.")

    candles = frame[[columns[name] for name in required]].copy()
    candles.columns = required
    candles["date"] = pd.to_datetime(candles["date"], errors="coerce")
    for name in ("high", "low", "close"):
        candles[name] = pd.to_numeric(candles[name], errors="coerce")
    candles = candles.dropna().sort_values("date")
    candles = candles.loc[
        (candles["high"] > 0)
        & (candles["low"] > 0)
        & (candles["close"] > 0)
        & (candles["high"] >= candles["low"])
    ].tail(120)
    if len(candles) < _MIN_HISTORY:
        return []

    highs = candles["high"].astype(float).tolist()
    lows = candles["low"].astype(float).tolist()
    closes = candles["close"].astype(float).tolist()
    high_pivots = _pivots(highs, _PIVOT_RADIUS, high=True)
    low_pivots = _pivots(lows, _PIVOT_RADIUS, high=False)
    as_of = candles["date"].iloc[-1].date().isoformat()
    candidates = []

    if len(high_pivots) >= 2:
        left, right = high_pivots[-2:]
        first, second = highs[left], highs[right]
        separation = right - left
        matching = abs(first - second) / ((first + second) / 2)
        if 5 <= separation <= 40 and matching <= 0.025:
            neckline = min(lows[left + 1:right])
            if closes[-1] >= neckline * 0.97 and closes[-1] <= second * 1.05:
                candidates.append(_candidate(
                    symbol, "Double Top", "Bearish watch", as_of,
                    f"Two peaks near {first:.2f} and {second:.2f}; interim low {neckline:.2f}.",
                ))

    if len(low_pivots) >= 2:
        left, right = low_pivots[-2:]
        first, second = lows[left], lows[right]
        separation = right - left
        matching = abs(first - second) / ((first + second) / 2)
        if 5 <= separation <= 40 and matching <= 0.025:
            neckline = max(highs[left + 1:right])
            if closes[-1] <= neckline * 1.03 and closes[-1] >= second * 0.95:
                candidates.append(_candidate(
                    symbol, "Double Bottom", "Bullish watch", as_of,
                    f"Two lows near {first:.2f} and {second:.2f}; interim high {neckline:.2f}.",
                ))

    if len(high_pivots) >= 3:
        left, head, right = high_pivots[-3:]
        left_shoulder, head_high, right_shoulder = highs[left], highs[head], highs[right]
        shoulders_match = abs(left_shoulder - right_shoulder) / ((left_shoulder + right_shoulder) / 2) <= 0.06
        head_is_higher = head_high >= max(left_shoulder, right_shoulder) * 1.035
        spaced = 3 <= head - left <= 35 and 3 <= right - head <= 35
        if shoulders_match and head_is_higher and spaced:
            neckline = min(min(lows[left + 1:head]), min(lows[head + 1:right]))
            if neckline * 0.97 <= closes[-1] <= right_shoulder * 1.08:
                candidates.append(_candidate(
                    symbol, "Head and Shoulders", "Bearish watch", as_of,
                    f"Head {head_high:.2f}; shoulders {left_shoulder:.2f}/{right_shoulder:.2f}; neckline {neckline:.2f}.",
                ))

    if len(low_pivots) >= 3:
        left, head, right = low_pivots[-3:]
        left_shoulder, head_low, right_shoulder = lows[left], lows[head], lows[right]
        shoulders_match = abs(left_shoulder - right_shoulder) / ((left_shoulder + right_shoulder) / 2) <= 0.06
        head_is_lower = head_low <= min(left_shoulder, right_shoulder) * 0.965
        spaced = 3 <= head - left <= 35 and 3 <= right - head <= 35
        if shoulders_match and head_is_lower and spaced:
            neckline = max(max(highs[left + 1:head]), max(highs[head + 1:right]))
            if right_shoulder * 0.92 <= closes[-1] <= neckline * 1.03:
                candidates.append(_candidate(
                    symbol, "Inverse Head and Shoulders", "Bullish watch", as_of,
                    f"Head {head_low:.2f}; shoulders {left_shoulder:.2f}/{right_shoulder:.2f}; neckline {neckline:.2f}.",
                ))

    if len(candles) >= 35:
        offset = len(candles) - 35
        recent_highs = [index for index in high_pivots if index >= offset]
        recent_lows = [index for index in low_pivots if index >= offset]
        if len(recent_highs) >= 3 and len(recent_lows) >= 3:
            upper = recent_highs[-3:]
            lower = recent_lows[-3:]
            span = max(upper[-1], lower[-1]) - min(upper[0], lower[0])
            if span > 0:
                high_change = (highs[upper[-1]] - highs[upper[0]]) / highs[upper[0]]
                low_change = (lows[lower[-1]] - lows[lower[0]]) / lows[lower[0]]
                projected_high = highs[upper[-1]] + (highs[upper[-1]] - highs[upper[0]]) / (upper[-1] - upper[0]) * (len(highs) - 1 - upper[-1])
                projected_low = lows[lower[-1]] + (lows[lower[-1]] - lows[lower[0]]) / (lower[-1] - lower[0]) * (len(lows) - 1 - lower[-1])
                converging = projected_low < projected_high and closes[-1] >= projected_low * 0.97 and closes[-1] <= projected_high * 1.03
                pattern = None
                bias = "Neutral watch"
                if abs(high_change) <= 0.025 and low_change >= 0.03:
                    pattern, bias = "Ascending Triangle", "Bullish watch"
                elif abs(low_change) <= 0.025 and high_change <= -0.03:
                    pattern, bias = "Descending Triangle", "Bearish watch"
                elif high_change <= -0.03 and low_change >= 0.03:
                    pattern = "Symmetrical Triangle"
                if pattern and converging:
                    candidates.append(_candidate(
                        symbol, pattern, bias, as_of,
                        f"Recent resistance/support converge near {projected_high:.2f}/{projected_low:.2f}.",
                    ))

    return candidates
