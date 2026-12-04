"""Read-only fallback to the official NSE end-of-day F&O bhavcopy."""
from __future__ import annotations

import csv
import io
import time
import zipfile
from datetime import date, datetime, time as datetime_time, timedelta
from typing import Callable, Optional
from zoneinfo import ZoneInfo

import requests

IST = ZoneInfo("Asia/Kolkata")
ARCHIVE_URL = "https://nsearchives.nseindia.com/content/fo/BhavCopy_NSE_FO_0_0_0_{day}_F_0000.csv.zip"
HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/124.0 Safari/537.36"}


def _number(row: dict, *keys: str) -> float:
    for key in keys:
        value = row.get(key)
        if value not in (None, ""):
            try:
                return float(value)
            except (TypeError, ValueError):
                raise ValueError(f"Invalid numeric value in NSE archive field {key}") from None
    return 0.0


def _expiry_date(value: str) -> Optional[date]:
    value = (value or "").strip()
    for pattern in ("%Y-%m-%d", "%Y-%m-%dT%H:%M:%S", "%d-%b-%Y", "%d-%m-%Y"):
        try:
            return datetime.strptime(value[:19], pattern).date()
        except ValueError:
            continue
    return None


def _expiry_timestamp(day: date) -> int:
    return int(datetime.combine(day, datetime_time(15, 30), IST).timestamp())


def parse_bhavcopy(payload: bytes, session_day: date, requested_expiry: str = "") -> dict:
    """Convert NSE's UDiFF F&O archive rows to the dashboard's chain shape."""
    with zipfile.ZipFile(io.BytesIO(payload)) as archive:
        csv_names = [name for name in archive.namelist() if name.lower().endswith(".csv")]
        if not csv_names:
            raise ValueError("NSE archive ZIP contains no CSV file")
        text = archive.read(csv_names[0]).decode("utf-8-sig", errors="replace")

    requested_day = None
    if requested_expiry:
        requested_day = datetime.fromtimestamp(int(requested_expiry), IST).date()

    records = []
    for row in csv.DictReader(io.StringIO(text)):
        symbol = str(row.get("TckrSymb") or row.get("SYMBOL") or "").strip().upper()
        instrument = str(row.get("FinInstrmTp") or row.get("INSTRUMENT") or "").strip().upper()
        kind = str(row.get("OptnTp") or row.get("OPTION_TYP") or "").strip().upper()
        expiry = _expiry_date(row.get("XpryDt") or row.get("EXPIRY_DT") or "")
        if symbol != "NIFTY" or kind not in {"CE", "PE"} or expiry is None or expiry <= session_day:
            continue
        if instrument and instrument not in {"IDO", "STO", "OPTIDX", "OPTSTK"}:
            continue
        strike = _number(row, "StrkPric", "STRIKE_PR")
        lot_size = _number(row, "NewBrdLotQty", "LOT_SIZE")
        close = _number(row, "ClsPric", "CLOSE") or _number(row, "SttlmPric", "SETTLE_PR")
        underlying = _number(row, "UndrlygPric", "UNDERLYING_VALUE")
        if strike <= 0 or close <= 0 or lot_size <= 0:
            continue
        records.append({
            "expiry": expiry,
            "strike": strike,
            "kind": kind,
            "ltp": close,
            "oi": round(_number(row, "OpnIntrst", "OPEN_INT") / lot_size),
            "oich": round(_number(row, "ChngInOpnIntrst", "CHG_IN_OI") / lot_size),
            "volume": _number(row, "TtlTradgVol", "CONTRACTS"),
            "spot": underlying,
        })

    if not records:
        raise ValueError("NSE archive has no NIFTY option contracts for the requested expiry")
    expiry_days = sorted({item["expiry"] for item in records})
    chosen_expiry = requested_day or expiry_days[0]
    if chosen_expiry not in expiry_days:
        raise ValueError("NSE archive does not contain the requested NIFTY expiry")
    chosen = [item for item in records if item["expiry"] == chosen_expiry]
    spot_values = [item["spot"] for item in chosen if item["spot"] > 0]
    if not spot_values:
        raise ValueError("NSE archive is missing the NIFTY underlying close")
    spot = spot_values[0]

    options = []
    call_oi = put_oi = 0
    for item in chosen:
        options.append({
            "strike_price": item["strike"],
            "option_type": item["kind"],
            "symbol": None,
            "ltp": item["ltp"],
            "oi": item["oi"],
            "oich": item["oich"],
            "oichp": None,
            "ltpchp": None,
            "volume": item["volume"],
        })
        if item["kind"] == "CE":
            call_oi += item["oi"]
        else:
            put_oi += item["oi"]

    monthly_dates = {}
    for expiry in expiry_days:
        monthly_dates[(expiry.year, expiry.month)] = max(
            monthly_dates.get((expiry.year, expiry.month), expiry), expiry
        )
    expiry_data = [{
        "date": expiry.strftime("%d-%m-%Y"),
        "expiry": str(_expiry_timestamp(expiry)),
        "expiry_flag": "M" if monthly_dates[(expiry.year, expiry.month)] == expiry else "W",
    } for expiry in expiry_days]
    options.append({
        "strike_price": -1, "option_type": "", "symbol": None, "ltp": spot,
        "ltpch": None, "ltpchp": None,
    })
    return {
        "s": "ok",
        "source": "nse_eod",
        "data_date": session_day.isoformat(),
        "data_note": (
            f"NSE F&O bhavcopy ({session_day.isoformat()}); "
            "end-of-day prices, not live quotes. Fyers was unavailable."
        ),
        "updated": _expiry_timestamp(session_day),
        "data": {
            "optionsChain": options,
            "callOi": call_oi,
            "putOi": put_oi,
            "expiryData": expiry_data,
            "indiavixData": {},
        },
    }


