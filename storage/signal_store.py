"""SQLite store for every published signal and its tracked outcome.

Entries (BUY/SELL, BUY_CE/BUY_PE) start OPEN and are closed by the outcome
tracker (equity / TradingView) or by the FNO engine's own exit events
(CE_T1/CE_T2/CE_SL, ...), which are paired with the latest open entry of the
same side on the same day.
"""
from __future__ import annotations

import json
import logging
import sqlite3
import threading
from datetime import datetime
from pathlib import Path
from typing import Iterable, List, Optional
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

IST = ZoneInfo("Asia/Kolkata")

FNO_ENTRY_TYPES = {"BUY_CE", "BUY_PE"}
FNO_SOURCES = ("fno",)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS signals (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    sig_key      TEXT UNIQUE NOT NULL,
    time         TEXT NOT NULL,
    day          TEXT NOT NULL,
    source       TEXT NOT NULL,
    kind         TEXT NOT NULL,
    symbol       TEXT,
    side         TEXT,
    signal_type  TEXT,
    entry        REAL,
    target       REAL,
    stop_loss    REAL,
    confidence   REAL,
    status       TEXT NOT NULL,
    outcome      TEXT,
    exit_price   REAL,
    exit_time    TEXT,
    pnl_pts      REAL,
    r_multiple   REAL,
    booked_pct   REAL DEFAULT 0,
    partial_pnl  REAL DEFAULT 0,
    payload      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_signals_day ON signals(day);
CREATE INDEX IF NOT EXISTS ix_signals_status ON signals(status);
"""

_COLUMNS = ("id", "time", "day", "source", "kind", "symbol", "side", "signal_type", "entry", "target",
            "stop_loss", "confidence", "status", "outcome", "exit_price", "exit_time", "pnl_pts",
            "r_multiple", "booked_pct", "partial_pnl")


def normalize_time(value) -> str:
    """ISO 'YYYY-MM-DDTHH:MM:SS' in IST (naive inputs are assumed to be IST already)."""
    if isinstance(value, datetime):
        ts = value
    else:
        try:
            ts = datetime.fromisoformat(str(value or "").strip().replace("Z", "+00:00"))
        except ValueError:
            ts = datetime.now(IST)
    if ts.tzinfo is not None:
        ts = ts.astimezone(IST).replace(tzinfo=None)
    return ts.replace(microsecond=0).isoformat()


def classify_source(sig: dict) -> str:
    if sig.get("source"):
        return str(sig["source"]).lower()
    return "fno" if sig.get("signal_type") else "equity"


def _num(value) -> Optional[float]:
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return f if f == f else None  # drop NaN


def risk_per_unit(side: str, entry: Optional[float], stop: Optional[float]) -> Optional[float]:
    """Initial risk in price points, or None if the stop is missing or on the wrong side."""
    if entry is None or stop is None or entry <= 0 or stop <= 0:
        return None
    risk = entry - stop if side == "BUY" else stop - entry
    return risk if risk > 0 else None


class SignalStore:
    def __init__(self, path):
        in_memory = str(path) == ":memory:"
        if not in_memory:
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.path = str(path)
        self._lock = threading.RLock()
        self._db = sqlite3.connect(self.path, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        with self._lock:
            if not in_memory:
                self._db.execute("PRAGMA journal_mode=WAL")
            self._db.executescript(_SCHEMA)
            self._db.commit()

    def shutdown(self):
        with self._lock:
            self._db.close()

    # ── Writes ────────────────────────────────────────────────────────────────

    def add(self, sig: dict) -> bool:
        """Insert a signal; returns False if it was already stored."""
        source = classify_source(sig)
        ts = normalize_time(sig.get("time"))
        signal_type = str(sig.get("signal_type") or "")
        raw_side = str(sig.get("signal") or "").upper()

        if source in FNO_SOURCES:
            is_entry = signal_type in FNO_ENTRY_TYPES
            side = "BUY" if is_entry else ""
        else:
            is_entry = raw_side in ("BUY", "SELL")
            side = raw_side if is_entry else ""
        # Demo signals are shown but never tracked or counted in performance.
        status = "OPEN" if is_entry and source != "demo" else "INFO"

        key = f"{ts}|{raw_side}|{signal_type}|{sig.get('symbol', '')}|{source}"
        row = (
            key, ts, ts[:10], source, "ENTRY" if is_entry else "EVENT", sig.get("symbol"), side,
            signal_type or raw_side, _num(sig.get("price")), _num(sig.get("target")),
            _num(sig.get("stop_loss")), _num(sig.get("confidence")), status,
            json.dumps(sig, ensure_ascii=False, default=str),
        )
        with self._lock:
            cur = self._db.execute(
                "INSERT OR IGNORE INTO signals (sig_key, time, day, source, kind, symbol, side, signal_type,"
                " entry, target, stop_loss, confidence, status, payload) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                row,
            )
            inserted = cur.rowcount > 0
            if inserted and source in FNO_SOURCES and not is_entry:
                self._apply_fno_event(sig, signal_type, ts, source)
            self._db.commit()
        return inserted

    def _apply_fno_event(self, sig: dict, signal_type: str, ts: str, source: str = "fno"):
        side, _, kind = signal_type.partition("_")
        if side not in ("CE", "PE") or kind not in ("T1", "T2", "SL"):
            return
        entry = self._db.execute(
            "SELECT * FROM signals WHERE source=? AND kind='ENTRY' AND status='OPEN'"
            " AND signal_type=? AND day=? AND time<=? ORDER BY time DESC LIMIT 1",
            (source, f"BUY_{side}", ts[:10], ts),
        ).fetchone()
        if entry is None:
            return
        pnl = _num(sig.get("pnl_pts"))
        if kind == "T1":
            self._db.execute(
                "UPDATE signals SET outcome='T1', booked_pct=?, partial_pnl=? WHERE id=?",
                (_num(sig.get("booked_pct")) or 0.0, pnl or 0.0, entry["id"]),
            )
            return
        pnl = pnl or 0.0
        if kind == "T2":
            outcome = "TARGET"
        else:
            outcome = "STOP" if pnl < 0 else ("BREAKEVEN" if pnl == 0 else "PARTIAL")
        self._close_row(entry, outcome, _num(sig.get("exit_price")), ts, pnl)

    def _close_row(self, row, outcome: str, exit_price: Optional[float], exit_time: str,
                   pnl: Optional[float]):
        risk = risk_per_unit(row["side"], row["entry"], row["stop_loss"])
        r_mult = round(pnl / risk, 3) if (pnl is not None and risk) else None
        self._db.execute(
            "UPDATE signals SET status='CLOSED', outcome=?, exit_price=?, exit_time=?, pnl_pts=?,"
            " r_multiple=? WHERE id=?",
            (outcome, exit_price, exit_time, None if pnl is None else round(pnl, 2), r_mult, row["id"]),
        )

    def close_signal(self, signal_id: int, outcome: str, exit_price: Optional[float], exit_time,
                     pnl: Optional[float] = None) -> bool:
        """Close an open entry. P&L defaults to the move from entry to exit in the trade's
        direction, including any quantity already booked at T1."""
        with self._lock:
            row = self._db.execute("SELECT * FROM signals WHERE id=?", (signal_id,)).fetchone()
            if row is None or row["status"] != "OPEN":
                return False
            if pnl is None and exit_price is not None and row["entry"] is not None:
                move = exit_price - row["entry"]
                pnl = move if row["side"] == "BUY" else -move
                if row["booked_pct"]:
                    booked = row["booked_pct"] / 100.0
                    pnl = (row["partial_pnl"] or 0.0) + (1 - booked) * pnl
            self._close_row(row, outcome, exit_price, normalize_time(exit_time), pnl)
            self._db.commit()
            return True

    def import_json_files(self, paths: Iterable[Path]) -> int:
        """Import legacy signal_history JSON files (idempotent)."""
        sigs = []
        for p in paths:
            try:
                data = json.loads(Path(p).read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                logger.warning("Skipping %s: %s", p, exc)
                continue
            if isinstance(data, list):
                sigs.extend(s for s in data if isinstance(s, dict))
        sigs.sort(key=lambda s: normalize_time(s.get("time")))
        return sum(self.add(s) for s in sigs)

    # ── Reads ─────────────────────────────────────────────────────────────────

    @staticmethod
    def _rows_to_dicts(rows) -> List[dict]:
        out = []
        for r in rows:
            try:
                d = json.loads(r["payload"])
            except ValueError:
                d = {}
            d.update({c: r[c] for c in _COLUMNS})
            out.append(d)
        return out

    def query(self, start: Optional[str] = None, end: Optional[str] = None, source: Optional[str] = None,
              status: Optional[str] = None, kind: Optional[str] = None, symbol: Optional[str] = None,
              limit: int = 1000, include_demo: bool = False) -> List[dict]:
        sql, args = ["SELECT * FROM signals WHERE 1=1"], []
        for clause, value in (("day>=?", start), ("day<=?", end), ("status=?", status), ("kind=?", kind)):
            if value:
                sql.append(f"AND {clause}")
                args.append(value)
        if source:
            sql.append("AND source=?")
            args.append(source)
        elif not include_demo:
            sql.append("AND source!='demo'")
        if symbol:
            sql.append("AND symbol LIKE ?")
            args.append(f"%{symbol}%")
        sql.append("ORDER BY time DESC LIMIT ?")
        args.append(int(limit))
        with self._lock:
            rows = self._db.execute(" ".join(sql), args).fetchall()
        return self._rows_to_dicts(rows)

    def open_entries(self, sources: Iterable[str]) -> List[dict]:
        sources = list(sources)
        if not sources:
            return []
        marks = ",".join("?" * len(sources))
        with self._lock:
            rows = self._db.execute(
                f"SELECT * FROM signals WHERE kind='ENTRY' AND status='OPEN' AND source IN ({marks})"
                " ORDER BY time", sources,
            ).fetchall()
        return self._rows_to_dicts(rows)

    def get(self, signal_id: int) -> Optional[dict]:
        with self._lock:
            row = self._db.execute("SELECT * FROM signals WHERE id=?", (signal_id,)).fetchone()
        return self._rows_to_dicts([row])[0] if row else None

    def healthy(self) -> bool:
        try:
            with self._lock:
                self._db.execute("SELECT 1").fetchone()
            return True
        except sqlite3.Error:
            return False
