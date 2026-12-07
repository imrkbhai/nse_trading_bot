import unittest
from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from market.india_market import (
    FyersAuthError,
    IndiaMarketService,
    build_snapshot,
    is_nse_session,
    load_nifty50_constituents,
    parse_market_open,
    parse_nse_market_data,
    parse_quotes,
    rank_intraday_candidates,
)
from unittest.mock import patch

IST = ZoneInfo("Asia/Kolkata")
# Exact response Fyers returns for an expired token.
EXPIRED = {"s": "error", "code": -15, "message": "Please provide valid token"}


def quote(symbol, lp, chp, **extra):
    v = {"lp": lp, "ch": lp * chp / 100, "chp": chp, "open_price": lp, "high_price": lp + 1,
         "low_price": lp - 1, "prev_close_price": lp - 0.5, "volume": 1000}
    v.update(extra)
    return {"n": symbol, "s": "ok", "v": v}


class FakeFyers:
    def __init__(self, quotes_resp=None, history_resp=None, status_resp=None):
        self.quotes_resp = quotes_resp
        self.history_resp = history_resp
        self.status_resp = status_resp or {"s": "ok", "marketStatus": []}
        self.quote_calls = []

    def quotes(self, data):
        self.quote_calls.append(data["symbols"].split(","))
        return self.quotes_resp

    def history(self, data):
        return self.history_resp

    def market_status(self):
        return self.status_resp


STOCKS = [
    {"symbol": "NSE:AAA-EQ", "name": "AAA", "industry": "IT"},
    {"symbol": "NSE:BBB-EQ", "name": "BBB", "industry": "Bank"},
    {"symbol": "NSE:CCC-EQ", "name": "CCC", "industry": "Auto"},
    {"symbol": "NSE:DDD-EQ", "name": "DDD", "industry": "Pharma"},
]


class ParsingTests(unittest.TestCase):
    def test_parse_quotes_skips_failed_items(self):
        resp = {"s": "ok", "d": [
            quote("NSE:NIFTY50-INDEX", 25000.0, 0.5),
            {"n": "NSE:BAD-EQ", "s": "error", "v": {"errmsg": "invalid symbol"}},
        ]}
        quotes = parse_quotes(resp)
        self.assertEqual(list(quotes), ["NSE:NIFTY50-INDEX"])
        self.assertEqual(quotes["NSE:NIFTY50-INDEX"]["ltp"], 25000.0)
        self.assertEqual(quotes["NSE:NIFTY50-INDEX"]["prev_close"], 24999.5)

    def test_expired_token_raises_auth_error(self):
        with self.assertRaises(FyersAuthError):
            parse_quotes(EXPIRED)

    def test_other_errors_are_not_auth_errors(self):
        with self.assertRaises(RuntimeError) as ctx:
            parse_quotes({"s": "error", "code": -300, "message": "rate limited"})
        self.assertNotIsInstance(ctx.exception, FyersAuthError)

    def test_parse_market_open_reads_nse_cash_segment(self):
        resp = {"s": "ok", "marketStatus": [
            {"exchange": 10, "segment": 11, "status": "CLOSED"},
            {"exchange": 10, "segment": 10, "status": "OPEN"},
        ]}
        self.assertTrue(parse_market_open(resp))
        self.assertIsNone(parse_market_open(EXPIRED))

    def test_parse_market_open_ignores_block_deal_and_auction_sessions(self):
        resp = {"s": "ok", "marketStatus": [
            {"exchange": 10, "segment": 10, "market_type": "BLOCK_DEAL", "status": "CLOSED"},
            {"exchange": 10, "segment": 10, "market_type": "AUCTION", "status": "CLOSED"},
            {"exchange": 10, "segment": 10, "market_type": "NORMAL", "status": "OPEN"},
        ]}
        self.assertTrue(parse_market_open(resp))

    def test_session_clock(self):
        self.assertTrue(is_nse_session(datetime(2026, 11, 2, 10, 0, tzinfo=IST)))      # Monday
        self.assertFalse(is_nse_session(datetime(2026, 11, 2, 15, 31, tzinfo=IST)))
        self.assertFalse(is_nse_session(datetime(2026, 11, 1, 10, 0, tzinfo=IST)))     # Sunday


