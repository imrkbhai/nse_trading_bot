import unittest
from unittest import mock
from datetime import date, datetime, time, timedelta

import pandas as pd

from strategies import pine_port
from tools import pdh_breakout
from tools.pdh_breakout import PdhParams, htf_sma, scan

PRIOR = [date(2026, 11, 2), date(2026, 11, 3), date(2026, 11, 4), date(2026, 11, 5), date(2026, 11, 6)]
TODAY = date(2026, 11, 9)
BARS = 75   # 09:15 .. 15:25


def flat(c):
    return (c, c + 0.1, c - 0.1, c)


def frame(prior_levels, today):
    """Prior days are flat at each level (high = level + 0.1); ``today`` maps bar index -> (o, h, l, c)."""
    rows, idx = [], []
    for d, level in zip(PRIOR, prior_levels):
        for i in range(BARS):
            idx.append(datetime.combine(d, time(9, 15)) + timedelta(minutes=5 * i))
            rows.append(flat(level))
    last = flat(104.0)
    for i in range(BARS):
        last = today.get(i, last if i else flat(104.0))
        idx.append(datetime.combine(TODAY, time(9, 15)) + timedelta(minutes=5 * i))
        rows.append(last)
    df = pd.DataFrame(rows, columns=["open", "high", "low", "close"], index=pd.DatetimeIndex(idx))
    df["volume"] = 1000.0
    return df


UP = [100, 101, 102, 103, 104]          # PDH = 104.1
BREAKOUT = {6: (104.0, 104.6, 104.0, 104.5)}            # closes above PDH: trigger 104.65, LOD 103.9
FILL = {7: (104.5, 104.8, 104.4, 104.7)}                # trades through the buy-stop
T1_BAR = {8: (104.7, 105.5, 104.6, 105.3)}              # 1R = 104.65 + 0.75 = 105.40
P = PdhParams(capital=100_000, risk_pct=1.0, max_leverage=10, cost_pct=0.0)


def run(today, params=P, levels=UP):
    """Setups / trades on TODAY only (the rising prior days gap over their own PDHs too)."""
    setups, trades, rejected = scan(frame(levels, today), params)
    return ([s for s in setups if s.breakout_time.date() == TODAY],
            [t for t in trades if t.entry_time.date() == TODAY], rejected)


class SetupTests(unittest.TestCase):
    def test_breakout_arms_buy_stop_above_candle_with_lod_stop_and_1pct_size(self):
        setups, trades, _ = run({**BREAKOUT})
        self.assertEqual((len(setups), len(trades)), (1, 0))
        s = setups[0]
        self.assertEqual(s.breakout_time, datetime(2026, 11, 9, 9, 45))
        self.assertEqual((s.trigger, s.stop, s.target, s.pdh), (104.65, 103.9, 105.4, 104.1))
        self.assertEqual(s.qty, 1333)                     # floor(1000 / 0.75)

    def test_rejected_below_higher_timeframe_smas(self):
        setups, trades, rejected = run({**BREAKOUT}, levels=[108, 107, 106, 105, 104])
        self.assertEqual((setups, trades, rejected), ([], [], 1))

    def test_notional_capped_by_leverage(self):
        setups, _, _ = run({**BREAKOUT}, PdhParams(capital=100_000, max_leverage=1.0, cost_pct=0))
        self.assertEqual(setups[0].qty, 955)              # floor(100000 / 104.65), risk now < 1 %

    def test_order_cancelled_when_day_low_breaks_before_fill(self):
        _, trades, _ = run({**BREAKOUT, 7: (104.4, 104.5, 103.8, 104.0)})
        self.assertEqual(trades, [])

    def test_higher_timeframe_sma_uses_completed_bars_only(self):
        sma = htf_sma(frame(UP, {}), 60, 20)
        self.assertTrue(pd.isna(sma.iloc[0]))
        at = lambda hh, mm: sma[datetime(2026, 11, 9, hh, mm)]
        # the 09:15-10:15 hour only counts once the 10:10 candle has closed
        self.assertEqual(at(10, 0), at(10, 5))
        self.assertNotEqual(at(10, 5), at(10, 10))


