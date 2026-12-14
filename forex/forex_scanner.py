"""
Forex / Crypto signal scanner.
Runs every 5 minutes on 15-min OHLCV bars.
Strategy: Break of Structure (BOS) → Fair Value Gap (FVG) → Entry at FVG
"""
from __future__ import annotations

import json
import logging
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional

import pandas as pd
from apscheduler.schedulers.background import BackgroundScheduler

from config import Config
from forex.forex_client import SYMBOLS, TICKERS, get_ohlcv, get_ohlcv_15m, get_tv_price
from forex.forex_engine import ForexEngine
from signals.signal_engine import SignalEngine

logger = logging.getLogger(__name__)


# How many recent 5-min bars to scan for Pullback Sniper entries
_PS_LOOKBACK_BARS = 3   # 3 bars = 15-min window — catches signals missed between cycles
SIGNALS_FILE = Path(__file__).resolve().parent.parent / "db" / "forex_signals.json"
_BAR = {"Pullback Sniper": pd.Timedelta(minutes=5), "BOS+FVG": pd.Timedelta(minutes=15)}


def resolve_outcome(signal: dict, d5: pd.DataFrame) -> dict:
    """First level touched after the signal candle closed: {"status": "TP"|"SL"|"OPEN", ...}.

    Uses the 5-minute candles that start after the signal bar has closed. A candle that touches both
    the stop and the target counts as SL, since its order inside the candle is unknown.
    """
    try:
        side, target, stop = signal["signal"], float(signal["target"]), float(signal["stop_loss"])
        start = pd.Timestamp(signal["time"])
    except (KeyError, TypeError, ValueError):
        return {"status": "OPEN"}
    start = start.tz_localize("UTC") if start.tzinfo is None else start.tz_convert("UTC")
    idx = d5.index.tz_localize("UTC") if d5.index.tz is None else d5.index.tz_convert("UTC")
    mask = idx >= start + _BAR.get(signal.get("model"), pd.Timedelta(minutes=5))
    after, after_idx = d5[mask], idx[mask]
    for ts, high, low in zip(after_idx, after["high"].to_numpy(), after["low"].to_numpy()):
        hit_stop = low <= stop if side == "BUY" else high >= stop
        hit_target = high >= target if side == "BUY" else low <= target
        if hit_stop or hit_target:
            status = "SL" if hit_stop else "TP"
            return {"status": status, "time": ts.isoformat(), "price": stop if hit_stop else target}
    checked = after_idx[-1].isoformat() if len(after_idx) else None
    return {"status": "OPEN", "checked_through": checked}


