import unittest
from datetime import date, datetime
from types import SimpleNamespace
from unittest import mock

import pandas as pd

from data import tv_history
from fno.contracts import parse_expiries, select_contracts
from fno.fno_scanner import FNOScanner
from fno.replay import replay_day
from tests.test_fno_replay import CANDLES, CHAIN, FakeFyers

DAY = date(2026, 11, 4)


def tv_frame(rows):
    """TradingView-style frame: naive IST index plus a 'symbol' column."""
    idx = pd.DatetimeIndex([datetime(2026, 11, 4, 9, 15 + 5 * i) for i in range(len(rows))])
    df = pd.DataFrame([r[1:6] for r in rows], columns=["open", "high", "low", "close", "volume"], index=idx)
    df.insert(0, "symbol", "NSE:X")
    return df


class TvHistoryTest(unittest.TestCase):
    def test_option_symbol_format(self):
        self.assertEqual(tv_history.tv_option_symbol(date(2026, 11, 17), 24900, "CE"), "NIFTY261117C24900")
        self.assertEqual(tv_history.tv_option_symbol(date(2026, 11, 24), 24500, "PE"), "NIFTY261124P24500")

    def test_contracts_expose_strikes(self):
        c = select_contracts(parse_expiries(CHAIN["data"]), date(2026, 11, 3), 23575.2)   # expiry day: +-100
        self.assertEqual((c.ce_strike, c.pe_strike), (23700, 23500))

    def test_day_candles_filters_the_day_and_converts_ist_to_utc(self):
        frame = tv_frame(CANDLES["NSE:NIFTY50-INDEX"])
        with mock.patch.object(tv_history, "_history", return_value=frame):
            df = tv_history.day_candles("NIFTY", "NSE", DAY)
            self.assertIsNone(tv_history.day_candles("NIFTY", "NSE", date(2026, 11, 5)))
        self.assertEqual(list(df.columns), ["open", "high", "low", "close", "volume"])
        self.assertEqual(df.index[0], pd.Timestamp("2026-11-04 03:45"))   # 09:15 IST


class ReplayFromTradingViewTest(unittest.TestCase):
    def test_replay_uses_tradingview_candles_and_symbols(self):
        frames = {("NIFTY", "NSE"): CANDLES["NSE:NIFTY50-INDEX"],
                  ("NIFTY261109C23500", "NSE"): CANDLES["NSE:NIFTY26N0923500CE"],
                  ("NIFTY261109P23500", "NSE"): CANDLES["NSE:NIFTY26N0923500PE"]}
        fyers = FakeFyers({})   # Fyers must only be asked for the expiry list, never candles
        with mock.patch.object(tv_history, "_history", side_effect=lambda s, e, r: tv_frame(frames[(s, e)])):
            result = replay_day(fyers, SimpleNamespace(), DAY, FNOScanner._to_state_dict, source="tv")
        self.assertEqual(fyers.history_calls, [])
        self.assertEqual((result["source"], result["ce_symbol"], result["bars"]), ("tv", "NSE:NIFTY26N0923500CE", 3))
        self.assertIn("BUY_CE", [s["signal_type"] for s in result["signals"]])

    def test_route_rejects_unknown_source(self):
        from dashboard.app import create_app
        client = create_app(india_market=object(), global_market=object()).test_client()
        self.assertEqual(client.get("/api/fno/replay?from=2026-11-04&source=yahoo").status_code, 400)
