"""Validation for versioned AI Agent Lens TradingView packets."""
from __future__ import annotations

import json
import math
import re
from datetime import datetime, timezone

SCHEMA = "ai-agent-lens/v1"
EVENTS = frozenset({"BAR_CLOSE", "LONG_SETUP", "SHORT_SETUP", "TRADE_UPDATE"})
_SYMBOL = re.compile(r"^[A-Z0-9][A-Z0-9:._!/\-]{0,79}$", re.IGNORECASE)
_TIMEFRAME = re.compile(r"^[A-Z0-9]{1,12}$", re.IGNORECASE)
MAX_PACKET_BYTES = 2 * 1024 * 1024


class PacketError(ValueError):
    pass


def _number(value, field: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise PacketError(f"{field} must be a finite number")
    try:
        number = float(value)
    except (OverflowError, ValueError) as exc:
        raise PacketError(f"{field} must be a finite number") from exc
    if not math.isfinite(number):
        raise PacketError(f"{field} must be a finite number")
    return number


def parse_packet(payload: str | dict) -> dict:
    """Parse and validate the stable envelope and candle fields of an AI Lens packet."""
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except (json.JSONDecodeError, TypeError) as exc:
            raise PacketError("Packet must be valid JSON") from exc
    if not isinstance(payload, dict):
        raise PacketError("Packet must be a JSON object")

    packet = dict(payload)
    packet.pop("token", None)
    try:
        encoded = json.dumps(packet, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise PacketError("Packet must contain JSON-compatible finite values") from exc
    if len(encoded.encode("utf-8")) > MAX_PACKET_BYTES:
        raise PacketError("Packet exceeds the 2 MB limit")

    if packet.get("schema") != SCHEMA:
        raise PacketError(f"Unsupported packet schema; expected {SCHEMA}")
    event = packet.get("event")
    if not isinstance(event, str) or event not in EVENTS:
        raise PacketError("event must be BAR_CLOSE, LONG_SETUP, SHORT_SETUP, or TRADE_UPDATE")

    symbol = packet.get("symbol")
    if not isinstance(symbol, str) or not _SYMBOL.fullmatch(symbol.strip()):
        raise PacketError("symbol is missing or invalid")
    timeframe = packet.get("timeframe")
    if not isinstance(timeframe, str) or not _TIMEFRAME.fullmatch(timeframe.strip()):
        raise PacketError("timeframe is missing or invalid")

    packet_time = packet.get("time")
    if not isinstance(packet_time, str):
        raise PacketError("time must be an ISO 8601 timestamp with a timezone")
    try:
        parsed_time = datetime.fromisoformat(packet_time.strip().replace("Z", "+00:00"))
    except ValueError as exc:
        raise PacketError("time must be an ISO 8601 timestamp with a timezone") from exc
    if parsed_time.tzinfo is None:
        raise PacketError("time must include a timezone")
    normalized_time = parsed_time.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")

    state_code = packet.get("state_code")
    if state_code is not None and (not isinstance(state_code, str) or len(state_code) > 256):
        raise PacketError("state_code must be a string of at most 256 characters")

    candle = packet.get("candle")
    if not isinstance(candle, dict):
        raise PacketError("candle must be an object")
    prices = {name: _number(candle.get(name), f"candle.{name}") for name in ("open", "high", "low", "close")}
    if prices["high"] < max(prices["open"], prices["low"], prices["close"]):
        raise PacketError("candle.high must be at least the open, low, and close")
    if prices["low"] > min(prices["open"], prices["high"], prices["close"]):
        raise PacketError("candle.low must be at most the open, high, and close")

    recent = packet.get("recent_candles")
    if recent is not None:
        if not isinstance(recent, list) or len(recent) > 10:
            raise PacketError("recent_candles must be an array of at most 10 candles")
        for index, bar in enumerate(recent):
            if not isinstance(bar, dict):
                raise PacketError(f"recent_candles[{index}] must be an object")
            for name in ("o", "h", "l", "c"):
                _number(bar.get(name), f"recent_candles[{index}].{name}")

    scores = packet.get("scores")
    if scores is not None:
        if not isinstance(scores, dict):
            raise PacketError("scores must be an object")
        for name in ("long", "short"):
            value = scores.get(name)
            if value is not None and (isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 100):
                raise PacketError(f"scores.{name} must be an integer from 0 to 100")

    return {
        "schema": SCHEMA,
        "event": event,
        "symbol": symbol.strip().upper(),
        "timeframe": timeframe.strip(),
        "time": normalized_time,
        "state_code": state_code,
        "packet": packet,
    }
