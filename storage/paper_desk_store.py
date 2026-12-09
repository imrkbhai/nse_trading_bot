"""Simulated paper-trading desk and trade journal for the Charts tab.

Manual, chart-driven practice trades only: fills are recorded in SQLite and are never
sent to a broker. Positions use average-cost netting per symbol (a reversing order closes
the old position and opens the new one); every reduction becomes a closed round trip.
"""
from __future__ import annotations

import math
import re
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

_SYMBOL = re.compile(r"^[A-Z]{2,10}:[A-Z0-9][A-Z0-9._!/^=&-]{0,39}$")
_INR_PREFIXES = {"NSE", "BSE"}
_INTEGER_QTY_PREFIXES = {"NSE", "BSE"}
EMOTIONS = ("", "calm", "confident", "fearful", "greedy", "impatient", "revenge", "fomo", "bored")
MAX_QTY = 1e9
MAX_TEXT = 2000
DEFAULT_CAPITAL = 100000.0


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def normalize_symbol(value) -> str:
    if not isinstance(value, str):
        raise ValueError("Symbol must be text such as NSE:RELIANCE.")
    symbol = value.strip().upper()
    if not _SYMBOL.fullmatch(symbol):
        raise ValueError("Use an exchange-prefixed symbol such as NSE:RELIANCE, FX:XAUUSD or BINANCE:BTCUSDT.")
    return symbol


def currency_of(symbol: str) -> Optional[str]:
    """INR for NSE/BSE; other markets are reported in their own quote currency (not converted)."""
    return "INR" if symbol.partition(":")[0] in _INR_PREFIXES else None


def _number(value, name: str, *, allow_none: bool = False) -> Optional[float]:
    if value is None and allow_none:
        return None
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a number.")
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"{name} must be a number.") from None
    if not math.isfinite(number) or number <= 0:
        raise ValueError(f"{name} must be a positive number.")
    return number


def _text(value, name: str) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError(f"{name} must be text.")
    value = value.strip()
    if len(value) > MAX_TEXT:
        raise ValueError(f"{name} must be at most {MAX_TEXT} characters.")
    return value


