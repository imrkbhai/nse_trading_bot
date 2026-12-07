"""Read-only data adapters for the dashboard's Data Lab."""
from __future__ import annotations

import copy
import importlib
import json
import logging
import math
import os
import re
import shutil
import stat
import threading
import time
import uuid
import zipfile
from collections import OrderedDict
from datetime import date, datetime, timedelta
from pathlib import Path, PurePosixPath
from typing import Any

import pandas as pd
import requests

from market.chart_patterns import find_chart_patterns
from market.nse_india import fetch_equity_snapshot

logger = logging.getLogger(__name__)

EOD2_DATA_URL = "https://github.com/BennyThadikaran/eod2_data/archive/main.zip"
EOD2_BREADTH_COLUMNS = (
    "PCT_50",
    "PCT_200",
    "NET_NEW_HIGHS",
    "AD_LINE",
    "MCCLELLAN_OSC",
    "NET_ADV_RATIO",
)
_MAX_HISTORY_DAYS = 365
_MAX_EOD2_ARCHIVE_BYTES = 2 * 1024 * 1024 * 1024
_MAX_EOD2_EXTRACTED_BYTES = 5 * 1024 * 1024 * 1024
_MAX_EOD2_ARCHIVE_FILES = 50000
_MAX_DAILY_FILENAME_LENGTH = 120
_JUGAAD_REQUEST_LOCK = threading.Lock()
_PATTERN_SCAN_RESULT_LIMIT = 200
_PATTERN_SCAN_ERROR_LIMIT = 10
_DIRECTORY_REPLACE_ATTEMPTS = 6
_RETRYABLE_WINDOWS_ERRORS = frozenset({5, 32, 33})
_WINDOWS_RESERVED_FILENAME_STEMS = {
    "CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$",
    *(f"COM{index}" for index in range(1, 10)),
    *(f"LPT{index}" for index in range(1, 10)),
}
_WINDOWS_INVALID_FILENAME_CHARS = frozenset('<>:"/\\|?*')


def _is_safe_daily_filename(filename: str) -> bool:
    if not filename.lower().endswith(".csv"):
        return False
    try:
        filename_length = len(filename.encode("utf-16-le")) // 2
    except UnicodeEncodeError:
        return False
    if filename_length > _MAX_DAILY_FILENAME_LENGTH:
        return False
    if filename.endswith((" ", ".")):
        return False
    if any(ord(char) < 32 or char in _WINDOWS_INVALID_FILENAME_CHARS for char in filename):
        return False
    stem = filename.split(".", 1)[0].rstrip(" .").upper()
    return (
        stem not in _WINDOWS_RESERVED_FILENAME_STEMS
        and re.fullmatch(r"(?:COM|LPT)[1-9]", stem) is None
    )


def _replace_directory_with_retry(source: Path, destination: Path) -> None:
    for attempt in range(_DIRECTORY_REPLACE_ATTEMPTS):
        try:
            os.replace(source, destination)
            return
        except PermissionError as exc:
            winerror = getattr(exc, "winerror", None)
            if winerror not in _RETRYABLE_WINDOWS_ERRORS:
                raise
            if attempt == _DIRECTORY_REPLACE_ATTEMPTS - 1:
                raise PermissionError(
                    f"Windows continued denying the EOD2 directory swap after "
                    f"{_DIRECTORY_REPLACE_ATTEMPTS} attempts (WinError {winerror}). "
                    "Check folder permissions or programs holding the staged data, then retry."
                ) from exc
            delay = min(0.25 * (2 ** attempt), 4.0)
            logger.warning(
                "Windows denied the EOD2 directory swap (WinError %s); retrying in %.2f seconds",
                winerror,
                delay,
            )
            time.sleep(delay)


class _TimedSession(requests.Session):
    def request(self, method, url, **kwargs):
        kwargs.setdefault("timeout", (5, 25))
        response = super().request(method, url, **kwargs)
        response.raise_for_status()
        if response.content.startswith(b"\xef\xbb\xbf"):
            response.encoding = "utf-8-sig"
        return response


class DataLabBusyError(RuntimeError):
    """Raised when an EOD2 dataset operation conflicts with another one."""


