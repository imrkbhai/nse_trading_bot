import unittest
from datetime import datetime

from paper.trader import IST, PaperTrader, RiskLimits
from performance.risk_metrics import from_daily_pnl
from signals.committee import debate, direction
from storage.signal_store import SignalStore

DAY = "2026-11-30"
BULL_CTX = {"bias": {"score": 2, "label": "Bullish tilt"},
            "nifty": {"regime": {"name": "trend_up", "label": "Uptrend"}}, "options": {"vix": 14.0}}


def sig(time="10:30:00", conf=80.0, side="BUY", price=100.0, target=104.0, stop=98.0, **extra):
    return {"time": f"{DAY}T{time}", "symbol": "RELIANCE", "signal": side, "price": price, "target": target,
            "stop_loss": stop, "confidence": conf, **extra}


class CommitteeTests(unittest.TestCase):
    def test_aligned_setup_is_take_and_counter_setup_is_skip(self):
        good = debate(sig(), BULL_CTX, [1.0] * 12)
        self.assertEqual(good["verdict"], "TAKE")
        self.assertTrue(good["bull"] and not good["bear"])
        bad = debate(sig(time="09:20:00", conf=40.0, target=100.5), BULL_CTX, [-1.0] * 12)
        self.assertEqual(bad["verdict"], "SKIP")
        self.assertGreater(len(bad["bear"]), 3)

    def test_direction_handles_options_and_sells(self):
        self.assertEqual(direction({"signal_type": "BUY_PE"}), -1)
        self.assertEqual(direction({"signal_type": "BUY_CE"}), 1)
        self.assertEqual(direction({"signal": "SELL"}), -1)

    def test_short_trade_is_judged_against_the_market_tilt(self):
        short = debate(sig(side="SELL", price=100, target=96, stop=102), BULL_CTX)
        self.assertIn("Market tilt", " ".join(short["bear"]))

    def test_missing_context_is_neutral_not_an_error(self):
        result = debate(sig(), None)
        self.assertIn("unavailable", " ".join(result["neutral"]))


class RiskMetricsTests(unittest.TestCase):
    def test_too_few_days_gives_no_ratios(self):
        out = from_daily_pnl([500, -200], 100000)
        self.assertIsNone(out["sharpe"])
        self.assertEqual(out["total_return_pct"], 0.3)

    def test_steady_gains_have_high_sharpe_and_no_drawdown(self):
        out = from_daily_pnl([100, 120, 90, 110, 130, 100], 100000)
        self.assertGreater(out["sharpe"], 5)
        self.assertEqual(out["max_drawdown_pct"], 0.0)
        self.assertEqual(out["positive_days_pct"], 100.0)

    def test_losses_show_drawdown_and_negative_sharpe(self):
        out = from_daily_pnl([-1000, 300, -800, -500, 200, -900], 100000)
        self.assertLess(out["sharpe"], 0)
        self.assertLess(out["max_drawdown_pct"], -2)


class PaperRuleTests(unittest.TestCase):
    def setUp(self):
        self.store = SignalStore(":memory:")
        self.now = datetime(2026, 11, 30, 13, 0, tzinfo=IST)

    def trader(self, **kw):
        limits = RiskLimits(capital=100000, risk_pct=1.0, daily_max_loss_r=10, max_open_trades=5,
                            brokerage_per_order=0, slippage_pct=0, **kw)
        return PaperTrader(self.store, limits, db_path=":memory:", context_fn=lambda: BULL_CTX)

    def add(self, time, symbol="RELIANCE", **kw):
        self.store.add({**sig(time, **kw), "symbol": symbol})

    def reasons(self, pt):
        return [t["reject_reason"] for t in pt.trades() if t["status"] == "REJECTED"]

    def test_one_open_trade_per_symbol(self):
        self.add("10:00:00")
        self.add("10:05:00")
        pt = self.trader()
        self.assertEqual(pt.sync(self.now)["rejected"], 1)
        self.assertIn("already holding", self.reasons(pt)[0])

    def test_cooldown_after_stop_out(self):
        self.add("10:00:00")
        pt = self.trader()
        pt.sync(self.now)
        self.store.close_signal(self.store.query(kind="ENTRY")[0]["id"], "STOP", 98.0, f"{DAY}T10:10:00")
        pt.sync(self.now)
        self.add("10:20:00")
        self.add("11:00:00")
        pt.sync(self.now)
        self.assertEqual(len(self.reasons(pt)), 1)
        self.assertIn("cooldown", self.reasons(pt)[0])

    def test_order_frequency_limit(self):
        for i in range(3):
            self.add(f"10:0{i}:00", symbol=f"S{i}")
        pt = self.trader(max_orders_per_hour=2)
        self.assertEqual(pt.sync(self.now), {"opened": 2, "rejected": 1, "closed": 0})
        self.assertIn("order-frequency", self.reasons(pt)[0])

    def test_committee_gate_blocks_low_scores_but_is_advisory_by_default(self):
        self.add("09:20:00", conf=40.0, target=100.5)
        advisory = self.trader()
        self.assertEqual(advisory.sync(self.now)["opened"], 1)
        self.assertEqual(advisory.trades()[0]["committee_verdict"], "SKIP")
        self.assertTrue(advisory.trades()[0]["committee"]["bear"])

        self.store = SignalStore(":memory:")
        self.add("09:20:00", conf=40.0, target=100.5)
        gated = self.trader(committee_min_score=50)
        self.assertEqual(gated.sync(self.now)["rejected"], 1)
        self.assertIn("committee SKIP", self.reasons(gated)[0])

    def test_summary_includes_risk_metrics(self):
        pt = self.trader()
        self.assertIn("sharpe", pt.summary(DAY)["risk_metrics"])


if __name__ == "__main__":
    unittest.main()
