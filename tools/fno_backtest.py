"""
fno_backtest.py — Day-by-day replay of the FNO OptionsEngine on historical data.

Fetches 30 days of 5-min CE / PE / Spot candles, replays the engine one candle
at a time per trading session, and reports:
  • Total trades (CE + PE)
  • Win rate, Loss rate
  • Avg P&L per trade (points)
  • Total P&L (points)
  • Best day / Worst day
  • Max consecutive losses (drawdown streak)

Usage:
    python tools/fno_backtest.py                 # 30 days, ATM auto-detected
    python tools/fno_backtest.py --days 20       # shorter window
    python tools/fno_backtest.py --lots 2        # simulate 2 lots
"""
from __future__ import annotations

import argparse
import logging
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Dict, List, Optional

import pandas as pd
import pytz

import _bootstrap  # noqa: F401  (project root on sys.path, cwd = root)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)
logger = logging.getLogger(__name__)
IST = pytz.timezone("Asia/Kolkata")


# ── Trade record ──────────────────────────────────────────────────────────────

@dataclass
class TradeRecord:
    date:        str
    side:        str          # CE | PE
    entry:       float
    exit_price:  float
    exit_type:   str          # T1 | T2 | SL | EOD
    pnl_pts:     float        # exit - entry  (positive = profit)
    entry_time:  str
    exit_time:   str
    reasons:     List[str] = field(default_factory=list)


# ── Day splitter ──────────────────────────────────────────────────────────────

def _split_by_day(df: pd.DataFrame) -> Dict[date, pd.DataFrame]:
    """Return {trading_date: intraday_df} sorted ascending."""
    ist_idx = (df.index.tz_localize("UTC", nonexistent="NaT")
               if df.index.tzinfo is None else df.index).tz_convert(IST)
    days: Dict[date, List] = defaultdict(list)
    for i, ts in enumerate(ist_idx):
        days[ts.date()].append(i)
    result = {}
    for d, idxs in sorted(days.items()):
        result[d] = df.iloc[idxs]
    return result


# ── Single-day replay ─────────────────────────────────────────────────────────

