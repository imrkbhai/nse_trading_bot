import logging
import os
import tempfile
import unittest
from datetime import datetime
from unittest import mock

from fyers_token_manager import AutoRefresher, auto_refresh_token, refresh_with_refresh_token
from logging_setup import _LoggingProxy, rotating_file_handler
from paper.trader import IST, PaperTrader, RiskLimits, position_size
from storage.signal_store import SignalStore

DAY = "2026-11-30"


def equity(time, symbol="RELIANCE", price=100.0, target=110.0, stop=99.0, side="BUY"):
    return {"time": time, "symbol": symbol, "signal": side, "price": price, "target": target,
            "stop_loss": stop, "confidence": 75.0, "reasons": []}


class PositionSizeTests(unittest.TestCase):
    def test_sizes_to_risk_budget_and_caps_by_capital(self):
        lim = RiskLimits(capital=100000, risk_pct=1.0)           # ₹1,000 budget
        self.assertEqual(position_size(lim, 100, 99, "BUY")[:2], (1000, 1000.0))
        self.assertEqual(position_size(lim, 1000, 999, "BUY")[0], 100)   # capital caps 1000 -> 100 shares

    def test_options_are_whole_lots_and_wide_stop_is_refused(self):
        lim = RiskLimits(capital=500000, risk_pct=1.0, lot_size=65)      # ₹5,000 budget
        self.assertEqual(position_size(lim, 200, 180, "BUY", lot=65)[0], 65 * 3)
        qty, _, reason = position_size(RiskLimits(capital=100000), 200, 180, "BUY", lot=65)
        self.assertEqual(qty, 0)
        self.assertIn("stop too wide", reason)

    def test_missing_or_wrong_side_stop_is_refused(self):
        self.assertIn("stop", position_size(RiskLimits(), 100, 105, "BUY")[2])


class PaperTraderTests(unittest.TestCase):
    def setUp(self):
        self.store = SignalStore(":memory:")
        self.now = datetime(2026, 11, 30, 11, 0, tzinfo=IST)

    def trader(self, **kw):
        limits = RiskLimits(capital=100000, risk_pct=1.0, daily_max_loss_r=2.0, max_open_trades=2,
                            brokerage_per_order=0, slippage_pct=0, **kw)
        return PaperTrader(self.store, limits, db_path=":memory:")

    def add(self, time, **kw):
        self.store.add(equity(f"{DAY}T{time}", **kw))

    def test_opens_trade_and_closes_with_signal_pnl(self):
        self.add("10:00:00")
        pt = self.trader()
        self.assertEqual(pt.sync(self.now)["opened"], 1)
        sig = self.store.query(kind="ENTRY")[0]
        self.store.close_signal(sig["id"], "TARGET", 110.0, f"{DAY}T10:30:00")
        self.assertEqual(pt.sync(self.now)["closed"], 1)
        trade = pt.trades()[0]
        self.assertEqual((trade["qty"], trade["net_pnl"]), (1000, 10000.0))
        self.assertEqual(pt.summary(DAY)["net_pnl"], 10000.0)

    def test_costs_reduce_net_pnl(self):
        self.add("10:00:00")
        limits = RiskLimits(capital=100000, risk_pct=1.0, brokerage_per_order=20, slippage_pct=0.1)
        pt = PaperTrader(self.store, limits, db_path=":memory:")
        pt.sync(self.now)
        self.store.close_signal(self.store.query(kind="ENTRY")[0]["id"], "STOP", 99.0, f"{DAY}T10:30:00")
        pt.sync(self.now)
        t = pt.trades()[0]
        self.assertEqual(t["costs"], 240.0)           # 2 x 20 + 2 x 0.1% x 100 x 1000
        self.assertEqual(t["net_pnl"], -1240.0)

    def test_max_open_trades_rejects_with_reason(self):
        for i, sym in enumerate(("A", "B", "C")):
            self.add(f"10:0{i}:00", symbol=sym)
        pt = self.trader()
        result = pt.sync(self.now)
        self.assertEqual((result["opened"], result["rejected"]), (2, 1))
        self.assertIn("max open trades", [t for t in pt.trades() if t["status"] == "REJECTED"][0]["reject_reason"])

    def test_daily_loss_limit_blocks_new_trades_after_losses(self):
        pt = self.trader()                            # limit = 2R = ₹2,000; each trade risks ₹1,000
        self.add("10:00:00", symbol="A")
        pt.sync(self.now)
        self.store.close_signal(self.store.query(kind="ENTRY")[0]["id"], "STOP", 99.0, f"{DAY}T10:05:00")
        pt.sync(self.now)
        self.add("10:10:00", symbol="B")
        self.add("10:20:00", symbol="C")
        pt.sync(self.now)
        statuses = [t["status"] for t in pt.trades()]
        self.assertEqual(statuses.count("OPEN"), 1)    # ₹1,000 lost + ₹1,000 at risk uses the whole limit
        self.assertEqual(statuses.count("REJECTED"), 1)
        self.assertTrue(pt.summary(DAY)["today"]["halt"])

    def test_sync_is_idempotent(self):
        self.add("10:00:00")
        pt = self.trader()
        pt.sync(self.now)
        self.assertEqual(pt.sync(self.now), {"opened": 0, "rejected": 0, "closed": 0})


