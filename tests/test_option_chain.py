import unittest
from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from dashboard.app import create_app
from fno.option_chain import OptionChainError, OptionChainService, build_chain, max_pain


def leg(strike, kind, ltp, oi, oich=0):
    return {"strike_price": strike, "option_type": kind, "symbol": f"NSE:NIFTY26N03{strike}{kind}",
            "ltp": ltp, "ltpchp": 1.5, "oi": oi, "oich": oich, "oichp": 10.0, "volume": 100}


def response(spot=23810.0, strikes=range(23500, 24150, 50)):
    rows = [{"strike_price": -1, "ltp": spot, "ltpch": 370.05, "ltpchp": 1.58, "symbol": "NSE:NIFTY50-INDEX"}]
    for k in strikes:
        rows += [leg(k, "CE", max(1, spot - k + 50), 1_000_000, oich=-50_000),
                 leg(k, "PE", max(1, k - spot + 50), 2_000_000, oich=150_000)]
    return {"s": "ok", "data": {
        "optionsChain": rows, "callOi": 13_000_000, "putOi": 26_000_000,
        "expiryData": [{"date": "09-11-2026", "expiry": "1794219000", "expiry_flag": "W"},
                       {"date": "23-11-2026", "expiry": "1795428600", "expiry_flag": "M"}],
        "indiavixData": {"ltp": 12.3, "ltpchp": -2.1},
    }}


class BuildChainTests(unittest.TestCase):
    def test_atm_plus_minus_five(self):
        c = build_chain(response(spot=23810.0))
        self.assertEqual(c["atm"], 23800)
        self.assertEqual([r["strike"] for r in c["rows"]], list(range(23550, 24100, 50)))
        self.assertEqual(c["rows"][0]["ce"]["oi_lakh"], 10.0)
        self.assertEqual(c["pcr"], 2.0)
        self.assertEqual(c["vix"], 12.3)
        self.assertEqual(c["expiries"][1], {"date": "23-11-2026", "ts": "1795428600", "monthly": True})

    def test_open_interest_change(self):
        c = build_chain(response(spot=23810.0))   # 13 strikes: 23500..24100
        self.assertEqual(c["rows"][0]["ce"]["oi_chg_lakh"], -0.5)
        self.assertEqual(c["rows"][0]["pe"]["oi_chg_lakh"], 1.5)
        self.assertEqual(c["call_oi_chg_lakh"], -6.5)   # all 13 strikes are within ATM ± 10
        self.assertEqual(c["put_oi_chg_lakh"], 19.5)
        self.assertNotIn("oi_profile", c)

    def test_oi_change_totals_limited_to_atm_plus_minus_ten(self):
        c = build_chain(response(spot=23810.0, strikes=range(23000, 24550, 50)))   # 31 strikes
        self.assertEqual(c["call_oi_chg_lakh"], -10.5)   # 21 strikes (23300..24300) × -0.5
        self.assertEqual(c["put_oi_chg_lakh"], 31.5)
        self.assertEqual(c["call_oi_lakh"], 210.0)       # 21 strikes × 10 L
        self.assertEqual(c["put_oi_lakh"], 420.0)
        self.assertEqual(c["pcr"], 2.0)                  # chain-wide callOi/putOi

    def test_missing_oi_change_is_none(self):
        resp = response()
        for o in resp["data"]["optionsChain"]:
            o.pop("oich", None)
        c = build_chain(resp)
        self.assertIsNone(c["rows"][0]["ce"]["oi_chg_lakh"])
        self.assertEqual(c["call_oi_chg_lakh"], 0.0)

    def test_window_clipped_at_chain_edge(self):
        c = build_chain(response(spot=23510.0))
        self.assertEqual(c["rows"][0]["strike"], 23500)
        self.assertEqual(len(c["rows"]), 6)

    def test_error_response(self):
        with self.assertRaises(OptionChainError):
            build_chain({"s": "error", "message": "token expired"})

    def test_max_pain(self):
        strikes = {100.0: {"CE": {"oi": 10}, "PE": {"oi": 0}},
                   110.0: {"CE": {"oi": 100}, "PE": {"oi": 100}},
                   120.0: {"CE": {"oi": 0}, "PE": {"oi": 10}}}
        self.assertEqual(max_pain(strikes), 110.0)


class ServiceTests(unittest.TestCase):
    def test_passes_expiry_and_caches(self):
        calls = []
        svc = OptionChainService(lambda p: calls.append(p) or response())
        svc.chain("1794219000")
        svc.chain("1794219000")
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["timestamp"], "1794219000")

    def test_uses_explicit_fallback_after_fyers_failure(self):
        fallback = lambda expiry, window: {"source": "nse_eod", "selected_expiry": expiry}
        service = OptionChainService(
            lambda params: {"s": "error", "message": "expired"},
            fallback=fallback,
        )
        result = service.chain("1794219000")
        self.assertEqual(result["source"], "nse_eod")
        self.assertEqual(result["selected_expiry"], "1794219000")


