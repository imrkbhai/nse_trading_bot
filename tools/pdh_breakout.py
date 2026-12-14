"""Previous-day-high (PDH) breakout for stocks, long only.

Rules:
1. Trend filter: the breakout candle closes above the 20 SMA of both the 15-min and 1-hour charts
   (last completed bars of each, so nothing repaints). Otherwise that setup is rejected.
2. Trigger: a 5-min candle closes above the previous day's high. A buy-stop goes one tick above that
   candle's high and fills when a later candle trades through it (at the open if it gaps over).
3. Stop: the day's low (LOD) when the breakout candle closes.
4. Size: lose at most ``risk_pct`` (1 %) of capital at the stop; notional capped at capital x leverage.
5. Exits: half at 1R and the stop on the rest moves to entry; the rest exits on a 5-min close below
   VWAP (trail="vwap") or holds (trail="time"); anything still open goes at 15:00.

One trade per stock per day. All frames are 5-min OHLCV with a naive IST index (pine_port.to_ist_naive).
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta
from typing import List, Optional

import pandas as pd

from strategies.pine_port import session_vwap

BAR = timedelta(minutes=5)


@dataclass
class PdhParams:
    capital: float = 100_000.0
    risk_pct: float = 1.0
    max_leverage: float = 1.0       # notional cap = capital x this (1 = no leverage)
    sma_len: int = 20
    trail: str = "vwap"             # "vwap" | "time"
    stop_mode: str = "lod"          # "lod" (day's low, the rule) | "candle" (breakout candle's low)
    last_entry: time = time(14, 30)
    flat_at: time = time(15, 0)
    tick: float = 0.05
    cost_pct: float = 0.05          # round trip, % of the position's entry value

    @classmethod
    def from_config(cls, cfg=None, **overrides) -> "PdhParams":
        if cfg is None:
            from config import Config
            cfg = Config()
        p = cls(capital=cfg.RISK_CAPITAL, risk_pct=cfg.RISK_PER_TRADE_PCT,
                max_leverage=getattr(cfg, "PDH_MAX_LEVERAGE", 1.0), trail=getattr(cfg, "PDH_TRAIL", "vwap"))
        for k, v in overrides.items():
            setattr(p, k, v)
        return p


@dataclass
class Setup:
    breakout_time: datetime     # breakout candle start
    trigger: float              # buy-stop price
    stop: float                 # day's low
    target: float               # 1R
    qty: int
    pdh: float
    sma15: float
    sma60: float
    reasons: List[str] = field(default_factory=list)


@dataclass
class Trade:
    setup: Setup
    entry_time: datetime
    entry: float
    cost_pct: float = 0.0
    exits: List[tuple] = field(default_factory=list)   # (time, qty, price, reason)
    t1_hit: bool = False

    @property
    def pnl(self) -> float:
        gross = sum(q * (px - self.entry) for _, q, px, _ in self.exits)
        return gross - self.setup.qty * abs(self.entry) * self.cost_pct / 100.0

    @property
    def risk(self) -> float:
        return self.setup.qty * (self.entry - self.setup.stop)

    @property
    def outcome(self) -> str:
        last = self.exits[-1][3] if self.exits else "open"
        return f"T1 + {last}" if self.t1_hit and last != "T1" else last


def htf_sma(df: pd.DataFrame, minutes: int, n: int = 20) -> pd.Series:
    """SMA(n) of completed ``minutes`` bars (NSE bars start 09:15), as known at each 5-min bar's close."""
    htf = df["close"].resample(f"{minutes}min", offset="15min", label="left", closed="left").last().dropna()
    sma = htf.rolling(n).mean().dropna()
    avail = pd.DataFrame({"t": sma.index + pd.Timedelta(minutes=minutes), "sma": sma.to_numpy()})
    left = pd.DataFrame({"t": df.index + BAR})
    merged = pd.merge_asof(left, avail, on="t", direction="backward")
    return pd.Series(merged["sma"].to_numpy(), index=df.index)


def _size(p: PdhParams, trigger: float, stop: float) -> int:
    risk = trigger - stop
    if risk <= 0:
        return 0
    by_risk = math.floor(p.capital * p.risk_pct / 100.0 / risk)
    # abs(): the PDL backtest runs these rules on negated prices (a mirrored short).
    by_cash = math.floor(p.capital * p.max_leverage / abs(trigger))
    return max(0, min(by_risk, by_cash))


