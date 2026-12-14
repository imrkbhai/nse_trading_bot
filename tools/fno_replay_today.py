"""
Replay NIFTY FNO signals for one or more days from real 5-minute market data.

Re-fetches the day's candles for the contracts the live scanner would have
traded and replays them through the SAME OptionsEngine, bar by bar.

Usage:
    python tools/fno_replay_today.py                          # today
    python tools/fno_replay_today.py --date 2026-11-03 --date 2026-11-04
"""
from __future__ import annotations

import argparse
import sys
from datetime import date, datetime

# Force UTF-8 console output (Windows cp1252 can't encode ≥ / → / — chars)
try:
    sys.stdout.reconfigure(encoding="utf-8")
except AttributeError:
    pass

import pytz

import _bootstrap  # noqa: F401  (project root on sys.path, cwd = root)
from config import Config
from data.fyers_client import FyersClient
from fno.fno_scanner import FNOScanner
from fno.replay import ReplayError, replay_day

IST = pytz.timezone("Asia/Kolkata")


def print_day(result: dict) -> None:
    print("\n" + "=" * 100)
    kind = "EXPIRY DAY → next expiry" if result["expiry_day"] else "ATM"
    print(f"REPLAY {result['date']}  {kind} {result['expiry']}  ATM={result['atm']}  "
          f"CE={result['ce_symbol']}  PE={result['pe_symbol']}  bars={result['bars']}")
    print("=" * 100)
    if not result["signals"]:
        print("  No signals.")
        return
    for s in result["signals"]:
        is_ce = "CE" in s["signal_type"]
        entry = s["ce_entry"] if is_ce else s["pe_entry"]
        t1 = s["ce_target1"] if is_ce else s["pe_target1"]
        t2 = s["ce_target2"] if is_ce else s["pe_target2"]
        print(f"  {s['time']}  {s['signal_type']:<11} CE {s['ce_price']:>8.2f}  PE {s['pe_price']:>8.2f}  "
              f"Spot {s['spot_price']:>9.2f}  POC {s['poc']:>7.2f}  "
              f"entry {entry:>7.2f}  T1 {t1:>7.2f}  T2 {t2:>7.2f}  SL {s['sl_price']:>7.2f}"
              + (f"  exit {s['exit_price']:.2f}" if s["exit_price"] else "")
              + (f"  P&L {s['pnl_pts']:+.2f}" if s["pnl_pts"] or s["exit_price"] else ""))
        for r in s["reasons"]:
            print(f"      - {r}")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", action="append", type=date.fromisoformat,
                    help="Session date YYYY-MM-DD (repeatable). Default: today.")
    args = ap.parse_args()

    cfg = Config()
    client = FyersClient(cfg.FYERS_CLIENT_ID, cfg.FYERS_ACCESS_TOKEN)
    for day in args.date or [datetime.now(IST).date()]:
        try:
            print_day(replay_day(client.fyers, cfg, day, FNOScanner._to_state_dict))
        except ReplayError as exc:
            print(f"\n{day}: {exc}")
    print()


if __name__ == "__main__":
    main()
