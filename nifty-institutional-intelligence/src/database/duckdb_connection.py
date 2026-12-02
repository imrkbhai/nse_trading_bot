from __future__ import annotations
from contextlib import contextmanager
from pathlib import Path
import duckdb
from src.config.settings import Config


class DuckDBConnection:
    def __init__(self, db_path=None) -> None:
        self.db_path = Path(db_path or Config.DB_PATH)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)

    @contextmanager
    def connect(self):
        conn = duckdb.connect(str(self.db_path))
        try:
            yield conn
        finally:
            conn.close()
