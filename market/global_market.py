"""Live market quotes from TradingView's public scanner.

One request per screener returns the day's quote plus 15m / 1h technical
ratings. The `tradingview_ta` library isn't used here because TradingView
rate-limits requests carrying its User-Agent (HTTP 429).
"""
from __future__ import annotations

import logging
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable, Dict, List, Optional
from zoneinfo import ZoneInfo

import requests

logger = logging.getLogger(__name__)

SCAN_URL = "https://scanner.tradingview.com/{screener}/scan"
COLUMNS = ["close", "change", "open", "high", "low", "Recommend.All|15", "Recommend.All|60"]
_MAX_BACKOFF_SECONDS = 120


class RateLimited(RuntimeError):
    pass


@dataclass(frozen=True)
class Instrument:
    id: str
    tv_symbol: str
    screener: str
    name: str
    group: str        # commodity | forex | crypto | global
    decimals: int


# All symbols verified against TradingView's scanner.
INSTRUMENTS: List[Instrument] = [
    Instrument("XAUUSD", "OANDA:XAUUSD", "cfd", "Gold Spot", "commodity", 2),
    Instrument("XAGUSD", "TVC:SILVER", "cfd", "Silver", "commodity", 3),
    Instrument("XPTUSD", "TVC:PLATINUM", "cfd", "Platinum", "commodity", 2),
    Instrument("XCUUSD", "OANDA:XCUUSD", "cfd", "Copper", "commodity", 4),
    Instrument("USOIL", "FX:USOIL", "cfd", "Crude Oil WTI", "commodity", 2),
    Instrument("UKOIL", "FX:UKOIL", "cfd", "Brent Crude", "commodity", 2),
    Instrument("NATGAS", "OANDA:NATGASUSD", "cfd", "Natural Gas", "commodity", 3),
    Instrument("BTCUSDT", "BINANCE:BTCUSDT", "crypto", "Bitcoin", "crypto", 2),
    Instrument("ETHUSDT", "BINANCE:ETHUSDT", "crypto", "Ethereum", "crypto", 2),
    Instrument("BNBUSDT", "BINANCE:BNBUSDT", "crypto", "BNB", "crypto", 2),
    Instrument("SOLUSDT", "BINANCE:SOLUSDT", "crypto", "Solana", "crypto", 2),
    Instrument("XRPUSDT", "BINANCE:XRPUSDT", "crypto", "XRP", "crypto", 4),
    Instrument("ADAUSDT", "BINANCE:ADAUSDT", "crypto", "Cardano", "crypto", 4),
    Instrument("DOGEUSDT", "BINANCE:DOGEUSDT", "crypto", "Dogecoin", "crypto", 5),
    Instrument("AVAXUSDT", "BINANCE:AVAXUSDT", "crypto", "Avalanche", "crypto", 2),
    Instrument("DOTUSDT", "BINANCE:DOTUSDT", "crypto", "Polkadot", "crypto", 3),
    Instrument("LINKUSDT", "BINANCE:LINKUSDT", "crypto", "Chainlink", "crypto", 2),
    Instrument("POLUSDT", "BINANCE:POLUSDT", "crypto", "Polygon (MATIC/POL)", "crypto", 4),
    Instrument("LTCUSDT", "BINANCE:LTCUSDT", "crypto", "Litecoin", "crypto", 2),
    Instrument("EURUSD", "FX_IDC:EURUSD", "forex", "Euro / US Dollar", "forex", 5),
    Instrument("GBPUSD", "FX_IDC:GBPUSD", "forex", "Pound / US Dollar", "forex", 5),
    Instrument("USDJPY", "FX_IDC:USDJPY", "forex", "US Dollar / Yen", "forex", 3),
    Instrument("AUDUSD", "FX_IDC:AUDUSD", "forex", "Aussie / US Dollar", "forex", 5),
    Instrument("USDCAD", "FX_IDC:USDCAD", "forex", "US Dollar / Loonie", "forex", 5),
    Instrument("USDCHF", "FX_IDC:USDCHF", "forex", "US Dollar / Franc", "forex", 5),
    Instrument("NZDUSD", "FX_IDC:NZDUSD", "forex", "Kiwi / US Dollar", "forex", 5),
    Instrument("EURJPY", "FX_IDC:EURJPY", "forex", "Euro / Yen", "forex", 3),
    Instrument("GBPJPY", "FX_IDC:GBPJPY", "forex", "Pound / Yen", "forex", 3),
    Instrument("EURGBP", "FX_IDC:EURGBP", "forex", "Euro / Pound", "forex", 5),
    Instrument("AUDJPY", "FX_IDC:AUDJPY", "forex", "Australian Dollar / Yen", "forex", 3),
    Instrument("EURCHF", "FX_IDC:EURCHF", "forex", "Euro / Swiss Franc", "forex", 5),
    Instrument("USDINR", "FX_IDC:USDINR", "forex", "US Dollar / Rupee", "forex", 4),
    Instrument("DXY", "TVC:DXY", "cfd", "US Dollar Index", "global", 3),
    Instrument("SP500", "SP:SPX", "cfd", "S&P 500", "global", 2),
    Instrument("DOW", "DJ:DJI", "cfd", "Dow Jones", "global", 2),
    Instrument("NASDAQ", "NASDAQ:IXIC", "america", "Nasdaq Composite", "global", 2),
    Instrument("FTSE100", "TVC:UKX", "cfd", "FTSE 100", "global", 2),
    Instrument("DAX", "XETR:DAX", "cfd", "DAX", "global", 2),
    Instrument("CAC40", "EURONEXT:PX1", "cfd", "CAC 40", "global", 2),
    Instrument("NIKKEI", "TVC:NI225", "cfd", "Nikkei 225", "global", 2),
    Instrument("HANGSENG", "HSI:HSI", "cfd", "Hang Seng", "global", 2),
    Instrument("SHANGHAI", "SSE:000001", "cfd", "Shanghai Composite", "global", 2),
    Instrument("NIFTY50", "NSE:NIFTY", "india", "Nifty 50", "global", 2),
    Instrument("SENSEX", "BSE:SENSEX", "india", "Sensex", "global", 2),
    Instrument("ASX200", "SP:XJO", "cfd", "ASX 200", "global", 2),
    Instrument("KOSPI", "TVC:KOSPI", "cfd", "KOSPI", "global", 2),
]

