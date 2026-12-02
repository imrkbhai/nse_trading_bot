from __future__ import annotations
from datetime import date
from src.analytics.engine import AnalyticsEngine
from src.database import Repository
from src.utils.logger import get_logger

logger = get_logger("pipeline")


class AnalyticsPipeline:
    def __init__(self, repo=None):
        self.repo = repo or Repository()
        self.engine = AnalyticsEngine()

    def run(self, trade_date: date, symbol: str = "NIFTY") -> None:
        chain = self.repo.option_chain_on(symbol, trade_date)
        fii_dii = self._load_fii_dii(trade_date)
        vix = self._load_vix(trade_date)

        if chain.empty or fii_dii.empty:
            logger.warning("Missing chain/FII-DII for %s; skipping.", trade_date)
            return

        report = self.engine.run(chain, fii_dii, vix=vix)
        sm, prob = report.smart_money, report.probability
        bias = ("Bullish" if sm["score"] >= 60
                else "Bearish" if sm["score"] <= 40 else "Neutral")

        summary = {
            "spot": report.max_pain["spot"],
            "total_pcr": report.pcr["total_pcr"],
            "max_pain": report.max_pain["max_pain"],
            "fii_score": report.fii["score"],
            "dii_score": report.dii["score"],
            "smart_money_score": sm["score"],
            "smart_money_label": sm["label"],
            "market_bias": bias,
            "prob_bullish": prob["bullish"],
            "prob_neutral": prob["neutral"],
            "prob_bearish": prob["bearish"],
            "confidence": prob["confidence"],
            "vix": vix,
            "expected_high": report.max_pain["spot"] * 1.01,
            "expected_low": report.max_pain["spot"] * 0.99,
            "next_day_return_pct": None,
        }
        self.repo.save_daily_summary(summary, symbol, trade_date)
        logger.info("Summary saved: bias=%s smart_money=%.0f", bias, sm["score"])

    def _load_fii_dii(self, trade_date):
        with self.repo._db.connect() as conn:
            return conn.execute(
                "SELECT category, buy_value, sell_value, net_value "
                "FROM fii_dii_cash WHERE trade_date=?;", [trade_date]).df()

    def _load_vix(self, trade_date):
        with self.repo._db.connect() as conn:
            res = conn.execute(
                "SELECT close FROM vix WHERE trade_date=?;", [trade_date]).fetchone()
        return float(res[0]) if res and res[0] else 0.0
