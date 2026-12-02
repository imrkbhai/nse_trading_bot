import tempfile
import unittest
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from unittest.mock import patch

from dashboard.app import create_app
from market.chart_data import ChartDataError
from market.india_market import FyersAuthError
from wickline_sidecar import WICKLINE_URL


class FakeIndia:
    def snapshot(self):
        return {"status": "auth_error", "message": "Run auth_fyers.py"}

    def quotes(self):
        return {}

    def chart(self, symbol, resolution):
        if symbol != "NSE:NIFTY50-INDEX":
            raise ValueError(f"Unsupported symbol: {symbol}")
        return [{"time": 1, "open": 1, "high": 2, "low": 0.5, "close": 1.5}]


class FakeGlobal:
    def snapshot(self):
        return {"status": "ok", "instruments": [{"id": "XAUUSD"}]}


class FakeChartData:
    def symbols(self, provider):
        if provider != "fyers":
            raise ChartDataError(f"Unknown provider: {provider}")
        return [{"ticker": "NIFTY", "prefix": "NSE", "type": "index"}]

    def bars(self, provider, ticker, tf, frm_ms=None, to_ms=None, limit=None):
        if ticker == "EXPIRED":
            raise FyersAuthError("Could not authenticate the user")
        if ticker == "BROKEN":
            raise RuntimeError("Fyers history failed: Bad request")
        return [{"time": frm_ms or 0, "open": 1, "high": 2, "low": 0.5, "close": 1.5, "volume": limit or 0}]

    def symbol_info(self, provider, ticker):
        return {"ticker": ticker}

    def calendar(self, provider, ticker, frm, to):
        return [[frm, to]]


class MarketRouteTests(unittest.TestCase):
    def setUp(self):
        self.client = create_app(india_market=FakeIndia(), global_market=FakeGlobal()).test_client()

    def test_pages_render(self):
        for path in ("/market", "/forex"):
            resp = self.client.get(path)
            self.assertEqual(resp.status_code, 200, path)
        self.assertIn(b"India Market Live", self.client.get("/market").data)
        forex_page = self.client.get("/forex").data
        self.assertIn(b"XAUUSD", forex_page)
        self.assertNotIn(b"tvChart", forex_page)                  # chart section removed
        self.assertIn(b"window.open(chartPageUrl(", forex_page)   # cards open Charts in a new tab
        for category in (b"forex", b"crypto", b"commodity", b"global"):
            self.assertIn(b'data-category="' + category + b'"', forex_page)

    def test_india_snapshot_passes_status_through(self):
        data = self.client.get("/api/market/india").get_json()
        self.assertEqual(data["status"], "auth_error")

    def test_chart_endpoint(self):
        ok = self.client.get("/api/market/india/chart?symbol=NSE:NIFTY50-INDEX&resolution=5")
        self.assertEqual(ok.status_code, 200)
        bad = self.client.get("/api/market/india/chart?symbol=NSE:EVIL-EQ")
        self.assertEqual(bad.status_code, 400)

    def test_forex_live(self):
        data = self.client.get("/api/forex/live").get_json()
        self.assertEqual(data["instruments"][0]["id"], "XAUUSD")

    def test_picks_page_and_lazy_picker_wiring(self):
        from unittest import mock
        import market.intraday_picker as ip

        self.assertEqual(self.client.get("/picks").status_code, 200)
        with mock.patch.object(ip.IntradayPicker, "snapshot", lambda self: {"status": "ok", "longs": [], "shorts": []}):
            data = self.client.get("/api/market/picks").get_json()   # deadlocked before: nested service lock
        self.assertEqual(data["status"], "ok")


class ChartRouteTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.pine_dir = Path(self.tmp.name)
        app = create_app(india_market=FakeIndia(), global_market=FakeGlobal(),
                         chart_data=FakeChartData(), pine_dir=self.pine_dir)
        self.client = app.test_client()

    def tearDown(self):
        self.tmp.cleanup()

    def test_legacy_pine_chart_page_loads_pinned_libraries(self):
        html = self.client.get("/pine-chart").get_data(as_text=True)
        self.assertIn("@luxalgo/vela@0.9.3", html)
        self.assertIn("pinets@0.13.1", html)
        self.assertIn('id="code"', html)

    def test_chart_opens_wickline_and_keeps_legacy_page_as_fallback(self):
        with patch("dashboard.app.wickline_healthy", return_value=True) as healthy:
            response = self.client.get("/chart?symbol=NSE%3ARELIANCE&tf=15")
        healthy.assert_called_once_with(require_bot_api=True)
        self.assertEqual(response.status_code, 302)
        destination = urlsplit(response.headers["Location"])
        self.assertEqual(f"{destination.scheme}://{destination.netloc}", WICKLINE_URL)
        self.assertEqual(parse_qs(destination.query)["dashboard"], ["http://localhost"])
        self.assertEqual(parse_qs(destination.fragment), {"s": ["NSE:RELIANCE"], "tf": ["15"]})

        with patch("dashboard.app.wickline_healthy", return_value=False):
            fallback = self.client.get("/chart")
        self.assertEqual(fallback.status_code, 200)
        self.assertIn('id="code"', fallback.get_data(as_text=True))

    def test_wickline_route_is_an_alias_for_charts_and_remains_local_only(self):
        self.assertEqual(self.client.get("/wickline").headers["Location"], "/chart")
        remote = self.client.get("/wickline", environ_base={"REMOTE_ADDR": "192.168.1.50"})
        self.assertEqual(remote.status_code, 403)

    def test_data_endpoints_and_error_mapping(self):
        ok = self.client.get("/api/chart/bars?provider=fyers&ticker=NIFTY&tf=5&from=1000&limit=2&to=undefined")
        self.assertEqual(ok.status_code, 200)
        self.assertEqual(ok.get_json()[0]["time"], 1000)
        self.assertEqual(self.client.get("/api/chart/symbols?provider=x").status_code, 400)
        expired = self.client.get("/api/chart/bars?provider=fyers&ticker=EXPIRED&tf=5")
        self.assertEqual(expired.status_code, 401)
        self.assertIn("auth_fyers.py", expired.get_json()["error"])
        self.assertEqual(self.client.get("/api/chart/bars?provider=fyers&ticker=BROKEN&tf=5").status_code, 502)
        self.assertEqual(self.client.get("/api/chart/calendar?provider=fyers&ticker=NIFTY&from=1&to=2").get_json(), [[1, 2]])

    def test_scripts_round_trip_from_this_machine(self):
        src = '//@version=6\nindicator("Test", overlay=true)\nplot(close)\n'
        saved = self.client.put("/api/pine/scripts/test", json={"source": src})
        self.assertEqual(saved.status_code, 200)
        self.assertEqual(self.client.get("/api/pine/scripts/test").get_data(as_text=True), src)
        self.assertEqual([e["name"] for e in self.client.get("/api/pine/manifest").get_json()], ["Test"])
        self.assertEqual(self.client.get("/api/pine/slug?name=My Test!").get_json(), {"id": "my-test"})
        self.assertEqual(self.client.delete("/api/pine/scripts/test").status_code, 200)
        self.assertEqual(self.client.get("/api/pine/scripts/test").status_code, 404)

    def test_scripts_cannot_be_changed_from_other_machines(self):
        remote = {"REMOTE_ADDR": "192.168.1.50"}
        res = self.client.put("/api/pine/scripts/x", json={"source": "plot(close)"}, environ_base=remote)
        self.assertEqual(res.status_code, 403)
        self.assertEqual(self.client.delete("/api/pine/scripts/x", environ_base=remote).status_code, 403)
        self.assertEqual(list(self.pine_dir.iterdir()), [])
        self.assertEqual(self.client.get("/api/pine/manifest", environ_base=remote).status_code, 200)

    def test_rejects_unsafe_script_ids(self):
        res = self.client.put("/api/pine/scripts/Bad.Name", json={"source": "plot(close)"})
        self.assertEqual(res.status_code, 400)


if __name__ == "__main__":
    unittest.main()
