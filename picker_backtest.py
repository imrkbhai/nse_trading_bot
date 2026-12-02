"""Backtest the /picks score on Fyers history (100 stocks: NIFTY 50 + MIDCAP 50).

  python picker_backtest.py compare    picker BUY/SELL as live; "widening trend" vs 1 session (A) or 4 (B) ago
  python picker_backtest.py intraday   score as a filter on a fresh 5-min VWAP+EMA20 cross (FNO-style entry)
  python picker_backtest.py swing      daily_stock_analysis rules end-of-day, long, hold 3/5/10 days vs buy-everything

Intraday inputs are live-equivalent: daily MAs / MACD / RSI updated with the bar's price, 5-min VWAP + EMA20,
volume pace. Trades enter at the next bar's open, flat at 15:15. History is cached in db/research_cache.
"""
import json
import sys
import time
from datetime import datetime, time as dtime, timedelta
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from config import Config  # noqa: E402
from data.fyers_client import FyersClient  # noqa: E402
from market.india_market import IST  # noqa: E402
from market.intraday_picker import MIN_TURNOVER_CR, evaluate, score_side, session_fraction  # noqa: E402

CACHE = ROOT / "db" / "research_cache"
MEMBERS = ROOT / "db" / "heatmap_members.json"
COST = 0.001                      # intraday round trip, fraction of price
SWING_COST = 0.0025               # delivery round trip (STT both sides + charges)
FIRST_DECISION, LAST_DECISION, FLAT_AT = dtime(9, 30), dtime(13, 0), dtime(15, 15)
CROSS_LAST_ENTRY, CROSS_MAX_PER_DAY = dtime(14, 30), 2
VARIANTS = {"A 1-session": 1, "B 4-session": 4}
TOP_N = 5

_last_call = [0.0]


def history(client, symbol: str, res: str, frm: str, to: str):
    path = CACHE / f"{symbol.replace(':', '_').replace('&', 'and')}_{res}_{frm}_{to}.pkl"
    if path.exists():
        return pd.read_pickle(path)
    for _ in range(6):
        wait = 1.6 - (time.monotonic() - _last_call[0])      # ~37 req/min, under Fyers' 50/min with the bot running
        if wait > 0:
            time.sleep(wait)
        _last_call[0] = time.monotonic()
        resp = client.fyers.history(data={"symbol": symbol, "resolution": res, "date_format": "1",
                                          "range_from": frm, "range_to": to, "cont_flag": "1"})
        if resp.get("s") == "ok":
            break
        msg = str(resp.get("message", resp))
        if "limit" in msg.lower():
            time.sleep(20)
            continue
        if "authenticate" in msg.lower() or "token" in msg.lower():
            sys.exit(f"Fyers token rejected ({msg}) - run auth_fyers.py")
        print(f"   {symbol} {res}: {msg}")
        return None
    else:
        return None
    candles = resp.get("candles") or []
    if not candles:
        return None
    df = pd.DataFrame(candles, columns=["ts", "open", "high", "low", "close", "volume"]).drop_duplicates("ts")
    df["dt"] = pd.to_datetime(df.pop("ts"), unit="s", utc=True).dt.tz_convert(IST)
    df = df.set_index("dt").sort_index().astype(float)
    CACHE.mkdir(parents=True, exist_ok=True)
    df.to_pickle(path)
    return df


