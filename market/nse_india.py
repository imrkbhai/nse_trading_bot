"""Read-only NSE endpoint adapters, informed by the stock-nse-india client."""
from __future__ import annotations

import logging
import math
import re
import threading
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Optional
from urllib.parse import quote

import requests

logger = logging.getLogger(__name__)

NSE_IN_BASE = "https://www.nseindia.in"
NSE_COM_BASE = "https://www.nseindia.com"
NSE_FII_DII_REPORT_URL = f"{NSE_IN_BASE}/all-reports"
NSE_LIVE_MARKET_PAGE = f"{NSE_COM_BASE}/market-data/live-equity-market"
_RETRYABLE_STATUSES = frozenset({429, 502, 503, 504})
_MAX_REQUEST_ATTEMPTS = 3
_MAX_RETRY_AFTER_SECONDS = 5.0
_PREOPEN_CACHE_TTL = 300.0
_PREOPEN_CACHE_LOCK = threading.Lock()
_PREOPEN_CACHE: Optional[tuple[float, dict[str, Any]]] = None


def _request_json(
    base_url: str,
    path: str,
    params: Optional[dict[str, str]] = None,
    session: Optional[requests.Session] = None,
    timeout: float = 10.0,
    referer: Optional[str] = None,
    warm_path: Optional[str] = None,
) -> Any:
    owns_session = session is None
    client = session if session is not None else requests.Session()
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36",
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "en-US,en;q=0.9",
    }
    client.headers.update(headers)
    client.headers.pop("Referer", None)
    try:
        if warm_path:
            _get_with_retries(client, f"{base_url}{warm_path}", None, timeout)
        if referer:
            client.headers["Referer"] = referer
        response = _get_with_retries(client, f"{base_url}{path}", params, timeout)
        return response.json()
    finally:
        if owns_session:
            client.close()


def _get_with_retries(
    client: requests.Session,
    url: str,
    params: Optional[dict[str, str]],
    timeout: float,
) -> requests.Response:
    for attempt in range(_MAX_REQUEST_ATTEMPTS):
        try:
            response = client.get(url, params=params, timeout=timeout)
        except (requests.ConnectionError, requests.Timeout):
            if attempt == _MAX_REQUEST_ATTEMPTS - 1:
                raise
            delay = min(0.5 * (2 ** attempt), 2.0)
            logger.warning("NSE connection failed; retrying in %.1f seconds", delay)
            time.sleep(delay)
            continue
        if response.status_code in _RETRYABLE_STATUSES:
            if attempt == _MAX_REQUEST_ATTEMPTS - 1:
                response.raise_for_status()
            delay = _retry_delay(response, attempt)
            if delay is None:
                response.raise_for_status()
            logger.warning(
                "NSE returned HTTP %s; retrying in %.1f seconds (attempt %s/%s)",
                response.status_code,
                delay,
                attempt + 1,
                _MAX_REQUEST_ATTEMPTS,
            )
            time.sleep(delay)
            continue
        response.raise_for_status()
        return response
    raise RuntimeError("NSE request attempts were exhausted without a response.")


def fetch_fii_dii_records(
    session: Optional[requests.Session] = None,
    timeout: float = 10.0,
) -> list[dict[str, Any]]:
    """Fetch the provisional FII/FPI and DII figures linked from NSE All Reports."""
    data = _request_json(
        NSE_COM_BASE,
        "/api/fiidiiTradeReact",
        session=session,
        timeout=timeout,
        referer=f"{NSE_COM_BASE}/reports/fii-dii",
        warm_path="/all-reports",
    )
    if not isinstance(data, list):
        raise RuntimeError("NSE returned an unexpected FII/DII response.")
    return data


