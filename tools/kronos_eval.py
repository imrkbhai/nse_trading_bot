"""Walk-forward check of Kronos on NIFTY 5-minute candles (TradingView data).

At fixed times each session it forecasts the next hour from the bars before that time only, then
compares with what happened. Baselines: momentum (last hour's direction) and always-long.

    python tools/kronos_eval.py [--days 15] [--samples 10] [--pred-len 12]
"""
from __future__ import annotations

import argparse
import os
import time
from datetime import datetime, time as dtime, timedelta

import numpy as np

os.environ.setdefault("KRONOS_THREADS", str(os.cpu_count() or 4))

import _bootstrap  # noqa: E402,F401  (project root on sys.path, cwd = root)
from data.tv_history import _history  # noqa: E402
from forecast.kronos_forecaster import LOOKBACK, UP_ODDS, sample_paths  # noqa: E402

EVAL_TIMES = [dtime(9, 45), dtime(10, 45), dtime(11, 45), dtime(12, 45), dtime(13, 45)]
BATCH_WINDOWS = 4


def _stats(name: str, calls: np.ndarray, moves: np.ndarray) -> None:
    """calls: +1 long, -1 short, 0 skip. moves: actual index points over the horizon."""
    taken = calls != 0
    pnl = calls[taken] * moves[taken]
    if not taken.any():
        print(f"{name:<26} no trades")
        return
    wins = pnl > 0
    gross_win, gross_loss = pnl[wins].sum(), -pnl[~wins].sum()
    pf = gross_win / gross_loss if gross_loss > 0 else float("inf")
    print(f"{name:<26} trades {taken.sum():>4}  hit {wins.mean() * 100:5.1f}%  "
          f"total {pnl.sum():+8.1f} pts  avg {pnl.mean():+6.2f}  PF {pf:4.2f}")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=15)
    ap.add_argument("--samples", type=int, default=10)
    ap.add_argument("--pred-len", type=int, default=12)
    args = ap.parse_args()

    df = None
    for _ in range(3):   # the TradingView websocket sometimes drops on the first try
        df = _history("NIFTY", "NSE", "5")
        if df is not None:
            break
    if df is None:
        raise SystemExit("No TradingView data")
    df = df[["open", "high", "low", "close", "volume"]].astype(float)
    closes = df["close"].to_numpy()
    index = df.index

    days = sorted({d for d in index.date if d < datetime.now().date()})[-args.days:]
    points = []
    for d in days:
        for t in EVAL_TIMES:
            cut = datetime.combine(d, t) - timedelta(minutes=5)   # last bar that has closed by time t
            pos = index.searchsorted(cut, side="right") - 1
            end = pos + args.pred_len
            if pos < LOOKBACK or end >= len(df) or index[pos].date() != d or index[end].date() != d:
                continue
            points.append(pos)
    print(f"{len(points)} forecasts over {len(days)} sessions ({days[0]} to {days[-1]}), "
          f"{args.samples} paths each, horizon {args.pred_len} bars")

    p_up, exp_move, actual, momentum = [], [], [], []
    started = time.monotonic()
    for i in range(0, len(points), BATCH_WINDOWS):
        chunk = points[i:i + BATCH_WINDOWS]
        windows = [df.iloc[p - LOOKBACK + 1:p + 1] for p in chunk]
        paths = sample_paths(windows, args.pred_len, args.samples, 5)
        for p, w in zip(chunk, paths):
            last = closes[p]
            final = w[:, -1, 3]
            p_up.append(float(np.mean(final > last)))
            exp_move.append(float(np.mean(final) - last))
            actual.append(closes[p + args.pred_len] - last)
            momentum.append(last - closes[p - args.pred_len])
        done = i + len(chunk)
        eta = (time.monotonic() - started) / done * (len(points) - done)
        print(f"  {done}/{len(points)} done, about {eta / 60:.0f} min left", flush=True)

    p_up, exp_move, actual, momentum = map(np.array, (p_up, exp_move, actual, momentum))
    print("\nNext-hour direction, NIFTY index points (no costs):")
    _stats("Kronos p_up > 0.5", np.where(p_up > 0.5, 1, np.where(p_up < 0.5, -1, 0)), actual)
    _stats(f"Kronos confident ({UP_ODDS:.2f})", np.where(p_up >= UP_ODDS, 1, np.where(p_up <= 1 - UP_ODDS, -1, 0)), actual)
    _stats("Momentum (last hour)", np.sign(momentum).astype(int), actual)
    _stats("Always long", np.ones(len(actual), dtype=int), actual)

    corr = float(np.corrcoef(exp_move, actual)[0, 1]) if len(actual) > 2 else float("nan")
    mae_k = float(np.mean(np.abs(exp_move - actual)))
    mae_naive = float(np.mean(np.abs(actual)))
    print(f"\nCorrelation of forecast move with actual move: {corr:+.3f}")
    print(f"Mean abs error of forecast close: Kronos {mae_k:.1f} pts vs 'no change' {mae_naive:.1f} pts")
    print(f"Average forecast move {np.mean(np.abs(exp_move)):.1f} pts, average actual move {np.mean(np.abs(actual)):.1f} pts")


if __name__ == "__main__":
    main()