def daily_indicators(d: pd.DataFrame) -> dict:
    o, c, h, l, v = (d[k].to_numpy() for k in ("open", "close", "high", "low", "volume"))
    n = len(c)
    e12, e26, dea = np.empty(n), np.empty(n), np.empty(n)
    e12[0] = e26[0] = c[0]
    for i in range(1, n):
        e12[i] = e12[i - 1] + 2 / 13 * (c[i] - e12[i - 1])
        e26[i] = e26[i - 1] + 2 / 27 * (c[i] - e26[i - 1])
    dif = e12 - e26
    dea[0] = dif[0]
    for i in range(1, n):
        dea[i] = dea[i - 1] + 0.2 * (dif[i] - dea[i - 1])
    ch = np.diff(c, prepend=c[0])
    gain, loss = np.maximum(ch, 0), np.maximum(-ch, 0)
    tr = np.maximum(h - l, np.maximum(abs(h - np.roll(c, 1)), abs(l - np.roll(c, 1))))
    ag, al, atr = (np.full(n, np.nan) for _ in range(3))
    if n > 15:
        ag[14], al[14], atr[14] = gain[1:15].mean(), loss[1:15].mean(), tr[1:15].mean()
        for i in range(15, n):
            ag[i] = (ag[i - 1] * 13 + gain[i]) / 14
            al[i] = (al[i - 1] * 13 + loss[i]) / 14
            atr[i] = (atr[i - 1] * 13 + tr[i]) / 14
    s = pd.Series(c)
    return {"o": o, "c": c, "l": l, "v": v, "e12": e12, "e26": e26, "dif": dif, "dea": dea, "ag": ag, "al": al,
            "atr": atr, "sma5": s.rolling(5).mean().to_numpy(), "sma10": s.rolling(10).mean().to_numpy(),
            "sma20": s.rolling(20).mean().to_numpy(), "dates": [ts.date() for ts in d.index],
            "index": {ts.date(): i for i, ts in enumerate(d.index)}}


def run_trade(day: pd.DataFrame, k: int, side: int, stop: float, r_mult: float = 2.0) -> dict | None:
    if k + 1 >= len(day):
        return None
    entry = day.open.iat[k + 1]
    risk = side * (entry - stop)
    if risk <= 0:                                   # next bar opened through the stop
        return None
    target = entry + side * r_mult * risk
    exit_px, reason, j = day.close.iat[-1], "eod", len(day) - 1
    for j in range(k + 1, len(day)):
        if day.index[j].time() >= FLAT_AT:
            exit_px, reason = day.open.iat[j], "15:15"
            break
        lo, hi, op = day.low.iat[j], day.high.iat[j], day.open.iat[j]
        if (side > 0 and lo <= stop) or (side < 0 and hi >= stop):      # stop first when both touch
            exit_px, reason = (min(op, stop) if side > 0 else max(op, stop)), "stop"
            break
        if (side > 0 and hi >= target) or (side < 0 and lo <= target):
            exit_px, reason = target, "target"
            break
    return {"entry": entry, "exit": exit_px, "reason": reason, "j": j,
            "r": side * (exit_px - entry) / risk - COST * entry / risk,
            "pct": side * (exit_px - entry) / entry - COST}


def replay(ind: dict, intra: pd.DataFrame, days: list, first: dtime, last: dtime):
    """Yield (day_date, day_bars, k, bar_end, quote) with live-equivalent scanner inputs for each 5-min bar."""
    c = ind["c"]
    for d, day in intra.groupby(intra.index.date):
        if d not in days or d not in ind["index"]:
            continue
        t = ind["index"][d]
        if t < 40 or np.isnan(ind["atr"][t - 1]):
            continue
        avg_vol = ind["v"][t - 10:t].mean()
        if avg_vol * c[t - 1] / 1e7 < MIN_TURNOVER_CR:
            continue
        day = day.between_time("09:15", "15:25")
        tp = (day.high + day.low + day.close) / 3
        vwap = ((tp * day.volume).cumsum() / day.volume.cumsum().replace(0, np.nan)).to_numpy()
        cumvol = day.volume.cumsum().to_numpy()
        base5, base10, base20 = c[t - 4:t].sum(), c[t - 9:t].sum(), c[t - 19:t].sum()
        for k in range(len(day)):
            end = day.index[k] + timedelta(minutes=5)
            if end.time() < first:
                continue
            if end.time() > last:
                break
            p = day.close.iat[k]
            e12 = ind["e12"][t - 1] + 2 / 13 * (p - ind["e12"][t - 1])
            e26 = ind["e26"][t - 1] + 2 / 27 * (p - ind["e26"][t - 1])
            dif = e12 - e26
            ch = p - c[t - 1]
            ag = (ind["ag"][t - 1] * 13 + max(ch, 0)) / 14
            al = (ind["al"][t - 1] * 13 + max(-ch, 0)) / 14
            yield d, day, k, end, {
                "close": p, "change": (p / c[t - 1] - 1) * 100,
                "SMA5": (base5 + p) / 5, "SMA10": (base10 + p) / 10, "SMA20": (base20 + p) / 20,
                "RSI": 100 - 100 / (1 + ag / al) if al else 100.0,
                "MACD.macd": dif, "MACD.signal": ind["dea"][t - 1] + 0.2 * (dif - ind["dea"][t - 1]),
                "MACD.macd[1]": ind["dif"][t - 1], "MACD.signal[1]": ind["dea"][t - 1],
                "ATR": ind["atr"][t - 1], "VWAP|5": vwap[k], "EMA20|5": day.ema20.iat[k],
                "_pace": cumvol[k] / (avg_vol * session_fraction(end)),
                "_lag": lambda lag, t=t: (ind["sma5"][t - lag], ind["sma20"][t - lag])}