# (name, IANA zone, local open hour, local close hour) — local hours keep DST right.
FOREX_SESSIONS = [
    ("Sydney", "Australia/Sydney", 7, 16),
    ("Tokyo", "Asia/Tokyo", 9, 18),
    ("London", "Europe/London", 8, 17),
    ("New York", "America/New_York", 8, 17),
]
_NEW_YORK = ZoneInfo("America/New_York")


def forex_market_open(now: datetime) -> bool:
    """Spot FX trades from Sunday 17:00 to Friday 17:00 New York time."""
    ny = now.astimezone(_NEW_YORK)
    if ny.weekday() == 5:
        return False
    if ny.weekday() == 4 and ny.hour >= 17:
        return False
    if ny.weekday() == 6 and ny.hour < 17:
        return False
    return True


def forex_sessions(now: datetime) -> List[dict]:
    market_open = forex_market_open(now)
    out = []
    for name, zone, open_h, close_h in FOREX_SESSIONS:
        local = now.astimezone(ZoneInfo(zone))
        is_open = market_open and local.weekday() < 5 and open_h <= local.hour < close_h
        out.append({"name": name, "open": is_open, "local_time": local.strftime("%H:%M")})
    return out


def _by_screener() -> Dict[str, List[Instrument]]:
    groups: Dict[str, List[Instrument]] = {}
    for inst in INSTRUMENTS:
        groups.setdefault(inst.screener, []).append(inst)
    return groups


def rating(value) -> Optional[str]:
    """TradingView's summary thresholds for a Recommend.All value in [-1, 1]."""
    if value is None:
        return None
    if value < -0.5:
        return "STRONG_SELL"
    if value < -0.1:
        return "SELL"
    if value <= 0.1:
        return "NEUTRAL"
    if value <= 0.5:
        return "BUY"
    return "STRONG_BUY"


def fetch_scanner(screener: str, symbols: List[str], post: Callable = requests.post) -> Dict[str, dict]:
    resp = post(
        SCAN_URL.format(screener=screener),
        json={"symbols": {"tickers": symbols, "query": {"types": []}}, "columns": COLUMNS},
        timeout=15,
    )
    if resp.status_code == 429:
        raise RateLimited("TradingView rate limit (HTTP 429), backing off")
    resp.raise_for_status()
    return {row["s"]: dict(zip(COLUMNS, row["d"])) for row in resp.json().get("data") or []}


class GlobalMarketService:
    def __init__(self, refresh_seconds: float = 10, fetch: Callable = fetch_scanner):
        self.refresh_seconds = max(5.0, float(refresh_seconds))
        self._fetch = fetch
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._quotes: Dict[str, dict] = {}
        self._failures = 0
        self._status = "loading"
        self._message = "Connecting to TradingView…"
        self._updated: Optional[str] = None

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, daemon=True, name="GlobalMarket")
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def next_delay(self) -> float:
        if not self._failures:
            return self.refresh_seconds
        return min(self.refresh_seconds * 2 ** min(self._failures, 5), _MAX_BACKOFF_SECONDS)

    def _run(self) -> None:
        while not self._stop.is_set():
            self.refresh()
            self._stop.wait(self.next_delay())

    def refresh(self) -> bool:
        try:
            rows: Dict[str, dict] = {}
            for screener, insts in _by_screener().items():
                rows.update(self._fetch(screener, [i.tv_symbol for i in insts]))

            quotes = {}
            for inst in INSTRUMENTS:
                row = rows.get(inst.tv_symbol) or {}
                if row.get("close") is None:
                    continue
                ratings = {k: rating(row.get(col)) for k, col in (("15m", "Recommend.All|15"), ("1h", "Recommend.All|60"))}
                quotes[inst.id] = {
                    "price": float(row["close"]),
                    "change_pct": float(row.get("change") or 0.0),
                    "open": row.get("open"),
                    "high": row.get("high"),
                    "low": row.get("low"),
                    "ratings": {k: v for k, v in ratings.items() if v},
                }
            if not quotes:
                raise RuntimeError("TradingView returned no quotes")

            with self._lock:
                self._quotes = quotes
                self._failures = 0
                self._status, self._message = "ok", ""
                self._updated = datetime.now(timezone.utc).isoformat()
            return True
        except Exception as exc:
            logger.warning("Global market refresh failed: %s", exc)
            with self._lock:
                self._failures += 1
                self._status = "stale" if self._quotes else "error"
                self._message = f"Live update failed: {exc}."
            return False

    def snapshot(self) -> dict:
        now = datetime.now(timezone.utc)
        with self._lock:
            instruments = [
                dict(
                    self._quotes[inst.id],
                    id=inst.id,
                    tv_symbol=inst.tv_symbol,
                    name=inst.name,
                    group=inst.group,
                    decimals=inst.decimals,
                )
                for inst in INSTRUMENTS
                if inst.id in self._quotes
            ]
            return {
                "status": self._status,
                "message": self._message,
                "updated": self._updated,
                "forex_open": forex_market_open(now),
                "sessions": forex_sessions(now),
                "instruments": instruments,
            }
