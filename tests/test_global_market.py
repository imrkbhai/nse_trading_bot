import unittest
from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from tradingview_ta.technicals import Compute

from market.global_market import (
    COLUMNS,
    INSTRUMENTS,
    GlobalMarketService,
    RateLimited,
    fetch_scanner,
    forex_market_open,
    forex_sessions,
    rating,
)

NY = ZoneInfo("America/New_York")
LONDON = ZoneInfo("Europe/London")


def fake_fetch(screener, symbols):
    return {
        sym: {"close": 100.0, "change": 0.5, "open": 99.0, "high": 101.0, "low": 98.0,
              "Recommend.All|15": 0.3, "Recommend.All|60": -0.6}
        for sym in symbols
    }


class SessionTests(unittest.TestCase):
    def test_weekend_close_boundaries(self):
        self.assertTrue(forex_market_open(datetime(2026, 11, 6, 16, 59, tzinfo=NY)))   # Friday
        self.assertFalse(forex_market_open(datetime(2026, 11, 6, 17, 0, tzinfo=NY)))
        self.assertFalse(forex_market_open(datetime(2026, 11, 7, 12, 0, tzinfo=NY)))   # Saturday
        self.assertFalse(forex_market_open(datetime(2026, 11, 8, 16, 59, tzinfo=NY)))  # Sunday
        self.assertTrue(forex_market_open(datetime(2026, 11, 8, 17, 0, tzinfo=NY)))

    def test_london_session_uses_local_time(self):
        sessions = {s["name"]: s for s in forex_sessions(datetime(2026, 11, 4, 10, 0, tzinfo=LONDON))}
        self.assertTrue(sessions["London"]["open"])
        self.assertEqual(sessions["London"]["local_time"], "10:00")
        self.assertFalse(sessions["Sydney"]["open"])

    def test_no_sessions_open_on_weekend(self):
        sessions = forex_sessions(datetime(2026, 11, 7, 12, 0, tzinfo=NY))
        self.assertFalse(any(s["open"] for s in sessions))


class RatingTests(unittest.TestCase):
    def test_thresholds_match_tradingview_ta(self):
        for v in (-1, -0.51, -0.5, -0.3, -0.1, 0, 0.1, 0.11, 0.5, 0.51, 1):
            self.assertEqual(rating(v), Compute.Recommend(v), v)
        self.assertIsNone(rating(None))


class FetchTests(unittest.TestCase):
    def test_maps_columns_by_symbol(self):
        seen = {}

        def post(url, json, timeout):
            seen.update(url=url, json=json)
            return SimpleNamespace(status_code=200, raise_for_status=lambda: None,
                                   json=lambda: {"data": [{"s": "OANDA:XAUUSD", "d": list(range(len(COLUMNS)))}]})

        rows = fetch_scanner("cfd", ["OANDA:XAUUSD"], post=post)
        self.assertEqual(seen["url"], "https://scanner.tradingview.com/cfd/scan")
        self.assertEqual(seen["json"]["columns"], COLUMNS)
        self.assertEqual(rows["OANDA:XAUUSD"]["close"], 0)
        self.assertEqual(rows["OANDA:XAUUSD"]["Recommend.All|60"], 6)

    def test_429_raises_rate_limited(self):
        post = lambda *a, **k: SimpleNamespace(status_code=429)
        with self.assertRaises(RateLimited):
            fetch_scanner("cfd", ["OANDA:XAUUSD"], post=post)


class ServiceTests(unittest.TestCase):
    def test_refresh_builds_snapshot_with_ratings(self):
        svc = GlobalMarketService(fetch=fake_fetch)
        self.assertTrue(svc.refresh())
        snap = svc.snapshot()

        self.assertEqual(snap["status"], "ok")
        self.assertEqual(len(snap["instruments"]), len(INSTRUMENTS))
        gold = next(i for i in snap["instruments"] if i["id"] == "XAUUSD")
        self.assertEqual(gold["tv_symbol"], "OANDA:XAUUSD")
        self.assertEqual(gold["ratings"], {"15m": "BUY", "1h": "STRONG_SELL"})
        self.assertEqual({i["group"] for i in snap["instruments"]}, {"commodity", "forex", "crypto", "global"})
        market_ids = {i["id"] for i in snap["instruments"]}
        self.assertTrue({
            "XAUUSD", "XAGUSD", "XPTUSD", "XCUUSD", "USOIL", "UKOIL", "NATGAS",
            "BTCUSDT", "ETHUSDT", "BNBUSDT", "SOLUSDT", "XRPUSDT", "ADAUSDT",
            "DOGEUSDT", "AVAXUSDT", "DOTUSDT", "LINKUSDT", "POLUSDT", "LTCUSDT",
            "AUDJPY", "EURCHF", "USDINR", "DXY", "SP500", "DOW", "NASDAQ",
            "FTSE100", "DAX", "CAC40", "NIKKEI", "HANGSENG", "SHANGHAI",
            "NIFTY50", "SENSEX", "ASX200", "KOSPI",
        } <= market_ids)
        self.assertFalse({"EURINR", "GBPINR"} & market_ids)

    def test_failure_keeps_last_prices_marks_stale_and_backs_off(self):
        calls = {"fail": False}

        def flaky(screener, symbols):
            if calls["fail"]:
                raise RateLimited("TradingView rate limit (HTTP 429), backing off")
            return fake_fetch(screener, symbols)

        svc = GlobalMarketService(refresh_seconds=10, fetch=flaky)
        svc.refresh()
        self.assertEqual(svc.next_delay(), 10)
        calls["fail"] = True

        self.assertFalse(svc.refresh())
        snap = svc.snapshot()
        self.assertEqual(snap["status"], "stale")
        self.assertIn("429", snap["message"])
        self.assertEqual(len(snap["instruments"]), len(INSTRUMENTS))
        self.assertEqual(svc.next_delay(), 20)
        for _ in range(10):
            svc.refresh()
        self.assertEqual(svc.next_delay(), 120)

        calls["fail"] = False
        svc.refresh()
        self.assertEqual(svc.next_delay(), 10)

    def test_missing_symbols_are_skipped(self):
        def partial(screener, symbols):
            data = fake_fetch(screener, symbols)
            data.pop("BINANCE:ETHUSDT", None)
            return data

        svc = GlobalMarketService(fetch=partial)
        svc.refresh()
        ids = {i["id"] for i in svc.snapshot()["instruments"]}
        self.assertNotIn("ETHUSDT", ids)
        self.assertIn("XAUUSD", ids)


if __name__ == "__main__":
    unittest.main()
