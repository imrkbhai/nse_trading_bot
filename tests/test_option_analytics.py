import csv
import io
import math
import unittest
import zipfile
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock
from zoneinfo import ZoneInfo

from fno.nse_eod import NseEodOptionChain, parse_bhavcopy
from fno.option_analytics import (
    STRATEGY_TEMPLATES,
    annualized_historical_volatility,
    greeks,
    implied_volatility,
    oi_directional_signal,
    option_price,
    summarize_chain,
    strategy_payoff,
)


def pricing_chain(expiry, spot=100.0, volatility=0.3):
    years = max(0.01, (expiry - 1_700_000_000) / (365 * 24 * 60 * 60))
    rows = []
    for strike in range(80, 121, 5):
        rows.append({
            "strike": float(strike),
            "ce": {"ltp": option_price(spot, strike, years, volatility, "CE")},
            "pe": {"ltp": option_price(spot, strike, years, volatility, "PE")},
        })
    return {
        "spot": {"ltp": spot},
        "atm": spot,
        "expiries": [{"ts": str(expiry - 86400)}, {"ts": str(expiry)}],
        "selected_expiry": str(expiry),
        "rows": rows,
        "source": "fyers",
    }


class OptionAnalyticsTests(unittest.TestCase):
    @staticmethod
    def oi_chain(spot_change=0.5, call_oi_change=-0.2, put_oi_change=0.3, source="fyers"):
        rows = []
        for strike in (90, 95, 100, 105, 110):
            rows.append({
                "strike": strike,
                "ce": {"oi_chg_lakh": call_oi_change / 5, "ltp_chg_pct": 1.0},
                "pe": {"oi_chg_lakh": put_oi_change / 5, "ltp_chg_pct": 1.0},
            })
        return {
            "source": source,
            "spot": {"change_pct": spot_change},
            "atm": 100,
            "rows": rows,
        }

    def test_oi_signal_requires_aligned_confirmation_and_returns_long_option_bias(self):
        bullish = oi_directional_signal(self.oi_chain())
        self.assertEqual(bullish["signal"], "BUY_CE")

        bearish = oi_directional_signal(self.oi_chain(
            spot_change=-0.5, call_oi_change=0.3, put_oi_change=-0.2,
        ))
        self.assertEqual(bearish["signal"], "BUY_PE")
        self.assertEqual(oi_directional_signal(self.oi_chain(source="nse_eod"))["signal"], "WAIT")
        self.assertEqual(oi_directional_signal({"spot": {}, "rows": []})["signal"], "WAIT")

    def test_implied_volatility_round_trips_black_scholes_prices(self):
        for kind in ("CE", "PE"):
            price = option_price(100, 105, 0.4, 0.32, kind)
            self.assertAlmostEqual(implied_volatility(price, 100, 105, 0.4, kind), 0.32, places=5)

    def test_greeks_have_expected_call_and_put_delta_signs(self):
        call = greeks(100, 100, 0.5, 0.25, "CE")
        put = greeks(100, 100, 0.5, 0.25, "PE")
        self.assertGreater(call["delta"], 0)
        self.assertLess(put["delta"], 0)
        self.assertGreater(call["gamma"], 0)
        self.assertLess(call["theta_per_day"], 0)

    def test_historical_volatility_requires_positive_finite_prices_and_enough_data(self):
        self.assertIsNone(annualized_historical_volatility([100, 101], 10))
        self.assertIsNone(annualized_historical_volatility([100, 0, 101], 2))
        closes = [100 * math.exp(index * 0.01) for index in range(21)]
        self.assertAlmostEqual(annualized_historical_volatility(closes, 20), 0, places=10)

    def test_summary_returns_iv_smile_put_call_skew_and_expected_move(self):
        expiry = int(datetime.now(timezone.utc).timestamp()) + 30 * 86400
        years = (expiry - datetime.now(timezone.utc).timestamp()) / (365 * 86400)
        rows = []
        for strike in (95, 100, 105):
            rows.append({
                "strike": float(strike),
                "ce": {"ltp": option_price(100, strike, years, 0.2, "CE")},
                "pe": {"ltp": option_price(100, strike, years, 0.32, "PE")},
            })
        chain = {"spot": {"ltp": 100}, "atm": 100, "rows": rows}

        result = summarize_chain(chain, expiry, [])
        atm_row = next(row for row in result["iv_smile"] if row["strike"] == 100)
        self.assertAlmostEqual(result["atm_put_call_skew_pct_points"], 12, delta=0.1)
        self.assertAlmostEqual(atm_row["put_call_skew_pct_points"], 12, delta=0.1)
        self.assertGreater(result["expected_move_points"], 0)

    def test_calendar_uses_the_chain_selected_expiries(self):
        near_expiry = 1_900_000_000
        far_expiry = near_expiry + 30 * 86400
        near = pricing_chain(near_expiry)
        far = pricing_chain(far_expiry)
        far["expiries"] = [{"ts": str(near_expiry)}, {"ts": str(far_expiry)}]
        result = strategy_payoff(near, "calendar_spread", far_chain=far)
        self.assertEqual(result["legs"][0]["expiry"], "selected")
        self.assertEqual(result["legs"][1]["expiry"], "next")
        self.assertEqual(len(result["scenarios"]), 41)

    def test_strategy_catalog_has_all_documented_templates(self):
        self.assertEqual(len(STRATEGY_TEMPLATES), 34)