class PaperDeskStore:
    def __init__(self, path: str | Path, starting_capital: float = DEFAULT_CAPITAL):
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._db = sqlite3.connect(self.path, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._db.executescript("""
            CREATE TABLE IF NOT EXISTS paper_desk_account (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                starting_capital REAL NOT NULL,
                reset_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS paper_desk_fills (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                time TEXT NOT NULL,
                symbol TEXT NOT NULL,
                side TEXT NOT NULL CHECK (side IN ('BUY', 'SELL')),
                qty REAL NOT NULL,
                price REAL NOT NULL,
                price_source TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS paper_desk_journal (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                trade_id INTEGER,
                symbol TEXT NOT NULL DEFAULT '',
                setup TEXT NOT NULL DEFAULT '',
                emotion TEXT NOT NULL DEFAULT '',
                rating INTEGER,
                lesson TEXT NOT NULL DEFAULT '',
                notes TEXT NOT NULL DEFAULT '',
                tags TEXT NOT NULL DEFAULT ''
            );
        """)
        self._db.execute(
            "INSERT OR IGNORE INTO paper_desk_account(id, starting_capital, reset_at) VALUES (1, ?, ?)",
            (float(starting_capital), _now()),
        )
        self._db.commit()

    # ── Orders ──────────────────────────────────────────────────────────
    def place(self, symbol, side, qty, price: float, price_source: str = "server") -> dict:
        symbol = normalize_symbol(symbol)
        side = str(side or "").strip().upper()
        if side not in ("BUY", "SELL"):
            raise ValueError("Side must be BUY or SELL.")
        qty = _number(qty, "Quantity")
        if qty > MAX_QTY:
            raise ValueError("Quantity is too large.")
        if symbol.partition(":")[0] in _INTEGER_QTY_PREFIXES and not float(qty).is_integer():
            raise ValueError("NSE/BSE quantities must be whole shares or contracts.")
        price = _number(price, "Price")
        with self._lock:
            cursor = self._db.execute(
                "INSERT INTO paper_desk_fills(time, symbol, side, qty, price, price_source) VALUES (?, ?, ?, ?, ?, ?)",
                (_now(), symbol, side, qty, price, price_source),
            )
            self._db.commit()
            row = self._db.execute("SELECT * FROM paper_desk_fills WHERE id = ?", (cursor.lastrowid,)).fetchone()
        return dict(row)

    def close_order(self, symbol) -> Optional[dict]:
        """The order that flattens `symbol`'s open position, or None when flat."""
        symbol = normalize_symbol(symbol)
        position = next((p for p in self.ledger()["positions"] if p["symbol"] == symbol), None)
        if position is None:
            return None
        return {"symbol": symbol, "side": "SELL" if position["qty"] > 0 else "BUY", "qty": abs(position["qty"])}

    def reset(self, starting_capital: Optional[float] = None) -> None:
        with self._lock:
            current = self._db.execute("SELECT starting_capital FROM paper_desk_account WHERE id = 1").fetchone()
            capital = _number(starting_capital, "Starting capital") if starting_capital is not None else current[0]
            self._db.execute("DELETE FROM paper_desk_fills")
            self._db.execute("UPDATE paper_desk_journal SET trade_id = NULL")
            self._db.execute("UPDATE paper_desk_account SET starting_capital = ?, reset_at = ? WHERE id = 1",
                             (capital, _now()))
            self._db.commit()

    # ── Ledger ──────────────────────────────────────────────────────────
    def ledger(self) -> dict:
        with self._lock:
            account = dict(self._db.execute("SELECT starting_capital, reset_at FROM paper_desk_account WHERE id = 1").fetchone())
            fills = [dict(r) for r in self._db.execute("SELECT * FROM paper_desk_fills ORDER BY id").fetchall()]
        open_by_symbol: dict[str, dict] = {}
        trades = []
        for fill in fills:
            signed = fill["qty"] if fill["side"] == "BUY" else -fill["qty"]
            pos = open_by_symbol.get(fill["symbol"])
            if pos is None or pos["qty"] == 0 or (pos["qty"] > 0) == (signed > 0):
                if pos is None or pos["qty"] == 0:
                    pos = {"symbol": fill["symbol"], "qty": 0.0, "avg_price": 0.0, "opened_at": fill["time"]}
                total = abs(pos["qty"]) + abs(signed)
                pos["avg_price"] = (pos["avg_price"] * abs(pos["qty"]) + fill["price"] * abs(signed)) / total
                pos["qty"] += signed
                open_by_symbol[fill["symbol"]] = pos
                continue
            closing = min(abs(signed), abs(pos["qty"]))
            direction = 1 if pos["qty"] > 0 else -1
            pnl = closing * (fill["price"] - pos["avg_price"]) * direction
            trades.append({
                "id": fill["id"], "symbol": fill["symbol"], "side": "LONG" if direction > 0 else "SHORT",
                "qty": closing, "entry_price": round(pos["avg_price"], 8), "exit_price": fill["price"],
                "opened_at": pos["opened_at"], "closed_at": fill["time"], "pnl": round(pnl, 6),
                "pnl_pct": round((fill["price"] / pos["avg_price"] - 1) * 100 * direction, 4) if pos["avg_price"] else None,
                "currency": currency_of(fill["symbol"]),
            })
            remaining = abs(signed) - closing
            pos["qty"] += direction * -closing
            if abs(pos["qty"]) < 1e-12:
                pos["qty"] = 0.0
            if remaining > 0:
                pos.update(qty=remaining * (1 if signed > 0 else -1), avg_price=fill["price"], opened_at=fill["time"])
        positions = [
            {"symbol": p["symbol"], "qty": p["qty"], "side": "LONG" if p["qty"] > 0 else "SHORT",
             "avg_price": round(p["avg_price"], 8), "opened_at": p["opened_at"], "currency": currency_of(p["symbol"])}
            for p in open_by_symbol.values() if p["qty"] != 0
        ]
        inr_trades = [t for t in trades if t["currency"] == "INR"]
        wins = [t for t in trades if t["pnl"] > 0]
        losses = [t for t in trades if t["pnl"] < 0]
        realized_inr = sum(t["pnl"] for t in inr_trades)
        stats = {
            "trades": len(trades),
            "wins": len(wins),
            "losses": len(losses),
            "win_rate": round(len(wins) / len(trades) * 100, 1) if trades else None,
            "avg_win_pct": round(sum(t["pnl_pct"] for t in wins) / len(wins), 2) if wins else None,
            "avg_loss_pct": round(sum(t["pnl_pct"] for t in losses) / len(losses), 2) if losses else None,
            "realized_inr": round(realized_inr, 2),
            "balance_inr": round(account["starting_capital"] + realized_inr, 2),
        }
        return {"account": account, "positions": positions, "trades": list(reversed(trades)),
                "fills": list(reversed(fills))[:200], "stats": stats}

    # ── Journal ─────────────────────────────────────────────────────────
    def _journal_fields(self, payload: dict) -> dict:
        if not isinstance(payload, dict):
            raise ValueError("A JSON object is required.")
        trade_id = payload.get("trade_id")
        if trade_id is not None:
            if isinstance(trade_id, bool) or not isinstance(trade_id, int) or trade_id <= 0:
                raise ValueError("trade_id must be a positive integer.")
            with self._lock:
                fill = self._db.execute("SELECT symbol FROM paper_desk_fills WHERE id = ?", (trade_id,)).fetchone()
            if fill is None:
                raise ValueError("Unknown trade.")
        symbol = payload.get("symbol") or (fill["symbol"] if trade_id is not None else "")
        symbol = normalize_symbol(symbol) if symbol else ""
        emotion = _text(payload.get("emotion"), "Emotion").lower()
        if emotion not in EMOTIONS:
            raise ValueError(f"Emotion must be one of: {', '.join(e for e in EMOTIONS if e)}.")
        rating = payload.get("rating")
        if rating is not None and (isinstance(rating, bool) or not isinstance(rating, int) or not 1 <= rating <= 5):
            raise ValueError("Rating must be a whole number from 1 to 5.")
        fields = {
            "trade_id": trade_id, "symbol": symbol, "emotion": emotion, "rating": rating,
            "setup": _text(payload.get("setup"), "Setup"), "lesson": _text(payload.get("lesson"), "Lesson"),
            "notes": _text(payload.get("notes"), "Notes"), "tags": _text(payload.get("tags"), "Tags"),
        }
        if not any(fields[k] for k in ("setup", "lesson", "notes", "tags", "emotion")) and rating is None:
            raise ValueError("Write something in the journal entry first.")
        return fields

    def journal(self) -> list[dict]:
        with self._lock:
            rows = self._db.execute("SELECT * FROM paper_desk_journal ORDER BY id DESC LIMIT 500").fetchall()
        return [dict(r) for r in rows]

    def add_journal(self, payload: dict) -> dict:
        fields = self._journal_fields(payload)
        now = _now()
        with self._lock:
            cursor = self._db.execute(
                "INSERT INTO paper_desk_journal(created_at, updated_at, trade_id, symbol, setup, emotion, rating, "
                "lesson, notes, tags) VALUES (:created, :created, :trade_id, :symbol, :setup, :emotion, :rating, "
                ":lesson, :notes, :tags)",
                {**fields, "created": now},
            )
            self._db.commit()
            row = self._db.execute("SELECT * FROM paper_desk_journal WHERE id = ?", (cursor.lastrowid,)).fetchone()
        return dict(row)

    def update_journal(self, entry_id: int, payload: dict) -> Optional[dict]:
        fields = self._journal_fields(payload)
        with self._lock:
            cursor = self._db.execute(
                "UPDATE paper_desk_journal SET updated_at = :updated, trade_id = :trade_id, symbol = :symbol, "
                "setup = :setup, emotion = :emotion, rating = :rating, lesson = :lesson, notes = :notes, tags = :tags "
                "WHERE id = :id",
                {**fields, "updated": _now(), "id": entry_id},
            )
            self._db.commit()
            row = self._db.execute("SELECT * FROM paper_desk_journal WHERE id = ?", (entry_id,)).fetchone()
        return dict(row) if cursor.rowcount and row else None

    def delete_journal(self, entry_id: int) -> bool:
        with self._lock:
            cursor = self._db.execute("DELETE FROM paper_desk_journal WHERE id = ?", (entry_id,))
            self._db.commit()
        return cursor.rowcount == 1

    def close(self) -> None:
        with self._lock:
            self._db.close()
