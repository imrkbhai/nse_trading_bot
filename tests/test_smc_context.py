import unittest

import pandas as pd

from fno.smc_context import summarize_smc_context


def ohlc(rows):
    return pd.DataFrame(rows, columns=["open", "high", "low", "close"])


class SmartMoneyContextTests(unittest.TestCase):
    def test_fvg_appears_only_after_its_third_candle_closes(self):
        bars = ohlc([
            (100, 101, 99, 100),
            (100, 105, 100, 104),
            (104, 108, 106, 107),
        ])

        self.assertNotIn("Bullish FVG", summarize_smc_context(bars.iloc[:2]))
        self.assertIn("Bullish FVG 101.00-106.00", summarize_smc_context(bars))

    def test_break_uses_a_confirmed_swing_and_reports_bos(self):
        bars = ohlc([
            (9, 10, 8, 9),
            (10, 11, 9, 10),
            (11, 12, 10, 11),
            (10, 11, 9, 10),
            (9, 10, 8, 9),
            (10, 11, 9, 10),
            (12, 13, 10, 13),
        ])

        self.assertNotIn("Bullish BOS", summarize_smc_context(bars.iloc[:-1], swing_bars=1))
        self.assertIn("Bullish BOS at 12.00", summarize_smc_context(bars, swing_bars=1))

    def test_rejection_above_confirmed_swing_reports_liquidity_sweep(self):
        bars = ohlc([
            (9, 10, 8, 9),
            (10, 11, 9, 10),
            (11, 12, 10, 11),
            (10, 11, 9, 10),
            (9, 10, 8, 9),
            (10, 11, 9, 10),
            (11, 13, 10, 11),
        ])

        self.assertIn("buy-side liquidity swept at 12.00",
                      summarize_smc_context(bars, swing_bars=1))

    def test_opposite_structure_break_is_choch(self):
        bars = ohlc([
            (9, 10, 8, 9),
            (10, 11, 9, 10),
            (11, 12, 10, 11),
            (10, 11, 9, 10),
            (9, 10, 8, 9),
            (10, 11, 9, 10),
            (12, 13, 10, 13),
            (12, 14, 8, 12),
            (11, 12, 9, 11),
            (8, 11, 7, 7),
        ])

        self.assertIn("Bearish CHoCH at 8.00",
                      summarize_smc_context(bars, swing_bars=1))


if __name__ == "__main__":
    unittest.main()
