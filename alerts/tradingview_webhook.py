"""Parse TradingView alert webhooks into dashboard signals.

Preferred JSON message (set in the TradingView alert "Message" box):
    {"symbol": "{{exchange}}:{{ticker}}", "side": "BUY", "price": {{close}},
     "target": 0, "stop": 0, "strategy": "VWAP EMA Rejection", "tf": "{{interval}}"}

Plain-text messages such as the alertcondition() texts in pine/*.pine are also
accepted on a best-effort basis, e.g.
    "VWAP EMA Rejection BUY | RELIANCE | Price: 2950.5 | TF: 5"
    "RELIANCE ORB breakout UP at 2950.5"
"""
from __future__ import annotations

import json
import re
from datetime import datetime
from typing import Optional
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")

_BUY = {"BUY", "LONG", "UP", "BULLISH"}
_SELL = {"SELL", "SHORT", "DOWN", "BEARISH"}
_SYMBOL_RE = re.compile(r"^[A-Z0-9][A-Z0-9_&.\-!]*(:[A-Z0-9_&.\-!]+)?$")
_NUM_RE = r"(-?\d+(?:\.\d+)?)"
_MAX_TEXT = 500


class WebhookError(ValueError):
    pass


def _f(value) -> Optional[float]:
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return f if f > 0 else None


def _side(text: str) -> Optional[str]:
    words = set(re.findall(r"[A-Z]+", text.upper()))
    if words & _BUY and not words & _SELL:
        return "BUY"
    if words & _SELL and not words & _BUY:
        return "SELL"
    return None


def _clean_symbol(sym: str) -> str:
    sym = str(sym or "").strip().upper()
    if not _SYMBOL_RE.match(sym) or len(sym) > 40:
        raise WebhookError(f"Invalid symbol: {sym[:40]!r}")
    # TradingView "NSE:RELIANCE" -> "RELIANCE" (the Fyers client maps plain names to NSE:<SYM>-EQ)
    if sym.startswith("NSE:") and "-" not in sym[4:] and "!" not in sym:
        sym = sym[4:]
    return sym


def parse_payload(body: str) -> dict:
    """Return a signal dict for SharedState.add_signal, or raise WebhookError."""
    body = (body or "").strip()
    if not body:
        raise WebhookError("Empty alert body")
    data = None
    if body.startswith("{"):
        try:
            data = json.loads(body)
        except ValueError as exc:
            raise WebhookError(f"Invalid JSON: {exc}") from exc
        if not isinstance(data, dict):
            raise WebhookError("JSON alert must be an object")
    return _from_json(data) if data is not None else _from_text(body)


def _from_json(d: dict) -> dict:
    symbol = d.get("symbol") or d.get("ticker")
    side_raw = str(d.get("side") or d.get("action") or d.get("signal") or "")
    side = _side(side_raw)
    if not symbol or not side:
        raise WebhookError("JSON alert needs 'symbol' and 'side' (BUY/SELL)")
    strategy = str(d.get("strategy") or d.get("name") or "TradingView")[:80]
    reasons = [f"TradingView: {strategy}"]
    if d.get("tf") or d.get("interval"):
        reasons.append(f"TF {str(d.get('tf') or d.get('interval'))[:10]}")
    if d.get("message"):
        reasons.append(str(d["message"])[:_MAX_TEXT])
    conf = _f(d.get("confidence"))
    return _signal(_clean_symbol(symbol), side, _f(d.get("price") or d.get("close")),
                   _f(d.get("target") or d.get("tp")), _f(d.get("stop") or d.get("sl") or d.get("stop_loss")),
                   min(conf, 100.0) if conf else None, reasons)


def _from_text(text: str) -> dict:
    text = text[:_MAX_TEXT]
    side = _side(text)
    if not side:
        raise WebhookError("Could not find BUY/SELL (or UP/DOWN) in the alert text")
    parts = [p.strip() for p in text.split("|")]
    candidates = parts[1:] + parts[:1] if len(parts) > 1 else text.split()[:1]
    symbol = None
    for c in candidates:
        token = c.split()[0].upper() if c.split() else ""
        if token and _SYMBOL_RE.match(token) and token not in _BUY | _SELL:
            symbol = token
            break
    if not symbol:
        raise WebhookError("Could not find the symbol in the alert text")
    price = re.search(r"(?:PRICE[:\s]*|\bAT\s+)" + _NUM_RE, text, re.I)
    tf = re.search(r"TF[:\s]*([0-9A-Z]+)", text, re.I)
    reasons = [f"TradingView: {parts[0][:80] if len(parts) > 1 else text[:80]}"]
    if tf:
        reasons.append(f"TF {tf.group(1)}")
    return _signal(_clean_symbol(symbol), side, _f(price.group(1)) if price else None, None, None, None, reasons)


def _signal(symbol: str, side: str, price, target, stop, confidence, reasons) -> dict:
    if price is None:
        raise WebhookError("Alert needs a price (e.g. 'price': {{close}})")
    return {
        "time": datetime.now(IST).replace(tzinfo=None).isoformat(timespec="seconds"),
        "source": "tradingview",
        "symbol": symbol,
        "signal": side,
        "price": price,
        "target": target or 0.0,
        "stop_loss": stop or 0.0,
        "atr_value": 0.0,
        "rsi_value": 0.0,
        "volume_ratio": 0.0,
        "confidence": confidence if confidence is not None else 0.0,
        "reasons": reasons,
    }
