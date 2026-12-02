"""Persistent, canonical watchlist storage shared by dashboard pages."""
from __future__ import annotations

import re
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path

_SYMBOL = re.compile(r"^[A-Z0-9][A-Z0-9._!/-]{0,39}$")
_PREFIXES = {
    "NSE": "fyers",
    "BSE": "fyers",
    "FX": "fx",
    "BINANCE": "binance",
}


def normalize_symbol(value: str) -> tuple[str, str, str]:
    """Return canonical symbol, provider, and display ticker or reject it."""
    if not isinstance(value, str):
        raise ValueError("Symbol must be text.")
    symbol = value.strip().upper()
    prefix, separator, ticker = symbol.partition(":")
    if not separator or prefix not in _PREFIXES or not _SYMBOL.fullmatch(ticker):
        raise ValueError("Use a supported symbol such as NSE:RELIANCE, FX:XAUUSD, or BINANCE:BTCUSDT.")
    return symbol, _PREFIXES[prefix], ticker


class WatchlistStore:
    def __init__(self, path: str | Path):
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._db = sqlite3.connect(self.path, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._db.execute("""
            CREATE TABLE IF NOT EXISTS watchlist_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                symbol TEXT UNIQUE NOT NULL,
                provider TEXT NOT NULL,
                label TEXT NOT NULL,
                added_at TEXT NOT NULL
            )
        """)
        self._db.commit()

    def list(self) -> list[dict]:
        with self._lock:
            rows = self._db.execute(
                "SELECT id, symbol, provider, label, added_at FROM watchlist_items ORDER BY id"
            ).fetchall()
        return [dict(row) for row in rows]

    def add(self, symbol: str, label: str | None = None) -> tuple[dict, bool]:
        canonical, provider, ticker = normalize_symbol(symbol)
        if label is not None and not isinstance(label, str):
            raise ValueError("Label must be text.")
        display_label = (label or ticker).strip()
        if not display_label or len(display_label) > 60:
            raise ValueError("Label must be between 1 and 60 characters.")
        added_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with self._lock:
            cursor = self._db.execute(
                "INSERT OR IGNORE INTO watchlist_items(symbol, provider, label, added_at) VALUES (?, ?, ?, ?)",
                (canonical, provider, display_label, added_at),
            )
            self._db.commit()
            row = self._db.execute(
                "SELECT id, symbol, provider, label, added_at FROM watchlist_items WHERE symbol = ?",
                (canonical,),
            ).fetchone()
        return dict(row), cursor.rowcount == 1

    def remove(self, symbol: str) -> bool:
        canonical, _, _ = normalize_symbol(symbol)
        with self._lock:
            cursor = self._db.execute("DELETE FROM watchlist_items WHERE symbol = ?", (canonical,))
            self._db.commit()
        return cursor.rowcount == 1

    def close(self) -> None:
        with self._lock:
            self._db.close()
