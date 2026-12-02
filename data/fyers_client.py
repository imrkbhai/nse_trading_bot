"""Fyers API v3 wrapper — data fetch + order placement."""
from __future__ import annotations

import logging
import weakref
from datetime import datetime, timedelta
from typing import List, Optional

import pandas as pd

from fyers_apiv3 import fyersModel

from data import fyers_usage
from logging_setup import patch_fyers_sdk_logging

patch_fyers_sdk_logging()

logger = logging.getLogger(__name__)

# Fyers resolution strings
_RESOLUTION = {
    "1minute":  "1",
    "3minute":  "3",
    "5minute":  "5",
    "15minute": "15",
    "30minute": "30",
    "60minute": "60",
    "day":      "D",
}


class CountingFyers:
    """FyersModel wrapper that counts every API call toward the daily quota."""

    def __init__(self, inner):
        self._inner = inner

    def __getattr__(self, name):
        attr = getattr(self._inner, name)
        if name.startswith("_") or not callable(attr):
            return attr

        def call(*args, **kwargs):
            # Resolved per call so a refreshed token reaches callers holding a bound method.
            resp = getattr(self._inner, name)(*args, **kwargs)
            fyers_usage.record(resp)
            return resp
        return call


class FyersClient:
    _instances: "weakref.WeakSet[FyersClient]" = weakref.WeakSet()

    def __init__(self, client_id: str, access_token: str):
        self.client_id = client_id
        self.fyers = CountingFyers(self._model(client_id, access_token))
        FyersClient._instances.add(self)

    @staticmethod
    def _model(client_id: str, access_token: str):
        return fyersModel.FyersModel(client_id=client_id, token=access_token, log_path="", is_async=False)

    def set_token(self, access_token: str) -> None:
        self.fyers._inner = self._model(self.client_id, access_token)

    @classmethod
    def update_all_tokens(cls, access_token: str) -> int:
        """Point every live client at a refreshed access token."""
        clients = list(cls._instances)
        for client in clients:
            client.set_token(access_token)
        return len(clients)

    # ── Instruments ──────────────────────────────────────────────────────────

    def load_instruments(self) -> List[str]:
        """Fyers has no instrument-list endpoint; return pre-defined universe."""
        from data.stock_universe import NIFTY500_SEED
        logger.info(f"Using pre-defined symbol list ({len(NIFTY500_SEED)} symbols)")
        return list(NIFTY500_SEED)

    # ── Historical data ───────────────────────────────────────────────────────

    def get_ohlcv(
        self,
        symbol: str,
        interval: str = "5minute",
        days: int = 3,
    ) -> Optional[pd.DataFrame]:
        # If symbol already has exchange prefix (NSE:/BSE:), use as-is
        # This handles options (NSE:NIFTY27JUN2624000CE) and indices (NSE:NIFTY50-INDEX)
        fyers_sym = symbol if ":" in symbol else f"NSE:{symbol}-EQ"
        resolution = _RESOLUTION.get(interval, "5")
        to_dt = datetime.now()
        from_dt = to_dt - timedelta(days=days)

        payload = {
            "symbol": fyers_sym,
            "resolution": resolution,
            "date_format": "1",          # epoch seconds
            "range_from": from_dt.strftime("%Y-%m-%d"),
            "range_to": to_dt.strftime("%Y-%m-%d"),
            "cont_flag": "1",
        }
        try:
            resp = self.fyers.history(data=payload)
            if resp.get("s") != "ok" or not resp.get("candles"):
                return None
            df = pd.DataFrame(
                resp["candles"],
                columns=["ts", "open", "high", "low", "close", "volume"],
            )
            df["date"] = pd.to_datetime(df["ts"], unit="s")
            df.set_index("date", inplace=True)
            df.drop("ts", axis=1, inplace=True)
            df = df[~df.index.duplicated(keep="last")].sort_index()   # Fyers can repeat candles
            return df.astype(float)
        except Exception as exc:
            logger.debug(f"get_ohlcv({symbol}, {interval}): {exc}")
            return None

    # ── Live quote ───────────────────────────────────────────────────────────

    def get_quote(self, symbol: str) -> Optional[dict]:
        try:
            resp = self.fyers.quotes(data={"symbols": f"NSE:{symbol}-EQ"})
            if resp.get("s") == "ok" and resp.get("d"):
                return resp["d"][0]["v"]
            return None
        except Exception as exc:
            logger.debug(f"get_quote({symbol}): {exc}")
            return None

    # ── Order placement ───────────────────────────────────────────────────────

    def place_market_order(
        self,
        symbol: str,
        action: str,
        quantity: int,
        product: str = "INTRADAY",
    ) -> Optional[str]:
        try:
            data = {
                "symbol": f"NSE:{symbol}-EQ",
                "qty": quantity,
                "type": 2,                      # Market
                "side": 1 if action == "BUY" else -1,
                "productType": product,
                "limitPrice": 0,
                "stopPrice": 0,
                "validity": "DAY",
                "disclosedQty": 0,
                "offlineOrder": False,
            }
            resp = self.fyers.place_order(data=data)
            if resp.get("s") == "ok":
                order_id = str(resp.get("id", ""))
                logger.info(f"Order placed: {action} {symbol} qty={quantity} → {order_id}")
                return order_id
            logger.error(f"Order failed: {resp}")
            return None
        except Exception as exc:
            logger.error(f"place_market_order({action} {symbol}): {exc}")
            return None

    def place_sl_order(
        self,
        symbol: str,
        action: str,
        quantity: int,
        trigger_price: float,
        price: float,
        product: str = "INTRADAY",
    ) -> Optional[str]:
        try:
            data = {
                "symbol": f"NSE:{symbol}-EQ",
                "qty": quantity,
                "type": 4,                      # Stop-limit
                "side": 1 if action == "BUY" else -1,
                "productType": product,
                "limitPrice": price,
                "stopPrice": trigger_price,
                "validity": "DAY",
                "disclosedQty": 0,
                "offlineOrder": False,
            }
            resp = self.fyers.place_order(data=data)
            if resp.get("s") == "ok":
                return str(resp.get("id", ""))
            return None
        except Exception as exc:
            logger.error(f"place_sl_order({action} {symbol}): {exc}")
            return None