class SnapshotTests(unittest.TestCase):
    def test_breadth_gainers_and_losers(self):
        quotes = parse_quotes({"s": "ok", "d": [
            quote("NSE:NIFTY50-INDEX", 25000.0, 0.4),
            quote("NSE:NIFTYIT-INDEX", 40000.0, -1.0),
            quote("NSE:NIFTYAUTO-INDEX", 23000.0, 2.0),
            quote("NSE:AAA-EQ", 100.0, 3.0),
            quote("NSE:BBB-EQ", 200.0, -2.0),
            quote("NSE:CCC-EQ", 300.0, 0.0),
            # DDD has no quote and must be ignored.
        ]})
        snap = build_snapshot(quotes, STOCKS, True, datetime(2026, 11, 2, 10, tzinfo=IST))

        self.assertEqual(snap["breadth"], {"advances": 1, "declines": 1, "unchanged": 1, "total": 3})
        self.assertEqual([s["name"] for s in snap["gainers"]], ["AAA"])
        self.assertEqual([s["name"] for s in snap["losers"]], ["BBB"])
        self.assertEqual([s["name"] for s in snap["sectors"]], ["Auto", "IT"])
        self.assertEqual([i["name"] for i in snap["indices"]], ["NIFTY 50", "NIFTY IT"])
        self.assertEqual(snap["stocks"][0]["industry"], "IT")

    def test_intraday_candidates_rank_volume_and_day_range(self):
        stocks = [
            {"symbol": "NSE:AAA-EQ", "name": "AAA", "ltp": 101, "change_pct": 1,
             "volume": 100, "prev_close": 100, "high": 101, "low": 100},
            {"symbol": "NSE:BBB-EQ", "name": "BBB", "ltp": 102, "change_pct": 2,
             "volume": 200, "prev_close": 100, "high": 108, "low": 100},
            {"symbol": "NSE:CCC-EQ", "name": "CCC", "ltp": 100.5, "change_pct": 0.5,
             "volume": 300, "prev_close": 100, "high": 104, "low": 100},
            {"symbol": "NSE:DDD-EQ", "name": "DDD", "ltp": 100, "change_pct": 0,
             "volume": 0, "prev_close": 100, "high": 100, "low": 100},
        ]

        candidates = rank_intraday_candidates(stocks, limit=2)

        self.assertEqual([candidate["name"] for candidate in candidates], ["CCC", "BBB"])
        self.assertEqual(candidates[0]["range_pct"], 4)
        self.assertEqual(candidates[0]["score"], 85.0)


class ConstituentTests(unittest.TestCase):
    def test_parses_nse_csv(self):
        rows = "\n".join(f"Co {i},Ind{i},SYM{i},EQ,INE{i}" for i in range(50))
        text = "Company Name,Industry,Symbol,Series,ISIN Code\n" + rows
        resp = SimpleNamespace(text=text, raise_for_status=lambda: None)
        result = load_nifty50_constituents(get=lambda *a, **k: resp)
        self.assertEqual(len(result), 50)
        self.assertEqual(result[0], {"name": "SYM0", "industry": "Ind0", "symbol": "NSE:SYM0-EQ"})

    def test_falls_back_when_download_fails(self):
        def boom(*a, **k):
            raise OSError("offline")
        result = load_nifty50_constituents(get=boom)
        self.assertEqual(len(result), 50)
        self.assertIn({"symbol": "NSE:RELIANCE-EQ", "name": "RELIANCE", "industry": ""}, result)


