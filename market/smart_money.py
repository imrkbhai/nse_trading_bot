"""Smart Money Index: one 0-100 market-bias score from data the bot already collects.

Idea and weights adapted from the earlier nifty-institutional-intelligence prototype. The
weights are a rule of thumb, not fitted to outcomes. Each input is scored 0-100 (50 = neutral);
inputs that are unavailable are left out and the remaining weights are rescaled.
"""
from __future__ import annotations

from typing import Callable, List, Optional

WEIGHTS = {
    "fii_cash": 0.30,
    "dii_cash": 0.20,
    "pcr": 0.15,
    "vix": 0.10,
    "fii_futures": 0.15,
    "breadth": 0.10,
}
CASH_SCALE_CR = 100.0  # every ₹100 cr of net buying moves the score one point (±₹5,000 cr = 0/100)


def _clamp(v: float) -> float:
    return round(max(0.0, min(100.0, v)), 1)


def score_cash(net_cr: float) -> float:
    return _clamp(50 + net_cr / CASH_SCALE_CR)


def score_pcr(pcr: float) -> float:
    return _clamp(50 + (pcr - 1.0) * 50)


def score_vix(vix: float) -> float:
    return _clamp(100 - (vix - 12) * 4)


def label(score: float) -> str:
    if score >= 75:
        return "Strong Bullish"
    if score >= 60:
        return "Bullish"
    if score <= 25:
        return "Strong Bearish"
    if score <= 40:
        return "Bearish"
    return "Neutral"


def compute(inputs: dict) -> dict:
    """``inputs`` maps a WEIGHTS key to {"value", "score", "detail", "as_of"} or None."""
    parts, missing = [], []
    for key, weight in WEIGHTS.items():
        item = inputs.get(key)
        if not item or item.get("score") is None:
            missing.append(key)
            continue
        parts.append({"key": key, "weight": weight, **item})
    total_w = sum(p["weight"] for p in parts)
    if not parts or total_w < 0.5:
        return {"score": None, "label": "Not enough data", "parts": parts, "missing": missing}
    score = _clamp(sum(p["score"] * p["weight"] for p in parts) / total_w)
    for p in parts:
        p["effective_weight"] = round(p["weight"] / total_w, 3)
    return {"score": score, "label": label(score), "parts": parts, "missing": missing}


def gather(context: Callable[[], dict], participants: Callable[[], dict],
           heatmap: Callable[[], dict]) -> dict:
    """Collect the six inputs from the live services; a failing source only drops its inputs."""
    inputs: dict = {}
    errors: List[str] = []

    try:
        ctx = context() or {}
    except Exception as exc:
        ctx = {}
        errors.append(f"market context: {exc}")
    for row in ctx.get("fii_dii") or []:
        key = {"FII": "fii_cash", "DII": "dii_cash"}.get(row.get("category"))
        if key and row.get("net") is not None:
            inputs[key] = {"value": row["net"], "score": score_cash(row["net"]),
                           "detail": f"{row['category']} cash net ₹{row['net']:,.0f} cr", "as_of": row.get("date")}
    opts = ctx.get("options") or {}
    if opts.get("pcr") is not None:
        inputs["pcr"] = {"value": opts["pcr"], "score": score_pcr(opts["pcr"]),
                         "detail": f"NIFTY PCR {opts['pcr']:.2f}", "as_of": "live"}
    if opts.get("vix") is not None:
        inputs["vix"] = {"value": opts["vix"], "score": score_vix(opts["vix"]),
                         "detail": f"India VIX {opts['vix']:.2f}", "as_of": "live"}

    try:
        latest = (participants() or {}).get("latest") or {}
        fii = (latest.get("participants") or {}).get("FII") or {}
        pct: Optional[float] = fii.get("fut_idx_long_pct")
        if pct is not None:
            inputs["fii_futures"] = {"value": pct, "score": _clamp(pct),
                                     "detail": f"FII index futures {pct:.1f}% long", "as_of": latest.get("date")}
    except Exception as exc:
        errors.append(f"participant OI: {exc}")

    try:
        tiles = (heatmap() or {}).get("tiles") or []
        n50 = next((t for t in tiles if t.get("key") == "nifty50"), None)
        if n50 and (n50.get("advances") or 0) + (n50.get("declines") or 0) > 0:
            adv, dec = n50["advances"], n50["declines"]
            inputs["breadth"] = {"value": adv, "score": _clamp(adv / (adv + dec) * 100),
                                 "detail": f"NIFTY 50 breadth {adv} up / {dec} down", "as_of": "live"}
    except Exception as exc:
        errors.append(f"breadth: {exc}")

    out = compute(inputs)
    out["errors"] = errors + [f"{k}: {v}" for k, v in (ctx.get("errors") or {}).items() if k == "fii_dii"]
    return out
