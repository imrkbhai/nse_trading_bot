import json
import tempfile
import unittest
import zipfile
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pandas as pd
import requests

from market.data_lab import (
    DataLabBusyError,
    DataLabService,
    _TimedSession,
    _replace_directory_with_retry,
)


class DataLabServiceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.service = DataLabService(data_dir=self.root)

    def tearDown(self):
        self.tmp.cleanup()

    def _install_fixture_dataset(self):
        dataset = self.root / "eod2_data"
        today = date.today().isoformat()
        (dataset / "daily").mkdir(parents=True)
        (dataset / "meta.json").write_text(json.dumps({"lastUpdate": today}), encoding="utf-8")
        pd.DataFrame([{
            "Date": today,
            "PCT_50": 61.2,
            "PCT_200": 54.8,
            "NET_NEW_HIGHS": 12,
            "AD_LINE": 1.4,
            "MCCLELLAN_OSC": 3.2,
            "NET_ADV_RATIO": 9.5,
        }]).to_csv(dataset / "market_tracker.csv", index=False)
        pd.DataFrame([{
            "Date": today,
            "Open": 100,
            "High": 110,
            "Low": 95,
            "Close": 105,
            "Volume": 1000,
        }]).to_csv(dataset / "daily" / "tcs.csv", index=False)

    def test_missing_dataset_is_reported_without_creating_files(self):
        status = self.service.status()
        self.assertFalse(status["eod2"]["ready"])
        self.assertEqual(self.service.eod2_breadth()["status"], "not_installed")
        self.assertFalse((self.root / "eod2_data").exists())

    def test_nse_equity_quote_is_cached_by_symbol(self):
        quote = {"symbol": "TCS", "last_price": 123.45, "source": "NSE equity quote"}
        with patch("market.data_lab.fetch_equity_snapshot", return_value=quote) as fetch:
            self.assertEqual(self.service.nse_equity_quote("tcs"), quote)
            self.assertEqual(self.service.nse_equity_quote("TCS"), quote)

        fetch.assert_called_once_with("TCS")

    def test_reads_eod2_breadth_and_symbol_history(self):
        self._install_fixture_dataset()
        status = self.service.status()
        self.assertTrue(status["eod2"]["ready"])
        self.assertEqual(status["eod2"]["symbols"], 1)

        breadth = self.service.eod2_breadth()
        self.assertEqual(breadth["status"], "ready")
        self.assertEqual(breadth["metrics"]["PCT_50"], 61.2)

        history = self.service.eod2_history("TCS", 90)
        self.assertEqual(history["rows"][0]["Close"], 105)
        with self.assertRaises(FileNotFoundError):
            self.service.eod2_history("INFY", 90)

    def test_scans_local_history_and_reports_unreadable_symbols(self):
        self._install_fixture_dataset()
        size = 40
        high = [105.0] * size
        low = [95.0] * size
        close = [100.0] * size
        for index in (8, 25):
            high[index] = 110.0
            high[index - 1] = high[index + 1] = 107.0
        close[-1] = 109.0
        pd.DataFrame({
            "Date": pd.date_range("2025-01-01", periods=size),
            "High": high,
            "Low": low,
            "Close": close,
        }).to_csv(self.root / "eod2_data" / "daily" / "pattern.csv", index=False)
        (self.root / "eod2_data" / "daily" / "broken.csv").write_text("wrong\ncolumns\n", encoding="utf-8")

        with patch(
            "market.data_lab.threading.Thread",
            side_effect=lambda target, name, daemon: SimpleNamespace(start=target, name=name, daemon=daemon),
        ):
            status, started = self.service.start_pattern_scan()

        self.assertTrue(started)
        self.assertEqual(status["state"], "ready")
        self.assertEqual(status["scanned_symbols"], 3)
        self.assertEqual(status["skipped_symbols"], 1)
        self.assertIn("Double Top", [candidate["pattern"] for candidate in status["results"]])
        self.assertEqual(status["errors"][0]["symbol"], "BROKEN")

    def test_pattern_scan_requires_local_dataset(self):
        with self.assertRaisesRegex(RuntimeError, "EOD2 data is not installed"):
            self.service.start_pattern_scan()

    def test_dataset_download_and_pattern_scan_are_serialized(self):
        self._install_fixture_dataset()
        with patch(
            "market.data_lab.threading.Thread",
            side_effect=lambda target, name, daemon: SimpleNamespace(
                start=lambda: None, target=target, name=name, daemon=daemon
            ),
        ):
            _, started = self.service.start_pattern_scan()
            self.assertTrue(started)
            with self.assertRaises(DataLabBusyError):
                self.service.start_eod2_sync()

    def test_directory_swap_retries_transient_windows_access_denied(self):
        class WindowsAccessDenied(PermissionError):
            winerror = 5

        source = self.root / "staging"
        destination = self.root / "eod2_data"
        failure = WindowsAccessDenied("Access is denied")
        with (
            patch("market.data_lab.os.replace", side_effect=[failure, None]) as replace,
            patch("market.data_lab.time.sleep") as sleep,
        ):
            _replace_directory_with_retry(source, destination)

        self.assertEqual(replace.call_count, 2)
        sleep.assert_called_once_with(0.25)

    def test_directory_swap_surfaces_persistent_windows_access_denied(self):
        class WindowsAccessDenied(PermissionError):
            winerror = 5

        with (
            patch("market.data_lab.os.replace", side_effect=WindowsAccessDenied("Access is denied")) as replace,
            patch("market.data_lab.time.sleep"),
        ):
            with self.assertRaisesRegex(PermissionError, "after 6 attempts"):
                _replace_directory_with_retry(self.root / "staging", self.root / "eod2_data")

        self.assertEqual(replace.call_count, 6)

    def test_jugaad_history_uses_bounded_nse_client_and_shapes_rows(self):
        headers = [
            "CH_TIMESTAMP", "CH_OPENING_PRICE", "CH_TRADE_HIGH_PRICE", "CH_TRADE_LOW_PRICE",
            "CH_CLOSING_PRICE", "CH_TOT_TRADED_QTY", "COP_DELIV_QTY", "COP_DELIV_PERC",
        ]
        final_headers = [
            "DATE", "OPEN", "HIGH", "LOW", "CLOSE", "VOLUME", "DELIVERY QTY", "DELIVERY %",
        ]

        class FakeHistory:
            def __init__(self):
                self.s = SimpleNamespace(close=lambda: None, headers={})
                self.headers = {"User-Agent": "test"}

            def stock_raw(self, symbol, start_date, end_date, series):
                self.request_args = (symbol, start_date, end_date, series, self.workers)
                return [{
                    "CH_TIMESTAMP": date.today(),
                    "CH_OPENING_PRICE": 100,
                    "CH_TRADE_HIGH_PRICE": 110,
                    "CH_TRADE_LOW_PRICE": 95,
                    "CH_CLOSING_PRICE": 105,
                    "CH_TOT_TRADED_QTY": 1000,
                    "COP_DELIV_QTY": 600,
                    "COP_DELIV_PERC": 60.0,
                }]

        fake_module = SimpleNamespace(
            NSEHistory=FakeHistory,
            stock_select_headers=headers,
            stock_final_headers=final_headers,
            stock_dtypes=[lambda value: value] * len(headers),
        )
        with patch("market.data_lab.importlib.import_module", return_value=fake_module):
            result = self.service.jugaad_history("tcs", 30)

        self.assertEqual(result["source"], "Jugaad Data · NSE historical EOD")
        self.assertEqual(result["rows"][0]["CLOSE"], 105)
        self.assertEqual(result["rows"][0]["DELIVERY %"], 60.0)

    def test_jugaad_session_decodes_nse_json_bom(self):
        response = requests.Response()
        response.status_code = 200
        response._content = b'\xef\xbb\xbf{"data": []}'
        with patch.object(requests.Session, "request", return_value=response):
            result = _TimedSession().request("GET", "https://www.nseindia.com/api/history")
        self.assertEqual(result.json(), {"data": []})

    def test_jugaad_session_surfaces_http_failures_before_json_parsing(self):
        response = requests.Response()
        response.status_code = 503
        response.url = "https://www.nseindia.com/api/history"
        response._content = b"blocked"
        with patch.object(requests.Session, "request", return_value=response):
            with self.assertRaises(requests.HTTPError):
                _TimedSession().request("GET", response.url)

    def test_extracts_only_expected_files_and_rejects_traversal(self):
        archive_path = self.root / "fixture.zip"
        tracker = "Date,PCT_50,PCT_200,NET_NEW_HIGHS,AD_LINE,MCCLELLAN_OSC,NET_ADV_RATIO\n"
        with zipfile.ZipFile(archive_path, "w") as archive:
            archive.writestr("eod2_data-main/meta.json", '{"lastUpdate":"2026-04-10"}')
            archive.writestr("eod2_data-main/market_tracker.csv", tracker)
            archive.writestr("eod2_data-main/daily/tcs.csv", "Date,Close\n2026-04-10,105\n")
            archive.writestr(
                "eod2_data-main/daily/nifty 10 yr benchmark g-sec (clean price).csv",
                "Date,Close\n2026-04-10,105\n",
            )
            archive.writestr("eod2_data-main/README.md", "ignored")
        staging = self.root / "stage"
        DataLabService._extract_eod2_archive(archive_path, staging)
        self.assertTrue((staging / "daily" / "tcs.csv").is_file())
        self.assertTrue((staging / "daily" / "nifty 10 yr benchmark g-sec (clean price).csv").is_file())
        self.assertFalse((staging / "README.md").exists())

        unsafe_archive = self.root / "unsafe.zip"
        with zipfile.ZipFile(unsafe_archive, "w") as archive:
            archive.writestr("eod2_data-main/../../outside.csv", "unsafe")
        with self.assertRaisesRegex(ValueError, "unsafe path"):
            DataLabService._extract_eod2_archive(unsafe_archive, self.root / "unsafe-stage")
        self.assertFalse((self.root.parent / "outside.csv").exists())

        unsafe_name_archive = self.root / "unsafe-name.zip"
        with zipfile.ZipFile(unsafe_name_archive, "w") as archive:
            archive.writestr("eod2_data-main/daily/C:bad.csv", "unsafe")
        with self.assertRaisesRegex(ValueError, "unsafe daily filename"):
            DataLabService._extract_eod2_archive(unsafe_name_archive, self.root / "unsafe-name-stage")

        reserved_name_archive = self.root / "reserved-name.zip"
        with zipfile.ZipFile(reserved_name_archive, "w") as archive:
            archive.writestr("eod2_data-main/daily/CON.csv", "unsafe")
        with self.assertRaisesRegex(ValueError, "unsafe daily filename"):
            DataLabService._extract_eod2_archive(reserved_name_archive, self.root / "reserved-name-stage")


if __name__ == "__main__":
    unittest.main()
