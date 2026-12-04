"""NIFTY option chain around the spot price (ATM ± N strikes) for the FNO dashboard."""
from __future__ import annotations

import threading
import time
from typing import Callable, Dict, List, Optional

SPOT_SYMBOL = "NSE:NIFTY50-INDEX"
FETCH_STRIKES = 25   # wide fetch so Max Pain uses more than the displayed rows
DISPLAY_STRIKES = 5   # strikes each side of ATM in the chain table
TOTAL_STRIKES = 10    # strikes each side of ATM summed for the Call/Put OI-change totals
CACHE_SECONDS = 15.0   # shared by every open tab, so N tabs still cost one Fyers call per 15 s


class OptionChainError(RuntimeError):
    pass


def _lakh(v) -> Optional[float]:
    return None if v is None else round(v / 1e5, 2)


def _side(o: Optional[dict]) -> Optional[dict]:
    if not o:
        return None
    return {
        "symbol": o.get("symbol"),
        "ltp": o.get("ltp"),
        "ltp_chg_pct": o.get("ltpchp"),
        "oi_lakh": round((o.get("oi") or 0) / 1e5, 2),
        "oi_chg_lakh": _lakh(o.get("oich")),
        "oi_chg_pct": o.get("oichp"),
        "volume": o.get("volume"),
    }


def max_pain(strikes: Dict[float, dict]) -> Optional[float]:
    """Expiry price at which option writers pay out the least."""
    if not strikes:
        return None
    best, best_cost = None, None
    for settle in strikes:
        cost = 0.0
        for k, legs in strikes.items():
            ce, pe = legs.get("CE") or {}, legs.get("PE") or {}
            cost += max(0.0, settle - k) * (ce.get("oi") or 0)
            cost += max(0.0, k - settle) * (pe.get("oi") or 0)
        if best_cost is None or cost < best_cost:
            best, best_cost = settle, cost
    return best


def build_chain(response: dict, window: int = DISPLAY_STRIKES) -> dict:
    if response.get("s") != "ok":
        raise OptionChainError(response.get("message") or "Fyers option chain failed")
    data = response.get("data") or {}
    rows = data.get("optionsChain") or []

    spot = next((o for o in rows if o.get("strike_price") == -1), None)
    if not spot or not spot.get("ltp"):
        raise OptionChainError("Spot price missing from option chain")
    spot_ltp = float(spot["ltp"])

    strikes: Dict[float, dict] = {}
    for o in rows:
        k, kind = o.get("strike_price"), o.get("option_type")
        if k is None or k == -1 or kind not in ("CE", "PE"):
            continue
        strikes.setdefault(float(k), {})[kind] = o
    if not strikes:
        raise OptionChainError("No strikes in option chain")

    ordered = sorted(strikes)
    atm = min(ordered, key=lambda k: abs(k - spot_ltp))
    i = ordered.index(atm)
    shown = ordered[max(0, i - window): i + window + 1]
    totalled = ordered[max(0, i - TOTAL_STRIKES): i + TOTAL_STRIKES + 1]

    def leg_sum(kind: str, field: str) -> float:
        return sum((strikes[k].get(kind) or {}).get(field) or 0 for k in totalled)

    chain_call_oi, chain_put_oi = data.get("callOi") or 0, data.get("putOi") or 0
    call_oi, put_oi = leg_sum("CE", "oi"), leg_sum("PE", "oi")
    call_chg, put_chg = leg_sum("CE", "oich"), leg_sum("PE", "oich")
    vix = data.get("indiavixData") or {}
    result = {
        "spot": {"ltp": spot_ltp, "change": spot.get("ltpch"), "change_pct": spot.get("ltpchp")},
        "atm": atm,
        "expiries": [{"date": e.get("date"), "ts": str(e.get("expiry")), "monthly": e.get("expiry_flag") == "M"}
                     for e in data.get("expiryData") or []],
        "rows": [{"strike": k, "ce": _side(strikes[k].get("CE")), "pe": _side(strikes[k].get("PE"))} for k in shown],
        "pcr": round(chain_put_oi / chain_call_oi, 2) if chain_call_oi else None,
        "max_pain": max_pain(strikes),
        # Totals below cover ATM ± TOTAL_STRIKES; PCR above is chain-wide (Fyers callOi/putOi).
        "call_oi_lakh": round(call_oi / 1e5, 2),
        "put_oi_lakh": round(put_oi / 1e5, 2),
        "call_oi_chg_lakh": round(call_chg / 1e5, 2),
        "put_oi_chg_lakh": round(put_chg / 1e5, 2),
        "vix": vix.get("ltp"),
        "vix_chg_pct": vix.get("ltpchp"),
        "updated": response.get("updated") or int(time.time() * 1000),
        "source": response.get("source", "fyers"),
    }
    for key in ("source_label", "data_date", "data_note"):
        if response.get(key) is not None:
            result[key] = response[key]
    return result


class OptionChainService:
    def __init__(
        self,
        fetch: Callable[[dict], dict],
        symbol: str = SPOT_SYMBOL,
        fallback: Optional[Callable[[str, int], dict]] = None,
    ):
        self._fetch = fetch
        self.symbol = symbol
        self._fallback = fallback
        self._cache: Dict[str, tuple] = {}
        self._lock = threading.Lock()

    def chain(self, expiry_ts: str = "", window: int = DISPLAY_STRIKES) -> dict:
        key = f"{expiry_ts}|{window}"
        with self._lock:
            hit = self._cache.get(key)
            if hit and time.monotonic() - hit[0] < CACHE_SECONDS:
                return hit[1]
            try:
                out = build_chain(self._fetch({"symbol": self.symbol, "strikecount": FETCH_STRIKES,
                                               "timestamp": expiry_ts or ""}), window)
                out["source_label"] = "Fyers live"
                if expiry_ts:
                    out["selected_expiry"] = expiry_ts
                elif out["expiries"]:
                    out["selected_expiry"] = out["expiries"][0]["ts"]
            except Exception as live_error:
                if self._fallback is None:
                    raise
                try:
                    out = self._fallback(expiry_ts, window)
                except Exception as archive_error:
                    raise OptionChainError(
                        f"Fyers live chain unavailable ({live_error}); "
                        f"NSE end-of-day fallback unavailable ({archive_error})"
                    ) from live_error
            self._cache[key] = (time.monotonic(), out)
            return out
