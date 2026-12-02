import unittest
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from unittest import mock

import pandas as pd
import pytz

from dashboard.app import create_app
from fno.gap_strategy import build_plan, run_gap_day, simulate, tick_down, tick_up
from tests.test_fno_replay import CHAIN

IST = pytz.timezone("Asia/Kolkata")
DAY = date(2026, 11, 4)
CFG = SimpleNamespace()
CE = ("NSE:NIFTY26N0923950CE", 153.0, 119.0)   # gap down: CE opens below its previous close
PE = ("NSE:NIFTY26N0923950PE", 100.0, 120.0)   # ...and PE above


def minute_bars(rows, day=DAY):
    """rows: [(open, high, low, close), ...] from 09:15 IST, one per minute."""
    idx = pd.DatetimeIndex([IST.localize(datetime(day.year, day.month, day.day, 9, 15 + i)) for i in range(len(rows))])
    return pd.DataFrame(rows, columns=["open", "high", "low", "close"], index=idx)


class PlanTest(unittest.TestCase):
    def test_ticks(self):
        self.assertEqual((tick_down(109.2), tick_down(92.82), tick_up(131.04)), (109.2, 92.8, 131.05))

    def test_formula_example_and_sizing(self):
        plan = build_plan(DAY, 24000, 23950, CE, PE, CFG)
        self.assertEqual((plan.direction, plan.side, plan.g, plan.l_low), ("DOWN", "CE", 34.0, 109.2))
        self.assertTrue(plan.tradable)
        self.assertEqual((plan.target, plan.stop), (131.05, 92.8))
        # 50k / (109.2 * 65) = 7 lots, but 5k max loss / ((109.2 - 92.8) * 65) = 4 lots
        self.assertEqual((plan.lots, plan.qty), (4, 260))
        self.assertEqual(plan.l_high, 196.8)
        self.assertTrue(plan.l_high_unrealistic)

    def test_gap_up_trades_pe(self):
        plan = build_plan(DAY, 24000, 24050, ("CE", 100, 125), ("PE", 153, 119), CFG)
        self.assertEqual((plan.direction, plan.side, plan.l_low), ("UP", "PE", 109.2))

    def test_skip_rules(self):
        cases = {
            "minimum": (24000, 23980, CE, PE, CFG, False),
            "stale": (24000, 23950, ("CE", 100, 110), PE, CFG, False),
            "≥ open": (24000, 23950, ("CE", 200, 100), PE, CFG, False),
            "≤ 0": (24000, 23950, ("CE", 20, 10), PE, CFG, False),
            "0 lots": (24000, 23950, CE, PE, SimpleNamespace(GAP_MAX_CAPITAL=1000.0), False),
            "KILL": (24000, 23950, CE, PE, CFG, True),
        }
        for words, (prev, opn, ce, pe, cfg, killed) in cases.items():
            plan = build_plan(DAY, prev, opn, ce, pe, cfg, killed)
            self.assertEqual(plan.status, "SKIPPED", words)
            self.assertIn(words, plan.skip_reason)

    def test_big_drop_warns(self):
        plan = build_plan(DAY, 24000, 23950, ("CE", 70, 65), PE, CFG)   # L = 46.50, 28.5% under the open
        self.assertTrue(plan.tradable)
        self.assertTrue(any("unlikely to fill" in w for w in plan.warnings))


class SimulateTest(unittest.TestCase):
    def run_day(self, rows, session_over=True):
        return simulate(build_plan(DAY, 24000, 23950, CE, PE, CFG), minute_bars(rows), CFG, session_over)

    def test_fill_then_target(self):
        p = self.run_day([(119, 120, 112, 115), (115, 116, 109, 110), (140, 150, 139, 145)])
        self.assertEqual((p.fill_time, p.fill_price, p.status, p.exit_time, p.exit_price), ("09:16", 109.2, "TARGET", "09:17", 131.05))
        self.assertEqual((p.pnl_pts, p.pnl_rupees), (21.85, 5681.0))

    def test_target_in_fill_bar_when_it_closes_above(self):
        p = self.run_day([(119, 135, 105, 133)])
        self.assertEqual((p.status, p.exit_time, p.exit_price), ("TARGET", "09:15", 131.05))

    def test_fill_then_stop(self):
        p = self.run_day([(119, 120, 109, 110), (105, 106, 90, 92)])
        self.assertEqual((p.status, p.exit_price, p.pnl_pts), ("STOP", 92.8, -16.4))

    def test_time_exit_ignores_bars_after_0920(self):
        rows = [(119, 120, 109, 110), (110, 115, 108, 112), (112, 114, 110, 113), (113, 116, 111, 114),
                (114, 116, 112, 115), (115, 200, 115, 190)]   # 09:20 bar would hit the target
        p = self.run_day(rows)
        self.assertEqual((p.status, p.exit_time, p.exit_price, p.pnl_pts), ("TIME_EXIT", "09:20", 115.0, 5.8))

    def test_not_filled(self):
        self.assertEqual(self.run_day([(119, 125, 112, 120)] * 5).status, "NOT_FILLED")

    def test_live_session_keeps_position_open(self):
        p = self.run_day([(119, 120, 109, 112)], session_over=False)
        self.assertEqual((p.status, p.last_price), ("IN_POSITION", 112.0))


def _ts(dt):
    return int(IST.localize(dt).timestamp())


class GapFyers:
    PREV = {"NSE:NIFTY50-INDEX": 24000.0, CE[0]: 153.0, PE[0]: 100.0}
    OPEN = {"NSE:NIFTY50-INDEX": 23950.0, CE[0]: 119.0, PE[0]: 120.0}

    def optionchain(self, data):
        return CHAIN

    def history(self, data):
        sym = data["symbol"]
        if data["resolution"] == "D":
            return {"s": "ok", "candles": [[_ts(datetime(2026, 11, 3)), 0, 0, 0, self.PREV[sym], 0]]}
        if data["range_from"] != DAY.isoformat():
            return {"s": "no_data", "candles": []}
        o = self.OPEN[sym]
        rows = [(o, o + 1, o - 7, o - 4), (o - 4, o - 3, o - 10, o - 9), (o - 9, o + 13, o - 11, o + 11)]
        return {"s": "ok", "candles": [[_ts(datetime(2026, 11, 4, 9, 15 + i)), *r, 100] for i, r in enumerate(rows)]}


class GapRunTest(unittest.TestCase):
    def test_run_gap_day_end_to_end(self):
        result = run_gap_day(GapFyers(), CFG, DAY)
        self.assertEqual((result["side"], result["symbol"], result["l_low"]), ("CE", CE[0], 109.2))
        self.assertEqual((result["status"], result["fill_time"], result["exit_price"]), ("TARGET", "09:16", 131.05))

    def test_route(self):
        client = create_app(india_market=object(), global_market=object()).test_client()
        with mock.patch("dashboard.app._new_fyers_client", return_value=SimpleNamespace(fyers=GapFyers())):
            body = client.get("/api/fno/gap?from=2026-11-03&to=2026-11-04").get_json()
        self.assertEqual([d["date"] for d in body["days"]], ["2026-11-03", "2026-11-04"])
        self.assertIn("error", body["days"][0])
        self.assertEqual(body["days"][1]["status"], "TARGET")
