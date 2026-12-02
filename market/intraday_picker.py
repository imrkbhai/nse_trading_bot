"""NSE intraday stock picker, adapted from ZhuLinsen/daily_stock_analysis (MIT) StockTrendAnalyzer.

The 100-point score keeps that project's weights, mirrored for shorts:
  trend 30 (MA5/MA10/MA20 alignment) · bias vs MA5 20 (never chase > 5 %) · volume 15 (quiet pullback best,
  heavy move against you worst) · MA5/MA10 support 10 · MACD 15 (golden cross above zero best) · RSI 10.
Intraday trigger added for NSE: a BUY needs price above the 5-min VWAP and EMA 20 (SELL: below both);
a high score without the trigger is only WATCH. Volume is measured as *pace*: today's volume against the
10-day average scaled to the share of the session already traded.

All inputs come from one TradingView scanner request (daily + 5-min columns), so picks cost no Fyers calls.
"""
from __future__ import annotations

import logging
import threading
import time as _time
from dataclasses import dataclass, field
from datetime import datetime, time
from typing import Callable, Dict, List, Optional

import requests

from market.heatmap import tv_ticker
from market.india_market import IST

logger = logging.getLogger(__name__)

TV_SCAN_URL = "https://scanner.tradingview.com/india/scan"
COLUMNS = ["close", "open", "high", "low", "volume", "change", "SMA5", "SMA10", "SMA20", "SMA5[1]", "SMA20[1]",
           "RSI", "MACD.macd", "MACD.signal", "MACD.macd[1]", "MACD.signal[1]", "ATR", "average_volume_10d_calc",
           "VWAP|5", "EMA20|5", "RSI|5"]
CACHE_SECONDS = 60
BIAS_THRESHOLD = 5.0          # % above MA5: "do not chase"
SUPPORT_TOLERANCE = 0.02      # within 2 % of MA5 / MA10 counts as support
HEAVY, SHRINK = 1.5, 0.7      # volume pace thresholds
MIN_TURNOVER_CR = 20.0        # average daily turnover, crore rupees
SIGNAL_SCORE, WATCH_SCORE = 70, 60
SESSION_OPEN, SESSION_CLOSE = time(9, 15), time(15, 30)


def session_fraction(now: datetime) -> float:
    """Share of the NSE session already traded (1.0 outside market hours: compare full days)."""
    t = now.astimezone(IST).time()
    if t <= SESSION_OPEN or t >= SESSION_CLOSE:
        return 1.0
    mins = (t.hour * 60 + t.minute) - (SESSION_OPEN.hour * 60 + SESSION_OPEN.minute)
    return max(mins / 375.0, 0.05)


def _num(v) -> Optional[float]:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if f == f else None


@dataclass
class Pick:
    symbol: str
    name: str
    side: str                       # LONG | SHORT
    signal: str                     # BUY | SELL | WATCH
    score: int
    price: float
    change_pct: float
    trend: str
    bias_ma5: float
    volume_pace: float
    entry: float
    stop: float
    target: float
    reasons: List[str] = field(default_factory=list)
    risks: List[str] = field(default_factory=list)


