from __future__ import annotations
from dataclasses import dataclass


@dataclass
class MaxPainResult:
    max_pain: float
    spot: float
    distance: float
    distance_pct: float


class MaxPainCalculator:
    def calculate(self, chain, spot=None) -> MaxPainResult:
        spot = spot if spot is not None else float(chain["underlying"].iloc[0])
        strikes = chain["strike"].tolist()
        pain = {}
        for expiry_strike in strikes:
            total = 0.0
            for _, r in chain.iterrows():
                if expiry_strike > r["strike"]:
                    total += (expiry_strike - r["strike"]) * r["ce_oi"]
                if expiry_strike < r["strike"]:
                    total += (r["strike"] - expiry_strike) * r["pe_oi"]
            pain[expiry_strike] = total
        mp = min(pain, key=pain.get)
        dist = round(abs(spot - mp), 2)
        return MaxPainResult(mp, spot, dist,
                             round(dist / spot * 100, 2) if spot else 0.0)