class NseArchiveTests(unittest.TestCase):
    @staticmethod
    def make_archive(rows):
        output = io.StringIO()
        writer = csv.DictWriter(output, fieldnames=rows[0].keys())
        writer.writeheader()
        writer.writerows(rows)
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("bhavcopy.csv", output.getvalue())
        return buffer.getvalue()

    def test_parses_eod_rows_and_preserves_expiry_choices(self):
        session_day = date(2026, 1, 5)
        rows = []
        for expiry in ("2026-01-15", "2026-01-29"):
            for kind in ("CE", "PE"):
                rows.append({
                    "TckrSymb": "NIFTY", "FinInstrmTp": "IDO", "XpryDt": expiry,
                    "StrkPric": "24000", "OptnTp": kind, "ClsPric": "125.5",
                    "SttlmPric": "126", "UndrlygPric": "24050", "OpnIntrst": "50000",
                    "ChngInOpnIntrst": "5000", "TtlTradgVol": "1200", "NewBrdLotQty": "25",
                })
        payload = parse_bhavcopy(self.make_archive(rows), session_day)
        self.assertEqual(payload["source"], "nse_eod")
        self.assertEqual(payload["data_date"], "2026-01-05")
        self.assertEqual(len(payload["data"]["expiryData"]), 2)
        call = next(row for row in payload["data"]["optionsChain"] if row.get("option_type") == "CE")
        self.assertEqual(call["oi"], 2000)
        self.assertEqual(call["oich"], 200)

    def test_provider_returns_dashboard_chain_with_explicit_eod_source(self):
        today = datetime.now(ZoneInfo("Asia/Kolkata")).date()
        expiry = (today + timedelta(days=30)).isoformat()
        rows = []
        for strike in (23950, 24000, 24050):
            for kind in ("CE", "PE"):
                rows.append({
                    "TckrSymb": "NIFTY", "FinInstrmTp": "IDO", "XpryDt": expiry,
                    "StrkPric": str(strike), "OptnTp": kind, "ClsPric": "125.5",
                    "SttlmPric": "126", "UndrlygPric": "24000", "OpnIntrst": "50000",
                    "ChngInOpnIntrst": "5000", "TtlTradgVol": "1200", "NewBrdLotQty": "25",
                })
        archive = self.make_archive(rows)

        fake_get = Mock(return_value=SimpleNamespace(status_code=200, content=archive))
        provider = NseEodOptionChain(
            get=fake_get,
            lookback_days=2,
        )

        chain = provider.chain(window=1)
        self.assertEqual(chain["source"], "nse_eod")
        self.assertEqual(chain["source_label"], "NSE official end-of-day archive")
        self.assertEqual(chain["selected_expiry"], chain["expiries"][0]["ts"])
        self.assertIn("not live", chain["data_note"])


if __name__ == "__main__":
    unittest.main()
