import base64
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock
from unittest.mock import Mock

import numpy as np
import pandas as pd
import requests

from dashboard.app import create_app
from fyers_token_manager import TokenReminder, token_expiry, token_status
from market.context import FiiDiiStore, MarketContextService, bias, cpr, parse_fii_dii
from shared_state import state
from storage.signal_store import SignalStore
from strategies import pine_port, regime
from tools import vwap_ema_rejection as vwap_ema


def frame(start, closes, freq="5min", spread=1.0, volume=1000.0, opens=None):
    idx = pd.date_range(start, periods=len(closes), freq=freq)
    c = np.asarray(closes, dtype=float)
    o = np.asarray(opens, dtype=float) if opens is not None else np.r_[c[0], c[:-1]]
    return pd.DataFrame({"open": o, "high": np.maximum(o, c) + spread / 2, "low": np.minimum(o, c) - spread / 2,
                         "close": c, "volume": volume}, index=idx)


def uptrend_with_rejection():
    """Steady 1-minute uptrend, then one bar that dips into the EMA zone and closes back above it."""
    base = frame("2026-11-09 09:15", 100 + np.arange(90) * 1.0, freq="1min", spread=2.0)
    res = vwap_ema.vwap_ema_rejection(base)
    hi = float(max(res["ema_fast"].iloc[-1], res["ema_slow"].iloc[-1]))
    a = float(res["atr"].iloc[-1])
    o, c = hi + 0.1, hi + 0.1 + 0.6 * a
    bar = pd.DataFrame({"open": [o], "high": [c + 0.05], "low": [o - 0.9 * a], "close": [c], "volume": [1000.0]},
                       index=[base.index[-1] + pd.Timedelta(minutes=1)])
    return pd.concat([base, bar])


class PinePortTests(unittest.TestCase):
    def test_indicators_match_pine_definitions(self):
        df = frame("2026-11-09 09:15", 100 + np.arange(50) * 0.5)
        tr = pine_port.true_range(df)
        self.assertAlmostEqual(pine_port.atr(df, 14).iloc[0], tr.iloc[0])
        plus, minus, adx = pine_port.dmi(df, 14)
        self.assertGreater(plus.iloc[-1], minus.iloc[-1])
        self.assertGreater(adx.iloc[-1], 25)
        vw = pine_port.session_vwap(df)
        self.assertAlmostEqual(vw.iloc[0], (df["high"] + df["low"] + df["close"]).iloc[0] / 3)
        two_days = pd.concat([df, frame("2026-11-10 09:15", [500.0] * 3)])
        self.assertAlmostEqual(pine_port.session_vwap(two_days).iloc[-3], 500.0)  # re-anchored daily

    def test_vwap_ema_rejection_fires_on_wick_into_zone(self):
        df = uptrend_with_rejection()
        res = vwap_ema.vwap_ema_rejection(df)
        self.assertTrue(res["buy"].iloc[-1])
        self.assertFalse(res["sell"].any())
        self.assertGreaterEqual(res["buy_conf"].iloc[-1], 60)
        sigs = vwap_ema.signals(df, rr=2.0)
        last = sigs[-1]
        self.assertEqual(last.side, "BUY")
        self.assertLess(last.stop, df["low"].iloc[-1])
        self.assertAlmostEqual(last.target - last.entry, 2 * (last.entry - last.stop), places=1)

    def test_cooldown_and_no_signal_without_volume_trend(self):
        flat = frame("2026-11-09 09:15", [100.0] * 80, freq="1min")
        self.assertFalse(vwap_ema.vwap_ema_rejection(flat)[["buy", "sell"]].any().any())

    def test_orb_one_signal_per_side_per_day(self):
        closes = [102, 101, 103] + [104, 106, 107, 105, 99, 98, 106]
        df = frame("2026-11-09 09:15", closes, spread=1.0)
        res = pine_port.orb_breakouts(df, minutes=15, with_trend=False)
        self.assertEqual(res.index[res["buy"]].tolist(), [df.index[3]])     # first close > ORB high (103.5)
        self.assertEqual(res.index[res["sell"]].tolist(), [df.index[7]])    # first close < ORB low (100.5)
        self.assertEqual(res["orb_high"].iloc[0], df["high"].iloc[:3].max())

    def test_value_area(self):
        df = frame("2026-11-09 09:15", [100, 100, 100, 100, 110], spread=0.0)
        df["volume"] = [5000, 5000, 5000, 5000, 10]
        va = pine_port.value_area(df, rows=20)
        self.assertLess(abs(va["poc"] - 100), 1.0)
        self.assertLessEqual(va["val"], 100)
        self.assertIsNone(pine_port.value_area(df.assign(volume=0)))

    def test_latest_signals_ignore_unfinished_bar(self):
        df = uptrend_with_rejection()
        last_close = df.index[-1] + timedelta(minutes=1)
        with mock.patch.dict(pine_port._GENERATORS, {"vwap_ema": vwap_ema.signals}):
            self.assertTrue(pine_port.latest_signals(df, ["vwap_ema"], last_close))
            self.assertEqual(pine_port.latest_signals(df, ["vwap_ema"], last_close - timedelta(seconds=30)), [])

    def test_archived_strategies_are_not_live(self):
        self.assertEqual(list(pine_port.STRATEGIES), ["orb"])
        with self.assertRaises(ValueError):
            pine_port.generate(uptrend_with_rejection(), "vwap_ema")


