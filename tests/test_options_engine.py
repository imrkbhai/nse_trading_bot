import unittest
from datetime import datetime
from types import SimpleNamespace

import pandas as pd
import pytz

from fno.options_engine import OptionsEngine, entry_confidence

IST = pytz.timezone("Asia/Kolkata")


def candles(rows):
    """rows: [(high, low, close) or (open, high, low, close), ...] as today's 10:00, 10:05, ... IST 5-min bars."""
    rows = [r if len(r) == 4 else (r[2], *r) for r in rows]
    today = datetime.now(IST).date()
    idx = pd.DatetimeIndex([IST.localize(datetime(today.year, today.month, today.day, 10, 5 * i))
                            for i in range(len(rows))])
    return pd.DataFrame({"open": [r[0] for r in rows], "high": [r[1] for r in rows],
                         "low": [r[2] for r in rows], "close": [r[3] for r in rows],
                         "volume": [1000.0] * len(rows)}, index=idx)


class EntryRuleTests(unittest.TestCase):
    def test_buy_ce_does_not_require_close_above_ce_poc(self):
        spot = candles([(24300, 23800, 23800), (24000, 23980, 24000)])   # close 24000 < ORB mid 24050, > VWAP
        ce = candles([(200, 80, 100), (160, 130, 135)])                  # CE close above VWAP but below POC 140
        pe = candles([(105, 95, 100), (85, 78, 80)])
        sigs = OptionsEngine(SimpleNamespace()).update(ce, pe, spot)
        buy = [s for s in sigs if s.signal_type == "BUY_CE"]
        self.assertEqual(len(buy), 1)
        self.assertEqual(buy[0].poc, 140.0)
        self.assertEqual((buy[0].ce_poc, buy[0].pe_poc), (140.0, 100.0))
        self.assertFalse(any("ORB" in r for r in buy[0].reasons))
        self.assertFalse(any("POC" in r for r in buy[0].reasons))
        self.assertTrue(any("CE EMA 20" in r for r in buy[0].reasons))
        self.assertTrue(any("Spot EMA 20" in r for r in buy[0].reasons))
        self.assertTrue(any("NIFTY SMC context:" in r for r in buy[0].reasons))

    def test_buy_pe_does_not_require_close_above_pe_poc(self):
        spot = candles([(24000, 23500, 24000), (23820, 23800, 23800)])   # close below VWAP, above ORB mid
        ce = candles([(200, 100, 150), (115, 105, 110)])                 # CE POC 150
        pe = candles([(180, 20, 30), (160, 40, 90)])                     # PE close above VWAP but below POC 100
        sigs = OptionsEngine(SimpleNamespace()).update(ce, pe, spot)
        self.assertEqual([s.signal_type for s in sigs], ["BUY_PE"])
        self.assertEqual(sigs[0].poc, 100.0)
        self.assertFalse(any("POC" in r for r in sigs[0].reasons))

    def test_no_entry_below_spot_vwap_for_ce(self):
        spot = candles([(24300, 23800, 24300), (23900, 23850, 23850)])   # close below spot VWAP
        ce = candles([(110, 90, 95), (121, 115, 120)])
        pe = candles([(105, 95, 100), (85, 78, 80)])
        sigs = OptionsEngine(SimpleNamespace()).update(ce, pe, spot)
        self.assertFalse(any(s.signal_type == "BUY_CE" for s in sigs))

    def test_no_entry_when_spot_is_above_vwap_but_below_ema20(self):
        spot = candles([(24300, 23000, 24300), (24120, 24080, 24100)])
        ce = candles([(110, 90, 95), (121, 115, 120)])
        pe = candles([(105, 95, 100), (85, 78, 80)])
        sigs = OptionsEngine(SimpleNamespace()).update(ce, pe, spot)
        self.assertFalse(any(s.signal_type == "BUY_CE" for s in sigs))

    def test_no_entry_when_ce_is_above_vwap_but_below_ema20(self):
        spot = candles([(24300, 23800, 23800), (24000, 23980, 24000)])
        ce = candles([(120, 0, 120), (111, 110, 110)])
        pe = candles([(105, 95, 100), (85, 78, 80)])
        sigs = OptionsEngine(SimpleNamespace()).update(ce, pe, spot)
        self.assertFalse(any(s.signal_type == "BUY_CE" for s in sigs))

    def test_no_pe_entry_when_pe_is_above_vwap_but_below_ema20(self):
        spot = candles([(24000, 23500, 24000), (23820, 23800, 23800)])
        ce = candles([(200, 100, 150), (115, 105, 110)])
        pe = candles([(120, 0, 120), (111, 110, 110)])                   # above VWAP (~84), below EMA 20 (~119)
        sigs = OptionsEngine(SimpleNamespace()).update(ce, pe, spot)
        self.assertFalse(any(s.signal_type == "BUY_PE" for s in sigs))

    def test_entry_carries_graded_confidence(self):
        spot = candles([(24300, 23800, 23800), (24000, 23980, 24000)])
        ce = candles([(110, 90, 95), (121, 115, 120)])
        pe = candles([(105, 95, 100), (85, 78, 80)])
        buy = OptionsEngine(SimpleNamespace()).update(ce, pe, spot)[0]
        self.assertTrue(50 <= buy.confidence <= 100)
        self.assertTrue(buy.reasons[-1].startswith(f"Confidence {buy.confidence:.0f} = base 50"))


