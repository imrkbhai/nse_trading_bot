from __future__ import annotations
from dataclasses import dataclass


@dataclass
class SmartMoneyResult:
    score: float
    label: str


class SmartMoneyIndex:
    def compute(self, fii_score, dii_score, pcr, vix,
                buildup_bias, breadth) -> SmartMoneyResult:
        parts = [
            fii_score * 0.30,
            dii_score * 0.20,
            self._pcr_to_score(pcr) * 0.15,
            self._vix_to_score(vix) * 0.10,
            buildup_bias * 0.15,
            breadth * 0.10,
        ]
        score = round(max(0.0, min(100.0, sum(parts))), 1)
        return SmartMoneyResult(score, self._label(score))

    @staticmethod
    def _pcr_to_score(pcr):
        return round(max(0.0, min(100.0, 50 + (pcr - 1.0) * 50)), 1)

    @staticmethod
    def _vix_to_score(vix):
        return round(max(0.0, min(100.0, 100 - (vix - 12) * 4)), 1)

    @staticmethod
    def _label(s):
        if s >= 75:
            return "Strong Bullish"
        if s >= 60:
            return "Bullish"
        if s <= 25:
            return "Strong Bearish"
        if s <= 40:
            return "Bearish"
        return "Neutral"
