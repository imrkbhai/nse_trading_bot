"""
Strategy research: backtest intraday strategies on TradingView history for NIFTY options,
liquid NSE stocks and gold (XAUUSD).

Every trade is scored as % return of the underlying after costs. For NIFTY it is also priced on
real option premiums of the live monthly contracts (weekly ones vanish from TradingView once they
expire). Settings are chosen on the first 60% of days (in-sample) and judged on the rest
(out-of-sample), which the selection never sees.

Usage:
    python tools/fno_strategy_research.py [nifty|stocks|gold|all]   (default all)
    python tools/fno_strategy_research.py --orb-detail              NIFTY opening-range robustness
"""
from __future__ import annotations

import itertools
import sys
from dataclasses import dataclass
from datetime import date, time
from types import SimpleNamespace
from typing import Callable, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

try:
    sys.stdout.reconfigure(encoding="utf-8")
except AttributeError:
    pass

import _bootstrap  # noqa: F401  (project root on sys.path, cwd = root)
from data import tv_history
from fno.options_engine import OptionsEngine

EXPIRIES = (date(2026, 11, 23), date(2026, 12, 29))   # live monthly contracts, nearest first
STRIKE_STEP = 100          # monthly strikes are liquid at 100s
COST_PTS = 2.0             # option round trip per unit: brokerage + STT/charges + slippage on premium
MIN_BARS = 40              # a contract needs this many 5-min bars on a day to be tradable
LOT = 65
IN_SAMPLE_FRACTION = 0.6


@dataclass(frozen=True)
class Market:
    name: str
    symbols: Tuple[Tuple[str, str], ...]   # (TradingView symbol, exchange)
    resolution: str
    bar_min: int
    session: Tuple[time, time]
    last_entry: time
    flat_by: time
    cost_pct: float                       # round-trip costs + slippage, % of price
    options: bool = False


MARKETS = {
    "nifty": Market("NIFTY 50 (options)", (("NIFTY", "NSE"),), "5", 5, (time(9, 15), time(15, 25)),
                    time(14, 30), time(15, 15), 0.02, options=True),
    "stocks": Market("NSE stocks (intraday cash)",
                     tuple((s, "NSE") for s in ("RELIANCE", "HDFCBANK", "ICICIBANK", "INFY", "TCS", "SBIN",
                                                 "AXISBANK", "BHARTIARTL", "LT", "BAJFINANCE")),
                     "5", 5, (time(9, 15), time(15, 25)), time(14, 30), time(15, 15), 0.10),
    # London open to US morning in IST; tvdatafeed returns machine-local (IST) timestamps
    "gold": Market("Gold XAUUSD (London + New York session)", (("XAUUSD", "OANDA"),), "15", 15,
                   (time(13, 30), time(23, 0)), time(21, 30), time(22, 45), 0.03),
}

# Session settings of the market being tested (set by set_market)
BAR_MIN, COST_PCT, OPTIONS = 5, 0.02, True
FLAT_BY, LAST_ENTRY = time(15, 15), time(14, 30)


def set_market(m: Market) -> None:
    global BAR_MIN, COST_PCT, OPTIONS, FLAT_BY, LAST_ENTRY
    BAR_MIN, COST_PCT, OPTIONS, FLAT_BY, LAST_ENTRY = m.bar_min, m.cost_pct, m.options, m.flat_by, m.last_entry


@dataclass
class Trade:
    day: date
    side: str                  # CE = long, PE = short (option names kept for NIFTY)
    entry: pd.Timestamp
    exit: pd.Timestamp
    reason: str
    ret_pct: float = 0.0       # underlying move in the trade's direction, net of COST_PCT
    opt_pts: Optional[float] = None   # NIFTY only: option P&L net of COST_PTS, when premiums exist
    symbol: str = ""


# ── Data ──────────────────────────────────────────────────────────────────────

def load_series(symbol: str, exchange: str, m: Market) -> Optional[pd.DataFrame]:
    df = None
    for _ in range(3):
        df = tv_history._history(symbol, exchange, m.resolution)
        if df is not None and not df.empty:
            break
        tv_history._cache.pop((symbol, exchange, m.resolution, None), None)
    if df is None or df.empty:
        return None
    df = df[["open", "high", "low", "close", "volume"]].astype(float)
    t = df.index.time
    return df[(t >= m.session[0]) & (t <= m.session[1])]


