from __future__ import annotations
from dataclasses import dataclass


@dataclass
class PCRResult:
    total_pcr: float
    total_ce_oi: int
    total_pe_oi: int
    interpretation: str


class PCRCalculator:
    def calculate(self, chain) -> PCRResult:
        ce = int(chain["ce_oi"].sum())
        pe = int(chain["pe_oi"].sum())
        pcr = round(pe / ce, 3) if ce else 0.0
        return PCRResult(pcr, ce, pe, self._interpret(pcr))

    @staticmethod
    def _interpret(pcr: float) -> str:
        if pcr >= 1.3:
            return "Bullish"
        if pcr <= 0.7:
            return "Bearish"
        return "Neutral"
