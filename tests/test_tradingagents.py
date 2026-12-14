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

    def test_pre_run_hook_runs_first_and_its_failure_does_not_stop_the_run(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cli = root / "third_party" / "tradingagents" / "dist" / "cli" / "main.js"
            cli.parent.mkdir(parents=True)
            cli.write_text("// built test CLI", encoding="utf-8")
            order = []

            def hook():
                order.append("hook")
                raise OSError("skills folder not writable")

            def fake_run(*args, **kwargs):
                order.append("cli")
                return subprocess.CompletedProcess(args=[], returncode=0, stdout=json.dumps(
                    {"event": {"type": "turn.completed", "answer": "Neutral.", "sources": []}}) + "\n", stderr="")

            runner = TradingAgentsRunner(root, before_run=hook)
            with (
                patch("dashboard.tradingagents.shutil.which", return_value="node.exe"),
                patch("dashboard.tradingagents.subprocess.run", side_effect=fake_run) as run,
            ):
                started = runner.start({"analysis_type": "fno", "question": "Bias for NIFTY tomorrow?"})
                deadline = time.monotonic() + 2
                result = runner.get(started["id"])
                while result["status"] in {"queued", "running"} and time.monotonic() < deadline:
                    time.sleep(0.01)
                    result = runner.get(started["id"])
            self.assertEqual(result["status"], "completed")
            self.assertEqual(order, ["hook", "cli"])
            self.assertIn("nse-fno-positioning skill", run.call_args.args[0][3])

    def test_skill_install_writes_skill_and_dated_references(self):
        from market.ta_skill import SKILL_NAME, install_skill

        project_root = Path(__file__).resolve().parent.parent
        cash = {"from_saved": True, "saved_at": "2026-12-10T00:37:40+05:30", "records": [], "history": [
            {"date": "09-Dec-2026", "category": "FII", "buy": 21051.96, "sell": 17639.73, "net": 3412.23}]}
        fii = {"fut_idx_net": -87516, "fut_idx_net_chg": -1028, "fut_idx_long_pct": 24.9, "fut_stk_net": 946130,
               "opt_idx_call_net": -87729, "opt_idx_call_net_chg": -50461, "opt_idx_put_net": 258666,
               "opt_idx_put_net_chg": 7565}
        participants = {"source": "NSE participant-wise open interest", "sessions": [
            {"date": "2026-12-09", "participants": {"FII": fii}}]}

        def cues():
            raise ConnectionError("TradingView blocked")

        with tempfile.TemporaryDirectory() as home:
            target = install_skill(project_root, cash=lambda: cash, participants=lambda: participants,
                                   cues=cues, home=Path(home))
            self.assertEqual(target.name, SKILL_NAME)
            self.assertIn("name: nse-fno-positioning", (target / "SKILL.md").read_text(encoding="utf-8"))
            text = (target / "references" / "latest.md").read_text(encoding="utf-8")
        self.assertIn("| 09-Dec-2026 | FII | 21,051.96 | 17,639.73 | +3,412.23 |", text)
        self.assertIn("last downloaded figures (saved 2026-12-10T00:37:40+05:30)", text)
        self.assertIn("| FII | -87,516 (-1,028) | 24.9 |", text)
        self.assertIn("Unavailable: ConnectionError: TradingView blocked.", text)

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

    def test_failed_turn_reason_from_json_output_is_reported(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cli = root / "third_party" / "tradingagents" / "dist" / "cli" / "main.js"
            cli.parent.mkdir(parents=True)
            cli.write_text("// built test CLI", encoding="utf-8")
            runner = TradingAgentsRunner(root)
            stdout = json.dumps({"event": {"type": "turn.failed", "error": {
                "kind": "rate_limited", "message": "You exceeded your current quota"}}}) + "\n"
            failed = subprocess.CompletedProcess(args=[], returncode=1, stdout=stdout, stderr="")
            with (
                patch("dashboard.tradingagents.shutil.which", return_value="node.exe"),
                patch("dashboard.tradingagents.subprocess.run", return_value=failed),
            ):
                started = runner.start({"question": "Analyze TCS"})
                deadline = time.monotonic() + 2
                result = runner.get(started["id"])
                while result["status"] in {"queued", "running"} and time.monotonic() < deadline:
                    time.sleep(0.01)
                    result = runner.get(started["id"])
            self.assertEqual(result["error"], "TradingAgents could not answer: You exceeded your current quota")


if __name__ == "__main__":
    unittest.main()
