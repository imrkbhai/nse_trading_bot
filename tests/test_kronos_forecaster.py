import unittest
from datetime import datetime
from unittest import mock

import numpy as np
import pandas as pd

from dashboard.app import create_app
from forecast import kronos_forecaster as kf


class SessionStepsTest(unittest.TestCase):
    def test_rolls_from_close_to_next_session(self):
        steps = kf.session_steps(pd.Timestamp("2026-11-06 15:20"), 3, 5)   # Friday
        self.assertEqual([str(t) for t in steps],
                         ["2026-11-06 15:25:00", "2026-11-09 09:15:00", "2026-11-09 09:20:00"])

    def test_intraday_steps(self):
        steps = kf.session_steps(pd.Timestamp("2026-11-09 10:00"), 2, 15)
        self.assertEqual([str(t) for t in steps], ["2026-11-09 10:15:00", "2026-11-09 10:30:00"])

    def test_forex_skips_weekend(self):
        steps = kf.future_steps(pd.Timestamp("2026-11-14 03:20"), 2, 5, "fx")   # Saturday morning IST
        self.assertEqual([str(t) for t in steps], ["2026-11-14 03:25:00", "2026-11-16 03:30:00"])

    def test_crypto_runs_all_week(self):
        steps = kf.future_steps(pd.Timestamp("2026-11-14 23:55"), 1, 5, "crypto")
        self.assertEqual(str(steps[0]), "2026-11-15 00:00:00")


class ResolveTest(unittest.TestCase):
    def test_symbols(self):
        self.assertEqual(kf.resolve("NSE:NIFTY50-INDEX"), ("NIFTY", "NSE", "nse"))
        self.assertEqual(kf.resolve("xauusd"), ("XAUUSD", "OANDA", "fx"))
        self.assertEqual(kf.resolve("BTCUSDT")[2], "crypto")
        self.assertEqual(kf.resolve("NSE:RELIANCE-EQ"), ("RELIANCE", "NSE", "nse"))
        self.assertEqual(kf.resolve("M&M"), ("M_M", "NSE", "nse"))

    def test_rejects_junk(self):
        for bad in ("", "RELIANCE;DROP", "<script>", "A" * 30):
            with self.assertRaises(ValueError):
                kf.resolve(bad)


class WorkerTest(unittest.TestCase):
    def test_one_forecast_at_a_time(self):
        import threading
        release = threading.Event()
        with mock.patch.object(kf, "forecast_symbol", side_effect=lambda *a: release.wait(5)), \
                mock.patch.object(kf, "_job", None):
            first = kf.latest("XAUUSD", "5", 12, 4)
            second = kf.latest("BTCUSDT", "5", 12, 4)
            release.set()
            kf._job.join(5)
        self.assertTrue(first["computing"])
        self.assertFalse(second["computing"])
        self.assertEqual(second["busy"], "XAUUSD")


class SummarizeTest(unittest.TestCase):
    def test_odds_and_levels(self):
        paths = np.zeros((4, 2, 4))
        finals = [101, 102, 99, 103]
        for i, c in enumerate(finals):
            paths[i, :, :] = [100, c + 1, c - 1, c]
        out = kf.summarize(paths, 100.0, pd.DatetimeIndex(["2026-11-09 10:05", "2026-11-09 10:10"]))
        self.assertEqual(out["p_up"], 0.75)
        self.assertEqual(out["direction"], "UP")
        self.assertEqual(out["expected_close"], 101.25)
        self.assertEqual(len(out["path"]), 2)


class CompletedBarTest(unittest.TestCase):
    def test_drops_forming_bar(self):
        df = pd.DataFrame({"close": [1.0, 2.0]}, index=pd.DatetimeIndex(["2026-11-09 10:00", "2026-11-09 10:05"]))
        self.assertEqual(len(kf._completed(df, 5, datetime(2026, 11, 9, 10, 7))), 1)
        self.assertEqual(len(kf._completed(df, 5, datetime(2026, 11, 9, 10, 10))), 2)


class KronosRouteTest(unittest.TestCase):
    def setUp(self):
        on = mock.patch("config.Config.KRONOS_ENABLED", True)   # off by default; these tests exercise the route
        on.start()
        self.addCleanup(on.stop)
        self.client = create_app(india_market=object(), global_market=object()).test_client()

    def test_returns_latest_forecast(self):
        with mock.patch("forecast.kronos_forecaster.latest", return_value={"forecast": None, "computing": True}) as latest:
            r = self.client.get("/api/forecast/kronos")
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.get_json()["computing"])
        self.assertEqual(latest.call_args.args[:2], ("NSE:NIFTY50-INDEX", "5"))

    def test_rejects_unknown_symbol(self):
        self.assertEqual(self.client.get("/api/forecast/kronos?symbol=BAD;X").status_code, 400)
        self.assertEqual(self.client.get("/api/forecast/kronos?tf=2").status_code, 400)

    def test_bar_on_supported_pages_but_not_fno(self):
        html = self.client.get("/forex").get_data(as_text=True)
        self.assertIn('id="kronosBar"', html)
        self.assertIn("XAUUSD", html)
        fno = self.client.get("/fno").get_data(as_text=True)
        self.assertNotIn('id="kronosBar"', fno)

    def test_disabled(self):
        with mock.patch("config.Config.KRONOS_ENABLED", False):
            self.assertEqual(self.client.get("/api/forecast/kronos").status_code, 404)


if __name__ == "__main__":
    unittest.main()
