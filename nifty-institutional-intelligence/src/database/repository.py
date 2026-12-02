from __future__ import annotations
from datetime import date
import pandas as pd
from src.database.duckdb_connection import DuckDBConnection
from src.database.models import SCHEMA
from src.utils.logger import get_logger

logger = get_logger("repository")


class Repository:
    def __init__(self, connection=None) -> None:
        self._db = connection or DuckDBConnection()
        self.init_schema()

    def init_schema(self) -> None:
        with self._db.connect() as conn:
            for ddl in SCHEMA.values():
                conn.execute(ddl)
        logger.info("Schema initialised (%d tables).", len(SCHEMA))

    def _upsert(self, table, df, keys):
        if df.empty:
            return
        with self._db.connect() as conn:
            conn.register("_inc", df)
            pred = " AND ".join(f"t.{k}=s.{k}" for k in keys)
            conn.execute(f"DELETE FROM {table} t USING _inc s WHERE {pred};")
            conn.execute(f"INSERT INTO {table} SELECT * FROM _inc;")
            conn.unregister("_inc")
        logger.info("Upserted %d rows into %s.", len(df), table)

    def save_fii_dii_cash(self, df, trade_date):
        out = df.copy()
        out.insert(0, "trade_date", trade_date)
        cols = ["trade_date", "category", "buy_value", "sell_value", "net_value"]
        for c in cols:
            if c not in out.columns:
                out[c] = 0
        self._upsert("fii_dii_cash", out[cols], ["trade_date", "category"])

    def save_option_chain(self, df, symbol, trade_date):
        out = df.copy()
        out.insert(0, "trade_date", trade_date)
        out.insert(1, "symbol", symbol)
        cols = ["trade_date", "symbol", "expiry", "strike", "underlying",
                "ce_oi", "ce_change_oi", "ce_volume", "ce_iv", "ce_ltp",
                "pe_oi", "pe_change_oi", "pe_volume", "pe_iv", "pe_ltp"]
        for c in cols:
            if c not in out.columns:
                out[c] = 0
        self._upsert("option_chain", out[cols],
                     ["trade_date", "symbol", "expiry", "strike"])

    def option_chain_on(self, symbol, trade_date):
        with self._db.connect() as conn:
            return conn.execute(
                "SELECT * FROM option_chain WHERE symbol=? AND trade_date=? ORDER BY strike;",
                [symbol, trade_date]).df()

    def latest_summary(self, symbol="NIFTY"):
        with self._db.connect() as conn:
            return conn.execute(
                "SELECT * FROM daily_summary WHERE symbol=? ORDER BY trade_date DESC LIMIT 1;",
                [symbol]).df()

    def summary_trend(self, symbol="NIFTY", days=20):
        with self._db.connect() as conn:
            return conn.execute(
                "SELECT * FROM daily_summary WHERE symbol=? ORDER BY trade_date DESC LIMIT ?;",
                [symbol, days]).df().sort_values("trade_date")

    def save_daily_summary(self, row, symbol, trade_date):
        df = pd.DataFrame([{"trade_date": trade_date, "symbol": symbol, **row}])
        self._upsert("daily_summary", df, ["trade_date", "symbol"])
