"""Qlib daily ranking prototype for NSE stocks (research only; never places orders).

Runs inside the separate Qlib environment so Qlib's dependencies never touch the bot:

    .venv-qlib\\Scripts\\python.exe research\\qlib_rank.py

1. Universe: the most liquid NSE stocks in the local EOD2 dataset (data/eod2_data/daily), by median
   traded value over the last year. It is today's list, so the backtest has survivorship bias.
2. Converts their daily candles to Qlib's binary format under data/qlib_nse/.
3. Qlib's standard recipe: Alpha158 factors + LightGBM, predicting the return from the next close to
   the close after it (Qlib's default label). The test years are never seen in training.
4. Evaluation on the test years: daily IC / RankIC, and a daily-rebalanced equal-weight top-K
   portfolio after a per-side cost, against the equal-weight universe.
5. Retrains on the most recent data and ranks the latest session.
6. Writes db/qlib_rank.json, which the dashboard reads.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
EOD_DIR = ROOT / "data" / "eod2_data" / "daily"
QLIB_DIR = ROOT / "data" / "qlib_nse"
OUT = ROOT / "db" / "qlib_rank.json"
FIELDS = ("open", "high", "low", "close", "volume", "vwap", "factor", "change")
TRADING_DAYS = 245


def log(msg: str) -> None:
    print(f"[{datetime.now():%H:%M:%S}] {msg}", flush=True)


def qlib_code(symbol: str) -> str:
    """Qlib instrument codes become folder names; keep them alphanumeric."""
    return re.sub(r"[^A-Z0-9]", "_", symbol.upper())


def load_universe(top: int, start: str, min_rows: int) -> dict[str, pd.DataFrame]:
    stats = []
    for path in EOD_DIR.glob("*.csv"):
        try:
            df = pd.read_csv(path, usecols=["Date", "Open", "High", "Low", "Close", "Volume", "Series"])
        except (ValueError, OSError):
            continue
        df = df[(df["Series"] == "EQ") & (df["Date"] >= start)]
        if len(df) < min_rows:
            continue
        tail = df.tail(250)
        stats.append((float((tail["Close"] * tail["Volume"]).median()), path.stem.upper(), df))
    stats.sort(key=lambda s: s[0], reverse=True)
    picked = {sym: df for _, sym, df in stats[:top]}
    log(f"universe: {len(picked)} of {len(stats)} eligible stocks (median traded value, last 250 sessions)")
    return picked


def dump_qlib(frames: dict[str, pd.DataFrame]) -> tuple[list[str], dict[str, str]]:
    """Write calendars/, instruments/ and features/ in Qlib's binary layout."""
    calendar = sorted(set().union(*(set(df["Date"]) for df in frames.values())))
    index = {d: i for i, d in enumerate(calendar)}
    (QLIB_DIR / "calendars").mkdir(parents=True, exist_ok=True)
    (QLIB_DIR / "instruments").mkdir(parents=True, exist_ok=True)
    (QLIB_DIR / "calendars" / "day.txt").write_text("\n".join(calendar) + "\n", encoding="utf-8")
    lines, codes = [], {}
    for sym, df in frames.items():
        code = qlib_code(sym)
        codes[code] = sym
        df = df.sort_values("Date").drop_duplicates("Date")
        first, last = index[df["Date"].iloc[0]], index[df["Date"].iloc[-1]]
        full = df.set_index("Date").reindex(calendar[first:last + 1])
        close = full["Close"].astype("float64")
        values = {
            "open": full["Open"], "high": full["High"], "low": full["Low"], "close": close,
            "volume": full["Volume"],
            # EOD2 has no VWAP; Alpha158's VWAP0 feature uses the typical price instead.
            "vwap": (full["High"] + full["Low"] + close) / 3,
            "factor": pd.Series(1.0, index=full.index),
            "change": close.pct_change(fill_method=None),
        }
        target = QLIB_DIR / "features" / code.lower()
        target.mkdir(parents=True, exist_ok=True)
        for field in FIELDS:
            arr = np.hstack([[first], values[field].to_numpy(dtype="float64")]).astype("<f4")
            arr.tofile(target / f"{field}.day.bin")
        lines.append(f"{code}\t{calendar[first]}\t{calendar[last]}")
    (QLIB_DIR / "instruments" / "all.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
    log(f"qlib data: {len(lines)} instruments, {len(calendar)} sessions {calendar[0]} .. {calendar[-1]}")
    return calendar, codes


def make_dataset(start, end, train, valid, test):
    from qlib.contrib.data.handler import Alpha158
    from qlib.data.dataset import DatasetH

    handler = Alpha158(instruments="all", start_time=start, end_time=end,
                       fit_start_time=train[0], fit_end_time=train[1])
    return DatasetH(handler=handler, segments={"train": train, "valid": valid, "test": test})


def make_model():
    from qlib.contrib.model.gbdt import LGBModel

    # Qlib's published Alpha158 + LightGBM benchmark parameters.
    return LGBModel(loss="mse", colsample_bytree=0.8879, learning_rate=0.2, subsample=0.8789,
                    lambda_l1=205.6999, lambda_l2=580.9768, max_depth=8, num_leaves=210,
                    num_threads=max(1, (os.cpu_count() or 2) - 1), verbose=-1)


def _stats(r: pd.Series) -> dict:
    curve = (1 + r).cumprod()
    years = len(r) / TRADING_DAYS
    return {
        "total_return": round(float(curve.iloc[-1] - 1), 4),
        "annual_return": round(float(curve.iloc[-1] ** (1 / years) - 1), 4) if years > 0 else None,
        "sharpe": round(float(r.mean() / r.std() * np.sqrt(TRADING_DAYS)), 2) if r.std() else None,
        "max_drawdown": round(float((curve / curve.cummax() - 1).min()), 4),
        "hit_rate": round(float((r > 0).mean()), 4),
    }


def simulate(by_day, top_k: int, n_drop: Optional[int], cost: float) -> tuple[pd.Series, pd.Series, float]:
    """Equal-weight portfolio of top_k names. n_drop=None re-picks the top_k every day; otherwise Qlib's
    TopkDropout: each day sell at most n_drop held names that fell out of the top_k, buy the best others."""
    gross, net, turnovers, held = {}, {}, [], []
    for day, g in by_day:
        order = list(g.sort_values("score", ascending=False).index.get_level_values("instrument"))
        pos = {inst: i for i, inst in enumerate(order)}
        if not held or n_drop is None:
            new = order[:top_k]
            turnover = 1.0 if not held else len(set(new) - set(held)) / top_k
        else:
            outside = sorted((x for x in held if pos.get(x, 10**9) >= top_k), key=lambda x: -pos.get(x, 10**9))
            sell = set(outside[:n_drop]) | {x for x in held if x not in pos}
            keep = [x for x in held if x not in sell]
            new = keep + [x for x in order if x not in keep][: top_k - len(keep)]
            turnover = len(set(new) - set(held)) / top_k
        held = new
        rets = g.droplevel("datetime")["ret"].reindex(held).dropna()
        gross[day] = float(rets.mean()) if len(rets) else 0.0
        net[day] = gross[day] - 2 * cost * turnover
        turnovers.append(turnover)
    return pd.Series(gross).sort_index(), pd.Series(net).sort_index(), float(np.mean(turnovers))


def evaluate(pred: pd.Series, label: pd.Series, top_k: int, cost: float, n_drop: int) -> dict:
    df = pd.DataFrame({"score": pred, "ret": label}).dropna()
    by_day = df.groupby(level="datetime")
    ic = by_day.apply(lambda g: g["score"].corr(g["ret"]))
    rank_ic = by_day.apply(lambda g: g["score"].corr(g["ret"], method="spearman"))
    bench_s = by_day["ret"].mean().sort_index()

    strategies = {}
    for name, drop in (("topk_dropout", n_drop), ("daily_topk", None)):
        gross, net, turnover = simulate(by_day, top_k, drop, cost)
        strategies[name] = {"n_drop": drop, "avg_daily_turnover": round(turnover, 3),
                            "net": _stats(net), "gross": _stats(gross),
                            "excess_annual": round(float((net - bench_s).mean() * TRADING_DAYS), 4),
                            "_net": net}
    main = strategies["topk_dropout"]
    curve = [{"date": str(d.date()), "portfolio": round(float(p), 4), "universe": round(float(b), 4)}
             for d, p, b in zip(bench_s.index, (1 + main["_net"]).cumprod(), (1 + bench_s).cumprod())][::5]
    for s in strategies.values():
        s.pop("_net")
    return {
        "ic": round(float(ic.mean()), 4), "icir": round(float(ic.mean() / ic.std()), 3),
        "rank_ic": round(float(rank_ic.mean()), 4), "rank_icir": round(float(rank_ic.mean() / rank_ic.std()), 3),
        "days": int(len(bench_s)), "top_k": top_k, "cost_per_side": cost,
        # The page's headline numbers are the TopkDropout portfolio after costs.
        "portfolio": main["net"], "universe": _stats(bench_s), "excess_annual": main["excess_annual"],
        "strategies": strategies, "curve": curve,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--top", type=int, default=200, help="universe size (most liquid stocks)")
    parser.add_argument("--start", default="2016-01-01")
    parser.add_argument("--test-start", default="2024-01-01")
    parser.add_argument("--top-k", type=int, default=20)
    parser.add_argument("--n-drop", type=int, default=2, help="TopkDropout: most names replaced per day")
    parser.add_argument("--cost", type=float, default=0.001, help="cost per side, e.g. 0.001 = 0.1%%")
    args = parser.parse_args()
    t0 = time.monotonic()

    import qlib
    from qlib.constant import REG_US
    from qlib.data.dataset.handler import DataHandlerLP

    frames = load_universe(args.top, args.start, min_rows=750)
    if len(frames) < 30:
        print("Not enough stocks with history in data/eod2_data/daily; sync EOD2 from Data Lab first.")
        return 2
    calendar, codes = dump_qlib(frames)
    last = calendar[-1]
    # Qlib keeps MLflow experiment records; this prototype doesn't use them, so keep them in the
    # git-ignored data folder on MLflow's plain file store.
    os.environ.setdefault("MLFLOW_ALLOW_FILE_STORE", "true")
    qlib.init(provider_uri=str(QLIB_DIR), region=REG_US, kernels=1,
              exp_manager={"class": "MLflowExpManager", "module_path": "qlib.workflow.expm",
                           "kwargs": {"uri": (QLIB_DIR / "mlruns").as_uri(), "default_exp_name": "qlib_nse"}})

    test_start = pd.Timestamp(args.test_start)
    valid = (str((test_start - pd.DateOffset(years=1)).date()), str((test_start - timedelta(days=1)).date()))
    train = (args.start, str((pd.Timestamp(valid[0]) - timedelta(days=1)).date()))
    log(f"walk-forward test: train {train}, valid {valid}, test ({args.test_start}, {last})")
    dataset = make_dataset(args.start, last, train, valid, (args.test_start, last))
    model = make_model()
    model.fit(dataset)
    pred = model.predict(dataset, segment="test")
    label = dataset.prepare("test", col_set="label", data_key=DataHandlerLP.DK_R).iloc[:, 0]
    metrics = evaluate(pred, label, args.top_k, args.cost, args.n_drop)
    s = metrics["strategies"]
    log(f"test: IC {metrics['ic']}, RankIC {metrics['rank_ic']}; universe {metrics['universe']['annual_return']}/yr; "
        f"TopkDropout net {s['topk_dropout']['net']['annual_return']} (gross {s['topk_dropout']['gross']['annual_return']}, "
        f"turnover {s['topk_dropout']['avg_daily_turnover']}); daily top-k net {s['daily_topk']['net']['annual_return']} "
        f"(gross {s['daily_topk']['gross']['annual_return']}, turnover {s['daily_topk']['avg_daily_turnover']})")

    # Same recipe retrained on the latest data for today's ranking.
    last_ts = pd.Timestamp(last)
    live_valid = (str((last_ts - pd.DateOffset(years=1)).date()), str((last_ts - timedelta(days=7)).date()))
    live_train = (args.start, str((pd.Timestamp(live_valid[0]) - timedelta(days=1)).date()))
    live_ds = make_dataset(args.start, last, live_train, live_valid, (last, last))
    live_model = make_model()
    live_model.fit(live_ds)
    scores = live_model.predict(live_ds, segment="test")
    latest = scores.xs(last_ts, level="datetime").sort_values(ascending=False)
    closes = {codes[c]: float(frames[codes[c]]["Close"].iloc[-1]) for c in latest.index}
    ranking = [{"rank": i + 1, "symbol": codes[c], "score": round(float(s), 5), "close": closes[codes[c]],
                "percentile": round(100 * (1 - i / max(1, len(latest) - 1)), 1)}
               for i, (c, s) in enumerate(latest.items())]

    out = {
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "data_through": last,
        "source": "EOD2 local daily dataset (data/eod2_data/daily)",
        "engine": "Microsoft Qlib 0.9.7 · Alpha158 factors · LightGBM",
        "label": "Return from the next close to the close after it (Qlib default label)",
        "universe": {"size": len(frames), "rule": f"top {args.top} NSE EQ stocks by median traded value, last 250 sessions",
                     "note": "Today's most liquid stocks, applied to the past: the backtest has survivorship bias."},
        "walk_forward": {"train": train, "valid": valid, "test": [args.test_start, last], **metrics},
        "live_model": {"train": live_train, "valid": live_valid},
        "ranking": ranking,
        "runtime_seconds": round(time.monotonic() - t0, 1),
        "disclaimer": "Research ranking only. Not a trade signal; no orders are placed.",
    }
    OUT.parent.mkdir(parents=True, exist_ok=True)
    tmp = OUT.with_suffix(".tmp")
    tmp.write_text(json.dumps(out, indent=1), encoding="utf-8")
    os.replace(tmp, OUT)
    log(f"wrote {OUT} ({len(ranking)} stocks ranked for {last}) in {out['runtime_seconds']}s")
    return 0


if __name__ == "__main__":
    sys.exit(main())