class ExitTests(unittest.TestCase):
    def test_stop_at_day_low_loses_1r(self):
        _, trades, _ = run({**BREAKOUT, **FILL, 8: (104.6, 104.7, 103.8, 103.9)})
        t = trades[0]
        self.assertEqual((t.entry, t.outcome), (104.65, "SL"))
        self.assertAlmostEqual(t.pnl / t.risk, -1.0)

    def test_half_at_1r_then_breakeven(self):
        _, trades, _ = run({**BREAKOUT, **FILL, **T1_BAR, 9: (105.0, 105.1, 104.6, 104.8)})
        t = trades[0]
        self.assertEqual(t.outcome, "T1 + BE")
        self.assertEqual([(q, px, why) for _, q, px, why in t.exits], [(666, 105.4, "T1"), (667, 104.65, "BE")])
        self.assertAlmostEqual(t.pnl, 666 * 0.75)

    def test_rest_exits_on_close_below_vwap(self):
        held = {i: flat(106.0) for i in range(9, 41)}
        _, trades, _ = run({**BREAKOUT, **FILL, **T1_BAR, **held, 41: (106.0, 106.0, 104.9, 105.0)})
        t = trades[0]
        self.assertEqual(t.outcome, "T1 + VWAP")
        self.assertEqual(t.exits[-1][1:], (667, 105.0, "VWAP"))
        self.assertAlmostEqual(t.pnl, 666 * 0.75 + 667 * 0.35)

    def test_time_mode_holds_to_three_pm(self):
        held = {i: flat(106.0) for i in range(9, BARS)}
        held[41] = (106.0, 106.0, 104.9, 105.0)            # below VWAP, ignored in time mode
        p = PdhParams(capital=100_000, max_leverage=10, cost_pct=0, trail="time")
        _, trades, _ = run({**BREAKOUT, **FILL, **T1_BAR, **held}, p)
        t = trades[0]
        self.assertEqual(t.outcome, "T1 + 15:00")
        self.assertEqual(t.exits[-1][0], datetime(2026, 11, 9, 15, 0))

    def test_one_trade_per_day(self):
        again = {20: flat(104.0), 21: (104.0, 104.6, 104.0, 104.5), 22: (104.5, 104.8, 104.4, 104.7)}
        _, trades, _ = run({**BREAKOUT, **FILL, 8: (104.6, 104.7, 103.8, 103.9), **again})
        self.assertEqual(len(trades), 1)


class IntegrationTests(unittest.TestCase):
    def test_pdl_short_is_the_exact_mirror_of_the_long_rules(self):
        import importlib.util
        from pathlib import Path

        spec = importlib.util.spec_from_file_location(
            "intraday_backtest", Path(__file__).resolve().parent.parent / "tools" / "intraday_backtest.py")
        bt = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(bt)
        long_df = frame(UP, {**BREAKOUT, **FILL, **T1_BAR, 9: (105.0, 105.1, 104.6, 104.8)})
        # Reflect every price around 200: rising days become falling ones and the PDH break a PDL break.
        short_df = pd.DataFrame({"open": 200 - long_df["open"], "high": 200 - long_df["low"],
                                 "low": 200 - long_df["high"], "close": 200 - long_df["close"],
                                 "volume": long_df["volume"]}, index=long_df.index)
        longs = [t for t in bt.pdh_trades(long_df, "X", short=False) if t["entry_time"].startswith("2026-11-09")]
        shorts = [t for t in bt.pdh_trades(short_df, "X", short=True) if t["entry_time"].startswith("2026-11-09")]
        self.assertEqual(len(longs), 1)
        self.assertEqual(len(shorts), 1)
        self.assertEqual(shorts[0]["side"], "SELL")
        self.assertEqual((shorts[0]["entry"], shorts[0]["stop"]), (round(200 - 104.65, 2), round(200 - 103.9, 2)))
        self.assertEqual(shorts[0]["outcome"], longs[0]["outcome"])
        # Costs scale with price and the cash cap sizes differently at 95 vs 105, so compare cost-free R:
        # half at 1R then breakeven is +0.5R either way (up to share rounding).
        bt.COST_PCT = 0.0
        long_r = [t for t in bt.pdh_trades(long_df, "X", short=False) if t["entry_time"].startswith("2026-11-09")][0]["r"]
        short_r = [t for t in bt.pdh_trades(short_df, "X", short=True) if t["entry_time"].startswith("2026-11-09")][0]["r"]
        self.assertAlmostEqual(long_r, 0.5, places=2)
        self.assertAlmostEqual(short_r, 0.5, places=2)
        self.assertEqual(bt.pdh_trades(long_df, "X", short=True), [])   # a rising market has no PDL break today

    def test_scanner_signal_on_breakout_candle(self):
        df = frame(UP, {**BREAKOUT})
        with mock.patch.dict(pine_port._GENERATORS, {"pdh": pdh_breakout.signals}):   # archived; not a live strategy
            sigs = pine_port.latest_signals(df.loc[:datetime(2026, 11, 9, 9, 45)], ["pdh"], datetime(2026, 11, 9, 9, 51))
        self.assertEqual(len(sigs), 1)
        self.assertEqual((sigs[0].side, sigs[0].entry, sigs[0].stop), ("BUY", 104.65, 103.9))

if __name__ == "__main__":
    unittest.main()
