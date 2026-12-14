import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo
from unittest.mock import patch

import pandas as pd

from alerts.tradingview_webhook import WebhookError, parse_payload
from dashboard.app import create_app
from shared_state import state
from storage.signal_store import SignalStore
from storage.watchlist_store import WatchlistStore

REMOTE = {"REMOTE_ADDR": "192.168.1.50"}


def close_app_stores(app):
    app.extensions["watchlist_store"].close()


class FakeNotifier:
    def __init__(self):
        self.sent = []

    def notify_text(self, text):
        self.sent.append(text)


class FakeMarketLab:
    def snapshot(self, force=False):
        return {"status": "ok", "source": "Fyers", "updated": "2026-03-02T10:00:00+05:30",
                "market_open": True, "universe_count": 1, "quoted_count": 1,
                "universe_source": "NSE Securities in F&O",
                "indices": [], "stocks": [{"symbol": "TCS", "change_pct": 1.0}],
                "gainers": [], "losers": [], "forced": force}


class FakeChartData:
    def __init__(self):
        self.last_request = None

    def bars(self, provider, ticker, timeframe, **kwargs):
        self.last_request = (provider, ticker, timeframe, kwargs)
        start = datetime.now(ZoneInfo("Asia/Kolkata")).replace(second=0, microsecond=0) - timedelta(minutes=90)
        rows = []
        prices = [(100, 103, 99, 101), (101, 104, 100, 102), (102, 103, 98, 99),
                  (99, 101, 97, 98), (98, 102, 98, 101), (101, 105, 100, 104)]
        for i, (opn, high, low, close) in enumerate(prices):
            ts = start + timedelta(minutes=5 * i)
            rows.append({"time": int(ts.timestamp() * 1000), "open": opn, "high": high, "low": low,
                         "close": close, "volume": 1000})
        return rows


class FakeSwingChartData:
    def __init__(self):
        self.last_request = None

    def bars(self, provider, ticker, timeframe, **kwargs):
        self.last_request = (provider, ticker, timeframe, kwargs)
        days = pd.bdate_range(end=pd.Timestamp.now().normalize() - pd.offsets.BDay(2), periods=280)
        rows = []
        for i, day in enumerate(days):
            close = 100 + i * 0.1
            timestamp = day.to_pydatetime().replace(hour=9, minute=15, tzinfo=ZoneInfo("Asia/Kolkata"))
            rows.append({"time": int(timestamp.timestamp() * 1000), "open": close - 0.1, "high": close + 0.5,
                         "low": close - 0.5, "close": close, "volume": 100000})
        return rows


class FakeSectorHeatmap:
    def snapshot(self):
        return {
            "status": "ok",
            "updated": "2026-03-02T10:00:00+05:30",
            "tiles": [
                {"key": "nifty50", "label": "NIFTY 50", "main": True, "source": "index",
                 "symbol": "NSE:NIFTY50-INDEX", "ltp": 140.0, "change_pct": 1.0, "stocks": []},
                {"key": "it", "label": "NIFTY IT", "main": False, "source": "index",
                 "symbol": "NSE:NIFTYIT-INDEX", "ltp": 130.0, "change_pct": 0.5, "stocks": []},
            ],
        }


class FakeSectorChartData:
    def bars(self, provider, _ticker, timeframe, **kwargs):
        assert provider == "fyers_nse" and _ticker.endswith("-INDEX")
        assert timeframe == "D" and kwargs["limit"] == 23
        return [{"time": i, "close": float(100 + i)} for i in range(23)]


