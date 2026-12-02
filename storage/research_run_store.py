"""SQLite persistence for analysis-only AI research runs."""
from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path


class ResearchRunStore:
    def __init__(self, path: str | Path):
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._db = sqlite3.connect(self.path, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._db.execute("""
            CREATE TABLE IF NOT EXISTS ai_research_runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                job_id TEXT UNIQUE NOT NULL,
                created_at TEXT NOT NULL,
                params_json TEXT NOT NULL,
                result_json TEXT NOT NULL
            )
        """)
        self._db.commit()

    def save(self, job_id: str, params: dict, result: dict) -> int:
        created_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with self._lock:
            cursor = self._db.execute(
                "INSERT INTO ai_research_runs(job_id, created_at, params_json, result_json) VALUES (?, ?, ?, ?)",
                (job_id, created_at, json.dumps(params), json.dumps(result)),
            )
            self._db.commit()
        return int(cursor.lastrowid)

    def list(self, limit: int = 30) -> list[dict]:
        limit = max(1, min(int(limit), 100))
        with self._lock:
            rows = self._db.execute(
                "SELECT id, job_id, created_at, params_json, result_json "
                "FROM ai_research_runs ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        out = []
        for row in rows:
            params = json.loads(row["params_json"])
            result = json.loads(row["result_json"])
            out.append({
                "id": row["id"],
                "job_id": row["job_id"],
                "created_at": row["created_at"],
                "params": params,
                "summary": {
                    "tested": result.get("tested", 0),
                    "passed_count": result.get("passed_count", 0),
                    "winner_count": result.get("winner_count", 0),
                    "failed_count": result.get("failed_count", 0),
                    "failure_summary": result.get("failure_summary", {}),
                    "benchmark_returns": result.get("benchmark_returns", {}),
                    "periods": result.get("periods", {}),
                },
            })
        return out

    def get(self, run_id: int) -> dict | None:
        with self._lock:
            row = self._db.execute(
                "SELECT id, job_id, created_at, params_json, result_json "
                "FROM ai_research_runs WHERE id = ?",
                (run_id,),
            ).fetchone()
        if row is None:
            return None
        return {
            "id": row["id"],
            "job_id": row["job_id"],
            "created_at": row["created_at"],
            "params": json.loads(row["params_json"]),
            "result": json.loads(row["result_json"]),
        }

    def close(self) -> None:
        with self._lock:
            self._db.close()
