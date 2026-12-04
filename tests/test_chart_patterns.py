import unittest

import pandas as pd

from market.chart_patterns import find_chart_patterns


class ChartPatternTests(unittest.TestCase):
    @staticmethod
    def _history(pattern):
        size = 40
        high = [105.0] * size
        low = [95.0] * size
        close = [100.0] * size
        if pattern == "double_top":
            for index in (8, 25):
                high[index] = 110.0
                high[index - 1] = high[index + 1] = 107.0
            close[-1] = 109.0
        elif pattern == "double_bottom":
            for index in (8, 25):
                low[index] = 90.0
                low[index - 1] = low[index + 1] = 93.0
            close[-1] = 91.0
        return pd.DataFrame({
            "Date": pd.date_range("2025-01-01", periods=size),
            "High": high,
            "Low": low,
            "Close": close,
        })

    def test_detects_double_top_and_double_bottom(self):
        top = find_chart_patterns(self._history("double_top"), "TCS")
        bottom = find_chart_patterns(self._history("double_bottom"), "INFY")

        self.assertIn("Double Top", [candidate["pattern"] for candidate in top])
        self.assertIn("Double Bottom", [candidate["pattern"] for candidate in bottom])
        self.assertEqual(top[0]["bias"], "Bearish watch")
        self.assertEqual(bottom[0]["bias"], "Bullish watch")

    def test_detects_head_and_shoulders_shapes(self):
        size = 50
        high = [105.0] * size
        low = [95.0] * size
        close = [100.0] * size
        for index, value in ((8, 110.0), (20, 120.0), (32, 111.0)):
            high[index] = value
            high[index - 1] = high[index + 1] = value - 3
        for index, value in ((8, 90.0), (20, 80.0), (32, 91.0)):
            low[index] = value
            low[index - 1] = low[index + 1] = value + 3
        close[-1] = 103.0
        frame = pd.DataFrame({
            "Date": pd.date_range("2025-01-01", periods=size),
            "High": high,
            "Low": low,
            "Close": close,
        })

        patterns = {candidate["pattern"] for candidate in find_chart_patterns(frame, "TCS")}

        self.assertIn("Head and Shoulders", patterns)
        self.assertIn("Inverse Head and Shoulders", patterns)

    def test_short_or_malformed_history_does_not_create_candidates(self):
        short = self._history("double_top").head(20)
        self.assertEqual(find_chart_patterns(short, "TCS"), [])
        with self.assertRaisesRegex(ValueError, "Date, High, Low and Close"):
            find_chart_patterns(pd.DataFrame({"Date": [], "Close": []}), "TCS")


if __name__ == "__main__":
    unittest.main()