class ParseTests(unittest.TestCase):
    def test_json_alert(self):
        sig = parse_payload(json.dumps({"symbol": "NSE:RELIANCE", "side": "long", "price": "2950.5",
                                        "target": 3000, "stop": 2920, "strategy": "EMA ORB", "tf": "5"}))
        self.assertEqual((sig["symbol"], sig["signal"], sig["price"]), ("RELIANCE", "BUY", 2950.5))
        self.assertEqual((sig["target"], sig["stop_loss"], sig["source"]), (3000.0, 2920.0, "tradingview"))
        self.assertIn("TradingView: EMA ORB", sig["reasons"])

    def test_text_alerts_from_pine_scripts(self):
        sig = parse_payload("VWAP EMA Rejection SELL | TATAMOTORS | Price: 712.35 | TF: 5")
        self.assertEqual((sig["symbol"], sig["signal"], sig["price"]), ("TATAMOTORS", "SELL", 712.35))
        orb = parse_payload("NIFTY1! ORB breakout UP at 24350.5")
        self.assertEqual((orb["symbol"], orb["signal"], orb["price"]), ("NIFTY1!", "BUY", 24350.5))

    def test_rejects_bad_alerts(self):
        for body in ("", "{not json", '{"symbol": "X"}', "crossed prior POC at 100",
                     '{"symbol": "<script>", "side": "buy", "price": 1}', '{"symbol": "A", "side": "buy"}'):
            with self.assertRaises(WebhookError, msg=body):
                parse_payload(body)


