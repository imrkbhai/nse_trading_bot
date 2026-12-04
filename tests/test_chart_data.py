import json
import time
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import mock
from zoneinfo import ZoneInfo

import pandas as pd

from market.chart_data import (
    AUTH_RETRY_SECONDS,
    ChartDataError,
    ChartDataService,
    _to_bars,
    fallback_catalog,
    fx_calendar,
    nse_calendar,
    parse_master,
    parse_timeframe,
)
from market.india_market import FyersAuthError

IST = ZoneInfo("Asia/Kolkata")
NY = ZoneInfo("America/New_York")
EXPIRED = {"s": "error", "code": -16, "message": "Could not authenticate the user"}


def master_row(fy_symbol, name, short, tick="0.05", session="0915-1530|1815-1915:"):
    cols = ["fytoken", name, "0", "1", tick, "ISIN", session, "2026-10-30", "", fy_symbol,
            "10", "10", "1", short, "1", "-1.0", "XX", "x", "None", "0", "0.0"]
    return ",".join(cols)


NSE_MASTER = "\n".join([
    master_row("NSE:RELIANCE-EQ", "RELIANCE INDUSTRIES LTD", "RELIANCE", tick="0.1"),
    master_row("NSE:NIFTY50-INDEX", "NIFTY50-INDEX", "NIFTY"),
    master_row("NSE:NIFTYBANK-INDEX", "NIFTYBANK-INDEX", "BANKNIFTY"),
    master_row("NSE:NIFTYAUTO-INDEX", "NIFTYAUTO-INDEX", "NIFTY AUTO"),
    master_row("NSE:GOLDBOND-SG", "SOVEREIGN GOLD BOND", "GOLDBOND"),
    master_row("NSE:XYZ-BE", "XYZ LTD", "XYZ"),
])
BSE_MASTER = "\n".join([
    master_row("BSE:SENSEX-INDEX", "SENSEX-INDEX", "SENSEX", tick="0.01"),
    master_row("BSE:RELIANCE-A", "RELIANCE INDUSTRIES LTD.", "RELIANCE"),
])


def fake_get(responses):
    def get(url, timeout=None):
        body = responses[url.rsplit("/", 1)[-1]]
        if isinstance(body, Exception):
            raise body
        return SimpleNamespace(text=body, raise_for_status=lambda: None)
    return get


class FakeFyers:
    def __init__(self, handler):
        self.handler = handler
        self.calls = []

    def history(self, data):
        self.calls.append(data)
        return self.handler(data)


def candles_between(start: datetime, minutes: int, count: int, price=100.0):
    return [[int((start + timedelta(minutes=minutes * i)).timestamp()), price + i, price + i + 1,
             price + i - 1, price + i + 0.5, 10] for i in range(count)]


def service(handler=None, get=None):
    fyers = FakeFyers(handler or (lambda data: {"s": "no_data"}))
    svc = ChartDataService(SimpleNamespace(fyers=fyers),
                           get=get or fake_get({"NSE_CM.csv": NSE_MASTER, "BSE_CM.csv": BSE_MASTER}))
    return svc, fyers


class TimeframeTests(unittest.TestCase):
    def test_tradingview_style_strings(self):
        cases = {"1": ("min", 1), "15": ("min", 15), "240": ("min", 240), "4h": ("min", 240),
                 "15m": ("min", 15), "D": ("D", 1), "1D": ("D", 1), "3D": ("D", 3), "W": ("W", 1), "M": ("M", 1)}
        for tf, expected in cases.items():
            self.assertEqual(parse_timeframe(tf), expected, tf)

    def test_rejects_unsupported(self):
        for tf in ("", "0", "0D", "2W", "abc", "10S"):
            with self.assertRaises(ChartDataError, msg=tf):
                parse_timeframe(tf)


