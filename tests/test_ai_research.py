import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pandas as pd

from dashboard.ai_research import AIResearchError, AIResearchRunner
from storage.research_run_store import ResearchRunStore


class AIResearchRequestTests(unittest.TestCase):
    def test_valid_request_normalizes_symbols_and_defaults_offline(self):
        params = AIResearchRunner.validate_request({"symbols": "reliance, TCS"})
        self.assertEqual(params["symbols"], ["RELIANCE", "TCS"])
        self.assertEqual(params["provider"], "offline")
        self.assertEqual((params["interval"], params["generations"]), ("5minute", 1))
        self.assertEqual(params["benchmark"], "NIFTY50")

    def test_rejects_invalid_symbols_ranges_intervals_and_providers(self):
        for request in (
            {"symbols": ""},
            {"symbols": "RELIANCE,RELIANCE"},
            {"symbols": "RELIANCE", "days": 0},
            {"symbols": "RELIANCE", "interval": "tick"},
            {"symbols": "RELIANCE", "provider": "unknown"},
            {"symbols": "RELIANCE", "benchmark": "SP500"},
            {"symbols": "NSE:ABC,NSE_ABC"},
        ):
            with self.subTest(request=request), self.assertRaises(AIResearchError):
                AIResearchRunner.validate_request(request)

    def test_benchmark_return_uses_overlapping_data_window(self):
        dates = pd.date_range("2026-01-01", periods=4, freq="D")
        symbol_frame = pd.DataFrame({"close": [11, 12]}, index=dates[1:3])
        benchmark_frame = pd.DataFrame({"close": [100, 105, 110, 120]}, index=dates)
        with tempfile.TemporaryDirectory() as directory:
            runner = AIResearchRunner(lambda *args: benchmark_frame, Path(directory))
            returns = runner._benchmark_returns("NIFTY50", "day", 30, {"TCS": symbol_frame})
        self.assertEqual(returns["TCS"]["symbol"], "NSE:NIFTY50-INDEX")
        self.assertAlmostEqual(returns["TCS"]["return_pct"], (110 / 105 - 1) * 100, places=4)
        self.assertEqual(returns["TCS"]["start"], dates[1].isoformat())
        self.assertEqual(returns["TCS"]["end"], dates[2].isoformat())

    def test_rejected_candidates_keep_gate_reasons(self):
        passed = SimpleNamespace(
            passed=True, score=1.0, checks={}, error=None,
            to_dict=lambda: {"symbol": "RELIANCE", "passed": True, "checks": {}, "reasons": []},
        )
        failed = SimpleNamespace(
            passed=False, score=0.0, checks={"sharpe_oos": False}, error=None,
            to_dict=lambda: {
                "symbol": "TCS", "passed": False, "checks": {"sharpe_oos": False},
                "reasons": ["out-of-sample Sharpe -0.3 < 0.5"],
            },
        )
        cycle = SimpleNamespace(
            symbols=[SimpleNamespace(evaluations=[passed, failed])],
            distinct_winners=[passed],
        )
        winners, failures, summary, count = AIResearchRunner._candidate_results(cycle, {"TCS": "TCS"})
        self.assertEqual(len(winners), 1)
        self.assertEqual(failures[0]["reasons"], ["out-of-sample Sharpe -0.3 < 0.5"])
        self.assertEqual(summary, {"sharpe_oos": 1})
        self.assertEqual(count, 1)

    def test_completed_cycle_saves_benchmark_and_rejected_reasons(self):
        dates = pd.date_range("2026-01-01", periods=250, freq="D")
        frame = pd.DataFrame({"close": range(100, 350)}, index=dates)
        passed = SimpleNamespace(
            passed=True, score=1.0, checks={}, error=None,
            to_dict=lambda: {"symbol": "TCS", "name": "pass", "passed": True, "checks": {}, "reasons": [],
                             "out_of_sample": {"sharpe": 1.1}},
        )
        failed = SimpleNamespace(
            passed=False, score=0.1, checks={"sharpe_oos": False}, error=None,
            to_dict=lambda: {"symbol": "TCS", "name": "reject", "passed": False,
                             "checks": {"sharpe_oos": False}, "reasons": ["OOS Sharpe below threshold"],
                             "out_of_sample": {"sharpe": -0.2}},
        )
        cycle = SimpleNamespace(
            run_id=7, seconds=1.0, tested=2, distinct_winners=[passed], winners=[passed],
            symbols=[SimpleNamespace(evaluations=[passed, failed])],
            report_md="run_0007.md", report_json="winners_latest.json",
        )

        class FakeSettings:
            def __init__(self):
                self.llm = SimpleNamespace(provider="", model=None)
                self.data = SimpleNamespace(source="", symbols=[], interval="", periods_per_year=0, path="")
                self.swarm = SimpleNamespace(generations=1, concurrency=2)
                self.runtime = SimpleNamespace(workers=1, parallel_symbols=1, db_path="", reports_dir="")
                self.backtest = SimpleNamespace(fee_bps=0, slippage_bps=0)

        class FakePipeline:
            def __init__(self, settings, quiet=True):
                self.settings = settings

            async def run_cycle(self):
                return cycle

            def close(self):
                pass

        def history_fetch(symbol, interval, days):
            return frame

        with tempfile.TemporaryDirectory() as directory:
            runner = AIResearchRunner(history_fetch, directory)
            params = runner.validate_request({"symbols": "TCS", "days": 30})
            runner._jobs["job-7"] = {"status": "running"}
            try:
                with patch.object(runner, "_load_modules", return_value=(FakeSettings, FakePipeline)):
                    runner._run("job-7", params)
                job = runner.get("job-7")
                self.assertEqual(job["status"], "done")
                self.assertEqual(job["result"]["benchmark_returns"]["TCS"]["return_pct"], 249.0)
                self.assertEqual(job["result"]["failed_candidates"][0]["reasons"], ["OOS Sharpe below threshold"])
                self.assertEqual(job["result"]["failure_summary"], {"sharpe_oos": 1})
                saved = runner.get_saved_run(job["result"]["saved_id"])
                self.assertEqual(saved["params"]["fee_bps"], 5.0)
            finally:
                if runner._saved_runs is not None:
                    runner._saved_runs.close()


class ResearchRunStoreTests(unittest.TestCase):
    def test_saved_runs_persist_comparison_metadata_and_results(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "research.sqlite3"
            store = ResearchRunStore(path)
            run_id = store.save("job-1", {
                "symbols": ["TCS"], "days": 30, "benchmark": "NIFTY50",
                "fee_bps": 5, "slippage_bps": 8,
            }, {
                "tested": 4, "passed_count": 1, "winner_count": 1, "failed_count": 3,
                "failure_summary": {"sharpe_oos": 2},
                "periods": {"TCS": {"start": "2026-01-01", "end": "2026-01-30", "bars": 30}},
                "benchmark_returns": {"TCS": {"symbol": "NSE:NIFTY50-INDEX", "return_pct": 1.25}},
                "failed_candidates": [{"symbol": "TCS", "reasons": ["low OOS Sharpe"]}],
            })
            store.close()

            reopened = ResearchRunStore(path)
            try:
                listing = reopened.list()
                detail = reopened.get(run_id)
                self.assertEqual(listing[0]["params"]["fee_bps"], 5)
                self.assertEqual(listing[0]["summary"]["benchmark_returns"]["TCS"]["return_pct"], 1.25)
                self.assertEqual(detail["result"]["failed_candidates"][0]["reasons"], ["low OOS Sharpe"])
            finally:
                reopened.close()