class TokenRefreshTests(unittest.TestCase):
    def test_missing_credentials_never_call_the_network(self):
        with mock.patch("fyers_token_manager.requests.post") as post:
            resp, reason = refresh_with_refresh_token("APP-100", "secret", "", "")
        post.assert_not_called()
        self.assertIsNone(resp)
        self.assertIn("FYERS_PIN", reason)

    def test_successful_refresh_updates_config_env_and_clients(self):
        cfg = mock.Mock(FYERS_CLIENT_ID="APP-100", FYERS_SECRET_KEY="secret", FYERS_ACCESS_TOKEN="")
        reply = mock.Mock()
        reply.json.return_value = {"s": "ok", "access_token": "new.access.token"}
        env = {"FYERS_REFRESH_TOKEN": "refresh", "FYERS_PIN": "1234", "FYERS_ACCESS_TOKEN": ""}
        with mock.patch.dict(os.environ, env), \
                mock.patch("fyers_token_manager.requests.post", return_value=reply) as post, \
                mock.patch("fyers_token_manager._save_env") as save, \
                mock.patch("data.fyers_client.FyersClient.update_all_tokens") as update:
            renewed, _ = auto_refresh_token(cfg)
            self.assertEqual(os.environ["FYERS_ACCESS_TOKEN"], "new.access.token")
        self.assertTrue(renewed)
        self.assertEqual(cfg.FYERS_ACCESS_TOKEN, "new.access.token")
        self.assertEqual(post.call_args.kwargs["json"]["pin"], "1234")
        save.assert_called_with("FYERS_ACCESS_TOKEN", "new.access.token")
        update.assert_called_once_with("new.access.token")

    def test_failure_alerts_once(self):
        cfg = mock.Mock(FYERS_CLIENT_ID="APP-100", FYERS_SECRET_KEY="secret", FYERS_ACCESS_TOKEN="")
        notify = mock.Mock()
        refresher = AutoRefresher(cfg, notify)
        with mock.patch.dict(os.environ, {"FYERS_REFRESH_TOKEN": "", "FYERS_PIN": "", "FYERS_ACCESS_TOKEN": ""}):
            self.assertFalse(refresher.run())
            self.assertFalse(refresher.run())
        notify.assert_called_once()


class LoggingTests(unittest.TestCase):
    def test_handlers_are_shared_and_rotate(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "app.log")
            handler = rotating_file_handler(path, max_bytes=200, backups=2)
            self.assertIs(handler, rotating_file_handler(path))
            log = logging.getLogger("rotation-test")
            log.addHandler(handler)
            log.propagate = False
            for i in range(50):
                log.warning("line %d %s", i, "x" * 20)
            log.removeHandler(handler)
            handler.close()
            files = sorted(os.listdir(tmp))
            self.assertEqual(files, ["app.log", "app.log.1", "app.log.2"])

    def test_sdk_proxy_redirects_file_handlers_only(self):
        proxy = _LoggingProxy()
        handler = proxy.FileHandler("fyersApi.log")
        self.assertIn("logs", handler.baseFilename)
        self.assertIs(proxy.INFO, logging.INFO)
        handler.close()


if __name__ == "__main__":
    unittest.main()