def _replay_day(
    trading_date: date,
    ce_day: pd.DataFrame,
    pe_day: pd.DataFrame,
    spot_day: pd.DataFrame,
    config,
) -> List[TradeRecord]:
    """
    Feed candles one-by-one to a fresh OptionsEngine instance.
    Collect all trade records (entry + exit).
    """
    from fno.options_engine import OptionsEngine

    engine = OptionsEngine(config)
    records: List[TradeRecord] = []

    # Active trade tracking for P&L
    ce_open: Optional[dict] = None
    pe_open: Optional[dict] = None

    n = min(len(ce_day), len(pe_day), len(spot_day))
    if n < 3:
        return []

    ist_idx_ce = (ce_day.index.tz_localize("UTC", nonexistent="NaT")
                  if ce_day.index.tzinfo is None else ce_day.index).tz_convert(IST)

    for i in range(1, n + 1):
        # Slice up to candle i (simulating real-time arrival)
        ce_slice   = ce_day.iloc[:i]
        pe_slice   = pe_day.iloc[:i]
        spot_slice = spot_day.iloc[:i]

        signals = engine.update(ce_slice, pe_slice, spot_slice)

        ts_ist    = ist_idx_ce[i - 1]
        time_str  = ts_ist.strftime("%H:%M")
        ce_close  = float(ce_day["close"].iloc[i - 1])
        pe_close  = float(pe_day["close"].iloc[i - 1])

        for sig in signals:
            st = sig.signal_type

            # ── CE entry ──────────────────────────────────────────────────
            if st == "BUY_CE":
                ce_open = {
                    "entry": sig.ce_entry or ce_close,
                    "entry_time": time_str,
                    "reasons": sig.reasons,
                }

            # ── CE exits ──────────────────────────────────────────────────
            elif st == "CE_T2" and ce_open:
                pnl = (sig.ce_target2 or ce_close) - ce_open["entry"]
                records.append(TradeRecord(
                    date       = str(trading_date),
                    side       = "CE",
                    entry      = ce_open["entry"],
                    exit_price = sig.ce_target2 or ce_close,
                    exit_type  = "T2",
                    pnl_pts    = round(pnl, 2),
                    entry_time = ce_open["entry_time"],
                    exit_time  = time_str,
                    reasons    = ce_open["reasons"],
                ))
                ce_open = None

            elif st == "CE_T1" and ce_open:
                # T1 is notification only; trade stays open — just update tracking
                ce_open["t1_time"] = time_str
                ce_open["t1_price"] = sig.ce_target1 if hasattr(sig, "ce_target1") else ce_close

            elif st == "CE_SL" and ce_open:
                pnl = ce_close - ce_open["entry"]   # usually negative
                records.append(TradeRecord(
                    date       = str(trading_date),
                    side       = "CE",
                    entry      = ce_open["entry"],
                    exit_price = ce_close,
                    exit_type  = "SL",
                    pnl_pts    = round(pnl, 2),
                    entry_time = ce_open["entry_time"],
                    exit_time  = time_str,
                    reasons    = ce_open["reasons"],
                ))
                ce_open = None

            # ── PE entry ──────────────────────────────────────────────────
            elif st == "BUY_PE":
                pe_open = {
                    "entry": sig.pe_entry or pe_close,
                    "entry_time": time_str,
                    "reasons": sig.reasons,
                }

            # ── PE exits ──────────────────────────────────────────────────
            elif st == "PE_T2" and pe_open:
                pnl = (sig.pe_target2 or pe_close) - pe_open["entry"]
                records.append(TradeRecord(
                    date       = str(trading_date),
                    side       = "PE",
                    entry      = pe_open["entry"],
                    exit_price = sig.pe_target2 or pe_close,
                    exit_type  = "T2",
                    pnl_pts    = round(pnl, 2),
                    entry_time = pe_open["entry_time"],
                    exit_time  = time_str,
                    reasons    = pe_open["reasons"],
                ))
                pe_open = None

            elif st == "PE_T1" and pe_open:
                pe_open["t1_time"] = time_str

            elif st == "PE_SL" and pe_open:
                pnl = pe_close - pe_open["entry"]
                records.append(TradeRecord(
                    date       = str(trading_date),
                    side       = "PE",
                    entry      = pe_open["entry"],
                    exit_price = pe_close,
                    exit_type  = "SL",
                    pnl_pts    = round(pnl, 2),
                    entry_time = pe_open["entry_time"],
                    exit_time  = time_str,
                    reasons    = pe_open["reasons"],
                ))
                pe_open = None

    # EOD: close any still-open trades at last bar price
    last_ce = float(ce_day["close"].iloc[-1])
    last_pe = float(pe_day["close"].iloc[-1])
    last_ts = ist_idx_ce[-1].strftime("%H:%M") if len(ist_idx_ce) else "15:25"

    if ce_open:
        pnl = last_ce - ce_open["entry"]
        records.append(TradeRecord(
            date       = str(trading_date),
            side       = "CE",
            entry      = ce_open["entry"],
            exit_price = last_ce,
            exit_type  = "EOD",
            pnl_pts    = round(pnl, 2),
            entry_time = ce_open["entry_time"],
            exit_time  = last_ts,
            reasons    = ce_open.get("reasons", []),
        ))
    if pe_open:
        pnl = last_pe - pe_open["entry"]
        records.append(TradeRecord(
            date       = str(trading_date),
            side       = "PE",
            entry      = pe_open["entry"],
            exit_price = last_pe,
            exit_type  = "EOD",
            pnl_pts    = round(pnl, 2),
            entry_time = pe_open["entry_time"],
            exit_time  = last_ts,
            reasons    = pe_open.get("reasons", []),
        ))

    return records


# ── Stats printer ─────────────────────────────────────────────────────────────

