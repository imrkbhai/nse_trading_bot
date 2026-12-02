"""Robustness checks on a signal's closed-trade history (R-multiples), in the spirit of Vibe-Trading's validation suite.

A backtest or a live record is one path through luck. These checks ask how much of the result could be
chance: bootstrap confidence on expectancy, a Monte Carlo of the trade order (drawdown / risk of ruin),
chronological stability across consecutive folds, tail risk per trade (VaR / ES) and the deepest drawdown
episodes. All figures are in R, so they are independent of position size. They describe the past only.
"""
from __future__ import annotations

from typing import Dict, List, Optional, Sequence

import numpy as np

MIN_TRADES = 30
DEFAULT_RUNS = 5000


def _max_drawdown(paths: np.ndarray) -> np.ndarray:
    """Largest peak-to-trough fall of each cumulative-R path (rows), starting from 0."""
    curve = np.concatenate([np.zeros((paths.shape[0], 1)), np.cumsum(paths, axis=1)], axis=1)
    peaks = np.maximum.accumulate(curve, axis=1)
    return (peaks - curve).max(axis=1)


def bootstrap_expectancy(rs: Sequence[float], runs: int = DEFAULT_RUNS, seed: int = 7) -> Dict[str, Optional[float]]:
    """95% interval of the mean R and of the win rate from resampling trades with replacement."""
    arr = np.asarray(rs, dtype=float)
    if arr.size == 0:
        return {"mean_r": None, "ci_low": None, "ci_high": None, "p_positive": None,
                "win_rate": None, "win_low": None, "win_high": None}
    rng = np.random.default_rng(seed)
    idx = rng.integers(0, arr.size, size=(runs, arr.size))
    sample = arr[idx]
    means = sample.mean(axis=1)
    wins = (sample > 0).mean(axis=1) * 100
    return {
        "mean_r": round(float(arr.mean()), 3),
        "ci_low": round(float(np.percentile(means, 2.5)), 3),
        "ci_high": round(float(np.percentile(means, 97.5)), 3),
        "p_positive": round(float((means > 0).mean()) * 100, 1),
        "win_rate": round(float((arr > 0).mean()) * 100, 1),
        "win_low": round(float(np.percentile(wins, 2.5)), 1),
        "win_high": round(float(np.percentile(wins, 97.5)), 1),
    }


def monte_carlo(rs: Sequence[float], horizon: Optional[int] = None, runs: int = DEFAULT_RUNS, seed: int = 7,
                ruin_r: float = 10.0) -> Dict[str, Optional[float]]:
    """Replay `horizon` future trades drawn from the history; report outcome and drawdown spread."""
    arr = np.asarray(rs, dtype=float)
    if arr.size == 0:
        return {"horizon": 0, "runs": 0}
    horizon = int(horizon or arr.size)
    rng = np.random.default_rng(seed)
    paths = arr[rng.integers(0, arr.size, size=(runs, horizon))]
    final = paths.sum(axis=1)
    dd = _max_drawdown(paths)
    return {
        "horizon": horizon, "runs": runs,
        "final_r_p5": round(float(np.percentile(final, 5)), 2),
        "final_r_median": round(float(np.percentile(final, 50)), 2),
        "final_r_p95": round(float(np.percentile(final, 95)), 2),
        "prob_loss": round(float((final < 0).mean()) * 100, 1),
        "max_dd_median": round(float(np.percentile(dd, 50)), 2),
        "max_dd_p95": round(float(np.percentile(dd, 95)), 2),
        "ruin_r": ruin_r,
        "prob_dd_exceeds_ruin": round(float((dd >= ruin_r).mean()) * 100, 1),
    }


def walk_forward(rs: Sequence[float], folds: int = 4) -> List[Dict[str, object]]:
    """Expectancy in consecutive time slices. A real edge should not live in one slice only."""
    arr = np.asarray(rs, dtype=float)
    if arr.size < folds * 3:
        return []
    out = []
    for i, chunk in enumerate(np.array_split(arr, folds), start=1):
        out.append({"fold": i, "trades": int(chunk.size), "mean_r": round(float(chunk.mean()), 3),
                    "win_rate": round(float((chunk > 0).mean()) * 100, 1), "total_r": round(float(chunk.sum()), 2)})
    return out


