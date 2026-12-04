import json

import numpy as np
import pandas as pd
import pytest

from market.market_lab_swing import (
    MIN_HISTORY_BARS,
    STRATEGIES,
    backtest,
    generate_setups,
    generate_signals,
    strategy_names,
)


def rising_bars(size=280):
    dates = pd.bdate_range("2024-01-02", periods=size)
    close = 100 + np.arange(size, dtype=float) * 0.1
    frame = pd.DataFrame(
        {
            "open": close - 0.1,
            "high": close + 0.5,
            "low": close - 0.5,
            "close": close,
            "volume": np.full(size, 100_000.0),
        },
        index=dates,
    )
    if size > 266:
        # A close-confirmed breakout with a stop that remains below the next open.
        frame.iloc[265, frame.columns.get_loc("open")] = close[264]
        frame.iloc[265, frame.columns.get_loc("close")] = 200
        frame.iloc[265, frame.columns.get_loc("high")] = 201
        frame.iloc[265, frame.columns.get_loc("low")] = close[264] - 0.5
        # The next bar reaches both the stop and target; the backtest must choose stop.
        frame.iloc[266, frame.columns.get_loc("open")] = 200
        frame.iloc[266, frame.columns.get_loc("high")] = 300
        frame.iloc[266, frame.columns.get_loc("low")] = 100
        frame.iloc[266, frame.columns.get_loc("close")] = 200
    return frame


def test_exposes_all_23_strategy_columns_and_close_only_signals():
    bars = rising_bars()
    signals = generate_signals(bars)

    assert tuple(signals.columns) == strategy_names() == STRATEGIES
    assert len(STRATEGIES) == 23
    signal_date = bars.index[265]
    assert signals.at[signal_date, "20-day breakout"]
    setups = generate_setups(bars)
    breakout = setups.loc[setups["strategy"] == "20-day breakout"].iloc[0]
    assert breakout["signal_date"] == signal_date.date().isoformat()
    assert breakout["stop_price"] < breakout["close"]

    # Appending later bars cannot revise an earlier close's setup.
    extended = pd.concat(
        [
            bars,
            pd.DataFrame(
                {
                    "open": [200],
                    "high": [205],
                    "low": [195],
                    "close": [202],
                    "volume": [100_000],
                },
                index=[bars.index[-1] + pd.offsets.BDay()],
            ),
        ]
    )
    later_signals = generate_signals(extended)
    assert signals.loc[:signal_date].index.equals(later_signals.loc[:signal_date].index)
    np.testing.assert_array_equal(signals.loc[:signal_date].to_numpy(), later_signals.loc[:signal_date].to_numpy())


def test_backtest_enters_next_open_and_applies_conservative_stop_first():
    bars = rising_bars()
    result = backtest(bars, hold_days=3)

    assert result["status"] == "ok"
    assert result["strategy_count"] == 23
    assert len(result["strategies"]) == 23
    assert result == backtest(bars, hold_days=3)
    json.dumps(result, allow_nan=False)
    trade = next(trade for trade in result["trades"] if trade["strategy"] == "20-day breakout")
    assert trade["signal_date"] == bars.index[265].date().isoformat()
    assert trade["entry_date"] == bars.index[266].date().isoformat()
    assert trade["exit_date"] == trade["entry_date"]
    assert trade["exit_reason"] == "stop"
    assert trade["exit_price"] == trade["stop_price"]
    assert result["summary"]["20-day breakout"]["trade_count"] == 1


def test_empty_and_short_histories_report_status_without_signals():
    empty = pd.DataFrame(columns=["open", "high", "low", "close", "volume"])
    short = rising_bars(MIN_HISTORY_BARS - 1)

    empty_result = backtest(empty)
    short_signals = generate_signals(short)
    short_result = backtest(short)

    assert empty_result["status"] == "empty"
    assert empty_result["trades"] == []
    assert short_signals.attrs["status"] == "insufficient_history"
    assert not short_signals.to_numpy().any()
    assert short_result["status"] == "insufficient_history"
    assert short_result["trades"] == []


def test_invalid_bars_and_backtest_options_fail_clearly():
    invalid = rising_bars()
    invalid.iloc[10, invalid.columns.get_loc("high")] = 1
    with pytest.raises(ValueError, match="invalid OHLCV"):
        generate_signals(invalid)

    with pytest.raises(ValueError, match="hold_days"):
        backtest(rising_bars(), hold_days=0)


def test_relative_strength_signal_requires_aligned_benchmark():
    bars = rising_bars()
    benchmark = pd.Series(
        np.linspace(100, 105, len(bars)),
        index=bars.index,
        name="close",
    )
    with_benchmark = generate_signals(bars, benchmark)
    without_benchmark = generate_signals(bars)

    assert with_benchmark["RS leader dip-buy"].dtype == bool
    assert not without_benchmark["RS leader dip-buy"].any()
