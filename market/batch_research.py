"""Batch AI research: run the TradingAgents research CLI over a list of NSE stocks and keep the reports.

Stocks run one at a time through the dashboard's TradingAgentsRunner, which allows a single active run,
so a manual AI Research run simply makes the batch wait its turn. Each finished report is saved as
db/research_batches/<batch>/<SYMBOL>.json and the batch's progress in index.json, so results survive a
restart. Research only; nothing here creates signals or places orders.
"""
from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)
IST = ZoneInfo("Asia/Kolkata")
ROOT = Path(__file__).resolve().parent.parent
BATCH_DIR = ROOT / "db" / "research_batches"
MAX_ITEMS = 20
SYMBOL_RE = re.compile(r"^[A-Z0-9&.-]{1,25}$")
ID_RE = re.compile(r"^[0-9a-f]{12}$")
POLL_SECONDS = 3.0


def now_iso() -> str:
    return datetime.now(IST).isoformat(timespec="seconds")


def clean_symbol(value: str) -> str:
    sym = str(value or "").upper().strip()
    sym = re.sub(r"^[A-Z_]+:", "", sym)
    return re.sub(r"-(EQ|INDEX)$", "", sym)


def build_question(item: dict) -> str:
    sym = item["symbol"]
    plan = ""
    if item.get("side") in ("LONG", "SHORT") and item.get("entry"):
        plan = (f" I am considering an intraday {item['side'].lower()} near ₹{item['entry']}"
                + (f", stop ₹{item['stop']}" if item.get("stop") else "")
                + (f", target ₹{item['target']}" if item.get("target") else "") + ".")
    note = f" Context: {item['note']}." if item.get("note") else ""
    return (f"Research {sym} (NSE India, {sym}.NS).{plan}{note} Summarise the latest news, results and corporate "
            f"actions, the price trend and key levels, and the main risks{' to this trade' if plan else ''}, "
            "including what would invalidate the view. Cite sources and note any data gaps.")


