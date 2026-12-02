"""Performance statistics for tracked signals (R-multiples first, points second)."""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime
from typing import Dict, Iterable, List, Optional

CONFIDENCE_BANDS = ((0, 60, "<60"), (60, 70, "60-70"), (70, 80, "70-80"), (80, 90, "80-90"), (90, 101, "90+"))


def _band(conf: Optional[float]) -> str:
    if conf is None:
        return "n/a"
    for lo, hi, name in CONFIDENCE_BANDS:
        if lo <= conf < hi:
            return name
    return "n/a"


def _summary(trades: List[dict]) -> Dict[str, object]:
    pnls = [t["pnl_pts"] for t in trades if t.get("pnl_pts") is not None]
    rs = [t["r_multiple"] for t in trades if t.get("r_multiple") is not None]
    wins = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p < 0]
    win_r = [r for r in rs if r > 0]
    loss_r = [r for r in rs if r < 0]
    gross_win = sum(win_r) if rs else sum(wins)
    gross_loss = abs(sum(loss_r) if rs else sum(losses))
    decided = len(wins) + len(losses)
    return {
        "trades": len(trades),
        "wins": len(wins),
        "losses": len(losses),
        "breakeven": len(pnls) - decided,
        "win_rate": round(100.0 * len(wins) / decided, 1) if decided else None,
        "total_pts": round(sum(pnls), 2),
        "total_r": round(sum(rs), 2) if rs else None,
        "avg_r": round(sum(rs) / len(rs), 3) if rs else None,
        "avg_win_r": round(sum(win_r) / len(win_r), 3) if win_r else None,
        "avg_loss_r": round(sum(loss_r) / len(loss_r), 3) if loss_r else None,
        "profit_factor": round(gross_win / gross_loss, 2) if gross_loss else None,
    }


def _group(trades: Iterable[dict], key) -> List[dict]:
    groups: Dict[str, List[dict]] = defaultdict(list)
    for t in trades:
        groups[key(t)].append(t)
    rows = [{"key": k, **_summary(v)} for k, v in groups.items()]
    rows.sort(key=lambda r: (-(r["trades"]), str(r["key"])))
    return rows


def compute(rows: List[dict], today: Optional[str] = None, daily_max_loss_r: float = 3.0) -> dict:
    """rows: SignalStore.query() results (any kind/status)."""
    entries = [r for r in rows if r.get("kind") == "ENTRY" and r.get("source") != "demo"]
    closed = [r for r in entries if r.get("status") == "CLOSED"]
    closed.sort(key=lambda r: r.get("exit_time") or r.get("time") or "")
    open_ = [r for r in entries if r.get("status") == "OPEN"]

    curve, cum_r, cum_pts, peak, max_dd = [], 0.0, 0.0, 0.0, 0.0
    streak = max_loss_streak = 0
    for t in closed:
        cum_r += t.get("r_multiple") or 0.0
        cum_pts += t.get("pnl_pts") or 0.0
        peak = max(peak, cum_r)
        max_dd = max(max_dd, peak - cum_r)
        curve.append({"time": t.get("exit_time") or t.get("time"), "cum_r": round(cum_r, 3),
                      "cum_pts": round(cum_pts, 2), "symbol": t.get("symbol")})
        pnl = t.get("pnl_pts")
        if pnl is not None and pnl < 0:
            streak += 1
            max_loss_streak = max(max_loss_streak, streak)
        elif pnl is not None and pnl > 0:
            streak = 0

    today = today or datetime.now().date().isoformat()
    today_closed = [t for t in closed if (t.get("exit_time") or t.get("time") or "")[:10] == today]
    today_r = round(sum(t.get("r_multiple") or 0.0 for t in today_closed), 2)
    remaining = round(daily_max_loss_r + min(today_r, 0.0), 2)

    def hour_key(t):
        return (t.get("time") or "")[11:13] + ":00"

    return {
        "summary": {**_summary(closed), "open": len(open_), "signals": len(entries),
                    "max_drawdown_r": round(max_dd, 2), "max_loss_streak": max_loss_streak},
        "equity_curve": curve,
        "by_source": _group(closed, lambda t: t.get("source") or "?"),
        "by_symbol": _group(closed, lambda t: t.get("symbol") or "?")[:20],
        "by_hour": sorted(_group(closed, hour_key), key=lambda r: r["key"]),
        "by_confidence": sorted(_group(closed, lambda t: _band(t.get("confidence"))), key=lambda r: r["key"]),
        "by_outcome": _group(closed, lambda t: t.get("outcome") or "?"),
        "risk": {
            "today": today,
            "today_closed": len(today_closed),
            "today_r": today_r,
            "open_trades": len(open_),
            "daily_max_loss_r": daily_max_loss_r,
            "remaining_r": remaining,
            "halt": remaining <= 0,
        },
    }