class DataLabService:
    """Fetch NSE EOD history and read an optional local EOD2 dataset."""

    def __init__(self, data_dir: Path | None = None, eod2_url: str = EOD2_DATA_URL):
        self.data_dir = Path(data_dir or Path(__file__).resolve().parents[1] / "data")
        self.eod2_dir = self.data_dir / "eod2_data"
        self.eod2_url = eod2_url
        self._history_cache: OrderedDict[tuple[str, int, str], tuple[float, dict[str, Any]]] = OrderedDict()
        self._quote_cache: OrderedDict[str, tuple[float, dict[str, Any]]] = OrderedDict()
        self._history_lock = threading.Lock()
        self._quote_lock = threading.Lock()
        self._sync_lock = threading.Lock()
        self._sync_status: dict[str, Any] = {"state": "idle", "message": ""}
        self._pattern_scan_lock = threading.Lock()
        self._dataset_operation_lock = threading.Lock()
        self._pattern_scan_status: dict[str, Any] = {
            "state": "idle",
            "message": "Scan local EOD2 daily history to find chart-pattern candidates.",
            "total_symbols": 0,
            "scanned_symbols": 0,
            "matches": 0,
            "skipped_symbols": 0,
            "results": [],
            "errors": [],
        }

    @staticmethod
    def _validate_query(symbol: str, days: int) -> tuple[str, int]:
        normalized = str(symbol).strip().upper()
        if not re.fullmatch(r"[A-Z0-9&.-]{1,30}", normalized):
            raise ValueError("Enter a valid NSE stock symbol.")
        if isinstance(days, bool) or not isinstance(days, int) or not 1 <= days <= _MAX_HISTORY_DAYS:
            raise ValueError("Days must be an integer from 1 to 365.")
        return normalized, days

    @staticmethod
    def _clean_value(value: Any) -> Any:
        if value is None:
            return None
        if isinstance(value, (pd.Timestamp, datetime, date)):
            return value.isoformat()
        try:
            if pd.isna(value):
                return None
        except (TypeError, ValueError):
            pass
        if hasattr(value, "item"):
            value = value.item()
        if isinstance(value, float) and not math.isfinite(value):
            return None
        return value

    def jugaad_history(self, symbol: str, days: int = 90) -> dict[str, Any]:
        symbol, days = self._validate_query(symbol, days)
        cache_key = (symbol, days, "jugaad")
        now = time.monotonic()
        with self._history_lock:
            cached = self._history_cache.get(cache_key)
            if cached and now - cached[0] < 300:
                self._history_cache.move_to_end(cache_key)
                return cached[1]

        with _JUGAAD_REQUEST_LOCK:
            module = importlib.import_module("jugaad_data.nse.history")
            history = module.NSEHistory()
            history.s.close()
            history.s = _TimedSession()
            history.s.headers.update(history.headers)
            history.workers = 1
            start_date = date.today() - timedelta(days=days)
            end_date = date.today()
            try:
                raw = history.stock_raw(symbol, start_date, end_date, "EQ")
            finally:
                history.s.close()

        if raw:
            frame = pd.DataFrame(raw)[module.stock_select_headers]
            frame.columns = module.stock_final_headers
            for index, column in enumerate(module.stock_final_headers):
                frame[column] = frame[column].apply(module.stock_dtypes[index])
            fields = ("DATE", "OPEN", "HIGH", "LOW", "CLOSE", "VOLUME", "DELIVERY QTY", "DELIVERY %")
            rows = [
                {field: self._clean_value(record.get(field)) for field in fields}
                for record in frame.to_dict(orient="records")[-120:]
            ]
        else:
            rows = []

        result = {
            "symbol": symbol,
            "source": "Jugaad Data · NSE historical EOD",
            "days": days,
            "rows": rows,
        }
        with self._history_lock:
            self._history_cache[cache_key] = (time.monotonic(), result)
            self._history_cache.move_to_end(cache_key)
            while len(self._history_cache) > 64:
                self._history_cache.popitem(last=False)
        return result

    def nse_equity_quote(self, symbol: str) -> dict[str, Any]:
        symbol, _ = self._validate_query(symbol, 1)
        now = time.monotonic()
        with self._quote_lock:
            cached = self._quote_cache.get(symbol)
            if cached and now - cached[0] < 30:
                self._quote_cache.move_to_end(symbol)
                return cached[1]

        result = fetch_equity_snapshot(symbol)
        with self._quote_lock:
            self._quote_cache[symbol] = (time.monotonic(), result)
            self._quote_cache.move_to_end(symbol)
            while len(self._quote_cache) > 64:
                self._quote_cache.popitem(last=False)
        return result

    def _dataset_metadata(self) -> dict[str, Any] | None:
        meta_path = self.eod2_dir / "meta.json"
        tracker_path = self.eod2_dir / "market_tracker.csv"
        daily_path = self.eod2_dir / "daily"
        if not self.eod2_dir.exists():
            return None
        if not (meta_path.is_file() and tracker_path.is_file() and daily_path.is_dir()):
            raise RuntimeError("The local EOD2 dataset is incomplete. Download it again from Data Lab.")
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            symbols = sum(1 for path in daily_path.glob("*.csv") if path.is_file())
        except (OSError, json.JSONDecodeError) as exc:
            logger.exception("Could not read EOD2 dataset metadata")
            raise RuntimeError(f"Could not read EOD2 dataset metadata: {exc}") from exc
        if not isinstance(meta, dict) or symbols == 0:
            raise RuntimeError("The local EOD2 dataset has invalid metadata or no daily stock files.")
        return {"last_update": meta.get("lastUpdate"), "symbols": symbols}

    def status(self) -> dict[str, Any]:
        try:
            jugaad_available = importlib.util.find_spec("jugaad_data") is not None
        except (ImportError, ValueError):
            jugaad_available = False
        with self._sync_lock:
            sync = dict(self._sync_status)
        dataset = self._dataset_metadata()
        return {
            "jugaad": {
                "available": jugaad_available,
                "description": "Historical NSE EOD prices and delivery data",
            },
            "eod2": {
                "ready": dataset is not None,
                "last_update": dataset["last_update"] if dataset else None,
                "symbols": dataset["symbols"] if dataset else 0,
                "description": "Local EOD history and market breadth tracker",
            },
            "sync": sync,
            "pattern_scan": self.pattern_scan_status(),
        }

    def pattern_scan_status(self) -> dict[str, Any]:
        with self._pattern_scan_lock:
            return copy.deepcopy(self._pattern_scan_status)

    def eod2_breadth(self) -> dict[str, Any]:
        metadata = self._dataset_metadata()
        if metadata is None:
            return {
                "status": "not_installed",
                "message": "EOD2 data is not installed. Use “Download EOD2 data” to fetch the public dataset.",
            }

        frame = pd.read_csv(self.eod2_dir / "market_tracker.csv")
        if "Date" not in frame.columns or not set(EOD2_BREADTH_COLUMNS).issubset(frame.columns):
            raise ValueError("The EOD2 market_tracker.csv is missing its expected breadth columns.")
        frame = frame.dropna(subset=["Date"]).tail(90)
        rows = []
        for record in frame.to_dict(orient="records"):
            rows.append({key: self._clean_value(value) for key, value in record.items()})
        return {
            "status": "ready",
            "source": "EOD2 market breadth tracker",
            "last_update": metadata["last_update"],
            "symbols": metadata["symbols"],
            "metrics": rows[-1] if rows else {},
            "rows": rows,
        }

    def eod2_history(self, symbol: str, days: int = 90) -> dict[str, Any]:
        symbol, days = self._validate_query(symbol, days)
        metadata = self._dataset_metadata()
        if metadata is None:
            raise RuntimeError("EOD2 data is not installed. Use “Download EOD2 data” first.")
        history_file = self.eod2_dir / "daily" / f"{symbol.lower()}.csv"
        if history_file.resolve().parent != (self.eod2_dir / "daily").resolve():
            raise ValueError("Invalid symbol.")
        if not history_file.is_file():
            raise FileNotFoundError(f"{symbol} is not present in the local EOD2 dataset.")
        if history_file.stat().st_size > 30 * 1024 * 1024:
            raise ValueError("The local EOD2 history file is larger than the supported limit.")

        frame = pd.read_csv(history_file)
        date_column = next((name for name in ("Date", "DATE") if name in frame.columns), None)
        if date_column is None:
            raise ValueError(f"{symbol}'s EOD2 history has no Date column.")
        frame[date_column] = pd.to_datetime(frame[date_column], errors="coerce")
        cutoff = pd.Timestamp(date.today() - timedelta(days=days))
        frame = frame.loc[frame[date_column] >= cutoff].tail(120)
        rows = [
            {key: self._clean_value(value) for key, value in record.items()}
            for record in frame.to_dict(orient="records")
        ]
        return {
            "symbol": symbol,
            "source": "EOD2 local daily dataset",
            "days": days,
            "rows": rows,
        }

    def start_eod2_sync(self) -> tuple[dict[str, Any], bool]:
        with self._dataset_operation_lock:
            with self._pattern_scan_lock:
                if self._pattern_scan_status.get("state") == "running":
                    raise DataLabBusyError("Wait for the chart-pattern scan to finish before updating EOD2 data.")
            with self._sync_lock:
                if self._sync_status.get("state") == "running":
                    return dict(self._sync_status), False
                self._sync_status = {"state": "running", "message": "Downloading the public EOD2 dataset…"}
            worker = threading.Thread(target=self._download_eod2_data, name="eod2-data-download", daemon=True)
            try:
                worker.start()
            except RuntimeError as exc:
                with self._sync_lock:
                    self._sync_status = {"state": "failed", "message": f"Could not start download: {exc}"}
                raise
        return dict(self._sync_status), True

    def start_pattern_scan(self) -> tuple[dict[str, Any], bool]:
        metadata = self._dataset_metadata()
        if metadata is None:
            raise RuntimeError("EOD2 data is not installed. Download it before scanning patterns.")

        with self._dataset_operation_lock:
            with self._sync_lock:
                if self._sync_status.get("state") == "running":
                    raise DataLabBusyError("Wait for the EOD2 data download to finish before scanning patterns.")
            with self._pattern_scan_lock:
                if self._pattern_scan_status.get("state") == "running":
                    return copy.deepcopy(self._pattern_scan_status), False
                daily_path = self.eod2_dir / "daily"
                total_symbols = sum(1 for path in daily_path.glob("*.csv") if path.is_file())
                if total_symbols == 0:
                    raise RuntimeError("The local EOD2 dataset contains no daily stock history.")
                self._pattern_scan_status = {
                    "state": "running",
                    "message": f"Scanning {total_symbols} local EOD2 histories…",
                    "total_symbols": total_symbols,
                    "scanned_symbols": 0,
                    "matches": 0,
                    "skipped_symbols": 0,
                    "results": [],
                    "errors": [],
                    "dataset_update": metadata["last_update"],
                }
            worker = threading.Thread(
                target=self._scan_eod2_patterns,
                name="eod2-chart-pattern-scan",
                daemon=True,
            )
            try:
                worker.start()
            except RuntimeError as exc:
                with self._pattern_scan_lock:
                    self._pattern_scan_status.update(
                        state="failed",
                        message=f"Could not start chart-pattern scan: {exc}",
                    )
                raise
        return self.pattern_scan_status(), True

    def _scan_eod2_patterns(self) -> None:
        try:
            daily_path = self.eod2_dir / "daily"
            resolved_daily_path = daily_path.resolve()
            history_files = sorted(
                path for path in daily_path.glob("*.csv")
                if path.is_file() and not path.is_symlink() and path.resolve().parent == resolved_daily_path
            )
            total_symbols = len(history_files)
            if total_symbols == 0:
                raise RuntimeError("The local EOD2 dataset no longer contains daily stock history.")
            results: list[dict[str, Any]] = []
            errors: list[dict[str, str]] = []
            skipped_symbols = 0
            for scanned_symbols, history_file in enumerate(history_files, 1):
                symbol = history_file.stem.upper()
                try:
                    if history_file.stat().st_size > 30 * 1024 * 1024:
                        raise ValueError("History file is larger than the supported 30 MiB limit.")
                    frame = pd.read_csv(history_file)
                    results.extend(find_chart_patterns(frame, symbol))
                except Exception as exc:
                    skipped_symbols += 1
                    if len(errors) < _PATTERN_SCAN_ERROR_LIMIT:
                        errors.append({"symbol": symbol, "message": str(exc)})
                    logger.warning("Skipping EOD2 pattern history for %s: %s", symbol, exc)
                if scanned_symbols % 10 == 0 or scanned_symbols == total_symbols:
                    self._update_pattern_scan_progress(
                        scanned_symbols=scanned_symbols,
                        matches=len(results),
                        skipped_symbols=skipped_symbols,
                        errors=errors,
                    )

            results.sort(key=lambda result: (result["as_of"], result["symbol"], result["pattern"]), reverse=True)
            message = f"Scan finished: {len(results)} candidates from {total_symbols} symbols."
            if skipped_symbols:
                message += f" {skipped_symbols} history files could not be scanned; see errors below."
            with self._pattern_scan_lock:
                self._pattern_scan_status.update(
                    state="ready",
                    message=message,
                    scanned_symbols=total_symbols,
                    matches=len(results),
                    skipped_symbols=skipped_symbols,
                    results=results[:_PATTERN_SCAN_RESULT_LIMIT],
                    errors=errors,
                    completed_at=datetime.now().astimezone().isoformat(timespec="seconds"),
                )
        except Exception as exc:
            logger.exception("EOD2 chart-pattern scan failed")
            with self._pattern_scan_lock:
                self._pattern_scan_status.update(state="failed", message=f"Chart-pattern scan failed: {exc}")

    def _update_pattern_scan_progress(self, **updates: Any) -> None:
        with self._pattern_scan_lock:
            self._pattern_scan_status.update(updates)

    def _set_sync_status(self, state: str, message: str) -> None:
        with self._sync_lock:
            self._sync_status = {"state": state, "message": message}

    def _download_eod2_data(self) -> None:
        identifier = uuid.uuid4().hex
        archive_path = self.data_dir / f".eod2-{identifier}.zip"
        staging_path = self.data_dir / f".eod2-staging-{identifier}"
        backup_path = self.data_dir / f".eod2-backup-{identifier}"
        moved_old_dataset = False
        try:
            self.data_dir.mkdir(parents=True, exist_ok=True)
            response = requests.get(
                self.eod2_url,
                stream=True,
                timeout=(10, 60),
                headers={"User-Agent": "nse-trading-bot-data-lab"},
            )
            with response:
                response.raise_for_status()
                length = response.headers.get("Content-Length")
                if length and int(length) > _MAX_EOD2_ARCHIVE_BYTES:
                    raise ValueError("EOD2 archive exceeds the 2 GiB download limit.")
                downloaded = 0
                with archive_path.open("wb") as target:
                    for chunk in response.iter_content(chunk_size=1024 * 1024):
                        if not chunk:
                            continue
                        downloaded += len(chunk)
                        if downloaded > _MAX_EOD2_ARCHIVE_BYTES:
                            raise ValueError("EOD2 archive exceeded the 2 GiB download limit.")
                        target.write(chunk)
            self._set_sync_status("running", "Download complete; validating EOD2 data files…")
            self._extract_eod2_archive(archive_path, staging_path)

            if self.eod2_dir.exists():
                _replace_directory_with_retry(self.eod2_dir, backup_path)
                moved_old_dataset = True
            try:
                _replace_directory_with_retry(staging_path, self.eod2_dir)
            except Exception:
                if moved_old_dataset and backup_path.exists() and not self.eod2_dir.exists():
                    _replace_directory_with_retry(backup_path, self.eod2_dir)
                    moved_old_dataset = False
                raise

            cleanup_warning = ""
            if moved_old_dataset:
                try:
                    shutil.rmtree(backup_path)
                except OSError as exc:
                    cleanup_warning = f" Previous data copy retained because cleanup failed: {exc}"
                    logger.exception("Could not remove previous EOD2 data copy")
            metadata = self._dataset_metadata() or {}
            self._set_sync_status(
                "ready",
                f"EOD2 data is ready ({metadata.get('symbols', 0)} symbols).{cleanup_warning}",
            )
        except Exception as exc:
            logger.exception("EOD2 dataset download or extraction failed")
            self._set_sync_status("failed", str(exc))
        finally:
            for path in (archive_path,):
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    logger.exception("Could not remove temporary EOD2 archive %s", path)
            if staging_path.exists():
                try:
                    shutil.rmtree(staging_path)
                except OSError:
                    logger.exception("Could not remove temporary EOD2 staging directory %s", staging_path)

    @staticmethod
    def _extract_eod2_archive(archive_path: Path, staging_path: Path) -> None:
        staging_path.mkdir(parents=True, exist_ok=False)
        extracted_bytes = 0
        copied_files = 0
        try:
            with zipfile.ZipFile(archive_path) as archive:
                members = archive.infolist()
                if len(members) > _MAX_EOD2_ARCHIVE_FILES:
                    raise ValueError("EOD2 archive has too many files.")
                declared_bytes = sum(member.file_size for member in members)
                if declared_bytes > _MAX_EOD2_EXTRACTED_BYTES:
                    raise ValueError("EOD2 archive expands beyond the 5 GiB extraction limit.")
                for member in members:
                    raw_name = member.filename
                    if "\\" in raw_name:
                        raise ValueError("EOD2 archive contains an unsafe path.")
                    path = PurePosixPath(raw_name)
                    if path.is_absolute() or ".." in path.parts:
                        raise ValueError("EOD2 archive contains an unsafe path.")
                    if not path.parts or path.parts[0] != "eod2_data-main" or member.is_dir():
                        continue
                    relative = PurePosixPath(*path.parts[1:])
                    if not relative.parts:
                        continue
                    mode = (member.external_attr >> 16) & 0o170000
                    if mode == stat.S_IFLNK:
                        raise ValueError("EOD2 archive contains a symbolic link.")
                    is_daily_csv = (
                        len(relative.parts) == 2
                        and relative.parts[0] == "daily"
                        and relative.suffix.lower() == ".csv"
                    )
                    if is_daily_csv:
                        if not _is_safe_daily_filename(relative.name):
                            raise ValueError("EOD2 archive contains an unsafe daily filename.")
                    is_metadata = len(relative.parts) == 1 and relative.name in {
                        "market_tracker.csv",
                        "meta.json",
                        "isin_symbol_map.json",
                    }
                    if not (is_daily_csv or is_metadata):
                        continue

                    output_path = staging_path.joinpath(*relative.parts)
                    output_path.parent.mkdir(parents=True, exist_ok=True)
                    with archive.open(member) as source, output_path.open("wb") as target:
                        while True:
                            chunk = source.read(1024 * 1024)
                            if not chunk:
                                break
                            extracted_bytes += len(chunk)
                            if extracted_bytes > _MAX_EOD2_EXTRACTED_BYTES:
                                raise ValueError("EOD2 archive exceeded the 5 GiB extraction limit.")
                            target.write(chunk)
                    copied_files += 1

            metadata_path = staging_path / "meta.json"
            tracker_path = staging_path / "market_tracker.csv"
            daily_path = staging_path / "daily"
            if not metadata_path.is_file() or not tracker_path.is_file() or not daily_path.is_dir():
                raise ValueError("EOD2 archive is missing meta.json, market_tracker.csv, or daily history.")
            metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
            if not isinstance(metadata, dict):
                raise ValueError("EOD2 meta.json must contain a JSON object.")
            tracker = pd.read_csv(tracker_path, nrows=1)
            expected = {"Date", *EOD2_BREADTH_COLUMNS}
            if not expected.issubset(tracker.columns):
                raise ValueError("EOD2 market_tracker.csv is missing expected breadth columns.")
            if not any(daily_path.glob("*.csv")):
                raise ValueError("EOD2 archive contains no per-symbol daily history.")
            if copied_files < 3:
                raise ValueError("EOD2 archive did not contain the expected data files.")
        except Exception:
            shutil.rmtree(staging_path, ignore_errors=True)
            raise
