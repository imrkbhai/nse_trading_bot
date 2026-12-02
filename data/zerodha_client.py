"""Zerodha KiteConnect wrapper — data fetch + order placement."""
from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Dict, List, Optional

import pandas as pd
from kiteconnect import KiteConnect

logger = logging.getLogger(__name__)

_INTERVAL_DAYS = {
    "minute":   1,
    "3minute":  2,
    "5minute":  3,
    "15minute": 5,
    "30minute": 7,
    "60minute": 30,
    "day":      365,
}


class ZerodhaClient:
    def __init__(self, api_key: str, api_secret: str, access_token: str):
        self.kite = KiteConnect(api_key=api_key)
        self.kite.set_access_token(access_token)
        self._token_map: Dict[str, int] = {}   # symbol -> instrument_token
        self._instruments: Dict[str, dict] = {}

    # ── Instruments ──────────────────────────────────────────────────────────

    def load_instruments(self) -> List[str]:
        """Fetch all NSE EQ instruments. Returns list of trading symbols."""
        try:
            raw = self.kite.instruments("NSE")
            for inst in raw:
                if inst["instrument_type"] == "EQ":
                    sym = inst["tradingsymbol"]
                    self._instruments[sym] = inst
                    self._token_map[sym] = inst["instrument_token"]
            logger.info(f"Loaded {len(self._token_map)} NSE EQ instruments")
            return list(self._token_map.keys())
        except Exception as exc:
            logger.error(f"load_instruments failed: {exc}")
            return []

    # ── Historical data ───────────────────────────────────────────────────────

    def get_ohlcv(
        self,
        symbol: str,
        interval: str = "5minute",
        days: Optional[int] = None,
    ) -> Optional[pd.DataFrame]:
        token = self._token_map.get(symbol)
        if not token:
            logger.debug(f"No token for {symbol}")
            return None

        lookback = days or _INTERVAL_DAYS.get(interval, 3)
        to_dt = datetime.now()
        from_dt = to_dt - timedelta(days=lookback)

        try:
            records = self.kite.historical_data(token, from_dt, to_dt, interval)
            if not records:
                return None
            df = pd.DataFrame(records, columns=["date", "open", "high", "low", "close", "volume"])
            df.set_index("date", inplace=True)
            df = df.astype({"open": float, "high": float, "low": float, "close": float, "volume": float})
            return df
        except Exception as exc:
            logger.debug(f"get_ohlcv({symbol}, {interval}): {exc}")
            return None

    # ── Live quote ───────────────────────────────────────────────────────────

    def get_quote(self, symbol: str) -> Optional[dict]:
        try:
            data = self.kite.quote(f"NSE:{symbol}")
            return data.get(f"NSE:{symbol}")
        except Exception as exc:
            logger.debug(f"get_quote({symbol}): {exc}")
            return None

    def get_ltp(self, symbol: str) -> Optional[float]:
        quote = self.get_quote(symbol)
        return quote["last_price"] if quote else None

    # ── Order placement ───────────────────────────────────────────────────────

    def place_market_order(
        self,
        symbol: str,
        action: str,          # "BUY" or "SELL"
        quantity: int,
        product: str = "MIS", # MIS = intraday, CNC = delivery
    ) -> Optional[str]:
        try:
            order_id = self.kite.place_order(
                variety=self.kite.VARIETY_REGULAR,
                exchange=self.kite.EXCHANGE_NSE,
                tradingsymbol=symbol,
                transaction_type=(
                    self.kite.TRANSACTION_TYPE_BUY
                    if action == "BUY"
                    else self.kite.TRANSACTION_TYPE_SELL
                ),
                quantity=quantity,
                product=getattr(self.kite, f"PRODUCT_{product}"),
                order_type=self.kite.ORDER_TYPE_MARKET,
            )
            logger.info(f"Order placed: {action} {symbol} qty={quantity} → ID={order_id}")
            return str(order_id)
        except Exception as exc:
            logger.error(f"place_order({action} {symbol}): {exc}")
            return None

    def place_sl_order(
        self,
        symbol: str,
        action: str,
        quantity: int,
        trigger_price: float,
        price: float,
        product: str = "MIS",
    ) -> Optional[str]:
        try:
            order_id = self.kite.place_order(
                variety=self.kite.VARIETY_REGULAR,
                exchange=self.kite.EXCHANGE_NSE,
                tradingsymbol=symbol,
                transaction_type=(
                    self.kite.TRANSACTION_TYPE_BUY
                    if action == "BUY"
                    else self.kite.TRANSACTION_TYPE_SELL
                ),
                quantity=quantity,
                product=getattr(self.kite, f"PRODUCT_{product}"),
                order_type=self.kite.ORDER_TYPE_SL,
                trigger_price=trigger_price,
                price=price,
            )
            return str(order_id)
        except Exception as exc:
            logger.error(f"place_sl_order({action} {symbol}): {exc}")
            return None
