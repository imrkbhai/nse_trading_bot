"""
backtest.py — Replay signal engine on historical Fyers data.

Runs its OWN web server (port 5000) — no need to run main.py alongside.
Works 24x7, market open or closed.

Usage:
    python tools/backtest.py                    # 50 symbols, last 15 days
    python tools/backtest.py --symbols 100      # more symbols
    python tools/backtest.py --days 30          # longer history
    python tools/backtest.py --loop             # repeat forever (continuous mode)
"""
from __future__ import annotations

import argparse
import logging
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime

import pandas as pd

import _bootstrap  # noqa: F401  (project root on sys.path, cwd = root)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)
logger = logging.getLogger(__name__)


def _start_web(port: int = 5000):
    from dashboard.app import create_app
    app = create_app()
    logger.info(f"Dashboard → http://localhost:{port}")
    app.run(host="0.0.0.0", port=port, debug=False, use_reloader=False)


def _validate_outcome(signal, future_df: pd.DataFrame):
    """
    Check next 20 candles: did price hit target or SL first?
    Returns (outcome_str, pnl_pct) where pnl_pct is % gain/loss vs entry.
    """
    if future_df is None or len(future_df) == 0:
        return "OPEN", 0.0
    for _, row in future_df.iterrows():
        if signal.signal == "BUY":
            if row["high"] >= signal.target:
                pnl = (signal.target - signal.price) / signal.price * 100
                return "WIN ✅", round(pnl, 2)
            if row["low"] <= signal.stop_loss:
                pnl = (signal.stop_loss - signal.price) / signal.price * 100
                return "LOSS ❌", round(pnl, 2)
        else:
            if row["low"] <= signal.target:
                pnl = (signal.price - signal.target) / signal.price * 100
                return "WIN ✅", round(pnl, 2)
            if row["high"] >= signal.stop_loss:
                pnl = (signal.price - signal.stop_loss) / signal.price * 100
                return "LOSS ❌", round(pnl, 2)
    return "OPEN ⏳", 0.0


def backtest_symbol(client, engine, symbol: str, days: int):
    from shared_state import state
    results = []

    df_5m = client.get_ohlcv(symbol, "5minute", days=days)
    if df_5m is None or len(df_5m) < 60:
        return []

    df_15m = client.get_ohlcv(symbol, "15minute", days=days)
    df_1h  = client.get_ohlcv(symbol, "60minute", days=days)

    step = 15  # analyse every 15th candle (faster)
    for i in range(55, len(df_5m) - 20, step):
        w5  = df_5m.iloc[:i]
        ts  = w5.index[-1]
        w15 = df_15m[df_15m.index <= ts] if df_15m is not None else None
        w1h = df_1h[df_1h.index  <= ts] if df_1h  is not None else None

        signal = engine.analyze(symbol, w5, w15, w1h)
        if signal is None:
            continue

        outcome, pnl_pct = _validate_outcome(signal, df_5m.iloc[i: i + 20])

        state.add_signal({
            "time":         ts.strftime("%Y-%m-%d %H:%M"),
            "symbol":       signal.symbol,
            "signal":       signal.signal,
            "price":        signal.price,
            "target":       signal.target,
            "stop_loss":    signal.stop_loss,
            "atr_value":    signal.atr_value,
            "rsi_value":    signal.rsi_value,
            "volume_ratio": signal.volume_ratio,
            "confidence":   signal.confidence,
            "reasons":      signal.reasons,
            "outcome":      outcome,
        })
        results.append((outcome, pnl_pct))

    return results