class NseMarketParsingTests(unittest.TestCase):
    def test_normalizes_nse_indices_and_nifty50_quotes(self):
        payload = {
            "indices": {"data": [
                {"index": "NIFTY 50", "last": "25,000.00", "variation": "100", "percentChange": "0.4",
                 "open": "24,950", "high": "25,020", "low": "24,900", "previousClose": "24,900"},
                {"indexSymbol": "NIFTY BANK", "last": 55_000, "previousClose": 54_500},
            ]},
            "equities": {"data": [
                {"symbol": f"SYM{i}", "companyName": f"Company {i}", "industry": "IT",
                 "lastPrice": 100 + i, "change": 1, "pChange": 1, "open": 99,
                 "dayHigh": 102, "dayLow": 98, "previousClose": 99, "totalTradedVolume": 1000}
                for i in range(50)
            ]},
        }

        quotes, constituents = parse_nse_market_data(payload)

        self.assertEqual(quotes["NSE:NIFTY50-INDEX"]["ltp"], 25000)
        self.assertEqual(quotes["NSE:NIFTY50-INDEX"]["prev_close"], 24900)
        self.assertEqual(quotes["NSE:NIFTYBANK-INDEX"]["ltp"], 55000)
        self.assertEqual(quotes["NSE:SYM0-EQ"]["volume"], 1000)
        self.assertEqual(len(constituents), 50)
        self.assertEqual(constituents[0]["industry"], "IT")

    def test_rejects_incomplete_nse_constituent_snapshot(self):
        with self.assertRaisesRegex(RuntimeError, "incomplete"):
            parse_nse_market_data({
                "indices": {"data": [{"index": "NIFTY 50", "last": 25000}]},
                "equities": {"data": [{"symbol": "TCS", "lastPrice": 3000}]},
            })