class RegimeTests(unittest.TestCase):
    def test_classify_and_apply(self):
        up = frame("2026-11-09 09:15", 100 + np.arange(80) * 0.8)
        reg = regime.classify(up, vix=22)
        self.assertEqual(reg["name"], "trend_up")
        self.assertTrue(reg["volatile"])
        chop = frame("2026-11-09 09:15", 100 + 2 * np.sin(np.arange(120) * 2 * np.pi / 8), spread=1.5)
        self.assertEqual(regime.classify(chop)["name"], "range")

        reasons = []
        self.assertEqual(regime.apply("tag", "BUY", 80, reasons, reg), 80)
        self.assertIn("Trending up", reasons[0])
        reasons = []
        self.assertEqual(regime.apply("tag", "SELL", 80, reasons, reg), 70)
        self.assertIsNone(regime.apply("block", "SELL", 80, [], reg))
        self.assertEqual(regime.apply("off", "SELL", 80, [], reg), 80)
        self.assertIsNone(regime.classify(up.iloc[:20]))


def fake_jwt(exp: datetime) -> str:
    enc = lambda d: base64.urlsafe_b64encode(json.dumps(d).encode()).decode().rstrip("=")
    return f"{enc({'alg': 'HS256'})}.{enc({'exp': int(exp.timestamp())})}.sig"


class TokenTests(unittest.TestCase):
    def test_expiry_and_reminder_dedupe(self):
        now = datetime(2026, 11, 9, 3, 0, tzinfo=timezone.utc)
        tok = fake_jwt(now + timedelta(hours=5))
        self.assertEqual(token_expiry("APPID:" + tok), now + timedelta(hours=5))
        self.assertIsNone(token_expiry("not-a-jwt"))
        self.assertEqual(token_status(tok, now)["hours_left"], 5.0)

        sent = []
        rem = TokenReminder(sent.append, lambda: tok, warn_hours=12)
        self.assertIn("expires", rem.check(now))
        self.assertIsNone(rem.check(now))  # same token + reason: no repeat
        expired = fake_jwt(now - timedelta(minutes=1))
        rem.get_token = lambda: expired
        self.assertIn("EXPIRED", rem.check(now))
        fresh = fake_jwt(now + timedelta(hours=20))
        rem.get_token = lambda: fresh
        rem.validate = lambda t: False
        self.assertIn("rejected", rem.check(now))
        self.assertEqual(len(sent), 3)