class BatchResearchService:
    def __init__(self, runner, base_dir: Path = BATCH_DIR, poll: float = POLL_SECONDS,
                 sleep: Callable[[float], None] = time.sleep):
        self.runner = runner
        self.base = Path(base_dir)
        self.poll = poll
        self._sleep = sleep
        self._lock = threading.Lock()
        self._active: Optional[str] = None
        self._live: Optional[dict] = None
        self._cancel = threading.Event()
        self._mark_interrupted()

    # storage ---------------------------------------------------------------
    def _index_path(self, batch_id: str) -> Path:
        if not ID_RE.match(batch_id or ""):
            raise ValueError("Invalid batch id")
        return self.base / batch_id / "index.json"

    def _read(self, batch_id: str) -> Optional[dict]:
        path = self._index_path(batch_id)
        with self._lock:
            if self._live and self._live["id"] == batch_id:      # the running batch is served from memory
                return json.loads(json.dumps(self._live))
        for _ in range(5):
            try:
                return json.loads(path.read_text(encoding="utf-8"))
            except FileNotFoundError:
                return None
            except (PermissionError, ValueError):                 # Windows: being replaced right now
                time.sleep(0.05)
        return None

    def _write(self, batch: dict) -> None:
        path = self._index_path(batch["id"])
        path.parent.mkdir(parents=True, exist_ok=True)
        with self._lock:
            if self._live is not None and self._live["id"] == batch["id"]:
                self._live = json.loads(json.dumps(batch))
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(batch, indent=1), encoding="utf-8")
        for attempt in range(10):
            try:
                os.replace(tmp, path)
                return
            except PermissionError:                               # a reader has the file open (Windows)
                if attempt == 9:
                    raise
                time.sleep(0.05)

    def _mark_interrupted(self) -> None:
        for path in self.base.glob("*/index.json") if self.base.exists() else []:
            try:
                batch = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if batch.get("state") == "running":
                batch["state"] = "interrupted"
                for item in batch["items"]:
                    if item["status"] in ("queued", "running"):
                        item["status"] = "skipped"
                self._write(batch)

    # queries ---------------------------------------------------------------
    def list(self) -> list[dict]:
        out = []
        for path in self.base.glob("*/index.json") if self.base.exists() else []:
            try:
                batch = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            counts = {s: sum(i["status"] == s for i in batch["items"]) for s in ("completed", "failed", "queued", "running", "skipped")}
            out.append({k: batch.get(k) for k in ("id", "title", "source", "analysis_type", "state", "created_at", "finished_at")}
                       | {"total": len(batch["items"]), **counts})
        return sorted(out, key=lambda b: b["created_at"] or "", reverse=True)

    def get(self, batch_id: str) -> Optional[dict]:
        return self._read(batch_id)

    def report(self, batch_id: str, symbol: str) -> Optional[dict]:
        sym = clean_symbol(symbol)
        if not SYMBOL_RE.match(sym):
            raise ValueError("Invalid symbol")
        path = self._index_path(batch_id).parent / f"{sym}.json"
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None

    # running ---------------------------------------------------------------
    def start(self, items: list[dict], title: str, source: str, analysis_type: str = "company") -> dict:
        seen, clean = set(), []
        for item in items:
            sym = clean_symbol(item.get("symbol"))
            if not SYMBOL_RE.match(sym) or sym in seen:
                continue
            seen.add(sym)
            entry = {"symbol": sym, "status": "queued"}
            for k in ("side", "entry", "stop", "target"):
                if item.get(k) is not None:
                    entry[k] = item[k]
            if item.get("note"):
                entry["note"] = str(item["note"])[:200]
            clean.append(entry)
        if not clean:
            raise ValueError("No valid NSE symbols to research")
        if len(clean) > MAX_ITEMS:
            raise ValueError(f"A batch can research at most {MAX_ITEMS} stocks")
        self.runner.validate_request({"analysis_type": analysis_type, "question": build_question(clean[0])})
        status = self.runner.status()
        if not status.get("available"):
            raise RuntimeError(status.get("message") or "TradingAgents is not available")
        with self._lock:
            if self._active:
                raise RuntimeError("A research batch is already running")
            batch = {"id": uuid.uuid4().hex[:12], "title": str(title)[:120], "source": source,
                     "analysis_type": analysis_type, "state": "running", "created_at": now_iso(),
                     "finished_at": None, "items": clean}
            self._active = batch["id"]
            self._live = json.loads(json.dumps(batch))
            self._cancel.clear()
        self._write(batch)
        threading.Thread(target=self._run, args=(batch["id"],), daemon=True, name=f"batch-{batch['id']}").start()
        return batch

    def cancel(self, batch_id: str) -> bool:
        with self._lock:
            if self._active != batch_id:
                return False
            self._cancel.set()
            return True

    def active(self) -> Optional[str]:
        return self._active

    def _run(self, batch_id: str) -> None:
        from dashboard.tradingagents import TradingAgentsBusy, TradingAgentsError, TradingAgentsUnavailable

        batch = self._read(batch_id)
        try:
            for item in batch["items"]:
                if self._cancel.is_set():
                    break
                item.update(status="running", started_at=now_iso())
                self._write(batch)
                body = {"analysis_type": batch["analysis_type"], "question": build_question(item)}
                run_id = None
                while run_id is None and not self._cancel.is_set():
                    try:
                        run_id = self.runner.start(body)["id"]
                    except TradingAgentsBusy:            # a manual run is in progress: wait for it
                        self._sleep(self.poll * 5)
                    except (TradingAgentsUnavailable, TradingAgentsError) as exc:
                        item.update(status="failed", error=str(exc)[:500])
                        break
                if run_id is None:
                    if item["status"] == "running":
                        item["status"] = "skipped"
                    self._write(batch)
                    continue
                job = self.runner.get(run_id)
                while job and job.get("status") in ("queued", "running"):
                    self._sleep(self.poll)
                    job = self.runner.get(run_id)
                if job and job.get("status") == "completed":
                    report = {"symbol": item["symbol"], "batch": batch_id, "question": body["question"],
                              "analysis_type": batch["analysis_type"], "answer": job.get("answer", ""),
                              "sources": job.get("sources") or [], "notice": job.get("notice"),
                              "completed_at": now_iso()}
                    (self.base / batch_id / f"{item['symbol']}.json").write_text(json.dumps(report, indent=1), encoding="utf-8")
                    item.update(status="completed", completed_at=report["completed_at"], partial=bool(job.get("notice")))
                else:
                    item.update(status="failed", error=str((job or {}).get("error") or "Run disappeared")[:500])
                self._write(batch)
            for item in batch["items"]:
                if item["status"] == "queued":
                    item["status"] = "skipped"
            batch["state"] = "cancelled" if self._cancel.is_set() else "done"
        except Exception as exc:
            logger.exception("Research batch %s failed", batch_id)
            batch["state"], batch["error"] = "failed", str(exc)[:500]
        finally:
            batch["finished_at"] = now_iso()
            try:
                self._write(batch)
            except OSError as exc:
                logger.error("Could not save research batch %s: %s", batch_id, exc)
            with self._lock:
                self._active = None
                self._live = None