class CatalogTests(unittest.TestCase):
    def test_parse_master_keeps_equities_and_indices(self):
        nse = parse_master("NSE", NSE_MASTER)
        self.assertEqual(set(nse), {"RELIANCE", "NIFTY", "BANKNIFTY", "NIFTYAUTO", "XYZ"})
        self.assertEqual(nse["RELIANCE"]["fyers"], "NSE:RELIANCE-EQ")
        self.assertEqual(nse["RELIANCE"]["mintick"], 0.1)
        self.assertEqual(nse["NIFTY"]["description"], "NIFTY 50")       # readable index names
        self.assertEqual(nse["NIFTY"]["type"], "index")
        self.assertEqual(nse["NIFTYAUTO"]["session"], "0915-1530")

    def test_bse_keeps_only_indices(self):
        self.assertEqual(set(parse_master("BSE", BSE_MASTER)), {"SENSEX"})

    def test_fallback_uses_the_same_tickers(self):
        fallback = fallback_catalog()
        self.assertEqual(fallback["NSE"]["NIFTY"]["fyers"], "NSE:NIFTY50-INDEX")
        self.assertEqual(fallback["NSE"]["BANKNIFTY"]["fyers"], "NSE:NIFTYBANK-INDEX")
        self.assertEqual(fallback["BSE"]["SENSEX"]["fyers"], "BSE:SENSEX-INDEX")
        self.assertIn("RELIANCE", fallback["NSE"])

    def test_failed_download_is_retried_not_kept_all_day(self):
        responses = {"NSE_CM.csv": OSError("offline"), "BSE_CM.csv": OSError("offline")}
        svc, _ = service(get=fake_get(responses))
        self.assertEqual(svc._resolve_fyers("NIFTY")["fyers"], "NSE:NIFTY50-INDEX")   # fallback
        self.assertNotIn("XYZ", svc._load_catalog()["NSE"])

        responses.update({"NSE_CM.csv": NSE_MASTER, "BSE_CM.csv": BSE_MASTER})
        self.assertNotIn("XYZ", svc._load_catalog()["NSE"])   # still inside the retry window
        svc._catalog_retry_at = time.monotonic() - 1
        self.assertIn("XYZ", svc._load_catalog()["NSE"])

    def test_catalog_fetch_uses_proxy_safe_timeouts(self):
        timeouts = []

        def fail_get(_url, timeout=None):
            timeouts.append(timeout)
            raise TimeoutError("offline")

        svc, _ = service(get=fail_get)
        symbols = svc.symbols("fyers")

        self.assertIn("NIFTY", {symbol["ticker"] for symbol in symbols})
        self.assertEqual(timeouts, [5, 5])

    def test_symbols_and_symbol_info(self):
        svc, _ = service()
        tickers = {s["ticker"]: s for s in svc.symbols("fyers")}
        self.assertEqual(tickers["SENSEX"]["prefix"], "BSE")
        self.assertEqual(svc.symbols("fyers")[0]["type"], "index")      # indices listed first

        info = svc.symbol_info("fyers", "NSE:RELIANCE")
        self.assertEqual((info["mintick"], info["pricescale"], info["minmove"]), (0.1, 10, 1))
        self.assertEqual((info["timezone"], info["session"], info["currency"]), ("Asia/Kolkata", "0915-1530", "INR"))
        nifty = svc.symbol_info("fyers", "NIFTY")
        self.assertEqual((nifty["pricescale"], nifty["minmove"]), (100, 5))

        fx = svc.symbol_info("fx", "EURUSD")
        self.assertEqual((fx["basecurrency"], fx["currency"], fx["pricescale"]), ("EUR", "USD", 100000))
        self.assertEqual(svc.symbol_info("fx", "COMEX:GC1!")["root"], "GC")

        with self.assertRaises(ChartDataError):
            svc.symbol_info("fyers", "NOPE")
        with self.assertRaises(ChartDataError):
            svc.symbols("other")

    def test_fyers_nse_provider_excludes_and_rejects_bse(self):
        svc, _ = service()
        symbols = svc.symbols("fyers_nse")
        self.assertTrue(symbols)
        self.assertTrue(all(symbol["prefix"] == "NSE" for symbol in symbols))
        self.assertEqual(svc.symbol_info("fyers_nse", "NIFTY")["prefix"], "NSE")
        with self.assertRaisesRegex(ChartDataError, "Only NSE"):
            svc.symbol_info("fyers_nse", "BSE:SENSEX")
        with self.assertRaisesRegex(ChartDataError, "Only NSE"):
            svc.bars("fyers_nse", "BSE:SENSEX", "5", limit=2)