class ServiceTests(unittest.TestCase):
    def make(self, fake):
        return IndiaMarketService(SimpleNamespace(fyers=fake), constituents=STOCKS)

    def test_refresh_stores_snapshot(self):
        fake = FakeFyers(quotes_resp={"s": "ok", "d": [quote("NSE:NIFTY50-INDEX", 25000.0, 0.4)]})
        svc = self.make(fake)
        self.assertTrue(svc.refresh())
        self.assertEqual(svc.snapshot()["status"], "ok")
        self.assertTrue(all(len(batch) <= 50 for batch in fake.quote_calls))

    def test_nse_refresh_is_primary_and_avoids_fyers_when_successful(self):
        payload = {
            "indices": {"data": [{"index": "NIFTY 50", "last": 25000, "previousClose": 24900}]},
            "equities": {"data": [
                {"symbol": f"SYM{i}", "lastPrice": 100 + i, "previousClose": 99, "totalTradedVolume": 100}
                for i in range(50)
            ]},
        }
        fake = FakeFyers()
        svc = IndiaMarketService(
            SimpleNamespace(fyers=fake),
            refresh_seconds=5,
            nse_market_fetch=lambda: payload,
        )

        self.assertEqual(svc.refresh_seconds, 30)
        self.assertTrue(svc.refresh())
        self.assertEqual(svc.snapshot()["source"], "NSE website")
        self.assertEqual(svc.snapshot()["status"], "ok")
        self.assertEqual(svc.quotes()["NSE:NIFTY50-INDEX"]["ltp"], 25000)
        self.assertEqual(fake.quote_calls, [])

    def test_fyers_fallback_is_explicit_when_nse_website_fails(self):
        fake = FakeFyers(quotes_resp={"s": "ok", "d": [quote("NSE:NIFTY50-INDEX", 25000.0, 0.4)]})
        svc = IndiaMarketService(
            SimpleNamespace(fyers=fake),
            constituents=STOCKS,
            nse_market_fetch=lambda: (_ for _ in ()).throw(RuntimeError("HTTP 503")),
        )

        self.assertTrue(svc.refresh())
        snapshot = svc.snapshot()
        self.assertEqual(snapshot["status"], "fallback")
        self.assertEqual(snapshot["source"], "Fyers fallback")
        self.assertIn("NSE website data unavailable (HTTP 503)", snapshot["message"])

    def test_intraday_candidates_freeze_at_first_valid_refresh_after_920(self):
        def stock_quote(symbol, price, change_pct, volume, high, low):
            return quote(
                symbol, price, change_pct, volume=volume,
                high_price=high, low_price=low, prev_close_price=100,
            )

        fake = FakeFyers(quotes_resp={"s": "ok", "d": [
            stock_quote("NSE:AAA-EQ", 101, 1, 100, 102, 100),
            stock_quote("NSE:BBB-EQ", 102, 2, 200, 108, 100),
            stock_quote("NSE:CCC-EQ", 100.5, 0.5, 300, 104, 100),
            stock_quote("NSE:DDD-EQ", 100, 0, 400, 101, 100),
        ]})
        svc = self.make(fake)

        with patch("market.india_market.datetime") as mock_datetime:
            mock_datetime.now.return_value = datetime(2026, 11, 6, 9, 19, tzinfo=IST)
            self.assertTrue(svc.refresh())
        self.assertFalse(svc.snapshot()["intraday_candidates_ready"])

        with patch("market.india_market.datetime") as mock_datetime:
            mock_datetime.now.return_value = datetime(2026, 11, 6, 9, 20, tzinfo=IST)
            self.assertTrue(svc.refresh())
        captured = svc.snapshot()
        self.assertTrue(captured["intraday_candidates_ready"])
        self.assertEqual(captured["intraday_candidates_at"], "2026-11-06T09:20:00+05:30")

        fake.quotes_resp = {"s": "ok", "d": [
            stock_quote("NSE:AAA-EQ", 101, 1, 400, 102, 100),
            stock_quote("NSE:BBB-EQ", 102, 2, 300, 108, 100),
            stock_quote("NSE:CCC-EQ", 100.5, 0.5, 200, 104, 100),
            stock_quote("NSE:DDD-EQ", 100, 0, 100, 101, 100),
        ]}
        with patch("market.india_market.datetime") as mock_datetime:
            mock_datetime.now.return_value = datetime(2026, 11, 6, 9, 21, tzinfo=IST)
            self.assertTrue(svc.refresh())
        self.assertEqual(svc.snapshot()["intraday_candidates"], captured["intraday_candidates"])

    def test_expired_token_flags_auth_error_and_keeps_last_data(self):
        fake = FakeFyers(quotes_resp={"s": "ok", "d": [quote("NSE:NIFTY50-INDEX", 25000.0, 0.4)]})
        svc = self.make(fake)
        svc.refresh()
        fake.quotes_resp = EXPIRED

        self.assertFalse(svc.refresh())
        snap = svc.snapshot()
        self.assertEqual(snap["status"], "auth_error")
        self.assertIn("auth_fyers.py", snap["message"])
        self.assertEqual(snap["indices"][0]["ltp"], 25000.0)

    def test_chart_rejects_unknown_symbols_and_resolutions(self):
        svc = self.make(FakeFyers())
        with self.assertRaises(ValueError):
            svc.chart("NSE:UNKNOWN-EQ")
        with self.assertRaises(ValueError):
            svc.chart("NSE:NIFTY50-INDEX", "60")

    def test_chart_keeps_only_latest_session_in_ist(self):
        day1 = int(datetime(2026, 10, 30, 15, 25, tzinfo=IST).timestamp())
        day2 = int(datetime(2026, 11, 2, 9, 15, tzinfo=IST).timestamp())
        fake = FakeFyers(history_resp={"s": "ok", "candles": [
            [day1, 1, 2, 0.5, 1.5, 10],
            [day2, 2, 3, 1.5, 2.5, 10],
            [day2 + 300, 2.5, 3.5, 2, 3, 10],
        ]})
        bars = self.make(fake).chart("NSE:AAA-EQ", "5")
        self.assertEqual(len(bars), 2)
        self.assertEqual(bars[0]["time"], day2 + 19800)
        self.assertEqual(bars[0]["close"], 2.5)

    def test_chart_expired_token_raises(self):
        with self.assertRaises(FyersAuthError):
            self.make(FakeFyers(history_resp=EXPIRED)).chart("NSE:NIFTY50-INDEX")


if __name__ == "__main__":
    unittest.main()