class ForexScanner:
    def __init__(self, config: Config, signals_file: Optional[Path] = SIGNALS_FILE):
        self.config = config
        self.engine_bos  = ForexEngine()           # 15-min BOS + FVG
        self.engine_ps   = SignalEngine(config)    # 5-min Pullback Sniper
        self._lock = threading.Lock()
        self._run_lock = threading.Lock()   # yfinance downloads are not thread-safe: one scan at a time
        self._prices: Dict[str, dict] = {}
        self._signals: List[dict] = []
        # Dedup: bar time (ISO) of the last PS signal emitted per ticker
        self._last_ps_bar: Dict[str, str] = {}
        self._signals_file = signals_file
        self._load_signals()
        self._scheduler = BackgroundScheduler(timezone="UTC")

    def _load_signals(self) -> None:
        """Signals survive restarts (they used to live only in memory)."""
        if not self._signals_file or not self._signals_file.exists():
            return
        try:
            self._signals = json.loads(self._signals_file.read_text(encoding="utf-8"))[:200]
        except (OSError, ValueError) as exc:
            logger.warning(f"Could not read {self._signals_file}: {exc}")
            return
        for s in reversed(self._signals):   # oldest first, so the newest wins
            if s.get("model") == "Pullback Sniper":
                self._last_ps_bar[s.get("ticker")] = s.get("time")

    def _save_signals(self) -> None:
        if not self._signals_file:
            return
        try:
            self._signals_file.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._signals_file.with_suffix(".tmp")
            tmp.write_text(json.dumps(self._signals, default=str), encoding="utf-8")
            tmp.replace(self._signals_file)
        except OSError as exc:
            logger.warning(f"Could not save forex signals: {exc}")

    # ── Lifecycle ─────────────────────────────────────────────────────────

    def start(self):
        threading.Thread(target=self._startup, daemon=True, name="forex-startup").start()
        self._scheduler.add_job(
            self.run_cycle, "interval", minutes=5, id="forex_scan",
            max_instances=1, coalesce=True,
        )
        self._scheduler.start()
        logger.info("ForexScanner started — scanning every 5 min")

    def _startup(self):
        self.backfill()
        self.run_cycle()

    def stop(self):
        self._scheduler.shutdown(wait=False)

    # ── Signal records ─────────────────────────────────────────────────────────────────

    @staticmethod
    def _bos_entry(ticker: str, sig, when: str) -> dict:
        meta = SYMBOLS[ticker]
        return {
            "time": when, "ticker": ticker, "symbol": meta["name"], "cat": meta["cat"], "icon": meta["icon"],
            "model": "BOS+FVG", "signal": sig.signal, "price": round(sig.price, 5),
            "target": round(sig.target, 5), "stop_loss": round(sig.stop_loss, 5),
            "fvg_low": round(sig.fvg_low, 5), "fvg_high": round(sig.fvg_high, 5),
            "bos_level": round(sig.bos_level, 5), "atr_value": round(sig.atr_value, 5),
            "confidence": sig.confidence, "reasons": sig.reasons,
        }

    @staticmethod
    def _ps_entry(ticker: str, sig, when: str) -> dict:
        meta = SYMBOLS[ticker]
        return {
            "time": when, "ticker": ticker, "symbol": meta["name"], "cat": meta["cat"], "icon": meta["icon"],
            "model": "Pullback Sniper", "signal": sig.signal, "price": round(sig.price, 5),
            "target": round(sig.target, 5), "stop_loss": round(sig.stop_loss, 5),
            "atr_value": round(sig.atr_value, 5), "confidence": sig.confidence,
            "rsi_value": round(sig.rsi_value, 1), "volume_ratio": round(sig.volume_ratio, 2),
            "reasons": sig.reasons,
        }

    @staticmethod
    def _iso_utc(ts) -> str:
        ts = pd.Timestamp(ts)
        return (ts.tz_localize("UTC") if ts.tzinfo is None else ts.tz_convert("UTC")).isoformat()

    def _update_outcomes(self, ticker: str, d5: pd.DataFrame) -> None:
        """Mark this ticker's open signals TP / SL from the 5-minute candles after each signal."""
        if d5 is None or d5.empty:
            return
        changed = False
        with self._lock:
            for s in self._signals:
                if s.get("ticker") != ticker or (s.get("outcome") or {}).get("status") in ("TP", "SL"):
                    continue
                result = resolve_outcome(s, d5)
                if result["status"] != (s.get("outcome") or {}).get("status"):
                    s["outcome"] = result
                    changed = True
            if changed:
                self._save_signals()

    def backfill(self, hours: int = 24, window: int = 600) -> int:
        """Replay both engines over the last ``hours`` so signals that fired before a restart show up."""
        with self._run_lock:
            return self._backfill(hours, window)

    def _backfill(self, hours: int, window: int) -> int:
        cutoff = pd.Timestamp.now(tz="UTC") - pd.Timedelta(hours=hours)
        found: List[dict] = []
        for ticker in TICKERS:
            name = SYMBOLS[ticker]["name"]
            try:
                d5 = get_ohlcv(ticker, days=12)
                if d5 is not None and len(d5) >= 110:
                    idx = d5.index.tz_localize("UTC") if d5.index.tz is None else d5.index.tz_convert("UTC")
                    for i in range(max(110, len(d5) - 400), len(d5)):
                        if idx[i] < cutoff:
                            continue
                        sig = self.engine_ps.analyze(name, d5.iloc[max(0, i + 1 - window): i + 1])
                        if sig:
                            found.append(self._ps_entry(ticker, sig, self._iso_utc(d5.index[i])))
                d15 = get_ohlcv_15m(ticker, days=7)
                if d15 is not None and len(d15) >= 40:
                    idx = d15.index.tz_localize("UTC") if d15.index.tz is None else d15.index.tz_convert("UTC")
                    for i in range(40, len(d15)):
                        if idx[i] < cutoff:
                            continue
                        sig = self.engine_bos.analyze(ticker, d15.iloc[: i + 1])
                        if sig:
                            found.append(self._bos_entry(ticker, sig, self._iso_utc(d15.index[i])))
            except Exception as exc:
                logger.warning(f"Forex backfill failed for {name}: {exc}")
        with self._lock:
            seen = {(s.get("ticker"), s.get("model"), self._iso_utc(s["time"])) for s in self._signals}
            new = [s for s in found if (s["ticker"], s["model"], s["time"]) not in seen]
            if new:
                self._signals = sorted(self._signals + new, key=lambda s: self._iso_utc(s["time"]), reverse=True)[:200]
                for s in reversed(self._signals):
                    if s.get("model") == "Pullback Sniper":
                        self._last_ps_bar[s["ticker"]] = s["time"]
                    if s["ticker"] in self._prices:
                        self._prices[s["ticker"]]["last_signal"] = s["signal"]
                self._save_signals()
        logger.info(f"Forex backfill: {len(new)} signal(s) from the last {hours} h")
        return len(new)

    # ── Core scan ─────────────────────────────────────────────────────────

    def run_cycle(self):
        with self._run_lock:
            self._run_cycle()

    def _run_cycle(self):
        logger.info("Forex/Crypto scan started")
        for ticker in TICKERS:
            meta = SYMBOLS[ticker]
            name = meta["name"]
            try:
                # 5-min data for live price card only
                df_5m = get_ohlcv(ticker, days=2)
                if df_5m is not None and len(df_5m) >= 2:
                    last_close = float(df_5m["close"].iloc[-1])
                    prev_close = float(df_5m["close"].iloc[-2])
                    change_pct = round((last_close - prev_close) / (prev_close + 1e-10) * 100, 2)
                else:
                    last_close = 0.0
                    change_pct = 0.0

                # Prefer TradingView live SPOT price for the card (gold/silver/crypto).
                # Falls back to the yfinance candle close if TV is unavailable.
                tv = get_tv_price(ticker)
                if tv:
                    last_close, change_pct = tv

                # Update live price card
                with self._lock:
                    self._prices[ticker] = {
                        "ticker":      ticker,
                        "name":        name,
                        "icon":        meta["icon"],
                        "cat":         meta["cat"],
                        "unit":        meta["unit"],
                        "price":       last_close,
                        "change_pct":  change_pct,
                        "last_signal": self._prices.get(ticker, {}).get("last_signal", None),
                        "updated":     datetime.now(timezone.utc).isoformat(),
                    }

                # 15-min BOS+FVG engine
                df_15m = get_ohlcv_15m(ticker, days=7)
                if df_15m is not None and len(df_15m) >= 40:
                    sig = self.engine_bos.analyze(ticker, df_15m)
                    if sig:
                        entry = self._bos_entry(ticker, sig, self._iso_utc(df_15m.index[-1]))
                        self._emit_signal(entry, ticker, sig.signal)
                        logger.info(
                            f"[BOS+FVG] {meta['icon']} {name} {sig.signal} "
                            f"@ {sig.price:.5g}  FVG[{sig.fvg_low:.5g}-{sig.fvg_high:.5g}]  "
                            f"SL={sig.stop_loss:.5g}  T={sig.target:.5g}  conf={sig.confidence:.0f}%"
                        )

                # 5-min Pullback Sniper engine — scan last _PS_LOOKBACK_BARS bars
                # so signals that fired between scan cycles are not missed.
                df_5m_ps = get_ohlcv(ticker, days=12)
                if df_5m_ps is not None and len(df_5m_ps) >= 110:
                    sig_ps      = None
                    sig_bar_ts  = None
                    n_ps = len(df_5m_ps)
                    for k in range(_PS_LOOKBACK_BARS):
                        # Slice df up to bar (n-k) so the "last bar" is n-1-k
                        df_slice = df_5m_ps.iloc[: n_ps - k] if k > 0 else df_5m_ps
                        if len(df_slice) < 110:
                            break
                        candidate = self.engine_ps.analyze(name, df_slice, df_15m=None, df_1h=None)
                        if candidate:
                            sig_ps     = candidate
                            sig_bar_ts = df_5m_ps.index[n_ps - 1 - k]
                            break

                    if sig_ps and sig_bar_ts is not None:
                        # Dedup: only emit if this bar hasn't been emitted before
                        last_bar = self._last_ps_bar.get(ticker)
                        bar_iso = self._iso_utc(sig_bar_ts)
                        if last_bar != bar_iso:
                            entry = self._ps_entry(ticker, sig_ps, bar_iso)
                            self._emit_signal(entry, ticker, sig_ps.signal)
                            self._last_ps_bar[ticker] = bar_iso
                            bars_ago_label = f" ({k} bar{'s' if k != 1 else ''} ago)" if k > 0 else ""
                            logger.info(
                                f"[PS] {meta['icon']} {name} {sig_ps.signal} "
                                f"@ {sig_ps.price:.5g}  conf={sig_ps.confidence:.0f}%{bars_ago_label}"
                            )
                self._update_outcomes(ticker, df_5m_ps)

            except Exception as exc:
                logger.error(f"ForexScanner error for {name}: {exc}")

        logger.info("Forex/Crypto scan complete")

    def _emit_signal(self, entry: dict, ticker: str, sig_type: str):
        """Thread-safe signal storage and price card update."""
        with self._lock:
            key = (entry.get("ticker"), entry.get("model"), entry.get("time"))
            if any((s.get("ticker"), s.get("model"), s.get("time")) == key for s in self._signals):
                return   # same candle already reported (the 15-min BOS bar spans three 5-min scans)
            self._signals.insert(0, entry)
            self._signals = self._signals[:200]
            if ticker in self._prices:
                self._prices[ticker]["last_signal"] = sig_type
            self._save_signals()

    # ── Data accessors ────────────────────────────────────────────────────

    def get_prices(self) -> List[dict]:
        """Returns live price cards for all symbols (in SYMBOLS order)."""
        with self._lock:
            return [self._prices[t] for t in TICKERS if t in self._prices]

    def get_signals(self, n: int = 100) -> List[dict]:
        """Signals from the last 24 hours (gold and crypto trade through the IST night)."""
        cutoff = datetime.now(timezone.utc).timestamp() - 24 * 3600
        with self._lock:
            result = []
            for s in self._signals:
                try:
                    ts = datetime.fromisoformat(s["time"])
                    ts = ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)
                    if ts.timestamp() >= cutoff:
                        result.append(s)
                except Exception:
                    result.append(s)
            return result[:n]