class NseEodOptionChain:
    """Fetch the newest published official NSE F&O archive, with a bounded lookback."""

    def __init__(self, get: Callable = requests.get, lookback_days: int = 10):
        self._get = get
        self._lookback_days = lookback_days
        self._cache = {}

    def chain(self, expiry_ts: str = "", window: int = 5) -> dict:
        from fno.option_chain import build_chain

        cache_key = (expiry_ts, window)
        cached = self._cache.get(cache_key)
        if cached and time.monotonic() - cached[0] < 300:
            return cached[1]
        errors = []
        today = datetime.now(IST).date()
        for offset in range(self._lookback_days + 1):
            session_day = today - timedelta(days=offset)
            if session_day.weekday() >= 5:
                continue
            url = ARCHIVE_URL.format(day=session_day.strftime("%Y%m%d"))
            try:
                response = self._get(url, headers=HEADERS, timeout=8)
                if response.status_code != 200:
                    errors.append(f"{session_day}: HTTP {response.status_code}")
                    continue
                payload = parse_bhavcopy(response.content, session_day, expiry_ts)
                chain = build_chain(payload, window)
                chain["source"] = payload["source"]
                chain["source_label"] = "NSE official end-of-day archive"
                chain["data_date"] = payload["data_date"]
                chain["data_note"] = payload["data_note"]
                chain["updated"] = payload["updated"] * 1000
                chain["selected_expiry"] = expiry_ts or next(
                    (expiry["ts"] for expiry in chain["expiries"]), ""
                )
                self._cache[cache_key] = (time.monotonic(), chain)
                return chain
            except (OSError, RuntimeError, ValueError, zipfile.BadZipFile, requests.RequestException) as exc:
                errors.append(f"{session_day}: {exc}")
        details = "; ".join(errors[-3:])
        raise RuntimeError(f"No usable NSE F&O archive found in the last {self._lookback_days} days"
                           + (f" ({details})" if details else ""))
