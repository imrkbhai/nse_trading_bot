"""Analyst committee: a rule-based bull/bear debate on one signal.

Several narrow "analysts" each look at one aspect (signal quality, market tilt, regime, volatility, reward:risk,
timing, the strategy's own recent record) and vote for or against the trade's direction. The votes are weighed
into a 0-100 score and a TAKE / WATCH / SKIP verdict, with the bull and bear points listed. It needs no LLM and
only reads data the bot already has; it is a second opinion on a signal, not a forecast.
"""
from __future__ import annotations

from typing import Dict, List, Optional, Sequence

TAKE_AT = 65.0
SKIP_BELOW = 45.0


def direction(sig: dict) -> int:
    """+1 when the signal profits from the market rising, -1 when from it falling."""
    kind = str(sig.get("signal_type") or "")
    if kind == "BUY_PE":
        return -1
    if kind == "BUY_CE":
        return 1
    return -1 if str(sig.get("side") or sig.get("signal") or "BUY").upper() == "SELL" else 1


def _vote(analyst: str, stance: int, weight: float, note: str) -> dict:
    return {"analyst": analyst, "stance": stance, "weight": weight, "note": note}


def _minutes_into_day(sig: dict) -> Optional[int]:
    stamp = str(sig.get("time") or "")
    if len(stamp) < 16 or stamp[10] not in "T ":
        return None
    try:
        return int(stamp[11:13]) * 60 + int(stamp[14:16])
    except ValueError:
        return None


def _technical(sig: dict) -> dict:
    conf = sig.get("confidence")
    if conf is None:
        return _vote("Technical", 0, 2.0, "No confidence score on the signal")
    stance = 1 if conf >= 70 else (-1 if conf < 55 else 0)
    return _vote("Technical", stance, 2.0, f"Signal confidence {conf:.0f}/100")


def _market_tilt(d: int, ctx: Optional[dict]) -> dict:
    bias = (ctx or {}).get("bias")
    if not bias:
        return _vote("Market tilt", 0, 2.0, "Market context unavailable")
    aligned = bias["score"] * d
    stance = 1 if aligned >= 1 else (-1 if aligned <= -1 else 0)
    return _vote("Market tilt", stance, 2.0, f"{bias['label']} (score {bias['score']:+d}) vs a "
                                             f"{'long' if d > 0 else 'short'} bias trade")


def _regime(d: int, ctx: Optional[dict]) -> dict:
    reg = ((ctx or {}).get("nifty") or {}).get("regime")
    if not reg:
        return _vote("Regime", 0, 1.5, "NIFTY regime unavailable")
    name = reg.get("name", "")
    if name.startswith("trend"):
        up = name == "trend_up"
        stance = 1 if (up and d > 0) or (not up and d < 0) else -1
        return _vote("Regime", stance, 1.5, f"NIFTY {reg.get('label', name)}: "
                                            f"{'with' if stance > 0 else 'against'} the trend")
    return _vote("Regime", 0, 1.5, f"NIFTY {reg.get('label', name)}: no clear trend to lean on")


def _volatility(ctx: Optional[dict], vix_high: float) -> dict:
    vix = ((ctx or {}).get("options") or {}).get("vix")
    if vix is None:
        return _vote("Volatility", 0, 1.0, "India VIX unavailable")
    if vix > vix_high:
        return _vote("Volatility", -1, 1.0, f"India VIX {vix:.1f} is elevated: wider swings, stops get hit")
    return _vote("Volatility", 0, 1.0, f"India VIX {vix:.1f} is calm")


def _reward_risk(sig: dict, d: int) -> dict:
    entry = sig.get("entry", sig.get("price"))
    stop, target = sig.get("stop_loss"), sig.get("target")
    if not (entry and stop and target):
        return _vote("Reward:risk", -1, 2.0, "Missing stop or target, so reward:risk cannot be judged")
    risk, reward = (entry - stop) * d, (target - entry) * d
    if risk <= 0 or reward <= 0:
        return _vote("Reward:risk", -1, 2.0, "Stop or target is on the wrong side of the entry")
    ratio = reward / risk
    stance = 1 if ratio >= 2 else (-1 if ratio < 1.5 else 0)
    return _vote("Reward:risk", stance, 2.0, f"Reward:risk {ratio:.1f}R")


def _timing(sig: dict) -> dict:
    minutes = _minutes_into_day(sig)
    if minutes is None:
        return _vote("Timing", 0, 1.0, "Signal time unknown")
    if minutes < 9 * 60 + 30:
        return _vote("Timing", -1, 1.0, "First 15 minutes: spreads and whipsaws")
    if minutes >= 14 * 60 + 45:
        return _vote("Timing", -1, 1.0, "Late session: little time for the trade to work")
    return _vote("Timing", 0, 1.0, "Mid-session entry")


def _track_record(recent_rs: Optional[Sequence[float]]) -> dict:
    """Reflection: how this strategy's latest closed trades actually turned out."""
    rs = [r for r in (recent_rs or []) if r is not None]
    if len(rs) < 10:
        return _vote("Track record", 0, 1.5, f"Only {len(rs)} recent closed trades: no verdict")
    mean = sum(rs) / len(rs)
    stance = 1 if mean > 0.2 else (-1 if mean < 0 else 0)
    return _vote("Track record", stance, 1.5, f"Last {len(rs)} trades averaged {mean:+.2f}R")


def debate(sig: dict, ctx: Optional[dict] = None, recent_rs: Optional[Sequence[float]] = None,
           vix_high: float = 20.0) -> Dict[str, object]:
    """Run the committee on a signal dict (needs entry/price, stop_loss, target, confidence, time)."""
    d = direction(sig)
    votes: List[dict] = [_technical(sig), _market_tilt(d, ctx), _regime(d, ctx), _volatility(ctx, vix_high),
                         _reward_risk(sig, d), _timing(sig), _track_record(recent_rs)]
    total = sum(v["weight"] for v in votes)
    net = sum(v["stance"] * v["weight"] for v in votes) / total
    score = round((net + 1) / 2 * 100, 1)
    verdict = "TAKE" if score >= TAKE_AT else ("SKIP" if score < SKIP_BELOW else "WATCH")
    return {
        "score": score, "verdict": verdict, "direction": "long" if d > 0 else "short",
        "bull": [f"{v['analyst']}: {v['note']}" for v in votes if v["stance"] > 0],
        "bear": [f"{v['analyst']}: {v['note']}" for v in votes if v["stance"] < 0],
        "neutral": [f"{v['analyst']}: {v['note']}" for v in votes if v["stance"] == 0],
        "votes": votes,
    }
