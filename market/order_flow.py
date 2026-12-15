"""Order flow prototype: cumulative delta and footprint bars from the Fyers live feed.

Fyers' ``SymbolUpdate`` stream (full mode) sends snapshots, not every exchange trade: each carries the
last price, best bid/ask and ``vol_traded_today``. Volume that traded between two snapshots is the
increase in ``vol_traded_today``; it is classified as buying when the price printed at or above the
prevailing ask, selling at or below the prevailing bid, and otherwise by the tick rule (up = buy,
down = sell, unchanged = the previous side). Several trades between snapshots are therefore counted
as one, so the delta is an approximation. Read-only market data; nothing here places orders.

Indices have no traded volume, so the recorder follows the nearest-expiry index futures.
"""
from __future__ import annotations

import csv
import io
import json
import logging
import math
import os
import threading
import time
from dataclasses import dataclass
from datetime import date, datetime, time as dtime
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional
from zoneinfo import ZoneInfo

import requests

logger = logging.getLogger(__name__)
IST = ZoneInfo("Asia/Kolkata")
ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data" / "orderflow"
FO_MASTER_URL = "https://public.fyers.in/sym_details/NSE_FO.csv"
SESSION_OPEN, SESSION_CLOSE = dtime(9, 15), dtime(15, 30)
RECORD_FROM, RECORD_TO = dtime(9, 10), dtime(15, 35)
# Footprint row height per underlying (index points); the page can override it.
DEFAULT_ROW = {"NIFTY": 5.0, "BANKNIFTY": 10.0, "FINNIFTY": 5.0, "MIDCPNIFTY": 2.0}
SOURCE = "Fyers live feed (full-mode snapshots); trades between snapshots are combined"


# ── Contracts ────────────────────────────────────────────────────────────────

def nearest_futures(underlyings: Iterable[str], today: Optional[date] = None,
                    get: Callable = requests.get) -> Dict[str, str]:
    """Nearest unexpired futures symbol per underlying, from Fyers' public NSE F&O master."""
    wanted = {u.strip().upper() for u in underlyings if u.strip()}
    today = today or datetime.now(IST).date()
    resp = get(FO_MASTER_URL, timeout=30)
    resp.raise_for_status()
    best: Dict[str, tuple] = {}
    for row in csv.reader(io.StringIO(resp.text)):
        if len(row) < 14 or not row[9].endswith("FUT") or row[13].upper() not in wanted:
            continue
        try:
            expiry = datetime.fromtimestamp(int(row[8]), IST).date()
        except ValueError:
            continue
        if expiry >= today and (row[13] not in best or expiry < best[row[13]][0]):
            best[row[13]] = (expiry, row[9])
    return {u: sym for u, (_, sym) in best.items()}


def underlying_of(symbol: str) -> str:
    stem = symbol.split(":")[-1]
    for name in sorted(DEFAULT_ROW, key=len, reverse=True):
        if stem.startswith(name):
            return name
    return stem


# ── Footprint builder ────────────────────────────────────────────────────────

@dataclass
class Tick:
    t: float        # epoch seconds (exchange feed time)
    ltp: float
    vol: float      # vol_traded_today
    bid: float
    ask: float


def classify(ticks: List[Tick]) -> List[tuple]:
    """(time, price, volume, side) for every snapshot that added volume; side +1 buy, -1 sell."""
    out, prev, side = [], None, 1
    for tk in ticks:
        if prev is None or tk.vol < prev.vol:      # first tick, or a new session's counter
            prev = tk
            continue
        dv = tk.vol - prev.vol
        if dv > 0:
            bid, ask = (prev.bid, prev.ask) if prev.bid and prev.ask else (tk.bid, tk.ask)
            if ask and tk.ltp >= ask:
                side = 1
            elif bid and tk.ltp <= bid:
                side = -1
            elif tk.ltp > prev.ltp:
                side = 1
            elif tk.ltp < prev.ltp:
                side = -1
            out.append((tk.t, tk.ltp, dv, side))
        prev = tk
    return out


