"""NSE trading calendar: weekends, exchange holidays and session phases (IST)."""
from __future__ import annotations

import json
import logging
import os
import threading
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Dict, Optional
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

IST = ZoneInfo("Asia/Kolkata")
HOLIDAYS_FILE = Path(__file__).with_name("nse_holidays.json")

PRE_OPEN = time(9, 0)
OPEN = time(9, 15)
CLOSE = time(15, 30)

_cache: Dict[str, object] = {"mtime": None, "path": None, "data": {}}
_lock = threading.Lock()


def load_holidays(path: Optional[Path] = None) -> Dict[date, str]:
    """Holiday date -> name. Re-reads the JSON file whenever it changes on disk."""
    path = Path(path or os.getenv("NSE_HOLIDAYS_FILE") or HOLIDAYS_FILE)
    with _lock:
        try:
            mtime = path.stat().st_mtime
        except OSError:
            logger.warning("NSE holiday file not found: %s", path)
            return {}
        if _cache["path"] == path and _cache["mtime"] == mtime:
            return _cache["data"]  # type: ignore[return-value]
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            data = {date.fromisoformat(k): str(v) for k, v in raw.items() if not k.startswith("_")}
        except (ValueError, OSError) as exc:
            logger.error("Could not read NSE holidays from %s: %s", path, exc)
            data = {}
        _cache.update(mtime=mtime, path=path, data=data)
        return data


def holiday_name(d: date) -> Optional[str]:
    return load_holidays().get(d)


def is_trading_day(d: date) -> bool:
    return d.weekday() < 5 and d not in load_holidays()


def next_trading_day(d: date) -> date:
    d += timedelta(days=1)
    while not is_trading_day(d):
        d += timedelta(days=1)
    return d


def previous_trading_day(d: date) -> date:
    d -= timedelta(days=1)
    while not is_trading_day(d):
        d -= timedelta(days=1)
    return d


def market_status(now: Optional[datetime] = None) -> dict:
    """Current NSE cash-market phase: open, pre_open, closed, weekend or holiday."""
    now = (now or datetime.now(IST)).astimezone(IST)
    today, t = now.date(), now.time()
    holiday = holiday_name(today)

    if today.weekday() >= 5:
        phase, label = "weekend", "Weekend"
    elif holiday:
        phase, label = "holiday", f"Holiday: {holiday}"
    elif OPEN <= t <= CLOSE:
        phase, label = "open", "Market open"
    elif PRE_OPEN <= t < OPEN:
        phase, label = "pre_open", "Pre-open"
    else:
        phase, label = "closed", "Market closed"

    if phase == "open" or (phase == "pre_open"):
        next_open = datetime.combine(today, OPEN, IST)
    elif phase == "closed" and t < PRE_OPEN:
        next_open = datetime.combine(today, OPEN, IST)
    else:
        next_open = datetime.combine(next_trading_day(today), OPEN, IST)

    return {
        "phase": phase,
        "label": label,
        "is_open": phase == "open",
        "holiday": holiday,
        "next_open": next_open.isoformat(),
        "next_holiday": _next_holiday(today),
    }


def _next_holiday(today: date) -> Optional[dict]:
    upcoming = sorted((d, n) for d, n in load_holidays().items() if d >= today)
    if not upcoming:
        return None
    d, n = upcoming[0]
    return {"date": d.isoformat(), "name": n}
