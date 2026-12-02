import unittest
from types import SimpleNamespace
from unittest.mock import patch

import pandas as pd

from dashboard.app import create_app
from data.openbb_provider import OpenBBDataProvider


def result(rows):
    return SimpleNamespace(to_dataframe=lambda: pd.DataFrame(rows))


class OpenBBProviderTests(unittest.TestCase):
    def setUp(self):
        self.calls = []
        fred = SimpleNamespace(
            economy=SimpleNamespace(fred_series=self._fred_series)
        )
        nasdaq = SimpleNamespace(
            index=SimpleNamespace(snapshots=self._nasdaq_snapshots)
        )
        sec = SimpleNamespace(
            income_statement=self._income_statement
        )
        self.obb = SimpleNamespace(fred=fred, nasdaq=nasdaq, sec=sec)
        self.provider = OpenBBDataProvider(obb=self.obb, ttl=60)

    def _fred_series(self, symbol, provider, limit):
        self.calls.append(("fred", symbol, provider, limit))
        return result([
            {"date": "2026-01-01", "value": 2.0},
            {"date": "2026-02-01", "value": 3.0},
        ])

    def _nasdaq_snapshots(self, symbol, provider):
        self.calls.append(("nasdaq", symbol, provider))
        return result([{"symbol": symbol, "price": 20000.0, "change_percent": 0.5}])

    def _income_statement(self, symbol, period, limit, provider):
        self.calls.append(("sec", symbol, period, limit, provider))
        return result([{"period_ending": "2025-12-31", "fiscal_year": 2025, "revenue": 1000.0}])

    def test_market_context_uses_fred_and_nasdaq_and_caches(self):
        snapshot = self.provider.market_context()
        self.assertEqual(snapshot["provider"], "OpenBB")
        self.assertEqual(snapshot["macro"]["DGS10"]["value"], 3.0)
        self.assertEqual(snapshot["indexes"]["COMP"]["price"], 20000.0)
        self.assertEqual(snapshot["errors"], {})
        self.assertEqual(self.provider.market_context(), snapshot)
        self.assertEqual(len([call for call in self.calls if call[0] == "fred"]), 4)
        self.assertEqual(len([call for call in self.calls if call[0] == "nasdaq"]), 1)

    def test_fred_failure_is_reported_without_losing_other_sources(self):
        self.obb.fred.economy.fred_series = lambda **kwargs: (_ for _ in ()).throw(
            RuntimeError("FRED unavailable")
        )
        snapshot = self.provider.market_context()
        self.assertEqual(snapshot["errors"]["DGS10"], "RuntimeError: FRED unavailable")
        self.assertIn("COMP", snapshot["indexes"])

    def test_company_income_statement_validates_and_normalizes_ticker(self):
        records = self.provider.company_income_statement(" aapl ")
        self.assertEqual(records[0]["period_ending"], "2025-12-31")
        self.assertEqual(self.calls[-1], ("sec", "AAPL", "annual", 4, "sec"))
        with self.assertRaisesRegex(ValueError, "Invalid ticker"):
            self.provider.company_income_statement("../../etc")

    def test_company_financials_api_is_opt_in_and_returns_sec_data(self):
        class FakeProvider:
            def company_income_statement(self, symbol):
                return [{"period_ending": "2025-12-31", "revenue": 1000.0}]

        with patch("config.Config.OPENBB_ENABLED", True):
            client = create_app(openbb_data=FakeProvider()).test_client()
            response = client.get("/api/openbb/company/aapl/financials")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["symbol"], "AAPL")
        self.assertEqual(response.get_json()["provider"], "OpenBB SEC")

        with patch("config.Config.OPENBB_ENABLED", False):
            client = create_app().test_client()
            response = client.get("/api/openbb/company/AAPL/financials")
        self.assertEqual(response.status_code, 503)


if __name__ == "__main__":
    unittest.main()
