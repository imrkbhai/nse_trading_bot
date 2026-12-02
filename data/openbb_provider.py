"""Optional OpenBB data access for macro context and U.S. company research."""
from __future__ import annotations

import re
import threading
import time
from copy import deepcopy
from datetime import datetime, timezone
from typing import Any, Callable, Optional

import pandas as pd


MACRO_SERIES = ("DGS10", "CPIAUCSL", "UNRATE", "DCOILWTICO")
_TICKER = re.compile(r"[A-Z][A-Z0-9.-]{0,9}\Z")


def _json_value(value: Any) -> Any:
    if value is None:
        return None
    try:
        if pd.isna(value):
            return None
    except (TypeError, ValueError):
        pass
    if hasattr(value, "to_pydatetime"):
        value = value.to_pydatetime()
    if hasattr(value, "isoformat"):
        return value.isoformat()
    if hasattr(value, "item"):
        return value.item()
    return value


def _records(result: Any) -> list[dict]:
    to_dataframe = getattr(result, "to_dataframe", None)
    if not callable(to_dataframe):
        raise TypeError("OpenBB result does not provide to_dataframe()")
    frame = to_dataframe()
    if not isinstance(frame, pd.DataFrame):
        frame = pd.DataFrame(frame)
    if frame.empty:
        return []
    if not isinstance(frame.index, pd.RangeIndex) and "date" not in frame.columns:
        frame = frame.reset_index()
        if "index" in frame.columns:
            frame = frame.rename(columns={"index": "date"})
    return [
        {str(key): _json_value(value) for key, value in row.items()}
        for row in frame.to_dict(orient="records")
    ]


def _latest_record(records: list[dict]) -> Optional[dict]:
    if not records:
        return None
    return max(records, key=lambda row: str(row.get("date") or row.get("period_ending") or ""))


class OpenBBDataProvider:
    """Lazy OpenBB SDK adapter; no OpenBB import or network access until called."""

    def __init__(self, obb: Any = None, ttl: float = 900.0):
        self._obb = obb
        self.ttl = max(0.0, float(ttl))
        self._lock = threading.RLock()
        self._cache: dict[str, tuple[float, Any]] = {}

    def _client(self) -> Any:
        if self._obb is None:
            try:
                from openbb import obb
            except ImportError as exc:
                raise RuntimeError(
                    "OpenBB SDK is not installed; install requirements-openbb.txt"
                ) from exc
            self._obb = obb
        return self._obb

    def _cached(self, key: str, ttl: float, fetch: Callable[[], Any]) -> Any:
        with self._lock:
            cached = self._cache.get(key)
            if cached and time.monotonic() - cached[0] < ttl:
                return deepcopy(cached[1])
            value = fetch()
            self._cache[key] = (time.monotonic(), value)
            return deepcopy(value)

    def market_context(self) -> dict:
        """Return cached FRED series and Nasdaq Composite context with source errors."""
        return self._cached("market_context", self.ttl, self._fetch_market_context)

    def _fetch_market_context(self) -> dict:
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        context = {"provider": "OpenBB", "updated": now, "macro": {}, "indexes": {}, "errors": {}}
        try:
            obb = self._client()
        except Exception as exc:
            context["errors"]["sdk"] = f"{type(exc).__name__}: {exc}"
            return context

        for series in MACRO_SERIES:
            try:
                result = obb.fred.economy.fred_series(symbol=series, provider="fred", limit=5)
                record = _latest_record(_records(result))
                if record is None:
                    raise RuntimeError("OpenBB returned no observations")
                context["macro"][series] = record
            except Exception as exc:
                context["errors"][series] = f"{type(exc).__name__}: {exc}"

        try:
            result = obb.nasdaq.index.snapshots(symbol="COMP", provider="nasdaq")
            record = _latest_record(_records(result))
            if record is None:
                raise RuntimeError("OpenBB returned no index snapshot")
            context["indexes"]["COMP"] = record
        except Exception as exc:
            context["errors"]["COMP"] = f"{type(exc).__name__}: {exc}"
        return context

    def company_income_statement(self, symbol: str) -> list[dict]:
        """Return up to four annual SEC income statements for a U.S. ticker."""
        ticker = str(symbol).strip().upper()
        if not _TICKER.fullmatch(ticker):
            raise ValueError("Invalid ticker symbol")

        def fetch() -> list[dict]:
            result = self._client().sec.income_statement(
                symbol=ticker, period="annual", limit=4, provider="sec"
            )
            records = _records(result)
            if not records:
                raise RuntimeError(f"OpenBB SEC returned no annual statements for {ticker}")
            return records

        return self._cached(f"sec_income:{ticker}", 6 * 60 * 60, fetch)
