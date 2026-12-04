"""Pure daily swing signals and backtests adapted from Market Lab's Swing Lab.

Adapted from ``market-lab-main/lab/swing.py`` and its indicator helpers in
``lab/features.py``. Copyright (c) 2026 Market Lab contributors.

MIT License

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
"""

from __future__ import annotations

from typing import Any

import numpy as np
import pandas as pd


MIN_HISTORY_BARS = 260
DEFAULT_COST_FRACTION = 0.00341

STRATEGIES = (
    "20-day breakout",
    "55-day breakout (Turtle)",
    "52-week high + volume",
    "Pullback to 20 EMA",
    "Pullback to 50 SMA",
    "RSI(2) dip",
    "3 down days in uptrend",
    "Close under lower Bollinger",
    "Volatility squeeze break",
    "NR7 breakout",
    "Inside-day breakout",
    "Bull flag",
    "EMA20/SMA50 cross",
    "Golden cross",
    "MACD cross > 0",
    "Supertrend flip",
    "ADX trend dip-buy",
    "Bullish engulfing @EMA",
    "Hammer @MA",
    "Pocket pivot",
    "Earnings-style gap & go",
    "VCP tightening break",
    "RS leader dip-buy",
)


def strategy_names() -> tuple[str, ...]:
    """Return the stable, display-ready names of the 23 supported strategies."""
    return STRATEGIES


def _clean_ohlcv(data: pd.DataFrame, label: str = "ohlcv") -> pd.DataFrame:
    if not isinstance(data, pd.DataFrame):
        raise TypeError(f"{label} must be a pandas DataFrame")
    columns = {str(column).strip().lower(): column for column in data.columns}
    required = ("open", "high", "low", "close", "volume")
    missing = [column for column in required if column not in columns]
    if missing:
        raise ValueError(f"{label} is missing required columns: {', '.join(missing)}")

    frame = data.loc[:, [columns[column] for column in required]].copy()
    frame.columns = required
    for column in required:
        frame[column] = pd.to_numeric(frame[column], errors="coerce")
    if frame.empty:
        return frame.astype(float)

    frame = frame.sort_index(kind="stable")
    frame = frame.loc[~frame.index.duplicated(keep="last")]
    values = frame.to_numpy(dtype=float)
    invalid = ~np.isfinite(values).all(axis=1)
    invalid |= (frame[["open", "high", "low", "close"]] <= 0).any(axis=1).to_numpy()
    invalid |= (frame["volume"] < 0).to_numpy()
    invalid |= (frame["high"] < frame["low"]).to_numpy()
    invalid |= (frame["high"] < frame[["open", "close"]].max(axis=1)).to_numpy()
    invalid |= (frame["low"] > frame[["open", "close"]].min(axis=1)).to_numpy()
    if invalid.any():
        raise ValueError(f"{label} contains {int(invalid.sum())} invalid OHLCV bar(s)")
    return frame.astype(float)


def _shift(values: np.ndarray, periods: int = 1, fill: float = np.nan) -> np.ndarray:
    shifted = np.full(len(values), fill, dtype=float)
    if periods > 0 and periods < len(values):
        shifted[periods:] = values[:-periods]
    elif periods <= 0:
        shifted[:] = values
    return shifted


def _ema(values: np.ndarray, period: int) -> np.ndarray:
    return pd.Series(values).ewm(span=period, adjust=False).mean().to_numpy()


def _rma(values: np.ndarray, period: int) -> np.ndarray:
    return pd.Series(values).ewm(alpha=1 / period, adjust=False).mean().to_numpy()


def _truth(values: Any) -> np.ndarray:
    return np.nan_to_num(np.asarray(values, dtype=float), nan=0.0, posinf=0.0, neginf=0.0) > 0


