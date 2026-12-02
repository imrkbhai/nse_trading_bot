import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from forex.forex_scanner import ForexScanner


def cfg():
    return SimpleNamespace(MIN_CONFIDENCE_SCORE=65.0, VOLUME_SPIKE_MULTIPLIER=2.0,
                           ATR_SL_MULTIPLIER=1.5, ATR_TARGET_MULTIPLIER=3.0)


class ForexSignalStoreTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.file = Path(self.dir.name) / "forex_signals.json"

    def tearDown(self):
        self.dir.cleanup()

    def test_signals_survive_a_restart_and_keep_dedup(self):
        bar = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
        first = ForexScanner(cfg(), self.file)
        first._emit_signal({"time": bar, "ticker": "GC=F", "symbol": "GOLD", "model": "Pullback Sniper",
                            "signal": "SELL"}, "GC=F", "SELL")
        again = ForexScanner(cfg(), self.file)
        self.assertEqual([s["signal"] for s in again.get_signals()], ["SELL"])
        self.assertEqual(again._last_ps_bar["GC=F"], bar)

    def test_lists_last_24_hours_not_calendar_day(self):
        now = datetime.now(timezone.utc)
        rows = [{"time": (now - timedelta(hours=h)).isoformat(), "signal": str(h)} for h in (1, 23, 25)]
        self.file.write_text(json.dumps(rows), encoding="utf-8")
        self.assertEqual([s["signal"] for s in ForexScanner(cfg(), self.file).get_signals()], ["1", "23"])

    def test_backfill_recovers_recent_signals_once(self):
        import pandas as pd
        from unittest import mock

        end = pd.Timestamp.now(tz="UTC").floor("5min")
        idx = pd.date_range(end=end, periods=600, freq="5min")
        d5 = pd.DataFrame({"open": 1.0, "high": 1.0, "low": 1.0, "close": 1.0, "volume": 1.0}, index=idx)
        sell = SimpleNamespace(signal="SELL", price=1.0, target=0.9, stop_loss=1.1, atr_value=0.01,
                               confidence=75.0, rsi_value=40.0, volume_ratio=1.0, reasons=["test"])
        fire_at = {len(d5) - 10, len(d5) - 400}      # 50 min ago, and ~33 h ago (outside 24 h)
        scanner = ForexScanner(cfg(), self.file)
        scanner.engine_ps.analyze = lambda name, df, *a, **k: sell if df.index[-1] in {idx[i] for i in fire_at} else None
        with mock.patch("forex.forex_scanner.TICKERS", ["GC=F"]), \
                mock.patch("forex.forex_scanner.get_ohlcv", return_value=d5), \
                mock.patch("forex.forex_scanner.get_ohlcv_15m", return_value=None):
            self.assertEqual(scanner.backfill(), 1)
            self.assertEqual(scanner.backfill(), 0)             # nothing new the second time
        sigs = scanner.get_signals()
        self.assertEqual([(s["signal"], s["model"]) for s in sigs], [("SELL", "Pullback Sniper")])
        self.assertEqual(sigs[0]["time"], idx[len(d5) - 10].isoformat())


if __name__ == "__main__":
    unittest.main()
