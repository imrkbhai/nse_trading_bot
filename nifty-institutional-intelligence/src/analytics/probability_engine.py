from __future__ import annotations
from dataclasses import dataclass


@dataclass
class ProbabilityResult:
    bullish: float
    neutral: float
    bearish: float
    confidence: str


class ProbabilityEngine:
    def estimate(self, smart_money_score, vix) -> ProbabilityResult:
        bull = smart_money_score
        bear = 100 - smart_money_score
        neutral = max(0.0, 40 - abs(smart_money_score - 50))
        total = bull + bear + neutral
        b = round(bull / total * 100, 1)
        n = round(neutral / total * 100, 1)
        r = round(100 - b - n, 1)
        deviation = abs(smart_money_score - 50)
        if deviation >= 30 and vix < 15:
            conf = "High"
        elif deviation < 10 or vix > 22:
            conf = "Low"
        else:
            conf = "Medium"
        return ProbabilityResult(b, n, r, conf)
