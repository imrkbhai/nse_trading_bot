import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from alerts.tradingview_webhook import WebhookError, parse_payload
from dashboard.app import create_app
from shared_state import state
from storage.signal_store import SignalStore
from storage.watchlist_store import WatchlistStore

REMOTE = {"REMOTE_ADDR": "192.168.1.50"}


class FakeNotifier:
    def __init__(self):
        self.sent = []

    def notify_text(self, text):
        self.sent.append(text)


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
                              dashboard_token="dash-secret", webhook_secret="tv-secret", notifier=self.notifier)
        self.client = self.app.test_client()

    def tearDown(self):
        self.app.extensions["watchlist_store"].close()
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
        disabled_app.extensions["watchlist_store"].close()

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
            app.extensions["watchlist_store"].close()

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
        app.extensions["watchlist_store"].close()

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
        for path in ("/performance", "/", "/watchlist", "/ai-lens", "/ai-research"):
            html = self.client.get(path).get_data(as_text=True)
            self.assertIn('id="gnBar"', html, path)
            self.assertIn('href="/performance"', html, path)
            self.assertNotIn('href="/watchlist"', html, path)
            self.assertIn('href="/chart"', html, path)
            self.assertNotIn('href="/wickline"', html, path)
            self.assertNotIn('href="/nes"', html, path)
        home = self.client.get("/").get_data(as_text=True)
        self.assertIn("Market health", home)
        chart = self.client.get("/pine-chart").get_data(as_text=True)
        self.assertIn("name: 'VWAP + EMA 20'", chart)
        self.assertIn("loadSharedFavs", chart)
        research = self.client.get("/ai-research").get_data(as_text=True)
        self.assertIn("Rejected candidates", research)
        self.assertIn("compareSavedRuns", research)
        manifest = self.client.get("/api/pine/manifest").get_json()
        self.assertIn("AI Agent Lens", [item["name"] for item in manifest])
        invalid_research = self.client.post("/api/ai-research/run", json={"symbols": "BAD/SYM"})
        self.assertEqual(invalid_research.status_code, 400)
        self.assertIn('plot(ta.vwap(hlc3), "VWAP"', chart)
        self.assertIn('plot(ta.ema(close, 20), "EMA 20"', chart)
        indicators = self.client.get("/api/pine/manifest").get_json()
        smc = next(item for item in indicators if item["id"] == "ict-five-entry-models")
        self.assertIn("Unicorn long retest", smc["script"])
        self.assertEqual(self.client.get("/nes").status_code, 404)

    def test_terminal_page_renders_with_nav_and_workspace(self):
        html = self.client.get("/terminal").get_data(as_text=True)
        self.assertIn('id="gnBar"', html)
        self.assertIn('href="/terminal"', html)
        self.assertIn("sharedWatchCache", html)
        self.assertIn("class Chart", html)             # the script survived Jinja (raw block) intact
        self.assertIn("/api/chart/bars", html)
        self.assertIn("pinets@0.13.1", html)           # Pine scripts run through the pinned PineTS build


if __name__ == "__main__":
    unittest.main()
