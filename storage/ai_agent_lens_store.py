"""SQLite storage for validated AI Agent Lens packets, separate from trade signals."""
from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path

_SCHEMA = """
CREATE TABLE IF NOT EXISTS ai_agent_lens_packets (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    dedupe_key TEXT NOT NULL UNIQUE,
    schema TEXT NOT NULL,
    event TEXT NOT NULL,
    symbol TEXT NOT NULL,
    timeframe TEXT NOT NULL,
    packet_time TEXT NOT NULL,
    state_code TEXT,
    received_at TEXT NOT NULL,
    payload TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_ai_lens_time ON ai_agent_lens_packets(packet_time);
CREATE INDEX IF NOT EXISTS ix_ai_lens_symbol_time ON ai_agent_lens_packets(symbol, packet_time);
"""


class AIAgentLensStore:
    def __init__(self, path):
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._db = sqlite3.connect(self.path, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        if self.path != ":memory:":
            self._db.execute("PRAGMA journal_mode=WAL")
        self._db.executescript(_SCHEMA)
        self._db.commit()

    def close(self) -> None:
        with self._lock:
            self._db.close()

    def add(self, parsed: dict) -> tuple[int, bool]:
        """Insert a parsed packet; duplicate candle/event packets return the original id."""
        key = json.dumps(
            [parsed["symbol"], parsed["timeframe"], parsed["event"], parsed["time"]],
            ensure_ascii=False,
            separators=(",", ":"),
        )
        packet_json = json.dumps(parsed["packet"], ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        received = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with self._lock:
            cur = self._db.execute(
                "INSERT OR IGNORE INTO ai_agent_lens_packets "
                "(dedupe_key, schema, event, symbol, timeframe, packet_time, state_code, received_at, payload) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    key,
                    parsed["schema"],
                    parsed["event"],
                    parsed["symbol"],
                    parsed["timeframe"],
                    parsed["time"],
                    parsed["state_code"],
                    received,
                    packet_json,
                ),
            )
            inserted = cur.rowcount > 0
            packet_id = int(cur.lastrowid) if inserted else int(
                self._db.execute("SELECT id FROM ai_agent_lens_packets WHERE dedupe_key=?", (key,)).fetchone()["id"]
            )
            self._db.commit()
        return packet_id, inserted

    @staticmethod
    def _summary(row: sqlite3.Row) -> dict:
        payload = json.loads(row["payload"])
        scores = payload.get("scores") or {}
        return {
            "id": row["id"],
            "schema": row["schema"],
            "event": row["event"],
            "symbol": row["symbol"],
            "timeframe": row["timeframe"],
            "time": row["packet_time"],
            "state_code": row["state_code"],
            "received_at": row["received_at"],
            "regime": payload.get("regime"),
            "long_score": scores.get("long"),
            "short_score": scores.get("short"),
        }

    def list(self, limit: int = 100, symbol: str | None = None, event: str | None = None) -> list[dict]:
        limit = max(1, min(int(limit), 500))
        clauses, params = [], []
        if symbol:
            clauses.append("symbol=?")
            params.append(symbol.strip().upper())
        if event:
            clauses.append("event=?")
            params.append(event)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._lock:
            rows = self._db.execute(
                f"SELECT * FROM ai_agent_lens_packets{where} ORDER BY id DESC LIMIT ?",
                (*params, limit),
            ).fetchall()
        return [self._summary(row) for row in rows]

    def get(self, packet_id: int) -> dict | None:
        with self._lock:
            row = self._db.execute("SELECT * FROM ai_agent_lens_packets WHERE id=?", (packet_id,)).fetchone()
        if row is None:
            return None
        result = self._summary(row)
        result["packet"] = json.loads(row["payload"])
        return result