class CalendarTests(unittest.TestCase):
    def test_nse_weekday_sessions_in_ist(self):
        frm = int(datetime(2026, 10, 30, 0, 0, tzinfo=IST).timestamp() * 1000)   # Friday
        to = int(datetime(2026, 11, 3, 0, 0, tzinfo=IST).timestamp() * 1000)     # Tuesday
        windows = [(datetime.fromtimestamp(s / 1000, IST), datetime.fromtimestamp(e / 1000, IST))
                   for s, e in nse_calendar(frm, to)]
        self.assertEqual([w[0].strftime("%a %H:%M") for w in windows], ["Fri 09:15", "Mon 09:15"])
        self.assertTrue(all(e.strftime("%H:%M") == "15:30" for _, e in windows))

    def test_fx_week_follows_new_york_dst(self):
        frm = int(datetime(2026, 10, 25, tzinfo=timezone.utc).timestamp() * 1000)
        to = int(datetime(2026, 11, 7, tzinfo=timezone.utc).timestamp() * 1000)
        windows = fx_calendar(frm, to)
        utc_hours = [datetime.fromtimestamp(s / 1000, timezone.utc).hour for s, _ in windows]
        self.assertEqual(utc_hours, [21, 22])   # 17:00 New York in EDT, then in EST
        for s, e in windows:
            self.assertEqual(datetime.fromtimestamp(s / 1000, NY).strftime("%a %H:%M"), "Sun 17:00")
            self.assertEqual(datetime.fromtimestamp(e / 1000, NY).strftime("%a %H:%M"), "Fri 17:00")


