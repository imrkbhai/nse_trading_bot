"""Candle forecasts from Kronos (github.com/shiyu-coder/Kronos, MIT), a model pre-trained on K-lines.

Kronos samples future candles; we draw several independent paths and turn them into odds:
p_up = share of paths that end above the last close. Runs on CPU with Kronos-small (24.7M params).
"""
from __future__ import annotations

import logging
import os
import re
import threading
import time
from collections import OrderedDict
from datetime import datetime, time as dtime, timedelta
from typing import List, Optional, Tuple
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

logger = logging.getLogger(__name__)

MODEL = os.getenv("KRONOS_MODEL", "NeoQuasar/Kronos-small")
TOKENIZER = os.getenv("KRONOS_TOKENIZER", "NeoQuasar/Kronos-Tokenizer-base")
LOOKBACK = 400          # Kronos-small/base context is 512 bars
UP_ODDS = 0.65          # p_up at or above this reads as UP, at or below 1 - this as DOWN
IST = ZoneInfo("Asia/Kolkata")
SESSION_OPEN = dtime(9, 15)
SESSION_CLOSE_MIN = 15 * 60 + 30
FX_WEEKEND_EDGE = dtime(3, 30)   # forex/gold shut about 03:30 IST Saturday to 03:30 IST Monday
RESOLUTIONS = ("5", "15", "60")
MAX_CACHED = 50

# Dashboard id -> (TradingView symbol, exchange, session). NSE indices come from data.tv_history.TV_INDEX.
GLOBAL = {
    "XAUUSD": ("XAUUSD", "OANDA", "fx"), "XAGUSD": ("XAGUSD", "OANDA", "fx"),
    "EURUSD": ("EURUSD", "OANDA", "fx"), "GBPUSD": ("GBPUSD", "OANDA", "fx"),
    "USDJPY": ("USDJPY", "OANDA", "fx"),
    "BTCUSDT": ("BTCUSDT", "BINANCE", "crypto"), "ETHUSDT": ("ETHUSDT", "BINANCE", "crypto"),
}
_NSE_STOCK = re.compile(r"^[A-Z0-9&_-]{1,20}$")

_load_lock = threading.Lock()
_infer_lock = threading.Lock()
_state_lock = threading.Lock()
_predictor = None
# latest forecast / error per (symbol, resolution, pred_len, samples), oldest dropped first
_cache: "OrderedDict[Tuple, dict]" = OrderedDict()
_errors: "OrderedDict[Tuple, str]" = OrderedDict()
_job: Optional[threading.Thread] = None
_job_key: Optional[Tuple] = None


def resolve(symbol: str) -> Tuple[str, str, str]:
    """(TradingView symbol, exchange, session) for an NSE index, forex/crypto id, or NSE stock."""
    from data.tv_history import TV_INDEX

    s = symbol.strip().upper()
    if s in TV_INDEX:
        return (*TV_INDEX[s], "nse")
    if s in GLOBAL:
        return GLOBAL[s]
    s = s.removeprefix("NSE:").removesuffix("-EQ")
    if _NSE_STOCK.match(s):
        return s.replace("&", "_"), "NSE", "nse"   # TradingView writes M&M as M_M
    raise ValueError("Enter an NSE stock such as RELIANCE, an index, or one of " + ", ".join(GLOBAL))


