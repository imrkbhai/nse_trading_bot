"""Seeds sample data, runs the analytics pipeline, prints the result."""
from datetime import date
import pandas as pd
from src.database import Repository
from src.analytics.pipeline import AnalyticsPipeline

TD = date(2026, 7, 31)
repo = Repository()

# 1. Seed FII/DII
repo.save_fii_dii_cash(pd.DataFrame({
    "category": ["FII/FPI", "DII"],
    "buy_value": [12000.0, 9000.0],
    "sell_value": [9000.0, 8000.0],
    "net_value": [3000.0, 1000.0],
}), TD)

# 2. Seed VIX
with repo._db.connect() as conn:
    conn.execute("DELETE FROM vix WHERE trade_date=?;", [TD])
    conn.execute(
        "INSERT INTO vix VALUES (?,?,?,?,?,?,?);",
        [TD, 13.0, 13.5, 12.8, 13.2, 13.0, 1.5])

# 3. Seed option chain
strikes = [19800, 19900, 20000, 20100, 20200]
chain = pd.DataFrame({
    "expiry": "2026-08-28",
    "strike": strikes,
    "underlying": 20000.0,
    "ce_oi": [50000, 80000, 120000, 90000, 60000],
    "ce_change_oi": [1000, 2000, 3000, 1500, 500],
    "ce_volume": [100, 200, 300, 250, 150],
    "ce_iv": [14.0, 13.5, 13.0, 13.2, 13.8],
    "ce_ltp": [250, 180, 120, 70, 40],
    "pe_oi": [60000, 90000, 130000, 85000, 55000],
    "pe_change_oi": [800, 1800, 3200, 1200, 400],
    "pe_volume": [120, 220, 320, 240, 140],
    "pe_iv": [14.2, 13.7, 13.1, 13.4, 13.9],
    "pe_ltp": [40, 70, 120, 180, 250],
})
repo.save_option_chain(chain, "NIFTY", TD)

# 4. Run pipeline
AnalyticsPipeline(repo).run(TD, "NIFTY")

# 5. Show result
print("\n===== daily_summary =====")
print(repo.latest_summary("NIFTY").T)
