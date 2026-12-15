"""Market context for the dashboard: options positioning, FII/DII flows, regime and pivots.

Every block is computed independently and cached; a failing source shows its
error instead of breaking the panel. This is context, not a trade signal.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from datetime import date, datetime
from datetime import time as dt_time
from pathlib import Path
from typing import Callable, List, Optional
from zoneinfo import ZoneInfo

import requests

from market.nse_india import (
    NSE_FII_DII_REPORT_URL,
    fetch_fii_dii_records,
    fetch_nifty_index_gap,
)
from strategies import regime as regime_mod
from strategies.pine_port import to_ist_naive

logger = logging.getLogger(__name__)
IST = ZoneInfo("Asia/Kolkata")

NIFTY_SPOT = "NSE:NIFTY50-INDEX"


def _num(v) -> Optional[float]:
    try:
        return float(str(v).replace(",", ""))
    except (TypeError, ValueError):
        return None


def fetch_fii_dii(session: Optional[requests.Session] = None, timeout: float = 10.0) -> List[dict]:
    """Provisional FII/FPI and DII cash-market activity (₹ crore) from NSE."""
    return parse_fii_dii(fetch_fii_dii_records(session=session, timeout=timeout))


def parse_fii_dii(data) -> List[dict]:
    out = []
    for item in data or []:
        cat = str(item.get("category", "")).strip()
        net = _num(item.get("netValue"))
        if not cat or net is None:
            continue
        out.append({"category": "FII" if "FII" in cat.upper() or "FPI" in cat.upper() else
                    "DII" if "DII" in cat.upper() else cat,
                    "date": item.get("date"), "buy": _num(item.get("buyValue")),
                    "sell": _num(item.get("sellValue")), "net": net})
    return out


FII_DII_HISTORY_DAYS = 60


def _report_day(value) -> datetime:
    try:
        return datetime.strptime(str(value), "%d-%b-%Y")
    except ValueError:
        return datetime.min


class FiiDiiStore:
    """Every FII/DII cash report downloaded from NSE, kept on disk so the page can show the
    last one (labelled with its date) while NSE is unreachable."""

    def __init__(self, path: Path, max_days: int = FII_DII_HISTORY_DAYS):
        self.path = Path(path)
        self.max_days = max_days

    def load(self) -> dict:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {"saved_at": None, "records": []}
        except (OSError, ValueError) as exc:
            logger.warning("Saved FII/DII report unreadable (%s): %s", self.path, exc)
            return {"saved_at": None, "records": []}
        if not isinstance(data, dict) or not isinstance(data.get("records"), list):
            return {"saved_at": None, "records": []}
        return data

    def save(self, records: List[dict]) -> dict:
        merged = {(r.get("date"), r.get("category")): r for r in self.load()["records"]}
        merged.update({(r.get("date"), r.get("category")): r for r in records})
        days = sorted({d for d, _ in merged}, key=_report_day, reverse=True)[: self.max_days]
        keep = sorted((r for (d, _), r in merged.items() if d in days),
                      key=lambda r: (_report_day(r.get("date")), str(r.get("category"))), reverse=True)
        out = {"saved_at": datetime.now(IST).isoformat(timespec="seconds"), "records": keep}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(out, indent=1), encoding="utf-8")
        os.replace(tmp, self.path)
        return out

    def latest(self) -> List[dict]:
        records = self.load()["records"]
        if not records:
            return []
        day = max((r.get("date") for r in records), key=_report_day)
        return [r for r in records if r.get("date") == day]

    def latest_day(self) -> Optional[date]:
        records = self.latest()
        day = _report_day(records[0].get("date")) if records else datetime.min
        return None if day == datetime.min else day.date()


# NSE posts the provisional FII/DII cash figures for a session in the evening.
FII_DII_PUBLISH_TIME = dt_time(18, 0)


def expected_fii_dii_day(now: Optional[datetime] = None) -> date:
    """The newest session whose FII/DII cash report NSE should have published by ``now`` (IST)."""
    from market.holidays import is_trading_day, previous_trading_day
    now = (now or datetime.now(IST)).astimezone(IST)
    today = now.date()
    if is_trading_day(today) and now.time() >= FII_DII_PUBLISH_TIME:
        return today
    return previous_trading_day(today)


def cpr(high: float, low: float, close: float) -> dict:
    """Central pivot range + classic R1/S1/R2/S2 from the prior day."""
    p = (high + low + close) / 3
    bc = (high + low) / 2
    tc = 2 * p - bc
    return {"pivot": round(p, 2), "tc": round(max(tc, bc), 2), "bc": round(min(tc, bc), 2),
            "r1": round(2 * p - low, 2), "s1": round(2 * p - high, 2),
            "r2": round(p + (high - low), 2), "s2": round(p - (high - low), 2),
            "width_pct": round(abs(tc - bc) / p * 100, 3) if p else None}


def options_block(chain: dict) -> dict:
    rows = chain.get("rows") or []

    def best(side):
        cands = [(r["strike"], (r.get(side) or {}).get("oi_lakh") or 0) for r in rows]
        return max(cands, key=lambda x: x[1])[0] if cands else None

    return {
        "spot": (chain.get("spot") or {}).get("ltp"),
        "atm": chain.get("atm"),
        "pcr": chain.get("pcr"),
        "max_pain": chain.get("max_pain"),
        "call_wall": best("ce"),   # highest call OI near ATM → resistance
        "put_wall": best("pe"),    # highest put OI near ATM → support
        "call_oi_chg_lakh": chain.get("call_oi_chg_lakh"),
        "put_oi_chg_lakh": chain.get("put_oi_chg_lakh"),
        "vix": chain.get("vix"),
        "vix_chg_pct": chain.get("vix_chg_pct"),
    }


def bias(ctx: dict) -> dict:
    """Plain-language reading of the context with a -3..+3 tilt score."""
    notes, score = [], 0
    o = ctx.get("options") or {}
    pcr = o.get("pcr")
    if pcr is not None:
        if pcr >= 1.2:
            score += 1
            notes.append(("bull", f"PCR {pcr:.2f}: heavy put writing (support below)"))
        elif pcr <= 0.8:
            score -= 1
            notes.append(("bear", f"PCR {pcr:.2f}: heavy call writing (resistance above)"))
        else:
            notes.append(("flat", f"PCR {pcr:.2f}: balanced"))
    spot, mp = o.get("spot"), o.get("max_pain")
    if spot and mp:
        gap = spot - mp
        notes.append(("flat", f"Spot {gap:+.0f} pts vs max pain {mp:.0f} (pull toward it near expiry)"))
    if o.get("put_wall") and o.get("call_wall"):
        notes.append(("flat", f"OI range: {o['put_wall']:.0f} (put wall) – {o['call_wall']:.0f} (call wall)"))

    fii = next((f for f in ctx.get("fii_dii") or [] if f["category"] == "FII"), None)
    if fii:
        if fii["net"] > 500:
            score += 1
            notes.append(("bull", f"FII net buyers ₹{fii['net']:,.0f} cr ({fii.get('date')})"))
        elif fii["net"] < -500:
            score -= 1
            notes.append(("bear", f"FII net sellers ₹{fii['net']:,.0f} cr ({fii.get('date')})"))

    reg = (ctx.get("nifty") or {}).get("regime")
    if reg:
        if reg["name"] == "trend_up":
            score += 1
        elif reg["name"] == "trend_down":
            score -= 1
        tone = "bull" if "up" in reg["name"] else "bear" if "down" in reg["name"] else "flat"
        tip = " — favour mean reversion / value-area plays" if reg["name"] == "range" else \
            " — favour trend pullbacks" if reg["name"].startswith("trend") else ""
        notes.append((tone, f"NIFTY {reg['label']} (ADX {reg['adx']:.0f}){tip}"))
        if reg.get("volatile"):
            notes.append(("bear", "India VIX elevated: wider stops, smaller size"))

    piv = (ctx.get("nifty") or {}).get("pivots")
    last = (ctx.get("nifty") or {}).get("last")
    if piv and last:
        where = "above" if last > piv["tc"] else "below" if last < piv["bc"] else "inside"
        notes.append(("bull" if where == "above" else "bear" if where == "below" else "flat",
                      f"NIFTY {where} CPR ({piv['bc']:.0f}–{piv['tc']:.0f})"
                      + (" · narrow CPR: trending day likely" if piv.get("width_pct") and piv["width_pct"] < 0.1 else "")))

    score = max(-3, min(3, score))
    label = "Bullish tilt" if score >= 2 else "Mild bullish" if score == 1 else \
        "Bearish tilt" if score <= -2 else "Mild bearish" if score == -1 else "Neutral"
    return {"score": score, "label": label, "notes": [{"tone": t, "text": x} for t, x in notes]}


class MarketContextService:
    def __init__(self, chain_service: Callable[[], object], client: Callable[[], object],
                 fii_fetch: Callable[[], List[dict]] = fetch_fii_dii, ttl: float = 60.0, fii_ttl: float = 1800.0,
                 regime_cfg: Optional[dict] = None, openbb_provider: Optional[object] = None,
                 gap_fetch: Callable[[], dict] = fetch_nifty_index_gap, fii_store: Optional[FiiDiiStore] = None):
        self._chain = chain_service
        self._client = client
        self._fii_fetch = fii_fetch
        self._fii_store = fii_store
        self._gap_fetch = gap_fetch
        self._openbb = openbb_provider
        self.ttl, self.fii_ttl = ttl, fii_ttl
        self.regime_cfg = regime_cfg or {}
        self._lock = threading.Lock()
        self._cache: Optional[tuple] = None
        self._fii: Optional[tuple] = None

    def snapshot(self) -> dict:
        with self._lock:
            if self._cache and time.monotonic() - self._cache[0] < self.ttl:
                return self._cache[1]
            ctx: dict = {
                "updated": datetime.now(IST).isoformat(timespec="seconds"),
                "errors": {},
                "fii_dii_source_url": NSE_FII_DII_REPORT_URL,
            }
            try:
                ctx["options"] = options_block(self._chain().chain("", 10))
            except Exception as exc:
                ctx["errors"]["options"] = str(exc)
            ctx["fii_dii"] = self._fii_dii(ctx)
            try:
                ctx["nifty"] = self._nifty((ctx.get("options") or {}).get("vix"))
            except Exception as exc:
                ctx["errors"]["nifty"] = str(exc)
            try:
                ctx.setdefault("nifty", {}).update(self._gap_fetch())
            except Exception as exc:
                ctx["errors"]["nifty_gap"] = str(exc)
            if self._openbb is not None:
                try:
                    ctx["openbb"] = self._openbb.market_context()
                except Exception as exc:
                    ctx["errors"]["openbb"] = str(exc)
            ctx["bias"] = bias(ctx)
            self._cache = (time.monotonic(), ctx)
            return ctx

    def fii_dii_report(self) -> dict:
        with self._lock:
            ctx: dict = {"errors": {}}
            records = self._fii_dii(ctx)
            saved = self._fii_store.load() if self._fii_store else {"saved_at": None, "records": []}
            error = ctx["errors"].get("fii_dii")
            return {
                "provider": "NSE",
                "source_url": NSE_FII_DII_REPORT_URL,
                "records": records,
                "history": saved["records"] or records,
                "saved_at": saved["saved_at"],
                "from_saved": bool(error and records),
                "error": error,
            }

    def ensure_latest_fii_dii(self, now: Optional[datetime] = None) -> dict:
        """Download the FII/DII cash report only if the saved one is older than the newest published session.

        Returns {"status": "current" | "updated" | "stale" | "no_store", "saved": date, "expected": date,
        "error": str | None}; "stale" means the download failed or NSE has not posted the new report yet.
        """
        expected = expected_fii_dii_day(now)
        if self._fii_store is None:
            return {"status": "no_store", "saved": None, "expected": expected, "error": None}
        saved = self._fii_store.latest_day()
        if saved is not None and saved >= expected:
            return {"status": "current", "saved": saved, "expected": expected, "error": None}
        error = None
        try:
            data = self._fii_fetch()
        except Exception as exc:
            status_code = getattr(getattr(exc, "response", None), "status_code", None)
            error = f"NSE unavailable ({f'HTTP {status_code}' if status_code is not None else type(exc).__name__})"
            data = []
        if data:
            try:
                self._fii_store.save(data)
            except OSError as exc:
                error = f"Could not save the FII/DII report: {exc}"
            with self._lock:
                self._fii = (time.monotonic(), data, None)
                self._cache = None          # the next market-context snapshot picks up the new figures
        elif error is None:
            error = "NSE returned no data"
        new = self._fii_store.latest_day()
        status = "updated" if new is not None and new >= expected else "stale"
        if status == "stale" and error is None:
            error = f"NSE has not posted the {expected:%d-%b-%Y} report yet"
        return {"status": status, "saved": new, "expected": expected, "error": error}

    def _fii_dii(self, ctx: dict) -> List[dict]:
        # A fresh download is kept for fii_ttl; a failure (even one answered from the saved
        # report) is retried after five minutes.
        if self._fii and time.monotonic() - self._fii[0] < (self.fii_ttl if self._fii[1] and not self._fii[2] else 300):
            data = self._fii[1]
            error = self._fii[2]
            if error:
                ctx["errors"]["fii_dii"] = error
        else:
            error = None
            try:
                data = self._fii_fetch()
            except Exception as exc:
                logger.info("FII/DII fetch failed: %s", exc)
                data = []
                status_code = getattr(getattr(exc, "response", None), "status_code", None)
                detail = f"HTTP {status_code}" if status_code is not None else type(exc).__name__
                error = f"NSE unavailable ({detail})"
            if data and self._fii_store:
                try:
                    self._fii_store.save(data)
                except OSError as exc:
                    logger.warning("Could not save the FII/DII report: %s", exc)
            elif not data and self._fii_store:
                error = error or "NSE returned no data"
                data = self._fii_store.latest()
                if data:
                    error = f"{error}; showing the last downloaded report ({data[0].get('date')})"
        if not data and "fii_dii" not in ctx["errors"]:
            error = error or "NSE returned no data"
        if error:
            ctx["errors"]["fii_dii"] = error
        self._fii = (time.monotonic(), data, error)
        return data

    def _nifty(self, vix: Optional[float]) -> dict:
        df = self._client().get_ohlcv(NIFTY_SPOT, "5minute", days=7)
        if df is None or df.empty:
            raise RuntimeError("No NIFTY candles from Fyers")
        df = to_ist_naive(df)
        days = sorted(set(df.index.date))
        out = {"last": round(float(df["close"].iloc[-1]), 2), "regime": regime_mod.classify(df, vix, **self.regime_cfg)}
        # Pivots for today's session come from the last complete day before today.
        today_ist = datetime.now(IST).date()
        complete = [d for d in days if d < today_ist]
        if complete:
            prev_day = complete[-1]
            prev = df[df.index.date == prev_day]
            out["prev"] = {"date": str(prev_day), "high": float(prev["high"].max()), "low": float(prev["low"].min()),
                           "close": float(prev["close"].iloc[-1])}
            out["pivots"] = cpr(out["prev"]["high"], out["prev"]["low"], out["prev"]["close"])
        return out
