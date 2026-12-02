"""
Forex / Crypto data client.
Candles (for signals) come from yfinance; live spot prices for the dashboard
cards come from TradingView (spot, not futures) via tradingview-ta.
Supports: Gold, Silver, BTC, ETH
"""
from __future__ import annotations

import logging
import ssl
import time
from typing import Optional, Tuple

import pandas as pd
import yfinance as yf

# Bypass SSL for corporate proxy (same as main broker client)
ssl._create_default_https_context = ssl._create_unverified_context

try:
    from tradingview_ta import TA_Handler, Interval
    _TV_AVAILABLE = True
except Exception:  # pragma: no cover - optional dependency
    _TV_AVAILABLE = False

logger = logging.getLogger(__name__)

# ticker → display name + category
SYMBOLS: dict[str, dict] = {
    "GC=F":    {"name": "GOLD",     "icon": "🥇", "cat": "Metals",  "unit": "USD/oz"},
    "SI=F":    {"name": "SILVER",   "icon": "🥈", "cat": "Metals",  "unit": "USD/oz"},
    "BTC-USD": {"name": "BITCOIN",  "icon": "₿",  "cat": "Crypto",  "unit": "USD"},
    "ETH-USD": {"name": "ETHEREUM", "icon": "Ξ",  "cat": "Crypto",  "unit": "USD"},
}

TICKERS = list(SYMBOLS.keys())

# yfinance ticker → TradingView (exchange, symbol, screener) for live SPOT price.
# Gold/Silver use spot CFD feeds so cards match broker prices instead of the
# COMEX futures (GC=F / SI=F) that trade at a premium.
TV_SYMBOLS: dict[str, Tuple[str, str, str]] = {
    "GC=F":    ("FX_IDC",  "XAUUSD",  "cfd"),
    "SI=F":    ("TVC",     "SILVER",  "cfd"),
    "BTC-USD": ("BINANCE", "BTCUSDT", "crypto"),
    "ETH-USD": ("BINANCE", "ETHUSDT", "crypto"),
}

# Last good TradingView (price, change_pct) per ticker — used as a fallback so a
# transient rate-limit (HTTP 429) doesn't drop the spot price back to futures.
_TV_CACHE: dict[str, Tuple[float, float]] = {}
_TV_LAST_CALL = [0.0]          # monotonic timestamp of the last TV request
_TV_MIN_GAP = 1.5              # min seconds between TV requests (be gentle)


def get_tv_price(ticker: str) -> Optional[Tuple[float, float]]:
    """Live spot price + intraday change%% from TradingView.
    Retries once on failure and falls back to the last cached value.
    Returns (price, change_pct) or None if never fetched successfully."""
    if not _TV_AVAILABLE:
        return None
    mapping = TV_SYMBOLS.get(ticker)
    if not mapping:
        return None
    exch, sym, scr = mapping

    for attempt in range(2):
        # Throttle: keep a minimum gap between TradingView requests.
        gap = time.monotonic() - _TV_LAST_CALL[0]
        if gap < _TV_MIN_GAP:
            time.sleep(_TV_MIN_GAP - gap)
        try:
            handler = TA_Handler(
                symbol=sym, exchange=exch, screener=scr,
                interval=Interval.INTERVAL_1_MINUTE,
            )
            ind = handler.get_analysis().indicators
            _TV_LAST_CALL[0] = time.monotonic()
            price = ind.get("close")
            if price is None:
                break
            change = ind.get("change")
            val = (float(price), round(float(change), 2) if change is not None else 0.0)
            _TV_CACHE[ticker] = val
            return val
        except Exception as exc:
            _TV_LAST_CALL[0] = time.monotonic()
            if attempt == 0:
                time.sleep(2.5)   # back off, then retry once
                continue
            logger.warning(
                f"TradingView price fetch failed for {ticker} ({exch}:{sym}): {exc}"
            )

    # All attempts failed — reuse last good spot price if we have one.
    return _TV_CACHE.get(ticker)


def get_ohlcv(ticker: str, days: int = 12) -> Optional[pd.DataFrame]:
    """
    Fetch 5-min OHLCV data for a forex/crypto ticker via yfinance.
    days=12 gives ~1700 bars — enough to warm EMA100 reliably.
    """
    try:
        period = f"{days}d"
        df = yf.download(
            ticker,
            period=period,
            interval="5m",
            progress=False,
            auto_adjust=True,
        )
        if df is None or df.empty:
            return None

        # Flatten MultiIndex columns that yfinance v0.2+ produces
        if isinstance(df.columns, pd.MultiIndex):
            df.columns = [c[0].lower() for c in df.columns]
        else:
            df.columns = [c.lower() for c in df.columns]

        df = df[["open", "high", "low", "close", "volume"]].dropna()
        return df if len(df) >= 60 else None

    except Exception as exc:
        logger.warning(f"yfinance fetch failed for {ticker}: {exc}")
        return None


def get_ohlcv_15m(ticker: str, days: int = 7) -> Optional[pd.DataFrame]:
    """
    Fetch 15-min OHLCV data for a forex/crypto ticker via yfinance.
    days=7 gives ~170 bars for 24h crypto markets (sufficient for BOS+FVG).
    """
    try:
        period = f"{days}d"
        df = yf.download(
            ticker,
            period=period,
            interval="15m",
            progress=False,
            auto_adjust=True,
        )
        if df is None or df.empty:
            return None

        if isinstance(df.columns, pd.MultiIndex):
            df.columns = [c[0].lower() for c in df.columns]
        else:
            df.columns = [c.lower() for c in df.columns]

        df = df[["open", "high", "low", "close", "volume"]].dropna()
        return df if len(df) >= 40 else None

    except Exception as exc:
        logger.warning(f"yfinance 15m fetch failed for {ticker}: {exc}")
        return None