def build_bars(ticks: List[Tick], tf_minutes: int = 5, row: float = 5.0, imbalance: float = 3.0) -> List[dict]:
    """Footprint bars with buy/sell volume per price row, delta, POC and session cumulative delta."""
    bars: Dict[int, dict] = {}
    tf = tf_minutes * 60
    for t, px, dv, side in classify(ticks):
        local = datetime.fromtimestamp(t, IST)
        if not SESSION_OPEN <= local.time() < SESSION_CLOSE:
            continue
        start = int(t // tf * tf)
        b = bars.get(start)
        if b is None:
            b = bars[start] = {"time": start, "open": px, "high": px, "low": px, "close": px,
                               "buy": 0.0, "sell": 0.0, "levels": {}}
        b["high"], b["low"], b["close"] = max(b["high"], px), min(b["low"], px), px
        level = round(math.floor(px / row) * row, 2)
        cell = b["levels"].setdefault(level, [0.0, 0.0])
        if side > 0:
            b["buy"] += dv
            cell[0] += dv
        else:
            b["sell"] += dv
            cell[1] += dv

    out, cum, day = [], 0.0, None
    for start in sorted(bars):
        b = bars[start]
        d = datetime.fromtimestamp(start, IST).date()
        if d != day:
            cum, day = 0.0, d
        delta = b["buy"] - b["sell"]
        cum += delta
        prices = sorted(b["levels"])
        levels = []
        for i, p in enumerate(prices):
            buy, sell = b["levels"][p]
            below = b["levels"].get(prices[i - 1]) if i else None
            above = b["levels"].get(prices[i + 1]) if i + 1 < len(prices) else None
            # Diagonal imbalance: buying at a price vs selling one row lower (and the reverse), when the
            # other side traded at all; an empty opposite row is too thin to call.
            buy_imb = bool(below and below[1] > 0 and buy >= imbalance * below[1])
            sell_imb = bool(above and above[0] > 0 and sell >= imbalance * above[0])
            levels.append({"price": p, "buy": buy, "sell": sell, "buy_imb": buy_imb, "sell_imb": sell_imb})
        poc = max(levels, key=lambda x: x["buy"] + x["sell"])["price"] if levels else None
        out.append({"time": start, "open": b["open"], "high": b["high"], "low": b["low"], "close": b["close"],
                    "buy": b["buy"], "sell": b["sell"], "volume": b["buy"] + b["sell"], "delta": delta,
                    "cum_delta": cum, "poc": poc, "levels": levels})
    return out


# ── Recorder ────────────────────────────────────────────────────────────────

def _is_trading_day(d: date) -> bool:
    try:
        from market.holidays import is_trading_day
        return is_trading_day(d)
    except Exception:
        return d.weekday() < 5


class OrderFlowRecorder:
    """Records full-mode ticks for index futures during market hours to data/orderflow/*.jsonl."""

    def __init__(self, token: Callable[[], str], underlyings: Iterable[str] = ("NIFTY", "BANKNIFTY"),
                 data_dir: Path = DATA_DIR, socket_factory: Optional[Callable] = None,
                 resolve: Callable = nearest_futures):
        self._token = token
        self.underlyings = [u.strip().upper() for u in underlyings if u.strip()]
        self.data_dir = Path(data_dir)
        self._socket_factory = socket_factory
        self._resolve = resolve
        self._lock = threading.Lock()
        self._ticks: Dict[str, List[Tick]] = {}
        self._day: Optional[date] = None
        self._symbols: Dict[str, str] = {}
        self._ws = None
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self.status = {"state": "idle", "message": "Not started", "connected": False, "last_tick": None}
        self._files: Dict[str, io.TextIOBase] = {}

    # files ------------------------------------------------------------------
    def _path(self, symbol: str, day: date) -> Path:
        return self.data_dir / f"{symbol.split(':')[-1]}_{day:%Y%m%d}.jsonl"

    def recorded(self) -> List[dict]:
        out = []
        for p in sorted(self.data_dir.glob("*.jsonl"), reverse=True):
            stem, _, day = p.stem.rpartition("_")
            out.append({"symbol": f"NSE:{stem}", "date": f"{day[:4]}-{day[4:6]}-{day[6:]}",
                        "underlying": underlying_of(stem), "bytes": p.stat().st_size})
        return out

    def load(self, symbol: str, day: date) -> List[Tick]:
        if day == self._day and symbol in self._ticks:
            with self._lock:
                return list(self._ticks[symbol])
        path = self._path(symbol, day)
        ticks = []
        try:
            with path.open(encoding="utf-8") as fh:
                for line in fh:
                    try:
                        t, ltp, vol, bid, ask = json.loads(line)
                        ticks.append(Tick(t, ltp, vol, bid, ask))
                    except (ValueError, TypeError):
                        continue
        except FileNotFoundError:
            pass
        return ticks

    # live -------------------------------------------------------------------
    def on_message(self, msg: dict) -> None:
        if not isinstance(msg, dict) or msg.get("type") != "sf" or "vol_traded_today" not in msg:
            return
        symbol = msg.get("symbol")
        t = msg.get("exch_feed_time") or msg.get("last_traded_time") or time.time()
        tick = Tick(float(t), float(msg["ltp"]), float(msg["vol_traded_today"]),
                    float(msg.get("bid_price") or 0), float(msg.get("ask_price") or 0))
        with self._lock:
            ticks = self._ticks.setdefault(symbol, [])
            if ticks and (ticks[-1].vol, ticks[-1].ltp, ticks[-1].bid, ticks[-1].ask) == (tick.vol, tick.ltp, tick.bid, tick.ask):
                return
            ticks.append(tick)
            fh = self._files.get(symbol)
            if fh is None and self._day is not None:
                self.data_dir.mkdir(parents=True, exist_ok=True)
                fh = self._files[symbol] = self._path(symbol, self._day).open("a", encoding="utf-8")
            if fh is not None:
                fh.write(json.dumps([tick.t, tick.ltp, tick.vol, tick.bid, tick.ask]) + "\n")
                fh.flush()
            self.status["last_tick"] = datetime.fromtimestamp(tick.t, IST).isoformat(timespec="seconds")

    def _connect(self) -> None:
        self._symbols = self._resolve(self.underlyings)
        if not self._symbols:
            raise RuntimeError("No index futures found in the Fyers F&O master")
        self._day = datetime.now(IST).date()
        with self._lock:
            for sym in self._symbols.values():
                self._ticks[sym] = self.load(sym, self._day) if sym not in self._ticks else self._ticks[sym]
        symbols = list(self._symbols.values())

        def on_open():
            self.status.update(connected=True, state="recording", message=f"Recording {', '.join(symbols)}")
            self._ws.subscribe(symbols=symbols, data_type="SymbolUpdate")

        def on_error(err):
            self.status.update(message=f"Feed error: {str(err)[:200]}")

        def on_close(_msg=None):
            self.status.update(connected=False)

        if self._socket_factory is not None:
            self._ws = self._socket_factory(self.on_message, on_open, on_error, on_close)
        else:
            from fyers_apiv3.FyersWebsocket import data_ws
            self._ws = data_ws.FyersDataSocket(access_token=self._token(), log_path=str(ROOT / "logs"),
                                               litemode=False, write_to_file=False, reconnect=True,
                                               on_connect=on_open, on_message=self.on_message,
                                               on_error=on_error, on_close=on_close)
        threading.Thread(target=self._ws.connect, daemon=True, name="orderflow-ws").start()

    def _disconnect(self) -> None:
        if self._ws is not None:
            try:
                self._ws.close_connection()
            except Exception:
                pass
            self._ws = None
        with self._lock:
            for fh in self._files.values():
                fh.close()
            self._files.clear()
        self.status.update(connected=False)

    def _run(self) -> None:
        while not self._stop.is_set():
            now = datetime.now(IST)
            in_hours = _is_trading_day(now.date()) and RECORD_FROM <= now.time() <= RECORD_TO
            if in_hours and self._ws is None:
                try:
                    self._connect()
                except Exception as exc:
                    logger.warning("Order flow recorder could not connect: %s", exc)
                    self.status.update(state="error", message=f"Could not connect: {exc}")
                    self._ws = None
                    self._stop.wait(60)
                    continue
            elif not in_hours and self._ws is not None:
                self._disconnect()
                self.status.update(state="idle", message="Outside market hours (records 09:10-15:35 IST)")
            elif not in_hours:
                self.status.update(state="idle", message="Outside market hours (records 09:10-15:35 IST)")
            self._stop.wait(20)

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, daemon=True, name="orderflow")
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread and self._thread is not threading.current_thread():
            self._thread.join(timeout=5)
        self._thread = None
        self._disconnect()
        self.status.update(state="off", message="Recorder off (switch it on to record)", connected=False)

    def symbols(self) -> Dict[str, str]:
        return dict(self._symbols)


