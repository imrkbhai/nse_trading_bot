"""Fetch LIVE NSE data, store in DuckDB, run analytics."""
from datetime import date
from src.downloader import NSEClient
from src.downloader.parsers import parse_option_chain, parse_fii_dii, parse_vix
from src.database import Repository
from src.analytics.pipeline import AnalyticsPipeline

TD = date.today()
SYMBOL = "NIFTY"

print("Connecting to NSE...")
client = NSEClient()
repo = Repository()

print("Fetching option chain...")
chain = parse_option_chain(client.option_chain(SYMBOL))
repo.save_option_chain(chain, SYMBOL, TD)
print(f"  {len(chain)} strikes stored.")

print("Fetching FII/DII...")
fii_dii = parse_fii_dii(client.fii_dii())
repo.save_fii_dii_cash(fii_dii, TD)
print(f"  {len(fii_dii)} rows stored.")

print("Fetching India VIX...")
vix = parse_vix(client.all_indices())
if vix:
    with repo._db.connect() as conn:
        conn.execute("DELETE FROM vix WHERE trade_date=?;", [TD])
        conn.execute("INSERT INTO vix VALUES (?,?,?,?,?,?,?);",
                     [TD, vix["open"], vix["high"], vix["low"],
                      vix["close"], vix["prev_close"], vix["change_pct"]])
    print(f"  VIX={vix['close']}")

print("Running analytics...")
AnalyticsPipeline(repo).run(TD, SYMBOL)

print("\n===== LIVE daily_summary =====")
print(repo.latest_summary(SYMBOL).T)
