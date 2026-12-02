"""Thread-safe shared state between scanner and web dashboard."""
from __future__ import annotations

import json
import logging
import os
import queue
import threading
from collections import deque
from datetime import datetime
from typing import List, Optional
from zoneinfo import ZoneInfo

_IST = ZoneInfo("Asia/Kolkata")
logger = logging.getLogger(__name__)

_BASE = os.path.dirname(os.path.abspath(__file__))
_SIGNALS_DIR = os.path.join(_BASE, "signal_history")


def fno_signals_file(d: Optional[datetime] = None) -> str:
    """Path to today's (IST) persisted FNO signals JSON file."""
    day = (d or datetime.now(_IST)).strftime("%Y-%m-%d")
    return os.path.join(_SIGNALS_DIR, f"fno_signals_{day}.json")


class SharedState:
    def __init__(self, max_signals: int = 500):
        self._lock = threading.Lock()
        self.signals: deque = deque(maxlen=max_signals)
        self.scanner_running: bool = False
        self.last_scan_time: Optional[datetime] = None
        self.scan_count: int = 0
        self.symbols_total: int = 0
        self.buy_count: int = 0
        self.sell_count: int = 0
        self.scanner = None   # set by main.py after scanner.initialize()
        self.fno_status: dict = {}   # set by FNOScanner each cycle

        # Optional JSON persistence (survives restarts + cross-process inject)
        self._persist_path: Optional[str] = None
        # Optional SQLite store (storage.signal_store.SignalStore) for history + outcomes
        self.store = None
        self.tracker = None   # performance.tracker.OutcomeTracker, set by main.py
        self.paper = None     # paper.trader.PaperTrader, set by main.py
        self.market_context: Optional[dict] = None   # latest market/context.py snapshot

        # SSE: list of per-client queues
        self._sse_clients: List[queue.Queue] = []
        self._sse_lock = threading.Lock()

    # ── Signals ──────────────────────────────────────────────────────────────

    def add_signal(self, sig: dict):
        with self._lock:
            self.signals.appendleft(sig)
            if sig.get("signal") == "BUY":
                self.buy_count += 1
            else:
                self.sell_count += 1
        self._append_persist(sig)
        self._store_add(sig)
        self._push_sse({"type": "signal", "data": sig})

    def attach_store(self, store):
        """Persist every signal to SQLite and serve signal lists from it."""
        self.store = store

    def _store_add(self, sig: dict):
        if self.store is None:
            return
        try:
            self.store.add(sig)
        except Exception:
            logger.exception("Could not store signal %s", sig.get("symbol"))

    def get_signals(self, limit: int = 200) -> list:
        """Return today's (IST) signals, merging in-memory + persisted file."""
        today_ist = datetime.now(_IST).date()
        if self.store is not None:
            try:
                return self.store.query(start=today_ist.isoformat(), end=today_ist.isoformat(),
                                        limit=limit, include_demo=True)
            except Exception:
                logger.exception("Signal store query failed; falling back to memory")
        with self._lock:
            mem = list(self.signals)
        merged = {}
        for s in self._read_persisted() + mem:   # in-memory wins on conflict
            merged[self._sig_key(s)] = s
        result = [s for s in merged.values() if self._is_today(s, today_ist)]
        result.sort(key=lambda s: s.get("time", ""), reverse=True)
        return result[:limit]

    @staticmethod
    def _is_today(s: dict, today) -> bool:
        try:
            ts = datetime.fromisoformat(s["time"])
            ts_date = ts.date() if ts.tzinfo is None else ts.astimezone(_IST).date()
            return ts_date == today
        except Exception:
            return True

    # ── Persistence ──────────────────────────────────────────────────────────

    def enable_persistence(self, path: str):
        """Persist signals to a JSON file so they survive restarts and can be
        injected by external tools (e.g. the replay script). Loads any
        existing signals from the file into memory."""
        self._persist_path = path
        os.makedirs(os.path.dirname(path), exist_ok=True)
        loaded = self._read_persisted()
        with self._lock:
            have = {self._sig_key(s) for s in self.signals}
            for s in loaded:
                if self._sig_key(s) not in have:
                    self.signals.append(s)

    @staticmethod
    def _sig_key(s: dict) -> str:
        return f"{s.get('time','')}|{s.get('signal','')}|{s.get('symbol','')}"

    def _read_persisted(self) -> list:
        if not self._persist_path or not os.path.exists(self._persist_path):
            return []
        try:
            with open(self._persist_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, list) else []
        except Exception:
            return []

    def _write_persisted(self, sigs: list):
        if not self._persist_path:
            return
        try:
            os.makedirs(os.path.dirname(self._persist_path), exist_ok=True)
            tmp = self._persist_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(sigs, f, ensure_ascii=False, indent=2)
            os.replace(tmp, self._persist_path)
        except Exception:
            pass

    def _append_persist(self, sig: dict):
        if not self._persist_path:
            return
        combined = {self._sig_key(s): s for s in self._read_persisted()}
        combined[self._sig_key(sig)] = sig
        ordered = sorted(combined.values(), key=lambda s: s.get("time", ""))
        self._write_persisted(ordered)

    def persist_signals(self, sigs: list):
        """Merge a batch of signal dicts into the persistence file and memory.
        Used by the replay tool to inject reconstructed signals."""
        if not sigs:
            return
        combined = {self._sig_key(s): s for s in self._read_persisted()}
        for s in sigs:
            combined[self._sig_key(s)] = s
        ordered = sorted(combined.values(), key=lambda s: s.get("time", ""))
        self._write_persisted(ordered)
        for s in sorted(sigs, key=lambda s: s.get("time", "")):
            self._store_add(s)
        with self._lock:
            have = {self._sig_key(s) for s in self.signals}
            for s in sigs:
                if self._sig_key(s) not in have:
                    self.signals.appendleft(s)

    # ── Scan stats ───────────────────────────────────────────────────────────

    def set_running(self, running: bool):
        self.scanner_running = running
        self._push_sse({"type": "status", "running": running})

    def update_scan_stats(self, symbols_scanned: int):
        with self._lock:
            self.last_scan_time = datetime.now()
            self.scan_count += 1
            self.symbols_total = symbols_scanned

    def to_status_dict(self) -> dict:
        with self._lock:
            return {
                "running": self.scanner_running,
                "last_scan": self.last_scan_time.strftime("%H:%M:%S") if self.last_scan_time else "—",
                "scan_count": self.scan_count,
                "symbols_total": self.symbols_total,
                "buy_count": self.buy_count,
                "sell_count": self.sell_count,
                "total_signals": self.buy_count + self.sell_count,
            }

    # ── SSE ──────────────────────────────────────────────────────────────────

    def register_sse_client(self) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=50)
        with self._sse_lock:
            self._sse_clients.append(q)
        return q

    def unregister_sse_client(self, q: queue.Queue):
        with self._sse_lock:
            try:
                self._sse_clients.remove(q)
            except ValueError:
                pass

    def _push_sse(self, payload: dict):
        msg = json.dumps(payload)
        with self._sse_lock:
            dead = []
            for q in self._sse_clients:
                try:
                    q.put_nowait(msg)
                except queue.Full:
                    dead.append(q)
            for q in dead:
                self._sse_clients.remove(q)


# Singleton — imported by both scanner and dashboard
state = SharedState()
