from __future__ import annotations
from dataclasses import dataclass


@dataclass
class FlowResult:
    net_cash: float
    score: float
    bias: str


def _score(net: float) -> float:
    s = 50 + net / 100.0
    return round(max(0.0, min(100.0, s)), 1)


class FiiAnalyzer:
    category_key = "FII"

    def score(self, df) -> FlowResult:
        mask = df["category"].astype(str).str.contains(self.category_key, case=False, na=False)
        net = float(df.loc[mask, "net_value"].sum()) if mask.any() else 0.0
        sc = _score(net)
        bias = "Bullish" if sc > 55 else "Bearish" if sc < 45 else "Neutral"
        return FlowResult(net, sc, bias)
