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

    def test_outcome_is_the_first_level_hit_after_the_signal_candle(self):
        import pandas as pd
        from forex.forex_scanner import resolve_outcome

        idx = pd.date_range("2026-12-14 08:00", periods=6, freq="5min", tz="UTC")
        d5 = pd.DataFrame({"open": 100.0, "high": [100, 112, 101, 103, 111, 100],
                           "low": [100, 95, 99, 97, 100, 89], "close": 100.0}, index=idx)
        sell = {"time": idx[0].isoformat(), "model": "Pullback Sniper", "signal": "SELL", "target": 98.0, "stop_loss": 110.0}
        # The signal candle's own spike (12:00) is ignored; 08:05 touches both -> SL (conservative).
        self.assertEqual(resolve_outcome(sell, d5)["status"], "SL")
        buy = {"time": idx[1].isoformat(), "model": "Pullback Sniper", "signal": "BUY", "target": 110.5, "stop_loss": 96.0}
        out = resolve_outcome(buy, d5)
        self.assertEqual((out["status"], out["time"], out["price"]), ("TP", idx[4].isoformat(), 110.5))
        bos = {"time": idx[0].isoformat(), "model": "BOS+FVG", "signal": "BUY", "target": 200.0, "stop_loss": 90.0}
        self.assertEqual(resolve_outcome(bos, d5)["status"], "SL")     # 15-min bar: checks from 08:15; 08:25 low 89
        open_sig = {"time": idx[-1].isoformat(), "model": "Pullback Sniper", "signal": "BUY", "target": 200.0, "stop_loss": 1.0}
        self.assertEqual(resolve_outcome(open_sig, d5)["status"], "OPEN")

    def test_outcomes_are_saved_and_final_ones_are_not_recomputed(self):
        import pandas as pd

        idx = pd.date_range(end=pd.Timestamp.now(tz="UTC").floor("5min"), periods=4, freq="5min")
        d5 = pd.DataFrame({"open": 1.0, "high": [1.0, 1.0, 1.25, 1.0], "low": 1.0, "close": 1.0}, index=idx)
        scanner = ForexScanner(cfg(), self.file)
        scanner._emit_signal({"time": idx[0].isoformat(), "ticker": "GC=F", "symbol": "GOLD", "model": "Pullback Sniper",
                              "signal": "BUY", "target": 1.2, "stop_loss": 0.8}, "GC=F", "BUY")
        scanner._update_outcomes("GC=F", d5)
        self.assertEqual(ForexScanner(cfg(), self.file).get_signals()[0]["outcome"]["status"], "TP")
        crash = d5.assign(low=0.5)                      # a later stop-out must not overwrite the recorded TP
        scanner._update_outcomes("GC=F", crash)
        self.assertEqual(scanner.get_signals()[0]["outcome"]["status"], "TP")


if __name__ == "__main__":
    unittest.main()