def _supertrend(high: np.ndarray, low: np.ndarray, close: np.ndarray, atr: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    midpoint = (high + low) / 2
    upper, lower = midpoint - 3 * atr, midpoint + 3 * atr
    final_upper, final_lower = upper.copy(), lower.copy()
    direction = np.ones(len(close), dtype=float)
    for i in range(1, len(close)):
        final_upper[i] = max(upper[i], final_upper[i - 1]) if close[i - 1] > final_upper[i - 1] else upper[i]
        final_lower[i] = min(lower[i], final_lower[i - 1]) if close[i - 1] < final_lower[i - 1] else lower[i]
        direction[i] = 1 if close[i] > final_lower[i - 1] else (
            -1 if close[i] < final_upper[i - 1] else direction[i - 1]
        )
    return direction, np.where(direction > 0, final_upper, final_lower)


def _benchmark_close(benchmark: pd.DataFrame | pd.Series | None, index: pd.Index) -> np.ndarray:
    if benchmark is None:
        return np.full(len(index), np.nan)
    if isinstance(benchmark, pd.DataFrame):
        cols = {str(column).strip().lower(): column for column in benchmark.columns}
        if "close" not in cols:
            raise ValueError("benchmark DataFrame must contain a close column")
        close = benchmark[cols["close"]]
    elif isinstance(benchmark, pd.Series):
        close = benchmark
    else:
        raise TypeError("benchmark must be a DataFrame, Series, or None")

    close = pd.to_numeric(close, errors="coerce")
    benchmark_dates = pd.Index([pd.Timestamp(value).date() for value in close.index])
    close = pd.Series(close.to_numpy(dtype=float), index=benchmark_dates)
    close = close.loc[~close.index.duplicated(keep="last")]
    dates = pd.Index([pd.Timestamp(value).date() for value in index])
    return close.reindex(dates).to_numpy(dtype=float)


def _features(frame: pd.DataFrame, benchmark: pd.DataFrame | pd.Series | None) -> dict[str, np.ndarray]:
    o, h, low, c, v = (frame[key].to_numpy(dtype=float) for key in ("open", "high", "low", "close", "volume"))
    n = len(c)
    series = pd.Series(c)
    high_series, low_series, volume_series = pd.Series(h), pd.Series(low), pd.Series(v)

    previous_close = _shift(c, fill=c[0])
    true_range = np.maximum(h - low, np.maximum(np.abs(h - previous_close), np.abs(low - previous_close)))
    atr = _rma(true_range, 14)
    result: dict[str, np.ndarray] = {
        "o": o,
        "h": h,
        "l": low,
        "c": c,
        "v": v,
        "n": np.full(n, n),
        "atr": atr,
    }

    for period in (5, 10, 20, 50, 100, 200):
        result[f"sma{period}"] = series.rolling(period).mean().to_numpy()
    for period in (10, 20, 50):
        result[f"ema{period}"] = _ema(c, period)

    delta = np.diff(c, prepend=c[0])
    for period in (2, 14):
        gains = _rma(np.maximum(delta, 0), period)
        losses = _rma(np.maximum(-delta, 0), period)
        result[f"rsi{period}"] = 100 - 100 / (1 + gains / np.maximum(losses, 1e-12))

    std20 = series.rolling(20).std().to_numpy()
    result["bbu"] = result["sma20"] + 2 * std20
    result["bbl"] = result["sma20"] - 2 * std20
    result["bbw"] = 4 * std20 / result["sma20"]
    result["bbw_min"] = pd.Series(result["bbw"]).rolling(120).min().to_numpy()
    result["hh20"] = _shift(high_series.rolling(20).max().to_numpy())
    result["hh55"] = _shift(high_series.rolling(55).max().to_numpy())
    result["hh252"] = _shift(high_series.rolling(252).max().to_numpy())
    result["ll10"] = low_series.rolling(10).min().to_numpy()
    result["ll20"] = low_series.rolling(20).min().to_numpy()
    result["vavg"] = _shift(volume_series.rolling(50).mean().to_numpy())

    macd = _ema(c, 12) - _ema(c, 26)
    result["macd"], result["macds"] = macd, _ema(macd, 9)
    result["st"], result["stl"] = _supertrend(h, low, c, _rma(true_range, 10))

    up, down = h - _shift(h, fill=h[0]), _shift(low, fill=low[0]) - low
    pdm = np.where((up > down) & (up > 0), up, 0)
    mdm = np.where((down > up) & (down > 0), down, 0)
    pdi = 100 * _rma(pdm, 14) / np.maximum(atr, 1e-12)
    mdi = 100 * _rma(mdm, 14) / np.maximum(atr, 1e-12)
    result["pdi"], result["mdi"] = pdi, mdi
    result["adx"] = _rma(100 * np.abs(pdi - mdi) / np.maximum(pdi + mdi, 1e-12), 14)

    ranges = h - low
    result["nr7"] = ranges <= pd.Series(ranges).rolling(7).min().to_numpy()
    result["inside"] = (h < _shift(h)) & (low > _shift(low))
    result["roc63"] = series.pct_change(63, fill_method=None).to_numpy() * 100
    result["roc126"] = series.pct_change(126, fill_method=None).to_numpy() * 100
    result["gap"] = (o / _shift(c) - 1) * 100

    body = np.abs(c - o)
    result["bull_engulf"] = (
        (c > o) & (_shift(c) < _shift(o)) & (c >= _shift(o)) & (o <= _shift(c))
    )
    result["hammer"] = (
        (np.minimum(o, c) - low >= 2 * body)
        & (h - np.maximum(o, c) <= 0.3 * np.maximum(ranges, 1e-9))
    )
    result["uptrend"] = (c > result["sma200"]) & (result["sma50"] > result["sma200"]) & (
        result["ema20"] > result["sma50"]
    )

    benchmark_close = _benchmark_close(benchmark, frame.index)
    benchmark_series = pd.Series(benchmark_close)
    benchmark_roc = benchmark_series.pct_change(63, fill_method=None).to_numpy() * 100
    result["rs63"] = result["roc63"] - benchmark_roc
    return result


def _strategy_results(f: dict[str, np.ndarray]) -> dict[str, tuple[np.ndarray, np.ndarray]]:
    c, o, h, low, atr = (f[key] for key in ("c", "o", "h", "l", "atr"))
    uptrend = f["uptrend"]
    prev_low = _shift(low)
    hh10 = _shift(pd.Series(h).rolling(10).max().to_numpy())
    fl10 = _shift(pd.Series(low).rolling(10).min().to_numpy())
    flag_high = _shift(pd.Series(h).rolling(5).max().to_numpy())
    flag_low = _shift(pd.Series(low).rolling(5).min().to_numpy())

    signals: dict[str, tuple[np.ndarray, np.ndarray]] = {}

    def add(name: str, condition: Any, stop: Any) -> None:
        signals[name] = (_truth(condition), np.asarray(stop, dtype=float))

    add(STRATEGIES[0], (c > f["hh20"]) & uptrend, c - 2 * atr)
    add(STRATEGIES[1], (c > f["hh55"]) & uptrend, c - 2.5 * atr)
    add(STRATEGIES[2], (c > f["hh252"]) & _truth(f["v"] > 1.5 * f["vavg"]), c - 2.5 * atr)
    touch20 = (low <= f["ema20"]) & (c > f["ema20"]) & (c > o)
    add(STRATEGIES[3], touch20 & uptrend, np.fmin(low, prev_low) - 0.5 * atr)
    touch50 = (low <= f["sma50"] * 1.01) & (c > f["sma50"]) & (c > o)
    add(
        STRATEGIES[4],
        touch50 & (c > f["sma200"]) & (f["sma50"] > f["sma200"]),
        low - 0.5 * atr,
    )
    add(STRATEGIES[5], _truth(f["rsi2"] < 10) & _truth(c > f["sma200"]), c - 2.5 * atr)
    three_down = (c < _shift(c)) & (_shift(c) < _shift(c, 2)) & (_shift(c, 2) < _shift(c, 3))
    add(STRATEGIES[6], three_down & uptrend, c - 2.5 * atr)
    add(STRATEGIES[7], _truth(c < f["bbl"]) & _truth(c > f["sma200"]), c - 2.5 * atr)
    tight = _truth(_shift(f["bbw"]) <= _shift(f["bbw_min"]) * 1.1)
    add(STRATEGIES[8], tight & _truth(c > f["bbu"]) & _truth(c > f["sma200"]), f["sma20"] - 0.5 * atr)
    was_nr7 = _shift(f["nr7"].astype(float), fill=0) > 0
    add(STRATEGIES[9], was_nr7 & _truth(c > _shift(h)) & uptrend, prev_low - 0.3 * atr)
    was_inside = _shift(f["inside"].astype(float), fill=0) > 0
    add(STRATEGIES[10], was_inside & _truth(c > _shift(h, 2)) & uptrend, prev_low - 0.3 * atr)
    pole = (_shift(c, 5) / _shift(c, 15) - 1) * 100
    flag = _truth(pole > 12) & _truth((flag_high - flag_low) < 2 * atr) & _truth(c > flag_high)
    add(STRATEGIES[11], flag & _truth(c > f["sma50"]), flag_low - 0.3 * atr)
    ema_cross = _truth(f["ema20"] > f["sma50"]) & _truth(_shift(f["ema20"]) <= _shift(f["sma50"]))
    add(STRATEGIES[12], ema_cross & _truth(c > f["sma200"]), c - 2.5 * atr)
    golden_cross = _truth(f["sma50"] > f["sma200"]) & _truth(_shift(f["sma50"]) <= _shift(f["sma200"]))
    add(STRATEGIES[13], golden_cross, c - 3 * atr)
    macd_cross = _truth(f["macd"] > f["macds"]) & _truth(_shift(f["macd"]) <= _shift(f["macds"]))
    add(STRATEGIES[14], macd_cross & _truth(f["macd"] > 0) & uptrend, c - 2.5 * atr)
    add(STRATEGIES[15], (f["st"] > 0) & (_shift(f["st"]) < 0) & _truth(c > f["sma200"]), f["stl"])
    strong = _truth(f["adx"] > 25) & _truth(f["pdi"] > f["mdi"])
    ema10_cross = _truth(c > f["ema10"]) & _truth(_shift(c) <= _shift(f["ema10"]))
    add(STRATEGIES[16], strong & ema10_cross & uptrend, f["ll10"] - 0.3 * atr)
    near_ema = _truth(low <= f["ema20"] * 1.01)
    add(STRATEGIES[17], f["bull_engulf"] & near_ema & uptrend, np.fmin(low, prev_low) - 0.3 * atr)
    near_ma = _truth(low <= f["sma50"] * 1.01) | _truth(low <= f["ema20"])
    add(STRATEGIES[18], f["hammer"] & near_ma & uptrend, low - 0.3 * atr)
    down_volume = np.where(c < _shift(c), f["v"], 0)
    max_down_volume = _shift(pd.Series(down_volume).rolling(10).max().to_numpy())
    pocket = (
        _truth(c > _shift(c))
        & _truth(f["v"] > max_down_volume)
        & _truth(c > f["ema10"])
        & uptrend
        & _truth(low <= f["sma50"] * 1.05)
    )
    add(STRATEGIES[19], pocket, c - 2 * atr)
    gap_go = (
        _truth(f["gap"] > 3)
        & _truth(f["v"] > 2.5 * f["vavg"])
        & _truth(c > o)
        & _truth(c > f["sma50"])
    )
    add(STRATEGIES[20], gap_go, low - 0.3 * atr)
    range10 = _shift(pd.Series(h).rolling(10).max().to_numpy()) - _shift(
        pd.Series(low).rolling(10).min().to_numpy()
    )
    vcp = (
        _truth(range10 < 3.6 * atr)
        & _truth(c >= 0.92 * f["hh252"])
        & _truth(c > hh10)
        & uptrend
        & _truth(f["v"] > 1.3 * f["vavg"])
    )
    add(STRATEGIES[21], vcp, fl10 - 0.3 * atr)
    rs_dip = ema10_cross & _truth(f["rs63"] > 15) & uptrend
    add(STRATEGIES[22], rs_dip, f["ll10"] - 0.3 * atr)
    return signals


def generate_signals(
    ohlcv: pd.DataFrame,
    benchmark: pd.DataFrame | pd.Series | None = None,
) -> pd.DataFrame:
    """Return one boolean column per strategy, indexed by signal-day close.

    Signals use data through that day's close only; a backtest enters no earlier
    than the following session's open. A benchmark close series is optional and
    enables the relative-strength strategy. Histories shorter than 260 bars
    return all-False signals and ``frame.attrs["status"] == "insufficient_history"``.
    """
    frame = _clean_ohlcv(ohlcv)
    signals = pd.DataFrame(False, index=frame.index, columns=STRATEGIES, dtype=bool)
    signals.attrs["status"] = "empty" if frame.empty else "ok"
    if frame.empty or len(frame) < MIN_HISTORY_BARS:
        if not frame.empty:
            signals.attrs["status"] = "insufficient_history"
        return signals

    if benchmark is not None:
        benchmark = _clean_ohlcv(benchmark, "benchmark") if isinstance(benchmark, pd.DataFrame) else benchmark
    feature_values = _features(frame, benchmark)
    for name, (condition, _) in _strategy_results(feature_values).items():
        signals[name] = condition
    signals.attrs["status"] = "ok"
    return signals


def _date_string(value: Any) -> str:
    return pd.Timestamp(value).date().isoformat()


def generate_setups(
    ohlcv: pd.DataFrame,
    benchmark: pd.DataFrame | pd.Series | None = None,
) -> pd.DataFrame:
    """Return one row per setup with its close and suggested initial stop."""
    frame = _clean_ohlcv(ohlcv)
    columns = ("signal_date", "strategy", "close", "stop_price")
    if frame.empty or len(frame) < MIN_HISTORY_BARS:
        return pd.DataFrame(columns=columns)
    if isinstance(benchmark, pd.DataFrame):
        benchmark = _clean_ohlcv(benchmark, "benchmark")
    f = _features(frame, benchmark)
    output = []
    for name, (condition, stops) in _strategy_results(f).items():
        for i in np.flatnonzero(condition):
            if np.isfinite(stops[i]):
                output.append(
                    {
                        "signal_date": _date_string(frame.index[i]),
                        "strategy": name,
                        "close": float(f["c"][i]),
                        "stop_price": float(stops[i]),
                    }
                )
    return pd.DataFrame(output, columns=columns)


def _number(value: float, digits: int = 4) -> float | None:
    if not np.isfinite(value):
        return None
    return round(float(value), digits)


def _summarize_trades(trades: list[dict[str, Any]]) -> dict[str, Any]:
    returns = np.asarray([trade["net_return_pct"] / 100 for trade in trades], dtype=float)
    winners = returns[returns > 0]
    losers = returns[returns < 0]
    equity = np.cumprod(1 + returns) if len(returns) else np.array([], dtype=float)
    if len(equity):
        drawdown = equity / np.maximum.accumulate(np.r_[1.0, equity])[1:] - 1
        total_return = (equity[-1] - 1) * 100
        max_drawdown = float(np.min(drawdown) * 100)
    else:
        total_return = max_drawdown = 0.0
    profit_factor = float(winners.sum() / abs(losers.sum())) if len(losers) else None
    return {
        "trade_count": len(trades),
        "win_rate_pct": _number(100 * len(winners) / len(trades)) if trades else 0.0,
        "average_net_return_pct": _number(float(returns.mean() * 100)) if trades else 0.0,
        "total_compounded_net_return_pct": _number(total_return),
        "average_r_multiple": _number(float(np.mean([trade["r_multiple"] for trade in trades]))) if trades else 0.0,
        "average_holding_days": _number(float(np.mean([trade["holding_days"] for trade in trades]))) if trades else 0.0,
        "max_drawdown_pct": _number(max_drawdown),
        "profit_factor": _number(profit_factor) if profit_factor is not None else None,
    }


def backtest(
    ohlcv: pd.DataFrame,
    benchmark: pd.DataFrame | pd.Series | None = None,
    *,
    hold_days: int = 20,
    target_r: float | None = 2.0,
    cost_fraction: float = DEFAULT_COST_FRACTION,
    max_risk_pct: float = 0.25,
) -> dict[str, Any]:
    """Backtest each strategy independently and return JSON-ready summaries/trades.

    A signal at a close enters at the next available open. Stops are fixed from
    the signal bar; a gap through a stop fills at the open. A target is optional,
    and when stop and target both trade within a bar, the conservative stop wins.
    Round-trip costs are a fraction of entry notional and default to the reference
    Swing Lab's approximate delivery-cost estimate.
    """
    if isinstance(hold_days, bool) or not isinstance(hold_days, int) or hold_days < 1:
        raise ValueError("hold_days must be a positive integer")
    if target_r is not None and (not np.isfinite(target_r) or target_r <= 0):
        raise ValueError("target_r must be positive or None")
    if not np.isfinite(cost_fraction) or cost_fraction < 0:
        raise ValueError("cost_fraction must be finite and non-negative")
    if not np.isfinite(max_risk_pct) or max_risk_pct <= 0:
        raise ValueError("max_risk_pct must be finite and positive")

    frame = _clean_ohlcv(ohlcv)
    signals = generate_signals(frame, benchmark)
    counts = {name: int(signals[name].sum()) for name in STRATEGIES}
    if frame.empty or len(frame) < MIN_HISTORY_BARS:
        status = "empty" if frame.empty else "insufficient_history"
        return {
            "status": status,
            "bars": len(frame),
            "minimum_history_bars": MIN_HISTORY_BARS,
            "strategy_count": len(STRATEGIES),
            "strategies": list(STRATEGIES),
            "signal_counts": counts,
            "summary": {name: _summarize_trades([]) for name in STRATEGIES},
            "trades": [],
        }

    if benchmark is not None and isinstance(benchmark, pd.DataFrame):
        benchmark = _clean_ohlcv(benchmark, "benchmark")
    feature_values = _features(frame, benchmark)
    strategy_data = _strategy_results(feature_values)
    o, h, low, c = (frame[key].to_numpy(dtype=float) for key in ("open", "high", "low", "close"))
    trades_by_strategy: dict[str, list[dict[str, Any]]] = {name: [] for name in STRATEGIES}

    for name in STRATEGIES:
        condition, stops = strategy_data[name]
        busy_until = -1
        for signal_idx in np.flatnonzero(condition):
            entry_idx = int(signal_idx) + 1
            if entry_idx >= len(frame) or entry_idx <= busy_until or not np.isfinite(stops[signal_idx]):
                continue
            entry = o[entry_idx]
            stop = float(stops[signal_idx])
            risk = entry - stop
            if risk <= 0 or risk / entry > max_risk_pct:
                continue
            target = entry + target_r * risk if target_r is not None else None
            last_idx = min(len(frame), entry_idx + hold_days) - 1
            exit_idx, exit_price, exit_reason = last_idx, c[last_idx], "time"

            for bar_idx in range(entry_idx, last_idx + 1):
                if bar_idx > entry_idx and o[bar_idx] <= stop:
                    exit_idx, exit_price, exit_reason = bar_idx, o[bar_idx], "stop_gap"
                    break
                if low[bar_idx] <= stop:
                    exit_idx, exit_price, exit_reason = bar_idx, stop, "stop"
                    break
                if target is not None and bar_idx > entry_idx and o[bar_idx] >= target:
                    exit_idx, exit_price, exit_reason = bar_idx, o[bar_idx], "target_gap"
                    break
                if target is not None and h[bar_idx] >= target:
                    exit_idx, exit_price, exit_reason = bar_idx, target, "target"
                    break

            gross_return = exit_price / entry - 1
            net_return = gross_return - cost_fraction
            trades_by_strategy[name].append(
                {
                    "strategy": name,
                    "signal_date": _date_string(frame.index[signal_idx]),
                    "entry_date": _date_string(frame.index[entry_idx]),
                    "exit_date": _date_string(frame.index[exit_idx]),
                    "entry_price": _number(entry, 6),
                    "exit_price": _number(float(exit_price), 6),
                    "stop_price": _number(stop, 6),
                    "target_price": _number(target, 6) if target is not None else None,
                    "holding_days": exit_idx - entry_idx + 1,
                    "exit_reason": exit_reason,
                    "gross_return_pct": _number(gross_return * 100),
                    "net_return_pct": _number(net_return * 100),
                    "r_multiple": _number(net_return * entry / risk),
                }
            )
            busy_until = exit_idx

    all_trades = [trade for name in STRATEGIES for trade in trades_by_strategy[name]]
    all_trades.sort(key=lambda trade: (trade["entry_date"], trade["strategy"]))
    return {
        "status": "ok",
        "bars": len(frame),
        "minimum_history_bars": MIN_HISTORY_BARS,
        "strategy_count": len(STRATEGIES),
        "strategies": list(STRATEGIES),
        "signal_counts": counts,
        "summary": {name: _summarize_trades(trades_by_strategy[name]) for name in STRATEGIES},
        "trades": all_trades,
    }
