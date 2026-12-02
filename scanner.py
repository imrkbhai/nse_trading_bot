"""Main scanner — concurrent symbol scanning with APScheduler."""
from __future__ import annotations

import logging
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from typing import List, Optional
from zoneinfo import ZoneInfo

from config import Config
from data.fyers_client import FyersClient
from data.stock_universe import StockUniverse
from signals.signal_engine import Signal, SignalEngine
from alerts.telegram_notifier import TelegramNotifier
from broker.trade_executor import TradeExecutor
from shared_state import state
from strategies import regime
from strategies.pine_port import STRATEGIES, latest_signals, to_ist_naive

logger = logging.getLogger(__name__)

IST = ZoneInfo("Asia/Kolkata")
MAX_WORKERS = 10   # concurrent API calls to Fyers


class NSEScanner:
    def __init__(self, config: Config):
        self.config = config
        self.client = FyersClient(
            config.FYERS_CLIENT_ID,
            config.FYERS_ACCESS_TOKEN,
        )
        self.universe = StockUniverse(config)
        self.engine = SignalEngine(config)
        self.notifier = TelegramNotifier(config.TELEGRAM_BOT_TOKEN, config.TELEGRAM_CHAT_ID)
        self.executor = TradeExecutor(self.client, config)
        self._symbols: List[str] = []
        names = [s.strip() for s in (config.PINE_STRATEGIES or "").split(",") if s.strip()]
        unknown = [s for s in names if s not in STRATEGIES]
        if unknown:
            logger.warning(f"Ignoring unknown PINE_STRATEGIES: {', '.join(unknown)} (use {', '.join(STRATEGIES)})")
        self._pine_strategies = [s for s in names if s in STRATEGIES]

    # ── Lifecycle ────────────────────────────────────────────────────────────

    def initialize(self):
        logger.info("Loading NSE instruments from Fyers…")
        all_syms = self.client.load_instruments()
        self.universe.set_symbols(all_syms)
        self._symbols = self.universe.get_filtered_symbols(self.config.MAX_SYMBOLS)
        msg = (
            f"NSE Scanner started\n"
            f"Symbols: {len(self._symbols)}\n"
            f"Interval: {self.config.SCAN_INTERVAL_MINUTES} min\n"
            f"Min confidence: {self.config.MIN_CONFIDENCE_SCORE}%\n"
            f"Execution: {'auto-trade enabled' if self.config.AUTO_TRADE_ENABLED else 'signals only (no orders)'}"
        )
        logger.info(msg)
        self.notifier.notify_text(f"🚀 {msg}")

    # ── Single symbol scan ───────────────────────────────────────────────────

    def _scan_symbol(self, symbol: str) -> List[Signal]:
        """Existing engine + optional Pine-port strategies, then the regime filter."""
        try:
            df_5m = self.client.get_ohlcv(symbol, "5minute", days=12)
            if df_5m is None or len(df_5m) < 110:
                return []
            df_15m = self.client.get_ohlcv(symbol, "15minute", days=12)
            df_1h = self.client.get_ohlcv(symbol, "60minute", days=20)
            found: List[Signal] = []
            sig = self.engine.analyze(symbol, df_5m, df_15m, df_1h)
            if sig is not None:
                found.append(sig)

            df_ist = to_ist_naive(df_5m)
            if self._pine_strategies:
                for s in latest_signals(df_ist, self._pine_strategies, datetime.now(IST).replace(tzinfo=None),
                                        rr=self.config.PINE_RR, orb_minutes=self.config.PINE_ORB_MINUTES):
                    found.append(Signal(
                        symbol=symbol, signal=s.side, confidence=s.confidence, price=s.entry,
                        atr_value=0.0, stop_loss=s.stop, target=s.target, reasons=s.reasons,
                    ))
            return self._apply_regime(found, df_ist)
        except Exception as exc:
            logger.debug(f"_scan_symbol({symbol}): {exc}")
            return []

    def _apply_regime(self, signals: List[Signal], df_ist) -> List[Signal]:
        mode = self.config.REGIME_FILTER
        if not signals or mode not in ("tag", "block"):
            return signals
        vix = ((state.market_context or {}).get("options") or {}).get("vix")
        reg = regime.classify(df_ist, vix, self.config.REGIME_ADX_TREND, self.config.REGIME_ADX_RANGE,
                              self.config.REGIME_VIX_HIGH)
        kept = []
        for s in signals:
            conf = regime.apply(mode, s.signal, s.confidence, s.reasons, reg)
            if conf is None:
                logger.info(f"{s.symbol}: {s.signal} dropped by regime filter ({reg['label'] if reg else '?'})")
                continue
            s.confidence = conf
            kept.append(s)
        return kept

    # ── Full scan cycle ───────────────────────────────────────────────────────

    def run_cycle(self):
        if not self._symbols:
            logger.warning("No symbols loaded — skipping cycle")
            return

        state.set_running(True)
        start = time.time()
        buy_count = sell_count = 0

        with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
            futures = {pool.submit(self._scan_symbol, sym): sym for sym in self._symbols}
            for fut in as_completed(futures):
                for signal in fut.result():
                    self._publish(signal)
                    if signal.signal == "BUY":
                        buy_count += 1
                    else:
                        sell_count += 1

        elapsed = time.time() - start
        state.update_scan_stats(len(self._symbols))
        state.set_running(False)
        logger.info(
            f"Cycle done in {elapsed:.1f}s — BUY:{buy_count} SELL:{sell_count} "
            f"(scanned {len(self._symbols)})"
        )
        self.notifier.notify_summary(len(self._symbols), buy_count, sell_count, elapsed)

    def _publish(self, signal: Signal):
        logger.info(
            f"[{signal.signal}] {signal.symbol} ₹{signal.price:.2f} "
            f"conf={signal.confidence:.1f}% | {' | '.join(signal.reasons)}"
        )
        # Push to shared state (dashboard + SSE)
        state.add_signal({
            "time": datetime.now().isoformat(),
            "symbol": signal.symbol,
            "signal": signal.signal,
            "price": signal.price,
            "target": signal.target,
            "stop_loss": signal.stop_loss,
            "atr_value": signal.atr_value,
            "rsi_value": signal.rsi_value,
            "volume_ratio": signal.volume_ratio,
            "confidence": signal.confidence,
            "reasons": signal.reasons,
        })
        self.notifier.notify(signal)
        if self.config.AUTO_TRADE_ENABLED:
            self.executor.execute(signal)
