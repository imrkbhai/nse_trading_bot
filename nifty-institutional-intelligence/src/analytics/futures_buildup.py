from __future__ import annotations
import pandas as pd


def classify(price_chg, oi_chg) -> str:
    if price_chg > 0 and oi_chg > 0:
        return "Long Build-up"
    if price_chg < 0 and oi_chg > 0:
        return "Short Build-up"
    if price_chg > 0 and oi_chg < 0:
        return "Short Covering"
    if price_chg < 0 and oi_chg < 0:
        return "Long Unwinding"
    return "Neutral"


class BuildupDetector:
    def detect(self, current, previous) -> pd.DataFrame:
        m = current.merge(previous, on="symbol", suffixes=("", "_prev"))
        m["price_chg"] = m["close"] - m["close_prev"]
        m["oi_chg"] = m["open_interest"] - m["open_interest_prev"]
        m["signal"] = m.apply(lambda r: classify(r["price_chg"], r["oi_chg"]), axis=1)
        m["strength"] = (m["price_chg"].abs() + m["oi_chg"].abs()).round(2)
        return m

    def top(self, df, signal, n=10) -> pd.DataFrame:
        return df[df["signal"] == signal].nlargest(n, "strength")