def tail_risk(rs: Sequence[float], level: float = 95.0) -> Dict[str, Optional[float]]:
    """Historical per-trade VaR and expected shortfall in R (positive numbers are losses)."""
    arr = np.asarray(rs, dtype=float)
    if arr.size == 0:
        return {"level": level, "var_r": None, "es_r": None, "worst_r": None}
    cutoff = np.percentile(arr, 100 - level)
    tail = arr[arr <= cutoff]
    return {"level": level, "var_r": round(float(-cutoff), 3), "es_r": round(float(-tail.mean()), 3),
            "worst_r": round(float(-arr.min()), 3)}


def drawdown_episodes(rs: Sequence[float], top: int = 5) -> List[Dict[str, object]]:
    """Deepest drawdowns of the cumulative-R curve: depth, trades peak->trough, and trades to recover."""
    curve = np.concatenate([[0.0], np.cumsum(np.asarray(rs, dtype=float))])
    episodes, peak_i, trough_i = [], 0, 0
    for i in range(1, len(curve)):
        if curve[i] >= curve[peak_i]:
            if trough_i > peak_i and curve[peak_i] - curve[trough_i] > 1e-12:
                episodes.append(_episode(curve, peak_i, trough_i, recovered_at=i))
            peak_i = trough_i = i
        elif curve[i] < curve[trough_i] or trough_i == peak_i:
            trough_i = i
    if trough_i > peak_i and curve[peak_i] - curve[trough_i] > 1e-12:
        episodes.append(_episode(curve, peak_i, trough_i, recovered_at=None))
    episodes.sort(key=lambda e: -e["depth_r"])
    return episodes[:top]


def _episode(curve: np.ndarray, peak_i: int, trough_i: int, recovered_at: Optional[int]) -> Dict[str, object]:
    return {"depth_r": round(float(curve[peak_i] - curve[trough_i]), 2), "peak_trade": peak_i,
            "trough_trade": trough_i, "trades_down": trough_i - peak_i,
            "trades_to_recover": None if recovered_at is None else recovered_at - trough_i,
            "recovered": recovered_at is not None}


def verdict(n: int, boot: Dict[str, Optional[float]], folds: List[Dict[str, object]],
            mc: Dict[str, Optional[float]]) -> Dict[str, str]:
    """A cautious one-line reading. 'Not proven' is the honest default for small samples."""
    if n < MIN_TRADES:
        return {"level": "insufficient", "text": f"Only {n} closed trades — need at least {MIN_TRADES} before any "
                                                  "conclusion. Treat every figure below as noise."}
    low, high = boot["ci_low"], boot["ci_high"]
    positive_folds = sum(1 for f in folds if f["mean_r"] > 0)
    if low is not None and low > 0 and (not folds or positive_folds >= len(folds) - 1):
        return {"level": "promising", "text": "Expectancy is positive even at the low end of the 95% interval and holds "
                                              "across time slices. Still verify on new trades before sizing up."}
    if high is not None and high < 0:
        return {"level": "negative", "text": "Expectancy is negative even at the high end of the 95% interval. "
                                             "Do not trade this setup as is."}
    return {"level": "unproven", "text": "The 95% interval for expectancy includes zero, so the edge is not proven "
                                         "yet. Collect more trades or tighten the rules."}


def analyze(rs: Sequence[float], runs: int = DEFAULT_RUNS, seed: int = 7, folds: int = 4) -> Dict[str, object]:
    rs = [float(r) for r in rs if r is not None and np.isfinite(r)]
    boot = bootstrap_expectancy(rs, runs, seed)
    wf = walk_forward(rs, folds)
    mc = monte_carlo(rs, runs=runs, seed=seed)
    return {"trades": len(rs), "bootstrap": boot, "monte_carlo": mc, "walk_forward": wf,
            "tail_risk": tail_risk(rs), "drawdowns": drawdown_episodes(rs), "verdict": verdict(len(rs), boot, wf, mc)}
