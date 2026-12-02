"""Start and stop the optional Wickline charting server."""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import Optional
from urllib.request import urlopen

logger = logging.getLogger(__name__)

WICKLINE_DIR = Path(__file__).resolve().parent / "wickline-main"
WICKLINE_URL = "http://127.0.0.1:5173"
_log_handle = None


def wickline_status() -> dict:
    try:
        with urlopen(f"{WICKLINE_URL}/api/health", timeout=1) as response:
            body = json.loads(response.read().decode("utf-8"))
            return body if body.get("app") == "wickline" else {}
    except (OSError, UnicodeDecodeError, ValueError):
        return {}


def wickline_healthy(require_bot_api: bool = False) -> bool:
    status = wickline_status()
    return bool(status) and (not require_bot_api or "bot-api" in status.get("features", []))


def start_wickline_sidecar() -> Optional[subprocess.Popen]:
    global _log_handle

    if wickline_healthy():
        if not wickline_healthy(require_bot_api=True):
            logger.warning(
                "Existing Wickline server at %s lacks the bot chart API; restart that server to enable Fyers and Pine",
                WICKLINE_URL,
            )
        else:
            logger.info("Using existing Wickline server at %s", WICKLINE_URL)
        return None

    node = shutil.which("node")
    if node is None:
        logger.warning("Wickline is unavailable: install Node.js 22 or newer and restart the bot")
        return None
    if not WICKLINE_DIR.is_dir():
        logger.error("Wickline source directory is missing: %s", WICKLINE_DIR)
        return None

    try:
        version = subprocess.run(
            [node, "--version"], check=True, capture_output=True, text=True, timeout=5
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError) as exc:
        logger.error("Could not check the Node.js version for Wickline: %s", exc)
        return None

    match = re.match(r"^v(\d+)\.", version)
    if not match or int(match.group(1)) < 22:
        logger.warning("Wickline requires Node.js 22 or newer; found %s", version or "unknown")
        return None

    log_path = Path(__file__).resolve().parent / "logs" / "wickline.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    _log_handle = log_path.open("a", encoding="utf-8")
    environment = os.environ.copy()
    environment.update({
        "HOST": "127.0.0.1",
        "PORT": "5173",
        "WICKLINE_BOT_API": os.environ.get("WICKLINE_BOT_API", "http://127.0.0.1:5000"),
    })
    creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)

    try:
        process = subprocess.Popen(
            [node, "server.mjs"],
            cwd=WICKLINE_DIR,
            env=environment,
            stdin=subprocess.DEVNULL,
            stdout=_log_handle,
            stderr=subprocess.STDOUT,
            creationflags=creation_flags,
        )
    except OSError as exc:
        logger.error("Could not start Wickline: %s", exc)
        _close_log()
        return None

    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        if wickline_healthy(require_bot_api=True):
            logger.info("Wickline started at %s (PID %s)", WICKLINE_URL, process.pid)
            return process
        if process.poll() is not None:
            logger.error(
                "Wickline exited during startup (code %s); see %s",
                process.returncode,
                log_path,
            )
            _close_log()
            return None
        time.sleep(0.25)

    logger.error("Wickline did not become healthy within 10 seconds; see %s", log_path)
    stop_wickline_sidecar(process)
    return None


def stop_wickline_sidecar(process: Optional[subprocess.Popen]) -> None:
    if process is not None and process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)
        logger.info("Wickline stopped")
    _close_log()


def _close_log() -> None:
    global _log_handle
    if _log_handle is not None:
        _log_handle.close()
        _log_handle = None
