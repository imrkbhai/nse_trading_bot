from __future__ import annotations
from dataclasses import dataclass
from src.analytics import PCRCalculator, MaxPainCalculator, SmartMoneyIndex
from src.analytics.fii_analysis import FiiAnalyzer
from src.analytics.dii_analysis import DiiAnalyzer
from src.analytics.probability_engine import ProbabilityEngine
from src.analytics.option_writer import OptionWriterAnalyzer


@dataclass
class Report:
    pcr: dict
    max_pain: dict
    fii: dict
    dii: dict
    smart_money: dict
    probability: dict


class AnalyticsEngine:
    def __init__(self):
        self.pcr = PCRCalculator()
        self.mp = MaxPainCalculator()
        self.fii = FiiAnalyzer()
        self.dii = DiiAnalyzer()
        self.sm = SmartMoneyIndex()
        self.prob = ProbabilityEngine()
        self.writer = OptionWriterAnalyzer()

    def run(self, chain, fii_dii, vix=0.0) -> Report:
        pcr = self.pcr.calculate(chain)
        mp = self.mp.calculate(chain)
        fii = self.fii.score(fii_dii)
        dii = self.dii.score(fii_dii)
        sm = self.sm.compute(fii.score, dii.score, pcr.total_pcr, vix, 50, 50)
        prob = self.prob.estimate(sm.score, vix)
        return Report(
            pcr={"total_pcr": pcr.total_pcr},
            max_pain={"max_pain": mp.max_pain, "spot": mp.spot},
            fii={"score": fii.score}, dii={"score": dii.score},
            smart_money={"score": sm.score, "label": sm.label},
            probability={"bullish": prob.bullish, "neutral": prob.neutral,
                         "bearish": prob.bearish, "confidence": prob.confidence},
        )