def run_backtest(symbols: list, days: int, cfg):
    from data.fyers_client import FyersClient
    from signals.signal_engine import SignalEngine
    from shared_state import state

    client = FyersClient(cfg.FYERS_CLIENT_ID, cfg.FYERS_ACCESS_TOKEN)
    engine = SignalEngine(cfg)

    logger.info(f"{'='*55}")
    logger.info(f"BACKTEST START  |  {len(symbols)} symbols  |  {days} days")
    logger.info(f"{'='*55}")
    state.set_running(True)

    all_outcomes = []
    done = 0

    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = {pool.submit(backtest_symbol, client, engine, s, days): s for s in symbols}
        for fut in as_completed(futures):
            sym = futures[fut]
            try:
                outcomes = fut.result()
                all_outcomes.extend(outcomes)
                done += 1
                wins   = sum(1 for o, _ in outcomes if "WIN"  in o)
                losses = sum(1 for o, _ in outcomes if "LOSS" in o)
                if outcomes:
                    logger.info(f"[{done:3d}/{len(symbols)}] {sym:15s} → {len(outcomes)} signals  WIN:{wins} LOSS:{losses}")
            except Exception as exc:
                done += 1
                logger.warning(f"[{done:3d}/{len(symbols)}] {sym}: {exc}")

    state.set_running(False)
    state.update_scan_stats(len(symbols))

    wins      = sum(1 for o, _ in all_outcomes if "WIN"  in o)
    losses    = sum(1 for o, _ in all_outcomes if "LOSS" in o)
    open_     = sum(1 for o, _ in all_outcomes if "OPEN" in o)
    total     = wins + losses
    win_rate  = (wins / total * 100) if total > 0 else 0.0

    win_pnls  = [p for o, p in all_outcomes if "WIN"  in o]
    loss_pnls = [p for o, p in all_outcomes if "LOSS" in o]
    total_pnl = sum(p for _, p in all_outcomes if p != 0)
    avg_win   = sum(win_pnls)  / len(win_pnls)  if win_pnls  else 0.0
    avg_loss  = sum(loss_pnls) / len(loss_pnls) if loss_pnls else 0.0
    rr_ratio  = abs(avg_win / avg_loss) if avg_loss != 0 else float("inf")
    pf        = abs(sum(win_pnls) / sum(loss_pnls)) if sum(loss_pnls) != 0 else float("inf")

    logger.info(f"\n{'='*55}")
    logger.info(f"BACKTEST COMPLETE")
    logger.info(f"Symbols    : {len(symbols)}   Days : {days}")
    logger.info(f"Signals    : {len(all_outcomes)}")
    logger.info(f"WIN        : {wins}   LOSS : {losses}   OPEN : {open_}")
    logger.info(f"Win Rate   : {win_rate:.1f}%")
    logger.info(f"Avg Win    : +{avg_win:.2f}%  Avg Loss : {avg_loss:.2f}%")
    logger.info(f"R:R Ratio  : {rr_ratio:.2f}x  (avg_win / avg_loss)")
    logger.info(f"Prof Factor: {pf:.2f}  (>1.5 good, >2.0 excellent)")
    logger.info(f"Total P&L  : {total_pnl:+.2f}%  (sum across all trades)")
    logger.info(f"Dashboard  : http://localhost:5000")
    logger.info(f"{'='*55}\n")

    return win_rate


def main():
    parser = argparse.ArgumentParser(description="NSE Signal Backtester")
    parser.add_argument("--days",    type=int,  default=15,    help="Days of history  (default 15)")
    parser.add_argument("--symbols", type=int,  default=50,    help="Symbols to test  (default 50)")
    parser.add_argument("--port",    type=int,  default=5000,  help="Dashboard port   (default 5000)")
    parser.add_argument("--loop",    action="store_true",      help="Loop continuously")
    args = parser.parse_args()

    from config import Config
    from data.stock_universe import NIFTY500_SEED

    cfg = Config()
    try:
        cfg.validate()
    except EnvironmentError as exc:
        logger.critical(str(exc))
        sys.exit(1)

    symbols = NIFTY500_SEED[: args.symbols]

    # Start Flask dashboard in background thread
    web_thread = threading.Thread(
        target=_start_web, args=(args.port,), daemon=True, name="WebDashboard"
    )
    web_thread.start()
    time.sleep(1.5)  # let Flask start

    try:
        if args.loop:
            logger.info("Loop mode ON — will re-run after each cycle (Ctrl+C to stop)")
            cycle = 1
            while True:
                logger.info(f"\n--- Cycle {cycle} ---")
                run_backtest(symbols, args.days, cfg)
                logger.info("Sleeping 60s before next cycle…")
                time.sleep(60)
                cycle += 1
        else:
            run_backtest(symbols, args.days, cfg)
            logger.info("Dashboard still running — press Ctrl+C to exit")
            web_thread.join()   # keep alive so dashboard stays up
    except KeyboardInterrupt:
        logger.info("Stopped.")


if __name__ == "__main__":
    main()
