"""NSE participant-wise open interest (FII, DII, Pro, Client) from NSE's daily archive files."""
from __future__ import annotations

import csv
import io
import logging
import re
import threading
import time
from datetime import date, datetime, timedelta
from typing import Callable, Optional

import requests

from market.holidays import IST, is_trading_day

logger = logging.getLogger(__name__)

PARTICIPANT_OI_URL = "https://nsearchives.nseindia.com/content/nsccl/fao_participant_oi_{d:%d%m%Y}.csv"
PARTICIPANT_OI_SOURCE = "NSE participant-wise open interest (nsearchives.nseindia.com)"
PARTICIPANTS = ("FII", "DII", "Pro", "Client")
MAX_DAYS = 60
_MISSING_RETRY_SECONDS = 600.0
_FIELDS = {
    "futureindexlong": "fut_idx_long",
    "futureindexshort": "fut_idx_short",
    "futurestocklong": "fut_stk_long",
    "futurestockshort": "fut_stk_short",
    "optionindexcalllong": "opt_idx_call_long",
    "optionindexputlong": "opt_idx_put_long",
    "optionindexcallshort": "opt_idx_call_short",
    "optionindexputshort": "opt_idx_put_short",
    "optionstockcalllong": "opt_stk_call_long",
    "optionstockputlong": "opt_stk_put_long",
    "optionstockcallshort": "opt_stk_call_short",
    "optionstockputshort": "opt_stk_put_short",
    "totallongcontracts": "total_long",
    "totalshortcontracts": "total_short",
}
_DELTA_FIELDS = ("fut_idx_long", "fut_idx_short", "fut_idx_net", "fut_stk_net", "opt_idx_call_net", "opt_idx_put_net")


class ParticipantFileMissing(LookupError):
    """NSE has not published a participant file for that date (holiday, or not yet released)."""


def _key(value: str) -> str:
    return re.sub(r"[^a-z]", "", value.lower())


def parse_participant_oi(text: str) -> dict:
    """Parse one fao_participant_oi CSV into contracts per participant with derived net figures."""
    rows = [row for row in csv.reader(io.StringIO(text.strip())) if any(cell.strip() for cell in row)]
    header_index = next((i for i, row in enumerate(rows) if row and _key(row[0]) == "clienttype"), None)
    if header_index is None:
        raise ValueError("NSE participant file has no 'Client Type' header row.")
    columns = [_FIELDS.get(_key(cell)) for cell in rows[header_index]]
    missing = set(_FIELDS.values()) - set(filter(None, columns))
    if missing:
        raise ValueError(f"NSE participant file is missing columns: {', '.join(sorted(missing))}")

    # NSE's title row has broken quoting, so the CSV reader splits it at the date's comma; read it raw.
    match = re.search(r"as on\s+([A-Za-z]{3} \d{1,2}, \d{4})", text.strip().splitlines()[0]) if header_index else None
    participants = {}
    for row in rows[header_index + 1:]:
        name = row[0].strip()
        if name not in PARTICIPANTS:
            continue
        values = {}
        for column, cell in zip(columns[1:], row[1:]):
            if column:
                try:
                    values[column] = int(float(cell.replace(",", "").strip()))
                except ValueError as exc:
                    raise ValueError(f"Non-numeric {column} for {name}: {cell!r}") from exc
        long_, short = values["fut_idx_long"], values["fut_idx_short"]
        values.update(
            fut_idx_net=long_ - short,
            fut_idx_long_pct=round(long_ / (long_ + short) * 100, 2) if long_ + short else None,
            fut_stk_net=values["fut_stk_long"] - values["fut_stk_short"],
            opt_idx_call_net=values["opt_idx_call_long"] - values["opt_idx_call_short"],
            opt_idx_put_net=values["opt_idx_put_long"] - values["opt_idx_put_short"],
        )
        participants[name] = values
    absent = [name for name in PARTICIPANTS if name not in participants]
    if absent:
        raise ValueError(f"NSE participant file is missing rows: {', '.join(absent)}")
    return {
        "as_of": datetime.strptime(match.group(1), "%b %d, %Y").date().isoformat() if match else None,
        "participants": participants,
    }


def fetch_participant_oi_text(day: date, timeout: float = 20.0) -> str:
    response = requests.get(
        PARTICIPANT_OI_URL.format(d=day),
        headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/124.0 Safari/537.36"},
        timeout=timeout,
    )
    if response.status_code == 404:
        raise ParticipantFileMissing(day.isoformat())
    response.raise_for_status()
    if "csv" not in response.headers.get("content-type", "").lower() and "Client Type" not in response.text:
        raise ParticipantFileMissing(day.isoformat())
    return response.text


class ParticipantOIService:
    """Recent participant OI sessions. Published files never change, so parsed days are kept in memory."""

    def __init__(self, fetch_text: Callable[[date], str] = fetch_participant_oi_text,
                 today: Optional[Callable[[], date]] = None):
        self._fetch_text = fetch_text
        self._today = today or (lambda: datetime.now(IST).date())
        self._days: dict[date, dict] = {}
        self._missing: dict[date, float] = {}
        self._lock = threading.Lock()

    def _load(self, day: date) -> Optional[dict]:
        if day in self._days:
            return self._days[day]
        checked = self._missing.get(day)
        if checked is not None and (day < self._today() or time.monotonic() - checked < _MISSING_RETRY_SECONDS):
            return None
        try:
            parsed = parse_participant_oi(self._fetch_text(day))
        except ParticipantFileMissing:
            self._missing[day] = time.monotonic()
            return None
        parsed["date"] = day.isoformat()
        self._days[day] = parsed
        return parsed

    def history(self, days: int = 20) -> dict:
        if isinstance(days, bool) or not isinstance(days, int) or not 1 <= days <= MAX_DAYS:
            raise ValueError(f"days must be an integer from 1 to {MAX_DAYS}.")
        sessions, errors = [], []
        with self._lock:
            day = self._today()
            # One extra session supplies the day-on-day change for the oldest row shown.
            for _ in range(days * 2 + 15):
                if len(sessions) > days:
                    break
                if is_trading_day(day):
                    try:
                        parsed = self._load(day)
                    except (requests.RequestException, ValueError) as exc:
                        logger.warning("NSE participant OI for %s unavailable: %s", day, exc)
                        errors.append(f"{day.isoformat()}: {exc}")
                        parsed = None
                    if parsed:
                        sessions.append(parsed)
                day -= timedelta(days=1)
        if not sessions:
            detail = f" ({errors[0]})" if errors else ""
            raise RuntimeError(f"NSE participant-wise open interest is unavailable{detail}.")

        sessions.sort(key=lambda item: item["date"])
        rows = []
        for index, session in enumerate(sessions):
            previous = sessions[index - 1] if index else None
            participants = {}
            for name, values in session["participants"].items():
                values = dict(values)
                prior = previous["participants"][name] if previous else None
                for field in _DELTA_FIELDS:
                    values[f"{field}_chg"] = values[field] - prior[field] if prior else None
                participants[name] = values
            rows.append({"date": session["date"], "participants": participants})
        rows = rows[-days:]
        return {
            "source": PARTICIPANT_OI_SOURCE,
            "unit": "contracts",
            "latest": rows[-1],
            "sessions": rows,
            "errors": errors,
        }