def with_ema(intra: pd.DataFrame) -> pd.DataFrame:
    intra = intra.copy()
    intra["ema20"] = intra.close.ewm(span=20, adjust=False).mean()
    return intra


def stats(rows: list) -> str:
    if not rows:
        return "   0 trades"
    r = np.array([x["r"] for x in rows])
    pct = np.array([x["pct"] for x in rows])
    win, loss = r[r > 0].sum(), -r[r < 0].sum()
    pf = win / loss if loss else float("inf")
    eq = np.cumsum(r)
    dd = (np.maximum.accumulate(eq) - eq).max()
    return (f"{len(r):4d} trades  win {np.mean(r > 0) * 100:4.1f}%  avg {r.mean():+.3f}R  total {r.sum():+7.1f}R  "
            f"PF {pf:4.2f}  maxDD {dd:5.1f}R  avg {pct.mean() * 100:+.3f}%")


def pf_of(rows: list) -> float:
    r = np.array([x["r"] for x in rows])
    loss = -r[r < 0].sum()
    return r[r > 0].sum() / loss if loss else 0.0


# ── compare: picker BUY/SELL as on /picks, two "widening trend" references ───────────────────────────────

def simulate_compare(symbol: str, ind: dict, intra: pd.DataFrame, days: list) -> dict:
    trades = {name: [] for name in VARIANTS}
    done, cur = set(), None
    for d, day, k, end, q in replay(ind, intra, days, FIRST_DECISION, LAST_DECISION):
        if d != cur:
            done, cur = set(), d
        for name, lag in VARIANTS.items():
            if name in done:
                continue
            q["SMA5[1]"], q["SMA20[1]"] = q["_lag"](lag)
            pick = evaluate(symbol, symbol, q)
            if pick is None or pick.signal == "WATCH":
                continue
            done.add(name)
            side = 1 if pick.side == "LONG" else -1
            tr = run_trade(day, k, side, pick.stop)
            if tr:
                trades[name].append(dict(tr, symbol=symbol, day=d, time=end.strftime("%H:%M"), side=pick.side,
                                         score=pick.score, trend=pick.trend))
    return trades


def top_n(rows: list, n: int) -> list:
    out = []
    for d in sorted({x["day"] for x in rows}):
        today = sorted((x for x in rows if x["day"] == d), key=lambda x: (x["time"], -x["score"]))
        out += today[:n]
    return out