_opt_cache: Dict[tuple, Optional[pd.DataFrame]] = {}


def option_frame(expiry: date, strike: int, kind: str) -> Optional[pd.DataFrame]:
    key = (expiry, strike, kind)
    if key not in _opt_cache:
        sym = tv_history.tv_option_symbol(expiry, strike, kind)
        df = None
        for _ in range(3):
            df = tv_history._history(sym, "NSE", "5")
            if df is not None:
                break
            tv_history._cache.pop((sym, "NSE", "5", None), None)
        _opt_cache[key] = None if df is None or df.empty else df[["open", "high", "low", "close", "volume"]].astype(float)
    return _opt_cache[key]


def day_option(day: date, strike: int, kinds=("CE", "PE")) -> Optional[Dict[str, pd.DataFrame]]:
    """That day's bars of the nearest live monthly contract that traded actively in every leg."""
    for expiry in EXPIRIES:
        if day > expiry:
            continue
        legs = {}
        for kind in kinds:
            f = option_frame(expiry, strike, kind)
            legs[kind] = None if f is None else f[f.index.date == day]
        if all(v is not None and len(v) >= MIN_BARS for v in legs.values()):
            return legs
    return None


def price_at(series: pd.Series, ts: pd.Timestamp) -> Optional[float]:
    s = series.loc[:ts]
    if s.empty or (ts - s.index[-1]) > pd.Timedelta(minutes=30):
        return None   # no trade in the option recently: skip rather than use a stale price
    return float(s.iloc[-1])


# ── Indicators ────────────────────────────────────────────────────────────────

def vwap(d: pd.DataFrame) -> pd.Series:
    tp = (d.high + d.low + d.close) / 3
    vol = d.volume.replace(0, np.nan).fillna(1.0)
    return (tp * vol).cumsum() / vol.cumsum()


def ema(s: pd.Series, n: int) -> pd.Series:
    return s.ewm(span=n, adjust=False).mean()


def supertrend(d: pd.DataFrame, n: int = 10, mult: float = 3.0) -> pd.Series:
    """+1 uptrend / -1 downtrend, computed on the continuous multi-day series."""
    h, l, c = d.high.values, d.low.values, d.close.values
    tr = np.maximum(h - l, np.maximum(abs(h - np.roll(c, 1)), abs(l - np.roll(c, 1))))
    tr[0] = h[0] - l[0]
    atr = pd.Series(tr).ewm(alpha=1 / n, adjust=False).mean().values
    mid = (h + l) / 2
    up, dn = mid - mult * atr, mid + mult * atr
    trend = np.ones(len(c))
    for i in range(1, len(c)):
        up[i] = max(up[i], up[i - 1]) if c[i - 1] > up[i - 1] else up[i]
        dn[i] = min(dn[i], dn[i - 1]) if c[i - 1] < dn[i - 1] else dn[i]
        trend[i] = 1 if c[i] > dn[i - 1] else -1 if c[i] < up[i - 1] else trend[i - 1]
    return pd.Series(trend, index=d.index)


# ── Strategies: each returns [(side, entry_ts, exit_ts, reason), ...] for one day ──

def manage(day_df: pd.DataFrame, i: int, side: str, stop: float, target: Optional[float],
           exit_rule: Optional[Callable[[int], bool]] = None) -> tuple:
    """Walk bars after entry bar i; returns (exit_ts, reason). Stop checked before target."""
    long = side == "CE"
    for j in range(i + 1, len(day_df)):
        bar, ts = day_df.iloc[j], day_df.index[j]
        if (bar.low <= stop) if long else (bar.high >= stop):
            return ts, "stop"
        if target is not None and ((bar.high >= target) if long else (bar.low <= target)):
            return ts, "target"
        if exit_rule is not None and exit_rule(j):
            return ts, "signal exit"
        if ts.time() >= FLAT_BY:
            return ts, "time"
    return day_df.index[-1], "time"


