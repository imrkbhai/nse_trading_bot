"""Backtest PDH breakout (long), PDL breakout (short) and VWAP-EMA rejection on Fyers 5-minute data.

    python tools/intraday_backtest.py --days 365            # NIFTY 50 stocks, last year
    python tools/intraday_backtest.py --symbols TCS,INFY --days 120

Research only; places no orders. Candles are cached under data/intraday_cache/ (git-ignored), so a
re-run only asks Fyers for missing days. One Fyers history request covers at most ~95 days.

Rules, all intraday with a 0.05 % round-trip cost (PdhParams.cost_pct):
- PDH long  : tools/pdh_breakout.py, archived from the bot (5-min close above the previous day's high,
              above the 20 SMA of 15m and 1h, buy-stop above the candle, stop = day's low, half at 1R,
              rest trailed on a close below VWAP, flat 15:00, one trade per stock per day).
- PDL short : the same engine run on negated prices, i.e. the exact mirror: close below the previous
              day's low, below both 20 SMAs, sell-stop under the candle, stop = day's high, half at 1R,
              rest exits on a close above VWAP.
- VWAP-EMA  : tools/vwap_ema_rejection.py signals (both sides). Entry at the next bar's open, the signal's
              stop (0.1 ATR beyond the wick), target 2R from the actual entry; stop wins when a bar
              touches both; no entries after 14:30; flat at 15:15; one position per stock at a time.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import date, datetime, time as dtime, timedelta
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from strategies.pine_port import to_ist_naive  # noqa: E402
from tools import pdh_breakout  # noqa: E402
from tools.vwap_ema_rejection import signals as vwap_ema_signals  # noqa: E402

CACHE = ROOT / "data" / "intraday_cache"
OUT = ROOT / "reports" / "intraday_backtest.json"
CHUNK_DAYS = 95
COST_PCT = 0.05
LAST_ENTRY, FLAT_VWAP = dtime(14, 30), dtime(15, 15)


def log(msg: str) -> None:
    print(f"[{datetime.now():%H:%M:%S}] {msg}", flush=True)


# ── Data ─────────────────────────────────────────────────────────────────────

def fetch_5min(fyers, symbol: str, start: date, end: date) -> pd.DataFrame:
    """Completed 5-min candles (naive IST) for [start, end], cached; only missing days are requested."""
    CACHE.mkdir(parents=True, exist_ok=True)
    path = CACHE / f"{symbol.replace('&', '_')}_5m.pkl"
    cached = pd.read_pickle(path) if path.exists() else pd.DataFrame()
    have_from = cached.index.min().date() if not cached.empty else None
    have_to = cached.index.max().date() if not cached.empty else None
    ranges = []
    if have_from is None:
        ranges.append((start, end))
    else:
        if start < have_from:
            ranges.append((start, have_from - timedelta(days=1)))
        if end > have_to:
            ranges.append((have_to + timedelta(days=1), end))
    frames = [cached] if not cached.empty else []
    for lo, hi in ranges:
        cur = lo
        while cur <= hi:
            stop = min(hi, cur + timedelta(days=CHUNK_DAYS - 1))
            payload = {"symbol": f"NSE:{symbol}-EQ", "resolution": "5", "date_format": "1",
                       "range_from": cur.isoformat(), "range_to": stop.isoformat(), "cont_flag": "1"}
            # Fyers' Standard plan allows 5 requests/second for the whole account (the running bot
            # counts too): pace at under 2/s and back off when Fyers says the limit was hit.
            for attempt in range(6):
                time.sleep(0.6)
                resp = fyers.history(data=payload)
                if "limit" not in str(resp.get("message", "")).lower():
                    break
                time.sleep(2 * (attempt + 1))
            if resp.get("s") == "ok" and resp.get("candles"):
                df = pd.DataFrame(resp["candles"], columns=["ts", "open", "high", "low", "close", "volume"])
                df.index = pd.to_datetime(df.pop("ts"), unit="s")
                frames.append(to_ist_naive(df.astype(float)))
            elif resp.get("s") != "ok" and resp.get("message"):
                raise RuntimeError(f"Fyers history {symbol} {cur}..{stop}: {resp.get('message')}")
            cur = stop + timedelta(days=1)
    if not frames:
        return pd.DataFrame()
    out = pd.concat(frames)
    out = out[~out.index.duplicated(keep="last")].sort_index()
    out.to_pickle(path)
    return out[(out.index.date >= start) & (out.index.date <= end)]


# ── Strategies ───────────────────────────────────────────────────────────────

def _negate(df: pd.DataFrame) -> pd.DataFrame:
    return pd.DataFrame({"open": -df["open"], "high": -df["low"], "low": -df["high"],
                         "close": -df["close"], "volume": df["volume"]}, index=df.index)


def pdh_trades(df: pd.DataFrame, symbol: str, short: bool) -> list[dict]:
    params = pdh_breakout.PdhParams(cost_pct=COST_PCT)
    _, trades, _ = pdh_breakout.scan(_negate(df) if short else df, params)
    sign = -1 if short else 1
    out = []
    for t in trades:
        if not t.exits or t.risk <= 0:
            continue
        exit_time = t.exits[-1][0]
        out.append({
            "strategy": "PDL breakout (short)" if short else "PDH breakout (long)", "side": "SELL" if short else "BUY",
            "symbol": symbol, "entry_time": t.entry_time.isoformat(), "exit_time": exit_time.isoformat(),
            "entry": round(sign * t.entry, 2), "stop": round(sign * t.setup.stop, 2),
            "r": t.pnl / t.risk, "outcome": t.outcome,
            "minutes": (exit_time - t.entry_time).total_seconds() / 60,
        })
    return out


def vwap_ema_trades(df: pd.DataFrame, symbol: str, rr: float = 2.0) -> list[dict]:
    signals = vwap_ema_signals(df, rr=rr)
    times = df.index
    o, h, low = df["open"].to_numpy(), df["high"].to_numpy(), df["low"].to_numpy()
    out, busy_until = [], pd.Timestamp.min
    for s in signals:
        i = times.searchsorted(pd.Timestamp(s.time)) + 1
        if i >= len(times) or times[i].date() != s.time.date() or times[i] <= busy_until:
            continue
        if times[i].time() > LAST_ENTRY:
            continue
        entry, long = o[i], s.side == "BUY"
        risk = (entry - s.stop) if long else (s.stop - entry)
        if risk <= 0:
            continue
        target = entry + rr * risk if long else entry - rr * risk
        day_end = times.searchsorted(pd.Timestamp(datetime.combine(times[i].date(), dtime(23, 59))))
        exit_i, exit_px, reason = None, None, None
        for j in range(i, day_end):
            if times[j].time() >= FLAT_VWAP:
                exit_i, exit_px, reason = j, o[j], "15:15"
                break
            if long:
                if low[j] <= s.stop:
                    exit_i, exit_px, reason = j, min(o[j], s.stop) if j > i else s.stop, "SL"
                    break
                if h[j] >= target:
                    exit_i, exit_px, reason = j, max(o[j], target) if j > i else target, "T2R"
                    break
            else:
                if h[j] >= s.stop:
                    exit_i, exit_px, reason = j, max(o[j], s.stop) if j > i else s.stop, "SL"
                    break
                if low[j] <= target:
                    exit_i, exit_px, reason = j, min(o[j], target) if j > i else target, "T2R"
                    break
        if exit_i is None:   # data ended before 15:15
            exit_i = day_end - 1
            exit_px, reason = df["close"].iloc[exit_i], "close"
        move = (exit_px - entry) if long else (entry - exit_px)
        r = (move - entry * COST_PCT / 100) / risk
        busy_until = times[exit_i]
        out.append({"strategy": "VWAP-EMA rejection", "side": s.side, "symbol": symbol,
                    "entry_time": times[i].isoformat(), "exit_time": times[exit_i].isoformat(),
                    "entry": round(float(entry), 2), "stop": round(float(s.stop), 2), "r": float(r),
                    "outcome": reason, "minutes": (times[exit_i] - times[i]).total_seconds() / 60})
    return out


# ── Report ───────────────────────────────────────────────────────────────────

def summarize(trades: pd.DataFrame) -> dict:
    if trades.empty:
        return {"trades": 0}
    r = trades["r"]
    wins, losses = r[r > 0].sum(), -r[r < 0].sum()
    curve = r.cumsum()
    return {
        "trades": int(len(r)), "win_rate": round(float((r > 0).mean() * 100), 1),
        "avg_r": round(float(r.mean()), 3), "total_r": round(float(r.sum()), 1),
        "profit_factor": round(float(wins / losses), 2) if losses else None,
        "max_drawdown_r": round(float((curve.cummax() - curve).max()), 1),
        "avg_minutes": round(float(trades["minutes"].mean()), 0),
        "outcomes": {k: int(v) for k, v in trades["outcome"].value_counts().items()},
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--days", type=int, default=365)
    ap.add_argument("--symbols", default="", help="comma list; default NIFTY 50")
    args = ap.parse_args()

    from config import Config
    from data.fyers_client import FyersClient
    from market.india_market import NIFTY50_FALLBACK

    cfg = Config()
    fyers = FyersClient(cfg.FYERS_CLIENT_ID, cfg.FYERS_ACCESS_TOKEN).fyers
    symbols = [s.strip().upper() for s in args.symbols.split(",") if s.strip()] or list(NIFTY50_FALLBACK)
    end = date.today() - timedelta(days=1)          # completed sessions only
    # Fyers serves roughly the last year of intraday history; older ranges return "Invalid input".
    earliest = date.today() - timedelta(days=360)
    start = max(end - timedelta(days=args.days), earliest)
    if start > end - timedelta(days=args.days):
        log(f"Fyers keeps about a year of 5-minute history; starting at {start}")

    rows, skipped = [], []
    for n, sym in enumerate(symbols, 1):
        try:
            df = fetch_5min(fyers, sym, start, end)
        except Exception as exc:
            skipped.append(f"{sym}: {exc}")
            log(f"{n}/{len(symbols)} {sym}: skipped ({exc})")
            continue
        if df.empty or len(set(df.index.date)) < 30:
            skipped.append(f"{sym}: not enough data")
            continue
        df = df[(df.index.time >= dtime(9, 15)) & (df.index.time < dtime(15, 30))]
        got = pdh_trades(df, sym, short=False) + pdh_trades(df, sym, short=True) + vwap_ema_trades(df, sym)
        rows.extend(got)
        log(f"{n}/{len(symbols)} {sym}: {len(df)} bars, {len(set(df.index.date))} days, {len(got)} trades")

    trades = pd.DataFrame(rows)
    if trades.empty:
        log("no trades")
        return 1
    trades["entry_time"] = pd.to_datetime(trades["entry_time"])
    mid = trades["entry_time"].min() + (trades["entry_time"].max() - trades["entry_time"].min()) / 2
    report = {"generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
              "period": [str(start), str(end)], "symbols": len(symbols) - len(skipped), "skipped": skipped,
              "cost_pct_round_trip": COST_PCT, "source": "Fyers 5-minute candles", "strategies": {}}
    for name, g in trades.groupby("strategy"):
        entry = {"all": summarize(g), "first_half": summarize(g[g["entry_time"] < mid]),
                 "second_half": summarize(g[g["entry_time"] >= mid])}
        if name.startswith("VWAP"):
            entry["by_side"] = {side: summarize(x) for side, x in g.groupby("side")}
        entry["by_symbol_top"] = (g.groupby("symbol")["r"].sum().sort_values(ascending=False).round(1)
                                  .head(5).to_dict())
        entry["by_symbol_bottom"] = (g.groupby("symbol")["r"].sum().sort_values().round(1).head(5).to_dict())
        report["strategies"][name] = entry
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(report, indent=1, default=str), encoding="utf-8")
    trades.to_csv(OUT.with_suffix(".trades.csv"), index=False)

    print(f"\nPeriod {start} .. {end}, {report['symbols']} stocks, cost {COST_PCT}% round trip")
    print(f"{'Strategy':<24}{'Trades':>7}{'Win%':>7}{'AvgR':>8}{'TotR':>8}{'PF':>6}{'MaxDD R':>9}{'1st half':>10}{'2nd half':>10}")
    for name, s in report["strategies"].items():
        a, f1, f2 = s["all"], s["first_half"], s["second_half"]
        print(f"{name:<24}{a['trades']:>7}{a['win_rate']:>7}{a['avg_r']:>8}{a['total_r']:>8}{str(a['profit_factor']):>6}"
              f"{a['max_drawdown_r']:>9}{f1.get('avg_r', '-'):>10}{f2.get('avg_r', '-'):>10}")
        if "by_side" in s:
            for side, x in s["by_side"].items():
                print(f"{'  ' + side:<24}{x['trades']:>7}{x['win_rate']:>7}{x['avg_r']:>8}{x['total_r']:>8}{str(x['profit_factor']):>6}")
    print(f"\nWrote {OUT} and {OUT.with_suffix('.trades.csv')}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