class FyersBarsTests(unittest.TestCase):
    def test_nse_only_provider_loads_nse_history(self):
        start = datetime(2026, 11, 2, 9, 15, tzinfo=IST)
        svc, fyers = service(lambda d: {"s": "ok", "candles": candles_between(start, 5, 3)})
        bars = svc.bars("fyers_nse", "NIFTY", "5", limit=2)
        self.assertEqual(len(bars), 2)
        self.assertEqual(fyers.calls[0]["symbol"], "NSE:NIFTY50-INDEX")

    def test_native_resolution_and_bar_shape(self):
        start = datetime(2026, 11, 2, 9, 15, tzinfo=IST)
        svc, fyers = service(lambda d: {"s": "ok", "candles": candles_between(start, 5, 10)})
        bars = svc.bars("fyers", "NSE:RELIANCE", "5", limit=4)
        self.assertEqual(fyers.calls[0]["symbol"], "NSE:RELIANCE-EQ")
        self.assertEqual(fyers.calls[0]["resolution"], "5")
        self.assertEqual(len(bars), 4)
        self.assertEqual(bars[-1]["time"], int((start + timedelta(minutes=45)).timestamp() * 1000))
        self.assertEqual(set(bars[0]), {"time", "open", "high", "low", "close", "volume"})

    def test_non_native_timeframe_resamples_from_session_open(self):
        start = datetime(2026, 11, 2, 9, 15, tzinfo=IST)
        svc, fyers = service(lambda d: {"s": "ok", "candles": candles_between(start, 15, 25)})
        bars = svc.bars("fyers", "NIFTY", "75", limit=10)
        self.assertEqual(fyers.calls[0]["resolution"], "15")
        times = [datetime.fromtimestamp(b["time"] / 1000, IST).strftime("%H:%M") for b in bars]
        self.assertEqual(times[:3], ["09:15", "10:30", "11:45"])
        self.assertEqual(bars[0]["open"], 100.0)
        self.assertEqual(bars[0]["close"], 104.5)   # close of the 5th 15-minute bar
        self.assertEqual(bars[0]["volume"], 50)

    def test_long_ranges_are_split_into_fyers_sized_requests(self):
        svc, fyers = service()
        to = int(datetime(2026, 11, 2, 15, 30, tzinfo=IST).timestamp() * 1000)
        frm = to - 250 * 86400 * 1000
        self.assertEqual(svc.bars("fyers", "NIFTY", "15", frm_ms=frm, to_ms=to), [])   # no_data is fine
        self.assertEqual(len(fyers.calls), 3)
        for call in fyers.calls:
            span = (datetime.fromisoformat(call["range_to"]) - datetime.fromisoformat(call["range_from"])).days
            self.assertLessEqual(span, 99)

    def test_rejected_token_pauses_all_fyers_requests(self):
        svc, fyers = service(lambda d: EXPIRED)
        with self.assertRaises(FyersAuthError):
            svc.bars("fyers", "NIFTY", "5", limit=2)
        with self.assertRaises(FyersAuthError):
            svc.bars("fyers", "RELIANCE", "5", limit=2)
        self.assertEqual(len(fyers.calls), 1)

        svc._fyers_failures[None] = (time.monotonic() - AUTH_RETRY_SECONDS - 1,) + svc._fyers_failures[None][1:]
        with self.assertRaises(FyersAuthError):
            svc.bars("fyers", "NIFTY", "5", limit=2)
        self.assertEqual(len(fyers.calls), 2)

    def test_other_failures_pause_only_that_symbol(self):
        def handler(data):
            if data["symbol"] == "NSE:NIFTY50-INDEX":
                return {"s": "error", "code": -300, "message": "Bad request"}
            return {"s": "ok", "candles": candles_between(datetime(2026, 11, 2, 9, 15, tzinfo=IST), 5, 3)}

        svc, fyers = service(handler)
        for _ in range(2):
            with self.assertRaises(RuntimeError):
                svc.bars("fyers", "NIFTY", "5", limit=2)
        self.assertEqual(len(fyers.calls), 1)
        self.assertEqual(len(svc.bars("fyers", "RELIANCE", "5", limit=2)), 2)

    def test_rate_limit_reply_is_retried_and_never_pauses_the_symbol(self):
        limited = {"s": "error", "code": 429, "message": "You've reached the Standard plan limit of 5 requests/second."}
        replies = [limited, limited]

        def handler(data):
            if replies:
                return replies.pop()
            return {"s": "ok", "candles": candles_between(datetime(2026, 11, 2, 9, 15, tzinfo=IST), 5, 3)}

        with mock.patch("market.chart_data.time.sleep") as sleep:
            svc, fyers = service(handler)
            self.assertEqual(len(svc.bars("fyers", "NIFTY", "5", limit=2)), 2)
        self.assertEqual(len(fyers.calls), 3)            # two rate-limited replies, then success
        self.assertEqual(sleep.call_count, 2)

        # a persistent limit still surfaces as an error ...
        with mock.patch("market.chart_data.time.sleep"):
            svc2, fyers2 = service(lambda d: limited)
            for _ in range(2):
                with self.assertRaises(RuntimeError):
                    svc2.bars("fyers", "NIFTY", "5", limit=2)
        self.assertGreater(len(fyers2.calls), 5)          # ... without pausing the symbol: the second call tried again


class FakeYf:
    def __init__(self):
        self.calls = []

    def Ticker(self, symbol):
        outer = self

        class T:
            def history(self, start, end, interval, **kwargs):
                outer.calls.append((symbol, interval, start, end))
                idx = pd.date_range(start, end, freq="15min", tz="UTC", inclusive="left")[:20]
                return pd.DataFrame({"Open": 1.1, "High": 1.2, "Low": 1.0, "Close": 1.15, "Volume": 0},
                                    index=idx)
        return T()