def _get_predictor():
    global _predictor
    with _load_lock:
        if _predictor is None:
            import torch
            from forecast.kronos_model import Kronos, KronosPredictor, KronosTokenizer

            threads = int(os.getenv("KRONOS_THREADS", "0")) or max(1, (os.cpu_count() or 2) // 2)
            torch.set_num_threads(threads)   # default: half the cores, the rest stay with the dashboard
            tokenizer = KronosTokenizer.from_pretrained(TOKENIZER).eval()
            model = Kronos.from_pretrained(MODEL).eval()
            _predictor = KronosPredictor(model, tokenizer, device="cpu", max_context=512)
            logger.info("Kronos loaded: %s", MODEL)
    return _predictor


def session_steps(last: pd.Timestamp, n: int, minutes: int) -> pd.DatetimeIndex:
    """The next n NSE bar start times after `last`, skipping nights and weekends."""
    out: List[pd.Timestamp] = []
    t = pd.Timestamp(last)
    step = timedelta(minutes=minutes)
    while len(out) < n:
        t += step
        if t.hour * 60 + t.minute + minutes > SESSION_CLOSE_MIN or t.weekday() >= 5:
            d = t.date() + timedelta(days=1)
            while d.weekday() >= 5:
                d += timedelta(days=1)
            t = pd.Timestamp(datetime.combine(d, SESSION_OPEN))
        out.append(t)
    return pd.DatetimeIndex(out)


def _fx_closed(t: pd.Timestamp) -> bool:
    wd, tod = t.weekday(), t.time()
    return (wd == 5 and tod >= FX_WEEKEND_EDGE) or wd == 6 or (wd == 0 and tod < FX_WEEKEND_EDGE)


def future_steps(last: pd.Timestamp, n: int, minutes: int, session: str = "nse") -> pd.DatetimeIndex:
    """Next n bar times: NSE hours, forex 24x5 (weekend skipped) or crypto 24x7."""
    if session == "nse":
        return session_steps(last, n, minutes)
    out: List[pd.Timestamp] = []
    t = pd.Timestamp(last)
    while len(out) < n:
        t += timedelta(minutes=minutes)
        if session == "fx" and _fx_closed(t):
            d = t.date()
            while d.weekday() != 0:
                d += timedelta(days=1)
            t = pd.Timestamp(datetime.combine(d, FX_WEEKEND_EDGE))
        out.append(t)
    return pd.DatetimeIndex(out)


def sample_paths(windows: List[pd.DataFrame], pred_len: int, samples: int, minutes: int,
                 session: str = "nse") -> np.ndarray:
    """Kronos sample paths, shape (windows, samples, pred_len, 4) with columns open/high/low/close.

    Each window is candles with a naive IST DatetimeIndex. Paths come from predict_batch with
    sample_count=1 so they stay separate (predict() averages its samples into one path).
    """
    predictor = _get_predictor()
    dfs, x_ts, y_ts = [], [], []
    for w in windows:
        x = w[["open", "high", "low", "close", "volume"]].astype(float).fillna(0.0).reset_index(drop=True)
        xt = pd.Series(w.index)
        yt = pd.Series(future_steps(w.index[-1], pred_len, minutes, session))
        for _ in range(samples):
            dfs.append(x)
            x_ts.append(xt)
            y_ts.append(yt)
    with _infer_lock:
        out = predictor.predict_batch(dfs, x_ts, y_ts, pred_len=pred_len, T=1.0, top_p=0.9,
                                      sample_count=1, verbose=False)
    arr = np.stack([o[["open", "high", "low", "close"]].to_numpy() for o in out])
    return arr.reshape(len(windows), samples, pred_len, 4)


def _r(v: float) -> float:
    """2 decimals for indices/stocks/gold, 5 for currency pairs like EURUSD."""
    return round(float(v), 2 if abs(v) >= 10 else 5)


def summarize(paths: np.ndarray, last_close: float, future: pd.DatetimeIndex) -> dict:
    """Odds and levels from one window's paths (samples, pred_len, 4)."""
    closes = paths[:, :, 3]
    final = closes[:, -1]
    p_up = float(np.mean(final > last_close))
    expected = float(np.mean(final))
    return {
        "p_up": round(p_up, 3),
        "direction": "UP" if p_up >= UP_ODDS else "DOWN" if p_up <= 1 - UP_ODDS else "NEUTRAL",
        "expected_close": _r(expected),
        "expected_change_pct": round((expected / last_close - 1) * 100, 3),
        "band_low": _r(np.percentile(final, 10)),
        "band_high": _r(np.percentile(final, 90)),
        "expected_high": _r(np.mean(paths[:, :, 1].max(axis=1))),
        "expected_low": _r(np.mean(paths[:, :, 2].min(axis=1))),
        "path": [{"t": t.isoformat(), "close": _r(c), "low": _r(lo), "high": _r(hi)}
                 for t, c, lo, hi in zip(future, closes.mean(axis=0),
                                         np.percentile(closes, 10, axis=0), np.percentile(closes, 90, axis=0))],
    }


def _completed(df: pd.DataFrame, minutes: int, now: Optional[datetime] = None) -> pd.DataFrame:
    """Drop the bar that is still forming (TradingView returns it with the history)."""
    now = (now or datetime.now(IST)).replace(tzinfo=None)
    if len(df) and df.index[-1] + timedelta(minutes=minutes) > now:
        return df.iloc[:-1]
    return df


def _remember(store: OrderedDict, key: Tuple, value) -> None:
    with _state_lock:
        store[key] = value
        store.move_to_end(key)
        while len(store) > MAX_CACHED:
            store.popitem(last=False)


def _history_cache_clear(tv_symbol: str, exchange: str, resolution: str) -> None:
    from data import tv_history

    tv_history._cache.pop((tv_symbol, exchange, resolution, None), None)   # it caches failures for 60 s too


def forecast_symbol(symbol: str = "NSE:NIFTY50-INDEX", resolution: str = "5", pred_len: int = 12,
                    samples: int = 16) -> dict:
    """Forecast the next `pred_len` bars from TradingView candles (cached until a new bar closes)."""
    from data.tv_history import _history

    tv_symbol, exchange, session = resolve(symbol)
    if resolution not in RESOLUTIONS:
        raise ValueError("resolution must be 5, 15 or 60")
    minutes = int(resolution)
    df = None
    for _ in range(3):   # the TradingView websocket drops now and then
        df = _history(tv_symbol, exchange, resolution)
        if df is not None:
            break
        _history_cache_clear(tv_symbol, exchange, resolution)
    if df is None or len(df) < 100:
        raise RuntimeError(f"No TradingView history for {exchange}:{tv_symbol} right now")
    df = _completed(df, minutes).tail(LOOKBACK)

    key = (symbol, resolution, pred_len, samples)
    hit = _cache.get(key)
    if hit and hit["as_of"] == df.index[-1].isoformat():
        return hit
    started = time.monotonic()
    paths = sample_paths([df], pred_len, samples, minutes, session)[0]
    last_close = float(df["close"].iloc[-1])
    result = {
        "symbol": symbol, "tv_symbol": f"{exchange}:{tv_symbol}", "resolution": resolution, "model": MODEL,
        "as_of": df.index[-1].isoformat(), "last_close": _r(last_close),
        "pred_len": pred_len, "horizon_minutes": pred_len * minutes, "samples": samples,
        **summarize(paths, last_close, future_steps(df.index[-1], pred_len, minutes, session)),
        "seconds": round(time.monotonic() - started, 1),
    }
    _remember(_cache, key, result)
    return result


def latest(symbol: str = "NSE:NIFTY50-INDEX", resolution: str = "5", pred_len: int = 12, samples: int = 16) -> dict:
    """Last finished forecast for the symbol, refreshed by one background worker.

    A forecast takes about a minute on CPU, so only one runs at a time; while another symbol is
    being forecast this returns what is cached and `busy` names the symbol in progress.
    """
    global _job, _job_key
    symbol = symbol.strip().upper()
    resolve(symbol)
    key = (symbol, resolution, pred_len, samples)
    with _state_lock:
        if _job is None or not _job.is_alive():
            def run() -> None:
                try:
                    forecast_symbol(symbol, resolution, pred_len, samples)
                    with _state_lock:
                        _errors.pop(key, None)
                except Exception as exc:
                    logger.warning("Kronos forecast %s failed: %s", symbol, exc)
                    _remember(_errors, key, str(exc))

            _job, _job_key = threading.Thread(target=run, daemon=True, name="kronos-forecast"), key
            _job.start()
        running = _job.is_alive()
        mine = running and _job_key == key
        busy = _job_key[0] if running and not mine else None
        return {"forecast": _cache.get(key), "computing": mine, "busy": busy, "error": _errors.get(key),
                "model_loaded": _predictor is not None}