def scan(df: pd.DataFrame, p: Optional[PdhParams] = None) -> tuple[List[Setup], List[Trade], int]:
    """Walk the bars: (setups armed, trades taken, setups rejected by the trend filter)."""
    p = p or PdhParams()
    if df is None or df.empty:
        return [], [], 0
    sma15, sma60 = htf_sma(df, 15, p.sma_len), htf_sma(df, 60, p.sma_len)
    vwap = session_vwap(df)
    days = sorted(set(df.index.date))
    setups: List[Setup] = []
    trades: List[Trade] = []
    rejected = 0
    for k in range(1, len(days)):
        prev = df[df.index.date == days[k - 1]]
        day = df[df.index.date == days[k]]
        pdh = float(prev["high"].max())
        armed: Optional[Setup] = None
        trade: Optional[Trade] = None
        prev_close = None
        lod = math.inf
        for ts, bar in day.iterrows():
            o, h, l, c = (float(bar[x]) for x in ("open", "high", "low", "close"))
            lod = min(lod, l)
            t = ts.time()
            if trade is not None:
                if trade.exits and sum(q for _, q, _, _ in trade.exits) >= armed.qty:
                    break
                left = armed.qty - sum(q for _, q, _, _ in trade.exits)
                sl = trade.entry if trade.t1_hit else armed.stop
                if t >= p.flat_at:
                    trade.exits.append((ts.to_pydatetime(), left, o, "15:00"))
                elif l <= sl:
                    trade.exits.append((ts.to_pydatetime(), left, min(o, sl), "BE" if trade.t1_hit else "SL"))
                else:
                    if not trade.t1_hit and h >= armed.target:
                        trade.t1_hit = True
                        half = armed.qty // 2 or armed.qty
                        trade.exits.append((ts.to_pydatetime(), half, armed.target, "T1"))
                        left -= half
                    if left > 0 and trade.t1_hit and p.trail == "vwap" and c < float(vwap[ts]):
                        trade.exits.append(((ts + BAR).to_pydatetime(), left, c, "VWAP"))
                continue
            if armed is not None:
                if t > p.last_entry or (l <= armed.stop and h < armed.trigger):
                    armed = None          # window closed, or the stop broke before the order filled
                elif h >= armed.trigger:
                    fill = max(o, armed.trigger)
                    trade = Trade(armed, ts.to_pydatetime(), round(fill, 2), p.cost_pct)
                    trades.append(trade)
                    if l <= armed.stop:   # same candle went both ways: count the stop
                        trade.exits.append((ts.to_pydatetime(), armed.qty, armed.stop, "SL"))
                prev_close = c
                continue
            crossed = c > pdh and (prev_close is None or prev_close <= pdh)
            prev_close = c
            if not crossed or (ts + BAR).time() > p.last_entry:
                continue
            s15, s60 = float(sma15[ts]), float(sma60[ts])
            if not (c > s15 and c > s60):     # NaN compares False too: not enough history
                rejected += 1
                continue
            trigger = round(h + p.tick, 2)
            stop = round(lod if p.stop_mode == "lod" else l, 2)
            qty = _size(p, trigger, stop)
            if qty < 1:
                rejected += 1
                continue
            risk = trigger - stop
            armed = Setup(ts.to_pydatetime(), trigger, stop, round(trigger + risk, 2), qty, round(pdh, 2),
                          round(s15, 2), round(s60, 2))
            armed.reasons = [
                f"Closed {c:.2f} above PDH {pdh:.2f}",
                f"Above 20 SMA 15m {s15:.2f} and 1h {s60:.2f}",
                f"Buy-stop {trigger:.2f}, SL {'day low' if p.stop_mode == 'lod' else 'candle low'} {stop:.2f}, "
                f"T1 (1R) {armed.target:.2f}",
                f"Qty {qty} risks ₹{qty * risk:,.0f} ({qty * risk / p.capital * 100:.2f}% of ₹{p.capital:,.0f})",
            ]
            setups.append(armed)
        if trade is not None:
            done = sum(q for _, q, _, _ in trade.exits)
            if done < armed.qty:     # data ended before 15:00
                last_ts = day.index[-1]
                trade.exits.append(((last_ts + BAR).to_pydatetime(), armed.qty - done,
                                    float(day["close"].iloc[-1]), "close"))
    return setups, trades, rejected


def signals(df: pd.DataFrame, rr: float = 2.0, orb_minutes: int = 15) -> list:
    """The scanner-style signals the bot used to emit for PDH breakouts (rr and orb_minutes unused)."""
    from strategies.pine_port import StrategySignal, bar_duration
    dur = bar_duration(df)
    setups, _, _ = scan(df, PdhParams.from_config())
    out = []
    for s in setups:
        ts = pd.Timestamp(s.breakout_time)
        out.append(StrategySignal(s.breakout_time, (ts + dur).to_pydatetime(), "pdh", "BUY", s.trigger,
                                  s.stop, s.target, 70.0, list(s.reasons)))
    return out
