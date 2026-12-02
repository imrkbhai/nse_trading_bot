"""Opening-gap option dip-buy, evaluated in paper mode only (no orders are placed).

Gap up -> PE, gap down -> CE.  With P = option's previous close, O = its 09:15 open and
G = |P - O|, a limit buy sits at L = P - 0.7*G - 20 (tick-rounded down) from 09:15.
A fill exits at +GAP_TARGET_PCT / -GAP_SL_PCT or at 09:20, whichever comes first.
"""
from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, time
from pathlib import Path
from typing import List, Optional, Tuple

import pandas as pd

from fno.contracts import parse_expiries, select_contracts
from fno.replay import SPOT_SYMBOL, ReplayError, _call, day_candles, prev_close

TICK = 0.05
OPEN_BAR = time(9, 15)
EXIT_AT = time(9, 20)
KILL_FILE = Path(__file__).resolve().parent.parent / "KILL"

Leg = Tuple[str, float, float]   # (symbol, previous close P, 09:15 open O)


def tick_down(x: float) -> float:
    return round(math.floor(round(x / TICK, 6)) * TICK, 2)


def tick_up(x: float) -> float:
    return round(math.ceil(round(x / TICK, 6)) * TICK, 2)


def _cfg(config, name: str, default):
    return type(default)(getattr(config, name, default))


@dataclass
class GapPlan:
    date: str
    index_prev_close: float
    index_open: float
    gap_pts: float
    direction: str                 # UP | DOWN
    side: str = ""                 # CE | PE
    symbol: str = ""
    prev_close: float = 0.0        # P
    open: float = 0.0              # O
    g: float = 0.0                 # |P - O|
    l_low: float = 0.0             # limit buy
    l_high: float = 0.0            # breakout / target reference only
    l_high_unrealistic: bool = False
    drop_pct: float = 0.0          # fall from O needed to fill
    lots: int = 0
    qty: int = 0
    tradable: bool = False
    skip_reason: str = ""
    warnings: List[str] = field(default_factory=list)
    status: str = ""               # SKIPPED | ORDER_OPEN | IN_POSITION | NOT_FILLED | TARGET | STOP | TIME_EXIT
    fill_time: str = ""
    fill_price: float = 0.0
    target: float = 0.0
    stop: float = 0.0
    last_price: float = 0.0
    exit_time: str = ""
    exit_price: float = 0.0
    pnl_pts: float = 0.0
    pnl_rupees: float = 0.0


def build_plan(day: date, index_prev_close: float, index_open: float, ce: Leg, pe: Leg,
               config, killed: bool = False) -> GapPlan:
    gap = index_open - index_prev_close
    plan = GapPlan(day.isoformat(), index_prev_close, index_open, round(gap, 2), "UP" if gap > 0 else "DOWN")
    plan.side = "PE" if gap > 0 else "CE"
    plan.symbol, p, o = pe if gap > 0 else ce
    plan.prev_close, plan.open = p, o
    plan.g = round(abs(p - o), 2)
    plan.l_low = tick_down(p - 0.7 * plan.g - 20)
    plan.l_high = tick_up(p + 0.7 * plan.g + 20)
    plan.l_high_unrealistic = plan.l_high > o * 1.3
    plan.drop_pct = round((o - plan.l_low) / o * 100, 2) if o else 0.0
    tp, sl = _cfg(config, "GAP_TARGET_PCT", 20.0), _cfg(config, "GAP_SL_PCT", 15.0)
    plan.target, plan.stop = tick_up(plan.l_low * (1 + tp / 100)), tick_down(plan.l_low * (1 - sl / 100))

    def skip(reason: str) -> GapPlan:
        plan.skip_reason, plan.status = reason, "SKIPPED"
        return plan

    if killed:
        return skip("KILL file present — strategy stopped")
    min_pts = _cfg(config, "GAP_MIN_POINTS", 30.0)
    if abs(gap) < min_pts:
        return skip(f"Gap {gap:+.2f} pts is under the {min_pts:.0f}-pt minimum")
    ce_dir, pe_dir = ce[2] - ce[1], pe[2] - pe[1]
    if (gap > 0 and not (ce_dir > 0 and pe_dir < 0)) or (gap < 0 and not (ce_dir < 0 and pe_dir > 0)):
        return skip("Option opens contradict the index gap — previous close may be stale")
    if plan.l_low <= 0:
        return skip(f"L = {plan.l_low:.2f} ≤ 0")
    if plan.l_low >= o:
        return skip(f"L = {plan.l_low:.2f} ≥ open {o:.2f} — would fill at once, not a dip-buy")
    if plan.drop_pct >= _cfg(config, "GAP_DROP_WARN_PCT", 25.0):
        plan.warnings.append(f"Needs a {plan.drop_pct:.1f}% drop from the open — unlikely to fill")

    lot = _cfg(config, "GAP_LOT_SIZE", 65)
    by_capital = math.floor(_cfg(config, "GAP_MAX_CAPITAL", 50000.0) / (plan.l_low * lot))
    by_loss = math.floor(_cfg(config, "GAP_MAX_DAILY_LOSS", 5000.0) / ((plan.l_low - plan.stop) * lot))
    plan.lots = max(0, min(by_capital, by_loss))
    plan.qty = plan.lots * lot
    if plan.lots < 1:
        return skip("Max capital / max daily loss allow 0 lots")
    plan.tradable = True
    plan.status = "ORDER_OPEN"
    return plan


