"""Run the vendored Market Lab app (third_party/market-lab, MIT) unmodified as a local helper process.

The upstream app is its own HTTP server (live price stream, settings, replay). The bot starts it on
demand on 127.0.0.1:MARKETLAB_PORT and the dashboard proxies its pages and API under /market-lab.
"""
from __future__ import annotations

import atexit
import logging
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Optional

import requests

MARKET_LAB_DIR = Path(__file__).resolve().parents[1] / "third_party" / "market-lab"
PORT = int(os.getenv("MARKETLAB_PORT", "8810"))
LOG_PATH = Path(__file__).resolve().parents[1] / "logs" / "market_lab.log"
_LOGGER = logging.getLogger(__name__)

# Loopback traffic must never go through a corporate HTTP proxy from the environment.
_SESSION = requests.Session()
_SESSION.trust_env = False


class MarketLabProcess:
    def __init__(self, directory: Path = MARKET_LAB_DIR, port: int = PORT, python: str = sys.executable,
                 log_path: Path = LOG_PATH):
        self.directory, self.port, self.python, self.log_path = directory, port, python, log_path
        self.base = f"http://127.0.0.1:{port}"
        self._proc: Optional[subprocess.Popen] = None
        self._lock = threading.Lock()

    def alive(self) -> bool:
        try:
            return _SESSION.get(self.base + "/api/status", timeout=2).ok
        except requests.RequestException:
            return False

    def ensure(self, wait: float = 30.0) -> None:
        """Start the app if nothing answers on the port (an already running Market Lab is reused)."""
        with self._lock:
            if self.alive():
                return
            if self._proc is None or self._proc.poll() is not None:
                if not (self.directory / "app.py").is_file():
                    raise FileNotFoundError(f"Vendored Market Lab is missing: {self.directory}")
                self.log_path.parent.mkdir(parents=True, exist_ok=True)
                log = open(self.log_path, "ab")
                env = dict(os.environ, MARKETLAB_PORT=str(self.port), PYTHONIOENCODING="utf-8")
                flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
                self._proc = subprocess.Popen([self.python, "app.py"], cwd=self.directory, env=env,
                                              stdout=log, stderr=subprocess.STDOUT, creationflags=flags)
                log.close()
                _LOGGER.info("Started Market Lab (pid %s) on %s", self._proc.pid, self.base)
            end = time.monotonic() + wait
            while time.monotonic() < end:
                if self.alive():
                    return
                if self._proc.poll() is not None:
                    raise RuntimeError(f"Market Lab exited (code {self._proc.returncode}); see {self.log_path}")
                time.sleep(0.5)
            raise TimeoutError(f"Market Lab did not answer on {self.base} within {wait:.0f}s")

    def stop(self) -> None:
        with self._lock:
            if self._proc is not None and self._proc.poll() is None:
                self._proc.terminate()
                try:
                    self._proc.wait(5)
                except subprocess.TimeoutExpired:
                    self._proc.kill()
            self._proc = None

    def request(self, method: str, path: str, **kwargs) -> requests.Response:
        self.ensure()
        return _SESSION.request(method, self.base + path, **kwargs)


_PROCESS: Optional[MarketLabProcess] = None
_PROCESS_LOCK = threading.Lock()


def get_process() -> MarketLabProcess:
    global _PROCESS
    with _PROCESS_LOCK:
        if _PROCESS is None:
            _PROCESS = MarketLabProcess()
            atexit.register(_PROCESS.stop)
        return _PROCESS


def market_lab_get(path: str, params: Optional[dict] = None, timeout: float = 60.0) -> dict:
    """GET a Market Lab API path and return its JSON (raises on HTTP errors)."""
    resp = get_process().request("GET", path, params=params, timeout=timeout)
    resp.raise_for_status()
    return resp.json()