class EntryConfidenceTests(unittest.TestCase):
    def test_weak_setup_scores_near_base_without_poc(self):
        # NIFTY 1 ATR from VWAP (late), premium 12% over its VWAP (stretched)
        score, _ = entry_confidence(112, 100, 24020, 24000, 20)
        self.assertLess(score, 55)

    def test_strong_fresh_setup_scores_full(self):
        # NIFTY just crossed VWAP, premium 3% over its VWAP
        score, why = entry_confidence(110, 110 / 1.03, 24002, 24000, 20)
        self.assertEqual(score, 100.0)
        self.assertNotIn("POC", why)

    def test_parts_are_capped_and_linear(self):
        # NIFTY 0.625 ATR away -> 12.5 of 25; 7.5% over VWAP -> 12.5 of 25
        score, _ = entry_confidence(107.5, 100, 24012.5, 24000, 20)
        self.assertAlmostEqual(score, 50 + 12.5 + 12.5, places=1)

    def test_missing_levels_do_not_crash(self):
        self.assertEqual(entry_confidence(100, 0, 24000, 24000, 0)[0], 75.0)


class StopRuleTests(unittest.TestCase):
    # Bar 1 enters CE at 120: SL = entry - 20 = 100; T1 150, T2 170.
    CE_ENTRY = [(110, 90, 95), (121, 115, 120)]

    def test_default_targets_and_stop_match_point_plan(self):
        engine = OptionsEngine(SimpleNamespace())
        self.assertEqual(engine._targets(100, 10), (130, 150))
        self.assertEqual(engine._initial_sl(100), 80)

    def run_bars(self, ce_after_entry, cfg=None):
        n = 2 + len(ce_after_entry)
        spot = candles([(24300, 23800, 23800)] + [(24010, 23990, 24000)] * (n - 1))
        pe = candles([(105, 95, 100)] + [(85, 78, 80)] * (n - 1))
        ce = candles(self.CE_ENTRY + ce_after_entry)
        engine = OptionsEngine(cfg or SimpleNamespace())
        sigs = []
        for i in range(2, n + 1):
            sigs.extend(engine.update(ce.iloc[:i], pe.iloc[:i], spot.iloc[:i]))
        return sigs

    def test_initial_stop_is_entry_minus_20(self):
        buy = self.run_bars([])[0]
        self.assertEqual((buy.signal_type, buy.ce_entry, buy.sl_price), ("BUY_CE", 120.0, 100.0))

    def test_premium_stop_exits_full_quantity(self):
        sigs = self.run_bars([(119, 119, 110, 112), (105, 106, 95, 97)])
        self.assertEqual([s.signal_type for s in sigs], ["BUY_CE", "CE_SL"])
        self.assertEqual((sigs[-1].exit_price, sigs[-1].pnl_pts), (100.0, -20.0))

    def test_gap_through_stop_fills_at_open(self):
        sl = self.run_bars([(98, 99, 95, 96)])[-1]
        self.assertEqual((sl.exit_price, sl.pnl_pts), (98.0, -22.0))

    def test_new_entry_signal_after_sl_trades_again(self):
        sigs = self.run_bars([(105, 106, 95, 97), (98, 125, 97, 122)])
        self.assertEqual([s.signal_type for s in sigs], ["BUY_CE", "CE_SL", "BUY_CE"])
        self.assertEqual((sigs[-1].ce_entry, sigs[-1].sl_price), (122.0, 102.0))

    def test_crossover_mode_waits_for_signal_to_turn_off_and_on_again(self):
        sigs = self.run_bars([(105, 119, 99, 118), (118, 121, 117, 119)],   # SL hit but setup still holds
                             SimpleNamespace(FNO_ENTRY_MODE="cross"))
        self.assertEqual([s.signal_type for s in sigs], ["BUY_CE", "CE_SL"])

    def test_hold_mode_reenters_on_the_candle_after_sl_while_setup_holds(self):
        sigs = self.run_bars([(105, 119, 99, 118), (118, 121, 117, 119)])
        self.assertEqual([s.signal_type for s in sigs], ["BUY_CE", "CE_SL", "BUY_CE"])
        self.assertNotEqual(sigs[1].time, sigs[2].time)   # not on the SL candle itself

    def test_daily_trade_cap(self):
        bars = [(105, 119, 99, 118), (118, 121, 117, 119), (118, 119, 98, 118), (118, 121, 117, 119)]
        self.assertEqual([s.signal_type for s in self.run_bars(bars)],
                         ["BUY_CE", "CE_SL", "BUY_CE", "CE_SL"])          # default cap: 2 entries a day
        uncapped = self.run_bars(bars, SimpleNamespace(FNO_MAX_TRADES_DAY=0))
        self.assertEqual([s.signal_type for s in uncapped].count("BUY_CE"), 3)

    def test_new_entry_signal_after_t2_trades_again(self):
        sigs = self.run_bars([(121, 175, 120.5, 170), (150, 151, 90, 95), (98, 125, 97, 122)])
        self.assertEqual([s.signal_type for s in sigs], ["BUY_CE", "CE_T1", "CE_T2", "BUY_CE"])

    def test_warm_up_restores_the_days_trades_after_restart(self):
        rows = self.CE_ENTRY + [(105, 106, 95, 97), (98, 125, 97, 122)]   # entry, SL, re-entry
        spot = candles([(24300, 23800, 23800)] + [(24010, 23990, 24000)] * (len(rows) - 1))
        pe = candles([(105, 95, 100)] + [(85, 78, 80)] * (len(rows) - 1))
        ce = candles(rows)
        engine = OptionsEngine(SimpleNamespace())
        engine.warm_up(ce, pe, spot)
        last = engine.update(ce, pe, spot)
        self.assertEqual([s.signal_type for s in last], ["BUY_CE"])   # only the newest bar's signal
        self.assertEqual(engine.get_status()["ce_entry"], 122.0)
        engine.warm_up(ce, pe, spot)                                  # already warm: no replay
        self.assertEqual(engine.update(ce, pe, spot), [])

    def test_t1_books_half_and_keeps_original_stop(self):
        sigs = self.run_bars([(121, 151, 120.5, 150), (138, 139, 119, 125)])
        self.assertEqual([s.signal_type for s in sigs], ["BUY_CE", "CE_T1"])
        t1 = sigs[1]
        self.assertEqual((t1.sl_price, t1.booked_pct, t1.pnl_pts), (100.0, 50.0, 15.0))

    def test_original_stop_exits_remaining_half_after_t1(self):
        sigs = self.run_bars([(121, 151, 120.5, 150), (138, 139, 99, 125)])
        self.assertEqual([s.signal_type for s in sigs], ["BUY_CE", "CE_T1", "CE_SL"])
        self.assertEqual((sigs[-1].exit_price, sigs[-1].sl_price, sigs[-1].pnl_pts),
                         (100.0, 100.0, 5.0))

    def test_no_opposite_entry_after_t1_while_trade_is_open(self):
        ce = candles(self.CE_ENTRY + [(121, 151, 120.5, 150), (150, 151, 149, 150)])
        pe = candles([(105, 95, 100), (85, 78, 80), (85, 78, 80), (95, 85, 90)])
        spot = candles([(24300, 23800, 23800), (24010, 23990, 24000),
                        (24010, 23990, 24000), (23910, 23890, 23900)])
        engine = OptionsEngine(SimpleNamespace())
        sigs = []
        for i in range(2, 5):
            sigs.extend(engine.update(ce.iloc[:i], pe.iloc[:i], spot.iloc[:i]))
        self.assertEqual([s.signal_type for s in sigs], ["BUY_CE", "CE_T1"])

    def test_t1_and_t2_in_one_bar(self):
        sigs = self.run_bars([(121, 175, 120.5, 170)])
        self.assertEqual([s.signal_type for s in sigs], ["BUY_CE", "CE_T1", "CE_T2"])
        self.assertEqual((sigs[-1].exit_price, sigs[-1].pnl_pts), (170.0, 40.0))


if __name__ == "__main__":
    unittest.main()