SETTINGS_FILE = ROOT / "db" / "orderflow_settings.json"


def recorder_enabled(default: bool, path: Optional[Path] = None) -> bool:
    """The On/Off choice saved from the Order Flow page; ``default`` (ORDERFLOW_ENABLED) until one is saved."""
    try:
        value = json.loads((path or SETTINGS_FILE).read_text(encoding="utf-8")).get("enabled")
    except (OSError, ValueError, AttributeError):
        return default
    return value if isinstance(value, bool) else default


def save_recorder_enabled(enabled: bool, path: Optional[Path] = None) -> None:
    path = path or SETTINGS_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"enabled": bool(enabled)}), encoding="utf-8")
    os.replace(tmp, path)


_recorder: Optional[OrderFlowRecorder] = None
_recorder_lock = threading.Lock()


def get_recorder() -> OrderFlowRecorder:
    """The process-wide recorder (started by main.py; the dashboard reads the same instance)."""
    global _recorder
    with _recorder_lock:
        if _recorder is None:
            from config import Config
            cfg = Config()

            def token() -> str:
                return f"{cfg.FYERS_CLIENT_ID}:{os.getenv('FYERS_ACCESS_TOKEN') or cfg.FYERS_ACCESS_TOKEN}"

            _recorder = OrderFlowRecorder(token, getattr(cfg, "ORDERFLOW_UNDERLYINGS", "NIFTY,BANKNIFTY").split(","))
        return _recorder