def mode_compare(data: dict, days: list) -> None:
    trades = {name: [] for name in VARIANTS}
    for s, (d, i) in data.items():
        for name, rows in simulate_compare(s, daily_indicators(d), with_ema(i), days).items():
            trades[name] += rows
    half = days[len(days) // 2]
    for name, rows in trades.items():
        rows.sort(key=lambda x: (x["day"], x["time"]))
        print(f"=== {name} ===")
        print(f"  all      {stats(rows)}")
        print(f"  long     {stats([x for x in rows if x['side'] == 'LONG'])}")
        print(f"  short    {stats([x for x in rows if x['side'] == 'SHORT'])}")
        print(f"  1st half {stats([x for x in rows if x['day'] < half])}")
        print(f"  2nd half {stats([x for x in rows if x['day'] >= half])}")
        print(f"  top{TOP_N}/day {stats(top_n(rows, TOP_N))}")
        print(f"  strong   {stats([x for x in rows if x['trend'].startswith('strong')])}")
        exits = pd.Series([x["reason"] for x in rows]).value_counts().to_dict() if rows else {}
        print(f"  exits    {exits}\n")
        pd.DataFrame(rows).to_csv(CACHE / f"picker_trades_{name.split()[0]}.csv", index=False)
    a, b = ({(x["symbol"], x["day"]): x for x in trades[k]} for k in VARIANTS)
    same = [k for k in a.keys() & b.keys() if a[k]["time"] == b[k]["time"] and a[k]["side"] == b[k]["side"]]
    print(f"Identical trades in both: {len(same)} | only A or different: {len(a) - len(same)} | "
          f"only B or different: {len(b) - len(same)}")
    print(f"  differing A {stats([a[k] for k in a.keys() - set(same)])}")
    print(f"  differing B {stats([b[k] for k in b.keys() - set(same)])}")


# ── intraday: score as a watchlist filter on a fresh VWAP + EMA20 cross ─────────────────────────────────────

FILTERS = {
    "no filter":        lambda e: True,
    "score>=60":        lambda e: e["score"] >= 60,
    "score>=70":        lambda e: e["score"] >= 70,
    "score>=70+trend":  lambda e: e["score"] >= 70 and e["trend_ok"],
}
TARGETS = (1.0, 1.5, 2.0)


def cross_events(symbol: str, ind: dict, intra: pd.DataFrame, days: list) -> list:
    """Every bar whose close moves to above both 5-min VWAP and EMA20 (long) or below both (short)."""
    events, prev, cur = [], None, None
    for d, day, k, end, q in replay(ind, intra, days, dtime(9, 20), CROSS_LAST_ENTRY):
        if d != cur:
            prev, cur = None, d
        p, vwap, ema = q["close"], q["VWAP|5"], q["EMA20|5"]
        state = 1 if p > vwap and p > ema else -1 if p < vwap and p < ema else 0
        if state and prev is not None and state != prev and end.time() >= FIRST_DECISION:
            q["SMA5[1]"], q["SMA20[1]"] = q["_lag"](1)
            score, trend, _, _ = score_side(q, state)
            atr = q["ATR"]
            stop = min(vwap, p - 0.35 * atr) if state > 0 else max(vwap, p + 0.35 * atr)
            events.append({"symbol": symbol, "day": d, "bars": day, "k": k, "time": end.strftime("%H:%M"),
                           "side": "LONG" if state > 0 else "SHORT", "dir": state, "score": score, "trend": trend,
                           "trend_ok": trend.endswith("bull" if state > 0 else "bear"), "stop": stop})
        prev = state
    return events


def take_trades(events: list, keep, r_mult: float) -> list:
    out, key, busy, count = [], None, -1, 0
    for e in events:                                 # already ordered by symbol, day, bar
        if (e["symbol"], e["day"]) != key:
            key, busy, count = (e["symbol"], e["day"]), -1, 0
        if e["k"] < busy or count >= CROSS_MAX_PER_DAY or not keep(e):
            continue
        tr = run_trade(e["bars"], e["k"], e["dir"], e["stop"], r_mult)
        if tr:
            out.append(dict(tr, **{f: e[f] for f in ("symbol", "day", "time", "side", "score", "trend")}))
            busy, count = tr["j"], count + 1
    return out


def mode_intraday(data: dict, days: list) -> None:
    events = []
    for s, (d, i) in data.items():
        events += cross_events(s, daily_indicators(d), with_ema(i), days)
    print(f"{len(events)} fresh VWAP+EMA20 crosses (9:30-14:30). Entry next bar open, stop = 5-min VWAP or "
          f"0.35 daily ATR (further), max {CROSS_MAX_PER_DAY}/stock/day, flat 15:15, cost {COST * 100:.1f}%\n")
    half = days[len(days) // 2]
    results = {}
    for fname, keep in FILTERS.items():
        for r_mult in TARGETS:
            rows = take_trades(events, keep, r_mult)
            results[(fname, r_mult)] = rows
            print(f"{fname:16} {r_mult:.1f}R  {stats(rows)}")
        print()
    for fname in FILTERS:
        best = max(TARGETS, key=lambda r: pf_of(results[(fname, r)]))
        rows = results[(fname, best)]
        print(f"--- {fname} @ {best:.1f}R ---")
        for label, sub in (("long", [x for x in rows if x["side"] == "LONG"]),
                           ("short", [x for x in rows if x["side"] == "SHORT"]),
                           ("1st half", [x for x in rows if x["day"] < half]),
                           ("2nd half", [x for x in rows if x["day"] >= half])):
            print(f"  {label:9}{stats(sub)}")
        exits = pd.Series([x["reason"] for x in rows]).value_counts().to_dict() if rows else {}
        print(f"  exits    {exits}")
        pd.DataFrame(rows).to_csv(CACHE / f"picker_cross_{fname.replace('>=', 'ge').replace('+', '_')}.csv",
                                  index=False)
    print()


# ── swing: daily_stock_analysis signal end-of-day, long only ───────────────────────────────────────────────

BULL = {"strong bull", "bull", "weak bull"}
SIGNALS = {
    "BUY (repo: >=60)":       lambda s, tr: s >= 60 and tr in BULL,
    "BUY >=70":               lambda s, tr: s >= 70 and tr in BULL,
    "STRONG_BUY (>=80)":      lambda s, tr: s >= 80 and tr in ("strong bull", "bull"),
}
HOLDS = (3, 5, 10)


def daily_scores(ind: dict, lag: int) -> list:
    """(t, score, trend) for every completed day, scored on that day's close."""
    c, v = ind["c"], ind["v"]
    out = []
    for t in range(40, len(c)):
        avg_vol = v[t - 10:t].mean()
        if not avg_vol or avg_vol * c[t] / 1e7 < MIN_TURNOVER_CR or np.isnan(ind["al"][t]):
            continue
        q = {"close": c[t], "change": (c[t] / c[t - 1] - 1) * 100,
             "SMA5": ind["sma5"][t], "SMA10": ind["sma10"][t], "SMA20": ind["sma20"][t],
             "SMA5[1]": ind["sma5"][t - lag], "SMA20[1]": ind["sma20"][t - lag],
             "RSI": 100 - 100 / (1 + ind["ag"][t] / ind["al"][t]) if ind["al"][t] else 100.0,
             "MACD.macd": ind["dif"][t], "MACD.signal": ind["dea"][t],
             "MACD.macd[1]": ind["dif"][t - 1], "MACD.signal[1]": ind["dea"][t - 1], "_pace": v[t] / avg_vol}
        score, trend, _, _ = score_side(q, 1)
        out.append((t, score, trend))
    return out


def swing_trade(ind: dict, t: int, hold: int, atr_stop: float | None) -> dict | None:
    """Signal on day t's close, buy t+1 open, sell t+hold close (or at a 2xATR stop)."""
    o, c, l = ind["o"], ind["c"], ind["l"]
    if t + hold >= len(c):
        return None
    entry, j, exit_px, reason = o[t + 1], t + hold, c[t + hold], "time"
    if atr_stop:
        stop = entry - atr_stop * ind["atr"][t]
        for i in range(t + 1, t + hold + 1):
            if o[i] <= stop and i > t + 1:
                j, exit_px, reason = i, o[i], "stop"
                break
            if l[i] <= stop:
                j, exit_px, reason = i, stop, "stop"
                break
    return {"j": j, "pct": exit_px / entry - 1 - SWING_COST, "reason": reason, "day": ind["dates"][t + 1]}


def swing_stats(rows: list, bench: float) -> str:
    if not rows:
        return "   0 trades"
    p = np.array([x["pct"] for x in rows]) * 100
    loss = -p[p < 0].sum()
    pf = p[p > 0].sum() / loss if loss else float("inf")
    return (f"{len(p):5d} trades  win {np.mean(p > 0) * 100:4.1f}%  avg {p.mean():+.2f}%  median {np.median(p):+.2f}%  "
            f"PF {pf:4.2f}  sum {p.sum():+8.1f}%  vs all-stocks {bench:+.2f}%  edge {p.mean() - bench:+.2f}%")


def mode_swing(data: dict) -> None:
    inds = {s: daily_indicators(d) for s, (d, _) in data.items()}
    scored = {lag: {s: daily_scores(ind, lag) for s, ind in inds.items()} for lag in (1, 4)}
    first_day = min(ind["dates"][40] for ind in inds.values())
    last_day = max(ind["dates"][-1] for ind in inds.values())
    print(f"{len(inds)} stocks, signals {first_day} .. {last_day}. Long only (cash shorts can't be held overnight), "
          f"entry next open, cost {SWING_COST * 100:.2f}% round trip.\n'vs all-stocks' = same hold bought on every "
          f"stock-day (market drift); edge = signal avg minus that.\n")
    all_dates = sorted({ind["dates"][t + 1] for s, ind in inds.items() for t, _, _ in scored[4][s]
                        if t + 1 < len(ind["dates"])})
    half = all_dates[len(all_dates) // 2]
    for hold in HOLDS:
        bench_rows = [x for s, ind in inds.items() for t, _, _ in scored[4][s]
                      if (x := swing_trade(ind, t, hold, None))]
        bench = np.mean([x["pct"] for x in bench_rows]) * 100
        print(f"=== hold {hold} days  (all stock-days: {len(bench_rows)}, avg {bench:+.2f}%) ===")
        for atr_stop in (None, 2.0):
            for name, rule in SIGNALS.items():
                for lag in ((4, 1) if name.startswith("BUY (repo") and atr_stop is None else (4,)):
                    rows = []
                    for s, ind in inds.items():
                        free = -1
                        for t, score, trend in scored[lag][s]:
                            if t < free or not rule(score, trend):
                                continue
                            tr = swing_trade(ind, t, hold, atr_stop)
                            if tr:
                                rows.append(tr)
                                free = tr["j"]
                    tag = f"{name}{'' if lag == 4 else ' [A 1-session trend]'}{' +2ATR stop' if atr_stop else ''}"
                    print(f"  {tag:42}{swing_stats(rows, bench)}")
                    if lag == 4 and atr_stop is None and name.startswith("BUY (repo"):
                        b1 = np.mean([x["pct"] for x in bench_rows if x["day"] < half]) * 100
                        b2 = np.mean([x["pct"] for x in bench_rows if x["day"] >= half]) * 100
                        print(f"  {'   1st half':42}{swing_stats([x for x in rows if x['day'] < half], b1)}")
                        print(f"  {'   2nd half':42}{swing_stats([x for x in rows if x['day'] >= half], b2)}")
        print()


def load_data(days_back: int):
    cfg = Config()
    client = FyersClient(cfg.FYERS_CLIENT_ID, cfg.FYERS_ACCESS_TOKEN)
    members = json.loads(MEMBERS.read_text(encoding="utf-8"))["members"]
    symbols = list(dict.fromkeys(m["symbol"] for key in ("nifty50", "midcap50") for m in members.get(key, [])))
    today = datetime.now(IST).date()
    last = today - timedelta(days=1)
    i_from = (today - timedelta(days=days_back)).isoformat()
    d_from = (today - timedelta(days=360)).isoformat()
    print(f"Universe {len(symbols)} stocks | 5-min {i_from} .. {last} | daily from {d_from}")
    data = {}
    for n, s in enumerate(symbols, 1):
        fy = f"NSE:{s}-EQ"
        d = history(client, fy, "D", d_from, last.isoformat())
        i = history(client, fy, "5", i_from, last.isoformat())
        if d is not None and i is not None:
            data[s] = (d, i)
        if n % 20 == 0:
            print(f"  fetched {n}/{len(symbols)}")
    days = sorted({x for _, i in data.values() for x in set(i.index.date)} - {today})
    print(f"{len(data)} stocks with data, {len(days)} intraday sessions {days[0]} .. {days[-1]}\n")
    return data, days


def main():
    mode = sys.argv[1] if len(sys.argv) > 1 else "compare"
    data, days = load_data(95)
    if mode == "compare":
        mode_compare(data, days)
    elif mode == "intraday":
        mode_intraday(data, days)
    elif mode == "swing":
        mode_swing(data)
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main()
