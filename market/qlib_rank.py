"""Dashboard side of the Qlib ranking prototype.

The bot never imports Qlib: training runs research/qlib_rank.py with the separate
.venv-qlib interpreter as a child process, and the dashboard reads the JSON it writes.
"""
from __future__ import annotations

import json
import subprocess
import threading
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import Optional

TRAIN_TIMEOUT_SECONDS = 3 * 60 * 60


class QlibRankService:
    def __init__(self, project_root: Path):
        self.root = Path(project_root)
        self.python = self.root / ".venv-qlib" / "Scripts" / "python.exe"
        self.script = self.root / "research" / "qlib_rank.py"
        self.output = self.root / "db" / "qlib_rank.json"
        self._lock = threading.Lock()
        self._job: dict = {"state": "idle"}
        self._log: deque[str] = deque(maxlen=60)

    def environment(self) -> dict:
        if not self.python.is_file():
            return {"ready": False, "message": "The Qlib environment (.venv-qlib) is missing; see requirements-qlib.txt."}
        site = self.root / ".venv-qlib" / "Lib" / "site-packages"
        if not (site / "qlib").is_dir() or not (site / "lightgbm").is_dir():
            return {"ready": False, "message": "Qlib is not installed in .venv-qlib yet; see requirements-qlib.txt."}
        return {"ready": True, "message": "Qlib environment ready."}

    def ranking(self) -> Optional[dict]:
        try:
            return json.loads(self.output.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None

    def status(self) -> dict:
        with self._lock:
            job = dict(self._job)
            job["log"] = list(self._log)[-15:]
        return {"environment": self.environment(), "job": job}

    def start(self, top: int = 200, top_k: int = 20) -> dict:
        env = self.environment()
        if not env["ready"]:
            raise RuntimeError(env["message"])
        if not (20 <= top <= 500 and 5 <= top_k <= 50):
            raise ValueError("top must be 20-500 and top_k 5-50.")
        with self._lock:
            if self._job.get("state") == "running":
                raise RuntimeError("A Qlib training run is already in progress.")
            self._job = {"state": "running", "started_at": datetime.now().astimezone().isoformat(timespec="seconds"),
                         "top": top, "top_k": top_k}
            self._log.clear()
        threading.Thread(target=self._run, args=(top, top_k), daemon=True, name="qlib-train").start()
        return self.status()

    def _run(self, top: int, top_k: int) -> None:
        cmd = [str(self.python), "-u", str(self.script), "--top", str(top), "--top-k", str(top_k)]
        try:
            proc = subprocess.Popen(cmd, cwd=self.root, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                    text=True, encoding="utf-8", errors="replace")
            timer = threading.Timer(TRAIN_TIMEOUT_SECONDS, proc.kill)
            timer.start()
            try:
                for line in proc.stdout:
                    line = line.rstrip()
                    if line:
                        with self._lock:
                            self._log.append(line[:300])
                code = proc.wait()
            finally:
                timer.cancel()
            state, error = ("done", None) if code == 0 else ("failed", f"Training exited with code {code}.")
        except OSError as exc:
            state, error = "failed", f"Could not start training: {exc}"
        with self._lock:
            self._job.update(state=state, error=error,
                             finished_at=datetime.now().astimezone().isoformat(timespec="seconds"))
