from __future__ import annotations
from dataclasses import dataclass, field


@dataclass
class WriterResult:
    supports: list = field(default_factory=list)
    resistances: list = field(default_factory=list)


class OptionWriterAnalyzer:
    def analyze(self, chain, top_n=5) -> WriterResult:
        supports = (chain.nlargest(top_n, "pe_oi")
                    [["strike", "pe_oi", "pe_change_oi"]].to_dict("records"))
        resistances = (chain.nlargest(top_n, "ce_oi")
                       [["strike", "ce_oi", "ce_change_oi"]].to_dict("records"))
        return WriterResult(supports, resistances)