class FakeChain:
    def chain(self, expiry, window):
        return {"spot": {"ltp": 24400.0}, "atm": 24400, "pcr": 1.3, "max_pain": 24300, "vix": 14.2,
                "vix_chg_pct": -2.0, "call_oi_chg_lakh": 3.0, "put_oi_chg_lakh": 9.0,
                "rows": [{"strike": 24300, "ce": {"oi_lakh": 10}, "pe": {"oi_lakh": 60}},
                         {"strike": 24500, "ce": {"oi_lakh": 80}, "pe": {"oi_lakh": 5}}]}


class FakeOpenBB:
    def market_context(self):
                         return {"provider": "OpenBB", "macro": {"DGS10": {"value": 4.0}}, "indexes": {}, "errors": {}}


class FakeClient:
    def get_ohlcv(self, symbol, interval, days):
        prev = frame("2026-11-06 09:15", 24000 + np.arange(75) * 4.0)
        today = frame("2026-11-09 09:15", 24350 + np.arange(20) * 3.0)
        df = pd.concat([prev, today])
        df.index = df.index - pd.Timedelta(hours=5, minutes=30)
        return df


class ContextTests(unittest.TestCase):
    def test_cpr_parse_and_bias(self):
        p = cpr(110, 90, 105)
        self.assertEqual(p["pivot"], 101.67)
        self.assertEqual((p["bc"], p["tc"]), (100.0, 103.33))
        rows = parse_fii_dii([{"category": "FII/FPI *", "date": "06-Nov-2026", "buyValue": "12,000.5",
                               "sellValue": "10,000", "netValue": "2,000.5"},
                              {"category": "DII **", "netValue": "-300"}, {"category": "", "netValue": "1"}])
        self.assertEqual([(r["category"], r["net"]) for r in rows], [("FII", 2000.5), ("DII", -300.0)])
        b = bias({"options": {"pcr": 1.3, "spot": 24400, "max_pain": 24300}, "fii_dii": rows,
                  "nifty": {"regime": {"name": "trend_up", "label": "Trending up", "adx": 30}}})
        self.assertEqual(b["score"], 3)
        self.assertEqual(b["label"], "Bullish tilt")

    def test_service_snapshot_with_failing_fii(self):
        def boom():
            raise ConnectionError("blocked")
        gap = {"gap_pts": 29.15, "gap_open": 25677.65, "gap_previous_close": 25648.5, "gap_as_of": "2026-12-04"}
        svc = MarketContextService(lambda: FakeChain(), lambda: FakeClient(), fii_fetch=boom,
                                   gap_fetch=lambda: gap)
        ctx = svc.snapshot()
        self.assertEqual((ctx["options"]["put_wall"], ctx["options"]["call_wall"]), (24300, 24500))
        self.assertIn("fii_dii", ctx["errors"])
        self.assertEqual(ctx["fii_dii_source_url"], "https://www.nseindia.in/all-reports")
        self.assertIn("regime", ctx["nifty"])
        self.assertEqual(ctx["nifty"]["gap_pts"], 29.15)
        self.assertIs(svc.snapshot(), ctx)  # cached

    def test_fii_dii_report_uses_cached_nse_data_without_market_dependencies(self):
        records = [{"category": "FII", "date": "04-Dec-2026", "buy": 1200, "sell": 900, "net": 300}]
        fetch = Mock(return_value=records)
        svc = MarketContextService(
            lambda: self.fail("report endpoint must not fetch option-chain data"),
            lambda: self.fail("report endpoint must not fetch candles"),
            fii_fetch=fetch,
        )

        report = svc.fii_dii_report()
        self.assertEqual(report["provider"], "NSE")
        self.assertEqual(report["source_url"], "https://www.nseindia.in/all-reports")
        self.assertEqual(report["records"], records)
        self.assertIsNone(report["error"])
        self.assertEqual(svc.fii_dii_report()["records"], records)
        fetch.assert_called_once_with()

    def test_fii_dii_report_preserves_provider_error_while_cached(self):
        response = requests.Response()
        response.status_code = 503
        fetch = Mock(side_effect=requests.HTTPError("blocked", response=response))
        svc = MarketContextService(
            lambda: self.fail("report endpoint must not fetch option-chain data"),
            lambda: self.fail("report endpoint must not fetch candles"),
            fii_fetch=fetch,
        )

        self.assertEqual(svc.fii_dii_report()["error"], "NSE unavailable (HTTP 503)")
        self.assertEqual(svc.fii_dii_report()["error"], "NSE unavailable (HTTP 503)")
        fetch.assert_called_once_with()

    def test_fii_dii_report_saves_downloads_and_serves_the_last_one_while_nse_is_down(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = FiiDiiStore(Path(tmp) / "fii_dii_cash.json")
            older = [{"category": "FII", "date": "08-Dec-2026", "buy": 1, "sell": 2, "net": -1}]
            latest = [{"category": "FII", "date": "09-Dec-2026", "buy": 21051.96, "sell": 17639.73, "net": 3412.23},
                      {"category": "DII", "date": "09-Dec-2026", "buy": 14969.54, "sell": 15623.98, "net": -654.44}]
            store.save(older)
            ok = MarketContextService(lambda: None, lambda: None, fii_fetch=Mock(return_value=latest), fii_store=store)
            fresh = ok.fii_dii_report()
            self.assertFalse(fresh["from_saved"])
            self.assertEqual([r["date"] for r in fresh["history"]], ["09-Dec-2026", "09-Dec-2026", "08-Dec-2026"])

            response = requests.Response()
            response.status_code = 503
            down = MarketContextService(lambda: None, lambda: None, fii_store=store,
                                        fii_fetch=Mock(side_effect=requests.HTTPError("blocked", response=response)))
            report = down.fii_dii_report()
            self.assertTrue(report["from_saved"])
            self.assertEqual({r["category"]: r["net"] for r in report["records"]}, {"FII": 3412.23, "DII": -654.44})
            self.assertIn("NSE unavailable (HTTP 503)", report["error"])
            self.assertIsNotNone(report["saved_at"])

    def test_ensure_latest_fii_dii_downloads_only_when_the_saved_report_is_old(self):
        from datetime import date as _date

        from market.context import IST, expected_fii_dii_day
        ist = lambda *a: datetime(*a, tzinfo=IST)
        # Mon 14-Dec-2026: before 18:00 the latest is Friday 11-Dec; from 18:00 it is Monday itself.
        self.assertEqual(expected_fii_dii_day(ist(2026, 12, 14, 9, 30)), _date(2026, 12, 11))
        self.assertEqual(expected_fii_dii_day(ist(2026, 12, 14, 18, 0)), _date(2026, 12, 14))
        self.assertEqual(expected_fii_dii_day(ist(2026, 12, 13, 20, 0)), _date(2026, 12, 11))   # Sunday
        with tempfile.TemporaryDirectory() as tmp:
            store = FiiDiiStore(Path(tmp) / "fii_dii_cash.json")
            store.save([{"category": "FII", "date": "09-Dec-2026", "buy": 1, "sell": 2, "net": 3412.23}])
            new = [{"category": "FII", "date": "14-Dec-2026", "buy": 5, "sell": 4, "net": 1.0}]
            fetch = Mock(return_value=new)
            svc = MarketContextService(lambda: None, lambda: None, fii_fetch=fetch, fii_store=store)

            got = svc.ensure_latest_fii_dii(ist(2026, 12, 15, 9, 30))       # saved 09-Dec, latest 14-Dec
            self.assertEqual((got["status"], got["saved"]), ("updated", _date(2026, 12, 14)))
            self.assertEqual(svc.fii_dii_report()["records"][0]["date"], "14-Dec-2026")
            again = svc.ensure_latest_fii_dii(ist(2026, 12, 15, 10, 0))      # already current: no download
            self.assertEqual(again["status"], "current")
            fetch.assert_called_once_with()

            response = requests.Response()
            response.status_code = 503
            blocked = MarketContextService(lambda: None, lambda: None, fii_store=store,
                                           fii_fetch=Mock(side_effect=requests.HTTPError("x", response=response)))
            stale = blocked.ensure_latest_fii_dii(ist(2026, 12, 15, 18, 30))  # 15-Dec now due, NSE blocked
            self.assertEqual((stale["status"], stale["saved"]), ("stale", _date(2026, 12, 14)))
            self.assertEqual(stale["error"], "NSE unavailable (HTTP 503)")

    def test_nse_gap_is_independent_of_fyers_candles(self):
        gap = {
            "gap_pts": -12.4, "gap_open": 99.0, "gap_previous_close": 111.4,
            "gap_as_of": "2026-12-04", "gap_source": "NSE NIFTY 50 index quote",
        }
        class EmptyClient:
            def get_ohlcv(self, *args, **kwargs):
                return pd.DataFrame()

        empty_client = EmptyClient()
        svc = MarketContextService(lambda: FakeChain(), lambda: empty_client, fii_fetch=lambda: [],
                                   gap_fetch=lambda: gap)
        ctx = svc.snapshot()
        self.assertEqual(ctx["nifty"]["gap_pts"], -12.4)
        self.assertEqual(ctx["nifty"]["gap_source"], gap["gap_source"])
        self.assertIn("nifty", ctx["errors"])

    def test_openbb_context_is_included_without_changing_bias(self):
        svc = MarketContextService(lambda: FakeChain(), lambda: FakeClient(), fii_fetch=lambda: [],
                                   openbb_provider=FakeOpenBB(), gap_fetch=lambda: {})
        ctx = svc.snapshot()
        self.assertEqual(ctx["openbb"]["macro"]["DGS10"]["value"], 4.0)
        self.assertEqual(ctx["bias"], bias({
            "options": ctx["options"], "fii_dii": ctx["fii_dii"], "nifty": ctx["nifty"]
        }))


class ScannerIntegrationTests(unittest.TestCase):
    def _scanner(self, mode, strategies):
        from types import SimpleNamespace
        from scanner import NSEScanner

        raw = uptrend_with_rejection()
        raw = pd.concat([frame(raw.index[0] - pd.Timedelta(minutes=60), 40 + np.arange(60) * 1.0, freq="1min"), raw])
        raw.index = raw.index - pd.Timedelta(hours=5, minutes=30)
        sc = NSEScanner.__new__(NSEScanner)
        sc.config = SimpleNamespace(REGIME_FILTER=mode, REGIME_ADX_TREND=22, REGIME_ADX_RANGE=18, REGIME_VIX_HIGH=20,
                                    PINE_RR=2.0, PINE_ORB_MINUTES=15)
        sc.client = SimpleNamespace(get_ohlcv=lambda *a, **k: raw)
        sc.engine = SimpleNamespace(analyze=lambda *a, **k: None)
        sc._pine_strategies = strategies
        return sc

    def test_pine_signal_is_published_and_tagged_with_regime(self):
        import scanner as scanner_mod
        last_close = (uptrend_with_rejection().index[-1] + pd.Timedelta(minutes=1)).to_pydatetime()
        orig = scanner_mod.datetime

        class FrozenNow(datetime):
            @classmethod
            def now(cls, tz=None):
                return last_close.replace(tzinfo=tz) if tz else last_close
        scanner_mod.datetime = FrozenNow
        try:
            with mock.patch.dict(pine_port._GENERATORS, {"vwap_ema": vwap_ema.signals}):
                sigs = self._scanner("tag", ["vwap_ema"])._scan_symbol("TEST")
            self.assertEqual([s.signal for s in sigs], ["BUY"])
            self.assertTrue(any(r.startswith("Regime: Trending up") for r in sigs[0].reasons))
            self.assertEqual(self._scanner("off", [])._scan_symbol("TEST"), [])
        finally:
            scanner_mod.datetime = orig

    def test_block_mode_drops_counter_trend(self):
        from signals.signal_engine import Signal
        sc = self._scanner("block", [])
        df = pine_port.to_ist_naive(sc.client.get_ohlcv())
        sell = Signal(symbol="T", signal="SELL", confidence=80, price=1, atr_value=0, stop_loss=2, target=0)
        buy = Signal(symbol="T", signal="BUY", confidence=80, price=1, atr_value=0, stop_loss=0, target=2)
        self.assertEqual([s.signal for s in sc._apply_regime([sell, buy], df)], ["BUY"])


class RouteTests(unittest.TestCase):
    def setUp(self):
        self.store = SignalStore(":memory:")
        self.prev = state.store
        state.attach_store(self.store)
        self.store.add({"time": "2026-11-09T10:00:00", "symbol": "TCS", "signal": "BUY", "price": 100,
                        "target": 110, "stop_loss": 95, "confidence": 80, "reasons": ["x"]})

        def candles(symbol, since):
            return frame("2026-11-09 09:15", [100, 101, 102])

        from types import SimpleNamespace

        ctx = MarketContextService(lambda: FakeChain(), lambda: FakeClient(), fii_fetch=lambda: [],
                                   gap_fetch=lambda: {})
        self.client = create_app(india_market=object(), global_market=object(), store=self.store,
                                 dashboard_token="", webhook_secret="", market_context=ctx, candle_fetch=candles,
                                 data_lab=SimpleNamespace(nse_equity_quote=lambda symbol: {
                                     "symbol": symbol, "last_price": 123.45, "source": "NSE equity quote",
                                 }),
                                 ).test_client()

    def tearDown(self):
        state.store = self.prev

    def test_context_and_signal_detail(self):
        ctx = self.client.get("/api/market/context").get_json()
        self.assertEqual(ctx["options"]["pcr"], 1.3)
        sid = self.store.query()[0]["id"]
        d = self.client.get(f"/api/signals/{sid}").get_json()
        self.assertEqual(d["signal"]["symbol"], "TCS")
        self.assertEqual(len(d["candles"]), 3)
        self.assertEqual(d["candles"][0]["time"], int(datetime(2026, 11, 9, 9, 15, tzinfo=timezone.utc).timestamp()))
        self.assertEqual(self.client.get("/api/signals/9999").status_code, 404)

    def test_nse_equity_quote_route(self):
        response = self.client.get("/api/data-lab/nse/quote?symbol=tcs")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["symbol"], "TCS")
        self.assertEqual(self.client.get("/api/data-lab/nse/quote?symbol=bad%2Fsymbol").status_code, 400)

    def test_new_pages_render(self):
        self.assertEqual(self.client.get("/backtests").status_code, 404)
        self.assertEqual(self.client.post("/api/backtest/run").status_code, 404)
        self.assertEqual(self.client.get("/api/backtest/reports").status_code, 404)
        for path in ("/market", "/terminal"):
            html = self.client.get(path).get_data(as_text=True)
            self.assertNotIn('href="/backtests"', html, path)
        market_html = self.client.get("/market").get_data(as_text=True)
        self.assertNotIn('id="mcRoot"', market_html)                      # context panel removed from Market
        self.assertIn('id="nseReportsBtn"', market_html)
        self.assertIn("https://www.nseindia.in/all-reports", market_html)
        self.assertIn('id="quoteForm"', self.client.get("/data-lab").get_data(as_text=True))
        fii_dii_page = self.client.get("/fii-dii")
        self.assertEqual(fii_dii_page.status_code, 200)
        self.assertIn("FII/FPI &amp; DII report", fii_dii_page.get_data(as_text=True))
        self.assertIn('href="/fii-dii"', fii_dii_page.get_data(as_text=True))
        report = self.client.get("/api/market/fii-dii").get_json()
        self.assertEqual(report["source_url"], "https://www.nseindia.in/all-reports")
        self.assertIn("error", report)


if __name__ == "__main__":
    unittest.main()