class FakeHistory:
    def __init__(self):
        self.calls = []
        timestamp = int(datetime.now(ZoneInfo("Asia/Kolkata")).replace(
            hour=9, minute=15, second=0, microsecond=0,
        ).timestamp())

        def history(data):
            self.calls.append(data)
            day = [[timestamp, 100, 110, 90, 105, 50], [timestamp + 300, 105, 112, 101, 108, 40]]
            return {"s": "ok", "candles": day + day}   # real Fyers can send the session twice

        self.history = history


class FakeFyersClient:
    def __init__(self):
        self.fyers = FakeHistory()

    def get_ohlcv(self, *args, **kwargs):
        return None


class RouteTests(unittest.TestCase):
    def test_fno_page_includes_option_chart_controls(self):
        response_page = create_app().test_client().get("/fno")

        self.assertEqual(response_page.status_code, 200)
        self.assertIn(b'id="optionChartPanel"', response_page.data)
        self.assertIn(b'data-option-chart-res="5"', response_page.data)
        self.assertNotIn(b'EMA 9', response_page.data)
        self.assertIn(b'EMA 20', response_page.data)
        self.assertIn(b'VWAP', response_page.data)
        self.assertNotIn(b'<th>POC</th>', response_page.data)
        self.assertNotIn(b'NIFTY SMC', response_page.data)
        self.assertNotIn(b'id="nowBar"', response_page.data)
        self.assertNotIn(b'id="kronosBar"', response_page.data)
        self.assertIn(b"/api/fno/option-chart", response_page.data)
        self.assertNotIn(b"Option Analytics & Payoff Lab", response_page.data)
        self.assertNotIn(b'id="optionAnalytics"', response_page.data)
        self.assertNotIn(b'id="strategyTemplate"', response_page.data)
        self.assertIn(b'id="ocBody"', response_page.data)
        self.assertNotIn(b'id="oiSignalPanel"', response_page.data)
        self.assertNotIn(b'id="oiSignalCriteria"', response_page.data)
        self.assertNotIn(b'Strategy payoff explorer', response_page.data)

    def test_chain_route(self):
        client = create_app(option_chain=OptionChainService(lambda p: response())).test_client()
        data = client.get("/api/fno/chain").get_json()
        self.assertEqual(data["atm"], 23800)
        self.assertEqual(data["oi_signal"]["signal"], "BUY_CE")
        self.assertEqual(client.get("/api/fno/chain?expiry=abc").status_code, 400)

    def test_chain_route_reports_fyers_errors(self):
        client = create_app(option_chain=OptionChainService(lambda p: {"s": "error", "message": "nope"})).test_client()
        resp = client.get("/api/fno/chain")
        self.assertEqual(resp.status_code, 502)
        self.assertIn("nope", resp.get_json()["error"])

    def test_analytics_and_payoff_routes_are_read_only(self):
        fyers_client = FakeFyersClient()
        client = create_app(
            india_market=SimpleNamespace(client=fyers_client),
            option_chain=OptionChainService(lambda p: response()),
        ).test_client()

        analytics = client.get("/api/fno/analytics").get_json()
        self.assertEqual(analytics["source"], "fyers")
        self.assertEqual(len(analytics["strategy_templates"]), 34)
        self.assertIn("updated", analytics)
        self.assertIn("iv_smile", analytics)
        payoff_response = client.get("/api/fno/payoff?strategy=long_straddle")
        self.assertEqual(payoff_response.status_code, 200)
        self.assertEqual(len(payoff_response.get_json()["scenarios"]), 41)
        self.assertIn("updated", payoff_response.get_json())
        self.assertEqual(client.get("/api/fno/payoff?strategy=long_straddle&units=bad").status_code, 400)
        self.assertEqual(client.get("/api/fno/analytics?risk_free_rate=nan").status_code, 400)

    def test_option_chart_route_returns_current_contract_candles(self):
        fyers_client = FakeFyersClient()
        india = SimpleNamespace(client=fyers_client)
        client = create_app(
            india_market=india,
            option_chain=OptionChainService(lambda p: response()),
        ).test_client()

        resp = client.get("/api/fno/option-chart?symbol=NSE:NIFTY26N0323800CE&expiry=1794219000&resolution=5")

        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["symbol"], "NSE:NIFTY26N0323800CE")
        self.assertEqual(resp.get_json()["bars"][0]["close"], 105)
        self.assertEqual(resp.get_json()["bars"][0]["volume"], 50)
        self.assertEqual([b["close"] for b in resp.get_json()["bars"]], [105, 108])
        self.assertEqual(fyers_client.fyers.calls[0]["symbol"], "NSE:NIFTY26N0323800CE")
        self.assertEqual(fyers_client.fyers.calls[0]["resolution"], "5")

    def test_option_chart_rejects_contract_outside_selected_chain(self):
        fyers_client = FakeFyersClient()
        india = SimpleNamespace(client=fyers_client)
        client = create_app(
            india_market=india,
            option_chain=OptionChainService(lambda p: response()),
        ).test_client()

        resp = client.get("/api/fno/option-chart?symbol=NSE:NIFTY26N0325000CE&expiry=1794219000")

        self.assertEqual(resp.status_code, 400)
        self.assertEqual(fyers_client.fyers.calls, [])


if __name__ == "__main__":
    unittest.main()