def _print_report(records: List[TradeRecord], days_tested: int, lots: int):
    LOTS_SIZE = 75  # NIFTY lot size

    if not records:
        logger.info("No trades generated — try more days or wider symbol range.")
        return

    wins   = [r for r in records if r.pnl_pts > 0]
    losses = [r for r in records if r.pnl_pts <= 0]
    total  = len(records)
    wr     = len(wins) / total * 100

    total_pnl   = sum(r.pnl_pts for r in records)
    avg_win     = sum(r.pnl_pts for r in wins)   / len(wins)   if wins   else 0
    avg_loss    = sum(r.pnl_pts for r in losses) / len(losses) if losses else 0
    profit_factor = abs(avg_win * len(wins)) / max(abs(avg_loss * len(losses)), 1)

    # Per-day P&L
    daily: Dict[str, float] = defaultdict(float)
    for r in records:
        daily[r.date] += r.pnl_pts
    best_day  = max(daily, key=daily.get)
    worst_day = min(daily, key=daily.get)

    # Max consecutive losses
    streak = max_streak = 0
    for r in records:
        if r.pnl_pts <= 0:
            streak += 1
            max_streak = max(max_streak, streak)
        else:
            streak = 0

    # Exit type breakdown
    t2_count   = sum(1 for r in records if r.exit_type == "T2")
    sl_count   = sum(1 for r in records if r.exit_type == "SL")
    eod_count  = sum(1 for r in records if r.exit_type == "EOD")

    bar = "=" * 60

    print(f"\n{bar}")
    print(f"  FNO OPTIONS BACKTEST RESULTS")
    print(f"{bar}")
    print(f"  Days tested    : {days_tested}")
    print(f"  Total trades   : {total}  (CE: {sum(1 for r in records if r.side=='CE')}  PE: {sum(1 for r in records if r.side=='PE')})")
    print(f"{bar}")
    print(f"  Win  Rate      : {wr:.1f}%  ({len(wins)} wins)")
    print(f"  Loss Rate      : {100-wr:.1f}%  ({len(losses)} losses)")
    print(f"  Profit Factor  : {profit_factor:.2f}  (>1.5 = good, >2.0 = excellent)")
    print(f"{bar}")
    print(f"  Total P&L      : {total_pnl:+.0f} pts  ({total_pnl * lots * LOTS_SIZE:+,.0f} ₹ @{lots}L)")
    print(f"  Avg win        : +{avg_win:.1f} pts/trade")
    print(f"  Avg loss       :  {avg_loss:.1f} pts/trade")
    print(f"  R:R ratio      : {abs(avg_win/avg_loss):.2f}x" if avg_loss != 0 else "  R:R ratio      : ∞")
    print(f"{bar}")
    print(f"  Exit breakdown : T2={t2_count}  SL={sl_count}  EOD={eod_count}")
    print(f"  Max cons. loss : {max_streak} trades in a row")
    print(f"  Best  day      : {best_day}  ({daily[best_day]:+.0f} pts)")
    print(f"  Worst day      : {worst_day}  ({daily[worst_day]:+.0f} pts)")
    print(f"{bar}\n")

    print("  TRADE LOG (all trades):")
    print(f"  {'Date':12} {'Side':4} {'Entry':>6} {'Exit':>6} {'Type':4} {'P&L':>7}  Reasons")
    print(f"  {'-'*75}")
    for r in records:
        icon = "✅" if r.pnl_pts > 0 else "❌"
        reasons_short = "; ".join(r.reasons[:2]) if r.reasons else ""
        print(
            f"  {r.date:12} {r.side:4} {r.entry:>6.0f} {r.exit_price:>6.0f} "
            f"{r.exit_type:4} {r.pnl_pts:>+7.1f} {icon}  {reasons_short}"
        )

    print(f"\n{bar}\n")


# ── Main ──────────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(description="FNO Options Backtester")
    parser.add_argument("--days",  type=int, default=30, help="History days (default 30)")
    parser.add_argument("--lots",  type=int, default=1,  help="Lots to simulate (default 1)")
    args = parser.parse_args()

    from dotenv import load_dotenv; load_dotenv()

    from config import Config
    from data.fyers_client import FyersClient
    from fno.fno_scanner import FNOScanner

    cfg    = Config()
    client = FyersClient(cfg.FYERS_CLIENT_ID, cfg.FYERS_ACCESS_TOKEN)
    scanner = FNOScanner(cfg)

    # Auto-detect current ATM symbols
    ce_sym, pe_sym = scanner.detect_atm_symbols()
    spot_sym = getattr(cfg, "FNO_SPOT_SYMBOL", "NSE:NIFTY50-INDEX")

    logger.info(f"Symbols → CE: {ce_sym}  PE: {pe_sym}  Spot: {spot_sym}")
    logger.info(f"Fetching {args.days} days of 5-min data…")

    ce_df   = client.get_ohlcv(ce_sym,   "5minute", days=args.days)
    pe_df   = client.get_ohlcv(pe_sym,   "5minute", days=args.days)
    spot_df = client.get_ohlcv(spot_sym, "5minute", days=args.days)

    if ce_df is None or pe_df is None or spot_df is None:
        logger.error("Failed to fetch data. Check symbols and access token.")
        sys.exit(1)

    logger.info(f"Data fetched → CE:{len(ce_df)} PE:{len(pe_df)} Spot:{len(spot_df)} candles")

    # Split into trading days
    ce_days   = _split_by_day(ce_df)
    pe_days   = _split_by_day(pe_df)
    spot_days = _split_by_day(spot_df)

    common_dates = sorted(set(ce_days) & set(pe_days) & set(spot_days))
    logger.info(f"Trading days in common: {len(common_dates)}")

    all_records: List[TradeRecord] = []

    for d in common_dates:
        day_records = _replay_day(d, ce_days[d], pe_days[d], spot_days[d], cfg)
        if day_records:
            day_pnl = sum(r.pnl_pts for r in day_records)
            logger.info(
                f"  {d}  trades={len(day_records)}  "
                f"P&L={day_pnl:+.0f} pts  "
                f"[{', '.join(f'{r.side}:{r.exit_type}({r.pnl_pts:+.0f})' for r in day_records)}]"
            )
        all_records.extend(day_records)

    _print_report(all_records, len(common_dates), args.lots)


if __name__ == "__main__":
    main()