def s_orb(day_df, ctx, minutes=15, stop_mode="mid", r_mult=2.0):
    """Opening-range breakout: first close beyond the first `minutes` range."""
    n = max(1, minutes // BAR_MIN)
    if len(day_df) <= n + 1:
        return []
    rng = day_df.iloc[:n]
    hi, lo = rng.high.max(), rng.low.min()
    mid = (hi + lo) / 2
    for i in range(n, len(day_df)):
        ts, c = day_df.index[i], day_df.close.iloc[i]
        if ts.time() > LAST_ENTRY:
            break
        side = "CE" if c > hi else "PE" if c < lo else None
        if not side:
            continue
        stop = (mid if stop_mode == "mid" else (lo if side == "CE" else hi))
        risk = abs(c - stop)
        target = None if r_mult is None else (c + r_mult * risk if side == "CE" else c - r_mult * risk)
        ex, why = manage(day_df, i, side, stop, target)
        return [(side, ts, ex, why)]
    return []


def s_vwap_cross(day_df, ctx, max_trades=3, orb_filter=True):
    """Cross of VWAP in the direction of the opening-range midpoint (proxy of the FNO engine)."""
    vw = vwap(day_df)
    mid = (day_df.high.iloc[:3].max() + day_df.low.iloc[:3].min()) / 2
    out, i = [], 3
    while i < len(day_df) and len(out) < max_trades:
        ts, c, pc = day_df.index[i], day_df.close.iloc[i], day_df.close.iloc[i - 1]
        if ts.time() > LAST_ENTRY:
            break
        up = c > vw.iloc[i] and pc <= vw.iloc[i - 1] and (c > mid or not orb_filter)
        dn = c < vw.iloc[i] and pc >= vw.iloc[i - 1] and (c < mid or not orb_filter)
        if up or dn:
            side = "CE" if up else "PE"
            stop = c - ctx["atr"] if up else c + ctx["atr"]
            rule = (lambda j: day_df.close.iloc[j] < vw.iloc[j]) if up else (lambda j: day_df.close.iloc[j] > vw.iloc[j])
            ex, why = manage(day_df, i, side, stop, None, rule)
            out.append((side, ts, ex, why))
            i = day_df.index.get_loc(ex) + 1
            continue
        i += 1
    return out


def s_ema_cross(day_df, ctx, fast=9, slow=21, vwap_filter=True, max_trades=3):
    ef, es = ctx["ema"][fast].reindex(day_df.index), ctx["ema"][slow].reindex(day_df.index)
    vw = vwap(day_df)
    out, i = [], 3
    while i < len(day_df) and len(out) < max_trades:
        ts, c = day_df.index[i], day_df.close.iloc[i]
        if ts.time() > LAST_ENTRY:
            break
        up = ef.iloc[i] > es.iloc[i] and ef.iloc[i - 1] <= es.iloc[i - 1] and (c > vw.iloc[i] or not vwap_filter)
        dn = ef.iloc[i] < es.iloc[i] and ef.iloc[i - 1] >= es.iloc[i - 1] and (c < vw.iloc[i] or not vwap_filter)
        if up or dn:
            side = "CE" if up else "PE"
            stop = c - ctx["atr"] if up else c + ctx["atr"]
            rule = (lambda j: ef.iloc[j] < es.iloc[j]) if up else (lambda j: ef.iloc[j] > es.iloc[j])
            ex, why = manage(day_df, i, side, stop, None, rule)
            out.append((side, ts, ex, why))
            i = day_df.index.get_loc(ex) + 1
            continue
        i += 1
    return out


def s_supertrend(day_df, ctx, n=10, mult=3.0, max_trades=3):
    st = ctx["supertrend"][(n, mult)].reindex(day_df.index)
    out, i = [], 3
    while i < len(day_df) and len(out) < max_trades:
        ts = day_df.index[i]
        if ts.time() > LAST_ENTRY:
            break
        if st.iloc[i] != st.iloc[i - 1]:
            side = "CE" if st.iloc[i] > 0 else "PE"
            c = day_df.close.iloc[i]
            stop = c - 1.5 * ctx["atr"] if side == "CE" else c + 1.5 * ctx["atr"]
            ex, why = manage(day_df, i, side, stop, None, lambda j, s=st.iloc[i]: st.iloc[j] != s)
            out.append((side, ts, ex, why))
            i = day_df.index.get_loc(ex) + 1
            continue
        i += 1
    return out


def s_gap(day_df, ctx, min_gap_pct=0.3, mode="go", r_mult=1.5):
    """Gap-and-go (trade with the gap) or gap fade, decided on the first 3 bars."""
    prev = ctx["prev_close"]
    if prev is None or len(day_df) < 5:
        return []
    gap = (day_df.open.iloc[0] - prev) / prev * 100
    if abs(gap) < min_gap_pct:
        return []
    first = day_df.iloc[:3]
    up_candle = first.close.iloc[-1] > first.open.iloc[0]
    with_gap = (gap > 0) == up_candle
    if (mode == "go") != with_gap:
        return []
    side = ("CE" if gap > 0 else "PE") if mode == "go" else ("PE" if gap > 0 else "CE")
    i, c = 3, day_df.close.iloc[3]
    stop = first.low.min() if side == "CE" else first.high.max()
    risk = abs(c - stop)
    if risk <= 0:
        return []
    target = c + r_mult * risk if side == "CE" else c - r_mult * risk
    ex, why = manage(day_df, i, side, stop, target)
    return [(side, day_df.index[i], ex, why)]


def s_pdhl(day_df, ctx, r_mult=2.0, stop_pct=0.3):
    """Previous-session high/low breakout on a bar close."""
    pdh, pdl = ctx["prev_high"], ctx["prev_low"]
    if pdh is None:
        return []
    for i in range(1, len(day_df)):
        ts, c = day_df.index[i], day_df.close.iloc[i]
        if ts.time() > LAST_ENTRY:
            break
        side = "CE" if c > pdh and day_df.close.iloc[i - 1] <= pdh else "PE" if c < pdl and day_df.close.iloc[i - 1] >= pdl else None
        if side:
            risk = c * stop_pct / 100
            stop = c - risk if side == "CE" else c + risk
            target = c + r_mult * risk if side == "CE" else c - r_mult * risk
            ex, why = manage(day_df, i, side, stop, target)
            return [(side, ts, ex, why)]
    return []


STRATEGIES = [
    ("ORB breakout", s_orb, {"minutes": [15, 30, 60], "stop_mode": ["mid", "range"], "r_mult": [1.0, 1.5, 2.0, None]}),
    ("VWAP cross", s_vwap_cross, {"max_trades": [1, 3], "orb_filter": [True, False]}),
    ("EMA crossover", s_ema_cross, {"fast": [9, 20], "slow": [21, 50], "vwap_filter": [True, False], "max_trades": [2]}),
    ("Supertrend flip", s_supertrend, {"n": [10, 7], "mult": [2.0, 3.0], "max_trades": [2]}),
    ("Gap and go / fade", s_gap, {"min_gap_pct": [0.2, 0.4], "mode": ["go", "fade"], "r_mult": [1.0, 2.0]}),
    ("Prev-session high/low breakout", s_pdhl, {"r_mult": [1.5, 2.0, 3.0], "stop_pct": [0.2, 0.3, 0.5]}),
]


# ── Backtest engine ───────────────────────────────────────────────────────────

def day_contexts(series: pd.DataFrame, symbol: str = "") -> List[tuple]:
    days = sorted(set(series.index.date))
    st_cache = {(n, m): supertrend(series, n, m) for n in (7, 10) for m in (2.0, 3.0)}
    ema_cache = {n: ema(series.close, n) for n in (9, 20, 21, 50)}
    out = []
    for k, day in enumerate(days):
        d = series[series.index.date == day]
        prev = series[series.index.date == days[k - 1]] if k else None
        past = series[series.index.date < day]
        tr = (past.high - past.low).tail(75)
        ctx = {"supertrend": st_cache, "ema": ema_cache, "symbol": symbol,
               "atr": float(tr.mean()) if len(tr) else float((d.high - d.low).mean()),
               "prev_close": float(prev.close.iloc[-1]) if prev is not None else None,
               "prev_high": float(prev.high.max()) if prev is not None else None,
               "prev_low": float(prev.low.min()) if prev is not None else None}
        if k:   # the first day only seeds previous-session levels
            out.append((day, d, ctx))
    return out


def run(strategy: Callable, days: List[tuple], **params) -> List[Trade]:
    trades = []
    for day, d, ctx in days:
        strike = int(round(d.close.iloc[0] / STRIKE_STEP) * STRIKE_STEP)
        for side, en, ex, why in strategy(d, ctx, **params):
            move = (d.close.loc[ex] - d.close.loc[en]) / d.close.loc[en] * 100
            t = Trade(day, side, en, ex, why, (move if side == "CE" else -move) - COST_PCT, symbol=ctx["symbol"])
            if OPTIONS:
                legs = day_option(day, strike, (side,))
                if legs:
                    p_in, p_out = price_at(legs[side].close, en), price_at(legs[side].close, ex)
                    if p_in is not None and p_out is not None:
                        t.opt_pts = p_out - p_in - COST_PTS
            trades.append(t)
    return trades


def run_engine(days: List[tuple], cfg) -> List[Trade]:
    """The dashboard's actual FNO engine on monthly ATM premiums (its own entry/exit rules)."""
    trades = []
    for day, d, ctx in days:
        strike = int(round(d.close.iloc[0] / STRIKE_STEP) * STRIKE_STEP)
        legs = day_option(day, strike)
        if legs is None:
            continue
        common = d.index.intersection(legs["CE"].index).intersection(legs["PE"].index)
        if len(common) < 10:
            continue
        to_utc = lambda f: f.loc[common].set_axis(common.tz_localize("Asia/Kolkata").tz_convert("UTC").tz_localize(None))
        ce, pe, sp = to_utc(legs["CE"]), to_utc(legs["PE"]), to_utc(d)
        eng = OptionsEngine(cfg)
        sigs = []
        for i in range(2, len(common) + 1):
            sigs.extend(eng.update(ce.iloc[:i], pe.iloc[:i], sp.iloc[:i], session_date=day))
        opened = {}
        for s in sigs:
            side = "CE" if "CE" in s.signal_type else "PE"
            if s.signal_type.startswith("BUY"):
                opened[side] = s
            elif s.signal_type.endswith(("_T2", "_SL")) and side in opened:
                trades.append(Trade(day, side, pd.Timestamp(opened[side].time), pd.Timestamp(s.time),
                                    s.signal_type[3:], 0.0, s.pnl_pts - COST_PTS, "NIFTY"))
                opened.pop(side)
        for side, s in opened.items():   # still open at the close: mark to the last bar
            last = (ce if side == "CE" else pe).close.iloc[-1]
            entry = s.ce_entry if side == "CE" else s.pe_entry
            trades.append(Trade(day, side, pd.Timestamp(s.time), pd.Timestamp(common[-1]), "close", 0.0,
                                last - entry - COST_PTS, "NIFTY"))
    return trades


def stats(trades: List[Trade], engine: bool = False) -> dict:
    """% edge of the underlying on every trade, plus real NIFTY option P&L where premiums exist."""
    if not trades:
        return {"trades": 0}
    out = {"trades": len(trades)}
    if not engine:
        r = np.array([t.ret_pct for t in trades])
        wins, losses = r[r > 0], r[r <= 0]
        eq = r.cumsum()
        by_day = pd.Series(r, index=[t.day for t in trades]).groupby(level=0).sum()
        out.update({"win%": round((r > 0).mean() * 100), "net%": round(r.sum(), 2), "avg%": round(r.mean(), 3),
                    "pf": round(wins.sum() / -losses.sum(), 2) if losses.sum() < 0 else float("inf"),
                    "max_dd%": round((np.maximum.accumulate(eq) - eq).max(), 2),
                    "green_days%": round((by_day > 0).mean() * 100)})
    opt = [t for t in trades if t.opt_pts is not None]
    if opt:
        p = np.array([t.opt_pts for t in opt])
        out.update({"opt_trades": len(p), "opt_win%": round((p > 0).mean() * 100), "opt_net": round(p.sum(), 1),
                    "opt_pf": round(p[p > 0].sum() / -p[p <= 0].sum(), 2) if p[p <= 0].sum() < 0 else float("inf"),
                    "rs_per_lot": round(p.sum() * LOT)})
    return out


def split_days(all_days: List[tuple]) -> Tuple[List[tuple], List[tuple], date]:
    dates = sorted({d for d, _, _ in all_days})
    cut = dates[int(len(dates) * IN_SAMPLE_FRACTION)]
    return [x for x in all_days if x[0] < cut], [x for x in all_days if x[0] >= cut], cut


def grid(name, strategy, space: Dict[str, list], ins, oos, min_trades: int):
    """Pick settings on in-sample net % only; out-of-sample numbers are never used to choose."""
    best = None
    for combo in itertools.product(*space.values()):
        params = dict(zip(space.keys(), combo))
        s = stats(run(strategy, ins, **params))
        if s["trades"] >= min_trades and (best is None or s["net%"] > best[1]["net%"]):
            best = (params, s)
    if best is None:
        return None
    params, s_in = best
    return name, params, s_in, stats(run(strategy, oos, **params)), stats(run(strategy, ins + oos, **params))


def research(key: str) -> list:
    m = MARKETS[key]
    set_market(m)
    all_days = []
    for sym, ex in m.symbols:
        series = load_series(sym, ex, m)
        if series is None or series.empty:
            print(f"  ! no TradingView data for {ex}:{sym}")
            continue
        all_days += day_contexts(series, sym)
    if not all_days:
        return []
    ins, oos, cut = split_days(all_days)
    dates = sorted({d for d, _, _ in all_days})
    syms = sorted({c["symbol"] for _, _, c in all_days})
    print(f"\n{'═' * 110}\n{m.name}: {len(syms)} symbol(s), {m.resolution}-min bars, {dates[0]} → {dates[-1]} "
          f"({len(dates)} sessions); in-sample before {cut}, out-of-sample from {cut}; costs {m.cost_pct}%/trade")
    if m.options:
        print(f"Option P&L on {', '.join(f'{e:%d %b}' for e in EXPIRIES)} monthly ATM premiums where they traded, "
              f"net of {COST_PTS} pts; 1 lot = {LOT}")

    min_trades = max(10, len(syms) * 6)
    results = []
    for name, fn, space in STRATEGIES:
        r = grid(name, fn, space, ins, oos, min_trades)
        if r:
            results.append(r)
    if m.options:
        cfg = SimpleNamespace()
        results.append(("Current dashboard FNO engine", {"rules": "as live"}, stats(run_engine(ins, cfg), True),
                        stats(run_engine(oos, cfg), True), stats(run_engine(ins + oos, cfg), True)))

    cols = ["trades", "win%", "net%", "avg%", "pf", "max_dd%", "green_days%"]
    if m.options:
        cols += ["opt_trades", "opt_win%", "opt_net", "opt_pf", "rs_per_lot"]
    print(f"\n{'Strategy':32} {'set':4} " + " ".join(f"{c:>11}" for c in cols))
    for name, params, s_in, s_oos, s_all in sorted(results, key=lambda r: -r[3].get("net%", r[3].get("opt_net", -1e9))):
        for label, s in (("IN", s_in), ("OUT", s_oos), ("ALL", s_all)):
            print(f"{name if label == 'IN' else '':32} {label:4} " + " ".join(f"{str(s.get(c, '-')):>11}" for c in cols))
        print(f"{'':32}      params: {params}\n")
    return [(m.name, *r) for r in results]


def orb_detail() -> None:
    """Robustness of the NIFTY opening-range breakout: every variant, then month/side/exit splits."""
    set_market(MARKETS["nifty"])
    days = day_contexts(load_series("NIFTY", "NSE", MARKETS["nifty"]), "NIFTY")
    print(f"{'variant':34} {'trades':>6} {'win%':>5} {'net%':>7} {'pf':>5} {'opt_tr':>6} {'opt_win%':>8} {'opt_net':>8}")
    for mins, sm, rm in itertools.product([15, 30, 45], ["mid", "range"], [1.0, 1.5, 2.0, None]):
        s = stats(run(s_orb, days, minutes=mins, stop_mode=sm, r_mult=rm))
        label = f"{mins}min stop={sm} target={f'{rm}R' if rm else 'close'}"
        print(f"{label:34} {s['trades']:>6} {s['win%']:>5} {s['net%']:>7} {s['pf']:>5} {s.get('opt_trades', '-'):>6} "
              f"{s.get('opt_win%', '-'):>8} {s.get('opt_net', '-'):>8}")


if __name__ == "__main__":
    if "--orb-detail" in sys.argv:
        orb_detail()
    else:
        arg = next((a for a in sys.argv[1:] if not a.startswith("-")), "all")
        for key in (MARKETS if arg == "all" else [arg]):
            research(key)