class FxBarsTests(unittest.TestCase):
    def make(self):
        yf = FakeYf()
        return ChartDataService(client=None, get=fake_get({}), yf_module=yf), yf

    def test_maps_ticker_and_interval(self):
        svc, yf = self.make()
        bars = svc.bars("fx", "FX:EURUSD", "15", limit=5)
        self.assertEqual(yf.calls[0][:2], ("EURUSD=X", "15m"))
        self.assertEqual(len(bars), 5)

    def test_multi_day_bars_combine_daily_candles(self):
        svc, yf = self.make()
        bars = svc.bars("fx", "XAUUSD", "3D")
        self.assertEqual(yf.calls[0][1], "1d")
        self.assertTrue(bars)
        self.assertTrue(all(b["time"] % (3 * 86400 * 1000) == 0 for b in bars))

    def test_history_older_than_yahoo_keeps_returns_nothing(self):
        svc, yf = self.make()
        old = int((datetime.now(timezone.utc) - timedelta(days=200)).timestamp() * 1000)
        self.assertEqual(svc.bars("fx", "EURUSD", "5", to_ms=old, limit=100), [])
        self.assertEqual(yf.calls, [])

    def test_one_minute_requests_are_chunked(self):
        svc, yf = self.make()
        now = int(time.time() * 1000)
        svc.bars("fx", "EURUSD", "1", frm_ms=now - 20 * 86400 * 1000, to_ms=now)
        self.assertGreaterEqual(len(yf.calls), 3)
        self.assertTrue(all(end - start <= timedelta(days=7) for _, _, start, end in yf.calls))

    def test_unknown_symbol(self):
        svc, _ = self.make()
        with self.assertRaises(ChartDataError):
            svc.bars("fx", "ABCXYZ", "15")

    def test_spot_metals_fall_back_to_futures_when_binance_fails(self):
        svc, yf = self.make()
        svc.bars("fx", "XAUUSD", "15")
        svc.bars("fx", "COMEX:XAGUSD", "15")
        self.assertEqual({call[0] for call in yf.calls}, {"GC=F", "SI=F"})
        self.assertEqual(svc.symbol_info("fx", "XAUUSD")["type"], "commodity")


class BinanceMetalTests(unittest.TestCase):
    def make(self, spot=3908.0, perp="3917.00"):
        self.urls = []
        # Monday 2026-11-02 10:00 UTC, then Saturday 2026-11-07 10:00 UTC (FX market closed).
        weekday = int(datetime(2026, 11, 2, 10, tzinfo=timezone.utc).timestamp() * 1000)
        saturday = int(datetime(2026, 11, 7, 10, tzinfo=timezone.utc).timestamp() * 1000)
        klines = [[weekday, "3916", "3920", "3915", "3919", "10"], [saturday, "3930", "3931", "3929", "3930", "1"]]

        def get(url, timeout=None):
            self.urls.append(url)
            body = {"price": perp} if "ticker/price" in url else klines
            return SimpleNamespace(text=json.dumps(body), raise_for_status=lambda: None)
        yf = FakeYf()
        svc = ChartDataService(client=None, get=get, yf_module=yf, spot_quote=lambda s: spot)
        return svc, yf

    def test_candles_are_shifted_onto_tradingview_spot(self):
        svc, yf = self.make()
        bars = svc.bars("fx", "FX:XAUUSD", "15", frm_ms=0)
        self.assertEqual(yf.calls, [])
        self.assertIn("symbol=XAUUSDT", self.urls[0])
        self.assertEqual(len(bars), 1)   # Saturday bar dropped
        self.assertAlmostEqual(bars[0]["close"], 3919 - 9.0)
        self.assertAlmostEqual(bars[0]["high"], 3920 - 9.0)

    def test_missing_spot_quote_keeps_perp_prices(self):
        svc, _ = self.make(spot=None)
        self.assertAlmostEqual(svc.bars("fx", "XAUUSD", "15", frm_ms=0)[0]["close"], 3919.0)


class ToBarsTests(unittest.TestCase):
    def test_epoch_ms_regardless_of_datetime_unit(self):
        when = datetime(2026, 11, 2, 3, 45, tzinfo=timezone.utc)
        idx = pd.DatetimeIndex([pd.Timestamp(when)]).as_unit("s")
        df = pd.DataFrame({"open": [1.0], "high": [2.0], "low": [0.5], "close": [1.5], "volume": [3.0]}, index=idx)
        self.assertEqual(_to_bars(df, None, None, None)[0]["time"], int(when.timestamp() * 1000))


if __name__ == "__main__":
    unittest.main()