def simulate(plan: GapPlan, bars: pd.DataFrame, config, session_over: bool = True) -> GapPlan:
    """Walk 1-minute bars (IST index) from 09:15 to 09:20 against the limit order."""
    if not plan.tradable:
        return plan
    tp, sl = _cfg(config, "GAP_TARGET_PCT", 20.0), _cfg(config, "GAP_SL_PCT", 15.0)
    window = bars[(bars.index.time >= OPEN_BAR) & (bars.index.time < EXIT_AT)]

    def close_out(hm: str, price: float, status: str) -> GapPlan:
        plan.exit_time, plan.exit_price, plan.status = hm, round(price, 2), status
        plan.pnl_pts = round(price - plan.fill_price, 2)
        plan.pnl_rupees = round(plan.pnl_pts * plan.qty, 2)
        return plan

    for ts, bar in window.iterrows():
        hm = ts.strftime("%H:%M")
        plan.last_price = float(bar["close"])
        if not plan.fill_time:
            if bar["low"] > plan.l_low:
                continue
            plan.fill_time, plan.fill_price = hm, min(float(bar["open"]), plan.l_low)
            plan.target = tick_up(plan.fill_price * (1 + tp / 100))
            plan.stop = tick_down(plan.fill_price * (1 - sl / 100))
            plan.status = "IN_POSITION"
            # Price crossed L on the way down, so a low through the stop or a close beyond the
            # target in the fill bar happened after the fill.
            if bar["low"] <= plan.stop:
                return close_out(hm, plan.stop, "STOP")
            if bar["close"] >= plan.target:
                return close_out(hm, plan.target, "TARGET")
            continue
        if bar["low"] <= plan.stop:
            return close_out(hm, min(float(bar["open"]), plan.stop), "STOP")
        if bar["high"] >= plan.target:
            return close_out(hm, plan.target, "TARGET")

    if session_over:
        if plan.fill_time:
            return close_out(EXIT_AT.strftime("%H:%M"), plan.last_price, "TIME_EXIT")
        plan.status = "NOT_FILLED"
    return plan


def _ist(df: Optional[pd.DataFrame]) -> Optional[pd.DataFrame]:
    if df is None or df.empty:
        return None
    df = df.copy()
    df.index = df.index.tz_localize("UTC").tz_convert("Asia/Kolkata")
    return df


def run_gap_day(fyers, config, day: date, now: Optional[datetime] = None) -> dict:
    """Evaluate the gap strategy for ``day``; ``now`` (IST) marks a session still in progress."""
    index_bars = _ist(day_candles(fyers, SPOT_SYMBOL, day, "1"))
    if index_bars is None:
        if now is not None:
            return {"date": day.isoformat(), "status": "WAITING", "message": "Waiting for the 09:15 open"}
        raise ReplayError(f"No NIFTY candles for {day} (holiday or weekend?)")
    index_prev = prev_close(fyers, SPOT_SYMBOL, day)
    if index_prev is None:
        raise ReplayError(f"No NIFTY previous close before {day}")
    index_open = float(index_bars["open"].iloc[0])

    chain = _call(fyers.optionchain, {"symbol": SPOT_SYMBOL, "strikecount": 1, "timestamp": ""})
    if chain.get("s") != "ok":
        raise ReplayError(chain.get("message") or "Fyers option chain failed")
    c = select_contracts(parse_expiries(chain["data"]), day, index_open)

    legs, bars = {}, {}
    for side, sym in (("CE", c.ce), ("PE", c.pe)):
        p = prev_close(fyers, sym, day)
        b = _ist(day_candles(fyers, sym, day, "1"))
        if p is None or b is None:
            raise ReplayError(f"No previous close or 09:15 candles for {sym}")
        legs[side], bars[side] = (sym, p, float(b["open"].iloc[0])), b

    killed = now is not None and KILL_FILE.exists()
    plan = build_plan(day, index_prev, index_open, legs["CE"], legs["PE"], config, killed)
    session_over = now is None or now.time() >= EXIT_AT
    return asdict(simulate(plan, bars[plan.side], config, session_over))
