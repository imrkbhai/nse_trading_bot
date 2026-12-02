"""Parse NSE JSON responses into DataFrames."""
from __future__ import annotations
import pandas as pd


def parse_option_chain(data, expiry=None) -> pd.DataFrame:
    rec = data["records"]
    underlying = rec.get("underlyingValue", 0.0)
    expiry = expiry or (rec.get("expiryDates") or [None])[0]
    rows = []
    for item in rec.get("data", []):
        if expiry and item.get("expiryDate") != expiry:
            continue
        ce, pe = item.get("CE", {}), item.get("PE", {})
        rows.append({
            "expiry": item.get("expiryDate", ""),
            "strike": item.get("strikePrice", 0),
            "underlying": underlying,
            "ce_oi": ce.get("openInterest", 0),
            "ce_change_oi": ce.get("changeinOpenInterest", 0),
            "ce_volume": ce.get("totalTradedVolume", 0),
            "ce_iv": ce.get("impliedVolatility", 0.0),
            "ce_ltp": ce.get("lastPrice", 0.0),
            "pe_oi": pe.get("openInterest", 0),
            "pe_change_oi": pe.get("changeinOpenInterest", 0),
            "pe_volume": pe.get("totalTradedVolume", 0),
            "pe_iv": pe.get("impliedVolatility", 0.0),
            "pe_ltp": pe.get("lastPrice", 0.0),
        })
    return pd.DataFrame(rows)


def parse_fii_dii(data) -> pd.DataFrame:
    def num(v):
        try:
            return float(str(v).replace(",", ""))
        except (ValueError, TypeError):
            return 0.0
    rows = []
    for item in data:
        rows.append({
            "category": str(item.get("category", "")).strip(),
            "buy_value": num(item.get("buyValue")),
            "sell_value": num(item.get("sellValue")),
            "net_value": num(item.get("netValue")),
        })
    return pd.DataFrame(rows)


def parse_vix(data):
    for idx in data.get("data", []):
        if idx.get("index") == "INDIA VIX":
            close = float(idx.get("last", 0) or 0)
            prev = float(idx.get("previousClose", 0) or 0)
            return {"open": float(idx.get("open", 0) or 0),
                    "high": float(idx.get("dayHigh", 0) or 0),
                    "low": float(idx.get("dayLow", 0) or 0),
                    "close": close, "prev_close": prev,
                    "change_pct": round((close - prev) / prev * 100, 2) if prev else 0.0}
    return None