def fetch_nifty_index_gap(
    session: Optional[requests.Session] = None,
    timeout: float = 10.0,
) -> dict[str, Any]:
    """Return NIFTY 50's open-minus-previous-close gap from the NSE index API."""
    payload = _request_json(
        NSE_IN_BASE,
        "/api/equity-stock-indices?index=NIFTY%2050",
        session=session,
        timeout=timeout,
    )
    rows = payload.get("data") if isinstance(payload, dict) else None
    quote_row = next(
        (
            row for row in rows or []
            if isinstance(row, dict)
            and (row.get("indexSymbol") == "NIFTY 50" or row.get("symbol") == "NIFTY 50")
        ),
        None,
    )
    if quote_row is None:
        raise RuntimeError("NSE returned no NIFTY 50 index quote.")

    opening = _number(quote_row.get("open"))
    previous_close = _number(quote_row.get("previousClose"))
    if opening is None or previous_close is None:
        raise RuntimeError("NSE returned an incomplete NIFTY 50 index quote.")
    return {
        "gap_pts": round(opening - previous_close, 2),
        "gap_open": opening,
        "gap_previous_close": previous_close,
        "gap_as_of": quote_row.get("lastUpdateTime"),
        "gap_source": "NSE NIFTY 50 index quote",
    }


def fetch_nse_live_market_data(
    session: Optional[requests.Session] = None,
    timeout: float = 10.0,
) -> dict[str, Any]:
    """Fetch NSE website index levels and NIFTY 50 constituent quotes."""
    owns_session = session is None
    client = session if session is not None else requests.Session()
    try:
        indices = _request_json(
            NSE_COM_BASE,
            "/api/allIndices",
            session=client,
            timeout=timeout,
            referer=NSE_LIVE_MARKET_PAGE,
            warm_path="/market-data/live-equity-market",
        )
        equities = _request_json(
            NSE_COM_BASE,
            "/api/equity-stockIndices",
            params={"index": "NIFTY 50"},
            session=client,
            timeout=timeout,
            referer=NSE_LIVE_MARKET_PAGE,
        )
        return {"indices": indices, "equities": equities}
    finally:
        if owns_session:
            client.close()


def fetch_equity_snapshot(
    symbol: str,
    session: Optional[requests.Session] = None,
    timeout: float = 10.0,
) -> dict[str, Any]:
    """Fetch an NSE equity quote, falling back only to a labelled pre-open snapshot."""
    normalized = str(symbol).strip().upper()
    if not re.fullmatch(r"[A-Z0-9&.-]{1,30}", normalized):
        raise ValueError("Enter a valid NSE stock symbol.")

    owns_session = session is None
    client = session if session is not None else requests.Session()
    quote_page = f"/get-quotes/equity?symbol={quote(normalized)}"
    try:
        try:
            payload = _request_json(
                NSE_COM_BASE,
                "/api/quote-equity",
                params={"symbol": normalized},
                session=client,
                timeout=timeout,
                referer=f"{NSE_COM_BASE}{quote_page}",
                warm_path=quote_page,
            )
            return _equity_quote_from_api(payload, normalized)
        except (requests.RequestException, ValueError, RuntimeError) as quote_error:
            logger.info("NSE quote endpoint unavailable for %s: %s", normalized, quote_error)
            try:
                preopen = _fetch_preopen_data(timeout, session=client)
            except (requests.RequestException, ValueError, RuntimeError) as fallback_error:
                raise RuntimeError(
                    f"NSE equity quote unavailable ({_error_label(quote_error)}); "
                    f"pre-open fallback failed ({_error_label(fallback_error)})."
                ) from fallback_error
            row = next(
                (
                    item for item in preopen["data"]
                    if isinstance(item, dict)
                    and str((item.get("metadata") or {}).get("symbol", "")).upper() == normalized
                ),
                None,
            )
            if row is None:
                raise FileNotFoundError(f"{normalized} was not found in NSE's pre-open market data.")
            return _equity_quote_from_preopen(row, normalized)
    finally:
        if owns_session:
            client.close()


