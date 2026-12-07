import unittest
from unittest.mock import Mock, patch

import requests

from market.nse_india import (
    NSE_COM_BASE,
    NSE_IN_BASE,
    _request_json,
    fetch_equity_snapshot,
    fetch_fii_dii_records,
    fetch_nse_live_market_data,
    fetch_nifty_index_gap,
)


class NseIndiaTests(unittest.TestCase):
    def test_equity_quote_maps_nse_fields(self):
        payload = {
            "info": {"symbol": "TCS", "companyName": "Tata Consultancy Services"},
            "metadata": {"symbol": "TCS", "lastUpdateTime": "04-Dec-2026 15:30:00"},
            "priceInfo": {
                "lastPrice": 2308.2, "change": -12.5, "pChange": -0.54, "previousClose": 2320.7,
                "open": 2315, "vwap": 2310.5, "intraDayHighLow": {"min": 2300, "max": 2325},
            },
        }
        with patch("market.nse_india._request_json", return_value=payload) as request_json:
            result = fetch_equity_snapshot("tcs")

        self.assertEqual(result["last_price"], 2308.2)
        self.assertEqual((result["high"], result["low"]), (2325, 2300))
        self.assertEqual(result["source"], "NSE equity quote")
        self.assertEqual(request_json.call_args.args[:2], (NSE_COM_BASE, "/api/quote-equity"))
        self.assertEqual(request_json.call_args.kwargs["params"], {"symbol": "TCS"})

    def test_blocked_equity_quote_uses_explicit_preopen_fallback(self):
        preopen = {
            "data": [{
                "metadata": {"symbol": "TCS", "lastPrice": 2520, "change": 20, "pChange": 0.8,
                             "previousClose": 2500},
                "detail": {"preOpenMarket": {"lastUpdateTime": "04-Dec-2026 09:09:50"}},
            }],
        }
        with (
            patch("market.nse_india._request_json", side_effect=requests.HTTPError("403 Forbidden")),
            patch("market.nse_india._fetch_preopen_data", return_value=preopen),
        ):
            result = fetch_equity_snapshot("TCS")

        self.assertEqual(result["last_price"], 2520)
        self.assertEqual(result["last_update"], "04-Dec-2026 09:09:50")
        self.assertEqual(result["source"], "NSE pre-open snapshot (quote fallback)")
        self.assertIsNone(result["high"])

    def test_quote_and_preopen_failures_report_http_statuses(self):
        primary_response = requests.Response()
        primary_response.status_code = 403
        fallback_response = requests.Response()
        fallback_response.status_code = 503
        with (
            patch(
                "market.nse_india._request_json",
                side_effect=requests.HTTPError("blocked", response=primary_response),
            ),
            patch(
                "market.nse_india._fetch_preopen_data",
                side_effect=requests.HTTPError("unavailable", response=fallback_response),
            ),
        ):
            with self.assertRaisesRegex(RuntimeError, r"HTTP 403.*HTTP 503"):
                fetch_equity_snapshot("TCS")

    def test_fii_dii_and_nifty_gap_use_nse_in_endpoints(self):
        records = [{"category": "FII/FPI", "netValue": "10"}]
        with patch("market.nse_india._request_json", return_value=records) as request_json:
            self.assertEqual(fetch_fii_dii_records(), records)
        self.assertEqual(request_json.call_args.args[:2], (NSE_COM_BASE, "/api/fiidiiTradeReact"))
        self.assertEqual(request_json.call_args.kwargs["referer"], f"{NSE_COM_BASE}/reports/fii-dii")
        self.assertEqual(request_json.call_args.kwargs["warm_path"], "/all-reports")

        index_payload = {
            "data": [{
                "indexSymbol": "NIFTY 50", "open": 25677.65, "previousClose": 25648.5,
                "lastUpdateTime": "2026-12-04 15:40:31",
            }],
        }
        with patch("market.nse_india._request_json", return_value=index_payload) as request_json:
            gap = fetch_nifty_index_gap()
        self.assertEqual(
            request_json.call_args.args[:2],
            (NSE_IN_BASE, "/api/equity-stock-indices?index=NIFTY%2050"),
        )
        self.assertEqual(gap["gap_pts"], 29.15)
        self.assertEqual(gap["gap_as_of"], "2026-12-04 15:40:31")

    def test_live_market_fetch_uses_nse_indices_and_nifty50_endpoints(self):
        indices = {"data": [{"index": "NIFTY 50"}]}
        equities = {"data": [{"symbol": "TCS"}]}
        with patch("market.nse_india._request_json", side_effect=[indices, equities]) as request_json:
            result = fetch_nse_live_market_data()

        self.assertEqual(result, {"indices": indices, "equities": equities})
        calls = request_json.call_args_list
        self.assertEqual(calls[0].args[:2], (NSE_COM_BASE, "/api/allIndices"))
        self.assertEqual(calls[0].kwargs["warm_path"], "/market-data/live-equity-market")
        self.assertEqual(calls[1].args[:2], (NSE_COM_BASE, "/api/equity-stockIndices"))
        self.assertEqual(calls[1].kwargs["params"], {"index": "NIFTY 50"})
        self.assertIs(calls[0].kwargs["session"], calls[1].kwargs["session"])

    def test_equity_symbol_is_validated_before_network_access(self):
        with patch("market.nse_india._request_json") as request_json:
            with self.assertRaisesRegex(ValueError, "valid NSE stock symbol"):
                fetch_equity_snapshot("TCS/OTHER")
        request_json.assert_not_called()

    def test_request_retries_retryable_status_and_respects_retry_after(self):
        class FakeResponse:
            def __init__(self, status_code, headers=None, payload=None):
                self.status_code = status_code
                self.headers = headers or {}
                self.payload = payload

            def raise_for_status(self):
                if self.status_code >= 400:
                    raise requests.HTTPError(
                        f"HTTP {self.status_code}",
                        response=self,
                    )

            def json(self):
                return self.payload

        class FakeSession:
            def __init__(self):
                self.headers = {}
                self.responses = [
                    FakeResponse(503, {"Retry-After": "0"}),
                    FakeResponse(200, payload={"ready": True}),
                ]
                self.calls = 0

            def get(self, *args, **kwargs):
                self.calls += 1
                return self.responses.pop(0)

            def close(self):
                pass

        session = FakeSession()
        with (
            patch("market.nse_india.requests.Session", return_value=session),
            patch("market.nse_india.time.sleep") as sleep,
        ):
            result = _request_json("https://nse.example", "/api/report")

        self.assertEqual(result, {"ready": True})
        self.assertEqual(session.calls, 2)
        sleep.assert_called_once_with(0.0)

    def test_request_retries_failed_warmup_before_fetching_report(self):
        def response(status_code, payload=b"", retry_after=None):
            result = requests.Response()
            result.status_code = status_code
            result._content = payload
            result.headers["Retry-After"] = retry_after or ""
            return result

        session = Mock()
        session.headers = {}
        session.get.side_effect = [
            response(503, retry_after="0"),
            response(200),
            response(200, b'{"ready":true}'),
        ]
        with (
            patch("market.nse_india.requests.Session", return_value=session),
            patch("market.nse_india.time.sleep") as sleep,
        ):
            result = _request_json(
                NSE_IN_BASE,
                "/api/fiidiiTradeReact",
                warm_path="/reports/fii-dii",
            )

        self.assertEqual(result, {"ready": True})
        calls = session.get.call_args_list
        self.assertEqual(len(calls), 3)
        self.assertEqual(calls[0][0][0], f"{NSE_IN_BASE}/reports/fii-dii")
        self.assertEqual(calls[1][0][0], f"{NSE_IN_BASE}/reports/fii-dii")
        self.assertEqual(calls[2][0][0], f"{NSE_IN_BASE}/api/fiidiiTradeReact")
        sleep.assert_called_once_with(0.0)


if __name__ == "__main__":
    unittest.main()
