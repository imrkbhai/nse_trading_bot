"""Account-level risk and return analytics from daily P&L (Sharpe, Sortino, Calmar, drawdown).

The same measures a backtesting library such as Zipline reports for a strategy, computed here on the paper
account's day-by-day equity. They need a few weeks of days to mean anything, so each is None until there are
enough observations.
"""
from __future__ import annotations

import math
from typing import Dict, Optional, Sequence

TRADING_DAYS = 252
MIN_DAYS = 5


def _r(value: Optional[float], digits: int = 2) -> Optional[float]:
    return None if value is None or not math.isfinite(value) else round(value, digits)


def from_daily_pnl(daily_pnl: Sequence[float], capital: float,
                   risk_free_annual: float = 0.065) -> Dict[str, Optional[float]]:
    """daily_pnl: net rupee P&L per trading day in order (days with no trades may be omitted)."""
    pnl = [float(p) for p in daily_pnl]
    out: Dict[str, Optional[float]] = {k: None for k in (
        "days", "total_return_pct", "volatility_pct", "sharpe", "sortino", "calmar", "max_drawdown_pct",
        "best_day_pct", "worst_day_pct", "positive_days_pct")}
    out["days"] = len(pnl)
    if not pnl or capital <= 0:
        return out

    equity, returns, peak, max_dd = capital, [], capital, 0.0
    for p in pnl:
        returns.append(p / equity)
        equity += p
        peak = max(peak, equity)
        max_dd = max(max_dd, (peak - equity) / peak)
    out.update(
        total_return_pct=_r((equity / capital - 1) * 100), max_drawdown_pct=_r(-max_dd * 100),
        best_day_pct=_r(max(returns) * 100), worst_day_pct=_r(min(returns) * 100),
        positive_days_pct=_r(100.0 * sum(r > 0 for r in returns) / len(returns), 1))
    if len(returns) < MIN_DAYS:
        return out

    rf_daily = risk_free_annual / TRADING_DAYS
    excess = [r - rf_daily for r in returns]
    mean = sum(excess) / len(excess)
    sd = math.sqrt(sum((x - mean) ** 2 for x in excess) / (len(excess) - 1))
    downside = math.sqrt(sum(min(x, 0.0) ** 2 for x in excess) / len(excess))
    out["volatility_pct"] = _r(sd * math.sqrt(TRADING_DAYS) * 100)
    out["sharpe"] = _r(mean / sd * math.sqrt(TRADING_DAYS)) if sd > 0 else None
    out["sortino"] = _r(mean / downside * math.sqrt(TRADING_DAYS)) if downside > 0 else None
    annual_return = (equity / capital) ** (TRADING_DAYS / len(returns)) - 1
    out["calmar"] = _r(annual_return / max_dd) if max_dd > 0 else None
    return out
