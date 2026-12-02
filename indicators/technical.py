"""All technical indicator calculations — pure functions on pandas Series."""
import numpy as np
import pandas as pd
from typing import Tuple, Dict


# ── EMA ──────────────────────────────────────────────────────────────────────

def ema(series: pd.Series, period: int) -> pd.Series:
    return series.ewm(span=period, adjust=False).mean()


# ── RSI ──────────────────────────────────────────────────────────────────────

def rsi(series: pd.Series, period: int = 14) -> pd.Series:
    delta = series.diff()
    gain = delta.clip(lower=0)
    loss = -delta.clip(upper=0)
    avg_gain = gain.ewm(com=period - 1, min_periods=period).mean()
    avg_loss = loss.ewm(com=period - 1, min_periods=period).mean()
    rs = avg_gain / (avg_loss + 1e-10)
    return 100 - (100 / (1 + rs))


# ── MACD ─────────────────────────────────────────────────────────────────────

def macd(
    series: pd.Series, fast: int = 12, slow: int = 26, signal_period: int = 9
) -> Tuple[pd.Series, pd.Series, pd.Series]:
    fast_ema = ema(series, fast)
    slow_ema = ema(series, slow)
    macd_line = fast_ema - slow_ema
    signal_line = ema(macd_line, signal_period)
    histogram = macd_line - signal_line
    return macd_line, signal_line, histogram


# ── ATR ──────────────────────────────────────────────────────────────────────

def atr(
    high: pd.Series, low: pd.Series, close: pd.Series, period: int = 14
) -> pd.Series:
    prev_close = close.shift(1)
    tr = pd.concat(
        [high - low, (high - prev_close).abs(), (low - prev_close).abs()], axis=1
    ).max(axis=1)
    return tr.ewm(span=period, adjust=False).mean()


# ── Supertrend ────────────────────────────────────────────────────────────────

def supertrend(
    high: pd.Series,
    low: pd.Series,
    close: pd.Series,
    period: int = 10,
    multiplier: float = 3.0,
) -> Tuple[pd.Series, pd.Series]:
    """Returns (supertrend_line, direction) where direction -1=bullish, 1=bearish."""
    _atr = atr(high, low, close, period)
    hl2 = (high + low) / 2
    upper = hl2 + multiplier * _atr
    lower = hl2 - multiplier * _atr

    st = pd.Series(np.nan, index=close.index)
    direction = pd.Series(1, index=close.index)

    for i in range(1, len(close)):
        prev_st = st.iloc[i - 1] if not np.isnan(st.iloc[i - 1]) else upper.iloc[i]
        if close.iloc[i] > prev_st:
            st.iloc[i] = lower.iloc[i]
            direction.iloc[i] = -1
        else:
            st.iloc[i] = upper.iloc[i]
            direction.iloc[i] = 1

    st.iloc[0] = upper.iloc[0]
    return st, direction


# ── VWAP ─────────────────────────────────────────────────────────────────────

def vwap(
    high: pd.Series, low: pd.Series, close: pd.Series, volume: pd.Series
) -> pd.Series:
    typical = (high + low + close) / 3
    return (typical * volume).cumsum() / volume.cumsum()


# ── Volume Spike ──────────────────────────────────────────────────────────────

def volume_spike(volume: pd.Series, period: int = 20) -> Tuple[pd.Series, pd.Series]:
    """Returns (ratio, avg_volume). ratio > 2 means 2x average volume."""
    avg = volume.rolling(window=period, min_periods=1).mean()
    return volume / (avg + 1), avg


# ── Breakout ─────────────────────────────────────────────────────────────────

def breakout(
    close: pd.Series, high: pd.Series, low: pd.Series, period: int = 20
) -> Tuple[pd.Series, pd.Series]:
    """Returns (breakout_up, breakout_down) boolean series."""
    resistance = high.rolling(window=period).max().shift(1)
    support = low.rolling(window=period).min().shift(1)
    return close > resistance, close < support


# ── Candle Patterns ──────────────────────────────────────────────────────────

def candle_patterns(
    open_: pd.Series, high: pd.Series, low: pd.Series, close: pd.Series
) -> Dict[str, pd.Series]:
    body = close - open_
    body_size = body.abs()
    candle_range = (high - low).replace(0, np.nan)
    upper_wick = high - pd.concat([open_, close], axis=1).max(axis=1)
    lower_wick = pd.concat([open_, close], axis=1).min(axis=1) - low

    hammer = (
        (body > 0)
        & (lower_wick >= 2 * body_size)
        & (upper_wick <= 0.3 * body_size)
    )
    bullish_engulfing = (
        (body > 0)
        & (body.shift(1) < 0)
        & (close > open_.shift(1))
        & (open_ < close.shift(1))
    )
    morning_star = (
        (body.shift(2) < 0)
        & (body_size.shift(1) < candle_range.shift(1) * 0.3)
        & (body > 0)
        & (close > (open_.shift(2) + close.shift(2)) / 2)
    )
    shooting_star = (
        (body < 0)
        & (upper_wick >= 2 * body_size)
        & (lower_wick <= 0.3 * body_size)
    )
    bearish_engulfing = (
        (body < 0)
        & (body.shift(1) > 0)
        & (close < open_.shift(1))
        & (open_ > close.shift(1))
    )
    doji = body_size < candle_range * 0.1

    return {
        "hammer": hammer,
        "bullish_engulfing": bullish_engulfing,
        "morning_star": morning_star,
        "shooting_star": shooting_star,
        "bearish_engulfing": bearish_engulfing,
        "doji": doji,
    }