def _equity_quote_from_api(payload: Any, requested_symbol: str) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError("NSE returned an unexpected equity quote.")
    info = payload.get("info") or {}
    metadata = payload.get("metadata") or {}
    price = payload.get("priceInfo") or {}
    symbol = str(info.get("symbol") or metadata.get("symbol") or "").upper()
    last_price = _number(price.get("lastPrice"))
    if symbol != requested_symbol or last_price is None:
        raise ValueError("NSE returned an incomplete or mismatched equity quote.")
    intraday = price.get("intraDayHighLow") or {}
    return {
        "symbol": symbol,
        "company_name": info.get("companyName"),
        "last_price": last_price,
        "change": _number(price.get("change")),
        "change_pct": _number(price.get("pChange")),
        "previous_close": _number(price.get("previousClose")),
        "open": _number(price.get("open")),
        "high": _number(intraday.get("max")),
        "low": _number(intraday.get("min")),
        "vwap": _number(price.get("vwap")),
        "last_update": metadata.get("lastUpdateTime"),
        "source": "NSE equity quote",
    }


def _equity_quote_from_preopen(row: dict[str, Any], requested_symbol: str) -> dict[str, Any]:
    metadata = row.get("metadata") or {}
    details = row.get("detail") or {}
    preopen = details.get("preOpenMarket") or {}
    last_price = _number(metadata.get("lastPrice"))
    if last_price is None:
        last_price = _number(preopen.get("IEP")) or _number(preopen.get("finalPrice"))
    if last_price is None:
        raise RuntimeError(f"NSE pre-open data for {requested_symbol} has no usable price.")
    return {
        "symbol": requested_symbol,
        "company_name": None,
        "last_price": last_price,
        "change": _number(metadata.get("change")),
        "change_pct": _number(metadata.get("pChange")),
        "previous_close": _number(metadata.get("previousClose") or preopen.get("prevClose")),
        "open": None,
        "high": None,
        "low": None,
        "vwap": None,
        "last_update": preopen.get("lastUpdateTime"),
        "source": "NSE pre-open snapshot (quote fallback)",
    }


def _fetch_preopen_data(
    timeout: float,
    session: Optional[requests.Session] = None,
) -> dict[str, Any]:
    global _PREOPEN_CACHE
    with _PREOPEN_CACHE_LOCK:
        now = time.monotonic()
        if _PREOPEN_CACHE is not None and now - _PREOPEN_CACHE[0] < _PREOPEN_CACHE_TTL:
            return _PREOPEN_CACHE[1]
        payload = _request_json(
            NSE_COM_BASE,
            "/api/market-data-pre-open",
            params={"key": "ALL"},
            session=session,
            timeout=timeout,
            referer=f"{NSE_COM_BASE}/market-data/pre-open-market-cm-and-emerge-market",
        )
        if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
            raise RuntimeError("NSE returned an unexpected pre-open response.")
        _PREOPEN_CACHE = (time.monotonic(), payload)
        return payload


def _number(value: Any) -> Optional[float]:
    try:
        number = float(str(value).replace(",", ""))
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _error_label(exc: Exception) -> str:
    status_code = getattr(getattr(exc, "response", None), "status_code", None)
    return f"HTTP {status_code}" if status_code is not None else type(exc).__name__


def _retry_delay(response: requests.Response, attempt: int) -> Optional[float]:
    retry_after = response.headers.get("Retry-After")
    if retry_after:
        try:
            delay = float(retry_after)
        except ValueError:
            try:
                retry_time = parsedate_to_datetime(retry_after)
                if retry_time.tzinfo is None:
                    retry_time = retry_time.replace(tzinfo=timezone.utc)
                delay = max(0.0, (retry_time - datetime.now(timezone.utc)).total_seconds())
            except (TypeError, ValueError, OverflowError):
                delay = None
        if delay is not None:
            return delay if 0 <= delay <= _MAX_RETRY_AFTER_SECONDS else None
    return min(0.5 * (2 ** attempt), 2.0)
