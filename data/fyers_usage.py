"""Counts this bot's Fyers API calls per IST day (Standard plan: 5,000 requests/day, 5/second).

The count is saved to db/fyers_usage.json so a restart keeps the day's total.
"""
from __future__ import annotations

import json
import threading
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

DAILY_LIMIT = 5000
SAVE_EVERY = 10

_IST = ZoneInfo("Asia/Kolkata")
_lock = threading.Lock()
_path = Path(__file__).resolve().parent.parent / "db" / "fyers_usage.json"
_state = {"date": "", "count": 0, "limit_hit": False}


def _today() -> str:
    return datetime.now(_IST).date().isoformat()


def _save() -> None:
    try:
        _path.parent.mkdir(parents=True, exist_ok=True)
        _path.write_text(json.dumps(_state), encoding="utf-8")
    except OSError:
        pass


def _roll() -> None:
    if _state["date"] != _today():
        _state.update(date=_today(), count=0, limit_hit=False)


def load(path: Path = None) -> None:
    global _path
    with _lock:
        if path is not None:
            _path = path
        try:
            saved = json.loads(_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            saved = {}
        _state.update(date="", count=0, limit_hit=False)
        if saved.get("date") == _today():
            _state.update(date=saved["date"], count=int(saved.get("count", 0)), limit_hit=bool(saved.get("limit_hit")))
        _roll()


def record(response=None) -> None:
    """Count one API call; a 'requests/day' error reply marks the daily limit as reached."""
    with _lock:
        _roll()
        _state["count"] += 1
        message = str(response.get("message", "")) if isinstance(response, dict) else ""
        if "requests/day" in message and not _state["limit_hit"]:
            _state["limit_hit"] = True
            _save()
        elif _state["count"] % SAVE_EVERY == 0:
            _save()


def snapshot() -> dict:
    with _lock:
        _roll()
        return {**_state, "limit": DAILY_LIMIT}


load()
