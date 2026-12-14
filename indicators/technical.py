"""Shared technical indicators: the single home for EMA, Wilder RMA/ATR, RSI, VWAP and volume ratio.

Pure functions on pandas Series. Formulas match the ones the strategies used before they were
merged here (Pine/TradingView conventions), so moving a caller onto them does not change signals.
"""
from __future__ import annotations

import numpy as np
import pandas as pd


def ema(series: pd.Series, period: int) -> pd.Series:
    """Pine ``ta.ema``: alpha = 2 / (period + 1), seeded with the first value."""
    return series.ewm(span=period, adjust=False).mean()


def rma(series: pd.Series, period: int) -> pd.Series:
    """Wilder's moving average (Pine ``ta.rma``): alpha = 1 / period."""
    return series.ewm(alpha=1.0 / period, adjust=False).mean()


def true_range(high: pd.Series, low: pd.Series, close: pd.Series) -> pd.Series:
    """True range; the first bar has no previous close, so it is high - low."""
    prev = close.shift(1)
    tr = pd.concat([high - low, (high - prev).abs(), (low - prev).abs()], axis=1).max(axis=1)
    return tr.fillna(high - low)


def atr(high: pd.Series, low: pd.Series, close: pd.Series, period: int = 14) -> pd.Series:
    """Wilder ATR (Pine ``ta.atr``)."""
    return rma(true_range(high, low, close), period)


def atr_mean(high: pd.Series, low: pd.Series, close: pd.Series, period: int = 14) -> float:
    """Simple average of the last ``period`` true ranges, as one number."""
    return float(true_range(high, low, close).iloc[-period:].mean())


def rsi(series: pd.Series, period: int = 14) -> pd.Series:
    delta = series.diff()
    avg_gain = delta.clip(lower=0).ewm(com=period - 1, min_periods=period).mean()
    avg_loss = (-delta).clip(lower=0).ewm(com=period - 1, min_periods=period).mean()
    return 100 - 100 / (1 + avg_gain / (avg_loss + 1e-10))


def vwap(high: pd.Series, low: pd.Series, close: pd.Series, volume: pd.Series) -> pd.Series:
    """Cumulative VWAP over the whole series; NaN until some volume has traded."""
    typical = (high + low + close) / 3
    return (typical * volume).cumsum() / volume.cumsum().replace(0, np.nan)


def volume_ratio(volume: pd.Series, period: int = 20) -> pd.Series:
    """Volume over its rolling average (+1 avoids division by zero); 2 means twice the average."""
    return volume / (volume.rolling(period, min_periods=1).mean() + 1)
