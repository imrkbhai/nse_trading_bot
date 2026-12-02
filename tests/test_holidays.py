import unittest
from datetime import date, datetime

from market.chart_data import nse_calendar
from market.holidays import IST, is_trading_day, market_status, next_trading_day
from market.india_market import is_nse_session


class HolidayTests(unittest.TestCase):
    def test_trading_days(self):
        self.assertFalse(is_trading_day(date(2026, 11, 10)))   # Diwali-Balipratipada (Tuesday)
        self.assertTrue(is_trading_day(date(2026, 11, 9)))
        self.assertFalse(is_trading_day(date(2026, 11, 7)))    # Saturday
        self.assertEqual(next_trading_day(date(2026, 11, 9)), date(2026, 11, 11))

    def test_market_status_phases(self):
        self.assertEqual(market_status(datetime(2026, 11, 9, 10, 0, tzinfo=IST))["phase"], "open")
        self.assertEqual(market_status(datetime(2026, 11, 9, 9, 5, tzinfo=IST))["phase"], "pre_open")
        self.assertEqual(market_status(datetime(2026, 11, 9, 16, 0, tzinfo=IST))["phase"], "closed")
        holiday = market_status(datetime(2026, 11, 10, 10, 0, tzinfo=IST))
        self.assertEqual(holiday["phase"], "holiday")
        self.assertIn("Diwali", holiday["label"])
        self.assertTrue(holiday["next_open"].startswith("2026-11-11T09:15"))
        self.assertEqual(market_status(datetime(2026, 11, 7, 10, 0, tzinfo=IST))["phase"], "weekend")

    def test_sessions_skip_holidays(self):
        self.assertFalse(is_nse_session(datetime(2026, 11, 10, 10, 0, tzinfo=IST)))
        frm = int(datetime(2026, 11, 9, 0, 0, tzinfo=IST).timestamp() * 1000)
        to = int(datetime(2026, 11, 12, 0, 0, tzinfo=IST).timestamp() * 1000)
        days = [datetime.fromtimestamp(s / 1000, IST).date() for s, _ in nse_calendar(frm, to)]
        self.assertEqual(days, [date(2026, 11, 9), date(2026, 11, 11)])


if __name__ == "__main__":
    unittest.main()