def score_side(q: dict, side: int) -> tuple:
    """(score, trend label, reasons, risks) for side +1 (long) or -1 (short). q holds the scanner columns."""
    price, ma5, ma10, ma20 = q["close"], q["SMA5"], q["SMA10"], q["SMA20"]
    reasons, risks = [], []
    up = "bull" if side > 0 else "bear"

    # Trend (30): mirrored MA alignment; "strong" when the MA5-MA20 spread widened since yesterday and is > 5 %
    s5, s10, s20 = side * ma5, side * ma10, side * ma20
    spread = side * (ma5 - ma20) / ma20 * 100
    prev = side * (q["SMA5[1]"] - q["SMA20[1]"]) / q["SMA20[1]"] * 100 if q.get("SMA5[1]") and q.get("SMA20[1]") else spread
    if s5 > s10 > s20:
        trend, pts = (f"strong {up}", 30) if spread > prev and spread > 5 else (up, 26)
    elif s5 > s10:
        trend, pts = f"weak {up}", 18
    elif s5 < s10 < s20:
        trend, pts = "against", 4
    elif s5 < s10:
        trend, pts = "weak against", 8
    else:
        trend, pts = "sideways", 12
    score = pts
    if pts >= 26:
        reasons.append(f"MA5 {'>' if side > 0 else '<'} MA10 {'>' if side > 0 else '<'} MA20 ({trend})")
    elif pts <= 8:
        risks.append(f"Daily trend is against a {'long' if side > 0 else 'short'}")

    # Bias vs MA5 (20): prefer pullbacks to MA5, never chase a stretched move
    bias = side * (price - ma5) / ma5 * 100
    limit = BIAS_THRESHOLD * (1.5 if trend == f"strong {up}" else 1.0)
    if bias < 0:
        score += 20 if bias > -3 else 16 if bias > -5 else 8
        (reasons if bias > -5 else risks).append(f"{abs(bias):.1f}% {'below' if side > 0 else 'above'} MA5 "
                                                 f"({'pullback entry' if bias > -5 else 'may be breaking down'})")
    elif bias < 2:
        score += 18
        reasons.append(f"Close to MA5 ({bias:.1f}%) - good entry zone")
    elif bias < BIAS_THRESHOLD:
        score += 14
        reasons.append(f"{bias:.1f}% from MA5 - small size only")
    elif bias <= limit:
        score += 10
        reasons.append(f"Strong trend, {bias:.1f}% from MA5 - light position")
    else:
        score += 4
        risks.append(f"{bias:.1f}% stretched from MA5 - do not chase")

    # Volume (15): pace vs 10-day average; quiet pullback best, heavy move against you worst
    pace, chg = q["_pace"], side * q["change"]
    if pace >= HEAVY:
        pts = 12 if chg > 0 else 0
        (reasons if chg > 0 else risks).append(f"Volume {pace:.1f}x normal pace, price {'with' if chg > 0 else 'against'} you")
    elif pace <= SHRINK:
        pts = 6 if chg > 0 else 15
        if chg <= 0:
            reasons.append(f"Quiet pullback on low volume ({pace:.1f}x)")
    else:
        pts = 10
    score += pts

    # Support (10): price holding just above MA5 / MA10 (just below for shorts)
    for ma, label in ((ma5, "MA5"), (ma10, "MA10")):
        if 0 <= side * (price - ma) / ma <= SUPPORT_TOLERANCE:
            score += 5
            reasons.append(f"Holding {label} {'support' if side > 0 else 'resistance'}")

    # MACD (15)
    dif, dea, dif1, dea1 = (side * q[k] for k in ("MACD.macd", "MACD.signal", "MACD.macd[1]", "MACD.signal[1]"))
    golden, death = dif1 <= dea1 and dif > dea, dif1 >= dea1 and dif < dea
    if golden and dif > 0:
        pts, note = 15, "MACD cross above zero (strongest)"
    elif dif1 <= 0 < dif:
        pts, note = 10, "MACD crossed the zero line"
    elif golden:
        pts, note = 12, "MACD crossover"
    elif death or (dif1 >= 0 > dif):
        pts, note = 0, "MACD turned against"
    elif dif > 0 and dea > 0:
        pts, note = 8, "MACD supportive"
    elif dif < 0 and dea < 0:
        pts, note = 2, "MACD against"
    else:
        pts, note = 5, ""
    score += pts
    if note:
        (reasons if pts >= 8 else risks).append(note)

    # RSI (10): oversold best for longs (overbought for shorts), stretched worst
    rsi = q["RSI"] if side > 0 else 100 - q["RSI"]
    if rsi > 70:
        pts = 0
        risks.append(f"RSI {q['RSI']:.0f} {'overbought' if side > 0 else 'oversold'}")
    elif rsi > 60:
        pts = 8
    elif rsi >= 40:
        pts = 5
    elif rsi >= 30:
        pts = 3
    else:
        pts = 10
        reasons.append(f"RSI {q['RSI']:.0f} - rebound zone")
    score += pts
    return score, trend, reasons, risks


