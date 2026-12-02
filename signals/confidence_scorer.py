"""ICT/SMC-based confidence scorer."""
from typing import Dict


class ConfidenceScorer:
    # All 6 conditions weighted — all must align for high confidence
    WEIGHTS: Dict[str, float] = {
        "ifvg_active":  0.20,   # Active IFVG exists
        "ifvg_retest":  0.25,   # Price currently inside IFVG zone (retest)
        "liq_sweep":    0.15,   # Liquidity sweep (multi-bar)
        "order_block":  0.20,   # Inside demand/supply zone
        "vwap":         0.10,   # Session VWAP alignment
        "volume":       0.10,   # Volume spike
    }

    def calculate(self, scores: Dict[str, float]) -> float:
        weighted_sum = 0.0
        total_weight = 0.0
        for key, score in scores.items():
            weight = self.WEIGHTS.get(key, 0.0)
            weighted_sum += float(score) * weight
            total_weight += weight
        if total_weight == 0:
            return 0.0
        return round((weighted_sum / total_weight) * 100, 2)
