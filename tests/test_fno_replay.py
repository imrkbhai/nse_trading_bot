import unittest
from datetime import date, datetime, timezone
from types import SimpleNamespace
from unittest import mock

from dashboard.app import create_app
from fno.contracts import Expiry, option_symbol, parse_expiries, select_contracts
from fno.fno_scanner import FNOScanner
from fno.replay import ReplayError, replay_day

CHAIN = {"s": "ok", "data": {"expiryData": [
    {"date": "23-11-2026", "expiry": "1795417200", "expiry_flag": "M"},
    {"date": "09-11-2026", "expiry": "1794207600", "expiry_flag": "W"},
    {"date": "17-11-2026", "expiry": "1794898800", "expiry_flag": "W"},
]}}

# 09:15, 09:20, 09:25 IST as UTC epoch seconds on 4 Nov 2026
_TS = [int(datetime(2026, 11, 4, 3, m, tzinfo=timezone.utc).timestamp()) for m in (45, 50, 55)]
CANDLES = {
    "NSE:NIFTY50-INDEX": [[_TS[0], 23490, 23520, 23480, 23500, 1000], [_TS[1], 23500, 23570, 23540, 23560, 1000],
                          [_TS[2], 23560, 23580, 23550, 23570, 1000]],
    "NSE:NIFTY26N0923500CE": [[_TS[0], 100, 110, 90, 100, 1000], [_TS[1], 100, 135, 125, 130, 1000],
                              [_TS[2], 130, 140, 128, 135, 1000]],
    "NSE:NIFTY26N0923500PE": [[_TS[0], 100, 110, 90, 100, 1000], [_TS[1], 100, 95, 75, 80, 1000],
                              [_TS[2], 80, 82, 70, 75, 1000]],
}


class FakeFyers:
    def __init__(self, candles=CANDLES):
        self.candles = candles
        self.history_calls = []

    def optionchain(self, data):
        return CHAIN

    def history(self, data):
        self.history_calls.append(data)
        rows = self.candles.get(data["symbol"]) if data["range_from"] == "2026-11-04" else None
        return {"s": "ok", "candles": rows} if rows else {"s": "no_data", "candles": []}


class ContractsTest(unittest.TestCase):
    def setUp(self):
        self.expiries = parse_expiries(CHAIN["data"])

    def test_symbol_formats(self):
        weekly, _, monthly = self.expiries
        self.assertEqual(option_symbol(weekly, 23900, "CE"), "NSE:NIFTY26N0923900CE")
        self.assertEqual(option_symbol(monthly, 23900, "PE"), "NSE:NIFTY26NOV23900PE")
        self.assertEqual(option_symbol(Expiry(date(2027, 1, 5), "", False), 24000, "CE"), "NSE:NIFTY2710524000CE")

    def test_normal_day_uses_atm_of_nearest_expiry(self):
        c = select_contracts(self.expiries, date(2026, 11, 4), 23870.15)
        self.assertEqual((c.ce, c.pe, c.atm, c.expiry_day), ("NSE:NIFTY26N0923850CE", "NSE:NIFTY26N0923850PE", 23850, False))

    def test_holiday_monday_expiry_day_rolls_to_next_expiry_otm(self):
        c = select_contracts(self.expiries, date(2026, 11, 9), 23600)
        self.assertTrue(c.expiry_day)
        self.assertEqual((c.ce, c.pe, c.expiry), ("NSE:NIFTY26N1723700CE", "NSE:NIFTY26N1723500PE", date(2026, 11, 17)))

    def test_past_tuesday_before_live_expiries_is_expiry_day(self):
        c = select_contracts(self.expiries, date(2026, 11, 3), 23575.2)
        self.assertTrue(c.expiry_day)
        self.assertEqual((c.ce, c.pe), ("NSE:NIFTY26N0923700CE", "NSE:NIFTY26N0923500PE"))


class ReplayDayTest(unittest.TestCase):
    def test_replays_past_session_and_fires_ce_entry(self):
        result = replay_day(FakeFyers(), SimpleNamespace(), date(2026, 11, 4), FNOScanner._to_state_dict)
        self.assertEqual(result["ce_symbol"], "NSE:NIFTY26N0923500CE")
        self.assertEqual(result["bars"], 3)
        types = [s["signal_type"] for s in result["signals"]]
        self.assertIn("BUY_CE", types)
        self.assertNotIn("BUY_PE", types)
        self.assertTrue(all(s["time"].startswith("2026-11-04") for s in result["signals"]))

    def test_no_spot_candles_raises(self):
        with self.assertRaises(ReplayError):
            replay_day(FakeFyers(), SimpleNamespace(), date(2026, 11, 2), FNOScanner._to_state_dict)


class ReplayRouteTest(unittest.TestCase):
    def setUp(self):
        self.client = create_app(india_market=object(), global_market=object()).test_client()

    def test_rejects_bad_and_future_dates(self):
        self.assertEqual(self.client.get("/api/fno/replay?from=nov3").status_code, 400)
        self.assertEqual(self.client.get("/api/fno/replay?from=2099-01-01").status_code, 400)
        self.assertEqual(self.client.get("/api/fno/replay?from=2026-11-04&to=2026-11-03").status_code, 400)

    def test_replays_range_skipping_weekends(self):
        fake = FakeFyers()
        with mock.patch("dashboard.app._new_fyers_client", return_value=SimpleNamespace(fyers=fake)):
            body = self.client.get("/api/fno/replay?from=2026-10-30&to=2026-11-04").get_json()
        self.assertEqual([d["date"] for d in body["days"]], ["2026-10-30", "2026-11-02", "2026-11-03", "2026-11-04"])
        self.assertIn("error", body["days"][0])
        self.assertIn("BUY_CE", [s["signal_type"] for s in body["days"][3]["signals"]])