def evaluate(symbol: str, name: str, q: dict) -> Optional[Pick]:
    """Best side for one stock, or None when neither side reaches WATCH."""
    best = None
    for side in (1, -1):
        score, trend, reasons, risks = score_side(q, side)
        if score < WATCH_SCORE:
            continue
        vwap, ema = q.get("VWAP|5"), q.get("EMA20|5")
        triggered = vwap is not None and ema is not None and side * (q["close"] - vwap) > 0 and side * (q["close"] - ema) > 0
        trend_ok = trend.endswith("bull") if side > 0 else trend.endswith("bear")
        if score >= SIGNAL_SCORE and trend_ok and triggered:
            signal = "BUY" if side > 0 else "SELL"
        else:
            signal = "WATCH"
            if not triggered:
                risks = risks + [f"Wait: price must be {'above' if side > 0 else 'below'} 5-min VWAP and EMA 20"]
        price, atr = q["close"], q.get("ATR") or q["close"] * 0.02
        # Stop beyond the 5-min VWAP or 0.35 daily ATR, whichever is further; target 2R
        anchor = vwap if vwap else price - side * 0.35 * atr
        stop = min(anchor, price - 0.35 * atr) if side > 0 else max(anchor, price + 0.35 * atr)
        risk = abs(price - stop)
        pick = Pick(symbol, name, "LONG" if side > 0 else "SHORT", signal, int(score), round(price, 2),
                    round(q["change"], 2), trend, round(side * (price - q["SMA5"]) / q["SMA5"] * 100, 2),
                    round(q["_pace"], 2), round(price, 2), round(stop, 2), round(price + side * 2 * risk, 2),
                    reasons, risks)
        rank = (pick.signal != "WATCH", pick.score)
        if best is None or rank > (best.signal != "WATCH", best.score):
            best = pick
    return best


def fetch_quotes(tickers: List[str], post: Callable = requests.post) -> Dict[str, dict]:
    resp = post(TV_SCAN_URL, json={"symbols": {"tickers": tickers, "query": {"types": []}}, "columns": COLUMNS}, timeout=20)
    resp.raise_for_status()
    return {row["s"]: dict(zip(COLUMNS, row["d"])) for row in resp.json().get("data") or []}


def build_picks(universe: List[dict], quotes: Dict[str, dict], now: datetime, limit: int = 15) -> dict:
    frac = session_fraction(now)
    longs, shorts, scanned = [], [], 0
    for m in universe:
        raw = quotes.get(tv_ticker(m["symbol"]))
        if not raw:
            continue
        q = {k: _num(v) for k, v in raw.items()}
        need = ("close", "change", "SMA5", "SMA10", "SMA20", "RSI", "MACD.macd", "MACD.signal",
                "MACD.macd[1]", "MACD.signal[1]", "average_volume_10d_calc")
        if any(q.get(k) is None for k in need) or q["close"] <= 0:
            continue
        if q["average_volume_10d_calc"] * q["close"] / 1e7 < MIN_TURNOVER_CR:
            continue
        scanned += 1
        q["_pace"] = (q.get("volume") or 0) / (q["average_volume_10d_calc"] * frac) if q["average_volume_10d_calc"] else 0.0
        pick = evaluate(m["symbol"], m["name"], q)
        if pick:
            (longs if pick.side == "LONG" else shorts).append(pick)
    order = lambda p: (p.signal == "WATCH", -p.score, -p.volume_pace)
    longs.sort(key=order)
    shorts.sort(key=order)
    return {"longs": [p.__dict__ for p in longs[:limit]], "shorts": [p.__dict__ for p in shorts[:limit]],
            "scanned": scanned, "signals": sum(p.signal != "WATCH" for p in longs + shorts)}


class IntradayPicker:
    def __init__(self, universe: Callable[[], List[dict]], market_open: Callable[[], bool],
                 fetch: Callable = fetch_quotes):
        self._universe = universe
        self._market_open = market_open
        self._fetch = fetch
        self._lock = threading.Lock()
        self._result: Optional[dict] = None
        self._at = 0.0

    def snapshot(self) -> dict:
        with self._lock:
            if self._result and _time.monotonic() - self._at < CACHE_SECONDS:
                return self._result
            try:
                universe = self._universe()
                now = datetime.now(IST)
                quotes = self._fetch(sorted({tv_ticker(m["symbol"]) for m in universe}))
                result = dict(build_picks(universe, quotes, now), status="ok", message="",
                              updated=now.isoformat(), market_open=bool(self._market_open()))
            except Exception as exc:
                logger.warning("Intraday picks failed: %s", exc)
                if self._result:
                    return dict(self._result, status="stale", message=f"Live update failed: {exc}")
                return {"status": "error", "message": f"Intraday picks unavailable: {exc}", "longs": [], "shorts": []}
            self._result, self._at = result, _time.monotonic()
            return result
