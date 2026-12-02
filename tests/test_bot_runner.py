import unittest
from unittest.mock import Mock, patch

from bot_runner import CombinedScanner


class CombinedScannerTests(unittest.TestCase):
    @patch("bot_runner.state.set_running")
    def test_runs_equity_then_options(self, set_running):
        calls = []
        equity = Mock()
        equity.run_cycle.side_effect = lambda: calls.append("equity")
        options = Mock()
        options.run_cycle.side_effect = lambda: calls.append("options")
        scanner = CombinedScanner(equity, options)

        scanner.run_cycle()

        self.assertEqual(calls, ["equity", "options"])
        equity.run_cycle.assert_called_once_with()
        options.run_cycle.assert_called_once_with()
        self.assertEqual(set_running.call_args_list[-1].args, (False,))

    @patch("bot_runner.state.set_running")
    def test_runs_options_and_surfaces_equity_failure(self, _set_running):
        equity = Mock()
        equity.run_cycle.side_effect = ValueError("equity data unavailable")
        options = Mock()
        scanner = CombinedScanner(equity, options)

        with self.assertRaisesRegex(RuntimeError, "equity"):
            scanner.run_cycle()

        options.run_cycle.assert_called_once_with()

    @patch("bot_runner.state.set_running")
    def test_equity_scanner_can_be_disabled(self, _set_running):
        options = Mock()
        CombinedScanner(None, options).run_cycle()
        options.run_cycle.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
