import json
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from dashboard.tradingagents import TradingAgentsError, TradingAgentsRunner, TradingAgentsUnavailable


class TradingAgentsRunnerTests(unittest.TestCase):
    def test_validates_supported_research_modes_and_question_length(self):
        analysis_type, question, prompt = TradingAgentsRunner.validate_request({
            "analysis_type": "portfolio",
            "question": "Review this allocation.",
        })
        self.assertEqual((analysis_type, question), ("portfolio", "Review this allocation."))
        self.assertIn("Portfolio and risk review", prompt)
        with self.assertRaisesRegex(TradingAgentsError, "Unknown analysis type"):
            TradingAgentsRunner.validate_request({"analysis_type": "execute", "question": "Buy TCS"})
        with self.assertRaisesRegex(TradingAgentsError, "3000 characters"):
            TradingAgentsRunner.validate_request({"question": "x" * 3001})

    def test_start_requires_built_cli_and_node(self):
        with tempfile.TemporaryDirectory() as directory:
            runner = TradingAgentsRunner(directory)
            with patch("dashboard.tradingagents.shutil.which", return_value="node.exe"):
                with self.assertRaises(TradingAgentsUnavailable):
                    runner.start({"question": "Analyze TCS"})

    def test_run_extracts_answer_and_sources_from_jsonl(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cli = root / "third_party" / "tradingagents" / "dist" / "cli" / "main.js"
            cli.parent.mkdir(parents=True)
            cli.write_text("// built test CLI", encoding="utf-8")
            runner = TradingAgentsRunner(root)
            output = json.dumps({
                "event": {
                    "type": "turn.completed",
                    "answer": "Revenue grew 10%.",
                    "sources": [{"tool": "statements", "period": "Q2"}],
                },
            })
            completed = subprocess.CompletedProcess(args=[], returncode=0, stdout=output + "\n", stderr="")
            with (
                patch("dashboard.tradingagents.shutil.which", return_value="node.exe"),
                patch("dashboard.tradingagents.subprocess.run", return_value=completed) as run,
            ):
                started = runner.start({"analysis_type": "company", "question": "Review TCS."})
                deadline = time.monotonic() + 2
                result = runner.get(started["id"])
                while result["status"] in {"queued", "running"} and time.monotonic() < deadline:
                    time.sleep(0.01)
                    result = runner.get(started["id"])

            self.assertEqual(result["status"], "completed")
            self.assertEqual(result["answer"], "Revenue grew 10%.")
            self.assertEqual(result["sources"], [{"tool": "statements", "period": "Q2"}])
            self.assertEqual(run.call_args.args[0][:2], ["node.exe", str(cli)])
            self.assertIn("--json", run.call_args.args[0])
            self.assertFalse(run.call_args.kwargs["check"])

    def test_provider_error_is_redacted_before_returning(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cli = root / "third_party" / "tradingagents" / "dist" / "cli" / "main.js"
            cli.parent.mkdir(parents=True)
            cli.write_text("// built test CLI", encoding="utf-8")
            runner = TradingAgentsRunner(root)
            failed = subprocess.CompletedProcess(args=[], returncode=1, stdout="", stderr="bad token: test-secret")
            with (
                patch("dashboard.tradingagents.shutil.which", return_value="node.exe"),
                patch("dashboard.tradingagents.subprocess.run", return_value=failed),
                patch.dict("os.environ", {"TEST_API_KEY": "test-secret"}),
            ):
                started = runner.start({"question": "Analyze TCS"})
                deadline = time.monotonic() + 2
                result = runner.get(started["id"])
                while result["status"] in {"queued", "running"} and time.monotonic() < deadline:
                    time.sleep(0.01)
                    result = runner.get(started["id"])

            self.assertEqual(result["status"], "failed")
            self.assertNotIn("test-secret", result["error"])
            self.assertIn("[redacted]", result["error"])


if __name__ == "__main__":
    unittest.main()
