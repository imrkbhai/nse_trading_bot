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


class FakeDataLab:
    def __init__(self):
        self.sync_started = False
        self.pattern_scan_started = False

    def status(self):
        return {
            "jugaad": {"available": True},
            "eod2": {"ready": False, "symbols": 0},
            "sync": {"state": "idle", "message": ""},
            "pattern_scan": {"state": "idle", "message": "Ready"},
        }

    def jugaad_history(self, symbol, days):
        if symbol == "ERROR":
            raise ValueError("provider response could not be parsed")
        return {"symbol": symbol, "days": days, "source": "Jugaad Data · NSE historical EOD", "rows": []}

    def eod2_history(self, symbol, days):
        return {"symbol": symbol, "days": days, "source": "EOD2 local daily dataset", "rows": []}

    def eod2_breadth(self):
        return {"status": "not_installed", "message": "EOD2 dataset missing"}

    def start_eod2_sync(self):
        self.sync_started = True
        return {"state": "running", "message": "Downloading"}, True

    def pattern_scan_status(self):
        return {"state": "idle", "message": "Ready"}

    def start_pattern_scan(self):
        self.pattern_scan_started = True
        return {"state": "running", "message": "Scanning"}, True


class MarketRouteTests(unittest.TestCase):
    def setUp(self):
        self.data_lab = FakeDataLab()
        self.client = create_app(
            india_market=FakeIndia(), global_market=FakeGlobal(), data_lab=self.data_lab
        ).test_client()

    def test_pages_render(self):
        for path in ("/market", "/forex"):
            resp = self.client.get(path)
            self.assertEqual(resp.status_code, 200, path)
        self.assertIn(b"India Market Live", self.client.get("/market").data)
        market_page = self.client.get("/market").data
        self.assertIn(b"Market quotes: NSE website primary; Fyers fallback", market_page)
        self.assertIn(b"daily NSE/Jugaad history is available in", market_page)
        forex_page = self.client.get("/forex").data
        self.assertIn(b"XAUUSD", forex_page)
        self.assertNotIn(b"tvChart", forex_page)                  # chart section removed
        self.assertIn(b"window.open(chartPageUrl(", forex_page)   # cards open Charts in a new tab
        for category in (b"forex", b"crypto", b"commodity", b"global"):
            self.assertIn(b'data-category="' + category + b'"', forex_page)

    def test_india_snapshot_passes_status_through(self):
        data = self.client.get("/api/market/india").get_json()
        self.assertEqual(data["status"], "auth_error")

    def test_data_lab_pages_and_read_apis(self):
        page = self.client.get("/data-lab")
        self.assertEqual(page.status_code, 200)
        self.assertIn(b"Data Lab", page.data)
        self.assertIn(b"Download EOD2 data", page.data)
        self.assertIn(b"Chart-pattern candidates", page.data)

        status = self.client.get("/api/data-lab/status")
        self.assertEqual(status.status_code, 200)
        self.assertTrue(status.get_json()["jugaad"]["available"])
        self.assertEqual(self.client.get("/api/data-lab/eod2/breadth").get_json()["status"], "not_installed")
        self.assertEqual(
            self.client.get("/api/data-lab/pattern-scan").get_json()["state"],
            "idle",
        )

        history = self.client.get("/api/data-lab/history?symbol=tcs&days=30&source=jugaad")
        self.assertEqual(history.status_code, 200)
        self.assertEqual(history.get_json()["symbol"], "TCS")
        eod2 = self.client.get("/api/data-lab/history?symbol=INFY&days=90&source=eod2")
        self.assertEqual(eod2.status_code, 200)
        self.assertEqual(eod2.get_json()["source"], "EOD2 local daily dataset")
        provider_error = self.client.get("/api/data-lab/history?symbol=ERROR&days=90")
        self.assertEqual(provider_error.status_code, 502)

    def test_data_lab_validates_history_and_guards_dataset_download(self):
        for query in (
            "?symbol=../TCS",
            "?symbol=TCS&days=0",
            "?symbol=TCS&days=366",
            "?symbol=TCS&days=nope",
            "?symbol=TCS&source=unknown",
        ):
            self.assertEqual(self.client.get("/api/data-lab/history" + query).status_code, 400, query)

        remote = self.client.post(
            "/api/data-lab/eod2/sync", environ_overrides={"REMOTE_ADDR": "192.168.1.50"}
        )
        self.assertEqual(remote.status_code, 403)
        self.assertFalse(self.data_lab.sync_started)

        started = self.client.post("/api/data-lab/eod2/sync")
        self.assertEqual(started.status_code, 202)
        self.assertTrue(self.data_lab.sync_started)

        remote_scan = self.client.post(
            "/api/data-lab/pattern-scan", environ_overrides={"REMOTE_ADDR": "192.168.1.50"}
        )
        self.assertEqual(remote_scan.status_code, 403)
        self.assertFalse(self.data_lab.pattern_scan_started)
        scan = self.client.post("/api/data-lab/pattern-scan")
        self.assertEqual(scan.status_code, 202)
        self.assertTrue(self.data_lab.pattern_scan_started)

    def test_upstream_market_lab_alias_redirects_to_in_process_dashboard(self):
        response = self.client.get("/market-lab-upstream")
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers["Location"], "/market-lab")
        remote = self.client.get(
            "/market-lab", environ_overrides={"REMOTE_ADDR": "192.168.1.50"}
        )
        self.assertEqual(remote.status_code, 403)

    def test_market_lab_serves_vendored_pages_and_namespaces_api_calls(self):
        page = self.client.get("/market-lab")
        self.assertEqual(page.status_code, 200)
        html = page.get_data(as_text=True)
        self.assertIn('<base href="/market-lab/">', html)
        self.assertIn("/market-lab/smart.html", html)
        smart = self.client.get("/market-lab/smart.html").get_data(as_text=True)
        self.assertIn("Smart Money", smart)
        self.assertIn("/api/market-lab/upstream/sm/live", smart)
        sector = self.client.get("/market-lab/sector.html").get_data(as_text=True)
        self.assertIn("/api/market-lab/upstream/status", sector)
        self.assertEqual(self.client.get("/market-lab/sector.html").status_code, 200)
        self.assertEqual(self.client.get("/market-lab/lab.html").status_code, 200)
        self.assertEqual(self.client.get("/market-lab/not-a-page").status_code, 404)

        source = type("FakeMarketLab", (), {
            "dispatch_api": lambda self, path, params: {
                "path": path,
                "params": params,
                "ready": True,
            },
        })()
        with patch("dashboard.app.start_market_lab_source", return_value=source), patch(
            "dashboard.app.market_lab_startup_error", return_value=None
        ):
            status = self.client.get("/api/market-lab/upstream/status?scope=local")
        self.assertEqual(status.status_code, 200)
        self.assertEqual(status.get_json(), {
            "path": "/api/status",
            "params": {"scope": "local"},
            "ready": True,
        })

        remote = self.client.get(
            "/api/market-lab/upstream/status", environ_overrides={"REMOTE_ADDR": "192.168.1.50"}
        )
        self.assertEqual(remote.status_code, 403)

    def test_native_company_notes_use_vendored_research(self):
        source = type("FakeMarketLab", (), {
            "dispatch_api": lambda self, path, params: {
                "sym": "TCS",
                "name": "Tata Consultancy Services",
                "built": 1760000000,
                "summary": ["IT services company"],
                "results": [{"date": "2026-03-31", "income": 10}],
                "grade": "Good",
                "total": 70,
                "scores": {"Growth": 7},
                "peers": [{"symbol": "INFY"}],
                "economy": [{"name": "INR"}],
                "swot": {"Strengths": ["Profitable"], "Weaknesses": ["Slow growth"],
                         "Threats": ["Currency risk"]},
                "sources": ["NSE filings"],
            },
        })()

        invalid = self.client.get("/api/market-lab/research?symbol=../TCS")
        self.assertEqual(invalid.status_code, 400)
        with patch("dashboard.app.start_market_lab_source", return_value=source), patch(
            "dashboard.app.market_lab_startup_error", return_value=None
        ):
            response = self.client.get("/api/market-lab/research?symbol=tcs&fresh=1")
        self.assertEqual(response.status_code, 200)
        report = response.get_json()
        self.assertEqual(report["company"], "Tata Consultancy Services")
        self.assertEqual(report["quarters"][0]["income"], 10)
        self.assertEqual(report["valuation"]["grade"], "Good")
        self.assertEqual(report["strengths"], ["Profitable"])
        self.assertEqual(report["risks"], ["Slow growth", "Currency risk"])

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

        picks = self.client.get("/picks")
        self.assertEqual(picks.status_code, 200)
        self.assertIn(b"Top 10 Intraday Candidates", picks.data)
        self.assertIn(b"Long setups \xc2\xb7 score \xe2\x89\xa580", picks.data)
        market = self.client.get("/market").get_data(as_text=True)
        self.assertNotIn("Top 10 Intraday Candidates", market)
        snapshot = {
            "status": "ok",
            "longs": [{"symbol": "LONG79", "score": 79, "signal": "BUY"},
                      {"symbol": "LONG80", "score": 80, "signal": "BUY"}],
            "shorts": [{"symbol": "SHORT79", "score": 79, "signal": "SELL"},
                       {"symbol": "SHORT80", "score": 80, "signal": "WATCH"}],
            "signals": 2,
        }
        with mock.patch.object(ip.IntradayPicker, "snapshot", lambda self: snapshot):
            data = self.client.get("/api/market/picks").get_json()   # deadlocked before: nested service lock
        self.assertEqual(data["status"], "ok")
        self.assertEqual([pick["symbol"] for pick in data["longs"]], ["LONG80"])
        self.assertEqual([pick["symbol"] for pick in data["shorts"]], ["SHORT80"])
        self.assertEqual(data["signals"], 1)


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
