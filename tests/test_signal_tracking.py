import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

import pandas as pd

from performance.stats import compute
from performance.tracker import IST, OutcomeTracker, evaluate
from storage.signal_store import SignalStore


def equity(time, side="BUY", price=100.0, target=110.0, stop=95.0, symbol="RELIANCE", conf=75.0):
    return {"time": time, "symbol": symbol, "signal": side, "price": price, "target": target,
            "stop_loss": stop, "confidence": conf, "reasons": ["test"]}


def fno(time, signal_type, **extra):
    side = signal_type.split("_")[-1] if signal_type.startswith("BUY") else signal_type.split("_")[0]
    sym = f"NSE:NIFTY26N10{side}"
    base = {"time": time, "symbol": sym, "signal": "BUY" if signal_type.startswith("BUY") else signal_type,
            "signal_type": signal_type, "price": 200.0, "target": 240.0, "stop_loss": 180.0,
            "confidence": 90.0, "reasons": []}
    base.update(extra)
    return base


def candles(start, rows):
    idx = pd.date_range(start, periods=len(rows), freq="5min")
    return pd.DataFrame(rows, columns=["open", "high", "low", "close"], index=idx)


class SignalStoreTests(unittest.TestCase):
    def setUp(self):
        self.store = SignalStore(":memory:")

    def test_insert_is_idempotent_and_demo_is_not_tracked(self):
        self.assertTrue(self.store.add(equity("2026-11-09T10:00:00.123456")))
        self.assertFalse(self.store.add(equity("2026-11-09T10:00:00")))
        self.store.add({**equity("2026-11-09T10:05:00"), "source": "demo"})
        rows = self.store.query(include_demo=True)
        self.assertEqual({r["source"]: r["status"] for r in rows}, {"equity": "OPEN", "demo": "INFO"})
        self.assertEqual(len(self.store.query()), 1)

    def test_fno_events_close_the_matching_entry(self):
        self.store.add(fno("2026-11-09 10:00", "BUY_CE"))
        self.store.add(fno("2026-11-09 10:20", "CE_T1", pnl_pts=10.0, booked_pct=50.0))
        self.store.add(fno("2026-11-09 11:00", "CE_SL", pnl_pts=10.0, exit_price=200.0))
        entry = [r for r in self.store.query() if r["kind"] == "ENTRY"][0]
        self.assertEqual(entry["status"], "CLOSED")
        self.assertEqual(entry["outcome"], "PARTIAL")
        self.assertAlmostEqual(entry["r_multiple"], 0.5)

        self.store.add(fno("2026-11-09 12:00", "BUY_PE"))
        self.store.add(fno("2026-11-09 12:30", "PE_T2", pnl_pts=40.0, exit_price=240.0))
        pe = [r for r in self.store.query() if r.get("signal_type") == "BUY_PE"][0]
        self.assertEqual((pe["outcome"], pe["r_multiple"]), ("TARGET", 2.0))

    def test_close_signal_sell_pnl_and_invalid_stop(self):
        self.store.add(equity("2026-11-09T10:00:00", side="SELL", price=100, target=90, stop=105))
        sid = self.store.query()[0]["id"]
        self.assertTrue(self.store.close_signal(sid, "TARGET", 90.0, "2026-11-09T11:00:00"))
        row = self.store.query()[0]
        self.assertEqual((row["pnl_pts"], row["r_multiple"]), (10.0, 2.0))
        self.assertFalse(self.store.close_signal(sid, "STOP", 105.0, "2026-11-09T12:00:00"))

        # Legacy FNO rows stored the spot ORB low as stop_loss: no valid R.
        self.store.add(fno("2026-07-03 09:30", "BUY_CE", stop_loss=24295.15, price=203.55))
        legacy = [r for r in self.store.query() if r["day"] == "2026-07-03"][0]
        self.store.close_signal(legacy["id"], "EXPIRED", 210.0, "2026-07-03T15:25:00")
        legacy = [r for r in self.store.query() if r["day"] == "2026-07-03"][0]
        self.assertIsNone(legacy["r_multiple"])
        self.assertAlmostEqual(legacy["pnl_pts"], 6.45)

    def test_import_json_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "fno_signals_2026-11-09.json"
            p.write_text(json.dumps([fno("2026-11-09 10:20", "CE_T2", pnl_pts=40.0),
                                     fno("2026-11-09 10:00", "BUY_CE")]), encoding="utf-8")
            self.assertEqual(self.store.import_json_files([p]), 2)
            self.assertEqual(self.store.import_json_files([p]), 0)
        entry = [r for r in self.store.query() if r["kind"] == "ENTRY"][0]
        self.assertEqual(entry["outcome"], "TARGET")