class DashboardRouteTests(unittest.TestCase):
    def setUp(self):
        self.store = SignalStore(":memory:")
        self.prev_store = state.store
        state.attach_store(self.store)
        self.notifier = FakeNotifier()
        self.app = create_app(india_market=object(), global_market=object(), store=self.store,
                              dashboard_token="dash-secret", webhook_secret="tv-secret", notifier=self.notifier,
                              market_lab=FakeMarketLab())
        self.client = self.app.test_client()

    def tearDown(self):
        close_app_stores(self.app)
        state.store = self.prev_store

    def test_webhook_auth_and_ingest(self):
        body = json.dumps({"symbol": "RELIANCE", "side": "BUY", "price": 100, "target": 110, "stop": 95})
        self.assertEqual(self.client.post("/api/webhook/tradingview", data=body).status_code, 403)
        self.assertEqual(self.client.post("/api/webhook/tradingview?token=nope", data=body).status_code, 403)
        bad = self.client.post("/api/webhook/tradingview?token=tv-secret", data="hello")
        self.assertEqual(bad.status_code, 400)
        ok = self.client.post("/api/webhook/tradingview?token=tv-secret", data=body, environ_base=REMOTE)
        self.assertEqual(ok.status_code, 200)
        rows = self.store.query()
        self.assertEqual((rows[0]["source"], rows[0]["status"]), ("tradingview", "OPEN"))

        disabled_app = create_app(india_market=object(), global_market=object(), store=self.store,
                                  dashboard_token="", webhook_secret="")
        disabled = disabled_app.test_client()
        self.assertEqual(disabled.post("/api/webhook/tradingview?token=x", data=body).status_code, 404)
        close_app_stores(disabled_app)

    def test_shared_watchlist_api_adds_deduplicates_and_removes(self):
        first = self.client.post("/api/watchlist", json={"symbol": "nse:reliance"})
        self.assertEqual(first.status_code, 201)
        self.assertTrue(first.get_json()["inserted"])
        self.assertEqual(first.get_json()["item"]["symbol"], "NSE:RELIANCE")

        duplicate = self.client.post("/api/watchlist", json={"symbol": "NSE:RELIANCE", "label": "Reliance"})
        self.assertEqual(duplicate.status_code, 200)
        self.assertFalse(duplicate.get_json()["inserted"])
        self.assertEqual(len(self.client.get("/api/watchlist").get_json()), 1)

        invalid = self.client.post("/api/watchlist", json={"symbol": "UNKNOWN:RELIANCE"})
        self.assertEqual(invalid.status_code, 400)
        removed = self.client.delete("/api/watchlist", json={"symbol": "NSE:RELIANCE"})
        self.assertEqual(removed.status_code, 200)
        self.assertEqual(self.client.get("/api/watchlist").get_json(), [])

    def test_watchlist_survives_store_reopen(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "watchlist.db"
            first = WatchlistStore(path)
            first.add("FX:XAUUSD", "Gold")
            first.close()
            reopened = WatchlistStore(path)
            try:
                self.assertEqual(reopened.list()[0]["symbol"], "FX:XAUUSD")
                self.assertEqual(reopened.list()[0]["label"], "Gold")
            finally:
                reopened.close()

    def test_health_reports_stale_provider_data(self):
        class StaleSnapshot:
            def snapshot(self):
                return {
                    "status": "ok",
                    "updated": (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat(),
                    "market_open": True,
                }

        app = create_app(india_market=StaleSnapshot(), global_market=StaleSnapshot(),
                         store=self.store, dashboard_token="dash-secret")
        try:
            providers = app.test_client().get("/api/health").get_json()["providers"]
            self.assertEqual(providers["global"]["status"], "stale")
            self.assertGreater(providers["global"]["age_seconds"], 60)
        finally:
            close_app_stores(app)

    def test_market_lab_page_and_fyers_live_endpoint(self):
        native = self.client.get("/data-lab")
        self.assertEqual(native.status_code, 200)
        native_html = native.get_data(as_text=True)
        for label in ("Smart Money", "Sector Map", "Charts", "Company Notes", "Swing Lab"):
            self.assertIn(label, native_html)

        live = self.client.get("/api/market-lab/live").get_json()
        forced = self.client.get("/api/market-lab/live?refresh=1").get_json()
        self.assertEqual(live["source"], "Fyers")
        self.assertEqual(live["stocks"][0]["symbol"], "TCS")
        self.assertTrue(forced["forced"])

    def test_lazy_market_lab_service_factory_can_reuse_india_service(self):
        class FakeIndia:
            client = object()

            def snapshot(self):
                return {"market_open": False}

        app = create_app(india_market=FakeIndia())
        try:
            with patch("market.market_lab.MarketLabService") as service_class:
                service_class.return_value.snapshot.return_value = {"status": "loading"}
                response = app.test_client().get("/api/market-lab/live")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.get_json()["status"], "loading")
            service_class.assert_called_once()
        finally:
            close_app_stores(app)

    def test_market_lab_sector_map_rejects_unknown_period(self):
        response = self.client.get("/api/market-lab/sector-map?period=year")
        self.assertEqual(response.status_code, 400)

    def test_market_lab_weekly_sector_map_compares_fyers_indices_to_nifty(self):
        app = create_app(heatmap=FakeSectorHeatmap(), chart_data=FakeSectorChartData())
        try:
            response = app.test_client().get("/api/market-lab/sector-map?period=week")
            self.assertEqual(response.status_code, 200)
            payload = response.get_json()
            nifty = next(tile for tile in payload["tiles"] if tile["key"] == "nifty50")
            sector = next(tile for tile in payload["tiles"] if tile["key"] == "it")
            self.assertEqual(nifty["period_change_pct"], round((140 / 117 - 1) * 100, 2))
            self.assertEqual(sector["period_change_pct"], round((130 / 117 - 1) * 100, 2))
            self.assertEqual(sector["relative_to_nifty"],
                             round(sector["period_change_pct"] - nifty["period_change_pct"], 2))
            self.assertIn("Fyers daily index history", payload["source"])
        finally:
            close_app_stores(app)

    def test_market_lab_smc_uses_completed_fyers_bars(self):
        app = create_app(india_market=object(), global_market=object(), chart_data=FakeChartData(),
                         market_lab=FakeMarketLab())
        try:
            response = app.test_client().get("/api/market-lab/smc?symbol=TCS&tf=5")
            self.assertEqual(response.status_code, 200)
            payload = response.get_json()
            self.assertEqual((payload["symbol"], payload["source"]), ("TCS", "Fyers"))
            self.assertLessEqual(len(payload["bars"]), 6)
            self.assertIn("fair_value_gaps", payload["analysis"])
        finally:
            close_app_stores(app)

    def test_market_lab_swing_endpoint_uses_daily_fyers_history(self):
        app = create_app(india_market=object(), global_market=object(), chart_data=FakeSwingChartData(),
                         market_lab=FakeMarketLab())
        try:
            response = app.test_client().get("/api/market-lab/swing?symbol=TCS")
            self.assertEqual(response.status_code, 200)
            payload = response.get_json()
            self.assertEqual(payload["source"], "Fyers daily candles")
            self.assertEqual(payload["strategy_count"], 23)
            self.assertEqual(len(payload["strategies"]), 23)
            self.assertEqual(payload["bars"], 280)
        finally:
            close_app_stores(app)

    def test_market_lab_swing_radar_scans_fno_universe(self):
        app = create_app(india_market=object(), global_market=object(), chart_data=FakeSwingChartData(),
                         market_lab=FakeMarketLab())
        try:
            client = app.test_client()
            invalid = client.get("/api/market-lab/swing/radar?limit=51")
            self.assertEqual(invalid.status_code, 400)
            response = client.get("/api/market-lab/swing/radar?limit=1")
            self.assertEqual(response.status_code, 200)
            payload = response.get_json()
            self.assertEqual((payload["source"], payload["scanned"]), ("Fyers daily candles", 1))
            self.assertEqual(payload["universe_source"], "NSE Securities in F&O")
        finally:
            close_app_stores(app)

    def test_ai_research_saved_run_endpoints_are_separate_from_signals(self):
        runner = self.app.extensions["ai_research_runner"]
        with tempfile.TemporaryDirectory() as directory:
            runner.project_root = Path(directory)
            try:
                saved_id = runner._run_store().save(
                    "research-job",
                    {"symbols": ["TCS"], "days": 30, "benchmark": "NIFTY50", "fee_bps": 5, "slippage_bps": 5},
                    {"tested": 3, "passed_count": 1, "winner_count": 1, "failed_count": 2,
                     "failure_summary": {"sharpe_oos": 2}, "periods": {}, "benchmark_returns": {},
                     "failed_candidates": []},
                )
                listed = self.client.get("/api/ai-research/saved-runs").get_json()
                detail = self.client.get(f"/api/ai-research/saved-runs/{saved_id}").get_json()
                self.assertEqual(listed[0]["params"]["symbols"], ["TCS"])
                self.assertEqual(detail["result"]["failure_summary"], {"sharpe_oos": 2})
            finally:
                if runner._saved_runs is not None:
                    runner._saved_runs.close()
                    runner._saved_runs = None

        with patch.object(runner, "start", return_value={"id": "analysis-only"}) as start:
            response = self.client.post("/api/ai-research/run", json={"symbols": "TCS"})
        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.get_json(), {"id": "analysis-only"})
        start.assert_called_once()
        self.assertEqual(self.store.query(), [])

    def test_ai_lens_webhook_is_separate_and_deduplicated(self):
        sample_path = (Path(__file__).resolve().parents[1] / "third_party" /
                       "tradingview-indicator-for-ai-agents" / "examples" / "sample_packet.json")
        packet = json.loads(sample_path.read_text(encoding="utf-8"))
        first = self.client.post("/api/webhook/tradingview?token=tv-secret", json=packet, environ_base=REMOTE)
        second = self.client.post("/api/webhook/tradingview?token=tv-secret", json=packet, environ_base=REMOTE)
        self.assertEqual(first.status_code, 200)
        self.assertTrue(first.get_json()["inserted"])
        self.assertFalse(second.get_json()["inserted"])
        self.assertEqual(self.store.query(), [])
        rows = self.client.get("/api/ai-lens/packets", environ_base=REMOTE,
                               headers={"X-Dashboard-Token": "dash-secret"}).get_json()
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["event"], rows[0]["symbol"]), ("LONG_SETUP", "BINANCE:HYPEUSDT.P"))
        invalid = self.client.post(
            "/api/webhook/tradingview?token=tv-secret",
            json={**packet, "schema": "ai-agent-lens/v2"},
            environ_base=REMOTE,
        )
        self.assertEqual(invalid.status_code, 400)
        detail = self.client.get(f"/api/ai-lens/packets/{rows[0]['id']}", environ_base=REMOTE,
                                 headers={"X-Dashboard-Token": "dash-secret"})
        self.assertEqual(detail.status_code, 200)
        prompt = self.client.get(f"/api/ai-lens/packets/{rows[0]['id']}/prompt", environ_base=REMOTE,
                                 headers={"X-Dashboard-Token": "dash-secret"})
        self.assertEqual(prompt.status_code, 200)
        self.assertIn("You are my chart analyst", prompt.get_json()["text"])

    def test_remote_access_requires_token(self):
        self.assertEqual(self.client.get("/api/health", environ_base=REMOTE).status_code, 403)
        self.assertEqual(self.client.post("/api/scan/now", environ_base=REMOTE).status_code, 403)
        self.assertEqual(self.client.post("/api/watchlist", json={"symbol": "NSE:TCS"},
                                          environ_base=REMOTE).status_code, 403)
        with_header = self.client.post("/api/scan/now", environ_base=REMOTE,
                                       headers={"X-Dashboard-Token": "dash-secret"})
        self.assertNotEqual(with_header.status_code, 403)
        saved = self.client.post("/api/watchlist", json={"symbol": "NSE:TCS"}, environ_base=REMOTE,
                                 headers={"X-Dashboard-Token": "dash-secret"})
        self.assertEqual(saved.status_code, 201)
        page = self.client.get("/performance?token=dash-secret", environ_base=REMOTE)
        self.assertEqual(page.status_code, 200)
        self.assertIn("dash_token=dash-secret", page.headers.get("Set-Cookie", ""))
        self.assertEqual(self.client.get("/api/health", environ_base=REMOTE).status_code, 200)  # cookie

    def test_remote_without_configured_token_is_read_only(self):
        app = create_app(india_market=object(), global_market=object(), store=self.store,
                         dashboard_token="", webhook_secret="")
        client = app.test_client()
        self.assertEqual(client.get("/performance", environ_base=REMOTE).status_code, 200)
        self.assertEqual(client.post("/api/demo", environ_base=REMOTE).status_code, 403)
        self.assertEqual(client.get("/agent-board", environ_base=REMOTE).status_code, 404)
        self.assertEqual(client.get("/api/agent-board/tasks", environ_base=REMOTE).status_code, 404)
        close_app_stores(app)

    def test_health_performance_and_export(self):
        self.store.add({"time": "2026-11-09T10:00:00", "symbol": "TCS", "signal": "BUY", "price": 100,
                        "target": 110, "stop_loss": 95, "confidence": 80, "reasons": ["a", "b"]})
        sid = self.store.query()[0]["id"]
        self.store.close_signal(sid, "TARGET", 110.0, "2026-11-09T11:00:00")

        health = self.client.get("/api/health").get_json()
        self.assertIn(health["market"]["phase"], {"open", "pre_open", "closed", "weekend", "holiday"})
        self.assertTrue(health["db"])
        self.assertEqual(set(health["providers"]), {"fyers", "global"})

        perf = self.client.get("/api/performance?range=all").get_json()
        self.assertEqual(perf["summary"]["trades"], 1)
        self.assertEqual(perf["trades"][0]["outcome"], "TARGET")
        self.assertEqual(self.client.get("/api/performance?from=bad").status_code, 400)

        csv = self.client.get("/api/signals/export.csv?range=all")
        self.assertEqual(csv.mimetype, "text/csv")
        text = csv.get_data(as_text=True)
        self.assertIn("r_multiple", text.splitlines()[0])
        self.assertIn("TCS", text)
        self.assertIn("a | b", text)

    def test_pages_render_with_shared_nav(self):
        root = self.client.get("/")
        self.assertEqual(root.status_code, 302)
        self.assertEqual(root.headers["Location"], "/terminal")       # the NSE BOT tab is the Terminal
        for path in ("/performance", "/terminal", "/chart", "/data-lab"):
            html = self.client.get(path).get_data(as_text=True)
            self.assertIn('id="gnBar"', html, path)
            self.assertIn('href="/performance"', html, path)
            self.assertNotIn('href="/ai-lens"', html, path)
            self.assertIn('href="/ai-research"', html, path)
            self.assertNotIn('>Signals</span>', html, path)
            self.assertNotIn('class="gn-brand"', html, path)
            self.assertNotIn('href="/"', html, path)
            self.assertIn('href="/terminal" title="📈 NSE BOT"><span>📈 NSE BOT</span>', html, path)
            self.assertNotIn('<span>Terminal</span>', html, path)
            self.assertNotIn('href="/watchlist"', html, path)
            self.assertIn('href="/chart"', html, path)
            self.assertIn('href="/data-lab"', html, path)
            self.assertNotIn('href="/market-lab"', html, path)
            self.assertNotIn('href="/agent-board"', html, path)
            self.assertNotIn('href="/resources"', html, path)
            self.assertNotIn('href="/wickline"', html, path)
            self.assertNotIn('href="/nes"', html, path)
        self.assertEqual(self.client.get("/ai-lens").status_code, 404)
        ai_research = self.client.get("/ai-research")
        self.assertEqual(ai_research.status_code, 200)
        self.assertIn("Full research team", ai_research.get_data(as_text=True))
        self.assertEqual(self.client.get("/api/tradingagents/status").status_code, 200)
        chart = self.client.get("/chart").get_data(as_text=True)
        self.assertIn("name: 'VWAP + EMA 20'", chart)
        self.assertIn("loadSharedFavs", chart)
        self.assertEqual(self.client.get("/watchlist").status_code, 404)   # orphan page removed; API stays
        manifest = self.client.get("/api/pine/manifest").get_json()
        self.assertIn("AI Agent Lens", [item["name"] for item in manifest])
        invalid_research = self.client.post("/api/ai-research/run", json={"symbols": "BAD/SYM"})
        self.assertEqual(invalid_research.status_code, 400)
        invalid_tradingagents = self.client.post(
            "/api/tradingagents/run",
            json={"analysis_type": "unknown", "question": "Analyze TCS"},
        )
        self.assertEqual(invalid_tradingagents.status_code, 400)
        self.assertEqual(self.client.get("/api/tradingagents/runs/unknown", environ_base=REMOTE).status_code, 403)
        self.assertIn('plot(ta.vwap(hlc3), "VWAP"', chart)
        self.assertIn('plot(ta.ema(close, 20), "EMA 20"', chart)
        indicators = self.client.get("/api/pine/manifest").get_json()
        smc = next(item for item in indicators if item["id"] == "ict-five-entry-models")
        self.assertIn("Unicorn long retest", smc["script"])
        self.assertEqual(self.client.get("/nes").status_code, 404)

    def test_removed_developer_tool_routes_are_not_available(self):
        for path in ("/agent-board", "/resources", "/api/agent-board/tasks"):
            self.assertEqual(self.client.get(path).status_code, 404, path)

    def test_terminal_page_renders_with_nav_and_workspace(self):
        html = self.client.get("/terminal").get_data(as_text=True)
        self.assertIn('id="gnBar"', html)
        self.assertIn('href="/terminal"', html)
        self.assertIn("sharedWatchCache", html)
        self.assertIn("class Chart", html)             # the script survived Jinja (raw block) intact
        self.assertIn("/api/chart/bars", html)
        self.assertIn("pinets@0.13.1", html)           # Pine scripts run through the pinned PineTS build

    def test_terminal_has_reference_style_workspace_without_order_controls(self):
        html = self.client.get("/terminal").get_data(as_text=True)
        for marker in ('class="drawbar"', 'data-draw="fib"', 'id="hideDrawBtn"', 'id="details"',
                       'data-scale="pct"', 'data-scale="log"', 'data-scale="auto"', 'id="sideTabs"',
                       "function drawDetails", "fibLevels"):
            self.assertIn(marker, html)
        self.assertIn("read-only", html)
        for order_control in ('title="Buy"', 'title="Sell"', "Scalper", "Account Manager", "place_order"):
            self.assertNotIn(order_control, html)

    def test_dedicated_lightweight_charts_page_is_removed(self):
        response = self.client.get("/lightweight-charts")
        self.assertEqual(response.status_code, 404)
        nav = self.client.get("/market").get_data(as_text=True)
        self.assertNotIn('href="/lightweight-charts"', nav)


if __name__ == "__main__":
    unittest.main()
