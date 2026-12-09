import unittest
from types import SimpleNamespace

from dashboard.app import create_app
from storage.paper_desk_store import PaperDeskStore

REMOTE = {"REMOTE_ADDR": "192.168.1.50"}


class PaperDeskLedgerTests(unittest.TestCase):
    def setUp(self):
        self.desk = PaperDeskStore(":memory:", starting_capital=100000)

    def test_average_cost_partial_close_and_reversal(self):
        self.desk.place("NSE:TCS", "BUY", 10, 100)
        self.desk.place("NSE:TCS", "BUY", 10, 110)           # avg 105
        self.desk.place("NSE:TCS", "SELL", 5, 120)           # +75 realized, 15 left
        reversal = self.desk.place("NSE:TCS", "SELL", 20, 90)  # closes 15 (−225), opens 5 short @ 90

        ledger = self.desk.ledger()
        self.assertEqual([t["pnl"] for t in reversed(ledger["trades"])], [75.0, -225.0])
        self.assertEqual(ledger["trades"][0]["id"], reversal["id"])
        [position] = ledger["positions"]
        self.assertEqual((position["side"], position["qty"], position["avg_price"]), ("SHORT", -5, 90))
        self.assertEqual(ledger["stats"]["realized_inr"], -150.0)
        self.assertEqual(ledger["stats"]["balance_inr"], 99850.0)
        self.assertEqual(ledger["stats"]["win_rate"], 50.0)
        self.assertEqual(self.desk.close_order("NSE:TCS"), {"symbol": "NSE:TCS", "side": "BUY", "qty": 5})

    def test_short_profit_and_non_inr_markets_stay_out_of_rupee_totals(self):
        self.desk.place("FX:EURUSD", "SELL", 1000, 1.10)
        self.desk.place("FX:EURUSD", "BUY", 1000, 1.05)
        ledger = self.desk.ledger()
        self.assertAlmostEqual(ledger["trades"][0]["pnl"], 50.0)
        self.assertIsNone(ledger["trades"][0]["currency"])
        self.assertEqual(ledger["stats"]["realized_inr"], 0)
        self.assertEqual(ledger["positions"], [])
        self.assertIsNone(self.desk.close_order("FX:EURUSD"))

    def test_rejects_bad_orders(self):
        for args in (("TCS", "BUY", 1, 10), ("NSE:TCS", "HOLD", 1, 10), ("NSE:TCS", "BUY", 0, 10),
                     ("NSE:TCS", "BUY", 1.5, 10), ("NSE:TCS", "BUY", 1, float("nan")), ("NSE:TCS", "BUY", True, 10)):
            with self.assertRaises(ValueError, msg=args):
                self.desk.place(*args)
        self.desk.place("BINANCE:BTCUSDT", "BUY", 0.25, 50000)   # fractional allowed outside NSE/BSE

    def test_journal_links_to_trades_and_validates(self):
        self.desk.place("NSE:INFY", "BUY", 1, 100)
        close = self.desk.place("NSE:INFY", "SELL", 1, 101)
        entry = self.desk.add_journal({"trade_id": close["id"], "setup": "ORB", "emotion": "calm", "rating": 4,
                                       "notes": "Followed the plan", "tags": "orb, nifty"})
        self.assertEqual(entry["symbol"], "NSE:INFY")
        updated = self.desk.update_journal(entry["id"], {"trade_id": close["id"], "lesson": "Size up slowly"})
        self.assertEqual(updated["lesson"], "Size up slowly")
        for bad in ({}, {"notes": "x", "emotion": "angry"}, {"notes": "x", "rating": 6}, {"notes": "x", "trade_id": 999}):
            with self.assertRaises(ValueError, msg=bad):
                self.desk.add_journal(bad)
        self.desk.reset(50000)
        self.assertEqual(self.desk.ledger()["fills"], [])
        self.assertIsNone(self.desk.journal()[0]["trade_id"])       # notes survive a reset, unlinked
        self.assertTrue(self.desk.delete_journal(entry["id"]))


class FakeChart:
    def __init__(self, close=None, error=None):
        self.close, self.error, self.calls = close, error, []

    def bars(self, provider, ticker, tf, frm_ms=None, to_ms=None, limit=None):
        self.calls.append((provider, ticker))
        if self.error:
            raise self.error
        return [{"time": 1, "open": 1, "high": 1, "low": 1, "close": self.close}]


class PaperDeskRouteTests(unittest.TestCase):
    def client(self, chart):
        # An in-memory database keeps these tests away from the real signal database.
        return create_app(chart_data=chart, store=SimpleNamespace(path=":memory:")).test_client()

    def test_server_price_is_used_and_chart_price_is_only_a_labelled_fallback(self):
        chart = FakeChart(close=2500.0)
        client = self.client(chart)
        res = client.post("/api/paper-desk/orders", json={"symbol": "nse:tcs", "side": "BUY", "qty": 2, "price": 1})
        self.assertEqual(res.status_code, 201)
        self.assertEqual((res.get_json()["fill"]["price"], res.get_json()["fill"]["price_source"]), (2500.0, "server"))
        self.assertEqual(chart.calls[-1], ("fyers", "NSE:TCS"))

        chart.error = RuntimeError("Fyers limit reached")
        fallback = client.post("/api/paper-desk/orders", json={"symbol": "NSE:TCS", "close": True, "price": 2550})
        self.assertEqual(fallback.get_json()["fill"]["price_source"], "chart")
        self.assertEqual(fallback.get_json()["positions"], [])
        self.assertEqual(fallback.get_json()["trades"][0]["pnl"], 100.0)

        no_price = client.post("/api/paper-desk/orders", json={"symbol": "BINANCE:ETHUSDT", "side": "BUY", "qty": 1})
        self.assertEqual(no_price.status_code, 503)
        self.assertEqual(client.post("/api/paper-desk/orders", json={"symbol": "NSE:TCS", "close": True}).status_code, 400)

    def test_writes_are_guarded_for_remote_devices(self):
        client = self.client(FakeChart(close=10.0))
        self.assertEqual(client.get("/api/paper-desk", environ_base=REMOTE).status_code, 200)
        for path, body in (("/api/paper-desk/orders", {"symbol": "NSE:TCS", "side": "BUY", "qty": 1}),
                           ("/api/paper-desk/journal", {"notes": "x"}), ("/api/paper-desk/reset", {})):
            self.assertEqual(client.post(path, json=body, environ_base=REMOTE).status_code, 403, path)
        created = client.post("/api/paper-desk/journal", json={"notes": "Morning plan"})
        self.assertEqual(created.status_code, 201)
        entry_id = created.get_json()["id"]
        self.assertEqual(client.put(f"/api/paper-desk/journal/{entry_id}", json={"notes": "x"}, environ_base=REMOTE).status_code, 403)
        self.assertEqual(client.delete(f"/api/paper-desk/journal/{entry_id}").status_code, 200)
        self.assertEqual(client.delete(f"/api/paper-desk/journal/{entry_id}").status_code, 404)

    def test_chart_page_has_ticket_and_panels(self):
        html = self.client(FakeChart(close=1.0)).get("/chart").get_data(as_text=True)
        for marker in ('id="qt"', "Simulated", "registerSidePanel({ id: 'nse-paper'", "registerSidePanel({ id: 'nse-journal'",
                       "registerRendererLayer({ id: 'nse-paper-positions'", "/api/paper-desk/orders"):
            self.assertIn(marker, html)


if __name__ == "__main__":
    unittest.main()