class EvaluateTests(unittest.TestCase):
    entry = {"time": "2026-11-09T10:00:00", "side": "BUY", "entry": 100.0, "target": 110.0, "stop_loss": 95.0}

    def test_target_and_stop_first_rule(self):
        hit = candles("2026-11-09 10:00", [[100, 104, 99, 103], [103, 111, 102, 110]])
        self.assertEqual(evaluate(self.entry, hit, datetime(2026, 11, 9, 11, 0))[:2], ("TARGET", 110.0))
        both = candles("2026-11-09 10:00", [[100, 112, 94, 100]])
        self.assertEqual(evaluate(self.entry, both, datetime(2026, 11, 9, 11, 0))[:2], ("STOP", 95.0))

    def test_bars_before_entry_are_ignored_and_expiry(self):
        early = candles("2026-11-09 09:50", [[100, 120, 90, 100], [100, 101, 99, 100], [100, 102, 98, 101]])
        self.assertIsNone(evaluate(self.entry, early, datetime(2026, 11, 9, 11, 0)))
        out = evaluate(self.entry, early, datetime(2026, 11, 9, 15, 35))
        self.assertEqual(out[:2], ("EXPIRED", 101.0))

    def test_sell_side(self):
        sell = {**self.entry, "side": "SELL", "target": 90.0, "stop_loss": 105.0}
        bars = candles("2026-11-09 10:00", [[100, 101, 89, 90]])
        self.assertEqual(evaluate(sell, bars, datetime(2026, 11, 9, 11, 0))[:2], ("TARGET", 90.0))


class TrackerTests(unittest.TestCase):
    def test_run_closes_equity_and_expires_fno_after_close(self):
        store = SignalStore(":memory:")
        store.add(equity("2026-11-09T10:00:00"))
        store.add(fno("2026-11-09 10:00", "BUY_CE"))
        fetched = []

        def fetch(symbol, since):
            fetched.append(symbol)
            if symbol == "RELIANCE":
                return candles("2026-11-09 10:00", [[100, 111, 99, 110]])
            return candles("2026-11-09 10:00", [[200, 205, 195, 204], [204, 206, 200, 205]])

        now = {"t": datetime(2026, 11, 9, 11, 0, tzinfo=IST)}
        tracker = OutcomeTracker(store, fetch, now_fn=lambda: now["t"])
        self.assertEqual(tracker.run(), 1)
        self.assertEqual(fetched, ["RELIANCE"])   # FNO left to the engine during the session
        now["t"] = datetime(2026, 11, 9, 15, 40, tzinfo=IST)
        self.assertEqual(tracker.run(), 1)
        rows = {r["source"]: r for r in store.query()}
        self.assertEqual(rows["equity"]["outcome"], "TARGET")
        self.assertEqual((rows["fno"]["outcome"], rows["fno"]["pnl_pts"]), ("EXPIRED", 5.0))
        self.assertEqual(tracker.status["open"], 0)


class StatsTests(unittest.TestCase):
    def test_summary_drawdown_and_risk(self):
        store = SignalStore(":memory:")
        for i, (outcome, exit_px) in enumerate([("TARGET", 110.0), ("STOP", 95.0), ("STOP", 95.0), ("TARGET", 110.0)]):
            store.add(equity(f"2026-11-09T1{i}:00:00", conf=65 + 10 * i))
            sid = [r for r in store.query() if r["status"] == "OPEN"][0]["id"]
            store.close_signal(sid, outcome, exit_px, f"2026-11-09T1{i}:30:00")
        store.add(equity("2026-11-09T14:00:00", symbol="TCS"))
        res = compute(store.query(), today="2026-11-09", daily_max_loss_r=3.0)
        s = res["summary"]
        self.assertEqual((s["trades"], s["wins"], s["losses"], s["open"]), (4, 2, 2, 1))
        self.assertEqual(s["win_rate"], 50.0)
        self.assertEqual(s["total_r"], 2.0)
        self.assertEqual(s["profit_factor"], 2.0)
        self.assertEqual(s["max_drawdown_r"], 2.0)
        self.assertEqual(s["max_loss_streak"], 2)
        self.assertEqual(res["risk"]["today_r"], 2.0)
        self.assertEqual(res["risk"]["remaining_r"], 3.0)
        self.assertEqual([p["cum_r"] for p in res["equity_curve"]], [2.0, 1.0, 0.0, 2.0])


if __name__ == "__main__":
    unittest.main()
